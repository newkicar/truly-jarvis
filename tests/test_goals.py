"""goal 核心存储/状态机测试（src.goals）。

Seam: goals.py 公开 API（goal_set/pause/resume/clear/status/complete/mark_budget
/note_turn + continuation_decision + 双 prompt + after_turn/AfterTurnResult 收口 + goals.json 存储）
与 src.config 的 goals.max_turns 解析。全部用例显式传 path 或 monkeypatch，
绝不碰真实 ~/.jarvis；目录自建 .scratch/goal-test-tmp（禁 tmp_path/tempfile）。
"""
import json
import os
import shutil
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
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
    """continuation_decision/after_turn 的鸭子类型 turn（.outcome/.tool_calls_count/.last_usage/.termination_source #47）。"""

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


# ---------------------------------------------------------------- goal 状态辅助与 turns 耗尽真值表


def _goal(status=g.GOAL_ACTIVE, turns=1, max_turns=5):
    return g.Goal("t1", 1, "o", status, turns, max_turns)


def test_goal_turns_exhausted_table():
    """#23: goal_turns_exhausted 真值表——0=不限恒 False；goal=None 也 False。"""
    assert g.goal_turns_exhausted(None) is False
    assert g.goal_turns_exhausted(_goal(turns=0, max_turns=0)) is False
    assert g.goal_turns_exhausted(_goal(turns=99, max_turns=0)) is False
    assert g.goal_turns_exhausted(_goal(turns=4, max_turns=5)) is False
    assert g.goal_turns_exhausted(_goal(turns=5, max_turns=5)) is True


# ---------------------------------------------------------------- #25 空回合容忍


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
    """HITL 悬挂中断 -> none，不记账（#302 D2：终止源推导，不再传参）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)
    r = g.after_turn("t1", _Turn(termination_source="interrupt-pending"), "干活")
    assert r.kind == "none"
    assert r.prompt is None
    assert g.goal_status(path=goal_dir, thread_id="t1").turns_used == 0


def test_after_turn_derives_pending_interrupt_from_turn(goal_dir, _home, monkeypatch):
    """#302 D2 漂移 a（GUI 零改动修复钉死）：after_turn 无 pending_interrupt 形参——
    ctx 字段由内核从 turn.termination_source=="interrupt-pending" 推导
    （与原 TUI 传参推导式逐字同源）；None → False。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)
    captured: list = []

    def _capture(goal, turn, ctx):
        captured.append(dict(ctx))
        return g.ContinuationDecision("none")

    monkeypatch.setattr(g, "continuation_decision", _capture)
    g.after_turn("t1", _Turn(termination_source="interrupt-pending"), "干活")
    g.after_turn("t1", _Turn(), "干活")
    assert [c["pending_interrupt"] for c in captured] == [True, False]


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
    """user_input list 无预算标记前缀（#302 D2 归一后拼接文本无前缀）-> 不标记，正常续跑。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)
    r = g.after_turn("t1", _Turn(), ["干活", {"type": "image"}])
    assert r.kind == "continuation"
    assert r.prompt is not None
    assert r.budget_marked is False


@pytest.mark.parametrize(
    "user_input,marked",
    [
        # dict text 段（多模态 content 形态）→ 提取规则命中前缀 → 标记
        ([{"type": "text", "text": "[目标预算耗尽 3/5] 收尾"}], True),
        # 纯文本 list → str 元素直取 → 标记
        (["[目标预算耗尽 3/5] 收尾"], True),
        # 混入非文本段（无 text 键 dict / 非 str text 忽略）→ 文本段拼接仍判前缀 → 标记
        ([{"type": "image"}, {"no_text": 1}, {"type": "text", "text": "[目标预算耗尽 3/5] 收尾"}], True),
        # 拼接后无预算标记前缀 → 不标记（正常续跑）
        (["普通消息", {"type": "image"}], False),
        # 标记不在拼接文本开头 → startswith 不命中（与 str 语义一致）→ 不标记
        (["前置文本", "[目标预算耗尽 1/1] 收尾"], False),
    ],
)
def test_after_turn_list_user_input_budget_mark(goal_dir, _home, user_input, marked):
    """#302 D2 漂移 c：list user_input 归一提取规则——str 直取 / dict 取 text 键 / 其余忽略。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)
    r = g.after_turn("t1", _Turn(), user_input)
    assert r.budget_marked is marked
    if marked:
        assert g.goal_status(path=goal_dir, thread_id="t1").status == g.GOAL_BUDGET_LIMITED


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
    r = g.after_turn("t1", _Turn(tool_calls_count=1, termination_source="interrupt-pending"), "")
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
    r = g.after_turn("t47e", _ts("abandon", "interrupt-pending"), "干活")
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


# ---------------------------------------------------------------- #401 预算可调 + 时间预算


def _patch_goal(goal_dir, tid, **updates):
    """#401: 直接改盘上记录（确定性时间场景，避免 sleep 盲等）。"""
    raw = json.loads(goal_dir.read_text(encoding="utf-8"))
    raw[tid].update(updates)
    goal_dir.write_text(json.dumps(raw), encoding="utf-8")


def _pop_active_since(goal_dir, tid):
    """#401: 移除打开中的 active 段（冻结时间流逝，确定性耗尽场景）。"""
    raw = json.loads(goal_dir.read_text(encoding="utf-8"))
    raw[tid].pop("active_since", None)
    goal_dir.write_text(json.dumps(raw), encoding="utf-8")


def test_parse_budget_text_table():
    """#401: parse_budget_text 真值表（k/m 缩写、off=0、非法→None、大小写不敏感）。"""
    assert g.parse_budget_text("500k") == 500000
    assert g.parse_budget_text("1.5m") == 1500000
    assert g.parse_budget_text("500000") == 500000
    assert g.parse_budget_text("0") == 0
    assert g.parse_budget_text("off") == 0
    assert g.parse_budget_text("OFF") == 0
    assert g.parse_budget_text(" 500K ") == 500000
    for bad in ("", "junk", "-5", "5x", "1.5.5", "k", "m"):
        assert g.parse_budget_text(bad) is None


def test_parse_duration_text_table():
    """#401: parse_duration_text 真值表（m/h/d、裸数字=分钟、off=0、非法单位→None）。"""
    assert g.parse_duration_text("2h") == 7200
    assert g.parse_duration_text("30m") == 1800
    assert g.parse_duration_text("1d") == 86400
    assert g.parse_duration_text("90") == 5400  # 裸数字=分钟
    assert g.parse_duration_text("2.5h") == 9000
    assert g.parse_duration_text("off") == 0
    assert g.parse_duration_text("OFF") == 0
    for bad in ("", "5w", "junk", "h", "-2h"):
        assert g.parse_duration_text(bad) is None


def test_format_duration():
    """#401: 秒 → 人类可读（0='0s'；整单位省略尾零段）。"""
    assert g.format_duration(0) == "0s"
    assert g.format_duration(90) == "1m30s"
    assert g.format_duration(3600) == "1h"
    assert g.format_duration(3661) == "1h1m1s"
    assert g.format_duration(86400) == "1d"
    assert g.format_duration(7322) == "2h2m2s"


