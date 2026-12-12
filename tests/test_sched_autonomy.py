"""工单 03（#152，#149 子任务）测试：定时任务 autonomy 执行 + runs.jsonl 审计。

Seams：
- src.sched_autonomy（纯 helper + JSONL 状态文件）
- src.proxy_reviewer.latest_thread_record（本工单新增）
- src.scheduler._run_task（autonomy 三档矩阵 / pending 落盘 / 断路器降级闭环）
- fail-closed：LLM 不可用时 proxy_neutral_pipeline 拒绝而非放行

纪律：全部自建目录（不用 tmp_path——本机 pytest 基 temp 目录 WinError 5 中毒，
AGENTS.md 已知问题），目录名带 pid + 纳秒时戳避免同机并发撞名。
"""
import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import permissions, proxy_reviewer, sched_autonomy, scheduler
from tests.conftest import make_fake_config

# ---------------------------------------------------------------- 自建基目录

_BASES: list[Path] = []


def _new_base() -> Path:
    base = Path(tempfile.gettempdir()) / f"jarvis_sched_aut_{os.getpid()}_{time.time_ns()}"
    base.mkdir(parents=True)
    (base / "schedules").mkdir()
    _BASES.append(base)
    return base


@pytest.fixture(autouse=True)
def _cleanup_bases():
    yield
    for base in _BASES:
        shutil.rmtree(base, ignore_errors=True)
    _BASES.clear()


# ---------------------------------------------------------------- 测试替身


class FakeCheckpointer:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    def delete_thread(self, thread_id: str) -> None:
        self.deleted.append(thread_id)


class FakeAgent:
    """permission_state=None 时不挂属性 → getattr(agent, ...) 读到 None（无共享态档）。"""

    def __init__(self, result=None, error=None, checkpointer=None, permission_state=None):
        self.result = result
        self.error = error
        self.checkpointer = checkpointer
        if permission_state is not None:
            self.permission_state = permission_state
        self.calls = 0

    def invoke(self, input, config=None):  # noqa: ANN001, A002
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.result


def _ai_result(body: str = "正文") -> dict:
    return {"messages": [type("M", (), {"type": "ai", "content": body})()]}


def _interrupt_result(names: tuple[str, ...] = ("execute",), cmd: str = "curl https://example.com") -> dict:
    items = tuple(
        SimpleNamespace(value={"action_requests": [{"name": n, "args": {"command": cmd}} for n in names]})
        for _ in range(1)
    )
    return {"__interrupt__": items, "messages": []}


def _task(autonomy: str | None = None, tid: str = "t1") -> dict:
    t = {"id": tid, "task": "调研 X", "save_path": "vault:Inbox/", "requirements": "输出中文"}
    if autonomy is not None:
        t["autonomy"] = autonomy
    return t


def _seed_verdict(state: dict, tid: str, ts: str = "2026-12-12T08:00:01+00:00", **overrides) -> dict:
    """往 state 的 N 档裁决桶塞一条完整记录（模拟 invoke 期间流水线写入）。"""
    rec = {
        "ts": ts,
        "tool": "execute",
        "outcome": "deny",
        "verdict": "unsafe",
        "reasoning": "触碰敏感路径",
        "confidence": "high",
        "risk_class": "D",
        "note": "AI 裁决",
        "floor_hits": ["rm -rf"],
        "cmd": "rm -rf /tmp/x",
        "fingerprint": "fp-1",
        "thread_id": tid,
        "task_id": "t1",
        "cache_hit": False,
        "ai_used": True,
    }
    rec.update(overrides)
    state.setdefault(proxy_reviewer._PIPELINE_DECISIONS_KEY, {}).setdefault(tid, {})[
        rec["fingerprint"]
    ] = rec
    return rec


# ==================== 一、autonomy 三档矩阵（scheduler._run_task） ====================


