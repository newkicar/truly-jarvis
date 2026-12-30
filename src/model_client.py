"""Jarvis 自有 ChatOpenAI 子类：reasoning 捕获与回传（Issue #343）。

背景：OpenAI 兼容网关以非标准字段 ``reasoning_content`` 返回模型推理内容
（MiMo / DeepSeek / Qwen / Kimi 等推理模型要求工具调用轮次原样回传，
interleaved thinking）。``langchain_openai.ChatOpenAI`` 只对官方 OpenAI API
规格——该字段 not extracted or preserved（上游源码文件头自述）——推理内容
每步被丢弃，模型每次工具调用后失忆，思路漂移。

只覆写三个点（1.6.0 实测；``_convert_dict_to_message`` /
``_convert_delta_to_message_chunk`` 在该版本是模块级函数无法按方法覆写，
故取能拿到原始 dict 的最窄**方法**入口，选择理由见交付报告）：

- ``_create_chat_result``（非流式）：响应 dict / openai.BaseModel →
  ``_generate`` / ``_agenerate`` / response_format 终包三条路径的唯一汇合点；
  把 choices[i].message 的 ``reasoning_content``（及 ``reasoning`` 若为字符串）
  写回对应 generation 消息的 ``additional_kwargs["reasoning_content"]``
  （choices 与 generations 同循环 1:1 生成，此处按下标对应是构造性安全的）。
- ``_convert_chunk_to_generation_chunk``（流式）：``_stream`` 与 ``_astream``
  每 chunk 的公共转换点（比分别覆写两个流循环更窄）；把 delta 的 reasoning
  片段写入 chunk 消息 ``additional_kwargs``——langchain-core ``merge_dicts``
  对字符串值做 ``+=`` 拼接，chunk ``+`` 合并后完整保留。
- ``_get_request_payload``（发送）：把历史 AIMessage 的
  ``additional_kwargs["reasoning_content"]`` 写回 payload 对应 assistant 消息
  的 ``reasoning_content`` 字段。匹配按 tool_call id 优先、内容次之（payload
  可能合并 system / 条数变化，禁止下标硬对）；匹配不到跳过 + debug 日志，
  注入整体异常也只告警不中断请求（fail-open：回传是增强，不是必经路径）。

捕获侧恒开（对展示层只多不少：streaming/commands 读
``additional_kwargs["reasoning_content"]`` 的路径不变）；回传侧由
``reasoning_passthrough`` 开关控制（``Config.reasoning_passthrough`` ←
jarvis.json ``model.reasoning_passthrough``，缺省 True；false = 给不支持该
字段的网关留逃生门，只关回传、不关捕获）。

Issue #344 增补（模型参数适配）：``JarvisChatOpenAI`` 兼管 ``reasoning_effort``
的 **400 自愈**——部分网关不支持该参数会直接 400；四条请求路径
（``_generate`` / ``_agenerate`` / ``_stream`` / ``_astream``）捕获指向该参数的
``openai.BadRequestError``（含 langchain 包装的 ``OpenAIInvalidRequestError``，
为其子类）后去掉参数重试**一次** + warning（去掉 = 置 ``reasoning_effort=None``，
payload 此后不再携带该参数，天然无循环；/model 显式档位会重新挂上，再拒再去）。
"""
from __future__ import annotations

import logging
from typing import Any

import openai
from langchain_core.messages import AIMessage, BaseMessage
from langchain_openai import ChatOpenAI

logger = logging.getLogger(__name__)

REASONING_KEY = "reasoning_content"

# #344: 网关拒绝 reasoning_effort 的 400 错误信息标记（小写子串匹配）。
# chat-completions 形态通常原样带字段名；Responses API 形态可能带
# reasoning.effort / reasoning effort 变体。宁可漏判（错误原样上抛）不可
# 误判（无关 400 被静默重试）。
_EFFORT_REJECT_MARKERS = ("reasoning_effort", "reasoning effort", "reasoning.effort")


def _is_reasoning_effort_rejection(exc: BaseException) -> bool:
    """400 错误信息是否指向 reasoning_effort 参数（网关不支持该参数）。"""
    msg = str(exc).lower()
    return any(marker in msg for marker in _EFFORT_REJECT_MARKERS)


