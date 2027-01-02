"""#428: checkpoint_keep()/snapshot_auto_enabled() 会话绑定 + 缓存键控回归。

背景（母 issue #426「/init 指错根」事故链最隐蔽踩偏源）：
- 旧 `_CHECKPOINT_KEEP_CACHE` 为进程级单值——GUI 多项目下先读的项目值永久生效；
- 两函数均裸 `load_config()`（cwd 发现 + 末尾 set_runtime_project_root）——读错项目
  配置之外，还把进程全局根踩成 cwd 发现目录（快照/undo 路径每次会话都踩一次）。

修复：缓存按项目根键控（resolve 归一）；root 给出（会话绑定）→ 走 #427 纯读 seam
`load_config(project_root=…, sync_runtime=False)`；root 缺省 → 旧版无根裸读回落
（缓存走哨兵键，等价旧进程级单值语义，单项目 CLI/TUI 零回归）。

测试分层：
- hermetic（monkeypatch src.config.load_config 记录器）：缓存键控/互不污染/纯读 seam
  kwargs/无根 legacy 裸读/dispatch 文案按根；
- e2e（真 load_config + 真 git 仓库 + fixture .env/jarvis.json，JARVIS_HOME 隔离）：
  快照/undo 路径不踩进程全局根；双项目 snapshot.auto 行为分叉。

测试纪律（AGENTS.md）：自建目录（tmp_path 基 temp WinError-5 中毒史）；e2e 不依赖
工作区 .env（fixture 项目根自带 .env，CI 无工作区 .env 亦确定性）。
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage

from src import commands, project_paths, time_travel

_BASE = Path(__file__).resolve().parent.parent / ".scratch" / "issue-428-tmp"


def _scratch_run() -> Path:
    run = _BASE / uuid.uuid4().hex[:10]
    os.makedirs(run, exist_ok=True)
    return run


def _git_run(tag: str) -> Path:
    """git 类 e2e fixture 基目录：系统 temp（所有 git 仓库之外）。

    不可用 .scratch/（工作区内）：fixture 内嵌 git 仓库的 ensure_gitignore 经
    git check-ignore 会向上命中外层工作区仓库的 .gitignore（.env* 规则）→
    fixture .gitignore 漏补 .env → 嵌套 init 后 .env 被跟踪 → auto_snapshot
    TrackedRuntimeFilesError。与 test_issue_361/test_rollback_diagnostics 同模式
    （gettempdir 自建 + uuid + finally rmtree，非 tmp_path/mkdtemp）。
    """
    run = Path(tempfile.gettempdir()) / f"jarvis-428-{tag}-{uuid.uuid4().hex[:8]}"
    os.makedirs(run, exist_ok=True)
    return run


def _make_root(run: Path, tag: str) -> Path:
    root = run / tag
    os.makedirs(root, exist_ok=True)
    return root


def _rmtree(path: Path) -> None:
    def _onerror(func, p, exc):
        try:
            os.chmod(p, stat.S_IWRITE)
        except OSError:
            pass
        try:
            func(p)
        except OSError:
            pass

    shutil.rmtree(path, ignore_errors=True, onerror=_onerror)


@pytest.fixture(autouse=True)
def _fresh_keep_cache():
    """每用例独立缓存字典（防跨文件/跨用例缓存串扰；用后还原原字典对象）。

    仅当被测代码的缓存是 dict（#428 后形态）才换 fresh；基线（int|None 单值）
    不换——旧「进程级单值」语义本身就是要保测的 legacy 行为（AC5），无条件
    换 dict 会让基线上的 legacy 用例因形态失配而非真实行为变红（证据失真）。
    """
    original = commands._CHECKPOINT_KEEP_CACHE
    if not isinstance(original, dict):
        yield None  # 基线形态：保持原值，不干预
        return
    fresh: dict = {}
    commands._CHECKPOINT_KEEP_CACHE = fresh
    try:
        yield fresh
    finally:
        commands._CHECKPOINT_KEEP_CACHE = original


@pytest.fixture()
def restore_global_root():
    """还原进程全局项目根（set_runtime_project_root 是进程级写入，用后复原）。"""
    old = project_paths._runtime_project_root
    try:
        yield
    finally:
        project_paths._runtime_project_root = old


# ---------------------------------------------------------------- hermetic 记录器


def _install_recorder(monkeypatch, keeps: dict, snapshot_autos: dict | None = None):
    """替换 src.config.load_config 为记录器：按 project_root kwarg 返回固定值。

    keeps/snapshot_autos 键 = resolve 后的根字符串；None 键 = 无根裸读。
    返回调用 kwargs 列表（断言 seam 形态与缓存命中次数）。
    """
    calls: list = []
    autos = snapshot_autos or {}

    def _load(*args, **kwargs):
        calls.append(kwargs)
        root = kwargs.get("project_root")
        key = str(Path(root).resolve()) if root is not None else None
        return SimpleNamespace(
            execution_checkpoint_keep=keeps.get(key, 50),
            snapshot_auto=autos.get(key, True),
        )

    monkeypatch.setattr("src.config.load_config", _load)
    return calls


class _FakeAgent:
    """get_state/get_state_history 桩：给定 checkpoint 列表 + 消息（新→旧语义）。"""

    def __init__(self, cids: list[str], messages: list | None = None):
        self._cids = list(cids)
        self._messages = messages if messages is not None else [HumanMessage("m1", id="m1")]
        self.updates: list = []

    def get_state(self, config, *a, **k):
        return SimpleNamespace(
            config={"configurable": {"checkpoint_id": self._cids[0]}},
            values={"messages": list(self._messages)},
            next=(),
        )

    def get_state_history(self, config=None):
        for cid in self._cids:
            yield SimpleNamespace(
                config={"configurable": {"checkpoint_id": cid}},
                metadata={"source": "input"},
                values={"messages": list(self._messages)},
            )

    def update_state(self, config, values=None, as_node=None):
        self.updates.append((config, values, as_node))


# ---------------------------------------------------------------- AC1: 缓存键控


def test_checkpoint_keep_cache_keyed_by_root(monkeypatch):
    """AC1：A/B 两项目值互不污染（旧实现进程级单值 → 先读 A 后 B 仍得 A 值 = 红）。"""
    run = _scratch_run()
    a, b = _make_root(run, "proj_a"), _make_root(run, "proj_b")
    try:
        calls = _install_recorder(monkeypatch, {str(a.resolve()): 7, str(b.resolve()): 13})
        assert commands.checkpoint_keep(a) == 7
        assert commands.checkpoint_keep(b) == 13  # 旧实现：A 的值永久生效 → 此处得 7（红）
        assert commands.checkpoint_keep(a) == 7  # 键控缓存命中
        assert commands.checkpoint_keep(b) == 13
        assert len(calls) == 2  # 每根恰好一次读（缓存生效）
    finally:
        _rmtree(run)


def test_checkpoint_keep_rooted_uses_pure_read_seam(monkeypatch):
    """AC2：root 给出 → #427 纯读 seam（project_root=根 + sync_runtime=False）。"""
    run = _scratch_run()
    a = _make_root(run, "proj_a")
    try:
        calls = _install_recorder(monkeypatch, {str(a.resolve()): 7}, {str(a.resolve()): False})
        commands.checkpoint_keep(a)
        assert calls[-1] == {"project_root": a, "sync_runtime": False}
        commands.snapshot_auto_enabled(a)
        assert calls[-1] == {"project_root": a, "sync_runtime": False}
    finally:
        _rmtree(run)


