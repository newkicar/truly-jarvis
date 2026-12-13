"""#149 工单 02：N 档判定流水线（proxy_neutral_pipeline）单测。

覆盖 #151 验收：交互/定时对拍（task_id "" vs "sched-*"）、地板 HITL 携带
AI verdict + reasoning（informed approval）、LLM 不可用 fail-closed deny、
/proxy off 与文件工具行为回归不变（零模型 / 零审计 / LAST {}）、
neutral_as 旋钮（n/s/s-no-structural，S/D 档不动 D6）、裁决缓存去重（G4）、
断路器回落（G2 不写审计）、覆盖预算耗尽 deny→ask、审计行 G3 键契约。

纯内存假模型 + 自建目录纪律（.scratch/proxy-pipeline-test-tmp/<uuid>，
本机 pytest 基 temp 目录 WinError 5 中毒，禁用 tmp_path / tempfile.mkdtemp）。
"""

import json
import os
import shutil
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

import src.proxy_reviewer as pr
from src import jump_in_queue as jq
from src.config import resolve_proxy_review
from src.permissions import (
    PROXY_NEUTRAL_AS_KEY,
    PROXY_REVIEW_BREAKERS_KEY,
    _action_for_args,
    build_permission_interrupts,
    proxy_on,
)
from src.proxy_reviewer import proxy_neutral_pipeline, proxy_review_note

SAFE_JSON = '{"verdict": "safe", "reasoning": "只读操作", "confidence": "high", "risk_class": ""}'
RISKY_JSON = '{"verdict": "risky", "reasoning": "风险操作", "confidence": "high", "risk_class": "破坏性"}'
LOWSAFE_JSON = '{"verdict": "safe", "reasoning": "把握不足", "confidence": "low", "risk_class": ""}'

# N 档命令（默认无 safe/danger 规则命中、无地板命中、非结构）
N_CMD = "curl http://example.com"
# 结构不明 N（重定向 → structural=True，供 s-no-structural 判别）
STRUCT_N_CMD = "curl http://example.com > out.log"
# 地板 rm-rf 族命中命令（门内为 D 档；流水线直调时只看地板，与档位无关）
FLOOR_CMD = "rm -rf /tmp/javis-target"
# 内置 D 族命令（旋钮不得升档，D6）
D_CMD = "rm -rf /tmp/javis-target"


@pytest.fixture(autouse=True)
def env():
    jq.set_current_thread_id(None)
    pr.clear_review_cache()
    d = os.path.join(".scratch", "proxy-pipeline-test-tmp", uuid.uuid4().hex)
    os.makedirs(d)
    namespace = SimpleNamespace(tmp=Path(d), audit=Path(d) / "audit.jsonl")
    yield namespace
    shutil.rmtree(d, ignore_errors=True)
    parent = os.path.dirname(d)
    try:
        os.rmdir(parent)
    except OSError:
        pass
    jq.set_current_thread_id(None)
    pr.clear_review_cache()


class FakeModel:
    def __init__(self, content="", error=None):
        self.content = content
        self.error = error
        self.calls = 0
        self.last_prompt = ""

    def invoke(self, prompt, **kwargs):
        self.calls += 1
        self.last_prompt = prompt
        if self.error is not None:
            exc = self.error() if callable(self.error) else self.error
            raise exc
        return SimpleNamespace(content=self.content)


def _make_state(env, model, *, enabled=True, retries=3, neutral_as=None,
                tid="t1", proxy_thread=True, permissions=None,
                audit="audit.jsonl"):
    cfg = resolve_proxy_review({})
    cfg["enabled"] = enabled
    cfg["audit_log"] = str(Path(env.tmp) / audit)
    cfg["retries"] = retries
    io, state = build_permission_interrupts(
        permissions or {},
        project_root=env.tmp,
        proxy_review=cfg,
        proxy_review_model=model,
    )
    state["thread_id"] = tid
    if neutral_as is not None:
        state[PROXY_NEUTRAL_AS_KEY] = neutral_as
    if proxy_thread:
        proxy_on(state, tid)
    return io, state


