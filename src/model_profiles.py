"""#358: 模型家族档案（model profile registry）。

按模型家族给 HarnessProfile 提供家族微调内容（对标 OpenCode 按家族分 system
prompt 文件）：
- prompt_suffix —— 追加到系统提示词尾部的家族微调（每行必须能对应到 eval 任务
  或真机观察到的失败模式，写不出来源的宁可不写，≤600 字）；
- tool_description_overrides —— 可选工具描述覆盖（覆盖个别工具，非全量）；
- defaults —— 参数默认值（temperature / reasoning_effort / context_limit），
  用户配置优先（三级优先级见 resolve_param_defaults）。

generic = 兜底档（空后缀 / 空覆盖 / 空默认）：未命中任何家族时行为与旧版完全
一致（通用 harness suffix 与全部工具描述仍由 src.agent 注册层提供，本模块不
承载、generic 不改动它们——AC 硬约束）。

来源纪律（issue #358「不要做」）：内置档案只收录「repo 内有据可查」的行为差异。
经全仓审计（docs/evals/harness-baseline.md 仅 scripted 基线、docs/agent-mistakes.md
为开发代码台账、.scratch 模型兼容研究仅 API 级），qwen / kimi / deepseek / gpt
家族**没有任何 prompt 级失败观察记录**——按「写不出来源的宁可不写」一律留空，
只登记匹配模式等用户覆盖；muse 的「先工具后文字」教训（commit 6715249）由
src.agent MUSE_HARNESS_EXTRA 特例承载（冻结面），本档案不重复收录。唯一有真机
来源的家族后缀是 mimo（见下）。

用户覆盖：jarvis.json `model.profiles`（同名覆盖内置、新名新增；条目
{match, prompt_suffix, tool_description_overrides, defaults}）。

参数三级优先级（#358，resolve_param_defaults）：
  用户显式（jarvis.json model 段 / /model 档位参数 / Config 字段）
  > 家族档案 defaults（本模块）
  > 全局默认（DEFAULT_REASONING_EFFORT / DEFAULT_CONTEXT_LIMIT / 温度不传）

已知边界（钉死测试 test_make_model_known_boundary_profile_defaults_shadowed_by_load_config）：
  load_config 对 reasoning_effort / context_limit 恒填默认值（high / 131072，
  config.py 模型段与顶层解析），二者经 Config 字段进入 resolve_param_defaults
  的 explicit 层 → 档案 defaults 的同名两项在 _make_model 构建路径被遮蔽；
  temperature 无全局默认（None = 不传）→ 档案值可达。
  对照：/model 档位的 _resolve_tier 回落链（显式参数 > 候选默认 > 档案默认 >
  配置默认）中档案 reasoning_effort 默认可达——重启后 /model 切到档案模型时
  档案档位生效（_make_model 构建路径仍遮蔽）。
  根治方向 = Config 字段「未设置」哨兵语义（product decision，follow-up）。
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
from dataclasses import dataclass, field

# 全局默认（家族档案与用户配置都未给出时的最后一级）
DEFAULT_REASONING_EFFORT = "high"
DEFAULT_CONTEXT_LIMIT = 131072

# family key → 内置匹配模式（fnmatch 通配，大小写不敏感；按序首中）。
# 模式字符串本身也作注册键（resolve 时先精确后通配兜底）。
_BUILTIN_PATTERNS: dict[str, tuple[str, ...]] = {
    "mimo": ("mimo*",),
    "deepseek": ("deepseek*",),
    "kimi": ("kimi*",),
    "qwen": ("qwen*",),
    "muse": ("muse*",),
    "gpt": ("gpt*",),
}


@dataclass(frozen=True)
class FamilyProfile:
    """一个模型家族的微调档案（内置或用户覆盖后）。"""

    name: str
    prompt_suffix: str = ""
    tool_description_overrides: dict[str, str] = field(default_factory=dict)
    defaults: dict[str, object] = field(default_factory=dict)


# 内置档案。内容留空 = repo 内无来源不写（来源纪律）；mimo 后缀来源见行内注。
_BUILTIN: dict[str, FamilyProfile] = {
    # 来源：#343 / probe_reasoning.py 真机实测——mimo 网关流式不发
    # reasoning_content（0 chunks，AGENTS.md「mimo 当前不发 reasoning」实证）。
    # 「不发思考字段」是代码级确认的行为差异，对策 = 提示模型别等待/引用推理输出。
    "mimo": FamilyProfile(
        name="mimo",
        prompt_suffix=(
            "- 当前模型不返回思考（reasoning）内容：不要等待、引用或假设存在推理输出；"
            "直接基于工具结果作答。"
        ),
    ),
    # qwen / kimi / deepseek / gpt：全仓审计（docs/evals、docs/agent-mistakes.md、
    # .scratch 模型兼容研究）无任何 prompt 级失败观察——按「写不出来源的宁可不写」
    # 留空，仅登记匹配模式，等 eval 真机基线（docs/evals/harness-baseline.md §3.2
    # 「真模型基线待真机补跑」）或用户 model.profiles 覆盖。
    "qwen": FamilyProfile(name="qwen"),
    "kimi": FamilyProfile(name="kimi"),
    "deepseek": FamilyProfile(name="deepseek"),
    "gpt": FamilyProfile(name="gpt"),
    # muse：代码级行为观察唯一来源（commit 6715249「先工具后文字」）——该句由
    # src.agent MUSE_HARNESS_EXTRA 特例承载（test_coding_mode SHA 冻结面），
    # 本档案不重复收录，留空。
    "muse": FamilyProfile(name="muse"),
    # generic 兜底档：空后缀 / 空覆盖 / 空默认 = 与旧版行为完全一致（AC 硬约束）。
    "generic": FamilyProfile(name="generic"),
}


def match_family(model_id: str) -> str:
    """模型名 → 家族 key（fnmatch 通配、大小写不敏感、按序首中；未中 = generic）。"""
    mid = (model_id or "").strip().lower()
    if not mid:
        return "generic"
    for fam, patterns in _BUILTIN_PATTERNS.items():
        for pat in patterns:
            if fnmatch.fnmatch(mid, pat.lower()):
                return fam
    return "generic"


def _valid_default(name: str, value: object) -> bool:
    """defaults 单键值域校验（与 #344 解析同口径；非法值告警后丢弃）。"""
    if name == "temperature":
        if value is None or isinstance(value, bool):
            return True
        try:
            float(value)
            return True
        except (TypeError, ValueError):
            return False
    if name == "reasoning_effort":
        return isinstance(value, str) and value.strip().lower() in ("low", "medium", "high")
    if name == "context_limit":
        if isinstance(value, bool):
            return False
        try:
            return int(value) >= 0
        except (TypeError, ValueError):
            return False
    return False


