"""执行韧性层测试：错误分类、退避重试、步数软着陆、doom-loop 防御、工具异常兜底。"""
import json
from unittest.mock import patch

import pytest

from src import resilience, streaming

# ---------------------------------------------------------------- classify_error

def _exc(name: str, msg: str = "boom") -> Exception:
    return type(name, (Exception,), {})(msg)


@pytest.mark.parametrize(
    ("name", "msg", "expected"),
    [
        ("RateLimitError", "429 too many requests", "retryable"),
        ("APIConnectionError", "connection reset by peer", "retryable"),
        ("APITimeoutError", "request timed out", "retryable"),
        ("BadRequestError", "400 bad request", "retryable"),  # opencode 端点偶发 400
        ("InternalServerError", "500 server error", "retryable"),
        ("AuthenticationError", "invalid api key", "auth"),
        ("PermissionDeniedError", "403 forbidden", "auth"),
        ("BadRequestError", "context_length_exceeded: too many tokens", "context_overflow"),
        ("ValueError", "maximum context length 128k", "context_overflow"),
        ("RuntimeError", "insufficient_quota: billing", "fatal"),
        ("ValueError", "something else broke", "fatal"),
    ],
)
def test_classify_error_decision_table(name, msg, expected):
    assert resilience.classify_error(_exc(name, msg)) == expected


def test_classify_error_aborted():
    assert resilience.classify_error(KeyboardInterrupt()) == "aborted"
    assert resilience.classify_error(_exc("CancelledError", "task cancelled")) == "aborted"


# ---------------------------------------------------------------- 退避与重试

def test_backoff_delay_jitter_range_and_cap():
    for attempt in range(10):
        d = resilience.backoff_delay(attempt)
        base = min(resilience.RETRY_INITIAL_DELAY * resilience.RETRY_BACKOFF_FACTOR**attempt, 30.0)
        assert base * (1 - resilience.RETRY_JITTER) <= d <= base * (1 + resilience.RETRY_JITTER)


def test_backoff_delay_retry_after_wins_and_capped():
    assert resilience.backoff_delay(0, retry_after=8.0) >= 8.0
    assert resilience.backoff_delay(0, retry_after=999.0) <= resilience.RETRY_MAX_DELAY


def test_extract_retry_after_reads_headers():
    err = _exc("RateLimitError", "429")
    err.response = type("R", (), {"headers": {"retry-after": "7"}})()
    assert resilience.extract_retry_after(err) == 7.0
    assert resilience.extract_retry_after(ValueError("x")) is None


def test_with_retry_recovers_then_succeeds():
    sleeps: list[float] = []
    statuses: list[tuple[int, int, float]] = []
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise _exc("APIConnectionError", "connection reset")
        return "ok"

    result = resilience.with_retry(
        flaky,
        attempts=5,
        sleep=sleeps.append,
        on_status=lambda a, t, w: statuses.append((a, t, w)),
    )
    assert result == "ok"
    assert calls["n"] == 3
    assert len(sleeps) == 2
    assert statuses == [(1, 4, sleeps[0]), (2, 4, sleeps[1])]


def test_with_retry_fatal_raises_immediately():
    calls = {"n": 0}

    def fatal():
        calls["n"] += 1
        raise _exc("AuthenticationError", "401 unauthorized")

    with pytest.raises(Exception):
        resilience.with_retry(fatal, attempts=5, sleep=lambda s: None)
    assert calls["n"] == 1


def test_with_retry_exhausts_attempts():
    calls = {"n": 0}

    def always_retryable():
        calls["n"] += 1
        raise _exc("InternalServerError", "503 unavailable")

    with pytest.raises(Exception):
        resilience.with_retry(always_retryable, attempts=3, sleep=lambda s: None)
    assert calls["n"] == 3


# ---------------------------------------------------------------- 步数软着陆

from langchain.agents.middleware.types import ModelRequest  # noqa: E402
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage  # noqa: E402


def _model_request(a_steps: int, system: str = "BASE-PROMPT") -> ModelRequest:
    msgs: list = []
    for i in range(a_steps):
        msgs.append(AIMessage(content=f"step {i}"))
        msgs.append(HumanMessage(content="continue"))
    return ModelRequest(
        model=None,
        messages=msgs,
        system_message=SystemMessage(content=system),
        tools=[],
        state={"messages": []},
    )


def test_step_budget_no_reminder_when_far_from_budget():
    mw = resilience.StepBudgetMiddleware(max_steps=200)
    captured = {}

    def handler(req):
        captured["req"] = req
        return "resp"

    req = _model_request(a_steps=5)
    mw.wrap_model_call(req, handler)
    assert captured["req"].system_message.text == "BASE-PROMPT"


def test_step_budget_soft_lands_near_budget():
    max_steps = 20
    mw = resilience.StepBudgetMiddleware(max_steps=max_steps)
    captured = {}

    def handler(req):
        captured["req"] = req
        return "resp"

    # 已发生 max_steps - 2 步 → 剩余 ≤ SOFT_LAND_STEPS → 注入提醒
    req = _model_request(a_steps=max_steps - 2)
    mw.wrap_model_call(req, handler)
    text = captured["req"].system_message.text
    assert "BASE-PROMPT" in text  # 原 system 不丢
    assert "收敛当前进度" in text


def test_step_budget_hard_stop_when_exhausted():
    mw = resilience.StepBudgetMiddleware(max_steps=10)
    captured = {}

    def handler(req):
        captured["req"] = req
        return "resp"

    req = _model_request(a_steps=15)
    mw.wrap_model_call(req, handler)
    assert "禁止任何工具调用" in captured["req"].system_message.text


# ---------------------------------------------------------------- doom-loop

def _tool_request(name: str, args: dict):
    return type("Req", (), {"tool_call": {"id": "c1", "name": name, "args": args}})()


def test_doom_loop_third_failure_verbatim_content_user_notified(guard_notifies):
    """#347: 第 3 次同参失败工具结果零追加（模型侧零感知），用户侧收到通知。"""
    mw = resilience.DoomLoopMiddleware(threshold=3)

    def failing_handler(req):
        return ToolMessage(content="command failed", name="execute", tool_call_id="c1", status="error")

    req = _tool_request("execute", {"command": "pytest -q"})
    out1 = mw.wrap_tool_call(req, failing_handler)
    assert out1.content == "command failed"
    out2 = mw.wrap_tool_call(req, failing_handler)
    assert out2.content == "command failed"
    out3 = mw.wrap_tool_call(req, failing_handler)
    # AC：工具结果文本与守卫关闭时逐字一致（无任何追加文本）
    assert out3.content == "command failed"
    assert "禁止原样重试" not in out3.content
    # 用户侧收到通知（达阈值恰好一次）
    assert len(guard_notifies) == 1
    msg, tid = guard_notifies[0]
    assert "execute" in msg and "3 次" in msg


def test_doom_loop_success_resets_streak():
    mw = resilience.DoomLoopMiddleware(threshold=3)

    def handler_err(req):
        return ToolMessage(content="fail", name="execute", tool_call_id="c1", status="error")

    def handler_ok(req):
        return ToolMessage(content="ok", name="execute", tool_call_id="c1")

    req = _tool_request("execute", {"command": "pytest -q"})
    mw.wrap_tool_call(req, handler_err)
    mw.wrap_tool_call(req, handler_err)
    mw.wrap_tool_call(req, handler_ok)  # 成功清零（轮询合法）
    out = mw.wrap_tool_call(req, handler_err)
    #347: 结果零追加（成功清零后重新武装，也不会有任何附加文本）
    assert out.content == "fail"


def test_doom_loop_different_args_are_different_signatures():
    # #64 自动恢复：参数实质不同（token Jaccard < 0.5）→ 失败连击重新武装（S=1），
    # 软引导不叠加。注意：单字母值 token 集皆空（相似度 1.0），微调型参数仍算同签名。
    mw = resilience.DoomLoopMiddleware(threshold=3)

    def failing_handler(req):
        return ToolMessage(content="fail", name="execute", tool_call_id="c1", status="error")

    mw.wrap_tool_call(_tool_request("execute", {"command": "git status"}), failing_handler)
    mw.wrap_tool_call(_tool_request("execute", {"command": "curl example.com"}), failing_handler)
    out = mw.wrap_tool_call(_tool_request("execute", {"command": "git status"}), failing_handler)
    #347: 结果零追加（参数实质不同重新武装，也不会有任何附加文本）
    assert out.content == "fail"


