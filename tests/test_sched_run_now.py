"""工单 05（#154，#149 子任务）测试：立即运行 run_task_now 与 cron 同一执行 kernel 与审计。

Seams：
- src.scheduler.run_task_now：daemon 线程（name=javis-now-{id}）+ _run_task kernel
  + on_done 回调；kernel 失败 re-raise 在线程内吞掉，调用侧不炸
- 成功路径：save_path .md 产物 + runs.jsonl ok 行（12 键 RUN_KEYS schema）
- 失败路径：.error.md（含 traceback）+ runs failed 行（error）+ on_done(False)
- kernel 委托：monkeypatch src.scheduler._run_task → 同引用对象原样透传

纪律：全部自建目录（不用 tmp_path——本机 pytest 基 temp 目录 WinError 5
中毒，见 AGENTS.md 已知问题），目录名带 pid + 纳秒时戳避免同机并发撞名。
"""
import os
import shutil
import tempfile
import time
from pathlib import Path

import pytest

from src import sched_autonomy, scheduler
from tests.conftest import make_fake_config

# ---------------------------------------------------------------- 自建基目录

_BASES: list[Path] = []


def _new_base() -> Path:
    base = Path(tempfile.gettempdir()) / f"jarvis_sched_run_now_{os.getpid()}_{time.time_ns()}"
    base.mkdir(parents=True)
    (base / "schedules").mkdir()
    _BASES.append(base)
    return base


@pytest.fixture(autouse=True)
def _cleanup_bases():
    yield
    for base in _BASES:
        shutil.rmtree(base, ignore_errors=True)
    _BASES.clear()


# ---------------------------------------------------------------- 测试替身


class FakeAgent:
    """invoke 返回单条 ai 消息 → 成功路径写 save_path .md。"""

    def invoke(self, input, config=None):  # noqa: ANN001, A002
        return {"messages": [type("M", (), {"type": "ai", "content": "即时正文"})()]}


class BoomAgent:
    """invoke 抛错 → 失败路径（.error.md + runs failed 行 + on_done(False)）。"""

    def invoke(self, input, config=None):  # noqa: ANN001, A002
        raise RuntimeError("网络失败")


# ---------------------------------------------------------------- 测试


def test_run_task_now_success_same_audit_path(monkeypatch):
    base = _new_base()
    cfg = make_fake_config(base)
    monkeypatch.setattr(scheduler, "project_root", lambda: base / "pr")
    task = {"id": "now1", "task": "即时任务", "save_path": "vault:Inbox/"}
    done: list = []
    th = scheduler.run_task_now(
        FakeAgent(), cfg, task, on_done=lambda t, ok, d: done.append((ok, d))
    )
    th.join(timeout=10)
    assert not th.is_alive()
    assert th.name == "javis-now-now1"
    # 成功产物 + 审计行（与 cron tick 同一 kernel 路径）
    files = list((cfg.vault_path / "Inbox").glob("now1-*.md"))
    assert len(files) == 1
    assert "即时正文" in files[0].read_text(encoding="utf-8")
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "now1")
    assert len(rows) == 1
    assert rows[0]["status"] == "ok"
    assert list(rows[0].keys()) == list(sched_autonomy.RUN_KEYS)
    assert done and done[0][0] is True
    assert done[0][1] == str(files[0])


def test_run_task_now_failure_audited_and_swallowed(monkeypatch):
    base = _new_base()
    cfg = make_fake_config(base)
    monkeypatch.setattr(scheduler, "RUN_RETRY_DELAY_S", 0)  # 工单 06：失败重试不睡眠
    monkeypatch.setattr(scheduler, "project_root", lambda: base / "pr")
    task = {"id": "now2", "task": "即时任务", "save_path": "vault:Inbox/"}
    done: list = []
    th = scheduler.run_task_now(
        BoomAgent(), cfg, task, on_done=lambda t, ok, d: done.append((ok, d))
    )
    th.join(timeout=10)
    assert not th.is_alive()  # kernel re-raise 被吞，线程干净结束
    errs = list((cfg.vault_path / "Inbox").glob("now2-*.error.md"))
    assert len(errs) == 1
    assert "网络失败" in errs[0].read_text(encoding="utf-8")
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "now2")
    assert len(rows) == 1
    assert rows[0]["status"] == "failed"
    assert "网络失败" in rows[0]["error"]
    assert done and done[0][0] is False
    assert done[0][1] == str(errs[0])


def test_run_task_now_delegates_to_kernel(monkeypatch):
    base = _new_base()
    cfg = make_fake_config(base)
    agent, task = FakeAgent(), {"id": "k1", "task": "x", "save_path": "vault:Inbox/"}
    captured = {}

    def _fake_kernel(agent_in, config_in, task_in, on_done=None):
        captured["agent"] = agent_in
        captured["config"] = config_in
        captured["task"] = task_in
        captured["on_done"] = on_done

    monkeypatch.setattr(scheduler, "_run_task", _fake_kernel)
    th = scheduler.run_task_now(agent, cfg, task)
    th.join(timeout=10)
    assert not th.is_alive()
    # 同一执行路径：同引用 agent/config/task 透传给 kernel，不另造通道
    assert captured["agent"] is agent
    assert captured["config"] is cfg
    assert captured["task"] is task
    assert captured["on_done"] is None
