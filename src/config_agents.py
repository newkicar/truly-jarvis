"""从 javis.json 的 agents 段加载可追加子代理。"""
from __future__ import annotations

import logging

from src.permissions import (
    build_permission_deny_middleware,
    build_permission_interrupts,
)
from src.resilience import ToolErrorBoundaryMiddleware
from src.sanitize_history import SanitizeHistoryMiddleware
from src.truncation_guard import TruncationGuardMiddleware

log = logging.getLogger(__name__)

RESERVED_AGENT_NAMES = frozenset({"researcher", "knowledge_keeper", "general-purpose"})

_ERROR_BOUNDARY = ToolErrorBoundaryMiddleware()
# 400 自愈：自定义子代理会话内多轮回传历史同样可能撞网关脏数据（"Expected 'id'
# to be a string." 同族），无状态中间件共享安全。
_SANITIZE = SanitizeHistoryMiddleware()

# #193: 文件执行边界截断占位符护栏（拒绝 deepagents 压缩占位符重提交；无状态可共享）
_TRUNCATION_GUARD = TruncationGuardMiddleware()


def _base_middleware(default_deny_middleware, media_guard=None, result_guard=None) -> list:
    """#144: 基础 middleware 堆（错误边界包拦 与 防 400 自愈）；结果护栏放错误边界内层；None 不挂。"""
    mw: list = [_ERROR_BOUNDARY, default_deny_middleware, _SANITIZE]
    if result_guard is not None:
        mw.insert(1, result_guard)
    if media_guard is not None:
        mw = [*mw, media_guard]
    # #193: 文件执行边界截断占位符护栏（最终工具执行边界，最内层）
    mw.append(_TRUNCATION_GUARD)
    return mw


def _guarded_middleware(
    agent_state,
    default_deny_middleware,
    media_guard=None,
    result_guard=None,
) -> list:
    """#144: 自定义 permissions 段时的 middleware 堆（deny 中间件随规则重建，防护栏随堆补充）。"""
    extra: list = []
    if result_guard is not None:
        extra.append(result_guard)
    if media_guard is not None:
        extra.append(media_guard)
    return [
        _ERROR_BOUNDARY,
        build_permission_deny_middleware(agent_state),
        _SANITIZE,
        # #193: 文件执行边界截断占位符护栏（sanitize 之后，更内层）
        _TRUNCATION_GUARD,
    ] + extra


def build_config_subagents(
    agents_config: dict | None,
    *,
    default_deny_middleware,
    media_guard=None,
    result_guard=None,
) -> list[dict]:
    """把 javis.json agents 段转为 deepagents SubAgent dict 列表（仅追加）。

    #287: 每个 spec 显式声明空 tools 白名单（SUBAGENT_TOOLS_WHITELIST_NOTE）——
    自定义子代理工具 = 后端默认文件工具（FilesystemMiddleware 供给），goal/MCP/
    quick_search 等 main-only 工具不随「缺 tools 键 = 继承全量」语义越权进入；
    JSON 配置里的 tools 键一律忽略（AGENTS.md：不可在 JSON 里开放任意 tools 列表）。
    """
    if not isinstance(agents_config, dict):
        return []

    specs: list[dict] = []
    for name, raw in agents_config.items():
        if not isinstance(name, str) or not name.strip():
            continue
        name = name.strip()
        if name in RESERVED_AGENT_NAMES:
            log.warning("跳过 agents.%s：与内置子代理同名", name)
            continue
        if not isinstance(raw, dict):
            log.warning("跳过 agents.%s：配置应为对象", name)
            continue

        description = str(raw.get("description") or "").strip()
        system_prompt = str(raw.get("system_prompt") or raw.get("prompt") or "").strip()
        if not description or not system_prompt:
            log.warning("跳过 agents.%s：缺少 description 或 system_prompt", name)
            continue

        middleware = _base_middleware(default_deny_middleware, media_guard, result_guard)
        spec: dict[str, object] = {
            "name": name,
            "description": description,
            "system_prompt": system_prompt,
            # #287: SUBAGENT_TOOLS_WHITELIST_NOTE——显式空白名单，阻断主代理工具继承；
            # JSON 里的 tools 键不读取（上方 raw.get 无 tools），任意工具列表不可经配置开放
            "tools": [],
            "middleware": middleware,
        }

        perms = raw.get("permissions")
        if isinstance(perms, dict) and perms:
            interrupt_on, agent_state = build_permission_interrupts(perms)
            spec["interrupt_on"] = interrupt_on
            spec["middleware"] = _guarded_middleware(
                agent_state, default_deny_middleware, media_guard, result_guard
            )

        specs.append(spec)
    return specs
