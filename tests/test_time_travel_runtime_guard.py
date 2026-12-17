"""#216: /snapshot 与 /rollback 的运行时数据库隔离预检（#216 主交付②）.

Seams:
- time_travel.tracked_runtime_files：git ls-files × runtime_ignore_rules（git 失败/非仓 → []）；
- time_travel.snapshot / rollback_commit：已跟踪运行时产物 → TrackedRuntimeFilesError
  （不自动删文件、不改 git 历史、reset 未执行）；
- .gitignore 自愈：缺失时 snapshot 补规则，活 SQLite/WAL/SHM 不再被 git add -A 收编；
- Windows 文件锁（msvcrt.locking）下预检仍拦截；
- commands.snapshot / commands.rollback 层可行动诊断文案（含 git rm --cached 指引）；
- commands.list_snapshots：GC 掉 commit 的行尾 ⚠ 标注（commits_existing 判定）.

目录纪律（本机禁用 pytest tmp_path）：%TEMP% 自建目录 + uuid + finally rmtree（git 只读 objects 解锁）.
"""
import os
import shutil
import sqlite3
import stat
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import commands, time_travel


def _dir(tag: str) -> Path:
    base = Path(os.environ.get("TEMP") or os.environ.get("TMP") or r"C:\Windows\TEMP")
    root = base / f"jarvis-t216-gc-{tag}-{uuid.uuid4().hex[:8]}"
    root.mkdir(parents=True)
    return root


def _rmtree(path: Path) -> None:
    def _onerror(func, p, exc):
        try:
            os.chmod(p, stat.S_IWRITE)
        except OSError:
            return
        try:
            func(p)
        except OSError:
            pass

    shutil.rmtree(path, ignore_errors=True, onerror=_onerror)


def _git(root: Path, *args: str) -> None:
    r = subprocess.run(list(args), cwd=str(root), capture_output=True, text=True)
    assert r.returncode == 0, f"{args} failed: {r.stderr}"


def _init_repo(root: Path) -> None:
    (root / "file.txt").write_text("v1", encoding="utf-8")
    _git(root, "git", "init", "-q")
    _git(root, "git", "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _git(root, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")


def _head(root: Path) -> str:
    r = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True)
    assert r.returncode == 0
    return r.stdout.strip()


def _track_runtime_files(root: Path, force: bool = False) -> None:
    """把基础运行时产物全部 commit 进 git（模拟 6938944 事故现场）；force=True 时 git add -f 绕过 .gitignore."""
    cp = root / ".jarvis" / "checkpoints"
    cp.mkdir(parents=True, exist_ok=True)
    (root / ".env").write_text("SECRET=1", encoding="utf-8")
    (cp / "checkpoints.sqlite").write_bytes(b"SQLITE-fake")
    (cp / "checkpoints.sqlite-wal").write_bytes(b"wal")
    (cp / "checkpoints.sqlite-shm").write_bytes(b"shm")
    mem = root / ".jarvis" / "memory"
    mem.mkdir(parents=True, exist_ok=True)
    (mem / "notes.md").write_text("m", encoding="utf-8")
    legacy = root / "memory"
    legacy.mkdir(parents=True, exist_ok=True)
    (legacy / "notes.md").write_text("m", encoding="utf-8")
    _git(root, "git", "add", *(["-f"] if force else []), "-A")
    _git(root, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "track-runtime")