def test_goal_set_time_budget_persisted(goal_dir):
    """#401: goal_set(time_budget=7200) 落盘 time_budget 并打开 active 段（0 值不写键）。"""
    goal = g.goal_set(path=goal_dir, thread_id="t1", objective="o", time_budget=7200)
    assert goal.time_budget == 7200
    assert goal.active_seconds == 0
    rec = _raw_goals(goal_dir)["t1"]
    assert rec["time_budget"] == 7200
    assert isinstance(rec.get("active_since"), str)  # 新建即打开时长段
    assert "active_seconds" not in rec


def test_goal_set_time_budget_default_none(goal_dir):
    """#401: 缺省 time_budget=None → 记录无 time_budget 键（旧行为不变）。"""
    goal = g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    assert goal.time_budget is None
    assert "time_budget" not in _raw_goals(goal_dir)["t1"]


def test_goal_from_dict_missing_time_keys(goal_dir):
    """#401: 旧记录缺时间键 → (None, 0, None, None) 全回落，不炸。"""
    raw = {
        "t1": {
            "thread_id": "t1", "goal_id": 1, "objective": "o",
            "status": g.GOAL_ACTIVE, "turns_used": 0, "max_turns": 200,
        }
    }
    goal_dir.write_text(json.dumps(raw), encoding="utf-8")
    goal = g.goal_status(path=goal_dir, thread_id="t1")
    assert goal.time_budget is None
    assert goal.active_seconds == 0
    assert goal.active_since is None
    assert goal.budget_exhausted_kind is None
    assert g.goal_time_exhausted(goal) is False


def test_goal_dict_roundtrip_time_fields():
    """#401: to_dict/from_dict 往返保留时间预算四字段。"""
    goal = g.Goal(
        "t1", 3, "o", g.GOAL_BUDGET_LIMITED, 7, 200,
        token_budget=100, tokens_used=100,
        time_budget=60, active_seconds=42, budget_exhausted_kind="time",
    )
    back = g.Goal.from_dict(goal.to_dict(), "t1")
    assert back.time_budget == 60
    assert back.active_seconds == 42
    assert back.budget_exhausted_kind == "time"
    assert back.active_since is None


@pytest.mark.parametrize("budget, used, expected", [
    (None, 999, False),
    (0, 999, False),   # 0=不限恒 False
    (60, 59, False),
    (60, 60, True),
    (60, 61, True),
])
def test_goal_time_exhausted_table(budget, used, expected):
    """#401: goal_time_exhausted 真值表（0/None=不限恒 False；used>=budget 才 True）。"""
    goal = g.Goal("t1", 1, "o", g.GOAL_ACTIVE, 0, 200, time_budget=budget, active_seconds=used)
    assert g.goal_time_exhausted(goal) is expected


def test_goal_time_exhausted_none_goal():
    assert g.goal_time_exhausted(None) is False


def test_goal_active_seconds_includes_open_segment(goal_dir):
    """#401: 打开中的段按当前时刻计入流逝秒数。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    past = (datetime.now(timezone.utc) - timedelta(seconds=100)).isoformat()
    _patch_goal(goal_dir, "t1", active_since=past)
    goal = g.goal_status(path=goal_dir, thread_id="t1")
    assert g.goal_active_seconds(goal) >= 100


def test_pause_closes_segment_resume_reopens(goal_dir):
    """#401: pause 结算 active 段（清 active_since、累active_seconds）；resume 重开新段。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", time_budget=7200)
    g.goal_pause(path=goal_dir, thread_id="t1")
    rec = _raw_goals(goal_dir)["t1"]
    assert "active_since" not in rec
    assert rec.get("active_seconds", 0) >= 0
    g.goal_resume(path=goal_dir, thread_id="t1")
    assert isinstance(_raw_goals(goal_dir)["t1"].get("active_since"), str)


def test_block_and_complete_close_segment(goal_dir):
    """#401: blocked/complete 终态迁移同样结算当前 active 段。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", time_budget=7200)
    g.goal_block(path=goal_dir, thread_id="t1", reason="x")
    assert "active_since" not in _raw_goals(goal_dir)["t1"]
    g.goal_resume(path=goal_dir, thread_id="t1")  # blocked → active 重开段
    g.goal_complete(path=goal_dir, thread_id="t1", audit_evidence="ev")
    assert "active_since" not in _raw_goals(goal_dir)["t1"]


def test_paused_time_not_counted(goal_dir):
    """#401 AC③: paused 期间不计时——pause 结算段（≈1h），paused 中读数不随时间增长。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", time_budget=7200)
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    _patch_goal(goal_dir, "t1", active_since=past)
    g.goal_pause(path=goal_dir, thread_id="t1")
    rec = _raw_goals(goal_dir)["t1"]
    assert "active_since" not in rec
    assert 3595 <= rec["active_seconds"] <= 3605  # 结算 ≈1h
    goal = g.goal_status(path=goal_dir, thread_id="t1")
    assert g.goal_time_exhausted(goal) is False  # 已结算 ≈1h < 2h 预算
    # paused 无打开段：goal_active_seconds 恒等于已结算值（不随时间流逝增长）
    assert g.goal_active_seconds(goal) == goal.active_seconds


def test_mark_budget_exhausted_detects_tokens_kind(goal_dir):
    """#401: 终态成因标记——token 耗尽 → budget_exhausted_kind=tokens。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", token_budget=100)
    g.goal_note_tokens(path=goal_dir, thread_id="t1", delta=100)
    st = g.goal_mark_budget_exhausted(path=goal_dir, thread_id="t1")
    assert st.status == g.GOAL_BUDGET_LIMITED
    assert st.budget_exhausted_kind == "tokens"
    assert _raw_goals(goal_dir)["t1"]["budget_exhausted_kind"] == "tokens"


def test_mark_budget_exhausted_detects_time_kind(goal_dir):
    """#401: 时间耗尽 → kind=time（active 段冻结，无 sleep）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", time_budget=60)
    _patch_goal(goal_dir, "t1", active_seconds=60)
    _pop_active_since(goal_dir, "t1")
    st = g.goal_mark_budget_exhausted(path=goal_dir, thread_id="t1")
    assert st.budget_exhausted_kind == "time"


def test_mark_budget_exhausted_turn_kind_no_marker(goal_dir):
    """#401: 回合预算耗尽（无 token/时间成因）→ 不写成因标记（状态行默认标签）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)
    st = g.goal_mark_budget_exhausted(path=goal_dir, thread_id="t1")
    assert st.budget_exhausted_kind is None
    assert "budget_exhausted_kind" not in _raw_goals(goal_dir)["t1"]


def test_mark_budget_exhausted_explicit_kind_wins(goal_dir):
    """#401: 显式传 kind 以传入值为准（内部 API 覆写口）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", token_budget=100)
    g.goal_note_tokens(path=goal_dir, thread_id="t1", delta=100)
    st = g.goal_mark_budget_exhausted(path=goal_dir, thread_id="t1", kind="time")
    assert st.budget_exhausted_kind == "time"


