"""#182: streaming 回合生命周期与事件消费解耦——纯逻辑接缝回归测试。

覆盖 streaming.py 中从 consume_stream_events / collect_interrupt_decisions /
cli_prompt_action 提取出的纯事件适配与审批/收尾职责（#182 提取的接缝；
#302 D1 后审批簇「问人」UI 已外移 src.cli_approval，本文件相应切换引用），
断言钉住重构前的对外行为（消息顺序、{"decisions": [...]} 审批契约、
取消/drain 收尾语义、usage 累计）。只读 src，不修改 src。

纪律：全部 fake 纯内存（无 tmp_path / tempfile）。
"""
from src import cli_approval, commands, streaming
from src.streaming import (
    _SUBAGENT_ACTIVE,
    _SUBAGENT_DONE,
    REJECT_MESSAGE,
    _abandon_reject,
    _collect_one_action,
    _consume_check_cancel_drain,
    _ConsumeState,
    _dispatch_decision,
    _hook_resolution,
    _resolve_usage_metadata,
    _usage_delta,
    collect_interrupt_decisions,
    decision_from_choice,
    extract_reasoning,
    filter_pending_interrupts,
    iter_text_deltas,
)

# ---------------------------------------------------------------------------
# 共享 fake
# ---------------------------------------------------------------------------


class _Proj:
    """SyncTextProjection 双接口：__iter__ 出 delta 块；get() 出全量文本。"""

    def __init__(self, chunks):
        self._chunks = list(chunks)

    def __iter__(self):
        return iter(self._chunks)

    def get(self):
        return " ".join(self._chunks)

    def __str__(self):
        return " ".join(self._chunks)


class _FakeStream:
    def __init__(self, items):
        self._items = list(items)

    def interleave(self, *kinds):
        assert list(kinds) == ["messages", "tool_calls", "subagents"]
        return iter(self._items)


class _DrainControl:
    def __init__(self):
        self.requests = []

    def request_drain(self, reason):
        self.requests.append(reason)


def _msg(text, reasoning=None, usage=None, response_metadata=None, output=None):
    m = type(
        "M",
        (),
        {
            "text": text,
            "output": output,
            "usage_metadata": usage,
            "response_metadata": response_metadata,
        },
    )
    if reasoning is not None:
        m.reasoning = reasoning
    return m


def _tool(name, input="", output=None, error=None):
    return type("T", (), {"tool_name": name, "input": input, "output": output, "error": error})()


def _subagent(status, name="researcher", tool_calls=None):
    return type("S", (), {"status": status, "name": name, "tool_calls": tool_calls or []})()


def _inv(name="execute", args=None, requester=None):
    return type(
        "Inv",
        (),
        {"name": name, "args": args if args is not None else {}, "requester": requester},
    )()


def _exec_inv():
    return commands.ToolInvocation("execute", "git status", {"command": "git status"}, None)


def _cbs(events):
    return {
        "on_message_delta": lambda d: events.append(("delta", d)),
        "on_message_end": lambda s: events.append(("msg_end", s)),
        "on_tool_call": lambda n, a, e, o, d: events.append(("tool", n, a, e, o, d)),
        "on_subagent": lambda n, s, d: events.append(("sub", n, s, d)),
        "on_thinking": lambda d: events.append(("think", d)),
        "on_reasoning_end": lambda r: events.append(("reasoning_end", r)),
    }


def _read_seq(values):
    it = iter(values)

    def _read(prompt):
        # StopIteration -> EOFError，与 cli_prompt_action 内 _read 的包装语义一致
        try:
            return next(it)
        except StopIteration:
            raise EOFError

    return _read


def _interrupt(actions, **extra):
    value = {"action_requests": actions}
    value.update(extra)
    return type("I", (), {"value": value})()


def _out(kw):
    return type("O", (), {"additional_kwargs": kw})()


# ---------------------------------------------------------------------------
# interrupt_action_key / filter_pending_interrupts
# ---------------------------------------------------------------------------


def test_interrupt_action_key_explicit_id_wins():
    assert streaming.interrupt_action_key({"id": "x1", "name": "execute", "args": {"command": "git"}}) == "x1"


def test_interrupt_action_key_call_id_fallback():
    assert streaming.interrupt_action_key({"call_id": "c9", "name": "execute"}) == "c9"


def test_interrupt_action_key_args_sorted_json():
    got = streaming.interrupt_action_key({"name": "write_file", "args": {"b": 2, "a": 1}})
    assert got == 'write_file:{"a": 1, "b": 2}'


