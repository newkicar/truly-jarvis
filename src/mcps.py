"""MCP 工具加载。

从 javis.json 的 mcps.servers 读取 MCP server 配置（OpenCode 风格），
通过 langchain-mcp-adapters 加载为 LangChain BaseTool 列表，供主代理使用。

说明（langchain-mcp-adapters >= 0.3.2）：
- MultiServerMCPClient 不再支持 async context manager；
  工具内部每次调用时自动创建并销毁 session（stdio 子进程随开随关）。
- 因此这里只负责「启动时一次性加载工具」，不做长期生命周期管理；
  返回的工具列表可直接交给 create_deep_agent(tools=...) 注入主代理。

配置值支持 `${ENV_VAR}` 语法引用环境变量（jarvis.json → .env）：
查找顺序 os.environ 优先、项目/安装目录 .env 回落（#276，对齐 python-dotenv
load_dotenv(override=False) 默认语义：文件不覆盖已存在的进程环境）。

同步桥（#164）：
- langchain-mcp-adapters >= 0.3.2 构造的工具为 async-only（只有 coroutine、无 func），
  同步 invoke 会抛 NotImplementedError；load_mcp_tools 自动补同步桥 func
  （_with_sync_bridge）：无 running loop 时 asyncio.run 直接执行，
  有 running loop 时回落专用线程池（_MCP_SYNC_BRIDGE_EXECUTOR）。

并行加载 + per-server 启动超时（#275，对标 codex-rs codex-mcp）：
- load_mcp_tools 线程池并发握手（对齐同文件 probe_mcp_servers 模式）：主线程只做
  「配置解析 → client 构造 → 协程创建」（get_tools 为 async 方法，调用零 I/O），
  实际握手在 worker 线程 asyncio.run 执行；server 数 ≤ 16 时全并行，
  总耗时 ≈ 最慢单 server（基线串行为各 server 之和）。
- server 级 startup_timeout_sec（缺省 15s，对标 codex rmcp_client.rs
  DEFAULT_STARTUP_TIMEOUT / mcp_types.rs per-server 配置项）：等待预算耗尽 →
  跳过该 server + 警告，不挂住启动（沿用「跳过+警告不阻断」语义）。

动态工具权限注册（#254）：load_mcp_tools 加载的工具在 main.py 装配时经
permissions.register_dynamic_tools 注册进共享权限 state；plan/side 门对注册名
硬拦（第三方自报只读 annotations 不受信任），deny 规则与 interrupt_on 拦截面
同样覆盖；无显式规则时缺省 allow（保持 Act 现有合法能力，零新中间件）。
"""
import asyncio
import functools
import logging
import math
import os
import re
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Coroutine, cast

from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.sessions import Connection

from src.config import parse_env_file
from src.project_paths import get_project_root, resolve_env_file

try:
    from langchain_core.tools import BaseTool
except ImportError:  # pragma: no cover
    BaseTool = object  # type: ignore[assignment, misc]


def _dotenv_fallback() -> dict[str, str]:
    """${ENV} 插值的回落映射：解析项目/安装目录 .env（#276）。

    - 仅作**显式上下文**传给插值函数，绝不写入 os.environ（不污染全局进程环境）；
    - 项目根取 load_config 设置的 runtime root（GUI 多项目切换后仍指向当前项目），
      未设置时回落 discover_project_root（与 resolve_env_file 自身发现逻辑同源）；
    - .env 不存在 / 读取解析失败 → 空 dict 静默回落为「仅 os.environ」，不崩。
    """
    try:
        env_file = resolve_env_file(get_project_root())
        if not env_file.is_file():
            return {}
        return parse_env_file(env_file)
    except Exception:  # noqa: BLE001 回落路径永不崩（#276 验收口径）
        return {}


