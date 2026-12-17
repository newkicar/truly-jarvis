"""#200: time_travel / /snapshot / /rollback git 失败边界。

Seams:
- time_travel.GitCommandError：git 子进程失败（rc≠0）携带 op/rc/原始
  stderr/疑似被锁文件，不再把裸 CalledProcessError traceback 漏进 CLI。
- commands.snapshot / commands.rollback：git 失败 → 可行动诊断文本
  （中间状态 + 疑似被锁文件 + 原始 stderr + 不自动重试）；rollback 失败
  跳过 Inbox/Reports 还原（避免文件/会话 split-brain）。

目录纪律（本机禁用 pytest tmp_path）：%TEMP% 下自建目录，finally rmtree 清理。
"""
import itertools
import os
import shutil
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import commands, time_travel


def _rmtree(path: Path) -> None:
    """rmtree + Windows 只读属性清除。

    git loose objects 在 Windows 上是只读文件；shutil.rmtree 不解锁直接
    PermissionError（WinError 5），残留目录会让下次运行的 root.mkdir
    炸掉。onerror 清 FILE_ATTRIBUTE_READONLY 后重试，全程静默兜底。
    """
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

_workdir_seq = itertools.count(1)


def _workdir(name: str) -> Path:
    """%TEMP% 下自管工作目录（不用 tmp_path）。

    目录名带 pid + 自增序号：每次运行都是全新目录，不受上次残留（只读
    git objects / 未释放句柄）影响；finally 里 _rmtree 是 best-effort
    清理，失败留残留不阻塞后续运行。"""
    base = Path(os.environ.get("TEMP") or os.environ.get("TMP") or r"C:\Windows\TEMP")
    root = base / f"jarvis-t200-{name}-{os.getpid()}-{next(_workdir_seq)}"
    root.mkdir(parents=True)
    return root


def _init_repo(root: Path) -> None:
    """git init + 首个 commit（同 tests/test_time_travel.py 约定）。"""
    (root / "file.txt").write_text("v1", encoding="utf-8")
    for cmd in (
        ["git", "init", "-q"],
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A"],
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
    ):
        r = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True)
        assert r.returncode == 0, f"{cmd} failed: {r.stderr}"


class _FakeGit:
    """monkeypatch subprocess.run：命中 trigger 词 → CalledProcessError(rc)。

    status --porcelain 默认返回脏内容（dirty_status），保证 snapshot 流程
    走到真正失败的 git 步骤。
    """

    def __init__(self, trigger, stderr, returncode=128, dirty_status=True):
        self.trigger = trigger
        self.stderr = stderr
        self.returncode = returncode
        self.dirty_status = dirty_status
        self.calls = []

    def __call__(self, cmd, *args, **kwargs):
        self.calls.append([str(c) for c in cmd])
        joined = " ".join(str(c) for c in cmd)
        if all(t in joined for t in self.trigger):
            raise subprocess.CalledProcessError(
                self.returncode, cmd, output="", stderr=self.stderr
            )
        stdout = ""
        if self.dirty_status and "status" in joined and "--porcelain" in joined:
            stdout = " M file.txt\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")


# ---- GitCommandError 单元层 ------------------------------------------------------


def test_rollback_commit_real_git_failure_raises_git_command_error():
    """真 git：reset --hard 到不存在的 ref → GitCommandError（rc=128、stderr 非空）。"""
    root = _workdir("realfail")
    try:
        _init_repo(root)
        bad = "dead" * 10
        with pytest.raises(time_travel.GitCommandError) as ei:
            time_travel.rollback_commit(root, bad)
        err = ei.value
        assert err.op == "reset --hard"
        assert err.returncode == 128
        assert err.stderr.strip()
        assert err.commit == bad
    finally:
        _rmtree(root)


def test_rollback_commit_error_carries_locked_files(monkeypatch):
    """伪造 reset 128：op/rc/原始 stderr/locked_files 全携带（疑似锁文件去重）。"""
    root = _workdir("giterr")
    try:
        _init_repo(root)
        stderr = (
            "fatal: unable to unlink 'checkpoints/git_mapping.sqlite-wal': Permission denied\n"
            "fatal: cannot remove 'checkpoints/git_mapping.sqlite-wal': Permission denied"
        )
        monkeypatch.setattr(subprocess, "run", _FakeGit(("reset", "--hard"), stderr))
        with pytest.raises(time_travel.GitCommandError) as ei:
            time_travel.rollback_commit(root, "deadbeef")
        err = ei.value
        assert err.op == "reset --hard"
        assert err.returncode == 128
        assert "unable to unlink" in err.stderr
        assert err.locked_files == ["checkpoints/git_mapping.sqlite-wal"]
    finally:
        _rmtree(root)


