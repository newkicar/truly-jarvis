"""#98 子代理 HITL 三件套（②）——wrap_subagents_with_hitl 包装场景 + ①b 双账本 + ①c 放弃归一化 + ③ requester 再水合。

纪律：tests/.tmp_subagent_hitl/<uuid8> 自建目录（os.makedirs，禁用 tmp_path/mkdtemp），
每个图用例 teardown rmtree。
"""
from __future__ import annotations

import inspect
import os
import shutil
import uuid
from typing import Annotated, TypedDict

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
from pydantic import Field
from PySide6.QtWidgets import QLabel

from src.checkpoint_router import RoutingCheckpointer
from src.permissions import subagent_pending_active, subagent_pending_entry
from src.subagent_hitl import wrap_subagents_with_hitl

C = {"work": 0}
STATE: dict = {}


@tool
def work(n: int) -> str:
    """测试工作工具：模块级计数（断言恰好执行一次）。"""
    C["work"] += 1
    return f"work:{n}"


def make_model() -> BaseChatModel:
    """全新 Fake：call#1 → work(n=3) 工具调用；其后 → '<name> final'。"""

    class _Fake(BaseChatModel):
        name: str = "f"
        calls: int = 0

        def _generate(self, messages, stop=None, run_manager=None, **kw):
            self.calls += 1
            if self.calls == 1:
                m = AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "work", "args": {"n": 3}, "id": f"c-{self.name}", "type": "tool_call"}
                    ],
                )
            else:
                m = AIMessage(content=f"{self.name} final")
            return ChatResult(generations=[ChatGeneration(message=m)])

        def bind_tools(self, tools, **kw):
            return self

        @property
        def _llm_type(self):
            return "fake"

    return _Fake()


def _bot_spec() -> dict:
    return {"name": "bot", "description": "test bot", "system_prompt": "you are bot"}


class _Case:
    """每用例自建目录（本机 pytest 基 temp 目录中毒 → 禁用 tmp_path/mkdtemp）。"""

    def __init__(self) -> None:
        self.dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            ".tmp_subagent_hitl",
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


def _build(tid: str, *, specs=None, interrupt_on="UNSET", state=None):
    """组装共享 checkpointer 外层图：START→task(子代理包装)→END。"""
    c = _Case()
    if interrupt_on == "UNSET":
        interrupt_on = {"work": {"allowed_decisions": ["approve", "reject", "edit"]}}
    st = STATE if state is None else state
    out = wrap_subagents_with_hitl(
        model=make_model(),
        specs=specs if specs is not None else [_bot_spec()],
        interrupt_on=interrupt_on,
        checkpointer=c.r,
        permission_state=st,
        default_tools=[work],
        backend=None,
    )
    C["work"] = 0
    bot = next(s["runnable"] for s in out if s["name"] == "bot")

    class _W:
        def __call__(self, s_state, config):
            return bot.invoke(s_state, config)

    class _S(TypedDict):
        messages: Annotated[list, add_messages]

    g = StateGraph(_S)
    g.add_node("task", _W())
    g.add_edge(START, "task")
    g.add_edge("task", END)
    outer = g.compile(checkpointer=c.r)
    return c, outer, {"configurable": {"thread_id": tid}}


# ---- 纯逻辑（不 invoke 图） ----

def test_checkpointer_none_passthrough_identity():
    specs = [_bot_spec()]
    out = wrap_subagents_with_hitl(model=object(), specs=specs, checkpointer=None)
    assert len(out) == 1
    assert out[0] is specs[0]  # 引用透传：不编译、不补 GP


def test_all_runnable_no_duplicate_gp():
    """全部 spec 已编译（含编译版 general-purpose）→ 不得再补 GP 条目（#98 GP 抑制修复）。"""
    specs = [
        {"name": "general-purpose", "runnable": "R0"},
        {"name": "bot", "runnable": "R1"},
    ]
    out = wrap_subagents_with_hitl(model=object(), specs=specs, checkpointer=object(), default_tools=[work])
    assert [s.get("name") for s in out] == ["general-purpose", "bot"]
    assert out[0] is specs[0] and out[1] is specs[1]


