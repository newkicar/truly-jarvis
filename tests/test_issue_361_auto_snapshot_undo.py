"""#361: 回合边界自动快照 + /undo 一键回退（文件+会话对齐）+ /redo 恢复。

Seams:
- time_travel.auto_snapshot / latest_snapshot_row / prune_auto_snapshots /
  delete_snapshot_rows_by_marker：marker 列迁移、脏树 commit、干净树边界行、
  非 git / 空仓库跳过、GC 修剪、undo-pre 单层备份；
- streaming._auto_snapshot_turn：交互回合才拍（replay 轮不拍）、配置关跳过、
  失败不阻断、undo/redo 栈作废；
- commands.undo 主路径（快照对齐）/ 回落路径（消息层）、commands.redo、
  /snapshots marker 标记、/doctor 自动快照行、dispatch /redo。

目录纪律（本机禁用 pytest tmp_path / tempfile.mkdtemp）：
tempfile.gettempdir() 自建目录 + uuid + finally rmtree。
git 仓库 = 临时目录内 git init + 自有文件；被测代码 project_root 一律指向
临时仓库（monkeypatch commands.project_root / project_paths.set_runtime_project_root），
绝不触碰工作区仓库本身（不 add/commit/reset/stash 工作区）。
"""
import os
import shutil
import stat
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Annotated, TypedDict

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages

from src import commands, project_paths, streaming, time_travel
from src.config import Config

# ---------------------------------------------------------------- helpers


def _dir(tag: str) -> Path:
    base = Path(tempfile.gettempdir())
    root = base / f"jarvis-361-{tag}-{uuid.uuid4().hex[:8]}"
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


def _git(root: Path, *args: str) -> str:
    r = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t",
         "-c", "core.autocrlf=false", *args],
        cwd=str(root), capture_output=True, text=True,
    )
    assert r.returncode == 0, f"{args} failed: {r.stderr}"
    return r.stdout.strip()


def _init_git_repo(root: Path) -> None:
    """临时 git 仓库：git init + file.txt=v1 + .gitignore 预置 + init commit（确定双平台行为）。"""
    (root / "file.txt").write_text("v1", encoding="utf-8")
    project_paths.ensure_gitignore(root)
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")


def _head(root: Path) -> str:
    return _git(root, "rev-parse", "HEAD")


def _log_messages(root: Path) -> list[str]:
    out = _git(root, "log", "--pretty=%s")
    return [ln for ln in out.splitlines() if ln]


class _SnapState(TypedDict):
    messages: Annotated[list, add_messages]


def _echo(state: _SnapState) -> _SnapState:
    return {"messages": [AIMessage(content="echo:" + state["messages"][-1].content)]}


def _build_graph_agent():
    """最小真图 agent（InMemorySaver）：get_state/update_state/get_state_history 全真。"""
    g = StateGraph(_SnapState)
    g.add_node("echo", _echo)
    g.add_edge(START, "echo")
    g.add_edge("echo", END)
    cp = InMemorySaver()
    return g.compile(checkpointer=cp)


class _TextFake(BaseChatModel):
    """streaming 钩子测试用的最简 fake 模型（bind_tools 存在即可）。"""

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(
            generations=[ChatGeneration(message=AIMessage(content="ok"))]
        )

    @property
    def _llm_type(self) -> str:
        return "snap361-fake"


class _StreamAgent:
    """run_agent_turn 用 fake agent：记录 stream_events 调用 + 真 StateSnapshot head。"""

    def __init__(self, head_cid: str | None = None):
        self.calls: list = []
        self._head_cid = head_cid

    def stream_events(self, payload, *, version, config, control=None):
        self.calls.append(payload)

        class _S:
            interrupted = False
            interrupts = None
            output = None

            def interleave(self, *kinds):
                if False:
                    yield

        return _S()

    def get_state(self, config, *a, **k):
        if self._head_cid is None:
            raise AttributeError("no state")
        return type(
            "Head", (), {"config": {"configurable": {"checkpoint_id": self._head_cid}}}
        )()


_CB = {
    "on_subagent": lambda *a: None,
    "on_tool_call": lambda *a: None,
    "on_message_delta": lambda d: None,
}


