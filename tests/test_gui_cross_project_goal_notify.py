"""Issue #170 — 跨项目 goal 完成 app 级 notify（GUI 层 seam，RED 先行）。

两个项目同开：项目 A 的 /goal 后台回合在项目 B 的窗口停留时收口（终态），
活动窗口 owner ≠ goal 所属项目 → 发一条 app 级 notify（空 tid，走主槽路由，
绕开 #43 的 per-thread _tid_owned 门），文案「{项目名} 的 goal 任务已完成，切回查看」。
owner == goal 项目 → 不发（正常 [目标续跑] 卡已展示，不重复）。

数据层与 goals.py 不在本票范围；本票只验 GuiPresenter._turn_worker 收口块的
emit seam（owner≠root 断言发、owner==root 断言不发）。offscreen Qt + fake
run_agent_turn，不碰真实模型；goals.json 落盘点自建目录（tmp_path WinError 5 纪律）。
"""
import os
import shutil
import time
import uuid
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from src import goals, streaming
from src.gui.events import UiBridge
from src.gui.presenter_wiring import wire_presenter
from src.gui.runtime import GuiPresenter
from tests.test_gui_presenter import _fake_runtime

MARK = "goal 任务已完成"
BASE = Path(__file__).resolve().parent.parent / ".scratch" / "gui-goal-notify-tmp"


def wait_until(cond, timeout: float = 8.0) -> bool:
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


@pytest.fixture()
def bridge(qapp) -> UiBridge:
    return UiBridge()


@pytest.fixture()
def goal_store(monkeypatch):
    """goal 存储重定向到 .scratch 隔离目录（纪律：不用 tmp_path）。"""
    base = str(BASE / uuid.uuid4().hex[:12])
    os.makedirs(base, exist_ok=True)
    target = Path(base) / "goals.json"
    monkeypatch.setattr(goals, "goals_path", lambda: target)
    yield target
    shutil.rmtree(base, ignore_errors=True)


def _empty_tid_goal_notifies(notifies):
    """空 tid 且含 MARK 的 app 级 goal notify（唯一应发的）。"""
    return [n for n in notifies if n[1] == "" and MARK in n[0]]


def _record_notifies(bridge):
    sink = []
    bridge.notify.connect(lambda t, tid: sink.append((t, tid)))
    return sink


def _fake_complete_chain(monkeypatch, tid):
    """续跑轮（[目标 开头）调 goal_complete 置终态 + 零工具 → 断链；原始轮 1 工具。"""
    calls = []

    def fake(agent, tid_, user_input, **kw):
        text = str(user_input)
        calls.append(text)
        if text.startswith("[目标"):
            goals.goal_complete(thread_id=tid, audit_evidence="CI 全绿")
            return streaming.TurnOutcome(True, "complete", 0, None)
        return streaming.TurnOutcome(True, "complete", 1, None)

    monkeypatch.setattr(streaming, "run_agent_turn", fake)
    return calls


def _fake_chain_stop(monkeypatch):
    """续跑轮（[目标 开头）零工具 → 断链（预算终态由 after_turn 后置标记）；原始轮 1 工具。"""
    calls = []

    def fake(agent, tid_, user_input, **kw):
        text = str(user_input)
        calls.append(text)
        if text.startswith("[目标"):
            return streaming.TurnOutcome(True, "complete", 0, None)
        return streaming.TurnOutcome(True, "complete", 1, None)

    monkeypatch.setattr(streaming, "run_agent_turn", fake)
    return calls


# ---------- A：owner ≠ goal 项目，complete 路径 → 恰一条 app 级 notify ----------
def test_cross_project_goal_complete_notifies(bridge, qapp, monkeypatch, goal_store):
    rt = _fake_runtime()
    p = GuiPresenter(rt, bridge)
    tid = "np-a"
    goals.goal_set(thread_id=tid, objective="修好 CI", max_turns=5)
    p.set_active_root_supplier(lambda: Path(rt.config.project_root).parent / "proj-B")
    p.set_project_name_supplier(lambda r: "SOP拆解demo")
    notifies = _record_notifies(bridge)
    calls = _fake_complete_chain(monkeypatch, tid)
    assert p.start_turn(tid, "原始任务") == "started"
    assert wait_until(lambda: len(calls) == 2 and not p.gate.is_running(tid))

    g = goals.goal_status(thread_id=tid)
    assert g is not None and g.status == goals.GOAL_COMPLETE
    goal_notifies = _empty_tid_goal_notifies(notifies)
    assert len(goal_notifies) == 1
    assert goal_notifies[0][0] == "SOP拆解demo 的 goal 任务已完成，切回查看"


