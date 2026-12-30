"""JarvisChatOpenAI reasoning 捕获与回传（Issue #343）回归测试。

Bug 背景（改前实测，探针 .scratch/issue343/probe_reasoning.py before）：
1. 发送侧：带 ``additional_kwargs["reasoning_content"]`` 的 AIMessage 经
   ``ChatOpenAI._get_request_payload`` 后字段丢失（content 块形态同样被剥）；
2. 接收侧：响应/流式 delta 里的 ``reasoning_content`` 不被提取，
   ``additional_kwargs`` 为空——模型每次工具调用后对推理内容失忆。

本文件用假网关（不发真实请求）覆盖：发送回传（id/内容匹配、下标无关、
开关关闭、未匹配跳过）、接收捕获（非流式 + 流式 chunk 合并）、历史清洗
保留、SqliteSaver checkpoint 往返、config 解析容错、_make_model 装配。

测试纪律：不用 tmp_path/tempfile.mkdtemp（宿主 temp 中毒史），自建目录 +
finally 清理（tests/test_sanitize_history.py 同款）。
"""
import json
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path

from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langgraph.checkpoint.sqlite import SqliteSaver
from pydantic import Field

from src.model_client import (
    REASONING_KEY,
    JarvisChatOpenAI,
    _extract_reasoning_text,
    _inject_reasoning,
)
from src.sanitize_history import sanitize_messages

REASONING = "先看用户要什么，再决定调用哪个工具。"
TOOL_CALL = {"name": "ls", "args": {"path": "."}, "id": "call_1", "type": "tool_call"}


def _scratch_dir(tag: str) -> Path:
    """自建临时目录（os.makedirs 走继承 ACL，避开 tmp_path 中毒面）。"""
    base = Path(tempfile.gettempdir()) / f"jarvis_mc_{tag}_{os.getpid()}_{int(time.time() * 1000)}"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _mk_model(**kwargs) -> JarvisChatOpenAI:
    return JarvisChatOpenAI(
        base_url="https://fake-gateway.example/v1", api_key="sk-fake", model="mimo-v2.5", **kwargs
    )


def _assistant_dicts(payload: dict) -> list[dict]:
    return [m for m in payload["messages"] if m.get("role") == "assistant"]


def _response_dict(reasoning: str | None = REASONING, reasoning_field: str = "reasoning_content"):
    """含 reasoning 的非流式响应 dict（message 级 tool_calls）。"""
    message = {
        "role": "assistant",
        "content": "",
        reasoning_field: reasoning,
        "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "ls", "arguments": "{}"}}
        ],
    }
    return {"id": "r1", "model": "mimo-v2.5", "choices": [{"message": message, "finish_reason": "tool_calls"}]}


# ---------------------------------------------------------------- 发送侧（回传）


def test_send_payload_carries_reasoning_content_with_tool_calls():
    """AC 发送#1：带 reasoning + tool_calls 的 AIMessage → payload 含相同 reasoning_content。"""
    model = _mk_model()
    msg = AIMessage(content="", additional_kwargs={REASONING_KEY: REASONING}, tool_calls=[TOOL_CALL])
    payload = model._get_request_payload([HumanMessage(content="列出文件"), msg])
    assistants = _assistant_dicts(payload)
    assert len(assistants) == 1
    assert assistants[0][REASONING_KEY] == REASONING
    # 原有字段不受影响
    assert assistants[0]["tool_calls"][0]["id"] == "call_1"


def test_send_payload_without_reasoning_has_no_field():
    """AC 发送#2：无 reasoning 的消息 → payload 不出现 reasoning_content 字段。"""
    model = _mk_model()
    payload = model._get_request_payload(
        [
            HumanMessage(content="hi"),
            AIMessage(content="hello", tool_calls=[TOOL_CALL]),
            AIMessage(content="plain"),
        ]
    )
    for assistant in _assistant_dicts(payload):
        assert REASONING_KEY not in assistant


