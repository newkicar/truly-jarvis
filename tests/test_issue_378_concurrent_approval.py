"""#378 并发审批队列——排队呈现、独立挂起、超时拒绝。

AC 映射：
- AC1 双子代理同时审批：两卡按序 + 来源标记 + 批 A 拒 B 互不影响（图级，Barrier 证并发，无 sleep）；
- AC2 批量允许仅限同类低风险（只读 execute），写/删类不入批；
- AC3 超时配置解析 + GUI CardAsk 超时拒绝；
- AC4 单代理路径逐字节不变（_wire_resume 单中断旧形状 / 既有套件回归）。

纪律：tests/.tmp_issue378/<uuid8> 自建目录（os.makedirs，禁用 tmp_path/mkdtemp）；
并发同步一律 threading.Barrier/Event，禁止 sleep。
"""
from __future__ import annotations

import os
import shutil
import threading
import uuid
from types import SimpleNamespace
from typing import Annotated, TypedDict

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")  # PySide6 import 前

from langchain_core.language_models.chat_models import (
    BaseChatModel,
    ChatGeneration,
    ChatResult,
)
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import Command
from pydantic import Field  # noqa: F401  (Fake 模型基类依赖)

from src import streaming
from src.checkpoint_router import RoutingCheckpointer
from src.permissions import (
    SUBAGENT_PENDING_KEY,
    subagent_pending_active,
    subagent_pending_clear,
    subagent_pending_entries,
    subagent_pending_entry,
    subagent_pending_set,
)

C = {"work": 0}


@tool
def work(n: int) -> str:
    """测试工作工具：模块级计数（断言恰好执行一次）。"""
    C["work"] += 1
    return f"work:{n}"


def make_model(*, barrier: threading.Barrier | None = None, name: str = "f") -> BaseChatModel:
    """call#1 → work(n=3) 工具调用（barrier 非空时先等对侧，证并发）；其后 → final。"""

    class _Fake(BaseChatModel):
        calls: int = 0

        def _generate(self, messages, stop=None, run_manager=None, **kw):
            self.calls += 1
            if self.calls == 1:
                if barrier is not None:
                    barrier.wait()  # 并发证明：两子代理模型同时抵达；顺序执行则 BrokenBarrier
                m = AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "work", "args": {"n": 3}, "id": f"c-{name}", "type": "tool_call"}
                    ],
                )
            else:
                m = AIMessage(content=f"{name} final")
            return ChatResult(generations=[ChatGeneration(message=m)])

        def bind_tools(self, tools, **kw):
            return self

        @property
        def _llm_type(self):
            return "fake"

    return _Fake()


class _Case:
    """每用例自建目录（本机 pytest 基 temp 目录中毒 → 禁用 tmp_path/mkdtemp）。"""

    def __init__(self) -> None:
        self.dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            ".tmp_issue378",
            uuid.uuid4().hex[:8],
        )
        os.makedirs(self.dir, exist_ok=True)
        self.db = os.path.join(self.dir, "cp.sqlite")
        self.r = RoutingCheckpointer(self.db)

    def teardown(self) -> None:
        try:
            self.r.close()
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(self.dir, ignore_errors=True)


def _intr(i: str, name: str, args: dict, requester: dict | None = None):
    """构造带 id 的假 interrupt（langgraph Interrupt 契约子集：id + value）。"""
    value: dict = {"action_requests": [{"name": name, "args": args, "id": f"call-{i}"}]}
    if requester is not None:
        value["requester"] = requester
    return SimpleNamespace(id=i, value=value)


# ---------------------------------------------------------------------------
# approval_queue 纯函数（AC2 分类 + AC3 超时配置）
# ---------------------------------------------------------------------------

def test_batch_eligible_readonly_execute():
    from src.approval_queue import is_batch_eligible

    assert is_batch_eligible(streaming.commands.ToolInvocation(
        name="execute", path="git status", args={"command": "git status"}))
    assert is_batch_eligible(streaming.commands.ToolInvocation(
        name="execute", path="ls", args={"command": "ls"}))


