"""CLI/TUI 共用的 stream_events(v3) 消费与 HITL 决策组装。"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src import commands, resilience, usage

REJECT_MESSAGE = "用户拒绝了该操作，请更换方案或询问用户。不要重试相同调用。"

# #350 两阶段提交：resume 载荷内携带 always-approve 延迟持久化意图的内部键
# （非上线键——_prepare_stream_io 构建 Command(resume=...) 前剥掉；langchain
# HITL 中间件只读 "decisions" 键，额外键虽被容忍但不入 checkpoint 更干净）。
_ALWAYS_APPROVE_KEY = "always_approve_intents"

# #378 并发审批队列：per-interrupt 决策映射的内部键
# （{interrupt_id: {"decisions": [...]}}，非上线键）。≥2 个带 id 的 pending
# interrupt 时 langgraph 要求 resume 为 {interrupt_id: value} map 形状
# （langgraph 1.2.16 _loop.py 实证 + docs-langchain「Handling multiple
# interrupts」）；state.resume 保持平坦（_apply_deferred_approvals /
# _count_rejected_actions / scheduler / background_subagents 契约不变），
# _wire_resume 上线时转 map；单键或无键保持旧平坦形状（单代理路径不变，AC4）。
_QUEUE_KEY = "queue_resume_map"

# tui-ux10: Esc drain 看门狗轮询间隔（秒）——取消后立即请求 drain，不等 item 到达。
_DRAIN_WATCHDOG_INTERVAL_S = 0.05

StreamCallbacks = dict[str, Callable[..., None]]


@dataclass
class TurnOutcome:
    """#goal 01: 单轮对话的结构化返回。ok 等价旧 bool 语义；outcome ∈ complete|abandon|cancel|replay。
    tool_calls_count 覆盖本轮全部工具调用（顶层 + 子代理嵌套，经 on_tool_call 计数）；
    被用户拒绝的 HITL 工具调用同计入（未实际执行、无 on_tool_call 事件，经 _count_rejected_actions 补计）。
    #24 last_usage: {"delta_tokens": int, "llm_calls": int} event-level token summary (sum of per-call input - cached + output; sub-agent calls in the same stream count; cached = input_token_details.cached_tokens); None when the turn had no LLM call. __bool__ 返回 ok——丢弃返回值的旧调用点不变。"""

    ok: bool
    outcome: str
    tool_calls_count: int = 0
    last_usage: dict | None = None
    # #47: 轮终止源分流（goals.continuation_decision 按源路由）：
    # "step-cap"=单轮撞 execution.max_steps（GraphRecursionError → force_handoff → abandon）；
    # "interrupt-pending"=轮以悬挂 HITL 审批收尾且 handle_interrupts 返回 None（放弃本轮 → abandon）；
    # "user-cancel"=Esc 取消（is_cancelled / 循环退出 / GraphDrained）；None=complete/replay 或旧构造（鸭子类型轮）。
    termination_source: str | None = None

    def __bool__(self) -> bool:
        return self.ok


class AutoCompactFailedError(Exception):
    """#171 G3: 上下文超限触发自动压缩，但 compact 未写回（历史未改动）。

    携带 compact 返回文案（compact_result）与原始超限异常（original）；
    显示层 format_agent_error 据此报「历史未改动」+ 解决指引，不再误报「历史已自动压缩」。
    """

    def __init__(self, compact_result: str, original: BaseException | None = None) -> None:
        super().__init__(f"自动压缩失败：{compact_result}")
        self.compact_result = compact_result
        self.original = original


# #186: 供应商兼容的数字码文本兜底（词边界保护——4032/40021 等偶然数字不误发）
_CODE401 = re.compile(r"(?<!\d)401(?!\d)")
_CODE403 = re.compile(r"(?<!\d)403(?!\d)")
_CODE400 = re.compile(r"(?<!\d)400(?!\d)")
_AUTH_CLASS_MARKERS = ("Authentication", "Unauthorized", "PermissionDenied")


def _short_msg(exc: BaseException) -> str:
    """异常消息压成单行并截断（>400 字加省略号）。"""
    msg = str(exc).replace("\n", " ")
    if len(msg) > 400:
        msg = msg[:400] + "…"
    return msg


def _api_status_code(exc: BaseException) -> int | None:
    """#186: 结构化状态码（OpenAI 风格 .status_code / .response.status_code）；无则 None。"""
    for obj in (exc, getattr(exc, "response", None)):
        if obj is None:
            continue
        code = getattr(obj, "status_code", None)
        if isinstance(code, int) and 100 <= code < 600:
            return code
    return None


def _fallback_status_code(msg: str) -> int | None:
    """#186: 无结构化码时的供应商兼容文本兜底（词边界保护）。"""
    if _CODE401.search(msg) or _CODE403.search(msg):
        return 401
    if _CODE400.search(msg):
        return 400
    return None


def _is_decision_count_drift(msg: str) -> bool:
    """#350: 决策数与悬挂工具调用数不一致族（resume 重跑时 when 谓词漂移的
    langchain 校验 ValueError；#350 修复后正常路径不再产生，保留为兜底）。"""
    return "Number of human decisions" in msg or "hanging tool calls" in msg


def _is_approval_error(msg: str) -> bool:
    """#186: HITL 审批决策异常（langchain _process_decision 的 ValueError 族）。

    #350: 追加决策数/悬挂数不一致族（Number of human decisions / hanging tool calls）。
    """
    return (
        "Unexpected human decision" in msg
        or "is not allowed for tool" in msg
        or _is_decision_count_drift(msg)
    )


def _is_gateway_sanitized_family(msg: str) -> bool:
    """#186: 网关 400 清洗族（Expected-id / Unsupported-content-part /
    invalid-JSON 参数 / #252 missing tool_call_id：空或悬挂 tool_call_id 的
    400 触发面，before_model 可清洗，与同族共享自愈指引文案）。"""
    return ("Expected 'id' to be a string" in msg
            or "Unsupported content part" in msg
            or "must be valid JSON" in msg
            or "missing field tool_call_id" in msg)


def _is_context_overflow(msg: str) -> bool:
    """#186: 上下文超限（400 子类，模型侧硬上限）。"""
    return "maximum context length" in msg or "input_tokens" in msg


def _is_auth_failure(code: int | None, name: str) -> bool:
    """#186: 鉴权失败 = 结构化 401/403 或异常类名族（Authentication/Unauthorized/PermissionDenied）。"""
    if code in (401, 403):
        return True
    return any(m in name for m in _AUTH_CLASS_MARKERS)


def format_agent_error(exc: BaseException) -> str:
    """把 agent/API 异常转为 TUI/CLI 可读短句。

    #186: 异常类型 / 结构化状态码优先，文本匹配仅作供应商兼容兜底（词边界保护）；
    展示文案与「修复是否实际发生」解耦——未验证的修复不断言（不写「已压缩/已清洗」）。
    """
    if isinstance(exc, AutoCompactFailedError):
        guide = ""
        if "/delete-session" not in exc.compact_result:
            guide = (
                "\n解决指引：① 本会话历史过大——执行 /delete-session 开新会话；"
                "② 或调高 jarvis.json 的 context_limit 放宽 compact 预算后重试。"
            )
        return f"上下文超限且自动压缩失败（历史未改动）：{exc.compact_result}{guide}"
    name = type(exc).__name__
    msg = _short_msg(exc)
    if _is_decision_count_drift(msg):
        # #350: 决策数与悬挂工具调用数不一致（审批期间权限状态漂移）——不再裸吐 ValueError。
        return (
            "审批决策数与待审批的工具调用数不一致（审批期间权限状态发生变化，本轮已中止）。\n"
            "请重新执行审批；若反复出现：开新会话（/delete-session）后重试，"
            "或检查 jarvis.json 的 permissions 配置。"
        )
    if _is_approval_error(msg):
        return (
            "审批决策与工具配置不匹配（该决策类型未被当前工具允许，本轮已中止）。\n"
            "请重新执行审批；若反复出现，请检查 jarvis.json 的 permissions 配置。"
        )
    if _is_gateway_sanitized_family(msg):
        return (
            f"API 请求失败（历史含网关不接受的内容块，本轮已中止）：{msg}\n"
            "下一轮会自动重试并自愈（脏块随 before_model 清洗）；"
            "若反复出现：开新会话（Ctrl+N）或 /delete-session 清掉当前会话。"
        )
    if _is_context_overflow(msg):
        return (
            f"上下文超限：{msg}\n"
            "若开启 auto_compaction，下一轮会自动压缩；"
            "若反复出现：调低 auto_compaction 阈值，或开新会话（/delete-session）。"
        )
    code = _api_status_code(exc)
    if code is None:
        code = _fallback_status_code(msg)
    if _is_auth_failure(code, name):
        return f"鉴权失败：{msg}\n请检查 .env 的 API_KEY / BASE_URL。"
    if code == 400 or "BadRequest" in name:
        return (
            f"API 请求失败：{msg}\n"
            "常见原因：① opencode 端点偶发 400（可重试）；"
            "② 当前会话 checkpoint 已损坏（执行 /delete-session 或 python -m src.main -n --cli 开新会话）；"
            "③ .env 的 MODEL_ID 与套餐不一致。"
        )
    return f"{name}: {msg}"

