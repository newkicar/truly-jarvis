"""knowledge_keeper vault 写入约束测试。"""
from src.vault_guard import VaultWriteGuardMiddleware

# 兼容旧测试 import
VaultInboxGuardMiddleware = VaultWriteGuardMiddleware


class _FakeRequest:
    def __init__(self, tool_call):
        self.tool_call = tool_call


def test_vault_inbox_guard_blocks_outside_inbox():
    mw = VaultInboxGuardMiddleware()
    req = _FakeRequest(
        {"name": "write_file", "args": {"file_path": "/vault/Notes/foo.md"}, "id": "1"}
    )
    result = mw.wrap_tool_call(req, lambda r: "ok")
    assert result.status == "error"
    assert "Inbox" in result.content


def test_vault_inbox_guard_allows_inbox():
    mw = VaultInboxGuardMiddleware()
    req = _FakeRequest(
        {"name": "write_file", "args": {"file_path": "/vault/Inbox/new-note.md"}, "id": "1"}
    )
    assert mw.wrap_tool_call(req, lambda r: "ok") == "ok"


def test_subagent_specs_carry_sanitize_middleware():
    """400 自愈覆盖到子代理：researcher / knowledge_keeper / 自定义子代理
    会话内多轮回传历史同样会撞网关脏数据（"Expected 'id' to be a string."
    同族），子图独立、主代理 sanitize 管不到 → 子代理 middleware 必须含
    SanitizeHistoryMiddleware。"""
    from src.config_agents import build_config_subagents
    from src.sanitize_history import SanitizeHistoryMiddleware
    from src.subagents import build_knowledge_keeper, build_researcher

    for spec in (
        build_researcher(),
        build_researcher(deny_middleware=object()),
        build_knowledge_keeper(),
        build_knowledge_keeper(project_root=".", vault_path="./vault"),
    ):
        assert any(isinstance(mw, SanitizeHistoryMiddleware) for mw in spec["middleware"]), spec["name"]

    customs = build_config_subagents(
        {"my_agent": {"description": "d", "system_prompt": "p"}},
        default_deny_middleware=object(),
    )
    assert any(isinstance(mw, SanitizeHistoryMiddleware) for mw in customs[0]["middleware"])

    perms_agent = build_config_subagents(
        {"my_agent": {"description": "d", "system_prompt": "p", "permissions": {"execute": "deny"}}},
        default_deny_middleware=object(),
    )
    assert any(isinstance(mw, SanitizeHistoryMiddleware) for mw in perms_agent[0]["middleware"])


# ---- #287 子代理显式工具白名单（收口 goal/MCP 工具继承泄漏） ----

GOAL_TOOL_NAMES = frozenset({"create_goal", "complete_goal", "get_goal", "update_goal", "report_progress"})
# main-only 工具代表名（agent.py _build_main_tools 注入位：quick_search + MCP + goal×5）
MAIN_ONLY_NAMES = GOAL_TOOL_NAMES | {"quick_search", "git_get_file"}


def _fake_tool(name: str):
    from types import SimpleNamespace

    return SimpleNamespace(name=name)


def _spec_tool_names(spec) -> set:
    return {getattr(t, "name", str(t)) for t in spec.get("tools", [])}


def test_knowledge_keeper_spec_declares_explicit_empty_tools():
    """#287: knowledge_keeper 必须显式声明 tools 键且白名单为空（文件工具由
    FilesystemMiddleware 后端默认供给）。deepagents/subagent_hitl 选择语义：
    缺 tools 键 = 继承主代理全量工具 → goal/MCP/quick_search 越权进子代理。"""
    from src.subagents import build_knowledge_keeper

    spec = build_knowledge_keeper()
    assert "tools" in spec, "缺 tools 键 = 继承主代理全量工具（#287 泄漏根因）"
    assert spec["tools"] == []
    assert not (_spec_tool_names(spec) & MAIN_ONLY_NAMES)


def test_researcher_spec_tools_are_explicit_whitelist():
    """#287 回归钉：researcher 的 tools 为显式列表（search+wiki+rag 形态），
    只含传入工具，不含 goal/MCP 工具。"""
    from src.subagents import build_researcher

    spec = build_researcher(
        search_tools=[_fake_tool("search_a")],
        wiki_tools=[_fake_tool("vault_links")],
    )
    assert _spec_tool_names(spec) == {"search_a", "vault_links"}
    assert not (_spec_tool_names(spec) & MAIN_ONLY_NAMES)


def test_subagent_tool_selection_excludes_main_only_tools():
    """#287 验收口径：按 deepagents 选择语义（有 tools 键 → 用 spec 的；否则继承
    主工具，graph.py:728 同款），researcher / knowledge_keeper / config 自定义
    三类子代理选出的工具集均不含 goal/MCP 工具。"""
    from src.config_agents import build_config_subagents
    from src.subagents import build_knowledge_keeper, build_researcher

    main_tools = [_fake_tool(n) for n in sorted(MAIN_ONLY_NAMES)]
    specs = [
        build_researcher(search_tools=[_fake_tool("search_a")]),
        build_knowledge_keeper(),
        *build_config_subagents(
            {"my_agent": {"description": "d", "system_prompt": "p"}},
            default_deny_middleware=object(),
        ),
    ]
    for spec in specs:
        tools = spec["tools"] if "tools" in spec else main_tools
        names = {getattr(t, "name", str(t)) for t in tools}
        assert not (names & MAIN_ONLY_NAMES), (
            f"{spec['name']} 选出 main-only 工具: {sorted(names & MAIN_ONLY_NAMES)}"
        )
