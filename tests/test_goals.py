"""goal 核心存储/状态机测试（src.goals）。

Seam: goals.py 公开 API（goal_set/pause/resume/clear/status/complete/mark_budget
/note_turn + should_continue/continuation_decision + 双 prompt + after_turn/AfterTurnResult 收口 + goals.json 存储）
与 src.config 的 goals.max_turns 解析。全部用例显式传 path 或 monkeypatch，
绝不碰真实 ~/.jarvis；目录自建 .scratch/goal-test-tmp（禁 tmp_path/tempfile）。
"""
import json
import os
import shutil
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest

from src import goals as g
from src.config import load_config

BASE = Path(__file__).resolve().parent.parent / ".scratch" / "goal-test-tmp"


@contextmanager
def _tmp_dir(name="goals"):
    """自建目录（WinError5 中毒纪律）；调用方负责用 path 参数传 goals.json 位置。"""
    d = BASE / f"{name}-{uuid.uuid4().hex[:8]}"
    os.makedirs(d)
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


class _Turn:
    """should_continue 的鸭子类型 turn（.outcome/.tool_calls_count/.last_usage/.termination_source #47）。"""

    def __init__(self, outcome="ok", tool_calls_count=1, last_usage=None, termination_source=None):
        self.outcome = outcome
        self.tool_calls_count = tool_calls_count
        self.last_usage = last_usage
        self.termination_source = termination_source


def _ts(outcome, src, tools=1):
    """#47: 带轮终止源的鸭子 turn（src ∈ step-cap / interrupt-pending / user-cancel / None）。"""
    return _Turn(outcome=outcome, tool_calls_count=tools, termination_source=src)


CTX = {"thread_id": "t1", "plan_mode": False, "pending_interrupt": False, "empty_turn_count": 0}


@pytest.fixture()
def goal_dir():
    with _tmp_dir() as d:
        yield Path(d) / "goals.json"


# ---------------------------------------------------------------- 状态机


def test_goal_set_defaults(goal_dir):
    """set → active，默认 max_turns=200，goal_id=1，turns_used=0。"""
    goal = g.goal_set(path=goal_dir, thread_id="t1", objective="做完 spec 关票")
    assert goal.status == g.GOAL_ACTIVE
    assert goal.goal_id == 1
    assert goal.max_turns == 200
    assert goal.turns_used == 0
    assert goal.completed_at is None
    assert goal.audit_evidence is None


def test_pause_resume_cycle(goal_dir):
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    paused = g.goal_pause(path=goal_dir, thread_id="t1")
    assert paused.status == g.GOAL_PAUSED
    active = g.goal_resume(path=goal_dir, thread_id="t1")
    assert active.status == g.GOAL_ACTIVE


def test_double_pause_raises_plain_goal_error(goal_dir):
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    g.goal_pause(path=goal_dir, thread_id="t1")
    with pytest.raises(g.GoalError) as exc_info:
        g.goal_pause(path=goal_dir, thread_id="t1")
    assert type(exc_info.value) is g.GoalError


def test_resume_on_active_raises_plain_goal_error(goal_dir):
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    with pytest.raises(g.GoalError) as exc_info:
        g.goal_resume(path=goal_dir, thread_id="t1")
    assert type(exc_info.value) is g.GoalError


def test_terminal_pause_resume_mark_raises(goal_dir):
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    g.goal_mark_budget_exhausted(path=goal_dir, thread_id="t1")
    for fn in (g.goal_pause, g.goal_resume, g.goal_complete, g.goal_mark_budget_exhausted):
        with pytest.raises(g.TerminalGoalError):
            kwargs = {"audit_evidence": "x"} if fn is g.goal_complete else {}
            fn(path=goal_dir, thread_id="t1", **kwargs)


def test_mutators_without_record_raise_no_goal(goal_dir):
    for fn, kwargs in (
        (g.goal_pause, {}),
        (g.goal_resume, {}),
        (g.goal_clear, {}),
        (g.goal_complete, {"audit_evidence": "x"}),
        (g.goal_mark_budget_exhausted, {}),
        (g.goal_note_turn, {}),
    ):
        with pytest.raises(g.NoGoalError):
            fn(path=goal_dir, thread_id="t9", **kwargs)


def test_goal_clear_returns_goal_then_no_goal(goal_dir):
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    deleted = g.goal_clear(path=goal_dir, thread_id="t1")
    assert deleted.objective == "o"
    assert deleted.status == g.GOAL_ACTIVE
    assert g.goal_status(path=goal_dir, thread_id="t1") is None
    with pytest.raises(g.NoGoalError):
        g.goal_clear(path=goal_dir, thread_id="t1")


def test_empty_objective_raises_plain_goal_error(goal_dir):
    with pytest.raises(g.GoalError) as exc_info:
        g.goal_set(path=goal_dir, thread_id="t1", objective="   ")
    assert type(exc_info.value) is g.GoalError


def test_set_on_active_or_paused_raises_exists(goal_dir):
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    with pytest.raises(g.GoalExistsError):
        g.goal_set(path=goal_dir, thread_id="t1", objective="again")
    g.goal_pause(path=goal_dir, thread_id="t1")
    with pytest.raises(g.GoalExistsError):
        g.goal_set(path=goal_dir, thread_id="t1", objective="again")


def test_set_on_terminal_raises(goal_dir):
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    g.goal_complete(path=goal_dir, thread_id="t1", audit_evidence="evidence")
    with pytest.raises(g.TerminalGoalError):
        g.goal_set(path=goal_dir, thread_id="t1", objective="again")


# ---------------------------------------------------------------- edit (#29)


def test_edit_active_bumps_version_keeps_state(goal_dir):
    """#29: edit = objective 原地替换 + goal_id+1；status/turns_used/max_turns 保留。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="A")
    g.goal_note_turn(path=goal_dir, thread_id="t1")
    edited = g.goal_edit(path=goal_dir, thread_id="t1", objective="B")
    assert edited.objective == "B"
    assert edited.goal_id == 2
    assert edited.status == g.GOAL_ACTIVE
    assert edited.turns_used == 1
    assert edited.max_turns == 200


def test_edit_paused_stays_paused(goal_dir):
    g.goal_set(path=goal_dir, thread_id="t1", objective="A")
    g.goal_pause(path=goal_dir, thread_id="t1")
    edited = g.goal_edit(path=goal_dir, thread_id="t1", objective="B")
    assert edited.status == g.GOAL_PAUSED
    assert edited.objective == "B"
    assert edited.goal_id == 2


def test_edit_without_record_raises_no_goal(goal_dir):
    with pytest.raises(g.NoGoalError):
        g.goal_edit(path=goal_dir, thread_id="t9", objective="B")


def test_edit_on_complete_raises_terminal(goal_dir):
    g.goal_set(path=goal_dir, thread_id="t1", objective="A")
    g.goal_complete(path=goal_dir, thread_id="t1", audit_evidence="done")
    with pytest.raises(g.TerminalGoalError):
        g.goal_edit(path=goal_dir, thread_id="t1", objective="B")


def test_edit_on_budget_limited_raises_terminal(goal_dir):
    g.goal_set(path=goal_dir, thread_id="t2", objective="A")
    g.goal_mark_budget_exhausted(path=goal_dir, thread_id="t2")
    with pytest.raises(g.TerminalGoalError):
        g.goal_edit(path=goal_dir, thread_id="t2", objective="B")


def test_edit_stale_version_raises(goal_dir):
    g.goal_set(path=goal_dir, thread_id="t1", objective="A")
    g.goal_edit(path=goal_dir, thread_id="t1", objective="B", expected_goal_id=1)
    with pytest.raises(g.StaleGoalVersion):
        g.goal_edit(path=goal_dir, thread_id="t1", objective="C", expected_goal_id=1)


def test_edit_blank_objective_raises_plain_goal_error(goal_dir):
    g.goal_set(path=goal_dir, thread_id="t1", objective="A")
    with pytest.raises(g.GoalError) as exc_info:
        g.goal_edit(path=goal_dir, thread_id="t1", objective="   ")
    assert type(exc_info.value) is g.GoalError
    assert "不能为空" in str(exc_info.value)


def test_change_prompt_renders_untrusted_marker():
    """#29: 续跑变更行 [目标变更]，untrusted 标记（模型当作用户指令读）+ complete_goal 纪律。"""
    text = g.goal_change_prompt(g.Goal("t1", 1, "目标O", g.GOAL_ACTIVE, 1, 3))
    assert text.startswith("[目标变更] ")
    assert "新目标：目标O" in text
    assert "用户指令" in text
    assert "complete_goal" in text


def test_change_prompt_braces_in_objective_no_crash():
    goal = g.Goal("t1", 1, "fix {CI} build", g.GOAL_ACTIVE, 1, 5)
    text = g.goal_change_prompt(goal)
    assert "fix {CI} build" in text


def test_input_label_goal_change_prefix():
    assert g.goal_input_label("[目标变更] 新目标：x") == "目标变更"


