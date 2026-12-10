"""jarvis.json plugins 段测试（#135）：per-plugin enabled / path 覆盖（config > manifest，未知键保留）。

Seam: src.plugins.{load_plugin_wiring, discover_plugin_skill_paths, disabled_plugin_names,
filter_disabled_plugin_manifests, load_config_plugin_manifests} + src.config.load_config 的
plugins 段 fail-soft + src.skill_paths.discover_skill_layers 层展开。
诉论：禁用 tmp_path / mkdtemp；自建目录落 .scratch/plugin-config-test-tmp/<uuid12>
用后即清（gitignore 覆盖）；JARVIS_HOME/AGENTS_HOME 经 monkeypatch 隔离进沙盒，
不碰真实用户主目录。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from src.config import load_config
from src.plugins import (
    PluginManifest,
    disabled_plugin_names,
    discover_plugin_skill_paths,
    filter_disabled_plugin_manifests,
    load_plugin_wiring,
)
from src.skill_paths import discover_skill_layers

_SCRATCH_BASE = Path(os.getcwd()) / ".scratch" / "plugin-config-test-tmp"


@dataclass(frozen=True)
class _Cfg:
    """最小 duck config：包含 #135 的 plugins 段（缺省 {} = 零 diff）。"""

    project_root: Path
    mcps: dict = field(default_factory=dict)
    agents: dict = field(default_factory=dict)
    skills: tuple = ()
    plugins: dict = field(default_factory=dict)


@dataclass(frozen=True)
class _LegacyCfg:
    """模拟 #135 之剀的 duck config（无 plugins 属性）：getattr 回派 None = 零 diff 回归。"""

    project_root: Path
    mcps: dict = field(default_factory=dict)
    agents: dict = field(default_factory=dict)
    skills: tuple = ()


class _Sandbox:
    """三层隔离目录 + config 层覆盖目录变量（同 test_plugin_wiring 习惯）。"""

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

    def override_plugin(self, name: str, payload: dict) -> Path:
        """config 层独立插件目录（非三层根，仅经 plugins.<键>.path 引用）。"""
        d = self.base / f"override-{name}"
        os.makedirs(d / ".jarvis-plugin", exist_ok=True)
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


def _mk_user_alpha(sb: _Sandbox) -> Path:
    """user 层全载荷插件 alpha（mcps server + 子代理 + skill 目录）。"""
    pp = sb.plugin_dir("user", "alpha")
    sb.write_skill(pp / "skills", "alpha-skill")
    sb.write_plugin("user", "alpha", {
        "name": "alpha",
        "mcps": {"servers": {"a-mcp": {"type": "local", "command": ["echo"]}}},
        "agents": {"alpha-tool": {"description": "d", "system_prompt": "p"}},
        "skills": ["skills"],
    })
    return pp


def _load_config_fixture(sb: _Sandbox, plugins: object):
    root = sb.base / "cfg_root"
    os.makedirs(root, exist_ok=True)
    (root / ".env").write_text(
        "base_url:https://x\napi_key:k\nmodel_id:m\ntavily_key:t\n", encoding="utf-8")
    data = {
        "model": {
            "base_url_env": "BASE_URL",
            "api_key_env": "API_KEY",
            "model_id_env": "MODEL_ID",
        },
        "plugins": plugins,
    }
    (root / "jarvis.json").write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return root / ".env", root / "jarvis.json"


class TestZeroDiff:
    """#135 AC：未配置 plugins 段 = 全链路零 diff（对#133 行为零破坏）。"""

    def test_empty_plugins_field_zero_diff(self, sb):
        _mk_user_alpha(sb)
        cfg = _Cfg(sb.root)  # plugins={} 缺省
        w = load_plugin_wiring(cfg)
        assert "alpha" in w.plugin_names
        assert w.skills != ()
        assert w.warnings == ()

    def test_legacy_duck_config_without_plugins_attr(self, sb):
        _mk_user_alpha(sb)
        cfg = _LegacyCfg(sb.root)  # 无 plugins 属性（#135 之剀的 duck）
        w = load_plugin_wiring(cfg)
        assert "alpha" in w.plugin_names
        assert w.warnings == ()

    def test_non_dict_plugins_attr_falls_back(self, sb):
        _mk_user_alpha(sb)
        cfg = _Cfg(sb.root, plugins=["alpha"])  # type: ignore[assignment]
        w = load_plugin_wiring(cfg)
        assert "alpha" in w.plugin_names
        assert w.warnings == ()


