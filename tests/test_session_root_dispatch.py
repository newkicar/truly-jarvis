"""会话绑定项目根透传回归（GUI 多项目下 /init 等命令指错根）。

背景：命令层原先读进程全局 get_project_root()；GUI 多项目并存时全局会被任意裸
load_config()（cwd 发现式）踩成启动目录，导致 /init、/snapshots、/rollback、
always-approve 写盘等指到错误项目（用户实证：会话在 pinball-game 项目下，
/init 却报 jarvis 开发目录的 AGENTS.md 已存在）。

修复：dispatch_command 与根相关助手优先读 permission_state["project_root"]
（三前端 runtime 构造时写入、每轮 sync_permission_context 同步），进程全局仅
单项目入口（CLI/TUI/旧测试）回落。对标 codex thread cwd / opencode
InstanceState context：根是会话绑定属性，不是进程可变全局。

测试纪律（AGENTS.md）：自建目录（tmp_path 基 temp WinError-5 中毒史）。
"""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import commands

_BASE = Path(__file__).resolve().parent.parent / ".scratch" / "session-root-tmp"


@pytest.fixture()
def roots(monkeypatch):
    """(会话绑定根 A, 进程全局回落根 B)；全局踩偏到 B 模拟 GUI 多项目现状。

    每用例独立子目录（模块级共享会跨用例串 AGENTS.md 存在性断言）。"""
    run = _BASE / uuid.uuid4().hex[:10]
    os.makedirs(run, exist_ok=True)
    a = run / "proj_a"
    b = run / "proj_b"
    os.makedirs(a, exist_ok=True)
    os.makedirs(b, exist_ok=True)
    monkeypatch.setattr(commands, "project_root", lambda: b)
    return a, b


def _dispatch(command: str, permission_state):
    return commands.dispatch_command(None, "t1", command, permission_state=permission_state)


def test_dispatch_init_uses_state_root(roots):
    a, b = roots
    text, _tid, _cid = _dispatch("/init", {"project_root": a})
    assert (a / "AGENTS.md").is_file()
    assert not (b / "AGENTS.md").exists()
    assert "当前项目根" in text and str(a) in text
    assert "会话绑定项目根" in text


def test_dispatch_init_falls_back_to_global(roots):
    a, b = roots
    text, _tid, _cid = _dispatch("/init", None)
    assert (b / "AGENTS.md").is_file()
    assert not (a / "AGENTS.md").exists()
    assert "启动目录发现" in text


def test_dispatch_init_already_exists_reports_state_root(roots):
    a, _b = roots
    (a / "AGENTS.md").write_text("existing\n", encoding="utf-8")
    text, _tid, _cid = _dispatch("/init", {"project_root": a})
    assert "已存在" in text and "未覆盖" in text
    assert str(a) in text  # 报错带根路径（对标 codex 报错带 workspace root）


def test_dispatch_snapshots_uses_state_root(roots, monkeypatch):
    a, _b = roots
    captured: dict = {}

    def _fake_list(root):
        captured["root"] = root
        return []

    monkeypatch.setattr(commands.time_travel, "list_snapshots", _fake_list)
    text, _tid, _cid = _dispatch("/snapshots", {"project_root": a})
    assert captured["root"] == a
    assert "暂无文件快照" in text


def test_dispatch_rollback_resolve_uses_state_root(roots, monkeypatch):
    a, _b = roots
    captured: dict = {}

    def _fake_match(root, raw):
        captured["root"] = root
        return ("none", None)

    monkeypatch.setattr(commands.time_travel, "snapshot_checkpoint_match", _fake_match)

    class _FakeAgent:
        def get_state_history(self, config=None):
            return []

    # live 历史无命中（空历史 → 回落映射表路径）
    text, _tid, _cid = commands.dispatch_command(
        _FakeAgent(), "t1", "/rollback deadbeef", permission_state={"project_root": a}
    )
    assert captured.get("root") == a


def test_always_approve_writes_state_root_jarvis_json(roots, monkeypatch):
    a, b = roots
    captured: dict = {}
    monkeypatch.setattr(
        "src.permissions.dump_permissions_json",
        lambda perms, path: captured.setdefault("path", Path(path)),
    )
    state = {"default": "ask", "tools": {}, "project_root": a}
    assert commands.always_approve(state, "execute") is True
    assert captured["path"] == a / "jarvis.json"
    assert not (b / "jarvis.json").exists()


def test_permissions_del_writes_state_root_jarvis_json(roots, monkeypatch):
    a, _b = roots
    captured: dict = {}
    monkeypatch.setattr(
        "src.permissions.dump_permissions_json",
        lambda perms, path: captured.setdefault("path", Path(path)),
    )
    state = {"default": "ask", "tools": {"execute": {"git *": "allow"}}, "project_root": a}
    text = commands.permissions_command_text(state, '/permissions del execute "git *"')
    assert "已删除" in text
    assert captured["path"] == a / "jarvis.json"


def test_goal_at_file_resolves_against_state_root(roots, monkeypatch):
    a, b = roots
    (a / "notes.txt").write_text("TARGET-A\n", encoding="utf-8")
    (b / "notes.txt").write_text("TARGET-B\n", encoding="utf-8")
    monkeypatch.setattr(
        "src.config.load_config",
        lambda *args, **kwargs: SimpleNamespace(
            goals_max_turns=5, goals_token_budget=0
        ),
    )
    goals = a.parent / "goals.json"
    commands.goal_command_text("t1", "/goal @notes.txt", goals_path=goals, root=a)
    data = json.loads(goals.read_text(encoding="utf-8"))
    assert data["t1"]["objective"] == "TARGET-A"