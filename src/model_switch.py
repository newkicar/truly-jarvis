"""#111: 运行中切模型（`/model` 命令内核）。

两条路径（Issue #111 决策，a+b 均验收）：
- a. live 切换（优先）：原地改 agent 挂的共享模型实例
  （langchain_openai.ChatOpenAI 的 model_name / reasoning_effort 都是
  普通可变属性），零 agent 重建，会话内立即生效；
- b. 重建回落：模型实例不可变时整 agent 重建（新模型实例 + build_agent），
  RebuildContext 全引用共享 —— checkpointer / permission_state 随之带过，
  会话历史与审批状态不丢。

候选清单来自 jarvis.json `models` 段（Config.models，解析见 src/config.py）。
未配置 = 现状零变化（/model 仍可用，任意名称可切）。

本模块对 src.agent / src.config 的函数一律**函数内惰性 import**
（agent.py 会在模块级 import 本模块，避免循环）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

# /model 档位参数（model_command 校验；与 langchain reasoning_effort 同值域）
_VALID_TIERS = ("low", "medium", "high")


@dataclass(frozen=True)
class ModelCandidate:
    """jarvis.json models 候选表的一条（默认档位可选）。"""

    name: str
    reasoning: str | None = None


@dataclass
class RebuildContext:
    """整 agent 重建所需上下文（全按引用；重建 agent 共享 checkpointer 与审批状态）。

    build_agent 挂在 compiled 的 _jarvis_rebuild_ctx；/model 重建回落取用。
    """

    config: Any
    checkpointer: Any = None
    store: Any = None
    permission_state: dict | None = None
    mcp_tools: list | None = None
    jump_in_registry: Any = None
    profile_spec: Any = None
    # #364: 后台子代理注册表（重建按引用透传：在途任务与前端回调存活）
    background_registry: Any = None


def resolve_model_candidates(config: Any) -> list[ModelCandidate]:
    """把 Config.models 解析成候选表。

    条目形如 "name"（str）或 {"name": ..., "reasoning": ...}（dict，
    reasoning 可选，非 str/空 = 无默认档位）。坏条目（非 str/dict、空名）
    丢弃并告警；重名保留首条。
    """
    raw = getattr(config, "models", None) or []
    if not isinstance(raw, list):
        logging.warning("models 段非列表，忽略: %r", raw)
        return []
    seen: set[str] = set()
    out: list[ModelCandidate] = []
    for i, entry in enumerate(raw):
        if isinstance(entry, str):
            name = entry.strip()
            if not name:
                logging.warning("models[%d] 空名，跳过", i)
                continue
            reasoning: str | None = None
        elif isinstance(entry, dict):
            name = str(entry.get("name") or "").strip()
            if not name:
                logging.warning("models[%d] 缺非空 name，跳过: %r", i, entry)
                continue
            r = entry.get("reasoning")
            reasoning = r.strip() if isinstance(r, str) and r.strip() else None
        else:
            logging.warning("models[%d] 非 str/dict，跳过: %r", i, entry)
            continue
        if name in seen:
            logging.warning("models 重复候选 %s，保留首条", name)
            continue
        seen.add(name)
        out.append(ModelCandidate(name, reasoning))
    return out


def current_model_id(agent: Any) -> str | None:
    """agent 当前使用的模型名（读 _jarvis_model；无挂/读不到 → None）。"""
    m = getattr(agent, "_jarvis_model", None)
    if m is None:
        return None
    for attr in ("model", "model_name"):
        v = getattr(m, attr, None)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def _apply_reasoning(model: Any, reasoning: str | None, notes: list[str]) -> None:
    """给模型实例设 reasoning 档位；实例不支持则只记 notes。"""
    if reasoning is None:
        return
    if hasattr(model, "reasoning_effort"):
        model.reasoning_effort = reasoning
    else:
        notes.append(f"模型不支持 reasoning 档位（已忽略 {reasoning}）")


def _profile_note(model_id: str, config: Any) -> str | None:
    """#358: /model 切换后档案重匹配说明（无档案/无后缀/解析失败 = None）。

    #358 打磨（N3）：live/rebuild 切换的 harness 注册内容仅内置家族（冻结单参
    seam，传不了 config）——用户覆盖档案的后缀不进本次注册，故用户覆盖态加
    「重启后完整生效」限定；内置家族态（注册内容即内置后缀，如 mimo）措辞
    「已生效」本就属实，保持不变。
    """
    try:
        from src.model_profiles import resolve_model_profile

        prof, source = resolve_model_profile(model_id, config)
        if not prof.prompt_suffix:
            return None
        if source == "用户覆盖":
            return f"模型档案 {prof.name}（用户覆盖）已匹配，重启后完整生效"
        return f"模型档案 {prof.name} 已生效"
    except Exception:  # noqa: BLE001 - 档案解析失败不阻断切换
        return None


def live_switch(
    agent: Any,
    name: str,
    reasoning: str | None = None,
    config: Any | None = None,
) -> tuple[bool, list[str]]:
    """a. live 切换：原地改 agent 挂的 _jarvis_model。

    返回 (成功, notes)；notes 为非致命说明（档位被忽略 / harness 注册跳过 /
    档案生效提示等）。config 供 #358 档案解析（缺省 = 无用户覆盖上下文）。
    """
    m = getattr(agent, "_jarvis_model", None)
    if m is None:
        return False, ["agent 未挂模型实例（_jarvis_model 缺失），无法 live 切换"]
    try:
        m.model_name = name
    except (AttributeError, TypeError) as exc:
        return False, [f"模型实例不可变，live 切换不可用: {exc}"]
    notes: list[str] = []
    _apply_reasoning(m, reasoning, notes)
    try:
        # 惰性 import：agent.py 模块级 import 本模块，不能在模块加载时反 import。
        # harness 注册幂等（agent._HARNESS_REGISTERED），为新模型补注册。
        # #358（N2 如实）：单参调用（冻结 seam `_fake(name)` 所限）——live 切换的
        # 注册内容 = 新模型的**内置家族**重匹配；用户档案（model.profiles）后缀
        # 不进本次注册，需该模型成为 jarvis.json 配置模型并重启（build_agent 带
        # config 注册）后才完整生效。
        from src.agent import _register_jarvis_harness

        _register_jarvis_harness(name)
    except Exception as exc:  # noqa: BLE001
        notes.append(f"新模型 harness 注册跳过（{exc}）")
    note = _profile_note(name, config)
    if note:
        notes.append(note)
    return True, notes


def switch_model(
    agent: Any,
    name: str,
    reasoning: str | None = None,
    rebuild_ctx: RebuildContext | None = None,
) -> tuple[str | None, Any | None]:
    """切模型入口：先 live，失败回落重建。

    返回 (text, new_agent)：
    - live 成功      -> (成功文案, None)
    - live 失败且重建成功 -> (回落文案, 新 agent)
    - live 失败且无 ctx / 重建异常 -> (None 或错误文案, None)
    """
    ok, notes = live_switch(agent, name, reasoning, config=getattr(rebuild_ctx, "config", None))
    tier_note = f"（reasoning 档位 {reasoning}）" if reasoning else ""
    if ok:
        text = f"模型已 live 切换至 {name}{tier_note}，会话内立即生效、无需重启"
        if notes:
            text += "；" + "；".join(notes)
        return text, None
    if rebuild_ctx is None:
        return None, None
    # b. 重建回落：新模型实例 + 整 agent 重建（共享资源按引用）
    try:
        from src.agent import _make_model, _register_jarvis_harness, build_agent

        new_model = _make_model(rebuild_ctx.config, model_id=name)
        rnotes: list[str] = []
        _apply_reasoning(new_model, reasoning, rnotes)
        new_agent = build_agent(
            rebuild_ctx.config,
            model=new_model,
            checkpointer=rebuild_ctx.checkpointer,
            store=rebuild_ctx.store,
            permission_state=rebuild_ctx.permission_state,
            mcp_tools=rebuild_ctx.mcp_tools,
            jump_in_registry=rebuild_ctx.jump_in_registry,
            profile_spec=rebuild_ctx.profile_spec,
            # #364: 后台子代理注册表按引用透传（在途任务与前端回调存活）
            background_registry=rebuild_ctx.background_registry,
        )
        # #358（N2 如实）：build_agent 内部 _register_harness(config, ...) 注册的
        # 是 config.model_id（切换前的**旧**模型，含用户档案）；新模型键由此处单参
        # 补注册（冻结 seam `_fake(name)` 所限，传不了 config）= 仅内置家族内容
        # （dedup 幂等，无重复注册）。新模型的用户档案同样要等其成为配置模型并
        # 重启后才完整生效。
        _register_jarvis_harness(name)
        text = f"live 切换不可用，已重建 agent 并切换模型至 {name}{tier_note}，会话内生效"
        if rnotes:
            text += "；" + "；".join(rnotes)
        return text, new_agent
    except Exception as exc:  # noqa: BLE001
        return f"模型切换失败（live 不可用且重建失败）: {exc}", None


def _list_candidates(agent: Any, config: Any) -> str:
    current = current_model_id(agent)
    candidates = resolve_model_candidates(config)
    if not candidates:
        return "\n".join(
            [
                "未配置模型候选（jarvis.json `models` 段），当前模型:",
                f"  ● {current or '(未知)'}",
                "可直接 /model <名称> [档位] 切换；建议在 models 段预配置候选",
            ]
        )
    lines = ["模型候选（● = 当前）:"]
    for c in candidates:
        mark = "● " if c.name == current else "  "
        suffix = f"（默认档位 {c.reasoning}）" if c.reasoning else ""
        lines.append(f"  {mark}{c.name}{suffix}")
    if current is not None and current not in [c.name for c in candidates]:
        lines.append(f"（当前模型 {current} 不在候选列表内）")
    return "\n".join(lines)


def _resolve_tier(name: str, config: Any, tier_arg: str | None) -> str | None:
    """档位三级回落：显式参数 > 候选默认档位 > 家族档案默认 > 配置默认（#344/#358）。

    任一级缺失/非法 = None（不挂档位，保持旧行为）；档案解析失败 fail-safe。
    """
    if tier_arg is not None:
        return tier_arg
    for c in resolve_model_candidates(config):
        if c.name == name:
            return c.reasoning
    # #358: 家族档案默认档位（候选默认之后、配置默认之前）；解析失败不阻断切换。
    try:
        from src.model_profiles import resolve_model_profile

        _prof, _source = resolve_model_profile(name, config)
        _tier = _prof.defaults.get("reasoning_effort")
        if isinstance(_tier, str) and _tier in _VALID_TIERS:
            return _tier
    except Exception:  # noqa: BLE001 - 档案解析失败 fail-safe 落配置默认
        pass
    # #344: 配置默认（Config.reasoning_effort）；无属性/值域外 = None（旧行为）。
    cfg_effort = getattr(config, "reasoning_effort", None)
    if isinstance(cfg_effort, str) and cfg_effort in _VALID_TIERS:
        return cfg_effort
    return None


def model_command(
    agent: Any,
    config: Any,
    raw_command: str,
    rebuild_ctx: RebuildContext | None = None,
) -> tuple[str, Any | None]:
    """解析 `/model [名称] [档位]` 命令，返回 (text, new_agent)。

    无参 → 列候选（当前 ●）；带名 → 切换（档位参数 low/medium/high；省略
    时取同名候选的默认档位，再省略则应用配置默认 Config.reasoning_effort
    （#344，缺省 high——切换后新模型与配置一致；无该属性的对象不挂档位，
    保持旧行为）；任意名称均可切，不限于已配置）。
    new_agent 仅在重建回落路径非 None；调用方换引用（agent_box）。
    """
    parts = raw_command.split()
    if len(parts) > 3:
        return "用法: /model [名称] [档位]（档位 low/medium/high）", None
    if len(parts) == 1:
        return _list_candidates(agent, config), None
    name = parts[1].strip()
    tier_arg = parts[2].strip().lower() if len(parts) == 3 else None
    reasoning = _resolve_tier(name, config, tier_arg)
    if reasoning is not None and reasoning not in _VALID_TIERS:
        return f"未知档位 {reasoning}（支持 low/medium/high）", None
    text, new_agent = switch_model(agent, name, reasoning=reasoning, rebuild_ctx=rebuild_ctx)
    if text is None:
        text = (
            f"模型切换失败：live 切换不可用且无重建上下文"
            f"（agent 未挂 _jarvis_rebuild_ctx，如测试/第三方装配的 agent）——本次无法切换到 {name}"
        )
    return text, new_agent
