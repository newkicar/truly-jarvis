"""Time Travel 文件回退层（git 快照 + 映射表）。

会话回退由 checkpointer 原生完成（见 main.py 的 /replay /fork）；
本模块负责**文件状态回退**（设计文档 §10.3）：
- snapshot：项目目录有变更时，git add -A + commit，并记录 {thread_id, checkpoint_id, commit_hash}。
- rollback：按 checkpoint_id 找到对应 commit，git reset --hard 对齐会话回退。
- #361 auto_snapshot：回合边界自动快照（脏树→commit 带 jarvis-auto 标记；干净树→
  边界行不产生新提交）+ latest_snapshot_row / prune_auto_snapshots（/undo 一键回退支撑）。

仅作用于项目根仓库；vault 不纳入（独立 git 仓库，且依赖 Obsidian 恢复兜底）。

Issue #200：git 命令失败（文件锁等，rc≠0）转 GitCommandError（携带 op/rc/原始
stderr/疑似被锁文件），命令层（commands.snapshot/rollback）返回可行动诊断文本，
不再裸 traceback 炸 CLI。
"""
import re
import sqlite3
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

from src.project_paths import (
    ensure_gitignore,
    resolve_checkpoint_db,
    runtime_ignore_rules,
)

DB_NAME = "git_mapping.sqlite"

# #361: 快照行 marker（snapshots.marker 列）——区分自动快照 / 撤回前备份 / 手动快照。
# 手动 /snapshot 行 marker=''（历史行为不变）；/undo 目标搜索排除 MARKER_UNDO_PRE。
MARKER_AUTO = "jarvis-auto"
MARKER_UNDO_PRE = "jarvis-undo-pre"

# 快照排除项依赖 .gitignore（checkpoints/ / .env 等）。

# git stderr 里「疑似被锁文件」的最佳努力提取（Windows 文件锁失败文案随
# git 版本变化：unable to unlink / cannot remove / cannot open …）。
_LOCKED_FILE_RE = re.compile(
    r"(?:unable to unlink|cannot remove|cannot open|cannot stat|unable to access) '([^']+)'"
)


class GitCommandError(RuntimeError):
    """git 子进程命令失败（rc≠0），携带步骤、rc 与原始 stderr。

    time_travel 各 git 步骤（status/add/commit/reset）失败时抛出（#200：rollback
    遇 git 命令失败裸 traceback 炸 CLI）。命令层（commands.snapshot/rollback）把它
    转成可行动诊断（中间状态 + 疑似被锁文件 + 原始 stderr + 不自动重试）。
    """

    def __init__(
        self,
        op: str,
        returncode: int,
        stderr: str,
        *,
        commit: str = "",
        root: str = "",
    ) -> None:
        self.op = op
        self.returncode = returncode
        self.stderr = stderr or ""
        self.commit = commit
        self.root = root
        super().__init__(f"git {op} rc={returncode}: {self.stderr[:200]}")

    @property
    def locked_files(self) -> list[str]:
        """从 stderr 提取疑似被锁文件（best-effort，去重保序）。"""
        seen: list[str] = []
        for m in _LOCKED_FILE_RE.finditer(self.stderr):
            if m.group(1) not in seen:
                seen.append(m.group(1))
        return seen


class TrackedRuntimeFilesError(RuntimeError):
    """#216: git 已跟踪 JARVIS 运行时产物（checkpoint SQLite/WAL/SHM、记忆目录、.env）。

    活库在 Windows 上有文件锁：/snapshot 的 add+commit 可能锁冲突失败；/rollback 的
    reset --hard 可能覆盖活库。内核 raise（**不自动删文件、不重写 git 历史**），
    命令层（commands.snapshot/rollback）输出诊断 + 手动处置指引。
    """
    def __init__(self, files: list[str], *, root: str = "", op: str = "") -> None:
        self.files = list(files)
        self.root = root
        self.op = op
        shown = ", ".join(files[:5])
        super().__init__(f"git 已跟踪 {len(files)} 个 JARVIS 运行时产物: {shown}")


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=JARVIS",
            "-c",
            "user.email=jarvis@local",
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _has_changes(root: Path) -> bool:
    """项目目录是否有未提交变更。

    git 失败（文件锁等）转 GitCommandError（#200）。
    """
    try:
        return bool(_git(root, "status", "--porcelain"))
    except subprocess.CalledProcessError as exc:
        raise GitCommandError(
            "status --porcelain", exc.returncode, exc.stderr or "", root=str(root)
        ) from exc


