"""src/pr_status.py — gh CLI 包装 + PR 状态结构化解析（#379）。

对标 GitHub 原生 merge queue / Bors-ng 的「PR 状态 = 合并决策唯一输入」：
pr_status(pr) 一次 gh 调用取回 head SHA / mergeable / CI rollup / 评论 /
关联 issue，结构化返回（工具层再格式化为人读文本）。

纪律：
- gh 一律 subprocess **list 参数化**调用（无 shell、无用户输入拼接）；
- gh 缺失 / 未登录 / 超时 → GhError 可行动错误（安装 + gh auth login 指引）；
- verify 结论解析单源 = workflow_agents.VERIFY_CONCLUSION_RE（#376 落地，
  docs/agent-workflow.md §4「<结论> @ <sha>」），本模块只消费不复制。
"""
from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field

# gh pr view --json 字段集（一次取全，避免多次往返）
GH_VIEW_FIELDS = (
    "number,title,url,state,isDraft,baseRefName,headRefOid,headRefName,"
    "mergeable,mergeStateStatus,statusCheckRollup,comments,closingIssuesReferences"
)

# 检查结论 → 桶映射（GitHub statusCheckRollup 词汇表）
_FAIL_CONCLUSIONS = frozenset(
    {"FAILURE", "STARTUP_FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "ERROR"}
)
_PASS_CONCLUSIONS = frozenset({"SUCCESS", "NEUTRAL"})


class GhError(RuntimeError):
    """gh CLI 调用失败（缺失/未登录/超时/非零退出）——消息必须可行动。"""


def _popen_kwargs() -> dict:
    """Windows 无控制台窗口（同 edit_feedback 纪律）。"""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return {"creationflags": flags} if flags else {}


def run_gh(args: list[str], *, cwd: str | None = None, timeout: float = 60.0) -> str:
    """执行 gh <args>（list 参数化、无 shell），返回 stdout 文本。

    失败一律 GhError（可行动）：
    - gh 不存在 → 安装 + 登录指引；
    - 认证类 stderr（401/Bad credentials/authentication）→ gh auth login 指引；
    - 超时 / 其他非零 → 附 stderr 尾部 400 字。
    """
    cmd = ["gh", *[str(a) for a in args]]
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **_popen_kwargs(),
        )
    except FileNotFoundError as exc:
        raise GhError(
            "gh CLI 未找到：请安装 GitHub CLI（https://cli.github.com）"
            "并运行 gh auth login 登录后重试"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise GhError(f"gh 命令超时（{timeout:g}s）：gh {' '.join(cmd[1:])}") from exc
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        tail = stderr[-400:] if stderr else f"exit {proc.returncode}"
        if re.search(r"authentication|auth login|bad credentials|HTTP 401|401:", stderr, re.IGNORECASE):
            raise GhError(f"gh 未登录或凭据无效：{tail}\n请运行 gh auth login 登录后重试")
        raise GhError(f"gh 命令失败（exit {proc.returncode}）：gh {' '.join(cmd[1:])}\n{tail}")
    return proc.stdout or ""


@dataclass(frozen=True)
class CheckRun:
    """单条 CI 检查（CheckRun 或 StatusContext 归一化）。"""

    name: str
    conclusion: str  # 原始结论/状态词（SUCCESS/FAILURE/PENDING/…）
    bucket: str  # pass | fail | pending | skipped
    url: str = ""


def _bucket_for(conclusion: str | None) -> str:
    """检查结论 → 桶。conclusion 为空（进行中）按 pending 处理。"""
    if not conclusion:
        return "pending"
    up = conclusion.upper()
    if up in _FAIL_CONCLUSIONS:
        return "fail"
    if up == "SKIPPED":
        return "skipped"
    if up in _PASS_CONCLUSIONS:
        return "pass"
    return "pending"  # PENDING/IN_PROGRESS/未知结论一律保守按 pending（不轻判绿）


def parse_pr_view(raw: dict) -> "PrStatus":
    """gh pr view --json 输出 → PrStatus（纯函数，容错缺键）。"""
    rollup = raw.get("statusCheckRollup") or []
    checks = []
    for item in rollup:
        if not isinstance(item, dict):
            continue
        typename = str(item.get("__typename") or "CheckRun")
        name = str(item.get("name") or "?")
        if typename == "StatusContext":
            # StatusContext 用 state 字段（SUCCESS/FAILURE/PENDING/EXPECTED/ERROR）
            conclusion = str(item.get("state") or "") or None
            url = str(item.get("targetUrl") or "")
        else:
            conclusion = item.get("conclusion") or None
            url = str(item.get("detailsUrl") or "")
        checks.append(CheckRun(name, str(conclusion or ""), _bucket_for(conclusion), url))
    comments = tuple(
        str(c.get("body") or "")
        for c in (raw.get("comments") or [])
        if isinstance(c, dict)
    )
    issues = tuple(
        int(i["number"])
        for i in (raw.get("closingIssuesReferences") or [])
        if isinstance(i, dict) and isinstance(i.get("number"), int)
    )
    return PrStatus(
        number=int(raw.get("number") or 0),
        title=str(raw.get("title") or ""),
        url=str(raw.get("url") or ""),
        state=str(raw.get("state") or ""),
        is_draft=bool(raw.get("isDraft")),
        base_ref=str(raw.get("baseRefName") or ""),
        head_sha=str(raw.get("headRefOid") or ""),
        head_ref=str(raw.get("headRefName") or ""),
        mergeable=str(raw.get("mergeable") or ""),
        merge_state_status=str(raw.get("mergeStateStatus") or ""),
        checks=tuple(checks),
        comments=comments,
        closing_issues=issues,
    )


@dataclass(frozen=True)
class PrStatus:
    """PR 结构化状态（#379 合并决策的唯一输入）。"""

    number: int
    title: str
    url: str
    state: str
    is_draft: bool
    base_ref: str
    head_sha: str
    head_ref: str
    mergeable: str
    merge_state_status: str
    checks: tuple[CheckRun, ...] = ()
    comments: tuple[str, ...] = ()
    closing_issues: tuple[int, ...] = field(default_factory=tuple)

    def ci_state(self) -> str:
        """green / failing / pending / none（败优先于进行中；无检查 = none）。"""
        if not self.checks:
            return "none"
        buckets = {c.bucket for c in self.checks}
        if "fail" in buckets:
            return "failing"
        if "pending" in buckets:
            return "pending"
        return "green"  # 全 pass/skipped

    def failing_checks(self) -> list[str]:
        return [c.name for c in self.checks if c.bucket == "fail"]

    def pending_checks(self) -> list[str]:
        return [c.name for c in self.checks if c.bucket == "pending"]


def fetch_pr_status(pr: int, *, cwd: str | None = None, timeout: float = 60.0) -> PrStatus:
    """gh pr view <pr> --json … → PrStatus。pr 非正整数 / gh 失败 → GhError。"""
    try:
        pr_int = int(pr)
    except (TypeError, ValueError):
        raise GhError(f"PR 编号必须是正整数，收到：{pr!r}") from None
    if pr_int <= 0:
        raise GhError(f"PR 编号必须是正整数，收到：{pr!r}")
    out = run_gh(["pr", "view", str(pr_int), "--json", GH_VIEW_FIELDS], cwd=cwd, timeout=timeout)
    try:
        raw = json.loads(out)
    except json.JSONDecodeError as exc:
        raise GhError(f"gh 输出无法解析（非 JSON）：{exc}；请确认 gh 版本支持 --json {GH_VIEW_FIELDS}") from exc
    if not isinstance(raw, dict):
        raise GhError("gh 输出顶层不是 JSON 对象，无法解析 PR 状态")
    return parse_pr_view(raw)


def format_pr_status(st: PrStatus) -> str:
    """PrStatus → 模型可给人看的多行文本（工具返回用）。"""
    ci = st.ci_state()
    ci_label = {"green": "全绿", "failing": "有失败", "pending": "进行中", "none": "无检查"}[ci]
    lines = [
        f"PR #{st.number} {st.title}",
        f"  状态: {st.state}{'（draft）' if st.is_draft else ''} | 基线: {st.base_ref} | head: {st.head_ref} @ {st.head_sha}",
        f"  mergeable: {st.mergeable} / {st.merge_state_status}",
        f"  CI: {ci}（{ci_label}，共 {len(st.checks)} 项）",
    ]
    if st.failing_checks():
        lines.append(f"  失败检查: {', '.join(st.failing_checks())}")
    if st.pending_checks():
        lines.append(f"  进行中检查: {', '.join(st.pending_checks())}")
    if st.closing_issues:
        lines.append(f"  关联 issue: {', '.join(f'#{n}' for n in st.closing_issues)}")
    lines.append(f"  URL: {st.url}")
    return "\n".join(lines)


def _sha_matches(a: str, b: str) -> bool:
    """短/长 SHA 前缀匹配（结论可能记短 sha，head 为全 sha），大小写不敏感。"""
    x, y = a.strip().lower(), b.strip().lower()
    if not x or not y:
        return False
    return x == y or x.startswith(y) or y.startswith(x)


def find_verify_conclusion(comments: list[str] | tuple[str, ...]) -> tuple[str, str] | None:
    """评论流中最新的 verify 结论 → (结论, sha)；无 → None。

    解析单源 = workflow_agents.VERIFY_CONCLUSION_RE（#376）；评论按时间序，
    取最后一个匹配（新结论覆盖旧结论）。
    """
    from src.workflow_agents import VERIFY_CONCLUSION_RE  # 惰性 import（单源）

    found: tuple[str, str] | None = None
    for body in comments:
        for m in VERIFY_CONCLUSION_RE.finditer(body or ""):
            found = (m.group(1), m.group(2))
    return found


def verify_conclusion_for(st: PrStatus) -> tuple[str, str] | None:
    """PrStatus 评论流 → verify 结论（fetch 后直接可用的便捷入口）。"""
    return find_verify_conclusion(st.comments)
