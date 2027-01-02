"""执行韧性层：错误分类学 + 重试 + 步数软着陆 + doom-loop 防御。

对标 codex / opencode harness 的可靠性工程：
- 错误类型 = 决策表（分诊优先于行动，switch(类型) 而非字符串猜测）；
- 重试四要素：致命白名单、retry-after 优先、指数退避 ± 抖动、状态事件全程知情；
- 失败是数据不是异常（工具错误回给模型自纠，只有崩溃才中断回合）；
- 检测器保持愚蠢，处置权交给策略层（doom-loop 只附加引导，不擅自掐断）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import time
from collections import deque
from collections.abc import Callable

from langchain.agents.middleware.types import AgentMiddleware
from langgraph.errors import GraphInterrupt

from src.tool_output import dump_tool_output

RETRY_INITIAL_DELAY = 2.0
RETRY_BACKOFF_FACTOR = 2.0
RETRY_JITTER = 0.25
RETRY_MAX_DELAY = 30.0
RETRY_MAX_ATTEMPTS = 5

# 致命白名单：重试必然再失败（病因未除），绝不烧钱重试。
NEVER_RETRY_MARKERS = (
    "context_length_exceeded",
    "invalid_api_key",
    "insufficient_quota",
    "maximum context length",
)

# retryable：网络抖动、限流、5xx、流损坏、opencode 端点偶发 400。
_RETRYABLE_MARKERS = (
    "rate limit",
    "ratelimit",
    "429",
    "500",
    "502",
    "503",
    "504",
    "timeout",
    "timed out",
    "connection",
    "temporarily unavailable",
    "overloaded",
    "bad gateway",
    "stream disconnected",
    "stream ended unexpectedly",
)

_AUTH_MARKERS = ("401", "403", "unauthorized", "forbidden", "invalid_api_key", "authentication")
_OVERFLOW_MARKERS = (
    "context_length_exceeded",
    "maximum context length",
    "context window",
    "too many tokens",
)

ERROR_CATEGORIES = ("aborted", "auth", "context_overflow", "retryable", "fatal")


def _matches(msg: str, markers: tuple[str, ...]) -> bool:
    return any(m in msg for m in markers)


def classify_error(exc: BaseException) -> str:
    """错误分诊：返回 ERROR_CATEGORIES 之一。

    决策表（对标 opencode 错误分类学）：
      aborted          → 用户取消，正常收尾不重试
      auth             → key 失效/无权限，提示用户，不重试
      context_overflow → 必然复发，路由压缩/终止，绝不原样重试
      retryable        → 5xx/网络/限流/流断/opencode 偶发 400，退避重试
      fatal            → 其余，正式失败上抛
    """
    name = type(exc).__name__
    lower_name = name.lower()
    msg = str(exc).lower()

    if isinstance(exc, KeyboardInterrupt) or "cancel" in lower_name or "interrupt" in lower_name:
        return "aborted"
    if _matches(msg, _OVERFLOW_MARKERS):
        return "context_overflow"
    if "auth" in lower_name or _matches(msg[:200], _AUTH_MARKERS):
        return "auth"
    if _matches(msg, NEVER_RETRY_MARKERS):
        # invalid_api_key 已被 auth 分支接住；这里兜住其余致命项。
        return "fatal" if "insufficient_quota" in msg else "context_overflow"
    if "badrequest" in lower_name:
        return "retryable"  # opencode 端点偶发 400 可重试
    if "ratelimit" in lower_name or "apiconnection" in lower_name or "apitimeout" in lower_name:
        return "retryable"
    if _matches(msg, _RETRYABLE_MARKERS):
        return "retryable"
    return "fatal"


def extract_retry_after(exc: BaseException) -> float | None:
    """从 RateLimitError 等异常取服务器指示的等待秒数（retry-after 头）。"""
    body = getattr(exc, "response", None)
    headers = getattr(body, "headers", None) if body is not None else None
    if not headers:
        return None
    for key in ("retry-after", "retry_after"):
        try:
            raw = headers.get(key)
        except Exception:
            raw = None
        if raw is None:
            continue
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            continue
    return None


def backoff_delay(attempt: int, *, retry_after: float | None = None) -> float:
    """第 attempt 次（0 起）重试前的等待秒数。

    retry-after 优先于本地策略——服务器比我们懂它什么时候有空。
    本地策略：initial × factor^attempt，封顶 MAX_DELAY，再乘 ±JITTER 抖动防雪崩。
    """
    base = min(RETRY_INITIAL_DELAY * RETRY_BACKOFF_FACTOR**attempt, RETRY_MAX_DELAY)
    delay = base * (1 + random.uniform(-RETRY_JITTER, RETRY_JITTER))
    if retry_after is not None:
        delay = max(delay, min(retry_after, RETRY_MAX_DELAY))
    return delay


def with_retry(
    fn: Callable[[], object],
    *,
    attempts: int = RETRY_MAX_ATTEMPTS,
    sleep: Callable[[float], None] = time.sleep,
    on_status: Callable[[int, int, float], None] | None = None,
    should_stop: Callable[[], bool] = lambda: False,
) -> object:
    """带退避的同步重试。on_status(attempt, total, wait) 驱动 UI 倒计时。"""
    last_exc: BaseException | None = None
    for attempt in range(attempts):
        if should_stop():
            raise last_exc if last_exc is not None else RuntimeError("retry cancelled")
        try:
            return fn()
        except Exception as exc:
            category = classify_error(exc)
            if category != "retryable" or attempt == attempts - 1:
                raise
            last_exc = exc
            wait = backoff_delay(attempt, retry_after=extract_retry_after(exc))
            if on_status is not None:
                on_status(attempt + 1, attempts - 1, wait)
            sleep(wait)
    raise last_exc if last_exc is not None else RuntimeError("unreachable")


# ---------------------------------------------------------------- 中间件


SOFT_LAND_STEPS = 3

SOFT_LAND_REMINDER = (
    "[系统提醒] 步数预算即将用尽。请立即停止开启新工作："
    "收敛当前进度，核对已有结果，输出交付总结"
    "（已完成什么、未完成什么、下一步建议）。不要再发起新的工具调用链。"
)

HARD_STOP_REMINDER = (
    "[系统提醒] 步数预算已用尽。本轮必须立即以纯文本总结收尾，禁止任何工具调用。"
)


def _count_model_steps(messages) -> int:
    """已发生的模型步数 = 历史中 AIMessage 数（每次模型响应记一步）。"""
    from langchain_core.messages import AIMessage

    return sum(1 for m in messages if isinstance(m, AIMessage))


class StepBudgetMiddleware(AgentMiddleware):
    """接近步数预算时注入一次性软着陆提醒（对标 opencode MAX_STEPS_PROMPT）。

    到预算不是硬掐：最后几步改为「禁开新工作、总结交付」，模型有机会交代状态。
    提醒拼进本次请求的 system 尾部（ModelRequest.override），不写入持久历史。
    """

    def __init__(self, max_steps: int = 200):
        super().__init__()
        self.max_steps = max(1, int(max_steps))

    @property
    def name(self) -> str:
        return "step-budget"

    def _with_reminder(self, request, reminder: str):
        from langchain_core.messages import SystemMessage

        base = getattr(request, "system_message", None)
        text = str(getattr(base, "text", None) or getattr(base, "content", "") or "")
        merged = f"{text}\n\n{reminder}" if text else reminder
        return request.override(system_message=SystemMessage(content=merged))

    def _prepare(self, request):
        messages = list(getattr(request, "messages", None) or [])
        remaining = self.max_steps - _count_model_steps(messages)
        if 0 < remaining <= SOFT_LAND_STEPS:
            request = self._with_reminder(request, SOFT_LAND_REMINDER)
        elif remaining <= 0:
            # 兜底：软着陆被忽略时给出最终通牒（下一跳 recursion_limit 才会硬断）。
            request = self._with_reminder(request, HARD_STOP_REMINDER)
        return request

    def wrap_model_call(self, request, handler):
        return handler(self._prepare(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._prepare(request))


DOOM_LOOP_THRESHOLD = 3
# 用户询问阈值（#347）：S >= block_at 且参数近似 → 交互前端走 HITL 询问（见
# _ask_available）；无询问通道的场景（headless/定时任务）走拦本次。
DOOM_BLOCK_AT = 4
# 拦「本次」阈值：S >= 4（即已连续 4 次失败）且本次参数与上次执行近似 -> 不执行本次调用。
DOOM_LOOP_JACCARD = 0.5
# 参数近似判定阈值（token 集 Jaccard）：>= 视为「同/近似参数」，< 视为实质变化（自动恢复）。
DOOM_PAUSE_AT = 8
# 同名同参被拦截/拒绝连击 C >= 8：活动目标由 goals 自动暂停（_goal_doom_pause_watch）。

#347 守卫降噪：原 DOOM_LOOP_GUIDANCE（S>=3 在失败结果尾部追加「禁止原样重试」）
# 已删除——软引导退出工具结果，达阈值改经 _notify_guard 在用户侧提示（模型侧零感知）。

DOOM_BLOCK_GUIDANCE = (
    "[harness 拦截本次] 该工具已连续 {n} 次以相同/近似参数失败，本次调用未执行。"
    "这是 harness 叫停，不是工具故障——工具层没有发生任何错误。"
    "拦截只针对本次，工具不会被永久锁定：一旦参数发生实质变化（换工具 / 换方法类别 / "
    "换入口；微调参数或引号不算），下一次调用会自动恢复执行。"
    "请先诊断根因（读报错信息、检查前置条件），换一种方法类别再试；"
    "仍无进展则停下向用户报告「已尝试清单 + 报错原文 + 卡点」。"
)

#347：HITL 询问被拒绝 → 明确标注用户叫停（不是伪造的工具错误）。
DOOM_USER_STOP = (
    "[用户叫停] 本次调用被用户拒绝执行——是用户叫停，不是工具故障，工具层没有发生错误。"
    "不要以相同/近似参数重试同一目标；若仍需推进，请换一种方法类别"
    "（换工具 / 换数据源 / 换入口），或停下向用户报告「已尝试清单 + 缺什么 + 卡点」听候指示。"
)

DOOM_BLOCK_ESCALATION = (
    "\n这是第 {b} 次被拦截——说明原方案已连续多轮失败。请不要再逐词微调参数，"
    "必须换方法类别（换工具 / 换数据源 / 换入口）；若已连续多方案仍失败，"
    "立即停下向用户报告「已尝试清单 + 报错原文 + 卡点」。"
)

DOOM_PAUSE_SIGNAL = (
    "\n[harness 暂停信号] 已连续 {n} 次同名同参调用被拦截。若当前有活动目标，"
    "harness 将自动暂停该目标（/goal resume 可续跑），避免弱模型空转烧预算；"
    "续跑前请先确认已换方法类别。"
)

TOOL_ERROR_GUIDANCE = (
    "\n\n[系统提示] 工具执行抛出了异常（不是正常错误返回）。"
    "把上面的报错当作数据：先诊断根因，再换一种合法方案；不要原样重试。"
)


def _tool_signature(request) -> tuple[str, str]:
    tool_call = getattr(request, "tool_call", None) or {}
    args = tool_call.get("args") or {}
    try:
        canonical = json.dumps(args, sort_keys=True, default=str)
    except (TypeError, ValueError):
        canonical = repr(args)
    return str(tool_call.get("name", "?")), canonical


class ToolErrorBoundaryMiddleware(AgentMiddleware):
    """工具异常兜底：任何工具抛出的异常都转为错误 ToolMessage（失败是数据）。

    框架的工具边界只保护部分校验路径（如 utils.validate_path）；backend 层
    抛出的异常（如越界路径 ValueError）会击穿工具函数直达 graph，把整轮
    对话炸死——模型连第三次尝试的机会都没有。本中间件保证：无论异常从
    哪一层冒出，模型收到的都是可读的错误数据 + 换方案引导。

    例外：GraphInterrupt 必须原样穿透——HITL 审批挂起不是工具错误。
    若被本边界吞掉，子代理的 pending 审批会在 wrap_tool_call 处静默转成
    error ToolMessage，主流永远看不到中断（#98 ① 的前提修复）。
    """

    @property
    def name(self) -> str:
        return "tool-error-boundary"

    def _to_error_message(self, request, exc: BaseException):
        from langchain_core.messages import ToolMessage

        tool_call = getattr(request, "tool_call", None) or {}
        content = (
            f"Error: {type(exc).__name__}: {exc}"
            f"{TOOL_ERROR_GUIDANCE}"
        )
        return ToolMessage(
            content=content,
            name=str(tool_call.get("name", "?")),
            tool_call_id=str(tool_call.get("id", "")),
            status="error",
        )

    def wrap_tool_call(self, request, handler):
        try:
            return handler(request)
        except GraphInterrupt:
            raise  # HITL 挂起必须穿透到外层 graph 边界（#98 ①）
        except Exception as exc:  # noqa: BLE001 — 工具边界：异常必须变成数据，不能逃逸
            return self._to_error_message(request, exc)

    async def awrap_tool_call(self, request, handler):
        try:
            return await handler(request)
        except GraphInterrupt:
            raise  # 同同步路径：HITL 挂起不吞（#98 ①）
        except Exception as exc:  # noqa: BLE001
            return self._to_error_message(request, exc)


def _doom_interrupt(payload: dict):
    """#347 doom HITL 询问的唯一 interrupt 入口（测试 monkeypatch seam）。

    首轮抛 GraphInterrupt（图暂停、interrupt 上浮到前端审批通道）；
    resume 后重入返回决策值（{"decisions": [{"type": ...}]}）。
    """
    from langgraph.types import interrupt

    return interrupt(payload)


class DoomLoopMiddleware(AgentMiddleware):
    """复读机防御（对标 opencode doom_loop）：同名/近似参数连续 N 次失败 -> 用户侧提示；
    达拦「本次」阈值后，交互前端走既有 HITL 审批询问用户，无询问通道的场景拦「本次」。

    原则「提示词是建议，代码才是边界」——但边界只锁「本次」调用，不锁工具本身。
    检测器保持愚蠢：参数 token 集（只取值；点号 id 作为一个 token；JSON 键不参与）
    做 Jaccard 相似度，三档处置（#347 起计数归 harness、纠偏归人、上下文只留真实信息）：
    - threshold（默认 3）：用户侧提示——连续 3 次失败经 _notify_guard 提示用户
      （不再往失败结果追加任何文本，模型侧零感知）；
    - block_at（默认 4）：第 5 次调用时若 S>=4 且参数与上次**执行**的调用近似
      （Jaccard >= DOOM_LOOP_JACCARD）：
      * 交互前端（permission_state 带 doom_hitl 标记 + 非 sched-* 线程 + 单调用批次）
        → interrupt() 走既有 HITL 审批通道询问「已同参连发 N 次，是否继续」；
        批准 → 放行本次并清零计数；拒绝 → 返回明确标注用户叫停的结果
        （不是伪造的工具错误）；
      * 其余场景（headless/evals/定时任务/多调用并行批次）→ 不执行工具、
        返回明确标注 harness 叫停的 error ToolMessage；
      下一次调用参数实质变化（与上次执行的参数明显不同、低于阈值）即自动恢复执行，
      工具不会被永久锁定；
    - 同名同参被拦截/拒绝连击 C >= DOOM_PAUSE_AT：消费方（goals.after_turn）
      对活动目标自动暂停，/goal resume 可续跑（算法不变，只换呈现）。

    多 interrupt 约束：同一并行批次多个调用同时达阈值时各自 interrupt 会在同一
    task 产生多个 pending interrupt，flat resume 契约无法稳定分派——故只在
    **单调用批次**（_batch_size == 1）走询问，多调用批次保持拦截路径
    （模型下次单调用即有询问机会）。

    失败判定有两类信号：
    - ToolMessage.status == "error"（工具层错误）；
    - execute 类工具的 exit code（deepagents execute 失败时 status 仍是
      success，退出码体现在内容尾部状态行
      "[Command failed with exit code N]" / "[Command succeeded with exit code 0]"）。

    作用域 = thread_id × 工具名；S/C/B 计数与「上次执行」基线按会话各自存储
    （全新实例 / 会话隔离，互不影响）。
    """

    _CMD_STATUS_RE = re.compile(r"\[Command (succeeded|failed) with exit code (\d+)\]")

    def __init__(
        self,
        threshold: int = DOOM_LOOP_THRESHOLD,
        block_at: int = DOOM_BLOCK_AT,
        jaccard: float = DOOM_LOOP_JACCARD,
        on_streak: Callable[[tuple[str, str], bool, str], None] | None = None,
        on_block: Callable[[tuple[str, str], str, int, bool], None] | None = None,
        on_call: Callable[[tuple[str, str], object, str, str], None] | None = None,
        permission_state: dict | None = None,
    ):
        super().__init__()
        self.threshold = max(2, int(threshold))
        self.block_at = max(self.threshold + 1, int(block_at))
        self.jaccard = float(jaccard)
        # 按 thread × 工具名：S=失败连击、C=同名同参连发计数（执行+拦截）、
        # B=本次拦截累计、L_canon/L_tokens=上次**执行**的调用参数（恢复判定基线）。
        self._state: dict[tuple[str, str], dict] = {}
        # #27: 可选连击回调 (signature, failed, thread_id)——仅观测路径触发
        # （只有工具实际执行过；拦截路径不触发 on_streak，无观测不算事件）；
        # best-effort：回调异常吞没（logging.warning），不扰动工具链。
        self._on_streak = on_streak
        # 拦截事件回调 (signature, thread_id, 连发计数 C, 是否严格同参)；
        # best-effort：异常吞没，不扰动工具链。
        self._on_block = on_block
        # #406: 工具调用观测回调 (signature, args, 结果指纹, thread_id)——每个
        # 实际执行的调用都触发（成功/失败；拦截路径不经过 _post 天然不触发，
        # 与 on_streak 同纪律）；best-effort：异常吞没，不扰动工具链。
        # 消费方（goals.py #406 无进展检测）自行判阈值/nudge/暂停，本层只观测。
        self._on_call = on_call
        # #347: 共享权限状态引用——doom_hitl 标记（交互前端登记）+ YOLO 判定。
        # 与 deny/plan middleware 共享同一 dict（agent 重建按引用续接）。
        self._permission_state = permission_state

    @property
    def name(self) -> str:
        return "doom-loop"

    @staticmethod
    def _is_failure(result) -> bool:
        if getattr(result, "status", None) == "error":
            return True
        content = getattr(result, "content", "")
        if not isinstance(content, str):
            return False
        matches = DoomLoopMiddleware._CMD_STATUS_RE.findall(content)
        if matches:
            cmd_status, code = matches[-1]
            return cmd_status == "failed" or code != "0"
        return False

    def _entry(self, tool: str, thread_id: str) -> dict:
        return self._state.setdefault(
            (tool, thread_id),
            {"S": 0, "C": 0, "B": 0, "L_canon": "", "L_tokens": frozenset()},
        )

    @staticmethod
    def _args_of(request) -> object:
        tool_call = getattr(request, "tool_call", None) or {}
        return tool_call.get("args") or {}

    def _hit(self, request):
        """doom 达阈值判定：S>=block_at 且参数近似上次执行 -> (tool, thread_id, st)，否则 None。"""
        tool, thread_id = _request_scope(request)
        st = self._entry(tool, thread_id)
        jacc = token_similarity(arg_tokens(self._args_of(request)), st["L_tokens"])
        if st["S"] >= self.block_at and jacc >= self.jaccard:
            return tool, thread_id, st
        return None

    def _ask_available(self, thread_id: str) -> bool:
        """#347: 达阈值询问能否走既有 HITL 通道。

        交互前端（TUI/CLI/GUI）在共享 permission_state 登记 doom_hitl 标记；
        headless/evals 自建 state 无标记、定时任务 sched-* 线程显式排除
        ——一律保持拦截路径（fail-safe，旧行为）。
        """
        from src.permissions import doom_hitl_enabled

        if not doom_hitl_enabled(self._permission_state):
            return False
        return not str(thread_id).startswith("sched-")

    @staticmethod
    def _batch_size(request) -> int:
        """当前并行批次的工具调用数；0 = 无法判定（fail-safe：不询问走拦截）。

        同一批次多个调用同时达阈值时各自 interrupt 会在同一 task 产生多个
        pending interrupt，flat resume 契约（{"decisions": [...]}）无法稳定
        分派——只在单调用批次询问，多调用批次保持拦截（见类 docstring）。
        """
        state = getattr(request, "state", None)
        if state is None and isinstance(request, dict):
            state = request.get("state")
        messages = state.get("messages") if isinstance(state, dict) else None
        if not messages:
            return 0
        for msg in reversed(messages):
            tool_calls = getattr(msg, "tool_calls", None)
            if tool_calls:
                return len(tool_calls)
        return 0

    def _block_path(self, request, st: dict):
        """拦「本次」（headless/定时任务/多调用批次）：B/C 计数 + on_block 外发 + 叫停消息。

        拦截只更新 B/C，**不更新 L_*（自动恢复以「上次执行的调用」为基准，
        而非被拦截的调用）。命中拦截返回 error ToolMessage。
        """
        sig = _tool_signature(request)
        exact = sig[1] == st["L_canon"] or not st["L_canon"]
        st["B"] += 1
        st["C"] = st["C"] + 1 if exact else 0
        self._emit_block(request, sig, st, exact)
        return self._block_message(request, st)

    def _ask_payload(self, request, tool: str, st: dict) -> dict:
        """HITL 询问 payload——action_requests 形状与 langchain HITL 中间件一致，
        三前端（TUI PermissionModal / CLI 审批 / GUI 审批卡）经
        collect_interrupt_decisions → ToolInvocation.from_action 零改动渲染；
        note 键（action 项级）携带 doom 上下文（「已同参连发 N 次」），
        from_action 读入 ToolInvocation.note，前端有注记通道即显示。"""
        tool_call = getattr(request, "tool_call", None) or {}
        return {
            "action_requests": [
                {
                    "name": tool,
                    "args": self._args_of(request),
                    "id": str(tool_call.get("id", "")),
                    "note": (
                        f"[守卫] {tool} 已同参连发 {st['S']} 次失败。"
                        "批准将放行本次并清零失败计数；拒绝则叫停本次调用。"
                    ),
                }
            ],
            "review_configs": [],
        }

    @staticmethod
    def _parse_decision(decision) -> tuple[str, dict | None]:
        """解析 resume 值 {"decisions": [{...}]} → (类型, 编辑后参数)。

        approve/edit（含参数）放行；reject 及一切无法识别形态 → 拒绝语义
        （fail-safe：不执行）。always_approve 在前端归一化为 approve。
        """
        if not isinstance(decision, dict):
            return "reject", None
        decisions = decision.get("decisions")
        if not isinstance(decisions, list) or not decisions:
            return "reject", None
        first = decisions[0]
        if not isinstance(first, dict):
            return "reject", None
        dtype = first.get("type")
        if dtype == "approve":
            return "approve", None
        if dtype == "edit":
            edited = first.get("edited_action") or {}
            args = edited.get("args")
            return "edit", args if isinstance(args, dict) else None
        return "reject", None

    def _ask_decision(self, request, tool: str, thread_id: str, st: dict) -> dict:
        """询问本体：YOLO 会话自动按批准（不弹问）；否则 interrupt 走 HITL 通道。"""
        from src.permissions import yolo_active

        if self._permission_state is not None and yolo_active(
            self._permission_state, thread_id
        ):
            return {"decisions": [{"type": "approve"}]}
        return _doom_interrupt(self._ask_payload(request, tool, st))

    def _prepare_approval(self, request, decision) -> bool:
        """解析 resume 决策并应用 edit 参数变更；True=放行，False=用户叫停。"""
        dtype, edited_args = self._parse_decision(decision)
        if dtype == "reject":
            return False
        if dtype == "edit" and edited_args is not None:
            # 编辑参数 = 实质变化：按新参数执行（新参数是新尝试）
            tool_call = getattr(request, "tool_call", None)
            if isinstance(tool_call, dict):
                tool_call["args"] = edited_args
        return True

    def _ask_and_resolve(self, request, handler, tool: str, thread_id: str, st: dict):
        """#347: 达阈值 → 既有 HITL 通道询问；批准放行+清零，拒绝=用户叫停标注。

        YOLO（本会话免审批）下询问属审批形态 → 自动按批准处理（不弹问）。
        """
        decision = self._ask_decision(request, tool, thread_id, st)
        if not self._prepare_approval(request, decision):
            return self._user_stop_message(request, tool, st)
        # 批准/编辑：放行本次并清零计数（AC：批准后工具正常执行且计数清零）；
        # 执行结果仍走 _post（成功再清零+刷基线；失败从 S=1 重新武装）。
        st["S"] = st["C"] = st["B"] = 0
        return self._post(request, handler(request))

    async def _ask_and_resolve_async(
        self, request, handler, tool: str, thread_id: str, st: dict
    ):
        """_ask_and_resolve 的异步版（仅 handler 执行方式不同，决策/计数逻辑同源）。"""
        decision = self._ask_decision(request, tool, thread_id, st)
        if not self._prepare_approval(request, decision):
            return self._user_stop_message(request, tool, st)
        st["S"] = st["C"] = st["B"] = 0
        return self._post(request, await handler(request))

    def _user_stop_message(self, request, tool: str, st: dict):
        """拒绝 = 用户叫停：明确标注「用户叫停，不是工具故障」（不冒充工具错误）。

        B/C 照拦本次路径增量 + on_block 外发——goal 自动暂停语义保留
        （用户反复拒绝 C>=8 同样暂停目标）。
        """
        from langchain_core.messages import ToolMessage

        tool_call = getattr(request, "tool_call", None) or {}
        sig = _tool_signature(request)
        exact = sig[1] == st["L_canon"] or not st["L_canon"]
        st["B"] += 1
        st["C"] = st["C"] + 1 if exact else 0
        self._emit_block(request, sig, st, exact)
        content = DOOM_USER_STOP
        if st["C"] >= DOOM_PAUSE_AT:
            content += DOOM_PAUSE_SIGNAL.format(n=st["C"])
        return ToolMessage(
            content=content,
            name=str(tool_call.get("name", "?")),
            tool_call_id=str(tool_call.get("id", "")),
            status="error",
        )

    def _block_message(self, request, st: dict):
        from langchain_core.messages import ToolMessage

        tool_call = getattr(request, "tool_call", None) or {}
        content = DOOM_BLOCK_GUIDANCE.format(n=st["S"])
        if st["B"] >= 2:
            content += DOOM_BLOCK_ESCALATION.format(b=st["B"])
        if st["C"] >= DOOM_PAUSE_AT:
            content += DOOM_PAUSE_SIGNAL.format(n=st["C"])
        return ToolMessage(
            content=content,
            name=str(tool_call.get("name", "?")),
            tool_call_id=str(tool_call.get("id", "")),
            status="error",
        )

    def _post(self, request, result):
        tool, thread_id = _request_scope(request)
        st = self._entry(tool, thread_id)
        sig = _tool_signature(request)
        canon = sig[1]
        tokens = arg_tokens(self._args_of(request))
        # #406: 每个实际执行的调用都外发观测（同源复用：_tool_signature 参数
        # 规范化 + result_fingerprint 结果指纹）；拦截路径不经过本函数天然不触发。
        self._emit_call(request, result, sig)
        if not self._is_failure(result):
            # 成功：全部计数清零，刷新「上次执行」基线。
            st["S"] = st["C"] = st["B"] = 0
            st["L_canon"], st["L_tokens"] = canon, tokens
            self._emit_streak(request, sig, False)
            return result
        # 失败：与上次执行近似则 S 累加，实质不同则重新武装（S=1）。
        j_prev = token_similarity(tokens, st["L_tokens"])
        st["S"] = st["S"] + 1 if j_prev >= self.jaccard else 1
        exact = canon == st["L_canon"] or not st["L_canon"]
        st["C"] = st["C"] + 1 if exact else 0
        st["B"] = 0
        st["L_canon"], st["L_tokens"] = canon, tokens
        self._emit_streak(request, sig, True)
        if st["S"] >= self.threshold:
            #347: 软引导退出工具结果——模型侧零感知，达阈值只提示用户。
            _notify_guard(
                f"[守卫] {tool} 已同参连发 {st['S']} 次失败；可提示模型换方法类别",
                thread_id,
            )
        return result

    def _emit_streak(self, request, sig: tuple[str, str], failed: bool) -> None:
        """#27: 观测路径连击事件外发（best-effort，异常吞没不扰动工具链）。"""
        if self._on_streak is None:
            return
        tid = _request_scope(request)[1]
        try:
            self._on_streak(sig, failed, tid)
        except Exception:  # noqa: BLE001 — 观测器故障不得影响执行
            logging.warning("doom-loop on_streak 回调异常（吞没）", exc_info=True)

    def _emit_block(self, request, sig: tuple[str, str], st: dict, exact: bool) -> None:
        """拦截事件外发（观测路径，best-effort，异常吞没不扰动工具链）。"""
        if self._on_block is None:
            return
        tid = _request_scope(request)[1]
        try:
            self._on_block(sig, tid, st["C"], exact)
        except Exception:  # noqa: BLE001 — 观测器故障不得影响执行
            logging.warning("doom-loop on_block 回调异常（吞没）", exc_info=True)

    def _emit_call(self, request, result, sig: tuple[str, str]) -> None:
        """#406: 工具调用观测外发（(signature, args, 结果指纹, thread_id)）。

        每个实际执行的调用触发一次（成功/失败都算；拦截路径不经过 _post 天然
        不触发——该路径已由 #66 doom-pause 观测面覆盖）。best-effort：异常吞没。
        消费方（goals.py 无进展检测）自行判阈值/nudge/暂停，本层只观测。
        """
        if self._on_call is None:
            return
        try:
            thread_id = _request_scope(request)[1]
            args = self._args_of(request)
            fp = result_fingerprint(getattr(result, "content", ""))
            self._on_call(sig, args, fp, thread_id)
        except Exception:  # noqa: BLE001 — 观测器故障不得影响执行
            logging.warning("doom-loop on_call 回调异常（吞没）", exc_info=True)

    def wrap_tool_call(self, request, handler):
        hit = self._hit(request)
        if hit is None:
            return self._post(request, handler(request))
        tool, thread_id, st = hit
        if self._ask_available(thread_id) and self._batch_size(request) == 1:
            return self._ask_and_resolve(request, handler, tool, thread_id, st)
        return self._block_path(request, st)

    async def awrap_tool_call(self, request, handler):
        hit = self._hit(request)
        if hit is None:
            return self._post(request, await handler(request))
        tool, thread_id, st = hit
        if self._ask_available(thread_id) and self._batch_size(request) == 1:
            return await self._ask_and_resolve_async(request, handler, tool, thread_id, st)
        return self._block_path(request, st)

    def reset(self) -> None:
        self._state.clear()


