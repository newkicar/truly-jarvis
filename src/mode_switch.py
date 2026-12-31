"""#346: 运行中切模式（`/mode` 命令内核）。

模式 = agent 装配形态（系统提示词 / 工具集 / 子代理 / harness suffix），
没有 live 捷径——统一走重建（build_agent + RebuildContext 全引用共享），
语义与 /model 的重建回落一致：checkpointer / permission_state 随之带过，
会话历史与审批状态不丢。

运行时切换 only：不写回 jarvis.json（重启回到配置的 mode），与 /model
语义一致。候选 = assistant / coding 两档（config.VALID_MODES 同源校验在
src/config.py 解析层；本模块 VALID_MODES 为命令面单源）。

本模块对 src.agent 的函数一律**函数内惰性 import**（agent.py 会在模块级
import src.model_switch；mode_switch 不被 agent 引用，但保持同防御纪律）。
"""

from __future__ import annotations

import logging
from typing import Any

# /mode 档位（mode_command 校验；与 jarvis.json mode 键值域一致）
VALID_MODES = ("assistant", "coding")

_MODE_LABEL = {"assistant": "助手模式", "coding": "编码模式"}


def current_mode(agent: Any) -> str:
    """agent 当前模式（读 _jarvis_rebuild_ctx.config.mode；无挂/读不到 → assistant）。"""
    ctx = getattr(agent, "_jarvis_rebuild_ctx", None)
    if ctx is None:
        return "assistant"
    mode = str(getattr(ctx.config, "mode", "assistant") or "assistant")
    return mode if mode in VALID_MODES else "assistant"


def switch_mode(agent: Any, mode: str, rebuild_ctx: Any = None) -> tuple[str, Any | None]:
    """切模式入口：整 agent 重建（共享资源按引用；模型实例复用现挂实例）。

    返回 (text, new_agent)：成功 → (成功文案, 新 agent)；失败 → (错误文案, None)。
    new_agent 非 None 时调用方换引用（agent_box）。
    """
    if mode not in VALID_MODES:
        return f"未知模式 {mode}（支持 {'/'.join(VALID_MODES)}）", None
    if rebuild_ctx is None:
        return (
            f"模式切换失败：无重建上下文（agent 未挂 _jarvis_rebuild_ctx，"
            f"如测试/第三方装配的 agent）——本次无法切换到 {mode}"
        ), None
    try:
        from dataclasses import replace

        from src.agent import build_agent

        new_cfg = replace(rebuild_ctx.config, mode=mode)
        # 模型实例复用现挂实例（/model live 切换过的档位随带；无挂 → build_agent 按配置新造）
        new_agent = build_agent(
            new_cfg,
            model=getattr(agent, "_jarvis_model", None),
            checkpointer=rebuild_ctx.checkpointer,
            store=rebuild_ctx.store,
            permission_state=rebuild_ctx.permission_state,
            mcp_tools=rebuild_ctx.mcp_tools,
            jump_in_registry=rebuild_ctx.jump_in_registry,
            profile_spec=rebuild_ctx.profile_spec,
            # #364: 后台子代理注册表按引用透传（在途任务与前端回调存活）
            background_registry=rebuild_ctx.background_registry,
        )
        label = _MODE_LABEL.get(mode, mode)
        return f"已切换到{label}（会话内生效；重启后回到 jarvis.json 配置的 mode）", new_agent
    except Exception as exc:  # noqa: BLE001
        logging.warning("模式切换失败: %s", exc)
        return f"模式切换失败: {exc}", None


def mode_command(
    agent: Any,
    raw_command: str,
    rebuild_ctx: Any = None,
) -> tuple[str, Any | None]:
    """解析 `/mode [assistant|coding]` 命令，返回 (text, new_agent)。

    无参 → 显示当前模式；带名 → 切换（同模式幂等提示；非法名报错）。
    new_agent 仅在切换成功路径非 None；调用方换引用（agent_box）。
    """
    parts = raw_command.split()
    if len(parts) > 2:
        return f"用法: /mode [{'|'.join(VALID_MODES)}]", None
    if len(parts) == 1:
        cur = current_mode(agent)
        label = _MODE_LABEL.get(cur, cur)
        return f"当前模式: {cur}（{label}）；/mode {'|'.join(VALID_MODES)} 切换", None
    target = parts[1].strip().lower()
    if target not in VALID_MODES:
        return f"未知模式 {target}（支持 {'/'.join(VALID_MODES)}）", None
    cur = current_mode(agent)
    if target == cur:
        return f"已处于{_MODE_LABEL.get(target, target)}（{target}），无需切换", None
    return switch_mode(agent, target, rebuild_ctx=rebuild_ctx)
