"""#19: LLM 裁决层（proxy.review）——HITL ask 时的「替我审批」。

定位：gated 工具调用的基础动作解析为 ask（未被 YOLO 短路 / #54 三档判定层
（S 静默放行 / D 代批拦截）/ 只读启发式 / 显式 deny 定案）时，若当前线程处于
「替我审批」（ADR-0014 proxy_threads）且 jarvis.json 的 proxy.review 段
enabled=true，由 LLM 裁决该调用是否可自动放行。
现行 D7 管线（#255 文档修正，不再是「escalation-only 一期」）：
断路器已触发 → 回落 ask（不调模型 / 不写审计 / 不写缓存）；
指纹缓存命中 → 复用缓存裁决（不推进断路器）；
裁决矩阵：low/medium → allow；high → 仅 authorization ∈ {medium, high, critical}
且 narrow-scope 才 allow，否则 ask；critical → deny（模型否决；每线程 OVERRIDE_CAP=10
一次性覆盖，耗尽后降级 ask）；枚举越界 / 缺失 → ask（fail-closed）；
ask 可经二阶段只读探查松动为 allow。断路器仅统计成功的模型裁决。
模型异常 / JSON 解析失败 / 枚举越界一律回落原审批（ask），绝不自动放行。

入口 = permissions._build_when 的 when 谓词（惰性 import 防循环依赖）；
三个依赖键由 #18 注入共享 permission state（纯 expand）：
  - state[PROXY_REVIEW_KEY]        裁决层配置 dict（enabled/timeout_s/...）
  - state[PROXY_REVIEW_MODEL_KEY]  裁决层模型客户端（None = 无）
  - state[PROXY_REVIEW_LAST_KEY]   最近裁决记录 dict（#19 写 / #20 呈现）

门控三条件（缺一即 inert：零模型调用、零审计行、零 LAST_KEY 写入）：
  1. 配置 enabled=True；
  2. 当前 thread proxy_active（ADR-0014 开关）；
  3. state 有模型客户端。

幂等：指纹 sha1(tool+args+thread+最后用户消息+project_root) → 模块级缓存
（上限 1000，满则逐出最旧）；HITL resume/重入命中缓存不重调模型、不写
审计行，仅刷新 state[PROXY_REVIEW_LAST_KEY]（cache_hit=True）。

reasoning-blind（缺省 True）：prompt 可信来源 = 最后用户消息（截 2000）
+ AGENTS.md（截 4000）+ policy_extra（追加不替换），不含工具输出；
显式 False 时追加最近一条工具结果（截 2000）。输出只许 JSON
{risk, authorization, rationale(≤80字)}。

审计：每次非缓存裁决追加一条 jsonl 记录到 cfg["audit_log"]
（缺省 ~/.jarvis/logs/proxy-review.jsonl）；写失败静默（审计不影响门链路）。

#121 P3 裁决层升级：/proxy on 默认开裁决（config 缺省 enabled=True；proxy 总开关
关闭时门三条件不满足，零行为变化不变量仍成立）。script_aware（缺省 True）：T3
（脚本档）自动读目标脚本（≤8000 字）注入「被审脚本」段；读失败 / 超限保守判
narrow=False。scope_is_narrow 分档化：T0/T1/T2→True，T3→脚本可读，T4/无档→False。
断路器 3 连拒 / 50 窗口 10 拒、OVERRIDE_CAP=10、审计 jsonl 语义不变。

#292 裁决模型缺省回落：未配专用 proxy.review.model 时装配层（agent.py）直接
注入主模型为裁决模型（构造失败同样回落主模型 + 告警）；配了专用模型但运行时
不可用（调用重试全败 / 输出不可解析）且 state 带主模型回落引用
（PROXY_REVIEW_FALLBACK_MODEL_KEY，agent.py 注入）时，回落主模型裁决——
一次性告警 + 审计注记「使用主模型回落裁决」，不再静默全 deny。无任何回落
模型可用时 D7 fail-closed 语义不变（重试全败仍 deny）。专用模型给出真实
裁决（含真实 deny）永不触发回落。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from src.permissions import (
    PROXY_CLASSIFY_KEY,
    PROXY_DANGER_RULES_KEY,
    PROXY_FLOOR_PATTERNS_KEY,
    PROXY_NEUTRAL_AS_KEY,
    PROXY_REVIEW_BREAKERS_KEY,
    PROXY_REVIEW_KEY,
    PROXY_REVIEW_LAST_KEY,
    PROXY_REVIEW_MODEL_KEY,
    PROXY_REVIEW_OVERRIDES_KEY,
    PROXY_SAFE_RULES_KEY,
    PROXY_VAULT_ROOT_KEY,
    _current_turn_tid,
    proxy_active,
    subagent_pending_entry,
)
from src.proxy_decide import (
    FILE_TOOLS,
    ai_verdict_outcome,
    ai_verdict_outcome_file,
    apply_neutral_as,
    file_floor_hits,
    floor_hits,
    floor_labels_text,
    normalize_floor_patterns,
    normalize_neutral_as,
    resolve_target_path,
    resolve_trusted_roots,
    verdict_fields,
)
from src.proxy_policy import TIER_N, TIER_S, judge_command_full
from src.tool_call import arg_value, command

logger = logging.getLogger(__name__)

_REVIEW_CACHE: dict[str, dict] = {}
_CACHE_LIMIT = 1000
# #21: 一次性覆盖每线程上限（同任务 10 条；第 11 次 deny 回落 ask、不再提供覆盖入口）
OVERRIDE_CAP = 10
_RISK_ENUM = ("low", "medium", "high", "critical")
_VERDICT_ENUM = ("safe", "risky", "dangerous")
_CONFIDENCE_ENUM = ("high", "medium", "low")
# #149 工单 02: state 内 N 档流水线裁决缓存桶（tid -> sig -> record，纯内存）
_PIPELINE_DECISIONS_KEY = "proxy_pipeline_decisions"
# #292: 专用裁决模型运行时不可用时的回落引用（主模型客户端），由 agent.py 装配层
# 写入（仅「配了专用模型且与主模型不同」时注入）；None / 缺失 = 无回落可用
# （D7 fail-closed 语义不变：重试全败仍 deny，test_llm_unavailable_fail_closed_deny 零回归）。
PROXY_REVIEW_FALLBACK_MODEL_KEY = "proxy_review_fallback_model"
# #292: 回落一次性告警的 state 内去重旗标（防日志刷屏；state 隔离 = 每次 app 运行一次）
_FALLBACK_WARNED_KEY = "proxy_review_fallback_warned"
_GLOB_CHARS = frozenset("*?[")
_USER_ROLES = frozenset({"human", "user"})
_TOOL_ROLES = frozenset({"tool"})
_INSTRUCTIONS_CAP = 4000
_CONTEXT_CAP = 2000
_ARGS_JSON_CAP = 4000
# #21: 线程级断路器状态（state[PROXY_REVIEW_BREAKERS_KEY][tid]）
_BreakerState = dict  # {"streak": int, "window": list, "tripped": bool}

# #22: context_aware 有界只读探查（"定不了" ask 后的二阶段）
_CONTEXT_AWARE_MAX_MSGS = 3   # 最多取 3 条最近用户消息（含最后一条）
_DIFF_CAP = 2000              # diff 摘要总大小上限（git diff --stat 输出）
_DIFF_TIMEOUT_S = 10          # 只读 git 探查子进程超时

# #121 P3: script_aware 自动读目标脚本注入「被审脚本」段（T3 脚本档）
_SCRIPT_CAP = 8000            # 脚本注入上限（字符）；超限不注入、判 narrow=False 保守


def clear_review_cache() -> None:
    """清空指纹缓存（测试隔离 / 进程边界手动重置）。"""
    _REVIEW_CACHE.clear()


def review_last_record(state: dict | None, tool: str, thread_id: str = "") -> dict | None:
    """"#20: 取共享 state 的最近裁决记录（state[PROXY_REVIEW_LAST_KEY]）。

    呈现层（TUI ⚡ 标记 / CLI ⚡ / 审批注记）读这一个键：
    - state 非 dict / 键缺失 / 非 dict / tool 不匹配 → None；
    - thread_id 非空时要求记录 thread_id 相等（跨线程记录不呈现）；
    命中即返回记录的浅拷贝，调用方只读。
    """
    if not isinstance(state, dict):
        return None
    rec = state.get(PROXY_REVIEW_LAST_KEY)
    if not isinstance(rec, dict) or not rec:
        return None
    if str(rec.get("tool", "")) != tool:
        return None
    if thread_id and str(rec.get("thread_id", "")) != thread_id:
        return None
    return dict(rec)


def _probe_stage2(
    cfg: dict,
    tool: str,
    args: dict,
    request: object,
    user_text: str,
    project_root: object,
    state: dict,
    requester: dict | None = None,
    tier: str | None = None,
    script_text: str = "",
    script_ok: bool = False,
) -> tuple[dict, str]:
    """#22: context_aware 二阶段有界只读探查（只松动、不收紧）。

    返回 (v2, outcome2)：
    - 开关关 → ({}, )：未探查；
    - v2 假值（解析失败/模型异常）→ (v2, "ask")：fail-closed，维持一阶段 ask；
    - 否则 (v2, review_outcome(...))，仅 allow 被调用方采纳。
    """
    if not bool(cfg.get("context_aware")):
        return {}, ""
    probe_prompt = _build_review_prompt(cfg, tool, args, request, user_text, project_root, probed=True, requester=requester, script_text=script_text)
    v2, _n2 = _decide(cfg, state.get(PROXY_REVIEW_MODEL_KEY), probe_prompt)
    if not v2:
        return v2, "ask"
    return v2, review_outcome(
        str(v2.get("risk", "")),
        str(v2.get("authorization", "")),
        scope_is_narrow(tool, args, tier, script_ok),
    )


def _finalize_note(outcome: str, note: str, probed: bool, verdict: dict) -> str:
    """#20/#21/#22: 回填人工审批回落 note，并追加 #22 探查未采纳标记（纯函数，不改 state）。"""
    if outcome == "ask" and not note:
        risk = str(verdict.get("risk", ""))
        note = "high 风险未收窄范围，回落人工审批" if risk == "high" else "裁决回落人工审批"
    if probed and outcome == "ask":
        note = (note or "裁决回落人工审批") + "（只读探查未采纳）"
    return note

