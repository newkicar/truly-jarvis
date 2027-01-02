"""#400: GUI 目标卡片（进度可见 + 卡上 pause/resume/edit/clear）+ 续跑提示行去重。

验收（issue #400 AC）：
1. 设目标后卡片出现，进度数字与 goal_status 一致；pause → 状态变已暂停且不再续跑；
   resume 恢复；clear 后卡片消失（卡上按钮 → 既有 /goal 命令面，零新状态写路径）。
2. 续跑提示行出现且不刷屏（连续 3 轮续跑至多 1 行——同签名就地更新，状态变化才追加）。
3. 无目标 / 终态 / 侧会话三种情况显示正确（侧会话显示主线目标，#119 口径）。

纪律：offscreen Qt；goals.json 落盘点自建目录（tmp_path WinError 5 中毒）；
fake run_agent_turn 不碰真实模型；复用 test_gui_presenter._fake_runtime + wait_until。
"""
import os
import shutil
import uuid
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from src import goals, permissions, streaming
from src.gui.events import UiBridge
from src.gui.goal_card import GoalCard, card_button_visibility, card_progress_text
from src.gui.main_window import MainWindow
from src.gui.runtime import GuiPresenter
from tests.gui_fakes import cleanup_home
from tests.test_gui_presenter import _fake_runtime, wait_until

BASE = Path(__file__).resolve().parent.parent / ".scratch" / "gui-goal-card-tmp"


@pytest.fixture()
def goal_store(monkeypatch):
    base = str(BASE / uuid.uuid4().hex[:12])
    os.makedirs(base, exist_ok=True)
    target = Path(base) / "goals.json"
    monkeypatch.setattr(goals, "goals_path", lambda: target)
    yield target
    shutil.rmtree(base, ignore_errors=True)


def _goal(**kw) -> goals.Goal:
    """直接构造 Goal（frozen dataclass）——widget 级测试免存储。"""
    fields = dict(thread_id="t1", goal_id=1, objective="修好 CI", status="active",
                  turns_used=0, max_turns=5)
    fields.update(kw)
    return goals.Goal(**fields)


def _fake_turns(monkeypatch, calls, cont_outcomes=None):
    """fake run_agent_turn：记录 (tid, text)。
    - 普通轮 → complete + 1 工具调用（after_turn 记账后续跑）；
    - 「[目标」续跑轮 → 按 cont_outcomes 序列取结果，序列耗尽默认 cancel（断链）。
    """
    outcomes = list(cont_outcomes or [])

    def fake(agent, tid, user_input, **kw):
        text = str(user_input)
        calls.append((tid, text))
        if text.startswith("[目标"):
            outcome = outcomes.pop(0) if outcomes else "cancel"
            if outcome == "complete":
                return streaming.TurnOutcome(True, "complete", 1, None)
            return streaming.TurnOutcome(True, "cancel", 0, None)
        return streaming.TurnOutcome(True, "complete", 1, None)

    monkeypatch.setattr(streaming, "run_agent_turn", fake)
    return fake


def _win(qapp):
    rt = _fake_runtime()
    bridge = UiBridge()
    p = GuiPresenter(rt, bridge)
    win = MainWindow(p, bridge)
    return win, p, rt


def _hint_labels(pane) -> list:
    from PySide6.QtWidgets import QLabel

    return [w for w in pane.findChildren(QLabel) if w.objectName() == "goal-hint"]


# ---------- ① widget 级：显隐 / 进度同源 / 按钮规则 / 动作合成 / objective 折叠


def test_card_hidden_without_goal(qtbot):
    card = GoalCard(lambda _t: None)
    qtbot.addWidget(card)
    assert card.isHidden()  # 初始无目标 = 不显示（AC：无目标时不显示卡片）
    card.set_goal(_goal())
    assert not card.isHidden()
    card.set_goal(None)
    assert card.isHidden()