def test_doom_loop_counts_execute_exit_code_failures(guard_notifies):
    """deepagents execute 失败时 status 仍是 success，失败只体现在内容尾部
    "[Command failed with exit code N]"——doom loop 必须识别这种失败形态（坦克大战事故）。
    #347: 识别照旧，但结果零追加、用户侧通知。"""
    mw = resilience.DoomLoopMiddleware(threshold=3)

    def exit_fail_handler(req):
        return ToolMessage(
            content="[stderr] 命令语法不正确。\n\nExit code: 1\n[Command failed with exit code 1]",
            name="execute",
            tool_call_id="c1",
        )  # status 默认 success

    req = _tool_request("execute", {"command": "mkdir /workspace/tmp-javis-demo"})
    mw.wrap_tool_call(req, exit_fail_handler)
    mw.wrap_tool_call(req, exit_fail_handler)
    out = mw.wrap_tool_call(req, exit_fail_handler)
    # AC：结果与守卫关闭时逐字一致（exit-code 失败形态仍被计数，但不追加文本）
    assert out.content == "[stderr] 命令语法不正确。\n\nExit code: 1\n[Command failed with exit code 1]"
    assert len(guard_notifies) == 1
    assert "3 次" in guard_notifies[0][0]


def test_doom_loop_command_succeeded_marker_is_success():
    mw = resilience.DoomLoopMiddleware(threshold=2)

    def exit_ok_handler(req):
        return ToolMessage(content="done\n[Command succeeded with exit code 0]", name="execute", tool_call_id="c1")

    req = _tool_request("execute", {"command": "echo ok"})
    out = None
    for _ in range(4):
        out = mw.wrap_tool_call(req, exit_ok_handler)
    #347: 成功形态零追加（[Command succeeded] 不算失败，计数恒零）
    assert out is not None and out.content == "done\n[Command succeeded with exit code 0]"


def test_doom_loop_exit_code_nonzero_triggers_at_threshold(guard_notifies):
    mw = resilience.DoomLoopMiddleware(threshold=2)

    def exit_fail_handler(req):
        return ToolMessage(content="boom\n[Command failed with exit code 2]", name="execute", tool_call_id="c1")

    req = _tool_request("execute", {"command": "bad"})
    mw.wrap_tool_call(req, exit_fail_handler)
    out = mw.wrap_tool_call(req, exit_fail_handler)
    # #347: 阈值照旧触发，但结果零追加、用户侧通知
    assert out.content == "boom\n[Command failed with exit code 2]"
    assert len(guard_notifies) == 1
    assert "2 次" in guard_notifies[0][0]


# ---------------------------------------------------------------- doom-loop 拦本次（拦「本次」+ 自动恢复，无永久锁）


def test_doom_loop_block_not_executed(guard_notifies):
    """8x 同名同参失败：handler 恰好执行 4 次；第 5-8 次拦「本次」（不执行），拦截连击 8 次出暂停信号。

    #347: 前 4 次失败结果零追加（用户侧通知 2 次）；拦截文案明确标注 harness 叫停、
    不冒充工具故障。"""
    mw = resilience.DoomLoopMiddleware()
    calls = []

    def exit_fail_handler(req):
        calls.append(1)
        return ToolMessage(content="boom\n[Command failed with exit code 1]", name="execute", tool_call_id="c1")

    req = _tool_request("execute", {"command": "stuck"})
    outs = [mw.wrap_tool_call(req, exit_fail_handler) for _ in range(8)]
    assert len(calls) == 4, "前 4 次真实执行，第 5-8 次拦本次"
    #347: 第 3/4 次失败结果与守卫关闭时逐字一致；用户侧通知 2 次
    assert outs[2].content == "boom\n[Command failed with exit code 1]"
    assert outs[3].content == "boom\n[Command failed with exit code 1]"
    assert len(guard_notifies) == 2
    for r in outs[4:]:
        assert r.status == "error"
        assert "[harness 拦截本次]" in r.content
        assert "连续 4 次" in r.content
        #347 AC：拦截文案明确标注 harness 叫停，不冒充工具错误
        assert "harness 叫停，不是工具故障" in r.content
    assert "这是第 2 次被拦截" not in outs[4].content
    assert "这是第 2 次被拦截" in outs[5].content
    assert "暂停信号" not in outs[6].content
    assert "暂停信号" in outs[7].content


def test_doom_loop_block_events():
    """on_streak 只外发执行过的 4 次失败；on_block 外发 4 次拦截（C=5..8，exact）。"""
    events, blocks = [], []
    mw = resilience.DoomLoopMiddleware(
        on_streak=lambda sig, failed, tid: events.append((sig, failed, tid)),
        on_block=lambda sig, tid, c, exact: blocks.append((sig, tid, c, exact)),
    )

    def fail(req):
        return ToolMessage(content="boom\n[Command failed with exit code 1]", name="execute", tool_call_id="c1")

    req = _tool_request("execute", {"command": "stuck"})
    for _ in range(8):
        mw.wrap_tool_call(req, fail)
    sig = ("execute", json.dumps({"command": "stuck"}, sort_keys=True))
    assert events == [(sig, True, "default")] * 4
    assert blocks == [(sig, "default", 5, True), (sig, "default", 6, True),
                      (sig, "default", 7, True), (sig, "default", 8, True)]


def test_doom_loop_on_call_observes_executed_calls():
    """#406: on_call 每个实际执行的调用外发一次（sig/args/结果指纹/thread_id）；拦本次路径不触发。"""
    calls = []
    mw = resilience.DoomLoopMiddleware(
        on_call=lambda sig, args, fp, tid: calls.append((sig, args, fp, tid)),
    )

    def fail(req):
        return ToolMessage(content="boom\n[Command failed with exit code 1]", name="execute", tool_call_id="c1")

    req = _tool_request("execute", {"command": "stuck"})
    for _ in range(8):
        mw.wrap_tool_call(req, fail)
    sig = ("execute", json.dumps({"command": "stuck"}, sort_keys=True))
    fp = resilience.result_fingerprint("boom\n[Command failed with exit code 1]")
    # 前 4 次真实执行 → 4 次观测；第 5-8 次拦本次（不经过 _post）→ 无观测
    assert calls == [(sig, {"command": "stuck"}, fp, "default")] * 4


def test_doom_loop_on_call_success_and_fingerprint():
    """#406: 成功调用同样触发 on_call；结果内容不同 → 指纹不同（result_fingerprint 同源复用）。"""
    fps = []
    mw = resilience.DoomLoopMiddleware(on_call=lambda sig, args, fp, tid: fps.append(fp))

    def ok_a(req):
        return ToolMessage(content="result-A", name="grep", tool_call_id="c1")

    def ok_b(req):
        return ToolMessage(content="result-B", name="grep", tool_call_id="c1")

    req = _tool_request("grep", {"pattern": "x"})
    mw.wrap_tool_call(req, ok_a)
    mw.wrap_tool_call(req, ok_b)
    assert fps == [
        resilience.result_fingerprint("result-A"),
        resilience.result_fingerprint("result-B"),
    ]


def test_doom_loop_on_call_exception_swallowed():
    """#406: on_call 观测器异常吞没（warning 留痕），工具结果与计数不受扰动。"""

    def bad(sig, args, fp, tid):
        raise RuntimeError("observer boom")

    mw = resilience.DoomLoopMiddleware(on_call=bad)

    def fail(req):
        return ToolMessage(content="boom", name="execute", tool_call_id="c1", status="error")

    req = _tool_request("execute", {"command": "x"})
    out = mw.wrap_tool_call(req, fail)
    assert out.content == "boom"


def test_doom_loop_on_call_default_none_no_effect():
    """#406: on_call 未配置（None）→ 零行为（旧行为逐字不变）。"""
    mw = resilience.DoomLoopMiddleware(threshold=2)

    def fail(req):
        return ToolMessage(content="boom", name="execute", tool_call_id="c1", status="error")

    req = _tool_request("execute", {"command": "x"})
    assert mw.wrap_tool_call(req, fail).content == "boom"


def test_doom_loop_drift_auto_recovers():
    """4 失败 + 2 拦截后，参数实质变化（Jaccard<0.5）自动恢复执行——无永久锁；失败重新武装 S=1。"""
    mw = resilience.DoomLoopMiddleware()
    calls = []

    def fail(req):
        calls.append(req.tool_call["args"])
        return ToolMessage(content="boom\n[Command failed with exit code 1]", name="execute", tool_call_id="c1")

    stuck = _tool_request("execute", {"command": "stuck"})
    for _ in range(6):
        out = mw.wrap_tool_call(stuck, fail)
    assert len(calls) == 4
    assert out.status == "error" and "[harness 拦截本次]" in out.content

    fresh = _tool_request("execute", {"command": "different --fresh-approach"})
    out_new = mw.wrap_tool_call(fresh, fail)
    assert len(calls) == 5, "漂移参数解除拦截（自动恢复）"
    assert "系统提示" not in out_new.content, "S 重新武装为 1，未达引导阈值"


