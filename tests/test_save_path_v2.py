"""save_path 放开（工单 10）：校验矩阵 + resolve + kernel 快照语义（vault 1 行 / workspace 0 行）。"""
from __future__ import annotations

import dataclasses
import uuid
from pathlib import Path

import pytest

from src import inbox_snapshots, project_paths, scheduler
from tests.conftest import make_fake_config

VALID = [
    "vault:Inbox",
    "vault:Inbox/",
    "vault:Inbox/Sub",
    "vault:Reports",
    "workspace:out/",
]

REJECTED = [
    ("vault:Notes", "可写区"),
    ("vault:Inbox/../Notes", "可写区"),
    ("workspace:../x", "逃逸"),
    ("/abs", "绝对"),
    ("C:/x", "盘符"),
    ("", "不能为空"),
    ("vault:", "可写区"),
    ("workspace:/abs", "绝对"),
    # #218 目录契约：末段带扩展名且无尾斜杠 = 文件形，拒
    ("out/reports.md", "输出目录"),
]


def test_validate_matrix_ok():
    for raw in VALID:
        scheduler.validate_schedule_save_path(raw)  # 不抛 = 合法


@pytest.mark.parametrize("raw,keyword", REJECTED)
def test_validate_matrix_rejected(raw, keyword):
    with pytest.raises(scheduler.ScheduleConfigError) as excinfo:
        scheduler.validate_schedule_save_path(raw)
    assert keyword in str(excinfo.value), f"{raw!r} 文案应含 {keyword!r}"


def test_resolve_save_path_matrix(tmp_path):
    cfg = make_fake_config(tmp_path)
    assert scheduler.resolve_save_path(cfg, "vault:Inbox") == (
        Path(cfg.vault_path, "Inbox").resolve()
    )
    assert scheduler.resolve_save_path(cfg, "workspace:out/") == (
        cfg.project_root / "out"
    ).resolve()
    # #218 目录契约：文件形在 validate 层即拒；目录形裸相对仍回落 project_root
    with pytest.raises(scheduler.ScheduleConfigError):
        scheduler.resolve_save_path(cfg, "out/reports.md")
    assert scheduler.resolve_save_path(cfg, "out/reports") == (
        cfg.project_root / "out" / "reports"
    ).resolve()
    # 显式空串在 resolve 层回落默认 vault:Inbox（校验在 load 层 fail-fast）
    assert scheduler.resolve_save_path(cfg, "") == (
        Path(cfg.vault_path, "Inbox").resolve()
    )


def test_resolve_vault_requires_knowledge_base(tmp_path):
    cfg = dataclasses.replace(make_fake_config(tmp_path), vault_path=None)
    with pytest.raises(scheduler.ScheduleConfigError) as excinfo:
        scheduler.resolve_save_path(cfg, "vault:Inbox")
    assert "jarvis.json" in str(excinfo.value)


def _fake_agent(body: str):
    class FakeAgent:
        def invoke(self, input, config=None):
            return {"messages": [type("M", (), {"type": "ai", "content": body})()]}

    return FakeAgent()


def _with_runtime_root(tmp_path):
    """把 inbox 快照 DB 重定向到 tmp_path（防污染真实 repo 根）。"""
    saved = project_paths._runtime_project_root
    project_paths.set_runtime_project_root(tmp_path)
    return saved


def test_run_task_vault_target_writes_snapshot(tmp_path):
    cfg = make_fake_config(tmp_path)
    saved = _with_runtime_root(tmp_path)
    try:
        tid = f"v2v-{uuid.uuid4().hex[:8]}"
        task = {"id": tid, "task": "调研 X", "save_path": "vault:Inbox"}
        scheduler._run_task(_fake_agent("正文"), cfg, task)
        root = project_paths.get_project_root()
        rows = inbox_snapshots.list_writes(root, f"sched-{tid}")
        assert len(rows) == 1
        assert rows[0]["virtual_path"].startswith("/vault/Inbox/")
        assert bool(rows[0]["pre_exists"]) is False
        assert list((cfg.vault_path / "Inbox").glob(f"{tid}-*.md"))
    finally:
        project_paths._runtime_project_root = saved


def test_run_task_workspace_target_no_snapshot(tmp_path):
    cfg = make_fake_config(tmp_path)
    saved = _with_runtime_root(tmp_path)
    try:
        tid = f"v2w-{uuid.uuid4().hex[:8]}"
        task = {"id": tid, "task": "调研 X", "save_path": "workspace:out"}
        scheduler._run_task(_fake_agent("正文"), cfg, task)
        root = project_paths.get_project_root()
        assert inbox_snapshots.list_writes(root, f"sched-{tid}") == []
        out_dir = cfg.project_root / "out"
        assert list(out_dir.glob(f"{tid}-*.md"))
    finally:
        project_paths._runtime_project_root = saved