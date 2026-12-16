"""ScriptedEvalModel：确定性脚本模型（零网络零密钥，CI 安全）。

评估基线的核心：模型行为由 ``resolver(messages, step)`` 完全决定——
返回 ``{"tool_calls": [...]}`` 或 ``{"final": "文本"}``。step 定义为
「最近一条 HumanMessage 之后、带 tool_calls 的 AIMessage 条数」（0 起），
超界时钳制到最后一档，保证 HITL resume / checkpoint 重放时脚本可重放。

每条 AIMessage 携带固定 usage_metadata（input 100 / output 20），
``_usage_delta`` 口径下每模型调用 token = 120，报告数字可精确复现。

流式契约（langchain_core v2 协议桥）：``_stream`` 必须产出
``ChatGenerationChunk`` 且其 message 为 ``AIMessageChunk``——v2 兼容桥
``chunks_to_events`` 会静默跳过非 ``AIMessageChunk`` 的消息，导致
``RuntimeError: v2 stream finished without producing a message``。
"""

from __future__ import annotations

from typing import Any, Iterator, Sequence

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult

# 固定 token 口径：_usage_delta = input - cached + output = 100 + 20 = 120 / 次。
FIXED_USAGE_METADATA: dict[str, Any] = {
    "input_tokens": 100,
    "output_tokens": 20,
    "total_tokens": 120,
}


def linear_script(steps: list[dict]) -> Any:
    """把逐档脚本包装成 resolver：step k 用 steps[k]（超界钳制到最后一档）。"""

    def resolver(messages: Sequence[BaseMessage], step: int) -> dict:
        return steps[min(step, len(steps) - 1)]

    return resolver


def current_step(messages: Sequence[BaseMessage]) -> int:
    """最近一条 HumanMessage 之后带 tool_calls 的 AIMessage 数（0 起）。"""
    last_human = -1
    for i, m in enumerate(messages):
        if m.type == "human":
            last_human = i
    step = 0
    for m in messages[last_human + 1 :]:
        if m.type == "ai" and getattr(m, "tool_calls", None):
            step += 1
    return step


class ScriptedEvalModel(BaseChatModel):
    """确定性脚本模型。bind_tools 返回自身（脚本不读工具清单，只按名调用）。"""

    resolver: Any

    def __init__(self, resolver: Any) -> None:
        super().__init__(resolver=resolver)  # type: ignore[call-arg]

    @property
    def _llm_type(self) -> str:
        return "scripted-eval-model"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> "ScriptedEvalModel":
        # 脚本按工具名调用；工具定义只影响真实模型的 tool_calls 形状，这里原样返回。
        return self

    def _make_response(self, messages: list[BaseMessage]) -> AIMessage:
        step = current_step(messages)
        spec = self.resolver(messages, step)
        spec = spec or {}
        if "final" in spec:
            return AIMessage(content=str(spec["final"]), usage_metadata=dict(FIXED_USAGE_METADATA))
        raw_calls = spec.get("tool_calls", [])
        tool_calls = [
            {
                "name": str(c["name"]),
                "args": dict(c.get("args", {})),
                "id": str(c.get("id", f"call_eval_{step}_{idx}")),
                "type": "tool_call",
            }
            for idx, c in enumerate(raw_calls)
        ]
        msg = AIMessage(
            content=str(spec.get("content", "")),
            tool_calls=tool_calls,
            usage_metadata=dict(FIXED_USAGE_METADATA),
        )
        return msg

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: Sequence[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        msg = self._make_response(messages)
        return ChatResult(generations=[ChatGeneration(message=msg)])

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: Sequence[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        # 单块产出完整消息（含 tool_calls 与 usage_metadata），聚合语义与 _generate 一致。
        # v2 协议桥要求 message 为 AIMessageChunk，否则事件流为空 → RuntimeError。
        msg = self._make_response(messages)
        chunk_msg = AIMessageChunk(
            content=msg.content,
            tool_calls=list(msg.tool_calls),
            usage_metadata=msg.usage_metadata,
            response_metadata=dict(msg.response_metadata or {}),
            id=msg.id,
        )
        yield ChatGenerationChunk(message=chunk_msg)

    @property
    def _identifying_params(self) -> dict:
        return {"type": "scripted-eval-model"}