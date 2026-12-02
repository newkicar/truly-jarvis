"""Issue #80 — 陈旧活跃会话不再渲染置顶幽灵行（offscreen，假 workspace 隔离，不碰真模型/切换）。

验收（ticket 04-ghost-row）：
① active_tid 不在会话列表（已删/未落库/残留）→ 不渲染幽灵叶子；
② GUI 路径兜底：同项目点陈旧叶 → 常驻提示 + 不切换 + 不写回 last-active；
   跨项目陈旧 focus → 切换成功但回落新会话 + 提示；live 会话行为不变。

测试纪律：不用 tmp_path/tempfile（基 temp 目录 WinError 5 中毒），目录自建
（gui_fakes.new_home，TEST_ROOT=.scratch/gui-test-tmp/）。
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

from PySide6.QtWidgets import QTreeWidgetItem

from src.gui.events import UiBridge
from src.gui.main_window import _PROJ_ROLE, _TID_ROLE, MainWindow
from src.gui.runtime import GuiPresenter
from tests.test_gui_presenter import _fake_runtime
from tests.test_gui_project_tree import FakeWorkspace


class LoggingFakeWorkspace(FakeWorkspace):
    """额外记录 set_last_active 写回（断言「越点越钉」放大器未触发）。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.last_active_writes: list[tuple[str | None, str]] = []

    def set_last_active(self, root, tid):
        self.last_active_writes.append((str(Path(root)) if root is not None else None, tid))


def _mk(qapp, monkeypatch, active_sessions=("sA1", "sA2")):
    """同 test_gui_project_tree._mk + last-active 写记录 + 可参数化会话列表。"""
    rt = _fake_runtime()
    p = GuiPresenter(rt, UiBridge())
    home = str(rt.config.project_root)
    a, b = f"{home}/A", f"{home}/B"
    ws = LoggingFakeWorkspace(
        p,
        projects=[(a, "A", False), (b, "B", True)],
        sessions_by_root={str(Path(a)): [], str(Path(b)): [("sB1", "B会话")]},
        active=a,
    )
    # 活动项目 A 的 live 会话（走 presenter.session_ids，可参数化模拟陈旧/存活）
    monkeypatch.setattr(p, "session_ids", lambda: list(active_sessions))
    win = MainWindow(p, p.bridge, workspace=ws)
    win.show()
    qapp.processEvents()
    return rt, p, ws, win, a, b


def _capture_hints(win, monkeypatch):
    """拦截 _slot_set_persistent（透传原实现）收集常驻层写入。"""
    hints: list[str] = []
    orig = win._slot_set_persistent

    def spy(slot, text):
        hints.append(text)
        orig(slot, text)

    monkeypatch.setattr(win, "_slot_set_persistent", spy)
    return hints


def test_stale_active_tid_renders_no_ghost_row(qapp, monkeypatch):
    """验收①：陈旧活跃会话不渲染为树叶子（无置顶幽灵行）。"""
    _rt, _p, ws, win, _a, _b = _mk(qapp, monkeypatch)
    assert win.active_tid == "sA1"  # ctor 打开 sA1
    win.active_tid = "sOLD"  # 陈旧会话：不在会话列表
    win.refresh_tree()
    leaves = win.session_leaf_texts()
    assert not any("sOLD" in t for t in leaves)
    assert any("sA1" in t for t in leaves)
    assert any("sA2" in t for t in leaves)


def test_click_stale_leaf_same_project_hints_no_switch(qapp, monkeypatch):
    """验收②a：同项目点陈旧叶 → 常驻提示、不切换、不写回 last-active。"""
    _rt, _p, ws, win, a, _b = _mk(qapp, monkeypatch)
    ws.last_active_writes.clear()
    hints = _capture_hints(win, monkeypatch)
    # 伪造树上残留的陈旧叶（#80 修复后 refresh_tree 已不再渲染；点击路径仍须防御）
    proj_item = QTreeWidgetItem()
    proj_item.setData(0, _PROJ_ROLE, a)
    leaf = QTreeWidgetItem()
    leaf.setData(0, _TID_ROLE, "sOLD")
    proj_item.addChild(leaf)
    win._on_tree_item_clicked(leaf, 0)
    assert win.active_tid == "sA1"
    assert not ws.last_active_writes
    assert "会话 sOLD 已不在会话列表（可能已删除或属于其他项目），已跳过切换" in hints


