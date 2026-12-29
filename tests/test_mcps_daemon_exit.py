"""#283 daemon 线程握手：退出挂死根因修复——mcp-load worker 全 daemon、退出时不被 join。

背景（#283，py-spy 实证）：#275 用 ThreadPoolExecutor + shutdown(wait=False)，
stdlib atexit 钩子 _python_exit 强制 join 所有 worker；某 server 的 asyncio.run
清理阶段卡 Windows IOCP 残留句柄（ProactorEventLoop）→ 主流程正常返回但进程
永不退出（jarvis GUI/TUI 退出挂死）。修复：threading.Thread(daemon=True) +
自管结果槽位（_HandshakeSlot），daemon 线程退出时由 OS 回收、不被 join。

钉住：
① daemon 属性——慢握手 worker 被超时跳过后仍存活但必须 daemon=True
   （非 daemon 池 worker 被 atexit join 即退出挂死根因）；
② 可退出代理断言——load 返回后无存活非 daemon 的 mcp-load 线程
   （join(timeout=0.1) 有界不阻塞主线程）；
③ 自生自灭语义——超时 worker 不被强杀，delay 结束后自然完成
   （只写内存槽位无副作用，强杀安全）；
④ 全命中路径零线程——#278 缓存命中不新建线程（懒建线程契约保持）；
⑤ 契约零变化的最强证据 = 既有 tests/test_mcps_parallel_load.py 9 条全绿
   （并行/超时/顺序/警告文案/失败隔离），本文件只补 daemon 维度。

fake 工厂沿用 parallel_load/catalog_cache 既有模式（构造计数 = miss 握手次数）；
线程归属用「加载前 id 快照」精确圈定（不受其他测试残留线程干扰）；
autouse 前后清目录缓存防跨测试污染。
"""
from __future__ import annotations

import asyncio
import threading
import time

import pytest

from src import mcps


class _FakeTool:
    """普通对象：无 func/coroutine → _with_sync_bridge 原样透传。"""

    def __init__(self, name: str) -> None:
        self.name = name


def _make_slow_client_factory(delays: dict, counter: dict | None = None):
    """fake MultiServerMCPClient 工厂：每 server get_tools 睡 delays[server] 秒再返回。

    counter 记录构造次数（= miss 握手次数，parallel_load/catalog_cache 同模式）。
    """

    class _FakeMCPClient:
        def __init__(self, servers: dict, **kwargs) -> None:
            if counter is not None:
                counter["instantiations"] = counter.get("instantiations", 0) + 1
            self._name = next(iter(servers))

        async def get_tools(self, server_name: str | None = None) -> list:
            assert server_name == self._name
            await asyncio.sleep(delays.get(self._name, 0.0))
            return [_FakeTool(f"{self._name}_0")]

    return _FakeMCPClient


def _remote(name: str, **extra) -> dict:
    cfg = {"type": "remote", "url": f"http://{name}.local"}
    cfg.update(extra)
    return cfg


def _snapshot_mcp_load_threads() -> tuple[set, list]:
    """当前 mcp-load* 线程的 id 快照。

    返回 (id 集合, 线程对象列表)——列表持引用防 Thread 对象被 GC 后 id 复用
    造成误判；后续 _new_mcp_load_threads 用 id 差集圈定新线程。
    """
    threads = [
        t for t in threading.enumerate() if t.name.startswith("mcp-load")
    ]
    return {id(t) for t in threads}, threads


def _new_mcp_load_threads(seen: set) -> list:
    """快照后新出现的 mcp-load* 线程（本测试 load spawn 的 worker）。"""
    return [
        t
        for t in threading.enumerate()
        if t.name.startswith("mcp-load") and id(t) not in seen
    ]


@pytest.fixture(autouse=True)
def _clean_catalog_cache():
    """每测试前后清空模块级缓存（防跨测试污染，catalog_cache 同纪律）。"""
    mcps._clear_catalog_cache()
    yield
    mcps._clear_catalog_cache()


# ---- ① daemon 属性钉死 ----


