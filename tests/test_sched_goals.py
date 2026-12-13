"""工单 07（#156，#149 子任务）测试：定时任务 = 目标循环（kernel 驱动目标回合）。

Seams：
- src.sched_goals（纯逻辑层：prepare_goal_turn / finish_goal_run / resume_goal，
  状态一律重读全局 goals.json 为准，不信模型回复文本自述）
- scheduler._run_task 的 goal 接线（run-first / run-continue / 预算收尾轮 /
  budget-transition / blocked / 终态各分支）
- GUI 面板 blocked 一键续跑在 test_gui_sched_goals.py（offscreen）

验收（#156）：a) 目标状态跨 kernel 从 goals.json 恢复；b) complete → runs
goal 字段含 evidence+artifact；c) blocked → 降级通知 + 面板一键续跑；
d) 预算到顶 → budget_limited 终态通知（不跑 agent）。

纪律：全部自建目录（不用 tmp_path / tempfile.mkdtemp——本机 pytest 基 temp
目录 WinError 5 中毒，AGENTS.md 已知问题），目录名带 pid + 纳秒时戳避免
同机并发撞名。
"""
import os
import shutil
import tempfile
import time
from pathlib import Path

import pytest

from src import goals, sched_autonomy, sched_goals, scheduler
from tests.conftest import make_fake_config

# ---------------------------------------------------------------- 自建基目录

_BASES: list[Path] = []


def _new_base() -> Path:
    base = Path(tempfile.gettempdir()) / f"jarvis_sched_goals_{os.getpid()}_{time.time_ns()}"
    base.mkdir(parents=True)
    (base / "schedules").mkdir()
    _BASES.append(base)
    return base


def _new_home() -> Path:
    """自建 JARVIS_HOME（goals.json 全局记录所在）；入 _BASES 统一清理。"""
    home = Path(tempfile.gettempdir()) / f"jarvis_sched_goals_home_{os.getpid()}_{time.time_ns()}"
    home.mkdir(parents=True)
    _BASES.append(home)
    return home


@pytest.fixture(autouse=True)
def _cleanup_bases():
    yield
    for base in _BASES:
        shutil.rmtree(base, ignore_errors=True)
    _BASES.clear()


# ---------------------------------------------------------------- 常量 / 测试替身

TID = "sched-t-goal"  # = sched_goals.goal_thread_id("t-goal")

TASK = {
    "id": "t-goal",
    "task": "做事",
    "goal": "完成季度报告",
    "goal_max_turns": 4,
    "cron": "0 8 * * *",
    "save_path": "vault:Inbox/",
}
TASK2 = dict(TASK, goal_max_turns=2)


class RecAgent:
    """记录式 agent：记 prompt 尾；无 permission_state 属性 → state=None
    （缺省 proxy 档、不取 N 档裁决）；blocker 回调模拟模型侧轮内写 goal_block。"""

    def __init__(self, blocker=None):
        self.calls = 0
        self.prompts: list[str] = []
        self.blocker = blocker

    def invoke(self, payload, config=None):  # noqa: ANN001, A002
        self.calls += 1
        self.prompts.append(str(payload["messages"][-1]["content"]))
        if self.blocker is not None:
            self.blocker()
        return {"messages": [type("M", (), {"type": "ai", "content": "正文"})()]}


def _seed_active(p: Path, used: int, max_turns: int) -> None:
    """预置 active 目标记录：goal_set + goal_note_turn x used（turns_used = used）。"""
    goals.goal_set(p, TID, objective=TASK2["goal"], max_turns=max_turns)
    for _ in range(used):
        goals.goal_note_turn(p, TID)


# ==================== 一、纯逻辑：prepare / finish / resume 判定表 ====================


