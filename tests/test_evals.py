"""Issue #188：评估 harness 单测（六任务矩阵 + 报告 + 密钥扫描 + fail-closed + 脚本模型契约）。

测试纪律（AGENTS.md 红线）：本机 pytest basetemp 有 WinError 5 中毒——
不用 tmp_path / tempfile；运行产物写自建目录 tests/_evals_runs/（模块 fixture 建 + 清）。
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage

from src.evals import report
from src.evals.real_model import (
    RealModelRejected,
    build_real_model,
    real_model_from_env,
)
from src.evals.runner import run_suite
from src.evals.scripted_model import ScriptedEvalModel, current_step, linear_script
from src.evals.tasks import ALL_TASKS, TASK_BY_ID

RUNS = Path(__file__).resolve().parent / "_evals_runs"


@pytest.fixture(scope="module", autouse=True)
def _runs_dir():
    RUNS.mkdir(parents=True, exist_ok=True)
    yield
    shutil.rmtree(RUNS, ignore_errors=True)


def test_suite_all_tasks():
    records = run_suite(RUNS / "suite")
    assert [r.task_id for r in records] == [t.id for t in ALL_TASKS]
    assert all(r.success for r in records)
    assert [r.interventions for r in records] == [1, 0, 1, 1, 3, 2]
    assert [r.llm_calls for r in records] == [3, 2, 2, 1, 4, 6]
    for r in records:
        assert r.tokens == 120 * r.llm_calls
        assert r.elapsed_ms > 0
    by = {r.task_id: r for r in records}
    assert by["cancel"].termination_source == "user-cancel"
    for tid in ("code_edit", "read_only_research", "permission_denial", "tool_failure_recovery"):
        assert by[tid].termination_source is None
    conc = by["concurrency_isolation"]
    assert conc.termination_source is None
    assert len(conc.extra.get("sessions", [])) == 2


def test_report_and_secrets():
    records = run_suite(RUNS / "report", task_ids=["code_edit", "read_only_research"])
    rep = report.build_report(records, {"mode": "scripted"})
    out = RUNS / "report"
    (out / "evals-report.json").write_text(json.dumps(rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "evals-report.md").write_text(report.render_markdown(rep), encoding="utf-8")
    assert (out / "evals-report.json").is_file()
    assert (out / "evals-report.md").is_file()
    assert report.scan_for_secrets(out) == []


def test_report_markdown_shape():
    records = run_suite(RUNS / "report_md", task_ids=["cancel"])
    rep = report.build_report(records, {"mode": "scripted"})
    md = report.render_markdown(rep)
    assert "## Aggregate" in md
    assert "### [PASS] cancel" in md
    assert rep["aggregate"]["success_rate"] == 1.0


def test_real_model_rejects_sentinel_trio():
    with pytest.raises(RealModelRejected):
        build_real_model("https://eval.invalid/v1", "sk-eval-not-a-real-key", "scripted-eval")


def test_real_model_rejects_empty():
    with pytest.raises(RealModelRejected):
        build_real_model("", "", "")


def test_real_model_rejects_prefix_key():
    with pytest.raises(RealModelRejected):
        build_real_model("https://api.openai.com/v1", "sk-eval-xyz", "m")


def test_real_model_rejects_sentinel_url():
    with pytest.raises(RealModelRejected):
        build_real_model("https://eval.invalid/v1", "sk-live-abc123", "m")


def test_real_model_from_env_fail_closed(monkeypatch):
    for key in ("BASE_URL", "API_KEY", "MODEL_ID"):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(RealModelRejected):
        real_model_from_env()


def test_build_real_model_live_shape():
    from langchain_openai import ChatOpenAI

    model = build_real_model("https://api.openai.com/v1", "sk-live-demo-0001", "gpt-x")
    assert isinstance(model, ChatOpenAI)


def test_scripted_stream_contract():
    model = ScriptedEvalModel(
        linear_script(
            [
                {"tool_calls": [{"name": "write_file", "args": {"file_path": "x.py", "content": "1\n"}}]},
                {"final": "done"},
            ]
        )
    )
    chunks = list(model.stream([HumanMessage("hi")]))
    # BaseChatModel.stream 直接产出 AIMessageChunk（无 .message 层）；
    # 尾部 chunk 带 chunk_position="last" 标记，故不断言总条数，
    # 改断言首个带 tool_calls 的原始 chunk 即模型自产 chunk
    assert len(chunks) >= 1
    first = next(c for c in chunks if c.tool_calls)
    assert isinstance(first, AIMessageChunk)
    assert first.tool_calls[0]["name"] == "write_file"


def test_linear_script_clamp_and_step():
    steps = [{"final": "s0"}, {"final": "s1"}, {"final": "s2"}]
    resolver = linear_script(steps)
    msgs = [HumanMessage("hi")]
    assert resolver(msgs, 99) is steps[-1]
    assert resolver(msgs, 0) is steps[0]
    ai_tool = AIMessage("x", tool_calls=[{"name": "t", "args": {}, "id": "c1", "type": "tool_call"}])
    assert current_step([HumanMessage("a")]) == 0
    assert current_step([HumanMessage("a"), ai_tool]) == 1
    mixed = [HumanMessage("a"), ai_tool, HumanMessage("b"), AIMessage("y")]
    assert current_step(mixed) == 0


def test_task_metadata():
    ids = [t.id for t in ALL_TASKS]
    assert len(ids) == 6
    assert len(set(ids)) == len(ids)
    assert set(TASK_BY_ID) == set(ids)
    for t in ALL_TASKS:
        assert (t.drive is not None) == (t.id == "concurrency_isolation")
