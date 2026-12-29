"""MCP 工具加载测试。

Seam: src.mcps 的公开接口 load_mcp_tools / _parse_server_config / _enabled_servers。
mock MultiServerMCPClient 避免真实连接，验证配置解析、enabled 过滤、失败跳过。
"""
import asyncio
import inspect
import logging
import sys
import threading
import time
import typing
from pathlib import Path

import pytest
from langchain_core.tools import StructuredTool

from src.mcps import (
    _enabled_servers,
    _parse_server_config,
    load_mcp_tools,
    probe_mcp_servers,
)


class TestParseServerConfig:
    def test_local_with_list_command(self):
        conn = _parse_server_config({"type": "local", "command": ["uvx", "mcp-server-git"]})
        assert conn["transport"] == "stdio"
        assert conn["command"] == "uvx"
        assert conn["args"] == ["mcp-server-git"]

    def test_local_with_string_command(self):
        conn = _parse_server_config({"type": "local", "command": "python"})
        assert conn["transport"] == "stdio"
        assert conn["command"] == "python"
        assert conn["args"] == []

    def test_local_defaults_type(self):
        conn = _parse_server_config({"command": ["python", "server.py"]})
        assert conn["transport"] == "stdio"

    def test_local_with_env(self):
        conn = _parse_server_config(
            {"type": "local", "command": ["node", "server.js"], "env": {"KEY": "VAL"}}
        )
        assert conn.get("env") == {"KEY": "VAL"}

    def test_remote(self):
        conn = _parse_server_config({"type": "remote", "url": "http://localhost:8000/mcp"})
        assert conn["transport"] == "streamable_http"
        assert conn["url"] == "http://localhost:8000/mcp"

    def test_remote_missing_url_raises_valueerror(self):
        # #288：缺 url 是配置错误（ValueError → 「配置错误」类），
        # 不再 KeyError 漏进 remote 失败分支被误报「连接失败」
        with pytest.raises(ValueError, match="url"):
            _parse_server_config({"type": "remote"})

    def test_remote_empty_url_raises_valueerror(self):
        with pytest.raises(ValueError, match="url"):
            _parse_server_config({"type": "remote", "url": ""})

    def test_remote_whitespace_url_raises_valueerror(self):
        with pytest.raises(ValueError, match="url"):
            _parse_server_config({"type": "remote", "url": "   "})

    def test_unknown_type_raises(self):
        with pytest.raises(ValueError):
            _parse_server_config({"type": "nope", "url": "x"})

    def test_empty_string_command_falls_back_to_python(self):
        # #289：command: "" 此前被包成 [""]（truthy）→ cmd[0]="" 透传（subprocess 必败）；
        # 应与缺省/空 list 同等对待，回落缺省 "python"
        conn = _parse_server_config({"type": "local", "command": ""})
        assert conn["command"] == "python"
        assert conn["args"] == []

    def test_whitespace_command_elements_filtered(self):
        # #289：空白元素被过滤，首个非空白元素成为命令
        conn = _parse_server_config(
            {"type": "local", "command": ["", "  ", "server.py", "a"]}
        )
        assert conn["command"] == "server.py"
        assert conn["args"] == ["a"]

    def test_all_blank_command_falls_back_with_warning(self, caplog):
        # #289：全空白 list → 回落缺省 + 显式告警指路（报错指向真因）
        with caplog.at_level(logging.WARNING):
            conn = _parse_server_config({"type": "local", "command": ["", "  "]})
        assert conn["command"] == "python"
        assert conn["args"] == []
        assert any("command" in rec.getMessage() for rec in caplog.records)

    def test_missing_command_falls_back_silently(self, caplog):
        # #289：command 键整体缺失 = 合法缺省，保持既有静默回落（不新增告警噪音）
        with caplog.at_level(logging.WARNING):
            conn = _parse_server_config({"type": "local"})
        assert conn["command"] == "python"
        assert conn["args"] == []
        assert caplog.records == []


class TestEnabledServers:
    def test_filters_disabled(self):
        servers = _enabled_servers(
            {
                "servers": {
                    "a": {"type": "local", "command": ["x"], "enabled": True},
                    "b": {"type": "local", "command": ["x"], "enabled": False},
                    "c": {"type": "local", "command": ["x"]},
                }
            }
        )
        assert set(servers.keys()) == {"a", "c"}

    def test_empty_config(self):
        assert _enabled_servers({}) == {}
        assert _enabled_servers(None) == {}  # type: ignore[arg-type]

    def test_non_dict_servers(self):
        assert _enabled_servers({"servers": []}) == {}


