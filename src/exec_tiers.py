# #121 P2: execution-trust tiering for proxy batch approvals.
#
# Pure-stdlib classifier that maps one execute command to a trust tier:
#   T0 readonly  T1 dev-loop  T2 unclassified/structural
#   T3 script/inline  T4 danger   N fail-closed (not classifiable)
# Lazy-imports src.proxy_policy to avoid an import cycle. ASCII-only file.
from __future__ import annotations

import os
import re
import shlex

TIER_T0 = "T0"
TIER_T1 = "T1"
TIER_T2 = "T2"
TIER_T3 = "T3"
TIER_T4 = "T4"
TIER_N = "N"

# Shell structural markers that make a command line unclassifiable
# locally (redirection / command substitution / backgrounding).
_STRUCTURAL_MARKERS = (">", "<", "$(", "`", "&")

# Local wrappers to unwrap: cmd /c <inner>, wsl -e <inner>.
_LOCAL_UNWRAP = {"cmd": {"/c"}, "wsl": {"-e"}}
_LOCAL_UNWRAP_CAP = 3

# Inline-code flags: interpreter -c / -e means code gets executed.
_INLINE_FLAGS = {
    "python": {"-c"},
    "python3": {"-c"},
    "py": {"-c"},
    "node": {"-e"},
    "bash": {"-c"},
    "sh": {"-c"},
    "powershell": {"-command", "-c"},
    "pwsh": {"-command", "-c"},
}

# Dev-loop heads: head -> required subcommand (None = any sub allowed).
_DEV_LOOP = {
    "pytest": None,
    "pytest3": None,
    "make": None,
    "pip": ("install", "i"),
    "pip3": ("install", "i"),
    "npm": ("install", "i"),
    "cargo": ("build", "check"),
    "dotnet": ("build", "test", "restore"),
    "mvn": ("compile", "test", "package", "install"),
}

# Pipeline heads considered readonly when they start a statement.
_PIPELINE_READONLY_HEADS = frozenset({
    "grep", "egrep", "fgrep", "head", "tail", "sort", "uniq", "wc",
    "tr", "find", "file", "stat", "du", "df", "ls", "echo", "type",
    "where", "print", "select-string", "select-object", "where-object",
})

# Network-touching tokens that block dev-loop scope.
_NETWORK_TOKENS = frozenset({
    "curl", "wget", "iwr", "irm", "invoke-webrequest", "fetch", "download",
})

# Dev-loop heads exempt from the network gate (package indexes).
_NET_EXEMPT_HEADS = frozenset({"pip", "pip3", "npm"})

_DRIVE_RE = re.compile(r"^[a-zA-Z]:")


def _shlex_tokens(stmt: str) -> list[str] | None:
    """shlex.split with posix=True; unbalanced quotes -> None."""
    try:
        return shlex.split(stmt, posix=True)
    except ValueError:
        return None


def _first_non_flag(tokens: list[str]) -> str | None:
    """First non-flag token, lowercased (same semantics as proxy_policy)."""
    for t in tokens:
        if t and t[0] not in "-/":
            return t.lower()
    return None


def _head_label(toks: list[str]) -> str:
    """Human label for a statement head: 'git status' or plain head."""
    head = (toks[0] or "").lower()
    if head == "git":
        sub = _first_non_flag(toks[1:])
        return f"git {sub}" if sub else "git"
    return head


def _is_pathlike(tok: str) -> bool:
    if tok in (".", ".."):
        return True
    if tok.startswith(("./", "../", "/", "\\")):
        return True
    if _DRIVE_RE.match(tok):
        return True
    return os.path.splitext(tok)[1] != ""


def _under_root(path: str, norm_root: str) -> bool:
    p = os.path.normpath(path)
    if p.split(os.sep, 1)[0] == "..":
        return False
    if os.path.isabs(p):
        rp = norm_root.rstrip(os.sep)
        return p == norm_root or p.startswith(rp + os.sep)
    return True


def _dev_loop_scope_ok(args: list[str], root: str | None, exempt_head: str) -> bool:
    """Dev-loop args must stay inside the project and off the network.

    No root -> cannot scope -> False (fail closed to unknown).
    """
    if not root:
        return False
    norm_root = os.path.normpath(str(root))
    for tok in args:
        if tok.startswith("-"):
            continue
        low = tok.lower()
        if low.startswith("http://") or low.startswith("https://"):
            return False
        if low in _NETWORK_TOKENS and exempt_head not in _NET_EXEMPT_HEADS:
            return False
        if _is_pathlike(tok) and not _under_root(tok, norm_root):
            return False
    return True


