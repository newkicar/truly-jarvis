"""skills 热加载测试（#139）。

Seam：
- src.skill_discovery.discover_skill_catalog：纯函数，每次调用全量重扫（rglob）、
  零缓存——skill 增/改/删（含插件 skill 层）免重启可见；
- src.tui.JarvisApp._skills_catalog（tui-ux9）：逐键重扫、无实例缓存，
  config=None → None（功能关闭、不崩）；
- 负向断言：MCP 工具（src.mcps.load_mcp_tools）与子代理
  （src.config_agents.build_config_subagents）不在 skills 热路径上，保持重启生效
  （#139 明确不扩展热加载范围；ADR-0025 残余风险已注明）。

纪律：禁用 tmp_path / tempfile.mkdtemp（WinError 5 中毒史）；自建目录落
.scratch/skills-hot-reload-test-tmp/<uuid12>，每条测试用后即清（gitignore 覆盖）；
JARVIS_HOME / AGENTS_HOME monkeypatch 隔离进沙盒。
"""
from __future__ import annotations

import ast
import json
import os
import shutil
import uuid
from pathlib import Path

import pytest

from src.config import Config
from src.skill_discovery import build_skill_use_message, discover_skill_catalog

_SCRATCH_BASE = Path(os.getcwd()) / ".scratch" / "skills-hot-reload-test-tmp"


class _Sandbox:
    """三层隔离目录：project_root（.jarvis/skills + skills/）+ user_home（skills/ +
    plugins/，JARVIS_HOME 等价）+ shared_home（plugins/，AGENTS_HOME 等价；
    skills/ 按需创建——仅目录存在才挂载共享 skill 层）。"""

    def __init__(self) -> None:
        self.base = _SCRATCH_BASE / uuid.uuid4().hex[:12]
        self.project_root = self.base / "project_root"
        self.user_home = self.base / "user_home"
        self.shared_home = self.base / "shared_home"
        os.makedirs(self.project_root / ".jarvis" / "skills")
        os.makedirs(self.project_root / "skills")
        os.makedirs(self.user_home / "skills")
        os.makedirs(self.user_home / "plugins")
        os.makedirs(self.shared_home / "plugins")

    def write_skill(self, root: Path, skill: str, desc: str = "d", body: str | None = None) -> Path:
        d = root / skill
        os.makedirs(d, exist_ok=True)
        (d / "SKILL.md").write_text(
            f"---\nname: {skill}\ndescription: {desc}\n---\n\n{body or f'# {skill}'}\n",
            encoding="utf-8",
        )
        return d

    def write_plugin(self, plugin: str = "demo", skills: tuple[str, ...] = ("skills",)) -> Path:
        pdir = self.user_home / "plugins" / plugin
        os.makedirs(pdir / ".jarvis-plugin", exist_ok=True)
        (pdir / ".jarvis-plugin" / "plugin.json").write_text(
            json.dumps({"name": plugin, "skills": list(skills)}, ensure_ascii=False),
            encoding="utf-8",
        )
        return pdir

    def cleanup(self) -> None:
        shutil.rmtree(self.base, ignore_errors=True)


@pytest.fixture()
def sb(monkeypatch):
    box = _Sandbox()
    monkeypatch.setenv("JARVIS_HOME", str(box.user_home))
    monkeypatch.setenv("AGENTS_HOME", str(box.shared_home))
    yield box
    box.cleanup()


def _cfg(sb: _Sandbox, plugins: dict | None = None) -> Config:
    return Config(
        project_root=sb.project_root,
        base_url="http://x",
        api_key="k",
        model_id="m",
        tavily_key="t",
        vault_path=sb.project_root / "vault",
        memory_dir=sb.project_root / "memory",
        checkpoint_db=sb.project_root / "cp.sqlite",
        schedules_dir=sb.project_root / "schedules",
        skills=(sb.project_root / "skills",),
        mcps={},
        permissions={},
        hooks={},
        agents={},
        rag_ollama_base_url="http://localhost:11434",
        rag_embed_model="embed",
        execution_max_steps=200,
        tui={},
        plugins=plugins if plugins is not None else {},
    )


def _catalog(cfg: Config) -> dict:
    return {s.name: s for s in discover_skill_catalog(cfg)}


class TestUserLayerHot:
    """用户全局层（~/.jarvis/skills）：增/改/删免重启可见，同一 Config 对象全程不重加载。"""

    def test_user_skill_add_modify_delete(self, sb):
        cfg = _cfg(sb)
        assert "user-skill" not in _catalog(cfg)
        sb.write_skill(sb.user_home / "skills", "user-skill", "v1 desc")
        assert "user-skill" in _catalog(cfg)
        sb.write_skill(sb.user_home / "skills", "user-skill", "v2 desc")
        assert "v2 desc" in _catalog(cfg)["user-skill"].description
        shutil.rmtree(sb.user_home / "skills" / "user-skill")
        assert "user-skill" not in _catalog(cfg)

    def test_use_message_reads_modified_skill_without_reload(self, sb):
        """/use 投递链路（build_skill_use_message）同为热路径：改 SKILL.md 即现新内容。"""
        cfg = _cfg(sb)
        sb.write_skill(sb.user_home / "skills", "hot-skill", body="step one")
        msg = build_skill_use_message(cfg, "hot-skill")
        assert msg and "step one" in msg
        sb.write_skill(sb.user_home / "skills", "hot-skill", body="step two")
        msg = build_skill_use_message(cfg, "hot-skill")
        assert msg and "step two" in msg


