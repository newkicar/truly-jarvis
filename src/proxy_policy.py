"""替我审批的命令三档判定（Issue #52 子票 #53：纯函数 prefactor，零行为变更）。

judge_command 把一条 shell 命令判成三档（S/N/D），返回 (档位, 命中规则标签)：
  - S（safe）：确定性安全命令 → 调用方静默放行；
  - D（danger）：命中内置危险表或用户 danger 规则 → 调用方直接拦截；
  - N（neutral）：其余（含解析失败/结构不明）→ 回落既有 HITL 审批链路。

设计纪律（#53 验收）：
  - 纯内存、确定性、零 I/O；任何解析失败一律 fail-safe 判 N；
  - 用户规则 fnmatch 最后匹配胜出；内置 D 侧 append-only——
    用户 safe 规则永不能降级内置 D（先判内置 D，再查用户 danger，
    再查用户 safe，最后才看内置 S）；
  - 结构标记（重定向 > <、命令替换 $( ) / 反引号、裸 &）判 N
    且阻止用户 safe 规则升级；
  - shell 包装两级解包（cmd /c、powershell -Command、bash -c、wsl -e，
    复用 permissions.SHELL_WRAPPER_PREFIXES，深度上限 3 层）；
  - 解释器（python/node/cscript/…）仅版本/帮助旗标组合判 S，带参数判 N。

本模块 #53 不接任何调用方（prefactor）；#54 在 permissions 门链路内
惰性 import 消费，避免导入环。
"""
from __future__ import annotations

import fnmatch
import shlex

from src.permissions import HEURISTIC_SAFE_COMMANDS, SHELL_WRAPPER_PREFIXES

TIER_S = "S"
TIER_N = "N"
TIER_D = "D"

# shell 包装解包层数上限（cmd /c bash -c '…' 两层；超过视为不明 → N）。
_UNWRAP_DEPTH_CAP = 3

# 结构标记：token 内出现即 N（结构不明，且阻止用户 safe 规则升级）。
_STRUCTURAL_MARKERS = (">", "<", "$(", "`", "&")

# 解释器：仅当全部参数 ∈ 版本/帮助旗标表才 S，否则 N（不判脚本内容）。
INTERPRETERS = frozenset({
    "python", "python3", "py", "node", "cscript", "wscript",
    "bash", "sh", "powershell", "pwsh", "cmd",
})
_INTERPRETER_SAFE_FLAGS = frozenset({"--version", "-v", "--help", "-h"})

# 内置危险表：(head, sub_or_None, 归一化旗标集合, 标签)。
# 旗标归一化 = 小写并去 -/ 前缀；命中判据 n == req or req in n or n in req
# （-fr→f 子串命中、--force-with-lease→force 子串命中）。
_DANGER_TABLE: tuple[tuple[str, str | tuple[str, ...] | None, frozenset, str], ...] = (
    ("rm", None, frozenset({"r", "rf", "fr", "recursive"}), "rm -r/-rf"),
    ("del", None, frozenset({"s"}), "del /s"),
    ("erase", None, frozenset({"s"}), "erase /s"),
    ("rd", None, frozenset({"s"}), "rd /s"),
    ("rmdir", None, frozenset({"s"}), "rmdir /s"),
    ("format", None, frozenset(), "format"),
    ("reg", "delete", frozenset(), "reg delete"),
    ("git", "push", frozenset({"f", "force", "force-with-lease"}), "git push --force"),
    ("git", "reset", frozenset({"hard"}), "git reset --hard"),
    ("git", "clean", frozenset({"f", "force"}), "git clean -f"),
    ("remove-item", None, frozenset({"recurse", "recursive"}), "Remove-Item -Recurse"),
    # #121 P1：进程/远程执行族 + 全局安装族（append-only，只扩不加）
    ("taskkill", None, frozenset(), "taskkill"),
    ("killall", None, frozenset(), "killall"),
    ("shutdown", None, frozenset(), "shutdown"),
    ("reboot", None, frozenset(), "reboot"),
    ("iex", None, frozenset(), "iex"),
    ("invoke-expression", None, frozenset(), "Invoke-Expression"),
    ("pip", "install", frozenset({"g", "global"}), "pip install -g"),
    ("pip3", "install", frozenset({"g", "global"}), "pip3 install -g"),
    ("npm", ("install", "i"), frozenset({"g", "global"}), "npm install -g"),
)

# 内置 S 表：由只读启发式表（与 heuristics 特性同源数据）+ 追加只读命令推导。
# #121 P1：fetch|pipe|exec 管道族——首段为下载器且任一后续段为执行器 → D。
_FETCH_HEADS = frozenset({"curl", "wget", "iwr", "irm", "invoke-webrequest"})
_PIPE_EXEC_HEADS = frozenset({"sh", "bash", "iex", "invoke-expression"})
PIPE_EXEC_LABEL = "fetch|pipe|exec"


