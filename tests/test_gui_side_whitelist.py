"""GUI #120 侧栏命令白名单回归：side 槽聚焦时斜杠命令只放行白名单。

白名单契约：side 槽聚焦（_slot_tid("side") 非空）时 _route_slash("side")
只放行 /help /use /doctor /side close；其余命令在 side_status 给出明确拒绝
话术，且不得落入 _execute_slash、不得改动该 side 线程的 proxy/yolo 权限
碎片。/side close 走内核 close_side（关闭即焚），该 side 线程 proxy/yolo
碎片一次性清除，侧栏收拢回主线。

内核契约在 tests/test_side.py；本文件只守住 GUI 路由与写路径层。
纪律：offscreen；不用 tmp_path（本机 pytest 临时目录 WinError 5 中毒）；
_fake_runtime 自建 home，finally 用 cleanup_home 清理。
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from src import commands, permissions
from src.gui.events import UiBridge
from src.gui.main_window import MainWindow
from src.gui.runtime import GuiPresenter
from tests.gui_fakes import cleanup_home
from tests.test_gui_presenter import _fake_runtime


def _win(qapp):
    rt = _fake_runtime()
    bridge = UiBridge()
    p = GuiPresenter(rt, bridge)
    win = MainWindow(p, bridge)
    return win, p, rt


def _side_open(win, rt):
    """开 side-1（主线 main-1）并聚焦侧栏，绑定 _side_slot_tid。"""
    state = rt.permission_state
    permissions.side_open(state, "side-1", "main-1")
    win._switch_to("main-1")
    win._switch_to("side-1")
    assert win._side_slot_tid == "side-1"


def _seed_side_fragments(state):
    """直接播种 proxy/yolo 碎片（yolo_on/proxy_on 互斥，raw 赋值避免互踩）。"""
    state[permissions.PROXY_THREADS_KEY] = {"side-1"}
    state[permissions.YOLO_THREADS_KEY] = {"side-1"}


def _fragment_snapshot(state):
    return (
        set(state[permissions.PROXY_THREADS_KEY]),
        set(state[permissions.YOLO_THREADS_KEY]),
    )


def test_side_slot_rejects_out_of_whitelist_slash(qapp, monkeypatch):
    """白名单外命令：拒绝话术落 side_status、权限碎片不变、侧边聚焦不丢、不落 dispatch。"""
    win, p, rt = _win(qapp)
    try:
        state = rt.permission_state
        _side_open(win, rt)
        _seed_side_fragments(state)
        before = _fragment_snapshot(state)

        def _boom(*args, **kwargs):
            raise AssertionError("白名单拒绝不得落入 _execute_slash")

        monkeypatch.setattr(win, "_execute_slash", _boom)
        cases = [
            ("/undo", "侧边会话不支持 /undo"),
            ("/yolo on", "不可在侧边改权限"),
            ("/proxy", "不可在侧边改权限"),
            ("/goal", "目标属主线"),
            ("/side", "已有侧边会话，请用 /side close 关闭"),
            ("/sessions", "该命令在侧边会话不可用"),
        ]
        for cmd, expect in cases:
            assert win._route_slash(cmd, "side") is True, cmd
            assert expect in win.side_status.text(), cmd
            assert _fragment_snapshot(state) == before, cmd
            assert win._side_slot_tid == "side-1", cmd
    finally:
        cleanup_home(rt._home)


def test_side_slot_allows_help_use_doctor(qapp, monkeypatch):
    """白名单命令在侧栏走原处理器：/help 弹窗、/doctor 自检、/use 缺参用法提示。"""
    win, p, rt = _win(qapp)
    try:
        _side_open(win, rt)
        shown = []
        monkeypatch.setattr(
            win, "_show_text", lambda title, text: shown.append((title, text))
        )
        assert win._route_slash("/help", "side") is True
        assert shown and shown[-1][0] == "命令帮助"
        doctor = []
        monkeypatch.setattr(win, "_on_doctor", lambda: doctor.append(1))
        assert win._route_slash("/doctor", "side") is True
        assert doctor == [1]
        # /use 缺参：走用法提示，而不是白名单拒绝文案
        assert win._route_slash("/use", "side") is True
        assert "用法: /use <skill>" in win.side_status.text()
        assert "该命令在侧边会话不可用" not in win.side_status.text()
    finally:
        cleanup_home(rt._home)


def test_side_slot_close_allowed_burns_side_fragments(qapp, monkeypatch):
    """/side close 在白名单内：内核删会话并烧掉 side 线程 proxy/yolo 碎片，侧栏收拢。"""
    win, p, rt = _win(qapp)
    try:
        state = rt.permission_state
        _side_open(win, rt)
        _seed_side_fragments(state)
        assert permissions.proxy_active(state, "side-1")
        assert permissions.yolo_active(state, "side-1")

        deleted = []

        def _delete(agent, target, current):
            deleted.append((target, current))
            return f"已删除会话 {target}", None

        # 走内核 close_side（绕过 registry 删除与信号发射），守住「关闭即焚」语义
        monkeypatch.setattr(commands, "delete_session", _delete)
        monkeypatch.setattr(
            p, "close_side", lambda tid: commands.close_side(rt.agent, tid, state)
        )
        assert win._route_slash("/side close", "side") is True
        assert win._side_slot_tid is None
        assert not permissions.proxy_active(state, "side-1")
        assert not permissions.yolo_active(state, "side-1")
        assert "已删除 side 会话并返回主线" in win.side_status.text()
        assert deleted == [("side-1", "main-1")]
    finally:
        cleanup_home(rt._home)
