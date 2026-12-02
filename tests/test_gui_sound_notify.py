"""#81 审批音 wiring：MainWindow._on_create_card 展示审批卡片时发 ApprovalEvent。

notifier 换记录器（不触真通道）；payload = 最小 5 元组（diff 缺省 None）；
外部 tid 在 #43 _tid_owned 守卫上游短路（结构保证不响，不重复测）。
"""
import os
import types

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from src import commands
from src.gui.events import UiBridge
from src.gui.main_window import MainWindow
from src.gui.notify_policy import ApprovalEvent
from src.gui.runtime import GuiPresenter, build_runtime_for_config
from tests.gui_fakes import ScriptedMockModel, cleanup_home, new_home


def _payload() -> tuple:
    inv = commands.ToolInvocation("execute", "dir", {"command": "dir"})
    return (inv, "preview text", "card-1", lambda r: None, lambda: None)


def test_create_card_fires_approval_event(qapp, monkeypatch):
    home = new_home()
    try:
        rt = build_runtime_for_config(home, model=ScriptedMockModel())
        bridge = UiBridge()
        presenter = GuiPresenter(rt, bridge)
        win = MainWindow(presenter, bridge)
        tid = presenter.new_session_id()

        fired: list = []
        monkeypatch.setattr(win, "_notifier", types.SimpleNamespace(fire=lambda ev: fired.append(ev)))

        # ① 归属 tid：卡片展示即响一次，事件为 ApprovalEvent 且 thread_id 对齐
        win._on_create_card(tid, _payload(), "card-1")
        assert len(fired) == 1
        assert isinstance(fired[0], ApprovalEvent)
        assert fired[0].thread_id == tid
        assert win.panes[tid].awaiting_card is True

        # ② 空 tid（app 级消息路由主槽）：_tid_owned → True，携空 thread_id 响
        fired.clear()
        win._on_create_card("", _payload(), "card-2")
        assert len(fired) == 1
        assert isinstance(fired[0], ApprovalEvent)
        assert fired[0].thread_id == ""

        rt.close()
    finally:
        cleanup_home(home)