class TestLoadMcpTools:
    def test_no_servers_returns_empty(self):
        assert load_mcp_tools({}) == []
        assert load_mcp_tools({"servers": {}}) == []

    def test_failed_server_skipped_with_warning(self, monkeypatch, capsys):
        """单个 server 连接失败 → 跳过并警告，不抛错。"""
        import src.mcps as mcps_mod

        captured = []

        def fake_get_tools(self, server_name=None):
            name = list(self.connections.keys())[0]
            captured.append(name)
            if name == "broken":
                raise RuntimeError("connection refused")
            return ["tool_ok"]

        monkeypatch.setattr(mcps_mod.MultiServerMCPClient, "get_tools", fake_get_tools)
        monkeypatch.setattr(mcps_mod.asyncio, "run", lambda coro: coro)

        config = {
            "servers": {
                "broken": {"type": "local", "command": ["python", "s.py"]},
                "good": {"type": "local", "command": ["python", "s.py"]},
            }
        }
        tools = load_mcp_tools(config)
        assert tools == ["tool_ok"]
        assert captured == ["broken", "good"]
        err = capsys.readouterr().out
        assert "跳过 server 'broken'" in err

    def test_all_disabled_returns_empty(self, monkeypatch):
        config = {"servers": {"a": {"type": "local", "command": ["x"], "enabled": False}}}
        assert load_mcp_tools(config) == []

# ---- #141：逐 server 连通性探测（probe_mcp_servers 内核；fake client 注入）----


class _FakeTool:
    def __init__(self, name):
        self.name = name


def _fake_client_factory(specs, records=None, concurrency=None):
    """fake client 工厂：get_tools 为协程；specs = {name: {tools | raise | delay}}。

    - records：收集 (server_name, 传给工厂的 connection, 工厂 kwargs)，断言构造参数；
    - concurrency：{"lock","active","peak"} 跨线程并发峰值追踪（断言池上限 ≤ 4）。
    """

    def factory(connections, **kwargs):
        name = next(iter(connections))
        if records is not None:
            records.append((name, dict(connections), dict(kwargs)))
        spec = specs.get(name, {})
        if concurrency is not None:
            with concurrency["lock"]:
                concurrency["active"] += 1
                concurrency["peak"] = max(concurrency["peak"], concurrency["active"])

        class _Client:
            async def get_tools(self, server_name=None):
                assert server_name == name
                if spec.get("delay"):
                    await asyncio.sleep(spec["delay"])
                if spec.get("raise"):
                    raise RuntimeError(spec["raise"])
                if concurrency is not None:
                    with concurrency["lock"]:
                        concurrency["active"] -= 1
                return [_FakeTool(t) for t in spec.get("tools", [])]

        return _Client()

    return factory