def _build_s_tables() -> tuple[frozenset, frozenset]:
    singles: set = set()
    git_subs: set = set()
    for item in HEURISTIC_SAFE_COMMANDS:
        if " " in item:
            head, sub = item.split(" ", 1)
            if head == "git":
                git_subs.add(sub.lower())
        else:
            singles.add(item.lower())
    singles.update({"cat", "type", "where", "which", "uname", "ipconfig", "netstat", "systeminfo"})
    git_subs.update({"show", "branch", "remote", "rev-parse", "ls-files", "shortlog"})
    return frozenset(singles), frozenset(git_subs)


BUILTIN_SINGLES, BUILTIN_GIT_SUBS = _build_s_tables()


def _normalize_rules(rules: object) -> list[str]:
    """用户规则输入归一化：str → [str]；list/tuple → 取 str 项；dict → 取键；其余 → []。"""
    if rules is None:
        return []
    if isinstance(rules, str):
        return [rules]
    if isinstance(rules, (list, tuple)):
        return [r for r in rules if isinstance(r, str)]
    if isinstance(rules, dict):
        return [k for k in rules if isinstance(k, str)]
    return []


def _split_statements(cmd: str) -> list[str] | None:
    """按顶层（引号外）| && || & 拆语句；引号未闭合返回 None（调用方判 N）。

    裸 & 亦按语句分隔处理（cmd 链语义）；拆出的空语句丢弃。
    """
    stmts: list[str] = []
    cur: list[str] = []
    in_s = in_d = False
    i, n = 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == "'" and not in_d:
            in_s = not in_s
            cur.append(ch)
        elif ch == '"' and not in_s:
            in_d = not in_d
            cur.append(ch)
        elif not in_s and not in_d and ch in "|&":
            if i + 1 < n and cmd[i + 1] == ch:
                i += 1
            stmts.append("".join(cur).strip())
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    stmts.append("".join(cur).strip())
    if in_s or in_d:
        return None
    return [s for s in stmts if s]


def _first_non_flag(tokens: list[str]) -> str | None:
    """tokens 中首个非旗标 token（小写），即子命令；无 → None。"""
    for t in tokens:
        if t and t[0] not in "-/":
            return t.lower()
    return None


def _norm_flag(tok: str) -> str:
    return tok.lower().lstrip("-/")


def _check_builtin_danger(toks: list[str], head: str) -> str | None:
    """内置 D 表命中 → 返回规则标签；未命中 → None。旗标永不降级本表。"""
    for d_head, d_sub, req_flags, label in _DANGER_TABLE:
        if head != d_head:
            continue
        if d_sub is not None:
            subs = (d_sub,) if isinstance(d_sub, str) else d_sub
            if _first_non_flag(toks[1:]) not in subs:
                continue
        if not req_flags:
            return label
        flags = [_norm_flag(t) for t in toks if t and t[0] in "-/"]
        for f in flags:
            for req in req_flags:
                if f == req or req in f or f in req:
                    return label
    return None


def _check_fetch_pipe_exec(stmts: list[str]) -> str | None:
    """#121 P1：首语句 head 为下载器且任一后续语句 head 为执行器 → fetch|pipe|exec（D）。"""
    heads = [shlex.split(s, posix=True)[0].lower() for s in stmts if s]
    if not heads or heads[0] not in _FETCH_HEADS:
        return None
    if any(h in _PIPE_EXEC_HEADS for h in heads[1:]):
        return PIPE_EXEC_LABEL
    return None


def _judge_tokens(toks: list[str]) -> tuple[str, str | None, bool]:
    """对已解包语句的 token 表判档，返回 (tier, 标签, 是否结构性 N)。"""
    if not toks:
        return (TIER_N, None, False)
    head = toks[0].lower()
    d_label = _check_builtin_danger(toks, head)
    if d_label is not None:
        return (TIER_D, d_label, False)
    if _has_structural_marker(toks):
        return (TIER_N, None, True)
    if head in INTERPRETERS:
        return _judge_interpreter(head, toks)
    if head in BUILTIN_SINGLES:
        return (TIER_S, head, False)
    if head.startswith("get-"):
        return (TIER_S, head, False)
    if head == "git":
        sub = _first_non_flag(toks[1:])
        if sub in BUILTIN_GIT_SUBS:
            return (TIER_S, f"git {sub}", False)
        return (TIER_N, None, False)
    return (TIER_N, None, False)


def _has_structural_marker(toks: list[str]) -> bool:
    """token 表任一 token 含结构标记（重定向/命令替换/裸 &）→ 结构性 N。"""
    for t in toks:
        if any(m in t for m in _STRUCTURAL_MARKERS):
            return True
    return False


def _judge_interpreter(head: str, toks: list[str]) -> tuple[str, str | None, bool]:
    """解释器仅当全部参数 ∈ 版本/帮助旗标表才 S，否则 N（不判脚本内容）。"""
    args = [t.lower() for t in toks[1:]]
    if args and all(a in _INTERPRETER_SAFE_FLAGS for a in args):
        return (TIER_S, head, False)
    return (TIER_N, None, False)
