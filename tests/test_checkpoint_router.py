"""#91 RoutingCheckpointer（按线程拆分 checkpoint 存储）单测。

纪律：tests/.tmp_cp_router/<uuid8> 自建目录（os.makedirs，禁用 tmp_path/mkdtemp），
每个用例 teardown rmtree 清理。
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import sqlite3
import uuid
from pathlib import Path

from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.sqlite import SqliteSaver

from src.checkpoint_router import RoutingCheckpointer


def _cfg(tid: str) -> dict:
    return {"configurable": {"thread_id": tid, "checkpoint_ns": ""}}


def _put_cp(r: RoutingCheckpointer, tid: str, i: int = 0) -> None:
    cp = empty_checkpoint()
    cp["id"] = f"00000000-0000-7000-8000-{i:012d}"
    r.put(_cfg(tid), cp, {"source": "input", "step": i}, {})


class _Case:
    """每用例自建目录（本机 pytest 基 temp 目录中毒 → 禁用 tmp_path/mkdtemp）。"""

    def __init__(self) -> None:
        self.dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            ".tmp_cp_router",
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


def test_put_routes_per_thread_files():
    c = _Case()
    try:
        _put_cp(c.r, "t1")
        _put_cp(c.r, "t2")
        assert c.r.file_path("t1").name == "t1.db"
        assert c.r.file_path("t2").name == "t2.db"
        assert c.r.file_path("t1").resolve() != c.r.file_path("t2").resolve()
        names = set(os.listdir(c.dir))
        # 原单文件 legacy 不再新建（-wal/-shm 侧车属各线程 .db，不计）
        assert "checkpoints.sqlite" not in names
        assert "checkpoints.sqlite-wal" not in names
        assert "t1.db" in names and "t2.db" in names
        # 数据互不串档
        assert len(list(c.r.list(_cfg("t1")))) == 1
        assert len(list(c.r.list(_cfg("t2")))) == 1
    finally:
        c.teardown()


def test_side_thread_does_not_touch_main_file():
    c = _Case()
    try:
        _put_cp(c.r, "main")
        conn = sqlite3.connect(os.path.join(c.dir, "main.db"))
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()

        def digest() -> bytes:
            with open(os.path.join(c.dir, "main.db"), "rb") as f:
                return hashlib.sha256(f.read()).digest()

        d0 = digest()
        # side 线程全套写/读：不得改动 main.db 一字节（P1 物理隔离）
        _put_cp(c.r, "side")
        wcfg = _cfg("side")
        wcfg["configurable"]["checkpoint_id"] = "00000000-0000-7000-8000-000000000000"
        c.r.put_writes(wcfg, [("t", "w")], "task-1")
        assert c.r.get_tuple(_cfg("side")) is not None
        assert len(list(c.r.list(_cfg("side")))) == 1
        assert len(list(c.r.list(_cfg("main")))) == 1
        assert digest() == d0
        # main 线程数据完整可读
        assert c.r.get_tuple(_cfg("main")) is not None
    finally:
        c.teardown()


def test_async_api_delegates_to_sync():
    c = _Case()
    try:
        c.r.setup()  # 兼容旧调用点：no-op 不抛

        async def drive() -> None:
            cfg = _cfg("at")
            cp = empty_checkpoint()
            cp["id"] = "00000000-0000-7000-8000-000000000001"
            await c.r.aput(cfg, cp, {"source": "input", "step": 0}, {})
            cfg["configurable"]["checkpoint_id"] = "00000000-0000-7000-8000-000000000001"
            await c.r.aput_writes(cfg, [("ch", 1)], "task-x")
            got = await c.r.aget_tuple(cfg)
            assert got is not None
            n = 0
            async for _ in c.r.alist(cfg):
                n += 1
            assert n == 1
            await c.r.acopy_thread("at", "at2")
            await c.r.adelete_thread("at2")

        asyncio.run(drive())
        assert len(list(c.r.list(_cfg("at2")))) == 0
        assert len(list(c.r.list(_cfg("at")))) == 1
    finally:
        c.teardown()


def test_naming_collision_ladder_and_long_tids():
    c = _Case()
    try:
        _put_cp(c.r, "a.b")
        _put_cp(c.r, "a-b")
        f_ab = c.r.file_path("a.b")
        f_dash = c.r.file_path("a-b")
        assert f_ab.name == "a_b.db"
        assert f_dash.name != "a_b.db"
        assert f_dash.name.startswith("a_b_")
        long_a = "x" * 60 + "A"
        long_b = "x" * 60 + "B"
        _put_cp(c.r, long_a)
        _put_cp(c.r, long_b)
        fa = c.r.file_path(long_a)
        fb = c.r.file_path(long_b)
        assert fa.name != fb.name
        assert len(os.path.splitext(fa.name)[0].split("_")[0]) == 48
        c.r.close()
        # 重启 re-seed 路径确定性：归属可完整还原
        r2 = RoutingCheckpointer(c.db)
        try:
            assert r2.file_path("a.b").name == f_ab.name
            assert r2.file_path("a-b").name == f_dash.name
            assert r2.file_path(long_a).name == fa.name
            assert r2.file_path(long_b).name == fb.name
        finally:
            r2.close()
    finally:
        shutil.rmtree(c.dir, ignore_errors=True)


def test_delete_thread_hot_cold_and_unknown():
    c = _Case()
    try:
        _put_cp(c.r, "hot-tid")
        c.r.delete_thread("hot-tid")  # 热路径：活 saver
        assert len(list(c.r.list(_cfg("hot-tid")))) == 0
        _put_cp(c.r, "cold-tid")
        c.r.close()
        c.r.delete_thread("cold-tid")  # 冷路径：close 后文件扫描归属
        assert c.r.thread_stats("cold-tid") == (0, 0)
        assert c.r.file_path("never-seen") is None
        c.r.delete_thread("never-seen")  # 未知线程 no-op 不建文件
        assert c.r.file_path("never-seen") is None
        assert "never_seen.db" not in os.listdir(c.dir)
    finally:
        shutil.rmtree(c.dir, ignore_errors=True)


def test_list_thread_ids_ordering_and_stats_after_close():
    c = _Case()
    try:
        _put_cp(c.r, "new", i=9)
        _put_cp(c.r, "old", i=1)
        _put_cp(c.r, "sched-x", i=5)
        _put_cp(c.r, "sched-y", i=6)
        assert c.r.list_thread_ids(exclude_prefix="sched-") == ["new", "old"]
        assert c.r.list_thread_ids() == ["new", "sched-y", "sched-x", "old"]
        cnt, blob = c.r.thread_stats("new")
        assert cnt == 1 and blob > 0
        assert c.r.thread_stats("ghost") == (0, 0)
        c.r.close()
        # close 后文件扫描型查询仍可用
        assert c.r.list_thread_ids(exclude_prefix="sched-") == ["new", "old"]
        assert c.r.thread_stats("old") != (0, 0)
    finally:
        shutil.rmtree(c.dir, ignore_errors=True)


def test_copy_thread_cross_file():
    c = _Case()
    try:
        _put_cp(c.r, "src", i=0)
        _put_cp(c.r, "src", i=1)
        _put_cp(c.r, "dst", i=7)
        c.r.copy_thread("src", "dst")
        assert len(list(c.r.list(_cfg("dst")))) == 2
        conn = sqlite3.connect(str(c.r.file_path("dst")))
        tids = {r[0] for r in conn.execute("SELECT DISTINCT thread_id FROM checkpoints")}
        conn.close()
        assert tids == {"dst"}  # 行归属已重写为目标线程
        assert len(list(c.r.list(_cfg("src")))) == 2  # 源不变
        c.r.copy_thread("ghost", "dst2")  # 源未知 → 无副作用
        assert c.r.file_path("dst2") is None
        c.r.copy_thread("src", "src")  # 同名 no-op
        assert len(list(c.r.list(_cfg("src")))) == 2
    finally:
        c.teardown()


def test_context_manager_and_closed_semantics():
    c = _Case()
    c.r.close()
    try:
        with RoutingCheckpointer(c.db) as r:
            _put_cp(r, "in-w")
            assert r.file_path("in-w") is not None
        # 关闭后写路径 RuntimeError，文件扫描查询仍可用
        try:
            _put_cp(r, "in-w", 1)
            raise AssertionError("post-close put should raise RuntimeError")
        except RuntimeError:
            pass
        assert "in-w" in r.list_thread_ids()
        r.close()  # 幂等
    finally:
        shutil.rmtree(c.dir, ignore_errors=True)


def test_cross_instance_reseed_preserves_collisions():
    c = _Case()
    _put_cp(c.r, "a.b")
    c.r.close()
    r2 = RoutingCheckpointer(c.db)
    try:
        _put_cp(r2, "a-b")  # re-seed：a_b.db 已被 "a.b" 占有 → 加 hash 后缀
        assert r2.file_path("a-b").name != "a_b.db"
        _put_cp(r2, "a.b")  # 原 owner 归回原文件
        assert r2.file_path("a.b").name == "a_b.db"
        assert len(list(r2.list(_cfg("a.b")))) == 1
        assert len(list(r2.list(_cfg("a-b")))) == 1
    finally:
        r2.close()
        shutil.rmtree(c.dir, ignore_errors=True)

# ---- #104 legacy 一次性迁移 ------------------------------------------------


def _new_dir() -> Path:
    d = Path(os.path.dirname(os.path.abspath(__file__))) / ".tmp_cp_router" / uuid.uuid4().hex[:8]
    d.mkdir(parents=True)
    return d


def _raw_saver(db_path: Path) -> SqliteSaver:
    """直接建 legacy 单文件库（绕过 RoutingCheckpointer，模拟 #91 前布局）。"""
    con = sqlite3.connect(str(db_path), check_same_thread=False)
    saver = SqliteSaver(con, serde=None)
    saver.setup()
    return saver


