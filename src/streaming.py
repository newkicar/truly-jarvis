"""CLI/TUI 共用的 stream_events(v3) 消费与 HITL 决策组装。"""
from __future__ import annotations

import json
import re
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from src import commands, resilience, usage

REJECT_MESSAGE = "用户拒绝了该操作，请更换方案或询问用户。不要重试相同调用。"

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


def _is_approval_error(msg: str) -> bool:
    """#186: HITL 审批决策异常（langchain _process_decision 的 ValueError 族）。"""
    return "Unexpected human decision" in msg or "is not allowed for tool" in msg


def _is_gateway_sanitized_family(msg: str) -> bool:
    """#186: 网关 400 清洗族（Expected-id / Unsupported-content-part / invalid-JSON 参数）。"""
    return ("Expected 'id' to be a string" in msg
            or "Unsupported content part" in msg
            or "must be valid JSON" in msg)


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

def extract_reasoning(item: Any) -> str:  # noqa: C901
    """Extract thinking (reasoning) content from a single message in stream_events (tui-ux19).

    Three sources (all getattr/try defensive, not crashing across langchain 1.3/1.4 versions):
      (1) item.reasoning - langchain-core ChatModelStream's SyncTextProjection
        (after finalization str()/.get() = full text; incomplete is ""; repr starting with "<" is treated as un-specialized and rejected);
      (2) item.output.additional_kwargs["reasoning_content"] - common field for OpenAI-compatible gateways;
      (3) item.output.additional_kwargs["reasoning"]["summary"] - OpenAI reasoning
        summary (list of parts, dict takes text, joined by newlines).
    If (2)/(3) hits, return immediately (higher priority than (1)); if all empty, return "".
    """
    text = ""
    proj = getattr(item, "reasoning", None)
    if proj is not None:
        get = getattr(proj, "get", None)
        if callable(get):
            try:
                val = get()
            except Exception:
                val = None
            if isinstance(val, str) and val.strip():
                text = val.strip()
        if not text:
            cand = str(proj).strip()
            if cand and not cand.startswith("<"):
                text = cand
    try:
        out = item.output
    except Exception:
        out = None
    kw = getattr(out, "additional_kwargs", None)
    if isinstance(kw, dict):
        rc = kw.get("reasoning_content")
        if isinstance(rc, str) and rc.strip():
            return rc.strip()
        reasoning = kw.get("reasoning")
        if isinstance(reasoning, dict):
            parts: list[str] = []
            for part in reasoning.get("summary") or []:
                if isinstance(part, dict):
                    pt = part.get("text")
                    if isinstance(pt, str) and pt.strip():
                        parts.append(pt.strip())
                elif isinstance(part, str) and part.strip():
                    parts.append(part.strip())
            if parts:
                return "\n".join(parts)
    return text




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
    """#24: per-LLM-call token delta = max(0, input - cached + output); non-numeric values fall back to 0 (cached from input_token_details.cached_tokens)."""
    def _safe_int(value) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    inp = _safe_int(um.get("input_tokens"))
    out_t = _safe_int(um.get("output_tokens"))
    details = um.get("input_token_details")
    cached = _safe_int(details.get("cached_tokens", 0)) if isinstance(details, dict) else 0
    return max(0, inp - cached + out_t)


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
        filtered.append(type("I", (), {"value": {**value, "action_requests": pending}})())
    return filtered