def test_interrupt_action_key_unknown_tool():
    assert streaming.interrupt_action_key({}) == "?:{}"


def test_filter_pending_none_and_empty():
    assert filter_pending_interrupts(None, None) == []
    assert filter_pending_interrupts([], {"a"}) == []


def test_filter_pending_keeps_only_unresolved():
    a, b, c = ({"id": "a"}, {"id": "b"}, {"id": "c"})
    interrupts = [_interrupt([a, b, c], requester={"subagent_name": "r"})]
    out = filter_pending_interrupts(interrupts, {"a", "c"})
    assert len(out) == 1
    assert out[0].value["action_requests"] == [b]
    assert out[0].value["requester"] == {"subagent_name": "r"}
    # 返回新对象；原对象不被突变
    assert out[0] is not interrupts[0]
    assert interrupts[0].value["action_requests"] == [a, b, c]


def test_filter_pending_all_resolved_empty():
    interrupts = [_interrupt([{"id": "z"}])]
    assert filter_pending_interrupts(interrupts, {"z"}) == []


# ---------------------------------------------------------------------------
# decision_from_choice
# ---------------------------------------------------------------------------


def test_decision_approve():
    assert decision_from_choice("approve", name="execute", args={"command": "x"}, permission_state=None) == {
        "type": "approve"
    }


def test_decision_reject_uses_reject_message():
    assert decision_from_choice("reject", name="execute", args=None, permission_state=None) == {
        "type": "reject",
        "message": REJECT_MESSAGE,
    }


def test_decision_always_approve_no_state_skips_persist():
    assert decision_from_choice("always_approve", name="execute", args=None, permission_state=None) == {
        "type": "approve"
    }


def test_decision_always_approve_state_calls_commands(monkeypatch):
    seen = []

    def fake(state, tool, args=None, prefix=None, pattern=None):
        seen.append((tool, args, prefix, pattern))

    monkeypatch.setattr(commands, "always_approve", fake)
    out = decision_from_choice("always_approve", name="execute", args={"command": "git"}, permission_state={"p": 1})
    assert out == {"type": "approve"}
    assert seen == [("execute", None, None, None)]


def test_decision_edit_with_edited_and_without():
    out = decision_from_choice("edit", name="write_file", args={"path": "/a"}, permission_state=None, edited={"path": "/b"})
    assert out == {"type": "edit", "edited_action": {"name": "write_file", "args": {"path": "/b"}}}
    out2 = decision_from_choice("edit", name="write_file", args={"path": "/a"}, permission_state=None, edited=None)
    assert out2 == {"type": "edit", "edited_action": {"name": "write_file", "args": {"path": "/a"}}}


def test_decision_unknown_returns_none():
    assert decision_from_choice("bogus", name="x", args=None, permission_state=None) is None


# ---------------------------------------------------------------------------
# _usage_delta / _resolve_usage_metadata
# ---------------------------------------------------------------------------


def test_usage_delta_basic():
    assert _usage_delta({"input_tokens": 10, "output_tokens": 5, "input_token_details": {"cached_tokens": 2}}) == 13


def test_usage_delta_negative_clamps_zero():
    assert _usage_delta({"input_tokens": 0, "output_tokens": 1, "input_token_details": {"cached_tokens": 5}}) == 0


def test_usage_delta_non_numeric_zero():
    assert _usage_delta({"input_tokens": "x", "output_tokens": "y"}) == 0


def test_usage_delta_details_not_dict_cached_zero():
    assert _usage_delta({"input_tokens": 2, "output_tokens": 1, "input_token_details": "junk"}) == 3


def test_resolve_usage_metadata_top_level_wins():
    item = _msg([], usage={"input_tokens": 1})
    item.output = _out({"usage_metadata": {"input_tokens": 99}})
    assert _resolve_usage_metadata(item) == {"input_tokens": 1}


def test_resolve_usage_metadata_output_fallback():
    item = _msg([], usage=None)
    item.output = type("O", (), {"usage_metadata": {"input_tokens": 7}})()
    assert _resolve_usage_metadata(item) == {"input_tokens": 7}


def test_resolve_usage_metadata_missing_none():
    assert _resolve_usage_metadata(_msg([], usage=None)) is None


# ---------------------------------------------------------------------------
# _consume_check_cancel_drain（取消/drain 纯决策）
# ---------------------------------------------------------------------------