# ---------------------------------------------------------------------------
# 守卫用户侧通知（#347 守卫降噪：计数归 harness、纠偏归人、上下文只留真实信息）
# ---------------------------------------------------------------------------

_guard_notifiers: list[Callable[[str, str], None]] = []
# 登记制用户侧通知器 (message, thread_id)：TUI 在 on_mount 登记 toast 通道
# （call_from_thread → app.notify），on_unmount 注销；未登记 = 只打日志
# （CLI/headless 现状——issue #347 允许「找不到现成通道就先只打日志」）。
# 模型侧零感知：Stagnation/NoProgress 达阈值不再往工具结果追加任何文本。


def register_guard_notifier(fn: Callable[[str, str], None]) -> None:
    """登记守卫用户侧通知器（幂等：同一函数重复登记只保留一份）。"""
    if fn not in _guard_notifiers:
        _guard_notifiers.append(fn)


def unregister_guard_notifier(fn: Callable[[str, str], None]) -> None:
    """注销守卫用户侧通知器（未登记 = no-op）。"""
    try:
        _guard_notifiers.remove(fn)
    except ValueError:
        pass


def _notify_guard(message: str, thread_id: str) -> None:
    """守卫达阈值的用户侧提示（#347）：日志恒打 + 已登记通知器 best-effort。

    通知器异常吞没（通知故障不得影响工具链）；thread_id 供前端按会话过滤/标注。
    """
    logging.info("[guard] %s（thread=%s）", message, thread_id)
    for fn in list(_guard_notifiers):
        try:
            fn(message, thread_id)
        except Exception:  # 通知器故障不得影响工具链
            logging.warning("guard notifier 异常（吞没）", exc_info=True)