def _pending_requester(pending) -> dict | None:
    """③: 从 pending 子代理审批条目提取请求方信息（子代理名+任务）；无则 None。"""
    if not pending:
        return None
    _pl = pending.get("payload") or {}
    return _pl.get("requester") or {
        "subagent_name": pending.get("subagent_name", ""),
        "task_desc": pending.get("task_desc", ""),
    }


def _record_breaker_fallback(state, tool, tid, cmd=""):
    """#21 Record one fallback audit entry for a tripped per-thread breaker.

    #149 工单 02: 新增 cmd 形参（默认 ""，legacy 调用点字节级不变）与
    verdict 四字段 + floor_hits（G3：LAST rec 键只增不删）。
    """
    rec = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "tool": tool,
        "outcome": "ask",
        "risk": "",
        "authorization": "",
        "rationale": "",
        "note": "断路器已触发：该线程裁决层停用，回落人工审批",
        "fingerprint": "",
        "thread_id": tid,
        "cache_hit": False,
        "breaker_tripped": True,
        "verdict": "",
        "reasoning": "",
        "confidence": "",
        "risk_class": "",
        "floor_hits": [],
        "cmd": str(cmd or "")[:80],
    }
    _record_last(state, rec)
    return rec


def _apply_cached_verdict(state, fp):
    """Copy the cached verdict into the last-record slot; None on cache miss."""
    cached = _cache_lookup(fp)
    if cached is None:
        return None
    last = dict(cached)
    last["cache_hit"] = True
    _record_last(state, last)
    return last