def test_doom_loop_tiny_tweak_counts_identical():
    """添油式微调（--x 换 --y）：值级 token 抽取后参数集相同（相似度 1.0）→ 仍拦本次。"""
    assert resilience.arg_tokens({"command": "stuck --x"}) == frozenset({"stuck"})
    assert resilience.arg_tokens({"command": "stuck --y"}) == frozenset({"stuck"})
    assert resilience.token_similarity(
        resilience.arg_tokens({"command": "stuck --x"}),
        resilience.arg_tokens({"command": "stuck --y"}),
    ) == 1.0

    mw = resilience.DoomLoopMiddleware()

    def fail(req):
        return ToolMessage(content="boom\n[Command failed with exit code 1]", name="execute", tool_call_id="c1")

    x = _tool_request("execute", {"command": "stuck --x"})
    for _ in range(4):
        mw.wrap_tool_call(x, fail)
    out_y = mw.wrap_tool_call(_tool_request("execute", {"command": "stuck --y"}), fail)
    assert out_y.status == "error" and "[harness 拦截本次]" in out_y.content


def test_doom_loop_success_releases_signature():
    """漂移参数成功 → S=C=B 全清零 + 基线刷新；原参数调用恢复正常执行且无引导。"""
    mw = resilience.DoomLoopMiddleware()
    calls = []

    def fail(req):
        calls.append(1)
        return ToolMessage(content="boom\n[Command failed with exit code 1]", name="execute", tool_call_id="c1")

    def ok(req):
        return ToolMessage(content="done\n[Command succeeded with exit code 0]", name="execute", tool_call_id="c1")

    stuck = _tool_request("execute", {"command": "stuck"})
    for _ in range(5):
        mw.wrap_tool_call(stuck, fail)
    assert len(calls) == 4  # 第 5 次被拦

    fresh = _tool_request("execute", {"command": "different --fresh"})
    assert mw.wrap_tool_call(fresh, ok).content.startswith("done")

    out1 = mw.wrap_tool_call(stuck, ok)
    out2 = mw.wrap_tool_call(stuck, ok)
    assert out1.content.startswith("done") and "系统提示" not in out1.content
    assert out2.content.startswith("done") and "系统提示" not in out2.content


# ---------------------------------------------------------------- #27 on_streak 观测

def test_doom_loop_on_streak_observed_events():
    """#27: on_streak 只在观测路径发事件——拦本次线（执行 4 次后）下失败逐次外发；第 5 次拦本次路径不外发；成功发清零事件。"""
    events = []
    mw = resilience.DoomLoopMiddleware(
        threshold=3,
        on_streak=lambda sig, failed, tid: events.append((sig, failed, tid)),
    )

    def failing(req):
        return ToolMessage(content="boom\n[Command failed with exit code 1]", name="execute", tool_call_id="c1")

    req = _tool_request("execute", {"command": "stuck"})
    sig = ("execute", json.dumps({"command": "stuck"}, sort_keys=True))
    for _ in range(4):
        out = mw.wrap_tool_call(req, failing)
        assert out.content.startswith("boom")
    assert events == [(sig, True, "default")] * 4
    out5 = mw.wrap_tool_call(req, failing)
    assert out5.status == "error" and "[harness 拦截本次]" in out5.content
    assert len(events) == 4, "拦本次路径不发事件"

    def ok(req):
        return ToolMessage(content="ok\n[Command succeeded with exit code 0]", name="execute", tool_call_id="c1")

    out_ok = mw.wrap_tool_call(_tool_request("execute", {"command": "fresh"}), ok)
    assert out_ok.content.startswith("ok")
    assert events[-1] == (("execute", json.dumps({"command": "fresh"}, sort_keys=True)), False, "default")


def test_doom_loop_on_streak_emits_for_any_tool():
    """#27: 中间件不按工具名过滤——grep 3 连失败（status=error）也发 3 事件；execute 过滤是 goal 层职责。"""
    events = []
    mw = resilience.DoomLoopMiddleware(on_streak=lambda sig, failed, tid: events.append((sig, failed, tid)))

    def failing(req):
        return ToolMessage(content="no matches", name="grep", tool_call_id="c1", status="error")

    req = _tool_request("grep", {"pattern": "x"})
    for _ in range(3):
        mw.wrap_tool_call(req, failing)
    assert len(events) == 3
    assert all(failed is True for _, failed, _ in events)
    assert events[0][0] == ("grep", json.dumps({"pattern": "x"}, sort_keys=True))


def test_doom_loop_on_streak_callback_exception_swallowed():
    """#27: on_streak 回调异常吞没（best-effort 观测）——工具链结果原样返回，不逃逸。"""
    def boom(sig, failed, tid):
        raise RuntimeError("观测崩了")

    mw = resilience.DoomLoopMiddleware(threshold=3, on_streak=boom)

    def failing(req):
        return ToolMessage(content="fail", name="execute", tool_call_id="c1", status="error")

    out = mw.wrap_tool_call(_tool_request("execute", {"command": "x"}), failing)
    assert out.content == "fail"


def test_doom_loop_on_streak_thread_scope_from_state():
    """#27: tid 取自 request.state.configurable.thread_id（对象属性形态）——按归属线程外发。"""
    events = []
    mw = resilience.DoomLoopMiddleware(on_streak=lambda sig, failed, tid: events.append((sig, failed, tid)))

    class _Req:
        tool_call = {"id": "c1", "name": "execute", "args": {"command": "x"}}
        state = {"configurable": {"thread_id": "tx-1"}}

    def failing(req):
        return ToolMessage(content="fail", name="execute", tool_call_id="c1", status="error")

    mw.wrap_tool_call(_Req(), failing)
    assert events and events[0][2] == "tx-1"


# ---------------------------------------------------------------- #347 doom HITL 询问（计数归 harness、纠偏归人）


def _stateful_tool_request(name: str, args: dict, *, n_tool_calls: int = 1, thread_id: str = "t1"):
    """带 state 的真实形态 request：批次大小（messages 末条 tool_calls）与
    线程作用域（configurable.thread_id）均可读——询问路径的判定输入。"""
    tool_calls = [
        {"name": name, "args": args, "id": f"call-{i}", "type": "tool_call"}
        for i in range(n_tool_calls)
    ]
    msg = AIMessage(content="", tool_calls=tool_calls)
    state = {"messages": [msg], "configurable": {"thread_id": thread_id}}
    return type("Req", (), {"tool_call": tool_calls[0], "state": state})()


def _arm_doom(mw, req, handler, times=4):
    """先制造 times 次同参失败（S 达 block_at），第 times+1 次调用触发处置分派。"""
    for _ in range(times):
        mw.wrap_tool_call(req, handler)


def _failing_execute(req):
    return ToolMessage(content="boom\n[Command failed with exit code 1]", name="execute", tool_call_id="call-0")


def test_doom_ask_approve_executes_and_resets(monkeypatch):
    """AC：交互前端达阈值 → HITL 询问；批准 → 工具正常执行且计数清零。"""
    from src.permissions import enable_doom_hitl

    state = {}
    enable_doom_hitl(state)
    mw = resilience.DoomLoopMiddleware(permission_state=state)
    captured = {}

    def fake_interrupt(payload):
        captured["payload"] = payload
        return {"decisions": [{"type": "approve"}]}

    monkeypatch.setattr(resilience, "_doom_interrupt", fake_interrupt)
    calls = []

    def handler(req):
        calls.append(1)
        return _failing_execute(req)

    req = _stateful_tool_request("execute", {"command": "stuck"})
    _arm_doom(mw, req, handler)
    assert len(calls) == 4, "前 4 次真实执行（未达阈值）"
    out = mw.wrap_tool_call(req, handler)
    assert len(calls) == 5, "批准后第 5 次真实执行"
    # 计数清零：执行失败后从 S=1 重新武装（而非继续累加到 5）
    st = mw._state[("execute", "t1")]
    assert st["S"] == 1 and st["C"] == 1 and st["B"] == 0
    assert out.content == "boom\n[Command failed with exit code 1]"
    # 询问 payload 走 action_requests 形状（三前端零改动渲染）
    payload = captured["payload"]
    assert payload["action_requests"][0]["name"] == "execute"
    assert payload["action_requests"][0]["args"] == {"command": "stuck"}