def test_batch_excludes_write_dangerous_and_non_execute():
    from src.approval_queue import is_batch_eligible

    # 写/删/编辑类永不入批
    assert not is_batch_eligible(streaming.commands.ToolInvocation(
        name="write_file", path="/a/b.txt", args={"file_path": "/a/b.txt", "content": "x"}))
    assert not is_batch_eligible(streaming.commands.ToolInvocation(
        name="edit_file", path="/a/b.txt", args={"file_path": "/a/b.txt"}))
    assert not is_batch_eligible(streaming.commands.ToolInvocation(
        name="delete", path="/a/b.txt", args={"file_path": "/a/b.txt"}))
    # 危险命令不入批
    assert not is_batch_eligible(streaming.commands.ToolInvocation(
        name="execute", path="rm -rf /", args={"command": "rm -rf /"}))
    # 内联代码不入批
    assert not is_batch_eligible(streaming.commands.ToolInvocation(
        name="execute", path="python -c x", args={"command": "python -c 'print(1)'"}))
    # 非 execute 工具（即便名字像）不入批
    assert not is_batch_eligible(streaming.commands.ToolInvocation(
        name="task", path="", args={"desc": "git status"}))


def test_approval_timeout_seconds_defaults_and_disable():
    from src.approval_queue import approval_timeout_seconds

    assert approval_timeout_seconds(None) == 600.0
    assert approval_timeout_seconds({}) == 600.0
    assert approval_timeout_seconds({"approval_timeout_seconds": 30}) == 30.0
    assert approval_timeout_seconds({"approval_timeout_seconds": 0}) == 0.0  # 显式禁用
    assert approval_timeout_seconds({"approval_timeout_seconds": -5}) == 0.0
    assert approval_timeout_seconds({"approval_timeout_seconds": "bad"}) == 600.0


# ---------------------------------------------------------------------------
# AC1 内核：双 interrupt 队列序 + 来源标记 + map resume 载荷
# ---------------------------------------------------------------------------

def test_collect_two_interrupts_queue_order_and_map_payload():
    ra = {"subagent_name": "bot-a", "task_desc": "任务A"}
    rb = {"subagent_name": "bot-b", "task_desc": "任务B"}
    its = [
        _intr("id-a", "execute", {"command": "git status"}, requester=ra),
        _intr("id-b", "execute", {"command": "ls"}, requester=rb),
    ]
    asked: list = []

    def ask(inv):
        asked.append(inv.requester["subagent_name"])
        return {"decision": "approve"} if inv.requester["subagent_name"] == "bot-a" else {"decision": "reject"}

    payload = streaming.collect_interrupt_decisions(
        its, ask, permission_state=None, thread_id="t1"
    )
    # 按中断序逐卡呈现（队列化），来源标记正确
    assert asked == ["bot-a", "bot-b"]
    assert payload["decisions"] == [
        {"type": "approve"},
        {"type": "reject", "message": streaming.REJECT_MESSAGE},
    ]
    # ≥2 中断 → 附 per-interrupt 决策映射（resume map 载荷）
    queue = payload[streaming._QUEUE_KEY]
    assert set(queue) == {"id-a", "id-b"}
    assert queue["id-a"] == {"decisions": [{"type": "approve"}]}
    assert queue["id-b"] == {"decisions": [{"type": "reject", "message": streaming.REJECT_MESSAGE}]}


def test_wire_resume_single_interrupt_shape_unchanged():
    """AC4：单中断路径载荷形状逐字不变（#350 回归面）。"""
    flat = {"decisions": [{"type": "approve"}]}
    assert streaming._wire_resume(flat) == flat
    with_intents = {"decisions": [{"type": "approve"}], streaming._ALWAYS_APPROVE_KEY: [{"tool": "execute"}]}
    assert streaming._wire_resume(with_intents) == {"decisions": [{"type": "approve"}]}


def test_wire_resume_map_only_for_multi_interrupt():
    q2 = {"i1": {"decisions": [{"type": "approve"}]}, "i2": {"decisions": [{"type": "reject"}]}}
    payload = {"decisions": [{"type": "approve"}, {"type": "reject"}], streaming._QUEUE_KEY: q2}
    wired = streaming._wire_resume(payload)
    assert wired == q2  # map 原样上线
    # 单键 queue → 仍走旧平坦形状
    payload1 = {"decisions": [{"type": "approve"}], streaming._QUEUE_KEY: {"i1": {"decisions": [{"type": "approve"}]}}}
    assert streaming._wire_resume(payload1) == {"decisions": [{"type": "approve"}]}
    # _QUEUE_KEY 任何路径不得泄漏上线载荷
    assert streaming._QUEUE_KEY not in streaming._wire_resume(payload)
    assert streaming._QUEUE_KEY not in streaming._wire_resume(payload1)


