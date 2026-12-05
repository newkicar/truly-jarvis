"""#55 代批查账（Issue #52 子票）：S/D/N 纯内存账本 + 回合汇总行 + 线程隔离。

全部纯内存断言，不依赖 tmp_path / tempfile（本机 pytest 基 temp 目录 WinError 5 中毒）。
"""
from contextlib import contextmanager
from types import SimpleNamespace
from typing import cast

import pytest

from src import commands as cmd
from src import jump_in_queue as jq
from src import permissions as P
from src import streaming
from src.proxy_policy import TIER_D, TIER_N, TIER_S


@contextmanager
def _thread_local_tid(tid):
    """把 jump_in_queue 当轮 thread-local 临时置为 tid，退出恢复原值（None = 清除）。"""
    prev = jq.get_current_thread_id()
    jq.set_current_thread_id(tid)
    try:
        yield
    finally:
        jq.set_current_thread_id(prev)


@pytest.fixture(autouse=True)
def _clean_thread_tid():
    """保护 thread-local tid：用例入口清除、出口恢复 _current_turn_tid 的主线回落键。"""
    with _thread_local_tid(None):
        yield


def _fake_req(tool: str, args: dict, tid: str = "t1"):
    """构造最小 ToolCallRequest（仅暴露 tool_call，middleware 只读该字段）。"""
    from langchain.agents.middleware.types import ToolCallRequest

    return cast(
        ToolCallRequest,
        SimpleNamespace(tool_call={"name": tool, "args": args, "id": tid}),
    )


def _run_block(state, tool, args):
    """跑一次 PermissionDenyMiddleware.wrap_tool_call，返回 (handler 是否被调用, 输出)。"""
    from langchain_core.messages import ToolMessage

    mw = P.build_permission_deny_middleware(state)
    req = _fake_req(tool, args)
    called = []

    def handler(_req):
        called.append(True)
        return ToolMessage(content="ok", name=tool, tool_call_id="t1")

    out = mw.wrap_tool_call(req, handler)
    return called, out


# ---------------------------------------------------------------------------
# 状态构造回填
# ---------------------------------------------------------------------------


def test_state_builders_backfill_ledger_keys():
    """build_permission_interrupts / from_state / inject_proxy_rules 均回填两个新键。"""
    _io, state = P.build_permission_interrupts({"*": "ask"})
    assert state[P.PROXY_LEDGER_KEY] == {}
    assert state[P.PROXY_TURN_COUNT_KEY] == {}

    old = {"tools": {}, "default": "ask"}
    P.build_permission_interrupts_from_state(old)
    assert old[P.PROXY_LEDGER_KEY] == {}
    assert old[P.PROXY_TURN_COUNT_KEY] == {}

    old2 = {"tools": {}, "default": "ask"}
    P.inject_proxy_rules(old2, None, None)
    assert old2[P.PROXY_LEDGER_KEY] == {}
    assert old2[P.PROXY_TURN_COUNT_KEY] == {}


# ---------------------------------------------------------------------------
# 回合计数（单调、线程隔离、容忍性读）
# ---------------------------------------------------------------------------


def test_proxy_next_turn_monotonic_per_thread_and_empty_tid():
    state = {"tools": {}, "default": "ask"}
    assert P.proxy_next_turn(state, "") == 0
    assert P.PROXY_TURN_COUNT_KEY not in state  # 空 tid 不写键
    assert P.proxy_next_turn(state, "a") == 1
    assert P.proxy_next_turn(state, "a") == 2
    assert P.proxy_next_turn(state, "a") == 3
    assert P.proxy_next_turn(state, "b") == 1  # 线程隔离


def test_proxy_current_turn_defensive():
    assert P.proxy_current_turn({}, "t") == 0  # 缺键
    assert P.proxy_current_turn({P.PROXY_TURN_COUNT_KEY: "garbage"}, "t") == 0
    assert P.proxy_current_turn({P.PROXY_TURN_COUNT_KEY: {}}, "") == 0
    state = {P.PROXY_TURN_COUNT_KEY: {"t": "seven", "f": 7.5, "i": 4}}
    assert P.proxy_current_turn(state, "t") == 0  # 非 int
    assert P.proxy_current_turn(state, "f") == 0  # float
    assert P.proxy_current_turn(state, "i") == 4