def test_matrix_strict_interrupt_fails():
    """strict：中断 = 失败（既有路径），runs.jsonl failed 行，无 pending 标记。"""
    base = _new_base()
    cfg = make_fake_config(base)
    task = _task(autonomy="strict")
    state = {}
    agent = FakeAgent(result=_interrupt_result(), checkpointer=FakeCheckpointer(), permission_state=state)
    calls: list = []
    with pytest.raises(RuntimeError):
        scheduler._run_task(agent, cfg, task, on_done=lambda *a: calls.append(a))
    assert agent.calls == 1
    # 失败通知送达 + 磁盘 .error.md 标记
    assert len(calls) == 1
    t, ok, path, status = calls[0]
    assert t is task and ok is False and path.endswith(".error.md")
    assert status == "failed"  # 工单 10：strict 中断 = failed 三态
    errs = list((cfg.vault_path / "Inbox").glob("t1-*.error.md"))
    assert len(errs) == 1
    assert "触发" in errs[0].read_text(encoding="utf-8")
    # runs.jsonl：failed 行，strict 档 AI 字段全空
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "t1")
    assert len(rows) == 1
    r = rows[0]
    assert list(r.keys()) == list(sched_autonomy.RUN_KEYS)
    assert r["status"] == "failed" and r["autonomy"] == "strict"
    assert r["error"] and r["ts"]
    for k in ("verdict", "reasoning", "confidence", "risk_class", "outcome"):
        assert r[k] == ""
    # 无 pending 标记、无 reviews
    assert not list((cfg.vault_path / "Inbox").glob("t1-*.pending.md"))
    assert not (cfg.schedules_dir / "reviews.jsonl").exists()
    # strict 档：线程 proxy 保持关闭
    assert permissions.proxy_active(state, "sched-t1") is False


def test_matrix_proxy_interrupt_pending():
    """proxy：地板中断 → pending（标记 + on_done 通知），不 raise、不阻塞调度器。"""
    base = _new_base()
    cfg = make_fake_config(base)
    task = _task()  # 缺省 proxy
    state = {}
    cp = FakeCheckpointer()
    agent = FakeAgent(result=_interrupt_result(), checkpointer=cp, permission_state=state)
    calls: list = []
    scheduler._run_task(agent, cfg, task, on_done=lambda *a: calls.append(a))  # 不得 raise
    # 通知送达：pending 标记路径
    assert len(calls) == 1
    t, ok, path, status = calls[0]
    assert t is task and ok is False
    assert status == "pending"  # 工单 10：proxy 中断 = pending 三态
    pf = Path(path)
    assert pf.is_file() and pf.name.startswith("t1-") and pf.name.endswith(".pending.md")
    text = pf.read_text(encoding="utf-8")
    assert "execute" in text  # 待审批工具名
    assert "定时任务无审批交互" in text
    # runs.jsonl pending 行
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "t1")
    assert len(rows) == 1
    assert rows[0]["status"] == "pending" and rows[0]["autonomy"] == "proxy"
    # 线程清理照旧
    assert cp.deleted == ["sched-t1"]
    # 该线程 proxy 已开（档位落到共享 state，零重建语义）
    assert permissions.proxy_active(state, "sched-t1") is True


def test_pending_marker_carries_ai_verdict_and_review_line():
    """floor pending 通知含 AI 判定注记；proxy+review 档追加 reviews.jsonl。"""
    base = _new_base()
    cfg = make_fake_config(base)
    task = _task(autonomy="proxy+review")
    state = {}
    _seed_verdict(state, "sched-t1")
    agent = FakeAgent(result=_interrupt_result(), checkpointer=FakeCheckpointer(), permission_state=state)
    calls: list = []
    scheduler._run_task(agent, cfg, task, on_done=lambda *a: calls.append(a))
    text = Path(calls[0][2]).read_text(encoding="utf-8")
    assert "AI 判定：unsafe" in text
    assert "触碰敏感路径" in text
    # runs 行 AI 字段 = 种子记录
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "t1")
    assert rows[0]["status"] == "pending"
    assert {k: rows[0][k] for k in ("verdict", "reasoning", "confidence", "risk_class", "outcome")} == {
        "verdict": "unsafe",
        "reasoning": "触碰敏感路径",
        "confidence": "high",
        "risk_class": "D",
        "outcome": "deny",
    }
    # reviews.jsonl 一行（7 键契约 + 种子字段）
    revs = sched_autonomy.read_reviews(cfg.schedules_dir, "t1")
    assert len(revs) == 1
    assert list(revs[0].keys()) == list(sched_autonomy.REVIEW_KEYS)
    assert revs[0]["verdict"] == "unsafe" and revs[0]["risk_class"] == "D"
    assert revs[0]["cmd"] == "rm -rf /tmp/x" and revs[0]["ts"]