class TestSharedLayerHot:
    """共享层（~/.agents/skills）：仅目录存在时挂载（只读语义），增/删免重启可见。"""

    def test_shared_skill_layer_hot(self, sb):
        cfg = _cfg(sb)
        assert not (sb.shared_home / "skills").exists()
        assert "shared-skill" not in _catalog(cfg)
        sb.write_skill(sb.shared_home / "skills", "shared-skill", "shared v1")
        cat = _catalog(cfg)
        assert "shared-skill" in cat
        assert cat["shared-skill"].layer == "/shared-skills/"
        shutil.rmtree(sb.shared_home / "skills")
        assert "shared-skill" not in _catalog(cfg)


class TestProjectLayerHot:
    """项目层（config.skills → /workspace/ 前缀）：增/改/删免重启可见。"""

    def test_project_skill_add_modify_delete(self, sb):
        cfg = _cfg(sb)
        assert "proj-skill" not in _catalog(cfg)
        sb.write_skill(sb.project_root / "skills", "proj-skill", "proj v1")
        cat = _catalog(cfg)
        assert "proj-skill" in cat
        assert cat["proj-skill"].layer == "/workspace/skills/"
        sb.write_skill(sb.project_root / "skills", "proj-skill", "proj v2")
        assert "proj v2" in _catalog(cfg)["proj-skill"].description
        shutil.rmtree(sb.project_root / "skills" / "proj-skill")
        assert "proj-skill" not in _catalog(cfg)


class TestPluginLayerHot:
    """插件 skill 层（/plugin-skills/NN/）：manifest 下 skill 目录增/改/删与
    jarvis.json plugins 段 enabled 切换，全部免重启可见（#133 插件层 + #135 段透传）。"""

    def test_plugin_skill_add_modify_delete(self, sb):
        cfg = _cfg(sb)
        assert "beta" not in _catalog(cfg)
        sb.write_plugin()
        sb.write_skill(sb.user_home / "plugins" / "demo" / "skills", "beta", "beta v1")
        cat = _catalog(cfg)
        assert "beta" in cat
        assert cat["beta"].layer == "/plugin-skills/01/"
        assert "beta v1" in cat["beta"].description
        sb.write_skill(sb.user_home / "plugins" / "demo" / "skills", "beta", "beta v2")
        assert "beta v2" in _catalog(cfg)["beta"].description
        shutil.rmtree(sb.user_home / "plugins" / "demo" / "skills" / "beta")
        sb.write_skill(sb.user_home / "plugins" / "demo" / "skills", "gamma", "gamma v1")
        cat = _catalog(cfg)
        assert "beta" not in cat and "gamma" in cat

    def test_plugin_disabled_by_plugins_section(self, sb):
        sb.write_plugin()
        sb.write_skill(sb.user_home / "plugins" / "demo" / "skills", "beta", "beta v1")
        cfg = _cfg(sb)
        assert "beta" in _catalog(cfg)
        cfg.plugins["demo"] = {"enabled": False}  # #135：config 层段 live 变更（最高优先）
        assert "beta" not in _catalog(cfg)


class TestTuiSkillsCatalog:
    """TUI 层（tui-ux9）：_skills_catalog 逐键重扫、无实例缓存。"""

    def test_no_instance_cache_across_fs_change(self, sb):
        from src.tui import JarvisApp
        cfg = _cfg(sb)
        app = object.__new__(JarvisApp)
        app.config = cfg
        names = [s.name for s in JarvisApp._skills_catalog(app)]
        assert "hot-skill" not in names
        sb.write_skill(sb.user_home / "skills", "hot-skill")
        assert "hot-skill" in [s.name for s in JarvisApp._skills_catalog(app)]
        shutil.rmtree(sb.user_home / "skills" / "hot-skill")
        assert "hot-skill" not in [s.name for s in JarvisApp._skills_catalog(app)]

    def test_config_none_returns_none(self, sb):
        from src.tui import JarvisApp
        app = object.__new__(JarvisApp)
        app.config = None
        assert JarvisApp._skills_catalog(app) is None


class TestMcpAgentsStayRestartScoped:
    """#139 边界：MCP 工具 / 子代理保持重启生效，skills 热路径不触碰其 loader。"""

    def test_hot_path_never_invokes_mcp_or_subagent_loaders(self, sb, monkeypatch):
        calls: list[str] = []

        def tripwire(seam: str):
            def _raise(*_args, **_kwargs):
                calls.append(seam)
                raise AssertionError(f"skills 热路径触碰了仅重启生效的 seam: {seam}")

            return _raise

        monkeypatch.setattr("src.mcps.load_mcp_tools", tripwire("load_mcp_tools"))
        monkeypatch.setattr("src.config_agents.build_config_subagents", tripwire("build_config_subagents"))
        cfg = _cfg(sb)
        sb.write_skill(sb.user_home / "skills", "hot-skill")
        assert "hot-skill" in _catalog(cfg)
        from src.tui import JarvisApp
        app = object.__new__(JarvisApp)
        app.config = cfg
        assert "hot-skill" in [s.name for s in JarvisApp._skills_catalog(app)]
        assert calls == []

    def test_skill_discovery_chain_has_no_mcp_subagent_imports(self):
        """静态 seam：热链路纯函数层（skill_discovery + skill_paths）零直接 import
        src.mcps / src.config_agents；未来若被接进热路径此测试立即红。"""
        base = Path(os.getcwd()) / "src"
        forbidden = {"mcps", "config_agents"}
        for fname in ("skill_discovery.py", "skill_paths.py"):
            tree = ast.parse((base / fname).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                mods: list[str] = []
                if isinstance(node, ast.Import):
                    mods.extend(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    mods.append(node.module or "")
                for mod in mods:
                    assert not (set(mod.split(".")) & forbidden), f"{fname} imported {mod}"