_SUBAGENT_ACTIVE = frozenset({"started", "running", "start"})
_SUBAGENT_DONE = frozenset({"completed", "failed", "done", "error"})

def _extract_reasoning_projection(item: Any) -> str:
    """(1) item.reasoning 投影（langchain-core SyncTextProjection / .get() 全量文本）。

    未完成投影 str() 为 ""；repr 以 "<" 开头视为未特化并拒绝（保留旧语义）。
    """
    proj = getattr(item, "reasoning", None)
    if proj is None:
        return ""
    get = getattr(proj, "get", None)
    if callable(get):
        try:
            val = get()
        except Exception:
            val = None
        if isinstance(val, str) and val.strip():
            return val.strip()
    cand = str(proj).strip()
    if cand and not cand.startswith("<"):
        return cand
    return ""


def _join_reasoning_summary(summary) -> str:
    """(3) OpenAI reasoning summary（list of parts）拼接为换行文本。"""
    parts: list[str] = []
    for part in summary or []:
        if isinstance(part, dict):
            pt = part.get("text")
            if isinstance(pt, str) and pt.strip():
                parts.append(pt.strip())
        elif isinstance(part, str) and part.strip():
            parts.append(part.strip())
    return "\n".join(parts)


def _extract_reasoning_kwargs(item: Any) -> str:
    """(2)/(3) additional_kwargs 里的 reasoning_content / reasoning.summary。

    命中即返回（优先级高于投影）；全空返回 ""。
    """
    try:
        out = item.output
    except Exception:
        return ""
    kw = getattr(out, "additional_kwargs", None)
    if not isinstance(kw, dict):
        return ""
    rc = kw.get("reasoning_content")
    if isinstance(rc, str) and rc.strip():
        return rc.strip()
    reasoning = kw.get("reasoning")
    if not isinstance(reasoning, dict):
        return ""
    return _join_reasoning_summary(reasoning.get("summary"))


def extract_reasoning(item: Any) -> str:
    """Extract thinking (reasoning) content from a single message in stream_events (tui-ux19).

    Three sources (all getattr/try defensive, not crashing across langchain 1.3/1.4 versions):
      (1) item.reasoning - langchain-core ChatModelStream's SyncTextProjection
        (after finalization str()/.get() = full text; incomplete is ""; repr starting with "<" is treated as un-specialized and rejected);
      (2) item.output.additional_kwargs["reasoning_content"] - common field for OpenAI-compatible gateways;
      (3) item.output.additional_kwargs["reasoning"]["summary"] - OpenAI reasoning
        summary (list of parts, dict takes text, joined by newlines).
    If (2)/(3) hits, return immediately (higher priority than (1)); if all empty, return "".
    """
    kw_text = _extract_reasoning_kwargs(item)
    if kw_text:
        return kw_text
    return _extract_reasoning_projection(item)


def iter_text_deltas(chunks) -> list[str]:
    """从 stream_events message.text 提取字符串 delta，跳过 tool_call blocks。"""
    out: list[str] = []
    for chunk in chunks:
        if isinstance(chunk, str):
            if chunk:
                out.append(chunk)
        elif isinstance(chunk, dict):
            if chunk.get("type") == "text":
                text = chunk.get("text", "")
                if text:
                    out.append(str(text))
            continue
        elif isinstance(chunk, list):
            out.extend(iter_text_deltas(chunk))
    return out


def _tool_output(item) -> str | None:
    """从 stream tool_calls 项提取输出文本。"""
    if getattr(item, "error", None):
        err = item.error
        return str(getattr(err, "message", err) or err)
    out = getattr(item, "output", None)
    if out is not None:
        return str(out)
    deltas = getattr(item, "output_deltas", None)
    if deltas:
        return "".join(str(d) for d in deltas)
    return None


def _usage_delta(um: dict) -> int:
    """#24: per-LLM-call token delta = max(0, input - cached + output); non-numeric values fall back to 0 (cached from input_token_details.cached_tokens).

    #405: 公式迁至 src/usage.usage_delta（后台子代理/审计记账共用单一出处），本函数保留为委托。
    """
    return usage.usage_delta(um)


def decision_from_choice(
    choice: str,
    *,
    name: str,
    args: dict | None,
    permission_state: dict | None,
    edited: dict | None = None,
) -> dict | None:
    """把单次审批选择转成 resume decisions 条目；cancel/abandon 返回 None。"""
    if choice == "approve":
        return {"type": "approve"}
    if choice == "reject":
        return {"type": "reject", "message": REJECT_MESSAGE}
    if choice == "always_approve":
        if permission_state is not None:
            commands.always_approve(permission_state, name)
        return {"type": "approve"}
    if choice == "edit":
        return {
            "type": "edit",
            "edited_action": {"name": name, "args": edited or dict(args or {})},
        }
    return None


def interrupt_action_key(action: dict) -> str:
    """HITL action_requests 项的稳定键（用于 pending 去重 / replay 过滤）。"""
    name = action.get("name", "?")
    args = action.get("args") or {}
    explicit = action.get("id") or action.get("call_id")
    if explicit:
        return str(explicit)
    return f"{name}:{json.dumps(args, sort_keys=True, default=str)}"


def filter_pending_interrupts(interrupts, resolved_keys: set[str] | frozenset[str] | None):
    """去掉已 resolved 的 action_requests；若全无 pending 则返回空列表。"""
    if not interrupts:
        return []
    resolved = resolved_keys or frozenset()
    filtered = []
    for interrupt in interrupts:
        value = getattr(interrupt, "value", None) or {}
        pending = [
            action
            for action in value.get("action_requests", [])
            if interrupt_action_key(action) not in resolved
        ]
        if not pending:
            continue
        clone = type("I", (), {"value": {**value, "action_requests": pending}})()
        # #378: 保留 interrupt id（并发审批队列的 resume map 键；匿名重建
        # 对象默认丢 id → TUI 路径多中断时无法组 map）
        intr_id = getattr(interrupt, "id", None)
        if intr_id is not None:
            clone.id = intr_id
        filtered.append(clone)
    return filtered
def _fallback_thread_id(permission_state: dict | None) -> str:
    """#107 共享键 vestigial：显式 thread_id 缺失时回落（写入已封死，恒 "" = fail-safe 更严）。"""
    return str((permission_state or {}).get("thread_id") or "")


def _interrupt_value(interrupt) -> dict:
    """取中断 payload（无 value 键回落空 dict）。"""
    return getattr(interrupt, "value", None) or {}


def _safe_emit(kind: str, tool: str, thread_id: str) -> None:
    """ticket 07: best-effort approval ops event (never breaks approvals)."""
    try:
        from src.profiles.observability import ops_event

        ops_event(kind, tool=tool, thread_id=thread_id)
    except Exception:
        pass


def _abandon_reject(decisions: list[dict], inv, remaining: int, thread_id: str) -> None:
    """①c: 子代理中断的放弃/未知决策 = 拒绝语义——未弹卡的动作归一化为 reject（count-match），不留悬挂审批。"""
    for _ in range(remaining):
        _safe_emit("approval_rejected", inv.name, thread_id)
        decisions.append({"type": "reject", "message": "用户放弃本轮"})


def _hook_resolution(hook, inv, decisions: list[dict], thread_id: str) -> bool:
    """#107 前置 hook 裁决（allow/deny 一次定案、不弹卡）；命中返回 True（调用方 continue）。"""
    if hook is None:
        return False
    hook_decision, hook_msg = hook
    if hook_decision == "allow":
        _safe_emit("approval_requested", inv.name, thread_id)
        _safe_emit("approval_approved", inv.name, thread_id)
        decisions.append({"type": "approve"})
        return True
    _safe_emit("approval_requested", inv.name, thread_id)
    _safe_emit("approval_rejected", inv.name, thread_id)
    decisions.append({"type": "reject", "message": hook_msg or REJECT_MESSAGE})
    return True


def _apply_approve_override(inv, permission_state: dict, thread_id: str) -> None:
    """#21: one-time override counts the thread budget（plain approve 越过模型 deny；
    always-approve / edit 不计；#149 工单 02 地板放行 override_eligible 同记一次）。"""
    from src.proxy_reviewer import record_override, review_last_record

    rec = review_last_record(permission_state, inv.name, thread_id)
    if rec and (rec.get("outcome") == "deny" or rec.get("override_eligible")):
        record_override(permission_state, thread_id)


def _is_batch_eligible(inv) -> bool:
    """#378: 批量允许资格（委托 approval_queue 单一真源；故障 → False 逐卡）。"""
    from src.approval_queue import is_batch_eligible

    return is_batch_eligible(inv)