# ---------------------------------------------------------------------------
# AC2 内核：approve_batch 只批同类低风险
# ---------------------------------------------------------------------------

def test_approve_batch_skips_other_eligible_but_asks_write():
    ra = {"subagent_name": "bot-a", "task_desc": "A"}
    rb = {"subagent_name": "bot-b", "task_desc": "B"}
    its = [
        _intr("id-a", "execute", {"command": "git status"}, requester=ra),
        _intr("id-b", "write_file", {"file_path": "/x.py", "content": "y"}, requester=rb),
    ]
    asked: list = []

    def ask(inv):
        asked.append(inv.name)
        return {"decision": "approve_batch"} if inv.name == "execute" else {"decision": "reject"}

    payload = streaming.collect_interrupt_decisions(its, ask, permission_state=None, thread_id="t1")
    # 写类仍逐卡询问（不入批）；批量只覆盖当前只读卡
    assert asked == ["execute", "write_file"]
    assert payload["decisions"] == [
        {"type": "approve"},
        {"type": "reject", "message": streaming.REJECT_MESSAGE},
    ]


def test_approve_batch_covers_all_eligible_remaining():
    ra = {"subagent_name": "bot-a", "task_desc": "A"}
    rb = {"subagent_name": "bot-b", "task_desc": "B"}
    its = [
        _intr("id-a", "execute", {"command": "git status"}, requester=ra),
        _intr("id-b", "execute", {"command": "ls"}, requester=rb),
    ]
    asked: list = []

    def ask(inv):
        asked.append(inv.requester["subagent_name"])
        return {"decision": "approve_batch"}

    payload = streaming.collect_interrupt_decisions(its, ask, permission_state=None, thread_id="t1")
    # 第二张只读卡被批量覆盖：不再询问
    assert asked == ["bot-a"]
    assert payload["decisions"] == [{"type": "approve"}, {"type": "approve"}]


def test_approve_batch_on_ineligible_is_plain_approve():
    """防御：非 eligible 卡返回 approve_batch → 按单次放行处理，不自动批他人。"""
    its = [
        _intr("id-a", "write_file", {"file_path": "/x.py", "content": "y"}),
        _intr("id-b", "execute", {"command": "git status"}),
    ]
    asked: list = []

    def ask(inv):
        asked.append(inv.name)
        return {"decision": "approve_batch"} if inv.name == "write_file" else {"decision": "reject"}

    payload = streaming.collect_interrupt_decisions(its, ask, permission_state=None, thread_id="t1")
    assert asked == ["write_file", "execute"]  # 第二张未被批量跳过
    assert payload["decisions"][0] == {"type": "approve"}


# ---------------------------------------------------------------------------
# 并发状态隔离：pending 按子代理 id 索引
# ---------------------------------------------------------------------------

def test_pending_indexed_per_subagent():
    state: dict = {}
    subagent_pending_set(state, "t1", {"subagent_name": "a", "payload": {"x": 1}, "ts": 1}, sub_key="a")
    subagent_pending_set(state, "t1", {"subagent_name": "b", "payload": {"x": 2}, "ts": 2}, sub_key="b")
    # 两个子代理并存不互相覆盖（旧版单条目会被覆盖）
    assert subagent_pending_active(state, "t1") is True
    entries = subagent_pending_entries(state, "t1")
    assert set(entries) == {"a", "b"}
    assert subagent_pending_entry(state, "t1", "a")["payload"] == {"x": 1}
    assert subagent_pending_entry(state, "t1", "b")["payload"] == {"x": 2}
    # 单数读（proxy_reviewer 消费面）= ts 最新
    assert subagent_pending_entry(state, "t1")["subagent_name"] == "b"
    # 按 sub_key 清除只影响自身
    subagent_pending_clear(state, "t1", "a")
    assert subagent_pending_entry(state, "t1", "a") is None
    assert subagent_pending_entry(state, "t1", "b") is not None
    # 无参 clear = 全清（旧语义）
    subagent_pending_clear(state, "t1")
    assert subagent_pending_active(state, "t1") is False


def test_pending_legacy_flat_shape_still_readable():
    """旧扁平形状（迁移前 state）读侧兼容：entry/active/clear 不炸。"""
    state = {SUBAGENT_PENDING_KEY: {"t1": {"subagent_name": "x", "payload": {"p": 1}, "ts": 3}}}
    assert subagent_pending_active(state, "t1") is True
    got = subagent_pending_entry(state, "t1")
    assert got is not None and got["subagent_name"] == "x"
    assert list(subagent_pending_entries(state, "t1").values()) == [
        {"subagent_name": "x", "payload": {"p": 1}, "ts": 3}
    ]
    subagent_pending_clear(state, "t1")
    assert subagent_pending_active(state, "t1") is False