def _state(cancelled, control=None, draining=False, on_cancelled=None):
    return _ConsumeState(
        callbacks={},
        is_cancelled=lambda: cancelled,
        control=control,
        on_cancelled=on_cancelled,
        draining=draining,
    )


def test_check_cancel_not_cancelled_no_side_effect():
    st = _state(False)
    assert _consume_check_cancel_drain(st) is False
    assert st.draining is False


def test_check_cancel_legacy_control_none_stops():
    hits = []
    st = _state(True, on_cancelled=lambda: hits.append(1))
    assert _consume_check_cancel_drain(st) is True
    assert hits == [1]
    assert st.draining is False


def test_check_cancel_control_requests_drain_and_continues():
    ctrl = _DrainControl()
    st = _state(True, control=ctrl)
    assert _consume_check_cancel_drain(st) is False
    assert ctrl.requests == ["user-cancel"]
    assert st.draining is True


def test_check_cancel_draining_repeat_no_second_request():
    ctrl = _DrainControl()
    st = _state(True, control=ctrl, draining=True)
    assert _consume_check_cancel_drain(st) is False
    assert ctrl.requests == []


# ---------------------------------------------------------------------------
# _consume_subagent_item（depth 记账 + 嵌套工具）
# ---------------------------------------------------------------------------


def test_subagent_set_constants():
    assert _SUBAGENT_ACTIVE == frozenset({"started", "running", "start"})
    assert _SUBAGENT_DONE == frozenset({"completed", "failed", "done", "error"})


def test_subagent_started_depth_increments_after_callback():
    events = []
    st = _ConsumeState(callbacks=_cbs(events), is_cancelled=lambda: False)
    streaming._consume_subagent_item(st, _subagent("started"))
    assert st.subagent_depth == 1
    assert events == [("sub", "researcher", "started", 1)]


def test_subagent_completed_callback_sees_pre_decrement_depth():
    events = []
    st = _ConsumeState(callbacks=_cbs(events), is_cancelled=lambda: False)
    st.subagent_depth = 1
    streaming._consume_subagent_item(st, _subagent("completed"))
    assert events == [("sub", "researcher", "completed", 1)]
    assert st.subagent_depth == 0


def test_subagent_done_without_active_clamps_zero():
    events = []
    st = _ConsumeState(callbacks=_cbs(events), is_cancelled=lambda: False)
    streaming._consume_subagent_item(st, _subagent("done"))
    assert events == [("sub", "researcher", "done", 0)]
    assert st.subagent_depth == 0


def test_subagent_nested_tool_calls_str_args():
    events = []
    st = _ConsumeState(callbacks=_cbs(events), is_cancelled=lambda: False)
    nested = type("TC", (), {"tool_name": "grep", "input": {"q": "x"}, "output": None, "error": None})()
    streaming._consume_subagent_item(st, _subagent("running", tool_calls=[nested]))
    assert events == [
        ("sub", "researcher", "running", 1),
        ("tool", "grep", str({"q": "x"}), False, None, 1),
    ]
    assert st.subagent_depth == 1


def test_subagent_unknown_status_depth_untouched():
    events = []
    st = _ConsumeState(callbacks=_cbs(events), is_cancelled=lambda: False)
    st.subagent_depth = 2
    streaming._consume_subagent_item(st, _subagent("weird"))
    assert st.subagent_depth == 2
    assert events == [("sub", "researcher", "weird", 2)]


# ---------------------------------------------------------------------------
# _consume_text_loops / iter_text_deltas
# ---------------------------------------------------------------------------


def test_text_loops_thinking_before_delta_and_segment():
    events = []
    st = _ConsumeState(callbacks=_cbs(events), is_cancelled=lambda: False)
    stopped, segment = streaming._consume_text_loops(st, _msg(["a", "b"], reasoning=_Proj(["t1", "t2"])))
    assert stopped is False
    assert segment == ["a", "b"]
    assert st.consumed == 2
    assert events == [("think", "t1"), ("think", "t2"), ("delta", "a"), ("delta", "b")]


def test_text_loops_draining_breaks_without_stop():
    events = []
    st = _ConsumeState(callbacks=_cbs(events), is_cancelled=lambda: False, draining=True)
    stopped, segment = streaming._consume_text_loops(st, _msg(["a", "b"]))
    assert stopped is False
    assert segment == []
    assert events == []


