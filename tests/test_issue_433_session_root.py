"""#433: streaming 自动快照钩子与 GUI 调用方会话绑定透传回归。

背景（#426 母票子票）：GUI 多项目并存时，streaming._auto_snapshot_turn 仍读
进程全局根（snapshot.auto 配置 + git 目录 + checkpoint_keep 三处裸读）→ 会话在
项目 B 开、全局根被踩成项目 A 时：读错配置 + commit 进错误 git 仓库。GUI 侧
undo/redo/snapshot/list_snapshots/diff_review/fork/compact 调用点同样缺根/
permission_state 透传（#426 已修 dispatch_command 主路径，本票补齐其余调用方）。

修复契约：
- streaming._turn_session_root：state.project_root（显式 kwarg）→
  state.permission_state["project_root"]（每轮 sync 写入）→ None（旧无根路径
  逐字节回落，AC1/AC4）；有根时 sync_runtime=False 纯读，绝不回写全局根（AC3）。
- streaming 自动压缩 compact(permission_state=…)、GUI 各调用点 root/
  permission_state 透传（#427 seam）。

红绿基线：S1/S2/S3/S5/S6 与 G1/G2/G3 在修复前 baseline 上红（根因 = 裸读全局
根/不透传），修复后绿；S4 为无根回落守卫（前后皆绿，AC4 回归保险）。

测试纪律（AGENTS.md）：自建目录（.scratch/issue433-tmp + .scratch/gui-test-tmp，
gitignore 覆盖；禁 tmp_path/tempfile.mkdtemp）；无 sleep；git 仓库全部临时目录
内自建，绝不触碰工作区仓库。
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import json
import shutil
import stat
import subprocess
import uuid
from pathlib import Path

import pytest

from src import commands, project_paths, streaming, time_travel
from src.gui import main_window as main_window_mod
from src.gui.events import UiBridge
from src.gui.main_window import MainWindow
from src.gui.runtime import GuiPresenter
from tests.gui_fakes import cleanup_home, new_home
from tests.test_gui_presenter import _fake_runtime

_BASE = Path(__file__).resolve().parent.parent / ".scratch" / "issue433-tmp"

_ENV_TEXT = (
    "BASE_URL=https://example.com/v1\nAPI_KEY=sk-test\n"
    "MODEL_ID={model}\nTAVILY_KEY=tvly-test\n"
)


# ---------------------------------------------------------------- 目录 / git 夹具


def _rmtree(path: Path) -> None:
    def _onerror(func, p, exc_info):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass

    shutil.rmtree(path, ignore_errors=True, onerror=_onerror)


def _git(root: Path, *args: str) -> str:
    r = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t",
         "-c", "core.autocrlf=false", *args],
        cwd=str(root), capture_output=True, text=True,
    )
    assert r.returncode == 0, f"{args} failed: {r.stderr}"
    return r.stdout.strip()


def _mk_project(root: Path, model: str, *, auto: bool, keep: int | None = None) -> None:
    """自建项目：独立 .env + jarvis.json（snapshot.auto / execution.checkpoint_keep 区分）。"""
    os.makedirs(root, exist_ok=True)
    (root / ".env").write_text(_ENV_TEXT.format(model=model), encoding="utf-8")
    data: dict = {"snapshot": {"auto": auto}}
    if keep is not None:
        data["execution"] = {"checkpoint_keep": keep}
    (root / "jarvis.json").write_text(json.dumps(data), encoding="utf-8")


def _init_git_repo(root: Path) -> None:
    """临时 git 仓库：file.txt=v1 + 自包含 .gitignore + init commit（同 #361 纪律）。

    .gitignore 预置运行时规则而非依赖 ensure_gitignore：本测试目录在工作区仓库
    内，其 git 覆盖判定（_git_ignored_targets 向上发现父仓库）会误判规则
    「已被忽略」而跳过写入 → 嵌套仓库无 ignore → .env 被跟踪触发
    TrackedRuntimeFilesError（#361 目录在系统 temp、仓库外，无此问题）。
    预置后 ensure_gitignore 幂等零追加；.env 被规则忽略不入索引。
    """
    (root / "file.txt").write_text("v1", encoding="utf-8")
    (root / ".gitignore").write_text(
        "\n".join(project_paths.JARVIS_GITIGNORE_RULES) + "\n", encoding="utf-8"
    )
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")


def _head(root: Path) -> str:
    return _git(root, "rev-parse", "HEAD")


def _log_messages(root: Path) -> list[str]:
    out = _git(root, "log", "--pretty=%s")
    return [ln for ln in out.splitlines() if ln]


def _mk_env(monkeypatch, *, a_auto: bool, b_auto: bool | None = None,
            a_keep: int | None = None, b_keep: int | None = None):
    """双项目环境：各自 .env/jarvis.json/git 仓库 + JARVIS_HOME 隔离 + cwd/全局根=A。

    cwd 切到 A = 模拟「进程位于全局根项目」的裸读发现语义（baseline 红绿判定
    确定性：无根 load_config() 稳定读到 A 的配置）。返回 (a, b, run)。
    """
    run = _BASE / uuid.uuid4().hex[:10]
    os.makedirs(run, exist_ok=True)
    monkeypatch.setenv("JARVIS_HOME", str(run / "jh"))
    a, b = run / "proj_a", run / "proj_b"
    _mk_project(a, "model-a", auto=a_auto, keep=a_keep)
    _init_git_repo(a)
    if b_auto is not None:
        _mk_project(b, "model-b", auto=b_auto, keep=b_keep)
        _init_git_repo(b)
    monkeypatch.chdir(a)
    # 全局根=A：经 monkeypatch.setattr 而非直调 set_runtime_project_root——
    # 直调 + _finish rmtree 会让进程全局根泄漏指向已删除目录（CI 全量单进程
    # 按字母序跑，本文件先于多数文件，污染面大）；setattr teardown 自动还原，
    # 且覆盖 run_agent_turn 内 load_config(sync=True) 的隐式写回。
    monkeypatch.setattr(project_paths, "_runtime_project_root", a.resolve())
    return a, b, run


def _finish(monkeypatch, run: Path) -> None:
    """清理：先离开待删目录树（Windows 无法删除 cwd），monkeypatch 稍后还原 cwd。"""
    os.chdir(_BASE)
    _rmtree(run)


# ---------------------------------------------------------------- streaming fake


class _S:
    interrupted = False
    interrupts = None
    output = None

    def interleave(self, *kinds):
        if False:  # pragma: no cover
            yield


class _StreamAgent:
    """run_agent_turn 用 fake agent：记录 stream 调用 + 按队列返回 head cid。"""

    checkpointer = None

    def __init__(self, cids: tuple[str, ...] = ("cid-prev",)):
        self.calls: list = []
        self._cids = list(cids)

    def stream_events(self, payload, *, version, config, control=None):
        self.calls.append(payload)
        return _S()

    def get_state(self, config, *a, **k):
        cid = self._cids.pop(0) if len(self._cids) > 1 else self._cids[0]
        return type(
            "Head", (), {"config": {"configurable": {"checkpoint_id": cid}}}
        )()


class _OverflowAgent:
    """首次 stream 抛 context-overflow（#32 自动压缩路径），之后空流。"""

    checkpointer = None

    def __init__(self):
        self.fail_times = 1
        self.stream_calls: list = []

    def stream_events(self, payload, *, version, config, control=None):
        self.stream_calls.append(payload)
        if self.fail_times > 0:
            self.fail_times -= 1
            raise ValueError(
                "Error code: 400 - This model maximum context length is 131072 tokens. "
                "However, your prompt contains at least 131073 input tokens."
            )
        return _S()