def _extract_reasoning_text(container: Any) -> str:
    """dict 容器 → reasoning 文本：``reasoning_content`` 优先，``reasoning``
    仅当为字符串时采纳（dict 形态是 Responses 风格 summary，展示层另有读取
    路径，不在此捕获）。非 dict / 均缺失 / 空串 → ""。"""
    if not isinstance(container, dict):
        return ""
    rc = container.get("reasoning_content")
    if isinstance(rc, str) and rc:
        return rc
    r = container.get("reasoning")
    if isinstance(r, str) and r:
        return r
    return ""


def _response_choices(response: Any) -> list:
    """响应（dict 或 openai.BaseModel）→ choices 列表；不可读 → []。

    openai SDK BaseModel 配置 extra="allow"（3.31.0 实测），非标准字段
    ``reasoning_content`` 经 model_dump 保留。
    """
    try:
        if isinstance(response, dict):
            raw = response.get("choices")
        else:
            dump = getattr(response, "model_dump", None)
            if not callable(dump):
                return []
            raw = dump(warnings=False).get("choices")
    except Exception as exc:  # noqa: BLE001 - 捕获是增强路径，任何异常不中断主流程
        logger.debug("reasoning 捕获：响应 choices 不可读（%s）", exc)
        return []
    return raw if isinstance(raw, list) else []


def _chunk_delta(chunk: Any) -> Any:
    """流式 chunk dict → 首个 choice 的 delta（镜像上游 choices 取法，含
    beta stream 的 ``chunk.chunk.choices`` 形态）；不可读 → None。"""
    if not isinstance(chunk, dict):
        return None
    choices = chunk.get("choices") or (chunk.get("chunk") or {}).get("choices") or []
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    return choices[0].get("delta")


def _attach_reasoning(message: Any, text: str) -> None:
    """把 reasoning 文本写入消息 additional_kwargs（仅 AIMessage/Chunk）。"""
    if not isinstance(message, AIMessage) or not text:
        return
    message.additional_kwargs = {**(message.additional_kwargs or {}), REASONING_KEY: text}


