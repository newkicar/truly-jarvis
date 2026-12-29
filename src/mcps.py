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
- load_mcp_tools daemon 线程并发握手：主线程只做「配置解析 → client 构造 →
  协程创建」（get_tools 为 async 方法，调用零 I/O），实际握手在 worker 线程
  asyncio.run 执行；全 server 并行，总耗时 ≈ 最慢单 server（基线串行为各
  server 之和）。
- server 级 startup_timeout_sec（缺省 15s，对标 codex rmcp_client.rs
  DEFAULT_STARTUP_TIMEOUT / mcp_types.rs per-server 配置项）：等待预算耗尽 →
  跳过该 server + 警告，不挂住启动（沿用「跳过+警告不阻断」语义）。

退出安全（#283，退出挂死根因修复）：
- 握手 worker 必须是 daemon 线程（threading.Thread(daemon=True) + 自管结果槽位
  _HandshakeSlot）：stdlib concurrent.futures.thread 注册 atexit 钩子
  _python_exit，解释器退出时强制 join 所有池 worker；某 server 的 asyncio.run
  清理阶段卡在 Windows IOCP 残留句柄（ProactorEventLoop）时主流程已正常返回、
  进程却永不退出（py-spy 实证，#283）。daemon 线程解释器退出时由 OS 直接回收、
  不被 join；worker 只写内存槽位无副作用，强杀安全。

