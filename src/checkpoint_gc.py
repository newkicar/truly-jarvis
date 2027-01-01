"""#143 checkpoint 保留策略 GC：按线程保留最近 N 个边界点，旧 checkpoint + 对应
writes 成对修剪；三触发点（进程启动 / 空闲 30min / P0 高水位）驱动。

纪律（与 GC 语义一致，ADR-0026）：
- `gc_thread` / `gc_all` / `on_high_watermark` 全程不向调用方抛异常
  （缺文件/缺表/锁/损坏 → 记 0 或收集 errors，仅 logger 留痕）；
- 成对删除：先删 writes 再删 checkpoints，单事务 500/块，不留孤儿 writes；
- 按 (thread_id, checkpoint_ns) 分链保留（子线程 `:sub:` 后缀 tid 自带独立
  文件互不影响；同一 tid 多 ns 各链独立计 N）；
- 排序取 rowid（隐式插入序单调），与 checkpoint_id 字符串序无关；
- `archived/` 子目录不被顶层 *.db 枚举（scan_checkpoint_dir 语义），不参与 GC；
- `spawn_gc` 幂等：同目录重复调用复用同一 daemon 线程（keep 经 keep_box 热更新）；
- #397：daemon 线程生命周期纪律——spawn 后必须 `stop_gc()` 收口（测试侧由
  tests/conftest.py autouse fixture 每测试统一清理），`gc_thread_names()` 供线程泄漏断言；
- #144-D 高水位处一行 `on_high_watermark(checkpoint_dir, keep)` 接缝。
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from src.checkpoint_router import scan_checkpoint_file

logger = logging.getLogger(__name__)

_DEFAULT_KEEP = 50
GC_THREAD_PREFIX = "jarvis-checkpoint-gc-"  # #397: daemon 线程名前缀（泄漏断言/诊断单一出处）
_CHUNK = 500
_IDLE_SECONDS = 1800  # 空闲触发点：默认 30 分钟
_POLL_SECONDS = 60    # 空闲判定轮询周期
_CONNECT_TIMEOUT = 5  # 独立短连接锁等待（GC 纪律：拿不到锁不硬刚）


# ---- 单线程修剪 -------------------------------------------------------------


def gc_thread(db_path: str | Path, thread_id: str, keep: int = _DEFAULT_KEEP) -> int:
    """修剪该线程：保留每链（thread_id, checkpoint_ns）最近 keep 个 checkpoint，
    删除更旧的 checkpoint 及其对应 writes（先 writes 后 checkpoints 成对，防孤儿）。

    缺文件/缺表 → 0；异常 → logger.warning 后 0（GC 永不向调用方抛）。
    返回删除的 checkpoint 条数。
    """
    path = Path(db_path)
    if not path.exists():
        return 0
    try:
        keep = max(1, int(keep))
    except (TypeError, ValueError):
        keep = _DEFAULT_KEEP
    try:
        conn = sqlite3.connect(str(path), timeout=_CONNECT_TIMEOUT)
    except sqlite3.Error as e:
        logger.warning("gc_thread %s: 连接失败（跳过）: %s", path.name, e)
        return 0
    removed = 0
    try:
        tids = _scan_chain_ns(conn, thread_id)
        if not tids:
            return 0
        doomed: list[str] = []
        for ns in tids:
            rows = conn.execute(
                "SELECT checkpoint_id FROM checkpoints "
                "WHERE thread_id = ? AND checkpoint_ns = ? ORDER BY rowid DESC",
                (thread_id, ns),
            ).fetchall()
            doomed.extend(r[0] for r in rows[keep:])
        for i in range(0, len(doomed), _CHUNK):
            chunk = doomed[i : i + _CHUNK]
            q = ", ".join("?" * len(chunk))
            with conn:  # 单事务成对删除（先 writes 后 checkpoints）
                conn.execute(f"DELETE FROM writes WHERE checkpoint_id IN ({q})", chunk)
                conn.execute(f"DELETE FROM checkpoints WHERE checkpoint_id IN ({q})", chunk)
            removed += len(chunk)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # 尽力折叠 WAL
        except sqlite3.OperationalError:
            pass
        return removed
    except sqlite3.Error as e:
        logger.warning("gc_thread %s: 修剪失败（保留原状）: %s", path.name, e)
        return 0
    finally:
        conn.close()


def _scan_chain_ns(conn: sqlite3.Connection, thread_id: str) -> list[str]:
    """该线程两表的 checkpoint_ns 并集（缺表容忍；无行 → []）。"""
    ns: list[str] = []
    for table in ("checkpoints", "writes"):
        try:
            for (n,) in conn.execute(
                f"SELECT DISTINCT checkpoint_ns FROM {table} WHERE thread_id = ?",
                (thread_id,),
            ):
                n = str(n or "")
                if n not in ns:
                    ns.append(n)
        except sqlite3.OperationalError:
            continue  # 表未建（空文件/损坏）→ 容忍
    return ns


# ---- 目录级遍历与高水位 -----------------------------------------------------


def gc_all(checkpoint_dir: str | Path, keep: int = _DEFAULT_KEEP) -> dict[str, Any]:
    """遍历目录下全部 *.db 逐库修剪（archived/ 不参与）；逐文件容错。

    返回报告：{"files", "threads"(有实际修剪的 tid 数), "removed_checkpoints", "errors"}。
    """
    report: dict[str, Any] = {"files": 0, "threads": 0, "removed_checkpoints": 0, "errors": []}
    d = Path(checkpoint_dir).expanduser()
    if not d.is_dir():
        return report
    for path in sorted(d.glob("*.db")):
        report["files"] += 1
        try:
            tids, _ = scan_checkpoint_file(path)
            for tid in tids:
                n = gc_thread(path, tid, keep=keep)
                if n:
                    report["threads"] += 1
                    report["removed_checkpoints"] += n
        except Exception as e:  # noqa: BLE001 — 单文件失败不影响其余文件
            report["errors"].append(f"{path.name}: {e}")
    return report


def on_high_watermark(checkpoint_dir: str | Path, keep: int = _DEFAULT_KEEP) -> dict[str, Any]:
    """P0 高水位报警处的一行调用入口（#144-D 接缝）：gc_all + 留痕。"""
    report = gc_all(checkpoint_dir, keep=keep)
    logger.info(
        "on_high_watermark GC: files=%s removed=%s errors=%s",
        report["files"],
        report["removed_checkpoints"],
        len(report["errors"]),
    )
    return report