class TestProbeMcpServers:
    """#141 探测内核：四态 / 单 server 隔离 / 并发 ≤ 4 / 形状守卫。"""

    def test_probe_ok_returns_prefixed_tool_names(self):
        """local stdio 握手成功 → ok + 工具名（与注入侧同口径，带 server 前缀）。"""
        records = []
        factory = _fake_client_factory(
            {"git": {"tools": ["git_get_file", "git_list"]}}, records
        )
        res = probe_mcp_servers(
            {"servers": {"git": {"type": "local", "command": ["git-mcp"]}}},
            client_factory=factory,
        )
        assert res["git"].status == "ok"
        assert res["git"].tool_names == ["git_get_file", "git_list"]
        assert res["git"].error == ""
        assert len(records) == 1
        name, conn, kwargs = records[0]
        assert name == "git"
        assert conn["git"]["transport"] == "stdio"
        assert kwargs["tool_name_prefix"] is True
        assert kwargs["handle_tool_errors"] is True

    def test_probe_error_isolated(self):
        """单 server 握手失败 → error 态（错误首句可读），不影响调用方。"""
        factory = _fake_client_factory({"git": {"raise": "connection refused"}})
        res = probe_mcp_servers(
            {"servers": {"git": {"type": "remote", "url": "http://x"}}},
            client_factory=factory,
        )
        assert res["git"].status == "error"
        assert "connection refused" in res["git"].error

    def test_probe_timeout_bounded(self):
        """逐 server 超时：慢 server 不挂住调用方（wall < timeout + 余量）。"""
        factory = _fake_client_factory({"git": {"delay": 1.0}})
        t0 = time.monotonic()
        res = probe_mcp_servers(
            {"servers": {"git": {"type": "remote", "url": "http://x"}}},
            timeout=0.2,
            client_factory=factory,
        )
        wall = time.monotonic() - t0
        assert res["git"].status == "timeout"
        assert "超时" in res["git"].error
        assert wall < 0.9

    def test_probe_disabled_no_io(self):
        """enabled: false → disabled 态，不产生任何 I/O（工厂未被调用）。"""
        records = []
        factory = _fake_client_factory({"git": {"tools": ["x"]}}, records)
        res = probe_mcp_servers(
            {
                "servers": {
                    "git": {"type": "local", "command": ["git-mcp"], "enabled": False}
                }
            },
            client_factory=factory,
        )
        assert res["git"].status == "disabled"
        assert res["git"].tool_names == []
        assert records == []

    def test_probe_bad_config_is_error(self):
        """未知 type → error 态（错误文案含原始信息）；非 dict server 段 → 无效配置。"""
        factory = _fake_client_factory({})
        res = probe_mcp_servers(
            {"servers": {"bad": {"type": "carrier-pigeon"}}},
            client_factory=factory,
        )
        assert res["bad"].status == "error"
        assert "carrier-pigeon" in res["bad"].error
        res2 = probe_mcp_servers({"servers": {"x": 1}})
        assert res2["x"].status == "error"
        assert "dict" in res2["x"].error

    def test_probe_concurrency_capped(self):
        """6 个 server 并行：并发 ≤ 4（线程池上限），全部成功，快于串行。"""
        specs = {f"s{i}": {"delay": 0.2, "tools": [f"s{i}_tool"]} for i in range(6)}
        conc = {"lock": threading.Lock(), "active": 0, "peak": 0}
        factory = _fake_client_factory(specs, concurrency=conc)
        servers = {
            f"s{i}": {"type": "remote", "url": f"http://s{i}.local"} for i in range(6)
        }
        t0 = time.monotonic()
        res = probe_mcp_servers({"servers": servers}, client_factory=factory)
        wall = time.monotonic() - t0
        assert all(r.status == "ok" for r in res.values())
        assert conc["peak"] <= 4
        assert wall < 1.0  # 串行 ≥ 1.2s；4 并行 ≈ 0.4s

    def test_probe_shape_guards(self):
        """形状守卫：无 servers / None / 平铺段 / 非 dict servers → {}；非 dict 条目 → error 行。"""
        assert probe_mcp_servers({}) == {}
        assert probe_mcp_servers({"servers": {}}) == {}
        assert probe_mcp_servers(None) == {}
        assert probe_mcp_servers({"git": {"type": "local", "command": ["x"]}}) == {}
        assert probe_mcp_servers({"servers": "nope"}) == {}
        res = probe_mcp_servers({"servers": {"x": 1}})
        assert res["x"].status == "error"

# ---- #164：async-only MCP 工具自动补同步桥 func（src/mcps.py _with_sync_bridge）----

_ECHO_ARGS_SCHEMA = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
}


def _block_text(content: object) -> str:
    """StructuredTool 返回 str 原样；list 内容逐块取 text（dict / 对象两种块形态）。"""
    if isinstance(content, str):
        return content
    parts = []
    for block in content:
        if isinstance(block, dict):
            parts.append(block.get("text", ""))
        else:
            parts.append(getattr(block, "text", ""))
    return " ".join(parts)


def _async_only_echo_tool() -> StructuredTool:
    """构造 async-only（无 func）的 echo 工具，模拟 langchain-mcp-adapters 的产物。"""
    async def echo(text: str) -> str:
        return f"echo: {text}"

    return StructuredTool(
        name="echo",
        description="测试 echo 夹具",
        args_schema=_ECHO_ARGS_SCHEMA,
        coroutine=echo,
    )


