"""javis.json agents 段 → 可追加子代理。"""
from dataclasses import replace

import pytest

from src.config_agents import build_config_subagents
from src.execute_workdir import ExecuteWorkdirMiddleware
from src.permissions import (
    PermissionDenyMiddleware,
    build_permission_deny_middleware,
    build_permission_interrupts,
)
from src.resilience import ToolErrorBoundaryMiddleware
from src.sanitize_history import SanitizeHistoryMiddleware
from src.truncation_guard import TruncationGuardMiddleware
from src.worktrees import WorktreeIsolationMiddleware
from tests.conftest import make_fake_config
from tests.test_agent import ToolCapableFake


@pytest.fixture
def deny_mw():
    _, state = build_permission_interrupts({})
    return build_permission_deny_middleware(state)


def test_build_config_subagents_appends_valid_agent(deny_mw):
    specs = build_config_subagents(
        {
            "reviewer": {
                "description": "只读代码审查",
                "system_prompt": "你是审查员，只读不写。",
            }
        },
        default_deny_middleware=deny_mw,
    )
    assert len(specs) == 1
    assert specs[0]["name"] == "reviewer"
    assert specs[0]["description"] == "只读代码审查"
    assert "审查员" in specs[0]["system_prompt"]
    # 契约（#298/ADR-0027 规范序）：ToolErrorBoundary 在最外层（异常→数据），
    # execute_workdir（#348）规范槽 2、worktree_isolation（#377）规范槽 3，
    # sanitize 400 自愈/deny/#193 截断护栏殿后
    # （result_guard/media 未 prepared 跳过 → 过滤栈 = boundary → workdir →
    # worktree → sanitize → deny → truncation）
    mws = specs[0]["middleware"]
    assert len(mws) == 6
    assert isinstance(mws[0], ToolErrorBoundaryMiddleware)
    assert isinstance(mws[1], ExecuteWorkdirMiddleware)
    assert isinstance(mws[2], WorktreeIsolationMiddleware)
    assert isinstance(mws[3], SanitizeHistoryMiddleware)
    assert mws[4] is deny_mw
    assert isinstance(mws[5], TruncationGuardMiddleware)


def test_build_config_subagents_skips_reserved_names(deny_mw):
    specs = build_config_subagents(
        {
            "researcher": {"description": "x", "system_prompt": "y"},
            "knowledge_keeper": {"description": "x", "system_prompt": "y"},
            "custom": {"description": "ok", "system_prompt": "prompt"},
        },
        default_deny_middleware=deny_mw,
    )
    assert [s["name"] for s in specs] == ["custom"]


def test_build_config_subagents_skips_incomplete(deny_mw):
    specs = build_config_subagents(
        {
            "bad1": {"description": "only desc"},
            "bad2": {"system_prompt": "only prompt"},
        },
        default_deny_middleware=deny_mw,
    )
    assert specs == []


def test_build_config_subagents_per_agent_permissions(deny_mw):
    specs = build_config_subagents(
        {
            "reviewer": {
                "description": "只读",
                "system_prompt": "只读",
                "permissions": {"write_file": "deny", "edit_file": "deny"},
            }
        },
        default_deny_middleware=deny_mw,
    )
    assert len(specs) == 1
    assert "interrupt_on" in specs[0]
    # #298 规范序：boundary → execute_workdir（#348）→ worktree_isolation（#377）→
    # sanitize → per-agent deny → truncation（_guarded 坍缩后与默认分支同栈，
    # 仅 deny 实例来源不同）
    mws = specs[0]["middleware"]
    assert isinstance(mws[0], ToolErrorBoundaryMiddleware)
    assert isinstance(mws[1], ExecuteWorkdirMiddleware)
    assert isinstance(mws[2], WorktreeIsolationMiddleware)
    assert isinstance(mws[3], SanitizeHistoryMiddleware)
    assert isinstance(mws[4], PermissionDenyMiddleware)
    assert mws[4] is not deny_mw  # per-agent state 独立构建


def test_build_agent_appends_config_subagents(tmp_path, monkeypatch):
    import src.agent as agent_mod
    from src.agent import build_agent, create_deep_agent

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jh"))
    cfg = replace(
        make_fake_config(tmp_path),
        agents={
            "reviewer": {
                "description": "代码审查",
                "system_prompt": "只读审查。",
            }
        },
    )
    captured = {}

    def spy(**kwargs):
        captured.update(kwargs)
        return create_deep_agent(**kwargs)

    monkeypatch.setattr(agent_mod, "create_deep_agent", spy)
    build_agent(cfg, model=ToolCapableFake(reply="ok"))

    names = {s.get("name") for s in captured.get("subagents", [])}
    assert "reviewer" in names
    assert {"researcher", "knowledge_keeper"} <= names


# ---- #287 显式工具白名单（收口 goal/MCP 工具继承泄漏） ----


def test_config_subagent_spec_declares_explicit_empty_tools(deny_mw):
    """#287: 自定义子代理 spec 必须显式声明 tools=[]（文件工具由 FilesystemMiddleware
    后端默认供给）；缺 tools 键 = deepagents 继承主代理全量工具（goal/MCP/quick_search
    越权泄漏）。JSON 里的 tools 键一律忽略——AGENTS.md：不可在 JSON 里开放任意
    tools 列表。"""
    specs = build_config_subagents(
        {
            "reviewer": {
                "description": "只读代码审查",
                "system_prompt": "你是审查员。",
                "tools": ["execute", "create_goal"],  # JSON 内工具声明必须被忽略
            }
        },
        default_deny_middleware=deny_mw,
    )
    assert len(specs) == 1
    assert "tools" in specs[0], "缺 tools 键 = 继承主代理全量工具（#287 泄漏根因）"
    assert specs[0]["tools"] == []


def test_config_subagent_permissions_branch_also_declares_tools(deny_mw):
    """#287: permissions 分支（interrupt_on + per-agent deny middleware）的 spec
    同样携带显式空白名单。"""
    specs = build_config_subagents(
        {"reviewer": {"description": "d", "system_prompt": "p", "permissions": {"execute": "deny"}}},
        default_deny_middleware=deny_mw,
    )
    assert "tools" in specs[0]
    assert specs[0]["tools"] == []
