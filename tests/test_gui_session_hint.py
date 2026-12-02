"""Issue #78 — 切到无既有会话的项目自动新建会话时，加认知提示明确会话归属当前项目。

契约（umbrella #76 子项 #78）：
- 切换到一个「无既有会话」的项目时，_do_switch_project 自动新建会话
  （pres.new_session_id），主槽状态栏显示一行认知提示
  「已为「<项目>」创建新会话（该项目无既有会话，切换时自动新建）」，
  消除「他项目任务在本项目里建了对话」的误读（DB 隔离已由
  .scratch/gui-repro-crossgoal/probe2_db_isolation.py 证否，见 issue #78）；
- 有既有会话（pick_start 命中）/ 指定 focus_tid（会话叶子点击路径）→ 不显示提示，
  状态行保持常规「<项目> · 会话 <tid>」行；
- 提示写在 _switch_to 之后（_switch_to 自身会覆写主槽状态行），refresh_tree 不再碰状态。

纪律：offscreen；不用 tmp_path（pytest-of-* 基目录 WinError 5 中毒），
目录自建在 .scratch/gui-test-tmp/<uuid>/（tests/gui_fakes.TEST_ROOT），finally rmtree。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

from src.gui.events import UiBridge
from src.gui.main_window import MainWindow
from src.gui.runtime import GuiPresenter
from tests.gui_fakes import cleanup_home
from tests.test_gui_presenter import _fake_runtime

HINT_MARK = "创建新会话"


class _FakeHintWS:
    """双项目 fake 工作区：A（会话 a1，初始活动）+ B（会话可配置，模拟有无既有会话）。

    接口面与 _EmptyFakeWS 对齐（ADR-0015 用例）；switch_project 走 ADR-0010 语义
    （只换活动 presenter，不清理对方活会话）。"""

    def __init__(self, bridge, pa, root_a, pb, root_b, b_sessions):
        self.bridge = bridge
        self._pres = {str(Path(root_a)): pa, str(Path(root_b)): pb}
        self._names = {str(Path(root_a)): "A", str(Path(root_b)): "B"}
        self._active = str(Path(root_a))
        self._sessions = {
            str(Path(root_a)): [("a1", "A 主会话")],
            str(Path(root_b)): list(b_sessions),
        }
        self._last_active: dict[str, str] = {}

    @property
    def presenter(self):
        return self._pres[self._active]

    def projects(self):
        return [(Path(r), self._names[r], False) for r in self._names]

    def sessions_for(self, root):
        return list(self._sessions.get(str(Path(root)), []))

    def active_root(self):
        return Path(self._active)

    def recent(self):
        return [(Path(r), n) for r, n in self._names.items()]

    def switch_project(self, root, proceed_if_running=None):
        self._active = str(Path(root))
        return self._pres.get(self._active)

    def pick_start(self, root):
        r = str(Path(root))
        last = self._last_active.get(r)
        if last and any(t == last for t, _n in self._sessions.get(r, [])):
            return last
        sess = self._sessions.get(r, [])
        return sess[0][0] if sess else None

    def set_last_active(self, root, tid):
        if root is not None:
            self._last_active[str(Path(root))] = tid

    def has_running(self):
        return False

    def running_sessions(self, root):
        return []

    def new_dir(self, name, parent):
        return Path(parent) / name

    def open_dir(self, chosen):
        return Path(str(chosen))

    def project_name(self, root):
        return self._names.get(str(Path(root)), Path(str(root)).name)

    def project_pinned(self, root):
        return False

    def set_project_pinned(self, root, on):
        pass

    def remove_project(self, root):
        pass

    def rename_project(self, root, name):
        pass

    def sync_yolo_ledger(self):
        pass


def _make_win(qapp, b_sessions):
    """装配双项目窗口（A 活动）。返回 (win, ws, root_a, root_b, rts)。"""
    rt_a, rt_b = _fake_runtime(), _fake_runtime()
    bridge = UiBridge()
    pa = GuiPresenter(rt_a, bridge)
    pb = GuiPresenter(rt_b, bridge)
    ws = _FakeHintWS(bridge, pa, rt_a.config.project_root, pb, rt_b.config.project_root, b_sessions)
    win = MainWindow(pa, bridge, workspace=ws)
    win.show()
    qapp.processEvents()
    return win, ws, rt_a.config.project_root, rt_b.config.project_root, [rt_a, rt_b]


def _cleanup(win, rts):
    win.close()
    for rt in rts:
        cleanup_home(rt._home)


def test_auto_created_session_shows_hint(qapp):
    """① 无既有会话项目：切过去 → 自动新建会话 + 主槽状态栏出现认知提示（修复前为静默，RED）。"""
    win, ws, root_a, root_b, rts = _make_win(qapp, b_sessions=[])
    try:
        before = win.active_tid
        win._do_switch_project(root_b)
        qapp.processEvents()
        assert win.active_tid != before
        # 自动新建的 tid（pres.new_session_id 的 session- 前缀，非复用既有会话）
        assert win.active_tid.startswith("session-")
        # ADR-0020 通道：主槽 = status_label
        text = win.status_label.text()
        assert f"已为「{ws.project_name(root_b)}」{HINT_MARK}" in text
        assert "该项目无既有会话" in text
    finally:
        _cleanup(win, rts)


def test_existing_session_no_hint(qapp):
    """② 有既有会话（pick_start 命中）：无提示，状态为常规「会话」行。"""
    win, _ws, root_a, root_b, rts = _make_win(qapp, b_sessions=[("b1", "B 主会话")])
    try:
        win._do_switch_project(root_b)
        qapp.processEvents()
        assert win.active_tid == "b1"
        text = win.status_label.text()
        assert HINT_MARK not in text
        assert f"会话 {win.active_tid}" in text
    finally:
        _cleanup(win, rts)


def test_focus_tid_no_hint(qapp):
    """③ 指定 focus_tid（会话叶子点击路径）：即便无既有会话也不显示提示。"""
    win, _ws, root_a, root_b, rts = _make_win(qapp, b_sessions=[("b9", "B 旧会话")])
    try:
        win._do_switch_project(root_b, focus_tid="b9")
        qapp.processEvents()
        assert win.active_tid == "b9"
        assert HINT_MARK not in win.status_label.text()
        assert f"会话 {win.active_tid}" in win.status_label.text()
    finally:
        _cleanup(win, rts)
