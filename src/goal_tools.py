"""src/goal_tools.py — 模型侧 goal 工具 ×5（create_goal / complete_goal / get_goal / update_goal / report_progress）。

对标 codex-rs goals 模型侧四工具面：模型可查询目标（get）、声明目标（create）、
附审计证据标记完成（complete）、被卡住时标记 blocked（update，#28；codex 的
update_goal 带 token_budget 参数，本实现去掉——token 记账走 #24 事件级汇总）。
pause/resume 是人类命令面（/goal），不给模型。#404 增 report_progress（进度汇报，
harness 无汇报索取时先汇报再继续；只写 progress 字段不碰状态机）。

注入契约（#goal 04）：
- 仅主代理：agent.py build_agent 启动时一次性注入（MCP 同款注入位）；
  researcher / knowledge_keeper / config_agents 自定义子代理 spec 均不含。
- thread_id 调用时经 current_turn_tid 读取（turn ContextVar 优先；#107 共享键写入封死后回落恒 ""，fail-safe）；
  permission_state 为 None 或缺 thread_id → 友好文本，不抛。
- 存储走 src.goals（goals.json，单进程）；异常族一律转为 str 文本返回（模型可见），
  不 raise（工具层边界）。

完成审计（#402，缺省开）：complete_goal 两段式——第一段 goal_request_audit 记
证据 + 申请时间（goal 保持 active）→ 第二段 harness 派 verify 子代理逐条核对
（src.goal_audit runner 注入）：PASS/PASS+NOTES → 落 complete（证据 + 结论一并
记录）；FAIL → 保持 active，未达条目作为工具结果喂回主代理续跑（不许绕过）；
异常 → 保持 active 指路 /goal confirm 人工确认。goals.complete_audit=false 恢复
旧行为（证据非空即 complete）。审计不新增模型侧工具、complete_goal 签名不变。
"""
from __future__ import annotations

import logging

from langchain_core.tools import tool

from src import goals

_logger = logging.getLogger(__name__)


def _goal_audit_lines(goal) -> list[str]:
    """#402: 完成审计查询尾行三条（证据 / 待审计提示 / 结论）；无则空列表。

    从 get_goal 抽出满足 C901 复杂度门禁（行为保持重构：输出行、顺序与条件逐字不变）。
    """
    lines: list[str] = []
    if goal.audit_evidence:
        lines.append("审计证据：" + goal.audit_evidence)
    # #402: 完成审计状态（待审计 / 最近结论）——模型可自查审计进度
    if goal.audit_requested_at and not goal.audit_conclusion and goal.status not in ("complete", "budget_limited"):
        lines.append("完成审计：待审计（complete 已申请，verify 逐条核对中）")
    if goal.audit_conclusion:
        lines.append("审计结论：" + goal.audit_conclusion)
    return lines


