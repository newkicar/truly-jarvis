"""#359: 嵌套 AGENTS.md 指令按需注入单测。

覆盖验收标准：
① read_file a/b/c.py（a/AGENTS.md + a/b/AGENTS.md）→ 两条指令外→内注入带来源标记；
   重读同目录不重复注入；
② 已注入指令文件会话中被修改 → 下次注入 diff 摘要（增删行+路径），不全文重发；
③ instructions.nested=false → 不挂中间件（行为与现状一致），根 AGENTS.md 启动注入不变；
④ 网关形状：注入 + SystemHead 合并后 wire 恰好一个 System 在 0 位（端到端 create_agent）；
⑤ 线程隔离 / 重启 history-marker 防重注 / 失败工具不触发 / grep 目录锚 / pending 上限。

纪律：禁用 tmp_path / tempfile.mkdtemp（宿主中毒史）；os.makedirs 自建目录 +
teardown rmtree（test_issue181 同款）；假模型脚本化不触网。
"""
import asyncio
import os
import shutil
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain.agents import create_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from pydantic import Field

from src.config import load_config
from src.middleware_stack import build_middleware_stack
from src.nested_instructions import (
    MAX_PENDING,
    NESTED_KEY,
    NestedInstructionsMiddleware,
    diff_summary,
    discover_chain,
    resolve_target,
)
from src.system_head import SystemHeadMiddleware
from tests.conftest import make_fake_config
from tests.test_agent import ToolCapableFake

_SEQ = 0


def _base() -> str:
    """自建临时目录（非 pytest tmp_path）；调用方负责 teardown rmtree。"""
    global _SEQ
    _SEQ += 1
    name = f"jarvis_nested_{os.getpid()}_{int(time.time() * 1000)}_{_SEQ}"
    base = os.path.join(tempfile.gettempdir(), name)
    os.makedirs(base, exist_ok=True)
    for sub in ("jh", "vault", "memory"):
        os.makedirs(os.path.join(base, sub), exist_ok=True)
    return base


@pytest.fixture
def proj():
    """(base_path, cfg)：带 a/AGENTS.md + a/b/AGENTS.md + a/b/c.py 的假项目。"""
    base = _base()
    _write(Path(base) / "a" / "AGENTS.md", "outer instruction A\nkeep line 1\nkeep line 2")
    _write(Path(base) / "a" / "b" / "AGENTS.md", "inner instruction B\nkeep deep 1\nkeep deep 2")
    _write(Path(base) / "a" / "b" / "c.py", "print('hi')\n")
    cfg = make_fake_config(Path(base))
    yield base, cfg
    shutil.rmtree(base, ignore_errors=True)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _append(path: Path, text: str) -> None:
    path.write_text(path.read_text(encoding="utf-8") + text, encoding="utf-8")


def _fake_request(name: str, args: dict):
    return SimpleNamespace(tool_call={"name": name, "id": "call_1", "args": args})


def _ok_result() -> ToolMessage:
    return ToolMessage(content="file content", name="read_file", tool_call_id="call_1")


def _err_result() -> ToolMessage:
    return ToolMessage(content="Error: not found", name="read_file", tool_call_id="call_1", status="error")


def _mw(cfg, state: dict) -> NestedInstructionsMiddleware:
    return NestedInstructionsMiddleware(cfg, state)


def _read_call(base: str):
    return _fake_request("read_file", {"file_path": str(Path(base) / "a" / "b" / "c.py")})


# ---------------------------------------------------------------------------
# 纯函数：resolve_target / discover_chain / diff_summary
# ---------------------------------------------------------------------------


def test_resolve_target_virtual_prefix_and_relative(proj):
    base, cfg = proj
    root = Path(base)
    pmap = {"/workspace/": root}
    hit = resolve_target("read_file", {"file_path": "/workspace/a/b/c.py"}, root, pmap)
    assert hit == (root / "a" / "b" / "c.py").resolve()
    rel = resolve_target("read_file", {"file_path": "a/b/c.py"}, root, pmap)
    assert rel == (root / "a" / "b" / "c.py").resolve()


