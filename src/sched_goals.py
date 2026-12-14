"""定时任务 = 目标循环（#149 工单 07，#156）纯逻辑层。

任务 JSON `goal` 字段非空 = 目标循环模式：每个 cron tick 推进一个「目标回合」，
状态存全局 ~/.jarvis/goals.json，thread_id = sched-{task_id}（与模型侧
update_goal / complete_goal 工具（src/goal_tools）同一记录，同一文件）：

- 无目标记录 → goal_set 创建（max_turns 取任务 goal_max_turns，缺省 goals 默认）
  并记第 1 回合（turns_used 0→1），prompt 尾部追加目标循环纪律块；
- active 且回合未到顶 → 自动续跑（[目标续跑 N/M]，goals.continuation_prompt）；
- active 且下一回合 = 顶格 → 收尾交接轮（[目标预算耗尽 N/M]，goals.budget_prompt），
  该轮跑完 kernel 落 budget_limited 终态；
- active 且回合已到顶（上一收尾轮后）→ budget-transition：不跑 agent，
  落 budget_limited + 写 runs.jsonl goal-budget 行 + on_done 通知；
- blocked / paused → 本 tick 静默跳过（不写 runs 行、不通知）；
  blocked 面板可一键续跑（resume_goal → goal_resume 回 active）；
- 终态（complete / budget_limited）→ 静默跳过，不再自动续跑。

kernel（scheduler._run_task）调 prepare_goal_turn / finish_goal_run 驱动；
完成 / 阻断 / 预算终态判定一律重读 goals.json（模型侧工具写回即生效），
不信模型回复文本自述。本模块只依赖 src.goals + dataclasses，不 import
Qt / agent（面板 seam 与调度器共用同一入口）。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from src import goals

MODE_RUN_FIRST = "run-first"
MODE_RUN_CONTINUE = "run-continue"
MODE_RUN_BUDGET = "run-budget-round"
MODE_SKIP_BLOCKED = "skip-blocked"
MODE_SKIP_PAUSED = "skip-paused"
MODE_SKIP_TERMINAL = "skip-terminal"
MODE_BUDGET_TRANSITION = "budget-transition"


def goal_thread_id(task_id: str) -> str:
    """定时任务目标记录 thread_id（= 调度线程 id，模型侧工具同址）。"""
    return f"sched-{task_id}"


def has_goal(task: dict) -> bool:
    """任务是否目标循环模式（goal 字段 strip 后非空）。"""
    return bool(str((task or {}).get("goal") or "").strip())


def goal_state(task_id: str, goals_path: Path | None = None) -> str | None:
    """面板 seam：目标状态字符串（查无记录 → None）；goals_path=None 走全局。"""
    g = goals.goal_status(goals_path, goal_thread_id(task_id))
    return g.status if g else None


def should_retain_thread(task_id: str, goals_path: Path | None = None) -> bool:
    """#168：kernel 本 tick 结束后是否保留 sched-{task_id} checkpoint 线程。

    无目标记录 → False（照旧清理）；非终态（active/paused/blocked）→ True
    （下 tick run-continue 依赖该会话，清理即失忆）；终态（complete /
    budget_limited）→ False；存储异常 → 保守 True。调用方须先算完
    finish_goal_run（RUN_BUDGET 副作用可把 goal 落 budget_limited 终态），
    判定再落在终态之上。
    """
    try:
        st = goal_state(task_id, goals_path)
    except Exception:  # 存储异常 → 保守保留（宁可留线程不失忆）
        return True
    if st is None:
        return False
    return st not in goals.TERMINAL_STATUSES


@dataclass(frozen=True)
class GoalPlan:
    """一个 cron tick 的目标回合计划（prepare_goal_turn 产物，kernel 唯一输入）。"""

    task_id: str
    mode: str
    goal: str
    prompt_suffix: str = ""
    goal_field: str = ""
    notify_detail: str = ""


@dataclass(frozen=True)
class GoalFinish:
    """tick 结束收口。suppress_ok=True = 该 tick 不算正常成功（blocked/预算终态），
    kernel 用 on_done(task, False, detail) 替代 ok 通知。"""

    field: str
    suppress_ok: bool
    detail: str = ""


def _discipline_suffix(goal_text: str, g: goals.Goal) -> str:
    """run-first tick 的 prompt 尾部纪律块（新建目标首跑，非 [目标续跑] 语义）。"""
    return (
        "【目标循环纪律】定时任务目标：" + goal_text + "\n"
        "1) 目标达成后必须调用 complete_goal 并附审计证据（命令输出/测试结果/文件变更清单），无证据不得标记完成；\n"
        "2) 确实无法推进时调用 update_goal 标 blocked 并写明原因（本 tick 结束后不再自动续跑；面板可一键续跑）；\n"
        "3) 回合预算 "
        + str(g.turns_used)
        + "/"
        + goals.goal_max_turns_label(g.max_turns)
        + "，将尽时系统自动进入收尾交接轮；\n"
        "4) 不得缩小目标或更改成功标准；以原始目标为完成判定。"
    )


def goal_field_text(g: goals.Goal | None, artifact_path: str = "") -> str:
    """目标记录 → runs.jsonl goal 字段单行文本（纯函数；None → ""）。

    形态：active N/M / paused N/M / complete N/M evidence=… [artifact=…] /
    blocked | reason=… / budget N/M。
    """
    if g is None:
        return ""
    nm = f"{g.turns_used}/{goals.goal_max_turns_label(g.max_turns)}"
    st = str(g.status)
    if st == goals.GOAL_COMPLETE:
        out = f"complete {nm}"
        ev = str(g.audit_evidence or "").strip()
        if ev:
            out += f" evidence={ev}"
        if artifact_path:
            out += f" artifact={artifact_path}"
        return out
    if st == goals.GOAL_BLOCKED:
        return f"blocked | reason={g.last_stop_reason or '未知'}"
    if st == goals.GOAL_BUDGET_LIMITED:
        return f"budget {nm}"
    if st == goals.GOAL_PAUSED:
        return f"paused {nm}"
    return f"{st} {nm}"


def prepare_goal_turn(task: dict, goals_path: Path | None = None) -> GoalPlan:
    """kernel 权威准备一个 tick 的目标回合（goals_path=None → 全局 goals.json）。"""
    tid = goal_thread_id(str(task.get("id") or ""))
    goal_text = str(task.get("goal") or "").strip()
    existing = goals.goal_status(goals_path, tid)
    if existing is None:
        g = goals.goal_set(goals_path, tid, objective=goal_text, max_turns=task.get("goal_max_turns"))
        g = goals.goal_note_turn(goals_path, tid)  # 首跑消费第 1 回合（turns_used 0→1）
        return GoalPlan(
            task_id=tid,
            mode=MODE_RUN_FIRST,
            goal=goal_text,
            prompt_suffix=_discipline_suffix(goal_text, g),
            goal_field=goal_field_text(g),
        )
    status = str(existing.status)
    if status == goals.GOAL_BLOCKED:
        return GoalPlan(task_id=tid, mode=MODE_SKIP_BLOCKED, goal=goal_text, goal_field=goal_field_text(existing))
    if status == goals.GOAL_PAUSED:
        return GoalPlan(task_id=tid, mode=MODE_SKIP_PAUSED, goal=goal_text, goal_field=goal_field_text(existing))
    if status in goals.TERMINAL_STATUSES:
        return GoalPlan(task_id=tid, mode=MODE_SKIP_TERMINAL, goal=goal_text, goal_field=goal_field_text(existing))
    # active：
    m = int(existing.max_turns)
    used = int(existing.turns_used)
    if m > 0 and used >= m:
        # 仅在预算收尾轮跑完后可达：落终态 + 通知，不跑 agent
        try:
            goals.goal_mark_budget_exhausted(goals_path, tid)
        except goals.GoalError:  # 并发已被标记终态时保持现状
            pass
        g = goals.goal_status(goals_path, tid)
        detail = (
            f"定时任务 {tid} 目标回合预算 {used}/{goals.goal_max_turns_label(m)} 已耗尽"
            "（budget_limited 终态），下个 cron tick 不再自动续跑；需清除目标记录后重建。"
        )
        return GoalPlan(
            task_id=tid,
            mode=MODE_BUDGET_TRANSITION,
            goal=goal_text,
            goal_field=goal_field_text(g),
            notify_detail=detail,
        )
    if m > 0 and used + 1 == m:
        g2 = goals.goal_note_turn(goals_path, tid)
        return GoalPlan(
            task_id=tid,
            mode=MODE_RUN_BUDGET,
            goal=goal_text,
            prompt_suffix=goals.budget_prompt(g2, g2.turns_used),
            goal_field=goal_field_text(g2),
        )
    g2 = goals.goal_note_turn(goals_path, tid)
    return GoalPlan(
        task_id=tid,
        mode=MODE_RUN_CONTINUE,
        goal=goal_text,
        prompt_suffix=goals.continuation_prompt(g2, g2.turns_used),
        goal_field=goal_field_text(g2),
    )


def finish_goal_run(
    task: dict,
    plan: GoalPlan | None,
    goals_path: Path | None = None,
    artifact_path: str = "",
) -> GoalFinish | None:
    """tick 结束（ok/pending/failed 各路径）收口：重读目标状态（kernel 权威）。plan=None → None。"""
    if plan is None:
        return None
    tid = plan.task_id
    g = goals.goal_status(goals_path, tid)
    if plan.mode == MODE_RUN_BUDGET and (g is None or g.status == goals.GOAL_ACTIVE):
        try:
            goals.goal_mark_budget_exhausted(goals_path, tid)
        except goals.GoalError:
            pass
        g = goals.goal_status(goals_path, tid)
    field = goal_field_text(g, artifact_path)
    if g is not None and g.status == goals.GOAL_BLOCKED:
        detail = (
            f"定时任务 {tid} 的目标被标记 blocked（原因：{g.last_stop_reason or '未知'}）；"
            "下个 cron tick 将不再自动续跑，面板可一键续跑。"
        )
        return GoalFinish(field, True, detail)
    if g is not None and g.status == goals.GOAL_BUDGET_LIMITED and plan.mode == MODE_RUN_BUDGET:
        detail = (
            f"定时任务 {tid} 目标回合预算 {g.turns_used}/{goals.goal_max_turns_label(g.max_turns)} 已耗尽"
            "（budget_limited 终态），收尾交接报告已写入；下个 cron tick 不再自动续跑。"
        )
        return GoalFinish(field, True, detail)
    return GoalFinish(field, False)


def resume_goal(task_id: str, goals_path: Path | None = None) -> str:
    """面板一键续跑 seam：blocked → active（goals.goal_resume，清断链痕）。返回 "" = 成功。"""
    tid = goal_thread_id(task_id)
    try:
        goals.goal_resume(goals_path, tid)
        return ""
    except goals.TerminalGoalError:
        st = goals.goal_status(goals_path, tid)
        status_cn = goals.GOAL_STATUS_CN.get(st.status, st.status) if st else "?"
        return f"定时任务 {tid} 目标已终态（{status_cn}）不可恢复，需清除目标记录后重建。"
    except goals.NoGoalError:
        return f"定时任务 {tid} 无目标记录，无法续跑（目标于首个 cron tick 自动创建）。"
    except goals.GoalError as exc:
        return f"续跑失败：{exc}"
