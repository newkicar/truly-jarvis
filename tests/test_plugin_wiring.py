"""插件接线测试（#133）：三 loader 接线——MCP 工具 / 子代理 / skill 发现。

Seam: src.plugins.load_plugin_wiring / discover_plugin_skill_paths（agent.py L505 与
main.py 的接线消费同一 API）+ src.skill_paths.discover_skill_layers 插件层 +
src.config_agents.build_config_subagents。
纪律：禁用 tmp_path / mkdtemp；自建目录落 .scratch/plugin-wiring-test-tmp/<uuid12>
用后即清（gitignore 覆盖）；JARVIS_HOME/AGENTS_HOME 经 monkeypatch 隔离进沙箱，
不碰真实用户主目录。
"""
from __future__ import annotations

import json
import os
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from src.config_agents import build_config_subagents
from src.plugins import discover_plugin_skill_paths, load_plugin_wiring
from src.skill_discovery import discover_skill_catalog
from src.skill_paths import discover_skill_layers, skill_backend_routes

_SCRATCH_BASE = Path(os.getcwd()) / ".scratch" / "plugin-wiring-test-tmp"


@dataclass(frozen=True)
class _Cfg:
    """最小 duck config：只用被测接缝消费的属性（project_root/mcps/agents/skills）。"""

    project_root: Path
    mcps: dict = field(default_factory=dict)
    agents: dict = field(default_factory=dict)
    skills: tuple = ()


