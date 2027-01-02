"""streaming 消费层测试。"""
import threading
import time

import pytest

from src import streaming


class _Msg:
    def __init__(self, text: str):
        self.text = list(text)


class _Tool:
    def __init__(self, name, input="", output=None, error=None):
        self.tool_name = name
        self.input = input
        self.output = output
        self.error = error


class _Sub:
    def __init__(self, name, status, tool_calls=None):
        self.name = name
        self.status = status
        self.tool_calls = tool_calls or []


class _Stream:
    def __init__(self, items):
        self._items = items
        self.interrupted = False
        self.interrupts = None
        self.output = None

    def interleave(self, *kinds):
        yield from self._items


def test_consume_stream_tool_output_and_subagent_nesting():
    stream = _Stream(
        [
            ("subagents", _Sub("researcher", "started", [_Tool("grep", "x", output="hit1\nhit2")])),
            ("tool_calls", _Tool("read_file", "/vault/a.md", output="content line")),
            ("messages", _Msg("答案")),
        ]
    )
    tools = []
    segments = []

    streaming.consume_stream_events(
        stream,
        {
            "on_subagent": lambda n, s, d: tools.append(("sub", n, s, d)),
            "on_tool_call": lambda n, a, e, o, d: tools.append(("tool", n, o, d)),
            "on_message_delta": lambda d: None,
            "on_message_end": lambda seg: segments.append(seg),
        },
    )

    assert any(t[0] == "sub" and t[1] == "researcher" for t in tools)
    nested = [t for t in tools if t[0] == "tool" and t[1] == "grep"]
    assert nested and "hit1" in nested[0][2]
    top = [t for t in tools if t[0] == "tool" and t[1] == "read_file"]
    assert top and top[0][3] >= 1
    assert segments == ["答案"]


def test_consume_stream_skips_tool_call_message_blocks():
    tool_block = {
        "type": "tool_call",
        "id": "call_1",
        "name": "task",
        "args": {"subagent_type": "researcher"},
    }

    class _Msg:
        def __init__(self, text):
            self.text = text

    stream = _Stream([("messages", _Msg([tool_block])), ("tool_calls", _Tool("task", "researcher"))])
    segments = []
    deltas = []

    streaming.consume_stream_events(
        stream,
        {
            "on_subagent": lambda *a: None,
            "on_tool_call": lambda *a: None,
            "on_message_delta": lambda d: deltas.append(d),
            "on_message_end": lambda seg: segments.append(seg),
        },
    )

    assert deltas == []
    assert segments == []


def test_consume_stream_on_thinking_optional_key():
    """工单 06 共享 seam：可选第 6 键 on_thinking（v3 messages 投影 .reasoning 增量）。"""

    class _MsgT:
        def __init__(self, text, thinking):
            self.text = list(text)
            self.reasoning = list(thinking)

    events = []
    stream = _Stream([("messages", _MsgT("答案", "思考片段"))])
    streaming.consume_stream_events(
        stream,
        {
            "on_message_delta": lambda d: events.append(("delta", d)),
            "on_message_end": lambda s: events.append(("end", s)),
            "on_thinking": lambda d: events.append(("think", d)),
        },
    )
    # 思考增量在正文之前（模型先 reasoning 后 content）
    thinks = [t for k, t in events if k == "think"]
    assert "".join(thinks) == "思考片段"
    assert events.index(("think", "思")) < events.index(("delta", "答"))
    assert ("end", "答案") in events


def test_consume_stream_without_on_thinking_no_behavior_change():
    """未传 on_thinking = 思考通道不启用（CLI/TUI 现状零行为变化，TUI 已知问题①不回退）。"""

    class _MsgT:
        def __init__(self, text, thinking):
            self.text = list(text)
            self.reasoning = list(thinking)

    events = []
    stream = _Stream([("messages", _MsgT("答案", "思考"))])
    streaming.consume_stream_events(
        stream,
        {
            "on_message_delta": lambda d: events.append(("delta", d)),
            "on_message_end": lambda s: events.append(("end", s)),
        },
    )
    assert all(k != "think" for k, _ in events)
    assert ("end", "答案") in events


def test_consume_stream_on_thinking_delta_not_cancelled():
    class _MsgT:
        def __init__(self):
            self.text = []
            self.reasoning = list("长思考")

    events = []
    cancelled = {"flag": False}
    stream = _Stream([("messages", _MsgT())])
    streaming.consume_stream_events(
        stream,
        {
            "on_message_delta": lambda d: events.append(("delta", d)),
            "on_thinking": lambda d: events.append(("think", d)) or None,
        },
        is_cancelled=lambda: cancelled["flag"],
    )
    # 未取消时思考全量到达（取消抑制语义同正文 delta 通道）
    assert ("think", "长") in events


def test_run_agent_turn_replay_uses_checkpoint_config():
    class _Stream:
        def __init__(self):
            self.interrupted = False
            self.interrupts = None
            self.output = None

        def interleave(self, *kinds):
            if False:
                yield

    class FakeAgent:
        def __init__(self):
            self.calls = []

        def stream_events(self, payload, *, version, config, control=None):
            self.calls.append((payload, version, config))
            return _Stream()

    agent = FakeAgent()
    streaming.run_agent_turn(
        agent,
        "t",
        None,
        checkpoint_id="cid-0000000-aaaa",
        handle_interrupts=lambda _: None,
        callbacks={
            "on_subagent": lambda *a: None,
            "on_tool_call": lambda *a: None,
            "on_message_delta": lambda d: None,
        },
    )
    assert len(agent.calls) == 1
    payload, version, config = agent.calls[0]
    assert payload is None
    assert version == "v3"
    assert config["configurable"] == {"thread_id": "t", "checkpoint_ns": "", "checkpoint_id": "cid-0000000-aaaa"}