def test_goal_budget_label_distinguishes_kinds(goal_dir):
    """#401 AC③: 状态标签区分 token/时间/回合耗尽。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", token_budget=100)
    g.goal_note_tokens(path=goal_dir, thread_id="t1", delta=100)
    g.goal_mark_budget_exhausted(path=goal_dir, thread_id="t1")
    assert g.goal_budget_label(g.goal_status(path=goal_dir, thread_id="t1")) == "token 预算耗尽"
    g.goal_set(path=goal_dir, thread_id="t2", objective="o", time_budget=60)
    _patch_goal(goal_dir, "t2", active_seconds=60)
    _pop_active_since(goal_dir, "t2")
    g.goal_mark_budget_exhausted(path=goal_dir, thread_id="t2")
    assert g.goal_budget_label(g.goal_status(path=goal_dir, thread_id="t2")) == "时间预算耗尽"
    g.goal_set(path=goal_dir, thread_id="t3", objective="o", max_turns=1)
    g.goal_mark_budget_exhausted(path=goal_dir, thread_id="t3")
    assert g.goal_budget_label(g.goal_status(path=goal_dir, thread_id="t3")) == "回合预算耗尽"


def test_goal_budget_label_old_record_inference(goal_dir):
    """#401: 旧记录（无成因标记）按已用值推断 → token 预算耗尽。"""
    raw = {
        "t1": {
            "thread_id": "t1", "goal_id": 1, "objective": "o",
            "status": g.GOAL_BUDGET_LIMITED, "turns_used": 3, "max_turns": 200,
            "token_budget": 100, "tokens_used": 100,
        }
    }
    goal_dir.write_text(json.dumps(raw), encoding="utf-8")
    goal = g.goal_status(path=goal_dir, thread_id="t1")
    assert g.goal_budget_label(goal) == "token 预算耗尽"


def test_adjust_requires_dimension(goal_dir):
    """#401: 两维皆 None → GoalError（无调整维度）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    with pytest.raises(g.GoalError):
        g.goal_adjust_budgets(path=goal_dir, thread_id="t1")


def test_adjust_no_goal_raises(goal_dir):
    with pytest.raises(g.NoGoalError):
        g.goal_adjust_budgets(path=goal_dir, thread_id="t9", token_budget=100)


def test_adjust_active_writes_budget_no_flip(goal_dir):
    """#401: active 目标调预算 → 只写预算不翻状态，goal_id+1，revived=False。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", token_budget=100)
    goal, revived = g.goal_adjust_budgets(path=goal_dir, thread_id="t1", token_budget=5000)
    assert revived is False
    assert goal.status == g.GOAL_ACTIVE
    assert goal.token_budget == 5000
    assert goal.goal_id == 2


def test_adjust_paused_no_flip(goal_dir):
    """#401: paused 目标调预算 → 状态保持 paused（复活仅限 budget_limited）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    g.goal_pause(path=goal_dir, thread_id="t1")
    goal, revived = g.goal_adjust_budgets(path=goal_dir, thread_id="t1", time_budget=3600)
    assert revived is False
    assert goal.status == g.GOAL_PAUSED
    assert goal.time_budget == 3600


def test_adjust_revives_token_exhausted(goal_dir):
    """#401 AC②: budget_limited(token 耗尽) 调高预算 → 复活 active、已用保留、能续跑一轮。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", token_budget=100, max_turns=200)
    g.goal_note_tokens(path=goal_dir, thread_id="t1", delta=100)
    g.goal_note_turn(path=goal_dir, thread_id="t1")
    g.goal_mark_budget_exhausted(path=goal_dir, thread_id="t1")
    goal, revived = g.goal_adjust_budgets(path=goal_dir, thread_id="t1", token_budget=500000)
    assert revived is True
    assert goal.status == g.GOAL_ACTIVE
    assert goal.tokens_used == 100  # 已用保留
    assert goal.turns_used == 1
    assert goal.budget_exhausted_kind is None
    assert isinstance(goal.active_since, str)  # 重开时长段
    assert goal.goal_id == 2  # 创建 1 + 调整 +1
    d = g.continuation_decision(goal, _Turn(), CTX)
    assert d.kind == "continuation"  # 能续跑一轮


def test_adjust_revives_time_exhausted_off(goal_dir):
    """#401: 时间耗尽 + timeout off → 复活，time_budget=0 不限。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", time_budget=60)
    _patch_goal(goal_dir, "t1", active_seconds=60)
    _pop_active_since(goal_dir, "t1")
    g.goal_mark_budget_exhausted(path=goal_dir, thread_id="t1")
    goal, revived = g.goal_adjust_budgets(path=goal_dir, thread_id="t1", time_budget=0)
    assert revived is True
    assert goal.status == g.GOAL_ACTIVE
    assert goal.time_budget == 0
    assert isinstance(goal.active_since, str)


def test_adjust_lowered_stays_terminal(goal_dir):
    """#401: 新预算仍 ≤ 已用 → 保持终态，revived=False（复活=显式上调/off）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", token_budget=100)
    g.goal_note_tokens(path=goal_dir, thread_id="t1", delta=100)
    g.goal_mark_budget_exhausted(path=goal_dir, thread_id="t1")
    goal, revived = g.goal_adjust_budgets(path=goal_dir, thread_id="t1", token_budget=50)
    assert revived is False
    assert goal.status == g.GOAL_BUDGET_LIMITED
    assert goal.budget_exhausted_kind == "tokens"


def test_adjust_turn_exhausted_no_revive(goal_dir):
    """#401: 回合预算耗尽（max_turns 语义不变）→ 调 token 预算不复活。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=2)
    g.goal_note_turn(path=goal_dir, thread_id="t1")
    g.goal_note_turn(path=goal_dir, thread_id="t1")
    g.goal_mark_budget_exhausted(path=goal_dir, thread_id="t1")
    goal, revived = g.goal_adjust_budgets(path=goal_dir, thread_id="t1", token_budget=999999)
    assert revived is False
    assert goal.status == g.GOAL_BUDGET_LIMITED


def test_adjust_old_record_inferred_revive(goal_dir):
    """#401: 旧记录无成因标记，按已用值推断 token 耗尽 → 可调高复活。"""
    raw = {
        "t1": {
            "thread_id": "t1", "goal_id": 1, "objective": "o",
            "status": g.GOAL_BUDGET_LIMITED, "turns_used": 2, "max_turns": 200,
            "token_budget": 100, "tokens_used": 100,
        }
    }
    goal_dir.write_text(json.dumps(raw), encoding="utf-8")
    goal, revived = g.goal_adjust_budgets(path=goal_dir, thread_id="t1", token_budget=500)
    assert revived is True
    assert goal.status == g.GOAL_ACTIVE
    assert goal.goal_id == 2


def test_adjust_complete_raises(goal_dir):
    """#401: complete 终态预算不可调（须 /goal clear 后新建）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    g.goal_complete(path=goal_dir, thread_id="t1", audit_evidence="ev")
    with pytest.raises(g.TerminalGoalError):
        g.goal_adjust_budgets(path=goal_dir, thread_id="t1", token_budget=100)


def test_continuation_decision_time_budget():
    """#401: 时间耗尽 → kind=budget（收尾交接轮，与 token 同路径）。"""
    goal = g.Goal("t1", 1, "o", g.GOAL_ACTIVE, 1, 200, time_budget=60, active_seconds=60)
    d = g.continuation_decision(goal, _Turn(), CTX)
    assert d.kind == "budget"
    assert d.prompt.startswith("[目标预算耗尽")


