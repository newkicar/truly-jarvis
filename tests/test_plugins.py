"""插件系统核心纯函数测试（#132）。

Seam: src.plugins 的 discover_plugin_roots / load_plugin_manifests / merged_plugin_payloads。
纪律：禁用 tmp_path / mkdtemp（WinError 5 中毒史）；自建目录落
.scratch/plugins-test-tmp/<uuid12>，每条测试用后即清（gitignore 覆盖）。
"""
import json
import os
import shutil
import uuid
from pathlib import Path

import pytest

from src.plugins import (
    discover_plugin_roots,
    load_plugin_manifests,
    merged_plugin_payloads,
)

_SCRATCH_BASE = Path(os.getcwd()) / ".scratch" / "plugins-test-tmp"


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

    def write_manifest(self, layer: str, plugin: str, payload: object = None, text: str | None = None) -> Path:
        pdir = self.plugin_dir(layer, plugin)
        mdir = pdir / ".jarvis-plugin"
        os.makedirs(mdir, exist_ok=True)
        mpath = mdir / "plugin.json"
        content = text if text is not None else json.dumps(payload, ensure_ascii=False)
        mpath.write_text(content, encoding="utf-8")
        return mpath

    def roots(self):
        return discover_plugin_roots(self.project_root, user_home=self.user_home, agents_home=self.shared_home)

    def cleanup(self) -> None:
        shutil.rmtree(self.base, ignore_errors=True)


@pytest.fixture()
def sb():
    box = _Sandbox()
    yield box
    box.cleanup()


class TestDiscoverPluginRoots:
    def test_all_three_layers(self, sb):
        assert [r.layer for r in sb.roots()] == ["shared", "project", "user"]

    def test_missing_user_layer(self, sb):
        shutil.rmtree(sb.user_home / "plugins")
        assert [r.layer for r in sb.roots()] == ["shared", "project"]

    def test_missing_shared_no_mkdir_side_effect(self, sb):
        shutil.rmtree(sb.shared_home / "plugins")
        assert [r.layer for r in sb.roots()] == ["project", "user"]
        assert not (sb.shared_home / "plugins").exists()


class TestLoadPluginManifests:
    def test_empty_roots(self, sb):
        result = load_plugin_manifests(sb.roots())
        assert result.manifests == ()
        assert result.warnings == ()

    def test_minimal_manifest(self, sb):
        sb.write_manifest("shared", "alpha", {"name": "alpha"})
        result = load_plugin_manifests(sb.roots())
        assert len(result.manifests) == 1
        m = result.manifests[0]
        assert (m.name, m.layer) == ("alpha", "shared")
        assert m.mcps == {"servers": {}}
        assert m.agents == {}
        assert m.skills == ()
        assert m.raw == {"name": "alpha"}

    def test_missing_manifest_dir_skipped_with_warning(self, sb):
        sb.plugin_dir("project", "no-manifest")
        result = load_plugin_manifests(sb.roots())
        assert result.manifests == ()
        assert any("缺" in w and "no-manifest" in w for w in result.warnings)

    def test_bad_json_isolated(self, sb):
        sb.write_manifest("shared", "broken", text="{坏 JSON")
        sb.write_manifest("shared", "good", {"name": "good"})
        result = load_plugin_manifests(sb.roots())
        assert [m.name for m in result.manifests] == ["good"]
        assert any("不可读" in w and "broken" in w for w in result.warnings)

    def test_top_level_not_object_rejected(self, sb):
        sb.write_manifest("user", "listy", text="[1, 2, 3]")
        result = load_plugin_manifests(sb.roots())
        assert result.manifests == ()
        assert any("顶层" in w for w in result.warnings)

    def test_missing_or_illegal_names_rejected(self, sb):
        sb.write_manifest("shared", "p1", {"mcps": {}})
        sb.write_manifest("shared", "p2", {"name": "bad name"})
        sb.write_manifest("shared", "p3", {"name": "dots..x"})
        sb.write_manifest("shared", "p4", {"name": "ok.dotted"})
        result = load_plugin_manifests(sb.roots())
        assert [m.name for m in result.manifests] == ["ok.dotted"]
        assert sum("不合法" in w for w in result.warnings) == 3

    def test_unknown_keys_warned_but_kept_in_raw(self, sb):
        sb.write_manifest("project", "alpha", {"name": "alpha", "foo": 1})
        result = load_plugin_manifests(sb.roots())
        assert result.manifests[0].raw["foo"] == 1
        assert any("未知键" in w and "foo" in w for w in result.warnings)

    def test_bad_mcp_server_entry_dropped(self, sb):
        sb.write_manifest("shared", "alpha", {"name": "alpha", "mcps": {"servers": {"good": {"type": "local"}, "bad": 42}}})
        result = load_plugin_manifests(sb.roots())
        m = result.manifests[0]
        assert list(m.mcps["servers"]) == ["good"]
        assert any("MCP server" in w and "bad" in w for w in result.warnings)

    def test_agents_array_normalization(self, sb):
        sb.write_manifest("shared", "alpha", {"name": "alpha", "agents": [
            {"name": "a1", "description": "d"},
            {"description": "no name"},
            "not-a-dict",
        ]})
        result = load_plugin_manifests(sb.roots())
        m = result.manifests[0]
        assert list(m.agents) == ["a1"]
        assert sum("agents 数组" in w for w in result.warnings) >= 2

    def test_skills_dirs_resolved_and_missing_dropped(self, sb):
        pdir = sb.plugin_dir("shared", "alpha")
        os.makedirs(pdir / "skills" / "my-skill")
        sb.write_manifest("shared", "alpha", {"name": "alpha", "skills": ["skills/my-skill", "skills/missing"]})
        result = load_plugin_manifests(sb.roots())
        m = result.manifests[0]
        assert m.skills == (pdir / "skills" / "my-skill",)
        assert any("skills/missing" in w for w in result.warnings)

    def test_same_name_shadow_higher_layer_wins(self, sb):
        sb.write_manifest("shared", "dup", {"name": "dup", "mcps": {"servers": {"low": {"type": "local"}}}})
        sb.write_manifest("user", "dup", {"name": "dup", "mcps": {"servers": {"high": {"type": "local"}}}})
        result = load_plugin_manifests(sb.roots())
        assert [m.layer for m in result.manifests] == ["user"]
        assert any("shadow" in w for w in result.warnings)


