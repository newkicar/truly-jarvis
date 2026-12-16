"""#207 (C01c) 测试：测试执行流程 fail-closed 隔离边界（src/test_scratch_guard.py）。

事故审计记录（保留自 2026-12-16 饱和使用测试报告 §7，原始日志在测试机；
本用例不复演用户真实仓库——「真实仓库」角色一律由 dummy 仓库承担）：

    测试 Agent 的 Set-Location 指向不存在的 scratch 目录 → 后续命令在真实
    仓库 cwd 执行 `--init --force` 造成污染（报告称已恢复）。
    未独立验证的观察不标为已确认根因（Issue #207 约束）。

验收（Issue #207 原文）：
- 目标目录存在且属于可丢弃测试根；切换失败 → 后续写命令不执行（fail-closed）
- 每个测试 worker 独立 JARVIS_HOME/临时目录；共享状态显式声明
  （sg.WORKER_SHARED_STATE 常量）
- dummy 仓库 + sentinel 证明真实仓库/全局配置不被写入
- 外部执行边界：拦截时 subprocess 根本不启动（monkeypatch 记录器证伪），
  不依赖提示词
- 先例：pytest tmp_path + 平台目录 monkeypatch 隔离惯例（visualmode/py-vmt）、
  tmp_path_cwd fixture 的「存旧 cwd、teardown 恢复」纪律（countme PR#42）

纪律（AGENTS.md 红线）：全部自建目录（.scratch/issue207-guard/，gitignored），
不用 tmp_path / tempfile；模块 fixture 建 + 清（test_evals._runs_dir 同款）。
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

import src.test_scratch_guard as sg
from src.test_scratch_guard import (
    ScratchGuard,
    ScratchGuardError,
    check_sentinels,
    new_worker_env,
    restore_worker_env,
    take_sentinel_snapshot,
)

SCRATCH = Path(__file__).resolve().parents[1] / ".scratch" / "issue207-guard"


@pytest.fixture(autouse=True)
def _restore_cwd():
    """CWD 卫生：本模块每个测试结束后无条件回到进入时的 CWD。

    本模块的 ScratchGuard 会做 os.chdir；若某测试让进程继续坐在
    .scratch/issue207-guard 内，模块 fixture teardown 的 rmtree 会删掉
    进程坐着的树、把进程 CWD 悬空（2026-12-17 CI 事故：其后所有
    CWD 依赖测试 setup/运行全炸；countme PR#42 tmp_path_cwd 先例纪律）。
    """
    start = os.getcwd()
    yield
    os.chdir(start)


@pytest.fixture(scope="module")
def tree():
    """dummy 仓库 + 全局配置 + 可丢弃测试根布局；模块结束整树清理。"""
    base = SCRATCH / "c01c"
    if base.exists():
        shutil.rmtree(base, ignore_errors=True)
    repo = base / "dummy-repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "jarvis.json").write_text("{}\n", encoding="utf-8")
    (repo / "sentinel.txt").write_text("repo-untouched\n", encoding="utf-8")
    global_cfg = base / "dummy-global"
    global_cfg.mkdir()
    (global_cfg / "jarvis.json").write_text("{}\n", encoding="utf-8")
    yield base
    try:
        os.chdir(Path(__file__).resolve().parents[1])
    except OSError:
        pass  # fail-closed：绝不 rmtree 进程当前坐着的树
    shutil.rmtree(SCRATCH, ignore_errors=True)


def _sentinels(base: Path) -> list[Path]:
    """dummy 仓库与全局配置中的 sentinel（=「真实仓库/全局配置」代理）。"""
    return [
        base / "dummy-repo" / "sentinel.txt",
        base / "dummy-repo" / "jarvis.json",
        base / "dummy-repo" / "src" / "a.py",
        base / "dummy-global" / "jarvis.json",
    ]


def test_fail_closed_on_missing_scratch_dir(tree):
    """切换目标目录不存在 → fail-closed 报错，guard 落锁（不回落当前 cwd）。"""
    root = tree / "roots" / "w-missing"
    root.mkdir(parents=True)
    guard = ScratchGuard(root)
    with pytest.raises(ScratchGuardError, match="scratch-missing"):
        guard.switch_directory(root / "worker-x")  # 从未创建
    assert not guard.armed()
    assert guard.failure is not None


def test_write_blocked_after_failed_switch(tree, monkeypatch):
    """C01c 核心用例：切换失败后 --init --force 被拦，subprocess 零启动，
    dummy 仓库与全局配置 sentinel 全部不变。"""
    root = tree / "roots" / "w-blocked"
    root.mkdir(parents=True)
    guard = ScratchGuard(root)
    with pytest.raises(ScratchGuardError):
        guard.switch_directory(root / "nope")
    snap = take_sentinel_snapshot(_sentinels(tree))
    launched: list = []

    def _fake_run(*args, **kwargs):
        launched.append((args, sorted(kwargs)))
        raise AssertionError("broken guard 不得启动任何写命令 subprocess")

    monkeypatch.setattr(sg.subprocess, "run", _fake_run)
    with pytest.raises(ScratchGuardError, match="write-commands-blocked"):
        guard.run("python -m src.main --init --force")
    assert launched == []  # 外部执行边界：进程根本没有启动
    assert check_sentinels(snap) == []  # 真实仓库/全局配置未被写入


def test_target_outside_disposable_root_rejected(tree):
    """目标目录存在但不属于可丢弃测试根 → 拒绝切换（fail-closed）。"""
    root = tree / "roots" / "w-outside"
    root.mkdir(parents=True)
    guard = ScratchGuard(root)
    with pytest.raises(ScratchGuardError, match="scratch-out-of-root"):
        guard.switch_directory(tree / "dummy-repo")
    assert not guard.armed()


def test_armed_write_lands_in_scratch_only(tree, monkeypatch):
    """切换成功 → 写命令在 scratch 内执行且只落在 scratch；sentinel 不变。

    用上下文管理器形态：__exit__ 无条件恢复 CWD（CWD 卫生），模块 teardown
    的 rmtree 不会悬空进程 CWD。
    """
    root = tree / "roots" / "w-ok"
    root.mkdir(parents=True)
    sub = root / "worker-1"
    sub.mkdir()
    with ScratchGuard(root) as guard:
        guard.switch_directory(sub)
        assert guard.armed()
        snap = take_sentinel_snapshot(_sentinels(tree))
        code = "open('proof.txt','w').write('armed')"
        res = guard.run([sys.executable, "-c", code])
        assert res.returncode == 0, res.stderr
        assert (sub / "proof.txt").read_text(encoding="utf-8") == "armed"
        assert check_sentinels(snap) == []  # 写只落在 scratch，未外溢


def test_read_allowed_even_when_broken(tree, monkeypatch):
    """T0 纯读不写盘：broken 时也不拦（fail-closed 只门控写命令）。"""
    root = tree / "roots" / "w-read"
    root.mkdir(parents=True)
    guard = ScratchGuard(root)
    with pytest.raises(ScratchGuardError):
        guard.switch_directory(root / "nope")
    snap = take_sentinel_snapshot(_sentinels(tree))
    res = guard.run("echo c01c-probe")
    assert res.returncode == 0
    assert "c01c-probe" in res.stdout
    assert check_sentinels(snap) == []


def test_worker_env_isolation(tree, monkeypatch):
    """每个 worker 独立 JARVIS_HOME/临时目录；env 还原后不留痕迹。"""
    monkeypatch.setenv("JARVIS_HOME", "")
    monkeypatch.setenv("AGENTS_HOME", "")
    handle1 = new_worker_env(tree / "worker-home", "w1")
    home1 = os.environ["JARVIS_HOME"]
    restore_worker_env(handle1)
    handle2 = new_worker_env(tree / "worker-home", "w2")
    home2 = os.environ["JARVIS_HOME"]
    assert home1 != home2
    assert home1.startswith(str(tree))
    (Path(home1) / "marker.txt").write_text("w1\n", encoding="utf-8")
    assert not (Path(home2) / "marker.txt").exists()  # worker 间互不串扰
    restore_worker_env(handle2)
    assert os.environ.get("JARVIS_HOME") == ""  # 还原（monkeypatch 值）


def test_shared_state_explicitly_declared():
    """共享状态场景须显式声明（验收项）：常量存在且非空。"""
    assert len(sg.WORKER_SHARED_STATE) > 0
    assert any("JARVIS_HOME" in item for item in sg.WORKER_SHARED_STATE)


def test_sentinel_detector_positive_control(tree):
    """探测器正向对照：改动 sentinel 必须被检出（证明阴性结果可信）。"""
    p = tree / "mutated.txt"
    p.write_text("a\n", encoding="utf-8")
    snap = take_sentinel_snapshot([p])
    assert check_sentinels(snap) == []
    p.write_text("b\n", encoding="utf-8")
    assert check_sentinels(snap) == [str(p)]


def test_context_restores_cwd(tree):
    """退出上下文（含 broken 态）恢复原 cwd（tmp_path_cwd 先例纪律）。"""
    start = os.getcwd()
    root = tree / "roots" / "w-ctx"
    root.mkdir(parents=True)
    sub = root / "s"
    sub.mkdir()
    with ScratchGuard(root) as guard:
        guard.switch_directory(sub)
        assert os.path.realpath(os.getcwd()) == os.path.realpath(str(sub))
        with pytest.raises(ScratchGuardError):
            guard.switch_directory(root / "never")
    assert os.getcwd() == start