def test_input_label_regressions():
    assert g.goal_input_label("[目标续跑 1/5] 自动续跑目标「o」。") == "目标续跑 1/5"
    assert g.goal_input_label("[目标预算耗尽 5/5] 最后一续跑轮") == "目标收尾 5/5"
    assert g.goal_input_label("[目标续跑 1/∞] 自动续跑目标「o」。") == "目标续跑 1/∞"
    assert g.goal_input_label("[目标预算耗尽 9/∞] 收尾") == "目标收尾 9/∞"
    assert g.goal_input_label("普通用户消息") is None
    assert g.goal_input_label(None) is None


# ---------------------------------------------------------------- complete


def test_complete_records_evidence_and_timestamp(goal_dir):
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    done = g.goal_complete(path=goal_dir, thread_id="t1", audit_evidence="测试 42 全绿")
    assert done.status == g.GOAL_COMPLETE
    assert done.audit_evidence == "测试 42 全绿"
    assert done.completed_at is not None and done.completed_at.endswith("+00:00")


def test_complete_from_paused_ok(goal_dir):
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    g.goal_pause(path=goal_dir, thread_id="t1")
    done = g.goal_complete(path=goal_dir, thread_id="t1", audit_evidence="done")
    assert done.status == g.GOAL_COMPLETE


def test_complete_blank_evidence_raises(goal_dir):
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    with pytest.raises(g.EvidenceRequiredError):
        g.goal_complete(path=goal_dir, thread_id="t1", audit_evidence="   ")


def test_complete_no_record_blank_evidence_raises_evidence_not_no_goal(goal_dir):
    """evidence 空检查在 _require_record 之前：无记录 + 空证据 → EvidenceRequiredError。"""
    with pytest.raises(g.EvidenceRequiredError):
        g.goal_complete(path=goal_dir, thread_id="t-none", audit_evidence="")


# ---------------------------------------------------------------- note_turn 钳顶


def test_goal_note_turn_clamps_to_max(goal_dir):
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=2)
    assert g.goal_note_turn(path=goal_dir, thread_id="t1").turns_used == 1
    assert g.goal_note_turn(path=goal_dir, thread_id="t1").turns_used == 2
    assert g.goal_note_turn(path=goal_dir, thread_id="t1").turns_used == 2


def test_goal_note_turn_unlimited_no_clamp(goal_dir):
    """#23: max_turns=0 不限档不钳顶，note_turn 如实递增。"""
    g.goal_set(path=goal_dir, thread_id="u1", objective="o", max_turns=0)
    assert g.goal_note_turn(path=goal_dir, thread_id="u1").turns_used == 1
    assert g.goal_note_turn(path=goal_dir, thread_id="u1").turns_used == 2
    assert g.goal_note_turn(path=goal_dir, thread_id="u1").turns_used == 3


# ---------------------------------------------------------------- goal_id 序列 / 墓碑 / 乐观版本


def test_goal_id_sequence_across_set_clear(goal_dir):
    """goal_id 序列 1→2→3（clear 后 int 墓碑保持 +1 序列）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="a")
    g.goal_clear(path=goal_dir, thread_id="t1")
    g2 = g.goal_set(path=goal_dir, thread_id="t1", objective="b", expected_goal_id=0)
    assert g2.goal_id == 2
    g.goal_clear(path=goal_dir, thread_id="t1", expected_goal_id=2)
    g3 = g.goal_set(path=goal_dir, thread_id="t1", objective="c")
    assert g3.goal_id == 3


def test_stale_after_clear_tombstone_keeps_version(goal_dir):
    """clear 后墓碑=最后 goal_id：expected=旧 id → Stale；expected=0（无记录哨兵）→ ok。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="a")
    g.goal_clear(path=goal_dir, thread_id="t1")
    with pytest.raises(g.StaleGoalVersion):
        g.goal_set(path=goal_dir, thread_id="t1", objective="b", expected_goal_id=1)
    g2 = g.goal_set(path=goal_dir, thread_id="t1", objective="b", expected_goal_id=0)
    assert g2.goal_id == 2


def test_stale_against_existing_record(goal_dir):
    g.goal_set(path=goal_dir, thread_id="t1", objective="a")
    g.goal_clear(path=goal_dir, thread_id="t1")
    g.goal_set(path=goal_dir, thread_id="t1", objective="b", expected_goal_id=0)  # 现记录 id=2
    with pytest.raises(g.StaleGoalVersion):
        g.goal_pause(path=goal_dir, thread_id="t1", expected_goal_id=1)


def test_no_record_with_expected_nonzero_stale(goal_dir):
    """全新线程引用了不存在的 goal_id → Stale（不静默覆盖）。"""
    with pytest.raises(g.StaleGoalVersion):
        g.goal_set(path=goal_dir, thread_id="t-new", objective="x", expected_goal_id=7)


def test_cross_thread_tombstones_preserved(goal_dir):
    """其他线程写路径经 raw-map 回写：各自墓碑独立递增。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="a")
    g.goal_set(path=goal_dir, thread_id="t2", objective="b")
    g.goal_clear(path=goal_dir, thread_id="t1")  # t1 墓碑=1
    g.goal_clear(path=goal_dir, thread_id="t2")  # t2 墓碑=1
    g.goal_set(path=goal_dir, thread_id="t2", objective="c", expected_goal_id=0)  # t2 → 2
    g1 = g.goal_set(path=goal_dir, thread_id="t1", objective="d", expected_goal_id=0)
    assert g1.goal_id == 2  # t1 墓碑未被 t2 写路径丢失


# ---------------------------------------------------------------- max_turns 钳制


def test_goal_set_max_turns_clamp_and_fallback(goal_dir):
    assert g.goal_set(path=goal_dir, thread_id="m1", objective="o", max_turns=9).max_turns == 9
    g.goal_clear(path=goal_dir, thread_id="m1")
    assert g.goal_set(path=goal_dir, thread_id="m2", objective="o", max_turns=0).max_turns == 0
    g.goal_clear(path=goal_dir, thread_id="m2")
    assert g.goal_set(path=goal_dir, thread_id="m3", objective="o", max_turns=99999).max_turns == 9999
    g.goal_clear(path=goal_dir, thread_id="m3")
    assert g.goal_set(path=goal_dir, thread_id="m4", objective="o", max_turns="x").max_turns == 200
    g.goal_clear(path=goal_dir, thread_id="m4")
    assert g.goal_set(path=goal_dir, thread_id="m5", objective="o", max_turns=-5).max_turns == 0


# ---------------------------------------------------------------- should_continue 全真值表


def _goal(status=g.GOAL_ACTIVE, turns=1, max_turns=5):
    return g.Goal("t1", 1, "o", status, turns, max_turns)


def test_should_continue_all_true():
    assert g.should_continue(_goal(), _Turn("ok", 3), CTX) is True


def test_should_continue_replay_outcome_still_continues():
    """replay 快路径不算断链，照常续。"""
    assert g.should_continue(_goal(), _Turn("replay", 1), CTX) is True


def test_should_continue_unlimited_budget():
    """#23: max_turns=0 不限档，turns_used 再大也恒续。"""
    assert g.should_continue(_goal(turns=99, max_turns=0), _Turn("ok", 3), CTX) is True


@pytest.mark.parametrize("case", [
    ("none-goal", lambda turn, ctx: g.should_continue(None, turn, ctx), "无 goal"),
    ("paused", lambda turn, ctx: g.should_continue(_goal(status=g.GOAL_PAUSED), turn, ctx), "非 active"),
    ("complete", lambda turn, ctx: g.should_continue(_goal(status=g.GOAL_COMPLETE), turn, ctx), "终态"),
    ("budget-limited", lambda turn, ctx: g.should_continue(_goal(status=g.GOAL_BUDGET_LIMITED), turn, ctx), "终态"),
    ("turns-exhausted", lambda turn, ctx: g.should_continue(_goal(turns=5, max_turns=5), turn, ctx), "预算耗尽"),
    ("cancel", lambda turn, ctx: g.should_continue(_goal(), _Turn("cancel", 1), ctx), "cancel 断链"),
    ("abandon", lambda turn, ctx: g.should_continue(_goal(), _Turn("abandon", 1), ctx), "abandon 断链"),
    ("empty-turns-3", lambda turn, ctx: g.should_continue(_goal(), _Turn("ok", 0), {**CTX, "empty_turn_count": 3}), "3 连空回合"),
    ("plan-mode", lambda turn, ctx: g.should_continue(_goal(), _Turn("ok", 1), {**CTX, "plan_mode": True}), "Plan 模式"),
    ("pending-interrupt", lambda turn, ctx: g.should_continue(_goal(), _Turn("ok", 1), {**CTX, "pending_interrupt": True}), "悬挂 interrupt"),
    ("sched-thread", lambda turn, ctx: g.should_continue(_goal(), _Turn("ok", 1), {**CTX, "thread_id": "sched-123"}), "定时线程"),
])
def test_should_continue_false_table(case):
    name, fn, _why = case
    assert fn(_Turn("ok", 1), CTX) is False, name


def test_goal_turns_exhausted_table():
    """#23: goal_turns_exhausted 真值表——0=不限恒 False；goal=None 也 False。"""
    assert g.goal_turns_exhausted(None) is False
    assert g.goal_turns_exhausted(_goal(turns=0, max_turns=0)) is False
    assert g.goal_turns_exhausted(_goal(turns=99, max_turns=0)) is False
    assert g.goal_turns_exhausted(_goal(turns=4, max_turns=5)) is False
    assert g.goal_turns_exhausted(_goal(turns=5, max_turns=5)) is True