def _db_path(root: Path) -> Path:
    return resolve_checkpoint_db(root, DB_NAME)




def _init_db(root: Path):
    conn = sqlite3.connect(_db_path(root))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS snapshots ("
        "checkpoint_id TEXT PRIMARY KEY, "
        "thread_id TEXT, commit_hash TEXT, ts TEXT)"
    )
    # #361 迁移：marker 列（旧库缺列 → ALTER 补齐，存量行默认 '' = 手动快照语义）
    cols = {row[1] for row in conn.execute("PRAGMA table_info(snapshots)")}
    if "marker" not in cols:
        conn.execute(
            "ALTER TABLE snapshots ADD COLUMN marker TEXT NOT NULL DEFAULT ''"
        )
    conn.commit()
    return conn


@contextmanager
def _db(root: Path) -> Iterator[sqlite3.Connection]:
    """打开映射表连接，用完自动关闭。"""
    conn = _init_db(root)
    try:
        yield conn
    finally:
        conn.close()


def tracked_runtime_files(root: Path) -> list[str]:
    """#216: 列出 git 已跟踪的 JARVIS 运行时产物（git ls-files × runtime_ignore_rules）。

    git 失败 / 非 git 仓库返回 []（不阻断；后续 git 步骤失败仍走 GitCommandError 兜底）。
    目录规则（尾 /）匹配该目录下及其子树文件，其余规则全等匹配。
    """
    root = Path(root)
    if not (root / ".git").exists():
        return []
    try:
        out = _git(root, "ls-files")
    except subprocess.CalledProcessError:
        return []
    found: list[str] = []
    for line in out.splitlines():
        rel = line.strip()
        if not rel:
            continue
        for rule in runtime_ignore_rules(root):
            if rule.endswith("/"):
                base = rule.rstrip("/")
                if rel == base or rel.startswith(base + "/"):
                    found.append(rel)
                    break
            elif rel == rule:
                found.append(rel)
                break
    return found


def commits_existing(root: Path, commits: list[str]) -> Optional[set[str]]:
    """#216: 批量判定 commit hash 是否仍在 git 历史（单次 cat-file --batch-check）。

    返回存在的 hash 集合；git 失败 / 非仓库 / 无法判定返回 None（命令层不标注）。
    """
    if not commits:
        return set()
    root = Path(root).resolve()
    if not (root / ".git").exists():
        return None
    proc = subprocess.run(
        ["git", "-C", str(root), "cat-file", "--batch-check"],
        input="\n".join(commits),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    found: set[str] = set()
    wanted = set(commits)
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in wanted and parts[1] == "commit":
            found.add(parts[0])
    return found


def _git_run(root: Path, op: str, *args: str) -> str:
    """执行一步 git；失败转 GitCommandError（携带 op/rc/原始 stderr）。"""
    try:
        return _git(root, *args)
    except subprocess.CalledProcessError as exc:
        raise GitCommandError(
            op, exc.returncode, exc.stderr or "", root=str(root)
        ) from exc


def _git_commit_all(root: Path, message: str) -> Optional[str]:
    """#361: add -A + commit(message)；add 后仍无实际变更返回 None。

    手动 /snapshot 与自动快照共用；git 失败抛 GitCommandError（op 指明失败步骤）。
    """
    _git_run(root, "add -A", "add", "-A")
    if not _has_changes(root):
        return None
    _git_run(root, "commit", "commit", "-m", message)
    return _git_run(root, "rev-parse", "rev-parse", "HEAD")


def _record_snapshot(
    root: Path, checkpoint_id: str, thread_id: str, commit_hash: str, marker: str
) -> dict:
    """写入/替换快照行（INSERT OR REPLACE，PK=checkpoint_id），返回行 dict。"""
    with _db(root) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO snapshots "
            "(checkpoint_id, thread_id, commit_hash, ts, marker) "
            "VALUES (?, ?, ?, datetime('now'), ?)",
            (checkpoint_id, thread_id, commit_hash, marker),
        )
        conn.commit()
        row = conn.execute(
            "SELECT checkpoint_id, thread_id, commit_hash, ts, marker FROM snapshots "
            "WHERE checkpoint_id = ?",
            (checkpoint_id,),
        ).fetchone()
    return {
        "checkpoint_id": row[0],
        "thread_id": row[1],
        "commit_hash": row[2],
        "ts": row[3],
        "marker": row[4],
    }


