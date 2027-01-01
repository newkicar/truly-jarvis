"""#397 线程泄漏断言测试：checkpoint GC daemon 线程必须测试后清理（#143/#253 族复发）。

背景：spawn_gc 对每个 checkpoint 目录注册一个 daemon 线程进模块级 _REGISTRY，
GUI 装配测试（build_runtime_for_config）各用独立临时目录 → 线程跨测试累积
（本机全量数出 78 个），gc.collect() 遍历原生帧 0xC0000005 崩溃
（test_issue_253_lifecycle.py:345）。本文件把泄漏断言钉成「错误示例红 /
正确示例绿 / 不误伤」三态：

- test_leaked_spawn_flags_red：故意漏 stop_gc → 断言必须红（错误示例实证）；
- test_clean_teardown_leaves_no_thread：teardown 清理 → 断言绿（正确示例实证）；
- test_no_false_positive_on_foreign_threads：非 GC 族线程不被误伤；
- test_registry_accumulation_cleanup：模拟多目录累积现场 → stop_gc() 全清。

统一收口面：tests/conftest.py autouse fixture `_stop_checkpoint_gc_daemons`
（每测试 stop_gc() + 残留断言）；规则台账 docs/RULES.md `checkpoint-gc-thread-hygiene`。

纪律：tests/.tmp_checkpoint_gc/leak_<uuid8> 自建目录（os.makedirs，禁 tmp_path/mkdtemp；
.gitignore 已含 tests/.tmp_checkpoint_gc/）；每用例 teardown rmtree + 兜底 stop_gc。
"""
from __future__ import annotations

import os
import shutil
import threading
import uuid

import pytest

from src import checkpoint_gc
from src.checkpoint_gc import gc_thread_names, spawn_gc, stop_gc


def _assert_no_gc_threads() -> None:
    """泄漏断言：无存活 `jarvis-checkpoint-gc-*` 线程（残留即红）。"""
    names = gc_thread_names()
    assert not names, f"残留 jarvis-checkpoint-gc-* 线程: {names}"


def _gc_live_count() -> int:
    """存活 GC 线程计数（按前缀枚举，不依赖线程名后缀唯一性）。"""
    return sum(1 for t in threading.enumerate() if t.name.startswith(checkpoint_gc.GC_THREAD_PREFIX))


@pytest.fixture()
def _leak_case():
    """自建目录 + 兜底清理：无论示例如何泄漏，不把线程/目录带进后续测试。"""
    d = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        ".tmp_checkpoint_gc",
        f"leak_{uuid.uuid4().hex[:8]}",
    )
    os.makedirs(d, exist_ok=True)
    try:
        yield d
    finally:
        stop_gc()
        shutil.rmtree(d, ignore_errors=True)


# ---- 错误示例（红）：故意漏 stop_gc ----


def test_leaked_spawn_flags_red(_leak_case):
    """错误示例实证：spawn_gc 后漏 stop_gc → 泄漏断言必须红（pytest.raises 捕获）。

    修复前形态：本断言不红 → 线程静默累积 → 长套件 gc.collect() 原生崩溃。
    """
    spawn_gc(_leak_case, 50, idle_seconds=3600, poll_seconds=3600)
    assert _gc_live_count() >= 1, "前提：spawn_gc 后应有一个存活 GC daemon 线程"
    with pytest.raises(AssertionError):
        _assert_no_gc_threads()
    # 泄漏体由 _leak_case 兜底 stop_gc + conftest autouse fixture 双保险清理


# ---- 正确示例（绿）：teardown 清理 ----


def test_clean_teardown_leaves_no_thread(_leak_case):
    """正确示例实证：stop_gc(目录) 收口后 → 泄漏断言绿、无残留线程。"""
    spawn_gc(_leak_case, 50, idle_seconds=3600, poll_seconds=3600)
    stop_gc(_leak_case)
    _assert_no_gc_threads()


# ---- 不误伤 ----


def test_no_false_positive_on_foreign_threads(_leak_case):
    """不误伤：未 spawn GC 线程时断言通过；非 GC 族线程存在也不误报。"""
    done = threading.Event()

    def _worker():
        done.wait(timeout=5)

    t = threading.Thread(target=_worker, name="probe-foreign-worker", daemon=True)
    t.start()
    try:
        _assert_no_gc_threads()  # 有非 GC 族线程 → 仍须通过（前缀精确匹配）
    finally:
        done.set()
        t.join(timeout=5)


# ---- 累积现场回归（#397 场景复现 → 统一清理）----


def test_registry_accumulation_cleanup(_leak_case):
    """模拟 #397 现场：N 测试各用独立目录 → N 线程累积（红）→ stop_gc() 全清（绿）。"""
    dirs = []
    try:
        for i in range(8):
            d = os.path.join(_leak_case, f"cp{i}")
            os.makedirs(d, exist_ok=True)
            dirs.append(d)
            spawn_gc(d, 50, idle_seconds=3600, poll_seconds=3600)
        assert _gc_live_count() == 8  # 8 线程累积（修复前跨测试同形态增长）
        assert len(checkpoint_gc._REGISTRY) == 8
        with pytest.raises(AssertionError):
            _assert_no_gc_threads()  # 累积态：断言红
        stop_gc()  # 统一清理（conftest autouse fixture 同款收口）
        _assert_no_gc_threads()  # 清理后：断言绿
        assert not checkpoint_gc._REGISTRY  # 注册表同步摘空（无死句柄残留）
    finally:
        stop_gc()
        for d in dirs:
            shutil.rmtree(d, ignore_errors=True)