def _batch_approve_action(inv, permission_state, thread_id: str, decisions: list) -> None:
    """#378: 批量覆盖的免询问放行——决策形状与 plain approve 逐字一致。"""
    _safe_emit("approval_approved", inv.name, thread_id)
    decisions.append({"type": "approve"})
    if permission_state is not None:
        _apply_approve_override(inv, permission_state, thread_id)


def _handle_always_approve(
    inv,
    result: dict,
    permission_state: dict | None,
    on_always_approve,
    thread_id: str,
    decisions: list[dict],
    intents: list[dict] | None = None,
) -> None:
    """#350 两阶段提交（阶段一）：只登记持久化意图，不碰权限状态/不写 jarvis.json。

    旧实现在此立即 commands.always_approve（点击即改共享 state）→ langgraph resume
    重跑节点时 when 谓词读到新规则、被永久放行的调用退出中断集 → 决策数 ≠ 悬挂数
    ValueError（issue #350）。意图改由 _apply_deferred_approvals 在 resume 被成功
    消费后落盘；UI 点击时「已永久放行」提示（on_always_approve）保留即时。
    """
    if permission_state is not None:
        (intents if intents is not None else []).append(
            {
                "tool": inv.name,
                "args": inv.args,
                "prefix": result.get("prefix"),
                # #362: 用户确认的细粒度模式（无模式时 None，语义同旧版）
                "pattern": result.get("pattern"),
            }
        )
        if on_always_approve:
            on_always_approve(inv.name)
    _safe_emit("approval_approved", inv.name, thread_id)
    decisions.append({"type": "approve"})


def _dispatch_decision(
    result: dict,
    inv,
    remaining: int,
    *,
    permission_state: dict | None,
    on_always_approve,
    thread_id: str,
    decisions: list[dict],
    intents: list[dict] | None = None,
    batch: list[bool] | None = None,
) -> str:
    """分发单条 ask_action 结果 → append 决策；返回 "ok"/"break"/"abort"。

    #350: intents = always-approve 延迟持久化意图收集列表（None = 一次性列表，
    调用方不关心持久化；生产路径 collect_interrupt_decisions 恒传真实列表）。
    #378: batch = 批量允许标志槽（单元素 list 可变传递）；approve_batch 决策且
    当前卡 eligible 时置位 → 后续同类低风险卡免询问直接放行（见 _collect_one_action）。
    """
    decision = result.get("decision")
    if decision == "approve":
        _safe_emit("approval_approved", inv.name, thread_id)
        decisions.append({"type": "approve"})
        if permission_state is not None:
            _apply_approve_override(inv, permission_state, thread_id)
    elif decision == "approve_batch":
        # #378: 本批全部允许一次——当前卡放行；eligible 时置批量标志
        # （后续同类低风险卡跳过询问）。非 eligible 防御：按单次放行处理，
        # 不自动批他人（前端只在 eligible 卡显示批量按钮，此处双保险）。
        _safe_emit("approval_approved", inv.name, thread_id)
        decisions.append({"type": "approve"})
        if permission_state is not None:
            _apply_approve_override(inv, permission_state, thread_id)
        if batch is not None and _is_batch_eligible(inv):
            batch[0] = True
    elif decision == "reject":
        _safe_emit("approval_rejected", inv.name, thread_id)
        decisions.append({"type": "reject", "message": REJECT_MESSAGE})
    elif decision == "always_approve":
        _handle_always_approve(
            inv,
            result,
            permission_state,
            on_always_approve,
            thread_id,
            decisions,
            intents if intents is not None else [],
        )
    elif decision == "edit":
        edited = result.get("edited") or {}
        decisions.append(
            decision_from_choice(
                "edit", name=inv.name, args=inv.args, permission_state=None, edited=edited
            )
        )
    else:
        if inv.requester:
            # ①c: 子代理中断未知决策同样拒绝归一化（本动作未定案 + 剩余全部）
            _abandon_reject(decisions, inv, remaining, thread_id)
            return "break"
        return "abort"
    return "ok"


def _prepare_one_action(
    action,
    value: dict,
    *,
    permission_state: dict | None,
    thread_id: str,
    decisions: list[dict],
) -> tuple[bool, Any]:
    """弹卡前 hook 裁决（#107 allow/deny 一次定案、不弹卡）。

    返回 ``(resolved, inv)``：resolved=True = hook 已定案（决策已入列，调用方
    continue）；False = 需弹卡询问（inv 供后续 ask/finish 使用）。
    #364: 从 _collect_one_action 拆出（同步/异步变体共享，纯代码搬移零语义变化）。
    """
    from src.permission_hooks import resolve_permission_hook

    inv = commands.ToolInvocation.from_action(action, requester=value.get("requester"))
    if permission_state:
        hook = resolve_permission_hook(
            permission_state.get("hooks") or [],
            inv.name,
            inv.args or {},
            thread_id=thread_id,
            project_root=permission_state.get("project_root"),
        )
        if _hook_resolution(hook, inv, decisions, thread_id):
            return True, inv
    return False, inv


def _finish_one_action(
    result: dict | None,
    inv,
    n_remaining: int,
    *,
    permission_state: dict | None,
    on_always_approve,
    thread_id: str,
    decisions: list[dict],
    intents: list[dict] | None = None,
    batch: list[bool] | None = None,
) -> str:
    """拿到 ask 结果后的决策分发（同步/异步变体共享；返回 ok/break/abort）。

    #364: 从 _collect_one_action 拆出（纯代码搬移零语义变化）。
    """
    _safe_emit("approval_requested", inv.name, thread_id)
    if result is None:
        if inv.requester:
            # ①c: 子代理中断放弃 = 拒绝（同量归一化），不返回 None、不留悬挂审批
            _abandon_reject(decisions, inv, n_remaining, thread_id)
            return "break"
        return "abort"
    return _dispatch_decision(
        result,
        inv,
        n_remaining,
        permission_state=permission_state,
        on_always_approve=on_always_approve,
        thread_id=thread_id,
        decisions=decisions,
        intents=intents,
        batch=batch,
    )


def _collect_one_action(
    action,
    value: dict,
    idx: int,
    n_actions: int,
    *,
    ask_action,
    permission_state: dict | None,
    thread_id: str,
    on_always_approve,
    decisions: list[dict],
    intents: list[dict] | None = None,
    batch: list[bool] | None = None,
) -> str:
    """单条 action 的决策收集；返回 "ok"/"break"（子代理归一化后破内循环）/"abort"（主线放弃）。"""
    resolved, inv = _prepare_one_action(
        action,
        value,
        permission_state=permission_state,
        thread_id=thread_id,
        decisions=decisions,
    )
    if resolved:
        return "ok"
    if batch is not None and batch[0] and _is_batch_eligible(inv):
        # #378: 批量允许已置位 + 当前卡同类低风险（只读 execute）→ 免询问放行
        _batch_approve_action(inv, permission_state, thread_id, decisions)
        return "ok"
    result = ask_action(inv)
    return _finish_one_action(
        result,
        inv,
        n_actions - idx,
        permission_state=permission_state,
        on_always_approve=on_always_approve,
        thread_id=thread_id,
        decisions=decisions,
        intents=intents,
        batch=batch,
    )


async def _collect_one_action_async(
    action,
    value: dict,
    idx: int,
    n_actions: int,
    *,
    ask_action,
    permission_state: dict | None,
    thread_id: str,
    on_always_approve,
    decisions: list[dict],
    intents: list[dict] | None = None,
    batch: list[bool] | None = None,
) -> str:
    """#364: _collect_one_action 的异步变体（ask_action 为 coroutine 函数）。

    调用方已在 UI 事件循环内（Textual call_from_thread 分发 awaitable 回调），
    ask 需 await 模态框——同步版的阻塞语义不适用。决策语义逐字一致
    （共享 _prepare_one_action / _finish_one_action / _dispatch_decision）。
    """
    resolved, inv = _prepare_one_action(
        action,
        value,
        permission_state=permission_state,
        thread_id=thread_id,
        decisions=decisions,
    )
    if resolved:
        return "ok"
    if batch is not None and batch[0] and _is_batch_eligible(inv):
        # #378: 批量允许已置位 + 当前卡同类低风险（只读 execute）→ 免询问放行
        _batch_approve_action(inv, permission_state, thread_id, decisions)
        return "ok"
    result = await ask_action(inv)
    return _finish_one_action(
        result,
        inv,
        n_actions - idx,
        permission_state=permission_state,
        on_always_approve=on_always_approve,
        thread_id=thread_id,
        decisions=decisions,
        intents=intents,
        batch=batch,
    )


def _build_queue_slice(
    queue: dict, interrupt, start: int, decisions: list[dict]
) -> None:
    """#378: 记录单个 interrupt 的决策切片到队列映射（无 id 的中断跳过）。"""
    intr_id = getattr(interrupt, "id", None)
    if intr_id is None:
        return
    queue[str(intr_id)] = {"decisions": decisions[start:]}


