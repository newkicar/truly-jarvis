"""#137: marketplace——插件来源索引与纯文件安装（local / url / git，网络源 HITL）。

索引：{project_root}/.jarvis/plugins/marketplace.json（与 project 层插件根一致）。
三种源类型（对标 codex local/url/git-subdir，不做 npm）：
- local: 本地目录 copytree（相对路径以项目根为基准；现成目录原样拷贝；非网络、免审批）；
- url:  http(s) 归档（.tar.gz/.tgz/.zip）下载 + 安全解压（zip-slip 守卫 + 体积/文件数上限）；
- git:  git clone --depth 1（可选 ref / subdir），固定参数列表 subprocess、无 shell。

HITL 门复用 src.permissions.resolve_tool_action：jarvis.json 的 permissions 段可选键
"marketplace"（字符串或 {模式: 动作} 规则集，最后匹配胜出）；无键/形态坏 → 默认 "ask"
（不配置即审批，网络安装须 --approve 旗标）；allow 规则免旗标；deny 为地板（即使
--approve 也拒）。local 源不走门。agent 构建路径对该键零感知（build_permission_interrupts
只取 GATED_TOOLS 与 "*"）。

安装原子性：先装进系统临时 staging 目录，通过 manifest 校验（.jarvis-plugin/plugin.json
必须存在，fail-soft 中止——不建插件目录、不留死重）才 move 到
{project_root}/.jarvis/plugins/<name>；已存在拒覆盖；全程 finally 清理残片。
"""
from __future__ import annotations

import io
import json
import shutil
import stat
import subprocess
import tarfile
import tempfile
import urllib.parse
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from src.permissions import resolve_tool_action
from src.plugins import PLUGIN_NAME_RE

__all__ = [
    "InstallResult",
    "MarketplaceEntry",
    "install_marketplace_entry",
    "load_marketplace_index",
    "marketplace_index_path",
    "network_install_decision",
    "resolve_marketplace_entry",
]

_INDEX_FILE = "marketplace.json"
_MANIFEST_DIR = ".jarvis-plugin"
_MANIFEST_FILE = "plugin.json"
_NETWORK_TYPES = ("url", "git")
_MAX_TOTAL_BYTES = 512 * 1024 * 1024
_MAX_FILES = 20000
_FETCH_TIMEOUT = 120
_GIT_TIMEOUT = 300


@dataclass(frozen=True)
class MarketplaceEntry:
    """marketplace.json 的一条已校验条目（source 为原始 dict，含 type 与类型专属字段）。"""

    name: str
    source_type: str  # "local" | "url" | "git"
    source: dict
    raw: dict


@dataclass(frozen=True)
class InstallResult:
    """一次安装的结果；message 为用户可见的中文行。"""

    ok: bool
    plugin: str
    source_type: str
    destination: Path
    reason: str  # ok | destination-exists | source-missing | self-copy | approval-required | denied | fetch-failed | extract-failed | git-failed | invalid-source | manifest-missing | unknown
    message: str
    manifest_name: str | None
    manifest_warning: str


def marketplace_index_path(project_root: Path | str) -> Path:
    """project 层插件根下的 marketplace.json（文件可能不存在——正常状态）。"""
    return Path(project_root) / ".jarvis" / "plugins" / _INDEX_FILE


def load_marketplace_index(
    project_root: Path | str,
) -> tuple[tuple[MarketplaceEntry, ...], tuple[str, ...]]:
    """读取并逐条校验索引；fail-soft：坏 JSON/坏条目只告警、可用条目仍返回。

    索引文件缺失 → ((), ()) 无告警（正常状态，非坏数据）。重名首胜 + 告警。
    """
    path = marketplace_index_path(project_root)
    if not path.is_file():
        return (), ()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return (), (f"marketplace.json 损坏（{type(exc).__name__}），无可用条目",)
    if not isinstance(data, dict):
        return (), ("marketplace.json 顶层须为对象，无可用条目",)
    raw_plugins = data.get("plugins", [])
    if not isinstance(raw_plugins, list):
        return (), ("marketplace.json 的 plugins 须为列表，无可用条目",)

    entries: list[MarketplaceEntry] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for i, item in enumerate(raw_plugins, 1):
        entry, warning = _validate_entry(i, item, seen)
        if warning is not None:
            warnings.append(warning)
        else:
            seen.add(entry.name)
            entries.append(entry)
    return tuple(entries), tuple(warnings)


