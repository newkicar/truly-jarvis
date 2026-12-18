"""#253 活动会话资源生命周期与真实清理结果契约测试（RED→GREEN）。

两个 seam：

- src.checkpoint_router.RoutingCheckpointer —— closed-DB 竞态：delete_thread 在
  put/list 在途期间关闭连接 → sqlite3 ProgrammingError "Cannot operate on a closed
  database"（swarm C2 `delete_thread_vs_put` 实证 3 起，基线 001b5dc）。GREEN 契约 =
  lease + 有界 drain：单次 DB 操作持 lease（put/get_tuple/put_writes 完成即释放；
  list 整个消费期 = lease，弃置时 GC close 释放）；delete/archive/close 先有界
  drain 在途 lease（超时抛 CheckpointDrainTimeout，连接保留、删除/归档未执行）；
  drain 期间同线程新操作被诚实拒绝（CheckpointSlotDraining，busy-reject 非吞异常）；
  删除后同 tid put = 显式创建新会话。
- src.scheduler._cleanup_thread / _dispose_terminate —— ThreadCleanupOutcome 三态
  契约（success/skipped/failed）；无 checkpointer / agent 缺失 / 清理异常不得谎报
  「线程已清」。

纪律（本机同款）：禁 tmp_path/mkdtemp（基 temp 中毒 WinError 5）——router 用例
自建 tests/.tmp_issue253/<uuid8>（os.makedirs + rmtree teardown）；scheduler 用例
用系统 tempdir jarvis_issue253_<pid>_<ns>（test_sched_pending 同款纪律）。
并发 = Barrier + 30s 有界 join、真实 SqliteSaver，不靠 sleep 赌命；确定性等待只轮询
_draining 标志（非结果 sleep）。
"""
from __future__ import annotations

import gc
import os
import queue
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from langgraph.checkpoint.base import empty_checkpoint

from src import sched_autonomy, scheduler
from src.checkpoint_router import (
    CheckpointDrainTimeout,
    CheckpointSlotDraining,
    RoutingCheckpointer,
)
from src.scheduler import ThreadCleanupOutcome
from tests.conftest import make_fake_config

# ---------------------------------------------------------------- helpers

_TMP_ROOT = Path(os.path.dirname(os.path.abspath(__file__))) / ".tmp_issue253"

# G1 异常白名单：sqlite3 族（_sqlite3 模块的 ProgrammingError 以裸名出现）、
# closed 语义 RuntimeError、#253 两种诚实拒绝。
_ALLOWED_EXC_RE = re.compile(
    r"^(sqlite3\.\w+|RuntimeError|ProgrammingError"
    r"|src\.checkpoint_router\.CheckpointSlotDraining"
    r"|src\.checkpoint_router\.CheckpointDrainTimeout):"
)


def _cfg(tid: str) -> dict:
    return {"configurable": {"thread_id": tid, "checkpoint_ns": ""}}


def _put_cp(r: RoutingCheckpointer, tid: str, i: int = 0) -> None:
    cp = empty_checkpoint()
    cp["id"] = f"00000000-0000-7000-8000-{i:012d}"
    r.put(_cfg(tid), cp, {"source": "input", "step": i}, {})


def exc_label(exc: BaseException) -> str:
    mod = type(exc).__module__
    name = type(exc).__name__
    label = f"{mod}.{name}" if mod not in ("builtins", "_sqlite3") else name
    return f"{label}: {exc}"


def join_deadline(threads: list[threading.Thread], seconds: float = 30.0) -> None:
    for t in threads:
        t.join(seconds)
    alive = [t for t in threads if t.is_alive()]
    if alive:
        raise AssertionError(f"{len(alive)} thread(s) still alive after {seconds}s: {alive}")


class _Case:
    """每用例自建目录（禁 tmp_path/mkdtemp）。"""

    def __init__(self) -> None:
        self.dir = _TMP_ROOT / uuid.uuid4().hex[:8]
        os.makedirs(str(self.dir), exist_ok=True)
        self.r = RoutingCheckpointer(str(self.dir / "cp.sqlite"))

    def teardown(self) -> None:
        _bounded_close(self.r)
        shutil.rmtree(str(self.dir), ignore_errors=True)
def _bounded_close(r: RoutingCheckpointer, seconds: float = 5.0) -> None:
    """尽力为界的 close 释放（守护线程 + 有界 join）。

    修复前：delete_thread/close 可能在在途 lease 上无限挂起（那正是 bug 本身）；
    守护线程化后 teardown 不连锁阻塞，进程退出统一回收。修复后：close() 自身
    有界 drain + close，正常立即完成。"""
    t = threading.Thread(target=r.close, name="i253-closer", daemon=True)
    t.start()
    t.join(seconds)


