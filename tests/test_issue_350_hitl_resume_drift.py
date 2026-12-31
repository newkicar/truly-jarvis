"""Issue #350 回归：HITL resume 漂移——「永久放行」点击即改共享权限状态，
resume 重跑时 when 谓词漂移 → 决策数 ≠ 悬挂工具调用数 → ValueError。

根因（issue 正文，已对 langchain 1.3.18 site-packages 源码实证）：
langgraph resume 会从头重跑节点（「re-executing all logic」），
HumanInTheLoopMiddleware.after_model 重新求值 when 谓词；旧代码在决策收集
阶段（点击「永久放行」时）就调用 commands.always_approve 修改共享
permission_state + 写 jarvis.json → 重跑时被永久放行的调用退出中断集
（2→1）→ interrupt() 仍返回旧 resume 载荷（2 条决策）→
「Number of human decisions (2) does not match number of hanging tool
calls (1)」ValueError。官方文档同样警告 when 谓词必须在 resume 间稳定。

修复（两阶段提交，方向 1）：
- 阶段一（收集期）：collect_interrupt_decisions 只记录意图
  （always_approve_intents 键），不碰权限状态/不写 jarvis.json → when 稳定、
  中断集不缩水；
- 阶段二（resume 被成功消费后）：_apply_deferred_approvals 才落 state +
  jarvis.json；异常路径不落（fail-safe：规则不持久化，下轮重新审批）；
- _prepare_stream_io 上线前剥掉内部意图键（langchain 只读 decisions 键）。

三场景矩阵（与 issue 复现表一致，middleware 级，真实 build_permission_interrupts
+ 真实收集内核 + 真实 HumanInTheLoopMiddleware）：
① 单调用 + always-approve：旧代码点击即改状态 → 重跑 0 中断 → 中间件早退、
   resume 被静默丢弃（工具「碰巧」执行但审批流被绕过）；修复后审批流正常走完。
② 两调用 + 第一个 always-approve(git) + 第二个普通 approve(python)：旧代码
   逐字复现 ValueError；修复后两调用按决策执行。
③ 两调用 + 双 always-approve 同前缀(git)：旧代码重跑 0 中断、无错但审批流被
   绕过；修复后审批流正常走完。

纪律：全部 fake 纯内存 + .scratch 自建目录（禁用 tmp_path/tempfile）。
"""
import json
import os
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage

from src import commands, streaming
from src.permissions import build_permission_interrupts
from src.streaming import collect_interrupt_decisions

# ---------------------------------------------------------------------------
# 共享 fake / helpers
# ---------------------------------------------------------------------------


class _Suspend(Exception):
    """模拟 interrupt() 首次挂起（测试无 langgraph 运行时）。"""


class _InterruptSim:
    """模拟 langgraph interrupt/resume 语义：首次调用记录请求并挂起；
    resume 值就位后后续调用直接返回（节点从头重跑语义）。"""

    def __init__(self):
        self.requests = []
        self.resume_value = None

    def __call__(self, req):
        self.requests.append(req)
        if self.resume_value is None:
            raise _Suspend()
        return self.resume_value


def _runtime():
    return SimpleNamespace(
        context=None,
        stream_writer=None,
        store=None,
        execution_info=None,
        server_info=None,
    )


def _tool_call(name, args, cid):
    return {"name": name, "args": args, "id": cid, "type": "tool_call"}


GIT_CALL = _tool_call("execute", {"command": "git status"}, "c1")
PY_CALL = _tool_call("execute", {"command": "python run.py"}, "c2")
GIT_DIFF_CALL = _tool_call("execute", {"command": "git diff"}, "c3")