def test_doom_ask_payload_carries_guard_note(monkeypatch):
    """询问 payload 的 note 携带 doom 上下文（「已同参连发 N 次」），经
    ToolInvocation.from_action 进入前端审批注记通道。"""
    from src import commands
    from src.permissions import enable_doom_hitl

    state = {}
    enable_doom_hitl(state)
    mw = resilience.DoomLoopMiddleware(permission_state=state)
    captured = {}

    def fake_interrupt(payload):
        captured["payload"] = payload
        return {"decisions": [{"type": "reject"}]}

    monkeypatch.setattr(resilience, "_doom_interrupt", fake_interrupt)
    req = _stateful_tool_request("execute", {"command": "stuck"})
    _arm_doom(mw, req, _failing_execute)
    mw.wrap_tool_call(req, _failing_execute)

    action = captured["payload"]["action_requests"][0]
    assert "已同参连发 4 次" in action["note"]
    # 前端渲染链：from_action 读入 note 字段
    inv = commands.ToolInvocation.from_action(action)
    assert inv.note == action["note"]
    assert inv.name == "execute"


def test_doom_ask_reject_returns_user_stop_label(monkeypatch):
    """AC：拒绝 → 结果明确标注用户叫停（不是伪造的工具错误），工具不执行。"""
    from src.permissions import enable_doom_hitl

    state = {}
    enable_doom_hitl(state)
    mw = resilience.DoomLoopMiddleware(permission_state=state)
    monkeypatch.setattr(
        resilience, "_doom_interrupt", lambda payload: {"decisions": [{"type": "reject"}]}
    )
    calls = []

    def handler(req):
        calls.append(1)
        return _failing_execute(req)

    req = _stateful_tool_request("execute", {"command": "stuck"})
    _arm_doom(mw, req, handler)
    out = mw.wrap_tool_call(req, handler)
    assert len(calls) == 4, "拒绝后工具不执行"
    assert out.status == "error"
    assert "[用户叫停]" in out.content
    assert "用户叫停，不是工具故障" in out.content
    assert "[harness 拦截本次]" not in out.content, "拒绝不冒充 harness 拦截"
    # goal 暂停语义保留：拒绝计入 B/C 连击 + on_block 外发
    st = mw._state[("execute", "t1")]
    assert st["B"] == 1 and st["C"] == 5


def test_doom_ask_reject_pause_signal_at_eight(monkeypatch):
    """用户反复拒绝 C>=8 → 拒绝结果附暂停信号（goal 自动暂停语义保留）。"""
    from src.permissions import enable_doom_hitl

    state = {}
    enable_doom_hitl(state)
    mw = resilience.DoomLoopMiddleware(permission_state=state)
    blocks = []
    mw._on_block = lambda sig, tid, c, exact: blocks.append(c)
    monkeypatch.setattr(
        resilience, "_doom_interrupt", lambda payload: {"decisions": [{"type": "reject"}]}
    )
    req = _stateful_tool_request("execute", {"command": "stuck"})
    _arm_doom(mw, req, _failing_execute)  # S=4, C=4
    outs = [mw.wrap_tool_call(req, _failing_execute) for _ in range(4)]  # C=5..8
    assert "暂停信号" not in outs[2].content
    assert "暂停信号" in outs[3].content, "C=8 拒绝附暂停信号"
    assert blocks == [5, 6, 7, 8], "on_block 随拒绝外发（goal 暂停 watch 消费）"


def test_doom_ask_edit_executes_with_new_args(monkeypatch):
    """编辑参数 = 实质变化：按新参数执行（新参数是新尝试），计数清零。"""
    from src.permissions import enable_doom_hitl

    state = {}
    enable_doom_hitl(state)
    mw = resilience.DoomLoopMiddleware(permission_state=state)
    monkeypatch.setattr(
        resilience,
        "_doom_interrupt",
        lambda payload: {
            "decisions": [
                {"type": "edit", "edited_action": {"name": "execute", "args": {"command": "git status"}}}
            ]
        },
    )
    seen = []

    def handler(req):
        seen.append(dict(req.tool_call["args"]))
        return _failing_execute(req)

    req = _stateful_tool_request("execute", {"command": "stuck"})
    _arm_doom(mw, req, handler)
    mw.wrap_tool_call(req, handler)
    assert seen[-1] == {"command": "git status"}, "第 5 次按编辑后参数执行"
    st = mw._state[("execute", "t1")]
    assert st["S"] == 1, "编辑执行失败后从 S=1 重新武装"


def test_doom_no_hitl_marker_blocks(monkeypatch):
    """headless/evals（state 无 doom_hitl 标记）→ 保持拦截路径，不询问。"""

    def boom(payload):
        raise AssertionError("无询问通道时不得 interrupt")

    monkeypatch.setattr(resilience, "_doom_interrupt", boom)
    mw = resilience.DoomLoopMiddleware(permission_state={})  # 无标记
    calls = []

    def handler(req):
        calls.append(1)
        return _failing_execute(req)

    req = _stateful_tool_request("execute", {"command": "stuck"})
    _arm_doom(mw, req, handler)
    out = mw.wrap_tool_call(req, handler)
    assert len(calls) == 4
    assert out.status == "error" and "[harness 拦截本次]" in out.content


def test_doom_sched_thread_blocks(monkeypatch):
    """定时任务 sched-* 线程即使共享带标记的 state 也保持拦截（无人审批）。"""
    from src.permissions import enable_doom_hitl

    def boom(payload):
        raise AssertionError("sched 线程不得 interrupt")

    monkeypatch.setattr(resilience, "_doom_interrupt", boom)
    state = {}
    enable_doom_hitl(state)
    mw = resilience.DoomLoopMiddleware(permission_state=state)
    req = _stateful_tool_request("execute", {"command": "stuck"}, thread_id="sched-task1")
    _arm_doom(mw, req, _failing_execute)
    out = mw.wrap_tool_call(req, _failing_execute)
    assert out.status == "error" and "[harness 拦截本次]" in out.content


def test_doom_multi_call_batch_blocks(monkeypatch):
    """多调用并行批次达阈值 → 保持拦截（flat resume 契约无法稳定分派多 interrupt）。"""

    def boom(payload):
        raise AssertionError("多调用批次不得 interrupt")

    monkeypatch.setattr(resilience, "_doom_interrupt", boom)
    from src.permissions import enable_doom_hitl

    state = {}
    enable_doom_hitl(state)
    mw = resilience.DoomLoopMiddleware(permission_state=state)
    req = _stateful_tool_request("execute", {"command": "stuck"}, n_tool_calls=2)
    _arm_doom(mw, req, _failing_execute)
    out = mw.wrap_tool_call(req, _failing_execute)
    assert out.status == "error" and "[harness 拦截本次]" in out.content


def test_doom_yolo_auto_approves_without_interrupt(monkeypatch):
    """YOLO 会话（免审批）下询问属审批形态 → 自动按批准处理，不弹问。"""
    from src.permissions import enable_doom_hitl, yolo_on

    def boom(payload):
        raise AssertionError("YOLO 下不得弹问")

    monkeypatch.setattr(resilience, "_doom_interrupt", boom)
    state = {}
    enable_doom_hitl(state)
    yolo_on(state, "t1")
    mw = resilience.DoomLoopMiddleware(permission_state=state)
    calls = []

    def handler(req):
        calls.append(1)
        return ToolMessage(content="done\n[Command succeeded with exit code 0]", name="execute", tool_call_id="call-0")

    req = _stateful_tool_request("execute", {"command": "stuck"})
    _arm_doom(mw, req, _failing_execute)  # 4 次失败执行（S=4）
    out = mw.wrap_tool_call(req, handler)
    assert len(calls) == 1, "YOLO 自动放行第 5 次执行（仅成功 handler 计数）"
    assert out.content.startswith("done")
    assert mw._state[("execute", "t1")]["S"] == 0, "成功后计数清零"


async def test_doom_ask_async_approve_executes(monkeypatch):
    """异步路径（awrap_tool_call）同语义：批准放行 + 计数清零。"""
    from src.permissions import enable_doom_hitl

    state = {}
    enable_doom_hitl(state)
    mw = resilience.DoomLoopMiddleware(permission_state=state)
    monkeypatch.setattr(
        resilience, "_doom_interrupt", lambda payload: {"decisions": [{"type": "approve"}]}
    )
    calls = []

    async def handler(req):
        calls.append(1)
        return _failing_execute(req)

    req = _stateful_tool_request("execute", {"command": "stuck"})
    for _ in range(4):
        await mw.awrap_tool_call(req, handler)
    assert len(calls) == 4
    out = await mw.awrap_tool_call(req, handler)
    assert len(calls) == 5
    assert out.content == "boom\n[Command failed with exit code 1]"
    assert mw._state[("execute", "t1")]["S"] == 1


