"""#348 execute workdir 参数透传（ContextVar seam + 提取中间件）。

背景：deepagents 0.7.6 的 execute 工具 schema 固定为 ``ExecuteSchema(command,
timeout)``，工具闭包直接调 ``backend.execute(command, timeout=timeout)``——没有
workdir 扩展点；且 langchain ``_parse_input`` 会把 schema 之外的键过滤掉（实证：
extra key 静默丢弃，函数签名收不到）。因此 workdir 用三段 seam 落地：

1. 本中间件在 ``wrap_tool_call`` 从**原始 args**（_parse_input 过滤之前）提取
   ``workdir``，置入 ``workdir_context`` ContextVar；
2. ``InheritedEnvShellBackend.execute`` 执行时读该 ContextVar（延迟导入，与
   ``_current_owner_key`` 同模式）；相对路径以 backend root（项目根）为基准，
   目录不存在/不是目录返回可行动错误（不静默回落项目根，#348 AC）；
3. 工具描述（``TOOL_DESCRIPTION_OVERRIDES["execute"]``）告知模型该参数的存在与
   用法——schema 不含该字段，描述即广告面（issue #348 第一件指定方案）。

传递性（已核实）：同步路径 wrap/handler/tool 同一调用栈；异步路径
``BackendProtocol.aexecute`` 用 ``asyncio.to_thread``（contextvars 复制进工作
线程）；HITL interrupt resume 从头重跑工具节点 → 中间件重新 set，不受影响；
并行工具调用各自独立 context（Task/线程级隔离），互不串扰。

本中间件无状态（不校验目录——校验在 backend，它知道 root_dir），全进程单例。
"""
from __future__ import annotations

from contextvars import ContextVar

from langchain.agents.middleware.types import AgentMiddleware

# 当前 execute 调用的 workdir（None = 未指定 → backend 用自身 root/项目根）。
workdir_context: ContextVar[str | None] = ContextVar("jarvis_execute_workdir", default=None)

_TOOL_NAME = "execute"


class ExecuteWorkdirMiddleware(AgentMiddleware):
    """execute workdir 参数透传（#348 第一件；无状态，全进程单例）。

    只对 name=execute 且 args 含非空字符串 workdir 的调用生效：执行前置
    ContextVar、执行后必复位（finally）。目录存在性校验由 backend 负责
    （可行动 ExecuteResponse，与虚拟前缀守卫同模式），本层不重复校验。
    """

    @property
    def name(self) -> str:
        return "execute-workdir"

    def _extract(self, request) -> str | None:
        """从原始 tool_call args 提取 workdir；非 execute / 非字符串 / 空串 → None。"""
        tool_call = getattr(request, "tool_call", None) or {}
        if tool_call.get("name") != _TOOL_NAME:
            return None
        args = tool_call.get("args")
        if not isinstance(args, dict):
            return None
        wd = args.get("workdir")
        return wd if isinstance(wd, str) and wd else None

    def wrap_tool_call(self, request, handler):
        wd = self._extract(request)
        if wd is None:
            return handler(request)
        token = workdir_context.set(wd)
        try:
            return handler(request)
        finally:
            workdir_context.reset(token)

    async def awrap_tool_call(self, request, handler):
        wd = self._extract(request)
        if wd is None:
            return await handler(request)
        token = workdir_context.set(wd)
        try:
            return await handler(request)
        finally:
            workdir_context.reset(token)
