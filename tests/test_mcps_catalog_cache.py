"""#278 工具目录缓存：切项目/重进复用，免重新握手（对标 codex tool_catalog_cache.rs）。

钉住验收口径：
① 命中复用——同配置二次加载零握手（client 构造计数不增）、工具列表按配置序；
② 配置变更失效——url/command 等参与哈希的键变化 → 自动 miss 重载；
   enabled/startup_timeout_sec 剔除键变化 → 仍命中（不影响目录内容）；
③ 只缓存成功——握手失败不入缓存，下次加载重试；成功后才命中；
④ 并发安全——Barrier 同步多线程同时 load，结果一致、无异常、缓存收敛；
⑤ hermetic——client 类变化视为 miss（测试 fake 注入隔离）；_clear_catalog_cache
   测试缝生效；返回的列表是浅拷贝（调用方变更不污染缓存）；
⑥ 与预算守卫正交——缓存命中时 guard_mcp_tool_budget 照常执行（守卫在调用方侧）。

fake client 工厂记录构造次数（miss 握手计数）；缓存为模块级进程内 dict（无 TTL），
autouse fixture 每测试前后清空防跨测试污染。
"""
from __future__ import annotations

import threading

import pytest

from src import mcps


class _FakeCatalogTool:
    """缓存测试用 fake 工具：无 func/coroutine → _with_sync_bridge 原样透传。"""

    def __init__(self, name: str, description: str) -> None:
        self.name = name
        self.description = description


def _catalog_client_factory(
    specs: dict, counter: dict, fail_once: set | None = None
):
    """fake MultiServerMCPClient 工厂。

    specs: {server: [工具描述, ...]}（工具名 = f"{server}_{i}"）；
    counter: {"instantiations": N} 记录 client 构造次数（= miss 握手次数，
    构造发生在 _prepare_server_handshake，缓存命中不构造）；
    fail_once: 集合内 server 的首次 get_tools 抛错（失败不缓存验证用）。
    """

    class _FakeMCPClient:
        def __init__(self, servers: dict, **kwargs) -> None:
            counter["instantiations"] = counter.get("instantiations", 0) + 1
            self._name = next(iter(servers))

        async def get_tools(self, server_name: str | None = None) -> list:
            assert server_name == self._name
            if fail_once is not None and self._name in fail_once:
                fail_once.discard(self._name)  # 只失败首次
                raise RuntimeError("模拟握手失败")
            descs = specs.get(self._name, [])
            return [
                _FakeCatalogTool(f"{self._name}_{i}", d)
                for i, d in enumerate(descs)
            ]

    return _FakeMCPClient


def _remote(name: str) -> dict:
    return {"type": "remote", "url": f"http://{name}.local"}


@pytest.fixture(autouse=True)
def _clean_catalog_cache():
    """每测试前后清空模块级缓存——缓存进程内无 TTL，防跨测试污染。"""
    mcps._clear_catalog_cache()
    yield
    mcps._clear_catalog_cache()


# ---- ① 命中复用 ----


def test_hit_reuses_tools_without_handshake(monkeypatch, capsys):
    """同配置二次加载：client 零构造（零握手）、工具一致、按配置序、命中有标记。"""
    specs = {"s1": ["t1"], "s2": ["t2"]}
    counter: dict = {}
    cfg = {"servers": {"s1": _remote("s1"), "s2": _remote("s2")}}
    monkeypatch.setattr(mcps, "MultiServerMCPClient", _catalog_client_factory(specs, counter))
    tools1 = mcps.load_mcp_tools(cfg)
    assert [t.name for t in tools1] == ["s1_0", "s2_0"]
    assert counter["instantiations"] == 2
    capsys.readouterr()  # 清首次加载输出
    tools2 = mcps.load_mcp_tools(cfg)
    assert [t.name for t in tools2] == ["s1_0", "s2_0"]
    assert counter["instantiations"] == 2, "命中路径必须零 client 构造（零握手）"
    assert "目录缓存命中" in capsys.readouterr().out


def test_hit_returns_fresh_list_container(monkeypatch):
    """命中返回浅拷贝：调用方对返回列表的变更不污染缓存。"""
    specs = {"s1": ["t1"]}
    counter: dict = {}
    cfg = {"servers": {"s1": _remote("s1")}}
    monkeypatch.setattr(mcps, "MultiServerMCPClient", _catalog_client_factory(specs, counter))
    tools1 = mcps.load_mcp_tools(cfg)
    tools1.append("污染项")
    tools2 = mcps.load_mcp_tools(cfg)
    assert "污染项" not in tools2, "缓存不得被调用方的列表变更污染"
    assert len(tools2) == 1
    assert counter["instantiations"] == 1