def _live_checkpoint_db(root: Path) -> sqlite3.Connection:
    """活 SQLite（WAL 模式）保持 open —— 模拟运行中的应用持有文件锁；替换掉假跟踪文件（tracked 判定走 git index，不受影响）."""
    cp = root / ".jarvis" / "checkpoints"
    cp.mkdir(parents=True, exist_ok=True)
    db = cp / "checkpoints.sqlite"
    if db.exists():
        db.unlink()
    conn = sqlite3.connect(str(db))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (x INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO t (x) VALUES (1)")
    conn.commit()
    return conn


class _FakeAgent:
    def __init__(self, cids) -> None:
        self._cids = list(cids)

    def get_state(self, config):
        cid = self._cids[-1] if self._cids else "c-live"
        return SimpleNamespace(config={"configurable": {"checkpoint_id": cid}})

    def get_state_history(self, config=None):
        for cid in self._cids:
            yield SimpleNamespace(
                config={"configurable": {"checkpoint_id": cid}},
                metadata={"source": "input"},
            )


def _orphan_and_gc(root: Path) -> None:
    """把 HEAD 的旧历史孤儿化并 gc --prune=now（旧 commit 从 git 历史消失）."""
    _git(root, "git", "checkout", "-q", "--orphan", "tmp")
    _git(root, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "orphan")
    _git(root, "git", "branch", "-qf", "master", "tmp")
    _git(root, "git", "checkout", "-q", "master")
    _git(root, "git", "branch", "-qD", "tmp")
    _git(root, "git", "reflog", "expire", "--expire=now", "--all")
    _git(root, "git", "gc", "-q", "--prune=now")


# --- tracked_runtime_files ---


def test_tracked_clean_repo_returns_empty() -> None:
    root = _dir("tracked-clean")
    try:
        _init_repo(root)
        assert time_travel.tracked_runtime_files(root) == []
    finally:
        _rmtree(root)


def test_tracked_lists_all_tracked_runtime_rules() -> None:
    root = _dir("tracked-all")
    try:
        _init_repo(root)
        _track_runtime_files(root)
        found = time_travel.tracked_runtime_files(root)
        for expect in (
            ".env",
            ".jarvis/checkpoints/checkpoints.sqlite",
            ".jarvis/checkpoints/checkpoints.sqlite-wal",
            ".jarvis/checkpoints/checkpoints.sqlite-shm",
            ".jarvis/memory/notes.md",
            "memory/notes.md",
        ):
            assert expect in found, expect
    finally:
        _rmtree(root)


def test_tracked_non_git_dir_returns_empty() -> None:
    root = _dir("tracked-nongit")
    try:
        (root / ".env").write_text("x", encoding="utf-8")
        assert time_travel.tracked_runtime_files(root) == []
    finally:
        _rmtree(root)


def test_tracked_git_failure_returns_empty(monkeypatch) -> None:
    root = _dir("tracked-fail")
    try:
        _init_repo(root)
        _track_runtime_files(root)
        monkeypatch.setattr(
            time_travel, "_git", lambda *a, **k: (_ for _ in ()).throw(subprocess.CalledProcessError(1, "git"))
        )
        assert time_travel.tracked_runtime_files(root) == []
    finally:
        _rmtree(root)


# --- snapshot / rollback_commit 预检拦截 ---


def test_snapshot_blocked_when_runtime_tracked_with_live_db() -> None:
    """活 SQLite（WAL open）+ 已跟踪运行时产物：snapshot 预检先于 git add 拦截，HEAD 与文件不动."""
    root = _dir("snap-blocked")
    conn = None
    try:
        _init_repo(root)
        _track_runtime_files(root)
        conn = _live_checkpoint_db(root)
        head_before = _head(root)
        db = root / ".jarvis" / "checkpoints" / "checkpoints.sqlite"
        with pytest.raises(time_travel.TrackedRuntimeFilesError) as exc_info:
            time_travel.snapshot(root, "t1", "c-x")
        exc = exc_info.value
        assert exc.op == "add -A"
        assert any(f.endswith("checkpoints.sqlite") for f in exc.files)
        assert _head(root) == head_before, "HEAD 未被改动"
        assert db.is_file() and (root / ".env").is_file(), "文件未被删除"
        assert conn.execute("SELECT x FROM t").fetchone() == (1,)
    finally:
        if conn is not None:
            conn.close()
        _rmtree(root)


def test_rollback_commit_blocked_when_runtime_tracked() -> None:
    root = _dir("rb-blocked")
    try:
        _init_repo(root)
        commit0 = _head(root)
        _track_runtime_files(root)
        head_after = _head(root)
        with pytest.raises(time_travel.TrackedRuntimeFilesError) as exc_info:
            time_travel.rollback_commit(root, commit0)
        exc = exc_info.value
        assert exc.op == "reset --hard"
        assert _head(root) == head_after, "reset 未执行"
        assert (root / ".jarvis" / "checkpoints" / "checkpoints.sqlite").is_file()
    finally:
        _rmtree(root)


def test_windows_lock_does_not_bypass_precheck() -> None:
    """Windows 文件锁场景：活动库文件被 msvcrt.locking 持有，预检仍先于任何 git 操作拦截."""
    pytest.importorskip("msvcrt")
    if os.name != "nt":
        pytest.skip("Windows-only 文件锁用例")
    import msvcrt
    root = _dir("winlock")
    try:
        _init_repo(root)
        commit0 = _head(root)
        _track_runtime_files(root)
        head_after = _head(root)
        db = root / ".jarvis" / "checkpoints" / "checkpoints.sqlite"
        fd = os.open(str(db), os.O_RDWR)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1024)
        try:
            with pytest.raises(time_travel.TrackedRuntimeFilesError) as exc_info:
                time_travel.rollback_commit(root, commit0)
            assert exc_info.value.op == "reset --hard"
            assert _head(root) == head_after
        finally:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1024)
            os.close(fd)
    finally:
        _rmtree(root)


# --- .gitignore 自愈 ---


def test_snapshot_self_heals_missing_gitignore() -> None:
    root = _dir("selfheal")
    conn = None
    try:
        _init_repo(root)
        assert not (root / ".gitignore").exists()
        conn = _live_checkpoint_db(root)
        commit = time_travel.snapshot(root, "t1", "c-a")
        assert commit
        gi = (root / ".gitignore").read_text(encoding="utf-8")
        assert ".jarvis/checkpoints/" in gi
        r = subprocess.run(["git", "-C", str(root), "ls-files"], capture_output=True, text=True)
        tracked = set(r.stdout.split())
        for bad in (
            ".jarvis/checkpoints/checkpoints.sqlite",
            ".jarvis/checkpoints/checkpoints.sqlite-wal",
            ".jarvis/checkpoints/checkpoints.sqlite-shm",
        ):
            assert bad not in tracked, bad
        assert ".gitignore" in tracked and "file.txt" in tracked
        assert time_travel.snapshot(root, "t1", "c-b") is None, "无变更 → None（幂等）"
        conn.close()
    finally:
        if conn is not None:
            conn.close()
        _rmtree(root)