def snapshot(root: Path, thread_id: str, checkpoint_id: str) -> Optional[str]:
    """若项目目录有变更则 git 提交并记录映射，返回 commit_hash；无变更返回 None。

    git 命令失败（文件锁等）抛 GitCommandError（#200），op 指明失败步骤：
    add -A = 未暂存；commit = 已部分暂存。
    #216: add 前预检——自愈缺失 .gitignore（纯文件写）；运行时产物已被跟踪
    （活 SQLite/WAL/SHM、.env）则抛 TrackedRuntimeFilesError，不自动删文件/不改历史。
    """
    root = Path(root).resolve()
    if not (root / ".git").exists():
        return None
    ensure_gitignore(root)
    tracked = tracked_runtime_files(root)
    if tracked:
        raise TrackedRuntimeFilesError(tracked, root=str(root), op="add -A")
    if not _has_changes(root):
        return None

    # add 全部（.gitignore 已排除 sqlite/.env 等），再核对一次是否有实际变更
    commit_hash = _git_commit_all(root, f"javis {checkpoint_id}")
    if commit_hash is None:
        return None
    _record_snapshot(root, checkpoint_id, thread_id, commit_hash, "")
    return commit_hash


def auto_snapshot(
    root: Path,
    thread_id: str,
    checkpoint_id: str,
    *,
    marker: str = MARKER_AUTO,
    keep: Optional[int] = None,
) -> Optional[dict]:
    """#361: 回合边界快照（自动快照与 /undo 前备份共用）。

    - 脏树 → git add -A + commit（提交消息携带 marker，如 `jarvis-auto <cid>`）；
    - 干净树且 HEAD 存在 → 只记边界行（commit=HEAD，**不产生新提交**）；
    - 非 git 仓库 / 空仓库无 HEAD → None（静默跳过，调用方不阻断回合）。

    git 失败抛 GitCommandError / TrackedRuntimeFilesError（调用方只告警不阻断）。
    marker=MARKER_UNDO_PRE 时先删该线程旧备份行（undo/redo 单层栈）。
    keep 非 None 时把该线程 MARKER_AUTO 行修剪到最近 keep 条（#361 GC 上限，
    与 execution.checkpoint_keep 同源；手动行/备份行不动）。
    返回行 dict（多一个 committed: bool 表示本次是否真产生了提交）。
    """
    root = Path(root).resolve()
    if not (root / ".git").exists():
        return None
    ensure_gitignore(root)
    tracked = tracked_runtime_files(root)
    if tracked:
        raise TrackedRuntimeFilesError(tracked, root=str(root), op="add -A")

    committed = True
    commit: Optional[str] = None
    if _has_changes(root):
        commit = _git_commit_all(root, f"{marker} {checkpoint_id}")
    if commit is None:
        # 干净树（或 add 后无实际变更）：边界行 commit=HEAD；空仓库无 HEAD → 不记录
        try:
            commit = _git(root, "rev-parse", "HEAD")
        except subprocess.CalledProcessError:
            return None
        committed = False

    if marker == MARKER_UNDO_PRE:
        delete_snapshot_rows_by_marker(root, thread_id, MARKER_UNDO_PRE)
    row = _record_snapshot(root, checkpoint_id, thread_id, commit, marker)
    row["committed"] = committed
    if marker == MARKER_AUTO and keep is not None:
        prune_auto_snapshots(root, thread_id, keep)
    return row