# ---------------------------------------------------------------- #25 空回合容忍


def test_should_continue_empty_turn_tolerance():
    """#25: 零工具调用 × 空回合计数真值表——3 连才断链。"""
    for count in (0, 1, 2):
        assert g.should_continue(_goal(), _Turn("ok", 0), {**CTX, "empty_turn_count": count}) is True, count
    for count in (3, 4):
        assert g.should_continue(_goal(), _Turn("ok", 0), {**CTX, "empty_turn_count": count}) is False, count
    assert g.should_continue(_goal(), _Turn("ok", 1), {**CTX, "empty_turn_count": 3}) is True


def test_empty_turn_counter_funcs():
    """#25: 计数函数——递增 / 非空清零 / goal_id=None 不写 / thread 隔离 / goal 隔离 / 只读 / 清理。"""
    assert g.note_turn_activity("th", 1, True) == 0
    assert g.note_turn_activity("th", 1, False) == 1
    assert g.note_turn_activity("th", 1, False) == 2
    assert g.note_turn_activity("th", 1, True) == 0
    assert g.note_turn_activity("th", None, False) == 0
    assert g.empty_turn_count("th", 1) == 0
    assert g.empty_turn_count("th") == 0
    g.note_turn_activity("th-a", 1, False)
    g.note_turn_activity("th-b", 1, False)
    assert g.empty_turn_count("th-a", 1) == 1
    assert g.empty_turn_count("th-b", 1) == 1
    assert g.note_turn_activity("th-a", 2, False) == 1
    assert g.empty_turn_count("th-a", 1) == 1
    g.clear_empty_turns("th-a")
    assert g.empty_turn_count("th-a", 1) == 0
    assert g.empty_turn_count("th-b", 1) == 1
    g.clear_empty_turns()
    assert g.empty_turn_count("th-b", 1) == 0


def test_empty_turn_nudge_text():
    """#25: nudge 精确文案（前端 goal_text 与测试断言依赖字面量）。"""
    assert g.empty_turn_nudge(1) == "1/3 连空回合。请继续推进目标。"
    assert g.empty_turn_nudge(2) == "2/3 连空回合。请继续推进目标。"


def test_decision_empty_turns_nudge_then_stop():
    """#25: 前 2 空回合 continuation + nudge 尾注；第 3 空回合 none + 留痕 reason。"""
    r1 = g.continuation_decision(_goal(turns=1, max_turns=5), _Turn("ok", 0), {**CTX, "empty_turn_count": 1})
    assert r1.kind == "continuation"
    assert r1.prompt.endswith(g.empty_turn_nudge(1))
    r2 = g.continuation_decision(_goal(turns=2, max_turns=5), _Turn("ok", 0), {**CTX, "empty_turn_count": 2})
    assert r2.kind == "continuation"
    assert r2.prompt.endswith(g.empty_turn_nudge(2))
    r3 = g.continuation_decision(_goal(turns=3, max_turns=5), _Turn("ok", 0), {**CTX, "empty_turn_count": 3})
    assert r3.kind == "none"
    assert r3.reason == g.EMPTY_TURN_STOP_REASON
    assert "零工具调用" in r3.reason


def test_decision_nonempty_turn_ignores_stale_count():
    """#25: 非空回合（任一工具调用）即使 ctx 计数 >=3 也照常续跑（计数本应已被非空回合清零）。"""
    d = g.continuation_decision(_goal(turns=1, max_turns=5), _Turn("ok", 1), {**CTX, "empty_turn_count": 3})
    assert d.kind == "continuation"
    assert "连空回合" not in d.prompt


def test_decision_budget_branch_no_nudge():
    """#25: budget 分支（回合预算收尾轮）不附空回合 nudge。"""
    d = g.continuation_decision(_goal(turns=4, max_turns=5), _Turn("ok", 0), {**CTX, "empty_turn_count": 1})
    assert d.kind == "budget"
    assert "连空回合" not in d.prompt


# ---------------------------------------------------------------- continuation_decision


def test_decision_none_for_missing_goal():
    d = g.continuation_decision(None, _Turn("ok", 1), CTX)
    assert d.kind == "none" and d.reason and d.prompt is None


def test_decision_continuation_next_turns():
    d = g.continuation_decision(_goal(turns=2, max_turns=5), _Turn("ok", 2), CTX)
    assert d.kind == "continuation"
    assert d.new_turns_used == 3
    assert "3/5" in d.prompt and "complete_goal" in d.prompt


def test_decision_budget_at_last_turn():
    d = g.continuation_decision(_goal(turns=4, max_turns=5), _Turn("ok", 1), CTX)
    assert d.kind == "budget"
    assert d.new_turns_used == 5
    assert "禁止开新工作" in d.prompt


def test_decision_none_when_budget_exhausted():
    d = g.continuation_decision(_goal(turns=5, max_turns=5), _Turn("ok", 1), CTX)
    assert d.kind == "none" and d.reason


def test_decision_unlimited_never_budget():
    """#23: 不限档不出 budget 决策，turns_used 远超亦按 continuation 记账 +1。"""
    d = g.continuation_decision(_goal(turns=99, max_turns=0), _Turn("ok", 1), CTX)
    assert d.kind == "continuation"
    assert d.new_turns_used == 100
    assert "100/∞" in d.prompt


# ---------------------------------------------------------------- prompt 渲染


def test_continuation_prompt_renders_discipline():
    text = g.continuation_prompt(_goal(turns=1, max_turns=3), 2)
    assert "2/3" in text
    assert "o" in text
    assert "complete_goal" in text
    assert "微调参数≠换方案" in text
    assert "harness" in text
    # #26 保真禁令：续跑不得缩小目标、不得更改成功标准
    assert "不得缩小目标" in text
    assert "完成判定以原始 objective 为准" in text
    # #68 增量核对 + 接棒语义（消除续跑原地打转）
    assert "只核对未完成条目" in text
    assert "不重做" in text
    assert "不要从头再来" in text


def test_budget_prompt_renders_handoff():
    text = g.budget_prompt(_goal(turns=4, max_turns=5), 5)
    assert "5/5" in text
    assert "禁止开新工作" in text
    assert "## 已完成" in text and "## 未完成" in text and "## 下一步" in text
    # #26 保真禁令：不得因预算将尽标 complete，未完成写入报告与下一步
    assert "不得因预算将尽" in text
    assert "未完成部分写入报告与下一步" in text


# ---------------------------------------------------------------- 存储层


def test_atomic_write_leaves_no_tmp(goal_dir):
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    leftovers = [n for n in os.path.dirname(goal_dir) if n.endswith(".tmp")]
    assert leftovers == []


def test_chinese_objective_stays_readable(goal_dir):
    g.goal_set(path=goal_dir, thread_id="t1", objective="整理周报并归档到 vault")
    raw = goal_dir.read_text(encoding="utf-8")
    assert "整理周报并归档到 vault" in raw


def test_corrupt_goals_file_returns_empty(goal_dir):
    goal_dir.write_text("{bad json", encoding="utf-8")
    assert g.load_goals(goal_dir) == {}


def test_top_level_list_returns_empty(goal_dir):
    goal_dir.write_text("[1, 2]", encoding="utf-8")
    assert g.load_goals(goal_dir) == {}


def test_missing_goals_file_returns_empty(goal_dir):
    assert g.load_goals(goal_dir) == {}


def test_tombstone_values_filtered_by_load_goals(goal_dir):
    """int 墓碑不入 load_goals（状态查询视角 = 无记录），但序列保留。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="a")
    g.goal_clear(path=goal_dir, thread_id="t1")
    assert g.load_goals(goal_dir) == {}
    assert g.goal_status(path=goal_dir, thread_id="t1") is None


def test_goals_path_uses_user_home(monkeypatch):
    home = Path(".scratch/goal-test-tmp/home")
    home.mkdir(parents=True, exist_ok=True)
    try:
        monkeypatch.setattr(g, "user_home", lambda: home)
        assert g.goals_path() == home / g.GOALS_FILENAME
    finally:
        shutil.rmtree(home, ignore_errors=True)


# ---------------------------------------------------------------- config 解析


ENV_OVERRIDES = {
    "BASE_URL": "https://example.com/v1",
    "API_KEY": "sk-test",
    "MODEL_ID": "test-model",
    "TAVILY_KEY": "tvly-test",
}


@pytest.mark.parametrize("goals_section, expected", [
    ({}, 200),
    ({"max_turns": 9}, 9),
    ({"max_turns": 0}, 0),
    ({"max_turns": -5}, 0),
    ({"max_turns": 99999}, 9999),
    ({"max_turns": "x"}, 200),
])
def test_config_goals_max_turns(goals_section, expected, monkeypatch):
    with _tmp_dir("home") as home, _tmp_dir("proj") as proj:
        monkeypatch.setenv("JARVIS_HOME", str(home))
        json_file = Path(proj) / "jarvis.json"
        data = {"goals": goals_section} if goals_section else {}
        json_file.write_text(json.dumps(data), encoding="utf-8")
        cfg = load_config(json_file=json_file, env_overrides=ENV_OVERRIDES)
        assert cfg.goals_max_turns == expected


def test_config_goals_non_dict_falls_back(monkeypatch):
    """goals 段非 dict → 回落默认 200。"""
    with _tmp_dir("home") as home, _tmp_dir("proj") as proj:
        monkeypatch.setenv("JARVIS_HOME", str(home))
        json_file = Path(proj) / "jarvis.json"
        json_file.write_text(json.dumps({"goals": "boom"}), encoding="utf-8")
        cfg = load_config(json_file=json_file, env_overrides=ENV_OVERRIDES)
        assert cfg.goals_max_turns == 200


@pytest.mark.parametrize("goals_section, expected", [
    ({}, None),
    ({"token_budget": 5000}, 5000),
    ({"token_budget": 0}, 0),
    ({"token_budget": -5}, 0),
    ({"token_budget": 99999999999}, 9999999999),
    ({"token_budget": "x"}, None),
])
def test_config_goals_token_budget(goals_section, expected, monkeypatch):
    """#24: jarvis.json goals.token_budget 解析（缺省 None=不限；钳 [0, 9999999999]；非数字回落 None）。"""
    with _tmp_dir("home") as home, _tmp_dir("proj") as proj:
        monkeypatch.setenv("JARVIS_HOME", str(home))
        json_file = Path(proj) / "jarvis.json"
        data = {"goals": goals_section} if goals_section else {}
        json_file.write_text(json.dumps(data), encoding="utf-8")
        cfg = load_config(json_file=json_file, env_overrides=ENV_OVERRIDES)
        assert cfg.goals_token_budget == expected