def test_continuation_decision_time_alive_continues():
    """#401: 时间未耗尽（59<60）→ 常规续跑。"""
    goal = g.Goal("t1", 1, "o", g.GOAL_ACTIVE, 1, 200, time_budget=60, active_seconds=59)
    d = g.continuation_decision(goal, _Turn(), CTX)
    assert d.kind == "continuation"


def test_after_turn_time_exhausted_close_loop(goal_dir, _home):
    """#401 AC③: 时间耗尽触发收尾轮 + 终态（kind=time）；标记后 prompt=None 终止循环。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", time_budget=60, max_turns=200)
    _patch_goal(goal_dir, "t1", active_seconds=60)
    _pop_active_since(goal_dir, "t1")
    ra = g.after_turn("t1", _Turn(), "干活")
    assert ra.kind == "budget"
    assert ra.prompt.startswith("[目标预算耗尽")
    rb = g.after_turn("t1", _Turn(), ra.prompt)
    assert rb.budget_marked is True
    assert rb.prompt is None  # 时间耗尽稳定态 → 压制（防死循环）
    st = g.goal_status(path=goal_dir, thread_id="t1")
    assert st.status == g.GOAL_BUDGET_LIMITED
    assert st.budget_exhausted_kind == "time"


# ---------------------------------------------------------------- #402 完成审计（两段式 complete 存储层）


def test_request_audit_records_and_keeps_status(goal_dir):
    """申请 → 记证据+申请时间，status 保持 active，结论字段空。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)
    goal = g.goal_request_audit(path=goal_dir, thread_id="t1", audit_evidence=" pytest 全绿 ")
    assert goal.status == g.GOAL_ACTIVE
    assert goal.audit_evidence == "pytest 全绿"  # strip 落盘
    assert goal.audit_requested_at
    assert goal.audit_conclusion is None and goal.audit_details is None
    assert goal.goal_id == 1  # goal_id 不变（非状态迁移）


def test_request_audit_allows_paused(goal_dir):
    """paused 目标亦可申请（与 goal_complete 接受集对齐：非终态即可）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    g.goal_pause(path=goal_dir, thread_id="t1")
    goal = g.goal_request_audit(path=goal_dir, thread_id="t1", audit_evidence="e")
    assert goal.status == g.GOAL_PAUSED and goal.audit_requested_at


def test_request_audit_idempotent_replay(goal_dir):
    """幂等重放：同证据且无结论 → 不重写时间戳；有结论/证据变化 → 新周期。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    first = g.goal_request_audit(path=goal_dir, thread_id="t1", audit_evidence="e1")
    second = g.goal_request_audit(path=goal_dir, thread_id="t1", audit_evidence="e1")
    assert second.audit_requested_at == first.audit_requested_at
    g.goal_record_audit_result(path=goal_dir, thread_id="t1", conclusion="FAIL", details="x")
    third = g.goal_request_audit(path=goal_dir, thread_id="t1", audit_evidence="e1")
    assert third.audit_requested_at != first.audit_requested_at  # 有结论 → 新周期刷新
    assert third.audit_conclusion is None  # 旧结论清空


def test_request_audit_guards(goal_dir):
    """守卫与 goal_complete 同门：无记录 / 终态 / 空证据。"""
    with pytest.raises(g.NoGoalError):
        g.goal_request_audit(path=goal_dir, thread_id="t1", audit_evidence="e")
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    with pytest.raises(g.EvidenceRequiredError):
        g.goal_request_audit(path=goal_dir, thread_id="t1", audit_evidence="   ")
    g.goal_complete(path=goal_dir, thread_id="t1", audit_evidence="e")
    with pytest.raises(g.TerminalGoalError):
        g.goal_request_audit(path=goal_dir, thread_id="t1", audit_evidence="e")


def test_record_audit_result_fail_and_error(goal_dir):
    """FAIL/ERROR 结论落盘：status 不变、goal_id 不变、checked_at 记录。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    g.goal_request_audit(path=goal_dir, thread_id="t1", audit_evidence="e")
    st = g.goal_record_audit_result(path=goal_dir, thread_id="t1", conclusion="FAIL", details="未达条目 x")
    assert st.status == g.GOAL_ACTIVE and st.goal_id == 1
    assert st.audit_conclusion == "FAIL" and st.audit_details == "未达条目 x"
    assert st.audit_checked_at
    st = g.goal_record_audit_result(path=goal_dir, thread_id="t1", conclusion="ERROR", details="")
    assert st.audit_conclusion == "ERROR" and st.audit_details is None  # 空 details 不写键


def test_record_audit_result_guards(goal_dir):
    """守卫：无记录 / 空结论 / 终态。"""
    with pytest.raises(g.NoGoalError):
        g.goal_record_audit_result(path=goal_dir, thread_id="t1", conclusion="FAIL")
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    with pytest.raises(g.GoalError):
        g.goal_record_audit_result(path=goal_dir, thread_id="t1", conclusion="  ")
    g.goal_complete(path=goal_dir, thread_id="t1", audit_evidence="e")
    with pytest.raises(g.TerminalGoalError):
        g.goal_record_audit_result(path=goal_dir, thread_id="t1", conclusion="FAIL")


def test_complete_with_audit_conclusion_keeps_cycle(goal_dir):
    """PASS 落 complete：证据+结论+申请时间完整周期记录。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    req = g.goal_request_audit(path=goal_dir, thread_id="t1", audit_evidence="e")
    done = g.goal_complete(
        path=goal_dir, thread_id="t1", audit_evidence="e",
        audit_conclusion="PASS", audit_details="逐条核对通过",
    )
    assert done.status == g.GOAL_COMPLETE
    assert done.audit_conclusion == "PASS" and done.audit_details == "逐条核对通过"
    assert done.audit_requested_at == req.audit_requested_at  # 申请时间保留
    assert done.completed_at


def test_complete_without_audit_conclusion_backward_compat(goal_dir):
    """旧行为（开关关）：不传结论 → 盘上无审计键（回归基线）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    done = g.goal_complete(path=goal_dir, thread_id="t1", audit_evidence="e")
    assert done.audit_conclusion is None and done.audit_requested_at is None
    raw = g.load_goals(goal_dir)["t1"]
    assert "audit_conclusion" not in raw and "audit_requested_at" not in raw


def test_audit_fields_roundtrip_and_legacy_record(goal_dir):
    """审计字段 to_dict/from_dict 往返；旧记录（无键）加载 → 全 None 不炸。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    g.goal_request_audit(path=goal_dir, thread_id="t1", audit_evidence="e")
    g.goal_record_audit_result(path=goal_dir, thread_id="t1", conclusion="FAIL", details="x")
    loaded = g.goal_status(goal_dir, "t1")
    assert loaded.audit_conclusion == "FAIL" and loaded.audit_details == "x"
    assert loaded.audit_requested_at and loaded.audit_checked_at
    raw = g.load_goals(goal_dir)
    raw["t2"] = {"thread_id": "t2", "goal_id": 1, "objective": "old", "status": "active", "turns_used": 0, "max_turns": 5}
    legacy = g.Goal.from_dict(raw["t2"], "t2")
    assert legacy.audit_requested_at is None and legacy.audit_conclusion is None
    assert legacy.audit_details is None and legacy.audit_checked_at is None