def _attach_queue(payload: dict, queue: dict) -> dict:
    """#378: ≥2 个带 id 中断时附 _QUEUE_KEY（resume map 载荷）；否则原样返回。"""
    if len(queue) >= 2:
        payload[_QUEUE_KEY] = queue
    return payload


def collect_interrupt_decisions(
    interrupts,
    ask_action: Callable[[commands.ToolInvocation], dict | None],
    *,
    permission_state: dict | None = None,
    thread_id: str = "",
    on_always_approve: Callable[[str], None] | None = None,
) -> dict | None:
    """逐条中断收集决策，返回 {"decisions": [...]} 或 None（放弃本轮）。

    #107: 显式 thread_id 优先（turn 级唯一读源）；缺失回落共享键（写入已封死，
    回落恒 "" = fail-safe 更严）。

    #350 两阶段提交（阶段一）：always-approve 只登记意图到
    ``always_approve_intents`` 键（仅当存在意图时附加，无意图载荷形状逐字不变），
    收集期不修改 permission_state / 不写 jarvis.json——保证 resume 重跑时 when
    谓词稳定、中断集不缩水。意图由 _apply_deferred_approvals 在 resume 被成功
    消费后持久化（阶段二）。

    #378 并发审批队列：①按中断序逐卡呈现（排队），per-interrupt 决策切片存
    ``queue_resume_map`` 键（≥2 个带 id 中断时附加；_wire_resume 上线转
    langgraph resume map，单中断路径载荷形状逐字不变）；②approve_batch 决策
    置批量标志——后续同类低风险（只读 execute）卡免询问放行（AC2）。
    """
    decisions: list[dict] = []
    intents: list[dict] = []
    queue: dict = {}
    batch = [False]
    thread_id = thread_id or _fallback_thread_id(permission_state)

    for interrupt in interrupts:
        value = _interrupt_value(interrupt)
        start = len(decisions)
        # ①c: 子代理中断 payload 携带 requester（{subagent_name, task_desc}），主线无此键
        n_actions = len(value.get("action_requests", []))
        for idx, action in enumerate(value.get("action_requests", [])):
            outcome = _collect_one_action(
                action,
                value,
                idx,
                n_actions,
                ask_action=ask_action,
                permission_state=permission_state,
                thread_id=thread_id,
                on_always_approve=on_always_approve,
                decisions=decisions,
                intents=intents,
                batch=batch,
            )
            if outcome == "abort":
                return None
            if outcome == "break":
                break
        _build_queue_slice(queue, interrupt, start, decisions)
    payload: dict = {"decisions": decisions}
    if intents:
        payload[_ALWAYS_APPROVE_KEY] = intents
    return _attach_queue(payload, queue)


async def collect_interrupt_decisions_async(
    interrupts,
    ask_action: Callable[[commands.ToolInvocation], Any],
    *,
    permission_state: dict | None = None,
    thread_id: str = "",
    on_always_approve: Callable[[str], None] | None = None,
) -> dict | None:
    """#364: collect_interrupt_decisions 的异步变体——ask_action 为 coroutine 函数。

    供后台子代理审批面使用（TUI 后台任务 HITL）：调用方已在 UI 事件循环内，
    ask_action 需 await 模态框（同步版的阻塞 call_from_thread 语义不适用）。
    决策语义与载荷形状与同步版逐字一致（{"decisions": [...]} + 可选
    always_approve_intents 键；共享 _prepare/_finish/_dispatch 内核）。
    #378: 队列映射/批量允许语义同同步版（后台审批为单中断 SimpleNamespace
    无 id，queue 恒空 → 载荷形状不变）。
    """
    decisions: list[dict] = []
    intents: list[dict] = []
    queue: dict = {}
    batch = [False]
    thread_id = thread_id or _fallback_thread_id(permission_state)

    for interrupt in interrupts:
        value = _interrupt_value(interrupt)
        start = len(decisions)
        n_actions = len(value.get("action_requests", []))
        for idx, action in enumerate(value.get("action_requests", [])):
            outcome = await _collect_one_action_async(
                action,
                value,
                idx,
                n_actions,
                ask_action=ask_action,
                permission_state=permission_state,
                thread_id=thread_id,
                on_always_approve=on_always_approve,
                decisions=decisions,
                intents=intents,
                batch=batch,
            )
            if outcome == "abort":
                return None
            if outcome == "break":
                break
        _build_queue_slice(queue, interrupt, start, decisions)
    payload: dict = {"decisions": decisions}
    if intents:
        payload[_ALWAYS_APPROVE_KEY] = intents
    return _attach_queue(payload, queue)


def consume_stream_events(
    stream,
    callbacks: StreamCallbacks,
    *,
    is_cancelled: Callable[[], bool] = lambda: False,
    on_cancelled: Callable[[], None] | None = None,
    control: Any = None,
    usage_acc: dict | None = None,
    usage_recorder: Callable[[dict, str | None], None] | None = None,
) -> int:
    """消费 stream_events interleave 循环，返回 message delta 计数。

    tui-ux6 #03（ADR-0008）：取消命中时若 control 非 None，request_drain("user-cancel")
    请求图排空——正在执行的当前 superstep（含慢工具/命令）跑完后停止，后续步骤被跳过，
    流最终抛 GraphDrained 自然上抛；drain 期间抑制全部后续回调。control=None 保持旧
    语义：取消命中立即返回（图继续按自身节奏跑满）。

    #24 usage_acc: optional token-accumulation dict {"delta_tokens": 0, "llm_calls": 0}; None = zero behavior change.
    """
    state = _ConsumeState(
        callbacks=callbacks,
        is_cancelled=is_cancelled,
        control=control,
        on_cancelled=on_cancelled,
        usage_acc=usage_acc,
        usage_recorder=usage_recorder,
    )
    for kind, item in stream.interleave("messages", "tool_calls", "subagents"):
        if _consume_check_cancel_drain(state):
            return state.consumed
        if state.draining:
            continue
        if kind == "subagents":
            _consume_subagent_item(state, item)
        elif kind == "tool_calls":
            _consume_tool_call_item(state, item)
        else:
            stopped, segment = _consume_text_loops(state, item)
            if stopped:
                return state.consumed
            if state.draining:
                continue
            _consume_finish_message(state, item, segment)
    return state.consumed


@dataclass
class _ConsumeState:
    """consume_stream_events 的 interleave 循环状态袋（#182：事件消费与回合生命周期解耦）。"""

    callbacks: StreamCallbacks
    is_cancelled: Callable[[], bool]
    control: Any = None
    on_cancelled: Callable[[], None] | None = None
    usage_acc: dict | None = None
    usage_recorder: Callable[[dict, str | None], None] | None = None
    consumed: int = 0
    subagent_depth: int = 0
    draining: bool = False


def _consume_check_cancel_drain(state: _ConsumeState) -> bool:
    """取消检查 + drain 请求；返回 True = 立即停止消费循环（control=None 旧语义）。"""
    if not state.is_cancelled() or state.draining:
        return False
    if state.on_cancelled:
        state.on_cancelled()
    if state.control is None:
        return True
    state.control.request_drain("user-cancel")
    state.draining = True
    return False


def _consume_subagent_item(state: _ConsumeState, item: Any) -> None:
    status = str(getattr(item, "status", "") or "").lower()
    name = getattr(item, "name", "?")
    if status in _SUBAGENT_ACTIVE:
        state.subagent_depth += 1
    state.callbacks["on_subagent"](name, status, state.subagent_depth)
    if status in _SUBAGENT_DONE:
        state.subagent_depth = max(0, state.subagent_depth - 1)
    # 子代理项内嵌工具（fan-out 等场景）
    nested = getattr(item, "tool_calls", None) or []
    for tc in nested:
        tc_name = getattr(tc, "tool_name", None) or getattr(tc, "name", "?")
        tc_args = str(getattr(tc, "input", getattr(tc, "args", "")))
        tc_err = bool(getattr(tc, "error", None))
        tc_out = _tool_output(tc)
        state.callbacks["on_tool_call"](tc_name, tc_args, tc_err, tc_out, state.subagent_depth)


def _consume_tool_call_item(state: _ConsumeState, item: Any) -> None:
    state.callbacks["on_tool_call"](
        getattr(item, "tool_name", "?"),
        str(getattr(item, "input", "")),
        bool(getattr(item, "error", None)),
        _tool_output(item),
        state.subagent_depth,
    )