def test_matrix_proxy_success_ok():
    """proxy 档成功：结果照旧落盘，runs.jsonl ok 行，不写 reviews（仅 proxy+review 写）。"""
    base = _new_base()
    cfg = make_fake_config(base)
    task = _task()
    state = {}
    agent = FakeAgent(result=_ai_result(), checkpointer=FakeCheckpointer(), permission_state=state)
    calls: list = []
    scheduler._run_task(agent, cfg, task, on_done=lambda *a: calls.append(a))
    assert len(calls) == 1 and calls[0][1] is True and calls[0][2].endswith(".md")
    files = list((cfg.vault_path / "Inbox").glob("t1-*.md"))
    assert len(files) == 1 and "正文" in files[0].read_text(encoding="utf-8")
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "t1")
    assert [r["status"] for r in rows] == ["ok"]
    assert rows[0]["autonomy"] == "proxy" and rows[0]["error"] == ""
    assert not (cfg.schedules_dir / "reviews.jsonl").exists()
    assert permissions.proxy_active(state, "sched-t1") is True


def test_strict_and_proxy_do_not_write_reviews():
    """reviews.jsonl 只属于 proxy+review 档；strict/proxy 成功执行零审计行。"""
    base = _new_base()
    cfg = make_fake_config(base)
    scheduler._run_task(
        FakeAgent(result=_ai_result(), permission_state={}),
        cfg,
        _task(autonomy="strict", tid="a"),
    )
    scheduler._run_task(
        FakeAgent(result=_ai_result(), permission_state={}),
        cfg,
        _task(tid="b"),
    )
    assert not (cfg.schedules_dir / "reviews.jsonl").exists()
    rows = sched_autonomy.read_runs(cfg.schedules_dir)
    assert [r["task_id"] for r in rows] == ["a", "b"]
    assert {r["autonomy"] for r in rows} == {"strict", "proxy"}


def test_no_shared_state_falls_back_to_failure_path():
    """agent 无 permission_state（旧装配/非编译代理）：proxy 缺省档的中断回落失败路径。"""
    base = _new_base()
    cfg = make_fake_config(base)
    task = _task()
    agent = FakeAgent(result=_interrupt_result())  # 不挂 permission_state
    with pytest.raises(RuntimeError):
        scheduler._run_task(agent, cfg, task, on_done=None)
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "t1")
    assert [r["status"] for r in rows] == ["failed"]


# ==================== 二、断路器降级闭环 ====================


