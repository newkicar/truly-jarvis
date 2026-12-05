"""工单 01 — GuiPresenter：worker→主线程事件契约 + 回合门 + 取消 + FIFO 重投。

offscreen Qt + fake run_agent_turn（monkeypatch streaming 层）——不碰真实模型。
"""
import os
import threading
import time
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from src import streaming
from src.gui.events import UiBridge


@pytest.fixture()
def bridge(qapp) -> UiBridge:
    return UiBridge()


def _fake_runtime():
    """lightweight runtime stub（回合 worker 只用 agent/config/permission_state；
    session_registry 需要真 project_root → 建个 home 目录；gate 供定时门控测试）。"""
    from tests.gui_fakes import new_home

    home = new_home()
    cfg = SimpleNamespace(
        project_root=home,
        execution_max_steps=200,
        model_image_input="auto",
        mcps={},
        vault_path=None,
        memory_dir=home / ".jarvis" / "memory",
        schedules_dir=home / "schedules",
        # 工单 12：doctor 报告读取的 LLM/rag/checkpoint 字段（fake 兜底值）
        api_key="sk-fake",
        base_url="https://fake.example/v1",
        model_id="fake-model",
        rag_ollama_base_url="http://localhost:11434",
        rag_embed_model="bge-small-zh-v1.5",
        checkpoint_db=home / ".jarvis" / "checkpoints" / "checkpoints.sqlite",
    )
    rt = SimpleNamespace(agent=None, config=cfg, permission_state={}, model_label="fake")
    rt.mcp_tool_count = 0
    from src.gui.runtime import SchedulerGate

    rt.gate = SchedulerGate(rt, enabled=False)
    rt._home = home
    return rt


def wait_until(cond, timeout: float = 5.0) -> bool:

    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def test_turn_worker_emits_event_contract(bridge, qapp, monkeypatch):
    from src.gui.runtime import GuiPresenter

    rt = _fake_runtime()
    p = GuiPresenter(rt, bridge)
    seen = {"deltas": [], "tool": [], "turn_done": [], "turn_started": []}
    monkeypatch.setattr(
        streaming,
        "run_agent_turn",
        lambda agent, tid, user_input, **kw: (
            kw["callbacks"]["on_message_delta"]("部分回答"),
            kw["callbacks"]["on_message_delta"]("（完）"),
            kw["callbacks"]["on_tool_call"]("execute", "{'command': 'x'}", False, "ok", 0),
            streaming.TurnOutcome(True, "complete", 1, None),
        )[3],
    )
    bridge.message_delta.connect(lambda tid, d: seen["deltas"].append((tid, d)))
    bridge.tool_call.connect(lambda tid, n, a, e, o, dp: seen["tool"].append((tid, n, a, e, o, dp)))
    bridge.turn_started.connect(lambda tid: seen["turn_started"].append(tid))
    bridge.turn_done.connect(lambda tid, ok: seen["turn_done"].append((tid, ok)))

    assert p.start_turn("t1", "你好") == "started"
    assert wait_until(lambda: seen["turn_done"])

    assert ("t1", "部分回答") in seen["deltas"]
    assert ("t1", "（完）") in seen["deltas"]
    assert ("t1", "execute", "{'command': 'x'}", False, "ok", 0) in seen["tool"]
    assert seen["turn_started"] == ["t1"]
    assert seen["turn_done"] == [("t1", True)]


def test_queueing_and_fifo_replay(bridge, qapp, monkeypatch):
    from src.gui.runtime import GuiPresenter

    rt = _fake_runtime()
    p = GuiPresenter(rt, bridge)
    calls: list[str] = []
    release = threading.Event()

    def fake_run(agent, tid, user_input, **kw):
        calls.append(str(user_input))
        if len(calls) == 1:
            release.wait(timeout=5.0)
        return streaming.TurnOutcome(True, "complete", 1, None)

    monkeypatch.setattr(streaming, "run_agent_turn", fake_run)
    assert p.start_turn("t1", "m1") == "started"
    assert p.start_turn("t1", "m2") == "queued"
    assert p.start_turn("t1", "m3") == "queued"
    assert p.gate.queued_count("t1") == 2
    release.set()
    assert wait_until(lambda: len(calls) == 3 and not p.gate.is_running("t1"))
    assert calls == ["m1", "m2", "m3"]  # FIFO 顺序重投
    assert p.gate.queued_count("t1") == 0


def test_cancel_sets_gate_flag(bridge, qapp, monkeypatch):
    from src.gui.runtime import GuiPresenter

    rt = _fake_runtime()
    p = GuiPresenter(rt, bridge)

    def fake_run(agent, tid, user_input, **kw):
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and not kw["is_cancelled"]():
            time.sleep(0.01)
        return streaming.TurnOutcome(False, "cancel", 0, None)

    monkeypatch.setattr(streaming, "run_agent_turn", fake_run)
    p.start_turn("t1", "x")
    p.cancel("t1")
    assert p.gate.is_cancelled("t1")
    assert wait_until(lambda: not p.gate.is_running("t1"), timeout=8.0)