def test_resolve_target_outside_root_returns_none(proj):
    base, cfg = proj
    root = Path(base)
    pmap = {"/workspace/": root}
    outside = str(Path(base).parent / "elsewhere.py")
    assert resolve_target("read_file", {"file_path": outside}, root, pmap) is None
    assert resolve_target("read_file", {"file_path": ""}, root, pmap) is None
    # grep 缺 path 参数（backend cwd 缺省）= 无锚不注入
    assert resolve_target("grep", {"pattern": "x"}, root, pmap) is None


def test_resolve_target_grep_uses_path_arg(proj):
    base, _ = proj
    root = Path(base)
    pmap = {"/workspace/": root}
    hit = resolve_target("grep", {"pattern": "x", "path": "/workspace/a/b"}, root, pmap)
    assert hit == (root / "a" / "b").resolve()
    assert resolve_target("execute", {"command": "ls"}, root, pmap) is None


def test_discover_chain_outer_to_inner_and_root_excluded(proj):
    base, cfg = proj
    root = Path(base)
    _write(root / "AGENTS.md", "root instruction must not be injected")
    chain = discover_chain(root / "a" / "b", root)
    assert [f.name for f, _ in chain] == ["AGENTS.md", "AGENTS.md"]
    texts = [t for _, t in chain]
    assert texts[0].startswith("outer instruction A")  # 外→内：a/ 先于 a/b/
    assert texts[1].startswith("inner instruction B")
    assert not any("root instruction" in t for t in texts)
    # start 为文件 → 从父目录起走
    chain2 = discover_chain(root / "a" / "b" / "c.py", root)
    assert len(chain2) == 2


def test_discover_chain_legacy_jarvis_fallback(proj):
    base, cfg = proj
    root = Path(base)
    legacy_dir = root / "legacy"
    _write(legacy_dir / "JARVIS.md", "legacy instructions")
    chain = discover_chain(legacy_dir, root)
    assert len(chain) == 1
    assert chain[0][0].name == "JARVIS.md"
    assert "legacy instructions" in chain[0][1]
    # 项目根级 JARVIS.md 同样被排除（启动 load_project_instructions 已注入）
    _write(root / "JARVIS.md", "root legacy")
    assert discover_chain(root / "a", root) == [(Path(base) / "a" / "AGENTS.md", "outer instruction A\nkeep line 1\nkeep line 2")]


def test_discover_chain_outside_root_empty(proj):
    base, _ = proj
    assert discover_chain(Path(base).parent, Path(base)) == []


def test_diff_summary_added_removed_and_empty():
    d = diff_summary("line1\nline2\nline3", "line1\nline2 changed\nline3\nadded")
    assert "-line2" in d and "+line2 changed" in d and "+added" in d
    assert diff_summary("same", "same") == ""


# ---------------------------------------------------------------------------
# AC①：链注入 + 去重
# ---------------------------------------------------------------------------


def test_ac1_chain_injected_outer_to_inner_with_markers(proj):
    base, cfg = proj
    state = {"thread_id": "t1"}
    mw = _mw(cfg, state)
    result = mw.wrap_tool_call(_read_call(base), lambda r: _ok_result())
    assert isinstance(result, ToolMessage)  # 工具结果原样透传
    pending = state[NESTED_KEY]["t1"]["pending"]
    assert pending == [str((Path(base) / "a" / "b").resolve())]
    msgs = mw.before_model({"messages": [HumanMessage("go")]}, None)
    assert msgs is not None and len(msgs["messages"]) == 2
    first, second = msgs["messages"]
    assert isinstance(first, SystemMessage) and isinstance(second, SystemMessage)
    assert "[指令: a/AGENTS.md]" in first.content and "outer instruction A" in first.content
    assert "[指令: a/b/AGENTS.md]" in second.content and "inner instruction B" in second.content
    # 外→内序：a/ 在 a/b/ 之前
    assert first.content.index("outer") < second.content.index("inner")


