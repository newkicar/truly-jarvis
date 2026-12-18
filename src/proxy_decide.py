# #149 工单 01：代理决策核心纯函数层（地板清单 / neutral_as 旋钮 / 任务字段解析 /
# AI 主判 / 审计行 schema）。
#
# 零行为变更：本模块只被 工单 02（N 分支接入）、工单 03（调度层消费）读取；
# strict 任务 + 旋钮 n = 现状字节级不变（D6 红线）。
from __future__ import annotations

import fnmatch
import json
import os
import tempfile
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
# ---------------- #176: 文件工具地板区 + 裁决矩阵变体 ----------------

FILE_TOOLS: tuple[str, ...] = ("write_file", "edit_file", "delete")

FLOOR_OUTSIDE_ZONE = "file:outside-zone"
FLOOR_DELETE_DIR = "file:delete-dir"
FLOOR_OVERSIZED_EDIT = "file:oversized-edit"
# #244: write_file args JSON 体量 > 可审上限 → 地板（prompt 会截断 ⇒ 不可审）
FLOOR_OVERSIZED_WRITE = "file:oversized-write"
_EDIT_PATCH_CHAR_CAP = 4000
# 与 proxy_reviewer._ARGS_JSON_CAP 保持同步（=4000，prompt 参数 JSON 截断点）。
# 序列化口径必须一致（ensure_ascii=False, default=str, sort_keys=True），
# 超限 ⇔ 判定 prompt 截断 ⇒ 零模型回落人工审批（#244 ③ 兜底）。
_REVIEWABLE_ARGS_CAP = 4000

FLOOR_LABELS: dict[str, str] = {
    FLOOR_VAULT_ALIAS: "Vault 禁止写区",
    FLOOR_OUTSIDE_ZONE: "受信路径区外",
    FLOOR_DELETE_DIR: "递归删除目录",
    FLOOR_OVERSIZED_EDIT: "编辑体量超限",
    FLOOR_OVERSIZED_WRITE: "写入内容超出可审上限",
}


def floor_labels_text(hits: object) -> str:
    """#244: floor label 列表 → 人读文本（已知 label → FLOOR_LABELS 中文，
    未知（execute 文本地板族等）原样），「、」连接；空 → ""。"""
    return "、".join(
        FLOOR_LABELS.get(str(h), str(h)) for h in (hits or [])
    )


def resolve_trusted_roots(cfg_roots: object, project_root: object) -> tuple[str, ...]:
    """每工具受信路径区 token → 归一绝对路径（normcase，去重保序）。

    token（lower 判）：project_root/project-root/project/. → project_root（空→跳过）；
    %temp%/temp/%tmp%/tmp → tempfile.gettempdir()；~ 前缀 → expanduser；
    其余 → expandvars+expanduser+abspath。输入 None/非 list-tuple/空 → ()。
    """
    if not isinstance(cfg_roots, (list, tuple)) or not cfg_roots:
        return ()
    pr = str(project_root or "").strip()
    out: list[str] = []
    for tok in cfg_roots:
        t = str(tok).strip()
        if not t:
            continue
        low = t.lower()
        if low in ("project_root", "project-root", "project", "."):
            if not pr:
                continue
            path = os.path.abspath(os.path.expanduser(pr))
        elif low in ("%temp%", "%tmp%", "temp", "tmp"):
            path = tempfile.gettempdir()
        else:
            path = os.path.abspath(os.path.expanduser(os.path.expandvars(t)))
        n = os.path.normcase(path)
        if n not in out:
            out.append(n)
    return tuple(out)


def resolve_target_path(path: object, project_root: object) -> str | None:
    """目标路径 → normcase 绝对路径；空 → None。~ 展开；绝对原样；相对以 project_root 为基准（无则 cwd）。"""
    s = str(path or "").strip()
    if not s:
        return None
    s = os.path.expanduser(s)
    if not os.path.isabs(s):
        pr = str(project_root or "").strip()
        if pr:
            s = os.path.join(pr, s)
    return os.path.normcase(os.path.abspath(s))


def _per_tool_floor_label(tool, args):
    """#176/#244 逐工具地板（零模型）：返回单条 label 或 None。
    edit_file 超大 patch / write_file 超大体量——自 file_floor_hits 主流程拆出，
    C901 复杂度拆分，行为逐字节不变。
    """
    d = args if isinstance(args, dict) else {}
    if tool == "edit_file":
        old = str(d.get("old_str", d.get("old_string", "")) or "")
        new = str(d.get("new_str", d.get("new_string", "")) or "")
        if len(old) + len(new) > _EDIT_PATCH_CHAR_CAP:
            return FLOOR_OVERSIZED_EDIT
    if tool == "write_file":
        serialized = json.dumps(d, ensure_ascii=False, default=str, sort_keys=True)
        if len(serialized) > _REVIEWABLE_ARGS_CAP:
            return FLOOR_OVERSIZED_WRITE
    return None


def file_floor_hits(tool, args, patterns=None, *, vault_root=None, trusted_roots=(), project_root=None):
    """#176 文件工具地板（零模型），返回去重保序 label 列表：

    ① floor_hits 文本地板（不变）；② 目标落真实 vault 区 → FLOOR_VAULT_ALIAS；
    ③ trusted_roots 非空且目标不在任何区 → FLOOR_OUTSIDE_ZONE（区未定义=不判区外）；
    ④ delete + 目标已存在目录 → FLOOR_DELETE_DIR；
    ⑤ edit_file + len(old_str)+len(new_str) > 4000 → FLOOR_OVERSIZED_EDIT；
    ⑥ #244 write_file + args JSON 体量 > 可审上限（prompt 截断点）
    → FLOOR_OVERSIZED_WRITE。
    """
    hits = list(floor_hits(tool, args, patterns))
    target = resolve_target_path(
        arg_value(args, "file_path", "path", "pattern", "command"), project_root
    )
    if target is None:
        return hits

    def _add(label):
        if label not in hits:
            hits.append(label)

    vr = resolve_target_path(vault_root, None) if vault_root else None
    if vr and (target == vr or target.startswith(vr + os.sep)):
        _add(FLOOR_VAULT_ALIAS)
    if trusted_roots and not any(
        target == r or target.startswith(r + os.sep) for r in trusted_roots
    ):
        _add(FLOOR_OUTSIDE_ZONE)
    if tool == "delete" and os.path.isdir(target):
        _add(FLOOR_DELETE_DIR)
    label = _per_tool_floor_label(tool, args)
    if label:
        _add(label)
    return hits


def ai_verdict_outcome_file(verdict: object) -> str:
    """#176 文件工具裁决矩阵：safe + high/medium → "allow"；其余（risky/dangerous/
    low/{}/模型不可用）→ "ask"（回落人工审批，绝不 deny —— 文件工具无「deny 后
    换方案」闭环；最坏情形 = 现状弹窗）。"""
    if (
        isinstance(verdict, dict)
        and verdict.get("verdict") == "safe"
        and verdict.get("confidence") in ("high", "medium")
    ):
        return "allow"
    return "ask"