def _consume_text_loops(state: _ConsumeState, item: Any) -> tuple[bool, list[str]]:
    """thinking/text delta 循环；返回 (stopped, segment)，stopped=True 时消费循环立即停止。

    思考块（GUI 工单 06 共享 seam）：可选第 6 键 on_thinking——模型
    reasoning 增量（v3 messages 投影 .reasoning，与 .text 同接口）。
    CLI/TUI 不传 on_thinking = 零行为变化（TUI 已知问题①在 GUI 端补齐）。
    """
    thinking_cb = state.callbacks.get("on_thinking")
    if thinking_cb is not None:
        # #395: None 安全直迭代，**绝不**对投影做 bool 短路（旧写法 `... or ()`）。
        # SyncTextProjection.__bool__ = len(_deltas) > 0；流式消费时投影是惰性拉取态
        # （_deltas 尚空、_request_more 待触发），bool 为 False → `or ()` 短路成空元组
        # → 永不迭代、永不拉取 → on_thinking 零触发。与下方 text 行同款直迭代修复。
        reasoning_proj = getattr(item, "reasoning", None)
        for rdelta in iter_text_deltas(
            reasoning_proj if reasoning_proj is not None else ()
        ):
            if _consume_check_cancel_drain(state):
                return True, []
            if state.draining:
                break
            thinking_cb(rdelta)
    segment: list[str] = []
    for delta in iter_text_deltas(item.text):
        if _consume_check_cancel_drain(state):
            return True, []
        if state.draining:
            break
        state.consumed += 1
        segment.append(delta)
        state.callbacks["on_message_delta"](delta)
    return False, segment


def _resolve_usage_metadata(item: Any) -> dict | None:
    um = getattr(item, "usage_metadata", None)
    if not isinstance(um, dict):
        um = getattr(getattr(item, "output", None), "usage_metadata", None)
    if isinstance(um, dict):
        return um
    return None


def _consume_record_usage(state: _ConsumeState, item: Any, um: dict) -> None:
    if state.usage_acc is not None:
        delta = _usage_delta(um)
        if delta > 0:
            state.usage_acc["delta_tokens"] += delta
            state.usage_acc["llm_calls"] += 1
    if state.usage_recorder is not None:
        rm = getattr(item, "response_metadata", None)
        label = None
        if isinstance(rm, dict):
            label = rm.get("model_name") or rm.get("model")
            if not isinstance(label, str):
                label = None
        state.usage_recorder(um, label)


def _consume_finish_message(state: _ConsumeState, item: Any, segment: list[str]) -> None:
    # tui-ux19: thinking content goes to screen first (transcription order thinking -> reply), independent of whether the body segment is empty
    if state.callbacks.get("on_reasoning_end"):
        reasoning = extract_reasoning(item)
        if reasoning:
            state.callbacks["on_reasoning_end"](reasoning)
    if segment and state.callbacks.get("on_message_end"):
        state.callbacks["on_message_end"]("".join(segment))
    if state.usage_acc is not None or state.usage_recorder is not None:
        um = _resolve_usage_metadata(item)
        if um is not None:
            _consume_record_usage(state, item, um)


# #03: 图片拒绝判定（多模态 auto 回落的触发条件）。
# 端点 400/415/422 报错文本未必含 "image"/"vision"（如 OpenAI 兼容网关的
# 通用 Bad Request），关键词集放宽 + 状态码兜底；命中则纯文本重试一次。
_IMAGE_REJECT_KEYWORDS = (
    "image",
    "vision",
    "multimodal",
    "modality",
    "unsupported media",
    "unsupported content",
    "not supported",
    "not support",
    "cannot be processed",
    "bad request",
    "不支持",
    "无法处理",
    "图片",
    "图像",
)


def _looks_like_image_rejection(exc: BaseException) -> bool:
    """判断异常是否指向图片输入被拒（关键词或 4xx 状态码）。"""
    text = str(exc).lower()
    if any(k in text for k in _IMAGE_REJECT_KEYWORDS):
        return True
    return getattr(exc, "status_code", None) in (400, 415, 422)


def run_agent_turn(agent, thread_id: str, user_input=None, **kwargs):
    """#149 工单 06：薄封装——交互回合进/出标记 busy（供定时任务空闲门控）。

    定时任务 kernel 直调 agent.invoke 不走这里（定时回合互不阻塞）；
    这是交互回合的唯一入口，finally 保证异常后也清 busy。
    """
    from src import sched_idle

    sched_idle.begin_turn(thread_id)
    try:
        return _run_agent_turn_impl(agent, thread_id, user_input=user_input, **kwargs)
    finally:
        sched_idle.end_turn(thread_id)
@dataclass
class _TurnState:
    """#182: 单回合状态容器（回合生命周期与事件消费解耦）。

    原 _run_agent_turn_impl 的局部闭包变量提升到模块级 data 字段，
    供拆分出的纯函数/小组件（审批/收尾/取消/replay/自动压缩）传递；
    语义与原实现逐字一致，仅状态载体变化。
    """

    agent: Any
    thread_id: str
    handle_interrupts: Callable[[Any], dict | None]
    callbacks: StreamCallbacks
    user_input: str | list | None = None
    checkpoint_id: str | None = None
    is_cancelled: Callable[[], bool] = field(default_factory=lambda: False)
    on_fallback_message: Callable[[str], None] | None = None
    on_stream_start: Callable[[], None] | None = None
    on_cancelled: Callable[[], None] | None = None
    on_turn_incomplete: Callable[[], None] | None = None
    permission_state: dict | None = None
    project_root: Any = None
    max_steps: int = 200
    model_image_input: str = "auto"
    user_input_fallback: str | None = None
    auto_compact_on_overflow: bool = True
    auto_compact_max_attempts: int = 1
    usage_model_label: str | None = None
    # 可变态（循环内原地演进，更新点与原局部变量一致）：
    usage_acc: dict = field(default_factory=lambda: {"delta_tokens": 0, "llm_calls": 0})
    tool_call_count: dict = field(default_factory=lambda: {"n": 0})
    rejected_keys: set = field(default_factory=set)
    n_pending: dict = field(default_factory=dict)
    stream: Any = None
    consumed: bool = False
    resume: Any = None
    stream_input: Any = None
    stream_config: dict | None = None
    base_config: dict | None = None
    usage_recorder: Any = None
    counting_tool_call: Any = None
    attempt: int = 0
    outcome: str = "complete"
    image_fallback_done: bool = False
    auto_compact_used: int = 0
    replay_pending: bool = False

    def __post_init__(self) -> None:
        self.max_steps = max(10, int(self.max_steps))
        self.replay_pending = self.checkpoint_id is not None


def _bind_turn_context(state: _TurnState) -> None:
    """回合入口：权限上下文同步 + 插队队列 thread 上下文 + 代批查账计数（#55）。"""
    from src.permissions import sync_permission_context

    sync_permission_context(state.permission_state, project_root=state.project_root)

    # tui-ux14 #04 / #89: 绑定插队队列 + 门判定的 thread 上下文（ContextVar，
    # MessageQueueJumpInMiddleware before_model drain 时取用；Pregel pool 任务
    # 经 copy_context().run 继承；#107 起共享键写入封死，无 turn 上下文回落恒 ""
    # = fail-safe 更严）。
    from src.jump_in_queue import set_current_thread_id

    set_current_thread_id(state.thread_id)

    # #55 代批查账：回合入口无条件递增该线程代批回合计数（proxy 未开也递增，
    # 保持账本轮次标识单调；纯内存、不落 checkpoint）。
    if state.permission_state is not None:
        from src.permissions import proxy_next_turn

        proxy_next_turn(state.permission_state, state.thread_id)


def _make_usage_recorder(state: _TurnState) -> Callable[[Any, str | None], None]:
    """#goal 01: usage 记账闭包（按 thread 记，label 缺省回落 usage_model_label）。"""

    def _usage_record(um, label) -> None:
        usage.record(state.thread_id, label or state.usage_model_label, um)

    return _usage_record


def _make_counting_tool_call(state: _TurnState, outer) -> Callable[..., None]:
    """#goal 01: 包装 on_tool_call 计数（顶层 + 子代理嵌套全覆盖；
    外层回调缺省安全，不重复包装）。"""

    def _counting_tool_call(*_args, **_kwargs) -> None:
        state.tool_call_count["n"] += 1
        if outer is not None:
            outer(*_args, **_kwargs)

    return _counting_tool_call


def _aligned_action_decisions(interrupts, resume_payload):
    """#goal 05 / #55 守卫：resume 非 dict 或 decisions 与原始 action 数
    不对齐（TUI 的 filter_pending_interrupts replay 轮去掉已决 interrupt）
    → 位置不可信，返回 None（保守跳过计数/查账）。"""
    if not isinstance(resume_payload, dict):
        return None
    original_actions = [
        action
        for intr in interrupts or []
        for action in (getattr(intr, "value", None) or {}).get("action_requests", [])
    ]
    decisions = resume_payload.get("decisions") or []
    if len(original_actions) != len(decisions):
        return None
    return list(zip(original_actions, decisions))


