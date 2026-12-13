"""MCP 工具加载。

从 javis.json 的 mcps.servers 读取 MCP server 配置（OpenCode 风格），
通过 langchain-mcp-adapters 加载为 LangChain BaseTool 列表，供主代理使用。

说明（langchain-mcp-adapters >= 0.3.2）：
- MultiServerMCPClient 不再支持 async context manager；
  工具内部每次调用时自动创建并销毁 session（stdio 子进程随开随关）。
- 因此这里只负责「启动时一次性加载工具」，不做长期生命周期管理；
  返回的工具列表可直接交给 create_deep_agent(tools=...) 注入主代理。

配置值支持 `${ENV_VAR}` 语法引用环境变量（jarvis.json → .env）。

同步桥（#164）：
- langchain-mcp-adapters >= 0.3.2 构造的工具为 async-only（只有 coroutine、无 func），
  同步 invoke 会抛 NotImplementedError；load_mcp_tools 自动补同步桥 func
  （_with_sync_bridge）：无 running loop 时 asyncio.run 直接执行，
  有 running loop 时回落专用线程池（_MCP_SYNC_BRIDGE_EXECUTOR）。
"""
import asyncio
import functools
import math
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Coroutine, cast

from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.sessions import Connection

try:
    from langchain_core.tools import BaseTool
except ImportError:  # pragma: no cover
    BaseTool = object  # type: ignore[assignment, misc]


def _interpolate_env(value: str) -> str:
    """将字符串中的 ${ENV_VAR} 替换为环境变量值；未定义则保留原样。"""
    def _replace(m: re.Match[str]) -> str:
        return os.environ.get(m.group(1), m.group(0))
    return re.sub(r"\$\{(\w+)\}", _replace, value)


def _interpolate_config(raw: dict) -> dict:
    """递归替换配置 dict 中所有字符串值的 ${ENV_VAR}。"""
    result = {}
    for k, v in raw.items():
        if isinstance(v, str):
            result[k] = _interpolate_env(v)
        elif isinstance(v, dict):
            result[k] = _interpolate_config(v)
        else:
            result[k] = v
    return result


def _parse_server_config(raw: dict) -> Connection:
    """把 OpenCode 风格 server 配置转成 langchain-mcp-adapters connection 格式。

    local → transport stdio（command 为命令名，args 为参数列表）
    remote → transport streamable_http（url）
    """
    server_type = raw.get("type", "local")
    if server_type == "local":
        cmd = raw.get("command", [])
        if isinstance(cmd, str):
            cmd = [cmd]
        conn: Connection = {  # type: ignore[typeddict-item]
            "transport": "stdio",
            "command": cmd[0] if cmd else "python",
            "args": list(cmd[1:]),
        }
        if raw.get("env"):
            conn["env"] = dict(raw["env"])
        if raw.get("cwd"):
            conn["cwd"] = raw["cwd"]
        return conn
    if server_type == "remote":
        conn = {"transport": "streamable_http", "url": raw["url"]}
        if raw.get("headers"):
            conn["headers"] = dict(raw["headers"])
        return cast(Connection, conn)
    raise ValueError(f"未知 MCP server type: {server_type!r}（支持 local/remote）")


def _enabled_servers(mcps_config: dict) -> dict[str, dict]:
    """筛选 mcps.servers 中 enabled 的 server，返回 {name: raw_cfg}。"""
    servers = (mcps_config or {}).get("servers", {})
    if not isinstance(servers, dict):
        return {}
    return {
        name: _interpolate_config(cfg)
        for name, cfg in servers.items()
        if isinstance(cfg, dict) and cfg.get("enabled", True)
    }


_MCP_SYNC_BRIDGE_EXECUTOR = ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="mcp-sync-bridge"
)


def _sync_call_bridge(coroutine: Callable[..., Coroutine[Any, Any, Any]]):
    """把 async-only 工具的 coroutine 包成同步可调用的 func（#164）。

    functools.wraps 复制原函数签名与注解，get_type_hints / inspect.signature
    对 func 仍可探测（langgraph ToolNode 校验路径）；
    调用线程无 running loop → asyncio.run 直接跑；
    有 running loop → 提交专用线程池，在池线程里建新 loop 执行。
    """
    @functools.wraps(coroutine)
    def _bridge(*args: Any, **kwargs: Any) -> Any:
        coro = coroutine(*args, **kwargs)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)
        return _MCP_SYNC_BRIDGE_EXECUTOR.submit(asyncio.run, coro).result()

    return _bridge


def _with_sync_bridge(loaded: list) -> list:
    """给 async-only（有 coroutine、无 func）工具补同步 func；其余原样。

    非 BaseTool 条目（如容错路径的字符串）原样保留，不破坏既有语义。
    """
    bridged = []
    for item in loaded:
        func = getattr(item, "func", None)
        coroutine = getattr(item, "coroutine", None)
        if func is not None or coroutine is None:
            bridged.append(item)
        else:
            bridged.append(
                item.model_copy(update={"func": _sync_call_bridge(coroutine)})
            )
    return bridged


