"""#377 worktree 隔离层——git worktree 生命周期 + 清单 + 占用 + 绑定 + 隔离中间件。

背景（Issue #377，#375 harness 三批 2/4）：并行开发需要「每个 issue 一个隔离工作区」
——子代理绑定 worktree 后，其文件工具与 execute 默认根全部收窄到 worktree 内，
主代理不受影响；worktree 本体由工具全生命周期管理（create/list/remove），
**绝不**触碰用户手动创建的 worktree（只认 `<repo>-wt/` 下且有清单记录的那些）。

四件套（本模块单源）：

1. **生命周期**（:class:`WorktreeManager`）：create/list/remove 走 git 子进程
   （复用 :class:`src.time_travel.GitCommandError`）；清单 =
   ``{project_root}/.jarvis/worktrees.json``（goals.json 同款原子写 tmp→replace，
   测试可注入路径）；create 幂等（已有记录 → 返回信息不重建）；create 前 fetch
   base（无 origin remote 跳过并注明；fetch 失败 = 可行动错误不建）；remove 脏
   worktree 默认拒绝（目录保留），force 须人工确认（工具路径走 HITL interrupt，
   doom 守卫同款 payload；斜杠路径 ``--force`` 即确认，archive_session --yes 先例）。
2. **占用注册表**（:class:`OccupancyRegistry`）：一个 worktree 同时只绑一个子代理
   任务；冲突 → 可行动错误。进程级默认实例 + 测试可注入。
3. **绑定 ContextVar**（:func:`current_binding` / :func:`set_binding`）：task 工具
   （同步路径）与后台运行器（#364）在子代理调用前后 set/reset；中间件读取。
   传递性同 #348 workdir_context（同步同栈 / async to_thread 复制 / HITL resume
   重跑工具节点重新 set）。
4. **隔离中间件**（:class:`WorktreeIsolationMiddleware`）：无绑定 = 逐字 no-op；
   有绑定时——文件工具（read_file/write_file/edit_file/delete/ls/glob/grep）路径
   规则：worktree 内放行（相对路径重写为 worktree 内绝对路径）、worktree 外只读
   仅项目根指令文件（AGENTS.md/CLAUDE.md/CONTEXT.md，直接子文件）放行、写一律
   拒绝、虚拟前缀（/workspace/ 等）拒绝（指路 worktree 绝对路径）；execute：
   无显式 workdir → 默认根设为 worktree 根（set workdir_context），显式 workdir
   在 worktree 内放行（相对路径按 worktree 解析）、在外拒绝。
   **位置契约**：必须落在 execute_workdir 槽之内层（middleware_stack 规范序）——
   无显式 workdir 时本槽的 worktree 根 set 后行生效；显式 workdir 时本槽的
   解析结果覆盖原始相对串。

只读约束的层次定案：绑定语义（「某工具 + 路径条件」）无法用 permissions.py 的
按工具名规则表达，故**不进权限层规则表**，在本模块规则函数 + 中间件层落地
（issue 原文「写 worktree 外路径被权限层拒绝」按此语义实现，纯规则函数单测直断）。
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator

from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool

from src.execute_workdir import workdir_context
from src.time_travel import GitCommandError
from src.tool_call import tool_call_view

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 错误类型
# ---------------------------------------------------------------------------


class WorktreeError(RuntimeError):
    """worktree 操作失败（可行动文案：原因 + 下一步）。工具/命令层转文本返回，不炸图。"""


class WorktreeConflict(RuntimeError):
    """占用冲突：同一 worktree 已绑定另一子代理任务（可行动文案）。"""


# ---------------------------------------------------------------------------
# git 子进程包装（time_travel 同款纪律：rc≠0 → GitCommandError）
# ---------------------------------------------------------------------------


def _git(root: Path, *args: str) -> str:
    """git 子命令（stdout strip）；失败抛 :class:`GitCommandError`。"""
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        ).stdout.strip()
    except subprocess.CalledProcessError as exc:
        raise GitCommandError(
            " ".join(args), exc.returncode, exc.stderr or "", root=str(root)
        ) from exc
    except OSError as exc:  # git 不在 PATH 等
        raise WorktreeError(f"git 命令不可用（{exc}）；请确认 git 已安装且在 PATH。") from exc


def _git_ok(root: Path, *args: str) -> bool:
    """git 子命令成功判定（rev-parse --verify 存在性探测等）；不抛。"""
    try:
        return (
            subprocess.run(
                ["git", "-C", str(root), *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            ).returncode
            == 0
        )
    except OSError:
        return False


# ---------------------------------------------------------------------------
# 清单（{project_root}/.jarvis/worktrees.json；goals.json 同款原子写）
# ---------------------------------------------------------------------------

MANIFEST_NAME = "worktrees.json"


def manifest_path(project_root: str | Path) -> Path:
    return Path(project_root) / ".jarvis" / MANIFEST_NAME


@dataclass(frozen=True)
class WorktreeRecord:
    """一条工具管理的 worktree 记录（清单行）。"""

    issue: int
    path: str
    branch: str
    base: str
    created_at: str = ""

    def to_json(self) -> dict:
        return {
            "issue": self.issue,
            "path": self.path,
            "branch": self.branch,
            "base": self.base,
            "created_at": self.created_at,
        }

    @classmethod
    def from_json(cls, raw: dict) -> "WorktreeRecord | None":
        try:
            return cls(
                issue=int(raw["issue"]),
                path=str(raw["path"]),
                branch=str(raw["branch"]),
                base=str(raw.get("base", "")),
                created_at=str(raw.get("created_at", "")),
            )
        except (KeyError, TypeError, ValueError):
            return None


class WorktreeManifest:
    """工具管理的 worktree 权威清单（**只有**记录在案的才属本工具管辖）。

    损坏/不可读 → 空清单 + warning（fail-safe，不炸；下次 set 整体重写修复）。
    """

    def __init__(self, path: str | Path | None = None, *, project_root: str | Path | None = None):
        if path is not None:
            self._path = Path(path)
        elif project_root is not None:
            self._path = manifest_path(project_root)
        else:
            raise ValueError("WorktreeManifest 需要 path 或 project_root 之一")

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> dict[int, WorktreeRecord]:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("worktree 清单不可读（%s），按空清单处理: %s", self._path, exc)
            return {}
        entries = raw.get("worktrees") if isinstance(raw, dict) else None
        if not isinstance(entries, list):
            return {}
        out: dict[int, WorktreeRecord] = {}
        for item in entries:
            if isinstance(item, dict):
                rec = WorktreeRecord.from_json(item)
                if rec is not None:
                    out[rec.issue] = rec
        return out

    def _save(self, records: dict[int, WorktreeRecord]) -> None:
        payload = {
            "worktrees": [records[k].to_json() for k in sorted(records)],
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # 原子写：同目录 tmp → replace（goals.json 同款；Windows replace 覆盖安全）
        fd, tmp = tempfile.mkstemp(dir=str(self._path.parent), prefix=".worktrees-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self._path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def get(self, issue: int) -> WorktreeRecord | None:
        return self._load().get(int(issue))

    def all(self) -> list[WorktreeRecord]:
        """全部记录（按 issue 升序）。"""
        return [self._load()[k] for k in sorted(self._load())]

    def set(self, record: WorktreeRecord) -> None:
        records = self._load()
        records[record.issue] = record
        self._save(records)

    def delete(self, issue: int) -> None:
        records = self._load()
        records.pop(int(issue), None)
        self._save(records)


# ---------------------------------------------------------------------------
# 占用注册表（一个 worktree 同时只绑一个子代理任务）
# ---------------------------------------------------------------------------


class OccupancyRegistry:
    """worktree 占用表（线程安全；键 = worktree 绝对路径字符串，值 = 占用者文案）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owners: dict[str, str] = {}

    def bind(self, worktree: str | Path, owner: str) -> None:
        key = str(worktree)
        with self._lock:
            current = self._owners.get(key)
            if current is not None and current != owner:
                raise WorktreeConflict(
                    f"worktree 已被占用：{key} 正绑定给 {current}；"
                    "一个 worktree 同时只允许一个子代理任务。请等待其完成，"
                    "或另建 worktree（worktree_create 新 issue）。"
                )
            self._owners[key] = owner

    def release(self, worktree: str | Path) -> None:
        with self._lock:
            self._owners.pop(str(worktree), None)

    def owner_of(self, worktree: str | Path) -> str | None:
        with self._lock:
            return self._owners.get(str(worktree))

    def clear(self) -> None:
        with self._lock:
            self._owners.clear()