def test_send_passthrough_disabled_writes_no_field():
    """AC 发送#3：开关关闭（reasoning_passthrough=False）→ 不回传。"""
    model = _mk_model(reasoning_passthrough=False)
    msg = AIMessage(content="", additional_kwargs={REASONING_KEY: REASONING}, tool_calls=[TOOL_CALL])
    payload = model._get_request_payload([msg])
    for assistant in _assistant_dicts(payload):
        assert REASONING_KEY not in assistant


def test_send_matches_by_tool_call_id_not_position():
    """匹配按 tool_call id，不按 payload 下标硬对（前部插入异质消息制造错位）。"""
    model = _mk_model()
    reason_msg = AIMessage(
        content="", additional_kwargs={REASONING_KEY: REASONING}, tool_calls=[TOOL_CALL]
    )
    payload = model._get_request_payload(
        [
            SystemMessage(content="sys"),
            HumanMessage(content="q"),
            AIMessage(content="无推理的回复"),  # 下标在前，不得被误注入
            ToolMessage(content="tool out", tool_call_id="call_x"),
            reason_msg,  # 真正的 reasoning 消息在末位
        ]
    )
    assistants = _assistant_dicts(payload)
    assert len(assistants) == 2
    assert REASONING_KEY not in assistants[0], "无 reasoning 的 assistant 被误注入"
    assert assistants[1][REASONING_KEY] == REASONING


def test_send_matches_plain_assistant_by_content():
    """无 tool_calls 的纯文本推理轮 → 按内容键匹配回传。"""
    model = _mk_model()
    msg = AIMessage(content="让我想想……", additional_kwargs={REASONING_KEY: REASONING})
    payload = model._get_request_payload([HumanMessage(content="q"), msg])
    assistants = _assistant_dicts(payload)
    assert assistants[0][REASONING_KEY] == REASONING


def test_send_content_block_source_still_matches_by_text():
    """源消息 content 为 text 块列表 → 归一后与 payload 内容键一致，照常匹配。"""
    model = _mk_model()
    msg = AIMessage(
        content=[{"type": "text", "text": "块内容回复"}],
        additional_kwargs={REASONING_KEY: REASONING},
    )
    payload = model._get_request_payload([msg])
    assistants = _assistant_dicts(payload)
    assert assistants[0][REASONING_KEY] == REASONING


def test_inject_reasoning_unmatched_message_skipped_no_raise():
    """匹配不到 → 跳过 + 不写字段 + 不抛错（payload assistant 的 id 不在源索引）。"""
    payload = {
        "messages": [
            {
                "role": "assistant",
                "content": "x",
                "tool_calls": [
                    {"id": "unknown_id", "type": "function", "function": {"name": "ls", "arguments": "{}"}}
                ],
            }
        ]
    }
    sources = [
        AIMessage(content="", additional_kwargs={REASONING_KEY: REASONING}, tool_calls=[TOOL_CALL])
    ]
    assert _inject_reasoning(payload, sources) == 0
    assert REASONING_KEY not in payload["messages"][0]


def test_inject_reasoning_responses_api_shape_skipped():
    """Responses API 形态（payload 无 messages 键）→ 跳过不抛错（原生携带 reasoning）。"""
    sources = [AIMessage(content="", additional_kwargs={REASONING_KEY: REASONING})]
    assert _inject_reasoning({"input": [{"role": "assistant"}]}, sources) == 0


# ---------------------------------------------------------------- 接收侧（捕获）


def test_receive_nostream_captures_reasoning_content():
    """AC 接收#1（非流式）：响应 dict 含 reasoning_content → AIMessage.additional_kwargs 带回。"""
    model = _mk_model()
    result = model._create_chat_result(_response_dict())
    msg = result.generations[0].message
    assert isinstance(msg, AIMessage)
    assert msg.additional_kwargs[REASONING_KEY] == REASONING
    # 工具调用解析不受影响
    assert msg.tool_calls[0]["id"] == "call_1"


