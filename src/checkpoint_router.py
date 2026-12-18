"""#91 路由检查点器：按 thread_id 拆分 checkpoint 存储（每线程一个 .db 文件）。

`jarvis.json` 的 `checkpoint_db` 键语义不变（指向原单文件 .sqlite），但运行时以
`<checkpoint_db>.parent` 为目录：每个 thread_id 路由到独立的
`{目录}/{thread_id 安全化}.db`（`SqliteSaver` 连接池），原单文件不再新建/写入。

动机：
- side 线程、定时任务线程（`sched-*`）、replay/fork 与主会话不再共享同一
  文件与同一组原生 sqlite 连接——跨线程并发写与退出期 GC 共享原生对象的
  隐患在结构上消除；P1「侧线程操作不得写入源线程文件」由物理分文件保证。
- 时移四命令 / `/undo` / `/sessions` / 会话删除克隆全部走 `BaseCheckpointSaver`
  接口，调用点零改动。

命名：thread_id 非字母数字 → `_`；纯符号 tid → `default`；>48 字符截断 +
sha1 前 12 位；同名冲突（如 `a.b` 与 `a-b`）逐档加长 hash 后缀（8/16/24/32/40），
保证一线程一文件。进程重启后靠扫描目录内 `*.db` 还原 tid→文件归属
（`_seed_owners`），跨进程不串档。

生命周期：`close()` / 上下文管理器统一释放全部 per-thread 连接；close 后
`list_thread_ids` / `thread_stats` / `file_path` 仍可做文件扫描型查询。
#104 一次性迁移：构造时检测 legacy 单文件 checkpoints.sqlite，逐线程搬进各 .db 后归档 .migrated。
"""
from __future__ import annotations

import atexit
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.sqlite import SqliteSaver

_TABLES = ("checkpoints", "writes")
_MAX_BASE_LEN = 48
_HASH_STEPS = (8, 16, 24, 32, 40)
logger = logging.getLogger(__name__)


class CheckpointSlotDraining(RuntimeError):
    """#253：该线程槽位正在 drain（删除/归档等待在途操作）；本操作被诚实
    拒绝（busy-reject）：未执行、连接仍有效。旧 run 不得借此复活已删除会话。"""


class CheckpointDrainTimeout(RuntimeError):
    """#253：有界 drain 等待超时（如在途迭代器被弃置）；删除/归档未执行、连接保留。"""


def _tid_of(config: Any) -> str:
    """config → thread_id（缺省 "default"；与 langgraph 运行时约定一致）。"""
    conf = (config or {}).get("configurable") or {}
    tid = conf.get("thread_id")
    return str(tid) if tid else "default"


def scan_checkpoint_file(path: Path) -> tuple[list[str], dict[str, str]]:
    """只读扫单个 .db 的 distinct thread_ids 及各 tid 最新 checkpoint_id。

    RO-URI 连接（不建 -wal/-shm 侧车、不唤醒外部 WAL）；文件缺失/损坏/不可读
    → ([], {})，不抛。#104：GUI 会话列表只读枚举（list_sessions_readonly）共用读源。
    """
    if not path.exists():
        return [], {}
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        return [], {}
    try:
        tids = _scan_tids(conn)
        stats: dict[str, str] = {}
        for tid in tids:
            cp = _scan_max_checkpoint(conn, tid)
            if cp:
                stats[tid] = cp
        return tids, stats
    except sqlite3.Error:
        return [], {}
    finally:
        conn.close()


def scan_checkpoint_dir(dir_path: Path) -> list[tuple[str, list[str]]]:
    """目录内 *.db 按文件名升序扫描 → [(文件名, 该文件 tids)]（缺目录/空 → []）。"""
    try:
        paths = sorted(dir_path.glob("*.db"))
    except OSError:
        return []
    out: list[tuple[str, list[str]]] = []
    for p in paths:
        tids, _ = scan_checkpoint_file(p)
        if tids:
            out.append((p.name, tids))
    return out


def _scan_tids(conn: sqlite3.Connection) -> list[str]:
    """收集 checkpoints/writes 的 distinct thread_id；容忍缺表。"""
    tids: list[str] = []
    for table in _TABLES:
        try:
            for (tid,) in conn.execute(f"SELECT DISTINCT thread_id FROM {table}"):
                if tid and tid not in tids:
                    tids.append(tid)
        except sqlite3.OperationalError:
            continue  # 表未建（空文件/损坏）→ 容忍
    return tids