# ---------------------------------------------------------------------------
# 账本条目（形状 / 截断 / FIFO 上限 / 只读浅拷贝）
# ---------------------------------------------------------------------------


def test_proxy_record_event_shape_and_empty_tid():
    state = {"tools": {}, "default": "ask"}
    P.proxy_next_turn(state, "t")
    assert P.proxy_record_event(state, "", "S", "x", None, "已放行") is None
    entry = P.proxy_record_event(state, "t", "S", "c" * 200, "git status", "已放行")
    assert set(entry) == {"ts", "turn", "tier", "cmd", "rule", "outcome"}
    assert entry["turn"] == 1
    assert len(entry["cmd"]) == 80  # cmd 截 80 字
    e2 = P.proxy_record_event(state, "t", "D", "rm -rf /", None, "已拦截")
    assert e2["cmd"] == "rm -rf /" and e2["turn"] == 1
    # 返回条目引用：N 条目可原地改 outcome（streaming 层依赖此契约）
    P.proxy_record_event(state, "t", "N", "pip x", None, "待审批")
    P.proxy_ledger_entries(state, "t")[-1]["outcome"] = "已批准"


def test_proxy_ledger_fifo_cap_500():
    state = {"tools": {}, "default": "ask"}
    for i in range(505):
        P.proxy_record_event(state, "t", "S", f"c{i}", None, "已放行")
    bucket = state[P.PROXY_LEDGER_KEY]["t"]
    assert len(bucket) == P.PROXY_LEDGER_CAP == 500
    assert bucket[0]["cmd"] == "c5"
    assert bucket[-1]["cmd"] == "c504"


def test_proxy_ledger_entries_readonly_shallow_and_defensive():
    state = {"tools": {}, "default": "ask"}
    P.proxy_record_event(state, "t", "S", "cmd", None, "已放行")
    got = P.proxy_ledger_entries(state, "t")
    got[0]["cmd"] = "mutated"
    assert P.proxy_ledger_entries(state, "t")[0]["cmd"] == "cmd"  # 浅拷贝不伤原账本
    assert P.proxy_ledger_entries(state, "") == []
    assert P.proxy_ledger_entries(state, "missing") == []
    assert P.proxy_ledger_entries({P.PROXY_LEDGER_KEY: "garbage"}, "t") == []
    assert P.proxy_ledger_entries({P.PROXY_LEDGER_KEY: {"t": "notalist"}}, "t") == []
    state[P.PROXY_LEDGER_KEY]["t"].append("junk")  # 非 dict 条目被过滤
    assert P.proxy_ledger_entries(state, "t")[-1]["cmd"] == "cmd"


# ---------------------------------------------------------------------------
# choke point（block 层单一落账点）
# ---------------------------------------------------------------------------


def test_choke_point_s_tier_records_allowed_and_s_event():
    _io, state = P.build_permission_interrupts({"execute": "ask"})
    P.proxy_on(state, "t1")
    state["thread_id"] = "t1"
    called, _out = _run_block(state, "execute", {"command": "git status"})
    assert called == [True]  # 放行：handler 执行
    entries = P.proxy_ledger_entries(state, "t1")
    assert len(entries) == 1
    e = entries[0]
    assert e["tier"] == TIER_S and e["cmd"] == "git status" and e["outcome"] == "已放行"
    assert len(state[P.PROXY_S_EVENTS_KEY].get("t1", [])) == 1  # ⚡ S 事件同处落账


def test_choke_point_d_tier_records_blocked():
    _io, state = P.build_permission_interrupts({"execute": "ask"})
    P.proxy_on(state, "t1")
    state["thread_id"] = "t1"
    called, out = _run_block(state, "execute", {"command": "rm -rf /tmp/x"})
    assert called == []  # 拦截：handler 不执行
    from langchain_core.messages import ToolMessage

    assert isinstance(out, ToolMessage) and out.status == "error"
    entries = P.proxy_ledger_entries(state, "t1")
    assert len(entries) == 1
    assert entries[0]["tier"] == TIER_D and entries[0]["outcome"] == "已拦截"