def test_receive_nostream_reasoning_string_field_also_captured():
    """``reasoning`` 为字符串时同样捕获（映射到 reasoning_content 键）。"""
    model = _mk_model()
    result = model._create_chat_result(_response_dict(reasoning_field="reasoning"))
    assert result.generations[0].message.additional_kwargs[REASONING_KEY] == REASONING


def test_receive_nostream_reasoning_dict_not_captured():
    """``reasoning`` 为 dict（Responses 风格 summary）→ 不捕获（展示层另有路径）。"""
    model = _mk_model()
    response = _response_dict(reasoning={"summary": [{"type": "summary_text", "text": "S"}]})
    result = model._create_chat_result(response)
    assert REASONING_KEY not in result.generations[0].message.additional_kwargs


def test_receive_nostream_without_reasoning_no_key():
    """响应不含 reasoning → additional_kwargs 不出现该键（不给历史添字段）。"""
    model = _mk_model()
    response = _response_dict()
    del response["choices"][0]["message"]["reasoning_content"]
    result = model._create_chat_result(response)
    assert REASONING_KEY not in result.generations[0].message.additional_kwargs


def test_extract_reasoning_text_variants():
    """单元：reasoning_content 优先；空串/None/非 dict → ""。"""
    assert _extract_reasoning_text({"reasoning_content": "A", "reasoning": "B"}) == "A"
    assert _extract_reasoning_text({"reasoning": "B"}) == "B"
    assert _extract_reasoning_text({"reasoning_content": ""}) == ""
    assert _extract_reasoning_text({"reasoning": None}) == ""
    assert _extract_reasoning_text({"reasoning": {"summary": []}}) == ""
    assert _extract_reasoning_text(None) == ""
    assert _extract_reasoning_text("string") == ""


def _stream_chunk(frag: str) -> dict:
    return {
        "id": "s1",
        "model": "mimo-v2.5",
        "choices": [{"index": 0, "delta": {"content": "", REASONING_KEY: frag}, "finish_reason": None}],
    }


def test_receive_stream_chunks_merge_complete():
    """AC 接收#2（流式）：多 chunk reasoning 片段经 `+` 合并后完整保留。"""
    model = _mk_model()
    fragments = ["先", "看", "用户要什么"]
    merged = None
    for frag in fragments:
        gen = model._convert_chunk_to_generation_chunk(_stream_chunk(frag), AIMessageChunk, None)
        assert gen is not None
        merged = gen.message if merged is None else merged + gen.message
    assert merged.additional_kwargs[REASONING_KEY] == "".join(fragments)


def test_receive_stream_chunk_without_reasoning_no_key():
    """delta 无 reasoning_content（或为 None）→ chunk 不带键，合并不出空串键。"""
    model = _mk_model()
    chunk = {"id": "s1", "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": None}]}
    gen = model._convert_chunk_to_generation_chunk(chunk, AIMessageChunk, None)
    assert REASONING_KEY not in gen.message.additional_kwargs
    chunk_none = {
        "id": "s1",
        "choices": [{"index": 0, "delta": {"content": "", REASONING_KEY: None}, "finish_reason": None}],
    }
    gen_none = model._convert_chunk_to_generation_chunk(chunk_none, AIMessageChunk, None)
    assert REASONING_KEY not in gen_none.message.additional_kwargs


def test_receive_stream_content_and_reasoning_merge_independently():
    """content 片段与 reasoning 片段各自独立合并，互不污染。"""
    model = _mk_model()
    chunks = [
        {"choices": [{"index": 0, "delta": {"content": "正文A", REASONING_KEY: "推A"}, "finish_reason": None}]},
        {"choices": [{"index": 0, "delta": {"content": "正文B", REASONING_KEY: "推B"}, "finish_reason": None}]},
    ]
    merged = None
    for chunk in chunks:
        gen = model._convert_chunk_to_generation_chunk(chunk, AIMessageChunk, None)
        merged = gen.message if merged is None else merged + gen.message
    assert merged.content == "正文A正文B"
    assert merged.additional_kwargs[REASONING_KEY] == "推A推B"