def collect_interrupt_decisions(  # noqa: C901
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
    """
    from src.permission_hooks import resolve_permission_hook

    decisions: list[dict] = []
    thread_id = thread_id or str((permission_state or {}).get("thread_id") or "")  # #107 显式优先；共享键 vestigial

    def _emit(kind: str, tool: str) -> None:
        """ticket 07: best-effort approval ops event (never breaks approvals)."""
        try:
            from src.profiles.observability import ops_event

            ops_event(kind, tool=tool, thread_id=thread_id)
        except Exception:
            pass

    def _abandon_reject(inv, remaining: int) -> None:
        """①c: 子代理中断的放弃/未知决策 = 拒绝语义——未弹卡的动作归一化为 reject（count-match），不留悬挂审批。"""
        for _ in range(remaining):
            _emit("approval_rejected", inv.name)
            decisions.append({"type": "reject", "message": "用户放弃本轮"})
    for interrupt in interrupts:
        value = getattr(interrupt, "value", None) or {}
        # ①c: 子代理中断 payload 携带 requester（{subagent_name, task_desc}），主线无此键
        requester = value.get("requester")
        n_actions = len(value.get("action_requests", []))
        for idx, action in enumerate(value.get("action_requests", [])):
            inv = commands.ToolInvocation.from_action(action, requester=requester)
            if permission_state:
                hook = resolve_permission_hook(
                    permission_state.get("hooks") or [],
                    inv.name,
                    inv.args or {},
                    thread_id=thread_id,
                    project_root=permission_state.get("project_root"),
                )
                if hook is not None:
                    hook_decision, hook_msg = hook
                    if hook_decision == "allow":
                        _emit("approval_requested", inv.name)
                        _emit("approval_approved", inv.name)
                        decisions.append({"type": "approve"})
                        continue
                    if hook_decision == "deny":
                        _emit("approval_requested", inv.name)
                        _emit("approval_rejected", inv.name)
                        msg = hook_msg or REJECT_MESSAGE
                        decisions.append({"type": "reject", "message": msg})
                        continue
            result = ask_action(inv)
            _emit("approval_requested", inv.name)
            if result is None:
                if inv.requester:
                    # ①c: 子代理中断放弃 = 拒绝（同量归一化），不返回 None、不留悬挂审批
                    _abandon_reject(inv, n_actions - idx)
                    break
                return None
            decision = result.get("decision")
            if decision == "approve":
                _emit("approval_approved", inv.name)
                decisions.append({"type": "approve"})
                # #21: one-time override counts the thread budget
                # (plain approve over a model deny; always-approve / edit do not count)
                if permission_state is not None:
                    from src.proxy_reviewer import record_override, review_last_record

                    rec = review_last_record(permission_state, inv.name, thread_id)
                    # #149 工单 02：地板放行（override_eligible）越过 AI risky/dangerous 也记一次覆盖预算
                    if rec and (rec.get("outcome") == "deny" or rec.get("override_eligible")):
                        record_override(permission_state, thread_id)
            elif decision == "reject":
                _emit("approval_rejected", inv.name)
                decisions.append({"type": "reject", "message": REJECT_MESSAGE})
            elif decision == "always_approve":
                if permission_state is not None:
                    commands.always_approve(
                        permission_state,
                        inv.name,
                        args=inv.args,
                        prefix=result.get("prefix"),
                    )
                    if on_always_approve:
                        on_always_approve(inv.name)
                _emit("approval_approved", inv.name)
                decisions.append({"type": "approve"})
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
                    _abandon_reject(inv, n_actions - idx)
                    break
                return None
    return {"decisions": decisions}


# #199: 非交互 stdin（管道任务）撞 HITL 审批 —— 统一安全拒绝，无裸 EOFError：
# - 不消费管道文本作审批决策（不误把 "/exit"/"y" 当决策）；
# - 审批不可用不自动放行；
# - 裸 EOFError 曾进 _stream_turn fatal 分支把 goal 误记 blocked；
#   安全拒绝后回合正常收尾，goal 语义保持既有可恢复状态。
_noninteractive_hint_shown = False


def is_noninteractive_stdin() -> bool:
    """stdin 是否非交互通道（管道/重定向/已关闭输入）。

    正常终端 isatty()=True（交互，守卫不触发）；管道任务/pytest 等非 tty
    上下文 isatty()=False；stdin 状态异常（detached 等）isatty() 可能抛
    ValueError/OSError，同样按非交互处理。
    """
    try:
        return not sys.stdin.isatty()
    except (ValueError, OSError):
        return True


def reset_noninteractive_hint() -> None:
    """测试钩子：清除进程级一次性「审批不可用」提示标志。"""
    global _noninteractive_hint_shown
    _noninteractive_hint_shown = False


def note_noninteractive_approvals() -> None:
    """进程级一次性提示：非交互环境审批不可用，gated 操作全部安全拒绝（并给指引）。"""
    global _noninteractive_hint_shown
    if _noninteractive_hint_shown:
        return
    _noninteractive_hint_shown = True
    print(
        "    [非交互 stdin] 审批不可用，本次及后续 gated 操作将全部安全拒绝（不放行）。"
        "需交互审批请在终端运行，或使用 /yolo on 免审批。"
    )


def cli_prompt_action(  # noqa: C901
    inv: commands.ToolInvocation,
    *,
    permission_state: dict | None,
    input_fn: Callable[[str], str] | None = None,
    on_always_approve: Callable[[str], None] | None = None,
    vault_path=None,
    workspace_root=None,
    review_note: str | None = None,
) -> dict | None:
    """CLI 终端逐条审批，返回 modal 同构结果 dict。"""
    from src.tui_format import permission_preview

    read = input_fn or input

    def _read(prompt: str) -> str | None:
        """#199: 读一行输入；EOF（管道结束/输入耗尽）返回 None，由调用方安全收尾审批。"""
        try:
            return read(prompt)
        except EOFError:
            return None

    print(f"\n  [审批] {inv.name}")
    # #20: proxy-review 回落注记（裁决 ask 时说明为何未自动放行）
    if review_note:
        print(f"    [proxy-review] {review_note}")
    preview = permission_preview(
        inv,
        vault_path=vault_path,
        workspace_root=workspace_root,
    )
    if preview:
        print(preview)
    elif inv.args:
        for k, v in inv.args.items():
            print(f"    {k}: {str(v)[:120]}")
    if input_fn is None and is_noninteractive_stdin():
        # #199: 非交互 stdin —— 审批不可用。不消费任何管道文本（后续输入不误作
        # 审批决定，"y"/"/exit" 一律不读），直接安全拒绝（不放行、不悬挂、不抛异常）。
        note_noninteractive_approvals()
        print("    [安全拒绝] 审批不可用（非交互 stdin），本操作未放行。")
        return {"decision": "reject"}
    while True:
        raw = _read(
            "    操作: [y]本次放行 [n]拒绝 [e]编辑参数 [a]always approve(q 放弃本轮) > "
        )
        if raw is None:
            # #199: stdin 已耗尽 —— 安全拒绝，不裸抛 EOFError 杀回合（goal 不误 blocked）。
            print("    [安全拒绝] stdin 已结束，审批不可用，本操作未放行。")
            return {"decision": "reject"}
        choice = raw.strip().lower()
        if choice == "y":
            return {"decision": "approve"}
        if choice == "n":
            return {"decision": "reject"}
        if choice == "a":
            from src.permissions import GATED_TOOLS, extract_command_prefix
            from src.tool_call import command as _command

            if permission_state is None or inv.name not in GATED_TOOLS:
                print(f"    无法持久化 {inv.name} 的 always approve（非 gated tool 或未配置）")
                return {"decision": "always_approve"}
            if inv.name == "execute":
                default = extract_command_prefix(_command(inv.args or {}))
                p = _read(
                    f"    将写回 '{default} *': allow，命令前缀（回车=默认；输入「全」= 整工具） > "
                )
                if p is None:
                    # #199: 前缀读 EOF —— 不持久化前缀，安全拒绝（不放行）。
                    print("    [安全拒绝] stdin 已结束，无法持久化前缀，本操作未放行。")
                    return {"decision": "reject"}
                p = p.strip()
                if not p:
                    p = default
                elif p == "全":
                    p = "*"
                return {"decision": "always_approve", "prefix": p}
            return {"decision": "always_approve"}
        if choice == "e":
            print("    编辑参数（留空使用原值）:")
            edited = dict(inv.args or {})
            for k in list(edited.keys()):
                new_v = _read(f"    {k} [原: {str(edited[k])[:60]}] > ")
                if new_v is None:
                    # #199: 参数读 EOF —— 编辑中止，安全拒绝（原参数不执行、编辑丢弃）。
                    print("    [安全拒绝] stdin 已结束，参数编辑中止，本操作未放行。")
                    return {"decision": "reject"}
                new_v = new_v.strip()
                if new_v:
                    edited[k] = new_v
            return {"decision": "edit", "edited": edited}
        if choice == "q":
            return None
        print("    无效输入")


def consume_stream_events(  # noqa: C901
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
    consumed = 0
    subagent_depth = 0
    draining = False
    for kind, item in stream.interleave("messages", "tool_calls", "subagents"):
        if is_cancelled() and not draining:
            if on_cancelled:
                on_cancelled()
            if control is None:
                return consumed
            control.request_drain("user-cancel")
            draining = True
            continue
        if draining:
            continue
        if kind == "subagents":
            status = str(getattr(item, "status", "") or "").lower()
            name = getattr(item, "name", "?")
            if status in _SUBAGENT_ACTIVE:
                subagent_depth += 1
            callbacks["on_subagent"](name, status, subagent_depth)
            if status in _SUBAGENT_DONE:
                subagent_depth = max(0, subagent_depth - 1)
            # 子代理项内嵌工具（fan-out 等场景）
            nested = getattr(item, "tool_calls", None) or []
            for tc in nested:
                tc_name = getattr(tc, "tool_name", None) or getattr(tc, "name", "?")
                tc_args = str(getattr(tc, "input", getattr(tc, "args", "")))
                tc_err = bool(getattr(tc, "error", None))
                tc_out = _tool_output(tc)
                callbacks["on_tool_call"](tc_name, tc_args, tc_err, tc_out, subagent_depth)
        elif kind == "tool_calls":
            callbacks["on_tool_call"](
                getattr(item, "tool_name", "?"),
                str(getattr(item, "input", "")),
                bool(getattr(item, "error", None)),
                _tool_output(item),
                subagent_depth,
            )
        else:
            # 思考块（GUI 工单 06 共享 seam）：可选第 6 键 on_thinking——模型
            # reasoning 增量（v3 messages 投影 .reasoning，与 .text 同接口）。
            # CLI/TUI 不传 on_thinking = 零行为变化（TUI 已知问题①在 GUI 端补齐）。
            thinking_cb = callbacks.get("on_thinking")
            if thinking_cb is not None:
                for rdelta in iter_text_deltas(getattr(item, "reasoning", ()) or ()):
                    if is_cancelled() and not draining:
                        if on_cancelled:
                            on_cancelled()
                        if control is None:
                            return consumed
                        control.request_drain("user-cancel")
                        draining = True
                    if draining:
                        break
                    thinking_cb(rdelta)
            segment: list[str] = []
            for delta in iter_text_deltas(item.text):
                if is_cancelled() and not draining:
                    if on_cancelled:
                        on_cancelled()
                    if control is None:
                        return consumed
                    control.request_drain("user-cancel")
                    draining = True
                if draining:
                    break
                consumed += 1
                segment.append(delta)
                callbacks["on_message_delta"](delta)
            if draining:
                continue
            # tui-ux19: thinking content goes to screen first (transcription order thinking -> reply), independent of whether the body segment is empty
            if callbacks.get("on_reasoning_end"):
                reasoning = extract_reasoning(item)
                if reasoning:
                    callbacks["on_reasoning_end"](reasoning)
            if segment and callbacks.get("on_message_end"):
                callbacks["on_message_end"]("".join(segment))
            if usage_acc is not None or usage_recorder is not None:
                um = getattr(item, "usage_metadata", None)
                if not isinstance(um, dict):
                    um = getattr(getattr(item, "output", None), "usage_metadata", None)
                if isinstance(um, dict):
                    if usage_acc is not None:
                        delta = _usage_delta(um)
                        if delta > 0:
                            usage_acc["delta_tokens"] += delta
                            usage_acc["llm_calls"] += 1
                    if usage_recorder is not None:
                        rm = getattr(item, "response_metadata", None)
                        label = None
                        if isinstance(rm, dict):
                            label = rm.get("model_name") or rm.get("model")
                            if not isinstance(label, str):
                                label = None
                        usage_recorder(um, label)
    return consumed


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


def _run_agent_turn_impl(  # noqa: C901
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
    from langgraph.runtime import RunControl
    from langgraph.types import Command

    from src.permissions import sync_permission_context

    sync_permission_context(permission_state, project_root=project_root)

    # tui-ux14 #04 / #89: 绑定插队队列 + 门判定的 thread 上下文（ContextVar，
    # MessageQueueJumpInMiddleware before_model drain 时取用；Pregel pool 任务
    # 经 copy_context().run 继承；#107 起共享键写入封死，无 turn 上下文回落恒 ""
    # = fail-safe 更严）。
    from src.jump_in_queue import set_current_thread_id

    set_current_thread_id(thread_id)

    # #55 代批查账：回合入口无条件递增该线程代批回合计数（proxy 未开也递增，
    # 保持账本轮次标识单调；纯内存、不落 checkpoint）。
    if permission_state is not None:
        from src.permissions import proxy_next_turn

        proxy_next_turn(permission_state, thread_id)

    # #goal 01: 拷贝 callbacks 并包装 on_tool_call 计数（顶层 + 子代理嵌套全覆盖；
    # 不改调用方传入的 dict；外层回调缺省安全）。
    callbacks = dict(callbacks)
    _outer_tool_call = callbacks.get("on_tool_call")
    _tool_call_count = {"n": 0}
    _usage = {"delta_tokens": 0, "llm_calls": 0}

    def _usage_record(um, label):
        usage.record(thread_id, label or usage_model_label, um)

    def _counting_tool_call(*_args, **_kwargs) -> None:
        _tool_call_count["n"] += 1
        if _outer_tool_call is not None:
            _outer_tool_call(*_args, **_kwargs)

    callbacks["on_tool_call"] = _counting_tool_call

    _rejected_keys: set[str] = set()

    def _count_rejected_actions(interrupts, resume_payload) -> None:
        """#goal 05: 被用户拒绝的 HITL 工具调用同计入 tool_calls_count（未实际执行、
        不发 on_tool_call 事件），让 continuation_decision 在全 reject 轮也能看见
        「该轮有工具调用」从而自动续跑目标。
        守卫：TUI 的 handle_interrupts 会先 filter_pending_interrupts（replay 轮
        去掉已决 interrupt），此时 decisions 数 < 原始 action 数、位置不对齐 →
        整体跳过计数（保守零误计）；approve/edit 实际执行会发 on_tool_call 事件，
        只数 reject，避免双计；_rejected_keys 去重防 doom-loop 跨 resume 轮重放。"""
        if not isinstance(resume_payload, dict):
            return
        original_actions = [
            action
            for intr in interrupts or []
            for action in (getattr(intr, "value", None) or {}).get("action_requests", [])
        ]
        decisions = resume_payload.get("decisions") or []
        if len(original_actions) != len(decisions):
            return
        for action, decision in zip(original_actions, decisions):
            if not isinstance(decision, dict) or decision.get("type") != "reject":
                continue
            key = interrupt_action_key(action)
            if key not in _rejected_keys:
                _rejected_keys.add(key)
                _tool_call_count["n"] += 1


    # #55 代批查账：N 审批卡在 interrupt 尾记录「待审批」，用户裁决后原地改
    # outcome（已批准/已拒绝/已放弃）；纯内存、按 tid 分桶线程隔离。
    _n_pending: dict[str, dict] = {}

    def _proxy_on() -> bool:
        from src.permissions import proxy_active

        return permission_state is not None and proxy_active(permission_state, thread_id)

    def _proxy_record_n(interrupts) -> None:
        if not _proxy_on():
            return
        from src.permissions import proxy_record_event
        from src.proxy_policy import TIER_N

        for intr in interrupts or []:
            for action in (getattr(intr, "value", None) or {}).get("action_requests", []):
                if not isinstance(action, dict) or action.get("name") != "execute":
                    continue
                key = interrupt_action_key(action)
                if key in _n_pending:
                    continue
                cmd_text = str((action.get("args") or {}).get("command") or "")
                # #121 P2: record execution-trust tier evidence on the N card
                # (pure-stdlib classify, fail-closed to N; label omitted on N).
                from src.exec_tiers import classify_execution, tier_label

                evidence = None
                try:
                    ctier, cev = classify_execution(
                        cmd_text, permission_state.get("project_root")
                    )
                    if ctier != TIER_N:
                        evidence = tier_label(ctier, cev)
                except Exception:
                    evidence = None
                entry = proxy_record_event(
                    permission_state,
                    thread_id,
                    TIER_N,
                    cmd_text,
                    None,
                    "待审批",
                    evidence=evidence,
                )
                if entry is not None:
                    _n_pending[key] = entry

    def _proxy_apply_decisions(interrupts, resume_payload) -> None:
        if not _proxy_on() or not _n_pending or not isinstance(resume_payload, dict):
            return
        original_actions = [
            action
            for intr in interrupts or []
            for action in (getattr(intr, "value", None) or {}).get("action_requests", [])
        ]
        decisions = resume_payload.get("decisions") or []
        if len(original_actions) != len(decisions):
            return
        for action, decision in zip(original_actions, decisions):
            if not isinstance(action, dict) or not isinstance(decision, dict):
                continue
            entry = _n_pending.get(interrupt_action_key(action))
            if entry is None:
                continue
            dtype = decision.get("type")
            if dtype in ("approve", "edit"):
                entry["outcome"] = "已批准"
            elif dtype == "reject":
                entry["outcome"] = "已拒绝"

    def _proxy_mark_abandoned() -> None:
        if _proxy_on():
            for entry in _n_pending.values():
                entry["outcome"] = "已放弃"

    def _proxy_turn_summary() -> None:
        if not _proxy_on():
            return
        from src.permissions import proxy_current_turn, proxy_ledger_entries

        current = proxy_current_turn(permission_state, thread_id)
        counts = {"s": 0, "d": 0, "n": 0}
        for entry in proxy_ledger_entries(permission_state, thread_id):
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
        cb = callbacks.get("on_status")
        if cb:
            cb("/proxy 本轮：" + " · ".join(segments))

    def _turn_outcome(ok: bool, why: str, termination_source: str | None = None) -> TurnOutcome:

        usage = dict(_usage) if _usage["llm_calls"] else None
        return TurnOutcome(ok, why, _tool_call_count["n"], usage, termination_source)

    max_steps = max(10, int(max_steps))
    base_config = {**commands.thread_config(thread_id), "recursion_limit": max_steps}
    resume = None
    _image_fallback_done = False  # #03: 多模态 auto 回落只重试一次
    _auto_compact_used = 0  # #32: 单回合自动压缩预算（0=关闭）
    replay_pending = checkpoint_id is not None
    outcome = "complete"

    # #144 模块 D：checkpoint 库高水位监控挂在每次 finalize（stat-only、只报警不 GC）。
    def _finalize_with_watch() -> None:
        commands.finalize_turn(
            agent,
            thread_id,
            status_cb=callbacks.get("on_status"),
            warn_gb=int(getattr(agent, "_jarvis_checkpoint_warn_gb", 1) or 1),
        )

    def _finalize_if_needed() -> None:
        _finalize_with_watch()
        if on_turn_incomplete:
            on_turn_incomplete()

    def _cancellable_sleep(seconds: float) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if is_cancelled():
                return False
            time.sleep(min(0.2, max(0.0, end - time.monotonic())))
        return True

    if replay_pending:
        saved = commands.completed_turn_checkpoint(agent, thread_id, checkpoint_id)
        if saved is not None:
            if on_stream_start:
                on_stream_start()
            text = commands.render((saved.values or {}).get("messages") or [])
            if text:
                if callbacks.get("on_message_end"):
                    callbacks["on_message_delta"](text)
                    callbacks["on_message_end"](text)
                elif on_fallback_message:
                    on_fallback_message(text)
                else:
                    callbacks["on_message_delta"](text)
            return _turn_outcome(True, "replay")
    def _run_stream(stream_input: Any, config: dict):
        # tui-ux6 #03: 每个 stream 尝试（含 HITL resume 每轮）独立 RunControl——
        # 本 attempt 的 Esc drain 不泄漏到下一次 stream。
        control = RunControl()
        stream = agent.stream_events(
            stream_input, version="v3", config=config, control=control
        )
        # tui-ux10: CI langgraph 1.2.16 事件发射时序回归防御——慢工具运行期间
        # 无 item 到达，item 边界 drain 请求可能晚于 tick 检查点；看门狗以 50ms
        # 轮询 is_cancelled，命中即 request_drain（request_drain 线程安全；item
        # 边界 drain 保留作双保险）。daemon 线程 + finally stop/join，无泄漏。
        stop = threading.Event()

        def _drain_watchdog() -> None:
            while not stop.is_set():
                stop.wait(_DRAIN_WATCHDOG_INTERVAL_S)
                if not stop.is_set() and is_cancelled():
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
                callbacks,
                is_cancelled=is_cancelled,
                on_cancelled=on_cancelled,
                control=control,
                usage_acc=_usage,
                usage_recorder=_usage_record,
            )
        finally:
            stop.set()
            wd.join(timeout=0.2)
        return consumed, stream

    # 重试仅针对全新用户轮次与 checkpoint 重放（resume 语义不可安全重放）。
    attempt = 0

    def _stream_with_resilience(stream_input: Any, config: dict):
        nonlocal attempt
        while True:
            try:
                return _run_stream(stream_input, config)
            except GraphDrained:
                # tui-ux6 #03: Esc drain 取消不是 API 错误——不进重试/退避路径，
                # checkpoint 清理由 run_agent_turn 外层 finally 统一处理。
                raise
            except Exception as exc:
                should_retry = (
                    not is_cancelled()
                    and not resume
                    and resilience.classify_error(exc) == "retryable"
                    and attempt < resilience.RETRY_MAX_ATTEMPTS - 1
                )
                if not should_retry:
                    # 不重试的异常（fatal/auth/取消/resume）：先清理 checkpoint 再上抛，
                    # 避免脏状态污染下一轮（恢复原 400-repair 时代的行为）。
                    _finalize_with_watch()
                    raise
                _finalize_with_watch()
                wait = resilience.backoff_delay(
                    attempt, retry_after=resilience.extract_retry_after(exc)
                )
                status_cb = callbacks.get("on_status")
                if status_cb:
                    status_cb(
                        f"API 中断（{type(exc).__name__}），{wait:.0f}s 后重试"
                        f"（{attempt + 1}/{resilience.RETRY_MAX_ATTEMPTS}）"
                    )
                if not _cancellable_sleep(wait):
                    raise
                attempt += 1

    try:
        while not is_cancelled():
            if on_stream_start:
                on_stream_start()
            if resume:
                stream_input: Any = Command(resume=resume)
                config = base_config
            elif replay_pending:
                stream_input = None
                config = {
                    **commands.thread_config(thread_id, checkpoint_id),
                    "recursion_limit": max_steps,
                }
                replay_pending = False
            else:
                _finalize_with_watch()
                stream_input = {"messages": [{"role": "user", "content": user_input}]}
                config = base_config
            try:
                consumed, stream = _stream_with_resilience(stream_input, config)
            except GraphRecursionError:
                _finalize_with_watch()
                # 到顶不许摆烂（对标 opencode）：强制一次结构化交接（不写历史）。
                handoff = commands.force_handoff(agent, thread_id, max_steps)
                if handoff:
                    if on_fallback_message:
                        on_fallback_message(handoff)
                    else:
                        print(handoff)
                    if callbacks.get("on_status"):
                        callbacks["on_status"](
                            f"任务步数超过上限 {max_steps}，已生成交接摘要。"
                            "如需继续，调高 javis.json 的 execution.max_steps 或开新会话。"
                        )
                else:
                    msg = (
                        f"任务步数超过上限 {max_steps}，已强制收尾。"
                        "可 /history 查看进度；如需更长执行，调高 javis.json 的 execution.max_steps。"
                    )
                    if callbacks.get("on_status"):
                        callbacks["on_status"](msg)
                    elif on_fallback_message:
                        on_fallback_message(msg)
                outcome = "abandon"
                return _turn_outcome(False, "abandon", "step-cap")
            except Exception as exc:
                # #03: 多模态能力门 auto 回落——模型拒绝图片时，改发「路径引用」纯文本重试一次；
                # 其余异常保持原语义（清理 checkpoint 后上抛，由 presenter 显示错误）。
                if (
                    not _image_fallback_done
                    and isinstance(user_input, list)
                    and model_image_input == "auto"
                    and user_input_fallback is not None
                    and _looks_like_image_rejection(exc)
                ):
                    _image_fallback_done = True
                    user_input = user_input_fallback
                    status_cb = callbacks.get("on_status")
                    if status_cb:
                        status_cb("模型端点拒绝图片输入，已改为路径引用自动重试")
                    continue
                # #32: 上下文超限反应层（对标 opencode auto-compact）——捕获 context_overflow
                # 自动 /compact 并重放用户输入。护栏：单回合至多 auto_compact_max_attempts 次
                # （默认 1，0=关闭）。compact 整表重写（head 终态，不带 as_node），悬挂 HITL
                # 审批随重放作废；预算耗尽/压缩失败回落原 raise（finalize 已在上游做）。
                if (
                    resilience.classify_error(exc) == "context_overflow"
                    and user_input is not None
                    and auto_compact_on_overflow
                    and _auto_compact_used < auto_compact_max_attempts
                ):
                    compact_result = commands.compact(agent, thread_id)
                    _auto_compact_used += 1
                    if compact_result.startswith("已压缩上下文"):
                        status_cb = callbacks.get("on_status") or on_fallback_message
                        if status_cb:
                            status_cb("上下文超限，已自动压缩，任务继续")
                        resume = None  # 悬挂已作废，改重放用户输入
                        continue
                    if callbacks.get("on_status"):
                        callbacks["on_status"](compact_result)
                    elif on_fallback_message:
                        on_fallback_message(compact_result)
                    # #171 G3: compact 未写回（历史未改动）——带标记异常终止回合；
                    # 显示层报「历史未改动」+ 解决指引，不再误报「历史已自动压缩」。
                    raise AutoCompactFailedError(compact_result, original=exc) from exc
                elif (
                    resilience.classify_error(exc) == "context_overflow"
                    and user_input is not None
                    and auto_compact_on_overflow
                    and auto_compact_max_attempts > 0
                ):
                    _msg = (
                        "上下文超限：自动压缩后仍超限（单条消息可能本身过大）。"
                        "开新会话或减少输入体积；/compact 亦可手动重试。"
                    )
                    if callbacks.get("on_status"):
                        callbacks["on_status"](_msg)
                    elif on_fallback_message:
                        on_fallback_message(_msg)
                # 内部 _stream_with_resilience 上抛前已 finalize，这里不重复清理。
                raise
            if is_cancelled():
                outcome = "cancel"
                return _turn_outcome(False, "cancel", "user-cancel")

            if not consumed and on_fallback_message:
                final_state = stream.output
                final_text = commands.render(final_state["messages"]) if final_state else ""
                if final_text:
                    on_fallback_message(final_text)

            if not getattr(stream, "interrupted", False) or not getattr(stream, "interrupts", None):
                _proxy_turn_summary()
                return _turn_outcome(True, "complete")

            _proxy_record_n(stream.interrupts)  # 用户裁决前落「待审批」，并发 /proxy-log 可观测
            resume = handle_interrupts(stream.interrupts)
            if resume is None:
                outcome = "abandon"

                _proxy_mark_abandoned()
                _proxy_turn_summary()
                return _turn_outcome(False, "abandon", "interrupt-pending")

            _count_rejected_actions(stream.interrupts, resume)
            _proxy_apply_decisions(stream.interrupts, resume)
        outcome = "cancel"
        return _turn_outcome(False, "cancel", "user-cancel")
    except GraphDrained:
        # tui-ux6 #03: Esc drain（ADR-0008）——图按「当前 superstep 跑完即停」语义停止；
        # 不重试、不交接（与步数超限 force_handoff 不同路）；finally 走 finalize + on_turn_incomplete。
        outcome = "cancel"
        return _turn_outcome(False, "cancel", "user-cancel")
    finally:
        if outcome != "complete":
            _finalize_if_needed()
        set_current_thread_id(None)  # tui-ux14 #04 / #89: 成对清理 turn ContextVar（replay 早退路径同走 finally）
