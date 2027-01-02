"""Issue #70 — GUI 即时 slash 命令族：只读/内存开关族绕 per-tid 回合锁，回合中即时执行。

路由口径（main_window.IMMEDIATE_SLASH）：
- 只读档 /skills /history /snapshots /sessions /diff —— 配置/checkpoint 快照读，输出不随延迟漂移
- 内存开关档 /yolo /proxy —— 共享 permission_state 单键写（线程级 set 增删，GIL 原子），
  与回合边界无关；_run 内既有 sync_modes.emit() 使徽标即时刷新
- #109 只读档 /usage —— 内存 usage 聚合 + 可选配置读取，无写无锁敏感
- 锁敏感命令（/undo /fork /replay /rollback /delete-session /compact /side /dream …）
  保持 run_command 等 per-tid 锁；ADR-0014 /compact 回合中拒绝语义不变

测试纪律：offscreen Qt + _fake_runtime（test_gui_presenter）；禁用 tmp_path（WinError 5 中毒），
hermetic 靠 new_home() + monkeypatch 模块全局（project_paths._runtime_project_root、
src.config.load_config、src.skill_paths.user_home）。
"""
import os
import threading
import time
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from src import project_paths
from src.gui.events import UiBridge
from src.gui.main_window import IMMEDIATE_SLASH, MainWindow
from src.gui.runtime import GuiPresenter
from src.permissions import yolo_active
from tests.test_gui_presenter import _fake_runtime, wait_until

# Issue #70 路由口径：即时族 = 只读/内存开关命令（#110 /diff + #109 /usage）
# #362 +/permissions（模式清单/删除，permission_state 规则集读写 + jarvis.json 写回）
# #410 +/goal（状态类子命令运行中立即执行；create/edit/resume kick 分流留前端）
_IMMEDIATE_EXPECTED = frozenset({
    "/skills", "/history", "/snapshots", "/sessions", "/diff", "/yolo", "/proxy",
    "/usage", "/permissions", "/goal",
})
# 锁敏感样例：首 token 必须都不在即时族表内
_LOCKED_SAMPLES = [
    "/undo",
    "/fork abc123",
    "/replay abc123",
    "/rollback abc123",
    "/delete-session",
    "/compact",
    "/side",
    "/dream",
]


def _win(qapp):
    rt = _fake_runtime()
    p = GuiPresenter(rt, UiBridge())
    win = MainWindow(p, p.bridge)
    win.active_tid = "t-1"
    # gui-ux22 工单 03：槽 tid 优先于 active_tid legacy 回落
    win._main_slot_tid = "t-1"
    return win, p, rt


def _hermetic(monkeypatch, rt) -> None:
    """命令输出依赖真实路径/配置 → hermetic：项目根 = fake home；
    配置读取 = fake cfg（share_agent_skills=False 跳过真实 ~/.agents/skills 层）；
    skill 用户层 = fake home/.jarvis（不 mkdir 真实 ~/.jarvis/skills）。"""
    monkeypatch.setattr(project_paths, "_runtime_project_root", rt._home)
    monkeypatch.setattr(
        "src.config.load_config",
        lambda: SimpleNamespace(project_root=rt._home, skills=[], share_agent_skills=False),
    )
    monkeypatch.setattr("src.skill_paths.user_home", lambda: rt._home / ".jarvis")


def test_immediate_family_membership():
    """族表断言：即时族 = 只读/内存开关命令 + #410 /goal（/approve-for-me 与锁敏感命令均不入表）。"""
    assert IMMEDIATE_SLASH == _IMMEDIATE_EXPECTED
    assert "/approve-for-me" not in IMMEDIATE_SLASH  # 锁敏感，不入即时表
    for raw in _LOCKED_SAMPLES:
        first = raw.split()[0]
        assert first not in IMMEDIATE_SLASH, f"{first} 不得进入即时族"


