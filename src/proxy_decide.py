# #149 工单 01：代理决策核心纯函数层（地板清单 / neutral_as 旋钮 / 任务字段解析 /
# AI 主判 / 审计行 schema）。
#
# 零行为变更：本模块只被 工单 02（N 分支接入）、工单 03（调度层消费）读取；
# strict 任务 + 旋钮 n = 现状字节级不变（D6 红线）。
from __future__ import annotations

import fnmatch
from datetime import datetime, timezone

from src.proxy_policy import (
    TIER_N,
    TIER_S,
    _check_fetch_pipe_exec,
    _split_statements,
)
from src.tool_call import arg_value, command

# D2 地板清单：唯一问人路径。5 个种子族；jarvis.json proxy.floor_patterns 可增删。
FLOOR_PIPE_ALIAS = "pipe:download|exec"
FLOOR_VAULT_ALIAS = "vault:write"
FLOOR_STRUCTURAL_ALIASES = frozenset({FLOOR_PIPE_ALIAS, FLOOR_VAULT_ALIAS})

_FLOOR_SEEDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("rm-rf", (
        "rm -rf *",
        "rm -fr *",
        "rm -Rf *",
        "rm -f -r *",
        "rm -r -f *",
        "Remove-Item -recurse *",
    )),
    ("git-push-force", (
        "git push -f *",
        "git push --force *",
        "git push --force-with-lease *",
    )),
    ("sudo", (
        "sudo *",
        "runas *",
    )),
    ("pipe-exec", (FLOOR_PIPE_ALIAS,)),
    ("vault-write", (FLOOR_VAULT_ALIAS,)),
)

DEFAULT_FLOOR_PATTERNS: tuple[str, ...] = tuple(
    p for _label, pats in _FLOOR_SEEDS for p in pats
)
FLOOR_SEED_LABELS: dict[str, tuple[str, ...]] = {
    label: pats for label, pats in _FLOOR_SEEDS
}


def normalize_floor_patterns(raw: object) -> tuple[str, ...]:
    """proxy.floor_patterns 输入归一（str / list / tuple / dict / None）。

    None → 5 种子族默认；str 空 → 默认；显式 [] → ()（用户全删，地板清零）；
    非空集合全无效 → 默认；dict 取键（与 _normalize_rules 同语义）。
    """
    if raw is None:
        return DEFAULT_FLOOR_PATTERNS
    if isinstance(raw, str):
        s = raw.strip()
        return (s,) if s else DEFAULT_FLOOR_PATTERNS
    if isinstance(raw, (list, tuple)):
        if not raw:
            return ()
        items: list[str] = []
        for x in raw:
            if isinstance(x, str):
                s = x.strip()
                if s and s not in items:
                    items.append(s)
        return tuple(items) if items else DEFAULT_FLOOR_PATTERNS
    if isinstance(raw, dict):
        return normalize_floor_patterns(tuple(raw.keys()))
    return DEFAULT_FLOOR_PATTERNS


def floor_hits(
    tool: str,
    args: object,
    patterns: object = None,
    vault_prefixes: tuple[str, ...] = ("/vault/", "vault:"),
) -> list[str]:
    """D2 地板命中检测：返回命中的 pattern（去重保序）；空 = 未命中。

    execute：整条命令 + 每个子句做文本 fnmatch（两侧 lower 后 fnmatchcase =
    大小写不敏感且跨平台确定；地板族含大小写变体，显式列出防大小写改写绕过）；
    结构化别名（pipe:download|exec / vault:write）走结构检测。
    文件工具：取 file_path/path/pattern/command 值做文本匹配；
    vault 别名 = 目标路径以 vault 前缀开头。
    """
    pats = normalize_floor_patterns(patterns)
    if not pats:
        return []
    if tool == "execute":
        text = command(args)
    else:
        text = arg_value(args, "file_path", "path", "pattern", "command")
    stmts = _split_statements(text) if text else None
    targets: list[str] = [text]
    if stmts:
        targets.extend(stmts)
    hits: list[str] = []
    for p in pats:
        if p in FLOOR_STRUCTURAL_ALIASES:
            if p == FLOOR_PIPE_ALIAS:
                hit = stmts is not None and _check_fetch_pipe_exec(stmts) is not None
            elif tool == "execute":
                hit = ">" in text and any(pf in text for pf in vault_prefixes)
            else:
                hit = bool(text) and text.startswith(vault_prefixes)
            if hit:
                hits.append(p)
            continue
        for t in targets:
            if t and fnmatch.fnmatchcase(t.lower(), p.lower()):
                hits.append(p)
                break
    return hits


# D5 neutral_as 旋钮（n 缺省 = 现状；s = N 一律当 S；s-no-structural = 仅非结构性 N）。
NEUTRAL_AS_CHOICES: tuple[str, ...] = ("n", "s", "s-no-structural")


def normalize_neutral_as(v: object) -> str:
    s = "" if v is None else str(v).strip().lower()
    return s if s in NEUTRAL_AS_CHOICES else "n"