STAGNATION_WINDOW = 6
STAGNATION_SOFT = 4
# 软引导阈值：同一工具近似参数调用连续累积 N 次，第 N 次起在 TUI 侧提示用户
# （#347：提醒退出工具结果，模型侧零感知）；不拦截（对标 codex：不限制合法
# 调用频率），只提示正在原地打转。
STAGNATION_JACCARD = 0.5
# 参数近似判定阈值（token 集 Jaccard）：>= 视为「近似参数」（累加），< 视为实质不同（立即清零）。


_ASCII_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
# 点号 id（模块路径 / 包名 / URL 段）整体保留为单个 token，避免拆碎后误判「近似」。
_DOTTED_ID_RE = re.compile(r"[a-z0-9]+(?:\.[a-z0-9]+)+")


def _value_texts(args: object) -> list[str]:
    """提取参数「值」的文本（JSON 键名不参与；None 跳过；标量转小写字符串）。"""
    texts: list[str] = []
    if isinstance(args, dict):
        for value in args.values():
            texts.extend(_value_texts(value))
    elif isinstance(args, (list, tuple, set)):
        for item in args:
            texts.extend(_value_texts(item))
    elif args is None:
        pass
    elif isinstance(args, str):
        texts.append(args.lower())
    else:
        texts.append(str(args).lower())
    return texts