# ---------------------------------------------------------------- run_agent_turn 重试集成

class _Stream:
    def __init__(self):
        self.interrupted = False
        self.interrupts = None
        self.output = None

    def interleave(self, *kinds):
        if False:
            yield


class FlakyAgent:
    """先抛一次 retryable，再正常返回流。"""

    checkpointer = None

    def __init__(self, exc):
        self.exc = exc
        self.calls = 0

    def stream_events(self, payload, *, version, config, control=None):
        self.calls += 1
        if self.calls == 1:
            raise self.exc
        assert config["recursion_limit"] >= 10
        return _Stream()


_CB = {
    "on_subagent": lambda *a: None,
    "on_tool_call": lambda *a: None,
    "on_message_delta": lambda d: None,
}


def test_run_agent_turn_retries_on_transient_error(monkeypatch):
    monkeypatch.setattr(resilience, "backoff_delay", lambda attempt, retry_after=None: 0.01)
    statuses = []
    cb = {**_CB, "on_status": statuses.append}
    agent = FlakyAgent(_exc("APIConnectionError", "connection reset"))
    ok = streaming.run_agent_turn(
        agent, "t", "hi", handle_interrupts=lambda _: None, callbacks=cb
    )
    assert ok.ok is True
    assert agent.calls == 2
    assert any("重试" in s for s in statuses)


def test_run_agent_turn_does_not_retry_auth_error(monkeypatch):
    called = {"sleep": 0}

    def no_sleep(_):
        called["sleep"] += 1

    monkeypatch.setattr(resilience, "backoff_delay", no_sleep)
    agent = FlakyAgent(_exc("AuthenticationError", "401 invalid api key"))
    with pytest.raises(Exception):
        streaming.run_agent_turn(
            agent, "t", "hi", handle_interrupts=lambda _: None, callbacks=dict(_CB)
        )
    assert agent.calls == 1
    assert called["sleep"] == 0


def test_run_agent_turn_recursion_error_lands_softly():
    from langgraph.errors import GraphRecursionError

    class ExplodingAgent:
        checkpointer = None

        def __init__(self):
            self.calls = 0

        def stream_events(self, payload, *, version, config, control=None):
            self.calls += 1
            raise GraphRecursionError("recursion limit reached")

    agent = ExplodingAgent()
    fallbacks = []
    statuses = []
    cb = {
        **_CB,
        "on_status": statuses.append,
        "on_message_delta": lambda d: None,
    }
    ok = streaming.run_agent_turn(
        agent,
        "t",
        "hi",
        handle_interrupts=lambda _: None,
        callbacks=cb,
        on_fallback_message=fallbacks.append,
        max_steps=77,
    )
    assert ok.ok is False
    assert any("步数超过上限 77" in s for s in statuses + fallbacks)


def test_run_agent_turn_uses_max_steps_config():
    class RecordingAgent(FlakyAgent):
        seen_configs = []

        def stream_events(self, payload, *, version, config, control=None):
            self.seen_configs.append(config)
            return super().stream_events(payload, version=version, config=config)

    agent = RecordingAgent(_exc("NeverRaised", "x"))
    with pytest.raises(Exception):
        streaming.run_agent_turn(
            agent, "t", "hi", handle_interrupts=lambda _: None, callbacks=dict(_CB), max_steps=123
        )
    assert agent.seen_configs[0]["recursion_limit"] == 123


# --------------------------------------------------- ToolErrorBoundaryMiddleware 单元


def test_tool_error_boundary_catches_sync():
    from langchain_core.messages import ToolMessage

    mw = resilience.ToolErrorBoundaryMiddleware()

    class FakeRequest:
        tool_call = {"name": "write_file", "id": "tc-1", "args": {"file_path": "/workspace/D:/tmp/x.py"}}

    def boom(_req):
        raise ValueError("Path:D:\\tmp\\x.py outside root directory: /workspace")

    result = mw.wrap_tool_call(FakeRequest(), boom)
    assert isinstance(result, ToolMessage)
    assert result.status == "error"
    assert "outside root directory" in result.content
    assert "ToolErrorBoundaryMiddleware" not in result.content  # 不能暴露中间件名
    assert "不要原样重试" in result.content


@pytest.mark.asyncio
async def test_tool_error_boundary_catches_async():
    from langchain_core.messages import ToolMessage

    mw = resilience.ToolErrorBoundaryMiddleware()

    class FakeRequest:
        tool_call = {"name": "edit_file", "id": "tc-2", "args": {"file_path": "/workspace/notes.txt"}}

    async def boom(_req):
        raise OSError("disk full")

    result = await mw.awrap_tool_call(FakeRequest(), boom)
    assert isinstance(result, ToolMessage)
    assert result.status == "error"
    assert "OSError: disk full" in result.content


def test_tool_error_boundary_passes_through_ok():
    mw = resilience.ToolErrorBoundaryMiddleware()

    class FakeRequest:
        tool_call = {"name": "read_file", "id": "tc-3", "args": {}}

    ok_msg = "file contents"

    def success(_req):
        from langchain_core.messages import ToolMessage

        return ToolMessage(content=ok_msg, tool_call_id="tc-3")

    result = mw.wrap_tool_call(FakeRequest(), success)
    assert result.content == ok_msg


# ---- agent-level integration：HITL 放行后越界写入 → 模型收到错误数据，继续 DONE


def test_tool_boundary_hilt_resume_no_crash():
    """复现真实事故链：模型用 /workspace/D:/tmp 路径写文件 → HITL 放行 →
    backend ValueError → 没有 ToolErrorBoundaryMiddleware 时整轮炸穿；
    有兜底后模型收到错误数据，继续对话到 DONE。"""
    import tempfile
    from pathlib import Path

    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from langgraph.types import Command

    from src.agent import build_agent
    from tests.conftest import make_fake_config

    tmp = Path(tempfile.mkdtemp())
    cfg = make_fake_config(tmp)

    # #10 后 virtual_mode=False，畸形虚拟前缀路径不再触发 backend ValueError；
    # 改用「write 已存在的目录」作为稳定的 backend 异常源。
    blocker = Path(str(cfg.project_root)) / "blocker"
    blocker.mkdir(parents=True, exist_ok=True)

    class ScriptedModel(BaseChatModel):
        """第 1 轮：write_file 一个已存在的目录（backend 必然报错）；第 2 轮：DONE。"""
        step: int = 0

        def bind_tools(self, tools, **kw):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kw):
            self.step += 1
            if self.step == 1:
                return ChatResult(generations=[ChatGeneration(message=AIMessage(
                    content="", tool_calls=[{
                        "name": "write_file",
                        "args": {"file_path": str(blocker), "content": "x"},
                        "id": "c1", "type": "tool_call",
                    }]
                ))])
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="DONE"))])

        @property
        def _llm_type(self):
            return "scripted"

    agent = build_agent(cfg, model=ScriptedModel())
    config = {"configurable": {"thread_id": "tb-hilt-1"}}

    # 第一轮：invoke → HITL 中断
    result = agent.invoke({"messages": [{"role": "user", "content": "go"}]}, config=config)
    interrupts = result.get("__interrupt__") if isinstance(result, dict) else None
    assert interrupts and len(interrupts) > 0, "应触发 HITL 中断"

    # 放行 resume
    result = agent.invoke(
        Command(resume={"decisions": [{"type": "approve"}]}),
        config=config,
    )

    # 断言：不再炸穿，模型收到错误数据并继续到 DONE
    messages = result["messages"]
    tool_msgs = [m for m in messages if type(m).__name__ == "ToolMessage"]
    assert len(tool_msgs) >= 1, "应有 ToolMessage（backend 错误数据）"
    assert tool_msgs[-1].status == "error"
    assert (
        "ValueError" in tool_msgs[-1].content
        or "outside root" in tool_msgs[-1].content
        or "Error writing file" in tool_msgs[-1].content
    )
    # 最后一条是模型的 DONE
    assert messages[-1].content == "DONE"


# ---- finalize 回归：fatal 异常后 finalize_turn 被调用


def test_run_agent_turn_finalize_on_fatal():
    with patch.object(streaming.commands, "finalize_turn") as mock_fin:
        with pytest.raises(Exception):
            streaming.run_agent_turn(
                FlakyAgent(_exc("ValueError", "fatal blow")),
                "thread-fin",
                "hi",
                handle_interrupts=lambda _: None,
                callbacks=_CB,
            )
        # 两次调用：①新轮次开始前清理上一轮 ②fatal 异常兜底
        assert mock_fin.call_count == 2


