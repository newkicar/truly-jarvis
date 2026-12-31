"""src/ci_wait.py — ci_wait 后台轮询观察器（#379）。

对标 GitHub 原生 merge queue 的「排队期间持续核对 CI」与 Bors-ng 的
batch 状态回报：ci_wait(pr, timeout) 登记一个观察器后**立即返回**（不阻塞
主代理），由 APScheduler（scheduler.py 同款 BackgroundScheduler，daemon
线程）按退避间隔（30s → 60s → 120s 封顶）轮询 PR 的 CI 状态；出结论
（全绿 / 有失败 / 超时）经注入的 notifier（生产 = jump_in 通道）通知主代理。

设计：
- tick 判定为纯逻辑（注入 clock/checker/notifier/scheduler）——测试手动
  驱动 tick，无需真等待；真实 APScheduler 集成用极小间隔 + Event 有界等待。
- start 即查一次（已绿/已败立刻出结论，不用等首个间隔）。
- 检查器报错（gh 缺失等）不当场判负：记为最后状态继续轮询，超时兜底通知。
- 模块级观察器调度器惰性创建（首次 ci_wait 才 start 线程；daemon=True
  不阻进程退出；stop_ci_scheduler 供收尾）。
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

# 结论词（outcome）
PASS = "pass"
FAIL = "fail"
TIMEOUT = "timeout"


@dataclass
class CiWatch:
    """单个 ci_wait 观察器（内存态，不落盘——进程退出即弃，重启重登）。"""

    key: str
    pr: int
    tid: str
    deadline: float  # monotonic 秒
    timeout: float
    base_interval: float
    max_interval: float
    next_delay: float = 0.0
    ticks: int = 0
    last_ci: str = "none"
    last_detail: str = ""
    done: bool = False
    outcome: str = ""  # pass | fail | timeout
    message: str = ""
    event: threading.Event = field(default_factory=threading.Event, repr=False)


class CiWaitRegistry:
    """ci_wait 观察器注册表（线程安全： APScheduler 工作线程 + 工具线程共享）。"""

    def __init__(
        self,
        *,
        scheduler=None,
        checker=None,
        notifier=None,
        clock=time.monotonic,
        base_interval: float = 30.0,
        max_interval: float = 120.0,
    ):
        self._scheduler = scheduler
        self._checker = checker or _default_checker
        self._notifier = notifier
        self._clock = clock
        self._base = float(base_interval)
        self._max = float(max_interval)
        self._watches: dict[str, CiWatch] = {}
        self._lock = threading.Lock()

    # -- 公共面 ---------------------------------------------------------------

    def start(self, key: str, pr: int, timeout: float, tid: str) -> CiWatch:
        """登记观察器并即查一次；同 key 已在册 → 返回同一观察器（幂等去重）。"""
        with self._lock:
            existing = self._watches.get(key)
            if existing is not None:
                return existing
            watch = CiWatch(
                key=key,
                pr=pr,
                tid=tid,
                deadline=self._clock() + float(timeout),
                timeout=float(timeout),
                base_interval=self._base,
                max_interval=self._max,
                next_delay=self._base,
            )
            self._watches[key] = watch
        # 锁外：即查一次（gh 调用不持锁）
        self._check_once(watch)
        if not watch.done:
            self._schedule(watch)
        return watch

    def tick(self, key: str) -> CiWatch | None:
        """单次轮询（调度器回调 / 测试手动驱动）。已结论或已取消 → no-op。"""
        with self._lock:
            watch = self._watches.get(key)
        if watch is None or watch.done:
            return None
        self._check_once(watch)
        if not watch.done:
            # 退避：按当前档排期，然后翻倍（封顶 max_interval）
            self._schedule(watch)
            watch.next_delay = min(watch.max_interval, watch.next_delay * 2)
        return watch

    def wait(self, key: str, timeout: float | None = None) -> CiWatch | None:
        """阻塞等待结论（Event，非忙等）；超时未结论 → None。"""
        with self._lock:
            watch = self._watches.get(key)
        if watch is None:
            return None
        watch.event.wait(timeout)
        return watch if watch.done else None

    def cancel(self, key: str) -> None:
        with self._lock:
            self._watches.pop(key, None)
        self._remove_job(key)

    def active(self) -> list[CiWatch]:
        with self._lock:
            return [w for w in self._watches.values() if not w.done]

    # -- 内部 -----------------------------------------------------------------

    def _check_once(self, watch: CiWatch) -> None:
        """查一次 CI 状态并判定结论；pending/error → 记录后返回（未结论）。"""
        try:
            ci_state, detail = self._checker(watch.pr)
        except Exception as exc:  # noqa: BLE001 — 检查器异常不当场判负
            ci_state, detail = "error", f"{type(exc).__name__}: {exc}"
        watch.ticks += 1
        watch.last_ci = ci_state
        watch.last_detail = detail
        if ci_state == "green":
            self._resolve(watch, PASS, f"PR #{watch.pr} CI 全绿（{detail}）——可以进入合并流程")
        elif ci_state == "failing":
            self._resolve(watch, FAIL, f"PR #{watch.pr} CI 失败：{detail}——请修复后重跑")
        elif self._clock() >= watch.deadline:
            self._resolve(
                watch,
                TIMEOUT,
                f"PR #{watch.pr} CI 等待超时（{watch.timeout:g}s），"
                f"最后状态：{watch.last_ci} {watch.last_detail}——可重发 ci_wait 或 pr_status 人工核对",
            )

    def _resolve(self, watch: CiWatch, outcome: str, message: str) -> None:
        watch.done = True
        watch.outcome = outcome
        watch.message = message
        self._remove_job(watch.key)
        if self._notifier is not None:
            try:
                self._notifier(watch.tid, message)
            except Exception:  # noqa: BLE001 — 通知失败不毁观察器状态
                logging.warning("ci_wait 通知失败（pr=%s）", watch.pr, exc_info=True)
        watch.event.set()

    def _schedule(self, watch: CiWatch) -> None:
        if self._scheduler is None:
            return  # 测试/手动驱动模式：只登记不排期
        from apscheduler.triggers.date import DateTrigger

        run_date = datetime.now(timezone.utc) + timedelta(seconds=watch.next_delay)
        try:
            self._scheduler.add_job(
                self.tick,
                DateTrigger(run_date=run_date),
                args=[watch.key],
                id=watch.key,
                replace_existing=True,
            )
        except Exception:  # noqa: BLE001 — 排期失败（如调度器已停）不炸工具调用
            logging.warning("ci_wait 排期失败（pr=%s）", watch.pr, exc_info=True)

    def _remove_job(self, key: str) -> None:
        if self._scheduler is None:
            return
        try:
            self._scheduler.remove_job(key)
        except Exception:  # noqa: BLE001 — job 不存在/调度器已停均无碍
            pass


def _default_checker(pr: int) -> tuple[str, str]:
    """生产检查器：gh pr view → (ci_state, detail)。gh 异常 → ("error", 消息)。"""
    from src.pr_status import GhError, fetch_pr_status

    try:
        st = fetch_pr_status(pr)
    except GhError as exc:
        return "error", str(exc)
    ci = st.ci_state()
    if ci == "failing":
        return "failing", f"失败检查: {', '.join(st.failing_checks())}"
    if ci == "pending":
        return "pending", f"进行中: {', '.join(st.pending_checks())}（共 {len(st.checks)} 项）"
    if ci == "none":
        return "pending", "PR 暂无 CI 检查（等待工作流触发）"
    return "green", f"全部 {len(st.checks)} 项检查通过"


# ---------------------------------------------------------------------------
# 模块级调度器（惰性；daemon 线程不阻退出）
# ---------------------------------------------------------------------------

_CI_SCHEDULER = None
_CI_LOCK = threading.Lock()


def get_ci_scheduler():
    """ci_wait 专用 BackgroundScheduler（幂等；首次调用才起线程）。"""
    global _CI_SCHEDULER
    with _CI_LOCK:
        if _CI_SCHEDULER is None:
            from apscheduler.schedulers.background import BackgroundScheduler

            _CI_SCHEDULER = BackgroundScheduler()
            _CI_SCHEDULER.start()
        return _CI_SCHEDULER


def stop_ci_scheduler() -> None:
    """停模块级调度器（收尾用；幂等）。"""
    global _CI_SCHEDULER
    with _CI_LOCK:
        if _CI_SCHEDULER is not None:
            try:
                _CI_SCHEDULER.shutdown(wait=False)
            except Exception:  # noqa: BLE001
                pass
            _CI_SCHEDULER = None
