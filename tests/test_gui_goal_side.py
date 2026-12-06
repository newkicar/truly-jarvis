"""#119 goal 自动 kick 收敛主线 + Goal 徽标侧边隔离（#117 子任务 T3）测试。

验收（issue #119）：
1. 主线有活跃 goal，开 side 后 Goal 徽标仍显示；关闭 side 后徽标不变。
2. goal 自动 kick 消息落主线线程，不进 side 线程。
3. side 内 /goal 族被拒（已由 #120 白名单 tests/test_gui_side_whitelist.py 覆盖）。
4. 本文件新增测试（徽标查询 + kick 路由）全绿。

纪律：offscreen Qt；goals.json 落盘点自建目录（tmp_path WinError 5 中毒）；
fake run_agent_turn 不碰真实模型；复用 tests/test_gui_presenter._fake_runtime + wait_until。
"""
import os
import shutil
import threading
import uuid
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from src import goals, permissions, streaming
from src.gui.events import UiBridge
from src.gui.main_window import MainWindow
from src.gui.runtime import GuiPresenter
from tests.gui_fakes import cleanup_home
from tests.test_gui_presenter import _fake_runtime, wait_until

BASE = Path(__file__).resolve().parent.parent / ".scratch" / "gui-goal-side-tmp"


@pytest.fixture()
def bridge(qapp) -> UiBridge:
    return UiBridge()


@pytest.fixture()
def goal_store(monkeypatch):
    base = str(BASE / uuid.uuid4().hex[:12])
    os.makedirs(base, exist_ok=True)
    target = Path(base) / "goals.json"
    monkeypatch.setattr(goals, "goals_path", lambda: target)
    yield target
    shutil.rmtree(base, ignore_errors=True)


def _fake_kick_stop(monkeypatch, calls, blocking=None):
    """fake run_agent_turn：记录 (tid, text)。
    - 「[目标」续跑轮 → cancel（断链、不记账）。
    - 其余轮 → complete + 1 工具调用（记账一次）。
    可选 blocking：某线程首个非目标轮阻塞到 release.set()（模拟主线仍 running）。
    """
    release = threading.Event()

    def fake(agent, tid, user_input, **kw):
        text = str(user_input)
        calls.append((tid, text))
        if text.startswith("[目标"):
            return streaming.TurnOutcome(True, "cancel", 0, None)
        if blocking and tid in blocking and not release.is_set():
            release.wait()
        return streaming.TurnOutcome(True, "complete", 1, None)

    monkeypatch.setattr(streaming, "run_agent_turn", fake)
    return fake, release


# ---------- ① kick 主线空闲：side 回合 finally → 主线起新目标续跑轮 ----------
def test_kick_mainline_idle(bridge, qapp, monkeypatch, goal_store):
    rt = _fake_runtime()
    p = GuiPresenter(rt, bridge)
    try:
        permissions.side_open(rt.permission_state, "s1", "m1")
        goals.goal_set(thread_id="m1", objective="修好 CI", max_turns=5)
        calls = []
        _fake_kick_stop(monkeypatch, calls)

        assert p.start_turn("s1", "侧线任务") == "started"
        assert wait_until(
            lambda: len(calls) == 2
            and not p.gate.is_running("s1")
            and not p.gate.is_running("m1"),
            timeout=8.0,
        )
        # 首条是 side 任务本身；kick 续跑落在主线 m1，绝不出现在 s1。
        assert calls[0] == ("s1", "侧线任务")
        assert calls[1][0] == "m1"
        assert calls[1][1].startswith("[目标续跑 1/5]")
        assert not any(t[0] == "s1" and t[1].startswith("[目标") for t in calls)
        g = goals.goal_status(thread_id="m1")
        assert g is not None and g.turns_used == 1 and g.status == goals.GOAL_ACTIVE
        assert goals.goal_status(thread_id="s1") is None
    finally:
        cleanup_home(rt._home)


# ---------- ② kick 主线在跑：目标续跑进主线 FIFO，不进 side ----------
def test_kick_mainline_running_uses_fifo(bridge, qapp, monkeypatch, goal_store):
    rt = _fake_runtime()
    p = GuiPresenter(rt, bridge)
    try:
        permissions.side_open(rt.permission_state, "s1", "m1")
        goals.goal_set(thread_id="m1", objective="修好 CI", max_turns=5)
        calls = []
        fake, release = _fake_kick_stop(monkeypatch, calls, blocking={"m1"})

        # m1 主线任务先起（阻塞中 → 主线 running）；s1 侧线任务随后完成 →
        # its finally 把「[目标续跑」排进主线 m1 的 FIFO（主线在跑 → try_start 排队）。
        assert p.start_turn("m1", "主线任务") == "started"
        assert p.start_turn("s1", "侧线任务") == "started"

        # 关键断言：主线仍在跑时，目标续跑已挂在主线 FIFO，且 side 队列恒空。
        assert wait_until(
            lambda: (
                p.gate.is_running("m1")
                and any(t.startswith("[目标") for t in p.gate.queued_texts("m1"))
                and not p.gate.queued_texts("s1")
            ),
            timeout=8.0,
        )
        release.set()
        assert wait_until(
            lambda: not p.gate.is_running("m1") and not p.gate.is_running("s1"),
            timeout=8.0,
        )
        # 所有「[目标」续跑都落主线 m1；s1 仅跑自身任务一次，绝无目标续跑。
        assert not any(t[0] == "s1" and t[1].startswith("[目标") for t in calls)
        assert [t[0] for t in calls if t[1].startswith("[目标")].count("m1") >= 1
        assert [t for t in calls if t[0] == "s1"] == [("s1", "侧线任务")]
        assert p.gate.queued_texts("m1") == []
        assert p.gate.queued_texts("s1") == []
        g = goals.goal_status(thread_id="m1")
        assert g is not None and g.status == goals.GOAL_ACTIVE
        assert goals.goal_status(thread_id="s1") is None
    finally:
        cleanup_home(rt._home)


# ---------- ③ 徽标侧边隔离：主线 goal 徽标随 side 开/关而不变 ----------
def test_goal_badge_survives_side_toggle(qapp, monkeypatch, goal_store):

    win, p, rt = _win(qapp)
    try:
        state = rt.permission_state
        permissions.side_open(state, "s1", "m1")
        goals.goal_set(thread_id="m1", objective="修好 CI", max_turns=5)

        # 聚焦主线 → 聚焦 side：徽标按主线 tid（_mode_tid）查询，goal 仍显示。
        win._switch_to("m1")
        win._switch_to("s1")
        win._refresh_mode_badges()
        badge = win.mode_badge.text()
        assert "[GOAL]" in badge and "0/5" in badge and "进行中" in badge, badge

        # 关闭 side 回主线：徽标不变，goal 状态未被 side 触碰。
        note, parent = p.close_side("s1")
        assert parent == "m1"
        win._switch_to("m1")
        win._refresh_mode_badges()
        badge2 = win.mode_badge.text()
        assert "[GOAL]" in badge2 and "0/5" in badge2 and "进行中" in badge2, badge2
        g = goals.goal_status(thread_id="m1")
        assert g is not None and g.turns_used == 0 and g.status == goals.GOAL_ACTIVE
        assert goals.goal_status(thread_id="s1") is None
    finally:
        cleanup_home(rt._home)


def _win(qapp):

    rt = _fake_runtime()
    bridge = UiBridge()
    p = GuiPresenter(rt, bridge)
    win = MainWindow(p, bridge)
    return win, p, rt