# ---------- B：owner == goal 项目 → 不发（正常卡已展示，不重复） ----------
def test_same_project_goal_complete_no_notify(bridge, qapp, monkeypatch, goal_store):
    rt = _fake_runtime()
    p = GuiPresenter(rt, bridge)
    tid = "np-b"
    goals.goal_set(thread_id=tid, objective="修好 CI", max_turns=5)
    p.set_active_root_supplier(lambda: rt.config.project_root)
    p.set_project_name_supplier(lambda r: "本项目")
    notifies = _record_notifies(bridge)
    calls = _fake_complete_chain(monkeypatch, tid)
    assert p.start_turn(tid, "原始任务") == "started"
    assert wait_until(lambda: len(calls) == 2 and not p.gate.is_running(tid))

    assert goals.goal_status(thread_id=tid).status == goals.GOAL_COMPLETE
    assert _empty_tid_goal_notifies(notifies) == []


# ---------- C(i)：无 goal → 不发 ----------
def test_no_goal_no_notify(bridge, qapp, monkeypatch, goal_store):
    rt = _fake_runtime()
    p = GuiPresenter(rt, bridge)
    tid = "np-c1"
    p.set_active_root_supplier(lambda: Path(rt.config.project_root).parent / "proj-B")
    p.set_project_name_supplier(lambda r: "SOP拆解demo")
    notifies = _record_notifies(bridge)
    calls = _fake_chain_stop(monkeypatch)
    assert p.start_turn(tid, "普通回合") == "started"
    assert wait_until(lambda: len(calls) == 1 and not p.gate.is_running(tid))

    assert goals.goal_status(thread_id=tid) is None
    assert _empty_tid_goal_notifies(notifies) == []


# ---------- C(ii)：pre 已终态（turn 前 goal 早已 complete）→ 不发（重复门） ----------
def test_pre_terminal_no_notify(bridge, qapp, monkeypatch, goal_store):
    rt = _fake_runtime()
    p = GuiPresenter(rt, bridge)
    tid = "np-c2"
    goals.goal_set(thread_id=tid, objective="o", max_turns=5)
    goals.goal_complete(thread_id=tid, audit_evidence="早已完成")
    p.set_active_root_supplier(lambda: Path(rt.config.project_root).parent / "proj-B")
    p.set_project_name_supplier(lambda r: "SOP拆解demo")
    notifies = _record_notifies(bridge)
    calls = _fake_chain_stop(monkeypatch)
    assert p.start_turn(tid, "后续回合") == "started"
    assert wait_until(lambda: len(calls) == 1 and not p.gate.is_running(tid))

    assert goals.goal_status(thread_id=tid).status == goals.GOAL_COMPLETE
    assert _empty_tid_goal_notifies(notifies) == []


# ---------- C(iii)：未装 supplier（单项目 / CLI / TUI 零影响）→ 不发 ----------
def test_no_suppliers_no_notify(bridge, qapp, monkeypatch, goal_store):
    rt = _fake_runtime()
    p = GuiPresenter(rt, bridge)
    tid = "np-c3"
    goals.goal_set(thread_id=tid, objective="修好 CI", max_turns=5)
    notifies = _record_notifies(bridge)
    calls = _fake_complete_chain(monkeypatch, tid)
    assert p.start_turn(tid, "原始任务") == "started"
    assert wait_until(lambda: len(calls) == 2 and not p.gate.is_running(tid))

    assert goals.goal_status(thread_id=tid).status == goals.GOAL_COMPLETE
    assert _empty_tid_goal_notifies(notifies) == []


# ---------- D：预算终态（budget_limited）收尾轮 → 恰一条 app 级 notify ----------
def test_cross_project_budget_terminal_notifies(bridge, qapp, monkeypatch, goal_store):
    rt = _fake_runtime()
    p = GuiPresenter(rt, bridge)
    tid = "np-d"
    goals.goal_set(thread_id=tid, objective="o", max_turns=2)
    goals.goal_note_turn(thread_id=tid)
    p.set_active_root_supplier(lambda: Path(rt.config.project_root).parent / "proj-B")
    p.set_project_name_supplier(lambda r: "预算项目")
    notifies = _record_notifies(bridge)
    calls = _fake_chain_stop(monkeypatch)
    assert p.start_turn(tid, "原始任务") == "started"
    assert wait_until(lambda: len(calls) == 2 and not p.gate.is_running(tid))

    assert calls[1].startswith("[目标预算耗尽 2/2]")
    assert goals.goal_status(thread_id=tid).status == goals.GOAL_BUDGET_LIMITED
    goal_notifies = _empty_tid_goal_notifies(notifies)
    assert len(goal_notifies) == 1
    assert goal_notifies[0][0] == "预算项目 的 goal 任务已完成，切回查看"


# ---------- E：wire_presenter 透传两个 supplier kwarg ----------
def test_wire_presenter_passes_suppliers(bridge, qapp):
    rt = _fake_runtime()
    def f1():
        return rt.config.project_root

    def f2(r):
        return "x"
    p = wire_presenter(rt, bridge, card_factory=lambda inv, tid: {"decision": "approve"},
                       active_root_supplier=f1, project_name_supplier=f2)
    assert p._active_root_supplier is f1
    assert p._project_name_supplier is f2

    p2 = wire_presenter(rt, bridge, card_factory=lambda inv, tid: {"decision": "approve"})
    assert p2._active_root_supplier is None
    assert p2._project_name_supplier is None
