"""#149 工单 06（#155）测试：定时任务五项可靠性兜底。

Seams（src.scheduler）：
- 瞬时失败重试：MAX_RUN_ATTEMPTS=2（首跑+重试 1 次）；RUN_RETRY_DELAY_S
  monkeypatch 为 0；HitlInterruptError 不重试；失败结算 .error.md + runs
  failed + on_done + re-raise
- 跨进程 per-job 锁：.lock-{id}/pid 目录锁两级（进程内 Lock 去重 + 目录锁）；
  他人新锁 → kernel 跳过（on_done「已被其他进程/线程执行，跳过本次执行」）；
  陈旧锁（mtime 回拨 3h > JOB_LOCK_STALE_S 2h）→ 写自己 pid 接管；
  release 不删他人目录
- catch-up 补跑：missed_fire_times 窗口递推（坏 cron → []）；catch_up_due
  三态；plan_catch_ups 只列 enabled+due；run_catch_ups 线程 + .catched 标记
  + 二次调用 0；空闲门不过 → 放弃（on_done「放弃」，不标记不跑）
- 一次性 at：parse_at 五态；register_at_jobs 未来注册 / 过期跳过；
  archive_at_task 文件 enabled=false + 活 job 移除 + dict 同步；
  _idle_gated_run 跑完 at 任务自动归档
- 空闲门控：_idle_gated_run 门 False 放弃 / 门 True 正常执行

纪律：全部自建基目录（pid + 纳秒时戳，不用 tmp_path）；用例间 task id
各异，防 _PROC_JOB_LOCKS 进程内锁池互撞（threading.Lock 不可重入）。
"""
import json
import os
import shutil
import tempfile
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.base import SchedulerNotRunningError

from src import sched_autonomy, sched_idle, scheduler
from tests.conftest import make_fake_config

# ---------------------------------------------------------------- 自建基目录

_BASES: list[Path] = []


def _new_base() -> Path:
    base = Path(tempfile.gettempdir()) / f"jarvis_sched_reliability_{os.getpid()}_{time.time_ns()}"
    base.mkdir(parents=True)
    (base / "schedules").mkdir()
    _BASES.append(base)
    return base


def _write_task(base: Path, task_id: str, **extra) -> dict:
    data = {
        "id": task_id,
        "task": f"测试任务 {task_id}",
        "cron": "0 8 * * *",
        "save_path": "vault:Inbox/",
        "enabled": True,
    }
    data.update(extra)
    (base / "schedules" / f"{task_id}.json").write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8"
    )
    return data


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    monkeypatch.setattr(scheduler, "RUN_RETRY_DELAY_S", 0)
    sched_idle._reset_default()
    yield
    for base in _BASES:
        shutil.rmtree(base, ignore_errors=True)
    _BASES.clear()


# ---------------------------------------------------------------- 测试替身


class RetryAgent:
    """前 N 次 invoke 抛瞬时错，之后成功；记 calls。"""

    def __init__(self, fails: int) -> None:
        self.fails = fails
        self.calls = 0

    def invoke(self, input, config=None):  # noqa: ANN001, A002
        self.calls += 1
        if self.calls <= self.fails:
            raise RuntimeError(f"瞬时失败 #{self.calls}")
        return {"messages": [SimpleNamespace(type="ai", content=f"成功 #{self.calls}")]}


class HitlAgent:
    """invoke 返回 HITL 中断且无 permission_state 属性 → strict 地板 raise。"""

    def __init__(self) -> None:
        self.calls = 0

    def invoke(self, input, config=None):  # noqa: ANN001, A002
        self.calls += 1
        return {
            "__interrupt__": (
                SimpleNamespace(
                    value={"action_requests": [{"name": "execute", "args": {"command": "x"}}]}
                )
                for _ in range(1)
            ),
            "messages": [],
        }


def _task_config(base: Path, monkeypatch):
    monkeypatch.setattr(scheduler, "project_root", lambda: base / "pr")
    return make_fake_config(base)


# ---------------------------------------------------------------- 瞬时失败重试


def test_transient_failure_retried_once(monkeypatch):
    base = _new_base()
    cfg = _task_config(base, monkeypatch)
    agent = RetryAgent(fails=1)
    task = {"id": "R1", "task": "x", "save_path": "vault:Inbox/"}
    done: list = []
    scheduler._run_task(agent, cfg, task, on_done=lambda t, ok, d: done.append((ok, d)))
    assert agent.calls == 2
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "R1")
    assert len(rows) == 1 and rows[0]["status"] == "ok"
    assert done and done[0][0] is True