def test_gp_inserted_at_zero_for_raw_specs():
    specs = [_bot_spec()]
    out = wrap_subagents_with_hitl(model=make_model(), specs=specs, checkpointer=True, default_tools=[work])
    assert [s["name"] for s in out] == ["general-purpose", "bot"]
    assert "runnable" in out[0] and "runnable" in out[1]


def test_wrapped_entry_carries_middleware_metadata():
    """编译条目镜像 spec 自带 middleware 元数据（deepagents 忽略该键，供 agent 侧 spy 读）。"""
    from langchain.agents.middleware import TodoListMiddleware

    marker = TodoListMiddleware()
    specs = [dict(_bot_spec())]
    specs[0]["middleware"] = [marker]
    out = wrap_subagents_with_hitl(model=make_model(), specs=specs, checkpointer=True, default_tools=[work])
    bot = next(s for s in out if s["name"] == "bot")
    assert bot.get("middleware") == [marker]
    assert "runnable" in bot


def test_gp_entry_receives_extra_middleware():
    """自动补入 GP 条目：extra_middleware 进内部链（wrapper.spec 可见）+ 元数据。"""
    from langchain.agents.middleware import TodoListMiddleware

    marker = TodoListMiddleware()
    out = wrap_subagents_with_hitl(
        model=make_model(),
        specs=[_bot_spec()],
        checkpointer=True,
        default_tools=[work],
        extra_middleware=[marker],
    )
    gp = out[0]
    assert gp["name"] == "general-purpose"
    assert gp.get("middleware") == [marker]
    assert gp["runnable"].spec.get("middleware") == [marker]


def test_explicit_raw_gp_spec_keeps_its_own_middleware():
    """显式 raw GP spec（非自动补入）：自带 middleware 优先，extra_middleware 不覆盖。"""
    from langchain.agents.middleware import TodoListMiddleware

    m1, m2 = TodoListMiddleware(), TodoListMiddleware()
    specs = [dict(_bot_spec())]
    specs[0].update(name="general-purpose", middleware=[m1])
    out = wrap_subagents_with_hitl(
        model=make_model(),
        specs=specs,
        checkpointer=True,
        default_tools=[work],
        extra_middleware=[m2],
    )
    assert [s["name"] for s in out] == ["general-purpose"]
    assert out[0].get("middleware") == [m1]


# ---- 图场景（共享 checkpointer，fresh park / approve / reject / 放弃） ----

def test_fresh_park_then_approve_runs_tool_once():
    c, outer, cfg = _build("t-approve")
    try:
        r1 = outer.invoke({"messages": [HumanMessage("do work")]}, cfg)
        pend = r1.get("__interrupt__") or []
        assert len(pend) == 1
        payload = pend[0].value
        assert payload["requester"] == {"subagent_name": "bot", "task_desc": "do work"}
        assert subagent_pending_active(STATE, "t-approve") is True
        entry = subagent_pending_entry(STATE, "t-approve")
        assert entry is not None
        assert {"subagent_name", "task_desc", "payload", "ts"} <= set(entry)
        assert entry["payload"] == payload
        w0 = C["work"]
        r2 = outer.invoke(Command(resume={"decisions": [{"type": "approve"}]}), cfg)
        assert not (r2.get("__interrupt__") or [])
        assert not subagent_pending_active(STATE, "t-approve")
        assert subagent_pending_entry(STATE, "t-approve") is None
        assert C["work"] - w0 == 1
        assert r2["messages"][-1].content == "f final"
    finally:
        c.teardown()


