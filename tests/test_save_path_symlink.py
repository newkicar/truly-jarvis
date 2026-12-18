"""#242 save_path 解析后真实目标复检：symlink/junction 逃逸拒绝、普通子目录放行。

验收覆盖（issue_242_body）：
- vault Inbox -> Notes symlink 拒绝；普通 Inbox/Reports 子目录可用；
- workspace 子目录 -> project_root 外部 symlink 拒绝（workspace: 与裸相对）；
- symlink 目标变化 / 父目录不存在 / 根目录自身为 symlink 各有用例；
- 越界目标未创建任何产物，原有文件哈希不变；
- Windows CI 以 junction 兜底覆盖，Linux CI 以 symlink 覆盖，均不支持则 skip。

目录纪律：自建 gettempdir 目录（不用 tmp_path，本机 pytest 基础 temp 曾 WinError 5 中毒）。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

import pytest

from src import scheduler
from tests.conftest import make_fake_config


def _new_roots() -> tuple[Path, Path]:
    stem = f"jarvis_symlink_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    parent = Path(tempfile.gettempdir())
    base = parent / stem
    side = parent / (stem + "-side")
    base.mkdir(parents=True)
    side.mkdir()
    return base, side


@pytest.fixture()
def roots():
    b, s = _new_roots()
    yield b, s
    shutil.rmtree(b, ignore_errors=True)
    shutil.rmtree(s, ignore_errors=True)


def _link_dir(target: Path, link: Path) -> None:
    """建目录 symlink；Windows 环境不支持时降级 junction（mklink /J）；都不行则 skip。"""
    target = target.resolve()
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except OSError:
        pass
    if os.name == "nt":
        r = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
        )
        if r.returncode == 0 and link.is_dir():
            return
    pytest.skip("环境不支持目录 symlink/junction")


def _unlink_dir_link(link: Path) -> None:
    """移除目录 symlink；Windows junction 走 rmdir 摘挂载点（不跟随目标）。"""
    try:
        link.unlink()
    except OSError:
        os.rmdir(link)


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_vault_inbox_to_notes_symlink_rejected(roots):
    base, _side = roots
    vault = base / "vault"
    inbox, notes = vault / "Inbox", vault / "Notes"
    inbox.mkdir(parents=True)
    notes.mkdir()
    seed = notes / "seed.txt"
    seed.write_text("keep me", encoding="utf-8")
    seed_sha = _sha(seed)
    _link_dir(notes, inbox / "alias")
    cfg = make_fake_config(base)
    with pytest.raises(scheduler.ScheduleConfigError, match="symlink/junction"):
        scheduler.resolve_save_path(cfg, "vault:Inbox/alias")
    # 越界目标未创建新文件/目录，原有文件哈希不变
    assert list(notes.iterdir()) == [seed]
    assert _sha(seed) == seed_sha


def test_vault_symlink_outside_root_rejected(roots):
    base, side = roots
    (base / "vault" / "Inbox").mkdir(parents=True)
    _link_dir(side, base / "vault" / "Inbox" / "alias")
    cfg = make_fake_config(base)
    with pytest.raises(scheduler.ScheduleConfigError, match="逃逸真实根"):
        scheduler.resolve_save_path(cfg, "vault:Inbox/alias")
    assert not list(side.rglob("*"))


def test_parent_symlink_new_child_escape_rejected(roots):
    base, _side = roots
    vault = base / "vault"
    inbox, notes = vault / "Inbox", vault / "Notes"
    inbox.mkdir(parents=True)
    notes.mkdir()
    _link_dir(notes, inbox / "realdir")
    cfg = make_fake_config(base)
    with pytest.raises(scheduler.ScheduleConfigError, match="symlink/junction"):
        scheduler.resolve_save_path(cfg, "vault:Inbox/realdir/newsub")
    assert not (notes / "newsub").exists()


def test_plain_inbox_reports_subdirs_ok(roots):
    base, _side = roots
    vault = base / "vault"
    sub = vault / "Inbox" / "Sub"
    sub.mkdir(parents=True)
    (vault / "Reports").mkdir()
    cfg = make_fake_config(base)
    assert scheduler.resolve_save_path(cfg, "vault:Inbox/Sub") == sub.resolve()
    assert scheduler.resolve_save_path(cfg, "vault:Reports") == (vault / "Reports").resolve()
    # 不存在的新建子目录（父链为真实目录）= 合法，且不代建
    got = scheduler.resolve_save_path(cfg, "vault:Inbox/NewChild")
    assert got == (vault / "Inbox" / "NewChild").resolve()
    assert not got.exists()


def test_workspace_and_bare_symlink_outside_rejected(roots):
    base, side = roots
    (base / "out").mkdir()
    _link_dir(side, base / "out" / "escape")
    cfg = make_fake_config(base)
    for raw in ("workspace:out/escape", "out/escape"):
        with pytest.raises(scheduler.ScheduleConfigError, match="逃逸真实根"):
            scheduler.resolve_save_path(cfg, raw)
    assert not list(side.rglob("*"))


def test_missing_nested_parents_resolve_safely(roots):
    base, _side = roots
    (base / "vault" / "Inbox").mkdir(parents=True)
    cfg = make_fake_config(base)
    got = scheduler.resolve_save_path(cfg, "vault:Inbox/Deep/Nested")
    assert got == (base / "vault" / "Inbox" / "Deep" / "Nested").resolve()
    assert not got.exists()
    got2 = scheduler.resolve_save_path(cfg, "brand/new/dir")
    assert got2 == (base / "brand" / "new" / "dir").resolve()


def test_vault_root_itself_symlink_consistent(roots):
    base, _side = roots
    realvault = base / "realvault"
    (realvault / "Inbox").mkdir(parents=True)
    _link_dir(realvault, base / "vault")  # base/vault 本身 = symlink/junction → 真实 vault
    cfg = make_fake_config(base)
    assert cfg.vault_path == base / "vault"
    got = scheduler.resolve_save_path(cfg, "vault:Inbox/Sub")
    assert got == (realvault / "Inbox" / "Sub").resolve()


def test_symlink_target_change_revalidated(roots):
    base, _side = roots
    vault = base / "vault"
    reala = vault / "Inbox" / "realA"
    reala.mkdir(parents=True)
    notes = vault / "Notes"
    notes.mkdir()
    link = vault / "Inbox" / "alias"
    _link_dir(reala, link)
    cfg = make_fake_config(base)
    # 指向可写区内真实目录 = 放行
    assert scheduler.resolve_save_path(cfg, "vault:Inbox/alias") == reala.resolve()
    # 目标变化 → 复检跟随当前目标（无缓存）
    _unlink_dir_link(link)
    _link_dir(notes, link)
    with pytest.raises(scheduler.ScheduleConfigError, match="symlink/junction"):
        scheduler.resolve_save_path(cfg, "vault:Inbox/alias")
    assert not list(notes.iterdir())


def test_kernel_fails_before_start_on_escape(roots):
    base, _side = roots
    vault = base / "vault"
    inbox, notes = vault / "Inbox", vault / "Notes"
    inbox.mkdir(parents=True)
    notes.mkdir()
    _link_dir(notes, inbox / "alias")
    cfg = make_fake_config(base)
    task = {"id": "t-esc", "task": "调研 x", "save_path": "vault:Inbox/alias"}
    with pytest.raises(scheduler.ScheduleConfigError):
        scheduler._run_task_body(object(), cfg, task)
    # 任务启动前失败：无 pending 记录、越界目标无产物、无 .error.md
    assert scheduler.sched_autonomy.read_pending_record(Path(cfg.schedules_dir), "t-esc") is None
    assert not list(notes.iterdir())
    assert not list((cfg.vault_path / "Inbox").rglob("*.md"))