def _patch_root(monkeypatch, root: Path) -> None:
    """把 commands.project_root / time_travel 的 root 解析统一指向临时仓库。"""
    monkeypatch.setattr(commands, "project_root", lambda: root)
    project_paths.set_runtime_project_root(root)


def _force_snapshot_auto(monkeypatch, on: bool) -> None:
    # #428: snapshot_auto_enabled 增加可选 root 参（会话绑定）；lambda 收 *a/**k 保持
    # seam 签名兼容（断言不变，仅适配调用形态）。
    monkeypatch.setattr(commands, "snapshot_auto_enabled", lambda *a, **k: on)


# ---------------------------------------------------------------- AC1: 自动快照触发


def test_auto_snapshot_dirty_tree_commits_with_marker(monkeypatch):
    """AC1a：一轮改了文件 → 自动快照 commit（消息带 jarvis-auto 标记）+ 快照行。"""
    root = _dir("dirty")
    try:
        _init_git_repo(root)
        _patch_root(monkeypatch, root)
        before = _head(root)
        (root / "file.txt").write_text("v2", encoding="utf-8")

        row = time_travel.auto_snapshot(root, "t1", "cid-1", marker=time_travel.MARKER_AUTO)

        assert row is not None and row["committed"] is True
        assert row["checkpoint_id"] == "cid-1"
        assert row["thread_id"] == "t1"
        after = _head(root)
        assert after != before
        msgs = _log_messages(root)
        assert any("jarvis-auto" in m and "cid-1" in m for m in msgs), msgs
        # 快照行可查（latest）
        latest = time_travel.latest_snapshot_row(root, "t1")
        assert latest["commit_hash"] == after
        assert latest["marker"] == time_travel.MARKER_AUTO
    finally:
        _rmtree(root)


def test_auto_snapshot_clean_tree_no_new_commit(monkeypatch):
    """AC1b：下一轮无变更 → 只记边界行（commit=HEAD），不产生新 commit。"""
    root = _dir("clean")
    try:
        _init_git_repo(root)
        _patch_root(monkeypatch, root)
        head_before = _head(root)
        commits_before = len(_log_messages(root))

        row = time_travel.auto_snapshot(root, "t1", "cid-2", marker=time_travel.MARKER_AUTO)

        assert row is not None and row["committed"] is False
        assert row["commit_hash"] == head_before
        assert _head(root) == head_before  # HEAD 未动
        assert len(_log_messages(root)) == commits_before  # 无新提交
        latest = time_travel.latest_snapshot_row(root, "t1")
        assert latest["checkpoint_id"] == "cid-2"
        assert latest["commit_hash"] == head_before
    finally:
        _rmtree(root)


def test_auto_snapshot_non_git_dir_silently_skipped(monkeypatch):
    """AC3a：非 git 目录 → None，不报错不阻断（不创建映射库）。"""
    root = _dir("nongit")
    try:
        _patch_root(monkeypatch, root)
        assert time_travel.auto_snapshot(root, "t1", "cid-x") is None
        # 只读守卫：latest_snapshot_row 不得建库
        assert time_travel.latest_snapshot_row(root, "t1") is None
        assert not (root / time_travel.DB_NAME).exists()
    finally:
        _rmtree(root)


def test_auto_snapshot_empty_repo_gets_initial_commit(monkeypatch):
    """空仓库（git init 无 commit）：ensure_gitignore 写入 .gitignore → 脏树 → 首个
    自动快照即 init commit（与手动 /snapshot 同行为）；快照行可查、HEAD 前进。"""
    root = _dir("emptyrepo")
    try:
        _git(root, "init", "-q")
        _patch_root(monkeypatch, root)
        row = time_travel.auto_snapshot(root, "t1", "cid-e", marker=time_travel.MARKER_AUTO)
        # ensure_gitignore 创建了 .gitignore（未跟踪 → 脏树）→ committed=True
        assert row is not None and row["committed"] is True
        assert row["commit_hash"] == _head(root)
        assert (root / ".gitignore").is_file()
        # 第二次调用：树已干净 → 边界行（不产生新 commit）
        row2 = time_travel.auto_snapshot(root, "t1", "cid-e2", marker=time_travel.MARKER_AUTO)
        assert row2 is not None and row2["committed"] is False
        assert row2["commit_hash"] == row["commit_hash"]
    finally:
        _rmtree(root)