def _count_rejected_actions(state: _TurnState, interrupts, resume_payload) -> None:
    """#goal 05: 被用户拒绝的 HITL 工具调用同计入 tool_calls_count（未实际执行、
    不发 on_tool_call 事件），让 continuation_decision 在全 reject 轮也能看见
    「该轮有工具调用」从而自动续跑目标。
    守卫：TUI 的 handle_interrupts 会先 filter_pending_interrupts（replay 轮
    去掉已决 interrupt），此时 decisions 数 < 原始 action 数、位置不对齐 →
    整体跳过计数（保守零误计）；approve/edit 实际执行会发 on_tool_call 事件，
    只数 reject，避免双计；_rejected_keys 去重防 doom-loop 跨 resume 轮重放。"""
    pairs = _aligned_action_decisions(interrupts, resume_payload)
    if pairs is None:
        return
    for action, decision in pairs:
        if not isinstance(decision, dict) or decision.get("type") != "reject":
            continue
        key = interrupt_action_key(action)
        if key not in state.rejected_keys:
            state.rejected_keys.add(key)
            state.tool_call_count["n"] += 1


def _proxy_is_active(state: _TurnState) -> bool:
    """#55 代批查账：该 thread 的 proxy 是否开启（纯内存、按 tid 分桶）。"""
    if state.permission_state is None:
        return False
    from src.permissions import proxy_active

    return proxy_active(state.permission_state, state.thread_id)


def _proxy_record_n(state: _TurnState, interrupts) -> None:
    """#55 代批查账：N 审批卡在 interrupt 尾记录「待审批」，用户裁决后原地改
    outcome（已批准/已拒绝/已放弃）；纯内存、按 tid 分桶线程隔离。"""
    if not _proxy_is_active(state):
        return
    from src.permissions import proxy_record_event
    from src.proxy_policy import TIER_N

    for intr in interrupts or []:
        for action in (getattr(intr, "value", None) or {}).get("action_requests", []):
            if not isinstance(action, dict) or action.get("name") != "execute":
                continue
            key = interrupt_action_key(action)
            if key in state.n_pending:
                continue
            cmd_text = str((action.get("args") or {}).get("command") or "")
            # #121 P2: record execution-trust tier evidence on the N card
            # (pure-stdlib classify, fail-closed to N; label omitted on N).
            from src.exec_tiers import classify_execution, tier_label

            evidence = None
            try:
                ctier, cev = classify_execution(
                    cmd_text, state.permission_state.get("project_root")
                )
                if ctier != TIER_N:
                    evidence = tier_label(ctier, cev)
            except Exception:
                evidence = None
            entry = proxy_record_event(
                state.permission_state,
                state.thread_id,
                TIER_N,
                cmd_text,
                None,
                "待审批",
                evidence=evidence,
            )
            if entry is not None:
                state.n_pending[key] = entry


def _proxy_apply_decisions(state: _TurnState, interrupts, resume_payload) -> None:
    if not _proxy_is_active(state) or not state.n_pending:
        return
    pairs = _aligned_action_decisions(interrupts, resume_payload)
    if pairs is None:
        return
    for action, decision in pairs:
        if not isinstance(action, dict) or not isinstance(decision, dict):
            continue
        entry = state.n_pending.get(interrupt_action_key(action))
        if entry is None:
            continue
        dtype = decision.get("type")
        if dtype in ("approve", "edit"):
            entry["outcome"] = "已批准"
        elif dtype == "reject":
            entry["outcome"] = "已拒绝"


def _proxy_mark_abandoned(state: _TurnState) -> None:
    if _proxy_is_active(state):
        for entry in state.n_pending.values():
            entry["outcome"] = "已放弃"


def _proxy_turn_summary(state: _TurnState) -> None:
    """#55 代批查账：回合收尾输出「/proxy 本轮」汇总行（只报非零段）。"""
    if not _proxy_is_active(state):
        return
    from src.permissions import proxy_current_turn, proxy_ledger_entries

    current = proxy_current_turn(state.permission_state, state.thread_id)
    counts = {"s": 0, "d": 0, "n": 0}
    for entry in proxy_ledger_entries(state.permission_state, state.thread_id):
        if entry.get("turn") != current:
            continue
        tier = str(entry.get("tier") or "").lower()
        if tier in counts:
            counts[tier] += 1
    segments = []
    if counts["s"]:
        segments.append(f"{counts['s']} 放行")
    if counts["d"]:
        segments.append(f"{counts['d']} 拦截")
    if counts["n"]:
        segments.append(f"{counts['n']} 审批")
    if not segments:
        return
    cb = state.callbacks.get("on_status")
    if cb:
        cb("/proxy 本轮：" + " · ".join(segments))


def _turn_outcome(
    state: _TurnState,
    ok: bool,
    why: str,
    termination_source: str | None = None,
) -> TurnOutcome:
    usage = dict(state.usage_acc) if state.usage_acc["llm_calls"] else None
    return TurnOutcome(ok, why, state.tool_call_count["n"], usage, termination_source)


def _turn_session_root(state: "_TurnState") -> Path | None:
    """#433: 当前回合会话绑定的项目根（None = 回合上下文无根）。

    取值链（纯回合上下文，不引入新的进程全局依赖、不写 set_runtime_project_root）：
    1. ``state.project_root``——run_agent_turn 显式入参（GUI=rt.config.project_root /
       TUI=app._workspace_root() / CLI=config.project_root，三前端均已传）；
    2. ``state.permission_state["project_root"]``——runtime 构造时
       build_permission_interrupts 写入、_bind_turn_context → sync_permission_context
       每轮同步（与 commands._state_root 同一判定源）。

    两者皆无 → None：调用方回落旧版无根裸读（进程全局根仅作回落、绝不回写；
    CLI/TUI 单项目与旧测试语义逐字节不变）。对标 codex thread cwd /
    opencode InstanceState context：项目根是会话绑定属性，不是进程可变全局。
    """
    if state.project_root is not None:
        return Path(state.project_root)
    root = (state.permission_state or {}).get("project_root")
    return Path(root) if root is not None else None


def _auto_snapshot_turn(state: _TurnState) -> None:
    """#361: 回合边界自动快照（fresh user turn 才拍；replay/HITL resume 轮不拍）。

    触发时机 = 图 invoke 之前：agent.get_state 返回**上一回合终态 head**，
    绑定该 checkpoint 的快照行 = 「上一回合结束状态」= /undo 的正确回退目标。
    - 脏树 → commit（消息带 jarvis-auto 标记）+ 行；
    - 干净树 → 只记边界行（commit=HEAD，不产生新提交——AC「下一轮无变更不新增 commit」）；
    - 非 git / 空仓库 → 静默跳过；
    - 配置关（snapshot.auto=false）/ 配置读取失败 → 跳过；
    - git 失败 → 仅 on_status 告警（复用 GitCommandError 诊断通道），不阻断回合。

    新回合开始同时作废该线程 undo/redo 栈（用户继续前进，/redo 语义失效）。
    失败只 warn 不抛：自动快照是增强层，任何异常不得吞掉用户回合。

    #433: snapshot.auto / git 目录 / checkpoint_keep 三者均取**回合会话绑定根**
    （_turn_session_root；GUI 多项目下不再读进程全局根——全局根可能是另一项目的根，
    导致读错配置 + commit 进错误 git 仓库）；无根回落旧版无根裸读，逐字节一致。
    """
    if state.user_input is None or state.checkpoint_id is not None:
        return  # 非交互回合（HITL resume 复用入口）或 replay 轮：不拍
    try:
        root = _turn_session_root(state)
        if not commands.snapshot_auto_enabled(root):
            return
        from src import time_travel

        git_root = root if root is not None else commands.project_root()
        head = state.agent.get_state(commands.thread_config(state.thread_id))
        head_cid = (
            (getattr(head, "config", None) or {}).get("configurable") or {}
        ).get("checkpoint_id")
        if not head_cid:
            return
        row = time_travel.auto_snapshot(
            git_root,
            state.thread_id,
            head_cid,
            marker=time_travel.MARKER_AUTO,
            keep=commands.checkpoint_keep(root),
        )
        commands.invalidate_undo_layer(state.thread_id)
        status_cb = state.callbacks.get("on_status")
        if row is not None and row.get("committed") and status_cb:
            status_cb(f"已自动快照回合边界（commit {row['commit_hash'][:10]}）")
    except Exception:  # noqa: BLE001 — 增强层异常绝不阻断用户回合（含配置/git/agent 探测失败）
        logging.getLogger(__name__).warning("auto snapshot failed", exc_info=True)


def _replay_fast_path(state: _TurnState) -> TurnOutcome | None:
    """replay 快路径：checkpoint 终态直接回放，不跑图；位于主 try 之前
    （与原实现一致：早退路径不触发 on_turn_incomplete / finalize）。"""
    if not state.replay_pending:
        return None
    saved = commands.completed_turn_checkpoint(
        state.agent, state.thread_id, state.checkpoint_id
    )
    if saved is None:
        return None
    if state.on_stream_start:
        state.on_stream_start()
    text = commands.render((saved.values or {}).get("messages") or [])
    if text:
        if state.callbacks.get("on_message_end"):
            state.callbacks["on_message_delta"](text)
            state.callbacks["on_message_end"](text)
        elif state.on_fallback_message:
            state.on_fallback_message(text)
        else:
            state.callbacks["on_message_delta"](text)
    return _turn_outcome(state, True, "replay")