def _content_match_key(content: Any) -> str:
    """消息 content → 可比较匹配键：字符串原样；块列表拼接 text 块文本。

    源消息与 payload 消息经同一函数归一，消除「str vs [text块] / None vs ""」
    的形态差（payload 带 tool_calls 时空 content 会被上游置 None）。
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            b if isinstance(b, str) else b.get("text", "")
            for b in content
            if isinstance(b, str) or (isinstance(b, dict) and isinstance(b.get("text"), str))
        ]
        return "".join(parts)
    return ""


def _index_sources(messages: list) -> tuple[dict, dict]:
    """带非空 reasoning 的源 AIMessage → (tool_call id 索引, 内容索引)。

    同 id 后写覆盖（同一轮内 id 唯一，防御重复）；同内容键首写保留。
    """
    by_id: dict = {}
    by_content: dict = {}
    for m in messages:
        if not isinstance(m, AIMessage):
            continue
        text = (m.additional_kwargs or {}).get(REASONING_KEY)
        if not (isinstance(text, str) and text):
            continue
        for tc in m.tool_calls or []:
            cid = tc.get("id") if isinstance(tc, dict) else None
            if isinstance(cid, str) and cid:
                by_id[cid] = text
        key = _content_match_key(m.content)
        if key:
            by_content.setdefault(key, text)
    return by_id, by_content


def _match_payload_reasoning(
    payload_msg: dict, by_id: dict, by_content: dict
) -> str | None:
    """payload assistant 消息 → 匹配的 reasoning 文本；匹配不到 → None。

    tool_call id 优先（强标识），内容键次之（无工具调用的纯文本推理轮）。
    """
    for tc in payload_msg.get("tool_calls") or []:
        cid = tc.get("id") if isinstance(tc, dict) else None
        if isinstance(cid, str) and cid in by_id:
            return by_id[cid]
    key = _content_match_key(payload_msg.get("content"))
    if key and key in by_content:
        return by_content[key]
    return None


def _inject_reasoning(payload: dict, messages: list) -> int:
    """把源消息 reasoning 写回 payload assistant 消息；返回注入条数。

    只处理 chat-completions 形态（payload["messages"]）；Responses API
    （payload["input"]）原生携带 reasoning items，不在本回传范围。
    """
    payload_messages = payload.get("messages")
    if not isinstance(payload_messages, list):
        logger.debug("reasoning 回传：payload 无 messages 键（非 chat-completions 形态），跳过")
        return 0
    by_id, by_content = _index_sources(messages)
    if not by_id and not by_content:
        return 0
    injected = 0
    for pm in payload_messages:
        if not isinstance(pm, dict) or pm.get("role") != "assistant":
            continue
        text = _match_payload_reasoning(pm, by_id, by_content)
        if text is None:
            logger.debug("reasoning 回传：payload assistant 消息未匹配到源 AIMessage，跳过")
            continue
        pm[REASONING_KEY] = text
        injected += 1
    return injected


class JarvisChatOpenAI(ChatOpenAI):
    """捕获并回传网关 ``reasoning_content`` 的 ChatOpenAI（Issue #343/#344）。

    除 reasoning 处理与 reasoning_effort 400 自愈外与 ChatOpenAI 行为完全一致
    （构造参数原样透传）。
    """

    # 回传开关（jarvis.json model.reasoning_passthrough；False = 不写回字段）
    reasoning_passthrough: bool = True

    def _create_chat_result(self, response: Any, generation_info: dict | None = None):
        result = super()._create_chat_result(response, generation_info)
        choices = _response_choices(response)
        for i, gen in enumerate(result.generations):
            if i >= len(choices):
                break
            choice = choices[i]
            message_dict = choice.get("message") if isinstance(choice, dict) else None
            _attach_reasoning(gen.message, _extract_reasoning_text(message_dict))
        return result

    def _convert_chunk_to_generation_chunk(
        self, chunk: dict, default_chunk_class: type, base_generation_info: dict | None
    ):
        generation_chunk = super()._convert_chunk_to_generation_chunk(
            chunk, default_chunk_class, base_generation_info
        )
        if generation_chunk is None:
            return None
        _attach_reasoning(
            generation_chunk.message, _extract_reasoning_text(_chunk_delta(chunk))
        )
        return generation_chunk

    def _get_request_payload(self, input_: Any, *, stop: list[str] | None = None, **kwargs: Any) -> dict:
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        if not self.reasoning_passthrough:
            return payload
        try:
            messages: list[BaseMessage] = self._convert_input(input_).to_messages()
            injected = _inject_reasoning(payload, messages)
            if injected:
                logger.debug("reasoning 回传：已注入 %d 条 assistant 消息", injected)
        except Exception as exc:  # noqa: BLE001 - 回传失败不中断请求（fail-open）
            logger.warning("reasoning 回传注入异常，本轮跳过回传: %s", exc)
        return payload

    # ------------------------------------------------------------ #344: 400 自愈

    def _heal_reasoning_effort(self, exc: BaseException) -> bool:
        """网关对 reasoning_effort 返回 400 → 去掉参数 + warning，返回 True（调用方重试一次）。

        只重试一次、不循环：去掉 = 置 ``reasoning_effort=None``，payload 此后不再
        携带该参数，同实例后续请求天然不会再撞同一个 400（sticky）。用户经 /model
        显式设档位时 model_switch 重新写属性挂回参数，再拒再去——每次显式设定
        至多一次自动重试。错误信息不指向该参数 → 返回 False（错误原样上抛）。
        """
        if self.reasoning_effort is None or not _is_reasoning_effort_rejection(exc):
            return False
        logger.warning(
            "网关不支持 reasoning_effort（400: %s）；已去掉该参数并重试一次，"
            "本实例后续请求不再携带（/model 显式档位可重新挂上）",
            exc,
        )
        self.reasoning_effort = None
        return True

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        try:
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
        except openai.BadRequestError as exc:
            if self._heal_reasoning_effort(exc):
                return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
            raise

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        try:
            return await super()._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)
        except openai.BadRequestError as exc:
            if self._heal_reasoning_effort(exc):
                return await super()._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)
            raise

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        try:
            yield from super()._stream(messages, stop=stop, run_manager=run_manager, **kwargs)
        except openai.BadRequestError as exc:
            # 400 发生在请求阶段（首个 chunk 发出之前），重试不会重复已产出的 chunk
            if self._heal_reasoning_effort(exc):
                yield from super()._stream(messages, stop=stop, run_manager=run_manager, **kwargs)
                return
            raise

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        try:
            async for chunk in super()._astream(messages, stop=stop, run_manager=run_manager, **kwargs):
                yield chunk
        except openai.BadRequestError as exc:
            if self._heal_reasoning_effort(exc):
                async for chunk in super()._astream(messages, stop=stop, run_manager=run_manager, **kwargs):
                    yield chunk
                return
            raise
