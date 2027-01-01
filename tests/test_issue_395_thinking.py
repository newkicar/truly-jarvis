"""Issue #395 — GUI 思考过程展示：增量接线 + 默认折叠可展开。

根因（两层，缺一不通）：
1. ``langchain_openai`` 给 chunk 打 ``response_metadata={"model_provider":"openai"}`` →
   ``AIMessageChunk.content_blocks`` 走 openai 块转换器并提前返回，跳过 best-effort 的
   ``_extract_reasoning_from_additional_kwargs``；openai 转换器只认官方
   ``additional_kwargs["reasoning"]``，不认网关常用的 ``reasoning_content`` 字符串 →
   v2 桥派生不出 reasoning 块 → ``stream_events`` 投影 ``.reasoning`` 恒空 →
   ``on_thinking`` 收不到增量。修复：``src/reasoning_translator.py`` 包装 openai 转换器。
2. ``src/streaming.py::_consume_text_loops`` 旧写法 ``getattr(item,"reasoning",()) or ()``
   对惰性投影求 ``bool()``（``len(_deltas)>0``，流式消费时为空 → False）→ 短路成空元组 →
   永不迭代/拉取 → ``on_thinking`` 零触发。修复：None 安全直迭代。

测试纪律：不用 tmp_path/tempfile.mkdtemp；集成测试用本地 SSE 假网关（127.0.0.1，
不发真实外网请求），LANGCHAIN_TRACING_V2=false；GUI 测试 headless offscreen。
"""

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from langchain_core.messages import AIMessageChunk

# 关闭 langsmith 遥测（测试进程不发外网请求；tests/test_model_client.py 同款先例）
os.environ.setdefault("LANGCHAIN_TRACING_V2", "false")


# ---------------------------------------------------------------------------
# 第一层：reasoning_content → content_blocks 派生（translator 包装）
# ---------------------------------------------------------------------------


def test_append_reasoning_block_injects_when_only_reasoning_content():
    """纯函数：无 reasoning 块 + 有 reasoning_content → 插到位置 0。"""
    from src.reasoning_translator import _append_reasoning_block

    msg = type("M", (), {"additional_kwargs": {"reasoning_content": "先查看文件"}})()
    blocks = [{"type": "text", "text": "你好"}]
    out = _append_reasoning_block(blocks, msg)
    assert out[0] == {"type": "reasoning", "reasoning": "先查看文件"}
    assert out[1] == {"type": "text", "text": "你好"}


def test_append_reasoning_block_dedups_official_reasoning():
    """纯函数：已有官方 reasoning 块 → 不重复注入（同一思考只走一条路径）。"""
    from src.reasoning_translator import _append_reasoning_block

    msg = type("M", (), {"additional_kwargs": {"reasoning_content": "网关字段"}})()
    blocks = [{"type": "reasoning", "reasoning": "官方字段"}]
    out = _append_reasoning_block(blocks, msg)
    assert out == blocks  # 原样返回，无新 reasoning 块
    assert sum(1 for b in out if b.get("type") == "reasoning") == 1


def test_append_reasoning_block_no_reasoning_content_untouched():
    """纯函数：无 reasoning_content → blocks 原样（无思考轮次零影响）。"""
    from src.reasoning_translator import _append_reasoning_block

    msg = type("M", (), {"additional_kwargs": {}})()
    blocks = [{"type": "text", "text": "x"}]
    assert _append_reasoning_block(blocks, msg) == blocks


def test_install_reasoning_translator_idempotent():
    """install 幂等：重复调用无副作用（agent.py import 触发 + 测试显式调用共存）。"""
    from langchain_core.messages.block_translators import get_translator

    from src import reasoning_translator as rt

    rt.install_reasoning_translator()
    entry_after_first = get_translator("openai")
    rt.install_reasoning_translator()
    rt.install_reasoning_translator()
    entry_after_repeats = get_translator("openai")
    assert rt.translator_installed() is True
    # 幂等：包装后再次 install 不叠加（翻译器引用不变）
    assert entry_after_repeats is entry_after_first
    assert entry_after_first is not None


def test_content_blocks_carries_reasoning_content_chunk():
    """根因回归：model_provider=openai 的 chunk 带 reasoning_content → content_blocks 有 reasoning 块。

    修复前：openai 转换器提前返回、只认官方 reasoning → content_blocks 无 reasoning 块。
    """
    from src.reasoning_translator import install_reasoning_translator

    install_reasoning_translator()
    chunk = AIMessageChunk(
        content="",
        additional_kwargs={"reasoning_content": "先查看文件"},
        response_metadata={"model_provider": "openai"},
    )
    blocks = chunk.content_blocks
    reasoning = [b for b in blocks if isinstance(b, dict) and b.get("type") == "reasoning"]
    assert len(reasoning) == 1
    assert reasoning[0].get("reasoning") == "先查看文件"