def _finalize_with_watch(state: _TurnState) -> None:
    """#144 模块 D：checkpoint 库高水位监控挂在每次 finalize（stat-only、只报警不 GC）。"""
    commands.finalize_turn(
        state.agent,
        state.thread_id,
        status_cb=state.callbacks.get("on_status"),
        warn_gb=int(getattr(state.agent, "_jarvis_checkpoint_warn_gb", 1) or 1),
    )


def _finalize_if_needed(state: _TurnState) -> None:
    _finalize_with_watch(state)
    if state.on_turn_incomplete:
        state.on_turn_incomplete()


def _finalize_finish(state: _TurnState) -> None:
    """#182 finally 收尾：非 complete 才走 finalize + on_turn_incomplete（与原 finally 语义一致）。"""
    if state.outcome != "complete":
        _finalize_if_needed(state)


def _cancellable_sleep(state: _TurnState, seconds: float) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if state.is_cancelled():
            return False
        time.sleep(min(0.2, max(0.0, end - time.monotonic())))
    return True


def _run_stream(state: _TurnState):
    # tui-ux6 #03: 每个 stream 尝试（含 HITL resume 每轮）独立 RunControl——
    # 本 attempt 的 Esc drain 不泄漏到下一次 stream。
    from langgraph.runtime import RunControl

    control = RunControl()
    stream = state.agent.stream_events(
        state.stream_input, version="v3", config=state.stream_config, control=control
    )
    # tui-ux10: CI langgraph 1.2.16 事件发射时序回归防御——慢工具运行期间
    # 无 item 到达，item 边界 drain 请求可能晚于 tick 检查点；看门狗以 50ms
    # 轮询 is_cancelled，命中即 request_drain（request_drain 线程安全；item
    # 边界 drain 保留作双保险）。daemon 线程 + finally stop/join，无泄漏。
    stop = threading.Event()

    def _drain_watchdog() -> None:
        while not stop.is_set():
            stop.wait(_DRAIN_WATCHDOG_INTERVAL_S)
            if not stop.is_set() and state.is_cancelled():
                control.request_drain("user-cancel")
                stop.set()
                return

    wd = threading.Thread(
        target=_drain_watchdog, name="jarvis-drain-watchdog", daemon=True
    )
    wd.start()
    try:
        consumed = consume_stream_events(
            stream,
            state.callbacks,
            is_cancelled=state.is_cancelled,
            on_cancelled=state.on_cancelled,
            control=control,
            usage_acc=state.usage_acc,
            usage_recorder=state.usage_recorder,
        )
    finally:
        stop.set()
        wd.join(timeout=0.2)
    return consumed, stream


def _should_retry(state: _TurnState, exc: Exception) -> bool:
    """#resilience: 重试仅针对全新用户轮次与 checkpoint 重放（resume 语义
    不可安全重放）。"""
    return (
        not state.is_cancelled()
        and not state.resume
        and resilience.classify_error(exc) == "retryable"
        and state.attempt < resilience.RETRY_MAX_ATTEMPTS - 1
    )


def _stream_with_resilience(state: _TurnState):
    from langgraph.errors import GraphDrained

    while True:
        try:
            return _run_stream(state)
        except GraphDrained:
            # tui-ux6 #03: Esc drain 取消不是 API 错误——不进重试/退避路径，
            # checkpoint 清理由 run_agent_turn 外层 finally 统一处理。
            raise
        except Exception as exc:
            if not _should_retry(state, exc):
                # 不重试的异常（fatal/auth/取消/resume）：先清理 checkpoint 再上抛，
                # 避免脏状态污染下一轮（恢复原 400-repair 时代的行为）。
                _finalize_with_watch(state)
                raise
            _finalize_with_watch(state)
            wait = resilience.backoff_delay(
                state.attempt, retry_after=resilience.extract_retry_after(exc)
            )
            status_cb = state.callbacks.get("on_status")
            if status_cb:
                status_cb(
                    f"API 中断（{type(exc).__name__}），{wait:.0f}s 后重试"
                    f"（{state.attempt + 1}/{resilience.RETRY_MAX_ATTEMPTS}）"
                )
            if not _cancellable_sleep(state, wait):
                raise
            state.attempt += 1


def _wire_resume(payload: Any) -> Any:
    """#350: resume 上线前剥掉内部延迟持久化意图键（langchain HITL 只读
    "decisions" 键；意图留在内存 state.resume，由 _apply_deferred_approvals
    在 resume 被成功消费后使用，不入 checkpoint）。非 dict / 无意图键原样返回。

    #378 并发审批队列：载荷携带 ``queue_resume_map`` 且 ≥2 键时转 langgraph
    的 {interrupt_id: value} resume map 形状（每中断各收各的决策；多 pending
    interrupt flat resume 会 RuntimeError——langgraph 1.2.16 实证）。意图键
    剥离行为逐字不变（#350 契约）；单键/无键 queue 保持旧平坦形状（单代理
    路径逐字节不变，AC4）。state.resume 本体始终平坦，此转换只发生上线瞬间。
    """
    if not isinstance(payload, dict):
        return payload
    queue = payload.get(_QUEUE_KEY)
    if isinstance(queue, dict) and len(queue) >= 2:
        return dict(queue)
    if _ALWAYS_APPROVE_KEY in payload or _QUEUE_KEY in payload:
        return {
            k: v
            for k, v in payload.items()
            if k != _ALWAYS_APPROVE_KEY and k != _QUEUE_KEY
        }
    return payload


def _apply_deferred_approvals(state: _TurnState) -> None:
    """#350 两阶段提交（阶段二）：resume 已被 langchain 成功消费，落盘延迟的
    always-approve 意图（state 升格 + jarvis.json 写回，走真实 commands.always_approve）。

    仅在流正常返回的路径调用（_run_agent_turn_impl 主循环）；任何异常路径不调用
    = fail-safe：规则不持久化，用户下轮重新审批。落盘后从 state.resume 清掉意图键
    （幂等：重复调用不重复写）。单次持久化失败不炸回合（此时工具已执行、resume 已
    消费）：经 on_status 提示后放弃剩余意图。
    """
    payload = state.resume
    if not isinstance(payload, dict):
        return
    intents = payload.pop(_ALWAYS_APPROVE_KEY, None)
    if not intents or state.permission_state is None:
        return
    try:
        for intent in intents:
            commands.always_approve(
                state.permission_state,
                intent["tool"],
                args=intent.get("args"),
                prefix=intent.get("prefix"),
                pattern=intent.get("pattern"),
            )
    except Exception as exc:
        cb = state.callbacks.get("on_status")
        if cb:
            cb(
                f"永久放行规则持久化失败（{type(exc).__name__}），"
                "本次未写入 jarvis.json；下轮同操作仍需审批。"
            )


def _prepare_stream_io(state: _TurnState) -> None:
    """每轮 stream 输入三分支：HITL resume / checkpoint 重放 / 全新轮次
    （新轮次分支先 finalize 上一轮，原语义保留）。"""
    if state.on_stream_start:
        state.on_stream_start()
    if state.resume:
        from langgraph.types import Command

        state.stream_input = Command(resume=_wire_resume(state.resume))
        state.stream_config = state.base_config
    elif state.replay_pending:
        state.stream_input = None
        state.stream_config = {
            **commands.thread_config(state.thread_id, state.checkpoint_id),
            "recursion_limit": state.max_steps,
        }
        state.replay_pending = False
    else:
        _finalize_with_watch(state)
        state.stream_input = {"messages": [{"role": "user", "content": state.user_input}]}
        state.stream_config = state.base_config


def _try_image_fallback(state: _TurnState, exc: Exception) -> bool:
    """#03: 多模态能力门 auto 回落——模型拒绝图片时改发「路径引用」纯文本
    重试一次；命中则更新 state 并返回 True。"""
    if (
        not state.image_fallback_done
        and isinstance(state.user_input, list)
        and state.model_image_input == "auto"
        and state.user_input_fallback is not None
        and _looks_like_image_rejection(exc)
    ):
        state.image_fallback_done = True
        state.user_input = state.user_input_fallback
        status_cb = state.callbacks.get("on_status")
        if status_cb:
            status_cb("模型端点拒绝图片输入，已改为路径引用自动重试")
        return True
    return False


def _auto_compact_applies(state: _TurnState, exc: Exception) -> bool:
    """#32 护栏：context_overflow + 有用户输入 + 预算未耗尽才自动 /compact。"""
    return (
        resilience.classify_error(exc) == "context_overflow"
        and state.user_input is not None
        and state.auto_compact_on_overflow
        and state.auto_compact_used < state.auto_compact_max_attempts
    )


def _overflow_budget_exhausted(state: _TurnState, exc: Exception) -> bool:
    return (
        resilience.classify_error(exc) == "context_overflow"
        and state.user_input is not None
        and state.auto_compact_on_overflow
        and state.auto_compact_max_attempts > 0
    )