def test_prepare_run_first_creates_goal_and_discipline():
    """无记录 → run-first：建目标 + 记第 1 回合 + 纪律块入 prompt 尾。"""
    base = _new_base()
    p = base / "goals.json"
    plan = sched_goals.prepare_goal_turn(TASK, p)
    assert plan.mode == sched_goals.MODE_RUN_FIRST
    g = goals.goal_status(p, TID)
    assert g.status == goals.GOAL_ACTIVE and g.turns_used == 1
    assert "目标循环纪律" in plan.prompt_suffix and TASK["goal"] in plan.prompt_suffix
    assert plan.goal_field == "active 1/4"


def test_prepare_continuation_rounds():
    """active 未顶格 → run-continue：[目标续跑 N/M] 前缀 + 回合计数推进。"""
    base = _new_base()
    p = base / "goals.json"
    assert sched_goals.prepare_goal_turn(TASK, p).mode == sched_goals.MODE_RUN_FIRST
    plan = sched_goals.prepare_goal_turn(TASK, p)
    assert plan.mode == sched_goals.MODE_RUN_CONTINUE
    assert plan.prompt_suffix.startswith("[目标续跑 2/4]")
    assert plan.goal_field == "active 2/4"
    plan3 = sched_goals.prepare_goal_turn(TASK, p)
    assert plan3.prompt_suffix.startswith("[目标续跑 3/4]")


def test_budget_round_then_transition_then_terminal():
    """顶格轮 [目标预算耗尽 4/4]；该轮不收口 → 下 tick budget-transition（不跑
    agent、落终态 + 通知）；终态后再 tick = 静默跳过。"""
    base = _new_base()
    p = base / "goals.json"
    for _ in range(3):
        sched_goals.prepare_goal_turn(TASK, p)
    plan = sched_goals.prepare_goal_turn(TASK, p)
    assert plan.mode == sched_goals.MODE_RUN_BUDGET
    assert plan.prompt_suffix.startswith("[目标预算耗尽 4/4]")
    assert plan.goal_field == "active 4/4"
    # 不调 finish（模拟预算轮未写终态）→ 下一 tick 过渡
    trans = sched_goals.prepare_goal_turn(TASK, p)
    assert trans.mode == sched_goals.MODE_BUDGET_TRANSITION
    assert goals.goal_status(p, TID).status == goals.GOAL_BUDGET_LIMITED
    assert trans.goal_field == "budget 4/4" and trans.notify_detail
    again = sched_goals.prepare_goal_turn(TASK, p)
    assert again.mode == sched_goals.MODE_SKIP_TERMINAL


def test_budget_round_finish_auto_marks_exhausted():
    """预算轮跑完目标仍 active → kernel 自动落 budget_limited（收尾收口）。"""
    base = _new_base()
    p = base / "goals.json"
    for _ in range(3):
        sched_goals.prepare_goal_turn(TASK, p)
    plan = sched_goals.prepare_goal_turn(TASK, p)
    fin = sched_goals.finish_goal_run(TASK, plan, p)
    assert fin.suppress_ok is True
    assert goals.goal_status(p, TID).status == goals.GOAL_BUDGET_LIMITED
    assert fin.field == "budget 4/4"


def test_complete_goal_reflected_in_runs_field():
    """G2：模型侧 complete_goal（带审计证据）→ finish 把 evidence+artifact 写入 goal 字段。"""
    base = _new_base()
    p = base / "goals.json"
    plan = sched_goals.prepare_goal_turn(TASK, p)
    goals.goal_complete(p, TID, audit_evidence="pytest passed 10/10")
    fin = sched_goals.finish_goal_run(TASK, plan, p, artifact_path="/x/t-goal-2026-01-01.md")
    assert fin.suppress_ok is False
    assert fin.field.startswith("complete 1/4")
    assert "evidence=pytest passed 10/10" in fin.field
    assert "artifact=/x/t-goal-2026-01-01.md" in fin.field