# ---------------------------------------------------------------- G1 closed-DB race
def _race_slow_put(orig, ev: threading.Event, hold_s: float):
    """Patch the cached saver's put: hold (event + sleep), then real DB work.

    The hold simulates a long in-flight write crossing the delete/close
    window; the REAL put still runs unmodified, so the closed-DB hit
    (if the race exists) happens on the genuine sqlite3 boundary.
    """

    def _slow(*a, **k):
        ev.set()
        time.sleep(hold_s)
        return orig(*a, **k)

    return _slow


def _ensure_slow(r: RoutingCheckpointer, tid_arg: str, ev: threading.Event, hold_s: float) -> None:
    saver = r._saver_for(tid_arg)
    orig = saver.__dict__.get("__i253_orig_put")
    if orig is None:
        orig = saver.put
        saver.__dict__["__i253_orig_put"] = orig
    saver.put = _race_slow_put(orig, ev, hold_s)


def _race_worker(
    r: RoutingCheckpointer,
    cfg: dict,
    n_waves: int,
    bar: threading.Barrier,
    w_excs: list[str],
) -> None:
    for w in range(n_waves):
        try:
            bar.wait(timeout=15)
        except threading.BrokenBarrierError:
            pass
        cp = empty_checkpoint()
        cp["id"] = f"00000000-0000-7000-8000-{w:012d}"
        try:
            r.put(cfg, cp, {"source": "input", "step": w}, {})
        except Exception as e:  # noqa: BLE001 - record race outcome
            w_excs.append(exc_label(e))


def _race_main_wave(
    r: RoutingCheckpointer,
    cfg: dict,
    tid: str,
    n_waves: int,
    hold_s: float,
    bar: threading.Barrier,
    m_excs: list[str],
) -> None:
    for w in range(n_waves):
        ev = threading.Event()
        _ensure_slow(r, tid, ev, hold_s)
        bar.wait(timeout=15)
        assert ev.wait(15), f"worker put for wave {w} never went in-flight"
        try:
            r.delete_thread(tid)
        except Exception as e:  # noqa: BLE001
            m_excs.append(exc_label(e))
        cp = empty_checkpoint()
        cp["id"] = f"00000000-0000-7000-8000-m{w:011d}"
        try:
            r.put(cfg, cp, {"source": "input", "step": w}, {})
        except Exception as e:  # noqa: BLE001
            m_excs.append(exc_label(e))


def _closed_db_refs(all_excs: list[str]) -> list[str]:
    return [
        e for e in all_excs
        if "closed database" in e.lower() or "ProgrammingError" in e
    ]


def test_delete_thread_vs_concurrent_put_race():
    """#253 swarm C2 `delete_thread_vs_put` race, made deterministic.

    Pre-fix hazard: RoutingCheckpointer.put/get_tuple/put_writes/list take the
    SqliteSaver under the router lock, then run the DB op OUTSIDE the lock;
    delete_thread closes the cached saver's conn (and evicts the cache) inside
    the same window -> an in-flight put hits the closed conn and raises
    sqlite3 ProgrammingError "Cannot operate on a closed database" (C2
    observed 3x at baseline 001b5dc).

    Trigger: the cached saver's put instance method is patched to hold (set
    an event + sleep) before its real DB work, so delete_thread's close
    deterministically lands while that put is in flight -- no timing storm,
    no interpreter crash. The real put then runs against whatever conn state
    delete_thread left behind: pre-fix closed -> ProgrammingError (RED,
    honest assertion failure); post-fix the delete drains the in-flight
    lease first (bounded wait, then close) -> no exception at all (GREEN).

    GREEN: closed-DB refs = 0, all exception types inside the whitelist,
    surviving rows >= 1 (post-delete put = explicit new session, contract 3);
    RED: ProgrammingError "Cannot operate on a closed database".

    结构：并发段提取为模块级 helper（_race_worker / _race_main_wave /
    _closed_db_refs，C901 增量门禁合规）；断言与时序语义与原嵌套版本一致。
    """
    c = _Case()
    try:
        r = c.r
        tid = "dual-race"
        n_waves = 6
        hold_s = 0.2  # in-flight put hold; delete's close lands inside it
        cfg = _cfg(tid)

        _ensure_slow(r, tid, threading.Event(), hold_s)  # establish saver instance #0
        bar = threading.Barrier(2)  # 1 worker + main
        w_excs: list[str] = []
        m_excs: list[str] = []

        t = threading.Thread(
            target=_race_worker,
            args=(r, cfg, n_waves, bar, w_excs),
            name="i253-dr",
            daemon=True,
        )
        t.start()
        _race_main_wave(r, cfg, tid, n_waves, hold_s, bar, m_excs)
        join_deadline([t])
        all_excs = w_excs + m_excs
        for e in all_excs:
            assert _ALLOWED_EXC_RE.match(e), f"unexpected exception type: {e}"
        closed_db_refs = _closed_db_refs(all_excs)
        assert closed_db_refs == [], (
            f"#253 closed-DB race: {len(closed_db_refs)} refs, samples={closed_db_refs[:3]}"
        )
        rows = len(list(r.list(cfg)))
        assert rows >= 1, "no checkpoints survived the delete/put race"
    finally:
        c.teardown()

