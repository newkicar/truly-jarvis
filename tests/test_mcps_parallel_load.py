"""#275 load_mcp_tools 并行化 + per-server 启动超时（对标 codex-rs codex-mcp）。

钉住四条验收：
① 并行性——总耗时显著小于串行和（fake client 逐 server delay，墙钟断言）；
② 超时跳过——startup_timeout_sec 耗尽 → 跳过 + 警告，不挂住加载（有界墙钟）；
③ 命名契约——client 以 tool_name_prefix=True 构造（与注入侧/探测侧同口径）；
④ 单 server 失败不影响其余（隔离 + 跳过警告，#204 语义在并行路径下保持）。

fake client 全内存无网络/子进程；monkeypatch 风格对齐 tests/test_mcps.py 与
tests/test_mcp_failure_diagnostics.py。慢 server 的 worker 线程在超时跳过后续跑
至 delay 结束（无法强杀，src/mcps.py 已注记），delay 取小值保持测试进程有界。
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


def _make_client_factory(specs: dict, records: list | None = None,
                         concurrency: dict | None = None):
    """fake MultiServerMCPClient 工厂：specs = {server: {delay|raise|tools}}。

    - records：收集 (server_name, connections, kwargs)，断言构造契约；
    - concurrency：{"lock","active","peak"} 跨线程并发峰值追踪（断言真并行）。
    """

    class _FakeMCPClient:
        def __init__(self, servers: dict, **kwargs) -> None:
            self._name = next(iter(servers))
            self._spec = specs.get(self._name, {})
            if records is not None:
                records.append((self._name, dict(servers), dict(kwargs)))

        async def get_tools(self, server_name: str | None = None) -> list:
            assert server_name == self._name
            if concurrency is not None:
                # 协程体内计数 = worker 线程真实执行并发（构造在主线程，不算）
                with concurrency["lock"]:
                    concurrency["active"] += 1
                    concurrency["peak"] = max(
                        concurrency["peak"], concurrency["active"]
                    )
            try:
                if self._spec.get("delay"):
                    await asyncio.sleep(self._spec["delay"])
                if self._spec.get("raise"):
                    raise RuntimeError(self._spec["raise"])
                return [
                    _FakeTool(f"{self._name}_{t}")
                    for t in self._spec.get("tools", ["tool"])
                ]
            finally:
                if concurrency is not None:
                    with concurrency["lock"]:
                        concurrency["active"] -= 1

    return _FakeMCPClient


def _remote(name: str, **extra) -> dict:
    cfg = {"type": "remote", "url": f"http://{name}.local"}
    cfg.update(extra)
    return cfg


@pytest.fixture()
def fake_clients(monkeypatch):
    """默认空 specs 的 fake client 类注入（各测试自行重建带 specs 的工厂）。"""
    monkeypatch.setattr(mcps, "MultiServerMCPClient", _make_client_factory({}))


# ---- ① 并行性 ----


def test_parallel_load_faster_than_serial(monkeypatch):
    """6 server × 0.4s：串行 ≥ 2.4s，全并行 ≈ 0.4s → 墙钟断言 + 并发峰值 ≥ 2。"""
    specs = {f"s{i}": {"delay": 0.4, "tools": [f"t{i}"]} for i in range(6)}
    conc = {"lock": threading.Lock(), "active": 0, "peak": 0}
    monkeypatch.setattr(
        mcps, "MultiServerMCPClient", _make_client_factory(specs, concurrency=conc)
    )
    servers = {f"s{i}": _remote(f"s{i}") for i in range(6)}
    t0 = time.monotonic()
    tools = mcps.load_mcp_tools({"servers": servers})
    wall = time.monotonic() - t0

    assert len(tools) == 6
    assert conc["peak"] >= 2, "握手必须真并行（峰值并发 ≥ 2）"
    assert wall < 1.5, f"全并行应 ≈0.4s，实测 {wall:.2f}s（串行需 ≥2.4s）"


def test_results_collected_in_server_order(monkeypatch):
    """结果按 server 配置序收集（输出/工具列表顺序确定，不随完成顺序漂移）。"""
    specs = {
        "slow": {"delay": 0.3, "tools": ["a"]},
        "fast": {"delay": 0.0, "tools": ["b"]},
        "mid": {"delay": 0.1, "tools": ["c"]},
    }
    monkeypatch.setattr(mcps, "MultiServerMCPClient", _make_client_factory(specs))
    cfg = {
        "servers": {
            "slow": _remote("slow"),
            "fast": _remote("fast"),
            "mid": _remote("mid"),
        }
    }
    tools = mcps.load_mcp_tools(cfg)
    assert [t.name for t in tools] == ["slow_a", "fast_b", "mid_c"]


# ---- ② per-server 超时 ----


def test_timeout_skips_server_with_warning(monkeypatch, capsys):
    """慢 server（delay 1.5s）+ startup_timeout_sec=0.3 → 跳过 + 警告，不挂住。"""
    specs = {
        "slow": {"delay": 1.5},
        "ok1": {"delay": 0.05, "tools": ["x"]},
        "ok2": {"delay": 0.05, "tools": ["y"]},
    }
    monkeypatch.setattr(mcps, "MultiServerMCPClient", _make_client_factory(specs))
    cfg = {
        "servers": {
            "slow": _remote("slow", startup_timeout_sec=0.3),
            "ok1": _remote("ok1"),
            "ok2": _remote("ok2"),
        }
    }
    t0 = time.monotonic()
    tools = mcps.load_mcp_tools(cfg)
    wall = time.monotonic() - t0

    assert [t.name for t in tools] == ["ok1_x", "ok2_y"], "超时只跳过慢 server"
    assert wall < 1.2, f"超时跳过必须有界（≈0.3s+余量），实测 {wall:.2f}s"
    out = capsys.readouterr().out
    assert "跳过 server 'slow'" in out
    assert "启动超时" in out
    assert "startup_timeout_sec" in out, "警告须给可操作建议（调整超时/查连通性）"


def test_all_timeouts_return_empty_bounded(monkeypatch, capsys):
    """全部 server 超时 → 空列表 + 逐个跳过警告，墙钟有界（不挂住启动）。"""
    specs = {f"slow{i}": {"delay": 2.0} for i in range(3)}
    monkeypatch.setattr(mcps, "MultiServerMCPClient", _make_client_factory(specs))
    cfg = {
        "servers": {
            f"slow{i}": _remote(f"slow{i}", startup_timeout_sec=0.3) for i in range(3)
        }
    }
    t0 = time.monotonic()
    tools = mcps.load_mcp_tools(cfg)
    wall = time.monotonic() - t0

    assert tools == []
    assert wall < 1.5, f"全超时路径必须有界，实测 {wall:.2f}s"
    out = capsys.readouterr().out
    for i in range(3):
        assert f"跳过 server 'slow{i}'" in out


def test_startup_timeout_default_and_fallback():
    """缺省 15s；server 级覆盖生效；非数字/≤0/None 回落缺省（不炸加载）。"""
    assert mcps._server_startup_timeout({}) == mcps._MCP_LOAD_DEFAULT_TIMEOUT == 15.0
    assert mcps._server_startup_timeout({"startup_timeout_sec": 30}) == 30.0
    assert mcps._server_startup_timeout({"startup_timeout_sec": "20"}) == 20.0
    assert mcps._server_startup_timeout({"startup_timeout_sec": "abc"}) == 15.0
    assert mcps._server_startup_timeout({"startup_timeout_sec": -1}) == 15.0
    assert mcps._server_startup_timeout({"startup_timeout_sec": None}) == 15.0


# ---- ③ 命名契约 ----


def test_client_constructed_with_tool_name_prefix(monkeypatch):
    """每 server 独立 client：tool_name_prefix=True + handle_tool_errors=True +
    连接表只含本 server（与 probe_mcp_servers / 注入侧同口径，#275 契约不变）。"""
    records: list = []
    monkeypatch.setattr(
        mcps,
        "MultiServerMCPClient",
        _make_client_factory({"git": {"tools": ["get_file"]}}, records),
    )
    tools = mcps.load_mcp_tools(
        {"servers": {"git": {"type": "local", "command": ["git-mcp"]}}}
    )
    assert [t.name for t in tools] == ["git_get_file"]
    assert len(records) == 1
    name, conn, kwargs = records[0]
    assert name == "git"
    assert list(conn) == ["git"], "每 client 只挂一个 server（失败隔离粒度）"
    assert conn["git"]["transport"] == "stdio"
    assert kwargs["tool_name_prefix"] is True
    assert kwargs["handle_tool_errors"] is True