def test_timed_out_worker_is_daemon(monkeypatch):
    """慢握手（delay 1.0s）+ startup_timeout_sec=0.2：超时跳过后 worker 仍存活但必须 daemon。

    #283 根因：非 daemon 池 worker 被 stdlib atexit（_python_exit）强制 join →
    worker 卡 IOCP 清理时进程永不退出。daemon 线程退出时由 OS 回收。
    """
    monkeypatch.setattr(
        mcps, "MultiServerMCPClient", _make_slow_client_factory({"slow": 1.0})
    )
    cfg = {"servers": {"slow": _remote("slow", startup_timeout_sec=0.2)}}
    seen, _ = _snapshot_mcp_load_threads()
    t0 = time.monotonic()
    tools = mcps.load_mcp_tools(cfg)
    wall = time.monotonic() - t0

    assert tools == []
    assert wall < 0.9, f"必须按超时预算跳过而非等满 delay，实测 {wall:.2f}s"
    workers = _new_mcp_load_threads(seen)
    assert workers, "delayed worker 应仍在运行（不强杀）"
    for t in workers:
        assert t.is_alive()
        assert t.daemon, (
            f"{t.name} 必须 daemon——非 daemon worker 会被 atexit join 导致退出挂死（#283）"
        )


# ---- ② 可退出代理断言 ----


def test_no_live_nondaemon_mcp_load_after_return(monkeypatch):
    """load 返回（成功+超时混合）后无存活非 daemon 的 mcp-load 线程 → 进程可退出。"""
    monkeypatch.setattr(
        mcps,
        "MultiServerMCPClient",
        _make_slow_client_factory({"slow": 0.8, "quick": 0.0}),
    )
    cfg = {
        "servers": {
            "slow": _remote("slow", startup_timeout_sec=0.2),
            "quick": _remote("quick"),
        },
    }
    seen, _ = _snapshot_mcp_load_threads()
    tools = mcps.load_mcp_tools(cfg)
    assert [t.name for t in tools] == ["quick_0"], "超时只跳过慢 server"

    stuck = [
        t for t in _new_mcp_load_threads(seen) if t.is_alive() and not t.daemon
    ]
    assert not stuck, f"存在存活非 daemon mcp-load 线程，atexit join 会挂住退出: {stuck}"
    # 有界 join 代理测量：任何存活 worker 的 join(timeout=0.1) 都不阻塞主线程
    for t in _new_mcp_load_threads(seen):
        if t.is_alive():
            t.join(timeout=0.1)


# ---- ③ 自生自灭：超时 worker 自然完成 ----


def test_timed_out_worker_finishes_on_its_own(monkeypatch):
    """超时 daemon worker 不被强杀：delay 结束后自然完成（只写内存槽位，无副作用）。"""
    delay = 0.6
    monkeypatch.setattr(
        mcps, "MultiServerMCPClient", _make_slow_client_factory({"slow": delay})
    )
    cfg = {"servers": {"slow": _remote("slow", startup_timeout_sec=0.15)}}
    seen, _ = _snapshot_mcp_load_threads()
    mcps.load_mcp_tools(cfg)  # 超时跳过

    workers = _new_mcp_load_threads(seen)
    assert len(workers) == 1
    t = workers[0]
    assert t.daemon
    t.join(timeout=delay + 2)  # 有界 join：即便异常卡住也不拖垮测试
    assert not t.is_alive(), "worker 应在 delay 结束后自然完成（自生自灭语义）"


# ---- ④ 全命中路径零线程 ----


def test_cache_hit_spawns_no_threads(monkeypatch):
    """#278 缓存全命中路径：零新建 mcp-load 线程（懒建线程契约保持，零握手）。"""
    counter: dict = {}
    monkeypatch.setattr(
        mcps,
        "MultiServerMCPClient",
        _make_slow_client_factory({"s": 0.0}, counter),
    )
    cfg = {"servers": {"s": _remote("s")}}
    mcps.load_mcp_tools(cfg)  # 首次 miss：1 线程 1 构造
    assert counter["instantiations"] == 1

    seen, _ = _snapshot_mcp_load_threads()
    tools2 = mcps.load_mcp_tools(cfg)  # 二次全命中
    assert [t.name for t in tools2] == ["s_0"]
    assert counter["instantiations"] == 1, "命中路径必须零握手"
    assert _new_mcp_load_threads(seen) == [], "全命中路径不得新建线程"