_CB = {
    "on_subagent": lambda *a: None,
    "on_tool_call": lambda *a: None,
    "on_message_delta": lambda d: None,
}


def _auto_rows(root: Path, thread_id: str) -> list[str]:
    rows = time_travel.list_snapshots(root)
    return [
        r[0] for r in rows
        if r[1] == thread_id and r[4] == time_travel.MARKER_AUTO
    ]


# ---------------------------------------------------------------- AC1/AC2: 双项目自动快照


def test_auto_snapshot_uses_session_root_not_global(monkeypatch):
    """S1（核心）：会话根=B → 配置读 B（auto=true）、commit 进 B 仓库；
    全局根=A 不被污染、不被回写（AC3）。baseline 红：裸读全局 → B 无快照。"""
    a, b, run = _mk_env(monkeypatch, a_auto=False, b_auto=True, b_keep=7)
    try:
        a_head, b_head = _head(a), _head(b)
        (b / "file.txt").write_text("v2", encoding="utf-8")  # 仅 B 脏

        agent = _StreamAgent(("cid-433-s1",))
        ok = streaming.run_agent_turn(
            agent, "t-433-s1", "hi",
            project_root=b,
            handle_interrupts=lambda _: None,
            callbacks=dict(_CB),
        )
        assert ok.ok is True
        assert _head(b) != b_head  # commit 落 B 仓库
        assert any("jarvis-auto" in m for m in _log_messages(b))
        assert _head(a) == a_head  # A 零污染
        assert not any("jarvis-auto" in m for m in _log_messages(a))
        row = time_travel.latest_snapshot_row(b, "t-433-s1")
        assert row is not None and row["marker"] == time_travel.MARKER_AUTO
        assert time_travel.latest_snapshot_row(a, "t-433-s1") is None  # A 未建映射行
        assert project_paths.get_project_root() == a.resolve()  # AC3：全局根不被回写
    finally:
        _finish(monkeypatch, run)