class _SpyExecutor:
    """线程池 spy：记录 submit 次数并委托真池执行（running-loop 回落路径测试用）。"""

    def __init__(self, real):
        self.submitted = []
        self.real = real

    def submit(self, fn, *args, **kwargs):
        self.submitted.append((fn, args))
        return self.real.submit(fn, *args, **kwargs)


class TestSyncBridge:
    """#164：load_mcp_tools 对 async-only 工具自动补同步 func，同步 invoke 可用。"""

    def test_bridge_injected_for_async_only_tool(self):
        """核心修复：注入 func；coroutine 不变；同步 invoke 出结果；签名/注解可探测。"""
        from src.mcps import _with_sync_bridge

        tool = _async_only_echo_tool()
        assert tool.func is None
        bridged = _with_sync_bridge([tool])[0]
        assert bridged.func is not None
        assert bridged.coroutine is tool.coroutine
        assert _block_text(bridged.invoke({"text": "hi"})) == "echo: hi"
        hints = typing.get_type_hints(bridged.func)
        assert hints["text"] is str
        assert hints["return"] is str
        assert "text" in str(inspect.signature(bridged.func))

    def test_tool_with_sync_func_passes_through(self):
        """已有 func 的工具原样保留（不二次包装）。"""
        from src.mcps import _with_sync_bridge

        tool = _async_only_echo_tool()
        patched = tool.model_copy(update={"func": lambda text: "sync"})
        assert _with_sync_bridge([patched])[0] is patched

    def test_non_tool_entries_pass_through(self):
        """容错路径：字符串条目原样保留（既有 fake 容错测试语义不变，回归守护）。"""
        from src.mcps import _with_sync_bridge

        loaded = ["tool_ok", _async_only_echo_tool()]
        out = _with_sync_bridge(loaded)
        assert out[0] == "tool_ok"
        assert out[1].func is not None
        assert out[1].coroutine is loaded[1].coroutine

    def test_running_loop_falls_back_to_executor(self, monkeypatch):
        """调用线程有 running loop → 提交专用线程池（新 loop 跑 coroutine）。"""
        import src.mcps as mcps_mod
        from src.mcps import _MCP_SYNC_BRIDGE_EXECUTOR, _with_sync_bridge

        real = _MCP_SYNC_BRIDGE_EXECUTOR
        spy = _SpyExecutor(real)
        monkeypatch.setattr(mcps_mod, "_MCP_SYNC_BRIDGE_EXECUTOR", spy)
        bridged = _with_sync_bridge([_async_only_echo_tool()])[0]

        async def _runner():
            return _block_text(bridged.invoke({"text": "loop"}))

        assert asyncio.run(_runner()) == "echo: loop"
        assert len(spy.submitted) == 1

    def test_load_mcp_tools_entry_bridges(self, monkeypatch):
        """load_mcp_tools 入口自动补桥：加载出的工具同步 invoke 可用。"""
        import src.mcps as mcps_mod

        async def fake_get_tools(self, server_name=None):
            return [_async_only_echo_tool()]

        monkeypatch.setattr(mcps_mod.MultiServerMCPClient, "get_tools", fake_get_tools)
        cfg = {"servers": {"echo": {"type": "local", "command": ["python"]}}}
        tools = load_mcp_tools(cfg)
        assert len(tools) == 1
        assert tools[0].func is not None
        assert _block_text(tools[0].invoke({"text": "via load"})) == "echo: via load"

    def test_e2e_real_stdio_server(self):
        """真实 stdio e2e：FastMCP echo 子进程，同步 invoke 与 ainvoke 结果一致。

        本机沙箱 spawn 失败时 skip（CI ubuntu 真跑）。
        """
        cfg = {
            "servers": {
                "echo": {
                    "type": "local",
                    "command": [
                        sys.executable,
                        str(Path(__file__).parent / "fixtures" / "mcp_echo_server.py"),
                    ],
                }
            }
        }
        tools = load_mcp_tools(cfg)
        echo_tool = next((t for t in tools if t.name == "echo_echo"), None)
        if echo_tool is None:
            pytest.skip("真实 stdio MCP server spawn 失败（沙箱环境），e2e 由 CI 执行")
        assert _block_text(echo_tool.invoke({"text": "sync"})) == "echo: sync"
        async_out = _block_text(asyncio.run(echo_tool.ainvoke({"text": "async"})))
        assert async_out == "echo: async"