def _validate_entry(i: int, item: object, seen: set[str]) -> tuple[MarketplaceEntry | None, str | None]:
    """校验单条索引条目；成功 (entry, None)，失败/重名 (None, 告警文案)（重名首胜）。"""
    if not isinstance(item, dict):
        return None, f"marketplace.json 条目 #{i} 须为对象，已跳过"
    name = item.get("name")
    if not isinstance(name, str) or not PLUGIN_NAME_RE.fullmatch(name):
        return None, f"marketplace.json 条目 #{i} 缺 name 或名称不合规则（{name!r}），已跳过"
    source = item.get("source")
    if not isinstance(source, dict):
        return None, f"marketplace.json 条目 {name} 缺 source（对象），已跳过"
    stype = source.get("type")
    if stype not in ("local", "url", "git"):
        return None, f"marketplace.json 条目 {name} 源类型未知（{stype!r}），已跳过"
    problem = _validate_source(stype, source)
    if problem is not None:
        return None, f"marketplace.json 条目 {name} {problem}，已跳过"
    if name in seen:
        return None, f"marketplace.json 条目 {name} 重名，首胜"
    return MarketplaceEntry(name=name, source_type=stype, source=source, raw=item), None


def _validate_source(stype: str, source: dict) -> str | None:
    """类型专属字段校验；返回问题描述（None = 通过）。"""
    if stype == "local":
        p = source.get("path")
        if not isinstance(p, str) or not p.strip():
            return "缺 local path"
        return None
    url = source.get("url")
    if not isinstance(url, str) or not url.strip():
        return "缺 url"
    if urllib.parse.urlparse(url).scheme not in ("http", "https"):
        return "url 仅支持 http/https（file:// 等拒）"
    if stype == "url":
        lower = url.lower()
        if not (lower.endswith(".tar.gz") or lower.endswith(".tgz") or lower.endswith(".zip")):
            return "归档后缀须为 .tar.gz/.tgz/.zip"
    return None


def resolve_marketplace_entry(
    entries: tuple[MarketplaceEntry, ...], name: str,
) -> MarketplaceEntry | None:
    """按名称精确取条目；无 → None。"""
    for entry in entries:
        if entry.name == name:
            return entry
    return None


def network_install_decision(permissions: object, value: str) -> str:
    """网络源安装审批动作：permissions["marketplace"]（字符串或规则集）。

    无键/形态坏 → "ask"（不配置即审批）；deny 为地板；与工具规则同形状、最后匹配胜出。
    """
    rule = permissions.get("marketplace") if isinstance(permissions, dict) else None
    return resolve_tool_action(rule, value)


def install_marketplace_entry(
    project_root: Path | str,
    entry: MarketplaceEntry,
    *,
    approve: bool = False,
    permissions: dict | None = None,
    fetcher: Callable[[str], bytes] | None = None,
    git_runner: Callable[[str, Path, str | None], None] | None = None,
) -> InstallResult:
    """把一条 marketplace 条目纯文件安装到 project 层插件目录（原子 + fail-soft）。

    fetcher / git_runner 可注入测试替身；默认 urllib 下载（120s）与 git clone（300s）。
    """
    project_root = Path(project_root)
    dest = project_root / ".jarvis" / "plugins" / entry.name
    if dest.exists():
        return _fail(
            entry, dest, "destination-exists",
            f"插件目录已存在 {dest}（不覆盖）：先删除旧目录再 /plugins install {entry.name}",
        )

    if entry.source_type in _NETWORK_TYPES:
        url = str(entry.source.get("url", ""))
        action = network_install_decision(permissions, url)
        if action == "deny":
            return _fail(
                entry, dest, "denied",
                f"permissions.marketplace 已配 deny（{url}）：即使 --approve 也不执行",
            )
        if action == "ask" and not approve:
            return _fail(
                entry, dest, "approval-required",
                f"网络源需审批（{url}）：加 --approve 重跑 /plugins install {entry.name}，"
                f"或为 permissions.marketplace 配 allow 规则",
            )

    try:
        staging = Path(tempfile.mkdtemp(prefix="jarvis-mkt-"))
    except OSError as exc:
        # #255: 系统 Temp 不可写（PermissionError 等）→ 明确可操作错误，无半安装、异常不外泄；
        # 不做 fallback 目录 / 不降权限（验收契约：区分系统 Temp 故障与产品错误处理缺陷）。
        return _fail(
            entry, dest, "staging-unavailable",
            f"无法创建临时 staging 目录 Temp（{type(exc).__name__}: {exc}）："
            f"请检查系统 Temp 可写性；未产生部分安装",
        )
    try:
        if entry.source_type == "local":
            result = _install_local(project_root, entry, dest, staging)
        elif entry.source_type == "url":
            result = _install_url(entry, dest, staging, fetcher or _default_fetcher)
        else:
            result = _install_git(entry, dest, staging, git_runner or _default_git_runner)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return result


