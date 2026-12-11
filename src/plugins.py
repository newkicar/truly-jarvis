"""Javis 插件系统核心（#132）：三层发现 / manifest 加载（fail-soft）/ 载荷合并——纯函数。

设计决策 D1–D8 见 .scratch/javis-plugin/research.md。本模块零副作用：
- 绝不创建目录（shared 层只读挂载；无插件时行为零差异）；
- 不执行插件代码（manifest 纯数据，D6：载荷只能经 mcps / agents / skills 既有扩展点
  流入，HITL 审批 / vault 写保护 / YOLO 线程级 / 虚拟前缀拦截等代码层地板均不可绕过）；
- 不联网（marketplace 安装另由 #137 承担）。
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from src.config_agents import RESERVED_AGENT_NAMES
from src.project_paths import agents_home as _default_agents_home
from src.project_paths import user_home as _default_user_home

__all__ = [
    "PluginManifest",
    "PluginMenuRow",
    "PluginPayloads",
    "PluginRoot",
    "PluginWiring",
    "active_plugin_manifests",
    "discover_plugin_roots",
    "discover_plugin_skill_paths",
    "discovered_plugin_rows",
    "disabled_plugin_names",
    "filter_disabled_plugin_manifests",
    "load_config_plugin_manifests",
    "load_plugin_manifests",
    "load_plugin_wiring",
    "merged_plugin_payloads",
]

PLUGIN_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*$")
_MANIFEST_DIR = ".jarvis-plugin"
_MANIFEST_FILE = "plugin.json"
_KNOWN_KEYS = frozenset({"name", "mcps", "agents", "skills"})
# #135: config 层 = jarvis.json plugins.<name>.path 覆盖层（config > manifest，最高优先）
_LAYER_ORDER = ("shared", "project", "user", "config")


@dataclass(frozen=True)
class PluginRoot:
    """一层插件发现根：其下每个子目录 = 一个插件。"""

    path: Path
    layer: str


@dataclass(frozen=True)
class PluginManifest:
    """单个插件的 fail-soft 解析结果；未知键原样保留在 raw（D2）。"""

    name: str
    layer: str
    plugin_dir: Path
    manifest_path: Path
    mcps: dict = field(default_factory=dict)
    agents: dict = field(default_factory=dict)
    skills: tuple[Path, ...] = ()
    raw: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ManifestLoadResult:
    """加载结果：有效 manifest（shadow 消解后按低→高层排序）+ 全部 fail-soft 警告。"""

    manifests: tuple[PluginManifest, ...]
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class PluginPayloads:
    """合并后的插件载荷：mcps {"servers": {...}} / agents {name: spec} / skills 去重路径元组。"""

    mcps: dict
    agents: dict
    skills: tuple[Path, ...]
    warnings: tuple[str, ...]


def _layer_rank(layer: str) -> int:
    """层序：shared < project < user < config（低层在前）；未知层排最后。"""
    return _LAYER_ORDER.index(layer) if layer in _LAYER_ORDER else len(_LAYER_ORDER)


def discover_plugin_roots(
    project_root: Path,
    *,
    user_home: Path | None = None,
    agents_home: Path | None = None,
) -> tuple[PluginRoot, ...]:
    """按低→高层序发现插件根（D1：三层发现）。

    - shared: <agents_home>/plugins（默认 ~/.agents/plugins，只读挂载，最低优先）；
    - project: <project_root>/.jarvis/plugins；
    - user: <user_home>/plugins（默认 ~/.jarvis/plugins，最高优先）。

    只返回实际存在的目录，本次调用不创建任何目录（shared 层 mkdir 越权，零差异保证）。
    """
    shared_home = Path(agents_home) if agents_home is not None else _default_agents_home()
    global_home = Path(user_home) if user_home is not None else _default_user_home()
    candidates = (
        (shared_home / "plugins", "shared"),
        (Path(project_root) / ".jarvis" / "plugins", "project"),
        (global_home / "plugins", "user"),
    )
    return tuple(PluginRoot(path=p, layer=layer) for p, layer in candidates if p.is_dir())


def load_plugin_manifests(
    roots: Iterable[PluginRoot | Path],
) -> ManifestLoadResult:
    """按低→高层序遍历各根，加载并 fail-soft 解析每个插件的 manifest。

    单个插件任何问题（缺 manifest / 不可读 / 顶层非对象 / name 缺失或不合法 /
    段类型错误）都隔离告警，不影响其他插件（#134 安全地板 D6 的「坏插件隔离」项）。
    同名插件按层序 last-write-wins，被 shadow 者出警告。
    """
    warnings: list[str] = []
    loaded: list[PluginManifest] = []
    for root in roots:
        pr = root if isinstance(root, PluginRoot) else PluginRoot(path=Path(root), layer="project")
        if not pr.path.is_dir():
            continue
        for child in sorted(pr.path.iterdir()):
            if not child.is_dir() or child.name.startswith((".", "__")):
                continue
            manifest = _load_one_plugin(child, pr.layer, warnings)
            if manifest is not None:
                loaded.append(manifest)
    winners = _resolve_shadowing(loaded, warnings)
    return ManifestLoadResult(manifests=winners, warnings=tuple(warnings))


def _load_one_plugin(child: Path, layer: str, warnings: list[str]) -> PluginManifest | None:
    manifest_path = child / _MANIFEST_DIR / _MANIFEST_FILE
    if not manifest_path.is_file():
        warnings.append(f"插件「{child.name}」（{layer} 层）缺 manifest（{_MANIFEST_DIR}/{_MANIFEST_FILE}），已跳过")
        return None
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        warnings.append(f"插件「{child.name}」（{layer} 层）manifest 不可读（{exc}），已跳过")
        return None
    if not isinstance(raw, dict):
        warnings.append(f"插件「{child.name}」（{layer} 层）manifest 顶层应为对象，实际为 {type(raw).__name__}，已跳过")
        return None
    name = raw.get("name")
    if not isinstance(name, str) or not PLUGIN_NAME_RE.fullmatch(name):
        warnings.append(f"插件「{child.name}」（{layer} 层）name 缺失或不合法（须匹配 {PLUGIN_NAME_RE.pattern}），已跳过")
        return None
    for key in raw:
        if key not in _KNOWN_KEYS:
            warnings.append(f"插件「{name}」（{layer} 层）manifest 未知键 {key!r}，已忽略")
    return PluginManifest(
        name=name,
        layer=layer,
        plugin_dir=child,
        manifest_path=manifest_path,
        mcps=_parse_mcps_section(raw.get("mcps"), name, layer, warnings),
        agents=_parse_agents_section(raw.get("agents"), name, layer, warnings),
        skills=_parse_skills_section(raw.get("skills"), child, name, layer, warnings),
        raw=raw,
    )


def _parse_mcps_section(value: object, pname: str, layer: str, warnings: list[str]) -> dict:
    """解析 mcps 段 → {"servers": {...}}；非对象 server 条目逐条剔除（D6：MCP 限 local-stdio/remote）。"""
    if value is None:
        return {"servers": {}}
    if not isinstance(value, dict):
        warnings.append(f"插件「{pname}」（{layer} 层）mcps 段应为对象，已忽略")
        return {"servers": {}}
    servers_raw = value.get("servers")
    if servers_raw is None:
        return {"servers": {}}
    if not isinstance(servers_raw, dict):
        warnings.append(f"插件「{pname}」（{layer} 层）mcps.servers 应为对象，已忽略")
        return {"servers": {}}
    servers: dict = {}
    for sname, entry in servers_raw.items():
        if isinstance(entry, dict):
            servers[sname] = entry
        else:
            warnings.append(f"插件「{pname}」（{layer} 层）MCP server「{sname}」配置应为对象，已剔除")
    return {"servers": servers}


def _parse_agents_section(value: object, pname: str, layer: str, warnings: list[str]) -> dict:
    """解析 agents 段 → {name: spec}；对象与数组两种写法都接受（数组项须有非空 name）。

    保留名不在解析层拦截，统一由 merged_plugin_payloads 按 D6 剔除。
    """
    if value is None:
        return {}
    out: dict = {}
    if isinstance(value, dict):
        for aname, spec in value.items():
            if isinstance(spec, dict):
                out[aname] = spec
            else:
                warnings.append(f"插件「{pname}」（{layer} 层）子代理 {aname!r} 定义应为对象，已剔除")
        return out
    if isinstance(value, list):
        for idx, item in enumerate(value):
            if not isinstance(item, dict):
                warnings.append(f"插件「{pname}」（{layer} 层）agents 数组第 {idx} 项应为对象，已跳过")
                continue
            aname = item.get("name")
            if not isinstance(aname, str) or not aname:
                warnings.append(f"插件「{pname}」（{layer} 层）agents 数组第 {idx} 项缺 name，已跳过")
                continue
            out[aname] = item
        return out
    warnings.append(f"插件「{pname}」（{layer} 层）agents 段应为对象或数组，已忽略")
    return {}


def _parse_skills_section(
    value: object, plugin_dir: Path, pname: str, layer: str, warnings: list[str]
) -> tuple[Path, ...]:
    """解析 skills 段 → 解析后路径元组；相对路径相对插件根目录，目录不存在即剔除（fail-soft 隔离）。"""
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        warnings.append(f"插件「{pname}」（{layer} 层）skills 段应为字符串数组，已忽略")
        return ()
    skills: list[Path] = []
    for entry in value:
        target = Path(entry)
        resolved = target if target.is_absolute() else plugin_dir / target
        if resolved.is_dir():
            skills.append(resolved)
        else:
            warnings.append(f"插件「{pname}」（{layer} 层）skills 条目 {entry!r} 不存在（{resolved}），已忽略")
    return tuple(skills)


def _resolve_shadowing(loaded: list[PluginManifest], warnings: list[str]) -> tuple[PluginManifest, ...]:
    by_name: dict[str, PluginManifest] = {}
    for manifest in loaded:
        previous = by_name.get(manifest.name)
        if previous is not None:
            warnings.append(f"插件「{manifest.name}」：{manifest.layer} 层 shadow {previous.layer} 层同名插件，低层已忽略")
        by_name[manifest.name] = manifest
    return tuple(sorted(by_name.values(), key=lambda m: _layer_rank(m.layer)))


def _merge_mcps(
    ordered: tuple[PluginManifest, ...], config_mcps: dict | None, warnings: list[str]
) -> dict:
    """mcps 合并：插件低→高 update；jarvis.json config 最后应用，同名 config 胜出（出警告）。"""
    servers: dict = {}
    for manifest in ordered:
        servers.update(manifest.mcps.get("servers", {}))
    cfg_servers = config_mcps.get("servers") if isinstance(config_mcps, dict) else None
    if not isinstance(cfg_servers, dict):
        cfg_servers = {}
    for name, entry in cfg_servers.items():
        if name in servers:
            warnings.append(f"jarvis.json 同名 MCP server「{name}」胜出，插件版本已忽略")
        servers[name] = entry
    return {"servers": servers}


def _merge_agents(
    ordered: tuple[PluginManifest, ...], config_agents: dict | None, warnings: list[str]
) -> dict:
    """agents 合并：保留名剔除（D6 地板）；跨插件同名高层胜；jarvis.json config 同名胜出。"""
    agents: dict = {}
    for manifest in ordered:
        for aname, spec in manifest.agents.items():
            if aname in RESERVED_AGENT_NAMES:
                warnings.append(f"插件「{manifest.name}」子代理 {aname!r} 与内置保留名冲突，已剔除（D6：保留名不可覆盖）")
                continue
            if aname in agents:
                warnings.append(f"子代理 {aname!r}：{manifest.layer} 层插件「{manifest.name}」版本覆盖先层版本")
            agents[aname] = spec
    if config_agents:
        for aname, spec in config_agents.items():
            if aname in agents:
                warnings.append(f"jarvis.json 同名子代理 {aname!r} 胜出，插件版本已忽略")
            agents[aname] = spec
    return agents


def _dedup_skills(ordered: tuple[PluginManifest, ...]) -> tuple[Path, ...]:
    """skills 去重：同一路径（大小写/规范化不敏感）只保留首个（低层优先）。"""
    seen: set[str] = set()
    skills: list[Path] = []
    for manifest in ordered:
        for path in manifest.skills:
            key = os.path.normcase(os.path.normpath(str(path)))
            if key not in seen:
                seen.add(key)
                skills.append(path)
    return tuple(skills)


def merged_plugin_payloads(
    manifests: Iterable[PluginManifest],
    *,
    config_mcps: dict | None = None,
    config_agents: dict | None = None,
) -> PluginPayloads:
    """把有效 manifest 合并为插件载荷（D2/D3：mcps/agents 仅追加，P0 不新增工具/中间件/prompt）。

    - mcps：插件按低→高层序依次 update（高层自然 shadow 低层）；jarvis.json 的
      config_mcps 最后应用，同名时 config 胜出（出警告）；
    - agents：保留名直接剔除（D6 地板）；跨插件同名高层胜（出警告）；
      jarvis.json 的 config_agents 同名胜出（出警告）；
    - skills：同一路径去重（大小写不敏感），保持低→高层序。
    """
    warnings: list[str] = []
    ordered = tuple(sorted(list(manifests), key=lambda m: _layer_rank(m.layer)))
    return PluginPayloads(
        mcps=_merge_mcps(ordered, config_mcps, warnings),
        agents=_merge_agents(ordered, config_agents, warnings),
        skills=_dedup_skills(ordered),
        warnings=tuple(warnings),
    )


def disabled_plugin_names(plugin_cfg: dict | None) -> tuple[str, ...]:
    """config plugins 段（jarvis.json 顶层，#135）中显式 disabled 的插件名（enabled 假值）。

    条目语义：{"enabled": false} / 显式假值（False/0/""）= 禁用；缺键或缺 enabled = 启用。
    非 dict 条目不视为禁用（由 load_config_plugin_manifests 逐条告警）。
    """
    if not isinstance(plugin_cfg, dict):
        return ()
    disabled: list[str] = []
    for key, entry in plugin_cfg.items():
        if isinstance(entry, dict) and not entry.get("enabled", True):
            disabled.append(key)
    return tuple(disabled)


def load_config_plugin_manifests(
    plugin_cfg: dict | None,
    *,
    project_root: Path,
) -> tuple[tuple[PluginManifest, ...], tuple[str, ...]]:
    """config plugins.<name>.path 覆盖逐条加载（layer=config 最高优先，#135 D4）。

    - path 相对条目以 project_root 为基准解析、绝对条目原样（jarvis.json 路径语义一致）；
    - 条目非对象 / path 非非空字符串 / 目标目录不存在 → 逐条 warning 跳过（fail-soft，
      单条坏配置不影响其他条目与主流程）；
    - 条目 enabled=false 时不加载（「disabled 优先」：载荷统一由
      filter_disabled_plugin_manifests 剔除，path 覆盖不再生效，零告警）；
    - 目录内 manifest name 与 config 键不同 → 告警，以 manifest name 为身份（D1）；
    - 条目内未知键保留忽略（零破坏）。
    返回 (有效 manifest 元组, 警告元组)。
    """
    warnings: list[str] = []
    loaded: list[PluginManifest] = []
    if not isinstance(plugin_cfg, dict):
        return (), ()
    for key, entry in plugin_cfg.items():
        if not isinstance(entry, dict):
            warnings.append(f"jarvis.json plugins 段条目 {key!r} 应为对象，已忽略")
            continue
        if not entry.get("enabled", True):
            continue
        path_raw = entry.get("path")
        if path_raw is None:
            continue
        if not isinstance(path_raw, str) or not path_raw:
            warnings.append(f"jarvis.json plugins 段 {key!r} 的 path 应为非空字符串，条目已忽略")
            continue
        target = Path(path_raw)
        target = target if target.is_absolute() else Path(project_root) / target
        if not target.is_dir():
            warnings.append(f"jarvis.json plugins 段 {key!r} 的 path {path_raw!r} 目录不存在，已跳过")
            continue
        manifest = _load_one_plugin(target, "config", warnings)
        if manifest is None:
            continue
        if manifest.name != key:
            warnings.append(
                f"jarvis.json plugins 段键 {key!r} 与目录内 manifest name {manifest.name!r} 不一致，以 manifest name 为准（D1）"
            )
        loaded.append(manifest)
    return tuple(loaded), tuple(warnings)


def filter_disabled_plugin_manifests(
    manifests: tuple[PluginManifest, ...],
    disabled: tuple[str, ...],
) -> tuple[tuple[PluginManifest, ...], tuple[str, ...]]:
    """从生效 manifest 集合剔除 config 禁用（enabled=false）的插件（#135）。

    返回 (剩余 manifest, 通知文案)：每剔除一个插件出一条「已禁用」通知（disabled 匹配
    不到任何插件时零通知 = 零 diff 保证）；被剔除插件的 mcps/agents/skills 载荷不进入合并结果。
    """
    disabled_set = set(disabled)
    kept = tuple(m for m in manifests if m.name not in disabled_set)
    notices = tuple(
        f"插件「{m.name}」已在 jarvis.json 禁用（plugins.{m.name}.enabled=false），其载荷已剔除"
        for m in manifests
        if m.name in disabled_set
    )
    return kept, notices


@dataclass(frozen=True)
class PluginWiring:
    """启动接线结果（#133）：合并载荷 + 全部 fail-soft 警告 + 有效插件名。

    - mcps / agents 是「config 胜出」合并结果（jarvis.json 同名优先，保留名已剔除）；
      未安装插件时分别等价于 config 自身载荷（零 diff 保证，#133 AC#2）；
    - skills 为插件 skill 目录元组（合并去重，层序 shared < project < user < config）；
      #135：config plugins 段 path 覆盖 = config 层（最高优先），enabled=false 插件已剔除。
    """

    mcps: dict
    agents: dict
    skills: tuple[Path, ...]
    warnings: tuple[str, ...]
    plugin_names: tuple[str, ...]


def discover_plugin_skill_paths(
    project_root: Path,
    *,
    user_home: Path | None = None,
    agents_home: Path | None = None,
    plugin_cfg: dict | None = None,
) -> tuple[Path, ...]:
    """插件 skill 目录（#133/#135）：三层插件根 + config path 覆盖 → manifest skills 条目 → 合并去重（低→高层序）。

    plugin_cfg（jarvis.json 顶层 plugins 段，#135）：enabled=false 剔除载荷，
    path 覆盖按 config 层（最高优先）加载，未知键保留不 fail。
    供 skill_paths.discover_skill_layers 挂插件 skill 层消费；只读、绝不建目录
    （无插件 = 空元组，skill 层与现状零 diff）。
    """
    if not isinstance(plugin_cfg, dict):
        plugin_cfg = {}
    roots = discover_plugin_roots(project_root, user_home=user_home, agents_home=agents_home)
    result = load_plugin_manifests(roots)
    cfg_manifests, _ = load_config_plugin_manifests(plugin_cfg, project_root=Path(project_root))
    shadowed = _resolve_shadowing(tuple(result.manifests) + cfg_manifests, [])
    kept, _ = filter_disabled_plugin_manifests(shadowed, disabled_plugin_names(plugin_cfg))
    return merged_plugin_payloads(kept).skills


def active_plugin_manifests(
    config: object,
    *,
    user_home: Path | None = None,
    agents_home: Path | None = None,
) -> tuple[tuple[PluginManifest, ...], tuple[str, ...]]:
    """(#136) 生效 manifest 集合 + 全部 fail-soft 警告（供 /plugins list / validate 报告）。

    与 load_plugin_wiring 同语义的纯函数重算：三层发现 + config path 覆盖 → shadow 消解
    → enabled=false 剔除，返回剔除后的 PluginManifest 元组（保留 layer/载荷字段）与完整
    警告（manifest 加载 + config 层 + shadow + 禁用通知）。只读重算、无共享状态。
    """
    project_root = Path(getattr(config, "project_root", ".")).expanduser()
    plugin_cfg = getattr(config, "plugins", None)
    if not isinstance(plugin_cfg, dict):
        plugin_cfg = {}
    roots = discover_plugin_roots(project_root, user_home=user_home, agents_home=agents_home)
    result = load_plugin_manifests(roots)
    cfg_manifests, cfg_warnings = load_config_plugin_manifests(plugin_cfg, project_root=project_root)
    shadow_warnings: list[str] = []
    shadowed = _resolve_shadowing(tuple(result.manifests) + cfg_manifests, shadow_warnings)
    kept, notices = filter_disabled_plugin_manifests(shadowed, disabled_plugin_names(plugin_cfg))
    return kept, tuple(result.warnings) + tuple(cfg_warnings) + tuple(shadow_warnings) + tuple(notices)


def load_plugin_wiring(
    config: object,
    *,
    user_home: Path | None = None,
    agents_home: Path | None = None,
) -> PluginWiring:
    """启动接线入口（#133/#135）：三层发现 + config path 覆盖 → fail-soft 加载 →
    config enabled=false 剔除 → 合并（config 同名胜出）。

    纯函数零副作用；main.py（MCP 载荷 + 警告打印）、agent.py（子代理合并）各自独立
    调用——只读重算，不共享状态。config 鸭子类型：仅用 project_root / mcps / agents /
    plugins（plugins 缺失或非 dict = 零 diff，#135 零破坏保证）。
    #136：核心计算抽至 active_plugin_manifests（/plugins 报告与其共用，零漂移）。
    """
    kept, load_warnings = active_plugin_manifests(
        config, user_home=user_home, agents_home=agents_home
    )
    payloads = merged_plugin_payloads(
        kept,
        config_mcps=getattr(config, "mcps", None),
        config_agents=getattr(config, "agents", None),
    )
    return PluginWiring(
        mcps=payloads.mcps,
        agents=payloads.agents,
        skills=payloads.skills,
        warnings=load_warnings + tuple(payloads.warnings),
        plugin_names=tuple(m.name for m in kept),
    )


@dataclass(frozen=True)
class PluginMenuRow:
    """「插件」菜单行（#142）：发现到的插件展示态（含坏 manifest 行 / shadow 行）。

    - ``layer`` ∈ shared/project/user/config（config = jarvis.json plugins 段 path 覆盖层）；
    - ``enabled`` 为终态启用态 = 不在 config 段 disabled_plugin_names 中（config > manifest）；
    - 坏 manifest 行（bad=True）与 shadow 行（shadowed=True）同样列出（fail-soft：菜单不崩）；
    - n_mcp/n_agents/n_skills = 该 manifest 声明的载荷计数（disabled 行仅列出、不参与合并）。
    """

    name: str
    layer: str
    enabled: bool
    bad: bool = False
    shadowed: bool = False
    warning: str | None = None
    n_mcp: int = 0
    n_agents: int = 0
    n_skills: int = 0


def _collect_root_discovery(
    project_root: Path,
    *,
    user_home: Path | None,
    agents_home: Path | None,
) -> tuple[list[PluginManifest], list[tuple[str, str, str]]]:
    """发现层（shared / 用户全局 / 项目）扫描：返回 (valid, bad_rows)。"""
    valid: list[PluginManifest] = []
    bad_rows: list[tuple[str, str, str]] = []
    for root in discover_plugin_roots(project_root, user_home=user_home, agents_home=agents_home):
        for child in sorted(root.path.iterdir()):
            if not child.is_dir() or child.name.startswith((".", "__")):
                continue
            probe: list[str] = []
            manifest = _load_one_plugin(child, root.layer, probe)
            if manifest is None:
                bad_rows.append((child.name, root.layer, probe[0] if probe else "manifest 不可用"))
            else:
                valid.append(manifest)
    return valid, bad_rows


def _collect_config_layer(
    plugin_cfg: dict,
    project_root: Path,
    disabled_set: set[str],
) -> tuple[list[PluginManifest], list[PluginManifest], list[tuple[str, str, str]]]:
    """config 层（jarvis.json plugins.<key> path 覆盖）扫描：返回 (valid, disabled_cfg, bad_rows)。"""
    valid: list[PluginManifest] = []
    disabled_cfg: list[PluginManifest] = []
    bad_rows: list[tuple[str, str, str]] = []
    for _key, entry in plugin_cfg.items():
        if not isinstance(entry, dict) or entry.get("path") is None:
            continue
        path_raw = entry.get("path")
        if not isinstance(path_raw, str) or not path_raw:
            continue
        target = Path(path_raw)
        target = target if target.is_absolute() else project_root / target
        if not target.is_dir():
            continue
        probe: list[str] = []
        manifest = _load_one_plugin(target, "config", probe)
        if manifest is None:
            bad_rows.append((target.name, "config", probe[0] if probe else "manifest 不可用"))
        elif _key not in disabled_set:
            valid.append(manifest)
        else:
            disabled_cfg.append(manifest)
    return valid, disabled_cfg, bad_rows


def _build_plugin_rows(
    valid: list[PluginManifest],
    disabled_cfg: list[PluginManifest],
    bad_rows: list[tuple[str, str, str]],
    disabled_set: set[str],
) -> tuple[PluginMenuRow, ...]:
    """由三类集合组装并排序 PluginMenuRow。"""
    winners = {m.name: m for m in _resolve_shadowing(valid, [])}
    rows: list[PluginMenuRow] = []
    for m in valid:
        winner = winners.get(m.name)
        shadowed = winner is not None and winner is not m
        rows.append(
            PluginMenuRow(
                name=m.name,
                layer=m.layer,
                enabled=m.name not in disabled_set,
                shadowed=shadowed,
                warning=(f"被 {winner.layer} 层同名插件 shadow，载荷未生效" if shadowed else None),
                n_mcp=len(m.mcps.get("servers", {})),
                n_agents=len(m.agents),
                n_skills=len(m.skills),
            )
        )
    for m in disabled_cfg:
        rows.append(
            PluginMenuRow(
                name=m.name,
                layer="config",
                enabled=False,
                n_mcp=len(m.mcps.get("servers", {})),
                n_agents=len(m.agents),
                n_skills=len(m.skills),
            )
        )
    for name, layer, warning in bad_rows:
        rows.append(PluginMenuRow(name=name, layer=layer, enabled=False, bad=True, warning=warning))
    rows.sort(key=lambda r: (_layer_rank(r.layer), r.name))
    return tuple(rows)


def discovered_plugin_rows(
    config: object,
    *,
    user_home: Path | None = None,
    agents_home: Path | None = None,
) -> tuple[PluginMenuRow, ...]:
    """GUI「插件」菜单三层发现全量列表（#142 数据层，与 /plugins 报告同源）。

    与 active_plugin_manifests 的差异：
    - 坏 manifest 目录出 ⚠ 行（bad=True，warning 携带首条告警）——fail-soft 不崩；
    - shadow 行保留在列表中（shadowed=True + warning 指认胜出层）；
    - config 层 path 覆盖逐条出行（目标目录不存在 → 跳过该行，不崩、零行）；
    - disabled（enabled=false）条目列出且 enabled=False。
    shadow 判定与运行时合并语义一致：disabled config path 条目不参与 shadow 消解
    （与 #135 load_config_plugin_manifests 的 disabled 跳过同源）。

    config 鸭子类型：project_root / plugins（缺失或非 dict = 零 diff）；
    返回按 (_layer_rank, name) 排序的元组。
    """
    project_root = Path(getattr(config, "project_root", ".")).expanduser()
    plugin_cfg = getattr(config, "plugins", None)
    if not isinstance(plugin_cfg, dict):
        plugin_cfg = {}
    disabled_set = set(disabled_plugin_names(plugin_cfg))

    valid, bad_rows = _collect_root_discovery(
        project_root, user_home=user_home, agents_home=agents_home
    )
    cfg_valid, disabled_cfg, cfg_bad = _collect_config_layer(
        plugin_cfg, project_root, disabled_set
    )
    valid.extend(cfg_valid)
    bad_rows.extend(cfg_bad)
    return _build_plugin_rows(valid, disabled_cfg, bad_rows, disabled_set)