def arg_tokens(args: object) -> frozenset[str]:
    """把工具参数「值」规范化成 token 集（纯 stdlib；CJK 用双字）。

    用于「近似重复」的 Jaccard 相似度：只取参数值分词（JSON 键名不参与——
    旧实现 json.dumps 整表连键名一起分词，{'a':1} 与 {'b':1} 会因键名差异
    误判不近似）；点号 id（如 my.tool.sub）作为整体 token；ASCII 其余保留
    [a-z0-9]{2,}（避免单数字/符号误判）；CJK 取连续段的字符双字（「长春」
    相邻 -> ["长春"]，单个 CJK 段贡献该字符本身）。None/空 -> frozenset()。
    """
    if args is None:
        return frozenset()
    text = "\n".join(_value_texts(args))
    if not text.strip():
        return frozenset()
    masked = _DOTTED_ID_RE.sub(" ", text)
    tokens: list[str] = _DOTTED_ID_RE.findall(text)
    tokens.extend(_ASCII_TOKEN_RE.findall(masked))
    for run in _CJK_RUN_RE.findall(masked):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    return frozenset(tokens)


def token_similarity(a: frozenset[str], b: frozenset[str]) -> float:
    """Jaccard 相似度：交/并。双空 -> 1.0，一空 -> 0.0。"""
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _request_scope(request) -> tuple[str, str]:
    """返回 (工具名, thread 作用域)。scope 防御式取 thread_id，缺省 "default"。

    支持两种 request 形态：对象属性 (.state) 与 dict (["state"])；
    测试用的无 state 假 request 落入 "default" 作用域。
    """
    tool_call = getattr(request, "tool_call", None) or {}
    state = getattr(request, "state", None)
    if state is None and isinstance(request, dict):
        state = request.get("state")
    thread_id = "default"
    if isinstance(state, dict):
        configurable = state.get("configurable")
        if isinstance(configurable, dict):
            thread_id = str(configurable.get("thread_id") or "default")
    return str(tool_call.get("name", "?")), thread_id


