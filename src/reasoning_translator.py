"""#395: 让网关非标准 ``reasoning_content`` 字段进入 ``content_blocks`` 派生链。

问题（根因）
------------
``langchain_openai`` 给每个 chunk 打上 ``response_metadata={"model_provider":
"openai"}``，于是 ``AIMessageChunk.content_blocks``（ai.py）走 openai 块转换器
分支并**提前返回**，跳过 best-effort 的 ``_extract_reasoning_from_additional_kwargs``。
而 openai 转换器只认官方 ``additional_kwargs["reasoning"]``（dict / Responses 形态），
不认网关（opencode zen / vLLM 等）常用的 ``additional_kwargs["reasoning_content"]``
字符串——该字段正是 ``src/model_client.py`` 的 ``_convert_chunk_to_generation_chunk``
（#343，冻结）挂到 chunk 上的。

后果：v2 桥（``_compat_bridge._iter_protocol_blocks`` 读 ``msg.content_blocks``）派生
不出 reasoning 块 → ``stream_events`` 投影 ``.reasoning`` 恒空 → GUI 思考通道
（``on_thinking``）收不到任何增量。

修复
----
包装已注册的 ``"openai"`` 转换器：先跑原派生，若结果里**没有** reasoning 块且
``additional_kwargs["reasoning_content"]`` 是非空字符串，就把一个 reasoning 块插到
最前（位置 0，保证跨 chunk 的无 index 块桶键稳定、合并成单一 wire 块）。官方
``reasoning`` 已存在时不重复插入（去重，符合「同一思考只走一条路径」）。

幂等；在 ``src/agent.py`` 导入时安装一次（全部三前端的唯一装配点）。不改
``model_client.py`` 的捕获/回传逻辑，不新增配置键 / 检查点字段，不把 reasoning
写进 ``content``。
"""

import logging

from langchain_core.messages.block_translators import (
    get_translator,
    register_translator,
)

logger = logging.getLogger(__name__)

_INSTALLED = False

#: reasoning 块在派生列表中的插入位置（0 = 最前，保证无 index 块的位置桶键稳定）。
_REASONING_POS = 0


def _append_reasoning_block(blocks: list, message) -> list:
    """纯函数：必要时把 ``reasoning_content`` 派生的 reasoning 块插到 ``blocks`` 最前。

    去重规则：``blocks`` 里已有任意 ``type == "reasoning"`` 块（官方 ``reasoning``
    派生而来）时原样返回，绝不重复注入——同一思考只走一条路径。
    """
    if any(isinstance(b, dict) and b.get("type") == "reasoning" for b in blocks):
        return blocks
    rc = (getattr(message, "additional_kwargs", None) or {}).get("reasoning_content")
    if isinstance(rc, str) and rc:
        blocks.insert(_REASONING_POS, {"type": "reasoning", "reasoning": rc})
    return blocks


def translator_installed() -> bool:
    """本进程是否已包装 openai 转换器（测试/诊断用）。"""
    return _INSTALLED


def install_reasoning_translator() -> None:
    """包装 openai 块转换器，使 ``reasoning_content`` 进入 ``content_blocks``。

    幂等：重复调用无副作用。openai 转换器未注册（极旧 langchain-core）时静默跳过。
    """
    global _INSTALLED
    if _INSTALLED:
        return
    entry = get_translator("openai")
    if entry is None:
        logger.debug("#395: openai block translator not registered; skip reasoning wrap")
        return
    orig_content = entry["translate_content"]
    orig_chunk = entry["translate_content_chunk"]

    def wrapped_content(message):
        return _append_reasoning_block(orig_content(message), message)

    def wrapped_chunk(message):
        return _append_reasoning_block(orig_chunk(message), message)

    # 签名：register_translator(provider, translate_content, translate_content_chunk)
    register_translator("openai", wrapped_content, wrapped_chunk)
    _INSTALLED = True
    logger.debug("#395: openai block translator wrapped for reasoning_content")