def test_text_loops_cancel_legacy_semantics():
    events = []
    hits = []
    st = _ConsumeState(callbacks=_cbs(events), is_cancelled=lambda: True, on_cancelled=lambda: hits.append(1))
    stopped, segment = streaming._consume_text_loops(st, _msg(["a"]))
    assert stopped is True
    assert segment == []
    assert hits == [1]


def test_iter_text_deltas_str_list_recursive():
    assert iter_text_deltas(["a", "", "b"]) == ["a", "b"]


def test_iter_text_deltas_skips_tool_blocks_keeps_text_blocks():
    chunks = [
        {"type": "tool_call", "name": "x"},
        {"type": "text", "text": "x"},
        {"type": "other", "text": "z"},
        ["n1", {"type": "text", "text": "n2"}],
    ]
    assert iter_text_deltas(chunks) == ["x", "n1", "n2"]


# ---------------------------------------------------------------------------
# consume_stream_events 端到端（消息顺序 / drain 抑制 / usage 记账）
# ---------------------------------------------------------------------------


def test_consume_e2e_event_order_and_usage():
    events = []
    m1 = _msg(
        ["a", "b"],
        reasoning=_Proj(["t1", "t2"]),
        usage={"input_tokens": 10, "output_tokens": 5, "input_token_details": {"cached_tokens": 2}},
    )
    grep = type("TC", (), {"tool_name": "grep", "input": {"q": "x"}, "output": None, "error": None})()
    items = [
        ("messages", m1),
        ("subagents", _subagent("started", tool_calls=[grep])),
        ("subagents", _subagent("completed")),
        ("tool_calls", _tool("write_file", input={"path": "/x"}, output="ok")),
        ("messages", _msg(["c"], usage={"input_tokens": 4, "output_tokens": 1})),
    ]
    acc = {"delta_tokens": 0, "llm_calls": 0}
    consumed = streaming.consume_stream_events(_FakeStream(items), _cbs(events), usage_acc=acc)
    assert consumed == 3
    assert events == [
        ("think", "t1"),
        ("think", "t2"),
        ("delta", "a"),
        ("delta", "b"),
        ("reasoning_end", "t1 t2"),
        ("msg_end", "ab"),
        ("sub", "researcher", "started", 1),
        ("tool", "grep", str({"q": "x"}), False, None, 1),
        ("sub", "researcher", "completed", 1),
        ("tool", "write_file", str({"path": "/x"}), False, "ok", 0),
        ("delta", "c"),
        ("msg_end", "c"),
    ]
    assert acc == {"delta_tokens": 18, "llm_calls": 2}


def test_consume_drain_suppresses_following_callbacks_and_finish():
    events = []
    cancel = {"flag": False}

    def on_delta(d):
        events.append(("delta", d))
        cancel["flag"] = True

    cbs = _cbs(events)
    cbs["on_message_delta"] = on_delta
    ctrl = _DrainControl()
    items = [
        ("messages", _msg(["a", "b"])),
        ("messages", _msg(["z"])),
    ]
    consumed = streaming.consume_stream_events(
        _FakeStream(items),
        cbs,
        is_cancelled=lambda: cancel["flag"],
        control=ctrl,
    )
    assert consumed == 1
    # drain 后 finish_message 被跳过（本 item 无 msg_end），后续 item 全跳过
    assert events == [("delta", "a")]
    assert ctrl.requests == ["user-cancel"]


def test_consume_usage_recorder_labels_from_response_metadata():
    seen = []
    items = [
        ("messages", _msg(["x"], usage={"input_tokens": 3, "output_tokens": 1}, response_metadata={"model_name": "m1"})),
        ("messages", _msg(["y"], usage={"input_tokens": 2, "output_tokens": 1})),
    ]
    consumed = streaming.consume_stream_events(
        _FakeStream(items),
        _cbs([]),
        usage_recorder=lambda um, label: seen.append((um.get("input_tokens"), label)),
    )
    assert consumed == 2
    assert seen == [(3, "m1"), (2, None)]


# ---------------------------------------------------------------------------
# extract_reasoning
# ---------------------------------------------------------------------------


def test_extract_reasoning_kwargs_content_priority_over_projection():
    item = _msg([], reasoning=_Proj(["p1", "p2"]), output=_out({"reasoning_content": "rc"}))
    assert extract_reasoning(item) == "rc"


def test_extract_reasoning_summary_parts_joined_newline():
    item = _msg([], output=_out({"reasoning": {"summary": [{"text": "  s1 "}, "s2", "", 7]}}))
    assert extract_reasoning(item) == "s1" + chr(10) + "s2"