class StagnationGuardMiddleware(AgentMiddleware):
    """停滞防御（doom-loop 的泛化）：同一工具以高度相似参数成功 N 次连发 -> 用户侧提示；不拦截。

    补 DoomLoopMiddleware 的盲区：DoomLoop 只抓「失败连击」；
    「调用全成功 + 参数每次加一个词」（逐词堆砌式搜索）才是烧穿步数预算的常见
    现实病灶——检测器必须认「成功但不前进」。检测器保持愚蠢：参数 token 集
    （只取值；点号 id 作为一个 token；JSON 键不参与；ASCII 字母数字 + CJK 双字）
    做 Jaccard，滑窗 STAGNATION_WINDOW、阈值 STAGNATION_JACCARD；
    不拦截（对标 codex：不限制合法调用频率）——工具永远执行。
    #347 守卫降噪：第 STAGNATION_SOFT（4）次起不再往工具结果追加软引导文本
    （模型侧零感知），改为经 _notify_guard 在用户侧提示（TUI toast / 日志）。
    作用域 = thread_id，各会话独立计数；不同工具独立计数；
    参数显著不同（相似度 < 阈值）立即清零 streak，合法批量工作 / fan-out 不误伤。
    实例有状态，不共享（每个 agent 各自构造）。
    """

    def __init__(
        self,
        window: int = STAGNATION_WINDOW,
        soft: int = STAGNATION_SOFT,
        jaccard: float = STAGNATION_JACCARD,
    ):
        super().__init__()
        self.window = max(2, int(window))
        self.soft = max(2, int(soft))
        self.jaccard = float(jaccard)
        self._windows: dict[str, dict[str, deque[frozenset[str]]]] = {}
        self._streaks: dict[str, dict[str, int]] = {}

    @property
    def name(self) -> str:
        return "stagnation-guard"

    def _near(self, scope: str, tool: str, tokens: frozenset[str]) -> int:
        """tokens 与最近 window 内任一调用是否近似；更新并返回 streak。

        近似 -> +1（累加）；显著不同 -> 0（清零重武装）。
        """
        window = self._windows.setdefault(scope, {}).setdefault(
            tool, deque(maxlen=self.window)
        )
        streaks = self._streaks.setdefault(scope, {})
        near = any(token_similarity(tokens, w) >= self.jaccard for w in window)
        streak = streaks.get(tool, 0) + 1 if near else 0
        streaks[tool] = streak
        return streak

    def _record(self, scope: str, tool: str, tokens: frozenset[str]) -> None:
        self._windows.setdefault(scope, {}).setdefault(
            tool, deque(maxlen=self.window)
        ).append(tokens)

    def _pre_check(self, request) -> tuple[str, str, frozenset[str], int]:
        tool, scope = _request_scope(request)
        args = (getattr(request, "tool_call", None) or {}).get("args") or {}
        tokens = arg_tokens(args)
        streak = self._near(scope, tool, tokens)
        return tool, scope, tokens, streak

    def _post(self, request, tool, scope, tokens, streak, result):
        self._record(scope, tool, tokens)
        if streak >= self.soft:
            #347: 软引导退出工具结果——模型侧零感知，达阈值只提示用户。
            _notify_guard(
                f"[守卫] {tool} 已近似连发 {streak} 次；"
                "可提示模型换方法类别或直接用已有信息作答",
                scope,
            )
        return result

    def wrap_tool_call(self, request, handler):
        tool, scope, tokens, streak = self._pre_check(request)
        return self._post(request, tool, scope, tokens, streak, handler(request))

    async def awrap_tool_call(self, request, handler):
        tool, scope, tokens, streak = self._pre_check(request)
        return self._post(request, tool, scope, tokens, streak, await handler(request))

    def reset(self) -> None:
        self._windows.clear()
        self._streaks.clear()