def test_persistent_failure_single_retry_settled(monkeypatch):
    base = _new_base()
    cfg = _task_config(base, monkeypatch)
    agent = RetryAgent(fails=99)
    task = {"id": "R2", "task": "x", "save_path": "vault:Inbox/"}
    done: list = []
    with pytest.raises(RuntimeError, match="瞬时失败 #2"):
        scheduler._run_task(agent, cfg, task, on_done=lambda t, ok, d: done.append((ok, d)))
    assert agent.calls == 2  # 首跑 + 1 次重试后结算
    errors = list((cfg.vault_path / "Inbox").glob("R2-*.error.md"))
    assert len(errors) == 1
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "R2")
    assert len(rows) == 1 and rows[0]["status"] == "failed"
    assert "瞬时失败 #2" in rows[0]["error"]
    assert len(done) == 1 and done[0][0] is False


def test_hitl_interrupt_not_retried(monkeypatch):
    base = _new_base()
    cfg = _task_config(base, monkeypatch)
    agent = HitlAgent()
    task = {"id": "R3", "task": "x", "save_path": "vault:Inbox/"}
    done: list = []
    with pytest.raises(scheduler.HitlInterruptError):
        scheduler._run_task(agent, cfg, task, on_done=lambda t, ok, d: done.append((ok, d)))
    assert agent.calls == 1  # HITL 中断不重试
    assert len(list((cfg.vault_path / "Inbox").glob("R3-*.error.md"))) == 1
    assert len(done) == 1 and done[0][0] is False


# ---------------------------------------------------------------- 跨进程 per-job 锁


def test_job_lock_double_acquire():
    base = _new_base()
    d = base / "schedules"
    assert scheduler.acquire_job_lock(d, "L1") is True
    assert scheduler.acquire_job_lock(d, "L1") is False  # 进程内锁未释放
    scheduler.release_job_lock(d, "L1")
    assert scheduler.acquire_job_lock(d, "L1") is True
    scheduler.release_job_lock(d, "L1")
    assert not (d / ".lock-L1").exists()


def test_job_lock_foreign_fresh_refused():
    base = _new_base()
    d = base / "schedules"
    lock_dir = d / ".lock-L2"
    lock_dir.mkdir()
    (lock_dir / "pid").write_text("999999", encoding="utf-8")
    assert scheduler.acquire_job_lock(d, "L2") is False
    assert (lock_dir / "pid").read_text(encoding="utf-8") == "999999"  # 未被改写


def test_job_lock_stale_takeover():
    base = _new_base()
    d = base / "schedules"
    lock_dir = d / ".lock-L3"
    lock_dir.mkdir()
    (lock_dir / "pid").write_text("999999", encoding="utf-8")
    old = time.time() - 3 * 3600  # 超过 JOB_LOCK_STALE_S（2h）
    os.utime(lock_dir, (old, old))
    assert scheduler.acquire_job_lock(d, "L3") is True
    assert (lock_dir / "pid").read_text(encoding="utf-8") == str(os.getpid())
    scheduler.release_job_lock(d, "L3")


def test_job_lock_release_keeps_foreign():
    base = _new_base()
    d = base / "schedules"
    lock_dir = d / ".lock-L4"
    lock_dir.mkdir()
    (lock_dir / "pid").write_text("777777", encoding="utf-8")
    scheduler.release_job_lock(d, "L4")
    assert lock_dir.exists()  # owner 是他人 → 不动


def test_kernel_skips_on_foreign_lock(monkeypatch):
    base = _new_base()
    cfg = _task_config(base, monkeypatch)
    lock_dir = cfg.schedules_dir / ".lock-K1"
    lock_dir.mkdir()
    (lock_dir / "pid").write_text("999999", encoding="utf-8")
    agent = RetryAgent(fails=0)
    done: list = []
    task = {"id": "K1", "task": "x", "save_path": "vault:Inbox/"}
    scheduler._run_task(agent, cfg, task, on_done=lambda t, ok, d: done.append((ok, d)))
    assert agent.calls == 0
    assert done and done[0][0] is False
    assert done[0][1] == "已被其他进程/线程执行，跳过本次执行"
    assert sched_autonomy.read_runs(cfg.schedules_dir, "K1") == []
    assert list((cfg.vault_path / "Inbox").glob("K1-*")) == []