def _interpolate_env(
    value: str, fallback: Mapping[str, str] | None = None
) -> str:
    """将字符串中的 ${ENV_VAR} 替换为环境变量值；未定义则保留原样。

    #276：fallback = .env 解析结果的回落映射——os.environ 优先、文件值回落
    （对齐 python-dotenv load_dotenv(override=False) 默认语义：文件不覆盖
    已存在的进程环境）。两处都缺的键保留字面量并告警（缺键不再静默）。
    """
    def _replace(m: re.Match[str]) -> str:
        name = m.group(1)
        if name in os.environ:
            return os.environ[name]
        if fallback is not None and name in fallback:
            return fallback[name]
        logging.warning(
            "[MCP] 环境变量 %s 未定义（进程环境与 .env 均无），保留字面量 %s",
            name,
            m.group(0),
        )
        return m.group(0)
    return re.sub(r"\$\{(\w+)\}", _replace, value)


def _interpolate_config(
    raw: dict, fallback: Mapping[str, str] | None = None
) -> dict:
    """递归替换配置 dict 中所有字符串值的 ${ENV_VAR}（url/headers/env 同覆盖）。"""
    result = {}
    for k, v in raw.items():
        if isinstance(v, str):
            result[k] = _interpolate_env(v, fallback)
        elif isinstance(v, dict):
            result[k] = _interpolate_config(v, fallback)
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
    """筛选 mcps.servers 中 enabled 的 server，返回 {name: raw_cfg}。

    #276：值级 ${ENV} 插值的 .env 回落映射在本函数内获取（_dotenv_fallback），
    位于 config→mcps 交接点下游——不改 load_config 返回契约、不触
    load_mcp_tools 加载循环。
    """
    servers = (mcps_config or {}).get("servers", {})
    if not isinstance(servers, dict):
        return {}
    fallback = _dotenv_fallback()
    return {
        name: _interpolate_config(cfg, fallback)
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


def _unwrap_exception_group(exc: BaseException, depth_cap: int = 10) -> BaseException:
    """ExceptionGroup 解包到最内层（TaskGroup 外层包装；#204 OBS6）。"""
    inner = exc
    depth = 0
    while isinstance(inner, BaseExceptionGroup) and depth < depth_cap:
        if not inner.exceptions:
            break
        inner = inner.exceptions[0]
        depth += 1
    return inner


def _is_config_error(inner: BaseException, lowered: str) -> bool:
    """配置错判定：_parse_server_config 的 ValueError / 未知 type 文案。"""
    return isinstance(inner, ValueError) or "unknown mcp server type" in lowered


def _classify_remote_failure(
    name: str, cfg: dict, inner: BaseException, lowered: str
) -> tuple[str, str, BaseException]:
    """remote（streamable_http）单 server 失败分类（#204 OBS6）。"""
    url = str(cfg.get("url", ""))
    if isinstance(inner, TimeoutError) or "timeout" in lowered:
        return (
            "超时",
            f"remote server {url} 连接超时：检查 URL 可达性、网络/代理与鉴权 header",
            inner,
        )
    return (
        "连接失败",
        f"remote server {url} 连不上：curl 验证端点，并检查 streamable_http transport 与 headers",
        inner,
    )


def _classify_local_failure(
    name: str, cfg: dict, inner: BaseException, lowered: str
) -> tuple[str, str, BaseException]:
    """local（stdio）单 server 失败分类（#204 OBS6）。"""
    cmd = cfg.get("command", [])
    if isinstance(cmd, str):
        cmd = [cmd]
    cmd_disp = " ".join(str(c) for c in (cmd if cmd else []))
    if isinstance(inner, FileNotFoundError) or "winerror 2" in lowered:
        return (
            "命令不存在",
            f"local server 启动命令 {cmd_disp} 找不到：确认可执行文件已安装且在 PATH 中",
            inner,
        )
    return (
        "连接失败",
        f"local server 加载失败（{type(inner).__name__}）：手动运行启动命令 {cmd_disp} 复现并检查",
        inner,
    )


def _classify_mcp_failure(
    name: str, raw_cfg: dict, exc: BaseException
) -> tuple[str, str, BaseException]:
    """单 server 失败 → (类别标签, 排查建议, 最内层异常)（#204 OBS6）。

    ExceptionGroup 先解包；配置错优先于传输错；type 缺省 local。
    原始异常随返回值保留，调用方 logging.debug(exc_info=inner) 供调试。
    """
    inner = _unwrap_exception_group(exc)
    cfg = raw_cfg or {}
    lowered = str(inner).lower()
    if _is_config_error(inner, lowered):
        return (
            "配置错误",
            f"检查 jarvis.json mcps.servers[{name}]：type 须为 local/remote，command/url 字段完整",
            inner,
        )
    if str(cfg.get("type", "local")) == "remote":
        return _classify_remote_failure(name, cfg, inner, lowered)
    return _classify_local_failure(name, cfg, inner, lowered)


_MCP_LOAD_DEFAULT_TIMEOUT = 15.0
"""per-server 启动超时缺省（秒）。对标 codex-rs codex-mcp/src/rmcp_client.rs
DEFAULT_STARTUP_TIMEOUT（上游现值 30s；#275 issue 记 10s 与上游不符，取中 15s）。
server 级 startup_timeout_sec 可覆盖（对标 codex-rs config/src/mcp_types.rs）。"""

_MCP_LOAD_MAX_WORKERS = 16
"""并行加载线程池上限：server 数 ≤ 16 全并行（总耗时 ≈ 最慢单 server，#275 验收
< 10s）；病态配置（> 16）分批，避免 stdio 子进程同时 spawn 风暴。批内 server
的超时预算仍从提交时刻起算（排队导致的预算耗尽按启动超时跳过，可调大
startup_timeout_sec 缓解）。"""

_SKIPPED_SERVER = object()
"""_await_handshake 哨兵：该 server 已跳过（超时/失败，警告已打印），无工具产出。"""


def _server_startup_timeout(raw_cfg: dict) -> float:
    """server 级启动超时（秒）：startup_timeout_sec，缺省 15s；非数字/≤ 0 回落缺省。"""
    try:
        timeout = float(raw_cfg.get("startup_timeout_sec", _MCP_LOAD_DEFAULT_TIMEOUT))
    except (TypeError, ValueError):
        return _MCP_LOAD_DEFAULT_TIMEOUT
    return timeout if timeout > 0 else _MCP_LOAD_DEFAULT_TIMEOUT


def _warn_server_failure(name: str, raw_cfg: dict, exc: BaseException) -> None:
    """单 server 失败 → 类别标签 + 排查建议警告（#204 OBS6 既有语义）。

    原始异常保留在 logging.debug 供调试；调用方负责跳过该 server 继续加载。
    """
    label, advice, inner = _classify_mcp_failure(name, raw_cfg, exc)
    print(f"[MCP] 跳过 server '{name}'（{label}）：{advice}")
    logging.debug("[MCP] server %s 加载失败原始异常", name, exc_info=inner)


def _prepare_server_handshake(name: str, raw_cfg: dict):
    """主线程段（#275）：配置解析 → client 构造 → 握手协程创建（零 I/O）。

    get_tools 为 async 方法，调用只创建协程不执行握手；真实 I/O（stdio 子进程 /
    HTTP）延迟到 worker 线程 asyncio.run。配置错（_parse_server_config ValueError）
    在此同步抛出，由调用方归入单 server 失败跳过路径。
    """
    connection = _parse_server_config(raw_cfg)
    client = MultiServerMCPClient(
        {name: connection},
        tool_name_prefix=True,
        handle_tool_errors=True,
    )
    return client.get_tools(server_name=name)


def _await_handshake(
    name: str, raw_cfg: dict, fut: Any, deadline: float, start: float
) -> list:
    """等待单 server 握手结果（deadline 预算制，#275）。

    返回工具列表；超时/失败返回 _SKIPPED 哨兵（警告已打印，不抛出）。
    - 等待预算耗尽且 worker 未完成 → 启动超时跳过（dedicated 文案：可调整
      startup_timeout_sec / 检查连通性）；worker 线程无法强杀，握手任其自行
      结束（同 probe_mcp_servers 对死 stdio worker 的既有注记）；
    - 预算边界竞态（result 超时瞬间 worker 恰好完成）→ 重取真实结果再分类；
    - worker 自身异常 → _warn_server_failure 类别化建议。
    """
    remaining = max(0.05, deadline - time.monotonic())
    try:
        return fut.result(timeout=remaining)
    except TimeoutError:
        if fut.done():
            try:
                return fut.result()
            except Exception as exc:  # noqa: BLE001
                _warn_server_failure(name, raw_cfg, exc)
                return _SKIPPED_SERVER
        timeout = _server_startup_timeout(raw_cfg)
        print(
            f"[MCP] 跳过 server '{name}'（启动超时 >{timeout:g}s）："
            f"startup_timeout_sec 内未完成握手，跳过不阻断其余 server 加载"
            f"（可调大 mcps.servers.{name}.startup_timeout_sec 或检查 server 连通性）"
        )
        logging.debug(
            "[MCP] server %s 启动超时：等待预算 %ss 耗尽（worker 握手仍在进行，无法强杀）",
            name,
            round(deadline - start, 1),
        )
        return _SKIPPED_SERVER
    except Exception as exc:  # noqa: BLE001
        _warn_server_failure(name, raw_cfg, exc)
        return _SKIPPED_SERVER


def load_mcp_tools(mcps_config: dict) -> list:
    """同步加载所有启用的 MCP server 工具（线程池并行，#275）。

    返回契约不变：工具列表 + tool_name_prefix 命名（消费方零改动）。
    - 并行加载：对齐 probe_mcp_servers 模式（池上限 16，server 数 ≤ 16 全并行，
      总耗时 ≈ 最慢单 server）；结果按 server 配置序收集，输出顺序确定。
    - per-server 启动超时：startup_timeout_sec（缺省 15s）→ 超时跳过 + 警告，
      不挂住启动（#275 验收：死/慢 server 被跳过并警告）。
    - 单个 server 加载失败 → 跳过并打印警告，不影响其他 server。
    - mcps_config 为 javis.json 的 mcps 段（OpenCode 风格 {"servers": {...}}）。
    - async-only 工具自动补同步桥 func（_with_sync_bridge，#164）。
    - 无配置或全部失败时返回空列表。
    - 单 server 失败按类别给排查建议（_classify_mcp_failure，#204 OBS6），
      原始异常保留在 logging.debug；无配置保持静默。
    """
    servers = _enabled_servers(mcps_config)
    if not servers:
        return []

    pool = ThreadPoolExecutor(
        max_workers=min(len(servers), _MCP_LOAD_MAX_WORKERS),
        thread_name_prefix="mcp-load",
    )
    tools: list = []
    try:
        start = time.monotonic()
        prepared: list[tuple[str, dict, Any, float]] = []
        for name, raw_cfg in servers.items():
            try:
                handshake = _prepare_server_handshake(name, raw_cfg)
            except Exception as exc:  # noqa: BLE001 —— 配置错/client 构造失败
                _warn_server_failure(name, raw_cfg, exc)
                continue
            prepared.append(
                (
                    name,
                    raw_cfg,
                    pool.submit(asyncio.run, handshake),
                    start + _server_startup_timeout(raw_cfg),
                )
            )
        for name, raw_cfg, fut, deadline in prepared:
            loaded = _await_handshake(name, raw_cfg, fut, deadline, start)
            if loaded is _SKIPPED_SERVER:
                continue
            tools.extend(_with_sync_bridge(loaded))
            print(f"[MCP] 已加载 server '{name}'")
    finally:
        # 死掉的 stdio worker 线程无法强杀；不 join，避免挂住调用方（同 probe）
        pool.shutdown(wait=False)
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