@pytest.mark.parametrize("goals_section, expected", [
    ({}, True),
    ({"complete_audit": True}, True),
    ({"complete_audit": False}, False),
    ({"complete_audit": "false"}, True),  # 非布尔 → 回落默认 + warning（严格布尔判定）
    ({"complete_audit": "x"}, True),
])
def test_config_goals_complete_audit(goals_section, expected, monkeypatch):
    """#402: jarvis.json goals.complete_audit 解析（缺省 True；非布尔回落 True）。"""
    with _tmp_dir("home") as home, _tmp_dir("proj") as proj:
        monkeypatch.setenv("JARVIS_HOME", str(home))
        json_file = Path(proj) / "jarvis.json"
        data = {"goals": goals_section} if goals_section else {}
        json_file.write_text(json.dumps(data), encoding="utf-8")
        cfg = load_config(json_file=json_file, env_overrides=ENV_OVERRIDES)
        assert cfg.goals_complete_audit == expected


# ---------------------------------------------------------------- #404 进度汇报 report_progress


def test_format_progress_report_stable_shape():
    """#404: 稳定格式单一出处——[时间戳] done: …; doing: …; blocked: …；空白折叠；blocked 空 → none。"""
    out = g.format_progress_report("完成了 A\n  B", "在做 C", "", "2026-01-02T08:00:00+00:00")
    assert out == "[2026-01-02T08:00:00+00:00] done: 完成了 A B; doing: 在做 C; blocked: none"
    out2 = g.format_progress_report("d", "g", "卡点 X", "TS")
    assert out2 == "[TS] done: d; doing: g; blocked: 卡点 X"


def test_goal_note_progress_persists_and_rotates(goal_dir):
    """#404 AC1: 落盘 progress（带时间戳三段）+ 只保留最新+上一份（第二次汇报旧最新降级 prev）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=8)
    g.goal_note_turn(path=goal_dir, thread_id="t1")
    g1 = g.goal_note_progress(path=goal_dir, thread_id="t1", done="完成 A", doing="在做 B", blocked="")
    assert g1.progress is not None
    assert "done: 完成 A" in g1.progress and "doing: 在做 B" in g1.progress and "blocked: none" in g1.progress
    assert g1.progress_prev is None
    raw = json.loads(goal_dir.read_text(encoding="utf-8"))
    assert raw["t1"]["progress"] == g1.progress
    assert "progress_prev" not in raw["t1"]  # 无上一份 → 不写键
    # 时间戳为 ISO（与 completed_at 同款 UTC isoformat）
    assert g1.progress.startswith("[2") and "]" in g1.progress
    # 第二次汇报：旧最新降级 progress_prev，不建历史流水（只有两份）
    g2 = g.goal_note_progress(path=goal_dir, thread_id="t1", done="完成 A+B", doing="在做 C")
    assert g2.progress_prev == g1.progress
    assert "done: 完成 A+B" in g2.progress
    raw = json.loads(goal_dir.read_text(encoding="utf-8"))
    assert raw["t1"]["progress"] == g2.progress and raw["t1"]["progress_prev"] == g1.progress
    assert set(k for k in raw["t1"] if k.startswith("progress")) == {"progress", "progress_prev"}


def test_goal_note_progress_no_side_effects_on_state(goal_dir):
    """#404: 纯追加字段——不改 status/turns_used、不 bump goal_id（乐观版本不动）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=8)
    g.goal_note_turn(path=goal_dir, thread_id="t1")
    before = g.goal_status(path=goal_dir, thread_id="t1")
    after = g.goal_note_progress(path=goal_dir, thread_id="t1", done="d", doing="g")
    assert after.goal_id == before.goal_id
    assert after.status == before.status == g.GOAL_ACTIVE
    assert after.turns_used == before.turns_used == 1
    assert after.objective == before.objective and after.max_turns == before.max_turns


@pytest.mark.parametrize(
    "setup, done, doing, expected_exc",
    [
        (None, "d", "g", g.NoGoalError),                      # 无记录
        ("active", "", "g", g.GoalError),                      # done 空
        ("active", "  ", "g", g.GoalError),                    # done 全空白
        ("active", "d", "", g.GoalError),                      # doing 空
        ("active", "d", "\n ", g.GoalError),                   # doing 全空白
        ("complete", "d", "g", g.TerminalGoalError),           # 终态 complete
        ("budget_limited", "d", "g", g.TerminalGoalError),     # 终态 budget_limited
    ],
)
def test_goal_note_progress_gates(goal_dir, setup, done, doing, expected_exc):
    """#404 状态/参数门：无记录 NoGoalError；done/doing 空白 GoalError；终态 TerminalGoalError。"""
    if setup is not None:
        g.goal_set(path=goal_dir, thread_id="t1", objective="o")
        if setup == "complete":
            g.goal_complete(path=goal_dir, thread_id="t1", audit_evidence="e")
        elif setup == "budget_limited":
            g.goal_mark_budget_exhausted(path=goal_dir, thread_id="t1")
    with pytest.raises(expected_exc):
        g.goal_note_progress(path=goal_dir, thread_id="t1", done=done, doing=doing)


def test_goal_note_progress_allowed_when_paused(goal_dir):
    """#404: 非终态（paused）可写——进度是纯元数据，不影响续跑链；paused 会话手动对话可汇报。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    g.goal_pause(path=goal_dir, thread_id="t1")
    out = g.goal_note_progress(path=goal_dir, thread_id="t1", done="d", doing="g")
    assert out.status == g.GOAL_PAUSED and "done: d" in out.progress


def test_goal_note_progress_sets_flag_and_zeroes_streak(goal_dir):
    """#404: 汇报成功 → 置「本轮已汇报」旗（消费一次即清）+ 无汇报连击立即清零。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    for _ in range(5):
        g.note_turn_progress("t1", 1, False)
    assert g.progress_streak("t1", 1) == 5
    g.goal_note_progress(path=goal_dir, thread_id="t1", done="d", doing="g")
    assert g.progress_streak("t1", 1) == 0
    assert g.consume_progress_reported("t1", 1) is True   # 一次性
    assert g.consume_progress_reported("t1", 1) is False


def test_progress_streak_counter_funcs():
    """#404: 连击计数语义（已汇报清零/未汇报 +1）+ thread×goal 作用域隔离 + 清理。"""
    g.clear_progress_streaks()
    try:
        assert g.note_turn_progress("th", 1, False) == 1
        assert g.note_turn_progress("th", 1, False) == 2
        assert g.note_turn_progress("th", 1, True) == 0
        assert g.note_turn_progress("th", 1, False) == 1
        assert g.note_turn_progress("th", None, False) == 0  # goal_id None → 不写
        assert g.note_turn_progress("th-b", 1, False) == 1   # thread 隔离
        assert g.note_turn_progress("th", 2, False) == 1     # goal 隔离
        assert g.progress_streak("th", 1) == 1 and g.progress_streak("th", None) == 0
        g.clear_progress_streaks("th")
        assert g.progress_streak("th", 1) == 0 and g.progress_streak("th-b", 1) == 1
        g.clear_progress_streaks()
        assert g.progress_streak("th-b", 1) == 0
    finally:
        g.clear_progress_streaks()