# ---------------------------------------------------------------- after_turn 收口


@pytest.fixture()
def _home(goal_dir, monkeypatch):
    """after_turn 无 path 参 → 模块全局 goals_path 隔离到 goal_dir（禁碰真实 ~/.jarvis）。"""
    monkeypatch.setattr(g, "goals_path", lambda: goal_dir)


def test_after_turn_continuation_notes_and_prompts(goal_dir, _home):
    """续跑轮：goal_note_turn 记账 + continuation prompt（前缀 [目标续跑 1/5]），无预算标记。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)
    r = g.after_turn("t1", _Turn(), "干活")
    assert r.kind == "continuation"
    assert r.prompt.startswith("[目标续跑 1/5]")
    assert g.goal_status(path=goal_dir, thread_id="t1").turns_used == 1
    assert r.budget_marked is False


def test_after_turn_budget_decision_clamps(goal_dir, _home):
    """末轮判定 kind=budget（[目标预算耗尽 2/2]），turns_used 钳顶，终态标记留给交接轮。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=2)
    g.goal_note_turn(path=goal_dir, thread_id="t1")
    r = g.after_turn("t1", _Turn(), "干活")
    assert r.kind == "budget"
    assert r.prompt.startswith("[目标预算耗尽 2/2]")
    assert g.goal_status(path=goal_dir, thread_id="t1").turns_used == 2
    assert r.budget_marked is False


def test_after_turn_no_goal_is_none(goal_dir, _home):
    """无目标记录 -> kind=none，prompt 与 budget_marked 均为空。"""
    r = g.after_turn("t1", _Turn(), "干活")
    assert r.kind == "none"
    assert r.prompt is None
    assert r.budget_marked is False


def test_after_turn_cancel_not_counted(goal_dir, _home):
    """cancel 收尾 -> none，不记账（turns_used 保持 0）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)
    r = g.after_turn("t1", _Turn(outcome="cancel"), "干活")
    assert r.kind == "none"
    assert r.prompt is None
    assert g.goal_status(path=goal_dir, thread_id="t1").turns_used == 0


def test_after_turn_plan_mode_none(goal_dir, _home):
    """Plan 模式 -> none，不记账。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)
    r = g.after_turn("t1", _Turn(), "干活", plan_mode=True)
    assert r.kind == "none"
    assert r.prompt is None
    assert g.goal_status(path=goal_dir, thread_id="t1").turns_used == 0


def test_after_turn_pending_interrupt_none(goal_dir, _home):
    """HITL 悬挂中断 -> none，不记账。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)
    r = g.after_turn("t1", _Turn(), "干活", pending_interrupt=True)
    assert r.kind == "none"
    assert r.prompt is None
    assert g.goal_status(path=goal_dir, thread_id="t1").turns_used == 0


def test_after_turn_inactive_suppresses_but_budget_ungated(goal_dir, _home):
    """active=False：记账与 prompt 双抑制（turns_used 保持 0）；预算终态标记不受 active 门控。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)
    r1 = g.after_turn("t1", _Turn(), "干活", active=False)
    assert r1.kind == "continuation"
    assert r1.prompt is None
    assert r1.budget_marked is False
    assert g.goal_status(path=goal_dir, thread_id="t1").turns_used == 0
    r2 = g.after_turn("t1", _Turn(), "[目标预算耗尽 5/5] 收尾", active=False)
    assert r2.kind == "continuation"
    assert r2.budget_marked is True
    assert g.goal_status(path=goal_dir, thread_id="t1").status == g.GOAL_BUDGET_LIMITED


def test_after_turn_non_str_user_input_skips_budget_marker(goal_dir, _home):
    """user_input 非 str（list）-> 跳过预算标记判定，正常续跑。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)
    r = g.after_turn("t1", _Turn(), ["干活", {"type": "image"}])
    assert r.kind == "continuation"
    assert r.prompt is not None
    assert r.budget_marked is False


def test_after_turn_note_error_swallowed_prompt_kept(goal_dir, _home, monkeypatch):
    """goal_note_turn 抛 GoalError 被吞没，prompt 照常产出（续跑链不断）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)

    def _boom(**_kw):
        raise g.GoalError("存储不可用")

    monkeypatch.setattr(g, "goal_note_turn", _boom)
    r = g.after_turn("t1", _Turn(), "干活")
    assert r.kind == "continuation"
    assert r.prompt.startswith("[目标续跑 1/5]")
    assert r.budget_marked is False


def test_after_turn_terminal_mark_swallowed(goal_dir, _home):
    """终态 goal：kind=none（非 active 不续），预算标记吞没 TerminalGoalError。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=2)
    g.goal_mark_budget_exhausted(path=goal_dir, thread_id="t1")
    r = g.after_turn("t1", _Turn(), "[目标预算耗尽 2/2] 收尾")
    assert r.kind == "none"
    assert r.prompt is None
    assert r.budget_marked is False


def test_after_turn_no_record_budget_prefix_swallowed(goal_dir, _home):
    """无 goal 记录：kind=none，预算标记吞没 NoGoalError，budget_marked 仍 False。"""
    r = g.after_turn("t9", _Turn(), "[目标预算耗尽 1/1] 收尾")
    assert r.kind == "none"
    assert r.prompt is None
    assert r.budget_marked is False


# ---------------------------------------------------------------- #24 token budget


def _raw_goals(goal_dir):
    return json.loads(goal_dir.read_text(encoding="utf-8")) if goal_dir.exists() else {}


def test_goal_set_token_budget_persisted(goal_dir):
    """#24: goal_set(token_budget=5000) 落盘 token_budget=5000、tokens_used=0。"""
    goal = g.goal_set(path=goal_dir, thread_id="t1", objective="o", token_budget=5000)
    assert goal.token_budget == 5000
    assert goal.tokens_used == 0
    rec = _raw_goals(goal_dir)["t1"]
    assert rec["token_budget"] == 5000
    assert rec["tokens_used"] == 0


def test_goal_set_token_budget_default_none(goal_dir):
    """#24: 缺省 token_budget=None → 记录无 token_budget 键、tokens_used=0 恒写。"""
    goal = g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    assert goal.token_budget is None
    rec = _raw_goals(goal_dir)["t1"]
    assert "token_budget" not in rec
    assert rec["tokens_used"] == 0


@pytest.mark.parametrize("raw, expected", [
    (-7, 0),
    (99999999999, 9999999999),
    ("x", None),
])
def test_goal_set_token_budget_clamped_and_invalid(goal_dir, raw, expected):
    """#24: token_budget 非数字回落 None；数值钳 [0, 9999999999]。"""
    goal = g.goal_set(path=goal_dir, thread_id="t1", objective="o", token_budget=raw)
    assert goal.token_budget == expected
    g.goal_clear(path=goal_dir, thread_id="t1")


def test_goal_from_dict_missing_token_keys(goal_dir):
    """#24: 旧记录缺 token 键 → (token_budget=None, tokens_used=0)。"""
    raw = {
        "t1": {
            "thread_id": "t1", "goal_id": 1, "objective": "o",
            "status": g.GOAL_ACTIVE, "turns_used": 0, "max_turns": 200,
        }
    }
    goal_dir.write_text(json.dumps(raw), encoding="utf-8")
    goal = g.goal_status(path=goal_dir, thread_id="t1")
    assert goal.token_budget is None
    assert goal.tokens_used == 0