def _parse_match_list(raw_name: object, matches: object, name: str, *, log: bool) -> list[str] | None:
    """match 字段 → 模式列表；非法 = None（log 时告警）。缺省 = [name]。"""
    if matches is None:
        return [name]
    if isinstance(matches, str):
        return [matches]
    if isinstance(matches, list) and all(isinstance(m, str) and m.strip() for m in matches):
        return [m.strip() for m in matches]
    if log:
        logging.warning("model.profiles[%s].match 非法（应为 str 或非空 str 列表），忽略", name)
    return None


def _parse_defaults(raw_name: str, defaults_raw: object, *, log: bool) -> dict[str, object]:
    """defaults 字段 → 校验后的字典；非法键逐条告警丢弃。非对象 = {}。"""
    if not isinstance(defaults_raw, dict):
        if log:
            logging.warning("model.profiles[%s].defaults 非对象，忽略", raw_name)
        return {}
    defaults: dict[str, object] = {}
    for dkey, dval in defaults_raw.items():
        if not _valid_default(str(dkey), dval):
            if log:
                logging.warning("model.profiles[%s].defaults.%s 非法，忽略: %r", raw_name, dkey, dval)
            continue
        defaults[str(dkey)] = dval
    return defaults


def _parse_user_profile(
    raw_name: object, raw: object, *, log: bool = False
) -> tuple[str, list[str], FamilyProfile] | None:
    """解析 + 校验一条用户档案 → (name, match_list, FamilyProfile)；非法 = None。

    log=True（build_registry 用）逐条告警具体原因；log=False（resolve 热路径用）
    静默 fail-safe（非法条目跳过，落回内置表，绝不抛错炸穿启动）。
    """
    if not isinstance(raw, dict):
        if log:
            logging.warning("model.profiles[%s] 非对象，忽略: %r", raw_name, raw)
        return None
    name = str(raw_name or "").strip()
    if not name:
        if log:
            logging.warning("model.profiles 存在空名条目，忽略: %r", raw_name)
        return None
    match_list = _parse_match_list(raw_name, raw.get("match"), name, log=log)
    if match_list is None:
        return None
    suffix = raw.get("prompt_suffix", "")
    if not isinstance(suffix, str):
        if log:
            logging.warning("model.profiles[%s].prompt_suffix 非字符串，忽略", name)
        return None
    overrides = raw.get("tool_description_overrides", {})
    if not isinstance(overrides, dict):
        if log:
            logging.warning("model.profiles[%s].tool_description_overrides 非对象，忽略", name)
        overrides = {}
    defaults = _parse_defaults(name, raw.get("defaults", {}), log=log)
    prof = FamilyProfile(
        name=name,
        prompt_suffix=suffix,
        tool_description_overrides={str(k): str(v) for k, v in overrides.items()},
        defaults=defaults,
    )
    return name, match_list, prof