def _scan_max_checkpoint(conn: sqlite3.Connection, tid: str) -> str:
    """该 tid 最大 checkpoint_id；未找到返回空串。"""
    for table in _TABLES:
        try:
            row = conn.execute(
                f"SELECT MAX(checkpoint_id) FROM {table} WHERE thread_id = ?",
                (tid,),
            ).fetchone()
        except sqlite3.OperationalError:
            continue
        if row and row[0]:
            return str(row[0])
    return ""


class RoutingCheckpointer(BaseCheckpointSaver):
    """按线程路由的 checkpoint 存储门面（实现 BaseCheckpointSaver 全部 8 个接口）。"""

    def __init__(self, checkpoint_db: str | Path, *, drain_timeout_s: float = 30.0) -> None:
        super().__init__()
        # 目录 = checkpoint_db 的 parent（生产默认 {root}/data/checkpoints/checkpoints.sqlite
        # → {root}/data/checkpoints/；原 .sqlite 单文件不再创建）
        self._dir: Path = Path(checkpoint_db).expanduser().parent.resolve()
        self._dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._savers: dict[str, SqliteSaver] = {}      # tid → 存活连接
        self._file_map: dict[str, str] = {}             # tid → 文件名（close 后仍保留）
        self._file_owners: dict[str, set[str]] = {}     # 文件名 → 已知 tid 集合
        self._closed = False
        self._drain_timeout_s = float(drain_timeout_s)  # #253：drain 有界等待上限（delete 超时保持 draining、_unlease 自动摘 timeout 标、连接保留）
        # #253：在途操作 lease 计数 + drain 标志（delete 期间 stop-accepting，诚实拒绝新操作）
        self._leases: dict[str, int] = {}               # tid → 在途操作数
        # tid → "waiting"（有界等待中）/ "timeout"（等待超时，保持拒绝直至 lease 归还自动摘标）
        self._draining: dict[str, str] = {}
        self._migrate_legacy()
        self._seed_owners()

    # ---- #104 legacy 一次性迁移（单文件 checkpoints.sqlite → 按线程 .db）----

    def _migrate_legacy(self) -> None:
        """#104 一次性迁移：旧单文件 checkpoints.sqlite 的线程数据搬进各线程 .db。

        - 无 legacy（新项目）→ no-op 零开销；
        - 逐线程「活数据优先」：该 tid 在既有 .db 已有任意行 → 跳过（不合并）；
        - 成功后 legacy 归档为 checkpoints.sqlite.migrated（-wal/-shm 侧车尽力归档）；
        - 连接/复制期 sqlite 错误 → 只告警不动文件，下次启动重试。
        """
        legacy = self._dir / "checkpoints.sqlite"
        if not legacy.exists():
            return
        try:
            con = sqlite3.connect(str(legacy))
        except sqlite3.DatabaseError as e:
            logger.warning("legacy checkpoints.sqlite 无法打开，#104 迁移跳过（下次启动重试）：%s", e)
            return
        ok = False
        try:
            try:
                con.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # 折叠外部 WAL
            except sqlite3.OperationalError:
                pass  # 其它连接持锁 → 读仍走 WAL，不阻塞迁移
            tids = _scan_tids(con)  # 容忍缺表（旧版本/空库）→ 该表无行
            for tid in tids:
                self._copy_legacy_thread(tid)
            ok = True
        except sqlite3.Error as e:
            logger.warning("legacy checkpoints.sqlite 迁移中止（原文件保留，下次启动重试）：%s", e)
        finally:
            try:
                con.close()
            except Exception:  # noqa: BLE001 — 损坏文件的连接关闭也可能报错
                pass
        if ok:
            self._archive_legacy()

    def _copy_legacy_thread(self, tid: str) -> None:
        """把 legacy 中 tid 的行搬进其独占 .db；活数据已有该 tid 任意行 → 跳过（活优先，幂等收敛）。"""
        legacy = self._dir / "checkpoints.sqlite"
        fname = self._file_name_for(tid, register=True)
        dst = sqlite3.connect(str(self._dir / fname), check_same_thread=False)
        try:
            SqliteSaver(dst, serde=None).setup()
            live = 0
            for table in _TABLES:
                try:
                    row = dst.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE thread_id = ?", (tid,)
                    ).fetchone()
                except sqlite3.OperationalError:
                    continue
                live += int(row[0] or 0) if row else 0
            if live > 0:
                return  # 活数据优先：legacy 行不合并
            attach = str(legacy).replace("'", "''")
            dst.execute(f"ATTACH DATABASE '{attach}' AS legacydb")
            try:
                for table in _TABLES:
                    try:
                        dst_cols = [r[1] for r in dst.execute(f"PRAGMA table_info({table})").fetchall()]
                        src_cols = {r[1] for r in dst.execute(f"PRAGMA legacydb.table_info({table})").fetchall()}
                        cols = [c for c in dst_cols if c in src_cols]
                        if not cols:
                            continue
                        dst.execute(
                            f"INSERT INTO {table} ({', '.join(cols)}) "
                            f"SELECT {', '.join('s.' + c for c in cols)} "
                            f"FROM legacydb.{table} AS s WHERE s.thread_id = ?",
                            (tid,),
                        )
                    except sqlite3.OperationalError:
                        continue  # 源表缺失/无同名列 → 该表无行可搬
                dst.commit()
            finally:
                dst.execute("DETACH DATABASE legacydb")
        finally:
            dst.close()

    def _archive_legacy(self) -> None:
        """legacy 迁移成功 → 归档 checkpoints.sqlite.migrated（侧车尽力，失败仅告警）。

        归档失败（如 Windows 另一进程仍持文件）→ 原文件保留；下次启动重跑迁移，
        「活数据优先」跳过保证幂等，归档自动重试。
        """
        legacy = self._dir / "checkpoints.sqlite"
        try:
            legacy.replace(legacy.with_name("checkpoints.sqlite.migrated"))
        except OSError as e:
            logger.warning("legacy checkpoints.sqlite 归档失败（数据已迁移进 .db；下次启动重试归档）：%s", e)
            return
        for sidecar in ("checkpoints.sqlite-wal", "checkpoints.sqlite-shm"):
            p = self._dir / sidecar
            if p.exists():
                try:
                    p.replace(p.with_name(sidecar + ".migrated"))
                except OSError:
                    pass

    # ---- 文件命名与归属恢复 -------------------------------------------------

    @staticmethod
    def _sanitize(tid: str) -> str:
        """tid → 文件名：非字母数字 → `_`；纯符号 → default；>48 截断 + sha1 前缀。"""
        base = re.sub(r"[^0-9A-Za-z]", "_", tid)
        if not any(c.isalnum() for c in tid):
            base = "default"
        if len(base) > _MAX_BASE_LEN:
            base = base[:_MAX_BASE_LEN] + "_" + hashlib.sha1(tid.encode("utf-8")).hexdigest()[:12]
        return base + ".db"

    def _seed_owners(self) -> None:
        """扫描目录内既有 *.db，还原 tid→文件 归属（跨进程/重启续接）。"""
        discovered = self._discover_all()
        with self._lock:
            for fname, tids in discovered:
                owners = self._file_owners.setdefault(fname, set())
                owners.update(tids)
                for tid in tids:
                    self._file_map.setdefault(tid, fname)

    def _discover_all(self) -> list[tuple[str, list[str]]]:
        return scan_checkpoint_dir(self._dir)

    def _file_name_for(self, tid: str, register: bool) -> str:
        """取（并可选登记）tid 的独占文件名；冲突逐档加长 hash 后缀。"""
        with self._lock:
            known = self._file_map.get(tid)
            if known is not None:
                return known
            base = self._sanitize(tid)
            digest = hashlib.sha1(tid.encode("utf-8")).hexdigest()
            stem = base[: -len(".db")]
            candidates = [base] + [f"{stem}_{digest[:k]}.db" for k in _HASH_STEPS]
            for cand in candidates:
                owners = self._file_owners.get(cand)
                if owners is None:
                    tids, _ = scan_checkpoint_file(self._dir / cand)
                    if tids:
                        owners = self._file_owners.setdefault(cand, set())
                        owners.update(tids)
                        for t in tids:
                            self._file_map.setdefault(t, cand)
                if owners is None or tid in owners:
                    if register:
                        self._file_map.setdefault(tid, cand)
                        self._file_owners.setdefault(cand, set()).add(tid)
                    return cand
        raise RuntimeError(f"thread {tid!r} 无法取得无冲突 .db 文件名")

    def _saver_for(self, tid: str) -> SqliteSaver:
        """取（并懒建）tid 的活 SqliteSaver；close 后 RuntimeError。

        #253：closed 检查与分配在同一把锁内原子完成（消除「检查通过后、分配前
        被 close/逐缓存」的复活窗口）。"""
        with self._lock:
            if self._closed:
                raise RuntimeError("RoutingCheckpointer is closed")
            saver = self._savers.get(tid)
            if saver is None:
                fname = self._file_name_for(tid, register=True)
                conn = sqlite3.connect(str(self._dir / fname), check_same_thread=False)
                saver = SqliteSaver(conn, serde=None)
                saver.setup()
                self._savers[tid] = saver
            return saver

    # ---- #253 在途 lease + 有界 drain（closed-DB 竞态消除）----

    def _lease(self, tid: str) -> None:
        """取该线程槽位的一次在途 lease；closed 期 RuntimeError、drain 期
        CheckpointSlotDraining（诚实 busy-reject，不吞异常、不复活旧代会话）。"""
        with self._lock:
            if self._closed:
                raise RuntimeError("RoutingCheckpointer is closed")
            if self._draining.get(tid):
                raise CheckpointSlotDraining(
                    f"线程 {tid!r} 正在 drain（删除等待在途操作），本操作被拒绝"
                )
            self._leases[tid] = self._leases.get(tid, 0) + 1

    def _unlease(self, tid: str) -> None:
        """归还一次在途 lease。

        #253：最后一个 lease 归还且该槽位处于 "timeout" drain 态（drain 超时后
        保持标志、弃置迭代器可能仍持 SqliteSaver 非重入锁）时自动摘标——弃置
        生成器帧关闭后 saver 锁已释放，槽位自动恢复；"waiting" 态绝不自动清
        （成功路径的关闭由 delete_thread 临界区负责；自动清会在「最后 lease
        归还」与「delete 临界区」之间开窗口让新 put 抢走即将 close 的旧
        saver，重引入 #253 要消除的 C2 closed-DB 竞态）。"""
        with self._lock:
            left = self._leases.get(tid, 0) - 1
            if left <= 0:
                self._leases.pop(tid, None)
                if self._draining.get(tid) == "timeout":
                    self._draining.pop(tid, None)
            else:
                self._leases[tid] = left

    def _drain(self, tid: str) -> None:
        """有界等待该线程在途 lease 全部归还（不持锁轮询；SqliteSaver 锁非重入）。

        超时 → 保持 drain 标志为 "timeout"（新操作被 CheckpointSlotDraining 诚实
        拒绝）并抛 CheckpointDrainTimeout：删除/归档未执行，旧会话不被强杀，
        连接保留。

        #253 根因（G3 实证）：超时后若清除标志放行新 put，会与仍持
        SqliteSaver 非重入锁的弃置迭代器抢同一把锁 → 永久死锁（put 阻塞在
        saver.cursor() 的 with self.lock）。故超时后槽位保持 draining，在途
        操作归还（最后 lease 归还时 _unlease 自动摘 "timeout" 标）后槽位自动
        恢复，可重试删除。"""
        deadline = time.monotonic() + self._drain_timeout_s
        while True:
            with self._lock:
                if self._leases.get(tid, 0) == 0:
                    return
            if time.monotonic() >= deadline:
                with self._lock:
                    self._draining[tid] = "timeout"
                raise CheckpointDrainTimeout(
                    f"线程 {tid!r} drain 超时（{self._drain_timeout_s:.1f}s 内在途操作未归还）；"
                    "删除未执行，槽位保持 draining（新操作被诚实拒绝），在途操作归还后自动恢复，可重试删除"
                )
            time.sleep(0.002)

    # ---- BaseCheckpointSaver 同步 8 法 --------------------------------------

    def get_tuple(self, config: Any) -> Any:
        # #253：单次 DB 操作持 lease（取/放原子于 _lease/_unlease，DB 操作本身不持路由锁）
        tid = _tid_of(config)
        self._lease(tid)
        try:
            return self._saver_for(tid).get_tuple(config)
        finally:
            self._unlease(tid)

    def put(self, config: Any, checkpoint: Any, metadata: Any, new_versions: Any) -> Any:
        tid = _tid_of(config)
        self._lease(tid)
        try:
            return self._saver_for(tid).put(config, checkpoint, metadata, new_versions)
        finally:
            self._unlease(tid)

    def put_writes(self, config: Any, writes: Any, task_id: str, task_path: str = "") -> None:
        tid = _tid_of(config)
        self._lease(tid)
        try:
            self._saver_for(tid).put_writes(config, writes, task_id, task_path)
        finally:
            self._unlease(tid)

    def list(
        self,
        config: Any = None,
        *,
        filter: Any = None,
        before: Any = None,
        limit: int | None = None,
    ) -> Any:
        tid = _tid_of(config)
        if not ((config or {}).get("configurable") or {}).get("thread_id"):
            # 防御：SqliteSaver.list 直接读 config["configurable"]["thread_id"]
            config = {"configurable": {"thread_id": tid, "checkpoint_ns": ""}}
        # #253：迭代器整个消费期 = 一个 lease（首次 next() 取、耗尽/GC close 归还）；
        # 弃置迭代器由 GC 触发 finally 释放，delete 侧有界 drain 兜住该窗口。
        self._lease(tid)
        try:
            yield from self._saver_for(tid).list(config, filter=filter, before=before, limit=limit)
        finally:
            self._unlease(tid)

    # ---- 异步侧（SqliteSaver 的 aio 方法全 NotImplementedError，同步委托）----

    async def aget_tuple(self, config: Any) -> Any:
        return self.get_tuple(config)

    async def aput(self, config: Any, checkpoint: Any, metadata: Any, new_versions: Any) -> Any:
        return self.put(config, checkpoint, metadata, new_versions)

    async def aput_writes(self, config: Any, writes: Any, task_id: str, task_path: str = "") -> None:
        self.put_writes(config, writes, task_id, task_path)

    async def alist(
        self,
        config: Any = None,
        *,
        filter: Any = None,
        before: Any = None,
        limit: int | None = None,
    ) -> Any:
        for item in self.list(config, filter=filter, before=before, limit=limit):
            yield item

    async def adelete_thread(self, thread_id: str) -> None:
        self.delete_thread(thread_id)

    async def acopy_thread(self, source_thread_id: str, target_thread_id: str) -> None:
        self.copy_thread(source_thread_id, target_thread_id)

    # ---- 线程级操作（跨文件物理实现）----------------------------------------

    def delete_thread(self, thread_id: str) -> None:
        """删该线程全部 checkpoints/writes（跨文件 = 在自己 .db 内 DELETE）。

        #253 生命周期契约（stop-accepting → drain → 安全删除）：
        - 置 drain 标志后，该线程新操作被 CheckpointSlotDraining 诚实拒绝
          （旧代会话不得借在途 run 复活）；
        - 有界 drain 等待在途 lease 全部归还（put/get_tuple/put_writes 完成即
          释放；list 迭代器耗尽或 GC close 释放）；
        - drain 超时 → CheckpointDrainTimeout：槽位保持 draining（新操作被诚实
          拒绝）、连接保留、删除未执行（不强杀旧会话），在途操作归还后自动
          恢复、可重试删除；
        - drain 完成后才关闭连接并逐缓存；未知线程 / 缺文件 → no-op（幂等）；
          删除后同 tid put = 显式创建新会话（新缓存 saver）。
        """
        tid = str(thread_id or "default")
        self._delete_sidecar(tid)
        with self._lock:
            saver = self._savers.get(tid)
            if saver is not None:
                self._draining[tid] = "waiting"
            fname = self._file_map.get(tid)
        if saver is not None:
            self._drain(tid)  # 有界等待在途 lease（超时抛 CheckpointDrainTimeout、
            # 保持 "timeout" 标、连接保留，在途归还后自动恢复）
            with self._lock:
                try:
                    saver.delete_thread(tid)
                finally:
                    saver.conn.close()
                    self._savers.pop(tid, None)
                    self._draining.pop(tid, None)
            return
        if fname is None:
            return  # 从未见过的线程 → 无文件可动（no-op，不新建）
        path = self._dir / fname
        if not path.exists():
            return
        try:
            conn = sqlite3.connect(str(path))
        except sqlite3.DatabaseError:
            return
        try:
            with conn:  # 单事务删两表；表缺失（从未 setup 的空文件）容忍
                try:
                    conn.execute("DELETE FROM checkpoints WHERE thread_id = ?", (tid,))
                    conn.execute("DELETE FROM writes WHERE thread_id = ?", (tid,))
                except sqlite3.OperationalError:
                    pass
        finally:
            conn.close()

    def purge_thread(self, thread_id: str) -> bool:
        """彻底清除该线程：删行 + 删其独占 .db 文件（#143 GC 纪律，全程不抛）。

        - 未知 tid → False no-op（不新建文件）；
        - 先 delete_thread（删两表行 + .meta.json 侧车 + 关闭热 saver）；
        - 再 scan_checkpoint_file 复查：文件里仍有其他 tid 行（共享/遗留数据）
          → 保留文件返回 False（零误删）；
        - 文件已空 → 摘除 _file_map/_file_owners 登记，unlink 四文件
          （.db / -wal / -shm / .meta.json，缺者容忍）→ True；
        - 任何异常仅 logger.warning，不影响调用方返回值。
        """
        tid = str(thread_id or "default")
        with self._lock:
            fname = self._file_map.get(tid)
        if fname is None:
            return False
        try:
            self.delete_thread(tid)
        except Exception:  # noqa: BLE001 — GC 纪律：清理失败不冒泡
            logger.warning("purge_thread %s: delete_thread 失败，跳过清文件", tid, exc_info=True)
            return False
        remaining, _ = scan_checkpoint_file(self._dir / fname)
        if remaining:
            return False  # 文件仍含其他线程数据（共享/遗留）→ 不动文件
        with self._lock:
            self._file_map.pop(tid, None)
            owners = self._file_owners.get(fname)
            if owners is not None:
                owners.discard(tid)
                if not owners:
                    self._file_owners.pop(fname, None)
        for name in (
            fname,
            f"{fname}-wal",
            f"{fname}-shm",
            fname[: -len(".db")] + ".meta.json",
        ):
            try:
                (self._dir / name).unlink(missing_ok=True)
            except OSError as e:
                logger.warning("purge_thread %s: 侧文件 %s 删除失败: %s", tid, name, e)
        return True

    def archive_thread(self, thread_id: str, dest_dir: Path | None = None) -> bool:
        """归档该线程的 .db（移入 archived/ 子目录 = 逻辑停用，非删除）。

        - 未知 tid / 共享文件（该 .db 含 ≠1 个 tid）/ 空或损坏文件 → False（零写）；
        - 归档 = 移动 .db（+ -wal/-shm 侧车 + .meta.json sidecar）+ 失效内存映射；
          archived/ 不被顶层 *.db 扫描（scan_checkpoint_dir）枚举，
          list_thread_ids 等不再见该线程；恢复 = 手动把文件移回目录根；
        - 存活连接（_savers）先 close 并移除。
        """
        tid = str(thread_id or "default")
        with self._lock:
            fname = self._file_map.get(tid)
        if fname is None:
            return False
        tids, _ = scan_checkpoint_file(self._dir / fname)
        if len(tids) != 1:
            return False  # 共享/空文件 → 拒绝（零写）
        with self._lock:
            saver = self._savers.pop(tid, None)
        if saver is not None:
            try:
                saver.conn.close()
            except Exception:  # noqa: BLE001
                pass
        dest = Path(dest_dir) if dest_dir is not None else self._dir / "archived"
        dest.mkdir(parents=True, exist_ok=True)
        base = fname[: -len(".db")]
        if (dest / fname).exists():
            main_name = f"{base}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.db"
        else:
            main_name = fname
        mbase = main_name[: -len(".db")]
        for src_name, dst_name in (
            (fname, main_name),
            (f"{fname}-wal", f"{mbase}.db-wal"),
            (f"{fname}-shm", f"{mbase}.db-shm"),
            (f"{base}.meta.json", f"{mbase}.meta.json"),
        ):
            src = self._dir / src_name
            if src.exists():
                src.rename(dest / dst_name)
        with self._lock:
            self._file_map.pop(tid, None)
            self._file_owners.pop(fname, None)
        return True

    def copy_thread(self, source_thread_id: str, target_thread_id: str) -> None:
        """源线程整链复制到目标线程（目标同名数据被覆盖；源不变）。

        跨文件 = 目标文件 `setup()` 建表后 `ATTACH` 源文件按列搬行并重写
        thread_id 列；源未知/缺文件 → no-op（与旧单库语义一致）。
        """
        src = str(source_thread_id or "default")
        dst = str(target_thread_id or "default")
        if src == dst:
            return
        with self._lock:
            src_fname = self._file_map.get(src)
            if src_fname is None:
                return
            dst_fname = self._file_name_for(dst, register=True)
        src_path = self._dir / src_fname
        dst_path = self._dir / dst_fname
        if not src_path.exists():
            return
        dst_conn = sqlite3.connect(str(dst_path), check_same_thread=False)
        try:
            SqliteSaver(dst_conn, serde=None).setup()
            attach_path = str(src_path).replace("'", "''")
            dst_conn.execute(f"ATTACH DATABASE '{attach_path}' AS srcdb")
            try:
                for table in _TABLES:
                    try:
                        cols = [
                            r[1]
                            for r in dst_conn.execute(f"PRAGMA table_info({table})").fetchall()
                        ]
                        rest = [c for c in cols if c != "thread_id"]
                        sel = ", ".join(f"s.{c}" for c in rest)
                        ins = ", ".join(cols)
                        dst_conn.execute(f"DELETE FROM {table} WHERE thread_id = ?", (dst,))
                        dst_conn.execute(
                            f"INSERT INTO {table} ({ins}) SELECT ?, {sel} "
                            f"FROM srcdb.{table} AS s WHERE s.thread_id = ?",
                            (dst, src),
                        )
                    except sqlite3.OperationalError:
                        continue  # 源表缺失（空文件）→ 该表无行可搬，容忍
                dst_conn.commit()
            finally:
                dst_conn.execute("DETACH DATABASE srcdb")
        finally:
            dst_conn.close()

    # ---- 查询辅助（无 cursor()；供 commands.py / GUI 路由）-------------------

    def list_thread_ids(self, exclude_prefix: str | None = None) -> list[str]:
        """全部已知 thread_id（文件扫描，close 后仍可用），按各线程最新
        checkpoint_id 降序（与旧 /sessions 排序一致）；exclude_prefix 剔除前缀线程。"""
        discovered = self._discover_all()
        entries: list[tuple[str, str]] = []
        for fname, tids in discovered:
            _tids, stats = scan_checkpoint_file(self._dir / fname)
            for tid in tids:
                if exclude_prefix and tid.startswith(exclude_prefix):
                    continue
                entries.append((stats.get(tid, ""), tid))
        entries.sort(key=lambda e: (e[0], e[1]), reverse=True)
        with self._lock:
            for fname, tids in discovered:
                owners = self._file_owners.setdefault(fname, set())
                owners.update(tids)
                for tid in tids:
                    self._file_map.setdefault(tid, fname)
        return [tid for _max, tid in entries]

    def thread_stats(self, tid: str) -> tuple[int, int]:
        """(checkpoint 条数, 最大 blob 字节)；未知线程/空表 → (0, 0)。"""
        tid = str(tid or "default")
        with self._lock:
            saver = self._savers.get(tid)
        row = None
        if saver is not None:
            # #253：cached-saver 支路同享 lease 纪律（drain 期诚实拒绝，避免对
            # 即将关闭的连接跑读操作）
            self._lease(tid)
            try:
                with saver.cursor(transaction=False) as cur:
                    row = cur.execute(
                        "SELECT COUNT(*), COALESCE(MAX(length(checkpoint)), 0) "
                        "FROM checkpoints WHERE thread_id = ?",
                        (tid,),
                    ).fetchone()
            except sqlite3.OperationalError:
                return 0, 0
            finally:
                self._unlease(tid)
        else:
            with self._lock:
                fname = self._file_map.get(tid)
            if fname is None:
                return 0, 0
            path = self._dir / fname
            if not path.exists():
                return 0, 0
            try:
                conn = sqlite3.connect(str(path))
            except sqlite3.DatabaseError:
                return 0, 0
            try:
                try:
                    row = conn.execute(
                        "SELECT COUNT(*), COALESCE(MAX(length(checkpoint)), 0) "
                        "FROM checkpoints WHERE thread_id = ?",
                        (tid,),
                    ).fetchone()
                except sqlite3.OperationalError:
                    return 0, 0
            finally:
                conn.close()
        if not row:
            return 0, 0
        return int(row[0] or 0), int(row[1] or 0)

    def file_path(self, tid: str) -> Path | None:
        """该线程的 .db 路径（纯查询不建文件；未知 → None）。"""
        with self._lock:
            fname = self._file_map.get(str(tid or "default"))
        return (self._dir / fname) if fname else None

    # ---- fork 元数据 sidecar（.meta.json，#93/#94）---------------------

    def _fork_meta_path(self, tid: str) -> Path:
        """该线程的 .meta.json 路径（与 .db 同目录同基名：xxx.db → xxx.meta.json）。"""
        fname = self._file_name_for(str(tid or "default"), register=True)
        return self._dir / (fname[: -len(".db")] + ".meta.json")

    def record_fork_meta(self, tid: str, meta: dict) -> None:
        """原子写 fork 元数据 sidecar（tmp + os.replace）；OSError 上抛，
        由调用方（commands.open_side）按 best-effort 兜底。"""
        path = self._fork_meta_path(str(tid or "default"))
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(
            json.dumps(meta, ensure_ascii=False, sort_keys=True),
            encoding="utf-8",
        )
        os.replace(tmp, path)

    def fork_meta(self, tid: str) -> dict | None:
        """纯读 fork 元数据（不建文件；未知线程 / 无 sidecar / 损坏 JSON → None）。"""
        with self._lock:
            fname = self._file_map.get(str(tid or "default"))
        if not fname:
            return None
        path = self._dir / (fname[: -len(".db")] + ".meta.json")
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _delete_sidecar(self, tid: str) -> None:
        """尽力删除该线程 .meta.json（未知线程 / 缺文件 → no-op，静默）。"""
        with self._lock:
            fname = self._file_map.get(str(tid or "default"))
        if not fname:
            return
        path = self._dir / (fname[: -len(".db")] + ".meta.json")
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    # ---- 生命周期 -------------------------------------------------------------

    def setup(self) -> None:
        """兼容旧调用点（单文件 `SqliteSaver.setup()`）：各线程 .db 首次使用时懒 setup。"""

    def __enter__(self) -> "RoutingCheckpointer":
        return self

    def __exit__(self, *exc_info: Any) -> bool:
        self.close()
        return False

    def close(self) -> None:
        """统一释放全部 per-thread 连接（幂等）；close 后仅文件扫描型查询可用。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            savers, self._savers = self._savers, {}
        for tid, saver in savers.items():
            try:
                self._drain(tid)  # #253：有界 drain，在途操作诚实完成
            except CheckpointDrainTimeout:
                logger.warning(
                    "close: 线程 %s 在途操作未在 %.1fs 内归还，连接保留",
                    tid, self._drain_timeout_s,
                )
                continue
            with self._lock:
                self._draining.pop(tid, None)
            try:
                saver.conn.close()
            except Exception:  # noqa: BLE001 — 释放尽力而为
                pass
# ---------------------------------------------------------------------------
# #144 模块 C：checkpoint 库 WAL 收尾（atexit best-effort）
# ---------------------------------------------------------------------------

_WAL_ATEXIT_DIRS: set[Path] = set()
_WAL_ATEXIT_LOCK = threading.Lock()


def wal_checkpoint_dir(dir_path) -> list[Path]:
    """#144 模块 C：best-effort 收尾目录下各顶层 checkpoint db 的 -wal。

    仅扫顶层 `*.db`（不递归 archived/ 等子目录）；只处理**非空** `-wal` 伴生
    （`PRAGMA wal_checkpoint(TRUNCATE)`）；失败仅 warning，成功静默。
    返回实际处理过的 db 文件列表。
    """
    target = Path(dir_path)
    processed: list[Path] = []
    if not target.is_dir():
        return processed
    for db in sorted(target.glob("*.db")):
        if not db.is_file():
            continue
        wal = db.with_name(db.name + "-wal")
        if not wal.is_file() or wal.stat().st_size == 0:
            continue
        try:
            conn = sqlite3.connect(str(db))
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                conn.close()
            processed.append(db)
        except sqlite3.Error:
            logger.warning("#144 WAL 收尾失败: %s", db)
    return processed


def install_wal_checkpoint_atexit(checkpoint_db) -> None:
    """#144 模块 C：正常退出时 atexit 收尾该 checkpoint 目录的 -wal（每目录幂等）。

    `checkpoint_db` 为文件路径，实际存储目录为其父目录（见模块 docstring）；
    CLI（src/main.py）与 GUI（src/gui/runtime.py）两进程各注册一次。
    """
    directory = Path(checkpoint_db).expanduser().parent.resolve()
    with _WAL_ATEXIT_LOCK:
        if directory in _WAL_ATEXIT_DIRS:
            return
        _WAL_ATEXIT_DIRS.add(directory)

    def _finalizer() -> None:
        try:
            wal_checkpoint_dir(directory)
        except Exception:  # noqa: BLE001 — atexit 不得抛异常
            pass

    atexit.register(_finalizer)


# ---------------------------------------------------------------------------
# #144 模块 D：checkpoint 库高水位监控（stat-only、只报警不 GC；
# 自动 GC 属 P1 姊妹工单模块 B，届时在本处开 gc_all 单点）
# ---------------------------------------------------------------------------


def checkpoint_highwater_line(checkpointer, warn_gb) -> str | None:
    """#144 模块 D：只读 stat 各 checkpoint db 总大小；任一 > 阈值返回报警行，否则 None。

    不做任何 SQL；仅扫 `checkpointer._dir` 顶层 `*.db` 及其 `-wal` 伴生；
    `_dir` 缺失/非目录 -> None。
    """
    directory = getattr(checkpointer, "_dir", None)
    if directory is None:
        return None
    directory = Path(directory)
    if not directory.is_dir():
        return None
    try:
        threshold_gb = max(1, int(warn_gb))
    except (TypeError, ValueError):
        threshold_gb = 1
    threshold = threshold_gb * 1024 ** 3
    for db in sorted(directory.glob("*.db")):
        if not db.is_file():
            continue
        size = db.stat().st_size
        wal = db.with_name(db.name + "-wal")
        if wal.is_file():
            size += wal.stat().st_size
        if size > threshold:
            return (
                f"{db.name} ≈ {size / 1024 ** 3:.2f}GB > 阈值 {threshold_gb}GB，"
                f"建议 /delete-session 清理（自动 GC 属 P1 模块 B）"
            )
    return None