def test_run_agent_turn_replay_emits_saved_turn_without_stream():
    class FakeState:
        def __init__(self):
            self.config = {"configurable": {"checkpoint_id": "cid-input"}}
            self.metadata = {"source": "input"}
            self.values = {"messages": [type("A", (), {"type": "ai", "content": "saved-hello"})()]}
            self.next = ()

    class FakeAgent:
        def __init__(self):
            self.stream_calls = []

        def get_state_history(self, config=None):
            return iter([FakeState()])

        def stream_events(self, payload, *, version, config, control=None):
            self.stream_calls.append((payload, version, config))
            raise AssertionError("completed replay must not re-run stream_events")

    agent = FakeAgent()
    ends = []
    streaming.run_agent_turn(
        agent,
        "t",
        None,
        checkpoint_id="cid-input",
        handle_interrupts=lambda _: None,
        callbacks={
            "on_subagent": lambda *a: None,
            "on_tool_call": lambda *a: None,
            "on_message_delta": lambda d: None,
            "on_message_end": lambda t: ends.append(t),
        },
    )
    assert agent.stream_calls == []
    assert ends == ["saved-hello"]


def test_filter_pending_interrupts_skips_resolved():
    intr = type("I", (), {"value": {"action_requests": [{"name": "execute", "args": {"command": "ls"}}]}})()
    key = streaming.interrupt_action_key({"name": "execute", "args": {"command": "ls"}})
    assert streaming.filter_pending_interrupts([intr], {key}) == []
    assert len(streaming.filter_pending_interrupts([intr], set())) == 1


def test_run_agent_turn_abandon_calls_finalize():
    class _Stream:
        interrupted = True
        interrupts = [type("I", (), {"value": {"action_requests": [{"name": "execute", "args": {}}]}})()]
        output = None

        def interleave(self, *kinds):
            if False:
                yield

    class FakeAgent:
        checkpointer = None
        finalized = False

        def stream_events(self, payload, *, version, config, control=None):
            return _Stream()

    agent = FakeAgent()
    import src.commands as cmd

    original = cmd.finalize_turn

    def track_finalize(a, t, *args, **kwargs):
        agent.finalized = True
        return original(a, t, *args, **kwargs)

    cmd.finalize_turn = track_finalize
    try:
        ok = streaming.run_agent_turn(
            agent,
            "t",
            "hi",
            handle_interrupts=lambda _: None,
            callbacks={
                "on_subagent": lambda *a: None,
                "on_tool_call": lambda *a: None,
                "on_message_delta": lambda d: None,
            },
        )
    finally:
        cmd.finalize_turn = original

    assert ok.ok is False
    assert ok.termination_source == "interrupt-pending"  # #47
    assert agent.finalized is True