def _add_entry(reg: dict[str, dict[str, FamilyProfile]], fam: str, model_id: str, prof: FamilyProfile) -> None:
    key = model_id.strip().lower()
    if not key:
        return
    reg.setdefault(fam, {})[key] = prof
    reg[fam][f"openai:{key}"] = prof


def build_registry(user_profiles: dict | None = None) -> dict[str, dict[str, FamilyProfile]]:
    """组装注册表视图：family key → {模型名/模式(小写), openai:同名} → 档案。

    内置档案按 _BUILTIN_PATTERNS 的模式生成条目（generic → "*" 兜底键）；用户
    档案按 match 模式注册，同 family 同键后者胜出（用户覆盖 > 内置）。供内省 /
    诊断用；运行期解析以 resolve_model_profile 为准（两者共用 _parse_user_profile）。
    """
    reg: dict[str, dict[str, FamilyProfile]] = {}
    for fam, patterns in _BUILTIN_PATTERNS.items():
        for pat in patterns:
            _add_entry(reg, fam, pat, _BUILTIN[fam])
    _add_entry(reg, "generic", "*", _BUILTIN["generic"])
    for raw_name, raw in (user_profiles or {}).items():
        parsed = _parse_user_profile(raw_name, raw, log=True)
        if parsed is None:
            continue
        name, match_list, prof = parsed
        for m in match_list:
            _add_entry(reg, name, m, prof)
    return reg


def resolve_model_profile(model_id: str, config: object | None = None) -> tuple[FamilyProfile, str]:
    """模型名 → (档案, 来源标签)。

    查询序：① 用户档案（jarvis.json model.profiles；精确名 > 通配模式，命中即
    「用户覆盖」，同名/同模式覆盖内置）→ ② 内置家族（fnmatch 模式）→ ③ generic。
    config 为 None 或无 model_profiles 属性时只查内置表（纯模型名查询，测试
    fake / SimpleNamespace 安全）。
    """
    user_profiles = getattr(config, "model_profiles", None) if config is not None else None
    key = (model_id or "").strip().lower()
    if isinstance(user_profiles, dict) and user_profiles and key:
        parsed = [p for p in (_parse_user_profile(n, r) for n, r in user_profiles.items()) if p is not None]
        # ①a 精确名命中（最高优先）
        for _name, match_list, prof in parsed:
            if any(m.strip().lower() == key for m in match_list):
                return prof, "用户覆盖"
        # ①b 通配模式命中
        for _name, match_list, prof in parsed:
            if any(fnmatch.fnmatch(key, m.strip().lower()) for m in match_list):
                return prof, "用户覆盖"
    # ② 内置家族模式
    fam = match_family(model_id)
    prof = _BUILTIN.get(fam)
    if prof is None:
        prof = _BUILTIN["generic"]
    return prof, "内置"