def test_do_switch_same_root_stale_focus_skips(qapp, monkeypatch):
    """验收②b：_do_switch_project 同根子分支，陈旧 focus → 跳过切换 + 提示。"""
    _rt, _p, ws, win, a, _b = _mk(qapp, monkeypatch)
    ws.switch_log.clear()
    ws.last_active_writes.clear()
    hints = _capture_hints(win, monkeypatch)
    win._do_switch_project(a, focus_tid="sGHOST")
    assert not ws.switch_log
    assert win.active_tid == "sA1"
    assert not ws.last_active_writes
    assert "会话 sGHOST 已不在会话列表（可能已删除），已跳过切换" in hints


def test_do_switch_same_root_live_focus_still_switches(qapp, monkeypatch):
    """live 会话不受影响：同根 + 存活 focus → 照常 _switch_to。"""
    _rt, _p, ws, win, a, _b = _mk(qapp, monkeypatch)
    ws.last_active_writes.clear()
    win._do_switch_project(a, focus_tid="sA2")
    assert win.active_tid == "sA2"
    assert ws.last_active_writes and ws.last_active_writes[-1][1] == "sA2"


def test_cross_project_stale_focus_opens_new_session(qapp, monkeypatch):
    """验收②c：跨项目切换，focus 在目标项目已陈旧 → 回落新会话 + 提示，ghost tid 不写回。"""
    _rt, _p, ws, win, _a, b = _mk(qapp, monkeypatch, active_sessions=("sB1",))
    ws.switch_log.clear()
    ws.last_active_writes.clear()
    hints = _capture_hints(win, monkeypatch)
    win._do_switch_project(b, focus_tid="sGHOST")
    assert ws.switch_log[-1] == str(Path(b))
    assert win.active_tid.startswith("session-")
    assert not any(tid == "sGHOST" for _root, tid in ws.last_active_writes)
    assert "会话 sGHOST 已不在会话列表（可能已删除），已打开新会话" in hints


def test_cross_project_live_focus_switches(qapp, monkeypatch):
    """live focus 跨项目：正常切到目标会话，无「已打开新会话」提示。"""
    _rt, _p, ws, win, _a, b = _mk(qapp, monkeypatch, active_sessions=("sB1",))
    ws.switch_log.clear()
    hints = _capture_hints(win, monkeypatch)
    win._do_switch_project(b, focus_tid="sB1")
    assert ws.switch_log[-1] == str(Path(b))
    assert win.active_tid == "sB1"
    assert not any("已打开新会话" in h for h in hints)


def test_click_live_leaf_writes_last_active(qapp, monkeypatch):
    """正对照：live 叶点击 → _switch_to → last-active 写回（放大器路径仍活）。"""
    _rt, _p, ws, win, a, _b = _mk(qapp, monkeypatch)
    leaf = None
    for i in range(win.project_tree.topLevelItemCount()):
        pi = win.project_tree.topLevelItem(i)
        if str(Path(pi.data(0, _PROJ_ROLE))) == str(Path(a)):
            for j in range(pi.childCount()):
                if pi.child(j).data(0, _TID_ROLE) == "sA2":
                    leaf = pi.child(j)
    assert leaf is not None
    ws.last_active_writes.clear()
    win._on_tree_item_clicked(leaf, 0)
    assert win.active_tid == "sA2"
    assert ws.last_active_writes and ws.last_active_writes[-1][1] == "sA2"