def test_extract_reasoning_projection_get_hit():
    item = _msg([], reasoning=_Proj(["p1", "p2"]))
    assert extract_reasoning(item) == "p1 p2"


def test_extract_reasoning_projection_str_hit():
    class _P:
        def __str__(self):
            return "raw text"

    assert extract_reasoning(_msg([], reasoning=_P())) == "raw text"


def test_extract_reasoning_unspecialized_repr_rejected():
    class _U:
        def __repr__(self):
            return "<SyncTextProjection>"

    assert extract_reasoning(_msg([], reasoning=_U())) == ""


def test_extract_reasoning_absent_empty():
    assert extract_reasoning(_msg([])) == ""


# ---------------------------------------------------------------------------
# _dispatch_decision / _abandon_reject / _hook_resolution
# ---------------------------------------------------------------------------


def test_dispatch_approve_no_state():
    decisions = []
    out = _dispatch_decision(
        {"decision": "approve"}, _exec_inv(), 0,
        permission_state=None, on_always_approve=None, thread_id="t", decisions=decisions,
    )
    assert out == "ok"
    assert decisions == [{"type": "approve"}]


def test_dispatch_approve_with_state_no_proxy_side_effect():
    decisions = []
    state = {"p": 1}
    out = _dispatch_decision(
        {"decision": "approve"}, _exec_inv(), 0,
        permission_state=state, on_always_approve=None, thread_id="t", decisions=decisions,
    )
    assert out == "ok"
    assert decisions == [{"type": "approve"}]
    # review_last_record 键缺失返回 None，不消耗 proxy 预算
    assert state == {"p": 1}


def test_dispatch_reject_appends_reject_message():
    decisions = []
    out = _dispatch_decision(
        {"decision": "reject"}, _exec_inv(), 0,
        permission_state=None, on_always_approve=None, thread_id="t", decisions=decisions,
    )
    assert out == "ok"
    assert decisions == [{"type": "reject", "message": REJECT_MESSAGE}]


def test_dispatch_always_approve_defers_persistence(monkeypatch):
    """#350 两阶段提交（阶段一）：always_approve 收集期只登记意图，不立即调
    commands.always_approve（旧「点击即改共享 state」→ resume 重跑 when 谓词漂移
    → 决策数 ≠ 悬挂数 ValueError）。UI「已永久放行」回调仍即时；意图入 intents
    列表（载荷非上线键 always_approve_intents，resume 被成功消费后落盘）。"""
    seen = []
    on_ao = []

    def fake(state, tool, args=None, prefix=None, pattern=None):
        seen.append((tool, args, prefix, pattern))

    monkeypatch.setattr(commands, "always_approve", fake)
    inv = _exec_inv()
    decisions: list = []
    intents: list = []
    out = _dispatch_decision(
        {"decision": "always_approve", "prefix": "git"}, inv, 0,
        permission_state={"p": 1}, on_always_approve=on_ao.append,
        thread_id="t", decisions=decisions, intents=intents,
    )
    assert out == "ok"
    # 阶段一不持久化：state 变更与 jarvis.json 写延迟到 resume 被成功消费后
    assert seen == []
    assert on_ao == ["execute"]
    assert decisions == [{"type": "approve"}]
    assert intents == [
        {"tool": "execute", "args": {"command": "git status"}, "prefix": "git", "pattern": None}
    ]


def test_dispatch_always_approve_appends_approve_decision(monkeypatch):
    monkeypatch.setattr(commands, "always_approve", lambda *a, **k: True)
    decisions = []
    out = _dispatch_decision(
        {"decision": "always_approve"}, _exec_inv(), 0,
        permission_state=None, on_always_approve=None, thread_id="t", decisions=decisions,
    )
    assert out == "ok"
    assert decisions == [{"type": "approve"}]


def test_dispatch_edit_uses_decision_from_choice_shape():
    decisions = []
    inv = commands.ToolInvocation("write_file", "/x", {"path": "/x"}, None)
    out = _dispatch_decision(
        {"decision": "edit", "edited": {"path": "/y"}}, inv, 0,
        permission_state=None, on_always_approve=None, thread_id="t", decisions=decisions,
    )
    assert out == "ok"
    assert decisions == [{"type": "edit", "edited_action": {"name": "write_file", "args": {"path": "/y"}}}]


def test_dispatch_unknown_decision_mainline_aborts():
    decisions = []
    out = _dispatch_decision(
        {"decision": "bogus"}, _exec_inv(), 0,
        permission_state=None, on_always_approve=None, thread_id="t", decisions=decisions,
    )
    assert out == "abort"
    assert decisions == []