def test_checkpoint_keep_unrooted_legacy_bare_read(monkeypatch):
    """AC5：无根 = 旧版逐字节回落——裸 load_config()（无 kwargs）+ 哨兵键缓存。"""
    calls = _install_recorder(monkeypatch, {None: 9})
    assert commands.checkpoint_keep() == 9
    assert calls[-1] == {}  # 裸读：不带 project_root/sync_runtime（与 #428 前一致）
    assert commands.checkpoint_keep() == 9
    assert len(calls) == 1  # 哨兵键缓存（等价旧进程级单值语义）
    # snapshot_auto_enabled 无根同样裸读回落
    calls.clear()
    assert commands.snapshot_auto_enabled() is True  # 记录器缺省 True
    assert calls[-1] == {}


def test_rooted_and_unrooted_cache_do_not_pollute(monkeypatch):
    """AC1：有根条目与无根哨兵互不污染（GUI 残留裸读不毒化会话绑定值）。"""
    run = _scratch_run()
    a, b = _make_root(run, "proj_a"), _make_root(run, "proj_b")
    try:
        calls = _install_recorder(
            monkeypatch, {str(a.resolve()): 7, str(b.resolve()): 13, None: 9}
        )
        assert commands.checkpoint_keep(a) == 7
        assert commands.checkpoint_keep() == 9  # 无根哨兵读
        assert commands.checkpoint_keep(a) == 7  # 有根值不被无根读污染
        assert commands.checkpoint_keep(b) == 13
        assert len(calls) == 3
    finally:
        _rmtree(run)