# ---------------------------------------------------------------- G2 drain 拒绝新操作 + 迭代器释放

def test_drain_blocks_new_ops_and_iterator_release():
    """在途迭代器（lease 未还）→ delete_thread 进入 drain 等待；同线程新操作被 busy 拒绝；
    消费完毕 lease 释放后删除完成、行 0；删除后同 tid 显式新会话允许（契约 3）。"""
    c = _Case()
    try:
        r = c.r
        tid = "drain-iter"
        _put_cp(r, tid, 1)
        _put_cp(r, tid, 2)
        it = iter(r.list(_cfg(tid)))
        next(it)  # 迭代器持有整个消费期 lease
        err: list[str] = []

        def deleter() -> None:
            try:
                r.delete_thread(tid)
            except Exception as e:  # noqa: BLE001
                err.append(exc_label(e))

        worker = threading.Thread(target=deleter, name="i253-deleter", daemon=True)
        worker.start()
        deadline = time.monotonic() + 30.0
        while not r._draining.get(tid):  # 确定性标志（非结果 sleep）
            if time.monotonic() > deadline:
                raise AssertionError(f"drain flag not set for {tid!r} within 30 s")
            time.sleep(0.005)
        with pytest.raises(CheckpointSlotDraining):
            _put_cp(r, tid, 3)  # 在途未释放 → 诚实 busy-reject（不吞异常）
        rest = list(it)  # 消费完 → generator finally 释放 lease → drain 完成
        assert len(rest) == 1
        join_deadline([worker])
        assert err == [], f"delete_thread raised during drain: {err}"
        conn = sqlite3.connect(str(r.file_path(tid)))
        try:
            rows = conn.execute(
                "SELECT COUNT(*) FROM checkpoints WHERE thread_id = ?", (tid,)
            ).fetchone()[0]
        finally:
            conn.close()
        assert rows == 0, "deleted thread rows still present after drained delete"
        _put_cp(r, tid, 4)  # 删除后同 tid 显式新会话
        assert len(list(r.list(_cfg(tid)))) == 1
    finally:
        c.teardown()


# ---------------------------------------------------------------- G3 drain 超时（弃置迭代器）

def test_drain_timeout_abandoned_iterator():
    """弃置迭代器（永不消费）→ delete_thread 有界等待超时：抛 CheckpointDrainTimeout、
    槽位保持 draining（新操作被 CheckpointSlotDraining 诚实拒绝——不释放新操作去
    与仍持 SqliteSaver 非重入锁的弃置迭代器抢锁 → 防永久死锁，G3 实证）；连接
    保留（不强杀旧会话）；迭代器释放后（引用计数归零 → GC close → _unlease 自动
    摘 timeout 标）操作恢复、删除成功、行 0。"""
    root = _TMP_ROOT / uuid.uuid4().hex[:8]
    os.makedirs(str(root), exist_ok=True)
    r = RoutingCheckpointer(str(root / "cp.sqlite"), drain_timeout_s=0.5)
    try:
        tid = "drain-timeout"
        _put_cp(r, tid, 1)
        it = iter(r.list(_cfg(tid)))
        next(it)
        held = [it]  # 弃置：持有引用但不消费
        q = queue.Queue()

        def deleter() -> None:
            try:
                r.delete_thread(tid)
            except Exception as e:  # noqa: BLE001 - 记录诚实拒绝的类型
                q.put(e)
            else:
                q.put(None)

        t = threading.Thread(target=deleter, name="i253-g3-deleter", daemon=True)
        t.start()
        try:
            join_deadline([t])
        except AssertionError:
            raise AssertionError(
                "G3：delete_thread 未在有界窗口内完成（join 超时挂起）——应在"
                " drain_timeout_s 内抛 CheckpointDrainTimeout 而非无界挂起"
            ) from None
        res = q.get(timeout=5)
        if res is None:
            raise AssertionError("delete_thread did not raise CheckpointDrainTimeout")
        assert isinstance(res, CheckpointDrainTimeout), f"got {exc_label(res)}"
        assert tid in r._savers, "drain timeout must keep the live connection"
        # 根因守护：超时后不放行新操作——弃置迭代器仍存活（持 SqliteSaver 非重入
        # 锁），放行 put 会与它抢锁 → 永久死锁；正确行为 = 槽位保持 draining、
        # 新操作被诚实拒绝。
        with pytest.raises(CheckpointSlotDraining):
            _put_cp(r, tid, 2)
        # 弃置生成器帧关闭 → finally → _unlease 自动摘 "timeout" 标 → 槽位自动恢复
        del it
        del held
        gc.collect()
        _put_cp(r, tid, 2)  # 无在途、无 drain 标志 → 成功
        r.delete_thread(tid)  # 无在途 → 成功
        conn = sqlite3.connect(str(r.file_path(tid)))
        try:
            rows = conn.execute(
                "SELECT COUNT(*) FROM checkpoints WHERE thread_id = ?", (tid,)
            ).fetchone()[0]
        finally:
            conn.close()
        assert rows == 0
    finally:
        _bounded_close(r)
        shutil.rmtree(str(root), ignore_errors=True)