# ---- ② 配置变更失效 / 剔除键不失效 ----


def test_miss_on_config_change_and_old_key_kept(monkeypatch):
    """url 变化 → 新 key → miss 重载；旧 key 仍保留（无淘汰，切回旧配置仍命中）。"""
    specs = {"s": ["t"]}
    counter: dict = {}
    cfg_url1 = {"servers": {"s": {"type": "remote", "url": "http://s1.local"}}}
    cfg_url2 = {"servers": {"s": {"type": "remote", "url": "http://s2.local"}}}
    monkeypatch.setattr(mcps, "MultiServerMCPClient", _catalog_client_factory(specs, counter))
    mcps.load_mcp_tools(cfg_url1)
    assert counter["instantiations"] == 1
    mcps.load_mcp_tools(cfg_url2)
    assert counter["instantiations"] == 2, "配置变化必须 miss 重载"
    mcps.load_mcp_tools(cfg_url2)
    assert counter["instantiations"] == 2, "同配置应命中"
    mcps.load_mcp_tools(cfg_url1)
    assert counter["instantiations"] == 2, "旧配置的缓存条目保留（无 TTL/淘汰）"


def test_startup_timeout_change_still_hits(monkeypatch):
    """startup_timeout_sec 是剔除键：只影响等待预算、不影响目录内容 → 仍命中。"""
    specs = {"s": ["t"]}
    counter: dict = {}
    cfg_a = {"servers": {"s": {**_remote("s"), "startup_timeout_sec": 15}}}
    cfg_b = {"servers": {"s": {**_remote("s"), "startup_timeout_sec": 30}}}
    monkeypatch.setattr(mcps, "MultiServerMCPClient", _catalog_client_factory(specs, counter))
    mcps.load_mcp_tools(cfg_a)
    mcps.load_mcp_tools(cfg_b)
    assert counter["instantiations"] == 1, "startup_timeout_sec 不参与缓存键"


def test_enabled_false_server_skipped(monkeypatch):
    """enabled=false 的 server 被 _enabled_servers 过滤：不加载、不入缓存。"""
    specs = {"s1": ["t"]}
    counter: dict = {}
    cfg = {
        "servers": {
            "s1": _remote("s1"),
            "s2": {**_remote("s2"), "enabled": False},
        }
    }
    monkeypatch.setattr(mcps, "MultiServerMCPClient", _catalog_client_factory(specs, counter))
    tools = mcps.load_mcp_tools(cfg)
    assert [t.name for t in tools] == ["s1_0"]
    assert counter["instantiations"] == 1


# ---- ③ 只缓存成功加载 ----


def test_failure_not_cached_retried_next_load(monkeypatch):
    """首次握手失败 → 不缓存；下次加载重试（再次构造）；成功后才命中。"""
    specs = {"s1": ["t"], "s2": ["t"]}
    counter: dict = {}
    fail_once = {"s1"}
    cfg = {"servers": {"s1": _remote("s1"), "s2": _remote("s2")}}
    monkeypatch.setattr(mcps, "MultiServerMCPClient", _catalog_client_factory(specs, counter, fail_once))
    tools1 = mcps.load_mcp_tools(cfg)
    assert [t.name for t in tools1] == ["s2_0"], "失败 server 被跳过"
    assert counter["instantiations"] == 2
    tools2 = mcps.load_mcp_tools(cfg)
    assert counter["instantiations"] == 3, "失败未入缓存 → s1 下次加载重试握手（s2 已命中）"
    assert [t.name for t in tools2] == ["s1_0", "s2_0"]
    tools3 = mcps.load_mcp_tools(cfg)
    assert counter["instantiations"] == 3, "成功后两个 server 均命中"
    assert [t.name for t in tools3] == ["s1_0", "s2_0"]


# ---- ④ 顺序保持（命中 + miss 混合）----


def test_order_preserved_mixed_hit_miss(monkeypatch):
    """部分命中 + 部分 miss：输出仍按 server 配置序（既有顺序契约不回归）。"""
    specs = {"a": ["t"], "b": ["t"], "c": ["t"], "d": ["t"]}
    counter: dict = {}
    cfg_abc = {"servers": {n: _remote(n) for n in ("a", "b", "c")}}
    cfg_abcd = {"servers": {n: _remote(n) for n in ("a", "b", "c", "d")}}
    monkeypatch.setattr(mcps, "MultiServerMCPClient", _catalog_client_factory(specs, counter))
    mcps.load_mcp_tools(cfg_abc)
    assert counter["instantiations"] == 3
    tools = mcps.load_mcp_tools(cfg_abcd)
    assert [t.name for t in tools] == ["a_0", "b_0", "c_0", "d_0"]
    assert counter["instantiations"] == 4, "仅新 server d 握手，a/b/c 命中"