class _Sandbox:
    """三层隔离目录：shared_home(AGENTS_HOME) + user_home(JARVIS_HOME) + project_root。"""

    def __init__(self) -> None:
        self.base = _SCRATCH_BASE / uuid.uuid4().hex[:12]
        os.makedirs(self.base, exist_ok=True)
        self.shared_home = self.base / "shared_home"
        self.user_home = self.base / "user_home"
        self.project_root = self.base / "project_root"
        os.makedirs(self.shared_home / "plugins")
        os.makedirs(self.user_home / "plugins")
        os.makedirs(self.project_root / ".jarvis" / "plugins")
        self.root = self.project_root.resolve()

    def plugin_dir(self, layer: str, plugin: str) -> Path:
        roots = {
            "shared": self.shared_home / "plugins",
            "project": self.project_root / ".jarvis" / "plugins",
            "user": self.user_home / "plugins",
        }
        d = roots[layer] / plugin
        os.makedirs(d / ".jarvis-plugin", exist_ok=True)
        return d

    def write_plugin(self, layer: str, plugin: str, payload: dict) -> Path:
        d = self.plugin_dir(layer, plugin)
        (d / ".jarvis-plugin" / "plugin.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return d

    def write_skill(self, where: Path, skill: str, description: str = "d") -> Path:
        d = where / skill
        os.makedirs(d, exist_ok=True)
        (d / "SKILL.md").write_text(
            f"---\nname: {skill}\ndescription: {description}\n---\nbody\n", encoding="utf-8")
        return d

    def cleanup(self) -> None:
        shutil.rmtree(self.base, ignore_errors=True)


@pytest.fixture()
def sb(monkeypatch: pytest.MonkeyPatch):
    box = _Sandbox()
    monkeypatch.setenv("JARVIS_HOME", str(box.user_home))
    monkeypatch.setenv("AGENTS_HOME", str(box.shared_home))
    yield box
    box.cleanup()


class TestWiringZeroDiff:
    """#133 AC#2：无插件时 wiring 与 config 自身载荷等价，skill 层无 /plugin-skills/ 挂载。"""

    def test_all_roots_empty(self, sb):
        cfg = _Cfg(
            sb.root,
            mcps={"servers": {"g": {"type": "remote", "url": "https://g"}}},
            agents={"alpha": {"description": "d", "system_prompt": "p"}},
        )
        w = load_plugin_wiring(cfg)
        assert w.agents == cfg.agents
        assert w.mcps == cfg.mcps
        assert w.skills == ()
        assert w.warnings == ()
        assert w.plugin_names == ()
        vpaths = [layer.virtual_path for layer in discover_skill_layers(cfg)]
        assert not any(v.startswith("/plugin-skills/") for v in vpaths)
        assert discover_plugin_skill_paths(
            cfg.project_root, user_home=sb.user_home, agents_home=sb.shared_home) == ()

    def test_all_roots_rmtree(self, sb):
        shutil.rmtree(sb.shared_home / "plugins")
        shutil.rmtree(sb.root / ".jarvis" / "plugins")
        shutil.rmtree(sb.user_home / "plugins")
        cfg = _Cfg(sb.root, mcps={"servers": {}}, agents={})
        w = load_plugin_wiring(cfg)
        assert w.agents == {}
        assert w.mcps == {"servers": {}}
        assert w.skills == ()
        assert w.warnings == ()


class TestWiringMcpMerge:
    def test_same_name_config_wins(self, sb):
        sb.write_plugin("user", "alpha", {"name": "alpha", "mcps": {"servers": {
            "g": {"type": "local", "command": ["echo"]},
            "p": {"type": "remote", "url": "https://p"},
        }}})
        cfg = _Cfg(sb.root, mcps={"servers": {"g": {"type": "remote", "url": "https://cfg"}}})
        w = load_plugin_wiring(cfg)
        assert w.mcps["servers"]["g"] == {"type": "remote", "url": "https://cfg"}
        assert w.mcps["servers"]["p"] == {"type": "remote", "url": "https://p"}
        assert any("g" in x and "胜出" in x for x in w.warnings)


class TestWiringAgentsMerge:
    def test_reserved_name_dropped(self, sb):
        sb.write_plugin("user", "alpha", {"name": "alpha", "agents": {
            "researcher": {"description": "d", "system_prompt": "p"},
            "mytool": {"description": "plugin", "system_prompt": "p"},
        }})
        cfg = _Cfg(sb.root, agents={"mytool": {"description": "cfg", "system_prompt": "p"}})
        w = load_plugin_wiring(cfg)
        assert "researcher" not in w.agents
        assert w.agents["mytool"]["description"] == "cfg"
        assert any("保留名" in x and "researcher" in x for x in w.warnings)
        assert any("mytool" in x and "胜出" in x for x in w.warnings)

    def test_plugin_agents_feed_build_config_subagents(self, sb):
        sb.write_plugin("project", "tools", {"name": "tools", "agents": {
            "mytool": {"description": "d", "system_prompt": "p"},
        }})
        cfg = _Cfg(sb.root)
        w = load_plugin_wiring(cfg)
        specs = build_config_subagents(w.agents, default_deny_middleware=object())
        assert [s["name"] for s in specs] == ["mytool"]
        assert specs[0]["description"] == "d"


class TestSkillLayers:
    def test_plugin_skill_dir_mounted_before_user_layer(self, sb):
        pp = sb.write_plugin("project", "pp", {"name": "pp", "skills": ["skills"]})
        sb.write_skill(pp / "skills", "a-skill")
        cfg = _Cfg(sb.root)
        layers = {layer.virtual_path: layer.fs_path for layer in discover_skill_layers(cfg)}
        assert layers["/plugin-skills/01/"] == (pp / "skills").resolve()
        order = [layer.virtual_path for layer in discover_skill_layers(cfg)]
        assert order.index("/plugin-skills/01/") < order.index("/skills/")
        routes = skill_backend_routes(cfg)
        assert routes["/plugin-skills/01/"] == (pp / "skills").resolve()
        catalog = {m.name: m for m in discover_skill_catalog(cfg)}
        assert catalog["a-skill"].layer == "/plugin-skills/01/"
        assert catalog["a-skill"].virtual_path == "/plugin-skills/01/a-skill/SKILL.md"
        w = load_plugin_wiring(cfg)
        assert w.skills == ((pp / "skills").resolve(),)
        assert w.plugin_names == ("pp",)

    def test_same_name_skill_user_layer_wins(self, sb):
        pp = sb.write_plugin("project", "pp", {"name": "pp", "skills": ["skills"]})
        sb.write_skill(pp / "skills", "dup-skill", description="plugin 版")
        sb.write_skill(sb.user_home / "skills", "dup-skill", description="user 版")
        cfg = _Cfg(sb.root)
        catalog = {m.name: m for m in discover_skill_catalog(cfg)}
        assert catalog["dup-skill"].layer == "/skills/"
        assert catalog["dup-skill"].description == "user 版"

    def test_numbering_stable_project_before_user(self, sb):
        pp = sb.write_plugin("project", "pp", {"name": "pp", "skills": ["skills"]})
        up = sb.write_plugin("user", "up", {"name": "up", "skills": ["skills"]})
        sb.write_skill(pp / "skills", "skill-a")
        sb.write_skill(up / "skills", "skill-b")
        cfg = _Cfg(sb.root)
        w = load_plugin_wiring(cfg)
        assert [str(x) for x in w.skills] == [
            str((pp / "skills").resolve()), str((up / "skills").resolve())]
        routes = skill_backend_routes(cfg)
        assert routes["/plugin-skills/01/"] == (pp / "skills").resolve()
        assert routes["/plugin-skills/02/"] == (up / "skills").resolve()