def test_session_root_off_skips_even_if_global_on(monkeypatch):
    """S2：会话根 B 配置关（auto=false）→ 跳过；即使全局根 A 开着也不拍
    （baseline 红：裸读全局 → commit 进 A = 「快照错目录」症状）。"""
    a, b, run = _mk_env(monkeypatch, a_auto=True, b_auto=False)
    try:
        a_head, b_head = _head(a), _head(b)
        (a / "file.txt").write_text("v2", encoding="utf-8")  # A 脏（诱导 baseline 拍错）
        (b / "file.txt").write_text("v2", encoding="utf-8")

        agent = _StreamAgent(("cid-433-s2",))
        ok = streaming.run_agent_turn(
            agent, "t-433-s2", "hi",
            project_root=b,
            handle_interrupts=lambda _: None,
            callbacks=dict(_CB),
        )
        assert ok.ok is True
        assert _head(a) == a_head  # A 不被污染（无新 commit）
        assert not any("jarvis-auto" in m for m in _log_messages(a))
        assert time_travel.latest_snapshot_row(a, "t-433-s2") is None  # A 无映射行
        assert _head(b) == b_head
    finally:
        _finish(monkeypatch, run)


def test_turn_root_from_permission_state_chain(monkeypatch):
    """S3：无显式 project_root kwarg → 取值链第二环
    permission_state["project_root"]（runtime 构造写入、每轮 sync 同步）。"""
    a, b, run = _mk_env(monkeypatch, a_auto=False, b_auto=True)
    try:
        b_head = _head(b)
        (b / "file.txt").write_text("v2", encoding="utf-8")

        agent = _StreamAgent(("cid-433-s3",))
        ok = streaming.run_agent_turn(
            agent, "t-433-s3", "hi",
            permission_state={"project_root": b},
            handle_interrupts=lambda _: None,
            callbacks=dict(_CB),
        )
        assert ok.ok is True
        assert _head(b) != b_head
        assert any("jarvis-auto" in m for m in _log_messages(b))
    finally:
        _finish(monkeypatch, run)