class TestUnknownKeys:
    """#135 AC：未知键保留不 fail，其他行为零破坏。"""

    def test_entry_unknown_keys_preserved_no_warning(self, sb):
        sb.write_plugin("user", "good", {"name": "good", "mcps": {"servers": {
            "g-mcp": {"type": "remote", "url": "https://g"}}}})
        cfg = _Cfg(sb.root, plugins={"good": {"enabled": True, "custom": 42}})
        w = load_plugin_wiring(cfg)
        assert w.plugin_names == ("good",)
        assert w.mcps["servers"]["g-mcp"]["url"] == "https://g"
        assert not any("custom" in x or "未知" in x for x in w.warnings)

    def test_load_config_preserves_unknown_keys_in_section(self, sb):
        env_file, json_file = _load_config_fixture(
            sb, {"beta": {"enabled": True, "custom": 42}, "verbose": "x"})
        cfg = load_config(env_file=env_file, json_file=json_file)
        assert cfg.plugins == {"beta": {"enabled": True, "custom": 42}, "verbose": "x"}


class TestFailSoft:
    """#135 AC：段 / 条目 / path 类型错误逐条 fail-soft，不爆主流程。"""

    def test_load_config_non_dict_section_fallback(self, sb, caplog: pytest.LogCaptureFixture):
        env_file, json_file = _load_config_fixture(sb, [1, 2])
        with caplog.at_level(logging.WARNING):
            cfg = load_config(env_file=env_file, json_file=json_file)
        assert cfg.plugins == {}
        assert any("plugins 段应为对象" in m for m in caplog.messages)

    def test_non_dict_entry_warns_others_unaffected(self, sb):
        sb.write_plugin("user", "good", {"name": "good", "mcps": {"servers": {
            "g-mcp": {"type": "remote", "url": "https://g"}}}})
        cfg = _Cfg(sb.root, plugins={"bad": 42})
        w = load_plugin_wiring(cfg)
        assert any("bad" in x and "应为对象" in x for x in w.warnings)
        assert w.plugin_names == ("good",)
        assert "g-mcp" in w.mcps["servers"]

    def test_path_not_str_warns(self, sb):
        cfg = _Cfg(sb.root, plugins={"n": {"path": 123}})
        w = load_plugin_wiring(cfg)
        assert any("path 应为非空字符串" in x for x in w.warnings)
        assert w.plugin_names == ()

    def test_path_missing_dir_warns(self, sb):
        cfg = _Cfg(sb.root, plugins={"m": {"path": ".jarvis/does-not-exist"}})
        w = load_plugin_wiring(cfg)
        assert any("目录不存在" in x for x in w.warnings)
        assert w.plugin_names == ()


class TestDisabled:
    """#135 AC：enabled=false 剔除该插件全部载荷；匹不到 = 零通知零 diff。"""

    def test_enabled_false_drops_full_payload(self, sb):
        _mk_user_alpha(sb)
        cfg = _Cfg(sb.root, plugins={"alpha": {"enabled": False}})
        w = load_plugin_wiring(cfg)
        assert "a-mcp" not in w.mcps["servers"]
        assert "alpha-tool" not in w.agents
        assert w.skills == ()
        assert "alpha" not in w.plugin_names
        assert any("已在 jarvis.json 禁用" in x and "alpha" in x for x in w.warnings)

    def test_disabled_no_match_zero_notice(self, sb):
        _mk_user_alpha(sb)
        cfg = _Cfg(sb.root, plugins={"ghost": {"enabled": False}})
        w = load_plugin_wiring(cfg)
        assert "alpha" in w.plugin_names
        assert not any("禁用" in x for x in w.warnings)

    def test_disabled_wins_over_path_in_same_entry(self, sb):
        _mk_user_alpha(sb)
        ov = sb.override_plugin("alpha", {"name": "alpha", "mcps": {"servers": {
            "o-mcp": {"type": "remote", "url": "https://o"}}}})
        cfg = _Cfg(sb.root, plugins={"alpha": {"enabled": False, "path": str(ov)}})
        w = load_plugin_wiring(cfg)
        assert "o-mcp" not in w.mcps["servers"]
        assert "alpha" not in w.plugin_names
        assert not any("目录不存在" in x for x in w.warnings)

    def test_disabled_plugin_names_semantics(self):
        assert disabled_plugin_names({}) == ()
        assert disabled_plugin_names(None) == ()  # type: ignore[arg-type]
        assert disabled_plugin_names({"a": {"enabled": False}}) == ("a",)
        assert disabled_plugin_names({"a": {"enabled": 0}}) == ("a",)
        assert disabled_plugin_names({"a": {"enabled": ""}}) == ("a",)
        assert disabled_plugin_names({"a": {}}) == ()
        assert disabled_plugin_names({"a": {"enabled": True}}) == ()
        assert disabled_plugin_names({"a": 1}) == ()

    def test_filter_disabled_plugin_manifests_unit(self, sb):
        pp = _mk_user_alpha(sb)
        m = PluginManifest(
            name="alpha", layer="user", plugin_dir=pp,
            manifest_path=pp / ".jarvis-plugin" / "plugin.json",
            mcps={"servers": {"a-mcp": {"type": "local", "command": ["echo"]}}},
        )
        kept, notices = filter_disabled_plugin_manifests((m,), ("alpha",))
        assert kept == ()
        assert len(notices) == 1 and "alpha" in notices[0] and "禁用" in notices[0]
        kept2, notices2 = filter_disabled_plugin_manifests((m,), ("ghost",))
        assert kept2 == (m,)
        assert notices2 == ()


