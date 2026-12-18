"""审批权限模块测试（src.permissions）。

Seam: build_permission_interrupts / resolve_tool_action / apply_permission_override
/ dump_permissions_json。验证配置→interrupt_on 映射、规则集匹配、always approve
的运行时可变引用 + 持久化。
"""
import json
import os
from contextlib import contextmanager
from types import SimpleNamespace

from src.permissions import (
    GATED_TOOLS,
    PROXY_REVIEW_KEY,
    PROXY_REVIEW_MODEL_KEY,
    PROXY_VAULT_ROOT_KEY,
    _action_for_args,
    _current_turn_tid,
    apply_permission_override,
    build_permission_interrupts,
    build_permission_interrupts_from_state,
    dump_permissions_json,
    inject_proxy_review_deps,
    inject_proxy_vault_root,
    proxy_active,
    proxy_off,
    proxy_on,
    resolve_tool_action,
    side_active,
    side_open,
    subagent_pending_active,
    subagent_pending_clear,
    subagent_pending_entry,
    subagent_pending_set,
    yolo_active,
    yolo_off,
    yolo_on,
)


def test_default_all_ask():
    """不配置 permissions 时，所有 gated tool 默认 ask（每次审批）。"""
    interrupt_on, state = build_permission_interrupts({})
    assert "execute" in interrupt_on
    assert "write_file" in interrupt_on
    assert "edit_file" in interrupt_on
    assert "delete" in interrupt_on
    assert state["default"] == "ask"
    assert interrupt_on["execute"]["allowed_decisions"] == ["approve", "reject", "edit"]
    assert interrupt_on["edit_file"]["allowed_decisions"] == ["approve", "reject", "edit"]


def test_allow_auto_approves():
    """allow = 不中断（interrupt_on False）。"""
    interrupt_on, _ = build_permission_interrupts({"execute": "allow"})
    assert interrupt_on["execute"] is False
    assert interrupt_on["write_file"] is not False  # 其他仍 ask


def test_ruleset_last_match_wins():
    """规则集形态：最后匹配胜出（opencode 语义）。"""
    rule = {"*": "ask", "git *": "allow", "git push *": "deny"}
    assert resolve_tool_action(rule, "git status") == "allow"
    assert resolve_tool_action(rule, "git push origin main") == "deny"
    assert resolve_tool_action(rule, "rm -rf /") == "ask"
    assert resolve_tool_action(rule, "ls") == "ask"


def test_when_predicate_reads_runtime_state():
    """when 谓词闭包引用 state，改 state 立即生效（always approve 核心）。"""
    interrupt_on, state = build_permission_interrupts({"execute": "ask"})

    class FakeReq:
        tool_call = {"name": "execute", "args": {"command": "git status"}}

    when = interrupt_on["execute"]["when"]
    assert when(FakeReq()) is True  # ask → 中断

    apply_permission_override(state, "execute", "allow")
    assert when(FakeReq()) is False  # 改 allow 后不再中断


def test_when_predicate_matches_command_pattern():
    """execute 规则集按命令前缀匹配。"""
    interrupt_on, _ = build_permission_interrupts(
        {"execute": {"*": "ask", "git status": "allow"}}
    )

    class FakeReq:
        def __init__(self, cmd):
            self.tool_call = {"name": "execute", "args": {"command": cmd}}

    when = interrupt_on["execute"]["when"]
    assert when(FakeReq("git status")) is False  # allow
    assert when(FakeReq("git commit")) is True  # ask


def test_dump_permissions_roundtrip(tmp_path):
    """dump_permissions_json 把内存配置写回 javis.json。"""
    json_path = tmp_path / "jarvis.json"
    json_path.write_text(json.dumps({"model": {}, "mcps": []}), encoding="utf-8")

    _, state = build_permission_interrupts({"*": "ask"})
    apply_permission_override(state, "execute", "allow")
    perms = {"*": state["default"]}
    for tool, rule in state["tools"].items():
        if rule != state["default"]:
            perms[tool] = rule
    dump_permissions_json(perms, json_path)

    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["permissions"]["execute"] == "allow"
    assert data["model"] == {}


def test_gated_tools_include_execute():
    assert "execute" in GATED_TOOLS
    assert set(GATED_TOOLS) == {"execute", "write_file", "edit_file", "delete"}


def _fake_req(tool: str, args: dict, tid: str = "t1"):
    """构造最小 ToolCallRequest（仅暴露 tool_call，middleware 只读该字段）。"""
    from types import SimpleNamespace
    from typing import cast

    from langchain.agents.middleware.types import ToolCallRequest

    return cast(
        ToolCallRequest,
        SimpleNamespace(tool_call={"name": tool, "args": args, "id": tid}),
    )


def test_deny_middleware_blocks_execute():
    """deny 规则下 execute 工具调用被拦截，不执行 handler。"""
    from langchain_core.messages import ToolMessage

    from src.permissions import (
        PermissionDenyMiddleware,
        build_permission_deny_middleware,
        build_permission_interrupts,
    )

    interrupt_on, state = build_permission_interrupts(
        {"execute": {"*": "allow", "rm *": "deny"}}
    )

    req = _fake_req("execute", {"command": "rm -rf /tmp/x"})

    # deny 不中断：when 谓词返回 False（拦截走工具层，不弹审批）
    assert interrupt_on["execute"]["when"](req) is False

    mw = build_permission_deny_middleware(state)
    assert isinstance(mw, PermissionDenyMiddleware)

    called = []

    def handler(_req):
        called.append(True)
        return ToolMessage(content="ok", name="execute", tool_call_id="t1")

    out = mw.wrap_tool_call(req, handler)
    assert called == []  # 未执行工具
    assert isinstance(out, ToolMessage)
    assert out.status == "error"
    assert "deny" in out.content


def test_deny_middleware_passes_allow_through():
    """非 deny 调用放行，正常执行 handler。"""
    from langchain_core.messages import ToolMessage

    from src.permissions import (
        build_permission_deny_middleware,
        build_permission_interrupts,
    )

    _interrupt_on, state = build_permission_interrupts(
        {"execute": {"*": "allow", "rm *": "deny"}}
    )
    mw = build_permission_deny_middleware(state)

    req = _fake_req("execute", {"command": "git status"}, "t2")

    called = []

    def handler(_req):
        called.append(True)
        return ToolMessage(content="ok", name="execute", tool_call_id="t2")

    out = mw.wrap_tool_call(req, handler)
    assert called == [True]
    assert isinstance(out, ToolMessage) and out.content == "ok"


