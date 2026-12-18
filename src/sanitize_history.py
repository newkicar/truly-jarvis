"""历史清洗中间件（400 自愈：历史中畸形工具调用导致网关拒收）。

Bug 背景（历史中两类 400 触发源，都需成对清洗）：
1. **invalid_tool_calls**（HITL 中断轮 / 流式参数 JSON 被截断）：
   - 流式聚合失败时，langchain_openai 把解析失败的工具调用存进
     ``AIMessage.invalid_tool_calls``（保留原始参数字符串）；
   - 下一轮请求时 ``_lc_invalid_tool_call_to_openai_tool_call`` 把原始串直接塞进
     OpenAI ``arguments``（合法 tool_calls 走 json.dumps 保证合法；invalid 原样透传），
     网关严格校验 → 400 "arguments must be valid JSON"；
   - 同时 PatchToolCallsMiddleware 会为 invalid_tool_calls 补合成 ToolMessage，
     只删一边会制造「孤儿 tool message」的另一种 400，必须成对清除。
2. **空 tool_call / 孤儿结果**（流式聚合产出脏数据，实际事故）：
   - ``AIMessage.tool_calls`` 里混入 ``name=""``+``id=""`` 的空工具调用（在*合法*
     列表里，不在 invalid_tool_calls，旧实现看不见）；
   - ``id`` 不是字符串（int/None 型）同样被网关拒收："Expected 'id' to be a
     string."——``additional_kwargs["tool_calls"]``（流式中断残留，``.tool_calls``
     为空时被 langchain_openai 原样透传）里的脏 id 也归此类；
   - ToolNode 对空名调用执行出错，产出 ``tool_call_id=""`` 的 error ToolMessage
     （孤儿）；下一轮网关（Rust 严格 serde）拒收整条请求 → 400 "missing field
     tool_call_id"。``tool_call_id`` 为 None 或悬空引用同样触发 400。

3. **content 块列表里的网关不兼容 part**（本网关流式响应实测）：
   - 网关把 Responses-API 风格块（``{"type":"tool_call",...}``、thinking 等）
     放进 ``AIMessage.content``；下一轮 langchain_openai 原样回传 → 400
     "Unsupported chat content part type: 'tool_call'."（vLLM）/ 同族 "Expected
     'id' to be a string."（Rust 代理）；
    - 工具调用语义由 ``.tool_calls`` 字段承载，content 里的 tool_call 块纯冗余
      → 丢弃；text/多模态/thinking 块保留；
    - 保留块里的 ``id`` 同样受网关严格 serde 校验："thinking"/"refusal" 块的
      ``id`` 为 int/None 型会被同族网关拒收（"Expected 'id' to be a string."
      与该 400 同族）→ 剥离非字符串 id 键（防御性，合法字符串 id 不动）。

处置：``before_model``（每次模型调用前都会跑，resume 路径同样覆盖）检测含
invalid_tool_calls 或空调用的 AIMessage，重建之（保留 id/content，只留合法调用）；
预计算全历史合法调用 id 集合，移除 ``tool_call_id`` 为空/None 或不在其中
（悬空）的 ToolMessage（合成结果 / 孤儿 / 挂空悬全覆盖），用
REMOVE_ALL_MESSAGES 整表重写 messages 通道——清洗结果随 checkpoint 持久化，
历史一次自愈后不再复发。无脏数据返回 None，零开销。

本中间件为自定义中间件，拼在 core（PatchToolCalls 等）之后执行，运行时会看到
合成 ToolMessage 已就位，成对删除后历史恒满足「每个 tool_call_id 必须有对应
前置 assistant 工具调用」约束。

Issue #252（SW-R-3/L-3）raw/parsed 配对归一化：
- **规范化优先级**：先用上游 ``langchain_core`` 的 ``default_tool_parser`` 把
  ``additional_kwargs["tool_calls"]``（raw wire 形态）解析成合法 ToolCall，再与
  parsed ``.tool_calls`` 合并；冲突时以 parsed 为准。raw 条目不可成为合法调用
  （坏 JSON arguments / 缺 name / 非字符串 id）→ 判定 dirty，成对丢弃（调用与其
  结果一起删除，不伪造成功结果、不重执行工具回填）。
- **raw-only 晋升**：raw 里*合法*且被某个 ToolMessage 引用、但不在 parsed 集合
  的调用 → 晋升进 ``.tool_calls``（否则其合法 ToolMessage 会被当悬空孤儿删除，
  制造新的 400 面）。
- **配对基准 = 实际保留/发送的调用批次**：按消息顺序，ToolMessage 的
  ``tool_call_id`` 属于任意一个「实际发送」批次（各 AI 消息保留/晋升后的调用）
  即原位保留，不重排历史；重复 id 全部保留（不盲删合法结果）；跨批次错序
  （反向引用）保留。
- **幂等**：二次清洗对已清洗历史返回 None；输入对象零 mutation（重建新实例，
  保留的 ToolMessage 维持原实例）。
"""
from __future__ import annotations