class TestPathOverride:
    """#135 AC：path 覆盖 = 增加 config 层（最高优先）；相对路径以 project_root 为基准。"""

    def test_relative_path_override(self, sb):
        ov_dir = sb.project_root / ".jarvis" / "plugins-override" / "beta"
        os.makedirs(ov_dir / ".jarvis-plugin", exist_ok=True)
        (ov_dir / ".jarvis-plugin" / "plugin.json").write_text(
            json.dumps({"name": "beta", "mcps": {"servers": {
                "b-mcp": {"type": "remote", "url": "https://b"}}}}), encoding="utf-8")
        cfg = _Cfg(sb.root, plugins={"beta": {"path": ".jarvis/plugins-override/beta"}})
        w = load_plugin_wiring(cfg)
        assert "b-mcp" in w.mcps["servers"]
        assert w.plugin_names == ("beta",)
        assert w.warnings == ()

    def test_absolute_path_override(self, sb):
        ov = sb.override_plugin("beta", {"name": "beta", "mcps": {"servers": {
            "b-mcp": {"type": "remote", "url": "https://b"}}}})
        cfg = _Cfg(sb.root, plugins={"beta": {"path": str(ov)}})
        w = load_plugin_wiring(cfg)
        assert "b-mcp" in w.mcps["servers"]
        assert w.plugin_names == ("beta",)

    def test_config_layer_shadows_user_layer(self, sb):
        sb.write_plugin("user", "beta", {"name": "beta", "mcps": {"servers": {
            "user-mcp": {"type": "remote", "url": "https://u"}}}})
        ov = sb.override_plugin("beta", {"name": "beta", "mcps": {"servers": {
            "cfg-mcp": {"type": "remote", "url": "https://c"}}}})
        cfg = _Cfg(sb.root, plugins={"beta": {"path": str(ov)}})
        w = load_plugin_wiring(cfg)
        assert "cfg-mcp" in w.mcps["servers"]
        assert "user-mcp" not in w.mcps["servers"]
        assert any("config 层 shadow user 层" in x for x in w.warnings)

    def test_key_vs_manifest_name_mismatch(self, sb):
        ov = sb.override_plugin("beta", {"name": "beta2", "mcps": {"servers": {
            "b2-mcp": {"type": "remote", "url": "https://b2"}}}})
        cfg = _Cfg(sb.root, plugins={"beta": {"path": str(ov)}})
        w = load_plugin_wiring(cfg)
        assert "beta2" in w.plugin_names
        assert "beta" not in w.plugin_names
        assert any("manifest name 为准" in x for x in w.warnings)


class TestSkillLayers:
    """#135 AC：disabled 插件 skill 目录不挂载；path 覆盖 skill 目录以
    /plugin-skills/NN/ 挂载（经 skill_paths 线程验证）。"""

    def test_disabled_plugin_skills_not_mounted(self, sb):
        _mk_user_alpha(sb)
        got = discover_plugin_skill_paths(
            sb.root, user_home=sb.user_home, agents_home=sb.shared_home,
            plugin_cfg={"alpha": {"enabled": False}})
        assert got == ()
        cfg = _Cfg(sb.root, plugins={"alpha": {"enabled": False}})
        vpaths = [layer.virtual_path for layer in discover_skill_layers(cfg)]
        assert not any(v.startswith("/plugin-skills/") for v in vpaths)

    def test_path_override_skills_mounted(self, sb):
        ov = sb.override_plugin("sk", {"name": "sk", "skills": ["skills"]})
        sb.write_skill(ov / "skills", "sk-skill")
        cfg = _Cfg(sb.root, plugins={"sk": {"path": str(ov)}})
        got = discover_plugin_skill_paths(
            sb.root, user_home=sb.user_home, agents_home=sb.shared_home,
            plugin_cfg=cfg.plugins)
        assert [str(x) for x in got] == [str((ov / "skills").resolve())]
        layers = {layer.virtual_path: layer.fs_path for layer in discover_skill_layers(cfg)}
        assert layers["/plugin-skills/01/"] == (ov / "skills").resolve()
        assert "/plugin-skills/01/" in [layer.virtual_path for layer in discover_skill_layers(cfg)]
