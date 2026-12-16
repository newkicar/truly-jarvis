"""#180: GUI 取消按会话定界——GuiPresenter.cancel(tid) 只杀本 thread 的 shell 进程树。

回归面：取消会话 A 不再连坐 YOLO 后台回合 / sched-* 定时回合 / 其他会话的
execute（kill_active 全局进程级 → owner 定界；TUI Esc#2 同契约，见
test_shell_backend 的 #180 分节与 test_tui 的 Esc#2 断言）。
"""
from types import SimpleNamespace

import src.shell_backend as sb
from src.gui.runtime import GuiPresenter


def _make_presenter(kills: list) -> SimpleNamespace:
    """GuiPresenter.__new__ 免装配 + 最小 stub（cancel 只触碰 gate/kill_active/wake_parked/bridge.status）。"""
    p = GuiPresenter.__new__(GuiPresenter)

    class _Gate:
        def __init__(self) -> None:
            self.cancels: list[str] = []

        def request_cancel(self, tid: str) -> None:
            self.cancels.append(tid)

    p.gate = _Gate()
    p.wake_parked_calls: list[str] = []
    p.wake_parked = lambda tid: p.wake_parked_calls.append(tid)  # noqa: E731
    p.bridge = SimpleNamespace(status=SimpleNamespace(emit=lambda tid, msg: None))
    p._kills = kills
    return p


def test_gui_cancel_scopes_kill_active_to_tid(monkeypatch):
    """cancel(tid) 传 owner=tid 给 kill_active，且 gate/wake/status 副作用不变。"""
    calls: list[tuple] = []

    def _fake_kill(owner=None):
        calls.append((owner,))
        return 0

    monkeypatch.setattr(sb, "kill_active", _fake_kill)
    p = _make_presenter(calls)

    GuiPresenter.cancel(p, "t-x")

    assert calls == [("t-x",)], f"kill_active 应按会话定界，实际 calls={calls}"
    assert p.gate.cancels == ["t-x"], "gate.request_cancel 契约不变"
    assert p.wake_parked_calls == ["t-x"], "wake_parked 契约不变"


def test_gui_cancel_scoped_miss_still_emits_status(monkeypatch):
    """scoped kill 未命中（本会话没有活跃 shell 任务）→ status 照常 emit「已停止」，不崩。"""
    calls: list[tuple] = []

    def _fake_kill(owner=None):
        calls.append((owner,))
        return 0

    monkeypatch.setattr(sb, "kill_active", _fake_kill)
    p = _make_presenter(calls)
    emitted: list[tuple] = []
    p.bridge.status.emit = lambda tid, msg: emitted.append((tid, msg))  # noqa: E731

    GuiPresenter.cancel(p, "t-empty")

    assert calls == [("t-empty",)]
    assert emitted == [("t-empty", "已停止")], "取消状态提示契约不变"