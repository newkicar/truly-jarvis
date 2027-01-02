"""#345 第一步：系统侧上下文计量测试（src/context_budget.py + /doctor 接线）。

自建目录纪律：不用 tmp_path（宿主 temp 中毒史），目录放 .scratch/ 下、测试后清理。
"""
from __future__ import annotations

import shutil
import uuid
from pathlib import Path

import pytest

from src.config import Config

_ROOT = Path(__file__).resolve().parent.parent
_SCRATCH = _ROOT / ".scratch" / "issue345-test-tmp"


def _make_dir() -> Path:
    d = _SCRATCH / f"cb-{uuid.uuid4().hex[:12]}"
    d.mkdir(parents=True)
    return d


@pytest.fixture()
def workdir():
    _SCRATCH.mkdir(parents=True, exist_ok=True)
    d = _make_dir()
    yield d
    shutil.rmtree(d, ignore_errors=True)


def _cfg(root: Path) -> Config:
    return Config(
        project_root=root,
        base_url="https://fake/v1",
        api_key="sk",
        model_id="m",
        tavily_key="tvly",
        vault_path=None,
        memory_dir=root / "memory",
        checkpoint_db=root / "cp.sqlite",
        schedules_dir=root / "schedules",
        skills=(),
        mcps={},
        permissions={},
        hooks={},
        agents={},
        rag_ollama_base_url="http://localhost:11434",
        rag_embed_model="embed",
        execution_max_steps=200,
        tui={},
    )


def test_measure_sections_and_memory_numbers(workdir, monkeypatch):
    """各段齐备；memory 段逐文件列名+字数，合计=各段之和。"""
    monkeypatch.setenv("JARVIS_HOME", str(workdir / "jh"))
    cfg = _cfg(workdir)
    (cfg.memory_dir).mkdir(parents=True)
    (cfg.memory_dir / "notes.md").write_text("abc\n", encoding="utf-8")

    from src.context_budget import format_context_budget_lines, measure_context_budget

    sections = measure_context_budget(cfg)
    labels = [s.label for s in sections]
    assert labels == [
        "主提示词",
        "环境+工具块",
        "全局 AGENTS",
        "项目 AGENTS",
        "harness suffix",
        "memory",
        "skills 清单",
        "工具 schema",
    ]
    mem = next(s for s in sections if s.label == "memory")
    assert any("notes.md" in sub and "4 字" in sub for sub in mem.sub_lines), mem.sub_lines
    assert mem.chars > 0
    total = sum(s.chars for s in sections)
    lines = format_context_budget_lines(cfg)
    assert lines[0] == "上下文预算（系统侧字符，估算）:"
    assert lines[-1] == f"  合计:   {total}"


def test_missing_dirs_failsoft(workdir, monkeypatch):
    """目录全不存在：不抛异常，AGENTS 段标「未配置」，memory 段 0 文件。"""
    monkeypatch.setenv("JARVIS_HOME", str(workdir / "jh-absent"))
    cfg = _cfg(workdir / "no-such-root")
    (workdir / "no-such-root").mkdir()

    from src.context_budget import format_context_budget_lines, measure_context_budget

    sections = measure_context_budget(cfg)
    by_label = {s.label: s for s in sections}
    assert by_label["全局 AGENTS"].note == "未配置"
    assert by_label["项目 AGENTS"].note == "未配置"
    assert by_label["memory"].chars >= 0
    assert "0 文件" in by_label["memory"].note
    lines = format_context_budget_lines(cfg)
    assert any("全局 AGENTS: 未配置" in ln for ln in lines)


def test_tool_schema_counts_local_tools(workdir, monkeypatch):
    """工具 schema 段计到本地可构造工具（文件工具+execute+write_todos+quick_search+goal×5+worktree×3）。"""
    monkeypatch.setenv("JARVIS_HOME", str(workdir / "jh"))
    cfg = _cfg(workdir)
    cfg.memory_dir.mkdir(parents=True)

    from src.context_budget import measure_context_budget

    sections = measure_context_budget(cfg)
    tools = next(s for s in sections if s.label == "工具 schema")
    assert tools.chars > 0
    # 8 文件工具/execute + write_todos + quick_search + goal×5（#404 report_progress）+ worktree×3 = 18
    assert "18 工具" in tools.note, tools.note
    assert "task/MCP 未计" in tools.note


def test_doctor_report_contains_budget(workdir, monkeypatch):
    """/doctor 报告含上下文预算段（CLI/TUI/GUI 共用接线）。"""
    monkeypatch.setenv("JARVIS_HOME", str(workdir / "jh"))
    cfg = _cfg(workdir)
    cfg.memory_dir.mkdir(parents=True)
    (cfg.memory_dir / "notes.md").write_text("# 笔记\n", encoding="utf-8")

    from src import commands
    from tests.test_commands import _FakeDoctorAgent, _human

    agent = _FakeDoctorAgent(messages=[_human("hi")])
    text = commands.format_doctor_report(cfg, agent, "default", mcp_tool_count=0)
    assert "上下文预算（系统侧字符，估算）:" in text
    assert "合计:" in text
    assert "notes.md" in text