def build_goal_tools(  # noqa: C901
    permission_state: dict | None,
    goals_path=None,
    default_max_turns: int | None = None,
    audit_enabled: bool = True,
    audit_runner=None,
) -> list:
    """构造 5 个 goal 工具（闭包捕获 goals_path / default_max_turns / permission_state 引用）。

    - goals_path：显式存储路径（测试注入用）；None → goals.goals_path() 默认（~/.jarvis/goals.json）
    - default_max_turns：create_goal 未显式传 max_turns 时的预算（来自 Config.goals_max_turns）
    - permission_state：与 permissions/vault 共享的同一 state 引用；tid 经 current_turn_tid（ContextVar 优先，共享键 vestigial 回落）
    - audit_enabled / audit_runner（#402）：开启时 complete_goal 走两段式审计——
      audit_runner 由 harness 注入（src.goal_audit.build_verify_audit_runner，
      签名 (GoalAuditRequest) -> GoalAuditResult）；开启但未挂载 → fail-closed
      指路文案（不静默回落旧行为）。False = 旧行为（证据非空即 complete）。
    """

    def _thread_id() -> str:
        from src.permissions import current_turn_tid  # 惰性 import 防循环

        return current_turn_tid(permission_state or {})

    def _complete_legacy(tid: str, audit_evidence: str) -> str:
        """#402 开关关 = 旧行为：证据非空即 complete（唯一写路径 goal_complete）。"""
        try:
            goal = goals.goal_complete(
                path=goals_path,
                thread_id=tid,
                audit_evidence=audit_evidence,
            )
        except goals.GoalError as exc:
            return str(exc)
        return (
            "目标已标记完成（#" + str(goal.goal_id) + "）"
            + (" | completed_at=" + goal.completed_at if goal.completed_at else "")
            + " | 证据已记录"
        )

    def _audit_error_text(tid: str, goal_id: int, message: str) -> str:
        """ERROR 路径：结论落盘（best-effort）+ 指路文案（不自动放行、不自动判失败）。"""
        try:
            goals.goal_record_audit_result(
                path=goals_path,
                thread_id=tid,
                conclusion="ERROR",
                details=message,
            )
        except goals.GoalError:
            pass  # ERROR 留痕失败不改变指路文案（文案本身已是用户通知面）
        return (
            f"完成审计异常（目标保持 active #{goal_id}）：{message}\n"
            "不自动放行、不自动判失败——请告知用户此异常；"
            "用户可 /goal confirm 人工确认完成，\n"
            "或修复问题后以新证据重新调用 complete_goal 再审计"
        )

    def _note_audit_usage(tid: str, result) -> None:
        """#405: verify 审计 token 消耗记入本目标（source="sub" 构成桶）。

        fail-open：提取/记账失败仅日志吞没——审计结论分流与用户通知面不受记账影响
        （goal 非 active / 无记录等 GoalError、存储异常同口径，对齐 registry._finalize）。
        """
        try:
            delta = int(getattr(result, "usage_tokens", 0) or 0)
        except (TypeError, ValueError):
            return
        if delta <= 0:
            return
        try:
            goals.goal_note_tokens(path=goals_path, thread_id=tid, delta=delta, source="sub")
        except Exception:  # noqa: BLE001 — 记账失败不阻断审计结论（issue #405 红线）
            _logger.warning("#405 audit token accounting failed (tid=%s)", tid, exc_info=True)

    def _run_completion_audit(tid: str, goal, audit_evidence: str, runner) -> str:
        """第二段：派 verify 审计 → 按结论分流（PASS 落 complete / FAIL 喂回 / 其余 ERROR）。"""
        from src.goal_audit import (  # 惰性 import 防循环
            AUDIT_PASS_CONCLUSIONS,
            GoalAuditRequest,
        )

        req = GoalAuditRequest(
            thread_id=tid,
            goal_id=goal.goal_id,
            objective=goal.objective,
            audit_evidence=audit_evidence,
            requested_at=goal.audit_requested_at or "",
        )
        try:
            result = runner(req)
        except Exception as exc:  # noqa: BLE001 — 审计异常 = ERROR 路径（工具层不抛纪律）
            return _audit_error_text(tid, goal.goal_id, f"{type(exc).__name__}: {exc}")
        # #405: verify 审计 token 消耗记入本目标（先于结论分流——PASS/FAIL/ERROR 同记）
        _note_audit_usage(tid, result)
        conclusion = str(getattr(result, "conclusion", "") or "").strip().upper()
        details = str(getattr(result, "details", "") or "")
        if conclusion in AUDIT_PASS_CONCLUSIONS:
            try:
                done = goals.goal_complete(
                    path=goals_path,
                    thread_id=tid,
                    audit_evidence=audit_evidence,
                    audit_conclusion=conclusion,
                    audit_details=details,
                )
            except goals.GoalError as exc:
                return str(exc)
            text = (
                "目标已标记完成（#" + str(done.goal_id) + "）"
                + (" | completed_at=" + done.completed_at if done.completed_at else "")
                + " | 审计结论：" + conclusion + " | 证据已记录"
            )
            if details.strip():
                text += "\n审计报告：\n" + details.strip()
            return text
        if conclusion == "FAIL":
            try:
                goals.goal_record_audit_result(
                    path=goals_path,
                    thread_id=tid,
                    conclusion="FAIL",
                    details=details,
                )
            except goals.GoalError:
                pass  # 同上：留痕失败不阻断喂回（工具结果本身已是续跑输入）
            return (
                f"完成审计未通过（目标保持 active #{goal.goal_id}）：verify 判定目标未达成。\n"
                + (details.strip() or "（verify 未给出明细）")
                + "\n请按以上未达条目继续执行；完成后再以新证据调用 complete_goal（审计不可绕过）"
            )
        return _audit_error_text(
            tid,
            goal.goal_id,
            details.strip() or f"审计结果无法解析（conclusion={conclusion or '空'}）",
        )

    @tool
    def create_goal(objective: str, max_turns: int | None = None) -> str:
        """为本会话声明一个持久目标（自动续跑依据；一会话一个在途目标）。

        使用条件：
        - 已有在途目标（active/paused）时创建会失败——先 /goal pause 或 /goal clear（人类命令面）；
        - 终态目标（complete/budget_limited）须先 /goal clear 再重建；
        - 目标文本不能为空；预算缺省取 harness 默认（可显式传 max_turns 覆盖，钳 [0, 9999]；0=不限）。
        成功 → 返回目标 #id / 状态 / 回合预算；失败 → 返回失败原因文本（不抛）。
        """
        tid = _thread_id()
        if not tid:
            return "无法创建目标：当前会话缺少 thread_id（permission_state 未提供）"
        n = default_max_turns if max_turns is None else max_turns
        try:
            goal = goals.goal_set(
                path=goals_path,
                thread_id=tid,
                objective=objective,
                max_turns=n,
            )
        except goals.GoalError as exc:
            return str(exc)
        return (
            "目标已创建（#" + str(goal.goal_id) + "）：" + goal.objective
            + " | 状态：进行中 | 回合预算：" + str(goal.turns_used) + "/" + goals.goal_max_turns_label(goal.max_turns)
        )

    @tool
    def complete_goal(audit_evidence: str) -> str:
        """把本会话当前目标标记为完成（唯一 complete 写路径），必须附审计证据。

        使用条件：
        - audit_evidence 必填（strip 后非空）：命令输出 / 测试结果 / 文件变更清单；
          空证据会被拒绝（"complete 必须附审计证据"）；
        - 完成审计（缺省开）：申请后 harness 派 verify 子代理按 objective 逐条核对
          （实跑命令/读文件复现证据），PASS/PASS+NOTES 才落 complete；
          FAIL → 目标保持 active 并返回未达条目与原因（据此继续干，完成后
          以新证据再调用；审计不可绕过）；审计异常 → 保持 active，请告知用户，
          用户可 /goal confirm 人工确认；
        - 无目标 / 目标已终态 → 返回说明文本（不抛）；
        - 成功后目标翻 complete（终态），不再自动续跑。
        """
        tid = _thread_id()
        if not tid:
            return "无法标记完成：当前会话缺少 thread_id（permission_state 未提供）"
        if not audit_enabled:
            return _complete_legacy(tid, audit_evidence)
        # 第一段：申请落盘（证据空/无目标/终态守卫与旧行为同文案；幂等重放安全）
        try:
            requested = goals.goal_request_audit(
                path=goals_path,
                thread_id=tid,
                audit_evidence=audit_evidence,
            )
        except goals.GoalError as exc:
            return str(exc)
        if audit_runner is None:
            return (
                "无法标记完成：完成审计链未装配（verify 审计不可用），目标保持 active"
                "——请告知用户，可 /goal confirm 人工确认，或联系管理员检查装配"
            )
        return _run_completion_audit(tid, requested, audit_evidence, audit_runner)

    @tool
    def get_goal() -> str:
        """查询本会话持久目标（只读）：objective / 状态 / 已用与最大回合 / 剩余预算 / token 与时间预算。

        有子代理记账数据时附「token 构成：主代理 X + 子代理 Y」行（#405）。
        无目标 → 返回"本会话无目标"提示；不会创建或修改目标。
        """
        tid = _thread_id()
        if not tid:
            return "本会话无目标（当前会话缺少 thread_id，无法查询）"
        goal = goals.goal_status(goals_path, tid)
        if goal is None:
            return "本会话无目标（可用 create_goal 创建）"
        cn = goals.goal_budget_label(goal)
        lines = [
            "目标 #" + str(goal.goal_id) + "（" + goal.objective + "）",
            "状态：" + cn + "（" + goal.status + "）",
            "回合：" + str(goal.turns_used) + "/" + goals.goal_max_turns_label(goal.max_turns),
            "剩余预算：" + ("不限" if goal.max_turns == 0 else str(max(goal.max_turns - goal.turns_used, 0))),
        ]
        # #401: token / 时间预算与剩余（未设置的维度不显示；0=不限）
        if goal.token_budget is not None:
            if goal.token_budget == 0:
                lines.append("token 预算：不限（已用 " + str(goal.tokens_used) + "）")
            else:
                lines.append("token 预算：" + str(goal.tokens_used) + "/" + str(goal.token_budget))
                lines.append("token 剩余：" + str(max(goal.token_budget - goal.tokens_used, 0)))
        # #405: 主/子代理构成（有子代理记账数据才显示；纯主代理消耗零漂移）
        comp = goals.goal_tokens_composition(goal)
        if comp:
            lines.append("token 构成：" + comp)
        if goal.time_budget is not None:
            used_s = goals.goal_active_seconds(goal)
            if goal.time_budget == 0:
                lines.append("时间预算：不限（已用 " + goals.format_duration(used_s) + "）")
            else:
                lines.append("时间预算：" + goals.format_duration(used_s) + "/" + goals.format_duration(goal.time_budget))
                lines.append("时间剩余：" + goals.format_duration(max(goal.time_budget - used_s, 0)))
        lines.extend(_goal_audit_lines(goal))
        if goal.completed_at:
            lines.append("completed_at：" + goal.completed_at)
        return "\n".join(lines)

    @tool
    def update_goal(reason: str, status: str = "blocked") -> str:
        """把本会话当前目标标记为 blocked（模型侧状态写入，带原因；被卡住时自主使用）。

        使用条件：
        - reason 必填且 strip 后非空（如「执行层熔断：5 连 execute 失败」）；
        - status 白名单仅 "blocked"（缺省）：complete 必须走 complete_goal，pause/resume 是 /goal 人类命令面；
        - 无目标 / 目标终态或非 active → 返回指路文本（不抛）；
        - 成功 → 目标翻 blocked（非终态，goal_id +1），自动续跑链断开；/goal resume 可重启。
        """
        tid = _thread_id()
        if not tid:
            return "无法更新目标：当前会话缺少 thread_id（permission_state 未提供）"
        try:
            goal = goals.goal_update(
                path=goals_path,
                thread_id=tid,
                status=status,
                reason=reason,
            )
        except goals.GoalError as exc:
            return str(exc)
        return (
            "目标已标记 blocked（#" + str(goal.goal_id) + "）"
            + " | 原因：" + str(goal.last_stop_reason)
            + " | /goal resume 可重启（清触发计数）"
        )

    @tool
    def report_progress(done: str, doing: str, blocked: str = "") -> str:
        """汇报本会话当前目标的进度（#404；写入目标记录 progress 字段，/goal status 可看）。

        使用条件：
        - done / doing 必填（strip 后非空）：已完成什么 / 正在做什么；blocked 可选（当前卡点，空=无）；
        - 只追加进度字段（保留最新 + 上一份），**不改目标状态、不消耗额外回合**——与本回合工作同轮调用即可；
        - harness 连续多轮未收到汇报时，会在续跑输入里要求先汇报再继续（收到索取优先照做）；
        - 无目标 / 目标终态 → 返回说明文本（不抛）。
        """
        tid = _thread_id()
        if not tid:
            return "无法汇报进度：当前会话缺少 thread_id（permission_state 未提供）"
        try:
            goal = goals.goal_note_progress(
                path=goals_path,
                thread_id=tid,
                done=done,
                doing=doing,
                blocked=blocked,
            )
        except goals.NoGoalError:
            return "本会话无目标，无需汇报进度（目标由用户经 /goal 创建；有目标后本工具才写进度）"
        except goals.GoalError as exc:
            return str(exc)
        return (
            "进度已记录（#" + str(goal.goal_id) + "）：" + (goal.progress or "")
            + " | 不消耗额外回合，继续推进目标即可"
        )

    return [create_goal, complete_goal, get_goal, update_goal, report_progress]