def test_deny_middleware_respects_override():
    """运行时改 state 为 allow，deny 立即失效（共享引用）。"""
    from langchain_core.messages import ToolMessage

    from src.permissions import (
        apply_permission_override,
        build_permission_deny_middleware,
        build_permission_interrupts,
    )

    _interrupt_on, state = build_permission_interrupts({"execute": "deny"})
    mw = build_permission_deny_middleware(state)

    req = _fake_req("execute", {"command": "anything"}, "t3")

    def handler(_req):
        return ToolMessage(content="ok", name="execute", tool_call_id="t3")

    out1 = mw.wrap_tool_call(req, handler)
    assert isinstance(out1, ToolMessage) and out1.status == "error"

    apply_permission_override(state, "execute", "allow")
    out2 = mw.wrap_tool_call(req, handler)
    assert isinstance(out2, ToolMessage) and out2.content == "ok"


def test_deny_middleware_async_blocks(monkeypatch):
    """awrap_tool_call（stream_events 路径）同样拦截 deny。"""
    import asyncio

    from langchain_core.messages import ToolMessage

    from src.permissions import (
        build_permission_deny_middleware,
        build_permission_interrupts,
    )

    _interrupt_on, state = build_permission_interrupts({"write_file": "deny"})
    mw = build_permission_deny_middleware(state)

    req = _fake_req(
        "write_file",
        {"file_path": "/vault/Inbox/危险.md", "content": "x"},
        "t4",
    )

    async def handler(_req):
        return ToolMessage(content="ok", name="write_file", tool_call_id="t4")

    out = asyncio.run(mw.awrap_tool_call(req, handler))
    assert isinstance(out, ToolMessage)
    assert out.status == "error"
    assert "deny" in out.content


def test_edit_decision_allowed_for_all_gated_tools():
    """所有 gated 工具开放 "edit" 决策（UI/CLI 对所有工具提供编辑参数入口）。"""
    interrupt_on, _ = build_permission_interrupts({})
    for tool in GATED_TOOLS:
        assert "edit" in interrupt_on[tool]["allowed_decisions"], tool


def test_langchain_hitl_edit_decision_rewrites_tool_calls(monkeypatch):
    """行为回归：execute/delete 收到 "edit" 决策后，编辑后参数在工具执行层生效。

    此前 execute/delete 的 allowed_decisions 缺 "edit"，langchain 的
    _process_decision 抛 ValueError，编辑后的参数到不了工具执行层
    （审批弹窗里改完参数确认后整轮报错、被放弃）。

    存储形式随 langchain 版本变化：1.3.x 在 AIMessage.tool_calls 原地改写；
    1.4.x 原调用留在消息里，改写存入 "hitl_edited_tool_calls"
    （tool_call id -> {"name","args"}），由 wrap_tool_call 执行期替换。
    断言对两种存储形式都接受（版本无关）。
    """
    from types import SimpleNamespace

    import langchain.agents.middleware.human_in_the_loop as hitl_mod
    from langchain.agents.middleware.human_in_the_loop import HumanInTheLoopMiddleware
    from langchain_core.messages import AIMessage

    interrupt_on, _state = build_permission_interrupts({})
    mw = HumanInTheLoopMiddleware(interrupt_on=interrupt_on)

    ai = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "execute",
                "args": {"command": "python -c 'print(old)'"},
                "id": "c1",
                "type": "tool_call",
            },
            {
                "name": "delete",
                "args": {"file_path": "approval-test.txt"},
                "id": "c2",
                "type": "tool_call",
            },
        ],
    )
    state = {"messages": [ai]}
    runtime = SimpleNamespace(
        context=None,
        stream_writer=None,
        store=None,
        execution_info=None,
        server_info=None,
    )

    monkeypatch.setattr(
        hitl_mod,
        "interrupt",
        lambda req: {
            "decisions": [
                {
                    "type": "edit",
                    "edited_action": {
                        "name": "execute",
                        "args": {"command": "python -c 'print(new)'"},
                    },
                },
                {
                    "type": "edit",
                    "edited_action": {
                        "name": "delete",
                        "args": {"file_path": "approval-test2.txt"},
                    },
                },
            ]
        },
    )

    result = mw.after_model(state, runtime)

    edited: dict = {}
    for holder in (state, result if isinstance(result, dict) else {}):
        holder_edited = holder.get("hitl_edited_tool_calls")
        if isinstance(holder_edited, dict):
            edited.update(holder_edited)
    assert ai.tool_calls[0]["args"]["command"] == "python -c 'print(new)'" or \
        edited.get("c1", {}).get("args", {}).get("command") == "python -c 'print(new)'"
    assert ai.tool_calls[1]["args"]["file_path"] == "approval-test2.txt" or \
        edited.get("c2", {}).get("args", {}).get("file_path") == "approval-test2.txt"