def test_content_blocks_reasoning_content_does_not_break_tool_calls():
    """reasoning 块注入不破坏 tool_call / text 块派生。"""
    from src.reasoning_translator import install_reasoning_translator

    install_reasoning_translator()
    chunk = AIMessageChunk(
        content="",
        additional_kwargs={"reasoning_content": "想想"},
        response_metadata={"model_provider": "openai"},
        tool_call_chunks=[
            {"name": "ls", "args": "{}", "id": "c1", "index": 0, "type": "tool_call_chunk"}
        ],
    )
    blocks = chunk.content_blocks
    types = {b.get("type") for b in blocks if isinstance(b, dict)}
    assert "reasoning" in types
    # chunk 级工具块类型为 tool_call_chunk（AIMessageChunk.tool_call_chunks 派生）
    assert "tool_call_chunk" in types


# ---------------------------------------------------------------------------
# 第二层：consume 路径惰性投影（`or ()` 短路回归）
# ---------------------------------------------------------------------------


class _LazyProj:
    """SyncTextProjection 惰性空态模拟：__bool__=False（_deltas 尚未拉取）但可迭代。"""

    def __init__(self, chunks):
        self._chunks = list(chunks)

    def __bool__(self):
        return False  # 流式消费时投影惰性空态

    def __iter__(self):
        return iter(self._chunks)


class _Item:
    def __init__(self, text=(), reasoning=None, has_reasoning_attr=True):
        self.text = list(text)
        if has_reasoning_attr:
            self.reasoning = reasoning


def test_consume_fires_on_thinking_for_lazy_projection():
    """`or ()` 回归：惰性投影（bool=False）仍须被直迭代拉取 → on_thinking 触发。"""
    from src import streaming

    events = []
    st = streaming._ConsumeState(
        callbacks={
            "on_thinking": lambda d: events.append(("think", d)),
            "on_message_delta": lambda d: events.append(("delta", d)),
        },
        is_cancelled=lambda: False,
    )
    stopped, segment = streaming._consume_text_loops(st, _Item(text=["a"], reasoning=_LazyProj(["t1", "t2"])))
    assert stopped is False
    assert ("think", "t1") in events and ("think", "t2") in events
    # 思考增量在正文 delta 之前
    assert events.index(("think", "t1")) < events.index(("delta", "a"))


def test_consume_reasoning_none_no_callback_no_crash():
    """reasoning 属性为 None → 不触发 on_thinking、不崩（无思考轮次）。"""
    from src import streaming

    events = []
    st = streaming._ConsumeState(
        callbacks={"on_thinking": lambda d: events.append(d), "on_message_delta": lambda d: None},
        is_cancelled=lambda: False,
    )
    streaming._consume_text_loops(st, _Item(text=["x"], reasoning=None))
    assert events == []


def test_consume_without_on_thinking_no_behavior_change():
    """未传 on_thinking = 思考通道不启用（CLI/TUI 现状零行为变化）。"""
    from src import streaming

    st = streaming._ConsumeState(
        callbacks={"on_message_delta": lambda d: None},
        is_cancelled=lambda: False,
    )
    # reasoning 投影存在但无 on_thinking 回调 → 不应抛异常
    streaming._consume_text_loops(st, _Item(text=["x"], reasoning=_LazyProj(["t1"])))


# ---------------------------------------------------------------------------
# 子代理思考不串话 / 不重复（架构保证：子代理走独立通道）
# ---------------------------------------------------------------------------


def test_subagent_item_does_not_fire_on_thinking():
    """子代理项走 _consume_subagent_item（非 _consume_text_loops）→ 不触发 on_thinking。

    langchain 将子代理作为独立嵌套 run（run.subagents 句柄）surfacing，父级 messages
    通道只携带主代理消息——子代理思考架构上不流经主通道，无串话/重复可能。
    """
    from src import streaming

    events = []
    st = streaming._ConsumeState(
        callbacks={
            "on_thinking": lambda d: events.append(("think", d)),
            "on_subagent": lambda n, s, d: events.append(("sub", n, s)),
            "on_tool_call": lambda *a: None,
        },
        is_cancelled=lambda: False,
    )
    sub_item = type("Sub", (), {"status": "running", "name": "researcher", "tool_calls": []})()
    streaming._consume_subagent_item(st, sub_item)
    assert not any(e[0] == "think" for e in events)
    assert ("sub", "researcher", "running") in events


# ---------------------------------------------------------------------------
# GUI _turn_callbacks 去重（投影增量 + finalize 全文 → 只显示一遍）
# ---------------------------------------------------------------------------


class _FakeSignal:
    def __init__(self):
        self.calls = []

    def emit(self, *args):
        self.calls.append(args)


class _FakeBridge:
    def __init__(self):
        self.thinking = _FakeSignal()
        self.message_delta = _FakeSignal()
        self.message_end = _FakeSignal()
        self.tool_call = _FakeSignal()
        self.subagent = _FakeSignal()
        self.status = _FakeSignal()