def test_run_agent_turn_reject_counts_in_tool_calls():
    """#goal 05: 全 reject 轮 _count_rejected_actions 补计 tool_calls_count（续跑门能看见）。"""
    import src.commands as cmd

    class _Intr:
        value = {"action_requests": [{"name": "execute", "args": {"command": "echo hi"}}]}

    class _StreamIntr:
        interrupted = True
        interrupts = [_Intr()]
        output = None

        def interleave(self, *kinds):
            if False:
                yield

    class _StreamOk:
        interrupted = False
        interrupts = None
        output = None

        def interleave(self, *kinds):
            if False:
                yield

    calls = {"n": 0}

    class FakeAgent:
        checkpointer = None

        def stream_events(self, payload, *, version, config, control=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return _StreamIntr()
            return _StreamOk()

    agent = FakeAgent()
    original = cmd.finalize_turn
    cmd.finalize_turn = lambda *a, **kw: None
    try:
        ok = streaming.run_agent_turn(
            agent,
            "t",
            "hi",
            handle_interrupts=lambda intr: {"decisions": [{"type": "reject"}]},
            callbacks={
                "on_subagent": lambda *a: None,
                "on_tool_call": lambda *a: None,
                "on_message_delta": lambda d: None,
            },
        )
    finally:
        cmd.finalize_turn = original

    assert ok.ok is True
    assert ok.outcome == "complete"
    assert ok.tool_calls_count == 1


def test_run_agent_turn_filtered_decisions_skip_reject_count():
    """#goal 05 守卫：decisions 数 ≠ action 数（TUI filter 后）→ 整体跳过，不误计。"""
    import src.commands as cmd

    class _Intr:
        value = {
            "action_requests": [
                {"name": "execute", "args": {"command": "echo a"}},
                {"name": "execute", "args": {"command": "echo b"}},
            ]
        }

    class _StreamIntr:
        interrupted = True
        interrupts = [_Intr()]
        output = None

        def interleave(self, *kinds):
            if False:
                yield

    class _StreamOk:
        interrupted = False
        interrupts = None
        output = None

        def interleave(self, *kinds):
            if False:
                yield

    calls = {"n": 0}

    class FakeAgent:
        checkpointer = None

        def stream_events(self, payload, *, version, config, control=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return _StreamIntr()
            return _StreamOk()

    agent = FakeAgent()
    original = cmd.finalize_turn
    cmd.finalize_turn = lambda *a, **kw: None
    try:
        # 2 actions vs 1 decision → 守卫触发，不计数
        ok = streaming.run_agent_turn(
            agent,
            "t",
            "hi",
            handle_interrupts=lambda intr: {"decisions": [{"type": "reject"}]},
            callbacks={
                "on_subagent": lambda *a: None,
                "on_tool_call": lambda *a: None,
                "on_message_delta": lambda d: None,
            },
        )
    finally:
        cmd.finalize_turn = original

    assert ok.ok is True
    assert ok.outcome == "complete"
    assert ok.tool_calls_count == 0


# ---------------------------------------------------------------------------
# tui-ux6 #03 — Esc 真切断：RunControl drain（ADR-0008）
# ---------------------------------------------------------------------------


class _DrainCtl:
    """假 control：记录 request_drain 调用。"""

    def __init__(self):
        self.drain_calls = 0
        self.reason = None

    def request_drain(self, reason):
        self.drain_calls += 1
        self.reason = reason


class _DrainStream:
    """假 stream：对齐真实 Pregel——drain 请求后的下一个 yield 边界抛 GraphDrained。

    检查点必须放在 yield 之后（生成器恢复时求值）：消费层在取到 item 的循环体里才请求
    drain，早于下一次 next()；若检查点在两个 yield 之间，会在 drain 请求之前被求值
    （off-by-one），GraphDrained 永远不触发。
    """

    def __init__(self, ctl):
        self.ctl = ctl

    def interleave(self, *kinds):
        yield ("messages", _Msg("ab"))
        if self.ctl.drain_calls > 0:
            from langgraph.errors import GraphDrained

            raise GraphDrained("user-cancel")
        yield ("messages", _Msg("cd"))
        if self.ctl.drain_calls > 0:
            from langgraph.errors import GraphDrained

            raise GraphDrained("user-cancel")


def test_consume_stream_cancel_requests_drain_and_suppresses_callbacks():
    """取消命中 → request_drain("user-cancel") 恰好一次 + 后续回调全部抑制 + GraphDrained 透传。

    时序对齐真实图：flag 在 item 1 收尾（on_message_end）后翻转；item 2 取出时
    top-check 请求 drain 并抑制 item 2 全部回调；再取下一项时流按图语义抛
    GraphDrained（_DrainStream 在 drain 已请求且无更多 item 时模拟）。
    """
    from langgraph.errors import GraphDrained

    ctl = _DrainCtl()
    flags = {"cancelled": False}
    deltas = []
    segments = []
    tool_calls = []
    cancelled_at = []

    def on_cancelled():
        cancelled_at.append(True)

    stream = _DrainStream(ctl)
    with pytest.raises(GraphDrained):
        streaming.consume_stream_events(
            stream,
            {
                "on_subagent": lambda *a: None,
                "on_tool_call": lambda n, *a: tool_calls.append(n),
                "on_message_delta": lambda d: deltas.append(d),
                "on_message_end": lambda seg: (
                    flags.__setitem__("cancelled", True),
                    segments.append(seg),
                ),
            },
            is_cancelled=lambda: flags["cancelled"],
            on_cancelled=on_cancelled,
            control=ctl,
        )
    assert ctl.drain_calls == 1
    assert ctl.reason == "user-cancel"
    assert deltas == ["a", "b"]  # 只消费到 item 1 的 delta
    assert segments == ["ab"]  # item 1 的 on_message_end 在取消前已发生
    assert tool_calls == []  # item 2（tool_calls）被 drain 抑制
    assert cancelled_at == [True]  # on_cancelled 只触发一次


def test_consume_stream_cancel_mid_delta_suppresses_partial_segment():
    """取消在 delta 循环中途命中 → 请求 drain 后本条 segment 不再发 on_message_end，
    后续 delta 不再消费，GraphDrained 透传。"""
    from langgraph.errors import GraphDrained

    class _MidDrainStream:
        def interleave(self, *kinds):
            yield ("messages", _Msg("abcd"))
            if ctl2.drain_calls > 0:
                raise GraphDrained("user-cancel")

    ctl2 = _DrainCtl()
    flags = {"cancelled": False}
    deltas = []
    segments = []

    def on_message_delta(d):
        deltas.append(d)
        if len(deltas) == 2:
            flags["cancelled"] = True

    with pytest.raises(GraphDrained):
        streaming.consume_stream_events(
            _MidDrainStream(),
            {
                "on_subagent": lambda *a: None,
                "on_tool_call": lambda *a: None,
                "on_message_delta": on_message_delta,
                "on_message_end": lambda seg: segments.append(seg),
            },
            is_cancelled=lambda: flags["cancelled"],
            control=ctl2,
        )
    assert ctl2.drain_calls == 1
    assert deltas == ["a", "b"]  # 取消后 "c"/"d" 不再消费
    assert segments == []  # 部分 segment 的 on_message_end 被抑制


def test_consume_stream_cancel_without_control_keeps_legacy_semantics():
    """control=None：取消命中立即返回（旧语义），不请求 drain、不吞异常。"""
    ctl = _DrainCtl()
    flags = {"cancelled": False}
    deltas = []
    segments = []

    stream = _DrainStream(ctl)
    consumed = streaming.consume_stream_events(
        stream,
        {
            "on_subagent": lambda *a: None,
            "on_tool_call": lambda *a: None,
            "on_message_delta": lambda d: deltas.append(d),
            "on_message_end": lambda seg: (
                flags.__setitem__("cancelled", True),
                segments.append(seg),
            ),
        },
        is_cancelled=lambda: flags["cancelled"],
        control=None,
    )
    assert ctl.drain_calls == 0
    assert deltas == ["a", "b"]
    assert segments == ["ab"]
    assert consumed == 2  # 旧语义立即返回，不继续消费 item 2


def test_run_agent_turn_drain_stops_after_single_slow_tool():
    """e2e（对标 scratch/probe_drain.py）：慢工具运行中取消 → drain 停图，
    第二次模型调用不发生，run_agent_turn 返回 False（cancel 而非异常上抛）。"""
    from deepagents import create_deep_agent
    from langchain_core.language_models.fake_chat_models import (
        FakeMessagesListChatModel,
    )
    from langchain_core.messages import AIMessage
    from langchain_core.tools import tool

    @tool
    def slow(name: str) -> str:
        """Slow tool for drain e2e."""
        time.sleep(2.0)
        return "tool done"

    class TProbe(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            model_calls.append(1)
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    model_calls: list = []
    model = TProbe(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "slow", "args": {"name": "x"}, "id": "c1"}]),
            AIMessage(content="finished"),
        ],
        messages=[],
    )
    agent = create_deep_agent(model=model, tools=[slow], checkpointer=None)

    flags = {"cancelled": False}

    def cancel_soon():
        time.sleep(0.3)
        flags["cancelled"] = True

    th = threading.Thread(target=cancel_soon)
    th.start()
    t0 = time.monotonic()
    ok = streaming.run_agent_turn(
        agent,
        "t-drain-e2e",
        "go",
        handle_interrupts=lambda _: None,
        callbacks={
            "on_subagent": lambda *a: None,
            "on_tool_call": lambda *a: None,
            "on_message_delta": lambda d: None,
        },
        is_cancelled=lambda: flags["cancelled"],
    )
    th.join(timeout=5)
    wall = time.monotonic() - t0
    assert ok.ok is False
    assert ok.termination_source == "user-cancel"  # #47
    # 判别性断言：旧代码会跑满两轮模型调用（慢工具后还有第二次 LLM 调用    # drain 语义下第二次模型调用不发生。
    # 判别断言：第二次 LLM 调用绝不发生。tui-ux10 看门狗使 drain 瞬间前移，
    # 第一次调用也可能未完成即被取消（0 次），故断言 <= 1。
    assert len(model_calls) <= 1
    assert wall < 3.5, f"drain 未真切断：wall={wall:.2f}s"

