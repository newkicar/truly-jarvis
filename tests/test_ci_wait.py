"""tests/test_ci_wait.py — #379 AC②：ci_wait 后台轮询（APScheduler，非 sleep 忙等）。

轮询判定为纯函数式 tick（注入时钟/检查器/通知器）；真实 APScheduler 集成用例
用极小间隔 + threading.Event 有界等待（禁 sleep 盲等）。
排期契约：registry 经 scheduler.add_job(fn, DateTrigger(run_date=…)) 排期，
测试用墙钟差值断言退避进度（FakeClock 只管 deadline 判定，与墙钟解耦）。
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone

import pytest

from src.ci_wait import CiWaitRegistry, get_ci_scheduler, stop_ci_scheduler

# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


class FakeClock:
    """单调时钟替身：手动推进（deadline 判定用，与墙钟解耦）。"""

    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        self.now += dt


class FakeScheduler:
    """APScheduler 替身：记录排期 trigger，不真正触发（测试手动 tick）。"""

    def __init__(self):
        self.scheduled: list[tuple[str, object]] = []  # (job_id, trigger)

    def add_job(self, fn, trigger, *, id=None, replace_existing=False, **kwargs):
        self.scheduled.append((str(id), trigger))

    def remove_job(self, job_id, **kwargs):
        pass  # 替身不维护真实 job 表


def _delay_of(trigger) -> float:
    """trigger.run_date 距现在的秒数（墙钟差值；测试执行毫秒级，误差可忽略）。"""
    return (trigger.run_date - datetime.now(timezone.utc)).total_seconds()


class FakeNotifier:
    def __init__(self):
        self.messages: list[tuple[str, str]] = []  # (tid, msg)

    def __call__(self, tid: str, msg: str) -> None:
        self.messages.append((tid, msg))


PENDING = ("pending", "进行中: ci (1/3)")
GREEN = ("green", "全部 3 项检查通过")
FAILING = ("failing", "失败检查: lint, test-windows")


def _registry(script: list, clock=None, base_interval=30.0, max_interval=120.0, **kw):
    notifier = FakeNotifier()
    sched = FakeScheduler()
    reg = CiWaitRegistry(
        scheduler=sched,
        checker=_checker(script),
        notifier=notifier,
        clock=clock or FakeClock(),
        base_interval=base_interval,
        max_interval=max_interval,
        **kw,
    )
    return reg, notifier, sched


def _checker(script: list):
    """按调用次序返回 (ci_state, detail) 的检查器；用尽后重复最后一项。"""
    calls = {"n": 0}

    def check(pr: int):
        i = min(calls["n"], len(script) - 1)
        calls["n"] += 1
        return script[i]

    return check


# ---------------------------------------------------------------------------
# AC②-a：pending → pass 通知
# ---------------------------------------------------------------------------


def test_pending_then_pass_notifies_once():
    clock = FakeClock()
    reg, notifier, sched = _registry([PENDING, PENDING, GREEN], clock=clock)
    w = reg.start("k1", pr=379, timeout=3600, tid="thr-1")
    assert not w.done
    # start 即查一次（pending）→ 已排期首次 tick
    assert sched.scheduled and sched.scheduled[-1][0] == "k1"
    # 首次 tick：仍 pending → 退避重排（30s 档）
    reg.tick("k1")
    assert not w.done
    assert _delay_of(sched.scheduled[-1][1]) == pytest.approx(30.0, abs=2.0)
    # 第二次 tick：pass → 通知 + event 置位
    reg.tick("k1")
    assert w.done and w.outcome == "pass"
    assert len(notifier.messages) == 1
    tid, msg = notifier.messages[0]
    assert tid == "thr-1"
    assert "379" in msg and ("全绿" in msg or "通过" in msg)
    # 已 resolve 后再 tick 不重复通知
    reg.tick("k1")
    assert len(notifier.messages) == 1


def test_wait_returns_resolved_watch():
    reg, _notifier, _sched = _registry([GREEN])
    reg.start("k2", pr=1, timeout=60, tid="t")
    w = reg.wait("k2", timeout=1.0)
    assert w is not None and w.done and w.outcome == "pass"


def test_start_dedup_same_key():
    reg, notifier, _sched = _registry([GREEN])
    w1 = reg.start("k7", pr=5, timeout=60, tid="t")
    w2 = reg.start("k7", pr=5, timeout=60, tid="t")
    assert w1 is w2
    reg.tick("k7")
    assert len(notifier.messages) == 1


def test_cancel_removes_watch():
    reg, notifier, _sched = _registry([PENDING])
    reg.start("k8", pr=5, timeout=60, tid="t")
    reg.cancel("k8")
    reg.tick("k8")  # 已取消 → no-op
    assert not notifier.messages
    assert reg.active() == []


def test_checker_error_treated_as_pending_until_deadline():
    clock = FakeClock()
    reg, _notifier, sched = _registry([("error", "gh 缺失")], clock=clock)
    reg.start("k9", pr=7, timeout=60, tid="t")
    reg.tick("k9")
    assert not _notifier.messages  # 检查器报错不当场判负
    clock.advance(61)
    reg.tick("k9")
    assert len(_notifier.messages) == 1  # 超时兜底，detail 带最后错误
    assert "gh" in _notifier.messages[0][1]


# ---------------------------------------------------------------------------
# AC②-b：fail 通知含失败检查名
# ---------------------------------------------------------------------------


def test_fail_notification_includes_failing_check_names():
    reg, notifier, _sched = _registry([FAILING])
    reg.start("k3", pr=42, timeout=600, tid="t2")
    assert len(notifier.messages) == 1  # start 即查即败 → 立刻通知
    _tid, msg = notifier.messages[0]
    assert "lint" in msg and "test-windows" in msg
    assert "42" in msg
    # resolve 后 tick no-op
    reg.tick("k3")
    assert len(notifier.messages) == 1


def test_fail_notification_on_tick_not_start():
    reg, notifier, _sched = _registry([PENDING, FAILING])
    reg.start("k10", pr=8, timeout=600, tid="t")
    assert not notifier.messages
    reg.tick("k10")
    assert len(notifier.messages) == 1
    assert "lint" in notifier.messages[0][1]


# ---------------------------------------------------------------------------
# AC②-c：超时不挂死
# ---------------------------------------------------------------------------


def test_timeout_resolves_without_hang():
    clock = FakeClock()
    reg, notifier, _sched = _registry([PENDING], clock=clock)  # 永远 pending
    reg.start("k4", pr=7, timeout=100, tid="t3")
    clock.advance(50)
    reg.tick("k4")  # 未到 deadline → 仍 pending
    assert not notifier.messages
    clock.advance(60)  # 越过 deadline
    reg.tick("k4")
    assert len(notifier.messages) == 1
    _tid, msg = notifier.messages[0]
    assert "超时" in msg
    w = reg.wait("k4", timeout=0.5)
    assert w is not None and w.outcome == "timeout"


def test_wait_timeout_returns_none_when_unresolved():
    reg, _notifier, _sched = _registry([PENDING])
    reg.start("k5", pr=7, timeout=10_000, tid="t")
    assert reg.wait("k5", timeout=0.05) is None


# ---------------------------------------------------------------------------
# 退避进度：30s → 60s → 120s（封顶）
# ---------------------------------------------------------------------------


def test_backoff_progression_capped_at_max():
    clock = FakeClock()
    reg, _notifier, sched = _registry([PENDING], clock=clock)
    reg.start("k6", pr=9, timeout=100_000, tid="t")
    delays = []
    for _ in range(5):
        reg.tick("k6")
        delays.append(_delay_of(sched.scheduled[-1][1]))
    assert delays[0] == pytest.approx(30.0, abs=2.0)
    assert delays[1] == pytest.approx(60.0, abs=2.0)
    for d in delays[2:]:
        assert d == pytest.approx(120.0, abs=2.0)


def test_backoff_interval_configurable():
    reg, _notifier, sched = _registry([PENDING], base_interval=5.0, max_interval=10.0)
    reg.start("kb", pr=9, timeout=100_000, tid="t")
    reg.tick("kb")
    assert _delay_of(sched.scheduled[-1][1]) == pytest.approx(5.0, abs=1.0)


# ---------------------------------------------------------------------------
# 真实 APScheduler 集成（极小间隔 + Event 有界等待，禁 sleep 盲等）
# ---------------------------------------------------------------------------


def test_real_apscheduler_integration():
    from apscheduler.schedulers.background import BackgroundScheduler

    sched = BackgroundScheduler()
    sched.start()
    try:
        seq = {"n": 0}

        def checker(pr: int):
            seq["n"] += 1
            return PENDING if seq["n"] < 3 else GREEN

        done = threading.Event()
        outcome: list[str] = []

        def notifier(tid: str, msg: str) -> None:
            outcome.append(msg)
            done.set()

        reg = CiWaitRegistry(
            scheduler=sched,
            checker=checker,
            notifier=notifier,
            base_interval=0.05,
            max_interval=0.1,
        )
        reg.start("real", pr=1, timeout=30, tid="t")
        assert done.wait(timeout=10), "真实调度器未在界内完成轮询"
        assert outcome and "1" in outcome[0]
        w = reg.wait("real", timeout=1.0)
        assert w is not None and w.outcome == "pass"
    finally:
        sched.shutdown(wait=False)


def test_module_scheduler_lifecycle():
    sched = get_ci_scheduler()
    assert sched is get_ci_scheduler()  # 幂等
    assert sched.running
    stop_ci_scheduler()
    # 停后可重建
    sched2 = get_ci_scheduler()
    assert sched2.running
    stop_ci_scheduler()