def test_ac1_re_read_same_dir_no_duplicate(proj):
    base, cfg = proj
    state = {"thread_id": "t1"}
    mw = _mw(cfg, state)
    mw.wrap_tool_call(_read_call(base), lambda r: _ok_result())
    assert mw.before_model({"messages": []}, None) is not None
    # 重读同目录文件 + 同目录另一文件 → 台账去重，零注入
    mw.wrap_tool_call(_read_call(base), lambda r: _ok_result())
    mw.wrap_tool_call(_read_call(base), lambda r: _ok_result())
    assert mw.before_model({"messages": []}, None) is None
    # 同目录不同文件（同 start_dir）也不重复
    mw.wrap_tool_call(
        _fake_request("read_file", {"file_path": str(Path(base) / "a" / "b" / "other.py")}),
        lambda r: _ok_result(),
    )
    assert mw.before_model({"messages": []}, None) is None


def test_before_model_no_pending_returns_none(proj):
    base, cfg = proj
    mw = _mw(cfg, {"thread_id": "t1"})
    assert mw.before_model({"messages": [HumanMessage("x")]}, None) is None


def test_no_thread_context_failsafe_no_injection(proj):
    base, cfg = proj
    state: dict = {}  # 无 thread_id、无 ContextVar → _tid "" → 不记录不注入
    mw = _mw(cfg, state)
    mw.wrap_tool_call(_read_call(base), lambda r: _ok_result())
    assert NESTED_KEY not in state
    assert mw.before_model({"messages": []}, None) is None


# ---------------------------------------------------------------------------
# AC②：变更检测 → diff 摘要
# ---------------------------------------------------------------------------


def test_ac2_modified_file_yields_diff_not_full_text(proj):
    base, cfg = proj
    root = Path(base)
    state = {"thread_id": "t1"}
    mw = _mw(cfg, state)
    mw.wrap_tool_call(_read_call(base), lambda r: _ok_result())
    first = mw.before_model({"messages": []}, None)
    assert first is not None  # 首次全文注入（a/ + a/b/）
    # 会话中修改 a/b/AGENTS.md：删一行、加一行
    inner = root / "a" / "b" / "AGENTS.md"
    inner.write_text(
        inner.read_text(encoding="utf-8").replace("keep deep 1", "deep 1 rewritten")
        + "\nbrave new line",
        encoding="utf-8",
    )
    mw.wrap_tool_call(_read_call(base), lambda r: _ok_result())
    second = mw.before_model({"messages": []}, None)
    assert second is not None and len(second["messages"]) == 1  # 只 diff 变更文件
    msg = second["messages"][0]
    assert isinstance(msg, SystemMessage)
    assert "[指令变更: a/b/AGENTS.md]" in msg.content
    assert "-keep deep 1" in msg.content and "+deep 1 rewritten" in msg.content
    assert "+brave new line" in msg.content
    # 绝不全文重发：未变内容不出现在 diff 消息里
    assert "inner instruction B" not in msg.content
    assert "keep deep 2" not in msg.content
    # 未变更的 a/AGENTS.md 不再注入
    # 再次 flush（无新变更）→ None（台账已更新）
    mw.wrap_tool_call(_read_call(base), lambda r: _ok_result())
    assert mw.before_model({"messages": []}, None) is None


def test_ac2_whitespace_only_change_silent_ledger_update(proj):
    base, cfg = proj
    root = Path(base)
    state = {"thread_id": "t1"}
    mw = _mw(cfg, state)
    mw.wrap_tool_call(_read_call(base), lambda r: _ok_result())
    mw.before_model({"messages": []}, None)
    # 仅尾部空白变化 → strip 后内容相同 → 无实质增删 → 静默更新台账不注入
    inner = root / "a" / "b" / "AGENTS.md"
    _append(inner, "\n\n")
    mw.wrap_tool_call(_read_call(base), lambda r: _ok_result())
    assert mw.before_model({"messages": []}, None) is None


# ---------------------------------------------------------------------------
# 触发面边界：失败工具 / 非观察工具 / 虚拟前缀 / grep 锚 / pending 上限
# ---------------------------------------------------------------------------


def test_error_result_not_observed(proj):
    base, cfg = proj
    state = {"thread_id": "t1"}
    mw = _mw(cfg, state)
    mw.wrap_tool_call(_read_call(base), lambda r: _err_result())
    assert NESTED_KEY not in state
    assert mw.before_model({"messages": []}, None) is None