def _run_scenario(monkeypatch, calls, ask_results):
    """挂起 → 共享内核收集决策 → 模拟节点重跑 resume。

    返回 (sim, permission_state, payload, result, n_pending)；
    result 为 resume 重跑的 after_model 返回值（旧代码场景②在此抛 ValueError）。
    """
    import langchain.agents.middleware.human_in_the_loop as hitl_mod
    from langchain.agents.middleware.human_in_the_loop import HumanInTheLoopMiddleware

    # jarvis.json 写 stub 为 no-op（issue 纪律；worktree 无 jarvis.json，
    # 不 stub 则旧代码在收集期先炸 FileNotFoundError、遮住逐字 ValueError）。
    # 注意：只 stub 文件写——commands.always_approve 的 state 变更照常发生，
    # 漂移（when 谓词跨重跑不稳定）才能被忠实复现。
    monkeypatch.setattr("src.permissions.dump_permissions_json", lambda perms, path: None)

    interrupt_on, permission_state = build_permission_interrupts({})
    mw = HumanInTheLoopMiddleware(interrupt_on=interrupt_on)
    sim = _InterruptSim()
    monkeypatch.setattr(hitl_mod, "interrupt", sim)

    # 首次运行：模型发出 N 个工具调用 → HITL 挂起
    with pytest.raises(_Suspend):
        mw.after_model({"messages": [AIMessage(content="", tool_calls=list(calls))]}, _runtime())
    assert len(sim.requests) == 1
    n_pending = len(sim.requests[0]["action_requests"])

    # 决策收集（CLI/TUI/GUI 共享的 collect_interrupt_decisions 内核）
    answers = iter(ask_results)
    payload = collect_interrupt_decisions(
        [type("I", (), {"value": sim.requests[0]})()],
        lambda inv: next(answers),
        permission_state=permission_state,
        thread_id="t350",
    )
    assert payload is not None

    # resume 重跑：节点从头重跑，interrupt() 返回 resume 值
    sim.resume_value = payload
    ai2 = AIMessage(content="", tool_calls=[dict(c) for c in calls])
    result = mw.after_model({"messages": [ai2]}, _runtime())
    return sim, permission_state, payload, result, n_pending


def _scratch_dir() -> Path:
    """自建 scratch 目录（测试纪律：新测试禁用 tmp_path/tempfile）。"""
    d = Path(os.getcwd()) / ".scratch" / "issue350" / uuid.uuid4().hex[:10]
    os.makedirs(d, exist_ok=True)
    return d


# ---------------------------------------------------------------------------
# 场景矩阵（issue 复现表）——middleware 级红绿回归
# ---------------------------------------------------------------------------


def test_scenario_2_partial_always_approve_no_drift(monkeypatch):
    """场景②（核心红案）：两调用，第一个 always-approve(git) + 第二个普通 approve。

    旧代码：点击即改状态 → resume 重跑 when 漂移（git 调用退出中断集 2→1），
    旧 resume 载荷（2 决策）撞 langchain 校验 → ValueError 逐字复现。
    修复后：收集期不碰状态 → 中断集稳定（2→2），两调用按决策执行。
    """
    sim, _state, _payload, result, n_pending = _run_scenario(
        monkeypatch,
        [GIT_CALL, PY_CALL],
        [{"decision": "always_approve", "prefix": "git"}, {"decision": "approve"}],
    )
    # 核心不变量：when 谓词跨重跑稳定（中断集不缩水）
    assert len(sim.requests) == 2
    assert len(sim.requests[1]["action_requests"]) == n_pending == 2
    # 两调用按决策执行（无 ValueError，获批调用保留）
    assert result is not None
    names = [c["args"]["command"] for c in result["messages"][0].tool_calls]
    assert names == ["git status", "python run.py"]


def test_scenario_1_single_always_approve_goes_through_approval_flow(monkeypatch):
    """场景①：单调用 + always-approve。

    旧代码：点击即改状态 → 重跑中断集 1→0 → 中间件早退、resume 被静默丢弃
    （工具「碰巧」执行但审批流被绕过，result 为 None）。
    修复后：中断集稳定（1→1），审批流正常走完。
    """
    sim, _state, _payload, result, n_pending = _run_scenario(
        monkeypatch,
        [GIT_CALL],
        [{"decision": "always_approve", "prefix": "git"}],
    )
    assert len(sim.requests) == 2
    assert len(sim.requests[1]["action_requests"]) == n_pending == 1
    assert result is not None
    assert result["messages"][0].tool_calls[0]["args"]["command"] == "git status"


def test_scenario_3_dual_always_approve_same_prefix(monkeypatch):
    """场景③：两调用 + 双 always-approve 同前缀(git)。

    旧代码：点击即改状态 → 重跑中断集 2→0 → 无错但审批流被绕过（result None）。
    修复后：中断集稳定（2→2），审批流正常走完。
    """
    sim, _state, _payload, result, n_pending = _run_scenario(
        monkeypatch,
        [GIT_CALL, GIT_DIFF_CALL],
        [
            {"decision": "always_approve", "prefix": "git"},
            {"decision": "always_approve", "prefix": "git"},
        ],
    )
    assert len(sim.requests) == 2
    assert len(sim.requests[1]["action_requests"]) == n_pending == 2
    assert result is not None
    assert len(result["messages"][0].tool_calls) == 2


# ---------------------------------------------------------------------------
# 两阶段提交——阶段一：收集期只记意图，不碰状态
# ---------------------------------------------------------------------------