# ---- 活动记录与后台 daemon --------------------------------------------------

_ACTIVITY = {"ts": 0.0}
_ACTIVITY_LOCK = threading.Lock()
_REGISTRY: dict[Path, "_GCHandle"] = {}
_REGISTRY_LOCK = threading.Lock()


def note_activity() -> None:
    """回合结束（commands.finalize_turn）重置空闲计时。"""
    with _ACTIVITY_LOCK:
        _ACTIVITY["ts"] = time.monotonic()


def _last_activity() -> float:
    with _ACTIVITY_LOCK:
        return _ACTIVITY["ts"]


class _GCHandle:
    """spawn_gc 返回的句柄：daemon 线程 + stop_event + 共享 keep_box。

    `keep` 可经 set_keep 热更新（幂等复用场景）；`last_report` 为最近一次
    gc_all 报告（启动首跑后非 None），测试/诊断用。
    """

    def __init__(self, thread: threading.Thread | None, stop_event: threading.Event, keep_box: dict[str, int]) -> None:
        self._thread = thread
        self._stop_event = stop_event
        self._keep_box = keep_box
        self._report_lock = threading.Lock()
        self._last_report: dict[str, Any] | None = None
        self._last_report_ts: float = 0.0

    @property
    def last_report(self) -> dict[str, Any] | None:
        with self._report_lock:
            return self._last_report

    def _set_report(self, report: dict[str, Any]) -> None:
        with self._report_lock:
            self._last_report = report
            self._last_report_ts = time.monotonic()

    def set_keep(self, keep: int) -> None:
        self._keep_box["keep"] = int(keep)

    def stop(self) -> None:
        """置 stop_event 并 join（幂等）；daemon 线程随进程退出，stop 仅用于干净收尾。"""
        self._stop_event.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=10)