def test_drain_watchdog_requests_before_tool_end_item_arrives():  # noqa: C901
    """tui-ux10：慢工具运行中取消（无 item 到达窗口），看门狗立即 request_drain——
    不依赖 tool_end item 到达时机（CI langgraph 1.2.16 事件发射时序回归防御）。"""
    from unittest import mock

    import langgraph.runtime as _lg_runtime
    from deepagents import create_deep_agent
    from langchain_core.language_models.fake_chat_models import (
        FakeMessagesListChatModel,
    )
    from langchain_core.messages import AIMessage
    from langchain_core.tools import tool

    @tool
    def slow(name: str) -> str:
        """Slow tool for drain watchdog e2e."""
        time.sleep(2.0)
        return "tool done"

    class TProbe(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            model_calls.append(1)
            if len(model_calls) == 1:
                time.sleep(2.0)  # 模拟 LLM 首响延迟：取消后该窗口内无任何 item 发射
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    model_calls: list = []
    model = TProbe(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "slow", "args": {"name": "x"}, "id": "c2w"}]),
            AIMessage(content="finished"),
        ],
        messages=[],
    )
    agent = create_deep_agent(model=model, tools=[slow], checkpointer=None)

    req = {"calls": 0, "first_at": None}
    t0 = {"cancel": None}

    class _SpyRunControl:
        def __init__(self):
            self._reason = None

        def request_drain(self, reason="user-cancel"):
            self._reason = reason
            req["calls"] += 1
            if req["first_at"] is None:
                req["first_at"] = time.monotonic()

        @property
        def drain_requested(self):
            return self._reason is not None

        @property
        def drain_reason(self):
            return self._reason

    flags = {"cancelled": False}

    def cancel_soon():
        time.sleep(0.3)
        flags["cancelled"] = True
        t0["cancel"] = time.monotonic()

    th = threading.Thread(target=cancel_soon)
    with mock.patch.object(_lg_runtime, "RunControl", return_value=_SpyRunControl()):
        th.start()
        ok = streaming.run_agent_turn(
            agent,
            "t-watchdog-e2e",
            "go",
            handle_interrupts=lambda _: None,
            callbacks={
                "on_subagent": lambda *a: None,
                "on_tool_call": lambda *a: None,
                "on_message_delta": lambda d: None,
            },
            is_cancelled=lambda: flags["cancelled"],
        )
        th.join(timeout=5)
    assert ok.ok is False
    # 0 = 取消早于首模型调用启动（看门狗抢先 drain），同样合法；
    # 判别性在于绝不超过 1（无修复时 CI 上会跑满 2 次模型调用）。
    assert len(model_calls) <= 1
    assert req["calls"] >= 1
    # 无看门狗：取消（0.3s）后首次 drain 请求在首个 item 到达时（模型 2s 延迟之后，
    # 距取消 >1.0s）；有看门狗：取消命中后 ~50ms 内即请求 drain。
    assert req["first_at"] - t0["cancel"] < 1.0


def test_format_agent_error_id_string_branch():
    """网关 "Expected 'id' to be a string." / content part 类 400 → 专门指引
    （已自动清洗 + 新会话兜底），不再裸吐 BadRequest 通用文案。"""
    from src.streaming import format_agent_error

    class Fake400(Exception):
        pass

    out = format_agent_error(Fake400("openai BadRequestError: 400 Expected 'id' to be a string."))
    assert "自动清洗" not in out  # #186: 展示层不断言「已清洗」（清洗在下一轮 before_model 才落地）
    assert "下一轮" in out
    assert "/delete-session" in out
    out2 = format_agent_error(Fake400("Unsupported content part type: 'tool_call'"))
    assert "自动清洗" not in out2
    assert "下一轮" in out2


def test_format_agent_error_context_overflow_branch():
    """上下文超限 400 → 专属 overflow 文案，优先于通用 400 分支（msg 含 "400" 也不误配）。"""
    from src.streaming import format_agent_error

    class Fake400(Exception):
        pass

    out = format_agent_error(
        Fake400(
            "Error code: 400 - This model maximum context length is 131072 tokens. "
            "However, your prompt contains at least 131073 input tokens. "
            "(parameter=input_tokens, value=131073)"
        )
    )
    assert "上下文超限" in out
    assert "API 请求失败" not in out
    assert "已自动压缩" not in out  # #186: 显示层不断言压缩实际发生
    assert "开新会话" in out


def test_format_agent_error_generic_400_branch_unchanged():
    """普通 400（非超限）仍走通用文案，overflow 分支不误吞。"""
    from src.streaming import format_agent_error

    class Fake400(Exception):
        pass

    out = format_agent_error(Fake400("API request failed: 400 Bad Request: model not found"))
    assert "API 请求失败" in out
    assert "常见原因" in out
    assert "上下文超限" not in out


# ---- #186: API 错误分类结构化优先；数字偶然出现不误判；「修复是否成功」与展示文案分离 ----