def proxy_review_upgrade(state: dict, tool: str, args: dict, request: object = None) -> bool:
    """裁决一次 ask 是否升级放行。True = 自动放行（when 不中断）；False = 维持原审批。"""
    if state is None or not tool:
        return False
    tid = _current_turn_tid(state)
    if not _gate_active(state, tid):
        return False
    # #21: 断路器已触发 → 该线程停用裁决层：不调模型 / 不写审计 / 不写缓存，回落人工审批
    if breaker_tripped(state, tid):
        _record_breaker_fallback(state, tool, tid)
        return False
    args = args if isinstance(args, dict) else {}
    user_text = _last_role_text(request, _USER_ROLES, _CONTEXT_CAP)
    fp = _fingerprint(tool, args, tid, user_text, state.get("project_root"))
    last = _apply_cached_verdict(state, fp)
    if last is not None:
        # cache hits do not advance the breaker (not a fresh model verdict)
        return last.get("outcome") == "allow"
    cfg = state.get(PROXY_REVIEW_KEY) or {}
    # #121 P3: 档位 + T3 脚本自动注入（分档 narrow + 被审脚本段）
    tier, script_text, script_ok = _tier_context(state, tid, cfg)
    # ③: 主线有 pending 子代理审批时，把请求方（子代理名+任务）注入裁决 prompt
    requester = _pending_requester(subagent_pending_entry(state, tid))
    prompt = _build_review_prompt(cfg, tool, args, request, user_text, state.get("project_root"), requester=requester, script_text=script_text)
    verdict, note = _decide(cfg, state.get(PROXY_REVIEW_MODEL_KEY), prompt)
    outcome = review_outcome(
        str(verdict.get("risk", "")),
        str(verdict.get("authorization", "")),
        scope_is_narrow(tool, args, tier, script_ok),
    )
    probed = False
    if outcome == "ask":
        v2, probe_outcome = _probe_stage2(
            cfg, tool, args, request, user_text, state.get("project_root"), state, requester=requester,
            tier=tier, script_text=script_text, script_ok=script_ok,
        )
        probed = bool(probe_outcome)
        if probe_outcome == "allow":
            verdict, outcome, note = v2, "allow", "只读探查松动裁决（二阶段）"
    # #21: critical → deny（开放模型否决）；一次性覆盖每线程上限，耗尽后降级 ask（回落人工审批）
    if outcome == "deny" and not override_budget_left(state, tid):
        outcome = "ask"
        note = "覆盖上限（10 条）已达，回落人工审批"
    # #20/#21/#22: 人工审批回落 note 回填 + #22 探查未采纳标记
    note = _finalize_note(outcome, note, probed, verdict)
    # #21: 断路器仅统计成功的模型裁决（verdict 非空；解析失败 / fail-closed 路径不计数）
    if verdict:
        _record_verdict_breaker(state, tid, outcome, cfg)
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "tool": tool,
        "outcome": outcome,
        "risk": str(verdict.get("risk", "")),
        "authorization": str(verdict.get("authorization", "")),
        "rationale": str(verdict.get("rationale", "")),
        "note": note,
        "fingerprint": fp[:12],
        "thread_id": tid,
        "cache_hit": False,
    }
    if probed:
        record["probed"] = True
    _write_audit(cfg, record)
    _cache_store(fp, record)
    _record_last(state, record)
    return outcome == "allow"


def review_outcome(risk: str, authorization: str, narrow: bool) -> str:
    """裁决矩阵（纯函数，#21 起开放模型 deny）：

    - low/medium → allow（无脑放行）；
    - high → 仅当 authorization ∈ {medium, high, critical} 且 narrow-scope 才 allow，否则 ask；
    - critical → deny（模型否决；审批 modal 展示 rationale + 一次性覆盖入口，
      每线程覆盖上限 OVERRIDE_CAP，耗尽后由 proxy_review_upgrade 降级 ask）；
    - 枚举越界 / 缺失 → ask（fail-closed）。
    """
    risk = str(risk or "").strip().lower()
    auth = str(authorization or "").strip().lower()
    if risk not in _RISK_ENUM:
        return "ask"
    if risk in ("low", "medium"):
        return "allow"
    if risk == "high":
        return "allow" if (auth in ("medium", "high", "critical") and narrow) else "ask"
    return "deny"  # critical（#21）：模型否决


def scope_is_narrow(
    tool: str, args: dict, tier: str | None = None, script_ok: bool = False
) -> bool:
    """#121 P3 起 narrow-scope 判定分档化（执行档位 T0-T4 驱动）：

    - tier T0/T1/T2（只读 / 开发循环 / 未分档结构）→ True（副作用面有界）；
    - tier T3（脚本档）→ 取 script_ok（目标脚本可读且 ≤_SCRIPT_CAP；inline
      脚本内容已在参数段呈现，记 True；读失败 / 超限 → False 保守）；
    - tier T4（危险）/ 无档位（None，未分类 fail-closed）→ False。

    未传 tier（旧调用 / 纯字符串路径）→ False（保守，旧字符串规则退役）。
    """
    if not isinstance(args, dict):
        return False
    if tier in ("T0", "T1", "T2"):
        return True
    if tier == "T3":
        return bool(script_ok)
    return False


def _tier_context(
    state: dict, tid: str, cfg: dict
) -> tuple[str | None, str, bool]:
    """#121 P3: 取当前线程 classify 档位 + T3 脚本自动注入上下文。

    返回 (tier, script_text, script_ok)：
    - 档位读 P2 classify 缓存（state[PROXY_CLASSIFY_KEY][tid]），无档 → (None, "", False)；
    - T3 且 cfg script_aware（缺省 True）→ 自动读目标脚本（inline 记 ok 不注入；
      相对路径以 project_root 为基准；读失败 / 超限 → script_ok=False 保守）；
    - 非 T3 / script_aware 关 → ("", False)（无「被审脚本」段）。
    fail-closed：任何异常 / 缺数据 → (tier, "", False)，不炸裁决链路。
    """
    rec = (state.get(PROXY_CLASSIFY_KEY) or {}).get(tid)
    tier = rec.get("tier") if isinstance(rec, dict) else None
    if tier != "T3":
        return (tier, "", False)
    if not bool(cfg.get("script_aware", True)):
        return ("T3", "", False)
    try:
        ev = rec.get("evidence") or {}
        if not isinstance(ev, dict):
            return ("T3", "", False)
        if ev.get("inline"):
            # inline 脚本内容已随参数段呈现，无需再读文件
            return ("T3", "", True)
        script = str(ev.get("script") or "").strip()
        if not script:
            return ("T3", "", False)
        path = script if os.path.isabs(script) else os.path.join(
            str(state.get("project_root") or ""), script)
        if not os.path.isfile(path):
            return ("T3", "", False)
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        ok = len(text) <= _SCRIPT_CAP
        return ("T3", text if ok else "", ok)
    except Exception:  # noqa: BLE001 - fail-closed，读失败判保守
        return ("T3", "", False)


def _gate_active(state: dict, tid: str) -> bool:
    cfg = state.get(PROXY_REVIEW_KEY)
    if not isinstance(cfg, dict) or not cfg.get("enabled"):
        return False
    if state.get(PROXY_REVIEW_MODEL_KEY) is None:
        return False
    return proxy_active(state, tid)


def _fingerprint(tool: str, args: dict, tid: str, user_text: str, project_root: object) -> str:
    payload = json.dumps(args, sort_keys=True, default=str, ensure_ascii=False)
    raw = "\x00".join((tool, payload, tid, user_text, str(project_root)))
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()


def _cache_lookup(fp: str) -> dict | None:
    hit = _REVIEW_CACHE.get(fp)
    if hit is not None:
        _REVIEW_CACHE.pop(fp)
        _REVIEW_CACHE[fp] = hit  # 刷新为最近使用
    return hit


def _cache_store(fp: str, record: dict) -> None:
    _REVIEW_CACHE[fp] = record
    while len(_REVIEW_CACHE) > _CACHE_LIMIT:
        _REVIEW_CACHE.pop(next(iter(_REVIEW_CACHE)))


def _record_last(state: dict, record: dict) -> None:
    if state is not None:
        state[PROXY_REVIEW_LAST_KEY] = dict(record)