def test_checkpoint_keep_read_from_session_root(monkeypatch):
    """S6：execution.checkpoint_keep 取会话根（B=1）→ 自动行修剪到 1 条；
    baseline 红：裸读全局 A（缺省 50）→ B 无任何行。"""
    a, b, run = _mk_env(monkeypatch, a_auto=True, b_auto=True, b_keep=1)
    try:
        tid = "t-433-s6"
        agent = _StreamAgent(("cid-1", "cid-2"))
        (b / "file.txt").write_text("v2", encoding="utf-8")
        streaming.run_agent_turn(
            agent, tid, "hi", project_root=b,
            handle_interrupts=lambda _: None, callbacks=dict(_CB),
        )
        (b / "file.txt").write_text("v3", encoding="utf-8")
        streaming.run_agent_turn(
            agent, tid, "hi", project_root=b,
            handle_interrupts=lambda _: None, callbacks=dict(_CB),
        )
        assert _auto_rows(b, tid) == ["cid-2"]  # keep=1 → 最旧行被修剪
        assert time_travel.latest_snapshot_row(a, tid) is None  # A 零行
    finally:
        _finish(monkeypatch, run)


def test_rootless_turn_falls_back_to_global_root(monkeypatch):
    """S4（AC4 守卫，前后皆绿）：无根回合 → 旧版无根裸读路径逐字节保留
    （配置读 cwd 发现的 A、commit 进全局根 A）。"""
    a, _b, run = _mk_env(monkeypatch, a_auto=True)
    try:
        a_head = _head(a)
        (a / "file.txt").write_text("v2", encoding="utf-8")

        agent = _StreamAgent(("cid-433-s4",))
        ok = streaming.run_agent_turn(
            agent, "t-433-s4", "hi",
            handle_interrupts=lambda _: None,
            callbacks=dict(_CB),
        )
        assert ok.ok is True
        assert _head(a) != a_head  # 旧行为：落全局根仓库
        assert any("jarvis-auto" in m for m in _log_messages(a))
        assert time_travel.latest_snapshot_row(a, "t-433-s4") is not None
    finally:
        _finish(monkeypatch, run)


def test_auto_compact_passes_permission_state_to_compact(monkeypatch):
    """S5：streaming 自动压缩（#32 路径）透传 permission_state（#427 seam：
    token 预算会话绑定读）。baseline 红：不透传 → 捕获 None。"""
    run = _BASE / uuid.uuid4().hex[:10]
    os.makedirs(run, exist_ok=True)
    monkeypatch.setenv("JARVIS_HOME", str(run / "jh"))
    a = run / "proj_a"
    _mk_project(a, "model-a", auto=False)  # 自动快照关（聚焦压缩路径）
    monkeypatch.chdir(a)
    try:
        seen: dict = {}

        def fake_compact(agent, tid, guide=None, *, permission_state=None):
            seen["state"] = permission_state
            return "已压缩上下文：测试（仅消息层）"

        monkeypatch.setattr(commands, "compact", fake_compact)
        state = {"project_root": Path("X:/nonexistent-433")}
        agent = _OverflowAgent()
        ok = streaming.run_agent_turn(
            agent, "t-433-s5", "hi",
            permission_state=state,
            handle_interrupts=lambda _: None,
            callbacks=dict(_CB),
        )
        assert ok.ok is True
        assert len(agent.stream_calls) == 2  # 压缩后重放
        assert seen["state"] is state  # 透传同一 state 对象
    finally:
        _finish(monkeypatch, run)


# ---------------------------------------------------------------- GUI 调用方透传


def test_gui_undo_redo_pass_session_root(qapp, monkeypatch):
    """G1：_on_undo_for/_on_redo_for 透传 root=runtime.config.project_root。
    baseline 红：不透传 → 捕获 None。"""
    from src.gui import replay

    home = new_home()
    try:
        rt = _fake_runtime()
        p = GuiPresenter(rt, UiBridge())
        win = MainWindow(p, p.bridge)
        seen: dict = {}

        def _undo(agent, tid, n=1, root=None):
            seen["undo_root"] = root
            return "已撤回 1 条"

        def _redo(agent, tid, root=None):
            seen["redo_root"] = root
            return "已恢复到撤回前状态"

        monkeypatch.setattr(commands, "undo", _undo)
        monkeypatch.setattr(commands, "redo", _redo)
        monkeypatch.setattr(commands, "last_user_input", lambda agent, tid: "")
        monkeypatch.setattr(replay, "thread_record", lambda agent, tid, **k: [])
        monkeypatch.setattr(p, "run_command", lambda fn, tid: fn())
        win._on_undo_for("t-g1")
        win._on_redo_for("t-g1")
        assert seen["undo_root"] == rt.config.project_root
        assert seen["redo_root"] == rt.config.project_root
    finally:
        cleanup_home(home)


