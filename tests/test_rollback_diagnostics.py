"""#202: /rollback 三分诊断 fixture（复用 #200 GitCommandError 风格可行动诊断，不裸炸 CLI）.

Seams（断言基于 src/commands.py / src/time_travel.py 现实现，不重实现逻辑）:
- 空输入 / 裸 /rollback / 裸 /fork → 用法提示（不执行回退、不触碰 git/vault）;
- 序号越界 → 「可能已被 GC 清理」指引（k = commands.checkpoint_keep() 动态，不写死）;
- 序号映射反向（get_state_history 新→旧 + boundary_checkpoints 反转）: "1" = 最新边界点;
- live 前缀唯一命中 → 真 reset --hard 执行（%TEMP% 临时 git 仓库实证）+ 成功文案
  含全量 commit 与 checkpoint id;
- live 前缀歧义 / 映射表前缀碰撞 → 「未执行回退」可行动文案（歧义绝不执行）;
- live 无命中 + 映射表命中（GC 清理后场景）→ 仅给手动 git reset --hard 指引，不自动执行;
- 会话历史与映射表全无 → 指引 /history 与 /snapshots.

目录纪律（本机禁用 pytest tmp_path）: 系统 tempdir（tempfile.gettempdir()）自建目录 + uuid + finally rmtree（git 只读
objects 解锁 onerror）.
"""
import os
import shutil
import stat
import subprocess
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace

from src import commands, time_travel


def _dir(tag: str) -> Path:
    base = Path(tempfile.gettempdir())
    root = base / f"jarvis-t216-rb-{tag}-{uuid.uuid4().hex[:8]}"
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


class _FakeAgent:
    """get_state_history 每次调用返回新迭代器，按 langgraph 语义新→旧."""

    def __init__(self, cids: list[str]):
        self._cids = list(cids)

    def get_state_history(self, config=None):
        for cid in self._cids:
            yield SimpleNamespace(
                config={"configurable": {"checkpoint_id": cid}},
                metadata={"source": "input"},
            )


def test_rollback_empty_input_usage():
    # 空输入（含纯空白）→ 用法提示，不触碰 git
    text = commands.rollback(_FakeAgent([]), "t1", " ", vault_path=None)
    assert text == (
        "用法: /rollback <checkpoint 短 id / 序号 / 完整 id>"
        "（裸命令不执行回退；/snapshots 查文件快照清单）"
    )


def test_dispatch_bare_rollback_usage():
    # 裸 /rollback dispatch 入口 → 更完整的用法提示（三分诊断「用法缺失」类），
    # 不触碰 vault/project_root（返回三元组后两位为 None）
    text, new_thread, replay = commands.dispatch_command(_FakeAgent([]), "t1", "/rollback")
    assert text == (
        "用法: /rollback <checkpoint 短 id / 序号 / 完整 id>（裸命令不执行回退；"
        "/snapshots 查文件快照清单，/history 查会话序号清单）"
    )
    assert new_thread is None
    assert replay is None


def test_dispatch_bare_fork_usage():
    # 裸 /fork dispatch 同款三分诊断（用法缺失类），避免裸炸 CLI
    text, new_thread, replay = commands.dispatch_command(_FakeAgent([]), "t1", "/fork")
    assert text == "用法: /fork <checkpoint_id>（序号 / 短 id / 完整 id；/history 查清单）"
    assert new_thread is None
    assert replay is None


def test_rollback_index_out_of_range_gc_hint():
    # 序号越界 → 「可能已被 GC 清理」可行动指引（k 动态拼 checkpoint_keep()，不写死）
    agent = _FakeAgent(["c-p1", "c-p2"])
    text = commands.rollback(agent, "t1", "3", vault_path=None)
    expected = (
        f"无效序号 3：当前会话有 2 个边界点"
        f"（GC 策略仅保留最近 {commands.checkpoint_keep()} 个）。该点可能已被 GC 清理；"
        "/snapshots 查看是否仍留有文件快照记录"
    )
    assert text == expected


def test_rollback_resolve_index_reversed():
    # get_state_history 新→旧 + boundary_checkpoints 反转：序号 "1" 对应最新边界点 c-p2
    agent = _FakeAgent(["c-p1", "c-p2"])
    full, err = commands._rollback_resolve(agent, "t1", "1")
    assert err is None
    assert full == "c-p2"
    full, err = commands._rollback_resolve(agent, "t1", "2")
    assert err is None
    assert full == "c-p1"


