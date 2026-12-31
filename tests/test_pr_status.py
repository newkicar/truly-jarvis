"""tests/test_pr_status.py — #379 AC①：gh CLI 包装 + PR 状态解析。

全 mock gh（subprocess.run 假桩），绝不真调 gh / 真触网。
目录纪律：.scratch/pr-status-test-tmp/<uuid> + os.makedirs；禁 tmp_path/tempfile。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid

import pytest

from src import pr_status
from src.pr_status import (
    GhError,
    PrStatus,
    fetch_pr_status,
    find_verify_conclusion,
    format_pr_status,
    parse_pr_view,
    run_gh,
)

_ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRATCH = os.path.join(_ROOT_DIR, ".scratch", "pr-status-test-tmp")


@pytest.fixture()
def scratch_dir(monkeypatch):
    """自建 scratch 目录（cwd 注入位），fixture 末尾清理。"""
    base = os.path.join(_SCRATCH, uuid.uuid4().hex[:12])
    os.makedirs(base, exist_ok=True)
    yield base
    shutil.rmtree(base, ignore_errors=True)


def _rollup_mixed() -> list[dict]:
    """混合检查：1 过 / 1 败 / 1 进行中（StatusContext 形态）。"""
    return [
        {"__typename": "CheckRun", "name": "lint", "conclusion": "SUCCESS", "detailsUrl": "https://x/1"},
        {"__typename": "CheckRun", "name": "test-windows", "conclusion": "FAILURE", "detailsUrl": "https://x/2"},
        {"__typename": "StatusContext", "name": "coverage/codecov", "state": "PENDING", "targetUrl": "https://x/3"},
    ]


def _raw_pr(
    *,
    number: int = 379,
    head_sha: str = "abc123def456",
    rollup: list[dict] | None = None,
    comments: list[dict] | None = None,
) -> dict:
    return {
        "number": number,
        "title": "feat(merge-queue): 合并队列 (#379)",
        "url": f"https://github.com/newkicar/truly-jarvis/pull/{number}",
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "main",
        "headRefOid": head_sha,
        "headRefName": f"feature/issue-{number}",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "statusCheckRollup": _rollup_mixed() if rollup is None else rollup,
        "comments": [{"author": {"login": "verify"}, "body": "结论：PASS @ abc123def456"}]
        if comments is None
        else comments,
        "closingIssuesReferences": [{"number": 379}],
    }


# ---------------------------------------------------------------------------
# AC①-a：mock gh 输出 → 解析断言
# ---------------------------------------------------------------------------


def test_parse_pr_view_full_fields():
    st = parse_pr_view(_raw_pr())
    assert st.number == 379
    assert st.head_sha == "abc123def456"
    assert st.head_ref == "feature/issue-379"
    assert st.base_ref == "main"
    assert st.mergeable == "MERGEABLE"
    assert st.state == "OPEN"
    assert st.is_draft is False
    assert st.closing_issues == (379,)
    assert len(st.comments) == 1
    assert "PASS @ abc123def456" in st.comments[0]


def test_parse_pr_view_check_buckets():
    st = parse_pr_view(_raw_pr())
    by_name = {c.name: c for c in st.checks}
    assert by_name["lint"].bucket == "pass"
    assert by_name["test-windows"].bucket == "fail"
    # StatusContext PENDING → pending 桶
    assert by_name["coverage/codecov"].bucket == "pending"


def test_ci_state_failing_pending_green_none():
    # 有败检查 → failing（败优先于进行中）
    st = parse_pr_view(_raw_pr())
    assert st.ci_state() == "failing"
    assert st.failing_checks() == ["test-windows"]
    assert st.pending_checks() == ["coverage/codecov"]
    # 全过 → green
    green = parse_pr_view(_raw_pr(rollup=[{"__typename": "CheckRun", "name": "lint", "conclusion": "SUCCESS"}]))
    assert green.ci_state() == "green"
    # skipped 不阻塞 green
    skipped = parse_pr_view(
        _raw_pr(rollup=[{"__typename": "CheckRun", "name": "legacy", "conclusion": "SKIPPED"}])
    )
    assert skipped.ci_state() == "green"
    # 有进行中无败 → pending
    pend = parse_pr_view(
        _raw_pr(rollup=[{"__typename": "CheckRun", "name": "ci", "conclusion": None, "status": "IN_PROGRESS"}])
    )
    assert pend.ci_state() == "pending"
    # 无检查 → none
    assert parse_pr_view(_raw_pr(rollup=[])).ci_state() == "none"


def test_fetch_pr_status_mock_gh_argv_and_parse(monkeypatch, scratch_dir):
    captured: list[list[str]] = []

    def fake_run(args, **kwargs):
        captured.append(list(args))
        return subprocess.CompletedProcess(args=args, returncode=0, stdout=json.dumps(_raw_pr()), stderr="")

    monkeypatch.setattr(pr_status.subprocess, "run", fake_run)
    st = fetch_pr_status(379, cwd=scratch_dir)
    assert st.number == 379
    assert st.head_sha == "abc123def456"
    # gh 必须以 list 参数化调用（无 shell），首参 gh、子命令 pr view
    assert captured and captured[0][0] == "gh"
    assert captured[0][1:3] == ["pr", "view"]
    assert "379" in captured[0]
    assert "--json" in captured[0]


def test_fetch_pr_status_bad_pr_number():
    with pytest.raises(GhError):
        fetch_pr_status(0)
    with pytest.raises(GhError):
        fetch_pr_status("x")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# AC①-b：gh 缺失 / 未登录 → 可行动错误
# ---------------------------------------------------------------------------


def test_run_gh_missing_cli_actionable(monkeypatch):
    def boom(args, **kwargs):
        raise FileNotFoundError("gh not found")

    monkeypatch.setattr(pr_status.subprocess, "run", boom)
    with pytest.raises(GhError) as ei:
        run_gh(["pr", "view", "1"])
    msg = str(ei.value)
    assert "gh" in msg.lower()
    # 可行动：给出安装 + 登录指引
    assert "auth login" in msg or "安装" in msg


class _FakeProc:
    """subprocess.run 替身返回形态（CompletedProcess 最小面）。"""

    def __init__(self, returncode: int, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_run_gh_not_authenticated_actionable(monkeypatch):
    def boom(args, **kwargs):
        return _FakeProc(1, stderr="gh: HTTP 401: Bad credentials\nauthentication required")

    monkeypatch.setattr(pr_status.subprocess, "run", boom)
    with pytest.raises(GhError) as ei:
        run_gh(["pr", "view", "1"])
    assert "gh auth login" in str(ei.value)


def test_run_gh_generic_failure_keeps_stderr_tail(monkeypatch):
    def boom(args, **kwargs):
        return _FakeProc(1, stderr="could not find PR for 999999")

    monkeypatch.setattr(pr_status.subprocess, "run", boom)
    with pytest.raises(GhError) as ei:
        run_gh(["pr", "view", "999999"])
    assert "could not find PR" in str(ei.value)


def test_run_gh_timeout_actionable(monkeypatch):
    def boom(args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args, timeout=5)

    monkeypatch.setattr(pr_status.subprocess, "run", boom)
    with pytest.raises(GhError) as ei:
        run_gh(["pr", "view", "1"], timeout=5)
    assert "超时" in str(ei.value)


# ---------------------------------------------------------------------------
# verify 结论解析（#379 核对口径，单源 workflow_agents.VERIFY_CONCLUSION_RE）
# ---------------------------------------------------------------------------


def test_find_verify_conclusion_latest_wins():
    comments = [
        "开工检查\n结论：PASS @ 1111111aaaa",
        "无关评论",
        "复验\n结论：FAIL @ 2222222bbbb",
    ]
    assert find_verify_conclusion(comments) == ("FAIL", "2222222bbbb")


def test_find_verify_conclusion_pass_plus_notes_precedence():
    # PASS+NOTES 必须先于 PASS 匹配（正则交替最长优先）
    assert find_verify_conclusion(["结论：PASS+NOTES @ deadbeef123"]) == ("PASS+NOTES", "deadbeef123")


def test_find_verify_conclusion_none():
    assert find_verify_conclusion(["LGTM", "无结论"]) is None
    assert find_verify_conclusion([]) is None


# ---------------------------------------------------------------------------
# 格式化（工具返回给模型的可读文本）
# ---------------------------------------------------------------------------


def test_format_pr_status_contains_key_facts():
    st = parse_pr_view(_raw_pr())
    text = format_pr_status(st)
    assert "#379" in text
    assert "abc123def456" in text
    assert "test-windows" in text  # 失败检查名可见
    assert "failing" in text or "失败" in text
    assert "379" in text  # 关联 issue


def test_pr_status_dataclass_is_frozen():
    st = parse_pr_view(_raw_pr())
    assert isinstance(st, PrStatus)
    with pytest.raises(Exception):
        st.number = 1  # type: ignore[misc]