def test_gui_snapshot_and_reports_pass_session_root(qapp, monkeypatch):
    """G2：_on_snapshot/_on_snapshots_list/_on_diff_review 透传会话绑定根
    （快照/GC 文案/审查基线读对项目的 git 目录）。baseline 红：捕获 None。"""
    home = new_home()
    try:
        rt = _fake_runtime()
        p = GuiPresenter(rt, UiBridge())
        win = MainWindow(p, p.bridge)
        seen: dict = {}

        def _snap(agent, tid, root=None):
            seen["snap_root"] = root
            return "已记录文件快照"

        def _list(root=None):
            seen["list_root"] = root
            return "（快照列表）"

        def _diff(file=None, root=None):
            seen["diff_root"] = root
            return "（无变更）"

        monkeypatch.setattr(commands, "snapshot", _snap)
        monkeypatch.setattr(commands, "list_snapshots", _list)
        monkeypatch.setattr(commands, "diff_review", _diff)
        shown: list = []
        monkeypatch.setattr(
            main_window_mod, "make_text_dialog",
            lambda title, text, parent=None: shown.append(title),
        )
        monkeypatch.setattr(p, "run_command", lambda fn, tid: fn())
        win._switch_to("sess-g2")
        win._on_snapshot()
        win._on_snapshots_list()
        win._on_diff_review()
        assert seen["snap_root"] == rt.config.project_root
        assert seen["list_root"] == rt.config.project_root
        assert seen["diff_root"] == rt.config.project_root
        assert shown  # 报告走对话框捕获桩（未真弹窗）
    finally:
        cleanup_home(home)


def test_gui_time_travel_dialog_passes_root_and_permission_state(qtbot, monkeypatch):
    """G3：TimeTravelDialog 四按钮透传——snapshot/list/diff 带 root、
    compact 带 permission_state（#427 seam）。baseline 红：全捕获 None。"""
    from PySide6.QtWidgets import QMessageBox

    from src.gui.time_travel_dialog import TimeTravelDialog

    home = new_home()
    try:
        rt = _fake_runtime()
        p = GuiPresenter(rt, UiBridge())
        monkeypatch.setattr(commands, "boundary_checkpoints", lambda agent, tid: [])
        dlg = TimeTravelDialog(p, "t-g3")
        qtbot.addWidget(dlg)
        seen: dict = {}

        def _snap(agent, tid, root=None):
            seen["snap_root"] = root
            return "已记录文件快照"

        def _list(root=None):
            seen["list_root"] = root
            return "x"

        def _diff(file=None, root=None):
            seen["diff_root"] = root
            return "x"

        def _compact(agent, tid, guide=None, *, permission_state=None):
            seen["compact_state"] = permission_state
            return "已压缩上下文"

        monkeypatch.setattr(commands, "snapshot", _snap)
        monkeypatch.setattr(commands, "list_snapshots", _list)
        monkeypatch.setattr(commands, "diff_review", _diff)
        monkeypatch.setattr(commands, "compact", _compact)
        monkeypatch.setattr(p, "run_command", lambda fn, tid: fn())
        monkeypatch.setattr(QMessageBox, "exec", lambda self: None)  # 防阻塞
        dlg._snapshot()
        dlg._list_snapshots()
        dlg._diff_review()
        dlg._compact()
        assert seen["snap_root"] == rt.config.project_root
        assert seen["list_root"] == rt.config.project_root
        assert seen["diff_root"] == rt.config.project_root
        assert seen["compact_state"] is rt.permission_state
    finally:
        cleanup_home(home)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