def _fail(entry: MarketplaceEntry, dest: Path, reason: str, message: str) -> InstallResult:
    return InstallResult(
        ok=False, plugin=entry.name, source_type=entry.source_type,
        destination=dest, reason=reason, message=message,
        manifest_name=None, manifest_warning="",
    )


def _install_local(
    project_root: Path, entry: MarketplaceEntry, dest: Path, staging: Path,
) -> InstallResult:
    raw = entry.source.get("path", "")
    s = Path(raw)
    if not s.is_absolute():
        s = project_root / raw
    try:
        s = s.resolve()
    except OSError as exc:
        return _fail(entry, dest, "source-missing", f"local 源路径不可用: {exc}")
    if not s.is_dir():
        return _fail(entry, dest, "source-missing", f"local 源不存在或不是目录: {s}")
    dest_r = dest.resolve()
    if s == dest_r or dest_r.is_relative_to(s):
        return _fail(entry, dest, "self-copy", f"local 源与安装目标构成拷贝环: {s}（拒）")
    root = staging / "src"
    try:
        shutil.copytree(s, root)
    except Exception as exc:
        return _fail(entry, dest, "extract-failed", f"local 源拷贝失败: {exc}")
    return _finish(entry, dest, root)


def _install_url(
    entry: MarketplaceEntry, dest: Path, staging: Path, fetcher,
) -> InstallResult:
    url = str(entry.source.get("url", ""))
    lower = url.lower()
    if lower.endswith((".tar.gz", ".tgz")):
        kind = "tar"
    elif lower.endswith(".zip"):
        kind = "zip"
    else:
        return _fail(entry, dest, "invalid-source", f"归档后缀不支持: {url}")
    try:
        data = fetcher(url)
    except Exception as exc:
        return _fail(entry, dest, "fetch-failed", f"下载失败: {type(exc).__name__}: {exc}")
    try:
        if kind == "tar":
            _extract_tar(data, staging)
        else:
            _extract_zip(data, staging)
    except ValueError as exc:
        return _fail(entry, dest, "extract-failed", str(exc))
    return _finish(entry, dest, _pick_root(staging))


def _install_git(
    entry: MarketplaceEntry, dest: Path, staging: Path, git_runner,
) -> InstallResult:
    url = str(entry.source.get("url", ""))
    subdir = entry.source.get("subdir")
    ref = entry.source.get("ref")
    if subdir is not None and not (isinstance(subdir, str) and subdir.strip()):
        return _fail(entry, dest, "invalid-source", f"git subdir 须为非空字符串: {subdir!r}")
    if ref is not None and not isinstance(ref, str):
        return _fail(entry, dest, "invalid-source", f"git ref 须为字符串: {ref!r}")
    sub_parts = [p for p in subdir.replace("\\", "/").split("/") if p] if subdir else []
    if ".." in sub_parts:
        return _fail(entry, dest, "invalid-source", f"git subdir 含不安全路径分量: {subdir!r}")
    try:
        git_runner(url, staging, ref)
    except Exception as exc:
        return _fail(entry, dest, "git-failed", f"git clone 失败: {type(exc).__name__}: {exc}")
    root = staging.joinpath(*sub_parts) if sub_parts else staging
    if not root.is_dir():
        return _fail(entry, dest, "git-failed", f"subdir 不存在: {subdir!r}")
    return _finish(entry, dest, root)


def _pick_root(staging: Path) -> Path:
    """单顶层目录约定：归档套一层目录时下钻；否则用 staging 本身。"""
    children = [p for p in staging.iterdir()]
    if len(children) == 1 and children[0].is_dir():
        return children[0]
    return staging