import json
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, RemoveMessage, ToolMessage
from langchain_core.messages.tool import default_tool_parser
from langgraph.graph.message import REMOVE_ALL_MESSAGES


def _bad_call(tc: Any) -> bool:
    """脏调用：非 dict，或 id/name 不是非空字符串（网关 serde 严格校验拒收）。

    ``id`` 必须是字符串：网关报 "Expected 'id' to be a string."（Rust serde 严格
    类型）——历史里混入 int/None 型 id 时整条请求 400。
    """
    if not isinstance(tc, dict):
        return True
    if not isinstance(tc.get("id"), str) or not tc["id"]:
        return True
    if not isinstance(tc.get("name"), str) or not tc["name"]:
        return True
    return False


def _raw_entry_to_lc(entry: Any) -> dict | None:
    """raw wire 条目 → 上游 ToolCall dict；不可成为合法调用 → None。

    走上游 ``default_tool_parser``（与 langchain_openai 构造时同一解析路径）：
    坏 JSON arguments / 缺 function·name / 非字符串空 id 的条目不可修复，返回
    None（调用方据此判定 dirty，成对丢弃，不伪造）。合法 dict 型 arguments 先
    ``json.dumps`` 归一成 wire 字符串再解析。
    """
    if not isinstance(entry, dict):
        return None
    cid = entry.get("id")
    if not isinstance(cid, str) or not cid:
        return None
    fn = entry.get("function")
    if not isinstance(fn, dict):
        return None
    name = fn.get("name")
    if not isinstance(name, str) or not name:
        return None
    args = fn.get("arguments", "{}")
    if args is None:
        args = "{}"
    elif not isinstance(args, str):
        try:
            args = json.dumps(args)
        except (TypeError, ValueError):
            return None
    parsed, _invalid = default_tool_parser(
        [dict(entry, function={"name": name, "arguments": args})]
    )
    if not parsed:
        return None
    return None if _bad_call(parsed[0]) else parsed[0]


def _raw_pairs(raw: Any) -> tuple[list, bool]:
    """raw ``additional_kwargs["tool_calls"]`` → [(解析后 ToolCall, 原 wire 条目)]。

    不可成为合法调用的条目置 dirty=True（连同其结果成对丢弃）。
    """
    if raw is None:
        return [], False
    if not isinstance(raw, list):
        return [], True
    pairs: list = []
    dirty = False
    for entry in raw:
        lc = _raw_entry_to_lc(entry)
        if lc is None:
            dirty = True
        else:
            pairs.append((lc, entry))
    return pairs, dirty


