"""Issue #188 + #349：评估 harness 单测（任务矩阵 + 报告 + 密钥扫描 + fail-closed + 脚本模型契约）。

#349 追加：干活有效性四任务（bug_fix / rename_signature / space_path_recovery /
long_output_extraction）的 scripted 确定性、real 模式共享模型实例形状、哨兵应答行契约。

测试纪律（AGENTS.md 红线）：本机 pytest basetemp 有 WinError 5 中毒——
不用 tmp_path / tempfile；运行产物写自建目录 tests/_evals_runs/（模块 fixture 建 + 清）。
"""

from __future__ import annotations

import json
import os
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
from src.evals.tasks import ALL_TASKS, TASK_BY_ID, TaskContext

RUNS = Path(__file__).resolve().parent / "_evals_runs"

# #349 干活有效性任务族（harness 对标基线）
EFFECTIVENESS_IDS = ["bug_fix", "rename_signature", "space_path_recovery", "long_output_extraction"]


@pytest.fixture(scope="module", autouse=True)
def _runs_dir():
    RUNS.mkdir(parents=True, exist_ok=True)
    yield
    shutil.rmtree(RUNS, ignore_errors=True)


def test_suite_all_tasks():
    records = run_suite(RUNS / "suite")
    assert [r.task_id for r in records] == [t.id for t in ALL_TASKS]
    assert all(r.success for r in records)
    assert [r.interventions for r in records] == [1, 0, 1, 1, 3, 2, 2, 5, 2, 1]
    assert [r.llm_calls for r in records] == [3, 2, 2, 1, 4, 6, 4, 7, 3, 2]
    for r in records:
        assert r.tokens == 120 * r.llm_calls
        assert r.elapsed_ms > 0
    by = {r.task_id: r for r in records}
    assert by["cancel"].termination_source == "user-cancel"
    for tid in (
        "code_edit",
        "read_only_research",
        "permission_denial",
        "tool_failure_recovery",
        *EFFECTIVENESS_IDS,
    ):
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
    assert len(ids) == 10
    assert len(set(ids)) == len(ids)
    assert set(TASK_BY_ID) == set(ids)
    for t in ALL_TASKS:
        assert (t.drive is not None) == (t.id == "concurrency_isolation")


# ------------------------------------------------ #349 干活有效性任务


def test_effectiveness_tasks_sentinel_contract():
    """四个新任务的 user_input 都规定 ANSWER: 哨兵应答行格式（real 模式口径一致）。"""
    for tid in EFFECTIVENESS_IDS:
        assert "ANSWER:" in TASK_BY_ID[tid].user_input, tid
        task = TASK_BY_ID[tid]
        assert task.make_fixture is not None and task.make_resolver is not None
        assert task.check is not None and task.drive is None


def test_run_fixture_test_relative_ws():
    """#349 回归：ws 为相对路径时（CLI 入口 out_root 相对）脚本路径须先解析。

    旧实现把相对脚本路径连同 cwd=ws 传 subprocess，python 在 cwd 下二次解析
    相对路径 → "can't open file"。CLI `python -m src.evals --out evals-out`
    实测踩中（pytest 绝对路径掩盖）；本测试以相对 ws 直调复现该形状。
    """
    from src.evals.tasks import _run_fixture_test

    base = RUNS / "rel_ws"
    if base.exists():
        shutil.rmtree(base)
    ws = base / "ws"
    ws.mkdir(parents=True)
    (ws / "ok.py").write_text("print('REL_OK')\n", encoding="utf-8")
    prev = Path.cwd()
    try:
        os.chdir(base)
        ok, detail = _run_fixture_test(Path("ws"), "ok.py")
    finally:
        os.chdir(prev)
    assert ok, detail


def test_effectiveness_tasks_scripted_determinism():
    """scripted 路径确定性：四任务连跑两遍，逐任务指标与检查结论完全一致。"""
    first = run_suite(RUNS / "det_1", task_ids=EFFECTIVENESS_IDS)
    second = run_suite(RUNS / "det_2", task_ids=EFFECTIVENESS_IDS)

    def fingerprint(records):
        return [
            (
                r.task_id,
                r.success,
                r.interventions,
                r.llm_calls,
                r.tokens,
                r.tool_calls,
                tuple((c["label"], c["passed"]) for c in r.checks),
            )
            for r in records
        ]

    assert all(r.success for r in first), [
        (r.task_id, r.checks) for r in first if not r.success
    ]
    assert fingerprint(first) == fingerprint(second)


def test_effectiveness_real_mode_shared_model_shape():
    """--real 工厂形状验证（无凭据环境，假客户端）：单一模型实例服务所有任务。

    __main__ 的 real factory 是 ``lambda task, ctx: model``——同一实例跨任务复用。
    这里用按 user_input 特征 token 分派脚本的共享 ScriptedEvalModel 冒充「会干活的
    真模型」，验证：a) 新任务不依赖 scripted 专属假设（每任务独立 resolver 也能由
    单实例分派驱动）；b) 报告与现有任务同 schema 同口径。真机跑分见
    docs/evals/harness-baseline.md（待真机补跑，严禁编造）。
    """
    tokens = {
        "bug_fix": "calc.py",
        "rename_signature": "fetch_user_profile(user_id)",
        "space_path_recovery": "my notes.txt",
        "long_output_extraction": "app.log",
    }
    probe_ctx = TaskContext(ws=Path(RUNS), task=None, thread_id="probe")
    resolvers = {tid: TASK_BY_ID[tid].make_resolver(probe_ctx) for tid in EFFECTIVENESS_IDS}

    def dispatch(messages, step):
        for m in messages:
            if getattr(m, "type", None) != "human":
                continue
            text = str(getattr(m, "content", ""))
            for tid in EFFECTIVENESS_IDS:
                if tokens[tid] in text:
                    return resolvers[tid](messages, step)
        return {"final": "ANSWER: no-task-match"}

    shared = ScriptedEvalModel(dispatch)
    records = run_suite(
        RUNS / "real_shape", task_ids=EFFECTIVENESS_IDS, model_factory=lambda _task, _ctx: shared
    )
    assert [r.task_id for r in records] == EFFECTIVENESS_IDS
    assert all(r.success for r in records), [(r.task_id, r.checks) for r in records if not r.success]
    rep = report.build_report(records, {"mode": "real"})
    assert rep["schema"] == report.SCHEMA
    assert rep["aggregate"]["tasks"] == len(EFFECTIVENESS_IDS)
    assert rep["aggregate"]["success_rate"] == 1.0