def _make_api_exc(cls_name: str, msg: str, status_code=None, response_status=None):
    """构造伪 API 异常：可选 .status_code / .response.status_code 结构化字段（#186）。"""
    cls = type(cls_name, (Exception,), {})
    exc = cls(msg)
    if status_code is not None:
        exc.status_code = status_code
    if response_status is not None:
        class _Resp:
            status_code = response_status

        exc.response = _Resp()
    return exc


def test_format_agent_error_structured_auth_codes():
    """#186: 结构化 401/403（.status_code / .response.status_code / 异常类名）→ 鉴权失败，不依赖文本。"""
    from src.streaming import format_agent_error

    out = format_agent_error(_make_api_exc("OpenAIError", "网关拒绝了请求", status_code=401))
    assert "鉴权失败" in out and "API_KEY" in out
    out2 = format_agent_error(_make_api_exc("OpenAIError", "网关拒绝了请求", response_status=403))
    assert "鉴权失败" in out2
    out3 = format_agent_error(_make_api_exc("AuthenticationError", "invalid api key"))
    assert "鉴权失败" in out3


def test_format_agent_error_structured_400():
    """#186: 结构化 status_code=400 → 通用 400 文案，无需文本匹配。"""
    from src.streaming import format_agent_error

    out = format_agent_error(_make_api_exc("OpenAIError", "model not found", status_code=400))
    assert "API 请求失败" in out
    assert "上下文超限" not in out


def test_format_agent_error_coincidental_numbers_not_misjudged():
    """#186: 消息中偶然出现的 401/403/400（4032/4015/40021/4001）不误判为状态码。"""
    from src.streaming import format_agent_error

    out = format_agent_error(_make_api_exc("OpenAIError", "prompt 有 4032 tokens，超过上限 4015 一点"))
    assert "鉴权失败" not in out
    assert out == "OpenAIError: prompt 有 4032 tokens，超过上限 4015 一点"
    out2 = format_agent_error(
        _make_api_exc("OpenAIError", "maximum context length exceeded; 送了 40021 tokens，超 4001")
    )
    assert "上下文超限" in out2
    assert "鉴权失败" not in out2
    assert "API 请求失败" not in out2
    assert "已自动压缩" not in out2  # #186: 不断言修复发生


def test_format_agent_error_text_fallback_word_boundary():
    """#186: 文本兜底（供应商兼容）词边界保护——"401 -" 命中，"4032" 不命中。"""
    from src.streaming import format_agent_error

    out = format_agent_error(_make_api_exc("OpenAIError", "Error code: 401 - invalid access token"))
    assert "鉴权失败" in out


def test_format_agent_error_approval_exception_isolated():
    """#186: 审批异常（HITL ValueError）独立判定，消息含偶然数字也不落 4xx 兜底。"""
    from src.streaming import format_agent_error

    out = format_agent_error(ValueError("Decision type 'edit' is not allowed for tool execute (批次 4015)"))
    assert "审批决策" in out
    assert "鉴权失败" not in out
    assert "API 请求失败" not in out


def test_format_agent_error_sanitize_branch_no_fix_claim():
    """#186: 网关 400 清洗族只承诺下一轮自愈，不断言「已自动清洗」。"""
    from src.streaming import format_agent_error

    out = format_agent_error(_make_api_exc("OpenAIError", "400 Expected 'id' to be a string."))
    assert "自动清洗" not in out
    assert "下一轮" in out
    assert "/delete-session" in out


def test_run_agent_turn_when_predicate_sees_thread_local_tid():
    """Issue #8：run_agent_turn 入口 set 的 thread-local tid 在 when 求值点（_run_stream 同线程）可见。"""
    import src.commands as cmd
    from src.jump_in_queue import get_current_thread_id
    from src.permissions import build_permission_interrupts, proxy_on

    interrupt_on, state = build_permission_interrupts({})
    proxy_on(state, "t8")
    when_exec = interrupt_on["execute"]["when"]
    seen = {}

    class _Req:
        def __init__(self, args):
            self.tool_call = {"name": "execute", "args": args}

    class _Stream:
        interrupted = False
        interrupts = None
        output = None

        def interleave(self, *kinds):
            if False:
                yield

    class FakeAgent:
        checkpointer = None

        def stream_events(self, payload, *, version, config, control=None):
            seen["tid"] = get_current_thread_id()
            seen["safe"] = when_exec(_Req({"command": "git status"}))
            seen["danger"] = when_exec(_Req({"command": "rm -rf /"}))
            return _Stream()

    agent = FakeAgent()
    original = cmd.finalize_turn
    cmd.finalize_turn = lambda *a, **kw: None
    try:
        ok = streaming.run_agent_turn(
            agent, "t8", "hi",
            handle_interrupts=lambda _: None,
            callbacks={
                "on_subagent": lambda *a: None,
                "on_tool_call": lambda *a: None,
                "on_message_delta": lambda d: None,
            },
            permission_state=state,
        )
    finally:
        cmd.finalize_turn = original

    assert ok.ok is True
    assert seen["tid"] == "t8"
    assert seen["safe"] is False  # S 档：自动放行，不中断
    assert seen["danger"] is False  # D 档（#52 三档）：自动拦截（deny 而非 ask），不中断
    assert get_current_thread_id() is None  # finally 成对清理

# ---- #32: 上下文超限自动 /compact 反应层（run_agent_turn 公共接缝）----


class _OverflowAgent:
    """前 fail_times 次 stream 尝试抛 overflow 异常，之后返回空流。"""

    checkpointer = None

    def __init__(self, fail_times: int = 1):
        self.fail_times = fail_times
        self.stream_calls: list = []
        self.compact_calls: list = []
        self.compact_result = "已压缩上下文：原 4 条消息 → 摘要 10 字，旧历史已覆盖（仅消息层）"

    def stream_events(self, payload, *, version, config, control=None):
        self.stream_calls.append(payload)
        if self.fail_times > 0:
            self.fail_times -= 1
            raise ValueError(
                "Error code: 400 - This model maximum context length is 131072 tokens. "
                "However, your prompt contains at least 131073 input tokens."
            )
        return _Stream([])


