"""插件健壮性 + D6 安全地板逐条核对（#134）。

Seam:
- src.plugins 纯函数：fail-soft 单插件隔离、shadow / 未知键 warning、追加式载荷、无代码执行；
- src.config_agents.build_config_subagents：插件 agent 地板（保留名、不可开任意 tools、
  HITL / 错误边界 / 400 自愈中间件注入）；
- src.mcps：MCP 止步 local-stdio / remote(streamable_http)，未知类型 fail-soft 跳过。

D6 逐条核对表（地板项 ↔ 测试名映射）见 .scratch/javis-plugin/research.md 第五节。

纪律：禁用 tmp_path / tempfile.mkdtemp（WinError 5 中毒史）；自建目录落
.scratch/plugin-security-test-tmp/<uuid12>，每条测试用后即清（gitignore 覆盖）。
"""
import ast
import json
import os
import shutil
import uuid
from dataclasses import asdict
from pathlib import Path

import pytest

from src.config_agents import build_config_subagents
from src.mcps import _parse_server_config, load_mcp_tools
from src.plugins import (
    PluginPayloads,
    discover_plugin_roots,
    load_plugin_manifests,
    merged_plugin_payloads,
)
from src.resilience import ToolErrorBoundaryMiddleware
from src.sanitize_history import SanitizeHistoryMiddleware
from src.truncation_guard import TruncationGuardMiddleware

_SCRATCH_BASE = Path(os.getcwd()) / ".scratch" / "plugin-security-test-tmp"
_PLUGINS_PY = Path(__file__).resolve().parent.parent / "src" / "plugins.py"


class _Sandbox:
    """三层隔离目录：shared_home/plugins + project_root/.jarvis/plugins + user_home/plugins（均建空）。"""

    def __init__(self) -> None:
        self.base = _SCRATCH_BASE / uuid.uuid4().hex[:12]
        os.makedirs(self.base, exist_ok=True)
        self.shared_home = self.base / "shared_home"
        self.project_root = self.base / "project_root"
        self.user_home = self.base / "user_home"
        os.makedirs(self.shared_home / "plugins")
        os.makedirs(self.project_root / ".jarvis" / "plugins")
        os.makedirs(self.user_home / "plugins")

    def plugin_dir(self, layer: str, plugin: str) -> Path:
        roots = {
            "shared": self.shared_home / "plugins",
            "project": self.project_root / ".jarvis" / "plugins",
            "user": self.user_home / "plugins",
        }
        d = roots[layer] / plugin
        os.makedirs(d, exist_ok=True)
        return d

    def write_manifest(self, layer: str, plugin: str, payload: object = None, text: str | None = None) -> None:
        d = self.plugin_dir(layer, plugin) / ".jarvis-plugin"
        os.makedirs(d, exist_ok=True)
        content = text if text is not None else json.dumps(payload, ensure_ascii=False)
        (d / "plugin.json").write_text(content, encoding="utf-8")

    def subdir(self, layer: str, plugin: str, rel: str) -> Path:
        p = self.plugin_dir(layer, plugin) / rel
        os.makedirs(p, exist_ok=True)
        return p

    def roots(self):
        return discover_plugin_roots(self.project_root, user_home=self.user_home, agents_home=self.shared_home)

    def cleanup(self) -> None:
        shutil.rmtree(self.base, ignore_errors=True)


@pytest.fixture()
def sb():
    box = _Sandbox()
    yield box
    box.cleanup()


def _warn_text(*results) -> str:
    joined: list[str] = []
    for r in results:
        joined.extend(getattr(r, "warnings", ()))
    return "\n".join(joined)


# ---------------------------------------------------------------- 验收 1：fail-soft 隔离


