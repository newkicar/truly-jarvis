"""#136 /plugins 命令测试：list / validate / on / off（报告纯函数 + 项目级 jarvis.json 写回）。

Seam: src.commands.{plugins_list_report, plugins_validate_report, plugins_toggle_text,
plugins_command, dispatch_command /plugins 分支} + src.config.save_plugin_enabled（项目级
jarvis.json 读-改-写，条目内未知键与其余顶层键保留）+ src.plugins.active_plugin_manifests
（生效 manifest 集合 + 全部 fail-soft 警告，/plugins validate 与其共用、零漂移）。
纪律：禁用 tmp_path/mkdtemp；自建目录 .scratch/plugins-command-test-tmp/<uuid12> 用后即清
（gitignore 覆盖）；JARVIS_HOME/AGENTS_HOME 经 monkeypatch 隔离进沙盒，不碰真实用户主目录。
"""
from __future__ import annotations

import json
import os
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import pytest

import src.config
from src.commands import (
    dispatch_command,
    plugins_command,
    plugins_list_report,
    plugins_toggle_text,
    plugins_validate_report,
)
from src.config import save_plugin_enabled

_SCRATCH_BASE = Path(os.getcwd()) / ".scratch" / "plugins-command-test-tmp"


@dataclass(frozen=True)
class _Cfg:
    """最小 duck config：project_root + plugins 段（缺省 {} = 零 diff）。"""

    project_root: Path
    mcps: dict = field(default_factory=dict)
    agents: dict = field(default_factory=dict)
    skills: tuple = ()
    plugins: dict = field(default_factory=dict)


class _Sandbox:
    """三层隔离目录（同 test_plugin_config 习惯）。"""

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


def _mk_user_alpha(sb: _Sandbox) -> None:
    """user 层全载荷插件 alpha（1 MCP server + 1 子代理 + 1 skill 目录）。"""
    pp = sb.plugin_dir("user", "alpha")
    sb.write_skill(pp / "skills", "alpha-skill")
    sb.write_plugin("user", "alpha", {
        "name": "alpha",
        "mcps": {"servers": {"a-mcp": {"type": "local", "command": ["echo"]}}},
        "agents": {"alpha-tool": {"description": "d", "system_prompt": "p"}},
        "skills": ["skills"],
    })


class TestPluginsList:
    """AC：裸 /plugins = list；无插件 / 有插件 / 禁用段三态。"""

    def test_list_no_plugins(self, sb):
        cfg = _Cfg(sb.root)
        text = plugins_list_report(cfg)
        assert text.startswith("无生效插件（")
        assert "重启生效" in text

    def test_list_shows_effective_plugin_summary(self, sb):
        _mk_user_alpha(sb)
        cfg = _Cfg(sb.root)
        text = plugins_list_report(cfg)
        assert "生效插件（1）" in text
        line = next(ln for ln in text.splitlines() if "alpha" in ln and "层" in ln)
        assert "user 层" in line
        assert "MCP×1" in line
        assert "子代理×1" in line
        assert "skills×1" in line

    def test_list_shows_disabled_section(self, sb):
        _mk_user_alpha(sb)
        cfg = _Cfg(sb.root, plugins={"alpha": {"enabled": False}})
        text = plugins_list_report(cfg)
        assert "无生效插件（" in text
        assert "已禁用（jarvis.json plugins.<name>.enabled=false）: alpha" in text

    def test_command_defaults_to_list(self, sb):
        _mk_user_alpha(sb)
        cfg = _Cfg(sb.root)
        assert plugins_command(cfg, ["/plugins"]) == plugins_list_report(cfg)
        assert plugins_command(cfg, ["/plugins", "list"]) == plugins_list_report(cfg)


class TestPluginsValidate:
    """AC：validate = manifest fail-soft 校验结果（全部警告可见）。"""

    def test_validate_clean(self, sb):
        _mk_user_alpha(sb)
        cfg = _Cfg(sb.root)
        assert plugins_validate_report(cfg) == "manifest 校验通过（无 fail-soft 警告）"

    def test_validate_reports_failsoft_warnings(self, sb):
        pp = sb.plugin_dir("user", "bad")
        sb.write_plugin("user", "bad", {"name": "bad", "mcps": "oops",
                                         "agents": {"x": "not-a-dict"},
                                         "skills": "not-a-list"})
        (pp / ".jarvis-plugin" / "plugin.json").write_text("[1,2]", encoding="utf-8")
        # 坏 manifest 被跳过前再放一个好插件，验证「坏不影响好」
        _mk_user_alpha(sb)
        cfg = _Cfg(sb.root)
        text = plugins_validate_report(cfg)
        assert "条 fail-soft 警告（已隔离，不影响启动）" in text
        assert "manifest 顶层应为对象，实际为 list，已跳过" in text
        assert plugins_command(cfg, ["/plugins", "validate"]) == text