def test_unwatched_tools_not_observed(proj):
    base, cfg = proj
    state = {"thread_id": "t1"}
    mw = _mw(cfg, state)
    mw.wrap_tool_call(_fake_request("execute", {"command": "dir"}), lambda r: _ok_result())
    mw.wrap_tool_call(
        _fake_request("glob", {"pattern": "**/*.py", "path": str(Path(base) / "a")}),
        lambda r: _ok_result(),
    )
    mw.wrap_tool_call(_fake_request("delete", {"file_path": str(Path(base) / "a" / "b" / "c.py")}), lambda r: _ok_result())
    assert NESTED_KEY not in state


def test_virtual_prefix_workspace_observed(proj):
    base, cfg = proj
    state = {"thread_id": "t1"}
    mw = _mw(cfg, state)
    mw.wrap_tool_call(
        _fake_request("read_file", {"file_path": "/workspace/a/b/c.py"}), lambda r: _ok_result()
    )
    assert state[NESTED_KEY]["t1"]["pending"] == [str((Path(base) / "a" / "b").resolve())]


def test_grep_anchors_on_search_dir(proj):
    base, cfg = proj
    state = {"thread_id": "t1"}
    mw = _mw(cfg, state)
    mw.wrap_tool_call(
        _fake_request("grep", {"pattern": "print", "path": str(Path(base) / "a" / "b")}),
        lambda r: _ok_result(),
    )
    assert state[NESTED_KEY]["t1"]["pending"] == [str((Path(base) / "a" / "b").resolve())]
    msgs = mw.before_model({"messages": []}, None)
    assert msgs is not None and len(msgs["messages"]) == 2  # 目录锚与文件锚同链


def test_write_file_triggers_discovery(proj):
    base, cfg = proj
    state = {"thread_id": "t1"}
    mw = _mw(cfg, state)
    new_file = Path(base) / "a" / "b" / "generated.py"
    mw.wrap_tool_call(
        _fake_request("write_file", {"file_path": str(new_file), "content": "x = 1"}),
        lambda r: _ok_result(),
    )
    msgs = mw.before_model({"messages": []}, None)
    assert msgs is not None and len(msgs["messages"]) == 2


def test_pending_dedup_and_cap(proj):
    base, cfg = proj
    state = {"thread_id": "t1"}
    mw = _mw(cfg, state)
    bucket = mw._bucket("t1")
    bucket["pending"] = [f"stale-{i}" for i in range(MAX_PENDING)]
    mw.wrap_tool_call(_read_call(base), lambda r: _ok_result())
    pending = state[NESTED_KEY]["t1"]["pending"]
    assert len(pending) == MAX_PENDING  # 上限钳制：丢最旧
    assert pending[0] == "stale-1"
    assert pending[-1] == str((Path(base) / "a" / "b").resolve())


def test_discovery_failure_never_breaks_tool_call(proj, monkeypatch):
    base, cfg = proj
    state = {"thread_id": "t1"}
    mw = _mw(cfg, state)

    def boom(*a, **k):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr("src.nested_instructions.resolve_target", boom)
    result = mw.wrap_tool_call(_read_call(base), lambda r: _ok_result())
    assert isinstance(result, ToolMessage)  # 工具结果照常返回


# ---------------------------------------------------------------------------
# 线程隔离 / 重启防重注
# ---------------------------------------------------------------------------


def test_thread_isolation_separate_ledgers(proj):
    base, cfg = proj
    state = {"thread_id": "t1"}
    mw = _mw(cfg, state)
    mw.wrap_tool_call(_read_call(base), lambda r: _ok_result())
    assert mw.before_model({"messages": []}, None) is not None
    # 切到 t2（同实例）：独立台账 → 同样注入（不串会话）
    state["thread_id"] = "t2"
    mw.wrap_tool_call(_read_call(base), lambda r: _ok_result())
    msgs = mw.before_model({"messages": []}, None)
    assert msgs is not None and len(msgs["messages"]) == 2
    table = state[NESTED_KEY]
    assert set(table) == {"t1", "t2"}
    assert table["t1"]["files"] and table["t2"]["files"]