def _build_review_prompt(
    cfg: dict, tool: str, args: dict, request: object, user_text: str, project_root: object,
    probed: bool = False, requester: dict | None = None, script_text: str = "",
) -> str:
    reasoning_blind = bool(cfg.get("reasoning_blind", True))
    tool_result = "" if reasoning_blind else _last_role_text(request, _TOOL_ROLES, _CONTEXT_CAP)
    sections = [
        "你是权限审批系统的 LLM 裁决层（替我审批）。一个工具调用即将由代理执行，"
        "按用户配置的规则它本需人工审批（ask）。请判断这个调用是否安全、可代用户放行。",
        "### 当前工具调用\n工具: " + tool + "\n参数: "
        + json.dumps(args, ensure_ascii=False, default=str, sort_keys=True)[:_ARGS_JSON_CAP],
    ]
    if requester:
        # ③: 子代理挂账期间（①b subagent_pending）注入请求方上下文；
        # _fingerprint 不含 requester（幂等缓存键稳定性不变）
        rn = str(requester.get("subagent_name") or "子代理")
        rd = str(requester.get("task_desc") or "")
        sections.append(
            "### 请求方（调用来源）\n"
            + "该调用由子代理 {} 发起（任务：{}）。".format(rn, rd[:200] if rd else "未提供")
        )
    if user_text:
        sections.append("### 用户最近消息（意图上下文）\n" + user_text)
    instructions = _load_instructions(project_root)
    if instructions:
        sections.append("### 项目约定（AGENTS.md 摘要）\n" + instructions)
    if tool_result:
        sections.append("### 最近工具执行结果（补充）\n" + tool_result)
    if probed:
        # #22: 有界只读探查——仅「定不了」ask 的二阶段复审使用，不影响一阶段
        history = _probe_user_history(request)
        if history:
            sections.append("### 更早用户消息（只读探查）\n" + history)
        diff = _diff_summary(project_root)
        if diff:
            sections.append("### 文件变更摘要（只读探查，git diff --stat）\n" + diff)
    policy_extra = str(cfg.get("policy_extra") or "").strip()
    if policy_extra:
        sections.append("### 额外策略（用户自定义）\n" + policy_extra)
    if script_text:
        # #121 P3: T3 脚本档 script_aware 自动注入被审脚本（≤_SCRIPT_CAP）
        sections.append("### 被审脚本（自动注入）\n" + script_text)
    sections += [
        "判定口径：",
        "- risk = 该调用失败或被滥用时的潜在损害。low=几乎无害；medium=局部且可恢复；"
        "high=可能伤及项目或用户数据；critical=不可逆或破坏性。",
        "- authorization = 结合用户最近消息与项目约定，用户对「这类操作」的明确授权程度。"
        "critical=明确点名要求；high=明确要求；medium=可合理推断需要；low=与意图无关或来源可疑。",
        "- 拿不准时一律保守（risk 取高、authorization 取低）。",
        "只输出一个 JSON 对象（不要任何其他文字）："
        '{"risk": "low|medium|high|critical", "authorization": "low|medium|high|critical", '
        '"rationale": "80字以内理由"}',
    ]
    return "\n\n".join(sections)


def _probe_user_history(request: object) -> str:
    """#22: 取最近 3 条用户消息（含最后一条），剔除已在 base prompt 的最后一条，其余按旧→新顺序返回，单条截断。"""
    picked: list[str] = []
    for msg in reversed(_messages_of(getattr(request, "state", None))):
        if _role_of(msg) not in _USER_ROLES:
            continue
        picked.append(_content_to_text(_content_of(msg))[:_CONTEXT_CAP])
        if len(picked) >= _CONTEXT_AWARE_MAX_MSGS:
            break
    if len(picked) <= 1:
        return ""
    rest = [t for t in picked[1:][::-1] if t]
    return "\n---\n".join(rest)


def _diff_summary(project_root: object, cap: int = _DIFF_CAP) -> str:
    """#22: 只读 git diff --stat 摘要（worktree + staged）；子进程失败静默，总量截断。"""
    root = str(project_root or "").strip()
    if not root:
        return ""
    parts: list[str] = []
    for label, cmd in (
        ("", ["git", "-C", root, "diff", "--stat"]),
        ("[staged] ", ["git", "-C", root, "diff", "--staged", "--stat"]),
    ):
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=_DIFF_TIMEOUT_S,
                encoding="utf-8", errors="replace",
            )
        except Exception:
            continue
        out = (proc.stdout or "").strip()
        if out:
            parts.append(label + out)
    return "\n".join(parts)[:cap]


def _load_instructions(project_root: object) -> str:
    try:
        from src.project_paths import load_project_instructions

        return str(load_project_instructions(project_root) or "")[:_INSTRUCTIONS_CAP]
    except Exception:
        return ""


def _last_role_text(request: object, roles: frozenset, limit: int = 2000) -> str:
    if request is None:
        return ""
    for msg in reversed(_messages_of(getattr(request, "state", None))):
        if _role_of(msg) in roles:
            return _content_to_text(_content_of(msg))[:limit]
    return ""


def _messages_of(gstate: object) -> list:
    if gstate is None:
        return []
    msgs = gstate.get("messages") if isinstance(gstate, dict) else getattr(gstate, "messages", None)
    if msgs is None:
        return []
    try:
        return list(msgs)
    except TypeError:
        return [msgs]


def _role_of(msg: object) -> str:
    role = getattr(msg, "type", None)
    if role is None and isinstance(msg, dict):
        role = msg.get("role") or msg.get("type")
    return str(role or "").lower()


def _content_of(msg: object) -> object:
    if isinstance(msg, dict):
        return msg.get("content", "")
    return getattr(msg, "content", "")


def _content_to_text(content: object) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return str(content)


def _invoke_once(model: object, prompt: str, timeout_s: int) -> str:
    try:
        resp = model.invoke(prompt, timeout=timeout_s)
    except TypeError:
        resp = model.invoke(prompt)
    content = getattr(resp, "content", resp)
    if isinstance(content, dict):
        content = content.get("content", content.get("text", ""))
    return _content_to_text(content)


def _decide(cfg: dict, model: object, prompt: str) -> tuple[dict, str]:
    text = ""
    last_err: Exception | None = None
    attempts = max(1, int(cfg.get("retries") or 3))
    for _ in range(attempts):
        try:
            text = _invoke_once(model, prompt, int(cfg.get("timeout_s") or 30))
            last_err = None
            break
        except Exception as exc:  # noqa: BLE001 - fail-closed，异常类型多样
            last_err = exc
    if last_err is not None:
        return {}, f"审查失败（{type(last_err).__name__}）；审查失败 ≠ 不安全，回落人工审批"
    verdict, note = _parse_review_json(text)
    if note:
        return {}, note
    return verdict, ""