class TestPluginsToggle:
    """AC：on/off 写回项目级 jarvis.json plugins.<name>.enabled（重启生效，未知名 fail-soft）。"""

    def test_toggle_on_creates_project_jarvis_json(self, sb):
        _mk_user_alpha(sb)
        cfg = _Cfg(sb.root)
        text = plugins_toggle_text(cfg, "alpha", True)
        target = sb.project_root / "jarvis.json"
        assert target.is_file()
        data = json.loads(target.read_text(encoding="utf-8"))
        assert data["plugins"]["alpha"]["enabled"] is True
        assert "已启用插件 alpha" in text
        assert "plugins.alpha.enabled=true" in text
        assert "重启生效" in text
        assert str(target) in text

    def test_toggle_off_preserves_other_keys_and_unknown_entry_keys(self, sb):
        _mk_user_alpha(sb)
        target = sb.project_root / "jarvis.json"
        target.write_text(json.dumps({
            "model": {"base_url_env": "BASE_URL"},
            "plugins": {"alpha": {"enabled": True, "custom": 42}},
        }, ensure_ascii=False), encoding="utf-8")
        cfg = _Cfg(sb.root, plugins={"alpha": {"enabled": True, "custom": 42}})
        text = plugins_toggle_text(cfg, "alpha", False)
        data = json.loads(target.read_text(encoding="utf-8"))
        assert data["model"] == {"base_url_env": "BASE_URL"}
        assert data["plugins"]["alpha"] == {"enabled": False, "custom": 42}
        assert "已禁用插件 alpha" in text
        assert "（提示:" not in text  # alpha 在已发现清单，无提示

    def test_toggle_unknown_plugin_name_failsoft(self, sb):
        cfg = _Cfg(sb.root)
        text = plugins_toggle_text(cfg, "ghost", True)
        data = json.loads((sb.project_root / "jarvis.json").read_text(encoding="utf-8"))
        assert data["plugins"]["ghost"]["enabled"] is True
        assert "不在已发现插件清单" in text

    def test_toggle_invalid_existing_jarvis_json_fails_closed(self, sb):
        target = sb.project_root / "jarvis.json"
        target.write_text("[1, 2]", encoding="utf-8")
        cfg = _Cfg(sb.root)
        text = plugins_toggle_text(cfg, "alpha", True)
        assert text.startswith("写回失败")
        assert json.loads(target.read_text(encoding="utf-8")) == [1, 2]  # 未被覆盖

    def test_save_plugin_enabled_returns_target_and_creates_dirs(self, sb):
        _mk_user_alpha(sb)
        out = save_plugin_enabled(sb.project_root, "alpha", False)
        assert out == sb.project_root / "jarvis.json"
        assert out.is_file()


class TestPluginsCommandUsage:
    """AC：子命令分发与用法提示。"""

    def test_toggle_missing_name_shows_usage(self, sb):
        cfg = _Cfg(sb.root)
        assert plugins_command(cfg, ["/plugins", "on"]) == "用法: /plugins on <name> | /plugins off <name>"
        assert plugins_command(cfg, ["/plugins", "off"]) == "用法: /plugins on <name> | /plugins off <name>"

    def test_unknown_subcommand_shows_usage(self, sb):
        cfg = _Cfg(sb.root)
        assert plugins_command(cfg, ["/plugins", "bogus"]) == \
            "用法: /plugins [list | validate | on <name> | off <name> | install <name> [--approve]]"

    def test_dispatch_plugins_list_branch(self, sb, monkeypatch):
        """dispatch_command /plugins 分支：纯文本返回、新 thread/replay 均为 None。"""
        _mk_user_alpha(sb)
        cfg = _Cfg(sb.root)
        monkeypatch.setattr(src.config, "load_config", lambda *a, **k: cfg)
        text, new_tid, cp = dispatch_command(None, "t1", "/plugins")
        assert new_tid is None
        assert cp is None
        assert "生效插件（1）" in text
        text2, _, _ = dispatch_command(None, "t1", "/plugins bogus")
        assert text2.startswith("用法: /plugins [list")