def test_choke_point_base_action_not_ask_no_ledger():
    """配置层直接 allow/deny 不算 proxy 代裁：不落账。"""
    _io, state = P.build_permission_interrupts({"execute": {"*": "allow"}})
    P.proxy_on(state, "t1")
    state["thread_id"] = "t1"
    called, _out = _run_block(state, "execute", {"command": "git status"})
    assert called == [True]
    assert P.proxy_ledger_entries(state, "t1") == []
    assert state.get(P.PROXY_S_EVENTS_KEY, {}).get("t1", []) == []

    _io2, state2 = P.build_permission_interrupts({"execute": {"*": "deny"}})
    P.proxy_on(state2, "t1")
    state2["thread_id"] = "t1"
    called2, _out2 = _run_block(state2, "execute", {"command": "rm -rf /tmp/x"})
    assert called2 == []
    assert P.proxy_ledger_entries(state2, "t1") == []


def test_choke_point_proxy_off_no_ledger():
    _io, state = P.build_permission_interrupts({"execute": "ask"})
    state["thread_id"] = "t1"  # 未 proxy_on
    called, _out = _run_block(state, "execute", {"command": "git status"})
    assert called == [True]  # ask：deny 中间件不拦，handler 照跑
    assert P.proxy_ledger_entries(state, "t1") == []


def test_choke_point_non_execute_and_ask_action_no_ledger():
    """文件工具（write_file）保持原 ask 规则，不入代批判定。"""
    _io, state = P.build_permission_interrupts({"write_file": "ask"})
    P.proxy_on(state, "t1")
    state["thread_id"] = "t1"
    called, _out = _run_block(state, "write_file", {"file_path": "/tmp/f.txt", "content": "x"})
    assert called == [True]
    assert P.proxy_ledger_entries(state, "t1") == []


def test_choke_point_thread_isolation():
    _io, state = P.build_permission_interrupts({"execute": "ask"})
    P.proxy_on(state, "t1")
    state["thread_id"] = "t2"  # t2 未开 proxy：ask、不记账
    called, _out = _run_block(state, "execute", {"command": "git status"})
    assert called == [True]
    assert P.proxy_ledger_entries(state, "t1") == []
    assert P.proxy_ledger_entries(state, "t2") == []
    state["thread_id"] = "t1"
    _called, _out2 = _run_block(state, "execute", {"command": "git status"})
    entries = P.proxy_ledger_entries(state, "t1")
    assert len(entries) == 1 and entries[0]["tier"] == TIER_S
    assert P.proxy_ledger_entries(state, "t2") == []  # 桶按 tid 隔离# ---- /proxy-log 命令层 ----

def _seed_entries(state, tid, n, tier=TIER_S, cmd_prefix="c", outcome="已放行", rule=None):
    for i in range(n):
        P.proxy_record_event(state, tid, tier, f"{cmd_prefix}{i}", rule, outcome)


def test_proxy_log_text_default_last20():
    state, _io = P.build_permission_interrupts({"execute": "ask"})
    P.proxy_on(state, "tb")
    _seed_entries(state, "tb", 25)  # 未调 proxy_next_turn：turn=0
    text = cmd.proxy_log_text(state, "tb", "/proxy-log")
    lines = text.splitlines()
    assert "共 25 条" in lines[0] and "显示最近 20 条" in lines[0]
    assert len(lines) == 21
    assert lines[-1] == "#0 ⚡ c24 → 已放行"


def test_proxy_log_text_cap_and_zero_and_usage():
    state, _io = P.build_permission_interrupts({"execute": "ask"})
    P.proxy_on(state, "tb")
    _seed_entries(state, "tb", 500)
    text = cmd.proxy_log_text(state, "tb", "/proxy-log 500")
    lines = text.splitlines()
    assert "共 500 条" in lines[0] and "显示最近 200 条" in lines[0]
    assert len(lines) == 201
    assert len(cmd.proxy_log_text(state, "tb", "/proxy-log 0").splitlines()) == 2
    usage = cmd.proxy_log_text(state, "tb", "/proxy-log x")
    assert usage.startswith("用法: /proxy-log")


def test_proxy_log_text_empty_and_uninitialized():
    assert cmd.proxy_log_text({}, "tb", "/proxy-log") == "本会话未使用 /proxy（无代批记录）"
    assert cmd.proxy_log_text(None, "tb", "/proxy-log") == "代批查账不可用（权限层未初始化）"