def test_hitl_reject_decision_on_delete_still_works(monkeypatch):
    """delete 的 "reject" 决策仍返回拒绝 ToolMessage（开放 edit 不影响 reject）。"""
    from types import SimpleNamespace

    import langchain.agents.middleware.human_in_the_loop as hitl_mod
    from langchain.agents.middleware.human_in_the_loop import HumanInTheLoopMiddleware
    from langchain_core.messages import AIMessage, ToolMessage

    interrupt_on, _state = build_permission_interrupts({})
    mw = HumanInTheLoopMiddleware(interrupt_on=interrupt_on)

    ai = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "delete",
                "args": {"file_path": "x.txt"},
                "id": "c9",
                "type": "tool_call",
            },
        ],
    )
    state = {"messages": [ai]}
    runtime = SimpleNamespace(
        context=None,
        stream_writer=None,
        store=None,
        execution_info=None,
        server_info=None,
    )
    monkeypatch.setattr(
        hitl_mod,
        "interrupt",
        lambda req: {"decisions": [{"type": "reject", "message": "用户拒绝"}]},
    )

    out = mw.after_model(state, runtime)
    assert out is not None
    tool_msgs = [m for m in out["messages"] if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 1
    assert tool_msgs[0].tool_call_id == "c9"
    assert "拒绝" in tool_msgs[0].content


# ---------------------------------------------------------------------------
# YOLO 模式（tui-ux12）：线程级免审批，_action_for_args 顶部短路
# ---------------------------------------------------------------------------

def test_yolo_state_initialised_with_yolo_threads():
    """build_permission_interrupts 返回的 state 含 yolo_threads: set()。"""
    _io, state = build_permission_interrupts({})
    assert state["yolo_threads"] == set()


def test_build_permission_interrupts_from_state_ensures_yolo_key():
    """复用路径：缺键时 setdefault 保证 yolo_threads 存在。"""
    _io, state = build_permission_interrupts({})
    del state["yolo_threads"]
    build_permission_interrupts_from_state(state)
    assert state["yolo_threads"] == set()


def test_yolo_active_pure_functions():
    """yolo_on/off/active 纯函数组：空 id / 缺键 state / 成员 / 非成员。"""
    state = {"thread_id": "t"}
    assert yolo_active(state, "") is False  # 空串 id
    assert yolo_active(state, "t") is False  # state 缺 yolo_threads 键（旧引用防御）
    state["yolo_threads"] = set()
    assert yolo_active(state, "t") is False  # 非成员
    assert yolo_on(state, "t") is True
    assert yolo_active(state, "t") is True  # 成员
    assert yolo_on(state, "t") is True  # 幂等 on
    assert yolo_on(state, "") is False  # 空 id no-op
    yolo_off(state, "t")
    assert yolo_active(state, "t") is False
    yolo_off(state, "t")  # 幂等 off，不报错
    yolo_off(state, "")


def test_yolo_on_allows_all_gated_tools_including_deny():
    """yolo 下 4 个 gated 工具全 allow（含原本 deny 的 bypass）；when 与 deny 双路绕过。"""
    from langchain_core.messages import ToolMessage

    from src.permissions import build_permission_deny_middleware

    io, state = build_permission_interrupts(
        {"execute": "ask", "write_file": "deny", "edit_file": "ask", "delete": "ask"}
    )
    state["thread_id"] = "t-yolo"
    yolo_on(state, "t-yolo")

    args = {
        "execute": {"command": "rm -rf /"},
        "write_file": {"file_path": "x.md", "content": "x"},
        "edit_file": {"file_path": "x.md", "old_string": "a", "new_string": "b"},
        "delete": {"file_path": "x.md"},
    }
    for tool, a in args.items():
        assert _action_for_args(state, tool, a) == "allow", tool

    # ask 路：dict 形态的 when 谓词不再中断
    for tool in GATED_TOOLS:
        entry = io[tool]
        if isinstance(entry, dict):
            assert entry["when"](_fake_req(tool, args[tool])) is False, tool

    # deny 路：原本 deny 的 write_file 拦截 middleware 不再 block
    mw = build_permission_deny_middleware(state)
    req = _fake_req("write_file", args["write_file"])
    called = []

    def handler(_req):
        called.append(True)
        return ToolMessage(content="ok", name="write_file", tool_call_id="w1")

    out = mw.wrap_tool_call(req, handler)
    assert called == [True]
    assert isinstance(out, ToolMessage) and out.content == "ok"


def test_yolo_off_restores_original_rules():
    """off 后 deny 回 deny、ask 回 ask；state["tools"]/default 前后零 diff。"""
    io, state = build_permission_interrupts(
        {"execute": "ask", "write_file": "deny", "edit_file": "ask", "delete": "ask"}
    )
    state["thread_id"] = "t1"
    tools_snapshot = {
        k: (dict(v) if isinstance(v, dict) else v) for k, v in state["tools"].items()
    }
    default_snapshot = state["default"]

    yolo_on(state, "t1")
    assert _action_for_args(state, "execute", {"command": "x"}) == "allow"
    assert _action_for_args(state, "write_file", {"file_path": "x"}) == "allow"

    yolo_off(state, "t1")
    assert _action_for_args(state, "execute", {"command": "x"}) == "ask"
    assert _action_for_args(state, "write_file", {"file_path": "x"}) == "deny"
    assert _action_for_args(state, "edit_file", {"file_path": "x"}) == "ask"
    assert _action_for_args(state, "delete", {"file_path": "x"}) == "ask"

    # 规则原样（jarvis.json / state["tools"] 零 diff）
    assert state["tools"] == tools_snapshot
    assert state["default"] == default_snapshot
    assert state["yolo_threads"] == set()


def test_yolo_thread_isolation():
    """线程 A yolo、线程 B 仍按原规则（线程级隔离）。"""
    io, state = build_permission_interrupts({"execute": "ask"})
    yolo_on(state, "a")
    state["thread_id"] = "b"
    assert yolo_active(state, "a") and not yolo_active(state, "b")
    assert _action_for_args(state, "execute", {"command": "x"}) == "ask"
    assert io["execute"]["when"](_fake_req("execute", {"command": "x"}, "b")) is True
    state["thread_id"] = "a"
    assert _action_for_args(state, "execute", {"command": "x"}) == "allow"


def test_yolo_bypasses_hook_decisions(monkeypatch):
    """yolo 短路置于 hooks 之前：hook deny 被 bypass；off 后 hook 恢复生效。"""
    from src import permission_hooks

    io, state = build_permission_interrupts(
        {"execute": "allow"},
        hooks={"permission": [{"match": "execute", "command": ["echo", "x"]}]},
    )
    state["thread_id"] = "ta"
    assert state["hooks"], "hook 规则应已解析入 state"

    calls = []

    def fake_resolve(rules, tool, args, *, thread_id="", project_root=None):
        calls.append(tool)
        return "deny", "hook says deny"

    monkeypatch.setattr(permission_hooks, "resolve_permission_hook", fake_resolve)

    # 无 yolo → hook deny 生效（execute 的 allow 被 hook 覆盖）
    assert _action_for_args(state, "execute", {"command": "any"}) == "deny"

    yolo_on(state, "ta")
    assert _action_for_args(state, "execute", {"command": "any"}) == "allow"
    assert len(calls) == 1, "yolo 短路不应再进入 hook 判定"

    yolo_off(state, "ta")
    assert _action_for_args(state, "execute", {"command": "any"}) == "deny"


# ---------------------------------------------------------------------------
# 替我审批 proxy（ADR-0014）：线程级「放行安全、拦住危险」
# ---------------------------------------------------------------------------

def test_proxy_state_initialised_with_proxy_threads():
    """build_permission_interrupts 返回的 state 含 proxy_threads: set()。"""
    from src.permissions import PROXY_THREADS_KEY

    _io, state = build_permission_interrupts({})
    assert state[PROXY_THREADS_KEY] == set()


def test_build_permission_interrupts_from_state_ensures_proxy_key():
    """复用路径：缺键时 setdefault 保证 proxy_threads 存在。"""
    from src.permissions import PROXY_THREADS_KEY

    _io, state = build_permission_interrupts({})
    del state[PROXY_THREADS_KEY]
    build_permission_interrupts_from_state(state)
    assert state[PROXY_THREADS_KEY] == set()


def test_proxy_pure_functions():
    """proxy_on/off/active 纯函数组：空 id / 缺键 state / 成员 / 幂等。"""
    state = {"thread_id": "t"}
    assert proxy_active(state, "") is False
    assert proxy_active(state, "t") is False  # 缺 proxy_threads 键（旧引用防御）
    state["proxy_threads"] = set()
    assert proxy_active(state, "t") is False
    assert proxy_on(state, "t") is True
    assert proxy_active(state, "t") is True
    assert proxy_on(state, "t") is True  # 幂等 on
    assert proxy_on(state, "") is False  # 空 id no-op
    proxy_off(state, "t")
    assert proxy_active(state, "t") is False
    proxy_off(state, "t")  # 幂等 off，不报错
    proxy_off(state, "")


# Issue #9：YOLO 与 替我审批(proxy) 互斥——开一个自动关另一个（同 thread），off 各自独立


def test_yolo_on_turns_off_proxy_same_thread():
    """开 YOLO 自动关同 thread 的 proxy（互斥，后开者为准）。"""
    state: dict = {}
    proxy_on(state, "t")
    assert proxy_active(state, "t")
    yolo_on(state, "t")
    assert yolo_active(state, "t")
    assert not proxy_active(state, "t")


def test_proxy_on_turns_off_yolo_same_thread():
    """开 proxy 自动关同 thread 的 YOLO（互斥，后开者为准）。"""
    state: dict = {}
    yolo_on(state, "t")
    assert yolo_active(state, "t")
    proxy_on(state, "t")
    assert proxy_active(state, "t")
    assert not yolo_active(state, "t")


def test_yolo_off_and_proxy_off_are_independent():
    """yolo_off 只关 yolo；proxy_off 只关 proxy。"""
    state: dict = {}
    yolo_on(state, "t")
    proxy_on(state, "t")
    assert proxy_active(state, "t") and not yolo_active(state, "t")
    proxy_off(state, "t")
    assert not proxy_active(state, "t") and not yolo_active(state, "t")
    yolo_on(state, "t")
    proxy_on(state, "t")
    assert proxy_active(state, "t")
    yolo_off(state, "t")
    assert proxy_active(state, "t")  # proxy 未被 yolo_off 影响


def test_yolo_proxy_mutual_exclusion_matrix_forward_and_reverse():
    """验收 #4：yolo on→proxy on→yolo off→proxy off 与反序。"""
    state: dict = {}

    def both():
        return (yolo_active(state, "t"), proxy_active(state, "t"))

    assert both() == (False, False)
    yolo_on(state, "t")
    assert both() == (True, False)
    proxy_on(state, "t")
    assert both() == (False, True)
    yolo_off(state, "t")
    assert both() == (False, True)
    proxy_off(state, "t")
    assert both() == (False, False)
    proxy_on(state, "t")
    assert both() == (False, True)
    yolo_on(state, "t")
    assert both() == (True, False)
    proxy_off(state, "t")
    assert both() == (True, False)
    yolo_off(state, "t")
    assert both() == (False, False)


def test_yolo_proxy_mutual_exclusion_thread_isolation():
    """互斥仅限同 thread。"""
    state: dict = {}
    proxy_on(state, "a")
    yolo_on(state, "a")
    assert yolo_active(state, "a") and not proxy_active(state, "a")
    assert not yolo_active(state, "b") and not proxy_active(state, "b")
    yolo_on(state, "b")
    assert not proxy_active(state, "b")
    assert yolo_active(state, "a") and not proxy_active(state, "a")


def test_proxy_file_tools_stay_ask_under_proxy():
    """#54 新语义：proxy 下文件工具（write_file/edit_file/delete）不纳入三档判定，
    保持 ask（旧 ADR-0014「项目根内自动放行」已随 proxy_auto_allow 移除）；
    只有 execute 走 #53 三档判定。"""
    _io, state = build_permission_interrupts({})
    state["thread_id"] = "tp5"
    proxy_on(state, "tp5")

    assert _action_for_args(
        state, "write_file", {"file_path": "notes.md", "content": "x"}
    ) == "ask"
    assert _action_for_args(
        state, "edit_file", {"file_path": "src/x.py", "old_string": "a", "new_string": "b"}
    ) == "ask"
    assert _action_for_args(state, "delete", {"file_path": "notes.md"}) == "ask"
    # proxy off 后同样回落 ask（行为不变量）
    proxy_off(state, "tp5")
    assert _action_for_args(
        state, "write_file", {"file_path": "notes.md", "content": "x"}
    ) == "ask"


def test_proxy_short_circuit_in_action_for_args():
    """proxy 三档：S → allow；D → deny（代批拦截）；线程隔离；yolo 优先。"""
    _io, state = build_permission_interrupts({})
    state["thread_id"] = "tp"
    proxy_on(state, "tp")

    # 安全 execute → allow（无 proxy 时是 ask）
    assert _action_for_args(state, "execute", {"command": "git status"}) == "allow"
    # 危险 execute → D 档代批拦截（deny，不弹窗）
    assert _action_for_args(state, "execute", {"command": "rm -rf /"}) == "deny"
    # delete → 仍 ask
    assert _action_for_args(state, "delete", {"file_path": "x.md"}) == "ask"

    # 线程隔离：线程 B 不开 proxy，不受 A 影响
    state["thread_id"] = "tb"
    assert _action_for_args(state, "execute", {"command": "git status"}) == "ask"

    # yolo 顶短路优先于 proxy（yolo 全放行，proxy 只管安全）
    state["thread_id"] = "tp"
    yolo_on(state, "tp")
    assert _action_for_args(state, "execute", {"command": "rm -rf /"}) == "allow"
    yolo_off(state, "tp")
    # 互斥语义：yolo_on 已连带关闭 proxy；yolo 关闭后线程无 proxy → 复原 ask
    assert _action_for_args(state, "execute", {"command": "rm -rf /"}) == "ask"
    proxy_on(state, "tp")
    # 重新开启 proxy 回落三档：D 档代批拦截
    assert _action_for_args(state, "execute", {"command": "rm -rf /"}) == "deny"


def test_proxy_never_overrides_deny_rule():
    """deny 已在规则解析阶段定案，proxy 绝不覆盖为 allow。"""
    _io, state = build_permission_interrupts({"execute": "deny"})
    state["thread_id"] = "td"
    proxy_on(state, "td")
    assert _action_for_args(state, "execute", {"command": "git status"}) == "deny"
# ---------------------------------------------------------------------------
# 工单 #4：门判定双真源收敛——门读点优先当轮 thread-local，无 thread-local
# 回落共享键 state["thread_id"]（GUI 未走 run_agent_turn / 测试直调 = 旧行为）
# ---------------------------------------------------------------------------


@contextmanager
def _thread_local_tid(tid):
    """把 jump_in_queue 当轮 thread-local 临时置为 tid，退出恢复原值（None = 清除）。

    streaming.run_agent_turn 在 worker 线程入口 set / finally 清 thread-local，
    此处纯内存模拟同一机制（不派生线程、无 IO）。
    """
    from src import jump_in_queue as jq

    prev = jq.get_current_thread_id()
    jq.set_current_thread_id(tid)
    try:
        yield
    finally:
        jq.set_current_thread_id(prev)


def test_gate_prefers_thread_local_when_shared_key_clobbered():
    """YOLO 门：共享键被并发 sched 回合 clobber 成别的 tid，判定跟 thread-local 主线 tid。"""
    _io, state = build_permission_interrupts({"execute": "ask"})
    state["thread_id"] = "sched-7"  # 被并发 sched 回合覆写
    yolo_on(state, "main-1")        # YOLO 登记在主线

    with _thread_local_tid("main-1"):
        assert _action_for_args(state, "execute", {"command": "x"}) == "allow"
        assert _current_turn_tid(state) == "main-1"


def test_gate_falls_back_to_shared_key_without_thread_local():
    """无 thread-local（GUI/测试直调）时门跟共享键——旧行为不回归。"""
    _io, state = build_permission_interrupts({"execute": "ask"})
    yolo_on(state, "t-a")

    with _thread_local_tid(None):  # 显式清除 thread-local
        state["thread_id"] = "t-a"
        assert _action_for_args(state, "execute", {"command": "x"}) == "allow"
        state["thread_id"] = "t-b"
        assert _action_for_args(state, "execute", {"command": "x"}) == "ask"


def test_proxy_gate_prefers_thread_local_when_shared_key_clobbered():
    """proxy 门：共享键被 clobber 成 side tid 时，安全动作仍按 thread-local 主线 tid 放行。"""
    _io, state = build_permission_interrupts({})
    proxy_on(state, "main-1")
    state["thread_id"] = "side-9"  # 被并发 side 回合覆写

    with _thread_local_tid("main-1"):
        # S 档 execute 放行（与 test_proxy_short_circuit_in_action_for_args 同形）
        assert _action_for_args(state, "execute", {"command": "git status"}) == "allow"
        # D 档代批拦截；side-9 未登记 proxy
        assert _action_for_args(state, "execute", {"command": "rm -rf /"}) == "deny"

    with _thread_local_tid(None):
        # 无 thread-local → 跟被 clobber 的共享键：side-9 无 proxy → ask
        assert _action_for_args(state, "execute", {"command": "git status"}) == "ask"


def test_side_guard_prefers_thread_local_when_shared_key_clobbered():
    """side 守卫：共享键被 clobber 成主线 tid 时，仍按 thread-local side tid 拦 task/execute。"""
    from src.permissions import SideTaskGuardMiddleware
    from src.tool_call import ToolCallView

    state = {"thread_id": "t-main"}
    side_open(state, "t-side", "t-main")
    assert side_active(state, "t-side")
    mw = SideTaskGuardMiddleware(state)

    with _thread_local_tid("t-side"):
        out_task = mw.block(ToolCallView(name="task", id="c1"))
        assert out_task is not None and "sub-agents" in out_task
        out_exec = mw.block(ToolCallView(name="execute", id="c2"))
        assert out_exec is not None and "execute 被禁用" in out_exec
        # 读/搜工具放行
        assert mw.block(ToolCallView(name="read_file", id="c3")) is None

    with _thread_local_tid(None):
        # 共享键 = t-main（非 side 会话）→ 全放行（回落 = 旧行为）
        assert mw.block(ToolCallView(name="task", id="c1")) is None
        assert mw.block(ToolCallView(name="execute", id="c2")) is None


def test_hook_thread_id_follows_thread_local(monkeypatch):
    """hook 的 thread_id 关键字也随 thread-local，不被共享键 clobber 带偏。"""
    from src import permission_hooks

    _io, state = build_permission_interrupts(
        {"execute": "ask"},
        hooks={"permission": [{"match": "execute", "command": ["echo", "x"]}]},
    )
    seen = []

    def fake_resolve(rules, tool, args, *, thread_id="", project_root=None):
        seen.append(thread_id)
        return "deny", "hook deny"

    monkeypatch.setattr(permission_hooks, "resolve_permission_hook", fake_resolve)
    state["thread_id"] = "clobbered"

    with _thread_local_tid("main-1"):
        assert _action_for_args(state, "execute", {"command": "echo x"}) == "deny"
    assert seen == ["main-1"]

    with _thread_local_tid(None):
        assert _action_for_args(state, "execute", {"command": "echo x"}) == "deny"
    assert seen == ["main-1", "clobbered"]


def test_proxy_when_predicate_gate_issue8():
    """Issue #8 门控层回归（#54 三档语义）：S 档不中断；D 档 deny 不中断
    （由 deny 中间件拦截 + ⛔ 代批拦截引导）；文件工具不纳入判定 → 仍中断；off 恢复原规则。"""
    from pathlib import Path

    interrupt_on, state = build_permission_interrupts({})
    state["thread_id"] = "tp8"
    proxy_on(state, "tp8")

    when_exec = interrupt_on["execute"]["when"]
    when_write = interrupt_on["write_file"]["when"]
    when_delete = interrupt_on["delete"]["when"]

    outside = str(Path(__file__).resolve().parent.parent.parent / "outside.md")
    assert when_exec(_fake_req("execute", {"command": "Get-Date"}, "a")) is False
    assert when_exec(_fake_req("execute", {"command": "git status"}, "b")) is False
    # D 档：deny 不中断（PermissionDenyMiddleware 拦截 + ⛔ 代批拦截引导）
    assert when_exec(_fake_req("execute", {"command": "rm -rf /"}, "c")) is False
    # 文件工具不纳入 proxy 判定 → 保持 ask 中断
    assert when_write(_fake_req("write_file", {"file_path": "notes.md"}, "d")) is True
    assert when_write(_fake_req("write_file", {"file_path": outside}, "e")) is True
    assert when_delete(_fake_req("delete", {"file_path": "x.md"}, "f")) is True

    proxy_off(state, "tp8")
    assert when_exec(_fake_req("execute", {"command": "git status"}, "g")) is True
    assert when_write(_fake_req("write_file", {"file_path": "notes.md"}, "h")) is True



_PROXY_GATE_ARGS = {
    "execute": {"command": "rm -rf /"},
    "write_file": {"file_path": "x.md", "content": "x"},
    "edit_file": {"file_path": "x.md", "old_string": "a", "new_string": "b"},
    "delete": {"file_path": "x.md"},
}


def test_proxy_review_keys_absent_by_default():
    """#18 纯 expand：不传 kwarg → 两键缺省值；gated 工具行为与注入前一致（全 ask）。"""
    interrupt_on, state = build_permission_interrupts(
        {"execute": "*", "write_file": "*", "edit_file": "*", "delete": "*"},
    )
    assert interrupt_on["execute"]["when"](_fake_req("execute", {"command": "x"}, "a")) is True
    assert state[PROXY_REVIEW_KEY] == {}
    assert state[PROXY_REVIEW_MODEL_KEY] is None
    state["thread_id"] = "t-pr18-a"
    for tool, args in _PROXY_GATE_ARGS.items():
        assert _action_for_args(state, tool, args) == "ask"
        assert tool in interrupt_on


def test_build_permission_interrupts_proxy_review_kwargs():
    """#18 kwarg 注入：state 持有配置与模型客户端的同一引用；非 dict 归一 {}。"""
    cfg = {"enabled": True, "model": "reviewer-x"}
    model = object()
    interrupt_on, state = build_permission_interrupts(
        {}, proxy_review=cfg, proxy_review_model=model
    )
    assert state[PROXY_REVIEW_KEY] is cfg
    assert state[PROXY_REVIEW_MODEL_KEY] is model

    interrupt_on2, state2 = build_permission_interrupts(
        {}, proxy_review="junk", proxy_review_model=None
    )
    assert state2[PROXY_REVIEW_KEY] == {}
    assert state2[PROXY_REVIEW_MODEL_KEY] is None


def test_inject_proxy_review_deps_idempotent_and_none_safe():
    """#18 inject：引用级覆写幂等；state=None 不崩；非 dict 配置归一。"""
    state = {}
    cfg = {"enabled": True}
    model = object()
    inject_proxy_review_deps(state, cfg, model)
    ref_cfg = state[PROXY_REVIEW_KEY]
    ref_model = state[PROXY_REVIEW_MODEL_KEY]
    inject_proxy_review_deps(state, cfg, model)
    assert state[PROXY_REVIEW_KEY] is ref_cfg is cfg
    assert state[PROXY_REVIEW_MODEL_KEY] is ref_model is model
    inject_proxy_review_deps(None, cfg, model)  # state None → no-op，不崩
    inject_proxy_review_deps(state, "junk", None)
    assert state[PROXY_REVIEW_KEY] == {}
    assert state[PROXY_REVIEW_MODEL_KEY] is None


def test_from_state_backfills_proxy_review_keys():
    """#18 旧形态 state 回填：缺键自动 setdefault；门链路行为不变。"""
    state = {"tools": {"execute": "allow"}, "default": "ask", "thread_id": "t-legacy"}
    interrupt_on = build_permission_interrupts_from_state(state)
    assert state[PROXY_REVIEW_KEY] == {}
    assert state[PROXY_REVIEW_MODEL_KEY] is None
    assert interrupt_on["execute"] is False  # allow 占位：不中断、自动放行（_build_interrupt_on 语义）
    assert "write_file" in interrupt_on
    assert _action_for_args(state, "write_file", {"file_path": "x.md", "content": "x"}) == "ask"


def test_proxy_review_injection_is_behavioral_noop():
    """#18 行为回归（纯 expand 证明）：注入前后同一规则表下门判定结果逐一相等。"""
    perms = {"execute": {"*": "ask", "git *": "allow"}, "write_file": "ask"}
    interrupt_on_a, state_a = build_permission_interrupts(perms)
    interrupt_on_b, state_b = build_permission_interrupts(perms)
    state_a["thread_id"] = "ta"
    state_b["thread_id"] = "tb"
    cfg = {"enabled": True, "model": "reviewer-x"}
    model = object()
    inject_proxy_review_deps(state_b, cfg, model)
    cases = [
        ("execute", {"command": "git status"}),
        ("execute", {"command": "rm -rf /"}),
        ("execute", {"command": "ls"}),
        ("write_file", {"file_path": "x.md", "content": "x"}),
        ("delete", {"file_path": "x.md"}),
    ]
    for tool, args in cases:
        assert _action_for_args(state_b, tool, args) == _action_for_args(state_a, tool, args)
    assert _action_for_args(state_b, "execute", {"command": "git status"}) == "allow"
    assert _action_for_args(state_b, "execute", {"command": "rm -rf /"}) == "ask"




def test_subagent_pending_empty_tid_noop():
    state: dict = {}
    e = {"subagent_name": "bot", "task_desc": "t", "payload": {}, "ts": 0.0}
    subagent_pending_set(state, "", e)
    subagent_pending_set(state, None, e)
    assert "subagent_pending" not in state
    assert subagent_pending_active(state, "") is False
    assert subagent_pending_entry(state, "") is None
    subagent_pending_clear(state, "")
    subagent_pending_clear(state, None)
    assert "subagent_pending" not in state


def test_subagent_pending_set_idempotent_overwrite():
    state: dict = {}
    e1 = {"subagent_name": "bot", "task_desc": "a", "payload": {"p": 1}, "ts": 1.0}
    e2 = {"subagent_name": "bot", "task_desc": "b", "payload": {"p": 2}, "ts": 2.0}
    subagent_pending_set(state, "t1", e1)
    subagent_pending_set(state, "t1", e2)
    got = subagent_pending_entry(state, "t1")
    assert got is not None and got["task_desc"] == "b"  # 后写覆盖
    assert got["payload"] is e2["payload"]  # 顶层浅拷贝、payload 共享引用
    assert subagent_pending_active(state, "t1") is True


def test_subagent_pending_entry_shape_shallow_copy():
    state: dict = {}
    e = {"subagent_name": "bot", "task_desc": "t", "payload": {"requester": {"subagent_name": "bot"}}, "ts": 3.0}
    subagent_pending_set(state, "t1", e)
    subagent_pending_set(state, "t2", e)  # 同一 entry 挂两个 tid
    got1 = subagent_pending_entry(state, "t1")
    assert got1 is not e  # 顶层浅拷贝，不返回原 entry 对象
    assert got1["payload"] is e["payload"]  # payload 未深拷贝
    got1["subagent_name"] = "mutated"
    assert e["subagent_name"] == "bot"
    assert subagent_pending_entry(state, "t2")["subagent_name"] == "bot"
    got1["payload"]["requester"]["subagent_name"] = "shared"
    assert e["payload"]["requester"]["subagent_name"] == "shared"  # payload 共享引用，反写穿透


def test_subagent_pending_clear_missing_and_corrupt():
    state: dict = {}
    subagent_pending_clear(state, "nope")  # 无 pending 键 → 不报错
    assert subagent_pending_active(state, "nope") is False
    assert subagent_pending_entry(state, "nope") is None
    legacy = {"tools": {"execute": "ask"}, "default": "ask"}
    assert subagent_pending_active(legacy, "t1") is False
    assert subagent_pending_entry(legacy, "t1") is None
    corrupt = {"subagent_pending": "oops"}  # 非 dict 脏值
    assert subagent_pending_active(corrupt, "t1") is False
    assert subagent_pending_entry(corrupt, "t1") is None
    subagent_pending_clear(corrupt, "t1")  # 脏值不得炸


# ---------------------------------------------------------------------------
# #107③ 共享键回落面封死 + 显式回合 thread_id 单一读源（并发回归矩阵）
# ---------------------------------------------------------------------------


def test_sync_permission_context_never_writes_shared_tid():
    """#107: 共享键 state["thread_id"] 的唯一生产写路径已封死——sync 只写 project_root。"""
    from src.permissions import sync_permission_context

    state: dict = {}
    sync_permission_context(state, project_root="/tmp/x")
    assert state.get("project_root") == "/tmp/x"
    assert "thread_id" not in state

    sync_permission_context(None)  # state=None no-op，不炸
    sync_permission_context(state)  # project_root=None 不写
    assert "thread_id" not in state


def test_current_turn_tid_contextvar_wins_shared_key_vestigial():
    """#107: 回合 tid 真源 = jump_in_queue ContextVar；共享键 vestigial 回落，stale 值不得夺判。"""
    from src.permissions import current_turn_tid

    with _thread_local_tid("t-x"):
        # 共享键被并发侧 clobber 成 stale → 判定跟回合 ContextVar
        assert current_turn_tid({"thread_id": "stale"}) == "t-x"
    with _thread_local_tid(None):
        assert current_turn_tid({}) == ""
        # 无回合上下文（测试直调 / GUI 直调）→ vestigial 读共享键，fail-safe 更严
        assert current_turn_tid({"thread_id": "t-y"}) == "t-y"


def test_collect_decisions_explicit_tid_immune_concurrent_clobber(monkeypatch):
    """#107③: collect_interrupt_decisions 的显式 thread_id kwarg = 回合级单一读源，
    免疫并发 sched 回合对 ContextVar / 共享键的 clobber；hook 收到的是回合 tid。"""
    import threading
    from types import SimpleNamespace

    from src import jump_in_queue as jq
    from src import streaming

    captured: list = []

    def fake_resolve(rules, tool, args, *, thread_id="", project_root=None):
        captured.append(thread_id)
        return ("allow", None)

    monkeypatch.setattr("src.permission_hooks.resolve_permission_hook", fake_resolve)

    intr = SimpleNamespace(value={"action_requests": [{"name": "execute", "args": {"command": "x"}}]})
    state = {"hooks": ["placeholder"], "thread_id": "old-shared"}

    stop = threading.Event()

    def hammer():
        # 模拟并发 sched 回合 clobber ContextVar / 共享键
        while not stop.is_set():
            jq.set_current_thread_id("sched-x")
            state["thread_id"] = "sched-x"

    h = threading.Thread(target=hammer, daemon=True)
    h.start()
    try:
        result = streaming.collect_interrupt_decisions(
            [intr],
            lambda inv: {"decision": "approve"},
            permission_state=state,
            thread_id="main-1",
        )
    finally:
        stop.set()
        h.join()
    assert result == {"decisions": [{"type": "approve"}]}
    assert captured and all(t == "main-1" for t in captured)

    # 显式 tid 缺失 → 回落共享键（vestigial 读，fail-safe 更严）
    intr2 = SimpleNamespace(value={"action_requests": [{"name": "execute", "args": {"command": "y"}}]})
    state2 = {"hooks": ["placeholder"], "thread_id": "old-shared"}
    captured.clear()
    streaming.collect_interrupt_decisions(
        [intr2], lambda inv: {"decision": "approve"}, permission_state=state2,
    )
    assert captured == ["old-shared"]


def test_yolo_verdict_follows_turn_tid():
    """#107: yolo 判定跟回合 tid——并发侧 clobber 到别的 tid 不夺判；
    共享键 vestigial，直调仍 honored（旧测试语义保留）。"""
    _io, state = build_permission_interrupts({"execute": "ask"})
    yolo_on(state, "t-y")

    with _thread_local_tid("t-y"):
        assert _action_for_args(state, "execute", {"command": "x"}) == "allow"
    with _thread_local_tid("t-z"):  # 回合 tid 被并发侧 clobber 成别的线程 → 回落 ask
        assert _action_for_args(state, "execute", {"command": "x"}) == "ask"
    with _thread_local_tid(None):  # 无回合上下文：vestigial 共享键仍作判定（直调）
        state["thread_id"] = "t-y"
        assert _action_for_args(state, "execute", {"command": "x"}) == "allow"
        state["thread_id"] = "t-z"
        assert _action_for_args(state, "execute", {"command": "x"}) == "ask"


# ---------------------------------------------------------------------------
# #121 P2: proxy tier gate (_proxy_action N-branch) tests.
# In-memory only; imports kept local so the module import block stays intact.
# ---------------------------------------------------------------------------


def _proxy_state(tiers=None):
    _io, state = build_permission_interrupts({})
    state["thread_id"] = "pt"
    state["project_root"] = "C:\\proj"
    from src.permissions import inject_proxy_tiers
    inject_proxy_tiers(state, tiers)
    proxy_on(state, "pt")
    return state


def test_proxy_gate_danger_denied_by_default():
    # D-table verdicts deny even under the default tier policy.
    state = _proxy_state()
    with _thread_local_tid(None):
        assert _action_for_args(
            state, "execute", {"command": "taskkill /im a.exe"}
        ) == "deny"
    from src.permissions import PROXY_CLASSIFY_KEY
    assert state[PROXY_CLASSIFY_KEY] == {}


def test_proxy_gate_t1_fail_closed_without_model_and_caches():
    # Default tiers (empty table): only "deny" policy is honored at the
    # gate; the N pipeline (no model here) fail-closes to deny (tix02); the classify result is cached for
    # the ledger (P2 evidence, P3 adds the evidence key for the
    # reviewer's script_aware read).
    state = _proxy_state()
    with _thread_local_tid(None):
        assert _action_for_args(
            state, "execute", {"command": "pytest"}
        ) == "deny"
    from src.permissions import PROXY_CLASSIFY_KEY
    assert state[PROXY_CLASSIFY_KEY]["pt"] == {
        "tier": "T1",
        "label": "dev-loop:pytest",
        "evidence": {"dev-loop": "pytest"},
    }


def test_proxy_gate_t3_deny_policy_denied():
    state = _proxy_state({"T3": "deny"})
    with _thread_local_tid(None):
        assert _action_for_args(
            state, "execute", {"command": "python scripts/x.py"}
        ) == "deny"
    from src.permissions import PROXY_CLASSIFY_KEY
    assert state[PROXY_CLASSIFY_KEY]["pt"] == {
        "tier": "T3",
        "label": "script:scripts/x.py",
        "evidence": {"script": "scripts/x.py", "in_project": True},
    }


def test_proxy_gate_t1_allow_policy_not_honored_fail_closed():
    # P4b-gate: tier "allow" is deliberately not honored at the gate;
    # such commands fall into the N pipeline: no model -> fail-closed deny (tix02).
    state = _proxy_state({"T1": "allow"})
    with _thread_local_tid(None):
        assert _action_for_args(
            state, "execute", {"command": "pytest"}
        ) == "deny"


def test_proxy_gate_t4_preempts_policy():
    # T4 denies even when the tier policy says review.
    state = _proxy_state({"T4": "review"})
    with _thread_local_tid(None):
        assert _action_for_args(
            state, "execute", {"command": "shutdown /s"}
        ) == "deny"


def test_proxy_gate_fail_closed_no_cache():
    # Unclassifiable command (unclosed quote): no classify cache is written
    # and the N pipeline fail-closes to deny without a model (tix02).
    state = _proxy_state()
    with _thread_local_tid(None):
        assert _action_for_args(
            state, "execute", {"command": 'echo "unclosed'}
        ) == "deny"
    from src.permissions import PROXY_CLASSIFY_KEY
    assert "pt" not in state[PROXY_CLASSIFY_KEY]


def test_proxy_gate_proxy_off_stays_ask():
    state = _proxy_state()
    proxy_off(state, "pt")
    with _thread_local_tid(None):
        assert _action_for_args(
            state, "execute", {"command": "taskkill /im a.exe"}
        ) == "ask"
    from src.permissions import PROXY_CLASSIFY_KEY
    assert state[PROXY_CLASSIFY_KEY] == {}


def test_proxy_gate_yolo_short_circuits_before_classify():
    state = _proxy_state()
    yolo_on(state, "pt")
    with _thread_local_tid(None):
        assert _action_for_args(
            state, "execute", {"command": "taskkill /im a.exe"}
        ) == "allow"
    from src.permissions import PROXY_CLASSIFY_KEY
    assert state[PROXY_CLASSIFY_KEY] == {}


def test_proxy_gate_file_tools_unaffected():
    # Tiers gate execute only; file tools keep their own action.
    state = _proxy_state({"T3": "deny"})
    with _thread_local_tid(None):
        assert _action_for_args(
            state, "write_file", {"file_path": "a.md"}
        ) == "ask"


def test_proxy_state_shape_and_injection():
    from src.permissions import (
        PROXY_CLASSIFY_KEY,
        PROXY_TIERS_KEY,
        inject_proxy_tiers,
    )

    _io, state = build_permission_interrupts({})
    assert state[PROXY_TIERS_KEY] == {}
    assert state[PROXY_CLASSIFY_KEY] == {}
    del state[PROXY_TIERS_KEY]
    del state[PROXY_CLASSIFY_KEY]
    build_permission_interrupts_from_state(state)
    assert state[PROXY_TIERS_KEY] == {}
    assert state[PROXY_CLASSIFY_KEY] == {}

    inject_proxy_tiers(None)  # no-op: must not raise

    empty = {}
    inject_proxy_tiers(empty, "junk")
    assert empty[PROXY_TIERS_KEY] == {}

    _io2, state2 = build_permission_interrupts({}, proxy_tiers={"T1": "allow"})
    assert state2[PROXY_TIERS_KEY] == {"T1": "allow"}
    assert state2[PROXY_CLASSIFY_KEY] == {}


def test_proxy_gate_t4_defense_in_depth(monkeypatch):
    # Seam-level: a forced T4 classification denies regardless of the tier
    # policy (defense in depth beyond the string-table D verdict).
    import src.exec_tiers as et

    monkeypatch.setattr(
        et, "classify_execution",
        lambda cmd, root=None: ("T4", {"danger": "forced"}),
    )
    for tiers in ({"T4": "review"}, {"T4": "allow"}, None):
        state = _proxy_state(tiers)
        with _thread_local_tid(None):
            assert _action_for_args(
                state, "execute", {"command": "weird --flag"}
            ) == "deny"
        from src.permissions import PROXY_CLASSIFY_KEY
        assert state[PROXY_CLASSIFY_KEY]["pt"] == {
            "tier": "T4",
            "label": "danger:forced",
            "evidence": {"danger": "forced"},
        }


# ---------- #176：文件工具判定层（permissions 层回归）----------

SAFEC = '{"verdict": "safe", "reasoning": "x", "confidence": "high", "risk_class": ""}'


class _MiniModel:
    def __init__(self, content):
        self.content = content
        self.calls = 0

    def invoke(self, prompt, **kwargs):
        self.calls += 1
        return SimpleNamespace(content=self.content)


def test_inject_proxy_vault_root_shapes():
    """inject_proxy_vault_root：None 状态 no-op；None/空串/空白 → None；~ 展开；build 缺省 None；from_state setdefault 保留。"""
    inject_proxy_vault_root(None, "C:/vault")
    ds = {}
    inject_proxy_vault_root(ds, None)
    assert ds[PROXY_VAULT_ROOT_KEY] is None
    inject_proxy_vault_root(ds, "")
    assert ds[PROXY_VAULT_ROOT_KEY] is None
    inject_proxy_vault_root(ds, "   ")
    assert ds[PROXY_VAULT_ROOT_KEY] is None
    inject_proxy_vault_root(ds, "~/vault")
    assert ds[PROXY_VAULT_ROOT_KEY] == os.path.expanduser("~/vault")
    _, ds2 = build_permission_interrupts({})
    assert ds2[PROXY_VAULT_ROOT_KEY] is None
    ds2[PROXY_VAULT_ROOT_KEY] = "C:/myvault"
    io3 = build_permission_interrupts_from_state(ds2)
    assert ds2[PROXY_VAULT_ROOT_KEY] == "C:/myvault"
    assert "write_file" in io3


def test_file_tools_off_stays_ask_no_model():
    """AC#1 回归：file_tools=False（显式关；#244 起缺省已翻转为开）→ write_file 维持 ask，零模型零审计。"""
    model = _MiniModel(SAFEC)
    io, state = build_permission_interrupts({})
    inject_proxy_review_deps(
        state, {"enabled": True, "file_tools": False, "retries": 1}, model)
    state["thread_id"] = "t176"
    proxy_on(state, "t176")
    with _thread_local_tid(None):
        assert _action_for_args(
            state, "write_file", {"file_path": "notes.md", "content": "x"}
        ) == "ask"
    assert model.calls == 0


def test_file_tools_on_safe_allows():
    """AC#2（permissions 层）：file_tools=True + safe/high → 自动放行，1 次模型调用。"""
    model = _MiniModel(SAFEC)
    io, state = build_permission_interrupts({})
    inject_proxy_review_deps(
        state, {"enabled": True, "file_tools": True, "retries": 1}, model)
    state["thread_id"] = "t177"
    proxy_on(state, "t177")
    with _thread_local_tid(None):
        assert _action_for_args(
            state, "write_file", {"file_path": "notes.md", "content": "x"}
        ) == "allow"
    assert model.calls == 1


def test_execute_semantics_unchanged_by_file_tools():
    """非目标证明：file_tools=True 不改变 execute 语义（S 档静默放行，零模型调用）。"""
    model = _MiniModel(SAFEC)
    io, state = build_permission_interrupts({})
    inject_proxy_review_deps(
        state, {"enabled": True, "file_tools": True, "retries": 1}, model)
    state["thread_id"] = "t178"
    proxy_on(state, "t178")
    with _thread_local_tid(None):
        calls_before = model.calls
        assert _action_for_args(
            state, "execute", {"command": "git status"}
        ) == "allow"
        assert model.calls == calls_before