def _run_with_auto_compact(agent, user_input, statuses, **kwargs):
    """run_agent_turn + monkeypatch compact（仅记录，不触真模型）。"""
    import src.commands as cmd

    orig_compact = cmd.compact

    def fake_compact(a, t, guide=None, permission_state=None):
        # #433: streaming 自动压缩透传 permission_state（会话绑定预算）——fake 同步契约
        agent.compact_calls.append(t)
        return agent.compact_result

    cmd.compact = fake_compact
    try:
        return streaming.run_agent_turn(
            agent,
            "t32",
            user_input,
            handle_interrupts=lambda _: None,
            callbacks={
                "on_subagent": lambda *a: None,
                "on_tool_call": lambda *a: None,
                "on_message_delta": lambda d: None,
                "on_status": statuses.append,
            },
            **kwargs,
        )
    finally:
        cmd.compact = orig_compact


def test_run_agent_turn_auto_compact_recovers_overflow():
    """#32: 超限 → 自动 /compact 成功 → 重放用户输入、任务继续 + UI 提示。"""
    agent = _OverflowAgent(fail_times=1)
    statuses: list = []
    ok = _run_with_auto_compact(agent, "请继续任务", statuses)
    assert ok.ok is True
    assert agent.compact_calls == ["t32"]
    assert any("已自动压缩" in s for s in statuses)
    assert len(agent.stream_calls) == 2
    assert agent.stream_calls[1] == {"messages": [{"role": "user", "content": "请继续任务"}]}


def test_run_agent_turn_auto_compact_second_overflow_falls_back():
    """#32: 压缩后仍超限（预算 1 次）→ 提示 + 上抛原异常（不死循环）。"""
    agent = _OverflowAgent(fail_times=99)
    statuses: list = []
    with pytest.raises(ValueError, match="maximum context length"):
        _run_with_auto_compact(agent, "hi", statuses, auto_compact_max_attempts=1)
    assert len(agent.compact_calls) == 1
    assert any("自动压缩后仍超限" in s for s in statuses)


def test_run_agent_turn_auto_compact_failure_falls_back():
    """#32 + #171 G3: compact 返回失败文案（未写回）→ 状态行提示、不再重试 stream，
    带标记异常 AutoCompactFailedError 上抛（携带原始超限异常 original）。"""
    agent = _OverflowAgent(fail_times=99)
    agent.compact_result = "消息太少（2 条；至少 4 条），无需压缩"
    statuses: list = []
    with pytest.raises(streaming.AutoCompactFailedError, match="自动压缩失败"):
        _run_with_auto_compact(agent, "hi", statuses)
    assert len(agent.compact_calls) == 1
    assert len(agent.stream_calls) == 1
    assert any("消息太少" in s for s in statuses)


def test_run_agent_turn_auto_compact_budget_failure_not_misreported():
    """#171 G3: 压不进预算（历史未改动）→ AutoCompactFailedError 携带原始超限异常；
    用户可见文案（失败提示 + 显示层短句）不含「已自动压缩」，且含 /delete-session。"""
    agent = _OverflowAgent(fail_times=99)
    agent.compact_result = (
        "上下文压缩失败（历史未改动）：compact prompt 超出 token 预算（估算 40000 > 预算 100），"
        "裁剪至骨架仍超限。"
        "\n解决指引：① 本会话历史过大，/compact 无法压回预算内——执行 /delete-session 开新会话；"
        "② 或调高 jarvis.json 的 context_limit 放宽预算。"
    )
    statuses: list = []
    with pytest.raises(streaming.AutoCompactFailedError) as err_info:
        _run_with_auto_compact(agent, "hi", statuses)
    err = err_info.value
    assert "maximum context length" in str(err.original)  # 携带原始超限异常
    assert len(agent.stream_calls) == 1  # 失败后不重试
    visible = " ".join(statuses + [streaming.format_agent_error(err)])
    assert "已自动压缩" not in visible
    assert "/delete-session" in visible


def test_run_agent_turn_auto_compact_disabled_no_compact():
    """#32: 开关关 → compact 零调用，overflow 直接上抛。"""
    agent = _OverflowAgent(fail_times=99)
    statuses: list = []
    with pytest.raises(ValueError, match="maximum context length"):
        _run_with_auto_compact(agent, "hi", statuses, auto_compact_on_overflow=False)
    assert not agent.compact_calls
    assert len(agent.stream_calls) == 1


def test_run_agent_turn_overflow_without_user_input_no_compact():
    """#32: replay 路径（user_input=None）超限 → 不自动 compact，直接上抛。"""
    agent = _OverflowAgent(fail_times=99)
    statuses: list = []
    with pytest.raises(ValueError, match="maximum context length"):
        _run_with_auto_compact(agent, None, statuses)
    assert not agent.compact_calls