# ---------------------------------------------------------------- streaming 钩子


def test_hook_fires_on_fresh_turn_and_binds_previous_head(monkeypatch):
    """钩子触发时机：fresh user turn → 绑定上一回合终态 head 拍快照。"""
    root = _dir("hook1")
    try:
        _init_git_repo(root)
        _patch_root(monkeypatch, root)
        _force_snapshot_auto(monkeypatch, True)
        (root / "file.txt").write_text("v2", encoding="utf-8")

        agent = _StreamAgent(head_cid="cid-prev")
        statuses: list = []
        cb = dict(_CB)
        cb["on_status"] = statuses.append
        ok = streaming.run_agent_turn(
            agent, "t-hook", "hi",
            handle_interrupts=lambda _: None,
            callbacks=cb,
        )
        assert ok.ok is True
        row = time_travel.latest_snapshot_row(root, "t-hook")
        assert row is not None
        assert row["checkpoint_id"] == "cid-prev"  # 绑定的是上一回合 head
        assert row["marker"] == time_travel.MARKER_AUTO
        assert any("jarvis-auto" in m for m in _log_messages(root))  # 脏树 → 真 commit
        assert any("已自动快照" in s for s in statuses), statuses
    finally:
        _rmtree(root)


def test_hook_skips_replay_turn(monkeypatch):
    """replay 轮（checkpoint_id 非 None）不拍快照。"""
    root = _dir("hook2")
    try:
        _init_git_repo(root)
        _patch_root(monkeypatch, root)
        _force_snapshot_auto(monkeypatch, True)
        (root / "file.txt").write_text("v2", encoding="utf-8")

        agent = _StreamAgent(head_cid="cid-prev")
        streaming.run_agent_turn(
            agent, "t-hook2", None,
            checkpoint_id="cid-0000000-aaaa",
            handle_interrupts=lambda _: None,
            callbacks=dict(_CB),
        )
        assert time_travel.latest_snapshot_row(root, "t-hook2") is None
    finally:
        _rmtree(root)


def test_hook_skips_when_config_off(monkeypatch):
    """AC3b：snapshot.auto=false → 不拍快照、不产生 commit。"""
    root = _dir("hook3")
    try:
        _init_git_repo(root)
        _patch_root(monkeypatch, root)
        _force_snapshot_auto(monkeypatch, False)
        (root / "file.txt").write_text("v2", encoding="utf-8")
        head_before = _head(root)

        agent = _StreamAgent(head_cid="cid-prev")
        streaming.run_agent_turn(
            agent, "t-hook3", "hi",
            handle_interrupts=lambda _: None,
            callbacks=dict(_CB),
        )
        assert time_travel.latest_snapshot_row(root, "t-hook3") is None
        assert _head(root) == head_before  # 零 commit
    finally:
        _rmtree(root)


def test_hook_failure_does_not_block_turn(monkeypatch):
    """git 失败（此处用坏 root 模拟）→ 回合照常完成，不抛异常。"""
    root = _dir("hook4")
    try:
        _patch_root(monkeypatch, root)
        _force_snapshot_auto(monkeypatch, True)
        # root 非 git 仓库：auto_snapshot 返回 None（静默），回合必须正常完成
        agent = _StreamAgent(head_cid="cid-prev")
        ok = streaming.run_agent_turn(
            agent, "t-hook4", "hi",
            handle_interrupts=lambda _: None,
            callbacks=dict(_CB),
        )
        assert ok.ok is True
        assert agent.calls  # stream 确实跑了
    finally:
        _rmtree(root)


