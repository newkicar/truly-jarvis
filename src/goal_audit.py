"""src/goal_audit.py — #402 完成审计独立化：verify 审计的 harness 侧派发与结论解析。

两段式 complete_goal（工具层 = src/goal_tools.py，存储层 = src/goals.py）：
第一段 ``goals.goal_request_audit`` 记证据 + 申请时间（goal 保持 active）→ 本模块
同步派发 verify 子代理按 objective 逐条核对（实际运行命令/读文件，不只看模型自述）
→ 第二段按结论分流：

- PASS / PASS+NOTES → ``goals.goal_complete``（证据与 verify 结论一并记录）；
- FAIL → goal 保持 active，原因与未达条目作为工具结果喂回主代理（续跑输入）；
- 异常 / 未给出规定格式结论 → ERROR（不自动放行、不自动判失败），
  用户可 ``/goal confirm`` 人工确认（人类 override，记录为「人工确认」）。

派发通道 = ``SubAgentHitlWrapper``（task 工具同款）：verify 的 execute 审批走主图
HITL 挂起/恢复（ledger 重放语义——恢复时工具层重入，子图从断点续跑恰好一次）。
审计专属子线程 id = ``{main_tid}:audit:{goal_id}:sub:verify``，与 task 工具的
``{main_tid}:sub:verify`` 隔离——完成审计与任务派发并发不串台账。

红线（issue #402「不要做」）：不改 verify 角色权限与结论格式（结论解析单源 =
workflow_agents.VERIFY_CONCLUSION_RE，#379 合并队列同款口径）；verify 不改代码
（其工具面/权限层双保险已架构强制，本模块不触碰）；审计不新增模型侧工具
（派发发生在 complete_goal 工具调用内部，模型不可见、不可绕过）。
"""
from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass
from typing import Any, Callable

from langchain_core.messages import HumanMessage

from src.usage import usage_delta_from_messages
from src.workflow_agents import VERIFY_CONCLUSION_RE

logger = logging.getLogger(__name__)

# 审计专用结论（verify 三选一 VERIFY_CONCLUSIONS 之外）：
# ERROR = 审计异常/超时/未按格式给结论——不自动放行不自动判失败，走 /goal confirm 人工确认；
# MANUAL = /goal confirm 人类 override（记录为人工确认）。
AUDIT_CONCLUSION_ERROR = "ERROR"
AUDIT_CONCLUSION_MANUAL = "人工确认"

# git 不可用时的占位 head SHA（7 位 hex，正则合法；审计 prompt 会向 verify 说明语义）。
_HEAD_SHA_FALLBACK = "0000000"

# 审计结论中视为「通过」的集合（PASS+NOTES 带残留问题说明，同样落 complete）。
AUDIT_PASS_CONCLUSIONS = ("PASS", "PASS+NOTES")


@dataclass(frozen=True)
class GoalAuditRequest:
    """第一段（goal_request_audit）构造出的审计请求——runner 的输入契约。"""

    thread_id: str
    goal_id: int
    objective: str
    audit_evidence: str
    requested_at: str


@dataclass(frozen=True)
class GoalAuditResult:
    """审计结论：conclusion ∈ VERIFY_CONCLUSIONS ∪ {ERROR}；details/raw = verify 报告原文。

    #405: usage_tokens = 本次审计的 verify 子代理 token 消耗（增量提取，异常回落 0）；
    调用方（goal_tools，持有 goals_path）负责记入目标 source="sub"——本模块不碰存储。
    """

    conclusion: str
    details: str = ""
    raw: str = ""
    usage_tokens: int = 0


def audit_thread_key(req: GoalAuditRequest) -> str:
    """审计专属子线程键（隔离 task 工具的 {tid}:sub:verify，并发不串台账）。"""
    return f"{req.thread_id}:audit:{req.goal_id}"


