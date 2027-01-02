"""Issue #71 — 回合运行中提交须等锁 slash 命令 → 立即出「已排队」chip（纯 UI 提示层）。

验收映射：
① 回合中提交 → chip 立即出现，回合结束 chip 消失；
② 空闲提交 → 无 chip；
③ 多条排队 → 计数累加，回合结束一次清除。

纯显示层：命令仍走 presenter.run_command 等锁释放后执行，时序与状态零变更。
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from src.gui.events import UiBridge
from src.gui.main_window import MainWindow
from src.gui.runtime import GuiPresenter
from tests.test_gui_presenter import _fake_runtime


def _win(qapp, monkeypatch, running: set[str], run_log: list) -> MainWindow:
    """MainWindow + 假 runtime；gate.is_running / run_command 全部打桩（不真起线程）。"""
    rt = _fake_runtime()
    p = GuiPresenter(rt, UiBridge())
    win = MainWindow(p, p.bridge)
    win.active_tid = "t-1"
    win._main_slot_tid = "t-1"
    win._side_slot_tid = None
    monkeypatch.setattr(p.gate, "is_running", lambda tid: tid in running)
    monkeypatch.setattr(p, "run_command", lambda fn, tid: run_log.append((fn, tid)))
    monkeypatch.setattr(p, "run_command_now", lambda fn, tid: run_log.append((fn, tid)))
    return win


def test_mid_turn_submit_shows_chip(qapp, monkeypatch):
    """验收①上半：回合中锁敏感命令（/redo 样例；#410 起 /goal 改即时不再排队）→ chip 立即出现。"""
    running: set[str] = {"t-1"}
    log: list = []
    win = _win(qapp, monkeypatch, running, log)
    win._execute_slash("/redo 修复 Issue #71")
    assert log and log[0][1] == "t-1"          # 命令仍走原 run_command 路径
    assert win._queued_slash_cmds == {"t-1": ["/redo 修复 Issue #71"]}
    assert win.queue_hint.isVisibleTo(win)
    text = win.queue_hint.text()
    assert "已排队 1 条命令" in text and "回合结束后生效" in text
    assert win.queue_hint.toolTip() == "/redo 修复 Issue #71"


def test_idle_submit_no_chip(qapp, monkeypatch):
    """验收②：空闲提交 → 不计数不出 chip，命令照旧执行。"""
    log: list = []
    win = _win(qapp, monkeypatch, set(), log)
    win._execute_slash("/sessions")
    assert len(log) == 1
    assert win._queued_slash_cmds == {}
    assert not win.queue_hint.isVisibleTo(win)
    assert win.queue_hint.text() == ""


def test_multiple_queued_accumulate_then_batch_clear(qapp, monkeypatch):
    """验收③+①下半：多条排队计数累加；_on_turn_done 一次清除全部。"""
    running, log = {"t-1"}, []
    win = _win(qapp, monkeypatch, running, log)
    for cmd in ("/use pdf", "/compact", "/redo 继续"):
        win._execute_slash(cmd)
    assert len(log) == 3
    assert win._queued_slash_cmds == {"t-1": ["/use pdf", "/compact", "/redo 继续"]}
    assert "已排队 3 条命令" in win.queue_hint.text()
    assert win.queue_hint.toolTip() == "/use pdf\n/compact\n/redo 继续"
    # 回合结束：锁释放、排队命令依次执行 → chip 一次清除
    running.clear()
    win._on_turn_done("t-1", True)
    assert win._queued_slash_cmds == {}
    assert not win.queue_hint.isVisibleTo(win)
    assert win.queue_hint.text() == ""


def test_side_slot_chip_isolated_from_main(qapp, monkeypatch):
    """双槽各算各的：side 槽 tid 排队只亮 side chip，主槽 chip 不动。"""
    running, log = {"t-2"}, []
    win = _win(qapp, monkeypatch, running, log)
    win._side_slot_tid = "t-2"
    win._execute_slash("/compact", tid="t-2")
    assert win.side_queue_hint.isVisibleTo(win)
    assert "已排队 1 条命令" in win.side_queue_hint.text()
    assert not win.queue_hint.isVisibleTo(win)      # 主槽（t-1）无排队
    win._on_turn_done("t-2", True)
    assert not win.side_queue_hint.isVisibleTo(win)
    assert win._queued_slash_cmds == {}


def test_chip_follows_slot_routing(qapp, monkeypatch):
    """切会话/换槽 tid 时按新归属重渲染 chip。"""
    win = _win(qapp, monkeypatch, {"t-1", "t-2"}, [])
    win._side_slot_tid = "t-2"
    win._queued_slash_cmds = {"t-1": ["/a", "/b"], "t-2": ["/c"]}
    win._refresh_queue_hint()
    assert "已排队 2 条命令" in win.queue_hint.text()
    assert "已排队 1 条命令" in win.side_queue_hint.text()
    # 主槽切到 t-2 → chip 改显 t-2 计数
    win._main_slot_tid = "t-2"
    win._refresh_queue_hint()
    assert "已排队 1 条命令" in win.queue_hint.text()
    # 空 tid 槽：不崩、chip 隐藏
    win._main_slot_tid = None
    win._refresh_queue_hint()
    assert not win.queue_hint.isVisibleTo(win)