def test_hook_invalidates_undo_layer_on_new_turn(monkeypatch):
    """新回合开始 → 该线程 undo/redo 栈作废（/redo 语义失效）。"""
    root = _dir("hook5")
    try:
        _init_git_repo(root)
        _patch_root(monkeypatch, root)
        _force_snapshot_auto(monkeypatch, True)
        commands._UNDO_LAYERS["t-hook5"] = {"backup": {}, "target": {}}
        agent = _StreamAgent(head_cid="cid-prev")
        streaming.run_agent_turn(
            agent, "t-hook5", "hi",
            handle_interrupts=lambda _: None,
            callbacks=dict(_CB),
        )
        assert "t-hook5" not in commands._UNDO_LAYERS
    finally:
        _rmtree(root)


# ---------------------------------------------------------------- AC2: /undo 主路径


def test_undo_snapshot_aligned_restores_files_and_session(monkeypatch):
    """AC2 核心链路：两轮对话 + 文件变更 → /undo → 文件回上一轮初 + 会话对齐 + redo 恢复。

    会话 = 最小真图（InMemorySaver）；快照 = 临时 git 仓库；不触工作区。
    """
    root = _dir("undo-e2e")
    try:
        _init_git_repo(root)
        _patch_root(monkeypatch, root)
        _force_snapshot_auto(monkeypatch, True)

        agent = _build_graph_agent()
        tid = "t-undo"
        cfg = commands.thread_config(tid)

        # --- 回合 1：invoke 后 head 存在（cid1 = 回合 1 终态）---
        agent.invoke({"messages": [HumanMessage(content="q1")]}, config=cfg)
        (root / "file.txt").write_text("v2", encoding="utf-8")  # 回合 1 改文件

        # --- 回合 2 开始前：钩子拍「回合 1 终态」快照（脏树 → commit v2）---
        head1 = agent.get_state(cfg)
        cid1 = head1.config["configurable"]["checkpoint_id"]
        row1 = time_travel.auto_snapshot(root, tid, cid1, marker=time_travel.MARKER_AUTO)
        assert row1 is not None and row1["committed"] is True
        assert (root / "file.txt").read_text(encoding="utf-8") == "v2"

        agent.invoke({"messages": [HumanMessage(content="q2")]}, config=cfg)
        (root / "file.txt").write_text("v3", encoding="utf-8")  # 回合 2 再改（undo 后应回到 v2）

        # --- /undo：回退到 row1（回合 2 开始前 = 回合 1 终态）---
        text = commands.undo(agent, tid)
        assert text.startswith("已撤回"), text
        assert "快照" in text and "commit" in text
        # 文件回到 row1 的 commit（file.txt=v2；v3 是未快照的工作区改动，reset --hard 清掉）
        assert (root / "file.txt").read_text(encoding="utf-8") == "v2"
        # 会话对齐：head 移到 cid1 的 values（q1/AI 回复在，q2 不在）
        msgs = [str(m.content) for m in (agent.get_state(cfg).values or {}).get("messages") or []]
        assert any("q1" in m for m in msgs), msgs
        assert not any("q2" in m for m in msgs), msgs
        head = agent.get_state(cfg)
        assert head.next == (), "对齐后 head 必须终态（undo-terminal 不变量）"

        # --- undo 前备份行可查（AC2：undo-before 状态可查）---
        backup = time_travel.latest_snapshot_row(
            root, tid, exclude_markers=(time_travel.MARKER_AUTO,)
        )
        assert backup is not None
        assert backup["marker"] == time_travel.MARKER_UNDO_PRE
        assert (root / "file.txt").read_text(encoding="utf-8") == "v2"  # 备份 commit 内容 = v2? 否——
        # 备份发生在 undo 之前：此时工作区 = v3（脏）→ 备份 commit 内容应为 v3
        # （上面 reset --hard 已把 v3 冲掉，但备份 commit 仍在历史里）
        backup_content = _git(root, "show", f"{backup['commit_hash']}:file.txt").strip()
        assert backup_content == "v3", backup_content

        # --- /redo：文件+会话恢复回备份状态 ---
        rtext = commands.redo(agent, tid)
        assert rtext.startswith("已恢复"), rtext
        assert (root / "file.txt").read_text(encoding="utf-8") == "v3"
        msgs = [str(m.content) for m in (agent.get_state(cfg).values or {}).get("messages") or []]
        assert any("q2" in m for m in msgs), msgs  # 会话对齐回备份 checkpoint
        assert "t-undo" not in commands._UNDO_LAYERS  # redo 后栈弹出
    finally:
        _rmtree(root)