def _put_raw(saver: SqliteSaver, tid: str, i: int = 0) -> None:
    cp = empty_checkpoint()
    cp["id"] = f"00000000-0000-7000-8000-{i:012d}"
    saver.put(_cfg(tid), cp, {"source": "input", "step": i}, {})


def test_migrate_legacy_rows_and_rename():
    d = _new_dir()
    legacy = d / "checkpoints.sqlite"
    saver = _raw_saver(legacy)
    _put_raw(saver, "legacy-1")
    _put_raw(saver, "sched-z")
    saver.conn.close()
    r = RoutingCheckpointer(legacy)
    try:
        assert r.list_thread_ids(exclude_prefix="sched-") == ["legacy-1"]
        assert "sched-z" in r.list_thread_ids()
        assert len(list(r.list(_cfg("legacy-1")))) == 1
        assert r.file_path("legacy-1").name == "legacy_1.db"  # 非字母数字 → _
        assert (d / "checkpoints.sqlite.migrated").exists()
        assert not legacy.exists()
    finally:
        r.close()
        shutil.rmtree(d, ignore_errors=True)


def test_migrate_legacy_idempotent_second_start():
    d = _new_dir()
    legacy = d / "checkpoints.sqlite"
    saver = _raw_saver(legacy)
    _put_raw(saver, "legacy-1")
    saver.conn.close()
    r1 = RoutingCheckpointer(legacy)
    r1.close()
    migrated = d / "checkpoints.sqlite.migrated"
    d0 = hashlib.sha256(migrated.read_bytes()).digest()
    r2 = RoutingCheckpointer(legacy)
    try:
        assert not legacy.exists()
        assert hashlib.sha256(migrated.read_bytes()).digest() == d0  # 二次启动不再动归档
        assert len(list(r2.list(_cfg("legacy-1")))) == 1
    finally:
        r2.close()
        shutil.rmtree(d, ignore_errors=True)