def _handle_stream_exception(state: _TurnState, exc: Exception) -> None:
    """异常分派：图片回落 → 自动压缩 → 预算耗尽文案；否则原样上抛
    （内部 _stream_with_resilience 上抛前已 finalize，这里不重复清理）。"""
    if _try_image_fallback(state, exc):
        return
    if _auto_compact_applies(state, exc):
        # #433: permission_state 透传 _compact_token_budget（会话绑定读 context_limit，
        # GUI 多项目不裸读进程全局配置；None = 旧无根路径逐字节不变）。
        compact_result = commands.compact(
            state.agent, state.thread_id, permission_state=state.permission_state
        )
        state.auto_compact_used += 1
        if compact_result.startswith("已压缩上下文"):
            status_cb = state.callbacks.get("on_status") or state.on_fallback_message
            if status_cb:
                status_cb("上下文超限，已自动压缩，任务继续")
            state.resume = None  # 悬挂已作废，改重放用户输入
            return
        if state.callbacks.get("on_status"):
            state.callbacks["on_status"](compact_result)
        elif state.on_fallback_message:
            state.on_fallback_message(compact_result)
        # #171 G3: compact 未写回（历史未改动）——带标记异常终止回合；
        # 显示层报「历史未改动」+ 解决指引，不再误报「历史已自动压缩」。
        raise AutoCompactFailedError(compact_result, original=exc) from exc
    elif _overflow_budget_exhausted(state, exc):
        _msg = (
            "上下文超限：自动压缩后仍超限（单条消息可能本身过大）。"
            "开新会话或减少输入体积；/compact 亦可手动重试。"
        )
        if state.callbacks.get("on_status"):
            state.callbacks["on_status"](_msg)
        elif state.on_fallback_message:
            state.on_fallback_message(_msg)
    # 内部 _stream_with_resilience 上抛前已 finalize，这里不重复清理。
    raise exc


def _handle_recursion(state: _TurnState) -> TurnOutcome:
    """步数超限：force_handoff 结构化交接（不写历史）；交接失败回落强制收尾文案。"""
    _finalize_with_watch(state)
    # 到顶不许摆烂（对标 opencode）：强制一次结构化交接（不写历史）。
    handoff = commands.force_handoff(state.agent, state.thread_id, state.max_steps)
    if handoff:
        if state.on_fallback_message:
            state.on_fallback_message(handoff)
        else:
            print(handoff)
        if state.callbacks.get("on_status"):
            state.callbacks["on_status"](
                f"任务步数超过上限 {state.max_steps}，已生成交接摘要。"
                "如需继续，调高 javis.json 的 execution.max_steps 或开新会话。"
            )
    else:
        msg = (
            f"任务步数超过上限 {state.max_steps}，已强制收尾。"
            "可 /history 查看进度；如需更长执行，调高 javis.json 的 execution.max_steps。"
        )
        if state.callbacks.get("on_status"):
            state.callbacks["on_status"](msg)
        elif state.on_fallback_message:
            state.on_fallback_message(msg)
    state.outcome = "abandon"
    return _turn_outcome(state, False, "abandon", "step-cap")


def _cancelled_outcome(state: _TurnState) -> TurnOutcome:
    state.outcome = "cancel"
    return _turn_outcome(state, False, "cancel", "user-cancel")


def _render_unconsumed_fallback(state: _TurnState) -> None:
    if not state.consumed and state.on_fallback_message:
        final_state = state.stream.output
        final_text = commands.render(final_state["messages"]) if final_state else ""
        if final_text:
            state.on_fallback_message(final_text)


def _process_turn_interrupts(state: _TurnState) -> TurnOutcome | None:
    """中断分派：无中断 → complete（+proxy 汇总）；resume=None → abandon；
    否则计数 reject + proxy 应用裁决，返回 None 继续循环。"""
    if not getattr(state.stream, "interrupted", False) or not getattr(
        state.stream, "interrupts", None
    ):
        _proxy_turn_summary(state)
        return _turn_outcome(state, True, "complete")
    _proxy_record_n(state, state.stream.interrupts)  # 用户裁决前落「待审批」，并发 /proxy-log 可观测
    state.resume = state.handle_interrupts(state.stream.interrupts)
    if state.resume is None:
        state.outcome = "abandon"

        _proxy_mark_abandoned(state)
        _proxy_turn_summary(state)
        return _turn_outcome(state, False, "abandon", "interrupt-pending")
    _count_rejected_actions(state, state.stream.interrupts, state.resume)
    _proxy_apply_decisions(state, state.stream.interrupts, state.resume)
    return None


def _run_agent_turn_impl(
    agent,
    thread_id: str,
    user_input: str | list | None = None,
    *,
    checkpoint_id: str | None = None,
    handle_interrupts: Callable[[Any], dict | None],
    callbacks: StreamCallbacks,
    is_cancelled: Callable[[], bool] = lambda: False,
    on_fallback_message: Callable[[str], None] | None = None,
    on_stream_start: Callable[[], None] | None = None,
    on_cancelled: Callable[[], None] | None = None,
    on_turn_incomplete: Callable[[], None] | None = None,
    permission_state: dict | None = None,
    project_root=None,
    max_steps: int = 200,
    model_image_input: str = "auto",
    user_input_fallback: str | None = None,
    # #32: 上下文超限反应层——捕获 context_overflow 自动 /compact 并重放用户输入
    auto_compact_on_overflow: bool = True,
    auto_compact_max_attempts: int = 1,
    usage_model_label: str | None = None,
) -> TurnOutcome:
    """跑一轮对话或 checkpoint 重跑（含 HITL resume 循环）。返回 TurnOutcome（ok=True 正常结束，False=放弃/取消）。

    韧性：retryable API 错误按决策表退避重试（状态经 callbacks["on_status"] 可见），
    步数超限软着陆收尾而非裸异常。
    """
    from langgraph.errors import GraphDrained, GraphRecursionError

    state = _TurnState(
        agent=agent,
        thread_id=thread_id,
        user_input=user_input,
        checkpoint_id=checkpoint_id,
        handle_interrupts=handle_interrupts,
        callbacks=callbacks,
        is_cancelled=is_cancelled,
        on_fallback_message=on_fallback_message,
        on_stream_start=on_stream_start,
        on_cancelled=on_cancelled,
        on_turn_incomplete=on_turn_incomplete,
        permission_state=permission_state,
        project_root=project_root,
        max_steps=max_steps,
        model_image_input=model_image_input,
        user_input_fallback=user_input_fallback,
        auto_compact_on_overflow=auto_compact_on_overflow,
        auto_compact_max_attempts=auto_compact_max_attempts,
        usage_model_label=usage_model_label,
    )
    _bind_turn_context(state)
    state.base_config = {
        **commands.thread_config(state.thread_id),
        "recursion_limit": state.max_steps,
    }
    # #361: 回合边界自动快照——图 invoke 前绑定「上一回合终态 head」为 /undo 回退目标
    _auto_snapshot_turn(state)
    state.usage_recorder = _make_usage_recorder(state)

    # #goal 01: 拷贝 callbacks 并包装 on_tool_call 计数（顶层 + 子代理嵌套全覆盖；
    # 不改调用方传入的 dict；外层回调缺省安全）。
    state.callbacks = dict(state.callbacks)
    state.callbacks["on_tool_call"] = _make_counting_tool_call(
        state, state.callbacks.get("on_tool_call")
    )

    # replay 快路径：位于主 try 之前（早退路径不触发 on_turn_incomplete/finalize）。
    replay = _replay_fast_path(state)
    if replay is not None:
        return replay

    try:
        while not state.is_cancelled():
            was_resume = bool(state.resume)
            _prepare_stream_io(state)
            try:
                state.consumed, state.stream = _stream_with_resilience(state)
            except GraphRecursionError:
                return _handle_recursion(state)
            except Exception as exc:
                _handle_stream_exception(state, exc)
                continue
            if state.is_cancelled():
                return _cancelled_outcome(state)
            if was_resume:
                # #350 阶段二：携带 resume 的流已被成功消费 → 落盘延迟的
                # always-approve 意图（state 升格 + jarvis.json 写回）。
                # 异常/取消/递归路径不落（fail-safe：下轮重新审批）。
                _apply_deferred_approvals(state)
            _render_unconsumed_fallback(state)
            turn = _process_turn_interrupts(state)
            if turn is not None:
                return turn
        return _cancelled_outcome(state)
    except GraphDrained:
        # tui-ux6 #03: Esc drain（ADR-0008）——图按「当前 superstep 跑完即停」语义停止；
        # 不重试、不交接（与步数超限 force_handoff 不同路）；finally 走 finalize + on_turn_incomplete。
        return _cancelled_outcome(state)
    finally:
        _finalize_finish(state)
        from src.jump_in_queue import set_current_thread_id

        set_current_thread_id(None)  # tui-ux14 #04 / #89: 成对清理 turn ContextVar（replay 早退路径同走 finally）