def test_run_agent_turn_auto_compact_huge_history_trims_in_place(monkeypatch):
    """#169: 超大历史自动 compact——compact prompt 本身超模型预算时，裁剪循环
    （丢工具结果/减条数/降截断→骨架）保证 compact prompt 不超限，不再裸 400；
    自动压缩成功后回合继续。不 monkeypatch commands.compact（走真实裁剪路径），
    只压小预算逼裁剪循环生效。"""
    from langchain_core.messages import AIMessage, HumanMessage
    from langchain_core.messages.utils import count_tokens_approximately
    from langgraph.graph.message import REMOVE_ALL_MESSAGES

    import src.commands as cmd

    # 200×200 字超大历史（user/JARVIS 循环，~4 万字 → compact prompt 远超 400 预算）
    huge = []
    for i in range(100):
        huge.append(HumanMessage(content=f"用户问题 {i} " + "a" * 200))
        huge.append(AIMessage(content=f"JARVIS 回答 {i} " + "b" * 200))

    class _BudgetModel:
        """只记 prompt；预算由 commands._compact_token_budget 裁剪循环保证，永不 400。"""

        def __init__(self):
            self.prompts = []

        def invoke(self, msgs):
            self.prompts.append([m.content for m in msgs])
            return AIMessage(content="这是摘要内容")

    model = _BudgetModel()

    class _HugeAgent:
        checkpointer = None

        def __init__(self):
            self.stream_calls = []
            self.state_updates = []
            self._jarvis_model = model
            self._first_fail = True

        def stream_events(self, payload, *, version, config, control=None):
            self.stream_calls.append(payload)
            if self._first_fail:
                self._first_fail = False
                raise ValueError(
                    "Error code: 400 - This model maximum context length is 131072 tokens. "
                    "However, your prompt contains at least 131073 input tokens."
                )
            return _Stream([])

        def get_state(self, cfg, *a, **k):
            return type("Head", (), {"values": {"messages": huge}})()

        def update_state(self, cfg, values, as_node=None, **k):
            self.state_updates.append((cfg, values, as_node))

    agent = _HugeAgent()
    monkeypatch.setattr(cmd, "_compact_token_budget", lambda permission_state=None: 400)
    statuses: list = []
    ok = streaming.run_agent_turn(
        agent,
        "t169",
        "请继续",
        handle_interrupts=lambda _: None,
        callbacks={
            "on_subagent": lambda *a: None,
            "on_tool_call": lambda *a: None,
            "on_message_delta": lambda d: None,
            "on_status": statuses.append,
        },
    )
    assert ok.ok is True  # 自动压缩成功，任务继续（不 raise）
    assert any("已自动压缩" in s for s in statuses)
    assert len(agent.stream_calls) == 2  # 400 后重放用户输入
    assert agent.state_updates, "compact 成功应整表重写（REMOVE_ALL + 摘要）"
    cfg, values, as_node = agent.state_updates[0]
    assert as_node is None
    assert values["messages"][0].id == REMOVE_ALL_MESSAGES
    # 裁剪循环保证末次 compact prompt ≤ 预算（与 fake 同一估算口径）
    role, human = model.prompts[-1]
    assert count_tokens_approximately([role, human], chars_per_token=2.0) <= 400

# ---------- #24: LLM 调用 token 汇总（事件级汇总，含子代理会计） ----------


class _MsgU:
    """messages item 带 usage_metadata（v3 流式：usage 常在末 chunk，text 可为空）。"""

    def __init__(self, usage):
        self.text = []
        self.usage_metadata = usage


def _base_callbacks():
    return {
        "on_subagent": lambda *a: None,
        "on_tool_call": lambda *a: None,
        "on_message_delta": lambda d: None,
    }


def test_consume_stream_usage_accumulation():
    """#24: usage_metadata 汇总——delta = max(0, input - cached + output)，多条消息累加。"""
    u1 = {"input_tokens": 100, "output_tokens": 50, "input_token_details": {"cached_tokens": 40}}
    u2 = {"input_tokens": 30, "output_tokens": 10}
    stream = _Stream([("messages", _MsgU(u1)), ("messages", _MsgU(u2))])
    acc = {"delta_tokens": 0, "llm_calls": 0}
    streaming.consume_stream_events(stream, _base_callbacks(), usage_acc=acc)
    # 100-40+50=110；30+10=40 → 150
    assert acc == {"delta_tokens": 150, "llm_calls": 2}


def test_consume_stream_usage_skips_items_without_metadata():
    """#24: 无 usage_metadata 的 item（或 delta=0）不进汇总。"""
    stream = _Stream(
        [
            ("messages", _Msg("abc")),  # 无 usage_metadata 属性
            ("messages", _MsgU({"input_tokens": 0, "output_tokens": 0})),  # delta=0
        ]
    )
    acc = {"delta_tokens": 0, "llm_calls": 0}
    streaming.consume_stream_events(stream, _base_callbacks(), usage_acc=acc)
    assert acc == {"delta_tokens": 0, "llm_calls": 0}


def test_consume_stream_usage_not_counted_after_drain():
    """#24: 取消 drain 命中后跳过后续 item，不再计数。"""
    u1 = {"input_tokens": 100, "output_tokens": 50, "input_token_details": {"cached_tokens": 40}}
    u2 = {"input_tokens": 30, "output_tokens": 10}
    stream = _Stream([("messages", _MsgU(u1)), ("messages", _MsgU(u2))])
    calls = {"n": 0}

    def is_cancelled():
        seen = calls["n"]
        calls["n"] += 1
        return seen >= 1  # cancel visible from the 2nd item on

    def on_cancelled():
        pass

    acc = {"delta_tokens": 0, "llm_calls": 0}
    streaming.consume_stream_events(
        stream,
        _base_callbacks(),
        is_cancelled=is_cancelled,
        on_cancelled=on_cancelled,
        usage_acc=acc,
    )
    assert acc == {"delta_tokens": 110, "llm_calls": 1}


def test_consume_stream_usage_acc_default_none_zero_behavior():
    """#24: 不传 usage_acc → 默认 None 零行为变化（不异常、无副作用）。"""
    stream = _Stream([("messages", _MsgU({"input_tokens": 10, "output_tokens": 5}))])
    streaming.consume_stream_events(stream, _base_callbacks())


def test_run_agent_turn_last_usage_shape_with_llm_calls():
    """#24: 本轮含 LLM 调用（子代理会计同流）→ last_usage 为两键 dict。"""
    import src.commands as cmd

    class _StreamOk:
        interrupted = False
        interrupts = None
        output = None

        def interleave(self, *kinds):
            yield ("messages", _MsgU({"input_tokens": 100, "output_tokens": 50, "input_token_details": {"cached_tokens": 40}}))
            yield ("messages", _MsgU({"input_tokens": 30, "output_tokens": 10}))

    class FakeAgent:
        checkpointer = None

        def stream_events(self, payload, *, version, config, control=None):
            return _StreamOk()

    original = cmd.finalize_turn
    cmd.finalize_turn = lambda *a, **kw: None
    try:
        ok = streaming.run_agent_turn(
            FakeAgent(),
            "t",
            "hi",
            handle_interrupts=lambda intr: {"decisions": []},
            callbacks=_base_callbacks(),
        )
    finally:
        cmd.finalize_turn = original

    assert ok.ok is True
    assert ok.last_usage == {"delta_tokens": 150, "llm_calls": 2}