def _finish(entry: MarketplaceEntry, dest: Path, root: Path) -> InstallResult:
    """manifest 校验（缺即中止，不留死重）→ move 到 dest。"""
    mf = root / _MANIFEST_DIR / _MANIFEST_FILE
    if not mf.is_file():
        return _fail(
            entry, dest, "manifest-missing",
            f"源内无 {_MANIFEST_DIR}/{_MANIFEST_FILE}，安装中止（未建插件目录、不留残片）",
        )
    manifest_name: str | None = None
    try:
        data = json.loads(mf.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            n = data.get("name")
            if isinstance(n, str):
                manifest_name = n
    except Exception:
        manifest_name = None  # manifest 损坏不拦安装（启动 fail-soft 会再告警）
    manifest_warning = ""
    if manifest_name is not None and manifest_name != entry.name:
        manifest_warning = (
            f"注意：manifest name '{manifest_name}' 与安装目录名 '{entry.name}' 不一致，以目录名为准"
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.move(str(root), str(dest))
    except Exception as exc:
        return _fail(entry, dest, "unknown", f"移动到插件目录失败: {exc}")
    return InstallResult(
        ok=True, plugin=entry.name, source_type=entry.source_type,
        destination=dest, reason="ok",
        message=f"已安装 {entry.name} → {dest}（来源: {entry.source_type}）",
        manifest_name=manifest_name, manifest_warning=manifest_warning,
    )


def _unsafe_member(name: str) -> bool:
    """成员路径是否不安全（zip-slip：.. 穿越 / 绝对路径 / 盘符）。"""
    if not name or name in (".", ".."):
        return True
    if ".." in PurePosixPath(name).parts or ".." in PureWindowsPath(name).parts:
        return True
    if name.startswith(("/", "\\")):
        return True
    win_parts = PureWindowsPath(name).parts
    if win_parts and (win_parts[0].endswith(":") or win_parts[0].endswith(":\\")):
        return True
    return False


def _check_caps(total: int, nfiles: int) -> None:
    if total > _MAX_TOTAL_BYTES:
        raise ValueError("归档体积超 512MiB 上限")
    if nfiles > _MAX_FILES:
        raise ValueError("归档文件数超 20000 上限")


def _extract_tar(data: bytes, target: Path) -> None:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
        members = tf.getmembers()
        total = 0
        nfiles = 0
        for m in members:
            if _unsafe_member(m.name):
                raise ValueError(f"归档含不安全路径 {m.name!r}（../ 或绝对路径），已拒")
            if m.isreg():
                total += m.size
                nfiles += 1
                _check_caps(total, nfiles)
        for m in members:
            if not (m.isreg() or m.isdir()):
                continue  # 符号链接/设备/全局头：不落地
            tf.extract(m, path=target)


def _extract_zip(data: bytes, target: Path) -> None:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        infos = zf.infolist()
        for info in infos:
            if _unsafe_member(info.filename):
                raise ValueError(f"归档含不安全路径 {info.filename!r}（../ 或绝对路径），已拒")
        total = 0
        nfiles = 0
        for info in infos:
            if info.is_dir() or not _zip_is_reg(info):
                continue
            total += info.file_size
            nfiles += 1
            _check_caps(total, nfiles)
        for info in infos:
            if info.is_dir() or _zip_is_reg(info):
                zf.extract(info, target)


def _zip_is_reg(info: zipfile.ZipInfo) -> bool:
    """zip 条目是否常规文件（便携判定，制作端 external_attr 语义不同）。

    - UNIX 侧制作：external_attr 高 16 位 = unix mode（含 S_IF* 文件类型位）→ stat.S_ISREG 判定；
    - 无文件类型位：高 16 位为 0（Windows/DOS 侧制作，低 16 位才存 DOS 属性），
      或仅权限位（如 CPython writestr 默认 0o600<<16）→ 无文件类型信息，
      非目录条目按常规文件处理（否则此类 zip 永远装不了）。
    """
    unix_mode = info.external_attr >> 16
    if unix_mode & 0o170000:  # S_IF* 文件类型位（S_IFMT 字面值，平台不变；py3.14 stat.S_IFMT 已是函数）
        return stat.S_ISREG(unix_mode)
    return True


def _default_fetcher(url: str) -> bytes:
    import urllib.request

    with urllib.request.urlopen(url, timeout=_FETCH_TIMEOUT) as resp:
        return resp.read()


def _default_git_runner(url: str, dest_dir: Path, ref: str | None) -> None:
    """固定参数列表 subprocess（无 shell）；失败抛 RuntimeError（含 stderr 尾 400 字）。"""
    args = ["git", "clone", "--depth", "1"]
    if ref:
        args += ["--branch", ref]
    args += [url, str(dest_dir)]
    proc = subprocess.run(args, capture_output=True, timeout=_GIT_TIMEOUT)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace")[-400:].strip()
        raise RuntimeError(err or f"exit {proc.returncode}")