def test_dispatch_unknown_decision_subagent_abandon_breaks():
    decisions = []
    inv = _inv(requester={"subagent_name": "r"})
    out = _dispatch_decision(
        {"decision": "bogus"}, inv, 2,
        permission_state=None, on_always_approve=None, thread_id="t", decisions=decisions,
    )
    assert out == "break"
    assert len(decisions) == 2
    assert all(d["type"] == "reject" and d["message"] == "用户放弃本轮" for d in decisions)


def test_abandon_reject_normalizes_remaining():
    decisions = []
    _abandon_reject(decisions, _inv(), 3, "t")
    assert decisions == [{"type": "reject", "message": "用户放弃本轮"}] * 3


def test_hook_resolution_none_no_change():
    decisions = []
    assert _hook_resolution(None, _inv(), decisions, "t") is False
    assert decisions == []


def test_hook_resolution_allow():
    decisions = []
    assert _hook_resolution(("allow", None), _inv(), decisions, "t") is True
    assert decisions == [{"type": "approve"}]


def test_hook_resolution_deny_custom_message():
    decisions = []
    assert _hook_resolution(("deny", "自定义理由"), _inv(), decisions, "t") is True
    assert decisions == [{"type": "reject", "message": "自定义理由"}]


def test_hook_resolution_deny_default_message():
    decisions = []
    assert _hook_resolution(("deny", None), _inv(), decisions, "t") is True
    assert decisions == [{"type": "reject", "message": REJECT_MESSAGE}]


# ---------------------------------------------------------------------------
# _collect_one_action
# ---------------------------------------------------------------------------


def test_collect_one_action_mainline_abandon_aborts():
    decisions = []
    act = {"name": "execute", "args": {"command": "git"}}
    out = _collect_one_action(
        act, {"action_requests": [act]}, 0, 1,
        ask_action=lambda inv: None,
        permission_state=None, thread_id="t", on_always_approve=None, decisions=decisions,
    )
    assert out == "abort"
    assert decisions == []


def test_collect_one_action_subagent_abandon_breaks_with_rejects():
    decisions = []
    acts = [{"name": "grep", "args": {}}, {"name": "read_file", "args": {}}]
    out = _collect_one_action(
        acts[0],
        {"action_requests": acts, "requester": {"subagent_name": "r"}},
        0, 2,
        ask_action=lambda inv: None,
        permission_state=None, thread_id="t", on_always_approve=None, decisions=decisions,
    )
    assert out == "break"
    assert decisions == [{"type": "reject", "message": "用户放弃本轮"}] * 2


def test_collect_one_action_middle_index_remaining():
    decisions = []
    acts = [{"name": "a", "args": {}}, {"name": "b", "args": {}}, {"name": "c", "args": {}}]
    out = _collect_one_action(
        acts[1],
        {"action_requests": acts, "requester": {"subagent_name": "r"}},
        1, 3,
        ask_action=lambda inv: None,
        permission_state=None, thread_id="t", on_always_approve=None, decisions=decisions,
    )
    assert out == "break"
    assert len(decisions) == 2


def test_collect_one_action_approve_ok():
    decisions = []
    act = {"name": "execute", "args": {"command": "git"}}
    out = _collect_one_action(
        act, {"action_requests": [act]}, 0, 1,
        ask_action=lambda inv: {"decision": "approve"},
        permission_state=None, thread_id="t", on_always_approve=None, decisions=decisions,
    )
    assert out == "ok"
    assert decisions == [{"type": "approve"}]


# ---------------------------------------------------------------------------
# collect_interrupt_decisions（对外契约）
# ---------------------------------------------------------------------------


def test_collect_decisions_mainline_abandon_none():
    out = collect_interrupt_decisions([_interrupt([{"name": "execute", "args": {}}])], lambda inv: None)
    assert out is None


def test_collect_decisions_all_approve_shape():
    interrupts = [_interrupt([{"name": "a", "args": {}}, {"name": "b", "args": {}}])]
    out = collect_interrupt_decisions(interrupts, lambda inv: {"decision": "approve"})
    assert out == {"decisions": [{"type": "approve"}, {"type": "approve"}]}