def apply_neutral_as(tier: str, structural: bool, knob: object) -> str:
    """D5 旋钮：S/D 档永不动（D6）；仅 N 档可能升 S。"""
    k = normalize_neutral_as(knob)
    if tier != TIER_N or k == "n":
        return tier
    if k == "s":
        return TIER_S
    return TIER_N if structural else TIER_S  # s-no-structural


# D4 任务 JSON 可选字段解析（autonomy 缺省 proxy；full_autonomy 缺省 False）。
AUTONOMY_CHOICES: tuple[str, ...] = ("strict", "proxy", "proxy+review")


def parse_autonomy(v: object) -> str:
    s = str(v).strip().lower().replace("_", "+").replace("-", "+")
    return s if s in AUTONOMY_CHOICES else "proxy"


def parse_at(v: object) -> str | None:
    """D11 一次性 at（ISO 8601，Z 后缀可）；无效/缺省 → None（非一次性）。"""
    if not isinstance(v, str):
        return None
    s = v.strip()
    if not s:
        return None
    try:
        datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return s


def parse_task_config(raw: object) -> dict:
    """D4 任务 JSON 可选字段 → 固定 6 键 dict（缺省 proxy / False / None / None / False / None）。"""
    d = raw if isinstance(raw, dict) else {}
    goal_max = d.get("goal_max_turns")
    if isinstance(goal_max, bool) or not isinstance(goal_max, int) or goal_max <= 0:
        goal_max = None
    goal = d.get("goal")
    goal = goal.strip() if isinstance(goal, str) and goal.strip() else None
    return {
        "autonomy": parse_autonomy(d.get("autonomy", "proxy")),
        "full_autonomy": d.get("full_autonomy") in (True, 1),
        "goal": goal,
        "goal_max_turns": goal_max,
        "catch_up": d.get("catch_up") in (True, 1),
        "at": parse_at(d.get("at")),
    }


# D1/D7 AI 主判：safe + confidence 非 low 才自动放行；其余一律 fail-closed 拒绝
# （LLM 不可用 = None → deny，绝不 auto-allow）。
def ai_verdict_outcome(verdict: object) -> str:
    if (
        isinstance(verdict, dict)
        and verdict.get("verdict") == "safe"
        and verdict.get("confidence") in ("high", "medium")
    ):
        return "allow"
    return "deny"


def verdict_fields(v: object, reasoning_cap: int = 200) -> dict:
    """AI 裁决 dict → 审计行扁平字段（None/非 str → ""，reasoning 截断）。"""
    d = v if isinstance(v, dict) else {}
    verdict = d.get("verdict")
    confidence = d.get("confidence")
    risk_class = d.get("risk_class")
    reasoning = d.get("reasoning")
    reasoning = reasoning if isinstance(reasoning, str) else (
        "" if reasoning is None else str(reasoning)
    )
    if len(reasoning) > reasoning_cap:
        reasoning = reasoning[:reasoning_cap]
    return {
        "verdict": verdict if isinstance(verdict, str) else "",
        "reasoning": reasoning,
        "confidence": confidence if isinstance(confidence, str) else "",
        "risk_class": risk_class if isinstance(risk_class, str) else "",
    }


def audit_record(
    *,
    tool: str,
    outcome: str,
    ts: str | None = None,
    cmd: str = "",
    verdict: str = "",
    reasoning: str = "",
    confidence: str = "",
    risk_class: str = "",
    floor_hits: object = (),
    thread_id: str = "",
    task_id: str = "",
    cache_hit: bool = False,
) -> dict:
    """D3 全量审计行：固定 12 键 schema（顺序即契约），ts 缺省 UTC now，
    cmd 截 80 / reasoning 截 200（账本惯例）。"""
    if ts is None:
        ts = datetime.now(timezone.utc).isoformat()
    cmd = cmd if isinstance(cmd, str) else ""
    if len(cmd) > 80:
        cmd = cmd[:80]
    reasoning = reasoning if isinstance(reasoning, str) else ""
    if len(reasoning) > 200:
        reasoning = reasoning[:200]
    if floor_hits is None:
        hits: list[str] = []
    elif isinstance(floor_hits, str):
        hits = [floor_hits]
    elif isinstance(floor_hits, (list, tuple)):
        hits = []
        for x in floor_hits:
            s = x if isinstance(x, str) else str(x)
            if s not in hits:
                hits.append(s)
    else:
        hits = [str(floor_hits)]
    return {
        "ts": ts,
        "tool": tool,
        "outcome": outcome,
        "cmd": cmd,
        "verdict": verdict if isinstance(verdict, str) else "",
        "reasoning": reasoning,
        "confidence": confidence if isinstance(confidence, str) else "",
        "risk_class": risk_class if isinstance(risk_class, str) else "",
        "floor_hits": hits,
        "thread_id": thread_id,
        "task_id": task_id,
        "cache_hit": bool(cache_hit),
    }