# ---------------------------------------------------------------- catch-up 补跑


def test_missed_fire_times_window():
    ref = datetime(2026, 1, 15, 12, 0)
    fires = scheduler.missed_fire_times("0 8 * * *", now=ref)
    assert fires == [datetime(2026, 1, 15, 8, 0)]
    assert all(f.tzinfo is None for f in fires)  # naive 本地时
    assert len(scheduler.missed_fire_times("0 8 * * *", now=ref, window_hours=36)) == 2
    assert scheduler.missed_fire_times("not a cron", now=ref) == []


def test_catch_up_due_three_states():
    base = _new_base()
    d = base / "schedules"
    task = {"id": "CD1", "cron": "0 8 * * *", "catch_up": True}
    ref = datetime(2026, 1, 15, 12, 0)
    assert scheduler.catch_up_due(d, task, now=ref) is True  # 无标记 = 需补
    scheduler.mark_catched(d, "CD1")
    assert scheduler.catch_up_due(d, task, now=ref) is False  # 标记新于全部到点
    task2 = {"id": "CD2", "cron": "0 8 * * *", "catch_up": False}
    assert scheduler.catch_up_due(d, task2, now=ref) is False


def test_plan_catch_ups_enabled_and_due_only():
    base = _new_base()
    _write_task(base, "PC1", catch_up=True)
    _write_task(base, "PC2", catch_up=True, enabled=False)
    cfg = make_fake_config(base)
    plan = scheduler.plan_catch_ups(cfg)
    assert [t["id"] for t in plan] == ["PC1"]  # disabled 被 loader 滤掉


def _wait(fn, timeout_s: float = 15.0, what: str = ""):
    deadline = time.time() + timeout_s
    while not fn():
        if time.time() > deadline:
            pytest.fail(f"等待超时：{what}")
        time.sleep(0.1)


def test_run_catch_ups_marks_and_skips_second(monkeypatch):
    base = _new_base()
    cfg = _task_config(base, monkeypatch)
    _write_task(base, "CU1", catch_up=True)
    agent = RetryAgent(fails=0)
    assert scheduler.run_catch_ups(agent, cfg) == 1
    marker = base / "schedules" / ".catched-CU1"
    _wait(lambda: sched_autonomy.read_runs(cfg.schedules_dir, "CU1"), what="runs.jsonl 未落地")
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "CU1")
    assert len(rows) == 1 and rows[0]["status"] == "ok"
    assert agent.calls == 1
    assert marker.exists()
    assert scheduler.run_catch_ups(agent, cfg) == 0  # 已标记 → 不再补


def test_run_catch_ups_gate_abandon(monkeypatch):
    base = _new_base()
    cfg = _task_config(base, monkeypatch)
    _write_task(base, "CU2", catch_up=True)
    agent = RetryAgent(fails=0)
    done: list = []
    monkeypatch.setattr(scheduler, "idle_gate_wait", lambda *a, **k: False)
    assert scheduler.run_catch_ups(agent, cfg, on_done=lambda t, ok, d: done.append((ok, d))) == 1
    _wait(lambda: done, what="on_done 放弃通知未落地")
    assert done[0][0] is False
    assert "放弃" in done[0][1]
    assert not (base / "schedules" / ".catched-CU2").exists()
    assert sched_autonomy.read_runs(cfg.schedules_dir, "CU2") == []
    assert agent.calls == 0


# ---------------------------------------------------------------- 一次性 at


def test_parse_at_five_states():
    assert scheduler.parse_at(None) is None
    assert scheduler.parse_at("") is None
    assert scheduler.parse_at("2027-01-01T08:00") == datetime(2027, 1, 1, 8, 0)
    naive_from_utc = datetime.fromisoformat("2027-01-01T00:00+00:00").astimezone().replace(tzinfo=None)
    assert scheduler.parse_at("2027-01-01T00:00Z") == naive_from_utc
    assert scheduler.parse_at("not-a-date") is None