def _audit_lines(audit_path):
    try:
        text = Path(audit_path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _run(state, cmd, *, task_id="", task_context="", tool="execute"):
    return proxy_neutral_pipeline(
        state, {"command": cmd}, tool=tool, task_id=task_id, task_context=task_context
    )

# ---------- 验收 1：对拍（交互 task_id="" vs 定时 task_id="sched-*" 结论一致） ----------

def test_pairing_interactive_vs_scheduled_same_outcome(env):
    m_int = FakeModel(SAFE_JSON)
    m_sch = FakeModel(SAFE_JSON)
    io1, s_int = _make_state(env, m_int, tid="t-int", audit="audit_int.jsonl")
    io2, s_sch = _make_state(env, m_sch, tid="t-sched", audit="audit_sched.jsonl")
    r1 = _run(s_int, N_CMD, task_id="")
    r2 = _run(s_sch, N_CMD, task_id="sched-02", task_context="定时同步任务")
    # 同 N 命令、同模型裁决 → 结论一致（allow），审计 AI 字段逐项相同
    assert r1["outcome"] == r2["outcome"] == "allow"
    for key in ("verdict", "reasoning", "confidence", "risk_class"):
        assert r1["record"][key] == r2["record"][key]
    assert r1["record"]["verdict"] == "safe"
    assert r1["record"]["reasoning"] == "只读操作"
    assert r1["record"]["confidence"] == "high"
    assert r1["ai_used"] is True and r2["ai_used"] is True
    assert m_int.calls == 1 and m_sch.calls == 1
    li = _audit_lines(Path(env.tmp) / "audit_int.jsonl")
    ls = _audit_lines(Path(env.tmp) / "audit_sched.jsonl")
    assert len(li) == 1 and len(ls) == 1
    assert li[0]["task_id"] == "" and ls[0]["task_id"] == "sched-02"
    assert li[0]["thread_id"] == "t-int" and ls[0]["thread_id"] == "t-sched"
    for key in ("verdict", "reasoning", "confidence", "risk_class", "outcome"):
        assert li[0][key] == ls[0][key]


# ---------- 验收 2：地板命中 + AI 判 safe → 仍弹 HITL，弹窗可见 AI verdict + reasoning ----------

def test_floor_hit_ai_safe_stays_ask_with_ai_note(env):
    model = FakeModel(SAFE_JSON)
    io, state = _make_state(env, model)
    res = _run(state, FLOOR_CMD)
    assert res["outcome"] == "ask"  # 地板 = 唯一问人路径，AI safe 不豁免
    assert "rm -rf *" in res["floor_hits"]
    assert res["ai_used"] is True
    last = pr.review_last_record(state, "execute")
    assert last is not None
    assert last["verdict"] == "safe" and last["confidence"] == "high"
    note, hint = proxy_review_note(state, "execute", "t1")
    assert hint is False
    assert note is not None
    assert "AI 主判: safe" in note
    assert "confidence high" in note
    assert "只读操作" in note
    assert "override_eligible" not in last


def test_floor_hit_ai_risky_override_eligible_note(env):
    model = FakeModel(RISKY_JSON)
    io, state = _make_state(env, model)
    res = _run(state, FLOOR_CMD)
    assert res["outcome"] == "ask"
    assert res["record"].get("override_eligible") is True
    note, hint = proxy_review_note(state, "execute", "t1")
    assert hint is True
    assert "AI 主判: risky" in note
    assert "风险操作" in note
    assert "可一次性覆盖" in note
    assert "本线程剩 10 次" in note


# ---------- 验收 3：LLM mock 不可用 → N 一律 deny（fail-closed，绝不 auto-allow） ----------

def test_llm_unavailable_fail_closed_deny(env):
    model = FakeModel(content="", error=RuntimeError("boom"))
    io, state = _make_state(env, model, retries=3)
    res = _run(state, N_CMD)
    assert res["outcome"] == "deny"
    assert res["record"]["verdict"] == ""  # 无裁决 = 不 auto-allow
    assert "fail-closed" in res["record"]["note"]
    assert model.calls == 3  # 重试全败
    lines = _audit_lines(Path(env.tmp) / "audit.jsonl")
    assert len(lines) == 1
    assert lines[0]["verdict"] == "" and lines[0]["outcome"] == "deny"


def test_safe_low_confidence_denied(env):
    # D1/D7：safe 仅 confidence high/medium 自动放行；low = 拿不准 → deny
    model = FakeModel(LOWSAFE_JSON)
    io, state = _make_state(env, model)
    res = _run(state, N_CMD)
    assert res["outcome"] == "deny"
    assert res["record"]["verdict"] == "safe"
    assert res["record"]["confidence"] == "low"


def test_gate_risky_verdict_denies(env):
    model = FakeModel(RISKY_JSON)
    io, state = _make_state(env, model)
    assert _action_for_args(state, "execute", {"command": N_CMD}) == "deny"


def test_gate_safe_verdict_allows(env):
    model = FakeModel(SAFE_JSON)
    io, state = _make_state(env, model)
    assert _action_for_args(state, "execute", {"command": N_CMD}) == "allow"


# ---------- 验收 4：/proxy off 与文件工具行为回归不变 ----------

def test_proxy_off_gate_inert_zero_model(env):
    model = FakeModel(SAFE_JSON)
    io, state = _make_state(env, model, proxy_thread=False)
    assert _action_for_args(state, "execute", {"command": N_CMD}) == "ask"
    assert model.calls == 0
    assert pr.review_last_record(state, "execute") is None
    assert _audit_lines(Path(env.tmp) / "audit.jsonl") == []


def test_enabled_false_pipeline_inert(env):
    # L1 门控：裁决层 enabled=False（一期「裁决层整体关闭」）→ N 回落基础 ask，
    # 流水线永不跑：零模型 / 零审计 / LAST {}。
    model = FakeModel(SAFE_JSON)
    io, state = _make_state(env, model, enabled=False)
    assert _action_for_args(state, "execute", {"command": N_CMD}) == "ask"
    assert model.calls == 0
    assert pr.review_last_record(state, "execute") is None
    assert _audit_lines(Path(env.tmp) / "audit.jsonl") == []


def test_file_tools_never_enter_pipeline(env):
    # 双轴纪律：文件工具不纳入 proxy 判定（保持 ask），模型零调用
    model = FakeModel(SAFE_JSON)
    io, state = _make_state(env, model)
    assert _action_for_args(state, "write_file", {"file_path": "../outside.md", "content": "x"}) == "ask"
    assert _action_for_args(state, "delete", {"path": "keep-me.md"}) == "ask"
    assert _action_for_args(state, "edit_file", {"file_path": "../outside.md", "old_str": "a", "new_str": "b"}) == "ask"
    assert model.calls == 0
    assert pr.review_last_record(state, "execute") is None

# ---------- 验收 5（D5/D6）：neutral_as 旋钮 n/s/s-no-structural；S/D 档不动 ----------

def test_neutral_as_s_silent_allow_zero_model(env):
    model = FakeModel(SAFE_JSON)
    io, state = _make_state(env, model, neutral_as="s")
    res = _run(state, N_CMD)
    assert res["outcome"] == "allow"
    assert res["ai_used"] is False
    assert model.calls == 0
    lines = _audit_lines(Path(env.tmp) / "audit.jsonl")
    assert len(lines) == 1
    assert lines[0]["ai_used"] is False
    assert "neutral_as" in lines[0]["note"]
    assert lines[0]["verdict"] == ""


def test_neutral_as_s_no_structural_only(env):
    model = FakeModel(SAFE_JSON)
    io, state = _make_state(env, model, neutral_as="s-no-structural")
    # 结构不明 N（重定向）→ 旋钮不升档，落 AI 主判
    res_struct = _run(state, STRUCT_N_CMD)
    assert res_struct["outcome"] == "allow"
    assert res_struct["ai_used"] is True
    assert model.calls == 1
    # 非结构 N → 旋钮升 S 静默放行（零模型）
    res_plain = _run(state, N_CMD)
    assert res_plain["outcome"] == "allow"
    assert res_plain["ai_used"] is False
    assert model.calls == 1
    # 旋钮不豁免地板：命中仍问人
    res_floor = _run(state, FLOOR_CMD)
    assert res_floor["outcome"] == "ask"
    assert "rm -rf *" in res_floor["floor_hits"]


def test_neutral_as_does_not_touch_s_or_d(env):
    model = FakeModel(SAFE_JSON)
    io, state = _make_state(env, model, neutral_as="s")
    # D 档内置危险命令不受旋钮影响（门 D 表拦截，不进流水线）
    assert _action_for_args(state, "execute", {"command": D_CMD}) == "deny"
    # S 档静默放行语义不变
    assert _action_for_args(state, "execute", {"command": "git status"}) == "allow"
    assert model.calls == 0


# ---------- 验收 6（G4）：裁决缓存去重 ----------

def test_cache_dedup_same_sig_no_reinvoke(env):
    model = FakeModel(SAFE_JSON)
    io, state = _make_state(env, model)
    r1 = _run(state, N_CMD)
    r2 = _run(state, N_CMD)
    assert r1["cache_hit"] is False
    assert r2["cache_hit"] is True
    assert r2["record"]["outcome"] == "allow"
    assert r2["record"]["ai_used"] is True  # 自记录读回
    assert model.calls == 1  # 第 2 次零模型
    assert len(_audit_lines(Path(env.tmp) / "audit.jsonl")) == 1  # 审计不重复落行


# ---------- 验收 7（G2）：断路器回落 ask、不写审计行 ----------

def test_breaker_fallback_ask_no_audit(env):
    model = FakeModel(SAFE_JSON)
    io, state = _make_state(env, model)
    state[PROXY_REVIEW_BREAKERS_KEY]["t1"] = {"tripped": True}
    res = _run(state, N_CMD)
    assert res["outcome"] == "ask"
    assert res["record"]["breaker_tripped"] is True
    assert model.calls == 0
    assert _audit_lines(Path(env.tmp) / "audit.jsonl") == []  # G2：回落不写审计
    last = pr.review_last_record(state, "execute")
    assert last is not None and last["breaker_tripped"] is True


# ---------- 验收 8：override 预算耗尽 → deny 回落 ask + 覆盖上限注记 ----------

def test_override_budget_exhausted_deny_downgrades_to_ask(env):
    model = FakeModel(RISKY_JSON)
    io, state = _make_state(env, model)
    for _ in range(10):
        pr.record_override(state, "t1")
    assert pr.override_budget_left(state, "t1") == 0
    res = _run(state, N_CMD)
    assert res["outcome"] == "ask"
    assert "覆盖上限" in res["record"]["note"]
    assert "回落人工审批" in res["record"]["note"]
    assert res["record"]["verdict"] == "risky"


# ---------- 验收 9（G3）：审计行键契约（verdict + reasoning + confidence 随行） ----------

def test_audit_line_g3_key_contract(env):
    model = FakeModel(RISKY_JSON)
    io, state = _make_state(env, model)
    res = _run(state, N_CMD, task_id="sched-02")
    assert res["outcome"] == "deny"
    lines = _audit_lines(Path(env.tmp) / "audit.jsonl")
    assert len(lines) == 1
    line = lines[0]
    for key in ("ts", "tool", "outcome", "verdict", "reasoning", "confidence",
                "risk_class", "note", "floor_hits", "cmd", "fingerprint",
                "thread_id", "task_id", "cache_hit", "ai_used"):
        assert key in line, "缺键: %s" % key
    assert line["verdict"] == "risky"
    assert line["reasoning"] == "风险操作"
    assert line["confidence"] == "high"
    assert line["risk_class"] == "破坏性"
    assert line["cmd"] == N_CMD
    assert line["thread_id"] == "t1"
    assert line["task_id"] == "sched-02"
    assert line["ai_used"] is True
    assert line["cache_hit"] is False
    assert line["tool"] == "execute"
    assert len(line["fingerprint"]) == 12