# ---------------------------------------------------------------- G4 调度器真实清理结果

_SCHED_BASES: list[Path] = []


def _new_sched_base() -> Path:
    base = Path(tempfile.gettempdir()) / f"jarvis_issue253_{os.getpid()}_{time.time_ns()}"
    base.mkdir(parents=True)
    (base / "schedules").mkdir()
    _SCHED_BASES.append(base)
    return base


@pytest.fixture(autouse=True)
def _cleanup_sched_bases() -> None:
    yield
    for base in _SCHED_BASES:
        shutil.rmtree(base, ignore_errors=True)
    _SCHED_BASES.clear()


class _HealthyCp:
    """最简健康 checkpointer：delete_thread 真实记录删除。"""

    def __init__(self) -> None:
        self.deleted: list[str] = []

    def delete_thread(self, thread_id: str) -> None:
        self.deleted.append(thread_id)


class _RaisingCp:
    """delete_thread 必异常的 checkpointer（模拟清理失败）。"""

    def delete_thread(self, thread_id: str) -> None:
        raise RuntimeError("boom")


def _agent_with(cp=None) -> SimpleNamespace:
    return SimpleNamespace(checkpointer=cp)


def test_cleanup_thread_result_contract():
    """_cleanup_thread 三态契约（不再吞异常静默、不再无差别 None 返回）。"""
    out = scheduler._cleanup_thread(None, "t1")
    assert isinstance(out, ThreadCleanupOutcome)
    assert out.status == "skipped" and "无 agent" in out.reason

    out = scheduler._cleanup_thread(_agent_with(cp=None), "t2")
    assert out.status == "skipped" and "checkpointer" in out.reason

    out = scheduler._cleanup_thread(SimpleNamespace(), "t2")  # 无 checkpointer 属性
    assert out.status == "skipped" and "checkpointer" in out.reason

    out = scheduler._cleanup_thread(_agent_with(_RaisingCp()), "t4")
    assert out.status == "failed"
    assert "delete_thread 异常" in out.reason and "boom" in out.reason

    cp = _HealthyCp()
    out = scheduler._cleanup_thread(_agent_with(cp), "t3")
    assert out.status == "success"
    assert cp.deleted == ["sched-t3"]


def test_dispose_terminate_reports_true_cleanup_state(monkeypatch):
    """_dispose_terminate 报词按真实清理结果：未执行/失败不得显示「线程已清」。"""
    base = _new_sched_base()
    cfg = make_fake_config(base)
    sdir = cfg.schedules_dir
    monkeypatch.setattr(scheduler.sched_goals, "should_retain_thread",
                       lambda task_id, goals_path=None: False)

    # 无清理前置（agent=None）→ 「线程未清（原因）」且不得含「线程已清」
    sched_autonomy.write_pending_record(sdir, "t1", "sched-t1", "vault:Inbox/", "proxy",
                                       names="execute")
    msg = scheduler.dispose_pending(None, cfg, "t1", "reject")
    assert "线程未清" in msg and "无 agent" in msg
    assert "线程已清" not in msg
    assert "拒绝终结" in msg and "无副作用" in msg  # 既有契约措辞不破

    # 清理异常 → 「线程清理失败（原因）」
    sched_autonomy.write_pending_record(sdir, "t2", "sched-t2", "vault:Inbox/", "proxy",
                                       names="execute")
    msg = scheduler.dispose_pending(_agent_with(_RaisingCp()), cfg, "t2", "reject")
    assert "线程清理失败" in msg and "boom" in msg
    assert "线程已清" not in msg

    # 真实成功 → 「线程已清」且删除确实执行
    good = _HealthyCp()
    sched_autonomy.write_pending_record(sdir, "t3", "sched-t3", "vault:Inbox/", "proxy",
                                       names="execute")
    msg = scheduler.dispose_pending(_agent_with(good), cfg, "t3", "reject")
    assert "线程已清" in msg
    assert good.deleted == ["sched-t3"]