def test_undo_falls_back_to_message_layer_without_snapshot_rows(monkeypatch):
    """无快照行的线程（老会话/测试桩）→ 回落消息层撤回（test_undo 契约保持）。

    回落路径会走消息层 update_state（RemoveMessage 外科删除）——fake agent
    记录调用而非抛错；断言返回文案 = 消息层语义（「仅消息层；文件未动」）。
    """
    root = _dir("fallback")
    try:
        _patch_root(monkeypatch, root)
        _force_snapshot_auto(monkeypatch, True)  # 配置开但线程无行

        class _Head:
            values = {"messages": [HumanMessage("m1", id="m1"), AIMessage("a1", id="m2")]}

        class _A:
            def __init__(self):
                self.updates = []

            def get_state(self, config):
                return _Head()

            def update_state(self, config, values=None, as_node=None):
                self.updates.append((config, values, as_node))

        agent = _A()
        text = commands.undo(agent, "t-noRows")
        assert text.startswith("已撤回 1 条消息（仅消息层"), text
        assert "文件未动" in text
        assert len(agent.updates) == 1  # 消息层外科删除发生（非快照对齐路径）
    finally:
        _rmtree(root)


def test_undo_double_call_blocked_until_new_turn(monkeypatch):
    """单层栈：undo 后再 undo → 提示先 /redo 或新回合（不无限回退）。"""
    root = _dir("double")
    try:
        _init_git_repo(root)
        _patch_root(monkeypatch, root)
        _force_snapshot_auto(monkeypatch, True)

        agent = _build_graph_agent()
        tid = "t-double"
        cfg = commands.thread_config(tid)
        agent.invoke({"messages": [HumanMessage(content="q1")]}, config=cfg)
        head = agent.get_state(cfg)
        cid = head.config["configurable"]["checkpoint_id"]
        time_travel.auto_snapshot(root, tid, cid, marker=time_travel.MARKER_AUTO)

        assert commands.undo(agent, tid).startswith("已撤回")
        second = commands.undo(agent, tid)
        assert "/redo" in second and "已回退" in second
    finally:
        _rmtree(root)


def test_redo_without_undo_returns_notice(monkeypatch):
    """无栈 /redo → 提示（不炸）。"""
    root = _dir("noredO")
    try:
        _patch_root(monkeypatch, root)
        text = commands.redo(object(), "t-none")
        assert "没有可恢复的撤回" in text
    finally:
        _rmtree(root)


def test_manual_snapshot_invalidates_undo_layer(monkeypatch):
    """手动 /snapshot = 用户新动作 → undo/redo 栈作废。"""
    root = _dir("inv")
    try:
        _patch_root(monkeypatch, root)
        commands._UNDO_LAYERS["t-inv"] = {"backup": {}, "target": {}}

        class _Head:
            values = {"messages": []}
            config = {"configurable": {"checkpoint_id": "cid-s"}}

        class _A:
            def get_state(self, config):
                return _Head()

        # snapshot() 内部走 time_travel.snapshot（脏树才 commit）；这里只验证栈作废
        commands.snapshot(_A(), "t-inv")
        assert "t-inv" not in commands._UNDO_LAYERS
    finally:
        _rmtree(root)


# ---------------------------------------------------------------- AC4: GC 上限


def test_prune_auto_snapshots_keeps_recent_n(monkeypatch):
    """AC4：自动快照行超过 keep → 修剪最旧（手动行/备份行不动）。"""
    root = _dir("prune")
    try:
        _init_git_repo(root)
        _patch_root(monkeypatch, root)
        # 5 条自动行 + 1 手动行 + 1 备份行
        for i in range(5):
            (root / f"f{i}.txt").write_text(f"v{i}", encoding="utf-8")
            time_travel.auto_snapshot(root, "t1", f"cid-a{i}", marker=time_travel.MARKER_AUTO)
        (root / "manual.txt").write_text("m", encoding="utf-8")
        time_travel.snapshot(root, "t1", "cid-manual")
        time_travel.auto_snapshot(root, "t1", "cid-pre", marker=time_travel.MARKER_UNDO_PRE)

        removed = time_travel.prune_auto_snapshots(root, "t1", 2)
        assert removed == 3
        rows = time_travel.list_snapshots(root)
        autos = [r for r in rows if r[4] == time_travel.MARKER_AUTO]
        assert len(autos) == 2
        # 保留的是最近两条（cid-a3, cid-a4）
        assert {r[0] for r in autos} == {"cid-a3", "cid-a4"}
        # 手动/备份行不动
        assert any(r[0] == "cid-manual" for r in rows)
        assert any(r[0] == "cid-pre" for r in rows)
    finally:
        _rmtree(root)