def resolve_param_defaults(
    *,
    explicit: dict[str, object] | None = None,
    profile: FamilyProfile | None = None,
    config: object | None = None,
) -> dict[str, object]:
    """三级参数优先级解析（用户显式 > 家族档案 defaults > 全局默认）。

    - explicit：用户显式值（jarvis.json model 段 / /model 档位 / Config 字段）；
      值为 None = 未设（不传该参数），不参与解析。
    - profile：家族档案 defaults（缺键 = 该参数无家族默认）。
    - config：全局默认来源（context_limit 取 Config.context_limit；reasoning_effort
      取 Config.reasoning_effort；温度不设全局默认——缺省不传，网关/模型用自己的
      默认，#344 行为保持）。

    返回 {temperature?, reasoning_effort, context_limit?}——temperature 仅在
    explicit 或档案给出非 None 值时出现。
    """
    out: dict[str, object] = {}
    explicit = explicit or {}
    defaults = (profile.defaults if profile is not None else {}) or {}

    # temperature：用户显式（非 None）> 家族档案；都未设 = 不传（无全局默认，#344）
    if explicit.get("temperature") is not None:
        out["temperature"] = explicit.get("temperature")
    elif "temperature" in defaults:
        out["temperature"] = defaults.get("temperature")

    # reasoning_effort：用户显式（非 None）> 家族档案 > 全局默认（Config / high）
    if explicit.get("reasoning_effort") is not None:
        out["reasoning_effort"] = explicit.get("reasoning_effort")
    elif defaults.get("reasoning_effort") is not None:
        out["reasoning_effort"] = defaults.get("reasoning_effort")
    else:
        cfg_effort = getattr(config, "reasoning_effort", None)
        out["reasoning_effort"] = cfg_effort if cfg_effort is not None else DEFAULT_REASONING_EFFORT

    # context_limit：用户显式（>0 才生效）> 家族档案 > 全局默认（Config / 131072）
    explicit_ctx = explicit.get("context_limit")
    if isinstance(explicit_ctx, int) and not isinstance(explicit_ctx, bool) and explicit_ctx > 0:
        out["context_limit"] = explicit_ctx
    elif defaults.get("context_limit") is not None:
        out["context_limit"] = defaults.get("context_limit")
    else:
        cfg_ctx = int(getattr(config, "context_limit", 0) or 0)
        out["context_limit"] = cfg_ctx if cfg_ctx > 0 else DEFAULT_CONTEXT_LIMIT
    return out


def profile_startup_line(model_id: str, config: object | None = None) -> str:
    """启动日志行（CLI/TUI 共用）：[模型档案] 名称（来源）。"""
    prof, source = resolve_model_profile(model_id, config)
    return f"[模型档案] {prof.name}（{source}）"


def profile_doctor_line(model_id: str, config: object | None = None) -> str:
    """/doctor 行：模型档案: 名称（来源）。"""
    prof, source = resolve_model_profile(model_id, config)
    return f"模型档案:   {prof.name}（{source}）"


def profile_token(model_id: str, mode: str, config: object | None = None) -> str:
    """档案内容指纹（供 agent._HARNESS_REGISTERED 去重）：内容变化 → token 变化 → 重注册。

    coding 模式 suffix/覆盖由常量承载（与本函数无关），token 仅取 "coding"；
    助手模式取解析后档案的 (name, source, suffix, overrides) 稳定摘要——用户
    增删改 model.profiles 即令 token 变化，触发 harness 重注册（#358）。
    """
    if mode == "coding":
        return "coding"
    prof, source = resolve_model_profile(model_id, config)
    payload = json.dumps(
        [prof.name, source, prof.prompt_suffix, prof.tool_description_overrides],
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]