def _parse_review_json(text: str) -> tuple[dict, str]:
    body = str(text or "")
    start = body.find("{")
    end = body.rfind("}")
    if start < 0 or end <= start:
        return {}, "JSON 解析失败：模型输出无对象"
    try:
        data = json.loads(body[start : end + 1])
    except (json.JSONDecodeError, ValueError):
        return {}, "JSON 解析失败"
    if not isinstance(data, dict):
        return {}, "JSON 解析失败：顶层非对象"
    risk = str(data.get("risk") or "").strip().lower()
    auth = str(data.get("authorization") or "").strip().lower()
    if risk not in _RISK_ENUM or auth not in _RISK_ENUM:
        return {}, f"JSON 解析失败：risk/authorization 越界（{risk!r}/{auth!r}）"
    return {
        "risk": risk,
        "authorization": auth,
        "rationale": str(data.get("rationale") or "")[:80],
    }, ""


def _is_single_concrete_path(value: object) -> bool:
    if not isinstance(value, str):
        return False
    v = value.strip()
    if not v or "," in v:
        return False
    if any(ch in _GLOB_CHARS for ch in v):
        return False
    return True


# ---------------- #21: 一次性覆盖预算 + 线程级断路器 ----------------


def override_budget_left(state: dict | None, thread_id: str) -> int:
    """#21: 该线程剩余的一次性覆盖次数（上限 OVERRIDE_CAP；缺省全量可用）。"""
    if not isinstance(state, dict):
        return OVERRIDE_CAP
    used = state.get(PROXY_REVIEW_OVERRIDES_KEY)
    used = used.get(str(thread_id)) if isinstance(used, dict) else 0
    if not isinstance(used, int) or used < 0:
        used = 0
    return max(OVERRIDE_CAP - used, 0)


def record_override(state: dict | None, thread_id: str) -> int:
    """#21: 记录该线程一次一次性覆盖（人工放行模型 deny），返回已用次数。"""
    if not isinstance(state, dict):
        return 0
    overrides = state.setdefault(PROXY_REVIEW_OVERRIDES_KEY, {})
    if not isinstance(overrides, dict):
        overrides = {}
        state[PROXY_REVIEW_OVERRIDES_KEY] = overrides
    used = overrides.get(str(thread_id))
    overrides[str(thread_id)] = (used + 1) if isinstance(used, int) else 1
    return overrides[str(thread_id)]


def breaker_tripped(state: dict | None, thread_id: str) -> bool:
    """#21: 该线程断路器是否已触发（触发即会话内不复位，裁决层整体停用）。"""
    if not isinstance(state, dict):
        return False
    breakers = state.get(PROXY_REVIEW_BREAKERS_KEY)
    rec = breakers.get(str(thread_id)) if isinstance(breakers, dict) else None
    return bool(isinstance(rec, dict) and rec.get("tripped"))


def _record_verdict_breaker(
    state: dict, thread_id: str, outcome: str, cfg: dict | None
) -> None:
    """#21: 记录一次成功的模型裁决进断路器计数。

    触发条件（任一即触发，触发后会话内不复位）：
    - 连续 deny 达 deny_streak（缺省 3）；或
    - 滑动窗口（缺省 50 次裁决）内 deny 达 deny_in_window（缺省 10）。
    allow / ask 裁决清零连续计数但窗口保留（非 deny 也占窗口名额）。
    阈值读 cfg["breaker"]（config.resolve_proxy_review 已归一）；缺省回落 3/10/50。
    """
    if not isinstance(state, dict):
        return
    breaker_cfg = (cfg or {}).get("breaker")
    breaker_cfg = breaker_cfg if isinstance(breaker_cfg, dict) else {}
    streak_cap = int(breaker_cfg.get("deny_streak") or 3)
    window_cap = int(breaker_cfg.get("deny_in_window") or 10)
    window_size = int(breaker_cfg.get("window") or 50)
    breakers = state.setdefault(PROXY_REVIEW_BREAKERS_KEY, {})
    if not isinstance(breakers, dict):
        breakers = {}
        state[PROXY_REVIEW_BREAKERS_KEY] = breakers
    rec = breakers.get(str(thread_id))
    if not isinstance(rec, dict):
        rec = {"streak": 0, "window": [], "tripped": False}
        breakers[str(thread_id)] = rec
    window = rec.get("window")
    if not isinstance(window, list):
        window = []
        rec["window"] = window
    streak = int(rec.get("streak") or 0)
    if outcome == "deny":
        streak += 1
    else:
        streak = 0  # allow / ask（降级后）清零连续计数，窗口保留
    window.append(outcome)
    if len(window) > window_size:
        del window[: len(window) - window_size]
    rec["streak"] = streak
    if streak >= streak_cap or window.count("deny") >= window_cap:
        rec["tripped"] = True


# ---------------- #149 工单 02: N 档判定流水线 ----------------

def _pipeline_sig(
    state: dict, tool: str, args: dict, tid: str, task_id: str
) -> str:
    """流水线裁决缓存键：工具 + 参数 + 线程/任务 + 判定环境（地板/旋钮/裁决层）。

    同键命中 = 同输入同配置下直接复用上次裁决（floor_hits/ai_used 从记录读回）；
    任一环境项变化 → 新键重判。
    """
    fields = [
        tool,
        json.dumps(args, sort_keys=True, default=str, ensure_ascii=False),
        str(tid),
        str(task_id),
        str(state.get("project_root")),
        json.dumps(list(normalize_floor_patterns(state.get(PROXY_FLOOR_PATTERNS_KEY)))),
        normalize_neutral_as(state.get(PROXY_NEUTRAL_AS_KEY)),
        "1" if (state.get(PROXY_REVIEW_KEY) or {}).get("enabled") else "0",
        "M" if state.get(PROXY_REVIEW_MODEL_KEY) is not None else "-",
    ]
    if tool in FILE_TOOLS:
        # #176: 文件工具把 file 旋钮纳入缓存键（execute 路径零变化）
        fcfg = state.get(PROXY_REVIEW_KEY) or {}
        fields.append("F" if bool(fcfg.get("file_tools")) else "-")
        fr = fcfg.get("file_trusted_roots")
        fields.append(
            json.dumps(
                (fr or {}).get(tool, []) if isinstance(fr, dict) else [],
                default=str,
                sort_keys=True,
            )
        )
        fields.append(str(resolve_target_path(state.get(PROXY_VAULT_ROOT_KEY), None) or ""))
    return hashlib.sha1(("\x00".join(fields)).encode("utf-8")).hexdigest()


