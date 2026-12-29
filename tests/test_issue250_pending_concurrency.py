"""#250 pending 记录并发 + dispose 锁正式测试（RED→GREEN，蜂群资产迁移）。

根因（issue 全文 + 蜂群实证）：
  RC1 sched_autonomy.write_pending_record staging 仅按 PID 防撞名（.tmp-<pid>）→
      同进程多线程共享同一 staging → open/write/replace/unlink 互相踩踏 →
      跨写入者内容污染 + 丢写（蜂群实证 30x8=240 写 218 丢：148 静默 / 70 显式）。
  RC2 scheduler.dispose_pending 的 读/验证/处置/状态提交 序列未持有 _run_task 同源的
      per-job 锁 → 与运行中任务竞争、busy 假成功。
  RC3 同一 pending generation 可被多个处置者消费（approve x2 / approve vs reject
      → 双终态行 / 旧审批误作用于新 pending）。
  RC4 目录锁：写 PID 后回读 + 释放先放进程锁早于目录清理 + 陈旧接管不刷 mtime
      （先复现，复现不出只记报告不改码）。

蜂群资产迁移（主 checkout scratch/swarm-001b5dc/，只读参考；其 FINDINGS-only 形态
无有效断言，本文件补齐产品行为断言）：
  - A1 test_swarm_a1_scheduler.py::test_243_concurrent_writers → T1/T2
    （barrier 匹配从 ".tmp-{PID}" 放宽为 ".pending" 且含 ".tmp-"，兼容 uuid 独占 staging）。
  - C2 test_swarmc_backend_concurrency.py::test_pending_same_task_concurrent_writers /
    test_pending_distinct_tasks_control → T1/T2/T3。

纪律（仓 AGENTS.md）：自建目录（tempfile.gettempdir + makedirs，禁 tmp_path/mkdtemp）；
Event/Barrier 确定性同步 + 有界 join，不靠 sleep 赌命；蜂群 240 写计数不在此复测，
只断言丢失机制与读者完整性。四根因对应 T1-T8。

Windows 环境说明：8 路并发 os.replace 风暴下，NTFS 瞬态共享窗（Errno 13 /
WinError 5，可被杀毒驻留放大）会让读者落入「不可读」fail-closed 分支、或让
个别写者以显式 PendingRecordError 收场——环境瞬态而非产品缺陷；本文件按
_start_readers 分类语义容忍 unreadable，产品契约锚点 = 内容完整
（badjson/nondict/badkeys/other 绝对零）+ 无残留 + 终态读回合法 + 失败必显式。

#328（windows CI flaky 加固，test_injected_failure_only_removes_own_staging）：
  钩子内不得等待「对端进度事件」——wfail 若在 fsync 注入点之前遭遇环境瞬态
  （staging open/write 被 NTFS 共享窗/杀软句柄打击）或负载延迟，等待超时断言
  会被 write_pending_record 的宽 except Exception 洗成 PendingRecordError，把
  测试自身故障伪装成「失败注入泄漏」假象（CI 两次命中的签名根源）。改为纯
  事件定序：w-ok 的 replace 门只等主线程释放（finally 必 set）；wfail 的失败
  与自清理完整性由主线程 join 定序（显式屏障）；钩子兜底超时走专属
  _HarnessTimeout 哨兵、绝不混入产品失败；w-ok 的 replace 对 Windows 瞬态
  共享窗有界重试（产品性失败不重试、快速显式，#250 回归捕获力不降）。
"""
import errno
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import sched_autonomy, scheduler
from tests.conftest import make_fake_config

_BASES: list[Path] = []


def _new_base() -> Path:
    base = Path(tempfile.gettempdir()) / f"jarvis_issue250_{os.getpid()}_{time.time_ns()}"
    (base / "schedules").mkdir(parents=True)
    _BASES.append(base)
    return base