def delete_snapshot_rows_by_marker(root: Path, thread_id: str, marker: str) -> int:
    """删除某会话指定 marker 的快照行（不改动 git 历史）；#361 备份单层栈用。"""
    if not _db_path(root).exists():
        return 0
    with _db(root) as conn:
        cur = conn.execute(
            "DELETE FROM snapshots WHERE thread_id = ? AND marker = ?",
            (thread_id, marker),
        )
        conn.commit()
        return cur.rowcount


def latest_snapshot_row(
    root: Path, thread_id: str, *, exclude_markers: tuple[str, ...] = ()
) -> Optional[dict]:
    """#361: 某会话最新快照行（插入序 = 时间序；可排除指定 marker）。

    映射库不存在 → None（**只读不建库**：消息层回落路径不得在任意目录创建
    git_mapping.sqlite）。/undo 目标搜索排除 MARKER_UNDO_PRE（备份不是回退目标）。
    """
    root = Path(root).resolve()
    if not _db_path(root).exists():
        return None
    query = (
        "SELECT checkpoint_id, thread_id, commit_hash, ts, marker FROM snapshots "
        "WHERE thread_id = ?"
    )
    params: list = [thread_id]
    if exclude_markers:
        query += " AND marker NOT IN (%s)" % ",".join("?" * len(exclude_markers))
        params.extend(exclude_markers)
    query += " ORDER BY rowid DESC LIMIT 1"
    with _db(root) as conn:
        row = conn.execute(query, params).fetchone()
    if row is None:
        return None
    return {
        "checkpoint_id": row[0],
        "thread_id": row[1],
        "commit_hash": row[2],
        "ts": row[3],
        "marker": row[4],
    }


def prune_auto_snapshots(root: Path, thread_id: str, keep: int) -> int:
    """#361 GC：该线程 MARKER_AUTO 行只保留最近 keep 条（手动行/备份行不动）。

    与 checkpoint GC（execution.checkpoint_keep）同上限：自动快照行随回合增长，
    超限修剪最旧行（对应 git commit 仍在历史，仅不再作为 /undo 目标）。
    返回删除行数；映射库不存在 → 0。
    """
    root = Path(root).resolve()
    keep = max(1, int(keep))
    if not _db_path(root).exists():
        return 0
    removed = 0
    with _db(root) as conn:
        rows = conn.execute(
            "SELECT rowid FROM snapshots WHERE thread_id = ? AND marker = ? "
            "ORDER BY rowid DESC",
            (thread_id, MARKER_AUTO),
        ).fetchall()
        doomed = [r[0] for r in rows[keep:]]
        for i in range(0, len(doomed), 500):
            chunk = doomed[i : i + 500]
            q = ", ".join("?" * len(chunk))
            with conn:
                conn.execute(f"DELETE FROM snapshots WHERE rowid IN ({q})", chunk)
        removed = len(doomed)
    return removed


def get_commit(root: Path, checkpoint_id: str) -> Optional[str]:
    """查映射表，返回 checkpoint 对应的 commit_hash。"""
    with _db(root) as conn:
        row = conn.execute(
            "SELECT commit_hash FROM snapshots WHERE checkpoint_id = ?",
            (checkpoint_id,),
        ).fetchone()
        return row[0] if row else None