# ---------------------------------------------------------------------------
# 无进展守卫（执行韧性四期，结果级检测）
# ---------------------------------------------------------------------------

NO_PROGRESS_SOFT = 10
# 软引导阈值：同一工具结果连续 N 次未带来新信息，第 N 次起在 TUI 侧提示用户
# （#347：提醒退出工具结果，模型侧零感知）；不拦截（对标 codex：不限制合法
# 调用频率）——连到 10 次只提醒，工具永远执行。
NO_PROGRESS_NO_OUTPUT = "<no output>"


def result_fingerprint(content: object) -> str:
    """工具结果内容指纹（纯函数）：相同内容 -> 相同指纹。

    str 原样参与哈希，非 str 用 repr；sha1 足以去重（非安全用途）。
    """
    text = content if isinstance(content, str) else repr(content)
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()


def is_no_progress(prev_fp: str | None, fp: str, content: object) -> bool:
    """判定本次工具调用是否未带来新信息（纯函数，恰好三条）。

    a) 结果指纹与前次相同（内容无变化）；
    b) str 空/纯空白（execute 空输出，cmd 多行截断的典型症状）；
    c) 含 "<no output>" 占位（shell_backend 空输出标记）。
    其余 = 有进展。
    """
    if prev_fp is not None and fp == prev_fp:
        return True
    if isinstance(content, str) and not content.strip():
        return True
    if isinstance(content, str) and NO_PROGRESS_NO_OUTPUT in content:
        return True
    return False