def test_card_progress_matches_goal_status(qtbot):
    card = GoalCard(lambda _t: None)
    qtbot.addWidget(card)
    g = _goal(status="active", turns_used=3, max_turns=20,
              token_budget=1000, tokens_used=250, time_budget=600, active_seconds=65)
    card.set_goal(g)
    text = card._progress.text()
    # 进度数字与 goal_status 字段一致（AC1）——回合/tokens/已耗时三段
    assert f"回合 {g.turns_used}/{g.max_turns}" in text
    assert f"tokens {g.tokens_used}/{g.token_budget}" in text
    assert "已耗时" in text
    assert text == card_progress_text(g)  # 与状态行同源格式化（不另算）
    assert "进行中" in card._status_label.text()
    # 未设 token 预算 → 只显已用
    card.set_goal(_goal(token_budget=None, tokens_used=7))
    assert "tokens 已用 7" in card._progress.text()


def test_card_button_visibility_rules():
    assert card_button_visibility("active", False) == {
        "pause": True, "resume": False, "edit": True, "clear": True}
    # active + 断链留痕 = 重启手柄（goal_text「/goal resume 重启」同款语义）
    assert card_button_visibility("active", True)["resume"] is True
    assert card_button_visibility("paused", False) == {
        "pause": False, "resume": True, "edit": True, "clear": True}
    assert card_button_visibility("blocked", False)["resume"] is True
    # 终态只显示 clear（AC：终态只显示 clear/新建入口）
    for terminal in (goals.GOAL_COMPLETE, goals.GOAL_BUDGET_LIMITED):
        assert card_button_visibility(terminal, False) == {
            "pause": False, "resume": False, "edit": False, "clear": True}


def test_card_button_actions(qtbot):
    acts: list = []
    card = GoalCard(acts.append)
    qtbot.addWidget(card)
    card.set_goal(_goal())
    card._btn_pause.click()
    card._btn_resume.click()
    card._btn_clear.click()
    assert acts == ["/goal pause", "/goal resume", "/goal clear"]
    # 编辑流：预填当前 objective → 确认合成 /goal edit <新 objective>（#29 语义）
    card._click_edit()
    assert card._edit_input.text() == "修好 CI"
    card._edit_input.setText("新目标")
    card._confirm_edit()
    assert acts[-1] == "/goal edit 新目标"
    # 空文本确认 = 取消不合成
    n = len(acts)
    card._click_edit()
    card._edit_input.setText("   ")
    card._confirm_edit()
    assert len(acts) == n


def test_card_objective_collapse(qtbot):
    from PySide6.QtCore import Qt

    card = GoalCard(lambda _t: None)
    qtbot.addWidget(card)
    card.show()  # mouseClick 需要可见 widget 才有真实几何
    long_obj = "x" * 100
    card.set_goal(_goal(objective=long_obj))
    assert card._objective.text() == long_obj[:80] + "…"  # 折叠：截断 + …
    qtbot.mouseClick(card._objective, Qt.MouseButton.LeftButton)
    assert card._objective.text() == long_obj  # 点击展开全文
    qtbot.mouseClick(card._objective, Qt.MouseButton.LeftButton)
    assert card._objective.text().endswith("…")
    # 短 objective 不截断
    card.set_goal(_goal(objective="短目标"))
    assert card._objective.text() == "短目标"


# ---------- ② 窗口级：AC1 全链路（出现/pause 不续跑/resume 恢复/clear 消失）


def test_card_appears_after_goal_set(qapp, goal_store):
    win, p, rt = _win(qapp)
    try:
        assert win.goal_card.isHidden()  # 无目标不显示
        goals.goal_set(thread_id="m1", objective="修好 CI", max_turns=20,
                       token_budget=1000)
        win._switch_to("m1")  # 切会话 → 卡片刷新出现
        assert not win.goal_card.isHidden()
        g = goals.goal_status(thread_id="m1")
        assert f"回合 {g.turns_used}/{g.max_turns}" in win.goal_card._progress.text()
        assert "修好 CI" in win.goal_card._objective.text()
        assert g.token_budget == 1000 and "tokens 0/1000" in win.goal_card._progress.text()
    finally:
        win.close()
        cleanup_home(rt._home)