def test_fresh_park_then_reject_marker_no_tool():
    c, outer, cfg = _build("t-reject")
    try:
        r1 = outer.invoke({"messages": [HumanMessage("do work")]}, cfg)
        assert len(r1.get("__interrupt__") or []) == 1
        w0 = C["work"]
        r2 = outer.invoke(Command(resume={"decisions": [{"type": "reject"}]}), cfg)
        assert not (r2.get("__interrupt__") or [])
        assert not subagent_pending_active(STATE, "t-reject")
        assert C["work"] - w0 == 0
        assert "拒绝" in r2["messages"][-1].content
    finally:
        c.teardown()


def test_fresh_park_then_abandon_marker_no_tool():
    c, outer, cfg = _build("t-abandon")
    try:
        r1 = outer.invoke({"messages": [HumanMessage("do work")]}, cfg)
        assert len(r1.get("__interrupt__") or []) == 1
        w0 = C["work"]
        r2 = outer.invoke(Command(resume={"decisions": []}), cfg)
        assert not (r2.get("__interrupt__") or [])
        assert not subagent_pending_active(STATE, "t-abandon")
        assert C["work"] - w0 == 0
        assert "放弃" in r2["messages"][-1].content
    finally:
        c.teardown()


def test_spec_interrupt_on_none_disables_hitl():
    specs = [{**_bot_spec(), "interrupt_on": None}]
    c, outer, cfg = _build("t-nohitl", specs=specs, interrupt_on=None)
    try:
        r1 = outer.invoke({"messages": [HumanMessage("do work")]}, cfg)
        assert not (r1.get("__interrupt__") or [])
        assert C["work"] == 1
        assert r1["messages"][-1].content == "f final"
        assert not subagent_pending_active(STATE, "t-nohitl")
    finally:
        c.teardown()


# ---- ①c 再水合：从挂账条目重建带请求方行的审批卡 ----

def test_rehydrate_parked_entry_builds_requester_card(qtbot):
    from src import commands

    c, outer, cfg = _build("t-rehyd")
    try:
        r1 = outer.invoke({"messages": [HumanMessage("do work")]}, cfg)
        assert len(r1.get("__interrupt__") or []) == 1
        entry = subagent_pending_entry(STATE, "t-rehyd")
        assert entry is not None
        actions = entry["payload"].get("action_requests") or [entry["payload"]]
        inv = commands.ToolInvocation.from_action(actions[0], requester=entry["payload"]["requester"])
        assert inv.requester is not None and inv.requester["subagent_name"] == "bot"
        from src.gui import cards

        card = cards.card_widget_from_payload(
            (inv, "work(3)", "cid", lambda _r: None, lambda: None, None, inv.requester)
        )
        qtbot.addWidget(card)
        labels = [lb.text() for lb in card.findChildren(QLabel)]
        assert any(lb.startswith("请求方: bot（子代理）") for lb in labels)
    finally:
        c.teardown()


def test_card_payload_tuple_compat_no_requester_label(qtbot):
    from src import commands
    from src.gui import cards

    inv = commands.ToolInvocation(name="execute", args={"command": "get-date"}, path="get-date")
    base = (inv, "get-date", "cid", lambda _r: None, lambda: None)
    for pl in (base, base + (None,), base + (None, None)):  # 5 / 6 / 7-tuple
        card = cards.card_widget_from_payload(pl)
        qtbot.addWidget(card)
        labels = [lb.text() for lb in card.findChildren(QLabel)]
        assert not any("请求方" in lb for lb in labels)


# ---- ③ proxy 裁决 prompt 请求方注入 ----

def test_proxy_review_prompt_injects_requester():
    from src.proxy_reviewer import _build_review_prompt

    cfg = {"reasoning_blind": True}
    req = {"subagent_name": "bot", "task_desc": "do work"}
    p = _build_review_prompt(cfg, "work", {"n": 3}, None, "user says", None, probed=False, requester=req)
    assert "### 请求方（调用来源）" in p
    assert "该调用由子代理 bot 发起（任务：do work）。" in p
    p_none = _build_review_prompt(cfg, "work", {"n": 3}, None, "user says", None, probed=False, requester=None)
    assert "请求方" not in p_none
    p_empty = _build_review_prompt(
        cfg, "work", {"n": 3}, None, "user says", None, probed=False,
        requester={"subagent_name": "bot", "task_desc": ""},
    )
    assert "该调用由子代理 bot 发起（任务：未提供）。" in p_empty