def _readonly_head_check(head: str, toks: list[str]) -> bool:
    """True when the head is a known readonly single/ps builtin."""
    from src import proxy_policy as _pp

    if head in _PIPELINE_READONLY_HEADS or head in _pp.BUILTIN_SINGLES \
            or head.startswith("get-"):
        return True
    if head == "git":
        return _first_non_flag(toks[1:]) in _pp.BUILTIN_GIT_SUBS
    return False


def _first_script_arg(args: list[str]) -> str | None:
    """First positional arg of an interpreter call (its script path)."""
    for t in args:
        if t and t[0] != "-" and not t.startswith("/"):
            return t
    return None


def _unwrap_local_shells(toks: list[str]) -> tuple[list[str] | None, str]:
    """Unwrap local shells (cmd /c x, wsl -e x) a bounded number of
    times. Returns (inner_toks, failed_wrapper_head); inner_toks is
    None when unwrapping produced nothing classifiable."""
    for _ in range(_LOCAL_UNWRAP_CAP):
        head0 = toks[0].lower()
        flags = _LOCAL_UNWRAP.get(head0)
        if flags and len(toks) >= 2 and toks[1].lower() in flags:
            rest = _shlex_tokens(" ".join(toks[2:]))
            if not rest:
                return (None, head0)
            toks = rest
            continue
        break
    return (toks, "")


def _classify_devloop(
    head: str, toks: list[str], root: str | None
) -> tuple[str, dict] | None:
    """Dev-loop head with scope check, or python -m <devloop module>."""
    if head in _DEV_LOOP:
        required = _DEV_LOOP[head]
        sub = _first_non_flag(toks[1:])
        sub_ok = (sub in required) if required is not None else True
        if sub_ok and _dev_loop_scope_ok(toks[1:], root, head):
            return ("devloop", {"dev-loop": head})
        return None
    if head in ("python", "python3", "py") and toks[1:2] == ["-m"] \
            and len(toks) >= 3:
        module = toks[2].lower()
        if module in _DEV_LOOP and _dev_loop_scope_ok(
            [module] + toks[3:], root, module
        ):
            return ("devloop", {"dev-loop": module})
    return None


def _classify_inline(head: str, toks: list[str]) -> tuple[str, dict] | None:
    """Interpreter -c / -e inline code (T3)."""
    flags = _INLINE_FLAGS.get(head)
    if flags and len(toks) > 1 and toks[1].lower() in flags:
        return ("inline", {"inline": True})
    return None


def _classify_interpreter(
    head: str, toks: list[str], root: str | None
) -> tuple[str, dict] | None:
    """Interpreter call: script arg -> T3; readonly head -> readonly;
    otherwise unknown. None when the head is not an interpreter."""
    from src import proxy_policy as _pp

    if head not in _pp.INTERPRETERS:
        return None
    script_arg = _first_script_arg(toks[1:])
    if script_arg is not None:
        in_proj = bool(root) and _under_root(
            script_arg, os.path.normpath(str(root))
        )
        return ("script", {"script": script_arg, "in_project": in_proj})
    if _readonly_head_check(head, toks):
        return ("readonly", {"readonly": _head_label(toks)})
    return ("unknown", {"unclassified": head})


def _segment_kind(stmt: str, root: str | None) -> tuple[str, dict]:
    """Classify one shell statement: readonly / devloop / inline /
    script / unknown, with a small evidence dict."""
    toks = _shlex_tokens(stmt)
    if toks is None:
        return ("unknown", {"unclassified": stmt.strip()[:40]})
    if not toks:
        return ("unknown", {"unclassified": ""})
    inner, failed_head = _unwrap_local_shells(toks)
    if inner is None:
        return ("unknown", {"unclassified": failed_head})
    toks = inner
    head = toks[0].lower()
    # 1. Dev-loop heads (pytest/make/pip install/python -m devloop).
    hit = _classify_devloop(head, toks, root)
    if hit is not None:
        return hit
    # 2. Inline code via -c / -e.
    hit = _classify_inline(head, toks)
    if hit is not None:
        return hit
    # 3. Interpreters: script arg -> T3; readonly -> readonly; unknown.
    hit = _classify_interpreter(head, toks, root)
    if hit is not None:
        return hit
    # 4. Plain command: readonly pipeline head or known builtin.
    if _readonly_head_check(head, toks):
        return ("readonly", {"readonly": _head_label(toks)})
    return ("unknown", {"unclassified": head})