def _gc_loop(
    checkpoint_dir: Path,
    keep_box: dict[str, int],
    stop_event: threading.Event,
    handle: "_GCHandle",
    idle_seconds: float,
    poll_seconds: float,
) -> None:
    """GC 后台循环：启动先跑一次（触发点1）；之后每 poll 秒判定空闲
    （now - 最后活动 ≥ idle 且距上次跑 ≥ idle）再跑（触发点2）。全程容错。"""
    # Trigger point 1: run once at startup (moved out of the loop; only idle-gated trigger point 2 within the loop thereafter)
    try:
        handle._set_report(gc_all(checkpoint_dir, keep=keep_box["keep"]))
    except Exception:  # noqa: BLE001 — GC 线程永不死（防御，gc_all 本身已容错）
        logger.warning("spawn_gc 循环异常（忽略）", exc_info=True)
    while not stop_event.is_set():
        stop_event.wait(timeout=poll_seconds)
        if stop_event.is_set():
            break
        now = time.monotonic()
        if now - _last_activity() >= idle_seconds and now - (handle._last_report_ts) >= idle_seconds:
            try:
                handle._set_report(gc_all(checkpoint_dir, keep=keep_box["keep"]))
            except Exception:  # noqa: BLE001
                logger.warning("spawn_gc 空闲 GC 异常（忽略）", exc_info=True)


def spawn_gc(
    checkpoint_dir: str | Path,
    keep: int = _DEFAULT_KEEP,
    *,
    idle_seconds: float = _IDLE_SECONDS,
    poll_seconds: float = _POLL_SECONDS,
) -> _GCHandle:
    """启动（或复用）该目录的 GC daemon。幂等：目录键控注册表，重复调用
    更新 keep 并返回既有句柄。触发点1 = 本调用（线程启动即 gc_all 一次）。"""
    d = Path(checkpoint_dir).expanduser().resolve()
    key = str(d)
    with _REGISTRY_LOCK:
        handle = _REGISTRY.get(key)
        if handle is not None:
            handle.set_keep(keep)
            return handle
        stop_event = threading.Event()
        keep_box: dict[str, int] = {"keep": int(keep)}
        handle = _GCHandle(thread=None, stop_event=stop_event, keep_box=keep_box)
        thread = threading.Thread(
            target=_gc_loop,
            args=(d, keep_box, stop_event, handle, idle_seconds, poll_seconds),
            name=f"{GC_THREAD_PREFIX}{abs(hash(key)) % 10_000}",
            daemon=True,
        )
        handle._thread = thread
        _REGISTRY[key] = handle
        thread.start()
        return handle


def stop_gc(checkpoint_dir: str | Path | None = None) -> None:
    """停止该目录（None = 全部）的 GC daemon：stop_event + join + 摘注册表。"""
    keys = list(_REGISTRY.keys()) if checkpoint_dir is None else [
        str(Path(checkpoint_dir).expanduser().resolve())
    ]
    for k in keys:
        with _REGISTRY_LOCK:
            handle = _REGISTRY.pop(k, None)
        if handle is not None:
            handle.stop()


def gc_thread_names() -> list[str]:
    """当前存活的 GC daemon 线程名（#397 线程泄漏断言/诊断用；只读无副作用）。

    测试纪律：每测试 teardown 必须 `stop_gc()` 收口（tests/conftest.py autouse
    fixture 统一清理），本函数供泄漏断言判定无残留 `GC_THREAD_PREFIX` 线程。
    """
    return sorted(t.name for t in threading.enumerate() if t.name.startswith(GC_THREAD_PREFIX))