def test_restart_history_marker_prevents_reinjection(proj):
    base, cfg = proj
    state: dict = {"thread_id": "t1"}  # 台账空（模拟重启）
    mw = _mw(cfg, state)
    history = [
        HumanMessage("go"),
        SystemMessage(content="[指令: a/AGENTS.md] 以下是该目录的项目指令…\nouter instruction A"),
        SystemMessage(content="[指令: a/b/AGENTS.md] 以下是该目录的项目指令…\ninner instruction B"),
    ]
    mw.wrap_tool_call(_read_call(base), lambda r: _ok_result())
    assert mw.before_model({"messages": history}, None) is None  # 历史已含标记 → 不重注
    # 台账已补（后续变更检测仍工作）
    files = state[NESTED_KEY]["t1"]["files"]
    assert len(files) == 2


# ---------------------------------------------------------------------------
# 异步钩子
# ---------------------------------------------------------------------------


def test_async_hooks_mirror_sync(proj):
    base, cfg = proj
    state = {"thread_id": "t1"}
    mw = _mw(cfg, state)

    async def handler(request):
        return _ok_result()

    async def run():
        result = await mw.awrap_tool_call(_read_call(base), handler)
        assert isinstance(result, ToolMessage)
        return await mw.abefore_model({"messages": []}, None)

    msgs = asyncio.run(run())
    assert msgs is not None and len(msgs["messages"]) == 2


# ---------------------------------------------------------------------------
# AC④：网关形状端到端（注入 + SystemHead 合并 → wire 恰好一个 System 在 0 位）
# ---------------------------------------------------------------------------


class CapturingModel(BaseChatModel):
    """脚本化模型：记录每次 _generate 收到的完整消息列表（= wire 形状）。"""

    responses: list = Field(default_factory=list)
    captured: list = Field(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        self.captured.append(list(messages))
        i = len(self.captured) - 1
        msg = self.responses[min(i, len(self.responses) - 1)]
        return ChatResult(generations=[ChatGeneration(message=msg)])

    @property
    def _llm_type(self) -> str:
        return "capturing-fake"


@tool
def read_file(file_path: str) -> str:
    """Read a file from disk.

    Args:
        file_path: Absolute path to the file to read.
    """
    return Path(file_path).read_text(encoding="utf-8")


def test_ac4_gateway_shape_single_system_at_index0(proj):
    base, cfg = proj
    state = {"thread_id": "e2e"}
    mw = _mw(cfg, state)
    target = str(Path(base) / "a" / "b" / "c.py")
    model = CapturingModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "read_file", "args": {"file_path": target}, "id": "c1"}],
            ),
            AIMessage(content="done"),
        ]
    )
    agent = create_agent(
        model,
        tools=[read_file],
        middleware=[mw, SystemHeadMiddleware()],
        system_prompt="基础系统提示词",
    )
    out = agent.invoke(
        {"messages": [HumanMessage("read it")]},
        config={"configurable": {"thread_id": "e2e"}},
    )
    # 第二次模型调用（工具结果回填 + 指令注入后）的 wire 形状
    assert len(model.captured) == 2
    wire = model.captured[1]
    systems = [m for m in wire if isinstance(m, SystemMessage)]
    assert len(systems) == 1, f"wire 必须恰好一个 System，实际 {len(systems)}"
    assert wire[0] is systems[0]  # 且位于 index 0
    text = str(systems[0].content)
    assert "基础系统提示词" in text  # 原 system 头保留
    assert "[指令: a/AGENTS.md]" in text and "outer instruction A" in text
    assert "[指令: a/b/AGENTS.md]" in text and "inner instruction B" in text
    # 注入随历史持久（checkpoint 语义）：每文件一条注入 SystemMessage 留在历史
    hist_systems = [m for m in out["messages"] if isinstance(m, SystemMessage)]
    assert len(hist_systems) == 2
    assert "[指令: a/AGENTS.md]" in str(hist_systems[0].content)
    assert "[指令: a/b/AGENTS.md]" in str(hist_systems[1].content)
    assert out["messages"][-1].content == "done"