def test_collect_decisions_subagent_abandon_full_rejects():
    acts = [{"name": "a", "args": {}}, {"name": "b", "args": {}}, {"name": "c", "args": {}}]
    out = collect_interrupt_decisions(
        [_interrupt(acts, requester={"subagent_name": "r"})], lambda inv: None, thread_id="t"
    )
    assert out is not None
    assert len(out["decisions"]) == 3
    assert all(d["type"] == "reject" and d["message"] == "用户放弃本轮" for d in out["decisions"])


def test_collect_decisions_with_permission_state_reject_still_works():
    state = {"permissions": {}}
    out = collect_interrupt_decisions(
        [_interrupt([{"name": "execute", "args": {"command": "git"}}])],
        lambda inv: {"decision": "reject"},
        permission_state=state,
        thread_id="t",
    )
    assert out == {"decisions": [{"type": "reject", "message": REJECT_MESSAGE}]}


def test_fallback_thread_id_vestigial_empty():
    assert streaming._fallback_thread_id(None) == ""
    assert streaming._fallback_thread_id({}) == ""
    assert streaming._fallback_thread_id({"thread_id": "t9"}) == "t9"


# ---------------------------------------------------------------------------
# cli_prompt_action（审批/收尾接缝，input_fn 驱动）
# ---------------------------------------------------------------------------


def test_cli_approve():
    out = cli_approval.cli_prompt_action(_exec_inv(), permission_state=None, input_fn=_read_seq(["y"]))
    assert out == {"decision": "approve"}


def test_cli_reject():
    out = cli_approval.cli_prompt_action(_exec_inv(), permission_state=None, input_fn=_read_seq(["n"]))
    assert out == {"decision": "reject"}


def test_cli_abandon():
    out = cli_approval.cli_prompt_action(_exec_inv(), permission_state=None, input_fn=_read_seq(["q"]))
    assert out is None


def test_cli_invalid_input_retries_case_insensitive(capsys):
    out = cli_approval.cli_prompt_action(_exec_inv(), permission_state=None, input_fn=_read_seq(["z", "Y"]))
    assert out == {"decision": "approve"}
    assert "无效输入" in capsys.readouterr().out


def test_cli_eof_safe_reject(capsys):
    out = cli_approval.cli_prompt_action(_exec_inv(), permission_state=None, input_fn=_read_seq([]))
    assert out == {"decision": "reject"}
    assert "安全拒绝" in capsys.readouterr().out


def test_cli_always_approve_non_gated_tool_no_persist(capsys):
    inv = commands.ToolInvocation("some_tool", "", {"k": "v"}, None)
    out = cli_approval.cli_prompt_action(inv, permission_state=None, input_fn=_read_seq(["a"]))
    assert out == {"decision": "always_approve"}
    assert "无法持久化" in capsys.readouterr().out


def test_cli_always_approve_execute_default_prefix():
    # #362: execute 走模式流——回车采纳系统建议模式 "git status *"
    out = cli_approval.cli_prompt_action(_exec_inv(), permission_state={}, input_fn=_read_seq(["a", ""]))
    assert out == {"decision": "always_approve", "pattern": "git status *"}


def test_cli_always_approve_execute_edit_pattern():
    # #362: 输入更短模式（覆盖本次调用）→ 采纳输入值
    out = cli_approval.cli_prompt_action(
        _exec_inv(), permission_state={}, input_fn=_read_seq(["a", "git *"])
    )
    assert out == {"decision": "always_approve", "pattern": "git *"}


def test_cli_always_approve_execute_wildcard_prefix():
    out = cli_approval.cli_prompt_action(_exec_inv(), permission_state={}, input_fn=_read_seq(["a", "全"]))
    assert out == {"decision": "always_approve", "prefix": "*"}


def test_cli_always_approve_execute_prefix_eof_reject(capsys):
    out = cli_approval.cli_prompt_action(_exec_inv(), permission_state={}, input_fn=_read_seq(["a"]))
    assert out == {"decision": "reject"}
    assert "安全拒绝" in capsys.readouterr().out


def test_cli_always_approve_subagent_execute_legacy_prefix():
    """#362 合规边界：子代理审批（requester）不学模式——execute 走旧前缀流
    （提示语为「命令前缀」而非模式流；回车=默认前缀 git）。"""
    inv = commands.ToolInvocation(
        "execute", "git status", {"command": "git status"},
        {"subagent_name": "researcher", "task_desc": "查状态"},
    )
    prompts: list[str] = []
    answers = iter(["a", ""])

    def _read(p):
        prompts.append(p)  # 提示语经 input_fn 参数传递（非 print），记录判别
        try:
            return next(answers)
        except StopIteration:
            raise EOFError

    out = cli_approval.cli_prompt_action(inv, permission_state={}, input_fn=_read)
    assert out == {"decision": "always_approve", "prefix": "git"}
    joined = "\n".join(prompts)
    # 旧前缀流提示在（「命令前缀」）；模式流专属提示不在（「将写回 jarvis.json」）
    assert "命令前缀" in joined and "将写回 jarvis.json" not in joined