def test_run_agent_turn_last_usage_none_without_llm_calls():
    """#24: 本轮无 LLM 调用 item → last_usage 为 None。"""
    import src.commands as cmd

    class _StreamOk:
        interrupted = False
        interrupts = None
        output = None

        def interleave(self, *kinds):
            yield ("tool_calls", _Tool("read_file", "/a.md", output="x"))

    class FakeAgent:
        checkpointer = None

        def stream_events(self, payload, *, version, config, control=None):
            return _StreamOk()

    original = cmd.finalize_turn
    cmd.finalize_turn = lambda *a, **kw: None
    try:
        ok = streaming.run_agent_turn(
            FakeAgent(),
            "t",
            "hi",
            handle_interrupts=lambda intr: {"decisions": []},
            callbacks=_base_callbacks(),
        )
    finally:
        cmd.finalize_turn = original

    assert ok.ok is True
    assert ok.last_usage is None




def test_collect_interrupt_decisions_subagent_abandon_normalizes_reject():
    from src.streaming import collect_interrupt_decisions

    class _I:
        def __init__(self, value):
            self.value = value

    sub = {
        "action_requests": [{"name": "work", "args": {"n": 1}}, {"name": "work", "args": {"n": 2}}],
        "requester": {"subagent_name": "bot", "task_desc": "do work"},
    }
    main = {"action_requests": [{"name": "execute", "args": {"command": "ls"}}]}
    expected = {"decisions": [
        {"type": "reject", "message": "用户放弃本轮"},
        {"type": "reject", "message": "用户放弃本轮"},
    ]}
    assert collect_interrupt_decisions([_I(sub)], lambda inv: None) == expected  # 子代理放弃 → 归一化 reject
    assert collect_interrupt_decisions([_I(sub)], lambda inv: {"decision": "wat"}) == expected  # 未知决策串同路
    assert collect_interrupt_decisions([_I(main)], lambda inv: None) is None  # 主代理放弃 → None（回归）


def test_consume_stream_usage_recorder_gets_model_label():
    """#109: recorder 收到 (usage_metadata, 模型标签)；标签取 response_metadata 的 model_name，缺失为 None。"""
    u = {"input_tokens": 100, "output_tokens": 50}
    m1 = _MsgU(u)
    m1.response_metadata = {"model_name": "mimo-x"}
    m2 = _MsgU(u)
    seen = []
    stream = _Stream([("messages", m1), ("messages", m2)])
    streaming.consume_stream_events(
        stream, _base_callbacks(), usage_recorder=lambda um, label: seen.append((um, label))
    )
    assert seen == [(u, "mimo-x"), (u, None)]


def test_consume_stream_usage_recorder_only_no_acc():
    """#109: 仅 recorder（不传 usage_acc）模式正常，不影响既有汇总路径。"""
    u = {"input_tokens": 10, "output_tokens": 5}
    seen = []
    stream = _Stream([("messages", _MsgU(u))])
    streaming.consume_stream_events(
        stream, _base_callbacks(), usage_recorder=lambda um, label: seen.append((um, label))
    )
    assert seen == [(u, None)]


def test_run_agent_turn_records_usage_per_thread():
    """#109: run_agent_turn 按 thread 聚合 usage_metadata 进 usage 表；标签缺失归未标注桶。"""
    import src.commands as cmd
    import src.usage as usage

    class _StreamOk:
        interrupted = False
        interrupts = None
        output = None

        def interleave(self, *kinds):
            yield ("messages", _MsgU({"input_tokens": 100, "output_tokens": 50}))

    class FakeAgent:
        checkpointer = None

        def stream_events(self, payload, *, version, config, control=None):
            return _StreamOk()

    original = cmd.finalize_turn
    usage.clear()
    cmd.finalize_turn = lambda *a, **kw: None
    try:
        ok = streaming.run_agent_turn(
            FakeAgent(),
            "t-rec",
            "hi",
            handle_interrupts=lambda intr: {"decisions": []},
            callbacks=_base_callbacks(),
            usage_model_label="cfg-model",
        )
        assert ok.ok is True
        snap = usage.snapshot("t-rec")
        assert snap["models"]["cfg-model"]["input"] == 100
        assert snap["models"]["cfg-model"]["output"] == 50
        assert snap["last_input"] == 100

        usage.clear()
        ok = streaming.run_agent_turn(
            FakeAgent(),
            "t-rec",
            "hi",
            handle_interrupts=lambda intr: {"decisions": []},
            callbacks=_base_callbacks(),
            usage_model_label=None,
        )
    finally:
        cmd.finalize_turn = original

    assert ok.ok is True
    assert usage.UNLABELED in usage.snapshot("t-rec")["models"]


def test_i252_missing_tool_call_id_gateway_family():
    """#252 SW-L-3: 'missing field tool_call_id' 400（空/悬挂 tool_call_id 的
    触发面，before_model 可清洗）应识别为网关清洗族并给出自愈指引；措辞不承诺
    下一轮必然成功。"""
    from src.streaming import format_agent_error

    class Exc400(Exception):
        def __init__(self, m):
            super().__init__(m)
            self.status_code = 400

    out = format_agent_error(Exc400("HTTP 400: missing field tool_call_id"))
    assert "自愈" in out, "missing field tool_call_id 应走网关清洗族自愈文案"
    assert "下一轮" in out
    assert "/delete-session" in out
    assert "自动清洗" not in out
    out2 = format_agent_error(Exc400("HTTP 400: model not found"))
    assert "自愈" not in out2, "通用 400 不得给清洗族自愈文案"