# ---------------------------------------------------------------- 假网关两轮（捕获→回传闭环）


class _FakeGateway(JarvisChatOpenAI):
    """假网关：记录每轮 payload；返回固定含 reasoning_content + tool_calls 的响应。

    BaseChatModel 是 pydantic 模型，可变状态声明为字段（test_sanitize_history
    _PoisonFake 同款纪律）。
    """

    seen_payloads: list = Field(default_factory=list)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen_payloads.append(self._get_request_payload(messages, stop=stop))
        return self._create_chat_result(_response_dict())


def test_fake_gateway_two_round_capture_then_passthrough():
    """改前探针的正式化：第 1 轮捕获 reasoning，第 2 轮请求 payload 原样带回。"""
    model = _FakeGateway(base_url="https://fake/v1", api_key="sk", model="m")
    out1 = model.invoke([HumanMessage(content="列出文件")])
    assert out1.additional_kwargs[REASONING_KEY] == REASONING, "第 1 轮未捕获 reasoning"

    history = [
        HumanMessage(content="列出文件"),
        out1,
        ToolMessage(content="a.md", tool_call_id="call_1"),
    ]
    model.invoke(history)
    last_assistants = _assistant_dicts(model.seen_payloads[-1])
    assert len(last_assistants) == 1
    assert last_assistants[0][REASONING_KEY] == REASONING, "第 2 轮请求未回传 reasoning"


# ---------------------------------------------------------------- 历史清洗 / checkpoint


def test_sanitize_history_preserves_reasoning_content():
    """AC 历史清洗：sanitize 重建（坏调用成对清除路径）后 reasoning_content 仍在。"""
    ai = AIMessage(
        content="",
        additional_kwargs={REASONING_KEY: REASONING},
        tool_calls=[TOOL_CALL],
        invalid_tool_calls=[
            {
                "type": "invalid_tool_call",
                "name": "ls",
                "args": '{"path": ',  # 截断坏 JSON → 触发重建
                "id": "call_bad_1",
                "error": "Unterminated string",
            }
        ],
    )
    history = [
        HumanMessage(content="q", id="h1"),
        ai,
        ToolMessage(content="ok", tool_call_id="call_1", id="t1"),
        ToolMessage(content="synthetic", tool_call_id="call_bad_1", id="t2"),
    ]
    out = sanitize_messages(history)
    assert out is not None
    ai2 = next(m for m in out if isinstance(m, AIMessage))
    assert ai2.additional_kwargs.get(REASONING_KEY) == REASONING
    assert [tc["id"] for tc in ai2.tool_calls] == ["call_1"]


def test_sanitize_history_clean_with_reasoning_is_noop():
    """无脏数据 → sanitize 返回 None（原实例直通，reasoning 自然保留）。"""
    clean = [
        HumanMessage(content="q", id="h"),
        AIMessage(
            content="",
            id="a",
            additional_kwargs={REASONING_KEY: REASONING},
            tool_calls=[TOOL_CALL],
        ),
        ToolMessage(content="ok", tool_call_id="call_1", id="t"),
    ]
    assert sanitize_messages(clean) is None