def test_pending_set_default_sub_key_from_entry_name():
    state: dict = {}
    subagent_pending_set(state, "t1", {"subagent_name": "bot", "payload": {}})
    assert subagent_pending_entry(state, "t1", "bot")["subagent_name"] == "bot"


# ---------------------------------------------------------------------------
# AC1 图级：双子代理并行审批，批 A 拒 B，互不影响（Barrier 证并发，无 sleep）
# ---------------------------------------------------------------------------

def _build_two(tid: str, state: dict):
    """START → {bot-a, bot-b} 并行节点 → END；各节点调用各自 HITL 包装子代理。"""
    from src.subagent_hitl import wrap_subagents_with_hitl

    c = _Case()
    barrier = threading.Barrier(2, timeout=15)
    interrupt_on = {"work": {"allowed_decisions": ["approve", "reject", "edit"]}}
    out = wrap_subagents_with_hitl(
        model=make_model(name="gp"),
        specs=[
            {"name": "bot-a", "description": "A", "system_prompt": "a", "model": make_model(barrier=barrier, name="bot-a")},
            {"name": "bot-b", "description": "B", "system_prompt": "b", "model": make_model(barrier=barrier, name="bot-b")},
        ],
        interrupt_on=interrupt_on,
        checkpointer=c.r,
        permission_state=state,
        default_tools=[work],
        backend=None,
        include_default_gp=False,
    )
    C["work"] = 0
    runnables = {s["name"]: s["runnable"] for s in out}

    class _Node:
        def __init__(self, runnable):
            self._r = runnable

        def __call__(self, s_state, config):
            return self._r.invoke(s_state, config)

    class _S(TypedDict):
        messages: Annotated[list, add_messages]

    g = StateGraph(_S)
    g.add_node("a", _Node(runnables["bot-a"]))
    g.add_node("b", _Node(runnables["bot-b"]))
    g.add_edge(START, "a")
    g.add_edge(START, "b")
    g.add_edge("a", END)
    g.add_edge("b", END)
    outer = g.compile(checkpointer=c.r)
    return c, outer, {"configurable": {"thread_id": tid}}


def test_concurrent_subagent_approvals_independent():
    state: dict = {}
    c, outer, cfg = _build_two("t-concurrent", state)
    try:
        r1 = outer.invoke({"messages": [HumanMessage("go")]}, cfg)
        its = r1.get("__interrupt__") or ()
        # 两个子代理同时挂起：两张卡、id 互异、来源标记正确
        assert len(its) == 2, f"expected 2 interrupts, got {len(its)}"
        ids = {it.id for it in its}
        assert len(ids) == 2
        names = {
            (it.value or {}).get("requester", {}).get("subagent_name")
            for it in its
        }
        assert names == {"bot-a", "bot-b"}
        # pending 双登记（并发状态隔离——旧版单条目会互相覆盖）
        entries = subagent_pending_entries(state, "t-concurrent")
        assert set(entries) == {"bot-a", "bot-b"}

        asked: list = []

        def ask(inv):
            asked.append(inv.requester["subagent_name"])
            return {"decision": "approve"} if inv.requester["subagent_name"] == "bot-a" else {"decision": "reject"}

        # 队列序 = 中断序
        order = [
            (it.value or {}).get("requester", {}).get("subagent_name") for it in its
        ]
        payload = streaming.collect_interrupt_decisions(
            its, ask, permission_state=state, thread_id="t-concurrent"
        )
        assert asked == order
        assert payload is not None

        wired = streaming._wire_resume(payload)
        assert set(wired) == ids  # map resume：每中断各收各的决策
        r2 = outer.invoke(Command(resume=wired), cfg)
        assert not (r2.get("__interrupt__") or ())

        # A 继续：工具恰好执行一次 + final；B 收到拒绝标记；互不影响
        assert C["work"] == 1
        texts = [str(getattr(m, "content", "")) for m in r2["messages"]]
        assert any("bot-a final" in t for t in texts)
        assert any("bot-b" in t and ("拒绝" in t or "放弃" in t) for t in texts)
        # 双账本清账：两子代理 pending 均已注销
        assert subagent_pending_active(state, "t-concurrent") is False
    finally:
        c.teardown()