_DEFAULT_OCCUPANCY = OccupancyRegistry()


def default_occupancy() -> OccupancyRegistry:
    """进程级默认占用表（工具构建器与后台运行器共享；测试注入自定义实例绕开）。"""
    return _DEFAULT_OCCUPANCY


# ---------------------------------------------------------------------------
# 绑定 ContextVar（task 工具 / 后台运行器 set；隔离中间件 read）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorktreeBinding:
    """一次子代理调用的 worktree 绑定（中间件判定依据）。"""

    worktree: str  # worktree 绝对路径
    project_root: str  # 项目根（指令文件只读例外的基准）
    owner: str  # 占用者文案（冲突/审计用）


_binding_cv: ContextVar[WorktreeBinding | None] = ContextVar(
    "jarvis_worktree_binding", default=None
)


def current_binding() -> WorktreeBinding | None:
    """当前上下文的 worktree 绑定（None = 未绑定，中间件 no-op）。"""
    return _binding_cv.get()


def set_binding(binding: WorktreeBinding):
    """置绑定，返回 token（调用方负责 reset；跨线程传递语义同 #348 workdir_context）。"""
    return _binding_cv.set(binding)


def reset_binding(token) -> None:
    try:
        _binding_cv.reset(token)
    except Exception:  # noqa: BLE001 — token 跨 context 误用防御（不炸调用方）
        pass


@contextmanager
def binding_scope(binding: WorktreeBinding) -> Iterator[WorktreeBinding]:
    """with 形态的绑定作用域（同步路径；finally 必复位）。"""
    token = set_binding(binding)
    try:
        yield binding
    finally:
        reset_binding(token)


# ---------------------------------------------------------------------------
# 纯路径规则（无 I/O，单测直断）
# ---------------------------------------------------------------------------

#: 项目根**直接子文件**（不含更深层）的只读指令文件白名单（#377 需求 2）。
#: 仅这三个名字——不含 jarvis.json / .env / 任意文件，杜绝白名单泛化。
_INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md", "CONTEXT.md")

#: CompositeBackend 虚拟前缀（#10 快捷方式）；绑定子代理不可用（指路 worktree 绝对路径）。
_VIRTUAL_PREFIXES = ("/workspace/", "/vault/", "/memories/", "/skills/")

#: 文件工具 → 读写类别（deepagents FilesystemMiddleware 七件；写类一律拒绝越界）。
_FILE_TOOL_KINDS = {
    "read_file": "read",
    "write_file": "write",
    "edit_file": "write",
    "delete": "write",
    "ls": "read",
    "glob": "read",
    "grep": "read",
}


def _norm(path: str | Path) -> str:
    """路径归一化（分隔符统一 + 小写；不做 resolve——纯函数不触 I/O）。

    纯字符串处理：不经 Path（Windows 上 Path("D:/r") 会把正斜杠还原成反斜杠，
    破坏跨形态比较）。
    """
    return str(path).replace("\\", "/").lower()


