"""Time Travel 文件回退层（git 快照 + 映射表）。

会话回退由 checkpointer 原生完成（见 main.py 的 /replay /fork）；
本模块负责**文件状态回退**（设计文档 §10.3）：
- snapshot：项目目录有变更时，git add -A + commit，并记录 {thread_id, checkpoint_id, commit_hash}。
- rollback：按 checkpoint_id 找到对应 commit，git reset --hard 对齐会话回退。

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

from src.project_paths import resolve_checkpoint_db

DB_NAME = "git_mapping.sqlite"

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


def snapshot(root: Path, thread_id: str, checkpoint_id: str) -> Optional[str]:
    """若项目目录有变更则 git 提交并记录映射，返回 commit_hash；无变更返回 None。

    git 命令失败（文件锁等）抛 GitCommandError（#200），op 指明失败步骤：
    add -A = 未暂存；commit = 已部分暂存。
    """
    root = Path(root).resolve()
    if not (root / ".git").exists():
        return None
    if not _has_changes(root):
        return None

    def _run(op: str, *args: str) -> str:
        """执行一步 git；失败转 GitCommandError（携带 op/rc/原始 stderr）。"""
        try:
            return _git(root, *args)
        except subprocess.CalledProcessError as exc:
            raise GitCommandError(
                op, exc.returncode, exc.stderr or "", root=str(root)
            ) from exc

    # add 全部（.gitignore 已排除 sqlite/.env 等），再核对一次是否有实际变更
    _run("add -A", "add", "-A")
    if not _has_changes(root):
        return None
    _run("commit", "commit", "-m", f"javis {checkpoint_id}")
    commit_hash = _run("rev-parse", "rev-parse", "HEAD")

    with _db(root) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO snapshots VALUES (?, ?, ?, datetime('now'))",
            (checkpoint_id, thread_id, commit_hash),
        )
        conn.commit()
    return commit_hash


def get_commit(root: Path, checkpoint_id: str) -> Optional[str]:
    """查映射表，返回 checkpoint 对应的 commit_hash。"""
    with _db(root) as conn:
        row = conn.execute(
            "SELECT commit_hash FROM snapshots WHERE checkpoint_id = ?",
            (checkpoint_id,),
        ).fetchone()
        return row[0] if row else None


def list_snapshots(root: Path) -> list[tuple[str, str, str, str]]:
    """列出全部快照 (checkpoint_id, thread_id, commit_hash, ts)，从旧到新。"""
    with _db(root) as conn:
        return conn.execute(
            "SELECT checkpoint_id, thread_id, commit_hash, ts FROM snapshots "
            "ORDER BY ts ASC"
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
    """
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