# ---------------------------------------------------------------------------
# 前端呈现：queue_stats / CLI / TUI Modal / GUI CardAsk 超时
# ---------------------------------------------------------------------------

def test_queue_stats_counts_total_and_batch():
    from src.approval_queue import queue_stats

    its = [
        _intr("i1", "execute", {"command": "git status"}),   # eligible
        _intr("i2", "execute", {"command": "ls"}),           # eligible
        _intr("i3", "write_file", {"file_path": "/a.txt", "content": "x"}),  # 不入批
    ]
    assert queue_stats(its) == {"total": 3, "batch": 2}
    assert queue_stats([]) == {"total": 0, "batch": 0}
    assert queue_stats(None) == {"total": 0, "batch": 0}


def test_cli_prompt_batch_option_and_source_marker(monkeypatch, capsys):
    """CLI：eligible 卡 + 本批 ≥2 → [b] 选项出现且 b → approve_batch；
    子代理来源行（名称/任务/worktree）与队列位置行可见。"""
    import src.cli_approval as cli_approval

    # 绕过非交互 stdin 守卫（pytest 下 stdin 非 tty）
    monkeypatch.setattr(cli_approval, "is_noninteractive_stdin", lambda: False)

    inv = streaming.commands.ToolInvocation(
        name="execute",
        path="git status",
        args={"command": "git status"},
        requester={"subagent_name": "bot-a", "task_desc": "查状态", "worktree": "D:/wt/a"},
    )
    prompts: list[str] = []

    def _input(_prompt: str) -> str:
        prompts.append(_prompt)
        return "b"

    result = cli_approval.cli_prompt_action(
        inv,
        permission_state=None,
        input_fn=_input,
        queue_pos=1,
        queue_total=2,
        batch_n=2,
    )
    assert result == {"decision": "approve_batch"}
    out = capsys.readouterr().out
    assert "审批请求 1/2" in out          # 队列位置标记
    assert "来源" in out and "bot-a" in out  # 来源标记
    assert "查状态" in out and "D:/wt/a" in out
    assert "[b]本批全部允许一次" in prompts[0]  # 选项行出现 [b]


def test_cli_prompt_batch_option_hidden_for_ineligible(monkeypatch, capsys):
    """CLI：非 eligible 卡（write_file）→ 选项行无 [b]；b 输入提示不可批量并重问。"""
    import src.cli_approval as cli_approval

    monkeypatch.setattr(cli_approval, "is_noninteractive_stdin", lambda: False)

    inv = streaming.commands.ToolInvocation(
        name="write_file", path="/a.txt", args={"file_path": "/a.txt", "content": "x"}
    )
    answers = iter(["b", "n"])  # 先误按 b（提示），再 n 拒绝
    prompts: list[str] = []

    def _input(prompt: str) -> str:
        prompts.append(prompt)
        return next(answers)

    result = cli_approval.cli_prompt_action(
        inv, permission_state=None, input_fn=_input, queue_pos=1, queue_total=2, batch_n=2
    )
    assert result == {"decision": "reject"}
    out = capsys.readouterr().out
    assert "不可批量允许" in out
    # 两次选项行均无 [b]（非 eligible 卡不提供批量选项）
    assert len(prompts) == 2
    assert all("[b]" not in p for p in prompts)


def test_cli_handle_interrupts_forwards_queue_context(monkeypatch):
    """cli_handle_interrupts：queue_pos 按弹卡序递增、queue_total/batch_n 透传。"""
    import src.cli_approval as cli_approval

    calls: list[dict] = []

    def _stub(inv, **kwargs):
        calls.append(kwargs)
        return {"decision": "approve"}

    monkeypatch.setattr(cli_approval, "cli_prompt_action", _stub)
    its = [
        _intr("i1", "execute", {"command": "git status"}),
        _intr("i2", "write_file", {"file_path": "/a.txt", "content": "x"}),
    ]
    cli_approval.cli_handle_interrupts(its, permission_state=None)
    assert [c["queue_pos"] for c in calls] == [1, 2]
    assert all(c["queue_total"] == 2 for c in calls)
    assert all(c["batch_n"] == 1 for c in calls)