def _collapse_dots(path: str) -> str:
    """词法折叠斜杠路径中的 ``.`` / ``..`` 段（无 I/O、不解析符号链接、保留大小写）。

    #377 安全修复（路径穿越）：包含性判定必须先折叠 ``..`` 再比较——否则
    ``D:/wt/../../x`` 会被纯前缀比较（startswith）误判为「worktree 内」，
    绑定子代理可越界写（验证 Agent e2e 实证三形态）。与 :func:`_norm` 同纪律：
    纯字符串词法处理，不经 Path、不触文件系统。

    根形态保留：盘符（``D:/``）、POSIX（``/``）、UNC（``//host/share/``）。
    绝对路径 ``..`` 弹到根之上为 no-op（POSIX ``/.. == /`` 语义）；相对路径
    前导 ``..`` 保留（词法上无法越过 cwd，与 ``posixpath.normpath`` 一致）。
    大小写原样保留（Linux 文件名大小写敏感——重写 args 不得改变大小写）。
    """
    s = str(path).replace("\\", "/")
    prefix = ""
    if s.startswith("//"):  # UNC //host/share（保留前两段为根）
        segs = [seg for seg in s.split("/") if seg]
        if len(segs) >= 2:
            prefix = "//" + segs[0] + "/" + segs[1] + "/"
            rest = "/".join(segs[2:])
        else:
            prefix = "//"
            rest = "/".join(segs)
    elif len(s) >= 2 and s[1] == ":":  # 盘符 D:（视作绝对根）
        prefix = s[:2] + "/"
        rest = s[2:].lstrip("/")
    elif s.startswith("/"):  # POSIX 绝对
        prefix = "/"
        rest = s.lstrip("/")
    else:  # 相对路径
        rest = s
    out: list[str] = []
    for seg in rest.split("/"):
        if seg == "" or seg == ".":
            continue
        if seg == "..":
            if out and out[-1] != "..":
                out.pop()
            elif not prefix:
                out.append("..")  # 相对路径：无可弹段，前导 .. 保留
            # 绝对路径：.. 弹到根之上 no-op
            continue
        out.append(seg)
    return prefix + "/".join(out)


def path_in_worktree(worktree: str | Path, target: str | Path) -> bool:
    """target 是否落在 worktree 内（相等或子路径）。

    两侧先归一再比较（分隔符/大小写 + ``.``/``..`` 段折叠——#377 穿越修复：
    未归一形态 ``{wt}/../../x`` 会被纯前缀比较误判为「内」）。
    """
    wt = _collapse_dots(_norm(worktree))
    tgt = _collapse_dots(_norm(target))
    return tgt == wt or tgt.startswith(wt + "/")


def is_virtual_path(path: str) -> bool:
    """是否 CompositeBackend 虚拟前缀路径（/workspace/ 等）。"""
    return str(path).startswith(_VIRTUAL_PREFIXES)


def is_instruction_file(
    worktree: str | Path, project_root: str | Path, target: str | Path
) -> bool:
    """target 是否是 worktree 外的项目根只读指令文件（AGENTS/CLAUDE/CONTEXT.md）。

    仅限项目根**直接子文件**（父目录 == 项目根），worktree 内同名文件不算。
    父目录比较前对 target 做词法归一（折叠 ``..``——#377 穿越修复：
    ``{wt}/../../proj/AGENTS.md`` 这类形态归一后才命中项目根白名单判定）。
    """
    name = str(target).replace("\\", "/").rsplit("/", 1)[-1]
    if name not in _INSTRUCTION_FILES:
        return False
    if path_in_worktree(worktree, target):
        return False
    root = _norm(project_root)
    tgt = _collapse_dots(str(target).replace("\\", "/")).lower()
    parent = tgt.rsplit("/", 1)[0].lower() if "/" in tgt else tgt.lower()
    return parent == root


def resolve_scoped(worktree: str | Path, path: str) -> str:
    """把工具收到的路径解析为绝对路径：绝对 → 归一后原样；相对 → 以 worktree
    为基准拼接后归一（#10 的「相对路径以项目根为基准」在绑定语义下收窄到
    worktree 根）。

    返回值统一正斜杠并**词法折叠 ``.``/``..`` 段**（#377 穿越修复：拼接产物
    不得残留 ``..``——:func:`path_in_worktree` 按前缀判定，未归一形态会误判
    「在内」）。大小写原样保留（Linux 文件名大小写敏感——重写 args 不得改变
    大小写；:func:`_norm` 的小写化只用于比较层）。
    """
    raw = str(path)
    p = Path(raw)
    if p.is_absolute():
        return _collapse_dots(raw.replace("\\", "/"))
    joined = str(Path(str(worktree)) / raw).replace("\\", "/")
    return _collapse_dots(joined)


def file_path_rule(
    worktree: str | Path, project_root: str | Path, path: str, *, write: bool
) -> str | None:
    """file_* 工具的 worktree 路径规则（#377 需求 2 的判定内核）。

    返回 None = 放行；返回 str = 拒绝原因（可行动文案，模型可见）。
    - worktree 内：读写均放行；
    - worktree 外只读：仅项目根指令文件白名单放行；
    - worktree 外写：一律拒绝（指令文件对绑定子代理只读，无豁免）。
    """
    if not str(path).strip():
        return None
    if is_virtual_path(path):
        return (
            f"拒绝：当前子代理已绑定 worktree，不能使用虚拟前缀路径（{path}）；"
            f"请改用 worktree 内的绝对路径（{worktree}）。"
        )
    resolved = resolve_scoped(worktree, path)
    if path_in_worktree(worktree, resolved):
        return None
    if is_instruction_file(worktree, project_root, resolved):
        if write:
            return (
                f"拒绝：绑定 worktree 的子代理对 worktree 外的指令文件只读"
                f"（{resolved}）。如需修改请在主会话处理。"
            )
        return None
    verb = "写" if write else "读"
    return (
        f"拒绝：当前子代理已绑定 worktree，{verb}操作只能作用于 worktree 内路径"
        f"（{worktree}）；目标路径在 worktree 外：{resolved}"
        "（只读例外：项目根 AGENTS.md / CLAUDE.md / CONTEXT.md）"
    )


