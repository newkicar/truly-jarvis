"""#93/#94 侧线程生命周期 + terminal-only fork 内核集成测试。

纪律：tests/.tmp_side_fork/<uuid8> 自建目录（os.makedirs，禁用 tmp_path/mkdtemp）；
路由检查点器落真盘 + fake agent（get_state/get_state_history 纯内存、对源 DB 零写；
update_state 首写把侧 .db 落进真 router）。

验收映射：a -> #94① 源 DB 零写（sha256 digest）/ c -> #107② 无 terminal head
快照 fork（悬挂剥离、源 digest 不变）/ d -> #94④ yolo 线程级隔离 / e -> #93①
sidecar 内容 / f -> #93② /sessions 分组 + 续编号 / g -> #93③ 删源线程后
resume + /side close / h -> sidecar 生命周期。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import uuid

from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.base import empty_checkpoint

from src import commands
from src.checkpoint_router import RoutingCheckpointer
from src.permissions import side_open, yolo_active, yolo_on


def _cfg(tid: str) -> dict:
    return {"configurable": {"thread_id": tid, "checkpoint_ns": ""}}


def _put_cp(r: RoutingCheckpointer, tid: str, i: int = 0) -> None:
    cp = empty_checkpoint()
    cp["id"] = f"00000000-0000-7000-8000-{i:012d}"
    r.put(_cfg(tid), cp, {"source": "input", "step": i}, {})


class _Case:
    def __init__(self) -> None:
        self.dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            ".tmp_side_fork",
            uuid.uuid4().hex[:8],
        )
        os.makedirs(self.dir, exist_ok=True)
        self.r = RoutingCheckpointer(os.path.join(self.dir, "checkpoints.sqlite"))

    def teardown(self) -> None:
        try:
            self.r.close()
        except Exception:
            pass
        shutil.rmtree(self.dir, ignore_errors=True)


def _digest(c: _Case, tid: str):
    path = c.r.file_path(tid)
    if path is None:
        return None
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    with open(str(path), "rb") as f:
        return hashlib.sha256(f.read()).digest()


class _Head:
    def __init__(self, messages, next_=None, tid="t-main", checkpoint_id=None):
        cfg = {"thread_id": tid, "checkpoint_ns": ""}
        if checkpoint_id:
            cfg["checkpoint_id"] = checkpoint_id
        self.values = {"messages": list(messages)}
        self.next = next_
        self.config = {"configurable": cfg}


class _ForkAgent:
    """fake agent：源线程状态纯内存（源 DB 文件零写）；新 tid 首写落侧 .db 进真 router。

    pending=True + no_terminal=True 模拟「回合进行中 / 首轮未完成」（历史无 terminal）。
    """

    def __init__(self, cp, main_msgs, pending=False, no_terminal=False, terminal_msgs=None):
        self.checkpointer = cp
        self.main_msgs = list(main_msgs)
        self.pending = pending
        self.no_terminal = bool(no_terminal)
        self.terminal_msgs = list(terminal_msgs if terminal_msgs is not None else main_msgs)
        self.threads: dict = {}

    def get_state(self, config):
        tid = config["configurable"]["thread_id"]
        if tid == "t-main":
            return _Head(self.main_msgs, next_="model" if self.pending else None,
                         checkpoint_id="cp-term-1")
        return _Head(self.threads.get(tid, []), next_=None, tid=tid)

    def get_state_history(self, config=None):
        if config["configurable"]["thread_id"] != "t-main":
            return []
        head = _Head(self.main_msgs, next_="model" if self.pending else None,
                     checkpoint_id="cp-term-1")
        if self.pending:
            if self.no_terminal:
                return [head]
            terminal = _Head(self.terminal_msgs, next_=None, checkpoint_id="cp-term-1")
            return [head, terminal]
        return [head]

    def update_state(self, config, values=None, as_node=None):
        tid = config["configurable"]["thread_id"]
        msgs = list((values or {}).get("messages", []))
        if tid not in self.threads:
            cp = empty_checkpoint()
            cp["id"] = "00000000-0000-7000-8000-000000000001"
            self.checkpointer.put(_cfg(tid), cp, {"source": "input", "step": 0}, {})
        self.threads[tid] = msgs
        return {"configurable": {"thread_id": tid}, "checkpoint_id": "cp-fork"}


def _msgs():
    return [
        HumanMessage("问题 1", id="m1"),
        AIMessage("回答 1", id="a1"),
        HumanMessage("问题 2", id="m2"),
        AIMessage("回答 2", id="a2"),
    ]


# ---------------------------------------------------------------- a (#94①)
def test_fork_zero_write_to_source_db():
    c = _Case()
    try:
        _put_cp(c.r, "t-main")
        d0 = _digest(c, "t-main")
        assert d0 is not None
        agent = _ForkAgent(c.r, _msgs())
        text, new_tid = commands.open_side(agent, "t-main", {})
        assert new_tid is not None and new_tid.startswith("side-")
        assert "已开 side 会话" in text
        side_path = c.r.file_path(new_tid)
        assert side_path is not None
        assert side_path.name == f"side_{new_tid[5:]}.db"
        assert side_path.exists()
        # 源线程 .db 零写：digest 不变
        assert _digest(c, "t-main") == d0
        # boundary SystemMessage 位于 0 位
        assert agent.threads[new_tid][0].type == "system"
        assert len(agent.threads[new_tid]) == 5
    finally:
        c.teardown()


# ---------------------------------------------------------------- c (#107②)
def test_no_terminal_forks_head_snapshot():
    c = _Case()
    try:
        _put_cp(c.r, "t-main")
        d0 = _digest(c, "t-main")
        agent = _ForkAgent(c.r, _msgs(), pending=True, no_terminal=True)
        text, new_tid = commands.open_side(agent, "t-main", {})
        # #107②：无 terminal → fork head 快照（_msgs 无悬挂调用，原样 4 条）；
        # 源 DB 零写、sidecar 照写且 terminal_checkpoint_id = ""
        assert new_tid.startswith("side-")
        forked = agent.threads[new_tid]
        assert forked[0].type == "system"
        assert len(forked) == 5
        assert "已开 side 会话" in text
        assert _digest(c, "t-main") == d0
        meta = c.r.fork_meta(new_tid)
        assert meta is not None
        assert meta["terminal_checkpoint_id"] == ""
        # #118：继承轮数 = 快照保留的 HumanMessage 计数（_msgs 2 轮）
        assert meta["inherited_message_count"] == 2
    finally:
        c.teardown()


# ---------------------------------------------------------------- d (#94④)
def test_yolo_thread_isolation():
    c = _Case()
    try:
        _put_cp(c.r, "t-main")
        agent = _ForkAgent(c.r, _msgs())
        state: dict = {}
        assert yolo_on(state, "t-main") is True
        text, new_tid = commands.open_side(agent, "t-main", state)
        assert new_tid is not None
        # yolo 按线程键控：侧线程未登记即关，主线保持开
        assert yolo_active(state, new_tid) is False
        assert yolo_active(state, "t-main") is True
    finally:
        c.teardown()


# ---------------------------------------------------------------- e (#93①)
def test_fork_sidecar_contents():
    c = _Case()
    try:
        _put_cp(c.r, "t-main")
        agent = _ForkAgent(c.r, _msgs())
        _, new_tid = commands.open_side(agent, "t-main", {})
        assert new_tid is not None
        meta = c.r.fork_meta(new_tid)
        assert set(meta) == {
            "source_tid", "terminal_checkpoint_id", "created_at", "ephemeral",
            "inherited_message_count",  # #118：继承主线轮数
        }
        assert meta["source_tid"] == "t-main"
        assert meta["terminal_checkpoint_id"] == "cp-term-1"
        assert meta["ephemeral"] is True
        assert meta["created_at"]
        # #118：_msgs 含 2 条 HumanMessage → 基于主线第 2 轮
        assert meta["inherited_message_count"] == 2
        # 源线程无 sidecar
        assert c.r.fork_meta("t-main") is None
    finally:
        c.teardown()


# ---------------------------------------------------------------- f (#93②)
def test_sessions_groups_ephemeral_threads():
    c = _Case()
    try:
        _put_cp(c.r, "t-main", i=0)
        _put_cp(c.r, "side-abc", i=1)  # i=1 更新，list_thread_ids 降序在前
        c.r.record_fork_meta("side-abc", {"source_tid": "t-main", "ephemeral": True})
        agent = _ForkAgent(c.r, _msgs())
        out = commands.list_sessions(agent)
        for frag in ("历史会话:", "临时侧线程:", "1. t-main", "2. side-abc"):
            assert frag in out
        assert out.index("1. t-main") < out.index("临时侧线程:") < out.index("2. side-abc")
        # 续编号解析：主线在前、侧线程在后
        assert commands.resolve_session_target(agent, "1") == "t-main"
        assert commands.resolve_session_target(agent, "2") == "side-abc"
    finally:
        c.teardown()


# ---------------------------------------------------------------- g (#93③)
def test_side_survives_source_thread_deletion(monkeypatch):
    c = _Case()
    try:
        _put_cp(c.r, "t-main")
        agent = _ForkAgent(c.r, _msgs())
        _, new_tid = commands.open_side(agent, "t-main", {})
        assert new_tid is not None
        # 删源线程（.db 独立分片）：侧线程可 resume、sidecar 仍在
        c.r.delete_thread("t-main")
        assert c.r.get_tuple(_cfg(new_tid)) is not None
        assert c.r.fork_meta(new_tid) is not None
        state: dict = {}
        side_open(state, new_tid, "t-main")
        calls = []
        def _delete(a, target, current):
            calls.append((target, current))
            return f"已删除会话 {target}", None
        monkeypatch.setattr(commands, "delete_session", _delete)
        out_text, parent = commands.close_side(agent, new_tid, state)
        assert calls == [(new_tid, "t-main")]
        assert parent == "t-main"
        assert "已删除 side 会话并返回主线 t-main" in out_text
    finally:
        c.teardown()


# ---------------------------------------------------------------- h (sidecar 生命周期)
def test_sidecar_lifecycle():
    c = _Case()
    try:
        _put_cp(c.r, "side-x")
        base = c.r.file_path("side-x")
        assert base is not None
        sidecar = base.with_name(base.name[: -len(".db")] + ".meta.json")
        assert not sidecar.exists()
        c.r.record_fork_meta("side-x", {"ephemeral": True})
        assert sidecar.exists()
        assert c.r.fork_meta("side-x") == {"ephemeral": True}
        c.r.delete_thread("side-x")
        assert not sidecar.exists()
        # 未知线程静默 no-op：不建文件、不误读
        c.r.delete_thread("nope")
        assert c.r.file_path("nope") is None
        assert c.r.fork_meta("nope") is None
    finally:
        c.teardown()


# #118 N=0：空主线会话可开侧（inherited_message_count=0，侧线程仅 boundary）
def test_empty_mainline_fork_inherited_zero():
    c = _Case()
    try:
        _put_cp(c.r, "t-main")
        agent = _ForkAgent(c.r, [])
        text, new_tid = commands.open_side(agent, "t-main", {})
        assert new_tid is not None and new_tid.startswith("side-")
        forked = agent.threads[new_tid]
        assert len(forked) == 1 and forked[0].type == "system"  # 仅 boundary，无继承历史
        assert "基于主线第 0 轮" in text
        meta = c.r.fork_meta(new_tid)
        # #118：展示切片量 = 1 + 0 = 1（只切 boundary）
        assert meta["inherited_message_count"] == 0
    finally:
        c.teardown()