def test_fingerprint_has_no_requester_param():
    """缓存键稳定性不变式：requester 不进 _fingerprint。"""
    from src.proxy_reviewer import _fingerprint

    assert "requester" not in inspect.signature(_fingerprint).parameters


# ---- #287 运行时工具白名单：goal/MCP 工具不得泄漏进子代理 ----


@tool
def git_get_file(path: str) -> str:
    """MCP server 工具替身（main-only 注入位，#287）。"""
    return "mcp"


@tool
def quick_search(query: str) -> str:
    """quick_search 替身（_build_main_tools 注入位，#287）。"""
    return "qs"


class _RecordingModel(BaseChatModel):
    """#287: 记录每次 bind_tools 的工具清单（= 运行时模型实际可见工具面）。"""

    name: str = "rec287"
    recorded: list = Field(default_factory=list)

    def _generate(self, messages, stop=None, run_manager=None, **kw):
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="done"))])

    def bind_tools(self, tools, **kw):
        self.recorded.append([getattr(t, "name", str(t)) for t in tools])
        return self

    @property
    def _llm_type(self):
        return "rec287"


def test_runtime_tools_exclude_goal_and_mcp_tools():
    """#287: knowledge_keeper / config 自定义子代理经 wrap_subagents_with_hitl
    （生产路径，issue 复现同款）运行时绑定的工具只含后端默认文件工具，不含
    goal×4 / MCP / quick_search。

    复现（issue #287）：default_tools 注入主代理全量工具（_build_main_tools 产物
    形态）；修前 spec 缺 tools 键 → 全量继承（goal 工具可被子代理自主
    create/complete，MCP 突破 main-only 边界）；修后显式空白名单在装配层收口。
    """
    from langgraph.checkpoint.memory import InMemorySaver

    from src.config_agents import build_config_subagents
    from src.goal_tools import build_goal_tools
    from src.permissions import (
        build_permission_deny_middleware,
        build_permission_interrupts,
    )
    from src.subagents import build_knowledge_keeper

    _, state = build_permission_interrupts({})
    deny_mw = build_permission_deny_middleware(state)
    main_tools = [*build_goal_tools({}), git_get_file, quick_search]
    specs = [
        build_knowledge_keeper(),
        *build_config_subagents(
            {"my_agent": {"description": "d", "system_prompt": "p"}},
            default_deny_middleware=deny_mw,
        ),
    ]
    rec = _RecordingModel()
    out = wrap_subagents_with_hitl(
        model=rec,
        specs=specs,
        interrupt_on=None,
        checkpointer=InMemorySaver(),
        default_tools=main_tools,
        backend=None,
    )
    banned = {"create_goal", "complete_goal", "get_goal", "update_goal", "git_get_file", "quick_search"}
    seen: set[str] = set()
    for entry in out:
        if entry["name"] == "general-purpose":
            continue  # GP 按设计继承主工具（wrap_subagents_with_hitl docstring），非 #287 范围
        mark = len(rec.recorded)
        entry["runnable"].invoke(
            {"messages": [HumanMessage("go")]},
            {"configurable": {"thread_id": f"t287-{entry['name']}"}},
        )
        assert len(rec.recorded) > mark, f"{entry['name']} 未到达模型调用"
        bound: set[str] = set()
        for batch in rec.recorded[mark:]:
            bound.update(batch)
        seen.add(entry["name"])
        assert not (bound & banned), f"{entry['name']} 运行时工具泄漏（main-only）: {sorted(bound & banned)}"
        # 白名单语义 = 仅后端默认文件工具（非零工具）：write_file 仍须在场（kk 写 Inbox 依赖）
        assert "write_file" in bound, f"{entry['name']} 应保留后端默认文件工具"
    assert seen == {"knowledge_keeper", "my_agent"}