def test_breaker_downgrade_closed_loop():
    base = _new_base()
    cfg = make_fake_config(base)
    task = _task(autonomy="proxy")
    state = {}
    state[permissions.PROXY_REVIEW_BREAKERS_KEY] = {
        "sched-t1": {"streak": 3, "window": [0] * 10, "tripped": True}
    }
    calls: list = []
    scheduler._run_task(
        FakeAgent(result=_ai_result(), checkpointer=FakeCheckpointer(), permission_state=state),
        cfg,
        task,
        on_done=lambda *a: calls.append(a),
    )
    assert calls[0][1] is True  # 执行本身成功
    # 断路器闭合 → 降级 strict（downgrades.jsonl 一行）
    assert sched_autonomy.is_downgraded(cfg.schedules_dir, "t1") is True
    assert sched_autonomy.effective_autonomy(task, cfg.schedules_dir) == "strict"
    evts = [
        json.loads(line)
        for line in (cfg.schedules_dir / "downgrades.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [e["event"] for e in evts] == ["downgrade"]
    assert "断路器" in evts[0]["reason"]
    # 再次执行：已是降级态 → 不重复追加降级行（last-event-wins 防抖）
    scheduler._run_task(
        FakeAgent(result=_ai_result(), permission_state=state), cfg, task, on_done=None
    )
    evts2 = [
        json.loads(line)
        for line in (cfg.schedules_dir / "downgrades.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [e["event"] for e in evts2] == ["downgrade"]
    # 恢复闭环：restore_task（#157 面板 seam）
    out = sched_autonomy.restore_task(cfg.schedules_dir, "t1")
    assert "已恢复原 autonomy 档" in out
    assert sched_autonomy.is_downgraded(cfg.schedules_dir, "t1") is False
    assert sched_autonomy.effective_autonomy(task, cfg.schedules_dir) == "proxy"
    # 非降级态 / 空 id 的幂等与报错文案
    out2 = sched_autonomy.restore_task(cfg.schedules_dir, "t1")
    assert "未在降级态" in out2
    assert sched_autonomy.restore_task(cfg.schedules_dir, "") == "恢复任务需要非空任务 id"
    assert sched_autonomy.downgraded_task_ids(cfg.schedules_dir) == set()
    # 降级期间 runs 行 autonomy = strict（实际生效档）
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "t1")
    assert [r["autonomy"] for r in rows] == ["proxy", "strict"]


# ==================== 三、runs.jsonl schema ====================


def test_runs_line_schema_contract():
    base = _new_base()
    cfg = make_fake_config(base)
    state = {}
    _seed_verdict(state, "sched-t1")
    scheduler._run_task(
        FakeAgent(result=_ai_result(), permission_state=state),
        cfg,
        _task(autonomy="proxy+review"),
        on_done=None,
    )
    rows = sched_autonomy.read_runs(cfg.schedules_dir)
    assert len(rows) == 1
    r = rows[0]
    # 12 键固定 schema，键序 = 契约（工单 07：goal 尾键）
    assert list(r.keys()) == list(
        ("ts", "task_id", "status", "autonomy", "verdict", "reasoning",
         "confidence", "risk_class", "outcome", "duration_s", "error", "goal")
    )
    assert r["ts"] and r["task_id"] == "t1"
    assert r["status"] in sched_autonomy.RUN_STATUSES
    assert isinstance(r["duration_s"], (int, float)) and r["duration_s"] >= 0
    # AI 判定字段来自流水线裁决记录（工单验收：runs.jsonl 含 AI 判定字段）
    assert r["verdict"] == "unsafe" and r["reasoning"] == "触碰敏感路径"
    assert r["confidence"] == "high" and r["risk_class"] == "D" and r["outcome"] == "deny"


def test_runs_and_reviews_io_roundtrip():
    base = _new_base()
    sdir = base / "schedules"
    # 缺键补 ""，键序 = RUN_KEYS
    sched_autonomy.append_run(sdir, {"task_id": "x", "status": "ok"})
    rows = sched_autonomy.read_runs(sdir, "x")
    assert len(rows) == 1
    assert list(rows[0].keys()) == list(sched_autonomy.RUN_KEYS)
    assert rows[0]["ts"] == "" and rows[0]["error"] == ""
    # 坏行 / 非 dict 行跳过（读宽容）
    with (sdir / "runs.jsonl").open("a", encoding="utf-8") as fh:
        fh.write("not-json\n")
        fh.write(json.dumps(["not-a-dict"]) + "\n")
        fh.write("\n")
    assert len(sched_autonomy.read_runs(sdir, "x")) == 1
    assert sched_autonomy.read_runs(sdir)  # 无过滤读到全部
    # task_id 过滤
    sched_autonomy.append_review(sdir, {"task_id": "y", "cmd": "ls"})
    assert sched_autonomy.read_reviews(sdir, "y")[0]["cmd"] == "ls"
    assert sched_autonomy.read_reviews(sdir, "x") == []
    # make_*_record 契约
    rec = sched_autonomy.make_run_record(
        "t1", "ok", "proxy",
        verdict_rec={"verdict": "safe", "confidence": "high"},
        duration_s=1.25,
    )
    assert list(rec.keys()) == list(sched_autonomy.RUN_KEYS)
    assert rec["verdict"] == "safe" and rec["ts"]
    r2 = sched_autonomy.make_review_record("t1", None)
    assert list(r2.keys()) == list(sched_autonomy.REVIEW_KEYS)
    assert r2["cmd"] == "" and r2["ts"]


def test_make_run_record_goal_field_tail():
    """工单 07：goal 尾键 —— runs 行 11 → 12 键；goal-budget 入状态域。"""
    rec = sched_autonomy.make_run_record(
        "t1", "ok", "proxy", goal_field="active 1/4",
    )
    assert list(rec.keys()) == list(sched_autonomy.RUN_KEYS)
    assert len(rec) == 12
    assert rec["goal"] == "active 1/4"
    assert "goal-budget" in sched_autonomy.RUN_STATUSES
    # 非目标任务 goal 缺省 ""
    assert sched_autonomy.make_run_record("t1", "ok", "strict")["goal"] == ""


def test_append_run_backfills_goal_for_legacy_rows():
    """工单 07：旧 11 键行（无 goal）读回补 ""，键序仍 = RUN_KEYS。"""
    base = _new_base()
    sdir = base / "schedules"
    legacy = dict(
        zip(
            sched_autonomy.RUN_KEYS,
            ("2026-01-01T00:00:00Z", "t1", "ok", "strict", "", "",
             "", "", "", 0.0, ""),
        )
    )
    sched_autonomy.append_run(sdir, legacy)
    rows = sched_autonomy.read_runs(sdir, "t1")
    assert len(rows) == 1
    assert list(rows[0].keys()) == list(sched_autonomy.RUN_KEYS)
    assert rows[0]["goal"] == ""


# ==================== 四、fail-closed（LLM 不可用） ====================


def test_fail_closed_when_llm_unavailable():
    """state[PROXY_REVIEW_MODEL_KEY] 缺失（None）→ 流水线 deny，绝不 auto-allow。

    curl 为 N 档（judge_command_full == ('N', None, False)）且无地板命中，
    缺省 neutral_as="n" 不转档，直落 AI 主判层：模型 None → fail-closed 拒绝。
    流水线级断言即可（无需 graph）。
    """
    state = {permissions.PROXY_REVIEW_KEY: {"enabled": True}}  # 无模型键 = 不可用
    out = proxy_reviewer.proxy_neutral_pipeline(
        state, {"command": "curl https://example.com"}, task_id="t1"
    )
    assert out["outcome"] == "deny"
    rec = out["record"]
    assert rec["ai_used"] is False
    assert "fail-closed" in rec["note"]
    # 裁决记录照常落 state 审计桶（pending 路径可取用）
    assert proxy_reviewer.latest_thread_record(state, "")["outcome"] == "deny"


# ==================== 五、latest_thread_record 契约 ====================


def test_latest_thread_record_contract():
    assert proxy_reviewer.latest_thread_record(None, "t") is None
    assert proxy_reviewer.latest_thread_record({}, "t") is None
    state = {proxy_reviewer._PIPELINE_DECISIONS_KEY: "garbage"}
    assert proxy_reviewer.latest_thread_record(state, "t") is None
    state2 = {}
    _seed_verdict(state2, "t1", ts="2026-01-01T00:00:00+00:00", fingerprint="fp1")
    _seed_verdict(state2, "t1", ts="2026-01-02T00:00:00+00:00", fingerprint="fp2")
    got = proxy_reviewer.latest_thread_record(state2, "t1")
    assert got is not None and got["ts"] == "2026-01-02T00:00:00+00:00"
    # 浅拷贝独立性
    got["verdict"] = "MUTATED"
    assert state2[proxy_reviewer._PIPELINE_DECISIONS_KEY]["t1"]["fp2"]["verdict"] == "unsafe"
    # 非 dict 记录跳过；桶内全无效 → None
    bucket = state2[proxy_reviewer._PIPELINE_DECISIONS_KEY]["t1"]
    bucket["bad"] = "not-a-record"
    assert proxy_reviewer.latest_thread_record(state2, "t1")["fingerprint"] == "fp2"
    empty = {proxy_reviewer._PIPELINE_DECISIONS_KEY: {"t9": {"z": "x"}}}
    assert proxy_reviewer.latest_thread_record(empty, "t9") is None
    # ts 平局 → 字典序最后一条
    tie = {proxy_reviewer._PIPELINE_DECISIONS_KEY: {}}
    tie[proxy_reviewer._PIPELINE_DECISIONS_KEY]["t2"] = {
        "p": {"ts": "2026-01-01T00:00:00+00:00", "outcome": "allow"},
        "q": {"ts": "2026-01-01T00:00:00+00:00", "outcome": "deny"},
    }
    assert proxy_reviewer.latest_thread_record(tie, "t2")["outcome"] == "deny"
    # 缺键 thread
    assert proxy_reviewer.latest_thread_record(state2, "missing") is None


# ==================== 六、纯 helper ====================


def test_prepare_proxy_state_contract():
    assert sched_autonomy.prepare_proxy_state(None, "x", "proxy") is None
    assert sched_autonomy.prepare_proxy_state({}, "", "proxy") is None
    s1: dict = {}
    sched_autonomy.prepare_proxy_state(s1, "x", "proxy")
    assert permissions.proxy_active(s1, "x") is True
    s2: dict = {}
    sched_autonomy.prepare_proxy_state(s2, "x", "proxy+review")
    assert permissions.proxy_active(s2, "x") is True
    s3: dict = {}
    permissions.proxy_on(s3, "x")
    sched_autonomy.prepare_proxy_state(s3, "x", "strict")
    assert permissions.proxy_active(s3, "x") is False
    # 幂等重开
    sched_autonomy.prepare_proxy_state(s1, "x", "proxy")
    assert permissions.proxy_active(s1, "x") is True


def test_effective_autonomy_default_and_override():
    sdir = _new_base() / "schedules"
    assert sched_autonomy.effective_autonomy(None, sdir) == "proxy"
    assert sched_autonomy.effective_autonomy({}, sdir) == "proxy"
    assert sched_autonomy.effective_autonomy({"autonomy": "strict"}, sdir) == "strict"
    assert sched_autonomy.effective_autonomy({"autonomy": "bogus"}, sdir) == "proxy"
    assert sched_autonomy.effective_autonomy({"autonomy": "proxy-review"}, sdir) == "proxy+review"
    t = {"id": "d1"}
    assert sched_autonomy.effective_autonomy(t, sdir) == "proxy"
    sched_autonomy.record_downgrade(sdir, "d1", "断路器")
    assert sched_autonomy.effective_autonomy(t, sdir) == "strict"


def test_downgrades_last_event_wins():
    sdir = _new_base() / "schedules"
    assert sched_autonomy.downgraded_task_ids(sdir) == set()
    sched_autonomy.record_downgrade(sdir, "a", "断路器")
    sched_autonomy.record_restore(sdir, "a")
    sched_autonomy.record_downgrade(sdir, "a")
    assert sched_autonomy.is_downgraded(sdir, "a") is True
    sched_autonomy.record_restore(sdir, "a")
    assert sched_autonomy.is_downgraded(sdir, "a") is False
    # 多任务隔离（面板 #157 清单源）
    sched_autonomy.record_downgrade(sdir, "b")
    assert sched_autonomy.downgraded_task_ids(sdir) == {"b"}
    # 坏行不破坏读
    with (sdir / "downgrades.jsonl").open("a", encoding="utf-8") as fh:
        fh.write("garbage\n")
    assert sched_autonomy.downgraded_task_ids(sdir) == {"b"}
    assert sched_autonomy.is_downgraded(sdir, "") is False


def test_ai_fields_from():
    keys = ("verdict", "reasoning", "confidence", "risk_class", "outcome")
    assert sched_autonomy.ai_fields_from(None) == {k: "" for k in keys}
    assert sched_autonomy.ai_fields_from({}) == {k: "" for k in keys}
    assert sched_autonomy.ai_fields_from({"verdict": None, "risk_class": "D"})["verdict"] == ""
    assert sched_autonomy.ai_fields_from({"verdict": "safe"})["verdict"] == "safe"


# ---------------------------------------------------------------- 工单 05 面板历史列


def _hist_row(tid, status="ok", **updates):
    rec = sched_autonomy.make_run_record(tid, status, "proxy")
    for k, v in updates.items():
        rec[k] = v
    return rec


def test_task_run_history_missing():
    sdir = _new_base() / "schedules"
    assert sched_autonomy.task_run_history(sdir, "a") == {"state": "missing", "rows": []}
    assert sched_autonomy.format_run_history_tooltip(sdir, "a") == "该任务尚无运行历史（未产生 runs.jsonl）"


def test_task_run_history_empty_vs_data():
    sdir = _new_base() / "schedules"
    assert sched_autonomy.task_run_history(sdir, "a")["state"] == "missing"
    sched_autonomy.append_run(sdir, _hist_row("a"))
    assert sched_autonomy.task_run_history(sdir, "zz") == {"state": "empty", "rows": []}
    sched_autonomy.append_run(sdir, _hist_row("a", status="failed", error="boom"))
    hist = sched_autonomy.task_run_history(sdir, "a")
    assert hist["state"] == "data"
    assert [r["status"] for r in hist["rows"]] == ["ok", "failed"]
    # limit=0 / None = 全量；limit=1 取最新一条
    assert len(sched_autonomy.task_run_history(sdir, "a", limit=0)["rows"]) == 2
    assert len(sched_autonomy.task_run_history(sdir, "a", limit=None)["rows"]) == 2
    last1 = sched_autonomy.task_run_history(sdir, "a", limit=1)
    assert [r["status"] for r in last1["rows"]] == ["failed"]


def test_task_run_history_last_n_ascending():
    sdir = _new_base() / "schedules"
    for i in range(5):
        sched_autonomy.append_run(sdir, _hist_row("a", ts=f"2026-12-12T0{i}:00:00+00:00"))
    rows = sched_autonomy.task_run_history(sdir, "a", limit=3)["rows"]
    assert [r["ts"] for r in rows] == [f"2026-12-12T0{i}:00:00+00:00" for i in (2, 3, 4)]
    # 其他任务的行不泄漏
    sched_autonomy.append_run(sdir, _hist_row("other"))
    assert len(sched_autonomy.task_run_history(sdir, "a", limit=9)["rows"]) == 5


def test_format_run_history_line_three_states():
    sdir = _new_base() / "schedules"
    assert sched_autonomy.format_run_history_line(sdir, "x") == "无运行历史"
    sched_autonomy.append_run(sdir, _hist_row("x"))
    assert sched_autonomy.format_run_history_line(sdir, "y") == "该任务尚未运行"
    sched_autonomy.append_run(sdir, _hist_row("x", ts="2026-12-12T06:00:00+00:00", verdict="safe"))
    assert (
        sched_autonomy.format_run_history_line(sdir, "x")
        == "最近 2 次: ok → ok（最新 2026-12-12 06:00:00Z） | AI 判定 safe"
    )


def test_format_run_history_tooltip_truncates_long_fields():
    sdir = _new_base() / "schedules"
    sched_autonomy.append_run(
        sdir,
        _hist_row(
            "b",
            status="failed",
            ts="2026-12-12T06:00:00+00:00",
            error="boom" * 100,
            verdict="risky",
            confidence="0.9",
            risk_class="B",
            reasoning="因为" * 100,
        ),
    )
    tip = sched_autonomy.format_run_history_tooltip(sdir, "b")
    assert "2026-12-12 06:00:00Z [failed]" in tip
    assert "AI 判定 risky（置信度 0.9，风险 B）" in tip
    # reasoning 截断 80 字（"因为" × 40 在内、× 41 不在）
    assert "因为" * 40 in tip and "因为" * 41 not in tip
    # error 截断 120 字（"boom" × 30 在内、× 31 不在）
    assert "错误: " + "boom" * 30 in tip and "boom" * 31 not in tip
    # empty 态（文件在但无该任务行）
    assert sched_autonomy.format_run_history_tooltip(sdir, "z") == "该任务尚未运行"


def test_format_proxy_summary_line_missing_empty():
    sdir = _new_base() / "schedules"
    assert sched_autonomy.format_proxy_summary_line(sdir, "a") == "无判定"
    sched_autonomy.append_run(sdir, _hist_row("b", ts="2026-12-12T05:00:00+00:00"))
    # empty 态：runs.jsonl 在但无该任务行
    assert sched_autonomy.format_proxy_summary_line(sdir, "a") == "无判定"


def test_format_proxy_summary_line_chain_and_truncation():
    sdir = _new_base() / "schedules"
    sched_autonomy.append_run(sdir, _hist_row("a", ts="2026-12-12T05:00:00+00:00"))
    assert sched_autonomy.format_proxy_summary_line(sdir, "a") == "最近 1 判定: —"
    sched_autonomy.append_run(
        sdir,
        _hist_row("a", ts="2026-12-12T06:00:00+00:00", verdict="safe", reasoning="只读命令"),
    )
    assert sched_autonomy.format_proxy_summary_line(sdir, "a") == "最近 2 判定: — → safe（只读命令）"
    sched_autonomy.append_run(
        sdir,
        _hist_row("a", ts="2026-12-12T07:00:00+00:00", verdict="risky", reasoning="x" * 60),
    )
    assert sched_autonomy.format_proxy_summary_line(sdir, "a") == "最近 3 判定: — → safe → risky（" + "x" * 40 + "…）"
    assert sched_autonomy.format_proxy_summary_line(sdir, "a", limit=2) == "最近 2 判定: safe → risky（" + "x" * 40 + "…）"