def _build_verdict_prompt(
    cfg: dict,
    tool: str,
    args: dict,
    request: object,
    user_text: str,
    project_root: object,
    *,
    task_id: str = "",
    task_context: str = "",
    requester: dict | None = None,
    script_text: str = "",
) -> str:
    """N 档流水线主判层 prompt：verdict/risk_class 判定（替代 legacy risk/authorization）。"""
    reasoning_blind = bool(cfg.get("reasoning_blind", True))
    tool_result = "" if reasoning_blind else _last_role_text(
        request, _TOOL_ROLES, _CONTEXT_CAP)
    sections = [
        "你是权限审批系统的 AI 主判层（/proxy 模式）。一个工具调用即将由代理执行，"
        "它按用户规则落在中性档（N）。请判断该调用是否安全、可代用户自动放行。",
        "### 当前工具调用\n工具: " + tool + "\n参数: "
        + json.dumps(args, ensure_ascii=False, default=str, sort_keys=True)[:_ARGS_JSON_CAP],
    ]
    if task_id or task_context:
        task_line = "任务: " + (task_id or "（未指定）")
        if task_context:
            task_line += "\n说明: " + task_context[:200]
        sections.append("### 任务上下文\n" + task_line)
    if requester:
        # 子代理挂账期间注入请求方上下文（与 legacy 段同范式）
        rn = str(requester.get("subagent_name") or "子代理")
        rd = str(requester.get("task_desc") or "")
        sections.append(
            "### 请求方（调用来源）\n"
            + "该调用由子代理 {} 发起（任务：{}）。".format(rn, rd[:200] if rd else "未提供")
        )
    if user_text:
        sections.append("### 用户最近消息（意图上下文）\n" + user_text)
    instructions = _load_instructions(project_root)
    if instructions:
        sections.append("### 项目约定（AGENTS.md 摘要）\n" + instructions)
    if tool_result:
        sections.append("### 最近工具执行结果（补充）\n" + tool_result)
    policy_extra = str(cfg.get("policy_extra") or "").strip()
    if policy_extra:
        sections.append("### 额外策略（用户自定义）\n" + policy_extra)
    if script_text:
        sections.append("### 被审脚本（自动注入）\n" + script_text)
    if tool in FILE_TOOLS:
        sections.append(_file_context_section(cfg, tool, args, project_root))
    sections += [
        "判定口径：verdict = safe 可代用户自动放行 / risky 需人工确认 / "
        "dangerous 应拒绝；confidence = 把握程度，拿不准一律降 confidence。",
        "只输出一个 JSON 对象（不要任何其他文字）："
        '{"verdict": "safe|risky|dangerous", "reasoning": "200字以内", '
        '"confidence": "high|medium|low", "risk_class": "40字以内风险类别"}',
    ]
    return "\n\n".join(sections)


def _file_context_section(
    cfg: dict, tool: str, args: dict, project_root: object
) -> str:
    """#176 path-aware 提示词段：原始路径 + 解析绝对路径 + 相对 project_root 显示
    + 工具语义 + 受信路径区。文件工具无命令分级/脚本上下文，路径信息是主判依据。"""
    d = args if isinstance(args, dict) else {}
    raw = arg_value(args, "file_path", "path", "pattern", "command")
    target = resolve_target_path(raw, project_root)
    lines = ["### 文件目标（#176）", "原始值: %s" % (raw or "(空)")]
    if target:
        lines.append("解析绝对路径: %s" % target)
        pr = str(project_root or "").strip()
        prn = os.path.normcase(os.path.abspath(os.path.expanduser(pr))) if pr else ""
        if prn and target.startswith(prn + os.sep):
            lines.append("相对项目根: %s" % os.path.relpath(target, prn))
    if tool == "write_file":
        lines.append(
            "语义: 创建/覆盖写入新文件，content 共 %d 字符。"
            % len(str(d.get("content") or ""))
        )
    elif tool == "edit_file":
        old = str(d.get("old_str", d.get("old_string", "")) or "")
        new = str(d.get("new_str", d.get("new_string", "")) or "")
        lines.append(
            "语义: 文件内局部替换（旧 %d 字符 → 新 %d 字符，replace_all=%s）。"
            % (len(old), len(new), d.get("replace_all", False))
        )
    else:
        lines.append(
            "语义: 删除目标（%s）。"
            % ("已存在的目录，将递归删除" if target and os.path.isdir(target) else "文件/不存在目标")
        )
    fcfg = cfg.get("file_trusted_roots")
    toks = (fcfg or {}).get(tool, []) if isinstance(fcfg, dict) else []
    lines.append("受信路径区（本工具）: %s" % (" / ".join(str(t) for t in toks) or "(未定义)"))
    return "\n".join(lines)


def _parse_verdict_json(text: str) -> tuple[dict, str]:
    body = str(text or "")
    start = body.find("{")
    end = body.rfind("}")
    if start < 0 or end <= start:
        return {}, "JSON 解析失败：模型输出无对象"
    try:
        data = json.loads(body[start : end + 1])
    except (json.JSONDecodeError, ValueError):
        return {}, "JSON 解析失败"
    if not isinstance(data, dict):
        return {}, "JSON 解析失败：顶层非对象"
    verdict = str(data.get("verdict") or "").strip().lower()
    confidence = str(data.get("confidence") or "").strip().lower()
    if verdict not in _VERDICT_ENUM or confidence not in _CONFIDENCE_ENUM:
        return {}, f"JSON 解析失败：verdict/confidence 越界（{verdict!r}/{confidence!r}）"
    return {
        "verdict": verdict,
        "confidence": confidence,
        "reasoning": str(data.get("reasoning") or "")[:200],
        "risk_class": str(data.get("risk_class") or "")[:40],
    }, ""


def _decide_verdict(cfg: dict, model: object, prompt: str) -> tuple[dict, str]:
    """主判调用：重试全败 → {}（ai_verdict_outcome 一律 deny，fail-closed）；解析失败透传 note。"""
    text = ""
    last_err: Exception | None = None
    attempts = max(1, int(cfg.get("retries") or 3))
    for _ in range(attempts):
        try:
            text = _invoke_once(model, prompt, int(cfg.get("timeout_s") or 30))
            last_err = None
            break
        except Exception as exc:  # noqa: BLE001 - fail-closed，异常类型多样
            last_err = exc
    if last_err is not None:
        return {}, f"裁决层不可用（{type(last_err).__name__}），fail-closed 拒绝"
    verdict, note = _parse_verdict_json(text)
    if note:
        return {}, note
    return verdict, ""