def test_routing_split(qapp, monkeypatch):
    """_execute_slash 路由分岔：族表 → run_command_now（无锁即时）；其余 → run_command（取锁）。"""
    win, p, _rt = _win(qapp)
    record: list = []
    monkeypatch.setattr(p, "run_command_now", lambda fn, tid: record.append(("now", tid)))
    monkeypatch.setattr(p, "run_command", lambda fn, tid: record.append(("locked", tid)))
    for raw in sorted(_IMMEDIATE_EXPECTED):
        record.clear()
        win._execute_slash(raw, "t-1")
        assert record == [("now", "t-1")], f"{raw} 应走无锁即时路径"
    for raw in _LOCKED_SAMPLES:
        record.clear()
        win._execute_slash(raw, "t-1")
        assert record == [("locked", "t-1")], f"{raw} 应继续走取锁路径"


def test_now_path_ignores_held_lock(qapp):
    """run_command_now 无锁：per-tid 锁被回合持有时，即时命令照样完成（不排队）。"""
    win, p, _rt = _win(qapp)
    lk = p._get_lock("t-1")
    lk.acquire()
    try:
        ev = threading.Event()
        p.run_command_now(lambda: (ev.set(), "ok")[1], "t-1")
        assert ev.wait(5.0), "无锁即时路径不应等待被持有的回合锁"
    finally:
        lk.release()


def test_locked_path_still_waits_for_lock(qapp):
    """对照：run_command 契约不变——锁被持有时命令必须等待，释放后完成（锁敏感族不受 #70 影响）。"""
    win, p, _rt = _win(qapp)
    lk = p._get_lock("t-1")
    lk.acquire()
    try:
        ev = threading.Event()
        p.run_command(lambda: (ev.set(), "ok")[1], "t-1")
        time.sleep(0.5)
        assert not ev.is_set(), "取锁路径必须等待被持有的 per-tid 锁"
    finally:
        lk.release()
    assert ev.wait(5.0), "锁释放后排队命令应完成"


def test_idle_and_mid_turn_outputs_equal(qapp, monkeypatch):
    """核心验收：即时族命令「回合中（持锁）输出 == 空闲输出」，不排队不延迟（含 #410 /goal）。"""
    win, p, rt = _win(qapp)
    _hermetic(monkeypatch, rt)
    notes: list = []
    p.bridge.notify.connect(lambda text, tid="": notes.append((tid, text)))
    for raw in sorted(_IMMEDIATE_EXPECTED):
        # ① 回合中：per-tid 锁被持有，命令须即时完成并输出
        lk = p._get_lock("t-1")
        lk.acquire()
        try:
            notes.clear()
            win._execute_slash(raw, "t-1")
            assert wait_until(lambda: len(notes) == 1, 5.0), f"{raw} 应回合中即时输出"
            mid_text = notes[0][1]
        finally:
            lk.release()
        # ② 空闲：同一命令输出应与回合中结果一致
        notes.clear()
        win._execute_slash(raw, "t-1")
        assert wait_until(lambda: len(notes) == 1, 5.0), f"{raw} 空闲态应输出"
        assert notes[0][0] == "t-1"
        assert notes[0][1] == mid_text, f"{raw} 空闲==回合中输出不一致"


def test_yolo_on_takes_effect_mid_turn(qapp):
    """内存开关档回合中即时：/yolo on 在回合中即改共享 permission_state（不等锁释放）。"""
    win, p, rt = _win(qapp)
    assert not yolo_active(rt.permission_state, "t-1")
    syncs: list = []
    p.bridge.sync_modes.connect(lambda: syncs.append(1))
    lk = p._get_lock("t-1")
    lk.acquire()
    try:
        win._execute_slash("/yolo on", "t-1")
        assert wait_until(lambda: yolo_active(rt.permission_state, "t-1"), 5.0), \
            "/yolo on 应回合中即时生效（不等锁）"
    finally:
        lk.release()
    assert wait_until(lambda: len(syncs) >= 1, 5.0), "释放后徽标同步信号应到达"


def test_compact_mid_turn_rejection_unchanged(qapp, monkeypatch):
    """ADR-0014：/compact 不在即时族、走取锁路径；回合中拒绝文案/短路语义不被 #70 改变。"""
    win, p, _rt = _win(qapp)
    monkeypatch.setattr(p.gate, "is_running", lambda tid: True)
    notes: list = []
    p.bridge.notify.connect(lambda text, tid="": notes.append((tid, text)))
    win._execute_slash("/compact", "t-1")
    assert wait_until(lambda: len(notes) == 1, 5.0)
    assert notes[0] == ("t-1", "本会话正在执行中，请等回合结束后再 /compact（或先停止当前回合）")