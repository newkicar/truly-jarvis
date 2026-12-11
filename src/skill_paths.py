"""Skill 目录发现：共享 ~/.agents + 用户全局 ~/.jarvis + 项目（三层模型，对齐 opencode/codex）。"""
from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

from src.config import Config
from src.plugins import discover_plugin_skill_paths
from src.project_paths import agents_home, install_root, user_home

USER_SKILLS_VPATH = "/skills/"
SHARED_SKILLS_VPATH = "/shared-skills/"
PLUGIN_SKILLS_VPATH = "/plugin-skills/"


@dataclass(frozen=True)
class SkillLayer:
    virtual_path: str
    fs_path: Path


def _copy_if_missing(src: str, dst: str) -> None:
    """仅当目标文件不存在时才拷贝（保留用户已编辑的 skill 内容）。"""
    if not Path(dst).exists():
        shutil.copy2(src, dst)


def seed_builtin_skills() -> None:
    """将安装包内置 skill 拷贝到 ~/.jarvis/skills（非破坏性合并：缺失才补，绝不覆盖同名文件）。

    2026-10-25 修复：旧实现 shutil.copytree(dirs_exist_ok=True) 语义为"源覆盖目标"，
    每次启动 ensure_user_home 都会把用户编辑过的同名 SKILL.md 刷回内置版；
    现用 copy_function=_copy_if_missing 改为缺才补。
    """
    builtin_skills = install_root() / "skills"
    user_skills = user_home() / "skills"
    user_skills.mkdir(parents=True, exist_ok=True)

    if builtin_skills.is_dir():
        for child in builtin_skills.iterdir():
            if child.is_dir() and not child.name.startswith(".") and not child.name.startswith("__"):
                target = user_skills / child.name
                shutil.copytree(child, target, dirs_exist_ok=True, copy_function=_copy_if_missing)


def discover_skill_layers(config: Config) -> tuple[SkillLayer, ...]:
    """返回 skill 层（低→高优先级）。三层：共享 SHARED（~/.agents/skills，只读挂载）
    → 全局 USER（~/.jarvis/skills）→ 项目 PROJECT（.jarvis/skills 等）。同名 skill 时后层覆盖前层。

    issue-12：共享层最低优先级；仅目录存在时挂载（只读语义，绝不 mkdir）；
    getattr(config, "share_agent_skills", True) 为 False 时不挂共享层。
    issue-133：插件 skill 层（shared < plugin < user 全局 < project）：每个插件
    skill 目录编号挂载 /plugin-skills/NN/ 虚拟路径；显式安装，不受
    share_agent_skills 门控（ADR 记一笔，#138）。只读挂载，绝不 mkdir；无插件时零差异。
    #135：jarvis.json plugins 段透传（per-plugin enabled / path 覆盖，config 层最高优先），缺失 = 零 diff。
    #139：全链路零缓存（env 读取 + rglob 重扫每次全量）：skill 增/改/删（含插件层）免重启可见；MCP 工具/子代理不在此热路径，保持重启生效（tests/test_skills_hot_reload.py）。
    """
    layers: list[SkillLayer] = []

    # issue-12: 共享 agent skill 层（最低优先级，只读挂载：仅目录存在时挂，绝不 mkdir；
    # share_agent_skills=False 时不挂。getattr 带特性默认 True：duck-typed 最小 config
    # （TUI 测试 / 部分装配路径不经过 load_config）无该属性时不炸、按默认挂共享层）
    if getattr(config, "share_agent_skills", True):
        shared = agents_home() / "skills"
        if shared.is_dir():
            layers.append(SkillLayer(SHARED_SKILLS_VPATH, shared.resolve()))

    # issue-133: 插件 skill 层——三层插件根（shared < project < user）的 manifest
    # skills 条目合并去重后逐目录编号挂载；无插件 = 空迭代，零差异。
    # issue-135: 送 jarvis.json plugins 段（per-plugin enabled / path 覆盖；缺失 = 零 diff）
    plugin_cfg = getattr(config, "plugins", None)
    for idx, plugin_dir in enumerate(
        discover_plugin_skill_paths(config.project_root, plugin_cfg=plugin_cfg), start=1
    ):
        layers.append(SkillLayer(f"{PLUGIN_SKILLS_VPATH}{idx:02d}/", plugin_dir.resolve()))

    user_skills = user_home() / "skills"
    user_skills.mkdir(parents=True, exist_ok=True)
    layers.append(SkillLayer(USER_SKILLS_VPATH, user_skills.resolve()))

    root = config.project_root
    seen: set[Path] = set()
    for raw in config.skills:
        fs_path = raw.resolve() if raw.is_absolute() else (root / raw).resolve()
        if not fs_path.is_dir() or fs_path in seen:
            continue
        seen.add(fs_path)
        try:
            rel = fs_path.relative_to(root).as_posix().strip("/")
        except ValueError:
            continue
        vpath = f"/workspace/{rel}/" if rel else "/workspace/"
        layers.append(SkillLayer(vpath, fs_path))

    return tuple(layers)


def skill_virtual_sources(config: Config) -> list[str]:
    """deepagents skills= 虚拟路径列表。"""
    return list(dict.fromkeys(layer.virtual_path for layer in discover_skill_layers(config)))


def skill_backend_routes(config: Config) -> dict[str, Path]:
    """所有 skill 层都单独挂 virtual_mode=True FilesystemBackend（含 /workspace/ 前缀的项目层）。

    项目 skill 层不能靠 unrestricted 的 workspace 默认后端（virtual_mode=False）：
    它返回真实绝对路径，CompositeBackend 对 ls 结果重新前缀化（route_prefix 直接
    拼接 entry_path、丢分隔符）会产出 workspace 后接绝对盘符路径的坏路径，使
    deepagents 的 skill 发现 download 失败（OSError EINVAL）并中断整轮。故项目层
    也用独立虚拟后端挂到自身路由键下（前缀长度倒序，/workspace/skills/ 优先于 /workspace/）。
    """
    routes: dict[str, Path] = {}
    for layer in discover_skill_layers(config):
        routes[layer.virtual_path] = layer.fs_path
    return routes