# ---- ⑤ hermetic：client 类隔离 + 清缓存缝 ----


def test_client_class_change_forces_miss(monkeypatch):
    """同配置但 client 类不同 → miss（测试 fake 注入 hermetic；不同实现可产不同工具）。"""
    specs = {"s": ["t"]}
    counter1: dict = {}
    counter2: dict = {}
    cfg = {"servers": {"s": _remote("s")}}
    f1 = _catalog_client_factory(specs, counter1)
    f2 = _catalog_client_factory(specs, counter2)
    monkeypatch.setattr(mcps, "MultiServerMCPClient", f1)
    mcps.load_mcp_tools(cfg)
    monkeypatch.setattr(mcps, "MultiServerMCPClient", f2)
    mcps.load_mcp_tools(cfg)
    assert counter2["instantiations"] == 1, "client 类变化必须 miss"
    mcps.load_mcp_tools(cfg)
    assert counter2["instantiations"] == 1, "同类同配置命中"
    monkeypatch.setattr(mcps, "MultiServerMCPClient", f1)
    mcps.load_mcp_tools(cfg)
    assert counter1["instantiations"] == 2, "切回 f1 时条目已被 f2 覆盖 → miss"


def test_clear_catalog_cache_forces_reload(monkeypatch):
    """_clear_catalog_cache 测试缝：清空后同配置重新握手。"""
    specs = {"s": ["t"]}
    counter: dict = {}
    cfg = {"servers": {"s": _remote("s")}}
    monkeypatch.setattr(mcps, "MultiServerMCPClient", _catalog_client_factory(specs, counter))
    mcps.load_mcp_tools(cfg)
    mcps._clear_catalog_cache()
    mcps.load_mcp_tools(cfg)
    assert counter["instantiations"] == 2


# ---- ⑥ 与预算守卫正交 ----


def test_budget_guard_orthogonal_to_cache(monkeypatch):
    """缓存命中时 guard_mcp_tool_budget 照常执行（守卫在调用方侧，与缓存正交）。"""
    specs = {"rea": ["x" * 2000] * 5}
    counter: dict = {}
    cfg = {"servers": {"rea": _remote("rea")}}
    monkeypatch.setattr(mcps, "MultiServerMCPClient", _catalog_client_factory(specs, counter))
    tools1 = mcps.load_mcp_tools(cfg)
    w1 = mcps.guard_mcp_tool_budget(tools1, cfg, 100)  # 超限
    tools2 = mcps.load_mcp_tools(cfg)  # 命中
    w2 = mcps.guard_mcp_tool_budget(tools2, cfg, 100)  # 仍警告
    assert w1 is not None and w2 is not None
    assert counter["instantiations"] == 1, "第二次加载零握手"


# ---- 并发安全（Event/Barrier 确定性同步 + 有界 join，不用 sleep 盲等）----


def test_concurrent_loads_safe(monkeypatch):
    """4 线程 Barrier 同步同时 load：结果一致、无异常、join 后缓存收敛（后续加载命中）。"""
    specs = {"s1": ["a", "b"], "s2": ["c"]}
    counter: dict = {}
    cfg = {"servers": {"s1": _remote("s1"), "s2": _remote("s2")}}
    monkeypatch.setattr(mcps, "MultiServerMCPClient", _catalog_client_factory(specs, counter))
    barrier = threading.Barrier(4)
    results: list = []
    errors: list = []

    def worker():
        try:
            barrier.wait(timeout=10)
            tools = mcps.load_mcp_tools(cfg)
            results.append([t.name for t in tools])
        except Exception as exc:  # noqa: BLE001 —— 收集断言用
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in threads), "线程 join 超时"
    assert not errors, f"并发加载异常: {errors}"
    assert len(results) == 4
    expected = ["s1_0", "s1_1", "s2_0"]
    assert all(r == expected for r in results), f"并发结果不一致: {results}"
    # join 后缓存收敛：后续单线程加载必须命中（计数不增）
    before = counter["instantiations"]
    mcps.load_mcp_tools(cfg)
    assert counter["instantiations"] == before, "并发后缓存应收敛为可命中状态"