def test_fallback_semantics_never_raise(monkeypatch):
    """AC6：异常回落语义不变——checkpoint_keep→50、snapshot_auto_enabled→False。

    有根/无根两形态均成立（#428 重写原样保留 try/except 结构；
    snapshot_auto_enabled 侧另有 test_issue_361::test_snapshot_auto_enabled_reads_config 钉测）。
    """
    run = _scratch_run()
    a = _make_root(run, "proj_a")
    try:
        def _boom(*args, **kwargs):
            raise RuntimeError("config broken")

        monkeypatch.setattr("src.config.load_config", _boom)
        assert commands.checkpoint_keep() == 50
        assert commands.checkpoint_keep(a) == 50
        assert commands.snapshot_auto_enabled() is False
        assert commands.snapshot_auto_enabled(a) is False
    finally:
        _rmtree(run)


def test_dispatch_gc_wording_uses_session_root(monkeypatch):
    """AC2：/history /replay /fork /rollback 文案的 checkpoint_keep 按会话根读取。"""
    run = _scratch_run()
    a, b = _make_root(run, "proj_a"), _make_root(run, "proj_b")
    try:
        _install_recorder(monkeypatch, {str(a.resolve()): 7, str(b.resolve()): 13})
        agent = _FakeAgent(["cid-1"])
        state = {"project_root": a}
        text, _, _ = commands.dispatch_command(agent, "t1", "/history", permission_state=state)
        assert "最近 7 个边界点" in text and "13" not in text
        text, _, _ = commands.dispatch_command(agent, "t1", "/replay 9", permission_state=state)
        assert "最近 7 个边界点" in text and "13" not in text
        text, _, _ = commands.dispatch_command(agent, "t1", "/fork 9", permission_state=state)
        assert "最近 7 个边界点" in text and "13" not in text
        text, _, _ = commands.dispatch_command(agent, "t1", "/rollback 9", permission_state=state)
        assert "最近 7 个" in text and "13" not in text
    finally:
        _rmtree(run)


# ---------------------------------------------------------------- e2e fixture 工具