def test_turn_callbacks_dedup_thinking_single_source():
    """on_thinking 增量已上屏 → on_reasoning_end 全文被抑制（同一思考只显示一遍）。"""
    from src.gui.runtime import GuiPresenter

    b = _FakeBridge()
    cbs = GuiPresenter._turn_callbacks(b, "t1")
    cbs["on_thinking"]("先")
    cbs["on_thinking"]("查看")
    cbs["on_reasoning_end"]("先查看")  # finalize 全文——应被抑制
    emitted = [c[1] for c in b.thinking.calls]
    assert emitted == ["先", "查看"]  # 全文未重发


def test_turn_callbacks_finalize_only_when_no_stream():
    """仅 finalize 型推理（增量未流出）时补发全文（网关不发 reasoning 增量的兜底）。"""
    from src.gui.runtime import GuiPresenter

    b = _FakeBridge()
    cbs = GuiPresenter._turn_callbacks(b, "t2")
    cbs["on_reasoning_end"]("整块思考")  # 无 on_thinking 增量
    emitted = [c[1] for c in b.thinking.calls]
    assert emitted == ["整块思考"]


# ---------------------------------------------------------------------------
# 集成测试（AC#1 等价）：本地 SSE 假网关 + create_agent + consume_stream_events
# ---------------------------------------------------------------------------

_ROUND1 = [
    ({"reasoning_content": "先", "content": ""}, None),
    ({"reasoning_content": "查看", "content": ""}, None),
    ({"reasoning_content": "文件", "content": "我来"}, None),
]
_ROUND2 = [({"reasoning_content": "继续"}, None), ({"content": "完成"}, "stop")]


class _SSEHandler(BaseHTTPRequestHandler):
    round_no = 0

    def log_message(self, *a):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        _SSEHandler.round_no += 1
        body = _ROUND1 if _SSEHandler.round_no == 1 else _ROUND2
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for delta, finish in body:
            p = {
                "id": "x", "object": "chat.completion.chunk", "created": 0, "model": "m",
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
            self.wfile.write(f"data: {json.dumps(p)}\n\n".encode())
            self.wfile.flush()
            time.sleep(0.005)
        if _SSEHandler.round_no == 1:
            tc = {
                "id": "x", "object": "chat.completion.chunk", "created": 0, "model": "m",
                "choices": [{
                    "index": 0,
                    "delta": {"tool_calls": [{
                        "index": 0, "id": "c1", "type": "function",
                        "function": {"name": "ls", "arguments": "{}"}}]},
                    "finish_reason": "tool_calls"}],
            }
            self.wfile.write(f"data: {json.dumps(tc)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def test_integration_reasoning_content_streams_to_on_thinking():
    """AC#1 等价集成：网关模型返回 reasoning_content + 工具调用轮 → on_thinking 收增量。

    覆盖：translator 接线 + consume 惰性投影拉取 + 工具轮不破坏 + 正文不受影响。
    """
    from langchain.agents import create_agent
    from langchain_core.messages import HumanMessage
    from langchain_core.tools import tool

    from src import streaming
    from src.model_client import JarvisChatOpenAI
    from src.reasoning_translator import install_reasoning_translator

    install_reasoning_translator()
    _SSEHandler.round_no = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SSEHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        model = JarvisChatOpenAI(
            base_url=f"http://127.0.0.1:{port}/v1", api_key="sk-fake", model="m",
            max_retries=0, timeout=20,
        )

        @tool
        def ls(path: str) -> str:
            """List."""
            return "x"

        agent = create_agent(model, tools=[ls])

        thinks: list[str] = []
        deltas: list[str] = []
        tools: list[str] = []
        stream = agent.stream_events({"messages": [HumanMessage("hi")]}, version="v3")
        streaming.consume_stream_events(
            stream,
            {
                "on_message_delta": lambda d: deltas.append(d),
                "on_message_end": lambda s: None,
                "on_tool_call": lambda n, a, e, o, dp: tools.append(n),
                "on_subagent": lambda n, s, d: None,
                "on_status": lambda s: None,
                "on_thinking": lambda d: thinks.append(d),
                "on_reasoning_end": lambda t: None,
            },
        )
    finally:
        server.shutdown()
        t.join(timeout=10)

    # 思考增量：拼接后完整（delta 切分跨 langchain 版本可能变化，断言拼接守恒）
    assert "".join(thinks) == "先查看文件继续", f"reasoning deltas incomplete: {thinks}"
    assert all(p for p in thinks), "存在空思考 delta"
    # 正文不受影响
    assert "".join(deltas) == "我来完成", f"text deltas wrong: {deltas}"
    # 工具轮正常
    assert tools == ["ls"], f"tool round broken: {tools}"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))