# ---- ④ 单 server 失败隔离 ----


def test_single_failure_does_not_affect_others(monkeypatch, capsys):
    """一个 server 握手抛错 → 跳过 + 类别警告，其余正常加载（并行路径隔离）。"""
    specs = {
        "bad": {"raise": "connection refused"},
        "good1": {"delay": 0.05, "tools": ["a"]},
        "good2": {"tools": ["b"]},
    }
    monkeypatch.setattr(mcps, "MultiServerMCPClient", _make_client_factory(specs))
    cfg = {
        "servers": {
            "bad": _remote("bad"),
            "good1": _remote("good1"),
            "good2": _remote("good2"),
        }
    }
    tools = mcps.load_mcp_tools(cfg)
    assert [t.name for t in tools] == ["good1_a", "good2_b"]
    out = capsys.readouterr().out
    assert "跳过 server 'bad'" in out
    assert "已加载 server 'good1'" in out


def test_config_error_skipped_without_handshake(monkeypatch, capsys):
    """未知 type（配置错）→ 主线程段即跳过，不产生握手 I/O，其余 server 不受影响。"""
    records: list = []
    specs = {"good": {"tools": ["a"]}}
    monkeypatch.setattr(
        mcps, "MultiServerMCPClient", _make_client_factory(specs, records)
    )
    cfg = {
        "servers": {
            "bad": {"type": "carrier-pigeon"},
            "good": _remote("good"),
        }
    }
    tools = mcps.load_mcp_tools(cfg)
    assert [t.name for t in tools] == ["good_a"]
    assert [r[0] for r in records] == ["good"], "配置错 server 不得构造 client"
    out = capsys.readouterr().out
    assert "跳过 server 'bad'" in out
    assert "配置错误" in out


# ---- 回归守护：空配置/全禁用静默（并行化不得引入噪音）----


def test_no_servers_stays_silent(monkeypatch, capsys, fake_clients):
    for cfg in ({}, None, {"servers": {}}, {"servers": {"a": {"enabled": False}}}):
        assert mcps.load_mcp_tools(cfg) == []
    assert capsys.readouterr().out == ""