def current_head_sha(project_root: Any) -> str:
    """best-effort 读 head SHA（git rev-parse HEAD）；失败回落占位 0000000。"""
    try:
        out = subprocess.run(
            ["git", "-C", str(project_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        sha = (out.stdout or "").strip()
        return sha or _HEAD_SHA_FALLBACK
    except Exception:  # noqa: BLE001 — 审计 prompt best-effort，git 失败不阻断派发
        return _HEAD_SHA_FALLBACK


def build_audit_prompt(req: GoalAuditRequest, head_sha: str) -> str:
    """审计任务 prompt：objective 逐条拆解核对 + 证据实跑复现 + 结论绑定 head SHA。

    结论行格式与 #376 verify 规定一致（VERIFY_CONCLUSION_RE 可解析）；模板回显中的
    「PASS|PASS+NOTES|FAIL」带括号/竖线包裹，不会被正则误匹配（词后必须紧跟 @ sha）。
    """
    fallback_note = "（git 不可用，占位值——请以你实际读到的 head 为准）" if head_sha == _HEAD_SHA_FALLBACK else ""
    return (
        "【完成审计】你是 verify 审计员：主代理宣布 goal 完成，由你独立逐条核对。\n\n"
        f"## 目标 objective\n{req.objective}\n\n"
        "## 模型自报证据（必须实际复现，不只看自述）\n"
        f"{req.audit_evidence}\n\n"
        "## 审计要求\n"
        "1. 把 objective 拆解为可核查的条目，逐条核对：是否达成；\n"
        "2. 证据必须实际验证：真的运行命令/读文件/查产物来复现，不只看模型自述；\n"
        "3. 你是只读的：禁止修改任何代码或文件（既有架构约束）；\n"
        f"4. 当前 head SHA：{head_sha}{fallback_note}——结论必须绑定该 SHA。\n\n"
        "## 输出格式（必须，末行机器可解析）\n"
        "正文逐条说明核对过程与证据；FAIL 必须列出未达条目与原因（将喂回主代理续跑），"
        "PASS+NOTES 说明残留问题。\n"
        "回复最后一行必须是单行结论，三选一：\n"
        f"结论：<PASS|PASS+NOTES|FAIL> @ {head_sha}\n"
    )


def parse_audit_conclusion(text: str) -> tuple[str, str] | None:
    """报告文本 → 最新 verify 结论 (结论, sha)；无 → None。

    解析单源 = workflow_agents.VERIFY_CONCLUSION_RE（pr_status.find_verify_conclusion
    同款口径）；按出现顺序取最后一个匹配（新结论覆盖旧结论）。
    """
    found: tuple[str, str] | None = None
    for m in VERIFY_CONCLUSION_RE.finditer(text or ""):
        found = (m.group(1), m.group(2))
    return found


def final_message_text(messages: Any) -> str:
    """子代理返回消息 → 最后一条非空 AI 报告文本（str 与 content parts 列表两种 shape 兼容）。"""
    text = ""
    for msg in messages or []:
        if getattr(msg, "type", "") != "ai":
            continue
        content = getattr(msg, "content", "")
        if isinstance(content, str):
            chunk = content
        elif isinstance(content, list):
            chunk = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        else:
            chunk = str(content or "")
        if chunk.strip():
            text = chunk
    return text


def build_verify_audit_runner(
    get_wrapper: Callable[[], Any],
    project_root: Any,
) -> Callable[[GoalAuditRequest], GoalAuditResult]:
    """构造生产审计 runner：同步派发 verify 子代理并解析结论（goal_tools 注入）。

    - ``get_wrapper``：调用时读取已包装的 verify ``SubAgentHitlWrapper``——agent.py
      装配（wrap_subagents_with_hitl）完成后才挂入，runner 只在模型调用
      complete_goal 时触发（必在装配后）；缺失 → RuntimeError（工具层转 ERROR
      路径：不自动放行，/goal confirm 人工确认）。
    - 异常不在此捕获——goal_tools 统一 catch 转 ERROR（工具层不抛纪律）。
    - HITL：verify 的 execute 审批经 wrapper 走主图 interrupt 挂起/恢复；
      恢复重入时 ledger 命中 → 子图断点续跑（恰好一次，task 工具同款语义）。
    - #405: token 消耗增量提取（``usage_delta_from_messages``）→ ``usage_tokens``；
      已计位置按审计子线程键记在 runner 闭包（HITL 重入/同目标再审计不重复计账；
      子线程被清后历史缩短 → 位置归零重计）。fail-open：提取异常 → 0 + 日志。
    """
    _usage_seen: dict[str, int] = {}

    def _extract_usage(req: GoalAuditRequest, res: Any) -> int:
        try:
            tkey = audit_thread_key(req)
            msgs = (res or {}).get("messages") or []
            prev = _usage_seen.get(tkey, 0)
            if len(msgs) < prev:
                prev = 0  # 子线程已清（审计完成 cleanup / 新线程）——从头计
            _usage_seen[tkey] = len(msgs)
            return usage_delta_from_messages(msgs, after=prev)
        except Exception:  # noqa: BLE001 — 记账失败不阻断审计结论
            logger.warning("audit usage extraction failed", exc_info=True)
            return 0

    def runner(req: GoalAuditRequest) -> GoalAuditResult:
        wrapper = get_wrapper()
        if wrapper is None:
            raise RuntimeError("verify 审计链未装配（verify 子代理缺失）")
        prompt = build_audit_prompt(req, current_head_sha(project_root))
        res = wrapper.invoke(
            {"messages": [HumanMessage(content=prompt)]},
            {"configurable": {"thread_id": audit_thread_key(req)}},
        )
        usage_tokens = _extract_usage(req, res)
        raw = final_message_text((res or {}).get("messages"))
        parsed = parse_audit_conclusion(raw)
        if parsed is None:
            return GoalAuditResult(
                conclusion=AUDIT_CONCLUSION_ERROR,
                details="verify 未按结论格式给出结论（应为「结论：<PASS|PASS+NOTES|FAIL> @ <sha>」）",
                raw=raw,
                usage_tokens=usage_tokens,
            )
        conclusion, _sha = parsed
        return GoalAuditResult(
            conclusion=conclusion, details=raw, raw=raw, usage_tokens=usage_tokens
        )

    return runner


__all__ = [
    "AUDIT_CONCLUSION_ERROR",
    "AUDIT_CONCLUSION_MANUAL",
    "AUDIT_PASS_CONCLUSIONS",
    "GoalAuditRequest",
    "GoalAuditResult",
    "audit_thread_key",
    "build_audit_prompt",
    "build_verify_audit_runner",
    "current_head_sha",
    "final_message_text",
    "parse_audit_conclusion",
]