def test_auto_snapshot_prunes_inline_with_keep(monkeypatch):
    """auto_snapshot(keep=N) 内联修剪：第 N+1 条自动行写入后立即修剪到 N。"""
    root = _dir("inline-prune")
    try:
        _init_git_repo(root)
        _patch_root(monkeypatch, root)
        for i in range(4):
            (root / f"g{i}.txt").write_text(f"v{i}", encoding="utf-8")
            time_travel.auto_snapshot(
                root, "t1", f"cid-g{i}", marker=time_travel.MARKER_AUTO, keep=2
            )
        autos = [r for r in time_travel.list_snapshots(root) if r[4] == time_travel.MARKER_AUTO]
        assert {r[0] for r in autos} == {"cid-g2", "cid-g3"}
    finally:
        _rmtree(root)


# ---------------------------------------------------------------- /snapshots 标记 + doctor


def test_list_snapshots_marks_auto_and_backup(monkeypatch):
    """AC3/TUI 提示：/snapshots 行标记 [自动] / [撤回前备份]，手动无标记。"""
    root = _dir("marks")
    try:
        _init_git_repo(root)
        _patch_root(monkeypatch, root)
        (root / "a.txt").write_text("x", encoding="utf-8")
        time_travel.auto_snapshot(root, "t1", "cid-auto", marker=time_travel.MARKER_AUTO)
        (root / "b.txt").write_text("y", encoding="utf-8")  # 手动快照前制造变更（否则干净树不产生行）
        time_travel.snapshot(root, "t1", "cid-manual")
        (root / "c.txt").write_text("z", encoding="utf-8")
        time_travel.auto_snapshot(root, "t1", "cid-pre", marker=time_travel.MARKER_UNDO_PRE)

        text = commands.list_snapshots()
        # 只取数据行（"  N. [ts] ..." 缩进数字序号），排除尾部提示行（也含 cid-）
        import re as _re

        lines = {}
        for ln in text.splitlines():
            m = _re.match(r"\s+\d+\.\s.*cid-(\w{3,4})", ln)
            if m:
                lines[m.group(1)] = ln
        assert "[自动]" in lines["auto"]
        assert "[撤回前备份]" in lines["pre"]
        assert "[自动]" not in lines["manu"] and "[撤回前备份]" not in lines["manu"]
        assert "→ [自动]=回合边界自动快照" in text
    finally:
        _rmtree(root)


def test_doctor_report_snapshot_line(monkeypatch):
    """/doctor 自动快照状态行：开（git 仓库）/ 关 / 不可用（非 git）三态。"""
    root = _dir("doctor")
    try:
        _init_git_repo(root)

        def _cfg(snapshot_auto: bool, root_: Path):
            return Config(
                project_root=root_,
                base_url="u", api_key="k", model_id="m", tavily_key="t",
                vault_path=None, memory_dir=root_, checkpoint_db=root_ / "c.sqlite",
                schedules_dir=root_, skills=(), mcps={}, permissions={}, hooks={},
                agents={}, rag_ollama_base_url="", rag_embed_model="",
                execution_max_steps=200, tui={}, snapshot_auto=snapshot_auto,
            )

        on_line = commands._snapshot_doctor_line(_cfg(True, root))
        assert "自动快照: 开启" in on_line and "/undo" in on_line
        off_line = commands._snapshot_doctor_line(_cfg(False, root))
        assert "自动快照: 关闭" in off_line and "snapshot.auto=false" in off_line
        nongit = _dir("doctor-nogit")
        try:
            ng_line = commands._snapshot_doctor_line(_cfg(True, nongit))
            assert "自动快照: 不可用" in ng_line and "非 git 仓库" in ng_line
        finally:
            _rmtree(nongit)
    finally:
        _rmtree(root)