def load_mcp_tools(mcps_config: dict) -> list:
    """同步加载所有启用的 MCP server 工具。

    单个 server 加载失败 → 跳过并打印警告，不影响其他 server。
    mcps_config 为 javis.json 的 mcps 段（OpenCode 风格 {"servers": {...}}）。
    async-only 工具自动补同步桥 func（_with_sync_bridge，#164）。
    无配置或全部失败时返回空列表。
    """
    servers = _enabled_servers(mcps_config)
    if not servers:
        return []

    tools: list = []
    for name, raw_cfg in servers.items():
        try:
            connection = _parse_server_config(raw_cfg)
            client = MultiServerMCPClient(
                {name: connection},
                tool_name_prefix=True,
                handle_tool_errors=True,
            )
            tools.extend(
                _with_sync_bridge(asyncio.run(client.get_tools(server_name=name)))
            )
            print(f"[MCP] 已加载 server '{name}'")
        except Exception as exc:  # noqa: BLE001
            print(f"[MCP] 跳过 server '{name}': {exc}")
    return tools


@dataclass
class ProbeResult:
    """单个 MCP server 的连通性探测结果（GUI「MCP 工具」菜单 5 态展示用，#141）。

    status ∈ ok | error | timeout | disabled；
    tool_names 与注入侧同口径（client 以 tool_name_prefix=True 构造，名称带 server 前缀）；
    error 为可读错误首句（ok/disabled 为空串）。
    """

    status: str
    tool_names: list[str] = field(default_factory=list)
    error: str = ""


def _default_probe_client(connections: dict, **kwargs):
    """缺省探测 client 工厂（= load_mcp_tools 同一构造参数；测试可注入 fake）。"""
    return MultiServerMCPClient(connections, **kwargs)


def _probe_one_server(name: str, raw_cfg: dict, factory, timeout: float) -> ProbeResult:
    """对单个 enabled server 做一次握手（initialize + tools/list）。

    单 server 失败/超时不影响其他 server（与 load_mcp_tools 容错语义一致）。
    """
    try:
        conn = _parse_server_config(_interpolate_config(raw_cfg))
    except Exception as exc:  # noqa: BLE001 —— 配置错同样记「不可用」态
        return ProbeResult("error", error=str(exc))
    client = factory({name: conn}, tool_name_prefix=True, handle_tool_errors=True)
    try:
        tools = asyncio.run(
            asyncio.wait_for(client.get_tools(server_name=name), timeout=timeout)
        )
    except TimeoutError:
        return ProbeResult("timeout", error=f"探测超时（{timeout:g}s）")
    except Exception as exc:  # noqa: BLE001
        return ProbeResult("error", error=str(exc))
    return ProbeResult("ok", tool_names=[tool.name for tool in tools])


def probe_mcp_servers(
    mcps_config: dict,
    timeout: float = 5.0,
    client_factory=None,
) -> dict[str, ProbeResult]:
    """逐 MCP server 探测连通性（纯内核，零 Qt 依赖；GUI 菜单后台线程调用，#141）。

    - enabled: false → 直接记 disabled，不产生任何 I/O；
    - 单 server 失败/超时不影响其他 server（与 load_mcp_tools 容错语义一致）；
    - 线程池并行（并发 ≤ 4）：stdio 探测 spawn 进程，逐 server 内层超时 + 外层总守卫，
      死掉的命令不会挂住调用方；
    - client_factory 可注入（测试用 fake MultiServerMCPClient）；缺省构造真实 client；
    - 探测与 load_mcp_tools 是独立路径：探测只回答「当前连通性」，不代表「已加载」。

    mcps_config = jarvis.json 的 mcps 段（OpenCode 风格 {"servers": {...}}）。
    """
    servers = (mcps_config or {}).get("servers", {})
    if not isinstance(servers, dict):
        return {}
    factory = client_factory or _default_probe_client
    results: dict[str, ProbeResult] = {}
    pending: list[tuple[str, dict]] = []
    for name, raw in servers.items():
        if not isinstance(raw, dict):
            results[name] = ProbeResult("error", error="无效配置（server 段须为 dict）")
            continue
        if not raw.get("enabled", True):
            results[name] = ProbeResult("disabled")
            continue
        pending.append((name, raw))
    if not pending:
        return results
    pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="mcp-probe")
    try:
        futures = {
            name: pool.submit(_probe_one_server, name, raw, factory, timeout)
            for name, raw in pending
        }
        # 外层总守卫：内层逐 server 超时 + 池上限 4 → 理论最坏 = 批数 × 单超时 + 余量
        deadline = time.monotonic() + timeout * math.ceil(len(pending) / 4) + 2.0
        for name, fut in futures.items():
            remaining = max(0.1, deadline - time.monotonic())
            try:
                results[name] = fut.result(timeout=remaining)
            except TimeoutError:
                results[name] = ProbeResult(
                    "timeout", error=f"探测超时（{timeout:g}s）"
                )
            except Exception as exc:  # noqa: BLE001
                results[name] = ProbeResult("error", error=str(exc))
    finally:
        # 死掉的 stdio worker 线程无法强杀；不 join，避免挂住调用方（GUI 主线程）
        pool.shutdown(wait=False)
    return results