def _fresh_scheduler() -> BackgroundScheduler:
    """未 start 的 BackgroundScheduler：add_job/get_job 可用。

    未 start 的调度器不允许 shutdown（抛 SchedulerNotRunningError），
    包一层 safe_shutdown 吞掉该异常，测试 finally 清理不炸。
    """
    sched = BackgroundScheduler()
    original = sched.shutdown

    def safe_shutdown(wait=True):
        try:
            original(wait=wait)
        except SchedulerNotRunningError:
            pass

    sched.shutdown = safe_shutdown
    return sched


def test_register_at_jobs_future_and_expired(monkeypatch):
    base = _new_base()
    cfg = make_fake_config(base)
    _write_task(base, "ATF1", at="2099-01-01T08:00:00")
    _write_task(base, "ATF2", at="2000-01-01T00:00:00")
    sched = _fresh_scheduler()
    try:
        lines = scheduler.register_at_jobs(sched, RetryAgent(0), cfg)
        assert len(lines) == 1
        assert lines[0].startswith("ATF1（一次性 ")
        assert "2099-01-01 08:00" in lines[0]
        assert sched.get_job("javis-at-ATF1") is not None
        assert sched.get_job("javis-at-ATF2") is None  # 过期 at 跳过
    finally:
        sched.shutdown(wait=False)


def test_archive_at_task_full_cycle(monkeypatch):
    base = _new_base()
    cfg = make_fake_config(base)
    task = _write_task(base, "ATA1", at="2099-01-01T08:00:00")
    sched = _fresh_scheduler()
    scheduler._LIVE_SCHEDULERS.add(sched)  # #290：WeakSet（旧 list.append 已废）
    try:
        assert scheduler.register_at_jobs(sched, RetryAgent(0), cfg)
        assert sched.get_job("javis-at-ATA1") is not None
        scheduler.archive_at_task(cfg, task)
        saved = json.loads((base / "schedules" / "ATA1.json").read_text(encoding="utf-8"))
        assert saved["enabled"] is False  # 文件归档
        assert task["enabled"] is False  # dict 同步
        assert sched.get_job("javis-at-ATA1") is None  # 活 job 移除
        assert scheduler.register_at_jobs(sched, RetryAgent(0), cfg) == []  # 不再注册
    finally:
        if sched in scheduler._LIVE_SCHEDULERS:
            scheduler._LIVE_SCHEDULERS.remove(sched)
        sched.shutdown(wait=False)


def test_idle_gated_run_abandoned():
    monkeypatched = pytest.MonkeyPatch()
    base = _new_base()
    cfg = _task_config(base, monkeypatched)
    monkeypatched.setattr(scheduler, "idle_gate_wait", lambda *a, **k: False)
    try:
        agent = RetryAgent(fails=0)
        done: list = []
        task = {"id": "G1", "task": "x", "save_path": "vault:Inbox/"}
        scheduler._idle_gated_run(agent, cfg, task, on_done=lambda t, ok, d: done.append((ok, d)))
        assert agent.calls == 0
        assert done and done[0][0] is False and "放弃" in done[0][1]
    finally:
        monkeypatched.undo()


def test_idle_gated_run_success():
    monkeypatched = pytest.MonkeyPatch()
    base = _new_base()
    cfg = _task_config(base, monkeypatched)
    monkeypatched.setattr(scheduler, "idle_gate_wait", lambda *a, **k: True)
    try:
        agent = RetryAgent(fails=0)
        done: list = []
        task = {"id": "G2", "task": "x", "save_path": "vault:Inbox/"}
        scheduler._idle_gated_run(agent, cfg, task, on_done=lambda t, ok, d: done.append((ok, d)))
        assert agent.calls == 1
        rows = sched_autonomy.read_runs(cfg.schedules_dir, "G2")
        assert len(rows) == 1 and rows[0]["status"] == "ok"
        assert done and done[0][0] is True
    finally:
        monkeypatched.undo()


def test_at_task_auto_archived_after_run():
    monkeypatched = pytest.MonkeyPatch()
    base = _new_base()
    cfg = _task_config(base, monkeypatched)
    monkeypatched.setattr(scheduler, "idle_gate_wait", lambda *a, **k: True)
    task = _write_task(base, "G3", at="2099-01-01T08:00:00")
    try:
        scheduler._idle_gated_run(RetryAgent(0), cfg, task)
        saved = json.loads((base / "schedules" / "G3.json").read_text(encoding="utf-8"))
        assert saved["enabled"] is False  # 跑完自动归档
        assert task["enabled"] is False
    finally:
        monkeypatched.undo()