def test_card_pause_resume_clear_loop(qapp, goal_store, monkeypatch):
    """AC1 全链路：卡片按钮 → /goal 命令面 → 状态机；pause 后不再续跑、resume 恢复、
    clear 卡片消失。"""
    win, p, rt = _win(qapp)
    try:
        calls: list = []
        _fake_turns(monkeypatch, calls)  # 普通轮 complete+1 工具；续跑轮 cancel 断链
        goals.goal_set(thread_id="m1", objective="修好 CI", max_turns=5)
        win._switch_to("m1")
        assert not win.goal_card.isHidden()

        # pause（卡片按钮）→ 状态行/卡片同点刷新为已暂停
        win.goal_card._btn_pause.click()
        assert wait_until(
            lambda: goals.goal_status(thread_id="m1").status == goals.GOAL_PAUSED
            and "已暂停" in win.goal_card._status_label.text(),
            timeout=8.0,
        )
        # pause 后不再续跑：普通回合收口后无任何 [目标 续跑轮
        assert p.start_turn("m1", "任务") == "started"
        assert wait_until(lambda: not p.gate.is_running("m1"), timeout=8.0)
        assert not any(t.startswith("[目标") for _tid, t in calls)

        # resume（卡片按钮）→ active；resume 自带续跑重启 kick（goal_kick_prompt
        # resume 语义 → continuation_prompt）——fake cancel 断链，恰 1 轮：
        # calls == [任务, K0] 且 gate 空闲才算静默（钉死 n0，杜绝与 kick 轮竞态）
        win.goal_card._btn_resume.click()
        assert wait_until(
            lambda: goals.goal_status(thread_id="m1").status == goals.GOAL_ACTIVE,
            timeout=8.0,
        )
        assert wait_until(
            lambda: len(calls) == 2 and not p.gate.is_running("m1"), timeout=8.0
        )
        assert p.start_turn("m1", "任务2") == "started"
        # 任务2（complete+1 工具）→ after_turn 续跑 kick K1（cancel 断链）→ 恰 4 轮静默
        assert wait_until(
            lambda: len(calls) == 4 and not p.gate.is_running("m1"), timeout=8.0,
        )
        assert calls[-1][0] == "m1" and calls[-1][1].startswith("[目标续跑")

        # clear（卡片按钮）→ 记录清除、卡片消失（此刻无在途回合——goals.json 无并发写）
        win.goal_card._btn_clear.click()
        assert wait_until(
            lambda: goals.goal_status(thread_id="m1") is None and win.goal_card.isHidden(),
            timeout=8.0,
        )
    finally:
        win.close()
        cleanup_home(rt._home)


# ---------- ③ AC2：续跑提示行出现且不刷屏（连续 3 轮至多 1 行）


def test_goal_hint_dedup_three_rounds(qapp, goal_store):
    """同签名（goal_id/status/类别）连续续跑 → 至多 1 行就地更新；状态变化才追加。"""
    win, p, rt = _win(qapp)
    try:
        goals.goal_set(thread_id="m1", objective="修好 CI", max_turns=5)
        win._switch_to("m1")
        pane = win.panes["m1"]
        for n in (1, 2, 3):
            win._on_goal_hint("m1", f"[目标续跑 {n}/5] 继续完成任务")
        hints = _hint_labels(pane)
        assert len(hints) == 1  # 连续 3 轮至多 1 行（AC2）
        assert hints[0].text() == "goal · 目标续跑 3/5"  # 就地更新到最新轮次
        # 状态变化（pause 后续跑轮签名变）→ 才追加新行（「状态变化时才再提示」）
        goals.goal_pause(thread_id="m1")
        win._on_goal_hint("m1", "[目标续跑 4/5] 继续完成任务")
        hints = _hint_labels(pane)
        assert len(hints) == 2
        assert hints[-1].text() == "goal · 目标续跑 4/5"
    finally:
        win.close()
        cleanup_home(rt._home)