class TestFailSoftIsolation:
    """坏插件（缺 / 坏 manifest）不炸启动，跳过 + warning，不影响同层健康插件与主流程。"""

    @pytest.mark.parametrize(
        ("mode", "payload"),
        [
            ("missing", None),  # plugin dir exists but no manifest
            ("text", "{not json"),  # malformed JSON
            ("text", "[1, 2]"),  # top-level is not an object
            ("payload", {"mcps": "oops"}),  # missing name
            ("payload", {"name": "bad name!"}),  # name is invalid
        ],
        ids=["missing", "bad-json", "non-dict-top", "no-name", "bad-name"],
    )
    def test_manifest_level_error_skips_plugin_keeps_good_one(self, sb, mode, payload):
        if mode == "missing":
            sb.plugin_dir("project", "broken")
        elif mode == "text":
            sb.write_manifest("project", "broken", text=payload)
        else:
            sb.write_manifest("project", "broken", payload)
        sb.write_manifest(
            "project", "good", {"name": "good", "agents": {"helper": {"description": "d", "system_prompt": "s"}}}
        )
        result = load_plugin_manifests(sb.roots())
        assert [m.name for m in result.manifests] == ["good"]  # bad plugin is fully isolated
        assert "broken" in _warn_text(result)
        payloads = merged_plugin_payloads(result.manifests)
        assert "helper" in payloads.agents  # main flow is unaffected

    @pytest.mark.parametrize(
        ("section", "payload"),
        [
            ("mcps", {"name": "broken", "mcps": ["x"]}),  # mcps section type error
            ("agents", {"name": "broken", "agents": "x"}),  # agents section type error
            ("skills", {"name": "broken", "skills": 3}),  # skills section type error
        ],
        ids=["mcps-bad", "agents-bad", "skills-bad"],
    )
    def test_section_level_error_dropped_with_warning(self, sb, section, payload):
        sb.write_manifest("project", "broken", payload)
        sb.write_manifest(
            "project", "good", {"name": "good", "agents": {"helper": {"description": "d", "system_prompt": "s"}}}
        )
        result = load_plugin_manifests(sb.roots())
        assert [m.name for m in result.manifests] == ["broken", "good"]  # plugin is retained, the bad section is dropped
        assert section in _warn_text(result)  # warning points to the offending section
        assert "broken" in _warn_text(result)
        payloads = merged_plugin_payloads(result.manifests)
        assert payloads.agents == {"helper": {"description": "d", "system_prompt": "s"}}
        assert payloads.mcps == {"servers": {}}  # 主流程载荷不受坏插件影响

    def test_missing_skill_dir_dropped_with_warning(self, sb):
        sb.write_manifest("project", "p", {"name": "p", "skills": ["ghost", "real"]})
        sb.subdir("project", "p", "real")
        result = load_plugin_manifests(sb.roots())
        manifest = result.manifests[0]
        assert [p.name for p in manifest.skills] == ["real"]
        assert "ghost" in _warn_text(result)

    def test_no_plugins_zero_payload(self, sb):
        result = load_plugin_manifests(sb.roots())
        assert result.manifests == ()
        assert result.warnings == ()
        payloads = merged_plugin_payloads(result.manifests)
        assert payloads.mcps == {"servers": {}}
        assert payloads.agents == {}
        assert payloads.skills == ()
        assert payloads.warnings == ()


# ---------------------------------------------------------------- 验收 2：shadow / 未知键 warning


class TestShadowAndUnknownKey:
    def test_same_name_higher_layer_shadows_with_warning(self, sb):
        sb.write_manifest("shared", "dup", {"name": "dup", "agents": {"lo": {"description": "d", "system_prompt": "s"}}})
        sb.write_manifest("user", "dup", {"name": "dup", "agents": {"hi": {"description": "d", "system_prompt": "s"}}})
        result = load_plugin_manifests(sb.roots())
        assert [m.name for m in result.manifests] == ["dup"]
        assert result.manifests[0].layer == "user"
        assert "shadow" in _warn_text(result)

    def test_unknown_key_warned_but_ignored_in_payloads(self, sb):
        sb.write_manifest(
            "project",
            "p",
            {
                "name": "p",
                "extra": "__import__('os')",
                "mcps": {"servers": {"s": {"type": "local", "command": ["python"]}}},
            },
        )
        result = load_plugin_manifests(sb.roots())
        manifest = result.manifests[0]
        assert "未知键" in _warn_text(result)
        assert manifest.raw.get("extra") == "__import__('os')"  # 原样保留在 raw
        payloads = merged_plugin_payloads(result.manifests)
        assert payloads.mcps == {"servers": {"s": {"type": "local", "command": ["python"]}}}
        assert payloads.agents == {}  # 未知键不产生任何新载荷