@pytest.mark.parametrize("budget, used, expected", [
    (0, 0, False),
    (50, 0, False),
    (0, 0, False),
    (99, 100, True),
    (100, 100, True),
    (150, 100, False),
    (0, 1, False),
    (1, 1, True),
])
def test_goal_tokens_exhausted_table(budget, used, expected):
    """#24: goal_tokens_exhausted 真值表（0=不限恒 False；used>=budget 才 True）。"""
    goal = g.Goal("t1", 1, "o", g.GOAL_ACTIVE, 0, 200, token_budget=budget, tokens_used=used)
    assert g.goal_tokens_exhausted(goal) is expected


def test_goal_tokens_exhausted_none_goal():
    assert g.goal_tokens_exhausted(None) is False


def test_should_continue_tokens_exhausted():
    """#24: token 耗尽 should_continue=False；未耗尽（99<100）仍 True。"""
    exhausted = g.Goal("t1", 1, "o", g.GOAL_ACTIVE, 1, 200, token_budget=100, tokens_used=100)
    assert g.should_continue(exhausted, _Turn(), CTX) is False
    alive = g.Goal("t1", 1, "o", g.GOAL_ACTIVE, 1, 200, token_budget=100, tokens_used=99)
    assert g.should_continue(alive, _Turn(), CTX) is True


def test_continuation_decision_tokens_budget():
    """#24: used=100/b=100/max_turns=200/turns=1 → kind=budget，prompt 为收尾交接轮。"""
    goal = g.Goal("t1", 1, "o", g.GOAL_ACTIVE, 1, 200, token_budget=100, tokens_used=100)
    d = g.continuation_decision(goal, _Turn(), CTX)
    assert d.kind == "budget"
    assert "禁止开新工作" in d.prompt
    assert d.new_turns_used == 2


def test_continuation_decision_turns_budget_first():
    """#24: turns 末轮（5/5）优先于 token 耗尽 → kind=none。"""
    goal = g.Goal("t1", 1, "o", g.GOAL_ACTIVE, 5, 5, token_budget=100, tokens_used=100)
    d = g.continuation_decision(goal, _Turn(), CTX)
    assert d.kind == "none"


def test_continuation_decision_tokens_alive_continues():
    """#24: 99<100 未耗尽 → 常规续跑。"""
    goal = g.Goal("t1", 1, "o", g.GOAL_ACTIVE, 1, 200, token_budget=100, tokens_used=99)
    d = g.continuation_decision(goal, _Turn(), CTX)
    assert d.kind == "continuation"


def test_goal_note_tokens_clamp_and_noop(goal_dir):
    """#24: note_tokens 60→60；再 +60 钳到 100；delta=0/负 no-op。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", token_budget=100)
    goal = g.goal_note_tokens(path=goal_dir, thread_id="t1", delta=60)
    assert goal.tokens_used == 60
    goal = g.goal_note_tokens(path=goal_dir, thread_id="t1", delta=60)
    assert goal.tokens_used == 100
    goal = g.goal_note_tokens(path=goal_dir, thread_id="t1", delta=0)
    assert goal.tokens_used == 100
    goal = g.goal_note_tokens(path=goal_dir, thread_id="t1", delta=-5)
    assert goal.tokens_used == 100


def test_goal_note_tokens_no_budget_unchanged(goal_dir):
    """#24: 预算 10**9 → 10**9 原样累加不钳。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", token_budget=10 ** 9)
    goal = g.goal_note_tokens(path=goal_dir, thread_id="t1", delta=10 ** 9)
    assert goal.tokens_used == 10 ** 9


@pytest.mark.parametrize("setup, expected_exc", [
    (None, g.NoGoalError),
    ("paused", g.GoalError),
    ("budget_limited", g.TerminalGoalError),
])
def test_goal_note_tokens_status_gates(goal_dir, setup, expected_exc):
    """#24: note_tokens 状态门（无记录/非 active/终态 → GoalError 族）。"""
    if setup is not None:
        g.goal_set(path=goal_dir, thread_id="t1", objective="o", token_budget=100)
        if setup == "paused":
            g.goal_pause(path=goal_dir, thread_id="t1")
        else:
            g.goal_mark_budget_exhausted(path=goal_dir, thread_id="t1")
    with pytest.raises(expected_exc):
        g.goal_note_tokens(path=goal_dir, thread_id="t1", delta=10)


def test_goal_note_tokens_invalid_delta(goal_dir):
    """#24: delta 非数字 → GoalError。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", token_budget=100)
    with pytest.raises(g.GoalError):
        g.goal_note_tokens(path=goal_dir, thread_id="t1", delta="x")


def test_after_turn_notes_tokens(goal_dir, _home):
    """#24: after_turn 记账 last_usage.delta_tokens=30（含子代理 LLM 调用，事件级汇总）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", token_budget=1000)
    r = g.after_turn("t1", _Turn(last_usage={"delta_tokens": 30, "llm_calls": 2}), "干活")
    assert r.kind == "continuation"
    assert g.goal_status(path=goal_dir, thread_id="t1").tokens_used == 30


def test_after_turn_tokens_accumulate_clamped(goal_dir, _home):
    """#24: 双轮 80+80 → 钳 100；第二轮判定时刻 80<100 仍 continuation。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", token_budget=100)
    r1 = g.after_turn("t1", _Turn(last_usage={"delta_tokens": 80}), "干活")
    assert r1.kind == "continuation"
    r2 = g.after_turn("t1", _Turn(last_usage={"delta_tokens": 80}), "")
    assert r2.kind == "continuation"
    assert g.goal_status(path=goal_dir, thread_id="t1").tokens_used == 100


def test_after_turn_last_usage_none_no_tokens(goal_dir, _home):
    """#24: last_usage=None → 不记 token（tokens_used 保持 0）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", token_budget=100)
    g.after_turn("t1", _Turn(), "干活")
    assert g.goal_status(path=goal_dir, thread_id="t1").tokens_used == 0


def test_after_turn_tokens_inactive_no_notes(goal_dir, _home):
    """#24: active=False（前端未收口）→ 不记 token。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", token_budget=100)
    g.after_turn("t1", _Turn(last_usage={"delta_tokens": 30}), "干活", active=False)
    assert g.goal_status(path=goal_dir, thread_id="t1").tokens_used == 0


def test_after_turn_empty_turns_chain_tokens(goal_dir, _home):
    """#25: 空回合容忍链（前 2 空回合续跑记账，第 3 空回合断链）也逐轮记 token。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", token_budget=100)
    r1 = g.after_turn("t1", _Turn(tool_calls_count=0, last_usage={"delta_tokens": 40}), "干活")
    assert r1.kind == "continuation"
    assert "1/3 连空回合" in r1.prompt
    assert g.goal_status(path=goal_dir, thread_id="t1").tokens_used == 40
    r2 = g.after_turn("t1", _Turn(tool_calls_count=0, last_usage={"delta_tokens": 2}), "")
    assert r2.kind == "continuation"
    assert "2/3 连空回合" in r2.prompt
    r3 = g.after_turn("t1", _Turn(tool_calls_count=0), "")
    assert r3.kind == "none"
    st = g.goal_status(path=goal_dir, thread_id="t1")
    assert st.tokens_used == 42
    assert st.turns_used == 2


def test_after_turn_invalid_delta_silently_zero(goal_dir, _home):
    """#24: delta_tokens 非数字不崩 → 记 0。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", token_budget=100)
    r = g.after_turn("t1", _Turn(last_usage={"delta_tokens": "x"}), "干活")
    assert r.kind == "continuation"
    assert g.goal_status(path=goal_dir, thread_id="t1").tokens_used == 0


def test_after_turn_budget_exhausted_close_loop(goal_dir, _home):
    """#24 闭环：b=100，50+50 记满 → budget 收尾轮 → 终态标记 + prompt 置 None 终止循环。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", token_budget=100, max_turns=200)
    ra = g.after_turn("t1", _Turn(last_usage={"delta_tokens": 50}), "干活")
    assert ra.kind == "continuation"
    assert g.goal_status(path=goal_dir, thread_id="t1").tokens_used == 50
    rb = g.after_turn("t1", _Turn(last_usage={"delta_tokens": 50}), "")
    assert rb.kind == "continuation"
    assert g.goal_status(path=goal_dir, thread_id="t1").tokens_used == 100
    rc = g.after_turn("t1", _Turn(last_usage={"delta_tokens": 100}), "")
    assert rc.kind == "budget"
    assert rc.prompt.startswith("[目标预算耗尽")
    assert rc.budget_marked is False
    assert g.goal_status(path=goal_dir, thread_id="t1").tokens_used == 100
    rd = g.after_turn("t1", _Turn(last_usage={"delta_tokens": 50}), rc.prompt)
    assert rd.kind == "budget"
    assert rd.budget_marked is True
    assert rd.prompt is None
    assert g.goal_status(path=goal_dir, thread_id="t1").status == "budget_limited"
    re_ = g.after_turn("t1", _Turn(last_usage={"delta_tokens": 50}), "继续")
    assert re_.kind == "none"

# ---------------------------------------------------------------- #27 blocked 态