def _write_project(root: Path, *, keep: int, snapshot_auto: bool) -> None:
    """fixture 项目根自带 .env + jarvis.json（e2e 不依赖工作区 .env，CI 确定性）。"""
    (root / ".env").write_text(
        "BASE_URL: https://example.invalid\n"
        "API_KEY: placeholder-not-a-real-key\n"
        "MODEL_ID: placeholder-model\n"
        "TAVILY_KEY: placeholder-tavily\n",
        encoding="utf-8",
    )
    (root / "jarvis.json").write_text(
        json.dumps(
            {"execution": {"checkpoint_keep": keep}, "snapshot": {"auto": snapshot_auto}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _git(root: Path, *args: str) -> str:
    r = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", *args],
        cwd=str(root),
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, f"{args} failed: {r.stderr}"
    return r.stdout.strip()


def _init_git_repo(root: Path) -> None:
    (root / "file.txt").write_text("v1", encoding="utf-8")
    project_paths.ensure_gitignore(root)
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")


# ---------------------------------------------------------------- AC3: 全局根不被踩偏


def test_dispatch_snapshot_undo_paths_keep_global_root(monkeypatch, restore_global_root):
    """AC3：快照/undo 路径（rooted）调用后 get_project_root() 不变。

    旧实现：dispatch 内裸 load_config() 末尾 set_runtime_project_root 把全局根踩成
    cwd 发现目录（母 issue 事故链最隐蔽踩偏源）→ 本用例红。
    """
    run = _scratch_run()
    a = _make_root(run, "proj_a")
    g = _make_root(run, "global_victim")
    try:
        _write_project(a, keep=7, snapshot_auto=False)
        monkeypatch.setenv("JARVIS_HOME", str(run / "home"))
        project_paths.set_runtime_project_root(g)
        assert project_paths.get_project_root() == g
        agent = _FakeAgent(["cid-1"])
        state = {"project_root": a}
        text, _, _ = commands.dispatch_command(agent, "t1", "/rollback 9", permission_state=state)
        # AC3 核心先断言：旧实现无根裸 load_config() 末尾 set_runtime_project_root
        # 把全局根踩成 cwd 发现目录（基线红在此；无工作区 .env 时裸读 KeyError 回落
        # 50 不踩根，则红在下方文案断言——两种形态都红）。
        assert project_paths.get_project_root() == g, (
            "全局项目根被快照/undo 路径踩偏（#426 事故链最隐蔽踩偏源）"
        )
        assert "最近 7 个" in text  # rooted 读 A 的 checkpoint_keep=7（sync_runtime=False 不触全局根）
        text, _, _ = commands.dispatch_command(agent, "t1", "/undo", permission_state=state)
        assert text.startswith("已撤回 1 条消息（仅消息层"), text  # A auto=false → 消息层
        assert project_paths.get_project_root() == g
    finally:
        _rmtree(run)


# ---------------------------------------------------------------- AC4: 双项目行为分叉


def test_dual_project_undo_divergence(monkeypatch, restore_global_root):
    """AC4：A snapshot.auto=true / B false → B 会话 /undo 走消息层回落、A 走快照对齐。

    两侧都预置快照行：旧实现误读配置（缺省 True）会让 B 也走快照对齐 → 本用例红。
    """
    run = _git_run("divergence")
    a, b = _make_root(run, "proj_a"), _make_root(run, "proj_b")
    try:
        _write_project(a, keep=7, snapshot_auto=True)
        _write_project(b, keep=50, snapshot_auto=False)
        _init_git_repo(a)
        _init_git_repo(b)
        monkeypatch.setenv("JARVIS_HOME", str(run / "home"))
        project_paths.set_runtime_project_root(b)  # 全局根踩偏到 B 也无关（会话绑定优先）

        assert time_travel.auto_snapshot(a, "t-a", "cid-a-head", marker=time_travel.MARKER_AUTO)
        assert time_travel.auto_snapshot(b, "t-b", "cid-b-head", marker=time_travel.MARKER_AUTO)

        agent_a = _FakeAgent(["cid-a-head"], messages=[HumanMessage("qa1", id="ma1")])
        agent_b = _FakeAgent(["cid-b-head"], messages=[HumanMessage("qb1", id="mb1")])

        # A 会话：auto=true → 文件+会话对齐回退（快照主路径）
        text_a, _, _ = commands.dispatch_command(
            agent_a, "t-a", "/undo", permission_state={"project_root": a}
        )
        assert text_a.startswith("已撤回") and "快照" in text_a, text_a
        assert agent_a.updates, "快照对齐路径必须写回会话（update_state）"
        assert (a / "file.txt").read_text(encoding="utf-8") == "v1"
        # A 留下 undo-pre 备份行（/redo 源）
        assert (
            time_travel.latest_snapshot_row(
                a, "t-a", exclude_markers=(time_travel.MARKER_AUTO,)
            )
            is not None
        )

        # B 会话：auto=false → 消息层回落（文件未动、无备份行 = 未走快照路径）
        text_b, _, _ = commands.dispatch_command(
            agent_b, "t-b", "/undo", permission_state={"project_root": b}
        )
        assert text_b.startswith("已撤回 1 条消息（仅消息层"), text_b
        assert "文件未动" in text_b
        assert (b / "file.txt").read_text(encoding="utf-8") == "v1"
        assert (
            time_travel.latest_snapshot_row(
                b, "t-b", exclude_markers=(time_travel.MARKER_AUTO,)
            )
            is None
        )
        commands.invalidate_undo_layer("t-a")
    finally:
        commands.invalidate_undo_layer("t-a")
        commands.invalidate_undo_layer("t-b")
        _rmtree(run)