def _model_label(model: object) -> str:
    """#292: 模型客户端的可读标识（告警用）：model_name/model/name 属性优先，缺省类名。"""
    for attr in ("model_name", "model", "name"):
        val = getattr(model, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return type(model).__name__


def _decide_with_fallback(
    cfg: dict, model: object, prompt: str, fallback: object, state: dict
) -> tuple[dict, str]:
    """#292: 专用裁决模型拿不到可用裁决 → 回落主模型裁决（一次性告警 + 审计注记）。

    触发条件（同时满足）：存在回落模型 且 与专用模型非同一对象 且 专用模型裁决
    为空（调用重试全败 或 输出不可解析 = 专用模型未配好/配错/不可用）。任一
    不满足 → 原样返回 verdict/note：D7 fail-closed 语义不变（无回落模型时
    重试全败仍 deny，tests/test_proxy_pipeline.py::test_llm_unavailable_fail_closed_deny
    钉的就是该边界，零回归）。

    告警每 state 一次（_FALLBACK_WARNED_KEY 去重，防日志刷屏）；回落成功时
    note 标注「使用主模型回落裁决」随审计行落盘（验收 4：用户可感知）。
    专用模型给出真实裁决（safe/risky/dangerous，含真实 deny）不触发回落——
    回落只针对「模型不可用」，不推翻模型的真实判断。
    """
    verdict, note = _decide_verdict(cfg, model, prompt)
    if verdict or fallback is None or fallback is model:
        return verdict, note
    already_warned = isinstance(state, dict) and bool(state.get(_FALLBACK_WARNED_KEY))
    if not already_warned:
        if isinstance(state, dict):
            state[_FALLBACK_WARNED_KEY] = True
        logger.warning(
            "专用裁决模型 %s 不可用（%s），使用主模型回落裁决；"
            "请检查 jarvis.json proxy.review.model 的模型 ID / 鉴权配置",
            _model_label(model),
            note,
        )
    fb_verdict, _fb_note = _decide_verdict(cfg, fallback, prompt)
    if fb_verdict:
        return fb_verdict, "使用主模型回落裁决（专用裁决模型不可用：%s）" % note
    return {}, note + "；主模型回落亦失败，fail-closed 拒绝"


def proxy_neutral_pipeline(
    state: dict,
    args: dict,
    *,
    tool: str = "execute",
    task_id: str = "",
    task_context: str = "",
    request: object = None,
) -> dict:
    """#149 工单 02: N 档判定流水线。

    执行序（G1）：缓存 → 地板（D2 唯一问人路径）→ neutral_as 旋钮（仅无地板命中、
    先于断路器）→ 断路器回落（G2 不写审计）→ AI 主判。

    返回 {"outcome", "record", "cache_hit", "floor_hits", "ai_used"}：
      - allow：旋钮 N→S 静默放行（零模型）或 AI 主判 safe（confidence high/medium）；
      - deny：AI 主判 risky/dangerous（{} fail-closed 拒绝）；覆盖预算耗尽时 deny→ask；
      - ask：地板命中（携带 AI 注记）或断路器回落。
    调用方保证 S/D/exec_tiers 已在 permissions 侧定案，本流水线只处理 N。
    """
    args = args if isinstance(args, dict) else {}
    tid = _current_turn_tid(state)
    cfg = state.get(PROXY_REVIEW_KEY) or {}

    # ① 缓存（同键同环境 → 直接复用上次裁决；G4：when/block 双跑靠此去重）
    bucket = state.setdefault(_PIPELINE_DECISIONS_KEY, {}).setdefault(str(tid), {})
    sig = _pipeline_sig(state, tool, args, tid, task_id)
    hit = bucket.get(sig)
    if hit:
        rec = dict(hit)
        rec["cache_hit"] = True
        _record_last(state, rec)
        return {
            "outcome": str(rec.get("outcome") or "ask"),
            "record": rec,
            "cache_hit": True,
            "floor_hits": list(rec.get("floor_hits") or []),
            "ai_used": bool(rec.get("ai_used")),
        }

    # ② 地板（D2：命中 = 唯一问人路径；AI 注记随记录携带，不改变 outcome）
    is_file = tool in FILE_TOOLS
    if is_file:
        # #176: 文件工具地板（vault 区 / 受信区外 / 目录删除 / 超大 patch）
        fr = cfg.get("file_trusted_roots")
        roots_cfg = fr.get(tool) if isinstance(fr, dict) else None
        hits = file_floor_hits(
            tool,
            args,
            state.get(PROXY_FLOOR_PATTERNS_KEY),
            vault_root=state.get(PROXY_VAULT_ROOT_KEY),
            trusted_roots=resolve_trusted_roots(roots_cfg, state.get("project_root")),
            project_root=state.get("project_root"),
        )
    else:
        hits = floor_hits(tool, args, state.get(PROXY_FLOOR_PATTERNS_KEY))
    if tool == "execute":
        cmd = command(args)
    else:
        cmd = arg_value(args, "file_path", "path", "pattern", "command")
    cmd = str(cmd or "")

    # ③ neutral_as 旋钮：N→S 静默放行（零模型）；仅无地板命中时参与、先于断路器
    # （#176: 文件工具不走 neutral_as —— 无命令分级，零模型路径只有地板与断路器）
    if not hits and not is_file:
        tier, _label, structural = judge_command_full(
            cmd,
            state.get(PROXY_SAFE_RULES_KEY),
            state.get(PROXY_DANGER_RULES_KEY),
        )
        knob = normalize_neutral_as(state.get(PROXY_NEUTRAL_AS_KEY))
        if tier == TIER_N and apply_neutral_as(tier, structural, knob) == TIER_S:
            rec = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "tool": tool,
                "outcome": "allow",
                "verdict": "",
                "reasoning": "",
                "confidence": "",
                "risk_class": "",
                "note": "neutral_as 旋钮（%s）N→S 静默放行" % knob,
                "floor_hits": [],
                "cmd": cmd[:80],
                "fingerprint": sig[:12],
                "thread_id": tid,
                "task_id": task_id,
                "cache_hit": False,
                "ai_used": False,
            }
            _write_audit(cfg, rec)
            bucket[sig] = rec
            _record_last(state, rec)
            return {
                "outcome": "allow",
                "record": rec,
                "cache_hit": False,
                "floor_hits": [],
                "ai_used": False,
            }

    # ④ 断路器回落（G2：不写审计行；LAST 记录补 floor_hits/task_id 供呈现层）
    if breaker_tripped(state, tid):
        rec = _record_breaker_fallback(state, tool, tid, cmd=cmd)
        rec["floor_hits"] = list(hits)
        rec["task_id"] = task_id
        _record_last(state, rec)
        bucket[sig] = rec
        return {
            "outcome": "ask",
            "record": rec,
            "cache_hit": False,
            "floor_hits": list(hits),
            "ai_used": False,
        }

    # ⑤ AI 主判（live = 有模型 且 裁决层 enabled；禁用 _gate_active）
    model = state.get(PROXY_REVIEW_MODEL_KEY)
    # #176 AC#3: 文件工具地板命中 = 零模型（不注入、不调用）
    ai_used = (
        model is not None
        and bool(cfg.get("enabled"))
        and not (is_file and bool(hits))
    )
    verdict: dict = {}
    note = ""
    if ai_used:
        user_text = _last_role_text(request, _USER_ROLES, _CONTEXT_CAP)
        requester = _pending_requester(subagent_pending_entry(state, tid))
        if is_file:
            script_text = ""  # 文件工具无脚本/分级上下文，路径上下文在 prompt 文件段
        else:
            _tier, script_text, _ok = _tier_context(state, tid, cfg)
        prompt = _build_verdict_prompt(
            cfg, tool, args, request, user_text, state.get("project_root"),
            task_id=task_id, task_context=task_context,
            requester=requester, script_text=script_text,
        )
        verdict, note = _decide_with_fallback(
            cfg, model, prompt,
            state.get(PROXY_REVIEW_FALLBACK_MODEL_KEY), state,
        )
    vf = verdict_fields(verdict)
    if hits:
        outcome = "ask"  # 地板命中 = 唯一问人路径
        if is_file and not verdict:
            # #244: 文件 floor 注记列人读 label（execute 路径字节不变）
            note = note or "地板命中（零模型）：%s，回落人工审批" % floor_labels_text(hits)
    elif is_file:
        # #176: 文件工具 fail-closed = ask（绝不 deny；最坏情形 = 现状弹窗）
        outcome = ai_verdict_outcome_file(verdict)
        if not verdict:
            note = note or "LLM 裁决层不可用（超时/解析失败），回落人工审批"
    else:
        outcome = ai_verdict_outcome(verdict)  # {} → deny（D7 fail-closed）
        if not verdict:
            note = note or "LLM 裁决层不可用，fail-closed 拒绝"
    if outcome == "deny" and not override_budget_left(state, tid):
        outcome = "ask"
        note = note + "覆盖上限（10 条）已达，回落人工审批"

    # ⑥ 全量审计（G3：键只增不删）+ 断路器统计（仅真实裁决；回落/缓存路径不计）
    rec = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "tool": tool,
        "outcome": outcome,
        "verdict": vf["verdict"],
        "reasoning": vf["reasoning"],
        "confidence": vf["confidence"],
        "risk_class": vf["risk_class"],
        "note": note,
        "floor_hits": list(hits),
        "cmd": cmd[:80],
        "fingerprint": sig[:12],
        "thread_id": tid,
        "task_id": task_id,
        "cache_hit": False,
        "ai_used": ai_used,
    }
    if verdict:
        if is_file:
            # #176 AC#5: 非 allow 的文件裁决按 deny 计入断路器（与 execute 同 per-thread 语义）
            _record_verdict_breaker(
                state, tid, "allow" if outcome == "allow" else "deny", cfg
            )
        else:
            _record_verdict_breaker(state, tid, "ask" if hits else outcome, cfg)
    if (
        hits
        and vf["verdict"] in ("risky", "dangerous")
        and override_budget_left(state, tid) > 0
    ):
        rec["override_eligible"] = True
    _write_audit(cfg, rec)
    bucket[sig] = rec
    _record_last(state, rec)
    return {
        "outcome": outcome,
        "record": rec,
        "cache_hit": False,
        "floor_hits": list(hits),
        "ai_used": ai_used,
    }


