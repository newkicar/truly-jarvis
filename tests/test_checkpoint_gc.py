"""#143 checkpoint 保留策略 GC + 子代理线程清理（M5）单测。

纪律：tests/.tmp_checkpoint_gc/<uuid8> 自建目录（os.makedirs，禁 tmp_path/mkdtemp），
每用例 teardown rmtree；M5 重启用例共享同一 _Case 的 c.r（新 wrapper + 同 checkpointer）。
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import time
import uuid
from typing import Annotated, TypedDict

from langchain_core.messages import HumanMessage
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import Command

from src import checkpoint_gc
from src.checkpoint_gc import gc_all, gc_thread, on_high_watermark, spawn_gc
from src.checkpoint_router import RoutingCheckpointer
from src.subagent_hitl import wrap_subagents_with_hitl
from tests.test_subagent_hitl import STATE, C, _bot_spec, make_model, work


def _cfg(tid: str) -> dict:
    return {"configurable": {"thread_id": tid, "checkpoint_ns": ""}}


def _cp_id(i: int) -> str:
    return f"00000000-0000-7000-8000-{i:012d}"


def _put_cp(r: RoutingCheckpointer, tid: str, i: int = 0) -> None:
    cp = empty_checkpoint()
    cp["id"] = _cp_id(i)
    r.put(_cfg(tid), cp, {"source": "input", "step": i}, {})


def _seed_writes(r: RoutingCheckpointer, tid: str, i: int) -> None:
    wcfg = _cfg(tid)
    wcfg["configurable"]["checkpoint_id"] = _cp_id(i)
    r.put_writes(wcfg, [("t", i)], f"task-{i}")


class _Case:
    """每用例自建目录（本机 pytest 基 temp 目录中毒 → 禁 tmp_path/mkdtemp）。"""

    def __init__(self) -> None:
        self.dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            ".tmp_checkpoint_gc",
            uuid.uuid4().hex[:8],
        )
        os.makedirs(self.dir, exist_ok=True)
        self.db = os.path.join(self.dir, "checkpoints.sqlite")
        self.r = RoutingCheckpointer(self.db)

    def teardown(self) -> None:
        try:
            self.r.close()
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(self.dir, ignore_errors=True)


def _build_in(c: _Case, tid: str, *, specs=None, interrupt_on="UNSET", state=None):
    """组装共享 c.r 的外层图（重启再水化用例换新 wrapper、同 checkpointer）。"""
    if interrupt_on == "UNSET":
        interrupt_on = {"work": {"allowed_decisions": ["approve", "reject", "edit"]}}
    st = STATE if state is None else state
    out = wrap_subagents_with_hitl(
        model=make_model(),
        specs=specs if specs is not None else [_bot_spec()],
        interrupt_on=interrupt_on,
        checkpointer=c.r,
        permission_state=st,
        default_tools=[work],
        backend=None,
    )
    C["work"] = 0
    bot = next(s["runnable"] for s in out if s["name"] == "bot")

    class _W:
        def __call__(self, s_state, config):
            return bot.invoke(s_state, config)

    class _S(TypedDict):
        messages: Annotated[list, add_messages]

    g = StateGraph(_S)
    g.add_node("task", _W())
    g.add_edge(START, "task")
    g.add_edge("task", END)
    return g.compile(checkpointer=c.r), {"configurable": {"thread_id": tid}}, bot


# ---- gc_thread：成对删 / 边界 / 缺失容忍 ----


def test_gc_thread_pair_delete():
    c = _Case()
    try:
        for i in range(60):
            _put_cp(c.r, "gc1", i)
        for i in range(60):
            _seed_writes(c.r, "gc1", i)
        assert gc_thread(c.r.file_path("gc1"), "gc1", keep=50) == 10
        conn = sqlite3.connect(str(c.r.file_path("gc1")))
        try:
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError:
                pass  # 热 saver 持锁 → 尽力折叠
            doomed = {_cp_id(i) for i in range(10)}
            cp_ids = {row[0] for row in conn.execute("SELECT checkpoint_id FROM checkpoints")}
            w_ids = {row[0] for row in conn.execute("SELECT checkpoint_id FROM writes")}
            assert len(cp_ids) == 50 and not (cp_ids & doomed)
            assert len(w_ids) == 50 and not (w_ids & doomed)
        finally:
            conn.close()
    finally:
        c.teardown()


def test_gc_thread_boundary():
    c = _Case()
    try:
        for i in range(50):
            _put_cp(c.r, "b50", i)
        assert gc_thread(c.r.file_path("b50"), "b50", keep=50) == 0
        for i in range(51):
            _put_cp(c.r, "b51", i)
        assert gc_thread(c.r.file_path("b51"), "b51", keep=50) == 1
    finally:
        c.teardown()


def test_gc_thread_missing_or_empty():
    c = _Case()
    try:
        assert gc_thread(os.path.join(c.dir, "nope.db"), "x") == 0
        p = os.path.join(c.dir, "empty.db")
        open(p, "wb").close()
        assert gc_thread(p, "x") == 0
    finally:
        c.teardown()


# ---- gc_all / on_high_watermark ----


def test_gc_all_report_and_errors(monkeypatch):
    c = _Case()
    try:
        for i in range(120):
            _put_cp(c.r, "g1", i)
            _put_cp(c.r, "g2", i)
        rep = gc_all(c.dir, keep=50)
        assert rep == {"files": 2, "threads": 2, "removed_checkpoints": 140, "errors": []}

        def _boom(*a, **k):
            raise RuntimeError("boom")

        monkeypatch.setattr("src.checkpoint_gc.gc_thread", _boom)
        rep2 = gc_all(c.dir, keep=50)
        assert rep2["files"] == 2 and rep2["threads"] == 0 and rep2["removed_checkpoints"] == 0
        assert rep2["errors"] == ["g1.db: boom", "g2.db: boom"]
    finally:
        c.teardown()


# ---- spawn_gc 三触发点 + 空闲门控 ----


def test_spawn_gc_triggers_and_gating():
    c = _Case()
    handle = None
    try:
        for i in range(120):
            _put_cp(c.r, "spawn1", i)
        handle = spawn_gc(c.dir, 50, idle_seconds=0.15, poll_seconds=0.02)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            rep = handle.last_report
            if rep is not None and rep.get("removed_checkpoints") == 70:
                break
            time.sleep(0.02)
        assert handle.last_report is not None
        assert handle.last_report["removed_checkpoints"] == 70
        conn = sqlite3.connect(str(c.r.file_path("spawn1")))
        try:
            assert len(list(conn.execute("SELECT 1 FROM checkpoints"))) == 50
        finally:
            conn.close()
        rep0 = handle.last_report
        checkpoint_gc.note_activity()
        time.sleep(0.06)
        assert handle.last_report is rep0  # 空闲门控：活动后 0.15s 内不重跑
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and handle.last_report is rep0:
            time.sleep(0.02)
        assert handle.last_report is not rep0  # 触发点2：idle + 距上次跑均达标
        assert handle.last_report["removed_checkpoints"] == 0
        rep3 = on_high_watermark(c.dir, 50)  # 触发点3 入口（#144-D 接缝）
        assert set(rep3) == {"files", "threads", "removed_checkpoints", "errors"}
    finally:
        if handle is not None:
            handle.stop()
        c.teardown()


# ---- M5：子代理线程清理（探针已验证主写法：fresh 路径重挂）----


def test_m5_success_path_purges_sub_thread():
    c = _Case()
    try:
        outer, cfg, _bot = _build_in(
            c, "m5s", specs=[{**_bot_spec(), "interrupt_on": None}], interrupt_on=None
        )
        r1 = outer.invoke({"messages": [HumanMessage("do work")]}, cfg)
        assert not (r1.get("__interrupt__") or [])
        assert C["work"] == 1
        assert r1["messages"][-1].content == "f final"
        assert c.r.file_path("m5s:sub:bot") is None  # 子线程已 purge（_file_map 摘除）
        assert not any(n.startswith("m5s_sub_bot") for n in os.listdir(c.dir))
        assert c.r.file_path("m5s") is not None  # 主线程文件保留
    finally:
        c.teardown()


def test_m5_park_keeps_sub_thread():
    c = _Case()
    try:
        outer, cfg, _bot = _build_in(c, "m5p")
        r1 = outer.invoke({"messages": [HumanMessage("do work")]}, cfg)
        pend = r1.get("__interrupt__") or []
        assert len(pend) == 1
        assert pend[0].value["requester"]["subagent_name"] == "bot"
        sub_path = c.r.file_path("m5p:sub:bot")
        assert sub_path is not None and sub_path.exists()  # 悬挂 HITL 不删（重启可再水化）
    finally:
        c.teardown()


def test_m5_reject_purges_sub_thread():
    c = _Case()
    try:
        outer, cfg, _bot = _build_in(c, "m5r")
        r1 = outer.invoke({"messages": [HumanMessage("do work")]}, cfg)
        assert len(r1.get("__interrupt__") or []) == 1
        w0 = C["work"]
        r2 = outer.invoke(Command(resume={"decisions": [{"type": "reject"}]}), cfg)
        assert not (r2.get("__interrupt__") or [])
        assert C["work"] - w0 == 0  # reject：工具未执行
        assert c.r.file_path("m5r:sub:bot") is None
        assert not any(n.startswith("m5r_sub_bot") for n in os.listdir(c.dir))
        assert c.r.file_path("m5r") is not None
    finally:
        c.teardown()


def test_m5_restart_rehydration_regression():
    c = _Case()
    try:
        outer, cfg, _bot = _build_in(c, "m5d")
        r1 = outer.invoke({"messages": [HumanMessage("do work")]}, cfg)
        assert len(r1.get("__interrupt__") or []) == 1
        sub_path = c.r.file_path("m5d:sub:bot")
        assert sub_path is not None and sub_path.exists()
        outer2, cfg2, _bot2 = _build_in(c, "m5d")  # 新 wrapper（ledger 空）+ 同 c.r
        r2 = outer2.invoke({"messages": [HumanMessage("do work")]}, cfg2)
        pend = r2.get("__interrupt__") or []
        assert len(pend) == 1  # fresh 路径探到子线程残留 pending 直接重挂
        assert pend[0].value["requester"]["subagent_name"] == "bot"
        assert c.r.file_path("m5d:sub:bot") is not None  # 仍不删
    finally:
        c.teardown()


# ---- purge_thread：共享文件防御 / 独占四文件全删 ----


def test_purge_thread_shared_file_defense():
    c = _Case()
    c.r.close()
    shared = os.path.join(c.dir, "shared.db")
    conn = sqlite3.connect(shared, check_same_thread=False)
    saver = SqliteSaver(conn, serde=None)
    saver.setup()
    cp_a = empty_checkpoint()
    cp_a["id"] = "00000000-0000-7000-8000-a00000000001"
    saver.put(_cfg("tA"), cp_a, {"source": "input", "step": 0}, {})
    cp_b = empty_checkpoint()
    cp_b["id"] = "00000000-0000-7000-8000-a00000000002"
    saver.put(_cfg("tB"), cp_b, {"source": "input", "step": 0}, {})
    conn.close()
    r2 = RoutingCheckpointer(c.db)  # _seed_owners 扫出 tA/tB 归属 shared.db
    try:
        assert r2.purge_thread("tA") is False  # 文件仍含 tB 行 → 保留文件
        assert os.path.exists(shared)
        assert "tA" not in r2.list_thread_ids()  # 行已删（磁盘扫描）
        assert r2.purge_thread("tB") is True  # 无他人 → 四文件全删
        assert not os.path.exists(shared)
        for side in ("shared.db-wal", "shared.db-shm", "shared.meta.json"):
            assert not os.path.exists(os.path.join(c.dir, side))
        after = sorted(os.listdir(c.dir))
        assert r2.purge_thread("unknown") is False  # 未知 tid 零写
        assert sorted(os.listdir(c.dir)) == after
    finally:
        try:
            r2.close()
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(c.dir, ignore_errors=True)


def test_purge_thread_solo_removes_four_files():
    c = _Case()
    _put_cp(c.r, "solo")
    c.r.close()
    for side in ("solo.db-wal", "solo.db-shm", "solo.meta.json"):
        open(os.path.join(c.dir, side), "wb").close()
    r2 = RoutingCheckpointer(c.db)
    try:
        assert r2.purge_thread("solo") is True
        for name in ("solo.db", "solo.db-wal", "solo.db-shm", "solo.meta.json"):
            assert not os.path.exists(os.path.join(c.dir, name))
    finally:
        try:
            r2.close()
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(c.dir, ignore_errors=True)
