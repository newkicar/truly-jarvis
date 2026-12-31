"""从 javis.json 的 agents 段加载可追加子代理。

middleware 装配（ADR-0027 / #298）：顺序/成员/状态性单源于
src/middleware_stack.py 注册表 "config_agent" 角色；本模块只决定 deny 实例
来源（默认注入 vs per-agent permissions 重建）→ 组 prepared dict → 调
build_middleware_stack。原 `_base_middleware` / `_guarded_middleware` 两函数
已坍缩为单角色：两者唯一差异是 deny 实例来源，降为注入差异。
"""
from __future__ import annotations

import logging

from src.middleware_stack import build_middleware_stack
from src.permissions import (
    build_permission_deny_middleware,
    build_permission_interrupts,
)
from src.workflow_agents import WORKFLOW_ROLES

log = logging.getLogger(__name__)

# #376: 工作流角色名（dev/verify/merge）同列保留——agents.<role> 的配置面只有
# model/prompt_extra 两键（workflow_agents.role_config 消费），同名自定义子代理
# 拒收（防遮蔽内置角色；插件层 D6 地板经 src/plugins.py 共用本集合）。
RESERVED_AGENT_NAMES = frozenset(
    {"researcher", "knowledge_keeper", "general-purpose"} | set(WORKFLOW_ROLES)
)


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

    middleware 栈序由 registry "config_agent" 角色单源定义（ADR-0027）：
    boundary → result_guard → sanitize → deny → media → truncation。
    permissions 分支（per-agent deny 实例重建）与默认分支注入同一角色栈
    （#298 `_guarded_middleware` 坍缩）。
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

        # deny 实例来源 = 坍缩后唯一分叉：permissions 分支按规则重建
        # （per-agent 独立 state）；默认分支注入共享 default 实例。
        deny = default_deny_middleware
        per_agent_perms = False
        perms = raw.get("permissions")
        if isinstance(perms, dict) and perms:
            interrupt_on, agent_state = build_permission_interrupts(perms)
            deny = build_permission_deny_middleware(agent_state)
            per_agent_perms = True

        spec: dict[str, object] = {
            "name": name,
            "description": description,
            "system_prompt": system_prompt,
            # #287: SUBAGENT_TOOLS_WHITELIST_NOTE——显式空白名单，阻断主代理工具继承；
            # JSON 里的 tools 键不读取（上方 raw.get 无 tools），任意工具列表不可经配置开放
            "tools": [],
            "middleware": build_middleware_stack(
                "config_agent",
                {
                    "deny": deny,
                    "media_guard": media_guard,
                    "result_guard": result_guard,
                },
            ),
        }
        if per_agent_perms:
            spec["interrupt_on"] = interrupt_on

        specs.append(spec)
    return specs