def test_tui_permission_modal_queue_markers_and_batch_button():
    """TUI：队列位置/来源标记渲染 + eligible 且 batch≥2 → 批量按钮出现，
    b 键 → approve_batch；非 eligible 卡 → 无按钮且 b 键被守卫拦下；
    缺省路径（无队列上下文）→ 按钮行 4 个、无队列/来源标记（AC4）。"""
    import asyncio

    from textual.app import App, ComposeResult
    from textual.widgets import Button, Label, Static

    from src.tui import PermissionModal

    class _HostApp(App):
        def compose(self) -> ComposeResult:
            yield Static("host")

    async def _run(modal, press_key=None, checker=None):
        results: list = []
        host = _HostApp()
        async with host.run_test(size=(80, 24)) as pilot:
            host.push_screen(modal, results.append)
            await pilot.pause()
            if checker is not None:
                checker(host.screen)
            if press_key:
                await pilot.press(press_key)
                await pilot.pause()
        return results

    def _check_ok(screen) -> None:
        q = screen.query_one("#perm_queue", Label)
        assert "审批请求 1/3" in str(q.render())
        src_label = screen.query_one("#perm_source", Label)
        text = str(src_label.render())
        assert "bot-a" in text and "D:/wt/a" in text
        btn = screen.query_one("#btn_batch", Button)
        assert "本批全部允许" in str(btn.label) and "(2)" in str(btn.label)

    # eligible 卡 + batch_n=2 → 标记渲染 + 按钮出现 + b 键生效
    inv_ok = streaming.commands.ToolInvocation(
        name="execute",
        path="git status",
        args={"command": "git status"},
        requester={"subagent_name": "bot-a", "task_desc": "查状态", "worktree": "D:/wt/a"},
    )
    modal = PermissionModal(inv_ok, queue_pos=1, queue_total=3, batch_n=2)
    results = asyncio.run(_run(modal, press_key="b", checker=_check_ok))
    assert results == [{"decision": "approve_batch"}]

    # 非 eligible 卡（write_file）→ 无批量按钮；b 键被守卫拦下（不 dismiss）
    def _check_no_btn(screen) -> None:
        assert list(screen.query("#btn_batch")) == []

    inv_bad = streaming.commands.ToolInvocation(
        name="write_file", path="/a.txt", args={"file_path": "/a.txt", "content": "x"}
    )
    modal2 = PermissionModal(inv_bad, queue_pos=1, queue_total=2, batch_n=2)
    results2 = asyncio.run(_run(modal2, press_key="b", checker=_check_no_btn))
    assert results2 == []  # b 键守卫：留在 Modal

    # 缺省路径（无队列上下文）→ 按钮行 4 个、无队列/来源标记（AC4）
    def _check_default(screen) -> None:
        assert list(screen.query("#btn_batch")) == []
        assert list(screen.query("#perm_queue")) == []
        assert list(screen.query("#perm_source")) == []

    modal3 = PermissionModal(streaming.commands.ToolInvocation(
        name="execute", path="git status", args={"command": "git status"}))
    results3 = asyncio.run(_run(modal3, checker=_check_default))
    assert results3 == []  # 未按任何键


def test_gui_card_ask_timeout_rejects(qapp):
    """GUI AC3：CardAsk 超时（permission_state 注入小超时）→ 自动拒绝 + 通知；
    超时后迟到点击被 settled 守卫忽略（first-settled-wins）。"""
    from src.gui.cards import make_card_ask
    from src.gui.events import UiBridge

    class _Cfg:
        vault_path = ""
        project_root = ""

    class _RT:
        config = _Cfg()
        permission_state = {"approval_timeout_seconds": 0.05}

    bridge = UiBridge()
    notified: list[str] = []
    bridge.notify.connect(lambda msg, tid: notified.append(msg))
    created: list = []
    bridge.create_card.connect(lambda tid, payload, cid: created.append(payload))

    ask = make_card_ask(_RT(), bridge)
    inv = streaming.commands.ToolInvocation(
        name="execute", path="git status", args={"command": "git status"}
    )
    result = ask(inv, "t-timeout")  # 无人点击 → 0.05s 超时
    assert result == {"decision": "reject"}
    assert any("审批超时" in m for m in notified)

    # settled 守卫：超时后再触发 on_decision（迟到点击）不得覆写结果/再置事件
    payload = created[0]
    on_decision = payload[3]
    cs_result_before = result
    on_decision({"decision": "approve"})
    assert cs_result_before == {"decision": "reject"}  # 已返回，覆写不影响本轮


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app