工具目录缓存（#278，对标 codex-rs tool_catalog_cache.rs）：
- load_mcp_tools 每 server 握手前先查缓存：key = sha1(server 名 + 规范化
  resolved config，剔除 enabled/startup_timeout_sec 黑名单）；命中 → 直接复用
  工具列表（零握手、零子进程），切回已加载过的项目 MCP 加载 ~30s → <3s。
- 安全性依据：langchain-mcp-adapters >=0.3.2 每次工具调用自动开新 session、无
  长期生命周期——缓存目录不持有任何连接，不存在「缓存了死连接」问题；只缓存
  成功加载（失败/超时下次加载重试）；配置变 → key 变 → 自动 miss 重载（无 TTL，
  比 codex 的 30min TTL + LRU cap 32 更简单且不会过期脏读）。
- 缓存条目同时记录产出工具的 client 类：client 类不同视为 miss（测试以 fake
  类注入，类变即 hermetic；语义上不同 client 实现同配置可产不同工具）。

工具 schema token 预算守卫合并入口（#299）：
- load_mcp_tools 只负责加载；需要预算守卫的消费方请用合并入口
  load_mcp_tools_with_budget(mcps_config, context_limit)（load + guard 一次调用，
  消灭「load 后必须 guard」两步协议漏检 footgun）。guard_mcp_tool_budget 保持
  公开供独立测试/复用；load_mcp_tools 单参签名不变（既有固定签名 stub 拦截面
  零破坏——合并入口内部以裸名调用 load_mcp_tools）。

动态工具权限注册（#254）：load_mcp_tools 加载的工具在 main.py 装配时经
permissions.register_dynamic_tools 注册进共享权限 state；plan/side 门对注册名
硬拦（第三方自报只读 annotations 不受信任），deny 规则与 interrupt_on 拦截面
同样覆盖；无显式规则时缺省 allow（保持 Act 现有合法能力，零新中间件）。
"""
import asyncio
import functools
import hashlib
import json
import logging
import math
import os
import re
import sys
import threading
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
    """递归替换配置 dict 中所有字符串值的 ${ENV_VAR}（url/headers/env 同覆盖）。

    #285：list 元素同样递归——此前 list 原样透传，OpenCode 风格配置
    {"command": ["uvx", "--with", "${PKG}", "mcp-server"]} 的 ${ENV} 保留
    字面量交给 server（启动失败且排查方向被误导）、缺键也无告警。现在
    list 内字符串走 _interpolate_env（缺键告警与 dict 路径一致）、嵌套
    dict/list 继续递归；非字符串元素（数字/布尔/null）原样保留。
    """

    def _walk(value: Any) -> Any:
        if isinstance(value, str):
            return _interpolate_env(value, fallback)
        if isinstance(value, dict):
            return _interpolate_config(value, fallback)
        if isinstance(value, list):
            return [_walk(item) for item in value]
        return value

    return {k: _walk(v) for k, v in raw.items()}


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
        # #289：command: "" 此前被包成 [""]（truthy list）→ cmd[0]="" 透传给
        # subprocess（启动必败且报错不指向真因）；过滤空白元素后空 list 回落
        # 缺省 "python"，与缺省/空 list 同路径。显式配置了 command 却全空白
        # 时告警指路；command 键整体缺失保持既有静默回落（合法缺省）。
        cmd = [c for c in cmd if str(c).strip()]
        if not cmd and "command" in raw:
            logging.warning(
                "[MCP] command 为空（显式配置但全为空白），回落缺省 'python'；"
                "请检查 jarvis.json 中该 server 的 command 字段"
            )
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
        # #288：缺 url 此前 raw["url"] 抛 KeyError，落入 remote 失败分支被误归类
        # 「连接失败」（诱导查网络而非配置，且文案还带双空格）；改显式校验——
        # 缺失/空串解析期抛 ValueError，经 _is_config_error 归「配置错误」类。
        url = raw.get("url")
        if url is None or not str(url).strip():
            raise ValueError(
                "remote server 缺少 url 字段（或 url 为空）：请检查 jarvis.json "
                "mcps.servers 的 url 字段完整性"
            )
        conn = {"transport": "streamable_http", "url": url}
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

_SKIPPED_SERVER = object()
"""_await_handshake 哨兵：该 server 已跳过（超时/失败，警告已打印），无工具产出。"""


@dataclass
class _HandshakeSlot:
    """单 server 握手结果槽位（#283）：daemon worker 写、主线程 Event 等待。

    写侧（worker 线程）先写 value/error、再 event.set()——Event 的
    happens-before（内部条件锁 release/acquire）保证主线程 wait() 返回 True
    或 is_set() 为 True 后字段写可见，无需额外锁。
    """

    event: threading.Event = field(default_factory=threading.Event)
    value: Any = None
    error: BaseException | None = None


def _run_handshake_slot(slot: _HandshakeSlot, handshake) -> None:
    """daemon worker 体（#283）：执行握手协程，结果/异常写入槽位。

    捕获 BaseException 存入槽位（asyncio.CancelledError 亦为 BaseException）：
    裸线程没有 future 兜异常——未捕获异常会让 event 永不置位，主线程只能等满
    预算误报「启动超时」。统一入槽由主线程归类（跳过+警告），对齐旧
    ThreadPoolExecutor future 语义；finally 保证无论如何都置位 event。
    """
    try:
        slot.value = asyncio.run(handshake)
    except BaseException as exc:  # noqa: BLE001 —— worker 异常入槽，主线程归类
        slot.error = exc
    finally:
        slot.event.set()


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
    name: str, raw_cfg: dict, slot: _HandshakeSlot, deadline: float, start: float
) -> list:
    """等待单 server 握手结果（deadline 预算制，#275；daemon 槽位制，#283）。

    返回工具列表；超时/失败返回 _SKIPPED 哨兵（警告已打印，不抛出）。
    - 等待预算耗尽且 worker 未完成 → 启动超时跳过（dedicated 文案：可调整
      startup_timeout_sec / 检查连通性）；daemon worker 无法强杀、解释器退出
      时也不被 join（OS 回收，#283 根因修复），握手任其自行结束——只写内存
      槽位无副作用，强杀安全；
    - 预算边界竞态（wait 超时瞬间 worker 恰好完成）→ 复查 is_set 再取真实
      结果归类（对应旧 fut.done() 分支）；
    - worker 自身异常 → _warn_server_failure 类别化建议。
    """
    remaining = max(0.05, deadline - time.monotonic())
    if not slot.event.wait(remaining) and not slot.event.is_set():
        timeout = _server_startup_timeout(raw_cfg)
        print(
            f"[MCP] 跳过 server '{name}'（启动超时 >{timeout:g}s）："
            f"startup_timeout_sec 内未完成握手，跳过不阻断其余 server 加载"
            f"（可调大 mcps.servers.{name}.startup_timeout_sec 或检查 server 连通性）"
        )
        logging.debug(
            "[MCP] server %s 启动超时：等待预算 %ss 耗尽"
            "（daemon worker 握手仍在进行，不强杀、退出时不 join）",
            name,
            round(deadline - start, 1),
        )
        return _SKIPPED_SERVER
    if slot.error is not None:
        _warn_server_failure(name, raw_cfg, slot.error)
        return _SKIPPED_SERVER
    return slot.value


_MCP_TOOL_BUDGET_RATIO_DEFAULT = 0.5
"""工具 schema token 预算占比缺省（#277）：阈值 = context_limit × ratio。
配置键 mcps.mcp_tool_budget_ratio（放 mcps 段：MCP 专属、load_mcp_tools 已收
mcps 段零额外接线、raw dict 直通免改 config.py，对标 execution.max_steps 先例）。"""


def _make_token_counter() -> tuple[Callable[[str], int], str]:
    """token 计数器（#277，固化诊断脚本 make_token_counter 逻辑）。

    tiktoken cl100k_base 可用则用（精确，与诊断基线/网关 wire 同口径）；不可用
    （缺依赖/初始化失败）回落 chars/3.5 估算。**tiktoken 为可选 import，不新增
    硬依赖**。返回 (counter, label)；label 供警告文案标注估算口径。
    """
    try:
        import tiktoken

        enc = tiktoken.get_encoding("cl100k_base")
        return (
            lambda s: len(enc.encode(s, disallowed_special=())),
            "tiktoken/cl100k_base",
        )
    except Exception:  # noqa: BLE001 —— tiktoken 缺失或初始化失败
        return lambda s: max(1, int(len(s) / 3.5)), "chars/3.5 估算"


def _tool_schema_blob(tool: Any) -> str:
    """单工具 schema 的 wire 形态序列化（token 估算输入，#277）。

    优先 convert_to_openai_tool（与网关 wire / 诊断脚本 probe_runner 同款，真实
    LangChain 工具路径）；转换失败（fake 工具 / 非 BaseTool / 无 args_schema）回落
    name+description+args 手工拼——保证估算对任意工具形态健壮、不阻断加载。
    """
    try:
        from langchain_core.utils.function_calling import convert_to_openai_tool

        return json.dumps(convert_to_openai_tool(tool), ensure_ascii=False)
    except Exception:  # noqa: BLE001 —— 转换失败回落手工拼
        parts: dict[str, Any] = {
            "name": getattr(tool, "name", "") or "",
            "description": getattr(tool, "description", "") or "",
        }
        args = getattr(tool, "args", None)
        if isinstance(args, dict) and args:
            parts["parameters"] = {"type": "object", "properties": args}
        return json.dumps(parts, ensure_ascii=False)


def _tool_budget_ratio(mcps_config: dict) -> float:
    """mcps.mcp_tool_budget_ratio 预算占比（#277，缺省 0.5）。

    非数字 / ≤0 / >1 回落缺省（fail-safe：非法配置不误伤加载，宁松勿紧）。
    """
    raw = (mcps_config or {}).get(
        "mcp_tool_budget_ratio", _MCP_TOOL_BUDGET_RATIO_DEFAULT
    )
    try:
        ratio = float(raw)
    except (TypeError, ValueError):
        return _MCP_TOOL_BUDGET_RATIO_DEFAULT
    if ratio <= 0 or ratio > 1:
        return _MCP_TOOL_BUDGET_RATIO_DEFAULT
    return ratio


def _attribute_server_tokens(
    tool_tokens: list[tuple[str, int]], server_names: list[str]
) -> dict[str, int]:
    """按工具名前缀归属 token 到各 server（#277，诊断脚本 attribute_tools 模式）。

    tool_name_prefix=True 命名约定 f"{server}_{tool}"；最长 server 名优先（分隔符
    _-:，避免短名误吞长名前缀工具）；未归属计入 "?" 键。返回 {server: tokens}。
    """
    by_server: dict[str, int] = {s: 0 for s in server_names}
    for name, tok in tool_tokens:
        best: str | None = None
        for s in server_names:
            for sep in ("_", "-", ":"):
                if name.startswith(f"{s}{sep}") and (
                    best is None or len(s) > len(best)
                ):
                    best = s
        key = best if best else "?"
        by_server[key] = by_server.get(key, 0) + tok
    return by_server


def _build_budget_warning(
    tools: list,
    server_names: list[str],
    mcps_config: dict,
    context_limit: int | None,
) -> str | None:
    """#277 工具 schema token 预算守卫：估算总开销，超限返回警告文案，否则 None。

    静默跳过（返回 None，零输出）的情形：
    - context_limit 为 None / ≤0（/doctor、smoke_test 不传 → 行为零变化）；
    - tools 为空（无工具可估）；
    - 预算内（total ≤ threshold）——「低于预算路径零开销（不做无谓估算输出）」。

    超限 → 返回多行警告：总开销 / 阈值构成 / 逐 server 分解（top 5 降序，点名
    最大消耗者）/ 禁用建议（jarvis.json 设 enabled: false）/ context_limit 对齐
    提示 / 估算口径标注。**只警告不阻断**（用户可能挂更大窗口模型），打印由调用方
    负责（写 stderr，不混入 stdout 的「已加载 server」进度行）。
    """
    if not tools or not context_limit or context_limit <= 0:
        return None
    ratio = _tool_budget_ratio(mcps_config)
    threshold = int(context_limit * ratio)
    counter, label = _make_token_counter()
    tool_tokens: list[tuple[str, int]] = [
        (getattr(t, "name", "") or "?", counter(_tool_schema_blob(t))) for t in tools
    ]
    total = sum(tok for _, tok in tool_tokens)
    if total <= threshold:
        return None  # 预算内 → 静默
    by_server = _attribute_server_tokens(tool_tokens, server_names)
    ranked = sorted(
        ((s, tok) for s, tok in by_server.items() if s != "?" and tok > 0),
        key=lambda x: -x[1],
    )
    top = ranked[:5]
    lines = [
        f"[MCP] ⚠ 工具 schema token 预算超限：估算 {total:,} tokens > 阈值 {threshold:,}"
        f"（= context_limit {context_limit:,} × {ratio:g}；估算口径 {label}）",
        "[MCP]   逐 server 分解（token 消耗 top）：",
    ]
    for s, tok in top:
        pct = (tok / total * 100) if total else 0.0
        lines.append(f"[MCP]     {s:<24} {tok:>9,} tokens（{pct:.1f}%）")
    if by_server.get("?"):
        lines.append(f"[MCP]     {'(未归属)':<22} {by_server['?']:>9,} tokens")
    if top:
        biggest = top[0][0]
        lines.append(
            f"[MCP]   建议：暂时禁用最大消耗者 '{biggest}'——在 jarvis.json 的 "
            f"mcps.servers.{biggest} 下设 \"enabled\": false"
        )
    lines.append(
        f"[MCP]   对齐提示：context_limit 当前 {context_limit:,}；若模型实际窗口更大"
        f"（如 262144），可在 jarvis.json 调大 context_limit 以降低误报"
    )
    lines.append(
        "[MCP]   （仅警告不阻断加载；阈值可经 mcps.mcp_tool_budget_ratio 调整）"
    )
    return "\n".join(lines)


# --------------------------------------------------------------------------- #278 工具目录缓存

_CATALOG_EXCLUDE_KEYS = frozenset({"enabled", "startup_timeout_sec"})
"""缓存键剔除键：enabled 只决定「加载与否」（_enabled_servers 已过滤，不影响
工具内容）；startup_timeout_sec 只影响等待预算、不影响目录内容。其余键
（type/command/args/url/headers/env…）变化 → key 变 → miss 重载。"""

_CATALOG_CACHE: dict[str, tuple[type, list]] = {}
"""key sha1 → (产出工具的 client 类, 工具列表)。模块级、进程内无 TTL（codex-rs
tool_catalog_cache.rs 为 30min TTL + LRU cap 32；jarvis 以配置哈希为准——更简单
且不会过期脏读）；只缓存成功加载，失败/超时不入缓存（下次加载重试）。"""

_CATALOG_LOCK = threading.Lock()
"""守护 _CATALOG_CACHE 读写（切项目/后台续跑并发 load_mcp_tools）。握手在锁外
执行——锁只保护 dict 本身、不串行化 I/O；同 server 并发 miss 可能重复握手
（check-then-act 竞态，结果等价、后写覆盖，无正确性问题）。"""


def _catalog_key(name: str, raw_cfg: dict) -> str:
    """缓存键：sha1(server 名 + 剔除黑名单键后的规范化 resolved config)。

    sort_keys=True 键序无关；default=str 保证非 JSON 原生值（Path 等）可序列化。
    未来新增配置键自然参与哈希 → 加键即 miss 重载（fail-safe 不脏读）。raw_cfg
    必须是 _enabled_servers 输出的 resolved config（#276 已插值 ${ENV} → 环境
    变量变化 = 配置变化 = miss）。
    """
    payload = {k: v for k, v in raw_cfg.items() if k not in _CATALOG_EXCLUDE_KEYS}
    blob = json.dumps(
        {"server": name, "config": payload},
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def _catalog_lookup(key: str, client_cls: type) -> list | None:
    """查缓存；miss / client 类不匹配返回 None；命中返回工具列表**浅拷贝**。

    浅拷贝：调用方对返回列表的变更（extend/append）不污染缓存；工具对象本身
    共享（无状态、每次调用新开 session，跨调用共享安全，AGENTS.md 已定案）。
    """
    with _CATALOG_LOCK:
        entry = _CATALOG_CACHE.get(key)
        if entry is None or entry[0] is not client_cls:
            return None
        return list(entry[1])


def _catalog_put(key: str, client_cls: type, tools: list) -> None:
    """记录成功加载结果（浅拷贝，隔离调用方后续对列表的变更）。"""
    with _CATALOG_LOCK:
        _CATALOG_CACHE[key] = (client_cls, list(tools))


def _clear_catalog_cache() -> None:
    """清空目录缓存（测试缝；未来配置热重载入口可复用）。"""
    with _CATALOG_LOCK:
        _CATALOG_CACHE.clear()


def _collect_server_results(servers: dict, results: dict, hits: set) -> list:
    """按 server 配置序收集结果（#278：命中 + miss 统一），输出顺序确定。

    命中行带「目录缓存命中，免握手」尾注（子串兼容既有「已加载 server 'X'」
    断言）；失败/超时跳过的 server 不在 results 中，自然跳过。
    """
    tools: list = []
    for name in servers:
        if name not in results:
            continue
        tools.extend(results[name])
        suffix = "（目录缓存命中，免握手）" if name in hits else ""
        print(f"[MCP] 已加载 server '{name}'{suffix}")
    return tools


def load_mcp_tools(mcps_config: dict) -> list:
    """同步加载所有启用的 MCP server 工具（daemon 线程并行，#275/#283）。

    返回契约不变：工具列表 + tool_name_prefix 命名（消费方零改动）。
    - 并行加载：每 server 一个 daemon 线程握手（全并行，总耗时 ≈ 最慢单
      server）；结果按 server 配置序收集，输出顺序确定。
    - per-server 启动超时：startup_timeout_sec（缺省 15s）→ 超时跳过 + 警告，
      不挂住启动（#275 验收：死/慢 server 被跳过并警告）。
    - 退出安全（#283）：握手 worker 全为 daemon 线程——stdlib atexit 钩子会
      强制 join 池 worker，asyncio.run 清理阶段卡 IOCP 残留句柄时进程退出
      挂死；daemon 线程退出时由 OS 回收，根除该回归。
    - 工具目录缓存（#278）：per-server 配置哈希键，命中直接复用工具列表零握手
      （切回已加载过的项目 <3s）；配置变自动 miss 重载；只缓存成功加载；消费方
      零改动（预算守卫在调用方侧，缓存命中时照常执行，与缓存正交）。
    - 单个 server 加载失败 → 跳过并打印警告，不影响其他 server。
    - mcps_config 为 javis.json 的 mcps 段（OpenCode 风格 {"servers": {...}}）。
    - async-only 工具自动补同步桥 func（_with_sync_bridge，#164）。
    - 无配置或全部失败时返回空列表。
    - 单 server 失败按类别给排查建议（_classify_mcp_failure，#204 OBS6），
      原始异常保留在 logging.debug；无配置保持静默。
    - 工具 schema token 预算守卫（#277）：需要预算守卫的消费方请用合并入口
      load_mcp_tools_with_budget（load + guard 一次调用；guard 为独立公开函数
      guard_mcp_tool_budget）。本函数签名保持 (mcps_config) 单参——既有测试以
      固定签名 stub 它，加关键字参会破坏契约。
    """
    servers = _enabled_servers(mcps_config)
    if not servers:
        return []

    # #278：缓存条目记录产出工具的 client 类——测试 monkeypatch 注入 fake 时类变
    # 即自动 miss（hermetic）；生产恒为真实类，正常命中。
    client_cls = MultiServerMCPClient
    results: dict[str, list] = {}
    hits: set[str] = set()
    start = time.monotonic()
    prepared: list[tuple[str, dict, _HandshakeSlot, float]] = []
    for idx, (name, raw_cfg) in enumerate(servers.items()):
        # #278：缓存命中 → 直接复用工具目录，零握手（「切回已加载项目 <3s」路径）
        key = _catalog_key(name, raw_cfg)
        cached = _catalog_lookup(key, client_cls)
        if cached is not None:
            results[name] = cached
            hits.add(name)
            continue
        try:
            handshake = _prepare_server_handshake(name, raw_cfg)
        except Exception as exc:  # noqa: BLE001 —— 配置错/client 构造失败
            _warn_server_failure(name, raw_cfg, exc)
            continue
        # #283：daemon 线程替代 ThreadPoolExecutor——stdlib atexit 钩子
        # （concurrent.futures.thread._python_exit）会强制 join 所有池 worker，
        # 某 server 的 asyncio.run 清理阶段卡 Windows IOCP 残留句柄
        # （ProactorEventLoop）时主流程已返回、进程永不退出。daemon 线程解释器
        # 退出时由 OS 直接回收、不被 join；worker 只写内存槽位（_HandshakeSlot）
        # 无文件/网络写副作用，强杀安全。懒建线程：全缓存命中路径零线程。
        slot = _HandshakeSlot()
        threading.Thread(
            target=_run_handshake_slot,
            args=(slot, handshake),
            name=f"mcp-load_{idx}",
            daemon=True,
        ).start()
        prepared.append(
            (name, raw_cfg, slot, start + _server_startup_timeout(raw_cfg))
        )
    for name, raw_cfg, slot, deadline in prepared:
        loaded = _await_handshake(name, raw_cfg, slot, deadline, start)
        if loaded is _SKIPPED_SERVER:
            continue
        bridged = _with_sync_bridge(loaded)
        results[name] = bridged
        # 只缓存成功加载（失败/超时已在上方跳过 → 下次加载重试）
        _catalog_put(_catalog_key(name, raw_cfg), client_cls, bridged)
    return _collect_server_results(servers, results, hits)


def guard_mcp_tool_budget(
    tools: list, mcps_config: dict, context_limit: int | None
) -> str | None:
    """#277 工具 schema token 预算守卫：消费方在 load_mcp_tools 返回后调用。

    估算 tools 的 schema token 开销（tiktoken 可选、回落 chars/3.5），超
    context_limit × mcp_tool_budget_ratio（缺省 0.5）→ 警告写 stderr 并返回
    文案（总开销/逐 server 分解/top-5 点名最大消耗者/禁用建议/context_limit
    对齐提示）；预算内 / context_limit 为 None/≤0 / tools 空 → 静默返回 None。

    **只警告不阻断**（调用方照常使用 tools）；守卫自身异常也 fail-open
    （logging.debug + 返回 None），绝不因估算失败阻断启动。

    为什么保持公开（#299 更新）：独立的原始理由——保持 load_mcp_tools 的
    (mcps_config) 单参签名稳定，既有测试以固定签名 stub 它（如
    tests/test_gui_assembly.py 的 _fake(cfg) / _McpLoadRecorder），加关键字参
    会破坏 stub 契约（CI 实证回归）——已由合并入口 load_mcp_tools_with_budget
    承接（内部裸名调用 load_mcp_tools，stub 拦截面不变）。保留公开仅为可独立
    测试（catalog-cache 正交性）/复用。/doctor、smoke_test 有意不调本函数 →
    行为不变。
    """
    try:
        server_names = list(_enabled_servers(mcps_config).keys())
        warning = _build_budget_warning(
            tools, server_names, mcps_config, context_limit
        )
    except Exception:  # noqa: BLE001 —— 守卫自身异常绝不阻断启动（fail-open）
        logging.debug("MCP 预算守卫估算异常（忽略，不阻断启动）", exc_info=True)
        return None
    if warning:
        # 写 stderr，避免混入 stdout 的「已加载 server」进度行（消费方/测试按流区分）。
        print(warning, file=sys.stderr)
    return warning


def load_mcp_tools_with_budget(mcps_config: dict, context_limit: int | None) -> list:
    """#299 load + guard 合并入口：加载与预算守卫一次调用，消费方零漏检。

    - 返回契约与 load_mcp_tools 完全相同（tools 列表），消费方替换零成本；
    - context_limit None/≤0 → guard 自身契约静默返回 None，等价纯 load，无需特判；
    - **裸名调用约束（兼容命门）**：内部以裸名 load_mcp_tools(...) 调用——Python
      调用时解析模块 globals，monkeypatch.setattr("src.mcps.load_mcp_tools", ...)
      照常拦截（tests/test_gui_assembly.py / test_commands.py 的既有固定签名
      stub 零破坏）。不得把实现改名私有无参转发后让本入口直调私有实现——那会
      绕开 stub 拦截面；
    - guard 的警告输出（stderr）/ fail-open / 只警告不阻断语义一律不变；
      本入口不返回警告文本（消费方无人消费）。
    """
    tools = load_mcp_tools(mcps_config)
    guard_mcp_tool_budget(tools, mcps_config, context_limit)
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