# --- commits_existing ---


def test_commits_existing_real_and_gc() -> None:
    root = _dir("cexist")
    try:
        _init_repo(root)
        c1 = _head(root)
        (root / "file.txt").write_text("v2", encoding="utf-8")
        _git(root, "git", "add", "-A")
        _git(root, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "v2")
        c2 = _head(root)
        assert time_travel.commits_existing(root, [c1, c2]) == {c1, c2}
        _orphan_and_gc(root)
        s_head = _head(root)
        assert time_travel.commits_existing(root, [c1, c2]) == set(), "孤儿化 + gc 后 c1/c2 均被 prune"
        assert time_travel.commits_existing(root, [s_head]) == {s_head}
    finally:
        _rmtree(root)


def test_commits_existing_empty_list_returns_empty_set() -> None:
    root = _dir("cexist-empty")
    try:
        _init_repo(root)
        assert time_travel.commits_existing(root, []) == set()
    finally:
        _rmtree(root)


def test_commits_existing_non_git_returns_none() -> None:
    root = _dir("cexist-nongit")
    try:
        assert time_travel.commits_existing(root, ["abc123"]) is None
    finally:
        _rmtree(root)


def test_commits_existing_git_failure_returns_none(monkeypatch) -> None:
    root = _dir("cexist-fail")
    try:
        _init_repo(root)
        commit0 = _head(root)
        monkeypatch.setattr(
            subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="boom")
        )
        assert time_travel.commits_existing(root, [commit0]) is None
    finally:
        _rmtree(root)


# --- commands.list_snapshots ⚠ 标注 ---


def test_list_snapshots_marks_gc_commits(monkeypatch) -> None:
    """side 分支上的快照 commit 被 gc prune 后行尾 ⚠；master 祖先快照存活不标注；无法判定（None）不标注."""
    root = _dir("snaplist")
    try:
        _init_repo(root)
        (root / "file.txt").write_text("v2", encoding="utf-8")
        commit_a = time_travel.snapshot(root, "t1", "c-a")
        assert commit_a
        (root / "file.txt").write_text("v3", encoding="utf-8")
        _git(root, "git", "add", "-A")
        _git(root, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "v3")
        _git(root, "git", "checkout", "-q", "-b", "side", commit_a)
        (root / "file.txt").write_text("v2b", encoding="utf-8")
        commit_b = time_travel.snapshot(root, "t1", "c-b")
        assert commit_b
        _git(root, "git", "checkout", "-q", "master")
        _git(root, "git", "branch", "-qD", "side")
        _git(root, "git", "reflog", "expire", "--expire=now", "--all")
        _git(root, "git", "gc", "-q", "--prune=now")
        monkeypatch.setattr(commands, "project_root", lambda: root)
        text = commands.list_snapshots()
        lines_a = [ln for ln in text.splitlines() if f"commit {commit_a[:10]}" in ln]
        assert len(lines_a) == 1 and "⚠" not in lines_a[0]
        lines_b = [ln for ln in text.splitlines() if f"commit {commit_b[:10]}" in ln]
        assert len(lines_b) == 1 and "⚠" in lines_b[0]
        monkeypatch.setattr(time_travel, "commits_existing", lambda r, commits: None)
        assert "⚠" not in commands.list_snapshots()
    finally:
        _rmtree(root)


# --- commands 层诊断文案 ---


def test_commands_snapshot_tracked_text(monkeypatch) -> None:
    root = _dir("cmd-snap")
    conn = None
    try:
        _init_repo(root)
        _track_runtime_files(root)
        head_after = _head(root)
        conn = _live_checkpoint_db(root)
        monkeypatch.setattr(commands, "project_root", lambda: root)
        text = commands.snapshot(_FakeAgent(["c-x"]), "t1")
        assert "git rm --cached" in text
        assert "checkpoints.sqlite" in text
        assert "确认工作区干净后重跑 /snapshot。" in text
        assert _head(root) == head_after
        assert conn.execute("SELECT x FROM t").fetchone() == (1,)
    finally:
        if conn is not None:
            conn.close()
        _rmtree(root)


def test_commands_rollback_tracked_text(monkeypatch) -> None:
    root = _dir("cmd-rb")
    try:
        _init_repo(root)
        (root / "file.txt").write_text("v2", encoding="utf-8")
        c1 = time_travel.snapshot(root, "t1", "c-x")
        assert c1
        _track_runtime_files(root, force=True)
        head_after = _head(root)
        monkeypatch.setattr(commands, "project_root", lambda: root)
        text = commands.rollback(_FakeAgent(["c-x"]), "t1", "c-x", vault_path=None)
        assert "git rm --cached" in text
        assert "注意：会话层可用 /replay 对齐，但项目文件层本次未回退。" in text
        assert "已回退项目文件到" not in text
        assert _head(root) == head_after
    finally:
        _rmtree(root)