# 网关 chat-completions 请求 content 可接受的块类型（vLLM 实测支持列表；
# 该网关流式响应会用 Responses-API 风格块——tool_call/thinking 混在 content 里，
# 原样回传即 400："Unsupported chat content part type: 'tool_call'"（vLLM）/
# "Expected 'id' to be a string."（Rust 代理同类校验））。
_KEEP_CONTENT_TYPES = (
    "text", "input_text", "output_text",
    "image", "image_url", "input_image", "image_pil", "image_embeds",
    "audio_url", "input_audio", "audio_embeds",
    "video_url", "video_embeds",
    "thinking", "refusal", "prompt_embeds",
)


def _normalize_content(msg: AIMessage) -> tuple[Any, bool]:
    """归一化 AIMessage.content：丢弃网关不接受的 content part（tool_call/未知类型）。

    工具调用语义已由 ``.tool_calls`` 字段承载（网关按 tool_calls 校验），
    content 里的 tool_call 块纯冗余且致 400；text/多模态/thinking 块保留。
    另：保留块若带非字符串 ``id``（thinking/refusal 的 id=None/int，本网关流式
    响应常见）→ 剥离该键。Rust 代理对 content part 的 ``id`` 做严格 serde 校验，
    非字符串 id 原样回传即 400 "Expected 'id' to be a string."（旧 go 网关实证 200
    的假设在 Rust 代理上不再成立；thinking id 无工具回传语义，剥离无副作用）。
    返回 (新 content, 是否变化)。
    """
    c = msg.content
    if not isinstance(c, list):
        return c, False
    kept = []
    changed = False
    for b in c:
        if isinstance(b, str):
            kept.append(b)
            continue
        if not (isinstance(b, dict) and b.get("type") in _KEEP_CONTENT_TYPES):
            changed = True
            continue
        if "id" in b and not (isinstance(b.get("id"), str) and b["id"]):
            nb = dict(b)
            nb.pop("id", None)
            kept.append(nb)
            changed = True
        else:
            kept.append(b)
    if not changed:
        return c, False
    return (kept if kept else ""), True


def _normalize_ai(msg: AIMessage, tm_refs: set) -> tuple[AIMessage, list, bool]:
    """单条 AIMessage 归一化 → (新/原实例, 实际发送调用 id 列表, 是否变化)。

    优先级：parsed（``.tool_calls`` 去脏）为基；raw wire 里「合法且被 TM 引用但
    不在 parsed」的调用晋升；raw 与其 parsed 版重复且已被 TM 引用 → 去重；未引用
    的合法 raw 调用在 keep 非空时原样留在 additional_kwargs（合法信息不丢）；
    坏 raw（不可修复）连同其结果成对丢弃。
    """
    parsed = list(msg.tool_calls) if isinstance(msg.tool_calls, list) else []
    parsed_clean = [tc for tc in parsed if not _bad_call(tc)]
    parsed_ids = {tc.get("id") for tc in parsed_clean if isinstance(tc, dict)}
    pairs, raw_dirty = _raw_pairs(msg.additional_kwargs.get("tool_calls"))

    promoted: list = []
    seen: set = set()
    for lc, _entry in pairs:
        rid = lc.get("id")
        if rid in tm_refs and rid not in parsed_ids and rid not in seen:
            promoted.append(lc)
            seen.add(rid)
    raw_redundant = any(
        lc.get("id") in parsed_ids and lc.get("id") in tm_refs
        for lc, _entry in pairs
    )

    new_content, content_changed = _normalize_content(msg)
    changed = (
        bool(msg.invalid_tool_calls)
        or len(parsed_clean) != len(parsed)
        or raw_dirty
        or raw_redundant
        or bool(promoted)
        or content_changed
    )
    if not changed:
        return msg, [k.get("id") for k in parsed_clean], False

    keep = [*parsed_clean, *promoted]
    kept_ids = {k.get("id") for k in keep}
    # 未引用的合法 raw 调用：keep 非空时原样留在 additional_kwargs（合法信息不丢），
    # keep 为空时丢弃（避免孤立 raw 触发 raw-fallback 序列化）。
    preserved = [entry for _lc, entry in pairs if _lc.get("id") not in kept_ids] if keep else []
    rebuilt = _rebuild_ai(
        msg,
        keep,
        content=(new_content if content_changed else None),
        preserved_raw=preserved,
    )
    return rebuilt, [k.get("id") for k in keep], True