# ---------------------------------------------------------------------------
# AC③：配置开关 + 注册表接线
# ---------------------------------------------------------------------------


def test_config_nested_default_true_and_parsing(proj, monkeypatch):
    import src.project_paths as pp

    base, _ = proj
    monkeypatch.setenv("JARVIS_HOME", str(Path(base) / "jh"))
    monkeypatch.setattr(pp, "_runtime_project_root", None)
    env_overrides = {
        "BASE_URL": "https://fake/v1",
        "API_KEY": "sk",
        "MODEL_ID": "m",
        "TAVILY_KEY": "tvly",
    }
    # 缺省（无 instructions 段）→ True
    json_default = Path(base) / "jarvis_default.json"
    json_default.write_text("{}", encoding="utf-8")
    cfg_default = load_config(
        env_file=Path(base) / "nonexistent.env",
        json_file=json_default,
        project_root=Path(base),
        env_overrides=env_overrides,
    )
    assert cfg_default.instructions_nested is True
    # nested: false → False
    json_off = Path(base) / "jarvis_off.json"
    json_off.write_text('{"instructions": {"nested": false}}', encoding="utf-8")
    cfg_off = load_config(
        env_file=Path(base) / "nonexistent.env",
        json_file=json_off,
        project_root=Path(base),
        env_overrides=env_overrides,
    )
    assert cfg_off.instructions_nested is False
    # 非布尔 → 回落 True（share_agent_skills 同款容错）
    json_bad = Path(base) / "jarvis_bad.json"
    json_bad.write_text('{"instructions": {"nested": "yes-please"}}', encoding="utf-8")
    cfg_bad = load_config(
        env_file=Path(base) / "nonexistent.env",
        json_file=json_bad,
        project_root=Path(base),
        env_overrides=env_overrides,
    )
    assert cfg_bad.instructions_nested is True


def test_registry_slot_position_and_skip():
    """槽位：nested_instructions 在 message_queue_jump_in 之后、system_head 之前。"""
    nested_sentinel = object()
    jump_sentinel = object()
    prepared = {"message_queue_jump_in": jump_sentinel, "nested_instructions": nested_sentinel}
    stack = build_middleware_stack("main", prepared)
    # prepared 哨兵按 identity 定位
    idx_nested = stack.index(nested_sentinel)
    idx_head = stack.index(next(m for m in stack if type(m).__name__ == "SystemHeadMiddleware"))
    assert idx_nested < idx_head
    assert stack.index(jump_sentinel) < idx_nested
    # 缺键 = 跳过（off 语义）
    stack_off = build_middleware_stack("main", {})
    assert nested_sentinel not in stack_off and jump_sentinel not in stack_off
    # 子代理角色不含该槽（成员冻结：仅主代理——哨兵不进子代理栈）
    for role in ("researcher", "knowledge_keeper", "config_agent"):
        sub = build_middleware_stack(role, prepared)
        assert nested_sentinel not in sub, role


def test_build_agent_wires_slot_by_config(proj, monkeypatch):
    """build_agent：nested 开 → 栈含 NestedInstructionsMiddleware；关 → 不含。"""
    from src.agent import build_agent
    from src.permissions import build_permission_interrupts

    base, cfg = proj
    monkeypatch.setenv("JARVIS_HOME", str(Path(base) / "jh"))
    _, permission_state = build_permission_interrupts({})  # 正规初始化的共享状态
    agent_on = build_agent(cfg, model=ToolCapableFake(reply="ok"), permission_state=permission_state)
    names_on = [type(m).__name__ for m in agent_on._jarvis_middlewares]
    assert "NestedInstructionsMiddleware" in names_on
    assert names_on[-1] == "SystemHeadMiddleware"  # 殿后不变
    agent_off = build_agent(
        replace(cfg, instructions_nested=False),
        model=ToolCapableFake(reply="ok"),
        permission_state=permission_state,
    )
    names_off = [type(m).__name__ for m in agent_off._jarvis_middlewares]
    assert "NestedInstructionsMiddleware" not in names_off
    assert names_off == [n for n in names_on if n != "NestedInstructionsMiddleware"]