def test_snapshot_commit_failure_raises_git_command_error(monkeypatch):
    """伪造 commit 失败：snapshot 抛 GitCommandError(op='commit')。"""
    root = _workdir("snapfail")
    try:
        _init_repo(root)
        monkeypatch.setattr(
            subprocess, "run",
            _FakeGit(("commit",), "fatal: unable to unlink 'a.txt': Permission denied"),
        )
        with pytest.raises(time_travel.GitCommandError) as ei:
            time_travel.snapshot(root, "t1", "c-x")
        assert ei.value.op == "commit"
        assert ei.value.returncode == 128
        assert ei.value.locked_files == ["a.txt"]
    finally:
        _rmtree(root)


# ---- 命令层 ---------------------------------------------------------------------


def _setup_rollback(monkeypatch, root, trigger_stderr):
    """真实快照建映射（c-d00d → commit）；再伪造 reset --hard 失败并打补丁。"""
    (root / "file.txt").write_text("v2", encoding="utf-8")
    commit = time_travel.snapshot(root, "t1", "c-d00d")
    assert commit
    monkeypatch.setattr(subprocess, "run", _FakeGit(("reset", "--hard"), trigger_stderr))
    # #202 起 rollback 走 _rollback_resolve（序号 → boundary_checkpoints）；
    # patch 数字序号解析 seam，保留 c-d00d → commit 映射（由上面 snapshot 建立）。
    monkeypatch.setattr(
        commands,
        "boundary_checkpoints",
        lambda agent, thread_id: [
            SimpleNamespace(config={"configurable": {"checkpoint_id": "c-d00d"}})
        ],
    )
    monkeypatch.setattr(commands, "project_root", lambda: root)


def test_rollback_command_git_failure_returns_actionable_text(monkeypatch):
    root = _workdir("cmd-rollback")
    try:
        _init_repo(root)
        _setup_rollback(
            monkeypatch,
            root,
            "fatal: unable to unlink 'checkpoints/git_mapping.sqlite-wal': Permission denied",
        )
        out = commands.rollback(None, "t1", "1", vault_path=None)
        assert isinstance(out, str)
        assert "回退失败" in out
        assert "rc=128" in out
        assert "checkpoints/git_mapping.sqlite-wal" in out
        assert "部分变更" in out
        assert "git status" in out
        assert "不会自动重试" in out
        assert "已回退项目文件到" not in out  # 不谎报成功
    finally:
        _rmtree(root)


def test_rollback_git_failure_skips_inbox_restore(monkeypatch):
    """vault_path 在场时 git 失败仍跳过 Inbox/Reports 还原（避免 split-brain）。"""
    root = _workdir("cmd-inbox")
    try:
        _init_repo(root)
        _setup_rollback(
            monkeypatch,
            root,
            "fatal: unable to unlink 'checkpoints/git_mapping.sqlite-wal': Permission denied",
        )
        state = {}

        def _never(*_a, **_k):
            state["called"] = True

        monkeypatch.setattr("src.inbox_snapshots.restore_inbox_for_rollback", _never)
        out = commands.rollback(None, "t1", "1", vault_path=Path(root) / "vault")
        assert "回退失败" in out
        assert "Inbox/Reports 还原:" not in out  # 成功路径的前缀不存在
        assert not state.get("called")
        assert "项目文件层本次未回退" in out
    finally:
        _rmtree(root)


def test_snapshot_command_git_failure_returns_actionable_text(monkeypatch):
    root = _workdir("cmd-snapshot")
    try:
        _init_repo(root)
        (root / "file.txt").write_text("v2", encoding="utf-8")
        monkeypatch.setattr(
            subprocess, "run",
            _FakeGit(("commit",), "fatal: unable to unlink 'file.txt': Permission denied"),
        )
        monkeypatch.setattr(commands, "project_root", lambda: root)
        agent = SimpleNamespace(
            get_state=lambda cfg: SimpleNamespace(
                config={"configurable": {"checkpoint_id": "c-snap"}}
            )
        )
        out = commands.snapshot(agent, "t1")
        assert isinstance(out, str)
        assert "快照失败（git commit rc=128）" in out
        assert "已部分暂存" in out
        assert "git status" in out
        assert "file.txt" in out
        assert "不会自动重试" in out
        assert "已记录文件快照" not in out
    finally:
        _rmtree(root)


def test_rollback_commit_success_regression():
    """成功路径不受影响：快照 → 改动 → rollback_commit 恢复文件。"""
    root = _workdir("success")
    try:
        _init_repo(root)
        (root / "file.txt").write_text("v2", encoding="utf-8")
        commit = time_travel.snapshot(root, "t1", "c-ok")
        assert commit
        (root / "file.txt").write_text("v3", encoding="utf-8")
        assert time_travel.rollback_commit(root, commit) == commit
        assert (root / "file.txt").read_text(encoding="utf-8") == "v2"
    finally:
        _rmtree(root)