def test_rollback_live_prefix_unique_executes(monkeypatch):
    # live 前缀唯一命中 → resolve_commit 映射 → 真 reset --hard（临时 git 仓库实证）
    root = _dir("uniq")
    try:
        _init_repo(root)
        (root / "file.txt").write_text("v2", encoding="utf-8")
        commit_a = time_travel.snapshot(root, "t1", "c-live-ax")
        assert commit_a
        (root / "file.txt").write_text("v3", encoding="utf-8")
        commit_b = time_travel.snapshot(root, "t1", "c-live-by")
        assert commit_b
        assert commit_b != commit_a
        monkeypatch.setattr(commands, "project_root", lambda: root)
        agent = _FakeAgent(["c-live-ax", "c-live-by"])
        text = commands.rollback(agent, "t1", "c-live-a", vault_path=None)
        assert f"已回退项目文件到 {commit_a}" in text
        assert "（checkpoint c-live-ax）" in text
        assert "注意：可用 /replay 对齐会话状态。" in text
        # reset 真执行：工作区文件回到 v2（v3 被丢弃）
        assert (root / "file.txt").read_text(encoding="utf-8") == "v2"
    finally:
        _rmtree(root)


def test_rollback_live_prefix_ambiguous_not_executed(monkeypatch):
    # 前缀碰撞 fixture：c-live-a1 / c-live-a2 同前缀 'c-live-a' → 歧义，不执行
    root = _dir("amb-live")
    try:
        monkeypatch.setattr(commands, "project_root", lambda: root)
        agent = _FakeAgent(["c-live-a1", "c-live-a2"])
        text = commands.rollback(agent, "t1", "c-live-a", vault_path=None)
        assert text == (
            "歧义: 前缀 'c-live-a' 匹配 2 个 live checkpoint，未执行回退。"
            "请用更长前缀或完整 id（/history 查序号清单）"
        )
    finally:
        _rmtree(root)


def test_rollback_no_match_anywhere(monkeypatch):
    # live 无命中 + 映射表空（纯目录 _db 自动建空表 → none）→ 双指引文案
    root = _dir("none")
    try:
        monkeypatch.setattr(commands, "project_root", lambda: root)
        agent = _FakeAgent(["c-live-x"])
        text = commands.rollback(agent, "t1", "zzz", vault_path=None)
        assert text == (
            "未找到 checkpoint zzz：会话历史与文件快照记录均无匹配。"
            "/history 查边界点序号清单，/snapshots 查文件快照"
        )
    finally:
        _rmtree(root)


def test_rollback_mapping_ambiguous_not_executed(monkeypatch):
    # 映射表前缀碰撞（多条文件快照记录同前缀）→ 歧义，不执行
    root = _dir("amb-map")
    try:
        monkeypatch.setattr(commands, "project_root", lambda: root)
        monkeypatch.setattr(
            time_travel, "snapshot_checkpoint_match", lambda r, raw: ("ambiguous", None)
        )
        agent = _FakeAgent([])
        text = commands.rollback(agent, "t1", "c-m", vault_path=None)
        assert text == (
            "歧义: 前缀 'c-m' 匹配多条文件快照记录，未执行回退。"
            "请用更长前缀或完整 id（/snapshots 查记录清单）"
        )
    finally:
        _rmtree(root)


def test_rollback_mapping_hit_after_gc_manual_guidance(monkeypatch):
    # checkpoint 已 GC 清理（live 无命中）但文件快照映射表命中 → 只给手动
    # git reset --hard 指引，不自动执行（纯目录无 git，若误执行即失败）
    root = _dir("gc-hit")
    try:
        monkeypatch.setattr(commands, "project_root", lambda: root)
        monkeypatch.setattr(
            time_travel, "snapshot_checkpoint_match", lambda r, raw: ("exact", "f" * 40)
        )
        agent = _FakeAgent([])
        text = commands.rollback(agent, "t1", "zzz", vault_path=None)
        expected = (
            f"checkpoint zzz 已不在会话历史（GC 清理；策略仅保留最近 "
            f"{commands.checkpoint_keep()} 个边界点），未执行回退。"
            "文件快照记录仍在: commit ffffffffff（/snapshots 可查）。"
            "如需手动恢复项目文件: git reset --hard ffffffffff"
            "（会话层不可用，checkpoint 已清理）"
        )
        assert text == expected
    finally:
        _rmtree(root)