def test_blocked_goal_skip_and_one_shot_resume():
    """G3：blocked → 本 tick 静默跳过（无 prompt 尾）；resume_goal 回 active 后
    下 tick 正常续跑。"""
    base = _new_base()
    p = base / "goals.json"
    plan = sched_goals.prepare_goal_turn(TASK, p)
    goals.goal_block(p, TID, reason="execute 熔断")
    fin = sched_goals.finish_goal_run(TASK, plan, p)
    assert fin.suppress_ok is True
    assert fin.field == "blocked | reason=execute 熔断"
    assert "blocked" in fin.detail and "execute 熔断" in fin.detail
    skip = sched_goals.prepare_goal_turn(TASK, p)
    assert skip.mode == sched_goals.MODE_SKIP_BLOCKED and skip.prompt_suffix == ""
    assert sched_goals.resume_goal("t-goal", p) == ""
    assert goals.goal_status(p, TID).status == goals.GOAL_ACTIVE
    cont = sched_goals.prepare_goal_turn(TASK, p)
    assert cont.mode == sched_goals.MODE_RUN_CONTINUE and cont.goal_field == "active 2/4"


def test_resume_terminal_and_missing():
    base = _new_base()
    p = base / "goals.json"
    goals.goal_set(p, TID, objective="x", max_turns=1)
    goals.goal_complete(p, TID, audit_evidence="ev")
    msg = sched_goals.resume_goal("t-goal", p)
    assert msg and "终态" in msg
    assert "无目标记录" in sched_goals.resume_goal("nope", p)


def test_finish_active_round_and_none_plan():
    base = _new_base()
    p = base / "goals.json"
    plan = sched_goals.prepare_goal_turn(TASK, p)
    fin = sched_goals.finish_goal_run(TASK, plan, p)
    assert fin.field == "active 1/4" and fin.suppress_ok is False
    assert sched_goals.finish_goal_run(TASK, None, p) is None


def test_has_goal_contract():
    assert sched_goals.has_goal({"goal": "x"}) is True
    assert sched_goals.has_goal({"goal": "  "}) is False
    assert sched_goals.has_goal({}) is False
    assert sched_goals.has_goal(None) is False


def test_goal_state_panel_seam(monkeypatch):
    """goal_state（goals_path=None → 全局，经 JARVIS_HOME 解析）：无记录 None。"""
    home = _new_home()
    monkeypatch.setenv("JARVIS_HOME", str(home))
    gp = home / "goals.json"
    goals.goal_set(gp, "sched-a", objective="a", max_turns=2)
    goals.goal_set(gp, "sched-b", objective="b", max_turns=2)
    goals.goal_block(gp, "sched-b", reason="r")
    goals.goal_set(gp, "sched-c", objective="c", max_turns=2)
    goals.goal_complete(gp, "sched-c", audit_evidence="ev")
    assert sched_goals.goal_state("x") is None
    assert sched_goals.goal_state("a") == "active"
    assert sched_goals.goal_state("b") == "blocked"
    assert sched_goals.goal_state("c") == "complete"


def test_goal_field_text_forms():
    paused = goals.Goal(thread_id="t", goal_id=1, objective="x",
                       status=goals.GOAL_PAUSED, turns_used=1, max_turns=0)
    assert sched_goals.goal_field_text(None) == ""
    assert sched_goals.goal_field_text(paused) == "paused 1/∞"
    budget = goals.Goal(thread_id="t", goal_id=1, objective="x",
                       status=goals.GOAL_BUDGET_LIMITED, turns_used=4, max_turns=4)
    assert sched_goals.goal_field_text(budget) == "budget 4/4"
    done = goals.Goal(thread_id="t", goal_id=1, objective="x",
                     status=goals.GOAL_COMPLETE, turns_used=2, max_turns=5,
                     audit_evidence="ev")
    assert sched_goals.goal_field_text(done, artifact_path="/a.md") == (
        "complete 2/5 evidence=ev artifact=/a.md"
    )
    assert goals.goal_max_turns_label(0) == "∞"


# ==================== 二、kernel 接线（scheduler._run_task × goals.json） ====================