def test_proxy_log_text_rich_escape():
    from rich.markup import escape

    state, _io = P.build_permission_interrupts({"execute": "ask"})
    P.proxy_on(state, "tb")
    P.proxy_next_turn(state, "tb")
    P.proxy_record_event(state, "tb", TIER_N, "[b]evil[/]", None, "已批准")
    P.proxy_record_event(state, "tb", TIER_S, "git status", "git status", "已放行")
    P.proxy_record_event(state, "tb", TIER_D, "rm -rf /tmp/x", "rm -r/-rf", "已拦截")
    plain = cmd.proxy_log_text(state, "tb", "/proxy-log")
    assert "[b]evil[/]" in plain and "⚡" in plain and "⛔" in plain and "[代批]" in plain
    rich = cmd.proxy_log_text(state, "tb", "/proxy-log", rich=True)
    assert escape("[b]evil[/]") in rich
    assert "[green]⚡[/]" in rich and "[red]⛔[/]" in rich and "[yellow][代批][/]" in rich
    assert escape("（rm -r/-rf）") in rich


def test_dispatch_proxy_log_passthrough():
    state, _io = P.build_permission_interrupts({"execute": "ask"})
    P.proxy_on(state, "td")
    _seed_entries(state, "td", 3)
    out = cmd.dispatch_command(None, "td", "/proxy-log", permission_state=state, rich=True)
    assert out == (cmd.proxy_log_text(state, "td", "/proxy-log", rich=True), None, None)


# ---- streaming 层：N 代批记账 + 回合汇总行 ----