# ---------------------------------------------------------------- 步数上限强制交接


def test_run_agent_turn_force_handoff_on_recursion_error():
    """到顶不许摆烂：GraphRecursionError 时用 _jarvis_model 生成结构化交接。"""
    from langgraph.errors import GraphRecursionError

    class HandoffModel:
        def invoke(self, messages):
            last = messages[-1].content
            assert "结构化交接" in last
            return type("Resp", (), {"content": "1) 已完成 X\n2) 未完成 Y\n3) 建议 Z"})()

    class RecursionAgent:
        checkpointer = None

        def __init__(self):
            self.calls = 0
            self._jarvis_model = HandoffModel()

        def get_state(self, config):
            return type(
                "State",
                (),
                {"values": {"messages": [{"role": "user", "content": "task"}]}},
            )()

        def stream_events(self, payload, *, version, config, control=None):
            self.calls += 1
            raise GraphRecursionError("limit")

    agent = RecursionAgent()
    fallbacks = []
    statuses = []
    cb = {**_CB, "on_status": statuses.append, "on_message_delta": lambda d: None}
    ok = streaming.run_agent_turn(
        agent,
        "t",
        "hi",
        handle_interrupts=lambda _: None,
        callbacks=cb,
        on_fallback_message=fallbacks.append,
        max_steps=50,
    )
    assert ok.ok is False
    joined = "\n".join(fallbacks)
    assert "已完成 X" in joined and "建议 Z" in joined, "交接文本应输出给用户"
    assert any("步数超过上限 50" in s for s in statuses), "状态行提示上限"


def test_run_agent_turn_handoff_falls_back_without_model():
    """无 _jarvis_model（如旧测试桩）：回落到原提示，不崩。"""
    from langgraph.errors import GraphRecursionError

    class BareAgent:
        checkpointer = None

        def stream_events(self, payload, *, version, config, control=None):
            raise GraphRecursionError("limit")

    fallbacks = []
    statuses = []
    cb = {**_CB, "on_status": statuses.append, "on_message_delta": lambda d: None}
    ok = streaming.run_agent_turn(
        BareAgent(),
        "t",
        "hi",
        handle_interrupts=lambda _: None,
        callbacks=cb,
        on_fallback_message=fallbacks.append,
        max_steps=15,
    )
    assert ok.ok is False
    assert any("步数超过上限 15" in s for s in statuses + fallbacks)

# ---------------------------------------------------------------- 停滞防御（StagnationGuard）

_BASE = "长春 逐小时天气 10月25日 周日 每小时 气温 降水概率"


def _stagnation_ok_handler():
    def handler(req):
        return ToolMessage(
            content="result", name=req.tool_call["name"], tool_call_id="c1"
        )
    return handler


@pytest.fixture
def guard_notifies():
    """#347 守卫降噪：捕获达阈值的用户侧通知 (message, thread_id)。

    登记捕获函数、teardown 注销——未登记时守卫只打日志（现状通道）。
    """
    captured: list[tuple[str, str]] = []

    def fn(message: str, thread_id: str) -> None:
        captured.append((message, thread_id))

    resilience.register_guard_notifier(fn)
    try:
        yield captured
    finally:
        resilience.unregister_guard_notifier(fn)


def test_guard_notifier_registry_idempotent(guard_notifies):
    """同一函数重复登记只保留一份（通知恰好一次，不重复轰炸用户）。"""
    before = len(resilience._guard_notifiers)
    resilience.register_guard_notifier(resilience._guard_notifiers[-1])
    assert len(resilience._guard_notifiers) == before


def test_guard_notify_swallows_notifier_exceptions():
    """通知器故障吞没：一个 raise 不影响其余通知器，也不影响工具链。"""
    seen: list[str] = []

    def bad(message, thread_id):
        raise RuntimeError("toast exploded")

    def good(message, thread_id):
        seen.append(message)

    resilience.register_guard_notifier(bad)
    resilience.register_guard_notifier(good)
    try:
        resilience._notify_guard("msg", "t1")  # 不得 raise
    finally:
        resilience.unregister_guard_notifier(bad)
        resilience.unregister_guard_notifier(good)
    assert seen == ["msg"]


def test_guard_notify_always_logs(caplog):
    """未登记通知器（CLI/headless）也恒打日志——issue #347 的最低通道。"""
    import logging

    with caplog.at_level(logging.INFO):
        resilience._notify_guard("[守卫] x 已近似连发 4 次", "t-log")
    assert any("[guard]" in r.getMessage() and "t-log" in r.getMessage() for r in caplog.records)


def _stagnation_requests(thread_id=None):
    def make(name, args, req_id="c1"):
        req = type("Req", (), {"tool_call": {"id": req_id, "name": name, "args": args}})()
        if thread_id is not None:
            req.state = {"configurable": {"thread_id": thread_id}}
        return req
    return make


def test_arg_tokens_cjk_ascii_mixed_and_none():
    assert resilience.arg_tokens(None) == frozenset()
    toks = resilience.arg_tokens({"query": "长春 天气 2026"})
    assert "长春" in toks      # CJK 双字
    assert "2026" in toks      # ASCII 数字串
    assert "" not in toks


def test_arg_tokens_single_ascii_char_excluded():
    # key/value 均为单字母（<2 字符）-> 空 token 集
    assert resilience.arg_tokens({"a": "x"}) == frozenset()


def test_token_similarity_edge_cases():
    empty = frozenset()
    assert resilience.token_similarity(empty, empty) == 1.0
    assert resilience.token_similarity(empty, frozenset({"abc"})) == 0.0
    assert resilience.token_similarity(frozenset({"abc"}), empty) == 0.0
    assert resilience.token_similarity(frozenset({"abc"}), frozenset({"xyz"})) == 0.0
    # 单字母 ASCII 参数 -> 空 token 集 -> 双空相似度 1.0（不误判近似）
    assert resilience.token_similarity(
        resilience.arg_tokens({"query": "x"}), resilience.arg_tokens({"query": "y"})
    ) == 1.0


def test_arg_tokens_dotted_id_kept_whole():
    assert resilience.arg_tokens({"query": "my.tool.sub"}) == frozenset({"my.tool.sub"})


def test_arg_tokens_command_dotted_script_kept_whole():
    assert resilience.arg_tokens({"command": "python a.py"}) == frozenset({"python", "a.py"})


def test_token_similarity_empty_arg_dicts_similar():
    assert resilience.token_similarity(
        resilience.arg_tokens({"a": 1}), resilience.arg_tokens({"b": 1})
    ) == 1.0


def test_stagnation_guard_ignores_legitimate_polling(guard_notifies):
    # 合法轮询：各次调用 id 显著不同（Jaccard ≈ 3/7 < 0.5）→ streak 立即清零、零通知、
    # 工具永远执行；旧 3 位短数字 id 用例（Jaccard 恰 0.5）按新 0.5 阈值属「近似」，
    # 边界语义见 test_stagnation_guard_boundary_half_similarity_counts_near。
    mw = resilience.StagnationGuardMiddleware()
    make = _stagnation_requests()

    calls = []

    def handler(req):
        calls.append(req.tool_call["args"])
        return ToolMessage(content="ok", name="quick_search", tool_call_id="c1")

    for i in ("run-123-ab", "run-456-cd", "run-789-ef", "run-012-gh", "run-345-ij"):
        out = mw.wrap_tool_call(
            make("quick_search", {"job": "ci-status", "id": i}), handler
        )
        assert out.content == "ok"
    assert len(calls) == 5
    assert guard_notifies == []


def test_stagnation_guard_boundary_half_similarity_counts_near(guard_notifies):
    # Jaccard 恰 0.5（共享 job 词 + 单数字 id）：阈值判定 >= 0.5 视为「近似」，
    # streak 逐次累积（0,1,2,3,4），第 5 次（n=4）触发用户侧通知——
    # 固化 0.7→0.5 阈值切换的边界语义（0.5 恰为近似，不是实质变化）。
    mw = resilience.StagnationGuardMiddleware()
    make = _stagnation_requests()

    def handler(req):
        return ToolMessage(content="ok", name="quick_search", tool_call_id="c1")

    results = [
        mw.wrap_tool_call(
            make("quick_search", {"job": "ci-status", "id": i}), handler
        )
        for i in ("123", "456", "789", "101112", "202030")
    ]
    for r in results:
        assert r.content == "ok"  # #347: 结果永不追加文本（模型侧零感知）
    assert len(guard_notifies) == 1
    msg, tid = guard_notifies[0]
    assert "quick_search" in msg and "4 次" in msg
    assert tid == "default"