def _rebuild_ai(msg, keep_calls, content=None, preserved_raw=None):
    """重建 AIMessage：保留 id/response_metadata，只留合法调用。

    ``content`` 非 None 时以归一化后的块列表替换（content part 清洗同一次重建）。
    ``preserved_raw`` 是必须原样留在 ``additional_kwargs["tool_calls"]`` 的合法
    wire 条目（未被 parsed 覆盖、且不与 keep 重复的未引用 raw 调用）；为空则丢弃
    残留 raw，防脏数据经其他路径再次混入 OpenAI 请求。
    """
    extra = dict(msg.additional_kwargs)
    extra.pop("tool_calls", None)
    if preserved_raw:
        extra["tool_calls"] = list(preserved_raw)
    return AIMessage(
        content=(msg.content if content is None else content),
        additional_kwargs=extra,
        response_metadata=dict(msg.response_metadata),
        id=msg.id,
        tool_calls=list(keep_calls),
        invalid_tool_calls=[],
    )


def sanitize_messages(messages):
    """清洗消息历史；无需清洗时返回 None（零开销）。

    - 先归一化每条 AIMessage（parsed 去脏 + raw 经上游解析晋升/去重/成对丢弃 +
      content part 归一化），保留 id/合法 tool_calls/response_metadata；
    - 配对基准 = 各 AI 消息「实际保留/发送」的调用批次（按消息顺序、不重排历史）：
      ``tool_call_id`` 为空/非字符串 或不属于任意一个实际发送批次的 ToolMessage
      成对移除（合成结果 / 孤儿 / 悬挂 / 坏调用结果全覆盖，重复 id 全留）；
    - 不伪造成功 ToolMessage、不重执行工具回填；清洗幂等，输入对象零 mutation；
    - 其余消息原样保留原顺序与 id（保留的 ToolMessage 维持原实例）。
    """
    tm_refs = {
        m.tool_call_id
        for m in messages
        if isinstance(m, ToolMessage)
        and isinstance(m.tool_call_id, str)
        and m.tool_call_id
    }

    ai_new: list = []
    ai_sent: list = []
    changed = False
    for msg in messages:
        if isinstance(msg, AIMessage):
            new_msg, sent_ids, msg_changed = _normalize_ai(msg, tm_refs)
            ai_new.append(new_msg)
            ai_sent.append(sent_ids)
            changed = changed or msg_changed
        else:
            ai_new.append(msg)
            ai_sent.append(None)

    kept = []
    for slot, msg in enumerate(messages):
        if isinstance(msg, AIMessage):
            kept.append(ai_new[slot])
            continue
        if isinstance(msg, ToolMessage):
            tci = msg.tool_call_id
            if isinstance(tci, str) and tci and any(tci in s for s in ai_sent if s):
                kept.append(msg)
            else:
                changed = True
        else:
            kept.append(msg)

    return None if not changed else kept


class SanitizeHistoryMiddleware(AgentMiddleware):
    """模型调用前清除历史中的畸形工具调用及其工具结果引用（400 自愈）。"""

    @property
    def name(self):
        return "sanitize-history"

    def _run(self, state, runtime):
        messages = (
            state.get("messages", [])
            if isinstance(state, dict)
            else getattr(state, "messages", [])
        )
        sanitized = sanitize_messages(messages)
        if sanitized is None:
            return None
        return {"messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), *sanitized]}

    def before_model(self, state, runtime):
        return self._run(state, runtime)

    async def abefore_model(self, state, runtime):
        return self._run(state, runtime)