def test_goal_block_from_active_persists(goal_dir, _home):
    """#27: active → blocked（非终态），reason strip 后落盘，goal_id 不变（原子写一次）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    out = g.goal_block(path=goal_dir, thread_id="t1", reason="  回合致命错误（ValueError）  ")
    assert out.status == g.GOAL_BLOCKED
    assert out.last_stop_reason == "回合致命错误（ValueError）"
    st = g.goal_status(path=goal_dir, thread_id="t1")
    assert st.status == g.GOAL_BLOCKED
    assert st.last_stop_reason == "回合致命错误（ValueError）"
    assert st.goal_id == 1


def test_goal_block_rejection_matrix(goal_dir, _home):
    """#27: 空 reason → 裸 GoalError（记录查询前）；无记录 → NoGoalError；paused/blocked → 裸 GoalError；终态 → TerminalGoalError。"""
    with pytest.raises(g.NoGoalError):
        g.goal_block(path=goal_dir, thread_id="t-ghost", reason="空回合")
    with pytest.raises(g.GoalError) as ei:
        g.goal_block(path=goal_dir, thread_id="t-empty", reason="   ")
    assert type(ei.value) is g.GoalError
    g.goal_set(path=goal_dir, thread_id="t-paused", objective="o")
    g.goal_pause(path=goal_dir, thread_id="t-paused")
    with pytest.raises(g.GoalError) as ep:
        g.goal_block(path=goal_dir, thread_id="t-paused", reason="空回合")
    assert type(ep.value) is g.GoalError
    g.goal_set(path=goal_dir, thread_id="t-blocked", objective="o")
    g.goal_block(path=goal_dir, thread_id="t-blocked", reason="空回合")
    with pytest.raises(g.GoalError) as eb:
        g.goal_block(path=goal_dir, thread_id="t-blocked", reason="再来一次")
    assert type(eb.value) is g.GoalError
    g.goal_set(path=goal_dir, thread_id="t-done", objective="o")
    g.goal_complete(path=goal_dir, thread_id="t-done", audit_evidence="done")
    with pytest.raises(g.TerminalGoalError):
        g.goal_block(path=goal_dir, thread_id="t-done", reason="空回合")
    g.goal_set(path=goal_dir, thread_id="t-budget", objective="o")
    g.goal_mark_budget_exhausted(path=goal_dir, thread_id="t-budget")
    with pytest.raises(g.TerminalGoalError):
        g.goal_block(path=goal_dir, thread_id="t-budget", reason="空回合")


def test_goal_set_and_pause_reject_blocked(goal_dir, _home):
    """#27: blocked 非终态 → goal_set 拒覆盖（GoalExistsError）；goal_pause 非 active → 裸 GoalError。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    g.goal_block(path=goal_dir, thread_id="t1", reason=g.EMPTY_TURN_STOP_REASON)
    with pytest.raises(g.GoalExistsError):
        g.goal_set(path=goal_dir, thread_id="t1", objective="o2")
    with pytest.raises(g.GoalError) as ei:
        g.goal_pause(path=goal_dir, thread_id="t1")
    assert type(ei.value) is g.GoalError


def test_goal_resume_rejection_matrix(goal_dir, _home):
    """#27: resume 接受集 = paused/blocked；无记录 → NoGoalError；active → 裸 GoalError；终态 → TerminalGoalError。"""
    with pytest.raises(g.NoGoalError):
        g.goal_resume(path=goal_dir, thread_id="t-ghost")
    g.goal_set(path=goal_dir, thread_id="t-active", objective="o")
    with pytest.raises(g.GoalError) as ea:
        g.goal_resume(path=goal_dir, thread_id="t-active")
    assert type(ea.value) is g.GoalError
    g.goal_set(path=goal_dir, thread_id="t-done", objective="o")
    g.goal_complete(path=goal_dir, thread_id="t-done", audit_evidence="done")
    with pytest.raises(g.TerminalGoalError):
        g.goal_resume(path=goal_dir, thread_id="t-done")

def test_goal_resume_from_blocked_clears_trigger_counters(goal_dir, _home):
    """#27 验收：blocked → resume 清空回合 + execute 失败两路触发计数（一次原子写），goal_id 不递增。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    gid = g.goal_status(path=goal_dir, thread_id="t1").goal_id
    for _ in range(3):
        g.note_turn_activity("t1", gid, False)
    assert g.empty_turn_count("t1", gid) == 3
    sig = "execute|" + json.dumps({"command": "pytest -q"}, sort_keys=True)
    for _ in range(3):
        g.note_execute_failure("t1", gid, sig, True)
    assert g.execute_failure_count("t1", gid, sig) == 3
    g.goal_block(path=goal_dir, thread_id="t1", reason=g.EMPTY_TURN_STOP_REASON)
    resumed = g.goal_resume(path=goal_dir, thread_id="t1")
    assert resumed.status == g.GOAL_ACTIVE
    assert resumed.last_stop_reason is None
    assert resumed.goal_id == gid
    st = g.goal_status(path=goal_dir, thread_id="t1")
    assert st.status == g.GOAL_ACTIVE and st.last_stop_reason is None
    assert g.empty_turn_count("t1", gid) == 0
    assert g.execute_failure_count("t1", gid, sig) == 0


def test_execute_failure_counter_funcs():
    """#27: execute 失败计数函数——递增 / 成功清零 / goal_id=None 不写 / 空签名 0 / thread×goal×签名 隔离 / 清理。"""
    assert g.note_execute_failure("th", 1, "sig-a", False) == 0
    assert g.note_execute_failure("th", 1, "sig-a", True) == 1
    assert g.note_execute_failure("th", 1, "sig-a", True) == 2
    assert g.note_execute_failure("th", 1, "sig-a", False) == 0
    assert g.note_execute_failure("th", None, "sig-a", True) == 0
    assert g.execute_failure_count("th", 1, "sig-a") == 0
    assert g.execute_failure_count("th", None, "sig-a") == 0
    assert g.execute_failure_count("th", 1, "") == 0
    g.note_execute_failure("th-a", 1, "s1", True)
    g.note_execute_failure("th-b", 1, "s1", True)
    assert g.execute_failure_count("th-a", 1, "s1") == 1
    assert g.execute_failure_count("th-b", 1, "s1") == 1
    assert g.note_execute_failure("th-a", 2, "s1", True) == 1
    assert g.execute_failure_count("th-a", 1, "s1") == 1
    assert g.note_execute_failure("th-a", 1, "s2", True) == 1
    assert g.execute_failure_count("th-a", 1, "s1") == 1
    g.clear_execute_failures("th-a")
    assert g.execute_failure_count("th-a", 1, "s1") == 0
    assert g.execute_failure_count("th-b", 1, "s1") == 1
    g.clear_execute_failures()
    assert g.execute_failure_count("th-b", 1, "s1") == 0


def test_after_turn_trigger_isolation_and_blocked_flag(goal_dir, _home):
    """#27 触发源隔离 + blocked 标志：Plan 模式 / 悬挂 HITL 的 none 仅留痕（active 不动）；
    仅 3 连空回合升级 blocked；resume 清计数后需再 3 连才二次 blocked。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)
    gid = g.goal_status(path=goal_dir, thread_id="t1").goal_id

    r = g.after_turn("t1", _Turn(tool_calls_count=1), "", plan_mode=True)
    assert r.kind == "none" and r.blocked is False
    st = g.goal_status(path=goal_dir, thread_id="t1")
    assert st.status == g.GOAL_ACTIVE and st.last_stop_reason == "Plan 模式不续跑"
    r = g.after_turn("t1", _Turn(tool_calls_count=1), "", pending_interrupt=True)
    assert r.kind == "none" and r.blocked is False
    st = g.goal_status(path=goal_dir, thread_id="t1")
    assert st.status == g.GOAL_ACTIVE and st.last_stop_reason == "存在悬挂 HITL interrupt"

    e1 = g.after_turn("t1", _Turn(tool_calls_count=0), "干活")
    assert e1.kind == "continuation" and e1.blocked is False and "1/3 连空回合" in e1.prompt
    e2 = g.after_turn("t1", _Turn(tool_calls_count=0), "")
    assert e2.kind == "continuation" and e2.blocked is False
    e3 = g.after_turn("t1", _Turn(tool_calls_count=0), "")
    assert e3.kind == "none" and e3.blocked is True
    st = g.goal_status(path=goal_dir, thread_id="t1")
    assert st.status == g.GOAL_BLOCKED and st.last_stop_reason == g.EMPTY_TURN_STOP_REASON and st.turns_used == 2

    g.goal_resume(path=goal_dir, thread_id="t1")
    assert g.empty_turn_count("t1", gid) == 0
    a1 = g.after_turn("t1", _Turn(tool_calls_count=0), "")
    a2 = g.after_turn("t1", _Turn(tool_calls_count=0), "")
    assert a1.kind == "continuation" and a1.blocked is False
    assert a2.kind == "continuation" and a2.blocked is False
    a3 = g.after_turn("t1", _Turn(tool_calls_count=0), "")
    assert a3.kind == "none" and a3.blocked is True
    st = g.goal_status(path=goal_dir, thread_id="t1")
    assert st.status == g.GOAL_BLOCKED and st.turns_used == 4

# ---------------------------------------------------------------- #47 断链分流
@pytest.mark.parametrize(
    "outcome,src,tools,ctx_overrides,expected",
    [
        ("ok", None, 3, {}, ("continuation", None, False)),
        ("cancel", None, 0, {}, ("none", g.CANCEL_STOP_REASON, False)),
        ("cancel", "user-cancel", 0, {}, ("none", g.CANCEL_STOP_REASON, False)),
        ("abandon", "step-cap", 1, {}, ("continuation", None, False)),
        ("abandon", "step-cap", 1, {"plan_mode": True}, ("none", "Plan 模式不续跑", False)),
        ("abandon", "step-cap", 1, {"pending_interrupt": True}, ("none", "存在悬挂 HITL interrupt", False)),
        ("abandon", "step-cap", 1, {"thread_id": "sched-x"}, ("none", "定时任务线程不续跑", False)),
        ("abandon", "step-cap", 0, {"empty_turn_count": 3}, ("none", g.EMPTY_TURN_STOP_REASON, False)),
        ("abandon", "interrupt-pending", 1, {}, ("none", g.INTERRUPT_PENDING_STOP_REASON, True)),
        ("abandon", "interrupt-pending", 1, {"pending_interrupt": True}, ("none", g.INTERRUPT_PENDING_STOP_REASON, True)),
        ("abandon", None, 1, {}, ("none", "该轮 outcome=abandon", False)),
    ],
)
def test_continuation_decision_termination_source_truth_table(outcome, src, tools, ctx_overrides, expected):
    """#47: continuation_decision 真值表（outcome × 轮终止源 × 各门）——源 A 落各门 / 源 B 走 no_stop_mark / cancel 断链。"""
    goal = g.Goal("t47", 1, "o", g.GOAL_ACTIVE, 1, 5)
    ctx = dict(CTX)
    ctx.update(ctx_overrides)
    d = g.continuation_decision(goal, _ts(outcome, src, tools), ctx)
    kind, reason, no_stop_mark = expected
    assert d.kind == kind, f"kind={d.kind} 期望 {kind}（{outcome} × {src}）"
    if kind == "none":
        assert d.reason == reason
    assert d.no_stop_mark is no_stop_mark