def test_progress_reported_flag_none_goal_and_scope():
    """#404: 已汇报旗 goal_id None → no-op/False；thread 作用域隔离。"""
    g.clear_progress_streaks()
    try:
        g.note_progress_reported("t1", None)
        assert g.consume_progress_reported("t1", 1) is False
        g.note_progress_reported("t1", 3)
        assert g.consume_progress_reported("t1", 3) is True
        assert g.consume_progress_reported("t2", 3) is False
        g.note_progress_reported("t2", 4)
        g.clear_progress_streaks("t2")
        assert g.consume_progress_reported("t2", 4) is False
    finally:
        g.clear_progress_streaks()


def test_goal_resume_clears_progress_streaks(goal_dir):
    """#404: /goal resume 重启清零无汇报连击与已汇报旗（与空回合/execute 失败计数同纪律）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    g.note_turn_progress("t1", 1, False)
    g.note_progress_reported("t1", 1)
    g.goal_pause(path=goal_dir, thread_id="t1")
    st = g.goal_resume(path=goal_dir, thread_id="t1")
    assert st.status == g.GOAL_ACTIVE
    assert g.progress_streak("t1", 1) == 0
    assert g.consume_progress_reported("t1", 1) is False


def _pctx(streak, every=None, **over):
    ctx = {"thread_id": "t1", "plan_mode": False, "pending_interrupt": False,
           "empty_turn_count": 0, "progress_streak": streak}
    if every is not None:
        ctx["progress_every_turns"] = every
    ctx.update(over)
    return ctx


def test_progress_request_nudge_table(goal_dir):
    """#404 AC2: 索取纯函数真值表——active 且连击≥阈值才索取；阈值≤0 从不；非 active/无 goal 不索取。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    active = g.goal_status(path=goal_dir, thread_id="t1")
    nudge = g.progress_request_nudge(active, _pctx(10, every=10))
    assert nudge is not None and "report_progress" in nudge and "先" in nudge
    assert g.progress_request_nudge(active, _pctx(9, every=10)) is None   # 未达阈值
    assert g.progress_request_nudge(active, _pctx(99, every=0)) is None   # 0=从不索取
    assert g.progress_request_nudge(active, _pctx(99, every=-1)) is None  # 负值同关闭
    assert g.progress_request_nudge(active, _pctx(99)) is not None        # 缺省阈值 10
    assert g.progress_request_nudge(None, _pctx(99, every=10)) is None    # 无 goal
    g.goal_pause(path=goal_dir, thread_id="t1")
    paused = g.goal_status(path=goal_dir, thread_id="t1")
    assert g.progress_request_nudge(paused, _pctx(99, every=10)) is None  # 非 active
    g.clear_empty_turns()


def test_continuation_decision_appends_progress_nudge(goal_dir):
    """#404 AC2: 续跑 prompt 达阈值附「先汇报再继续」；未达不附；预算收尾轮不附（收尾轮自带结构化汇报）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=100)
    goal = g.goal_status(path=goal_dir, thread_id="t1")
    d = g.continuation_decision(goal, _Turn(), _pctx(10, every=10))
    assert d.kind == "continuation" and "report_progress" in d.prompt
    d2 = g.continuation_decision(goal, _Turn(), _pctx(9, every=10))
    assert "report_progress" not in d2.prompt
    # 预算收尾轮：max_turns=2、turns_used=1 → 下一轮 kind=budget，连击再高也不附索取
    g.goal_set(path=goal_dir, thread_id="t2", objective="o", max_turns=2)
    g.goal_note_turn(path=goal_dir, thread_id="t2")
    budget_goal = g.goal_status(path=goal_dir, thread_id="t2")
    d3 = g.continuation_decision(budget_goal, _Turn(), _pctx(99, every=10))
    assert d3.kind == "budget" and "report_progress" not in d3.prompt


def test_after_turn_progress_streak_chain(goal_dir, _home):
    """#404 AC2 端到端：连续 N 轮无汇报 → 第 N 轮续跑 prompt 含索取；汇报后计数清零不再索取。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=0)  # 不限档，续跑链恒活
    n = g.PROGRESS_EVERY_TURNS_DEFAULT
    for i in range(1, n):
        r = g.after_turn("t1", _Turn(), "干活")
        assert r.kind == "continuation" and "report_progress" not in r.prompt, f"turn {i}"
        assert g.progress_streak("t1", 1) == i
    r = g.after_turn("t1", _Turn(), "干活")  # 第 n 轮：连击达阈值
    assert "report_progress" in r.prompt and "先" in r.prompt
    assert g.progress_streak("t1", 1) == n
    # 汇报（工具同款写路径）→ 下一轮不索取（旗消费清零），再下一轮重新 +1
    g.goal_note_progress(path=goal_dir, thread_id="t1", done="d", doing="g")
    r2 = g.after_turn("t1", _Turn(), "干活")
    assert "report_progress" not in r2.prompt
    assert g.progress_streak("t1", 1) == 0
    r3 = g.after_turn("t1", _Turn(), "干活")
    assert "report_progress" not in r3.prompt and g.progress_streak("t1", 1) == 1


def test_after_turn_progress_cancel_turn_still_counts(goal_dir, _home):
    """#404: cancel 轮同样计入无汇报连击（该轮同样无汇报；索取只提醒不门禁，多计无害）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)
    r = g.after_turn("t1", _Turn(outcome="cancel"), "干活")
    assert r.kind == "none"
    assert g.progress_streak("t1", 1) == 1


def test_after_turn_progress_inactive_no_count(goal_dir, _home):
    """#404: active=False（运行环境收尾）→ 连击不更新（只读）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)
    g.note_turn_progress("t1", 1, False)
    g.after_turn("t1", _Turn(), "干活", active=False)
    assert g.progress_streak("t1", 1) == 1  # 不变


def test_after_turn_progress_paused_goal_no_count(goal_dir, _home):
    """#404: goal 非 active（paused）→ 连击不更新（索取只在 active 续跑面出现）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)
    g.goal_pause(path=goal_dir, thread_id="t1")
    g.after_turn("t1", _Turn(), "干活")
    assert g.progress_streak("t1", 1) == 0


def test_completed_items_reminder_picks_up_progress(goal_dir):
    """#404×#403 接缝零改动验证：progress 字段被 #403 completed_items_reminder 候选字段直接拾取。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    assert g.completed_items_reminder(g.goal_status(path=goal_dir, thread_id="t1")) is None  # 汇报前
    g.goal_note_progress(path=goal_dir, thread_id="t1", done="完成 A", doing="在做 B", blocked="卡点 C")
    goal = g.goal_status(path=goal_dir, thread_id="t1")
    reminder = g.completed_items_reminder(goal)
    assert reminder is not None
    assert "done: 完成 A" in reminder and "doing: 在做 B" in reminder and "blocked: 卡点 C" in reminder
    note = g.post_compaction_note(goal)
    assert "已完成条目（不要重做）" in note and "完成 A" in note