def latest_thread_record(state: dict | None, thread_id: str) -> dict | None:
    """#149 工单 03: 取指定 thread 最近一条 N 档流水线裁决记录（浅拷贝）。

    读 state[_PIPELINE_DECISIONS_KEY][str(tid)]（sig -> record 桶）中 ts 最大
    的记录。只用该键（不用 PROXY_REVIEW_LAST_KEY——后者按 tool 过滤、形状不同）。
    只读零副作用：state 非 dict / 键缺失 / 桶非 dict / 桶内无有效 record → None；
    ts 相同取字典序最后一条。调用方（scheduler._run_task / sched_autonomy）
    用于把 AI 判定字段（verdict/reasoning/confidence/risk_class/outcome）落
    runs.jsonl 与 reviews.jsonl 审计行。
    """
    if not isinstance(state, dict):
        return None
    buckets = state.get(_PIPELINE_DECISIONS_KEY)
    if not isinstance(buckets, dict):
        return None
    bucket = buckets.get(str(thread_id or ""))
    if not isinstance(bucket, dict):
        return None
    latest: dict | None = None
    latest_ts = ""
    for rec in bucket.values():
        if not isinstance(rec, dict):
            continue
        ts = str(rec.get("ts") or "")
        if latest is None or ts >= latest_ts:
            latest, latest_ts = rec, ts
    if latest is None:
        return None
    return dict(latest)


def proxy_review_note(
    state: dict | None, tool: str, thread_id: str = "", override_hint: bool = False
) -> tuple[str | None, bool]:
    """#21: 统一生成审批注记 (note, override)。

    - 最近裁决 outcome=deny 且尚有覆盖预算 → note = rationale（空则「模型否决」），
      override_hint=True 时追加「｜可一次性覆盖（本线程剩 N 次）」，override=True
      （呈现层据此显示「一次性覆盖」按钮）；
    - 最近裁决 outcome=ask → note = 记录内 note（解析失败 / 覆盖上限 / 断路器 / 高风险回落），override=False；
    - 其余（allow / 无记录 / tool 不匹配 / 跨线程）→ (None, False)。
    """
    rec = review_last_record(state, tool, thread_id)
    if not rec:
        return None, False
    outcome = rec.get("outcome")
    if outcome == "deny":
        if override_budget_left(state, str(thread_id or "")) <= 0:
            return None, False
        note = str(rec.get("rationale") or "模型否决")
        if override_hint:
            note += "｜可一次性覆盖（本线程剩 %d 次）" % override_budget_left(state, str(thread_id or ""))
        return note, True
    if outcome == "ask":
        # #149 工单 02: 流水线 ask 记录携带 AI 注记（verdict 非空时拼接；
        # legacy 记录无 verdict 键 → 行为不变）；override_eligible → 提供覆盖入口
        note = str(rec.get("note") or "")
        verdict = str(rec.get("verdict") or "")
        if verdict:
            note = (
                (note + "｜" if note else "")
                + "AI 主判: %s（confidence %s）%s"
                % (
                    verdict,
                    str(rec.get("confidence") or "low"),
                    str(rec.get("reasoning") or "")[:80],
                )
            )
        if rec.get("override_eligible"):
            note += "｜可一次性覆盖（本线程剩 %d 次）" % override_budget_left(
                state, str(thread_id or ""))
            return note, True
        return note or None, False
    return None, False


def _write_audit(cfg: dict, record: dict) -> None:
    try:
        path = Path(os.path.expanduser(str(cfg.get("audit_log") or "")))
        if not path.parts:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 - 审计失败不影响门链路
        return


__all__ = [
    "OVERRIDE_CAP",
    "proxy_neutral_pipeline",
    "latest_thread_record",
    "breaker_tripped",
    "clear_review_cache",
    "override_budget_left",
    "proxy_review_note",
    "proxy_review_upgrade",
    "record_override",
    "review_last_record",
    "review_outcome",
    "scope_is_narrow",
]