def test_collect_defers_always_approve_intent(monkeypatch):
    """收集期不调 commands.always_approve、不改权限状态，意图入载荷。"""
    calls = []
    monkeypatch.setattr(commands, "always_approve", lambda *a, **k: calls.append(a))
    _interrupt_on, state = build_permission_interrupts({})
    acts = [
        {"name": "execute", "args": {"command": "git status"}},
        {"name": "execute", "args": {"command": "python run.py"}},
    ]
    answers = iter([{"decision": "always_approve", "prefix": "git"}, {"decision": "approve"}])
    hinted = []
    payload = collect_interrupt_decisions(
        [type("I", (), {"value": {"action_requests": acts}})()],
        lambda inv: next(answers),
        permission_state=state,
        thread_id="t350",
        on_always_approve=hinted.append,
    )
    # 状态未动：execute 仍是 "ask" 字符串规则（未升格规则集、无 "git *" 键）
    assert state["tools"]["execute"] == "ask"
    # 收集期不调持久化内核
    assert calls == []
    # UI 点击时提示保留即时（on_always_approve 仍被调用）
    assert hinted == ["execute"]
    # 意图入载荷（resume 被消费后由 _apply_deferred_approvals 持久化）
    assert payload["always_approve_intents"] == [
        {"tool": "execute", "args": {"command": "git status"}, "prefix": "git", "pattern": None}
    ]
    assert payload["decisions"] == [{"type": "approve"}, {"type": "approve"}]


def test_collect_payload_shape_unchanged_without_always_approve():
    """无 always-approve 时载荷形状逐字不变（{"decisions": [...]}，公共消费方零影响）。"""
    out = collect_interrupt_decisions(
        [type("I", (), {"value": {"action_requests": [{"name": "a", "args": {}}]}})()],
        lambda inv: {"decision": "approve"},
    )
    assert out == {"decisions": [{"type": "approve"}]}


# ---------------------------------------------------------------------------
# 两阶段提交——阶段二：resume 成功消费后才持久化
# ---------------------------------------------------------------------------


def test_deferred_apply_persists_state_and_json(monkeypatch):
    """延迟写入走真实 commands.always_approve：state 升格规则集 + jarvis.json 写回。"""
    workdir = _scratch_dir()
    json_path = workdir / "jarvis.json"
    json_path.write_text('{"permissions": {}}\n', encoding="utf-8")
    monkeypatch.setattr(commands, "project_root", lambda: workdir)

    state = streaming._TurnState(
        agent=None,
        thread_id="t350",
        handle_interrupts=lambda _: None,
        callbacks={},
        permission_state={"default": "ask", "tools": {}},
    )
    state.resume = {
        "decisions": [{"type": "approve"}],
        "always_approve_intents": [
            {"tool": "execute", "args": {"command": "git status"}, "prefix": "git"}
        ],
    }
    streaming._apply_deferred_approvals(state)

    # state：execute 升格规则集 + "git *" allow
    assert state.permission_state["tools"]["execute"] == {"*": "ask", "git *": "allow"}
    # jarvis.json 写回（current_permissions 形状：default==ask 省略 "*" 键）
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["permissions"]["execute"]["git *"] == "allow"
    # 意图键已清（幂等：重复调用不重复写）
    assert "always_approve_intents" not in state.resume


def _wire_capture_agent(events, wires, fail_on_resume=False):
    """构造 FakeAgent：stream1 挂起、stream2 成功（或抛 resume 漂移 ValueError）。"""

    class _StreamIntr:
        interrupted = True
        interrupts = [
            type(
                "I",
                (),
                {"value": {"action_requests": [{"name": "execute", "args": {"command": "git status"}}]}},
            )()
        ]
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

    n = {"i": 0}

    class FakeAgent:
        checkpointer = None

        def stream_events(self, payload, *, version, config, control=None):
            n["i"] += 1
            events.append(("stream", n["i"]))
            if n["i"] == 2:
                wires.append(getattr(payload, "resume", payload))
                if fail_on_resume:
                    raise ValueError(
                        "Number of human decisions (2) does not match "
                        "number of hanging tool calls (1)."
                    )
            return _StreamIntr() if n["i"] == 1 else _StreamOk()

    return FakeAgent()