def workdir_rule(
    worktree: str | Path, workdir: str | None
) -> tuple[str | None, str | None]:
    """execute 工具的 workdir 规则（#377 需求 2：execute 默认根切换）。

    返回 (resolved_workdir | None, deny_reason | None)：
    - workdir 为 None / 空 → (None, None)：不干预，由隔离中间件把 execute 的 cwd
      设为 worktree 根（绑定即默认根）；
    - workdir 在 worktree 内 → (解析后路径, None)：放行（相对路径按 worktree 解析）；
    - 否则 → (None, 拒绝原因)。不做存在性检查（路径判定与文件系统解耦）。
    """
    if workdir is None or str(workdir).strip() == "":
        return (None, None)
    if is_virtual_path(workdir):
        return (
            None,
            f"拒绝：当前子代理已绑定 worktree，execute 的 workdir 不能使用虚拟前缀"
            f"（{workdir}）；请改用 worktree 内的绝对路径。",
        )
    resolved = resolve_scoped(worktree, workdir)
    if path_in_worktree(worktree, resolved):
        return (resolved, None)
    return (
        None,
        f"拒绝：当前子代理已绑定 worktree，execute 的 workdir 必须位于 worktree 内"
        f"（{worktree}）；目标目录在 worktree 外：{resolved}",
    )


# ---------------------------------------------------------------------------
# 隔离中间件（无绑定 = no-op；有绑定 = 文件工具路径规则 + execute 默认根）
# ---------------------------------------------------------------------------


def _error_message(view, message: str) -> ToolMessage:
    return ToolMessage(
        content=message,
        name=view.name,
        tool_call_id=view.id,
        status="error",
    )


class WorktreeIsolationMiddleware(AgentMiddleware):
    """worktree 隔离（#377；无状态，全进程单例）。

    未绑定（:func:`current_binding` 为 None）→ 逐字 no-op（主代理与非绑定子代理
    行为零变化）。绑定时的判定全部委托纯规则函数（:func:`file_path_rule` /
    :func:`workdir_rule`），本层只做：参数提取、相对路径重写、workdir_context
    set/reset、拒绝 → error ToolMessage。

    位置契约（middleware_stack 规范序）：必须在 execute_workdir 槽**之内层**——
    无显式 workdir 时本槽 set 的 worktree 根后行生效；显式相对 workdir 时本槽的
    解析结果覆盖原始串（backend 按 worktree 而非项目根解析）。
    """

    @property
    def name(self) -> str:
        return "worktree-isolation"

    def _inspect(self, request, binding: WorktreeBinding):
        """→ (kind, view, deny|None, rewrite|None)。

        kind: "file" | "execute" | None（非管辖工具 → 放行）。
        rewrite: 文件工具相对路径 → worktree 内绝对路径（改写 request args）。
        """
        view = tool_call_view(request)
        args = view.args if isinstance(view.args, dict) else {}
        if view.name == "execute":
            wd = args.get("workdir")
            wd = wd if isinstance(wd, str) and wd.strip() else None
            _resolved, deny = workdir_rule(binding.worktree, wd)
            return "execute", view, deny, None
        kind = _FILE_TOOL_KINDS.get(view.name)
        if kind is None:
            return None, view, None, None
        raw = args.get("file_path")
        if not isinstance(raw, str) or not raw.strip():
            raw = args.get("path")
        if not isinstance(raw, str) or not raw.strip():
            return "file", view, None, None  # 无路径参数（异常形状）→ 放行给工具自身报错
        deny = file_path_rule(
            binding.worktree, binding.project_root, raw, write=(kind == "write")
        )
        if deny is not None:
            return "file", view, deny, None
        rewrite = None
        if not Path(raw).is_absolute() and not is_virtual_path(raw):
            rewrite = (
                "file_path" if "file_path" in args else "path",
                resolve_scoped(binding.worktree, raw),
            )
        return "file", view, None, rewrite

    def _run(self, request, handler):
        binding = current_binding()
        if binding is None:
            return handler(request)
        kind, view, deny, rewrite = self._inspect(request, binding)
        if kind is None:
            return handler(request)
        if deny is not None:
            return _error_message(view, deny)
        if kind == "file":
            if rewrite is not None:
                key, resolved = rewrite
                args = view.args if isinstance(view.args, dict) else {}
                args[key] = resolved  # 改写 request args（HITL edit 同款机制）
            return handler(request)
        # execute：默认根 = worktree 根；显式 workdir = 解析后路径
        args = view.args if isinstance(view.args, dict) else {}
        wd = args.get("workdir")
        wd = wd if isinstance(wd, str) and wd.strip() else None
        resolved, _deny2 = workdir_rule(binding.worktree, wd)
        token = workdir_context.set(resolved or binding.worktree)
        try:
            return handler(request)
        finally:
            workdir_context.reset(token)

    async def _arun(self, request, handler):
        binding = current_binding()
        if binding is None:
            return await handler(request)
        kind, view, deny, rewrite = self._inspect(request, binding)
        if kind is None:
            return await handler(request)
        if deny is not None:
            return _error_message(view, deny)
        if kind == "file":
            if rewrite is not None:
                key, resolved = rewrite
                args = view.args if isinstance(view.args, dict) else {}
                args[key] = resolved
            return await handler(request)
        args = view.args if isinstance(view.args, dict) else {}
        wd = args.get("workdir")
        wd = wd if isinstance(wd, str) and wd.strip() else None
        resolved, _deny2 = workdir_rule(binding.worktree, wd)
        token = workdir_context.set(resolved or binding.worktree)
        try:
            return await handler(request)
        finally:
            workdir_context.reset(token)

    def wrap_tool_call(self, request, handler):
        return self._run(request, handler)

    async def awrap_tool_call(self, request, handler):
        return await self._arun(request, handler)