class TestMergedPluginPayloads:
    def test_empty(self):
        payloads = merged_plugin_payloads(())
        assert payloads.mcps == {"servers": {}}
        assert payloads.agents == {}
        assert payloads.skills == ()
        assert payloads.warnings == ()

    def test_higher_layer_server_shadows_lower(self, sb):
        sb.write_manifest("shared", "low", {"name": "low", "mcps": {"servers": {"git": {"a": 1}, "own": {"a": 1}}}})
        sb.write_manifest("user", "high", {"name": "high", "mcps": {"servers": {"own": {"b": 2}}}})
        result = load_plugin_manifests(sb.roots())
        payloads = merged_plugin_payloads(result.manifests)
        assert payloads.mcps["servers"]["own"] == {"b": 2}
        assert payloads.mcps["servers"]["git"] == {"a": 1}
        assert payloads.warnings == ()

    def test_config_mcp_wins_over_plugin_and_solo_kept(self, sb):
        sb.write_manifest("shared", "alpha", {"name": "alpha", "mcps": {"servers": {"remote": {"url": "https://plugin"}}}})
        result = load_plugin_manifests(sb.roots())
        payloads = merged_plugin_payloads(
            result.manifests,
            config_mcps={"servers": {"remote": {"url": "https://config"}, "solo": {"type": "local"}}},
        )
        assert payloads.mcps["servers"]["remote"] == {"url": "https://config"}
        assert payloads.mcps["servers"]["solo"] == {"type": "local"}
        assert any("jarvis.json" in w and "remote" in w for w in payloads.warnings)

    def test_reserved_agent_names_rejected(self, sb):
        sb.write_manifest("shared", "alpha", {"name": "alpha", "agents": {
            "researcher": {"description": "d"}, "extra": {"description": "e"},
        }})
        result = load_plugin_manifests(sb.roots())
        payloads = merged_plugin_payloads(result.manifests)
        assert list(payloads.agents) == ["extra"]
        assert any("保留名" in w for w in payloads.warnings)

    def test_config_agent_wins_over_plugin(self, sb):
        sb.write_manifest("shared", "alpha", {"name": "alpha", "agents": {"x": {"description": "p"}}})
        result = load_plugin_manifests(sb.roots())
        payloads = merged_plugin_payloads(result.manifests, config_agents={"x": {"description": "c"}})
        assert payloads.agents["x"] == {"description": "c"}
        assert any("jarvis.json" in w and "x" in w for w in payloads.warnings)

    def test_skills_dedup_across_plugins(self, sb):
        sp = sb.plugin_dir("shared", "sp")
        os.makedirs(sp / "skills" / "s1")
        shared_skill = sp / "skills" / "s1"
        sb.write_manifest("shared", "sp", {"name": "sp", "skills": ["skills/s1"]})
        sb.write_manifest("user", "up", {"name": "up", "skills": [str(shared_skill)]})
        result = load_plugin_manifests(sb.roots())
        payloads = merged_plugin_payloads(result.manifests)
        assert len(payloads.skills) == 1