class NoProgressGuardMiddleware(AgentMiddleware):
    """无进展守卫（结果级，执行韧性四期）：连续 10 次结果无新信息 -> 用户侧提示；不拦截。

    补 DoomLoop / Stagnation 的盲区：二者看「参数」（精确重复 / 近似重复），
    不看「结果」——同一类命令靠微调参数连续成功、或 cmd 多行截断的
    空输出（exit 0 + <no output>，甚至不算失败）都能穿过参数级检测器。
    检测器保持愚蠢：结果内容指纹 + 空输出标记；
    不拦截（对标 codex：不限制合法调用频率）——工具永远执行。
    #347 守卫降噪：第 NO_PROGRESS_SOFT（10）次起不再往工具结果追加提醒文本
    （模型侧零感知），改为经 _notify_guard 在用户侧提示（TUI toast / 日志）。
    作用域 = thread_id × 工具名（各会话 / 各工具独立计数）；有进展立即清零 streak，
    合法批量工作（每次结果不同的 grep / 翻页类调用）不误伤。
    实例有状态，不共享（每个 agent 各自构造）；见 AGENTS.md 执行韧性四期。
    """

    def __init__(self, soft: int = NO_PROGRESS_SOFT):
        super().__init__()
        self.soft = max(2, int(soft))
        self._streaks: dict[str, dict[str, int]] = {}
        self._last_fp: dict[str, dict[str, str]] = {}

    @property
    def name(self) -> str:
        return "no-progress-guard"

    def _post(self, request, tool: str, scope: str, result):
        content = getattr(result, "content", "")
        fp = result_fingerprint(content)
        prev = self._last_fp.get(scope, {}).get(tool)
        # 永远存「原始内容」指纹（#347 起结果不再被追加文本，天然不污染比对）。
        self._last_fp.setdefault(scope, {})[tool] = fp
        streaks = self._streaks.setdefault(scope, {})
        if is_no_progress(prev, fp, content):
            streak = streaks.get(tool, 0) + 1
            streaks[tool] = streak
            if streak >= self.soft:
                #347: 提醒退出工具结果——模型侧零感知，达阈值只提示用户。
                _notify_guard(
                    f"[守卫] {tool} 的结果已连续 {streak} 次未带来新信息；"
                    "可提示模型换方法类别或直接用已有信息作答",
                    scope,
                )
        else:
            streaks[tool] = 0
        return result

    def _pre_check(self, request) -> tuple[str, str]:
        tool, scope = _request_scope(request)
        return tool, scope

    def wrap_tool_call(self, request, handler):
        tool, scope = self._pre_check(request)
        result = handler(request)
        return self._post(request, tool, scope, result)

    async def awrap_tool_call(self, request, handler):
        tool, scope = self._pre_check(request)
        result = await handler(request)
        return self._post(request, tool, scope, result)

    def reset(self) -> None:
        self._streaks.clear()
        self._last_fp.clear()

# ---------------------------------------------------------------------------
# #144 P0 护栏套件 模块 A：工具结果尺寸护栏（ToolResultGuardMiddleware）
#
# 背景事故：模型 read_file 整读 229MB PPTX -> 305MB base64 单条 ToolMessage ->
# checkpoint 库膨胀 252GB。两级防御：
#   L1 预拦截：read_file 目标 > block_mb 的二进制文件不执行，返回错误数据 +
#      换方案引导（execute 抽大纲落盘小 .md 再读）；文本文件与不可解析路径放行。
#   L2 截断：任何工具结果 payload > limit_kb 时，全文先落盘
#      .jarvis/tool-output/（#348，与 execute 超限同目录同命名），结果替换为
#      头 4KB + 标记（含原始字节数 + 落盘路径）+ 尾 8KB 的字符串内容（字节安全
#      切分），正常结果零改动零开销。
# 无状态 -> 一份实例共享主代理 + 全部子代理（media_guard 同款纪律）。
# ---------------------------------------------------------------------------

TOOL_RESULT_HEAD_BYTES = 4096
TOOL_RESULT_TAIL_BYTES = 8192

TOOL_RESULT_GUARD_MARKER = (
    "\n[#144 工具结果护栏：原始结果 {n} 字节 > 限额 {limit_kb}KB，仅保留头 4KB + 尾 8KB；"
    "{dump_note}]\n"
)

# 已知二进制后缀（L1 判定；已知文本后缀永不阻断；未知后缀首 8KB 嗅探 NUL 字节）
_BINARY_EXTS = frozenset({
    ".pptx", ".ppt", ".pptm", ".docx", ".doc", ".docm",
    ".xlsx", ".xls", ".xlsm", ".xltx",
    ".pdf", ".epub",
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tiff", ".tif", ".webp", ".ico",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".msi",
    ".exe", ".dll", ".pyd", ".so", ".dylib", ".o", ".a", ".obj", ".lib", ".class",
    ".bin", ".dat", ".nib", ".asar",
    ".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v",
    ".mp3", ".wav", ".flac", ".aac", ".ogg", ".m4a",
    ".wasm", ".jar",
    ".db", ".sqlite", ".sqlite3", ".parquet", ".npy", ".npz", ".h5", ".hdf5",
    ".apk",
})

_TEXT_EXTS = frozenset({
    ".md", ".txt", ".log", ".json", ".jsonl", ".csv", ".tsv",
    ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".html", ".htm", ".css", ".xml", ".svg",
    ".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf", ".properties",
    ".rst", ".adoc", ".tex", ".ipynb", ".sql", ".sh", ".bat", ".cmd", ".ps1",
    ".c", ".h", ".cpp", ".cc", ".hpp", ".cs", ".go", ".rs", ".rb", ".java",
    ".kt", ".swift", ".lua", ".php", ".scala", ".proto",
})

_SNIFF_CHUNK = 8192


def _result_payload_bytes(content: object) -> int:
    """工具结果内容的 payload 字节数（str = utf-8；blocks/dict = JSON 编码长度）。"""
    if isinstance(content, str):
        return len(content.encode("utf-8"))
    if isinstance(content, (list, dict)):
        try:
            return len(json.dumps(content, ensure_ascii=False, default=str).encode("utf-8"))
        except (TypeError, ValueError):
            return len(repr(content).encode("utf-8"))
    return 0