def test_migrate_live_data_wins_over_legacy():
    d = _new_dir()
    legacy = d / "checkpoints.sqlite"
    saver = _raw_saver(legacy)
    _put_raw(saver, "dup")
    _put_raw(saver, "legacy-only")
    saver.conn.close()
    live = _raw_saver(d / "dup.db")  # 活数据：dup 已有 2 个 checkpoint
    _put_raw(live, "dup", i=0)
    _put_raw(live, "dup", i=1)
    live.conn.close()
    r = RoutingCheckpointer(legacy)
    try:
        assert len(list(r.list(_cfg("dup")))) == 2  # 活数据优先，legacy 行未合并
        assert len(list(r.list(_cfg("legacy-only")))) == 1
        assert not legacy.exists()
    finally:
        r.close()
        shutil.rmtree(d, ignore_errors=True)


def test_migrate_wal_folded_then_archived_after_lock_release():
    d = _new_dir()
    legacy = d / "checkpoints.sqlite"
    con = sqlite3.connect(str(legacy), check_same_thread=False)
    con.execute("PRAGMA journal_mode=WAL")
    saver = SqliteSaver(con, serde=None)
    saver.setup()
    _put_raw(saver, "wal-a")
    _put_raw(saver, "wal-b")
    # con 保持打开（模拟另一进程持锁）
    r1 = RoutingCheckpointer(legacy)
    assert len(list(r1.list(_cfg("wal-a")))) == 1
    assert len(list(r1.list(_cfg("wal-b")))) == 1
    r1.close()
    con.close()
    r2 = RoutingCheckpointer(legacy)
    try:
        assert (d / "checkpoints.sqlite.migrated").exists()
        assert not legacy.exists()
        assert len(list(r2.list(_cfg("wal-a")))) == 1
        assert len(list(r2.list(_cfg("wal-b")))) == 1
    finally:
        r2.close()
        shutil.rmtree(d, ignore_errors=True)


def test_migrate_corrupt_legacy_tolerated_no_side_effect():
    d = _new_dir()
    legacy = d / "checkpoints.sqlite"
    legacy.write_bytes(b"this is not a sqlite database...")
    r = RoutingCheckpointer(legacy)
    try:
        assert r.list_thread_ids() == []
        assert legacy.exists()  # 损坏 → 不动、不归档
        assert not (d / "checkpoints.sqlite.migrated").exists()
        assert not [f for f in d.iterdir() if f.suffix == ".db"]
    finally:
        r.close()
        shutil.rmtree(d, ignore_errors=True)


