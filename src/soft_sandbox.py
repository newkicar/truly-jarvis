"""#121 P4a 软沙箱（Issue #125）：workspace-write 语义的「标记而非拦截」。

项目内写放行；越界（写项目根外）不阻断、不拦截，而是：
1. 执行前预判（predict_out_of_scope）：复用 P2 classify_execution 同一 seam——
   T0 纯读命令零成本短路（零误报复归线，AC#4），否则逐语句 shlex 取候选
   路径 token，解析出越出项目根的路径片段；
2. 执行后 git 差 + 磁盘态检出（SoftSandbox.after_execute）：项目内
   `git status --porcelain` 前后差 + 越界片段 (exists, mtime) 状态对比，
   检出「越界写疑似」后在工具输出尾部追加 [soft-sandbox] 提示块
   （仅提示、不影响 exit_code），并记 proxy ledger（rule=soft-sandbox，
   含越界路径片段，可回溯，AC#2）。

安全边界不变 = HITL permissions + vault 写保护；本模块只做标记。
纯 stdlib；副作用仅为项目根内只读 git status 与 os.stat。
测试 monkeypatch 目标：本模块 _IS_WINDOWS / subprocess.run /
git_status_porcelain（与 shell_backend 同纪律）。
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess

from src import proxy_policy
from src.exec_tiers import TIER_T0, classify_execution, tier_label

_MAX_FRAGMENTS = 8
_FRAGMENT_CAP = 80
_DEFAULT_GIT_TIMEOUT = 5.0
# 测试 monkeypatch 目标（同 shell_backend._IS_WINDOWS 纪律）。
_IS_WINDOWS = os.name == "nt"
# 无法静态解析的 token 首字符：环境变量展开（$/%）与反引号替换。
_UNRESOLVABLE_CHARS = ("$", "`", "%")
# 显式父目录逃逸：..、../、..\、..（单独作 cd 目标）。
_PARENT_ESC_RE = re.compile(r"^\.\.([/\\]|$)")
_DRIVE_RE = re.compile(r"^[a-zA-Z]:")


def _shlex_tokens(stmt: str) -> list[str] | None:
    """shlex.split；NT 用 posix=False（backslash 非转义，保留原生路径），
    POSIX 用 posix=True；引号未闭合 -> None（跳过该语句）。"""
    try:
        return shlex.split(stmt, posix=not _IS_WINDOWS)
    except ValueError:
        return None


def _is_candidate(tok: str) -> bool:
    """token 是否为值得解析的路径候选（保守：宁漏勿误报，AC#4）。"""
    if not tok or len(tok) < 2:
        return False
    ch = tok[0]
    if ch == "-" or ch in _UNRESOLVABLE_CHARS:
        return False
    if _PARENT_ESC_RE.match(tok):
        return True
    if len(tok) > 2 and _DRIVE_RE.match(tok):
        return True
    if tok.startswith(("./", "..\\")):
        return True
    if tok.startswith("\\"):
        return True
    if tok.startswith("/"):
        if _IS_WINDOWS and tok.count("/") < 2:
            # 单段 /w 风格 = cmd 短开关；git-bash /c/x 多段才是路径。
            return False
        return True
    return os.path.splitext(tok)[1] != ""


def _out_of_scope_fragment(tok: str, norm_root: str) -> str | None:
    """候选 token 解析后越出项目根时原样返回，项目内/无法判定返回 None。"""
    if not _is_candidate(tok):
        return None
    p = os.path.normpath(os.path.expanduser(tok))
    if os.path.isabs(p):
        target = p
    else:
        target = os.path.normpath(os.path.join(norm_root, p))
    root_c = os.path.normcase(norm_root)
    target_c = os.path.normcase(target)
    sep = os.path.normcase(os.sep)
    if target_c == root_c or target_c.startswith(root_c + sep):
        return None
    return tok


def _predict(command: str, norm_root: str, tier: str, _ev: dict) -> list[str]:
    """给定 P2 档位结果，抽取越界路径片段（去重、上限、截断）。"""
    if tier == TIER_T0:
        return []
    stmts = proxy_policy._split_statements(command)
    if stmts is None:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for stmt in stmts:
        toks = _shlex_tokens(stmt)
        if toks is None:
            continue
        for tok in toks:
            frag = _out_of_scope_fragment(tok, norm_root)
            if frag is not None and frag not in seen:
                seen.add(frag)
                found.append(frag)
                if len(found) >= _MAX_FRAGMENTS:
                    return [f[:_FRAGMENT_CAP] for f in found]
    return [f[:_FRAGMENT_CAP] for f in found]


def predict_out_of_scope(command: object, project_root: object) -> list[str]:
    """预判命令中的越界（项目根外）路径片段。

    复用 P2 同一 seam（classify_execution）：T0 纯读零成本短路（AC#4
    零误报复归线）；其余档位逐语句取候选路径 token。非字符串/空命令、
    空根 -> []。展示级输出：去重、上限 _MAX_FRAGMENTS、每片截 _FRAGMENT_CAP。
    """
    if not isinstance(command, str) or not command.strip():
        return []
    if not project_root or not str(project_root).strip():
        return []
    tier, ev = classify_execution(command, project_root)
    return _predict(
        command,
        os.path.normpath(os.path.expanduser(str(project_root))),
        tier,
        ev,
    )