# ---------------------------------------------------------------- dispatch /redo + undo 用法


def test_dispatch_redo_and_undo_usage(monkeypatch):
    """dispatch：/redo 无参进 redo()；/redo 带参 / /undo 带参 → 用法提示。"""
    root = _dir("dispatch")
    try:
        _patch_root(monkeypatch, root)
        calls: list = []
        monkeypatch.setattr(commands, "redo", lambda a, t, root=None: calls.append(("redo", t)) or "已恢复到撤回前状态")
        monkeypatch.setattr(commands, "undo", lambda a, t, n=1, root=None: calls.append(("undo", t)) or "已撤回")

        class _A:
            pass

        agent = _A()
        text, new_tid, _ = commands.dispatch_command(agent, "t-disp", "/redo", None)
        assert text == "已恢复到撤回前状态" and calls == [("redo", "t-disp")]
        text, _, _ = commands.dispatch_command(agent, "t-disp", "/redo extra", None)
        assert "用法: /redo" in text
        text, _, _ = commands.dispatch_command(agent, "t-disp", "/undo extra", None)
        assert "用法: /undo" in text
        text, _, _ = commands.dispatch_command(agent, "t-disp", "/undo", None)
        assert text == "已撤回" and ("undo", "t-disp") in calls
    finally:
        _rmtree(root)


# ---------------------------------------------------------------- 配置解析


def test_config_snapshot_auto_default_and_off():
    """snapshot.auto 缺省 True；显式 false 关；非布尔回落 True（纯解析，不触网）。"""
    from src.config import load_config

    _ENV = {"BASE_URL": "u", "API_KEY": "k", "MODEL_ID": "m", "TAVILY_KEY": "t"}

    def _load(snapshot_section):
        root = _dir("cfg")
        try:
            json_file = root / "jarvis.json"
            import json as _json

            payload = {"snapshot": snapshot_section} if snapshot_section is not None else {}
            json_file.write_text(_json.dumps(payload), encoding="utf-8")
            return load_config(
                json_file=json_file, project_root=root, env_overrides=_ENV
            )
        finally:
            _rmtree(root)

    assert _load(None).snapshot_auto is True  # 无 snapshot 段 → 缺省 True
    assert _load({"auto": False}).snapshot_auto is False  # 显式关
    assert _load({"auto": "yes"}).snapshot_auto is True  # 非布尔 → 回落 True（告警不抛）


def test_snapshot_auto_enabled_reads_config():
    """commands.snapshot_auto_enabled：配置可读 → 透传 Config.snapshot_auto；读取失败 → False。"""
    import src.config as config_mod

    root = _dir("enabled")
    try:
        _init_git_repo(root)
        json_file = root / "jarvis.json"
        json_file.write_text('{"snapshot": {"auto": false}}', encoding="utf-8")

        real_load = config_mod.load_config
        monkeypatched = {
            "call": 0,
        }

        def _fake_load(*a, **k):
            monkeypatched["call"] += 1
            return real_load(json_file=json_file, project_root=root,
                             env_overrides={"BASE_URL": "u", "API_KEY": "k",
                                            "MODEL_ID": "m", "TAVILY_KEY": "t"})

        config_mod.load_config = _fake_load
        try:
            # commands.snapshot_auto_enabled 内部 from src.config import load_config
            # → monkeypatch 模块属性即可拦截
            assert commands.snapshot_auto_enabled() is False
        finally:
            config_mod.load_config = real_load

        # 读取失败（无 .env 环境）→ 保守 False：用不存在的 json + 无 overrides 触发 KeyError
        def _boom(*a, **k):
            raise KeyError("missing")

        config_mod.load_config = _boom
        try:
            assert commands.snapshot_auto_enabled() is False
        finally:
            config_mod.load_config = real_load
    finally:
        _rmtree(root)