def test_migrate_empty_valid_legacy_archived_once():
    d = _new_dir()
    legacy = d / "checkpoints.sqlite"
    saver = _raw_saver(legacy)  # setup 建表，0 行
    saver.conn.close()
    r = RoutingCheckpointer(legacy)
    try:
        assert r.list_thread_ids() == []
        assert (d / "checkpoints.sqlite.migrated").exists()
        assert not legacy.exists()
    finally:
        r.close()
        shutil.rmtree(d, ignore_errors=True)

# ---- #108 archive_thread（archived/ 逻辑停用）--------------------------------

def test_archive_thread_basic_moves_files_and_drops_listing():
    d = _new_dir()
    r = RoutingCheckpointer(d / "checkpoints.sqlite")
    try:
        _put_cp(r, "t-a")
        r.record_fork_meta("t-a", {"ephemeral": False})  # 建 t_a.meta.json 侧车
        assert r.archive_thread("t-a") is True
        assert (d / "archived" / "t_a.db").exists()
        assert (d / "archived" / "t_a.meta.json").exists()
        assert not (d / "t_a.db").exists()
        assert not (d / "t_a.meta.json").exists()
        assert "t-a" not in r.list_thread_ids()
        assert r.file_path("t-a") is None
    finally:
        r.close()
        shutil.rmtree(d, ignore_errors=True)


def test_archive_thread_unknown_tid_zero_write():
    d = _new_dir()
    r = RoutingCheckpointer(d / "checkpoints.sqlite")
    try:
        _put_cp(r, "t-a")
        assert r.archive_thread("nope") is False
        assert "t-a" in r.list_thread_ids()
        assert (d / "t_a.db").exists()  # 零写
        assert not (d / "archived").exists()
    finally:
        r.close()
        shutil.rmtree(d, ignore_errors=True)


def test_archive_thread_shared_db_refused():
    d = _new_dir()
    saver = _raw_saver(d / "shared.db")
    _put_raw(saver, "x-1")
    _put_raw(saver, "x-2")
    saver.conn.close()
    r = RoutingCheckpointer(d / "checkpoints.sqlite")  # 发现 shared.db 并登记双 tid
    try:
        assert sorted(r.list_thread_ids()) == ["x-1", "x-2"]
        assert r.archive_thread("x-1") is False  # 共享 .db → 拒绝（零写）
        assert (d / "shared.db").exists()
        assert "x-1" in r.list_thread_ids()
        assert r.file_path("x-1") is not None
    finally:
        r.close()
        shutil.rmtree(d, ignore_errors=True)


def test_archive_thread_hot_path_closes_saver():
    d = _new_dir()
    r = RoutingCheckpointer(d / "checkpoints.sqlite")
    try:
        _put_cp(r, "t-b")
        assert "t-b" in r._savers
        assert r.archive_thread("t-b") is True
        assert "t-b" not in r._savers
        assert r._file_map.get("t-b") is None
        assert r._file_owners.get("t_b.db") is None
        assert (d / "archived" / "t_b.db").exists()
        assert "t-b" not in r.list_thread_ids()
    finally:
        r.close()
        shutil.rmtree(d, ignore_errors=True)


def test_archive_thread_collision_renames_with_utc_stamp():
    d = _new_dir()
    dest = d / "dest"
    dest.mkdir()
    (dest / "t_c.db").write_bytes(b"existing")
    r = RoutingCheckpointer(d / "checkpoints.sqlite")
    try:
        _put_cp(r, "t-c")
        assert r.archive_thread("t-c", dest_dir=dest) is True
        assert (dest / "t_c.db").read_bytes() == b"existing"
        stamped = [p for p in dest.glob("t_c_*.db")
                   if p.name != "t_c.db" and not p.name.endswith(("-wal", "-shm"))]
        assert len(stamped) == 1
        assert re.fullmatch(r"t_c_\d{8}T\d{6}Z\.db", stamped[0].name)
    finally:
        r.close()
        shutil.rmtree(d, ignore_errors=True)


def test_archive_thread_invisible_after_reopen():
    d = _new_dir()
    r = RoutingCheckpointer(d / "checkpoints.sqlite")
    _put_cp(r, "t-d")
    assert r.archive_thread("t-d") is True
    r.close()
    r2 = RoutingCheckpointer(d / "checkpoints.sqlite")  # 重开：archived/ 不被顶层扫描
    try:
        assert "t-d" not in r2.list_thread_ids()
    finally:
        r2.close()
        shutil.rmtree(d, ignore_errors=True)