def test_checkpoint_sqlite_roundtrip_preserves_reasoning():
    """AC checkpoint 兼容：SqliteSaver 存取一轮（重开 db）后 reasoning 还在。"""
    from typing import Annotated, TypedDict

    from langchain_core.messages import AnyMessage
    from langgraph.graph import END, START, StateGraph
    from langgraph.graph.message import (
        add_messages,  # langchain-core 1.x 起迁至 langgraph
    )

    class _S(TypedDict):
        messages: Annotated[list[AnyMessage], add_messages]

    base = _scratch_dir("cp")
    try:
        model = _FakeGateway(base_url="https://fake/v1", api_key="sk", model="m")

        def _call_model(state: _S) -> dict:
            return {"messages": [model.invoke(state["messages"])]}

        graph = StateGraph(_S)
        graph.add_node("model", _call_model)
        graph.add_edge(START, "model")
        graph.add_edge("model", END)
        config = {"configurable": {"thread_id": "cp-t1"}}

        with SqliteSaver.from_conn_string(str(base / "cp.db")) as saver:
            graph.compile(checkpointer=saver).invoke(
                {"messages": [HumanMessage(content="列出文件")]}, config=config
            )
        # 重开 db：证明是持久化而非内存残留
        with SqliteSaver.from_conn_string(str(base / "cp.db")) as saver2:
            state = graph.compile(checkpointer=saver2).get_state(config)
        ais = [m for m in state.values["messages"] if isinstance(m, AIMessage)]
        assert ais, "checkpoint 中无 AIMessage"
        assert ais[-1].additional_kwargs.get(REASONING_KEY) == REASONING
    finally:
        shutil.rmtree(base, ignore_errors=True)


# ---------------------------------------------------------------- 配置解析 / 装配


def _write_env_and_json(base: Path, model_section: dict | None) -> tuple[Path, Path]:
    env_file = base / ".env"
    env_file.write_text(
        "base_url:https://fake/v1\napi_key:sk\nmodel_id:m\ntavily_key:t\n", encoding="utf-8"
    )
    json_file = base / "jarvis.json"
    data = {} if model_section is None else {"model": model_section}
    json_file.write_text(json.dumps(data), encoding="utf-8")
    return env_file, json_file


def test_config_reasoning_passthrough_default_true(monkeypatch):
    """缺省（无 model 段 / 无键）→ True。"""
    from src.config import load_config

    base = _scratch_dir("cfg_default")
    try:
        monkeypatch.setenv("JARVIS_HOME", str(base / "jh"))
        env_file, json_file = _write_env_and_json(base, None)
        assert load_config(env_file=env_file, json_file=json_file).reasoning_passthrough is True
        env_file, json_file = _write_env_and_json(base, {"image_input": "auto"})
        assert load_config(env_file=env_file, json_file=json_file).reasoning_passthrough is True
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_config_reasoning_passthrough_explicit_false(monkeypatch):
    """显式 false → False（逃生门）。"""
    from src.config import load_config

    base = _scratch_dir("cfg_false")
    try:
        monkeypatch.setenv("JARVIS_HOME", str(base / "jh"))
        env_file, json_file = _write_env_and_json(base, {"reasoning_passthrough": False})
        assert load_config(env_file=env_file, json_file=json_file).reasoning_passthrough is False
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_config_reasoning_passthrough_bad_value_falls_back_with_warning(monkeypatch, caplog):
    """坏值（非布尔）→ 回落 True + warning（share_agent_skills 同款容错）。"""
    from src.config import load_config

    base = _scratch_dir("cfg_bad")
    try:
        monkeypatch.setenv("JARVIS_HOME", str(base / "jh"))
        env_file, json_file = _write_env_and_json(base, {"reasoning_passthrough": "yes"})
        with caplog.at_level(logging.WARNING, logger="src.config"):
            cfg = load_config(env_file=env_file, json_file=json_file)
        assert cfg.reasoning_passthrough is True
        assert any("reasoning_passthrough" in r.message for r in caplog.records)
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_make_model_uses_jarvis_client_with_switch():
    """_make_model 装配 JarvisChatOpenAI，开关随 Config 透传。"""
    from dataclasses import replace

    from src.agent import _make_model
    from tests.conftest import make_fake_config

    base = _scratch_dir("make")
    try:
        cfg = make_fake_config(base)
        model = _make_model(cfg)
        assert isinstance(model, JarvisChatOpenAI)
        assert model.reasoning_passthrough is True

        model_off = _make_model(replace(cfg, reasoning_passthrough=False))
        assert model_off.reasoning_passthrough is False
    finally:
        shutil.rmtree(base, ignore_errors=True)