def _run_proxy_turn(decisions, seed=(), tid="tb"):
    """跑一轮 run_agent_turn：第 1 次 stream 返回 N 档 execute interrupt（待审批），
    第 2 次正常结束；handle_interrupts 内先播种 seed 再返回 decisions。
    返回 (statuses, state, entries)。"""
    state, _io = P.build_permission_interrupts({"execute": "ask"})
    P.proxy_on(state, tid)
    statuses = []
    calls = {"n": 0}

    class _Intr:
        value = {
            "action_requests": [
                {"name": "execute", "args": {"command": "pip install requests"}, "id": "n1"}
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

    class FakeAgent:
        checkpointer = None

        def stream_events(self, payload, *, version, config, control=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return _StreamIntr()
            return _StreamOk()

    def handle(_intr):
        # seed 在 handle 内记录（run_agent_turn 入口已递增回合计数），
        # 与 N 条目同处当前回合桶，回合汇总行按当前回合号聚合。
        for tier, c, rule in seed:
            P.proxy_record_event(state, tid, tier, c, rule, "已放行" if tier == TIER_S else "已拦截")
        return {"decisions": decisions} if decisions is not None else None

    original = cmd.finalize_turn
    cmd.finalize_turn = lambda *a, **kw: None
    try:
        ok = streaming.run_agent_turn(
            FakeAgent(),
            tid,
            "hi",
            handle_interrupts=handle,
            callbacks={
                "on_subagent": lambda *a: None,
                "on_tool_call": lambda *a: None,
                "on_message_delta": lambda d: None,
                "on_status": statuses.append,
            },
            permission_state=state,
        )
    finally:
        cmd.finalize_turn = original
    if decisions is None:
        # abandon 场景（handle_interrupts 返回 None）：outcome=abandon 正常收尾
        assert ok.ok is False and ok.outcome == "abandon"
    else:
        assert ok.ok is True
    return statuses, state, P.proxy_ledger_entries(state, tid)


def _n_entry(entries):
    return [e for e in entries if e["tier"] == TIER_N]


def test_streaming_n_approve_outcome_and_summary():
    statuses, state, entries = _run_proxy_turn(
        [{"type": "approve"}],
        seed=[(TIER_S, "git status", "git status"), (TIER_S, "ls", "ls"), (TIER_D, "rm -rf /tmp/x", "rm -r/-rf")],
    )
    assert len(_n_entry(entries)) == 1
    assert _n_entry(entries)[0]["outcome"] == "已批准"
    assert "/proxy 本轮：2 放行 · 1 拦截 · 1 审批" in statuses


def test_streaming_n_reject_outcome():
    _statuses, _state, entries = _run_proxy_turn([{"type": "reject"}])
    assert _n_entry(entries)[0]["outcome"] == "已拒绝"


def test_streaming_n_edit_outcome():
    _statuses, _state, entries = _run_proxy_turn([{"type": "edit"}])
    assert _n_entry(entries)[0]["outcome"] == "已批准"


def test_streaming_n_abandon_outcome_and_summary():
    statuses, _state, entries = _run_proxy_turn(None, seed=())
    assert _n_entry(entries)[0]["outcome"] == "已放弃"
    assert "/proxy 本轮：1 审批" in statuses


def test_streaming_proxy_off_no_ledger_but_counter():
    state, _io = P.build_permission_interrupts({"execute": "ask"})
    statuses = []
    calls = {"n": 0}

    class _Intr:
        value = {"action_requests": [{"name": "execute", "args": {"command": "pip install requests"}, "id": "n1"}]}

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

    class FakeAgent:
        checkpointer = None

        def stream_events(self, payload, *, version, config, control=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return _StreamIntr()
            return _StreamOk()

    original = cmd.finalize_turn
    cmd.finalize_turn = lambda *a, **kw: None
    try:
        ok = streaming.run_agent_turn(
            FakeAgent(),
            "tb",
            "hi",
            handle_interrupts=lambda _i: {"decisions": [{"type": "approve"}]},
            callbacks={"on_subagent": lambda *a: None, "on_tool_call": lambda *a: None, "on_message_delta": lambda d: None, "on_status": statuses.append},
            permission_state=state,
        )
    finally:
        cmd.finalize_turn = original
    assert ok.ok is True
    assert P.proxy_ledger_entries(state, "tb") == []
    assert not any("/proxy 本轮" in s for s in statuses)
    assert P.proxy_current_turn(state, "tb") == 1


def test_streaming_thread_isolation():
    state, _io = P.build_permission_interrupts({"execute": "ask"})
    P.proxy_on(state, "ta")
    P.proxy_next_turn(state, "ta")
    P.proxy_record_event(state, "ta", TIER_S, "git status", "git status", "已放行")
    _statuses, _st, tb_entries = _run_proxy_turn([{"type": "reject"}], tid="tb")
    # tb 经 helper 开了 proxy，自身 N 代批条目照常入账；隔离点 = ta 的条目未泄漏进 tb 桶
    assert all(e["tier"] == TIER_N for e in tb_entries)
    assert not any(e["cmd"] == "git status" for e in tb_entries)
    ta = P.proxy_ledger_entries(state, "ta")
    assert len(ta) == 1 and ta[0]["cmd"] == "git status"


# ---------------------------------------------------------------------------
# #121 P1：账本条目可选 evidence 键 + 查账 〔evidence〕 标注
# ---------------------------------------------------------------------------


def test_proxy_record_event_evidence_expansion():
    state = {"tools": {}, "default": "ask"}
    P.proxy_next_turn(state, "te")
    P.proxy_record_event(state, "te", TIER_S, "git status", "git status", "已放行")
    d = P.proxy_record_event(state, "te", TIER_D, "npm install -g x", "npm install -g", "已拦截", evidence="npm install -g")
    assert d["evidence"] == "npm install -g"
    P.proxy_record_event(state, "te", TIER_D, "x", None, "已拦截", evidence="z" * 200)
    entries = P.proxy_ledger_entries(state, "te")
    assert "evidence" not in entries[0]  # None 省略键，保持旧 shape
    assert entries[1]["evidence"] == "npm install -g"
    assert entries[2]["evidence"] == "z" * 80  # evidence 截 80


def test_proxy_log_text_evidence_annotation():
    state = {"tools": {}, "default": "ask"}
    P.proxy_next_turn(state, "tl")
    P.proxy_record_event(state, "tl", TIER_D, "npm install -g x", "npm install -g", "已拦截", evidence="npm install -g")
    P.proxy_record_event(state, "tl", TIER_S, "git status", "git status", "已放行")
    plain = cmd.proxy_log_text(state, "tl", "/proxy-log")
    entry_lines = [line for line in plain.split("\n") if line.startswith("#")]
    assert len(entry_lines) == 2
    assert "〔npm install -g〕" in entry_lines[0]
    assert "〔" not in entry_lines[1]
    rich = cmd.proxy_log_text(state, "tl", "/proxy-log", rich=True)
    assert "〔npm install -g〕" in rich