def test_default_ask_rejects_and_notifies(bridge, qapp, monkeypatch):
    from src.gui.runtime import GuiPresenter

    p = GuiPresenter(_fake_runtime(), bridge)
    inv = SimpleNamespace(name="execute", args={"command": "x"}, path=None)
    notes: list[str] = []
    bridge.notify.connect(lambda s, t="": notes.append(s))
    result = p._default_ask(inv, "t9")
    assert result == {"decision": "reject"}
    qapp.processEvents()
    assert any("需审批" in n for n in notes)


def test_thread_isolation(bridge, qapp, monkeypatch):
    """跨 thread 并行：a 在跑时 b 可立即进回合。"""
    from src.gui.runtime import GuiPresenter

    rt = _fake_runtime()
    p = GuiPresenter(rt, bridge)
    calls: list[str] = []
    release = threading.Event()

    def fake_run(agent, tid, user_input, **kw):
        calls.append(tid)
        release.wait(timeout=5.0)
        return streaming.TurnOutcome(True, "complete", 1, None)

    monkeypatch.setattr(streaming, "run_agent_turn", fake_run)
    assert p.start_turn("a", "x") == "started"
    assert p.start_turn("b", "y") == "started"  # 不同 thread 不排队
    release.set()
    assert wait_until(lambda: not p.gate.is_running("a") and not p.gate.is_running("b"))
    assert set(calls) == {"a", "b"}


# ---------------------------------------------------------------- 侧边会话（side-chat 工单 03）
def test_open_side_renames_registry_and_emits(bridge, qapp, monkeypatch):
    import src.commands as commands_mod
    from src.gui.runtime import GuiPresenter

    p = GuiPresenter(_fake_runtime(), bridge)
    emitted = []
    p.bridge.refresh_sessions.connect(lambda: emitted.append(1))
    p.session_registry.rename("t-1", "主线", ai_generated=False)

    monkeypatch.setattr(commands_mod, "open_side", lambda agent, tid, state: ("已开", "t-2"))
    note, new = p.open_side("t-1")
    assert new == "t-2"
    assert p.session_registry.get("t-2")["title"] == "主线-side"
    assert len(emitted) == 1

    monkeypatch.setattr(
        commands_mod, "open_side",
        lambda agent, tid, state: ("空会话无法开侧边会话", None),
    )
    note, new = p.open_side("t-9")
    assert new == ""
    assert p.session_registry.get("t-9") is None
    assert len(emitted) == 1


def test_close_side_always_deletes(bridge, qapp):
    """close = 删除（关了就没了）：side 会话必离注册表 + 发 refresh_sessions。"""
    from src import permissions
    from src.gui.runtime import GuiPresenter

    p = GuiPresenter(_fake_runtime(), bridge)
    rt = p.runtime

    emitted = []
    p.bridge.refresh_sessions.connect(lambda: emitted.append(1))
    p.session_registry.rename("t-1", "主线", ai_generated=False)
    p.session_registry.rename("t-2", "主线-side", ai_generated=False)

    permissions.side_open(rt.permission_state, "t-2", "t-1")
    assert p.is_side("t-2") is True
    assert p.is_side("t-1") is False
    assert p.side_parent("t-2") == "t-1"
    assert p.side_parent("t-1") == ""

    # 真内核（agent=None，delete_session 无 checkpointer 提前返回），side 会话离注册表
    note, parent = p.close_side("t-2")
    assert parent == "t-1"
    assert "已删除 side 会话" in note
    assert p.session_registry.get("t-2") is None
    assert p.is_side("t-2") is False
    assert len(emitted) == 1

    # 非 side 会话：内核拒绝，注册表不动
    p.session_registry.rename("t-7", "主线2", ai_generated=False)
    note, parent = p.close_side("t-7")
    assert parent == ""
    assert "当前不在 side 会话" in note
    assert p.session_registry.get("t-7") is not None
    assert len(emitted) == 1

# ---------------------------------------------------------------- 侧边会话 worker 门控（#94②③ → #107②）
def test_submit_side_open_proceeds_during_running_turn(bridge, qapp, monkeypatch):
    """#107② 回合中 /side 不再快拒：内核可达（_get_lock(tid) 串行化），
    成功 → switch_session(新 tid) + 注册表改名。"""
    import src.commands as commands_mod
    from src.gui.runtime import GuiPresenter

    p = GuiPresenter(_fake_runtime(), bridge)
    p.session_registry.rename("t1", "主线", ai_generated=False)
    calls = []

    def fake_open(a, t, s):
        calls.append(t)
        return ("已开 side 会话 side-x", "side-x")

    monkeypatch.setattr(commands_mod, "open_side", fake_open)
    sw = []
    bridge.switch_session.connect(lambda n, x: sw.append(n))
    assert p.gate.try_start("t1", "回合中") == "started"
    try:
        p.submit_side_open("t1")
        assert wait_until(lambda: calls == ["t1"] and sw == ["side-x"])
        assert p.session_registry.get("side-x")["title"] == "主线-side"
    finally:
        p.gate.finish("t1")