def _utf8_head(s: str, n: int) -> str:
    """前 n 字节的字节安全切分（不截断半个多字节字符）。"""
    return s.encode("utf-8")[:n].decode("utf-8", "ignore")


def _utf8_tail(s: str, n: int) -> str:
    return s.encode("utf-8")[-n:].decode("utf-8", "ignore")


def _is_binary_file(path) -> bool:
    """已知文本后缀 -> 否；已知二进制后缀 -> 是；未知 -> 首 8KB 嗅探 NUL 字节。"""
    ext = str(getattr(path, "suffix", "")).lower()
    if ext in _TEXT_EXTS:
        return False
    if ext in _BINARY_EXTS:
        return True
    try:
        with open(path, "rb") as f:
            return b"\x00" in f.read(_SNIFF_CHUNK)
    except OSError:
        return False


class ToolResultGuardMiddleware(AgentMiddleware):
    """工具结果尺寸护栏（#144 模块 A，"提示词是建议，代码才是边界"）。

    L1（wrap_tool_call 预检）：read_file 目标文件 > block_mb MB 且为二进制 ->
    不执行 handler，直接返回 error ToolMessage + 抽大纲引导；文本文件（后缀表）
    与路径不可解析（虚拟前缀映射失败等）放行——L2 兜底。
    L2（handler 之后）：任何工具结果 payload > limit_kb KB -> 全文先落盘
    dump_dir（#348，.jarvis/tool-output/，与 execute 超限同目录同命名；
    dump_dir=None 或落盘失败时标记行降级不含路径），内容替换为
    头 4KB + 护栏标记（含原始字节数 + 落盘路径）+ 尾 8KB 的字符串
    （字节安全切分）；未超限结果按原对象返回（零开销）。
    阈值可经 jarvis.json execution.tool_result_limit_kb /
    execution.read_file_block_above_mb 覆盖。无状态，实例可共享。
    """

    def __init__(
        self,
        limit_kb: int = 64,
        block_mb: int = 10,
        path_roots: tuple[str, ...] = (),
        virtual_roots: dict[str, str] | None = None,
        dump_dir: str | None = None,
    ):
        super().__init__()
        self.limit_kb = max(1, int(limit_kb))
        self.block_mb = max(1, int(block_mb))
        self.path_roots = [str(r) for r in path_roots]
        self.virtual_roots = dict(virtual_roots or {})
        # #348：L2 截断前全文落盘目录（None = 不落盘，标记行降级）。
        self.dump_dir = str(dump_dir) if dump_dir else None

    @property
    def name(self) -> str:
        return "tool-result-guard"

    # ---- L1：read_file 大二进制预拦截 ------------------------------------------------

    def _resolve_candidates(self, raw_path: str) -> list:
        """虚拟前缀（最长匹配优先）-> 绝对路径 -> 各 path_root 相对解析。"""
        from pathlib import Path

        best_prefix = ""
        for prefix in self.virtual_roots:
            if raw_path.startswith(prefix) and len(prefix) > len(best_prefix):
                best_prefix = prefix
        if best_prefix:
            return [Path(self.virtual_roots[best_prefix]) / raw_path[len(best_prefix):]]
        p = Path(raw_path)
        if p.is_absolute():
            return [p]
        return [Path(root) / raw_path for root in self.path_roots]

    def _pre_block(self, request):
        """命中 L1 -> 返回 error ToolMessage；否则 None（放行，L2 仍兜底）。"""
        tool_call = getattr(request, "tool_call", None) or {}
        if tool_call.get("name") != "read_file":
            return None
        args = tool_call.get("args") or {}
        raw = args.get("file_path")
        if not isinstance(raw, str) or not raw:
            return None
        for cand in self._resolve_candidates(raw):
            if not cand.exists():
                continue
            try:
                size = cand.stat().st_size
            except OSError:
                return None
            if size > self.block_mb * 1024 * 1024 and _is_binary_file(cand):
                return self._block_message(tool_call, raw, size)
            return None  # 文本文件 / 未超限 / 已定位到具体文件 -> 不拦
        return None  # 不可解析 -> 放行，交给 L2 兜底

    def _block_message(self, tool_call: dict, raw_path: str, size: int):
        from langchain_core.messages import ToolMessage

        mb = max(1, int(size // (1024 * 1024)))
        content = (
            f"Error: read_file 预拦截：{raw_path} 约 {mb}MB > 限额 {self.block_mb}MB，"
            f"且为二进制文件——整读会产出巨型 base64 块撑爆 checkpoint 库，本次调用未执行。"
            f"请换方法：1) 用 execute 运行脚本抽取结构/大纲（如 PPTX 用 python zipfile 读 "
            f"ppt/slides/slideN.xml 取每页标题与要点；docx 读 word/document.xml；xlsx 读 "
            f"xl/sharedStrings.xml）；2) write_file 把结果写成 <100KB 的 .md；"
            f"3) read_file 该 .md。"
            f"（阈值可经 jarvis.json execution.read_file_block_above_mb 调整）"
        )
        return ToolMessage(
            content=content,
            name=str(tool_call.get("name", "read_file")),
            tool_call_id=str(tool_call.get("id", "")),
            status="error",
        )

    # ---- L2：结果 payload 截断 -------------------------------------------------------

    def _truncate(self, result):
        content = getattr(result, "content", None)
        if content is None or not hasattr(result, "model_copy"):
            return result
        payload = _result_payload_bytes(content)
        limit = self.limit_kb * 1024
        if payload <= limit:
            return result
        s = (
            content
            if isinstance(content, str)
            else json.dumps(content, ensure_ascii=False, default=str)
        )
        # #348：截断前全文落盘（目录/命名与 execute 超限一致），标记行带路径；
        # 落盘失败降级为不含路径——绝不因落盘问题中断工具主流程。
        dump_note = "未配置落盘目录，仅头尾可用"
        if self.dump_dir is not None:
            tool_name = str(getattr(result, "name", "") or "tool")
            dump_path = dump_tool_output(self.dump_dir, tool_name, s)
            dump_note = (
                f"完整内容已落盘：{dump_path}——用 read_file 按需读（offset/limit 分页）"
                if dump_path is not None
                else "落盘失败（目录不可写），仅头尾可用"
            )
        truncated = (
            _utf8_head(s, TOOL_RESULT_HEAD_BYTES)
            + TOOL_RESULT_GUARD_MARKER.format(
                n=payload, limit_kb=self.limit_kb, dump_note=dump_note
            )
            + _utf8_tail(s, TOOL_RESULT_TAIL_BYTES)
        )
        return result.model_copy(update={"content": truncated})

    def wrap_tool_call(self, request, handler):
        blocked = self._pre_block(request)
        if blocked is not None:
            return blocked
        result = handler(request)
        return self._truncate(result)

    async def awrap_tool_call(self, request, handler):
        blocked = self._pre_block(request)
        if blocked is not None:
            return blocked
        result = await handler(request)
        return self._truncate(result)