def git_status_porcelain(
    root: str, *, timeout: float = _DEFAULT_GIT_TIMEOUT
) -> list[str] | None:
    """项目根内只读 `git status --porcelain` 行；非 repo / git 缺失 -> None。"""
    if not root or not str(root).strip():
        return None
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return [line for line in proc.stdout.splitlines() if line.strip()]


def porcelain_delta(
    baseline: list[str] | None, post: list[str] | None
) -> list[str] | None:
    """porcelain 后比前新增的行（去重、保序）；任一侧 None -> None。"""
    if baseline is None or post is None:
        return None
    base = set(baseline)
    out: list[str] = []
    seen: set[str] = set()
    for line in post:
        if line in base or line in seen:
            continue
        seen.add(line)
        out.append(line)
    return out


def capture_states(
    root: str, fragments: list[str]
) -> dict[str, tuple[bool, float]]:
    """{片段: (exists, mtime)}；相对片段以 root 解析（execute cwd=root）。"""
    states: dict[str, tuple[bool, float]] = {}
    for frag in fragments:
        cand = frag if os.path.isabs(frag) else os.path.join(str(root), frag)
        try:
            st = os.stat(cand)
            states[frag] = (True, st.st_mtime)
        except OSError:
            states[frag] = (False, 0.0)
    return states


def out_of_scope_findings(
    fragments: list[str],
    pre: dict[str, tuple[bool, float]],
    post: dict[str, tuple[bool, float]],
) -> list[str]:
    """片段级越界写检出：后存在且（前不存在 或 前 mtime < 后 mtime）。"""
    findings: list[str] = []
    for frag in fragments:
        if frag not in pre or frag not in post:
            continue
        pre_exists, pre_mtime = pre[frag]
        post_exists, post_mtime = post[frag]
        if post_exists and (not pre_exists or post_mtime > pre_mtime):
            findings.append(frag)
    return findings


class SoftSandbox:
    """execute 前后软沙箱：越界写「标记」语义（不阻断、不改 exit_code）。

    无状态（全部判定基于命令文本 + 磁盘/git 快照），线程安全——主代理
    共享 backend 下并发回合互不干扰。git 超时默认 5s（检出尽力而为）。
    """

    def __init__(
        self,
        project_root: object,
        *,
        tiers: dict | None = None,
        ledger_sink: object = None,
        git_timeout: float = _DEFAULT_GIT_TIMEOUT,
    ) -> None:
        self.project_root = str(project_root) if project_root else ""
        self.tiers = dict(tiers or {})
        self.ledger_sink = ledger_sink
        self.git_timeout = git_timeout

    def before_execute(self, command: str) -> dict | None:
        """执行前预判；无越界片段（含 T0 纯读）-> None（零成本、不碰 git）。"""
        if not isinstance(command, str) or not command.strip():
            return None
        tier, ev = classify_execution(command, self.project_root)
        norm_root = os.path.normpath(os.path.expanduser(self.project_root))
        frags = _predict(command, norm_root, tier, ev)
        if not frags:
            return None
        return {
            "tier": tier,
            "label": tier_label(tier, ev),
            "policy": self.tiers.get(tier),
            "fragments": frags,
            "pre_states": capture_states(self.project_root, frags),
            "git_baseline": git_status_porcelain(
                self.project_root, timeout=self.git_timeout
            ),
        }

    def after_execute(self, command: str, pre: dict | None) -> str:
        """执行后检出；无越界写且项目内 porcelain 无变化 -> ""（静默）。"""
        if pre is None:
            return ""
        frags: list[str] = pre["fragments"]
        post_states = capture_states(self.project_root, frags)
        findings = out_of_scope_findings(frags, pre["pre_states"], post_states)
        baseline = pre["git_baseline"]
        post_porcelain = git_status_porcelain(
            self.project_root, timeout=self.git_timeout
        )
        delta = porcelain_delta(baseline, post_porcelain)
        if not findings and not delta:
            return ""
        parts: list[str] = []
        if findings:
            parts.append(
                "越界: "
                + ", ".join(f[:_FRAGMENT_CAP] for f in findings[:_MAX_FRAGMENTS])
            )
        if delta:
            parts.append(f"项目内 porcelain 差 {len(delta)} 行")
        if baseline is None:
            parts.append("git 不可用（非 repo 或 git 缺失）")
        evidence = "; ".join(parts)
        tier = pre["tier"]
        label = pre.get("label") or "?"
        policy = pre.get("policy")
        listed = findings if findings else frags
        lines = [
            "\n\n[soft-sandbox] 越界写疑似（仅提示、不拦截、不影响 exit_code）:",
            *(f"  - {f[:_FRAGMENT_CAP]}" for f in listed[:_MAX_FRAGMENTS]),
            f"预期可写范围=项目内（tier {tier}, policy {policy if policy else '未配置'}）。",
            f"{label}。越界事件已记 proxy ledger（rule=soft-sandbox）；"
            "确认误写可用 /snapshot + /rollback 回退，或把对应规则收紧为 deny。",
        ]
        advisory = "\n".join(lines)
        if self.ledger_sink is not None:
            try:
                self.ledger_sink(
                    {"tier": tier, "cmd": command, "evidence": evidence}
                )
            except Exception:  # noqa: BLE001 - sink 故障不影响主执行流
                pass
        return advisory


__all__ = [
    "SoftSandbox",
    "capture_states",
    "git_status_porcelain",
    "out_of_scope_findings",
    "porcelain_delta",
    "predict_out_of_scope",
]