# ---------------------------------------------------------------------------
# 生命周期（WorktreeManager：create / list / remove / resolve_binding）
# ---------------------------------------------------------------------------

_BRANCH_KINDS = {"fix": "fix", "feature": "feature"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_issue(issue) -> int:
    try:
        n = int(issue)
    except (TypeError, ValueError):
        raise WorktreeError(f"issue 编号必须是整数：{issue!r}") from None
    if n <= 0:
        raise WorktreeError(f"issue 编号必须是正整数：{issue!r}")
    return n


# -- create 辅助（从 WorktreeManager.create 拆出，降 C901；行为逐字不变） --------


def _fetch_base_note(repo: Path, base: str) -> str:
    """fetch 基线分支；无 origin remote → 跳过并注明；失败 = 可行动错误不建。"""
    try:
        remotes = _git(repo, "remote").split()
    except GitCommandError:
        remotes = []
    if "origin" not in remotes:
        return "无 origin remote，跳过 fetch"
    try:
        _git(repo, "fetch", "origin", str(base))
    except GitCommandError as exc:
        raise WorktreeError(
            f"fetch 基线分支 {base} 失败：{exc.stderr[:200] or '未知错误'}；"
            "请检查网络/远程后重试（或确认 base 分支名）。"
        ) from exc
    return f"已 fetch origin/{base}"


def _resolve_base_ref(repo: Path, base: str) -> str:
    """基线 ref：优先 origin/<base>（fetch 后最新），回落本地 <base>。"""
    if _git_ok(repo, "rev-parse", "--verify", "--quiet", f"origin/{base}"):
        return f"origin/{base}"
    if _git_ok(repo, "rev-parse", "--verify", "--quiet", str(base)):
        return str(base)
    raise WorktreeError(
        f"找不到基线 ref：{base}（已尝试 origin/{base} 与本地 {base}）；"
        "请用 base 参数指定存在的分支。"
    )


def _verify_created_worktree(wt_dir: Path, branch: str, base_ref: str, repo: Path) -> str:
    """验证目录 + 分支 + HEAD == 基线 sha（最新基线）；返回 head sha。"""
    try:
        head = _git(wt_dir, "rev-parse", "HEAD")
        cur = _git(wt_dir, "rev-parse", "--abbrev-ref", "HEAD")
        ref_sha = _git(repo, "rev-parse", base_ref)
    except GitCommandError as exc:
        raise WorktreeError(f"worktree 创建后验证失败（git 读取错误）：{exc}") from exc
    if not wt_dir.is_dir() or cur != branch or head != ref_sha:
        raise WorktreeError(
            f"worktree 创建验证失败（dir={wt_dir.is_dir()}, branch={cur!r}, "
            f"head={head[:8]}, ref={ref_sha[:8]}）；请 git worktree list 人工检查。"
        )
    return head


# -- remove 辅助（从 WorktreeManager.remove 拆出，降 C901；行为逐字不变） --------


def _probe_dirty(n: int, p: Path) -> bool:
    """脏状态探测（git status 失败 = 可行动错误，为安全起见未移除）。"""
    if not p.exists():
        return False
    try:
        return bool(_git(p, "status", "--porcelain"))
    except GitCommandError as exc:
        raise WorktreeError(
            f"读取 issue-{n} 工作区状态失败（{exc.stderr[:160]}）；为安全起见未移除。"
        ) from exc


def _check_removal_allowed(n: int, p: Path, dirty: bool, force: bool, confirm) -> None:
    """脏 worktree 移除护栏：默认拒绝（目录保留）；force 须人工确认。"""
    if dirty and not force:
        raise WorktreeError(
            f"issue-{n} 有未提交变更，拒绝移除（目录已保留：{p}）。\n"
            f"确定丢弃：worktree_remove(force=True)（将经人工确认），"
            f"或斜杠 /worktree remove {n} --force。"
        )
    if dirty and force and confirm is not None and not confirm():
        raise WorktreeError(f"用户拒绝强制移除 issue-{n}；未删除任何东西。")


def _remove_worktree_dir(p: Path, repo: Path | None, dirty: bool) -> bool:
    """git worktree remove（主仓在 → 从主仓跑；主仓没了 → 从 worktree 自身跑）。

    目录已不在 → 尽力 prune（主仓在时），返回 False。
    """
    if not p.exists():
        if repo is not None:
            try:
                _git(repo, "worktree", "prune")
            except GitCommandError:
                pass  # 目录已不在，prune 尽力而为
        return False
    runner = repo if (repo is not None and repo.exists()) else p
    args = ["worktree", "remove"] + (["--force"] if dirty else []) + [str(p)]
    try:
        _git(runner, *args)
        return True
    except GitCommandError as exc:
        raise WorktreeError(
            f"git worktree remove 失败：{exc.stderr[:300]}（目录已保留：{p}）"
        ) from exc


def _delete_local_branch(record, p: Path, repo: Path | None, force: bool, dirty: bool) -> str:
    """本地分支删除：干净 → -d（未合并提交会失败并提示手动）；强制 → -D。"""
    branch_runner = repo if (repo is not None and repo.exists()) else (p if p.exists() else None)
    if branch_runner is None or not _git_ok(
        branch_runner, "rev-parse", "--verify", "--quiet", f"refs/heads/{record.branch}"
    ):
        return "分支不存在或仓库不可用，未删除分支。"
    delete_args = ["branch", "-D" if (force and dirty) else "-d", record.branch]
    if _git_ok(branch_runner, *delete_args):
        return f"分支 {record.branch} 已删除。"
    return (
        f"分支 {record.branch} 未删除（存在未合并提交）；"
        "请手动 git branch -D 处置。"
    )


class WorktreeManager:
    """worktree 生命周期管理（project_root + 清单 + 占用表；测试全可注入）。

    worktree 落位：``<repo>-wt/issue-<n>``（repo 的同级目录，**repo 外**——不污染
    主工作区、不入主仓 git）。分支：``fix/issue-<n>`` 或 ``feature/issue-<n>``。
    """

    def __init__(
        self,
        project_root: str | Path,
        *,
        manifest: WorktreeManifest | None = None,
        occupancy: OccupancyRegistry | None = None,
    ):
        self.project_root = Path(project_root)
        self.manifest = manifest if manifest is not None else WorktreeManifest(project_root=self.project_root)
        self.occupancy = occupancy if occupancy is not None else default_occupancy()

    # -- 基础探测 -----------------------------------------------------------

    def repo_root(self) -> Path:
        """项目所在 git 仓库根；非 git 仓库 → 可行动 WorktreeError（不炸）。"""
        try:
            out = _git(self.project_root, "rev-parse", "--show-toplevel")
        except GitCommandError as exc:
            raise WorktreeError(
                f"项目根 {self.project_root} 不是 git 仓库（git rev-parse 失败：{exc.stderr[:120]}）；"
                "worktree 隔离层需要 git 仓库。请先 git init 或更换项目根。"
            ) from exc
        root = Path(out)
        return root if root.is_dir() else self.project_root

    def wt_parent(self, repo_root: Path) -> Path:
        """``<repo>-wt/`` 父目录（repo 同级）。"""
        return repo_root.parent / f"{repo_root.name}-wt"

    # -- create -------------------------------------------------------------

    def create(self, issue, *, base: str = "main", kind: str = "fix") -> str:
        """创建（幂等）：已有清单记录 → 返回现有信息不重建。"""
        n = _validate_issue(issue)
        prefix = _BRANCH_KINDS.get(str(kind).strip().lower())
        if prefix is None:
            raise WorktreeError(
                f"kind 只能是 fix 或 feature（收到 {kind!r}）；分支将为 {kind}/issue-{n}。"
            )
        branch = f"{prefix}/issue-{n}"

        existing = self.manifest.get(n)
        if existing is not None:
            note = "" if Path(existing.path).is_dir() else "\n警告：目录不存在（可能被手动删除）；可先 /worktree remove 清理记录再重建。"
            return (
                f"worktree 已存在（幂等返回，不重建）：issue-{n}\n"
                f"路径: {existing.path}\n分支: {existing.branch}\n基线: {existing.base}{note}"
            )

        repo = self.repo_root()
        wt_dir = self.wt_parent(repo) / f"issue-{n}"
        if wt_dir.exists():
            raise WorktreeError(
                f"{wt_dir} 已存在但不是本工具创建的 worktree（无清单记录）；"
                "为避免误删不接管。请手动处置该目录后重试。"
            )

        fetch_note = _fetch_base_note(repo, base)
        base_ref = _resolve_base_ref(repo, base)

        if _git_ok(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"):
            raise WorktreeError(
                f"分支 {branch} 已存在但未被本工具的 worktree 占用；"
                f"请换 kind（fix/feature）或手动处置该分支后重试。"
            )

        wt_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            _git(repo, "worktree", "add", "-b", branch, str(wt_dir), base_ref)
        except GitCommandError as exc:
            raise WorktreeError(f"git worktree add 失败：{exc.stderr[:300]}") from exc

        head = _verify_created_worktree(wt_dir, branch, base_ref, repo)
        record = WorktreeRecord(
            issue=n, path=str(wt_dir), branch=branch, base=base_ref, created_at=_now_iso()
        )
        self.manifest.set(record)
        return (
            f"worktree 已创建：issue-{n}\n"
            f"路径: {wt_dir}\n分支: {branch}\n"
            f"基线: {base_ref} @ {head[:8]}（{fetch_note}）"
        )

    # -- list -----------------------------------------------------------------

    def list(self) -> str:  # noqa: A003 — 与斜杠子命令同名的领域动词
        """仅列工具管理的 worktree（清单记录）；脏状态实时探测。"""
        records = self.manifest.all()
        if not records:
            return "没有工具管理的 worktree（/worktree create <issue#> 或 worktree_create 创建）。"
        lines = ["工具管理的 worktree："]
        for r in records:
            p = Path(r.path)
            if not p.exists():
                status = "目录缺失（可能已手动删除；/worktree remove 可清理记录）"
            else:
                try:
                    dirty = bool(_git(p, "status", "--porcelain"))
                except GitCommandError:
                    status = "状态未知（git status 失败）"
                    dirty = False
                else:
                    status = "脏（有未提交变更）" if dirty else "干净"
            owner = self.occupancy.owner_of(r.path)
            bound = f"［绑定: {owner}］" if owner else ""
            lines.append(
                f"- issue-{r.issue}: {r.path}｜分支 {r.branch}｜基线 {r.base}｜{status}{bound}"
            )
        return "\n".join(lines)

    # -- remove ----------------------------------------------------------------

    def remove(self, issue, *, force: bool = False, confirm=None) -> str:
        """移除 worktree + 本地分支 + 清单记录。

        脏 worktree：force=False → 拒绝（目录保留）；force=True 且 confirm 非
        None → 先经人工确认（HITL），拒绝则不删；confirm=None 且 force=True →
        直接执行（斜杠 ``--force`` 即人工确认，archive_session --yes 先例）。
        """
        n = _validate_issue(issue)
        record = self.manifest.get(n)
        if record is None:
            raise WorktreeError(
                f"没有 issue-{n} 的记录（只能移除本工具创建的 worktree；/worktree list 查看）。"
            )
        owner = self.occupancy.owner_of(record.path)
        if owner:
            raise WorktreeError(
                f"issue-{n} 正被 {owner} 占用；请等任务结束（或取消）后再移除。"
            )
        p = Path(record.path)
        dirty = _probe_dirty(n, p)
        _check_removal_allowed(n, p, dirty, force, confirm)

        # git worktree remove（主仓在 → 从主仓跑；主仓没了 → 从 worktree 自身跑）
        try:
            repo: Path | None = self.repo_root()
        except WorktreeError:
            repo = None
        removed_dir = _remove_worktree_dir(p, repo, dirty)
        branch_note = _delete_local_branch(record, p, repo, force, dirty)

        self.manifest.delete(n)
        head = f"issue-{n} 已移除。"
        if not removed_dir and not p.exists():
            head = f"issue-{n} 记录已清理（目录原本就不存在）。"
        return f"{head}\n{branch_note}"

    # -- 绑定解析（task 工具 worktree 参数） ------------------------------------

    def lookup(self, ref: str) -> WorktreeRecord:
        """ref（issue 编号字符串或 worktree 路径）→ 清单记录；找不到 → WorktreeError。"""
        ref = str(ref).strip()
        if not ref:
            raise WorktreeError("worktree 参数为空；请传 issue 编号（如 '377'）或 worktree 绝对路径。")
        record: WorktreeRecord | None = None
        if ref.isdigit():
            record = self.manifest.get(int(ref))
            if record is None:
                raise WorktreeError(
                    f"找不到 worktree：issue-{ref}（/worktree list 查看工具管理的 worktree）。"
                )
        else:
            target = str(Path(ref))
            matches = [r for r in self.manifest.all() if str(Path(r.path)) == target]
            if not matches:
                raise WorktreeError(
                    f"找不到 worktree：{ref}（不是本工具创建的记录；只能绑定清单在案的 worktree）。"
                )
            record = matches[0]
        if not Path(record.path).is_dir():
            raise WorktreeError(
                f"issue-{record.issue} 的 worktree 目录不存在（{record.path}）；"
                "请 worktree_create 重建或 worktree_remove 清理记录。"
            )
        return record

    def resolve_binding(self, ref: str, owner: str) -> WorktreeBinding:
        """ref → 绑定（含占用登记；冲突抛 :class:`WorktreeConflict`）。"""
        record = self.lookup(ref)
        self.occupancy.bind(record.path, owner)
        return WorktreeBinding(
            worktree=record.path,
            project_root=str(self.project_root),
            owner=owner,
        )


# ---------------------------------------------------------------------------
# force 移除的 HITL 确认（doom 守卫同款 payload；工具路径专用）
# ---------------------------------------------------------------------------


def _force_interrupt(payload: dict):
    """#377 force 确认的唯一 interrupt 入口（测试 monkeypatch seam，同 resilience._doom_interrupt）。"""
    from langgraph.types import interrupt

    return interrupt(payload)


def _parse_force_decision(decision) -> bool:
    """解析 resume 值 {"decisions": [{...}]} → True=批准。

    只认 approve；edit/reject/一切无法识别形态 → False（fail-safe：不删）。
    """
    if not isinstance(decision, dict):
        return False
    decisions = decision.get("decisions")
    if not isinstance(decisions, list) or not decisions:
        return False
    first = decisions[0]
    if not isinstance(first, dict):
        return False
    return first.get("type") == "approve"


def _make_force_confirmer(permission_state: dict | None, manager: "WorktreeManager", issue: int):
    """构造 force 确认回调：YOLO 自动批准；有 HITL 通道 → interrupt 询问；无通道 → 拒绝。"""

    def confirm() -> bool:
        from src.permissions import current_turn_tid, doom_hitl_enabled, yolo_active

        state = permission_state if isinstance(permission_state, dict) else {}
        tid = current_turn_tid(state)
        if yolo_active(state, tid):
            return True
        if not doom_hitl_enabled(state) or str(tid).startswith("sched-"):
            return False  # 无审批通道（headless/定时任务）→ fail-safe 拒绝
        record = manager.manifest.get(_validate_issue(issue))
        where = f"{record.path}（分支 {record.branch}）" if record else f"issue-{issue}"
        note = (
            f"[守卫] 即将强制移除脏 worktree {where}；"
            "未提交的变更将被丢弃、本地分支将被删除。批准执行；拒绝取消。"
        )
        decision = _force_interrupt(
            {
                "action_requests": [
                    {
                        "name": "worktree_remove",
                        "args": {"issue": issue, "force": True},
                        "id": "",
                        "note": note,
                    }
                ],
                "review_configs": [],
            }
        )
        return _parse_force_decision(decision)

    return confirm


# ---------------------------------------------------------------------------
# 工具构建器（主代理模型面 ×3；goal_tools 同款闭包/构建器模式）
# ---------------------------------------------------------------------------


def _tool_guard(fn: Callable[[], str], label: str) -> str:
    """工具层异常统一转可行动错误文本（不炸图）；从各工具体内拆出，降 C901。"""
    try:
        return fn()
    except (WorktreeError, WorktreeConflict) as exc:
        return str(exc)
    except GitCommandError as exc:
        return f"git 操作失败：{exc}"
    except Exception as exc:  # noqa: BLE001
        return f"{label} 失败：{type(exc).__name__}: {exc}"


def build_worktree_tools(
    permission_state: dict | None,
    project_root: str | Path,
    *,
    manifest: WorktreeManifest | None = None,
    occupancy: OccupancyRegistry | None = None,
) -> list:
    """构建 worktree 工具 ×3（worktree_create / worktree_list / worktree_remove）。

    注入点 = agent._build_main_tools（与 goal/MCP 同位，过 profile allow/deny 过滤）。
    工具层异常一律转可行动错误文本返回（不炸图）；force 移除的 HITL 确认走
    :func:`_make_force_confirmer`（YOLO 自动批准 / 无通道拒绝）。
    """

    def _manager() -> WorktreeManager:
        return WorktreeManager(project_root, manifest=manifest, occupancy=occupancy)

    @tool
    def worktree_create(issue: int, base: str = "main", kind: str = "fix") -> str:
        """为一个 issue 创建隔离的 git worktree（并行开发隔离层，#377）。

        - 落位 <repo>-wt/issue-<n>，分支 fix/issue-<n>（kind="feature" 则 feature/...）；
        - 创建前 fetch 基线（无 origin remote 跳过并注明），基线优先 origin/<base>；
        - 幂等：已存在的 issue 直接返回现有信息，不重建；
        - 成功返回路径 + 分支 + 基线 sha。子代理绑定方式：task 工具 worktree 参数。
        """
        return _tool_guard(lambda: _manager().create(issue, base=base, kind=kind), "worktree_create")

    @tool
    def worktree_list() -> str:
        """列出工具管理的 worktree（路径/分支/issue/脏状态/绑定占用）。

        只显示清单在案的（<repo>-wt/ 下本工具创建的）；用户手动 worktree 不在此列。
        """
        return _tool_guard(_manager().list, "worktree_list")

    @tool
    def worktree_remove(issue: int, force: bool = False) -> str:
        """移除工具创建的 worktree（目录 + 本地分支 + 清单记录）。

        - 有未提交变更时默认拒绝（目录保留）；
        - force=True 强制移除脏 worktree：将走人工确认（HITL 审批；YOLO 会话自动
          批准；无审批通道则拒绝）——确认前不会删除任何东西；
        - 被子代理任务占用的 worktree 拒绝移除（等任务结束）。
        """
        manager = _manager()
        return _tool_guard(
            lambda: manager.remove(
                issue,
                force=force,
                confirm=_make_force_confirmer(permission_state, manager, issue) if force else None,
            ),
            "worktree_remove",
        )

    return [worktree_create, worktree_list, worktree_remove]


# ---------------------------------------------------------------------------
# 斜杠命令内核（/worktree；CLI/TUI/GUI 共用，纯文本返回）
# ---------------------------------------------------------------------------

_WORKTREE_USAGE = (
    "用法: /worktree [list]｜/worktree create <issue#> [fix|feature] [基线分支]｜"
    "/worktree remove <issue#> [--force]（--force = 确认丢弃未提交变更）"
)


_WORKTREE_FORCE_FLAGS = ("--force", "-y", "--yes")


def _resolve_slash_manager(project_root: str | Path | None) -> WorktreeManager:
    """斜杠内核的 manager 现造（未注入时按项目根）。"""
    root = Path(project_root) if project_root is not None else None
    if root is None:
        from src.project_paths import get_project_root

        root = get_project_root()
    return WorktreeManager(root)


def _worktree_create_cmd(manager: WorktreeManager, args: list[str]) -> str:
    """/worktree create <issue#> [fix|feature] [基线分支]（args 不含 'create'）。"""
    if len(args) < 1 or len(args) > 3:
        return f"用法: /worktree create <issue#> [fix|feature] [基线分支]\n{_WORKTREE_USAGE}"
    kind = args[1] if len(args) > 1 else "fix"
    base = args[2] if len(args) > 2 else "main"
    return manager.create(_validate_issue(args[0]), base=base, kind=kind)


def _worktree_remove_cmd(manager: WorktreeManager, args: list[str]) -> str:
    """/worktree remove <issue#> [--force]（args 不含 'remove'）。"""
    targets = [a for a in args if a not in _WORKTREE_FORCE_FLAGS]
    force = any(a in _WORKTREE_FORCE_FLAGS for a in args)
    if len(targets) != 1:
        return f"用法: /worktree remove <issue#> [--force]\n{_WORKTREE_USAGE}"
    return manager.remove(_validate_issue(targets[0]), force=force, confirm=None)


def worktree_command_text(
    command: str,
    *,
    project_root: str | Path | None = None,
    manager: WorktreeManager | None = None,
) -> str:
    """``/worktree`` 命令内核（dispatch 层薄封装；异常转文本不炸前端）。

    子命令：list（默认）/ create / remove。``remove --force`` 为人工确认形态
    （直接执行，不再弹确认——archive_session --yes 先例）。
    """
    parts = str(command).split()
    args = parts[1:]
    if manager is None:
        manager = _resolve_slash_manager(project_root)
    try:
        if not args or args[0] == "list":
            return manager.list()
        sub = args[0]
        if sub == "create":
            return _worktree_create_cmd(manager, args[1:])
        if sub == "remove":
            return _worktree_remove_cmd(manager, args[1:])
        return _WORKTREE_USAGE
    except (WorktreeError, WorktreeConflict) as exc:
        return str(exc)
    except GitCommandError as exc:
        return f"git 操作失败：{exc}"
    except Exception as exc:  # noqa: BLE001
        return f"/worktree 失败：{type(exc).__name__}: {exc}"