def test_goal_progress_persistence_round_trip(goal_dir):
    """#404: to_dict 仅非 None 才写键；from_dict 缺省 None（旧记录无键兼容）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    raw = json.loads(goal_dir.read_text(encoding="utf-8"))
    assert "progress" not in raw["t1"] and "progress_prev" not in raw["t1"]
    g.goal_note_progress(path=goal_dir, thread_id="t1", done="d", doing="g")
    raw = json.loads(goal_dir.read_text(encoding="utf-8"))
    assert isinstance(raw["t1"]["progress"], str) and "progress_prev" not in raw["t1"]
    goal = g.goal_status(path=goal_dir, thread_id="t1")
    assert goal.progress == raw["t1"]["progress"] and goal.progress_prev is None
    rec = dict(raw["t1"])
    rec.pop("progress")
    assert g.Goal.from_dict(rec, "t1").progress is None


@pytest.mark.parametrize("goals_section, expected", [
    ({}, 10),
    ({"progress_every_turns": 3}, 3),
    ({"progress_every_turns": 0}, 0),
    ({"progress_every_turns": -5}, 0),
    ({"progress_every_turns": 99999}, 9999),
    ({"progress_every_turns": "x"}, 10),
])
def test_config_goals_progress_every_turns(goals_section, expected, monkeypatch):
    """#404: jarvis.json goals.progress_every_turns 解析（缺省 10；钳 [0,9999]；0=从不索取；非数字回落）。"""
    with _tmp_dir("home") as home, _tmp_dir("proj") as proj:
        monkeypatch.setenv("JARVIS_HOME", str(home))
        json_file = Path(proj) / "jarvis.json"
        data = {"goals": goals_section} if goals_section else {}
        json_file.write_text(json.dumps(data), encoding="utf-8")
        cfg = load_config(json_file=json_file, env_overrides=ENV_OVERRIDES)
        assert cfg.goals_progress_every_turns == expected


def test_progress_every_turns_default_drift_guard():
    """#404: config 缺省与 goals.PROGRESS_EVERY_TURNS_DEFAULT 同源（防两处字面量漂移）。"""
    assert g.PROGRESS_EVERY_TURNS_DEFAULT == 10
    with _tmp_dir("home") as home, _tmp_dir("proj") as proj:
        import os as _os

        old_home = _os.environ.get("JARVIS_HOME")
        _os.environ["JARVIS_HOME"] = str(home)
        try:
            json_file = Path(proj) / "jarvis.json"
            json_file.write_text("{}", encoding="utf-8")
            cfg = load_config(json_file=json_file, env_overrides=ENV_OVERRIDES)
            assert cfg.goals_progress_every_turns == g.PROGRESS_EVERY_TURNS_DEFAULT
        finally:
            if old_home is None:
                _os.environ.pop("JARVIS_HOME", None)
            else:
                _os.environ["JARVIS_HOME"] = old_home



# ---------------------------------------------------------------- #406 无进展检测


@pytest.fixture(autouse=True)
def _clear_no_progress_state():
    """#406: 内存计数不跨测试泄漏（clear_progress_streaks 同款纪律；autouse 覆盖全模块）。"""
    g.clear_no_progress()
    yield
    g.clear_no_progress()


_SIG_A = ("execute", '{"command": "pytest -q"}', "fp-same")
_SIG_B = ("execute", '{"command": "pytest -q -x"}', "fp-same")


def test_no_progress_observation_streak_and_reset():
    """#406 检测 1: 同签名连击 +1；签名变化重新武装（=1）；goal_id None → 0 不写；thread 隔离。"""
    assert g.note_tool_observation("t1", 1, _SIG_A) == 1
    assert g.note_tool_observation("t1", 1, _SIG_A) == 2
    assert g.note_tool_observation("t1", 1, _SIG_B) == 1  # 签名变化重新武装
    assert g.note_tool_observation("t1", 1, _SIG_A) == 1  # 再变化再重新武装
    assert g.note_tool_observation("t1", 1, _SIG_A) == 2  # 同签名连击 +1
    assert g.note_tool_observation("t1", None, _SIG_A) == 0  # 无 goal_id 不写
    assert g.no_progress_repeat_state("t1", None) == (0, 0)
    assert g.no_progress_repeat_state("t2", 1) == (0, 0)  # thread 隔离
    assert g.no_progress_repeat_state("t1", 2) == (0, 0)  # goal 隔离


def test_is_file_change_pure():
    """#406 检测 2: write/edit/delete 不论成败算变更；execute 只认 commit/push/gh pr 类命令。"""
    assert g.is_file_change("write_file", {"file_path": "a.py"})
    assert g.is_file_change("edit_file", {})
    assert g.is_file_change("delete", {})
    assert g.is_file_change("execute", {"command": "git commit -m x"})
    assert g.is_file_change("execute", {"command": "git push origin main"})
    assert g.is_file_change("execute", {"command": "gh pr create --base main"})
    assert not g.is_file_change("execute", {"command": "git status"})
    assert not g.is_file_change("execute", {"command": "pytest -q"})
    assert not g.is_file_change("execute", None)
    assert not g.is_file_change("read_file", {})
    assert not g.is_file_change("task", {})


def test_no_progress_repeat_nudge_then_pause(goal_dir, _home):
    """#406 检测 1 两段式: 达阈值 → nudge 附续跑输入（不暂停、只一次）；nudge 后连击再增长 → paused + prompt=None 断链。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    for _ in range(g.NO_PROGRESS_REPEAT_DEFAULT):
        g.note_tool_observation("t1", 1, _SIG_A)
    # 达阈值首回合：nudge 附上，不暂停
    r = g.after_turn("t1", _Turn(), "干活")
    assert r.kind == "continuation" and r.paused is False
    assert "[无进展提醒]" in r.prompt and "重复" in r.prompt
    assert g.goal_status(path=goal_dir, thread_id="t1").status == g.GOAL_ACTIVE
    # 无新观测 → 不重复 nudge、也不暂停（nudge 只一次，断链判定要新观测）
    r = g.after_turn("t1", _Turn(), "干活")
    assert r.paused is False and "[无进展提醒]" not in (r.prompt or "")
    # nudge 后再重复一次（连击增长 = 仍触发）→ 暂停 + 断链
    g.note_tool_observation("t1", 1, _SIG_A)
    r = g.after_turn("t1", _Turn(), "干活")
    assert r.paused is True
    assert r.prompt is None  # #406 暂停路径真正断链（与 #66 并存语义不同）
    st = g.goal_status(path=goal_dir, thread_id="t1")
    assert st.status == g.GOAL_PAUSED
    assert st.last_stop_reason == g.no_progress_stop_reason("repeat", g.NO_PROGRESS_REPEAT_DEFAULT + 1)


def test_no_progress_repeat_change_path_after_nudge_no_pause(goal_dir, _home):
    """#406 检测 1: nudge 后签名变化（换路径）→ 重新武装，不暂停。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    for _ in range(g.NO_PROGRESS_REPEAT_DEFAULT):
        g.note_tool_observation("t1", 1, _SIG_A)
    r = g.after_turn("t1", _Turn(), "干活")
    assert "[无进展提醒]" in r.prompt
    g.note_tool_observation("t1", 1, _SIG_B)  # 换参数 = 换路径
    r = g.after_turn("t1", _Turn(), "干活")
    assert r.paused is False
    assert g.no_progress_repeat_state("t1", 1) == (1, 0)  # 重新武装且 nudge 旗清