def test_continuation_decision_step_cap_budget_row():
    """#47: 源 A 步数封顶 + 预算耗尽（4/5）→ kind=budget（收尾交接轮），不断链。"""
    goal = g.Goal("t47", 1, "o", g.GOAL_ACTIVE, 4, 5)
    d = g.continuation_decision(goal, _ts("abandon", "step-cap"), dict(CTX))
    assert d.kind == "budget"
    assert d.prompt.startswith("[目标预算耗尽 5/5]")
    assert d.new_turns_used == 5


@pytest.mark.parametrize(
    "outcome,src,tools,ctx_overrides,expected",
    [
        ("abandon", "step-cap", 1, {}, True),
        ("abandon", "step-cap", 0, {}, True),
        ("abandon", "interrupt-pending", 1, {}, False),
        ("abandon", None, 1, {}, False),
        ("cancel", "user-cancel", 0, {}, False),
        ("abandon", "step-cap", 1, {"plan_mode": True}, False),
    ],
)
def test_should_continue_routing_by_termination_source(outcome, src, tools, ctx_overrides, expected):
    """#47: should_continue 路由——仅源 A（step-cap）落各门（tools=0 且无空回合计数亦续）；源 B / 旧式 / cancel 断链。"""
    goal = g.Goal("t47", 1, "o", g.GOAL_ACTIVE, 1, 5)
    ctx = dict(CTX)
    ctx.update(ctx_overrides)
    assert g.should_continue(goal, _ts(outcome, src, tools), ctx) is expected


def test_after_turn_step_cap_notes_and_continues(_home):
    """#47 t47a: 源 A 步数封顶轮记账（turns_used+1）+ 自动续跑，不断链不写断链痕。"""
    g.goal_set(thread_id="t47a", objective="o", max_turns=5)
    r = g.after_turn("t47a", _ts("abandon", "step-cap", tools=3), "干活")
    st = g.goal_status(thread_id="t47a")
    assert r.kind == "continuation"
    assert st.turns_used == 1
    assert st.last_stop_reason is None
    assert r.prompt.startswith("[目标续跑 1/5]")


def test_after_turn_step_cap_empty_turns_three_strike_blocked(_home):
    """#47 t47b: 源 A 轮零工具调用（空回合口径生效）→ 前 2 连软引导，第 3 连升级 blocked（#25/#27 既有触发源）。"""
    g.goal_set(thread_id="t47b", objective="o", max_turns=5)
    r1 = g.after_turn("t47b", _ts("abandon", "step-cap", tools=0), "干活")
    assert r1.kind == "continuation" and "1/3 连空回合" in r1.prompt
    r2 = g.after_turn("t47b", _ts("abandon", "step-cap", tools=0), "")
    assert r2.kind == "continuation" and "2/3 连空回合" in r2.prompt
    r3 = g.after_turn("t47b", _ts("abandon", "step-cap", tools=0), "")
    st = g.goal_status(thread_id="t47b")
    assert r3.kind == "none" and r3.blocked is True
    assert st.status == g.GOAL_BLOCKED
    assert st.last_stop_reason == g.EMPTY_TURN_STOP_REASON


def test_after_turn_legacy_abandon_keeps_old_semantics(_home):
    """#47 t47c: 旧式轮（无 termination_source）outcome=abandon → 断链痕 + 不记账（既有语义零漂移）。"""
    g.goal_set(thread_id="t47c", objective="o", max_turns=5)
    r = g.after_turn("t47c", _ts("abandon", None), "干活")
    st = g.goal_status(thread_id="t47c")
    assert r.kind == "none"
    assert st.last_stop_reason == "该轮 outcome=abandon"
    assert st.pending_approval is False
    assert st.turns_used == 0


def test_after_turn_cancel_records_cancel_stop_reason(_home):
    """#47 t47d: cancel × user-cancel → 断链痕 = CANCEL_STOP_REASON（用户主动取消保持断链语义）。"""
    g.goal_set(thread_id="t47d", objective="o", max_turns=5)
    r = g.after_turn("t47d", _ts("cancel", "user-cancel"), "干活")
    st = g.goal_status(thread_id="t47d")
    assert r.kind == "none"
    assert st.last_stop_reason == g.CANCEL_STOP_REASON


def test_after_turn_interrupt_pending_marks_pending_approval(_home):
    """#47 t47e: 源 B 悬挂审批 → kind=none 但 goal 保持 active + pending_approval=True
    （不写 last_stop_reason 失败痕、turns_used 不涨）；该线程下条消息自动续跑时清标记。"""
    g.goal_set(thread_id="t47e", objective="o", max_turns=5)
    r = g.after_turn("t47e", _ts("abandon", "interrupt-pending"), "干活", pending_interrupt=True)
    st = g.goal_status(thread_id="t47e")
    assert r.kind == "none" and r.blocked is False
    assert st.status == g.GOAL_ACTIVE
    assert st.pending_approval is True
    assert st.turns_used == 0
    assert st.last_stop_reason is None
    r2 = g.after_turn("t47e", _ts("ok", None, tools=1), "继续")
    assert r2.kind == "continuation"
    assert g.goal_status(thread_id="t47e").pending_approval is False


@pytest.mark.parametrize(
    "setup,expected_exc",
    [
        (None, g.NoGoalError),
        ("paused", g.GoalError),
        ("budget_limited", g.TerminalGoalError),
    ],
)
def test_goal_note_pending_approval_status_gates(goal_dir, setup, expected_exc):
    """#47: 待审批注记状态门（无记录 / 非 active / 终态 → GoalError 族，与 note_stop_reason 同门）。"""
    if setup is not None:
        g.goal_set(path=goal_dir, thread_id="t1", objective="o")
        if setup == "paused":
            g.goal_pause(path=goal_dir, thread_id="t1")
        else:
            g.goal_mark_budget_exhausted(path=goal_dir, thread_id="t1")
    with pytest.raises(expected_exc):
        g.goal_note_pending_approval(path=goal_dir, thread_id="t1")


def test_goal_note_pending_approval_active_sets_and_pops(goal_dir):
    """#47: active → 置 True 且清旧断链痕（两标记互斥，goal_note_pending_approval 侧）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    g.goal_note_stop_reason(path=goal_dir, thread_id="t1", reason="旧断链痕")
    g.goal_note_pending_approval(path=goal_dir, thread_id="t1")
    st = g.goal_status(path=goal_dir, thread_id="t1")
    assert st.pending_approval is True
    assert st.last_stop_reason is None


def test_pending_approval_stop_reason_mutual_exclusion(goal_dir):
    """#47: 互斥反向 + note_turn / resume / block 均清 pending_approval。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    g.goal_note_pending_approval(path=goal_dir, thread_id="t1")
    st = g.goal_note_stop_reason(path=goal_dir, thread_id="t1", reason="r")
    assert st.pending_approval is False and st.last_stop_reason == "r"
    g.goal_note_pending_approval(path=goal_dir, thread_id="t1")
    g.goal_note_turn(path=goal_dir, thread_id="t1")
    assert g.goal_status(path=goal_dir, thread_id="t1").pending_approval is False
    g.goal_note_pending_approval(path=goal_dir, thread_id="t1")
    g.goal_pause(path=goal_dir, thread_id="t1")
    st = g.goal_resume(path=goal_dir, thread_id="t1")
    assert st.pending_approval is False
    g.goal_note_pending_approval(path=goal_dir, thread_id="t1")
    st = g.goal_block(path=goal_dir, thread_id="t1", reason="blocked")
    assert st.pending_approval is False