def list_snapshots(root: Path) -> list[tuple[str, str, str, str, str]]:
    """列出全部快照 (checkpoint_id, thread_id, commit_hash, ts, marker)，从旧到新。

    #361: 第 5 元素 marker（''=手动 /snapshot；jarvis-auto=自动；jarvis-undo-pre=撤回前备份）。
    """
    with _db(root) as conn:
        return conn.execute(
            "SELECT checkpoint_id, thread_id, commit_hash, ts, marker FROM snapshots "
            "ORDER BY ts ASC, rowid ASC"
        ).fetchall()


def delete_snapshots_for_thread(root: Path, thread_id: str) -> int:
    """删除某会话在映射表中的文件快照记录（不改动 git 历史）。"""
    with _db(root) as conn:
        cur = conn.execute("DELETE FROM snapshots WHERE thread_id = ?", (thread_id,))
        conn.commit()
        return cur.rowcount


def resolve_commit(root: Path, raw: str) -> Optional[str]:
    """把用户输入（完整 checkpoint_id 或短 id 前缀）解析成 commit_hash。

    短 id = checkpoint_id 前缀；要求唯一匹配，多个匹配返回 None（歧义）。
    """
    with _db(root) as conn:
        exact = conn.execute(
            "SELECT commit_hash FROM snapshots WHERE checkpoint_id = ?", (raw,)
        ).fetchone()
        if exact:
            return exact[0]
        rows = conn.execute(
            "SELECT checkpoint_id, commit_hash FROM snapshots WHERE checkpoint_id LIKE ?",
            (raw + "%",),
        ).fetchall()
        if len(rows) == 1:
            return rows[0][1]
        return None


def snapshot_checkpoint_match(root: Path, raw: str) -> tuple[str, Optional[str]]:
    """#202: 把用户输入对照文件快照映射表，返回 (status, commit)。

    status in {"exact","unique","ambiguous","none"}：exact = 完整
    checkpoint_id；unique = 前缀单中；ambiguous = 前缀多中（不可执行）；none = 无记录。
    映射表不存在时全部返回 ("none", None)。
    """
    raw = (raw or "").strip()
    if not raw:
        return ("none", None)
    with _db(root) as conn:
        exact = conn.execute(
            "SELECT commit_hash FROM snapshots WHERE checkpoint_id = ?", (raw,)
        ).fetchone()
        if exact:
            return ("exact", exact[0])
        rows = conn.execute(
            "SELECT commit_hash FROM snapshots WHERE checkpoint_id LIKE ?",
            (raw + "%",),
        ).fetchall()
    if len(rows) == 1:
        return ("unique", rows[0][0])
    if rows:
        return ("ambiguous", None)
    return ("none", None)


def rollback(root: Path, checkpoint_id: str) -> Optional[str]:
    """按 checkpoint_id 回退项目文件到对应 commit，返回 commit_hash；找不到返回 None。"""
    root = Path(root).resolve()
    commit = get_commit(root, checkpoint_id)
    if commit is None:
        return None
    return rollback_commit(root, commit)


def rollback_commit(root: Path, commit: str) -> str:
    """按 commit_hash 回退项目文件到该提交，返回 commit_hash。

    git 失败抛 GitCommandError（携带 rc 与原始 stderr，#200）；由调用方
    （commands.rollback）输出可行动诊断，不自动重试破坏性 reset。
    #216: 运行时产物已被跟踪时先抛 TrackedRuntimeFilesError（reset --hard
    会覆盖活库 / 锁冲突），不自动删文件/不改历史。
    """
    root = Path(root).resolve()
    tracked = tracked_runtime_files(root)
    if tracked:
        raise TrackedRuntimeFilesError(tracked, root=str(root), op="reset --hard")
    try:
        _git(root, "reset", "--hard", commit)
    except subprocess.CalledProcessError as exc:
        raise GitCommandError(
            "reset --hard",
            exc.returncode,
            exc.stderr or "",
            commit=commit,
            root=str(Path(root).resolve()),
        ) from exc
    return commit