def test_no_change_nudge_then_pause(goal_dir, _home):
    """#406 检测 2 两段式: M 连轮 token 消耗零变更 → nudge；再一轮仍零变更 → paused + prompt=None。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    usage = {"delta_tokens": 100}
    for _ in range(g.NO_CHANGE_TURNS_DEFAULT - 1):
        r = g.after_turn("t1", _Turn(last_usage=usage), "干活")
        assert r.paused is False
    # 达阈值回合 → nudge
    r = g.after_turn("t1", _Turn(last_usage=usage), "干活")
    assert r.paused is False
    assert "[无进展提醒]" in r.prompt and "零文件变更" in r.prompt
    # 再一轮仍零变更（连击增长）→ 暂停 + 断链
    r = g.after_turn("t1", _Turn(last_usage=usage), "干活")
    assert r.paused is True and r.prompt is None
    st = g.goal_status(path=goal_dir, thread_id="t1")
    assert st.status == g.GOAL_PAUSED
    assert st.last_stop_reason == g.no_progress_stop_reason("no_change", g.NO_CHANGE_TURNS_DEFAULT + 1)


def test_no_change_reset_by_file_change(goal_dir, _home):
    """#406 检测 2: 观测到文件变更动作 → 连击与 nudge 旗清零。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    usage = {"delta_tokens": 100}
    for _ in range(5):
        g.after_turn("t1", _Turn(last_usage=usage), "干活")
    assert g.no_change_state("t1", 1)[0] == 5
    g.note_file_change("t1")
    r = g.after_turn("t1", _Turn(last_usage=usage), "干活")
    assert g.no_change_state("t1", 1) == (0, 0)
    assert r.paused is False


def test_no_change_cancel_turn_does_not_count(goal_dir, _home):
    """#406 检测 2: cancel/abandon 轮不动计数（note_turn_activity 同纪律）；变更旗仍消费防跨轮悬挂。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    usage = {"delta_tokens": 100}
    g.after_turn("t1", _Turn(last_usage=usage), "干活")
    assert g.no_change_state("t1", 1)[0] == 1
    g.note_file_change("t1")  # cancel 轮带变更旗
    g.after_turn("t1", _Turn(outcome="cancel", last_usage=usage), "取消")
    assert g.no_change_state("t1", 1)[0] == 1  # 计数不动
    assert g.consume_file_changes("t1") == 0  # 旗已消费不悬挂


def test_no_change_zero_tokens_does_not_count(goal_dir, _home):
    """#406 检测 2: 无 token 消耗且无变更 → 不动（没消耗没产出的轮不算「消耗了却没产出」）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    for _ in range(5):
        g.after_turn("t1", _Turn(), "干活")  # last_usage=None → tdelta=0
    assert g.no_change_state("t1", 1)[0] == 0


def test_no_progress_thresholds_disable(goal_dir, _home):
    """#406: 阈值 ≤0 = 对应检测禁用（连击照记但永不 nudge / 永不暂停）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    usage = {"delta_tokens": 100}
    for _ in range(12):
        g.note_tool_observation("t1", 1, _SIG_A)
    r = None
    for _ in range(12):
        r = g.after_turn(
            "t1", _Turn(last_usage=usage), "干活", no_progress_repeat=0, no_change_turns=0
        )
        assert r.paused is False
    assert "[无进展提醒]" not in (r.prompt or "")


def test_goal_resume_clears_no_progress(goal_dir):
    """#406: /goal resume 重启清零两类连击 + nudge 旗 + 变更旗（与 #404 同款纪律）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o")
    g.note_tool_observation("t1", 1, _SIG_A)
    g.note_tool_observation("t1", 1, _SIG_A)
    g.mark_no_progress_nudged("t1", 1, 2)
    g.note_turn_no_change("t1", 1, False, True)
    g.mark_no_change_nudged("t1", 1, 1)
    g.note_file_change("t1")
    g.goal_pause(path=goal_dir, thread_id="t1")
    st = g.goal_resume(path=goal_dir, thread_id="t1")
    assert st.status == g.GOAL_ACTIVE
    assert g.no_progress_repeat_state("t1", 1) == (0, 0)
    assert g.no_change_state("t1", 1) == (0, 0)
    assert g.consume_file_changes("t1") == 0


@pytest.mark.parametrize("goals_section, expected", [
    ({}, 4),
    ({"no_progress_repeat": 6}, 6),
    ({"no_progress_repeat": 0}, 0),
    ({"no_progress_repeat": -5}, 0),
    ({"no_progress_repeat": 99999}, 9999),
    ({"no_progress_repeat": "x"}, 4),
])
def test_config_goals_no_progress_repeat(goals_section, expected, monkeypatch):
    """#406: jarvis.json goals.no_progress_repeat 解析（缺省 4；钳 [0,9999]；0=禁用；非数字回落）。"""
    with _tmp_dir("home") as home, _tmp_dir("proj") as proj:
        monkeypatch.setenv("JARVIS_HOME", str(home))
        json_file = Path(proj) / "jarvis.json"
        data = {"goals": goals_section} if goals_section else {}
        json_file.write_text(json.dumps(data), encoding="utf-8")
        cfg = load_config(json_file=json_file, env_overrides=ENV_OVERRIDES)
        assert cfg.goals_no_progress_repeat == expected


@pytest.mark.parametrize("goals_section, expected", [
    ({}, 8),
    ({"no_change_turns": 3}, 3),
    ({"no_change_turns": 0}, 0),
    ({"no_change_turns": -5}, 0),
    ({"no_change_turns": 99999}, 9999),
    ({"no_change_turns": "x"}, 8),
])
def test_config_goals_no_change_turns(goals_section, expected, monkeypatch):
    """#406: jarvis.json goals.no_change_turns 解析（缺省 8；钳 [0,9999]；0=禁用；非数字回落）。"""
    with _tmp_dir("home") as home, _tmp_dir("proj") as proj:
        monkeypatch.setenv("JARVIS_HOME", str(home))
        json_file = Path(proj) / "jarvis.json"
        data = {"goals": goals_section} if goals_section else {}
        json_file.write_text(json.dumps(data), encoding="utf-8")
        cfg = load_config(json_file=json_file, env_overrides=ENV_OVERRIDES)
        assert cfg.goals_no_change_turns == expected


def test_no_progress_defaults_drift_guard():
    """#406: config 缺省与 goals.NO_PROGRESS_REPEAT_DEFAULT / NO_CHANGE_TURNS_DEFAULT 同源（防漂移）。"""
    assert g.NO_PROGRESS_REPEAT_DEFAULT == 4
    assert g.NO_CHANGE_TURNS_DEFAULT == 8
    with _tmp_dir("home") as home, _tmp_dir("proj") as proj:
        import os as _os

        old_home = _os.environ.get("JARVIS_HOME")
        _os.environ["JARVIS_HOME"] = str(home)
        try:
            json_file = Path(proj) / "jarvis.json"
            json_file.write_text("{}", encoding="utf-8")
            cfg = load_config(json_file=json_file, env_overrides=ENV_OVERRIDES)
            assert cfg.goals_no_progress_repeat == g.NO_PROGRESS_REPEAT_DEFAULT
            assert cfg.goals_no_change_turns == g.NO_CHANGE_TURNS_DEFAULT
        finally:
            if old_home is None:
                _os.environ.pop("JARVIS_HOME", None)
            else:
                _os.environ["JARVIS_HOME"] = old_home