def test_deferred_approve_applies_after_resume_consumed(monkeypatch):
    """阶段二时序：stream1（挂起）→ stream2（resume 消费）→ always_approve 持久化。

    且 Command(resume=...) 上线载荷已剥内部意图键（langchain 只读 decisions）。
    """
    import src.commands as cmd

    events = []
    wires = []

    # 文件写 stub 为 no-op（worktree 无 jarvis.json）；state 变更走真实内核
    # （commands.always_approve 调用时 from src.permissions import，patch 生效）。
    # 注意：先捕获真实函数再 monkeypatch，否则 spy 内引用 commands.always_approve
    # 会解析到 spy 自身 → 无限递归（RecursionError 被 _apply_deferred_approvals
    # 的 fail-safe except 吞掉，事件列表爆量）。
    monkeypatch.setattr("src.permissions.dump_permissions_json", lambda perms, path: None)
    real_always_approve = commands.always_approve

    def spy(state, tool, args=None, prefix=None, pattern=None):
        events.append(("always_approve", tool, prefix))
        return real_always_approve(state, tool, args=args, prefix=prefix, pattern=pattern)

    monkeypatch.setattr(commands, "always_approve", spy)
    agent = _wire_capture_agent(events, wires)
    # 生产接线（main.py/tui_turn.py/gui/runtime.py 同款）：run_agent_turn 与
    # handle_interrupts 闭包共享同一 permission_state 引用。
    permission_state = {"default": "ask", "tools": {}}

    original = cmd.finalize_turn
    cmd.finalize_turn = lambda *a, **kw: None
    try:
        ok = streaming.run_agent_turn(
            agent,
            "t350",
            "hi",
            handle_interrupts=lambda its: streaming.collect_interrupt_decisions(
                its,
                lambda inv: {"decision": "always_approve", "prefix": "git"},
                permission_state=permission_state,
                thread_id="t350",
            ),
            callbacks={
                "on_subagent": lambda *a: None,
                "on_tool_call": lambda *a: None,
                "on_message_delta": lambda d: None,
            },
            permission_state=permission_state,
        )
    finally:
        cmd.finalize_turn = original

    assert ok.ok is True
    # 时序：持久化发生在 resume 流被成功消费之后
    assert events == [("stream", 1), ("stream", 2), ("always_approve", "execute", "git")]
    # 上线载荷剥掉意图键（只含 decisions）
    assert wires and "decisions" in wires[0] and "always_approve_intents" not in wires[0]
    # 阶段二已落共享状态（execute 升格规则集 + git 前缀 allow）
    assert permission_state["tools"]["execute"] == {"*": "ask", "git *": "allow"}


def test_deferred_approve_not_applied_when_resume_fails(monkeypatch):
    """fail-safe：resume 消费失败（如旧漂移 ValueError）→ 意图不持久化。

    规则不写 jarvis.json、不改 state——用户下轮重新审批（安全方向）。
    """
    import src.commands as cmd

    calls = []
    monkeypatch.setattr(commands, "always_approve", lambda *a, **k: calls.append(a))
    events = []
    wires = []
    agent = _wire_capture_agent(events, wires, fail_on_resume=True)
    permission_state = {"default": "ask", "tools": {}}

    original = cmd.finalize_turn
    cmd.finalize_turn = lambda *a, **kw: None
    try:
        with pytest.raises(ValueError):
            streaming.run_agent_turn(
                agent,
                "t350",
                "hi",
                handle_interrupts=lambda its: streaming.collect_interrupt_decisions(
                    its,
                    lambda inv: {"decision": "always_approve", "prefix": "git"},
                    permission_state=permission_state,
                    thread_id="t350",
                ),
                callbacks={
                    "on_subagent": lambda *a: None,
                    "on_tool_call": lambda *a: None,
                    "on_message_delta": lambda d: None,
                },
                permission_state=permission_state,
            )
    finally:
        cmd.finalize_turn = original

    assert calls == []  # 意图未持久化（fail-safe）
    # 共享状态未被写入任何权限规则（proxy 查账键 #55 既有行为，与 #350 无关）
    assert permission_state["tools"] == {}


# ---------------------------------------------------------------------------
# 方向 3：_is_approval_error / format_agent_error 友好兜底
# ---------------------------------------------------------------------------


def test_is_approval_error_covers_count_drift_family():
    msg = "Number of human decisions (2) does not match number of hanging tool calls (1)."
    assert streaming._is_approval_error(msg)
    assert streaming._is_decision_count_drift(msg)


def test_format_agent_error_count_drift_friendly():
    exc = ValueError(
        "Number of human decisions (2) does not match "
        "number of hanging tool calls (1)."
    )
    out = streaming.format_agent_error(exc)
    assert "ValueError" not in out
    assert "审批" in out


# ---------------------------------------------------------------------------
# 子代理 HITL 同暴露面回归（收集内核共享；包装器透传行为不变）
# ---------------------------------------------------------------------------


def test_subagent_wrapper_passes_payload_with_intents_key_through():
    """子代理包装器对携带意图键的载荷原样透传（子图 HITL 只读 decisions 键，额外键容忍）。"""
    from src.subagent_hitl import SubAgentHitlWrapper

    payload = {
        "decisions": [{"type": "approve"}],
        "always_approve_intents": [{"tool": "execute"}],
    }
    out = SubAgentHitlWrapper._normalize_decisions(payload, {"action_requests": [{}]})
    assert out is payload