def test_stagnation_guard_user_notify_at_fourth_near_dup(guard_notifies):
    """近似参数第 5 次起用户侧通知（n=4）；前 4 次零通知；结果零追加；永不拦截。"""
    mw = resilience.StagnationGuardMiddleware()
    make = _stagnation_requests()
    seq = [_BASE, _BASE + " 2026", _BASE + " 2026年", _BASE + " 2026年10月", _BASE + " 2026年10月25日"]
    executed = []

    def handler(req):
        executed.append(req.tool_call["args"])
        return ToolMessage(content="result", name="quick_search", tool_call_id="c1")

    results = [
        mw.wrap_tool_call(make("quick_search", {"query": q}), handler) for q in seq
    ]
    assert len(executed) == 5
    for r in results:
        assert r.content == "result"  # #347: 软引导退出工具结果
    assert len(guard_notifies) == 1
    assert "4 次" in guard_notifies[0][0]


def test_stagnation_guard_never_blocks_all_calls_execute(guard_notifies):
    """7 连近似：全部真实执行（永不拦截）；第 5 次 n=4、第 7 次 n=6 各发一次用户通知。"""
    mw = resilience.StagnationGuardMiddleware()
    make = _stagnation_requests()
    seq = [
        _BASE,
        _BASE + " 2026",
        _BASE + " 2026年",
        _BASE + " 2026年10月",
        _BASE + " 2026年10月25日",
        _BASE + " 2026年10月25日 周日",
        _BASE + " 2026年10月25日 周日 逐小时",
    ]
    executed = []

    def handler(req):
        executed.append(req.tool_call["args"])
        return ToolMessage(content="result", name="quick_search", tool_call_id="c1")

    results = [
        mw.wrap_tool_call(make("quick_search", {"query": q}), handler) for q in seq
    ]
    assert len(executed) == 7, "所有调用都真实执行（永不拦截）"
    for r in results:
        assert r.status != "error"
        assert r.content == "result"
    # streak>=4 的每次调用都通知（与旧「每次追加软引导」同频，仅换通道）
    assert len(guard_notifies) == 3
    assert "4 次" in guard_notifies[0][0]
    assert "5 次" in guard_notifies[1][0]
    assert "6 次" in guard_notifies[2][0]


def test_stagnation_guard_reset_on_distinct_args(guard_notifies):
    mw = resilience.StagnationGuardMiddleware()
    make = _stagnation_requests()
    handler = _stagnation_ok_handler()
    for i in range(4):
        r = mw.wrap_tool_call(
            make("quick_search", {"query": [_BASE, _BASE + " 2026", _BASE + " 2026年", _BASE + " 2026年10月"][i]}),
            handler,
        )
        assert r.content == "result"
    assert guard_notifies == []
    out5 = mw.wrap_tool_call(
        make("quick_search", {"query": _BASE + " 2026年10月25日"}), handler
    )
    assert out5.content == "result"
    assert len(guard_notifies) == 1
    for i in range(3):
        r = mw.wrap_tool_call(
            make("quick_search", {"query": f"东京 地铁 路线 车站{i}"}), handler
        )
        assert r.content == "result"
    # 实质不同参数清零 streak 后，不再产生新通知
    assert len(guard_notifies) == 1


def test_stagnation_guard_tools_independent(guard_notifies):
    mw = resilience.StagnationGuardMiddleware()
    make = _stagnation_requests()
    handler = _stagnation_ok_handler()
    seqA = ["长春 逐小时天气 每小时 气温 降水概率"]
    seqA.append(seqA[0] + " 每小时")
    seqA.append(seqA[1] + " 温度")
    seqA.append(seqA[2] + " 周日 预报")
    seqA.append(seqA[3] + " 逐小时")
    seqB = ["特斯拉 股价 周线 收盘价 走势"]
    seqB.append(seqB[0] + " 收盘")
    seqB.append(seqB[1] + " 收盘 涨跌")
    seqB.append(seqB[2] + " 涨跌 幅度")
    seqB.append(seqB[3] + " 逐日")
    resA, resB = [], []
    for i in range(5):
        resA.append(mw.wrap_tool_call(make("quick_search", {"query": seqA[i]}), handler))
        resB.append(mw.wrap_tool_call(make("deep_search", {"query": seqB[i]}), handler))
    for r in resA + resB:
        assert r.content == "result"
    # 两工具各自第 5 次触发 → 各一条通知，消息带各自工具名
    assert len(guard_notifies) == 2
    tools = {m.split(" ")[1] for m, _ in guard_notifies}
    assert tools == {"quick_search", "deep_search"}


def test_stagnation_guard_thread_isolation(guard_notifies):
    mw = resilience.StagnationGuardMiddleware()
    make_a = _stagnation_requests(thread_id="a")
    make_b = _stagnation_requests(thread_id="b")
    handler = _stagnation_ok_handler()
    seq = [_BASE, _BASE + " 2026", _BASE + " 2026年", _BASE + " 2026年10月", _BASE + " 2026年10月25日"]
    res_a, res_b = [], []
    for i in range(5):
        res_a.append(mw.wrap_tool_call(make_a("quick_search", {"query": seq[i]}), handler))
        res_b.append(mw.wrap_tool_call(make_b("quick_search", {"query": seq[i]}), handler))
    for r in res_a + res_b:
        assert r.content == "result"
        assert r.status != "error"
    assert len(guard_notifies) == 2
    tids = {tid for _, tid in guard_notifies}
    assert tids == {"a", "b"}


def test_stagnation_guard_async_path(guard_notifies):
    import asyncio

    mw = resilience.StagnationGuardMiddleware()
    make = _stagnation_requests()
    seq = [
        _BASE,
        _BASE + " 2026",
        _BASE + " 2026年",
        _BASE + " 2026年10月",
        _BASE + " 2026年10月25日",
        _BASE + " 2026年10月25日 周日",
        _BASE + " 2026年10月25日 周日 逐小时",
    ]
    executed = []

    async def handler(req):
        executed.append(req.tool_call["args"])
        return ToolMessage(content="result", name="quick_search", tool_call_id="c1")

    async def run():
        return [
            await mw.awrap_tool_call(make("quick_search", {"query": q}), handler)
            for q in seq
        ]

    results = asyncio.run(run())
    assert len(executed) == 7
    for r in results:
        assert r.content == "result"  # 异步路径同样零追加
        assert r.status != "error"
    assert len(guard_notifies) == 3  # streak 4/5/6 各一次
    assert "4 次" in guard_notifies[0][0]


def test_stagnation_guard_changchun_report_regression(guard_notifies):
    mw = resilience.StagnationGuardMiddleware()
    make = _stagnation_requests()
    executed = 0

    def counting_handler(req):
        nonlocal executed
        executed += 1
        return ToolMessage(content="result", name="quick_search", tool_call_id="c1")

    q = _BASE
    seq = [
        q,
        q + " 2026",
        q + " 2026年",
        q + " 2026年10月",
        q + " 2026年10月25日",
        q + " 2026年10月25日 周日",
        q + " 2026年10月25日 周日 逐小时",
        q + " 2026年10月25日 周日 逐小时 天气",
        q + " 2026年10月25日 周日 逐小时 天气 预报",
    ]
    results = [
        mw.wrap_tool_call(make("quick_search", {"query": qq}), counting_handler)
        for qq in seq
    ]
    assert executed == 9
    for r in results:
        assert r.content == "result"  # #347: 上下文只留真实信息
        assert r.status != "error"
    # streak 4..8 各通知一次（与旧行为同频，仅通道从结果文本换成用户侧）
    assert len(guard_notifies) == 5
    assert "4 次" in guard_notifies[0][0]
    assert "8 次" in guard_notifies[-1][0]


# ---------------------------------------------------------------- 无进展守卫（NoProgressGuard，执行韧性四期）


def test_no_progress_guard_user_notify_on_tenth_no_output(guard_notifies):
    """连续 10 次空输出（<no output>）→ 第 10 次触发用户侧通知；1-9 次零通知；结果零追加；永不拦截。"""
    mw = resilience.NoProgressGuardMiddleware()
    make = _stagnation_requests()
    executed = []

    def handler(req):
        executed.append(1)
        return ToolMessage(content="<no output>", name="execute", tool_call_id="c1")

    results = [
        mw.wrap_tool_call(make("execute", {"command": "python x.py"}), handler)
        for _ in range(10)
    ]
    assert len(executed) == 10, "全部真实执行（永不拦截）"
    for r in results:
        assert r.content == "<no output>"  # #347: 提醒退出工具结果
    assert len(guard_notifies) == 1
    msg, tid = guard_notifies[0]
    assert "execute" in msg and "10 次" in msg
    assert tid == "default"