def _kind_to_tier(kind: str, ev: dict) -> tuple[str, dict]:
    if kind == "readonly":
        return (TIER_T0, ev)
    if kind == "devloop":
        return (TIER_T1, ev)
    if kind in ("script", "inline"):
        return (TIER_T3, ev)
    if kind == "unknown":
        return (TIER_T2, ev)
    return (TIER_N, {"fail_closed": True})


def classify_execution(
    cmd: object, project_root: object = None
) -> tuple[str, dict]:
    """Map a shell command to (tier T0..T4, evidence). Fail-closed to N.

    Uses proxy_policy.judge_command with no user rules: T4 for danger,
    T0 for builtin-readonly, then a per-statement structural classifier.
    """
    from src import proxy_policy as _pp

    try:
        prep = _preprocess_command(cmd, _pp)
        if prep is None:
            return (TIER_N, {"fail_closed": True})
        text, stmts = prep
        root = str(project_root) if project_root else None
        parsed = _parse_statements(stmts)
        if parsed is None:
            return (TIER_N, {"fail_closed": True})
        items, structural = parsed
        if structural:
            return (TIER_T2, {"structural": True})
        verdict = _judge_verdict(text, _pp)
        if verdict is not None:
            return verdict
        if len(stmts) == 1:
            kind, ev = _segment_kind(stmts[0], root)
            return _kind_to_tier(kind, ev)
        return _multi_statement_tier(items, root)
    except Exception:
        return (TIER_N, {"fail_closed": True})


def _preprocess_command(cmd: object, _pp):
    """(text, stmts) when cmd is a non-empty splittable string, else
    None (the caller maps None to the fail-closed tier)."""
    if not isinstance(cmd, str):
        return None
    text = cmd.strip()
    stmts = _pp._split_statements(text)
    if stmts is None:
        return None
    stmts = [s for s in stmts if s]
    if not stmts:
        return None
    return (text, stmts)


def _parse_statements(stmts: list[str]):
    """[(stmt, toks), structural] or None when any statement is
    unparseable (unbalanced quotes)."""
    parsed: list[tuple[str, list[str]]] = []
    structural = False
    for stmt in stmts:
        toks = _shlex_tokens(stmt)
        if toks is None:
            return None
        for tok in toks:
            for marker in _STRUCTURAL_MARKERS:
                if marker in tok:
                    structural = True
        parsed.append((stmt, toks))
    return (parsed, structural)


def _judge_verdict(text: str, _pp):
    """Early T4 danger / T0 readonly verdict from the rule tables,
    else None when the per-statement classifier decides."""
    tier, label = _pp.judge_command(text)
    if tier == _pp.TIER_D:
        return (TIER_T4, {"danger": label})
    if tier == _pp.TIER_S:
        return (TIER_T0, {"readonly": label})
    return None


def _multi_statement_tier(
    items: list[tuple[str, list[str]]], root: str | None
) -> tuple[str, dict]:
    """Multiple statements: first script/inline wins (T3), else first
    unknown (T2), else all readonly/devloop (T1 pipeline)."""
    for stmt, _toks in items:
        kind, ev = _segment_kind(stmt, root)
        if kind in ("script", "inline"):
            return _kind_to_tier(kind, ev)
    for stmt, _toks in items:
        kind, ev = _segment_kind(stmt, root)
        if kind == "unknown":
            return _kind_to_tier(kind, ev)
    pipeline = "|".join(_head_label(toks) for _stmt, toks in items)
    return (TIER_T1, {"pipeline": pipeline})


def tier_label(tier: str | None, evidence: object) -> str | None:
    """Short human label for a classified tier (ledger evidence text)."""
    if not isinstance(evidence, dict) or tier in (None, TIER_N):
        return None
    if tier == TIER_T0:
        return f"readonly:{evidence.get('readonly') or '?'}"
    if tier == TIER_T1:
        if "dev-loop" in evidence:
            return f"dev-loop:{evidence['dev-loop']}"
        return f"pipeline:{evidence.get('pipeline') or '?'}"
    if tier == TIER_T2:
        if evidence.get("structural"):
            return "structural"
        return f"unclassified:{evidence.get('unclassified') or '?'}"
    if tier == TIER_T3:
        return _t3_label(evidence)
    if tier == TIER_T4:
        return f"danger:{evidence.get('danger') or 'unknown'}"
    return None


def _t3_label(evidence: dict) -> str:
    """T3 label: inline-script or script:<path> (out-of-project suffix)."""
    if evidence.get("inline"):
        return "inline-script"
    text = f"script:{evidence.get('script') or '?'}"
    if not evidence.get("in_project"):
        text += " (out-of-project)"
    return text