def test_pending_approval_persistence_round_trip(goal_dir):
    """#47: to_dict 仅 True 时写键（False 不写）；goals.json 含 "pending_approval": true；from_dict 读回 / 缺省 False。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    raw = json.loads(goal_dir.read_text(encoding="utf-8"))
    assert "pending_approval" not in raw["t1"]
    g.goal_note_pending_approval(path=goal_dir, thread_id="t1")
    raw = json.loads(goal_dir.read_text(encoding="utf-8"))
    assert raw["t1"]["pending_approval"] is True
    assert g.goal_status(path=goal_dir, thread_id="t1").pending_approval is True
    rec = dict(raw["t1"])
    rec.pop("pending_approval")
    assert g.Goal.from_dict(rec, "t1").pending_approval is False

# ---------------------------------------------------------------- #28 模型侧 update_goal（blocked 写入）

def test_goal_update_blocked_persists_version_bump(goal_dir, _home):
    """#28: active → blocked（update_goal 存储层）：reason strip 落盘，goal_id +1，objective/turns_used/max_turns 保留。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=8)
    g.goal_note_turn(path=goal_dir, thread_id="t1")
    out = g.goal_update(path=goal_dir, thread_id="t1", status="blocked", reason="  执行层熔断：5 连败  ")
    assert out.status == g.GOAL_BLOCKED and out.last_stop_reason == "执行层熔断：5 连败" and out.goal_id == 2
    st = g.goal_status(path=goal_dir, thread_id="t1")
    assert st.status == g.GOAL_BLOCKED and st.goal_id == 2
    assert st.last_stop_reason == "执行层熔断：5 连败" and st.objective == "o"
    assert st.turns_used == 1 and st.max_turns == 8


def test_goal_update_resume_after_blocked(goal_dir, _home):
    """#28: 模型 update 置 blocked → goal_resume 重启：last_stop_reason pop，goal_id 不递增。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    g.goal_note_turn(path=goal_dir, thread_id="t1")
    out = g.goal_update(path=goal_dir, thread_id="t1", status="blocked", reason="外部依赖缺失")
    resumed = g.goal_resume(path=goal_dir, thread_id="t1", expected_goal_id=out.goal_id)
    assert resumed.status == g.GOAL_ACTIVE and resumed.last_stop_reason is None and resumed.goal_id == out.goal_id
    st = g.goal_status(path=goal_dir, thread_id="t1")
    assert st.status == g.GOAL_ACTIVE and st.last_stop_reason is None and st.goal_id == out.goal_id


def test_goal_update_status_whitelist(goal_dir, _home):
    """#28: status 白名单 = {blocked} 唯一（记录查询前检查）：complete/paused/bogus → 裸 GoalError；complete 文案指路 complete_goal。"""
    assert g.GOAL_UPDATE_STATUSES == frozenset({g.GOAL_BLOCKED})
    with pytest.raises(g.GoalError) as ec:
        g.goal_update(path=goal_dir, thread_id="t-ghost", status="complete", reason="r")
    assert type(ec.value) is g.GoalError and "complete_goal" in str(ec.value) and "blocked" in str(ec.value)
    for bad in ("paused", "bogus"):
        with pytest.raises(g.GoalError) as ei:
            g.goal_update(path=goal_dir, thread_id="t-ghost", status=bad, reason="r")
        assert type(ei.value) is g.GoalError


def test_goal_update_rejection_matrix(goal_dir, _home):
    """#28: 空 reason → 裸 GoalError（记录查询前）；无记录 → NoGoalError；终态 → TerminalGoalError；paused → 裸 GoalError；版本不符 → StaleGoalVersion；成功 goal_id+1。"""
    with pytest.raises(g.GoalError) as ee:
        g.goal_update(path=goal_dir, thread_id="t1", status="blocked", reason="   ")
    assert type(ee.value) is g.GoalError
    with pytest.raises(g.NoGoalError):
        g.goal_update(path=goal_dir, thread_id="t-ghost", status="blocked", reason="r")
    g.goal_set(path=goal_dir, thread_id="t-done", objective="o")
    g.goal_complete(path=goal_dir, thread_id="t-done", audit_evidence="done")
    with pytest.raises(g.TerminalGoalError):
        g.goal_update(path=goal_dir, thread_id="t-done", status="blocked", reason="r")
    g.goal_set(path=goal_dir, thread_id="t-budget", objective="o")
    g.goal_mark_budget_exhausted(path=goal_dir, thread_id="t-budget")
    with pytest.raises(g.TerminalGoalError):
        g.goal_update(path=goal_dir, thread_id="t-budget", status="blocked", reason="r")
    g.goal_set(path=goal_dir, thread_id="t-paused", objective="o")
    g.goal_pause(path=goal_dir, thread_id="t-paused")
    with pytest.raises(g.GoalError) as ep:
        g.goal_update(path=goal_dir, thread_id="t-paused", status="blocked", reason="r")
    assert type(ep.value) is g.GoalError
    g.goal_set(path=goal_dir, thread_id="t-stale", objective="o")
    with pytest.raises(g.StaleGoalVersion):
        g.goal_update(path=goal_dir, thread_id="t-stale", status="blocked", reason="r", expected_goal_id=99)
    out = g.goal_update(path=goal_dir, thread_id="t-stale", status="blocked", reason="r", expected_goal_id=1)
    assert out.status == g.GOAL_BLOCKED and out.goal_id == 2


def test_goal_update_status_normalized(goal_dir, _home):
    """#28: status 大小写/空白容忍（' BLOCKED ' → blocked）；reason strip 后落盘。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    out = g.goal_update(path=goal_dir, thread_id="t1", status=" BLOCKED ", reason="  外部依赖缺失  ")
    assert out.status == g.GOAL_BLOCKED and out.last_stop_reason == "外部依赖缺失"


# ---------------------------------------------------------------- #66 harness 拦截信号 → 目标自动暂停


def test_note_doom_pause_none_goal_noop():
    g.clear_doom_pause()
    try:
        g.note_doom_pause("t1", None)
        assert g.doom_pause_flag("t1", 1) is False
        g.note_doom_pause("t1")
        assert g.doom_pause_flag("t1", 3) is False
    finally:
        g.clear_doom_pause()


def test_doom_pause_flag_exact_match_and_none_goal():
    g.clear_doom_pause()
    try:
        g.note_doom_pause("t1", 5)
        assert g.doom_pause_flag("t1", 5) is True
        assert g.doom_pause_flag("t1", 6) is False
        assert g.doom_pause_flag("t2", 5) is False
        assert g.doom_pause_flag("t1") is False
        assert g.doom_pause_flag("t1", None) is False
    finally:
        g.clear_doom_pause()


def test_clear_doom_pause_scoped_and_global():
    g.clear_doom_pause()
    try:
        g.note_doom_pause("t1", 1)
        g.note_doom_pause("t2", 2)
        g.clear_doom_pause("t1")
        assert g.doom_pause_flag("t1", 1) is False
        assert g.doom_pause_flag("t2", 2) is True
        g.clear_doom_pause()
        assert g.doom_pause_flag("t2", 2) is False
    finally:
        g.clear_doom_pause()


def test_after_turn_doom_pause_pauses_goal_once(goal_dir, _home):
    g.clear_doom_pause()
    goal = g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)
    g.note_doom_pause("t1", goal.goal_id)
    out = g.after_turn("t1", _Turn(), "干活")
    try:
        assert out.paused is True
        st = g.goal_status(path=goal_dir, thread_id="t1")
        assert st.status == g.GOAL_PAUSED
        assert st.last_stop_reason == g.DOOM_PAUSE_STOP_REASON
        assert g.doom_pause_flag("t1", goal.goal_id) is False
    finally:
        g.clear_doom_pause()
    out2 = g.after_turn("t1", _Turn(), "继续")
    assert out2.paused is False


def test_goal_resume_clears_doom_pause_flag(goal_dir, _home):
    g.clear_doom_pause()
    goal = g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)
    g.note_doom_pause("t1", goal.goal_id)
    try:
        g.goal_pause(path=goal_dir, thread_id="t1")
        assert g.doom_pause_flag("t1", goal.goal_id) is True
        st = g.goal_resume(path=goal_dir, thread_id="t1")
        assert st.status == g.GOAL_ACTIVE
        assert g.doom_pause_flag("t1", goal.goal_id) is False
    finally:
        g.clear_doom_pause()


def test_goal_pause_stop_reason_pops_pending_approval(goal_dir, _home):
    g.clear_doom_pause()
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)
    g.goal_note_pending_approval(path=goal_dir, thread_id="t1")
    st = g.goal_pause(path=goal_dir, thread_id="t1", stop_reason=g.DOOM_PAUSE_STOP_REASON)
    assert st.status == g.GOAL_PAUSED
    assert st.last_stop_reason == g.DOOM_PAUSE_STOP_REASON
    assert st.pending_approval is False