@pytest.fixture(autouse=True)
def _cleanup_bases():
    yield
    for base in _BASES:
        shutil.rmtree(base, ignore_errors=True)
    _BASES.clear()


def _wait_for(cond, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return bool(cond())


class _HarnessTimeout(RuntimeError):
    """测试钩子死锁兜底超时的专属异常（#328）。

    write_pending_record 的失败路径是宽 `except Exception` → PendingRecordError：
    钩子若用普通 assert/超时表达「主线程没放行」，故障会被洗成产品异常、伪装成
    失败注入泄漏（#328 的 CI 假象根源）。本异常由 run_write 经 __cause__ 识别并
    记成 HARNESS_TIMEOUT 哨兵，主线程显式断言，绝不混入产品失败计数。
    """


# Windows 瞬态共享/权限窗（NTFS ReplaceFile 竞争、杀软驻留句柄，见模块 docstring）：
# ACCESS_DENIED / EACCES / SHARING_VIOLATION / LOCK_VIOLATION。产品性失败（staging
# 缺失 FileNotFoundError = winerror 2 等）不在其列——#250 回归要靠它快速显式失败。
_WIN_TRANSIENT_WINERRORS = frozenset({5, 13, 32, 33})
_POSIX_TRANSIENT_ERRNOS = frozenset({errno.EACCES, errno.EAGAIN, errno.EBUSY})


def _is_transient_oserror(exc: OSError) -> bool:
    """瞬态环境错误判定（#328）：仅 Windows 瞬态共享窗 / POSIX 对应 errno。"""
    if getattr(exc, "winerror", None) in _WIN_TRANSIENT_WINERRORS:
        return True
    return exc.errno in _POSIX_TRANSIENT_ERRNOS


def _replace_with_transient_retry(
    replace_fn, src, dst, attempts: int = 20, backoff_s: float = 0.05
):
    """os.replace 瞬态重试（有界 ≤1s，#328）：仅重试瞬态环境错误；非瞬态
    OSError（如 staging 缺失 = #250 回归签名）立即上抛、不重试掩盖。
    退避 sleep 属 IO 重试（消除环境瞬态假失败），不属线程同步——线程顺序
    全部由 Event/join 定序（AGENTS 测试纪律）。"""
    for attempt in range(attempts):
        try:
            replace_fn(src, dst)
            return
        except OSError as exc:
            if not _is_transient_oserror(exc):
                raise
            if attempt == attempts - 1:
                raise
            time.sleep(backoff_s)


def _join_if_alive(thread: threading.Thread, timeout: float) -> None:
    """有界 join 回收（未启动线程 is_alive()=False 安全跳过，#328 finally 兜底用）。"""
    if thread.is_alive():
        thread.join(timeout)


def _make_failing_fsync(real_fsync):
    """#328：fsync 注入钩子工厂——wfail 线程必炸（staging 已写完整并 flush，
    炸在持久化步），其余线程透传真实 fsync。注入点与线程名定死、与任何进度事件无关。"""

    def fake_fsync(fd):
        if threading.current_thread().name == "wfail":
            raise OSError("injected fsync failure")
        return real_fsync(fd)

    return fake_fsync


def _make_gating_replace(real_replace, ev_ok_gated, ev_release_go):
    """#328：replace 门钩子工厂——staging replace 置门后只等主线程释放
    （finally 必 set，无「可能永不 set」的对端进度事件）；兜底超时抛专属
    _HarnessTimeout 哨兵，绝不用断言——断言超时会被产品宽 except 洗成
    PendingRecordError、把测试故障伪装成产品失败（#328 根因）。真实 replace
    带 Windows 瞬态共享窗有界重试（产品性失败不重试）。"""

    def fake_replace(src, dst, **kwargs):
        s = str(src)
        if ".pending" in s and ".tmp-" in s:
            ev_ok_gated.set()
            if not ev_release_go.wait(60):
                raise _HarnessTimeout("w-ok 等释放超时：主线程未放行（死锁兜底）")
            return _replace_with_transient_retry(real_replace, src, dst, **kwargs)
        return real_replace(src, dst, **kwargs)

    return fake_replace


def _make_run_write(sdir, task, res):
    """#328：写者 runner 工厂——_HarnessTimeout（被产品宽 except 洗入 __cause__）
    记成 HARNESS_TIMEOUT 哨兵供主线程显式断言，绝不混入产品失败计数。"""

    def run_write(key: str, thread_id: str, names: str, ts: str):
        try:
            sched_autonomy.write_pending_record(
                sdir, task, thread_id, "/vault/Inbox/x.md", "proxy", names=names, ts=ts
            )
            res[key] = "ok"
        except sched_autonomy.PendingRecordError as exc:
            if isinstance(exc.__cause__, _HarnessTimeout):
                res[key] = "HARNESS_TIMEOUT"
            else:
                res[key] = "PendingRecordError"
        except BaseException as exc:  # noqa: BLE001 记录类名供诊断
            res[key] = type(exc).__name__

    return run_write


def _ok_reached_gate_or_done(ev_ok_gated, res) -> bool:
    """#328 定序 1 条件：w-ok 已到达 replace 门，或已提前结束（环境瞬态——
    带 res 快速失败，不再空等 20s 后给误导文案）。"""
    return ev_ok_gated.is_set() or "w-ok" in res


class FakeCheckpointer:
    def __init__(self, states: dict | None = None):
        self.states = dict(states or {})
        self.deleted: list[str] = []

    def get_state(self, cfg):
        tid = cfg["configurable"]["thread_id"]
        return self.states.get(tid)

    def delete_thread(self, cfg):
        tid = cfg["configurable"]["thread_id"]
        if tid in self.states:
            self.states.pop(tid)
        self.deleted.append(tid)


def _ai_result(body: str = "ok") -> dict:
    return {"messages": [type("M", (), {"type": "ai", "content": body})()]}


def _snap(names) -> SimpleNamespace:
    return SimpleNamespace(
        interrupts=[SimpleNamespace(value={"action_requests": [{"name": n} for n in names]})]
    )


class GatedAgent:
    """invoke 阻塞在 gate（单消费者竞争测试）；checkpointer 属性供 _safe_get_state/_cleanup_thread。"""

    def __init__(self, gate: threading.Event, states: dict | None = None):
        self.gate = gate
        self.checkpointer = FakeCheckpointer(states)
        self.calls: list = []

    def invoke(self, input, config=None):
        self.calls.append(input)
        self.gate.wait(20)
        return _ai_result()


def _start_readers(sdir: Path, task: str, stop: threading.Event, bad_reads: list, n: int = 2):
    """读者把 corrupt 按 #243 失败分支 + 键序失配分类记入 bad_reads。

    分类语义（#243 读端 fail-closed 契约）：
      badjson / nondict / badkeys / other = 产品缺陷，绝对零容忍
        （读到半写/拼接/键序错乱内容，或未识别的 corrupt 文案漂移）
      unreadable = "不可读"分支——瞬态 OS 共享窗（Windows 8 路并发 os.replace
        风暴下 NTFS ReplaceFile 竞争/杀毒驻留，Errno 13 / WinError 5）：读端
        fail-closed 原样保留原文件（不删不移动），属环境行为非产品缺陷；
        容忍计数 >0，由「终态读回 = 完整合法记录」断言兜底。
    """

    def reader():
        while not stop.is_set():
            try:
                rec = sched_autonomy.read_pending_record(sdir, task)
            except sched_autonomy.PendingRecordCorrupt as exc:
                msg = str(exc)
                if "非法 JSON" in msg:
                    bad_reads.append("badjson")
                elif "非 JSON 对象" in msg:
                    bad_reads.append("nondict")
                elif "不可读" in msg:
                    bad_reads.append("unreadable")
                else:
                    bad_reads.append("other")
            else:
                if rec is not None and list(rec.keys()) != list(sched_autonomy.PENDING_KEYS):
                    bad_reads.append("badkeys")
            time.sleep(0.002)

    readers = [threading.Thread(target=reader) for _ in range(n)]
    for r in readers:
        r.start()
    return readers


def test_concurrent_same_task_writers(monkeypatch):
    """RC1+RC3（A1/C2 迁移）：同任务多线程并发写——staging 独占、读者只见完整合法记录、
    同任务 last-writer-wins（跨写入者不污染、不丢写）。

    产品契约（#243 失败显式，非静默丢失）：任何写失败必须显式上抛
    PendingRecordError（不得逃逸为崩溃/异常类名）；终态读回 = 某位写者的完整
    合法记录；staging 零残留。Windows 8 路并发 replace 风暴下 OS 级瞬态
    WinError 5/Errno 13 允许个别写者以显式 PendingRecordError 收场（环境行为，
    见 _start_readers 分类语义），故不要求 8 路全 ok。"""
    base = _new_base()
    sdir = base / "schedules"
    task = "p250c"
    sched_autonomy.write_pending_record(sdir, task, "t0", "/vault/Inbox/x.md", "proxy")
    expected = {
        i: {
            "task_id": task,
            "thread_id": f"t{i}",
            "save_path": "/vault/Inbox/x.md",
            "autonomy": "proxy",
            "names": f"tool{i}",
            "ts": f"ts-{i}",
        }
        for i in range(8)
    }
    seam = {"barrier": None}
    real_replace = os.replace

    def fake_replace(src, dst, **kwargs):
        s = str(src)
        if ".pending" in s and ".tmp-" in s and seam["barrier"] is not None:
            seam["barrier"].wait(15)
        return real_replace(src, dst, **kwargs)

    monkeypatch.setattr(os, "replace", fake_replace)

    def writer(i, res):
        try:
            sched_autonomy.write_pending_record(
                sdir, task, f"t{i}", "/vault/Inbox/x.md", "proxy",
                names=f"tool{i}", ts=f"ts-{i}",
            )
            res[i] = "ok"
        except sched_autonomy.PendingRecordError:
            res[i] = "PendingRecordError"
        except BaseException as exc:  # noqa: BLE001 记录类名供诊断
            res[i] = type(exc).__name__

    for loop in range(6):
        seam["barrier"] = threading.Barrier(8)
        stop = threading.Event()
        bad_reads: list[str] = []
        readers = _start_readers(sdir, task, stop, bad_reads)
        res: dict[int, str] = {}
        writers = [threading.Thread(target=writer, args=(i, res)) for i in range(8)]
        for w in writers:
            w.start()
        for w in writers:
            w.join(60)
            assert not w.is_alive(), f"loop {loop}: writer {w.name} 超时仍活着"
        stop.set()
        for r in readers:
            r.join(15)
        assert set(res.values()) <= {"ok", "PendingRecordError"}, (
            f"loop {loop}: 写结果逃逸产品异常 {res}"
        )
        rec = sched_autonomy.read_pending_record(sdir, task)
        assert rec in expected.values(), f"loop {loop}: 终态 {rec}"
        leftover = [x.name for x in sdir.iterdir()]
        assert not any(".tmp-" in n for n in leftover), f"loop {loop}: staging 残留 {leftover}"
        assert [b for b in bad_reads if b != "unreadable"] == [], (
            f"loop {loop}: 读者见到损坏/不完整记录 {bad_reads}"
        )
    seam["barrier"] = None


def test_distinct_tasks_control():
    """控组：不同任务互不干扰（前后都过，防过度修复）。"""
    base = _new_base()
    sdir = base / "schedules"
    for _ in range(3):
        res: dict[int, str] = {}

        def writer(task_i: str, i: int):
            try:
                sched_autonomy.write_pending_record(
                    sdir, task_i, f"x{i}", "/vault/Inbox/x.md", "proxy",
                    names=f"tool{i}", ts=f"ts-{i}",
                )
                res[i] = "ok"
            except BaseException as exc:  # noqa: BLE001
                res[i] = type(exc).__name__

        threads = [
            threading.Thread(target=writer, args=(f"p250d{i}", i)) for i in range(8)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
            assert not t.is_alive(), "控组写者超时仍活着"
        assert res == {i: "ok" for i in range(8)}, res
        for i in range(8):
            rec = sched_autonomy.read_pending_record(sdir, f"p250d{i}")
            assert rec == {
                "task_id": f"p250d{i}",
                "thread_id": f"x{i}",
                "save_path": "/vault/Inbox/x.md",
                "autonomy": "proxy",
                "names": f"tool{i}",
                "ts": f"ts-{i}",
            }, (i, rec)


def test_injected_failure_only_removes_own_staging(monkeypatch):
    """RC1 注入失败：某写者 fsync 注入失败只清自己的 staging，不得拖垮/清除他写者已就绪的 staging。

    #328 确定性改造（windows CI flaky 根因，详见模块 docstring）：旧版 w-ok 的
    replace 钩子内 `assert ev_wfail_written.wait(15)` 等待 wfail 的*进度事件*——
    wfail 若在注入点之前遭遇环境瞬态（staging open/write 被瞬态共享窗打击）或
    负载延迟 >15s，该断言超时抛 AssertionError，被 write_pending_record 的宽
    `except Exception` 洗成 PendingRecordError，产出「两个写者都
    PendingRecordError」的假象（像失败注入泄漏，实为测试自身超时）。新序列
    （全部事件定序，无进度赌命）：
      1. w-ok 写 staging → 真实 fsync → 到达 replace 门：置 ev_ok_gated，只等
         ev_release_go（主线程 finally 必 set；60s 死锁兜底抛 _HarnessTimeout 哨兵）；
      2. 主线程见 ev_ok_gated 后启动 wfail：staging 写 → fsync 注入必炸（线程名
         定死，与 w-ok 进度无关）→ 自清理 → PendingRecordError；join(30) 返回 =
         失败与自清理已确定完成（显式屏障，即「注入生效 → 对端确认 → 才放行」）；
      3. 主线程置 ev_release_go 放行 w-ok：real_replace 带 Windows 瞬态共享窗
         有界重试（杀软/读者句柄竞争不再伪装成产品失败）→ w-ok 必须 ok。
    锚不变：仅移除自己的 staging（w-ok 完成 + 终态记录 = w-ok + 零残留 + 读者零损坏）；
    #250 回归（staging 改回 PID 共享被 wfail 误清）仍确定性捕获——w-ok 的 replace
    将遇 FileNotFoundError（winerror=2 非瞬态、不重试）→ res["w-ok"] != "ok" 显式失败。
    """
    base = _new_base()
    sdir = base / "schedules"
    task = "p250f"
    sched_autonomy.write_pending_record(sdir, task, "seed-tid", "/vault/Inbox/x.md", "proxy", names="seed")

    ev_ok_gated = threading.Event()
    ev_release_go = threading.Event()
    # 钩子在 patch 前捕获真实 os.fsync / os.replace（工厂闭包持有）。
    monkeypatch.setattr(os, "fsync", _make_failing_fsync(os.fsync))
    monkeypatch.setattr(os, "replace", _make_gating_replace(os.replace, ev_ok_gated, ev_release_go))

    stop = threading.Event()
    bad_reads: list[str] = []
    readers = _start_readers(sdir, task, stop, bad_reads)
    res: dict[str, str] = {}
    run_write = _make_run_write(sdir, task, res)

    t_ok = threading.Thread(target=run_write, args=("w-ok", "t-ok", "wok", "ts-ok"), name="w-ok")
    t_fail = threading.Thread(target=run_write, args=("wfail", "t-fail", "wfail", "ts-fail"), name="wfail")
    t_ok.start()
    try:
        # 定序 1：w-ok 必须到达 replace 门（staging 就绪）；提前结束 = 环境瞬态，
        # 带 res 快速失败。
        assert _wait_for(lambda: _ok_reached_gate_or_done(ev_ok_gated, res), 20), (
            f"w-ok 既未到达 replace 门也未结束（res={res}）"
        )
        assert ev_ok_gated.is_set(), f"w-ok 写者提前结束（环境瞬态?）res={res}"

        # 定序 2（显式屏障）：wfail 全程由 join 定序——join 返回时注入失败与
        # 自清理已确定完成，不依赖任何进度事件。
        t_fail.start()
        t_fail.join(30)
        assert not t_fail.is_alive(), "wfail 写者超时仍活着"
        assert res.get("wfail") == "PendingRecordError", f"wfail 应显式失败: {res}"

        # 定序 3：放行 w-ok（wfail 已终态，其自清理不得触碰 w-ok 的独占 staging）。
        ev_release_go.set()
        t_ok.join(30)
        assert not t_ok.is_alive(), "w-ok 释放后仍未完成"
    finally:
        # 任何断言失败都不得把 worker 留成孤儿线程挂满兜底超时。
        ev_release_go.set()
        _join_if_alive(t_fail, 10)
        _join_if_alive(t_ok, 10)

    assert not any(v == "HARNESS_TIMEOUT" for v in res.values()), (
        f"钩子死锁兜底触发（测试自身故障，非产品行为）: {res}"
    )
    stop.set()
    for r in readers:
        r.join(15)

    # #250 锚：失败写者只清自己的 staging；修复前共享 tmp 被 wfail 的 except 清掉 → w-ok 假失败
    assert res.get("w-ok") == "ok", res
    rec = sched_autonomy.read_pending_record(sdir, task)
    assert rec == {
        "task_id": task, "thread_id": "t-ok", "save_path": "/vault/Inbox/x.md",
        "autonomy": "proxy", "names": "wok", "ts": "ts-ok",
    }, rec
    leftover = [x.name for x in sdir.iterdir()]
    assert not any(".tmp-" in n for n in leftover), leftover
    assert [b for b in bad_reads if b != "unreadable"] == [], bad_reads


def test_dispose_busy_rejects_and_cross_task_parallel():
    """RC2：dispose_pending 必须持有与 _run_task 同源的 per-job 锁；
    busy=明确拒绝（不假成功、不排队）；不同任务可并行；任务结束后正常终结。"""
    base = _new_base()
    cfg = make_fake_config(base)
    sdir = Path(cfg.schedules_dir)
    for t in ("p250a", "p250b"):
        sched_autonomy.write_pending_record(sdir, t, f"sched-{t}", "vault:Inbox/", "strict", names="execute")

    assert scheduler.acquire_job_lock(sdir, "p250a") is True  # 模拟 _run_task 在跑
    try:
        msg_a = scheduler.dispose_pending(None, cfg, "p250a", "reject")
        assert "busy" in msg_a, msg_a  # #250 锚：修复前直接 _dispose_terminate = 假成功
        assert sched_autonomy.read_pending_record(sdir, "p250a") is not None
        assert sched_autonomy.read_runs(sdir, "p250a") == []

        # 跨任务控组：p250b 未上锁 → 可处置（前后都过）
        msg_b = scheduler.dispose_pending(None, cfg, "p250b", "reject")
        assert "拒绝终结" in msg_b, msg_b
        assert sched_autonomy.read_pending_record(sdir, "p250b") is None
        runs_b = sched_autonomy.read_runs(sdir, "p250b")
        assert len(runs_b) == 1 and runs_b[0].get("status") == "skipped", runs_b
    finally:
        scheduler.release_job_lock(sdir, "p250a")

    # 生命周期补全：任务结束后 reject 可正常终结
    msg_a2 = scheduler.dispose_pending(None, cfg, "p250a", "reject")
    assert "拒绝终结" in msg_a2, msg_a2
    assert sched_autonomy.read_pending_record(sdir, "p250a") is None
    runs_a = sched_autonomy.read_runs(sdir, "p250a")
    assert len(runs_a) == 1 and runs_a[0].get("status") == "skipped", runs_a


def test_single_consumer_approve_approve():
    """RC3：同一 pending 两个并发 approve——恰好一个消费（invoke+提交一次），另一个 busy。"""
    base = _new_base()
    cfg = make_fake_config(base)
    sdir = Path(cfg.schedules_dir)
    sched_autonomy.write_pending_record(sdir, "p250e", "sched-p250e", "vault:Inbox/", "strict", names="execute")
    gate = threading.Event()
    agent = GatedAgent(gate, states={"sched-p250e": _snap(("execute",))})
    msgs: dict[str, str] = {}

    def worker(key: str):
        msgs[key] = scheduler.dispose_pending(agent, cfg, "p250e", "approve")

    t1 = threading.Thread(target=worker, args=("t1",))
    t1.start()
    assert _wait_for(lambda: len(agent.calls) == 1, 20), "无调用者进入 resume invoke"
    t2 = threading.Thread(target=worker, args=("t2",))
    t2.start()
    gate.set()
    t1.join(30)
    t2.join(30)
    assert not t1.is_alive() and not t2.is_alive()

    assert len(agent.calls) == 1, "单消费者被破坏：两次 resume invoke"
    busy = sum(1 for m in msgs.values() if "busy" in m)
    assert busy == 1, msgs
    ok_rows = [r for r in sched_autonomy.read_runs(sdir, "p250e") if r.get("status") == "ok"]
    assert len(ok_rows) == 1, ok_rows
    assert sched_autonomy.read_pending_record(sdir, "p250e") is None


def test_single_consumer_approve_vs_reject():
    """RC3：approve（恢复）vs reject（终结）竞争同一 pending——锁持有者恰好提交一次终态，另一个 busy。"""
    base = _new_base()
    cfg = make_fake_config(base)
    sdir = Path(cfg.schedules_dir)
    sched_autonomy.write_pending_record(sdir, "p250g", "sched-p250g", "vault:Inbox/", "strict", names="execute")
    gate = threading.Event()
    agent = GatedAgent(gate, states={"sched-p250g": _snap(("execute",))})
    msgs: dict[str, str] = {}

    def do_approve():
        msgs["approve"] = scheduler.dispose_pending(agent, cfg, "p250g", "approve")

    def do_reject():
        msgs["reject"] = scheduler.dispose_pending(None, cfg, "p250g", "reject")

    t1 = threading.Thread(target=do_approve)
    t1.start()
    assert _wait_for(lambda: len(agent.calls) == 1, 20), "approve 未进入 resume invoke"
    t2 = threading.Thread(target=do_reject)
    t2.start()
    gate.set()
    t1.join(30)
    t2.join(30)
    assert not t1.is_alive() and not t2.is_alive()

    rows = sched_autonomy.read_runs(sdir, "p250g")
    assert len(rows) == 1, f"双终态行（修复前 approve 与 reject 各自提交）: {rows}"
    assert rows[0].get("status") == "ok", rows  # approve 确定性先持锁（_wait_for 定序）
    assert "busy" in msgs.get("reject", ""), msgs
    assert "审批恢复成功" in msgs.get("approve", ""), msgs
    assert sched_autonomy.read_pending_record(sdir, "p250g") is None


def test_release_window_no_double_hold(monkeypatch):
    """RC4a 复现（先复现不预设）：release 若先放进程锁早于目录清理，第二获取者可进入
    双持有窗（进程锁+目录锁双持）。复现不出（修复前即过）→ 只记报告、不改 release_job_lock。"""
    base = _new_base()
    sdir = base / "schedules"
    task = "p250r"
    ev_blocked = threading.Event()
    ev_go = threading.Event()
    state = {"acquired": None}
    real_read_text = Path.read_text

    def fake_read_text(self, encoding=None, errors=None):
        if threading.current_thread().name == "p250-owner" and task in str(self) and str(self).endswith("pid"):
            ev_blocked.set()
            ev_go.wait(20)
        return real_read_text(self, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", fake_read_text)

    def owner_thread():
        state["acquired"] = scheduler.acquire_job_lock(sdir, task)
        scheduler.release_job_lock(sdir, task)

    t = threading.Thread(target=owner_thread, name="p250-owner")
    t.start()
    held_main = False
    try:
        assert _wait_for(lambda: state["acquired"] is not None, 20)
        assert ev_blocked.wait(20), "release 未到达目录清理读步（复现失败）"
        # 此刻目录锁仍在：若 owner 已放进程锁 → 主线程可双持（进程锁+目录锁）= 双持有窗
        held_main = scheduler.acquire_job_lock(sdir, task)
    finally:
        ev_go.set()
        t.join(30)
        assert not t.is_alive()
        if held_main:
            scheduler.release_job_lock(sdir, task)
    assert state["acquired"] is True
    # #250 锚：修复前 release 先放进程锁 → 主线程双持（RED）；修复后目录先清 → 拒（GREEN）
    assert held_main is False, "release 窗双持有：目录锁未清但进程锁已放，第二获取者双持"


_CHILD_SCRIPT = """
import sys, time
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from src import scheduler

task = sys.argv[2]
sdir = Path(sys.argv[3])
hold, release, verdict = Path(sys.argv[4]), Path(sys.argv[5]), Path(sys.argv[6])
ok = scheduler.acquire_job_lock(sdir, task)
verdict.write_text(f"acquired {ok}", encoding="utf-8")
if ok:
    hold.write_text("1", encoding="utf-8")
    deadline = time.time() + 45
    while not release.exists() and time.time() < deadline:
        time.sleep(0.05)
    scheduler.release_job_lock(sdir, task)
"""


def test_stale_takeover_refreshes_mtime():
    """RC4b 跨进程复现（先复现不预设）：两进程对同一陈旧目录先后都判「陈旧」双接管
    （修复前接管不刷 mtime）。复现不出 → 只记报告、不改 acquire 接管路径。"""
    root = Path(__file__).resolve().parents[1]
    base = _new_base()
    sdir = base / "schedules"
    task = "p250x"

    killer = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    killer.kill()
    killer.wait(10)
    dead = str(killer.pid)
    lock_dir = sdir / f".lock-{task}"
    lock_dir.mkdir(parents=True)
    (lock_dir / "pid").write_text(dead, encoding="utf-8")
    old = time.time() - 3 * 3600
    os.utime(lock_dir, (old, old))

    def spawn(hold, release, verdict):
        return subprocess.Popen(
            [sys.executable, "-c", _CHILD_SCRIPT, str(root), task, str(sdir),
             str(hold), str(release), str(verdict)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    h1, r1, v1 = base / "h1", base / "r1", base / "v1"
    h2, r2, v2 = base / "h2", base / "r2", base / "v2"
    p1 = spawn(h1, r1, v1)
    assert _wait_for(lambda: h1.exists(), 45), "P1 未成功接管死锁（控组）"
    p2 = spawn(h2, r2, v2)
    assert _wait_for(lambda: v2.exists(), 45), "P2 判决未落盘"
    try:
        r1.touch()
        r2.touch()
        p1.wait(60)
        p2.wait(60)
    finally:
        for proc in (p1, p2):
            if proc.poll() is None:
                proc.kill()
    assert v1.read_text(encoding="utf-8") == "acquired True", "死锁接管控组"
    # #250 锚：P2 必须看到 P1 接管后的目录为 fresh 而拒（修复前接管不刷 mtime → 双接管 RED）
    assert v2.read_text(encoding="utf-8") == "acquired False", "陈旧接管不刷 mtime：P2 双接管"