def test_cli_always_approve_subagent_file_whole_tool():
    """#362 合规边界：子代理文件工具 → 旧整工具放行（无模式询问，
    输入序列只消耗 'a'；多读即 EOF 安全拒绝 → 断言失败）。"""
    inv = commands.ToolInvocation(
        "write_file", "/x", {"file_path": "/x", "content": "c"},
        {"subagent_name": "researcher", "task_desc": "写文件"},
    )
    out = cli_approval.cli_prompt_action(inv, permission_state={}, input_fn=_read_seq(["a"]))
    assert out == {"decision": "always_approve"}


def test_cli_always_approve_dangerous_refuses_save(capsys):
    """#362 打磨（裁定 4）：危险命令与 TUI/GUI 对齐（无建议档、按钮禁用）——
    [a] 拒绝存任何前缀/模式（堵死旧前缀流回车默认仍可存 "rm *" 的洞），
    提示后回主循环重选；仅 [y] 本次放行 / [n] 拒绝可用。"""
    inv = commands.ToolInvocation("execute", "rm -rf x", {"command": "rm -rf x"}, None)
    prompts: list[str] = []
    answers = iter(["a", "y"])

    def _read(p):
        prompts.append(p)
        try:
            return next(answers)
        except StopIteration:
            raise EOFError

    out = cli_approval.cli_prompt_action(inv, permission_state={}, input_fn=_read)
    assert out == {"decision": "approve"}, "危险命令 [a] 拒存后重选，y = 仅本次放行"
    assert "危险命令不支持持久放行" in capsys.readouterr().out
    # 未进入前缀/模式持久化流（两类持久化提示均含「将写回」）
    assert "将写回" not in "\n".join(prompts)


def test_cli_always_approve_safe_command_saves_pattern_as_usual():
    """#362 打磨（裁定 4）对照：安全命令 → 模式流照常（回车采纳建议模式）。"""
    inv = commands.ToolInvocation("execute", "git status", {"command": "git status"}, None)
    out = cli_approval.cli_prompt_action(inv, permission_state={}, input_fn=_read_seq(["a", ""]))
    assert out == {"decision": "always_approve", "pattern": "git status *"}


def test_cli_always_approve_dangerous_subagent_legacy_frozen():
    """#362 合规边界对照：子代理（requester）危险命令仍走旧前缀流——
    打磨的危险收敛仅主代理路径（子代理决策形状 #362 前逐字冻结）。"""
    inv = commands.ToolInvocation(
        "execute", "rm -rf x", {"command": "rm -rf x"},
        {"subagent_name": "researcher", "task_desc": "清理"},
    )
    out = cli_approval.cli_prompt_action(inv, permission_state={}, input_fn=_read_seq(["a", ""]))
    assert out == {"decision": "always_approve", "prefix": "rm"}


def test_cli_edit_keeps_blank_and_replaces_set():
    inv = commands.ToolInvocation("write_file", "/x", {"path": "/x", "content": "old"}, None)
    out = cli_approval.cli_prompt_action(inv, permission_state=None, input_fn=_read_seq(["e", "", "new"]))
    assert out == {"decision": "edit", "edited": {"path": "/x", "content": "new"}}


def test_cli_edit_eof_aborts_reject(capsys):
    inv = commands.ToolInvocation("write_file", "/x", {"path": "/x"}, None)
    out = cli_approval.cli_prompt_action(inv, permission_state=None, input_fn=_read_seq(["e"]))
    assert out == {"decision": "reject"}
    assert "参数编辑中止" in capsys.readouterr().out


def test_cli_noninteractive_stdin_safe_reject(monkeypatch, capsys):
    fake_stdin = type("FakeStdin", (), {"isatty": staticmethod(lambda: False)})()
    monkeypatch.setattr(cli_approval.sys, "stdin", fake_stdin)
    out = cli_approval.cli_prompt_action(_exec_inv(), permission_state=None, input_fn=None)
    assert out == {"decision": "reject"}
    assert "安全拒绝" in capsys.readouterr().out