def test_goal_hint_real_flow_single_line(qapp, goal_store, monkeypatch):
    """真链路集成：任务轮 → 3 连续跑（前 2 轮 complete、第 3 轮 cancel 断链）→
    消息流恰 1 行提示且更新到第 3 轮。"""
    win, p, rt = _win(qapp)
    try:
        calls: list = []
        _fake_turns(monkeypatch, calls, cont_outcomes=["complete", "complete"])
        goals.goal_set(thread_id="m1", objective="修好 CI", max_turns=5)
        win._switch_to("m1")
        pane = win.panes["m1"]
        assert p.start_turn("m1", "任务") == "started"
        assert wait_until(
            lambda: len(calls) == 4 and not p.gate.is_running("m1"), timeout=8.0,
        )
        # 提示行去重收敛（信号 queued，等最终文案就位）
        assert wait_until(
            lambda: len(_hint_labels(pane)) == 1
            and _hint_labels(pane)[0].text() == "goal · 目标续跑 3/5",
            timeout=8.0,
        )
        assert len(_hint_labels(pane)) == 1  # 连续 3 轮续跑至多 1 行（AC2 集成实证）
        assert len(calls) == 4  # 任务轮 + 3 连续跑（第 3 轮 cancel 断链，无第 4 轮）
    finally:
        win.close()
        cleanup_home(rt._home)


# ---------- ④ AC3：无目标 / 终态 / 侧会话


def test_no_goal_cards_hidden(qapp, goal_store):
    win, p, rt = _win(qapp)
    try:
        win._switch_to("m1")
        assert win.goal_card.isHidden() and win.side_goal_card.isHidden()
    finally:
        win.close()
        cleanup_home(rt._home)


def test_terminal_state_clear_only(qapp, goal_store):
    win, p, rt = _win(qapp)
    try:
        goals.goal_set(thread_id="m1", objective="修好 CI", max_turns=5)
        goals.goal_complete(thread_id="m1", audit_evidence="测试全绿")
        win._switch_to("m1")
        card = win.goal_card
        assert not card.isHidden()
        assert "已完成" in card._status_label.text()
        assert card._btn_pause.isHidden() and card._btn_resume.isHidden()
        assert card._btn_edit.isHidden() and not card._btn_clear.isHidden()
        assert "测试全绿" in card._note.text()  # 完成证据注记（goal_text 同源字段）
    finally:
        win.close()
        cleanup_home(rt._home)


def test_side_session_shows_mainline_goal(qapp, goal_store):
    """侧会话显示主线目标（#119 口径）：侧槽卡片绑主线 tid、显主线 goal。"""
    win, p, rt = _win(qapp)
    try:
        permissions.side_open(rt.permission_state, "s1", "m1")
        goals.goal_set(thread_id="m1", objective="修好 CI", max_turns=5)
        win._switch_to("m1")
        win._switch_to("s1")
        assert not win.side_goal_card.isHidden()
        assert win.side_goal_card.bound_tid == "m1"  # 侧槽卡绑主线 tid
        assert "修好 CI" in win.side_goal_card._objective.text()
        g = goals.goal_status(thread_id="m1")
        assert f"回合 {g.turns_used}/{g.max_turns}" in win.side_goal_card._progress.text()
        # 主线槽卡片同样显示主线目标；side 自身无 goal 记录
        assert not win.goal_card.isHidden()
        assert goals.goal_status(thread_id="s1") is None
    finally:
        win.close()
        cleanup_home(rt._home)