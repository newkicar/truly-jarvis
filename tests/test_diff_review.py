"""Issue #110: /diff 会话文件变更审查（diff_review + /diff dispatch + GUI 入口）。

测试纪律：禁用 tmp_path（基 temp 目录 WinError 5 中毒）；scratch git 仓库
建在 .scratch/diff-review-tmp/<uuid12>，fixture teardown 清理。
"""
import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from src import commands, time_travel  # noqa: E402

_SCRATCH_DIR = Path(__file__).resolve().parents[1] / ".scratch" / "diff-review-tmp"


def _make_repo() -> Path:
    root = _SCRATCH_DIR / uuid.uuid4().hex[:12]
    root.mkdir(parents=True)
    (root / "a.txt").write_text("line1\nline2\nline3\n", encoding="utf-8")
    (root / "c.txt").write_text("bye\n", encoding="utf-8")
    (root / ".gitignore").write_text("checkpoints/\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=JARVIS",
            "-c",
            "user.email=jarvis@local",
            "commit",
            "-qm",
            "init",
        ],
        cwd=root,
        check=True,
    )
    return root


@pytest.fixture
def repo(monkeypatch):
    root = _make_repo()
    monkeypatch.setattr(commands, "project_root", lambda: root)
    yield root
    shutil.rmtree(root, ignore_errors=True)


def _make_baseline(root: Path) -> None:
    (root / "a.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    assert time_travel.snapshot(root, "t1", "cp000000000001") is not None


def test_diff_dirty_tree_list(repo):
    _make_baseline(repo)
    (repo / "a.txt").write_text("alpha\nBETA2\ngamma\ndelta\n", encoding="utf-8")
    (repo / "c.txt").unlink()
    (repo / "new.txt").write_text("hello\n", encoding="utf-8")
    text = commands.diff_review()
    assert "M  a.txt" in text
    assert "D  c.txt" in text
    assert "A  new.txt（未跟踪）" in text
    assert "/diff <file>" in text


def test_diff_no_baseline(repo):
    text = commands.diff_review()
    assert "/snapshot" in text
    assert "基线" in text


def test_diff_single_modified_file(repo):
    _make_baseline(repo)
    (repo / "a.txt").write_text("alpha\nBETA2\ngamma\ndelta\n", encoding="utf-8")
    text = commands.diff_review("a.txt")
    assert "- beta" in text
    assert "+ BETA2" in text
    assert "+ delta" in text
    assert "改 1 行" in text
    assert "增 1 行" in text


def test_diff_new_file(repo):
    _make_baseline(repo)
    (repo / "brand.txt").write_text("n1\nn2\n", encoding="utf-8")
    text = commands.diff_review("brand.txt")
    assert "+ n1" in text
    assert "+ n2" in text
    assert "增 2 行" in text


def test_diff_unchanged_file(repo):
    _make_baseline(repo)
    text = commands.diff_review("a.txt")
    assert "（无差异）" in text
    assert "+ " not in text
    assert "- " not in text


def test_diff_dispatch(repo):
    text, tid, replay_id = commands.dispatch_command(None, "t", "/diff a.txt b.txt")
    assert text == "用法: /diff [file]"
    assert tid is None and replay_id is None
    text2, _, _ = commands.dispatch_command(None, "t", "/diff")
    assert "/snapshot" in text2