def _judge_statement(stmt: str) -> tuple[str, str | None, bool]:
    """单语句判档：shlex 解析（失败 → 结构性 N）+ 包装解包（上限 3 层）+ 词表判定。"""
    toks = shlex.split(stmt, posix=True)  # ValueError 由调用方 try/except 兜底判 N
    unwraps = 0
    while unwraps < _UNWRAP_DEPTH_CAP:
        if not toks:
            return (TIER_N, None, False)
        flags = SHELL_WRAPPER_PREFIXES.get(toks[0].lower())
        if flags and len(toks) >= 2 and toks[1].lower() in flags:
            rest = toks[2:]
            if not rest:
                return (TIER_N, None, False)
            toks = shlex.split(" ".join(rest), posix=True)
            unwraps += 1
            continue
        break
    return _judge_tokens(toks)


def _last_rule_hit(patterns: list[str], targets: list[str]) -> str | None:
    """fnmatch 最后匹配胜出：按规则插入序遍历，返回最后命中的模式（无命中 → None）。"""
    hit: str | None = None
    for p in patterns:
        for v in targets:
            if fnmatch.fnmatch(v, p):
                hit = p
    return hit


def _judge_statement_verdicts(stmts: list[str]) -> tuple[list[tuple[str, str | None]], str | None, bool]:
    """逐语句判档；返回 (逐语句 (tier, 标签) 表, 首个内置 D 标签, 是否含结构性 N)。"""
    verdicts: list[tuple[str, str | None]] = []
    d_label: str | None = None
    structural = False
    for s in stmts:
        tier, label, is_structural = _judge_statement(s)
        verdicts.append((tier, label))
        if tier == TIER_D and d_label is None:
            d_label = label
        if is_structural:
            structural = True
    return verdicts, d_label, structural


def _user_rule_verdict(text: str, stmts: list[str], safe_rules: object, danger_rules: object) -> tuple[str, str | None] | None:
    """用户规则 fnmatch 最后匹配胜出：先 danger（D 侧 append-only）后 safe；无命中 → None。"""
    targets = [text] + list(stmts)
    user_d = _last_rule_hit(_normalize_rules(danger_rules), targets)
    if user_d is not None:
        return (TIER_D, user_d)
    user_s = _last_rule_hit(_normalize_rules(safe_rules), targets)
    if user_s is not None:
        return (TIER_S, user_s)
    return None


def _builtin_s_verdict(verdicts: list[tuple[str, str | None]]) -> tuple[str, str | None]:
    """全 S → 内置 S 判定（单语句用其标签，多语句 "safe chain"）；否则 N。"""
    if all(t == TIER_S for t, _ in verdicts):
        if len(verdicts) == 1:
            return (TIER_S, verdicts[0][1])
        return (TIER_S, "safe chain")
    return (TIER_N, None)


def judge_command_full(cmd: object, safe_rules: object = None, danger_rules: object = None) -> tuple[str, str | None, bool]:
    """judge_command 全量版（#149 工单 01）：额外返回 structural 标志。

    三元素 = (档位, 命中规则标签, 结构不明)。标签语义同 judge_command：
    内置 D 条目名 / 用户规则模式 / 内置 S 条目名 / 多语句全 S 时 "safe chain" /
    "fetch|pipe|exec"（#121 P1）；无规则可指认时 None。
    structural=True 仅出现在「结构不明 N」路径（重定向/子 shell/反引号等）；
    其余所有路径（含解析失败 fail-safe N、用户规则命中）一律 False。
    """
    try:
        if not isinstance(cmd, str):
            return (TIER_N, None, False)
        text = cmd.strip()
        if not text:
            return (TIER_N, None, False)
        stmts = _split_statements(text)
        if stmts is None:
            return (TIER_N, None, False)
        verdicts, d_label, structural = _judge_statement_verdicts(stmts)
        pipe_d = _check_fetch_pipe_exec(stmts)  # #121 P1：fetch|pipe|exec 管道族
        if pipe_d is not None:  # 结构不明/用户规则不能降级它
            return (TIER_D, pipe_d, False)
        if d_label is not None:  # 内置 D 永不被用户 safe 规则降级
            return (TIER_D, d_label, False)
        if structural:  # 结构不明阻止用户 safe 升级
            return (TIER_N, None, True)
        user = _user_rule_verdict(text, stmts, safe_rules, danger_rules)
        if user is not None:
            return (user[0], user[1], False)
        tier, label = _builtin_s_verdict(verdicts)
        return (tier, label, False)
    except Exception:
        return (TIER_N, None, False)


def judge_command(cmd: object, safe_rules: object = None, danger_rules: object = None) -> tuple[str, str | None]:
    """替我审批命令三档判定（纯函数、确定性、解析失败一律 fail-safe N）。

    返回 (档位, 命中规则标签)：标签 = 内置 D 条目名 / 用户规则模式 /
    内置 S 条目名 / 多语句全 S 时 "safe chain" / "fetch|pipe|exec"（#121 P1）；
    无规则可指认时 None。
    """
    tier, label, _structural = judge_command_full(cmd, safe_rules, danger_rules)
    return (tier, label)