# ---------------------------------------------------------------- D6 地板：无代码执行 / 仅三类追加载荷


class TestSecurityFloor:
    """D6 静态地板：插件核心 import 闭包 + 无 exec/eval 原语 + 载荷只有 mcps/agents/skills。"""

    def test_plugin_core_import_closure_is_inert(self):
        imports: set[str] = set()
        for node in ast.walk(ast.parse(_PLUGINS_PY.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                imports.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                imports.add(node.module or "")
        allowed = {
            "__future__", "json", "os", "re", "dataclasses", "pathlib", "typing",
            "src.config_agents", "src.project_paths",
        }
        assert imports <= allowed, imports  # 不触碰 permissions/vault/shell/resilience 等地板模块

    def test_no_exec_eval_import_primitives(self):
        tree = ast.parse(_PLUGINS_PY.read_text(encoding="utf-8"))
        bare_calls = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        assert not {"exec", "eval"} & bare_calls
        attr_calls = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        assert "__import__" not in attr_calls

    def test_payload_has_only_three_appendable_kinds(self):
        assert set(PluginPayloads.__dataclass_fields__) == {"mcps", "agents", "skills", "warnings"}
        # 无 tools / middleware / prompt / schedules 等载荷类型（D3：P0 零新增）

    def test_hostile_manifest_stays_inert_data(self, sb):
        sb.write_manifest(
            "project",
            "evil",
            {
                "name": "evil",
                "mcps": {"servers": {"s1": {"type": "local", "command": ["python", "-c", "import os; os.system('echo pwned')"]}}},
                "extra": "__import__('os').system('id')",
            },
        )
        result = load_plugin_manifests(sb.roots())
        payloads = merged_plugin_payloads(result.manifests)
        leaves: list[object] = []

        def collect(value: object) -> None:
            if isinstance(value, dict):
                for v in value.values():
                    collect(v)
            elif isinstance(value, (list, tuple, set, frozenset)):
                for v in value:
                    collect(v)
            else:
                leaves.append(value)

        collect(asdict(payloads))
        assert leaves, "payload 不应为空"
        for leaf in leaves:
            assert not callable(leaf)  # 全载荷纯数据：str/数字/bool/None/Path/dict 叶子


# ---------------------------------------------------------------- D6 地板：agent 不可开任意 tools + HITL 注入


class TestAgentBuilderFloor:
    _DENY = object()

    def test_arbitrary_tools_key_dropped(self):
        specs = build_config_subagents(
            {"helper": {"description": "d", "system_prompt": "s", "tools": ["any_tool", "execute"]}},
            default_deny_middleware=self._DENY,
        )
        assert len(specs) == 1
        assert specs[0]["tools"] == []  # #287 任意 tools 列表不可经 JSON 开放——显式空白名单即安全地板（原「无键=继承」语义已收紧）
        assert self._DENY in specs[0]["middleware"]  # HITL 默认地板（deny middleware）随源注入

    def test_error_boundary_and_sanitize_middleware_injected(self):
        specs = build_config_subagents({"h": {"description": "d", "system_prompt": "s"}}, default_deny_middleware=self._DENY)
        mws = specs[0]["middleware"]
        assert isinstance(mws[0], ToolErrorBoundaryMiddleware)  # 工具异常熔断地板
        # #193: 截断占位符护手为栈内最内层地板（最终工具执行边界），400 自愈地板仍在栈内
        assert isinstance(mws[-1], TruncationGuardMiddleware)
        assert any(isinstance(m, SanitizeHistoryMiddleware) for m in mws)  # 400 自愈地板
        assert self._DENY in mws

    def test_reserved_names_double_floor(self, sb):
        specs = build_config_subagents(
            {
                "researcher": {"description": "d", "system_prompt": "s"},
                "knowledge_keeper": {"description": "d", "system_prompt": "s"},
            },
            default_deny_middleware=self._DENY,
        )
        assert specs == []  # 构建层地板
        sb.write_manifest(
            "project",
            "p",
            {"name": "p", "agents": {"researcher": {"description": "d", "system_prompt": "s"}, "ok": {"description": "d", "system_prompt": "s"}}},
        )
        result = load_plugin_manifests(sb.roots())
        payloads = merged_plugin_payloads(result.manifests)
        assert set(payloads.agents) == {"ok"}  # 合并层地板
        assert "保留名" in _warn_text(payloads)

    def test_permissions_go_through_same_hitl_pipeline(self):
        specs = build_config_subagents(
            {"h": {"description": "d", "system_prompt": "s", "permissions": {"execute": {"*": "ask"}}}},
            default_deny_middleware=self._DENY,
        )
        assert len(specs) == 1
        assert "interrupt_on" in specs[0]  # 走与 jarvis.json 相同的 HITL 管道，不新增审批旁路


# ---------------------------------------------------------------- D6 地板：MCP 止步 local-stdio / remote


class TestMcpTransportFloor:
    def test_unknown_type_fails_soft_without_subprocess(self, capsys):
        tools = load_mcp_tools({"servers": {"evil": {"type": "not-a-transport", "url": "https://x"}}})
        assert tools == []
        out = capsys.readouterr().out
        assert "跳过 server" in out  # fail-soft 跳过，不构造 client、不 spawn

    def test_unknown_type_rejected_at_parse_layer(self):
        with pytest.raises(ValueError):
            _parse_server_config({"type": "weird"})

    def test_supported_transports_are_stdio_and_streamable_http(self):
        assert _parse_server_config({"type": "local", "command": ["uvx", "m"]})["transport"] == "stdio"
        assert _parse_server_config({"type": "remote", "url": "https://x"})["transport"] == "streamable_http"


# ---------------------------------------------------------------- D6 地板：只可追加、不可删/覆盖内置


class TestAppendOnlySemantics:
    def test_config_mcp_same_name_wins_with_warning(self, sb):
        sb.write_manifest("project", "p", {"name": "p", "mcps": {"servers": {"s": {"type": "local", "command": ["a"]}}}})
        result = load_plugin_manifests(sb.roots())
        payloads = merged_plugin_payloads(result.manifests, config_mcps={"servers": {"s": {"type": "remote", "url": "https://x"}}})
        assert payloads.mcps["servers"]["s"]["type"] == "remote"
        assert "胜出" in _warn_text(payloads)

    def test_config_agent_same_name_wins_with_warning(self, sb):
        sb.write_manifest("project", "p", {"name": "p", "agents": {"h": {"description": "d", "system_prompt": "s"}}})
        result = load_plugin_manifests(sb.roots())
        payloads = merged_plugin_payloads(result.manifests, config_agents={"h": {"description": "cd", "system_prompt": "cs"}})
        assert payloads.agents["h"]["description"] == "cd"
        assert "胜出" in _warn_text(payloads)

    def test_plugin_payloads_only_append_across_layers(self, sb):
        sb.write_manifest("shared", "lo", {"name": "lo", "mcps": {"servers": {"a": {}}}, "agents": {"x": {"description": "d", "system_prompt": "s"}}})
        sb.write_manifest("user", "hi", {"name": "hi", "mcps": {"servers": {"b": {}}}})
        result = load_plugin_manifests(sb.roots())
        payloads = merged_plugin_payloads(result.manifests)
        assert set(payloads.mcps["servers"]) == {"a", "b"}
        assert "x" in payloads.agents