def test_kernel_first_run_goal_tail_and_discipline(monkeypatch):
    """首跑成功：runs 行 12 键 goal 尾键 = active 1/2；prompt 尾含目标循环纪律。"""
    base = _new_base()
    home = _new_home()
    monkeypatch.setenv("JARVIS_HOME", str(home))
    cfg = make_fake_config(base)
    agent = RecAgent()
    done: list = []
    scheduler._run_task(agent, cfg, TASK2, on_done=lambda *a: done.append(a))
    assert agent.calls == 1
    assert "目标循环纪律" in agent.prompts[0] and TASK2["goal"] in agent.prompts[0]
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "t-goal")
    assert len(rows) == 1
    assert list(rows[0].keys()) == list(sched_autonomy.RUN_KEYS)
    assert rows[0]["status"] == "ok" and rows[0]["goal"] == "active 1/2"
    assert len(done) == 1 and done[0][1] is True and done[0][2].endswith(".md")


def test_kernel_budget_transition_no_agent_run(monkeypatch):
    """预算到顶 → budget-transition：不跑 agent、一行 goal-budget、降级通知；
    终态后再次 tick 静默跳过（无新增行、无通知）。"""
    base = _new_base()
    home = _new_home()
    monkeypatch.setenv("JARVIS_HOME", str(home))
    cfg = make_fake_config(base)
    _seed_active(home / "goals.json", used=2, max_turns=2)
    agent = RecAgent()
    done: list = []
    scheduler._run_task(agent, cfg, TASK2, on_done=lambda *a: done.append(a))
    assert agent.calls == 0
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "t-goal")
    assert len(rows) == 1
    assert rows[0]["status"] == "goal-budget" and rows[0]["goal"] == "budget 2/2"
    assert len(done) == 1 and done[0][1] is False and "budget_limited" in done[0][2]
    scheduler._run_task(agent, cfg, TASK2, on_done=lambda *a: done.append(a))
    assert agent.calls == 0
    assert len(sched_autonomy.read_runs(cfg.schedules_dir, "t-goal")) == 1
    assert len(done) == 1


def test_kernel_blocked_silent_skip(monkeypatch):
    """blocked（上轮模型侧写回）→ 本 tick 静默跳过：不跑 agent、无 runs 行、无通知。"""
    base = _new_base()
    home = _new_home()
    monkeypatch.setenv("JARVIS_HOME", str(home))
    cfg = make_fake_config(base)
    gp = home / "goals.json"
    goals.goal_set(gp, TID, objective=TASK2["goal"], max_turns=2)
    goals.goal_block(gp, TID, reason="execute 熔断")
    agent = RecAgent()
    done: list = []
    scheduler._run_task(agent, cfg, TASK2, on_done=lambda *a: done.append(a))
    assert agent.calls == 0
    assert sched_autonomy.read_runs(cfg.schedules_dir, "t-goal") == []
    assert done == []


def test_kernel_blocked_during_run_suppresses_ok(monkeypatch):
    """G3 接线：agent 轮内模型侧 goal_block 写回 → runs 行 status 仍 ok 但
    goal 字段 = blocked | reason=…；on_done 发降级通知（False + 原因）而非成功。"""
    base = _new_base()
    home = _new_home()
    monkeypatch.setenv("JARVIS_HOME", str(home))
    cfg = make_fake_config(base)
    gp = home / "goals.json"

    def blocker() -> None:
        goals.goal_block(gp, TID, reason="execute 熔断")

    agent = RecAgent(blocker=blocker)
    done: list = []
    scheduler._run_task(agent, cfg, TASK2, on_done=lambda *a: done.append(a))
    assert agent.calls == 1
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "t-goal")
    assert len(rows) == 1
    assert rows[0]["status"] == "ok" and rows[0]["goal"] == "blocked | reason=execute 熔断"
    assert len(done) == 1 and done[0][1] is False
    assert "blocked" in done[0][2] and "execute 熔断" in done[0][2]