def test_no_progress_guard_user_notify_on_repeated_identical_results(guard_notifies):
    """相同非空结果：首调不算无进展，第 11 次调用通知（n=10）；永不拦截。"""
    mw = resilience.NoProgressGuardMiddleware()
    make = _stagnation_requests()
    executed = []

    def handler(req):
        executed.append(req.tool_call["args"])
        return ToolMessage(content="result", name="quick_search", tool_call_id="c1")

    results = [
        mw.wrap_tool_call(make("quick_search", {"query": f"q{i}"}), handler)
        for i in range(11)
    ]
    assert len(executed) == 11
    for r in results:
        assert r.content == "result"
    assert len(guard_notifies) == 1
    assert "10 次" in guard_notifies[0][0]


def test_no_progress_guard_progress_resets_streak(guard_notifies):
    """空→空→全新非空结果（清零）→空：第二次空 streak=1，全程无通知。"""
    mw = resilience.NoProgressGuardMiddleware()
    make = _stagnation_requests()
    contents = iter(["<no output>", "<no output>", "fresh data", "<no output>"])
    executed = 0

    def handler(req):
        nonlocal executed
        executed += 1
        return ToolMessage(content=next(contents), name="execute", tool_call_id="c1")

    results = [
        mw.wrap_tool_call(make("execute", {"command": "python x.py"}), handler)
        for _ in range(4)
    ]
    assert executed == 4
    for r in results:
        assert r.content in ("<no output>", "fresh data")
    assert guard_notifies == []


def test_no_progress_guard_thread_isolation(guard_notifies):
    """streak 按 thread 隔离：A 第 10 次出通知且全程真实执行，B 同工具首调无通知。"""
    mw = resilience.NoProgressGuardMiddleware()
    make_a = _stagnation_requests(thread_id="a")
    make_b = _stagnation_requests(thread_id="b")

    def handler(req):
        return ToolMessage(content="<no output>", name="execute", tool_call_id="c1")

    res_a = [
        mw.wrap_tool_call(make_a("execute", {"command": "x"}), handler)
        for _ in range(10)
    ]
    for r in res_a:
        assert r.content == "<no output>"
        assert r.status != "error"
    assert len(guard_notifies) == 1
    assert guard_notifies[0][1] == "a"
    r_b = mw.wrap_tool_call(make_b("execute", {"command": "x"}), handler)
    assert r_b.status != "error"
    assert len(guard_notifies) == 1  # B 首调不触发


def test_no_progress_guard_tool_isolation(guard_notifies):
    """streak 按工具名隔离：execute 攒到阈值前，read_file 首调不受影响。"""
    mw = resilience.NoProgressGuardMiddleware()
    make = _stagnation_requests()
    executed = []

    def handler(req):
        name = req.tool_call["name"]
        executed.append(name)
        if name == "execute":
            return ToolMessage(content="<no output>", name=name, tool_call_id="c1")
        return ToolMessage(content="file data", name=name, tool_call_id="c1")

    for _ in range(4):
        mw.wrap_tool_call(make("execute", {"command": "x"}), handler)
    r = mw.wrap_tool_call(make("read_file", {"file_path": "f.md"}), handler)
    assert "read_file" in executed
    assert r.status != "error"
    assert r.content == "file data"
    assert guard_notifies == []


# ---------------------------------------------------------------------------
# dotdir: 上下文压缩（deepagents 原生 SummarizationMiddleware 外置 + profile 触发）
# ---------------------------------------------------------------------------


def _c4_base():
    """自建临时目录纪律（本机 pytest tmp_path 基目录 WinError 5 污染）。"""
    import os
    import tempfile
    import uuid
    from pathlib import Path

    base = Path(tempfile.gettempdir()) / ("jarvis-mw-" + uuid.uuid4().hex[:12])
    base.mkdir(parents=True)
    (base / "jh").mkdir()
    old = os.environ.get("JARVIS_HOME")
    os.environ["JARVIS_HOME"] = str(base / "jh")
    return base, old


def _c4_restore(base, old_home):
    import os
    import shutil

    if old_home is None:
        os.environ.pop("JARVIS_HOME", None)
    else:
        os.environ["JARVIS_HOME"] = old_home
    shutil.rmtree(base, ignore_errors=True)


def _c4_find_summ(middleware):
    from deepagents.middleware.summarization import SummarizationMiddleware

    for mw in middleware or []:
        if isinstance(mw, SummarizationMiddleware):
            return mw
    return None


def test_make_model_context_limit_profile():
    base, old_home = _c4_base()
    try:
        from dataclasses import replace

        from src import agent
        from tests.conftest import make_fake_config

        cfg = make_fake_config(base)
        m = agent._make_model(replace(cfg, context_limit=131072))
        assert getattr(m, "profile", None) == {"max_input_tokens": 131072}

        m0 = agent._make_model(replace(cfg, context_limit=0))
        prof0 = getattr(m0, "profile", None)
        assert not prof0 or "max_input_tokens" not in prof0
    finally:
        _c4_restore(base, old_home)


def test_build_agent_summarization_externalizes_to_dotdir(monkeypatch):
    base, old_home = _c4_base()
    try:
        import src.agent as agent_mod
        from src.agent import build_agent, create_deep_agent
        from tests.conftest import make_fake_config
        from tests.test_agent import ToolCapableFake

        captured = {}

        def spy(**kwargs):
            captured.update(kwargs)
            return create_deep_agent(**kwargs)

        monkeypatch.setattr(agent_mod, "create_deep_agent", spy)
        build_agent(make_fake_config(base), model=ToolCapableFake(reply="ok"))
        # #194: 默认配置（keep_first=0 且 auto_compaction=0）不注入钉头层——
        # 压缩由 deepagents 原生层承接（base 树内部，不在 middleware kwarg）；断言为空，防双层回潮。
        assert _c4_find_summ(captured.get("middleware", [])) is None
        # 原生层用同一工厂 + 同一 model/backend（build_agent 传给 create_deep_agent 的实参）；
        # dotdir 外置契约不变。
        from deepagents.middleware.summarization import create_summarization_middleware

        nat = create_summarization_middleware(captured["model"], captured["backend"])
        assert nat._history_path_prefix == "/.jarvis/conversation_history"
        assert nat._media_prefix == "/.jarvis/conversation_history/media"
    finally:
        _c4_restore(base, old_home)


def test_build_agent_auto_compaction_trigger_tokens(monkeypatch):
    base, old_home = _c4_base()
    try:
        from dataclasses import replace

        import src.agent as agent_mod
        from src.agent import build_agent, create_deep_agent
        from tests.conftest import make_fake_config
        from tests.test_agent import ToolCapableFake

        captured = {}

        def spy(**kwargs):
            captured.update(kwargs)
            return create_deep_agent(**kwargs)

        monkeypatch.setattr(agent_mod, "create_deep_agent", spy)
        cfg = replace(make_fake_config(base), auto_compaction=130000)
        build_agent(cfg, model=ToolCapableFake(reply="ok"))
        sw = _c4_find_summ(captured.get("middleware", []))
        assert sw is not None
        assert sw._lc_helper.trigger == ("tokens", 130000)
        assert sw._history_path_prefix == "/.jarvis/conversation_history"
    finally:
        _c4_restore(base, old_home)


def test_build_agent_default_trigger_fraction_with_context_profile(monkeypatch):
    base, old_home = _c4_base()
    try:
        from dataclasses import replace

        import src.agent as agent_mod
        from src.agent import build_agent, create_deep_agent
        from tests.conftest import make_fake_config

        captured = {}

        def spy(**kwargs):
            captured.update(kwargs)
            return create_deep_agent(**kwargs)

        monkeypatch.setattr(agent_mod, "create_deep_agent", spy)
        cfg = replace(make_fake_config(base), context_limit=131072)
        build_agent(cfg)
        # #194: 默认配置不注入钉头层（断言为空，防双层回潮）；
        # 原生层承接触发：默认模型带 context profile（max_input_tokens）→ fraction 0.85。
        assert _c4_find_summ(captured.get("middleware", [])) is None
        from deepagents.middleware.summarization import create_summarization_middleware

        nat = create_summarization_middleware(captured["model"], captured["backend"])
        assert nat._lc_helper.trigger == ("fraction", 0.85)
    finally:
        _c4_restore(base, old_home)
