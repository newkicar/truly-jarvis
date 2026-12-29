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
import logging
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
    PROXY_S_EVENTS_KEY,
    PROXY_VAULT_ROOT_KEY,
    _action_for_args,
    build_permission_deny_middleware,
    build_permission_interrupts,
    proxy_ledger_entries,
    proxy_on,
)
from src.proxy_policy import TIER_S
from src.proxy_reviewer import proxy_neutral_pipeline, proxy_review_note
from src.tool_call import ToolCallView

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
    """自包含 fixture：目录按本文件位置锚定到仓库根（不依赖进程 CWD），
    防止其他模块悬空 CWD 时本模块 setup 连带炸。"""
    jq.set_current_thread_id(None)
    pr.clear_review_cache()
    d = str(Path(__file__).resolve().parents[1] / ".scratch" / "proxy-pipeline-test-tmp" / uuid.uuid4().hex)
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
                audit="audit.jsonl", file_tools=None, trusted_roots=None,
                vault_root=None):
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
    if file_tools is not None:
        cfg["file_tools"] = file_tools
    if trusted_roots is not None:
        cfg["file_trusted_roots"] = trusted_roots
    if vault_root is not None:
        state[PROXY_VAULT_ROOT_KEY] = str(vault_root)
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


def test_file_tools_off_never_enter_pipeline(env):
    # #244 后语义（显式关）：file_tools=False → 文件工具不进判定（保持 ask），模型零调用
    model = FakeModel(SAFE_JSON)
    io, state = _make_state(env, model, file_tools=False)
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


# ---------- #176：文件工具接入 LLM 判定层（地板零模型 + fail-closed ask + 代批落账）----------


def test_file_write_proxy_allow_and_s_ledger(env):
    """AC#2：区内新文件 write_file safe/high → 自动放行 + S 事件(rule=file) + 台账已放行 + 审计。"""
    model = FakeModel(SAFE_JSON)
    io, state = _make_state(env, model, file_tools=True)
    args = {"file_path": str(env.tmp / "new-note.md"), "content": "x"}
    assert _action_for_args(state, "write_file", args) == "allow"
    assert model.calls == 1
    view = ToolCallView(name="write_file", id="tc1", args=args)
    assert build_permission_deny_middleware(state).block(view) is None
    assert model.calls == 1
    assert state[PROXY_S_EVENTS_KEY]["t1"][-1]["rule"] == "file"
    e = proxy_ledger_entries(state, "t1")[-1]
    assert e["tier"] == TIER_S
    assert e["rule"] == "file"
    assert e["outcome"] == "已放行"
    lines = _audit_lines(Path(env.tmp) / "audit.jsonl")
    assert lines[-1]["tool"] == "write_file"
    assert lines[-1]["outcome"] == "allow"


def test_file_floors_zero_model_ask(env):
    """AC#3：四地板（vault 写 / 区外 / 删目录 / 超大 edit）→ ask，零模型。"""
    model = FakeModel(SAFE_JSON)
    vault = (env.tmp / "vault").resolve()
    vault.mkdir()
    io, state = _make_state(env, model, file_tools=True, vault_root=vault)
    args = {"file_path": str(vault / "note.md"), "content": "x"}
    res = pr.proxy_neutral_pipeline(state, args, tool="write_file")
    assert res["outcome"] == "ask"
    assert "vault:write" in res["floor_hits"]
    assert res["ai_used"] is False
    assert model.calls == 0

    model = FakeModel(SAFE_JSON)
    io, state = _make_state(
        env, model, file_tools=True,
        trusted_roots={"write_file": ["project_root"]})
    args = {"file_path": "../outside.md", "content": "x"}
    res = pr.proxy_neutral_pipeline(state, args, tool="write_file")
    assert res["outcome"] == "ask"
    assert "file:outside-zone" in res["floor_hits"]
    assert model.calls == 0

    model = FakeModel(SAFE_JSON)
    io, state = _make_state(
        env, model, file_tools=True,
        trusted_roots={"delete": ["project_root"]})
    subdir = (env.tmp / "subdir").resolve()
    subdir.mkdir()
    args = {"path": str(subdir)}
    res = pr.proxy_neutral_pipeline(state, args, tool="delete")
    assert res["outcome"] == "ask"
    assert "file:delete-dir" in res["floor_hits"]
    assert model.calls == 0

    model = FakeModel(SAFE_JSON)
    io, state = _make_state(
        env, model, file_tools=True,
        trusted_roots={"edit_file": ["project_root"]})
    args = {
        "file_path": str(env.tmp / "big.md"),
        "old_str": "a" * 2500,
        "new_str": "b" * 1600,
    }
    res = pr.proxy_neutral_pipeline(state, args, tool="edit_file")
    assert res["outcome"] == "ask"
    assert "file:oversized-edit" in res["floor_hits"]
    assert model.calls == 0


def test_file_llm_unavailable_fails_closed_to_ask(env):
    """AC#4：超时重试耗尽 → fail-closed ask，零模型，注记带 裁决层不可用/TimeoutError。"""
    model = FakeModel(content="", error=TimeoutError)
    io, state = _make_state(env, model, retries=3, file_tools=True)
    args = {"file_path": str(env.tmp / "n2.md"), "content": "x"}
    res = pr.proxy_neutral_pipeline(state, args, tool="write_file")
    assert res["outcome"] == "ask"
    assert res["record"]["verdict"] == ""
    assert model.calls == 3
    note, hint = pr.proxy_review_note(state, "write_file", "t1")
    assert hint is False
    assert "裁决层不可用" in note
    assert "TimeoutError" in note


def test_file_low_confidence_falls_back_to_ask(env):
    """AC#4：low confidence 的 safe 判定 → ask，弹窗注记携带 AI 主判 safe(low)。"""
    model = FakeModel(LOWSAFE_JSON)
    io, state = _make_state(env, model, file_tools=True)
    args = {"file_path": str(env.tmp / "n3.md"), "content": "x"}
    res = pr.proxy_neutral_pipeline(state, args, tool="write_file")
    assert res["outcome"] == "ask"
    assert model.calls == 1
    note, hint = pr.proxy_review_note(state, "write_file", "t1")
    assert "AI 主判: safe" in note
    assert "confidence low" in note


def test_file_breaker_same_semantics_as_execute(env):
    """AC#5：risky 连 3 次（文件判语全 ask）→ 断路器跳闸；第 4 次零模型回落、不写审计、覆盖预算仍满。"""
    model = FakeModel(RISKY_JSON)
    io, state = _make_state(
        env, model, file_tools=True,
        trusted_roots={"write_file": ["project_root"]})
    for n in range(3):
        args = {"file_path": "docs/risky-" + str(n) + ".md", "content": "x"}
        res = pr.proxy_neutral_pipeline(state, args, tool="write_file")
        assert res["outcome"] == "ask"
    assert model.calls == 3
    assert pr.breaker_tripped(state, "t1") is True
    args = {"file_path": "docs/risky-3.md", "content": "x"}
    res = pr.proxy_neutral_pipeline(state, args, tool="write_file")
    assert res["outcome"] == "ask"
    assert res["ai_used"] is False
    assert model.calls == 3
    assert res["record"]["breaker_tripped"] is True
    assert pr.override_budget_left(state, "t1") == 10


def test_file_cache_signature_tool_isolation(env):
    """AC#5（补）：裁决缓存签名含工具名——跨工具不共享缓存，同工具同参命中缓存。"""
    model = FakeModel(SAFE_JSON)
    io, state = _make_state(env, model, file_tools=True)
    args = {"file_path": "same.md", "content": "x", "old_str": "a", "new_str": "b"}
    res = pr.proxy_neutral_pipeline(state, args, tool="write_file")
    assert res["outcome"] == "allow"
    assert model.calls == 1
    res = pr.proxy_neutral_pipeline(state, args, tool="edit_file")
    assert res["outcome"] == "allow"
    assert model.calls == 2
    res = pr.proxy_neutral_pipeline(state, args, tool="write_file")
    assert res["cache_hit"] is True
    assert model.calls == 2


# ---------- #292: 专用裁决模型不可用 → 主模型回落（告别静默全 deny） ----------
# 边界裁量（与 D7 / test_llm_unavailable_fail_closed_deny 的关系）：
# - 无回落模型（fallback 键缺失/None/与专用模型同对象）→ 重试全败仍 deny，
#   D7 fail-closed 语义不变（上方 test_llm_unavailable_fail_closed_deny 原样绿）；
# - 有回落模型且专用模型拿不到可用裁决（重试全败/输出不可解析）→ 回落主模型；
# - 专用模型给出真实裁决（safe/risky/dangerous）→ 永不回落（不推翻真实判断）。


def test_292_dedicated_unavailable_falls_back_to_main(env, caplog):
    """验收 2：专用模型重试全败 → 回落主模型裁决（allow），审计注记 + 一次性告警。"""
    broken = FakeModel(content="", error=RuntimeError("boom"))
    main = FakeModel(SAFE_JSON)
    io, state = _make_state(env, broken, retries=3, audit="audit_292fb.jsonl")
    state[pr.PROXY_REVIEW_FALLBACK_MODEL_KEY] = main
    with caplog.at_level(logging.WARNING, logger="src.proxy_reviewer"):
        res = _run(state, N_CMD)
    assert res["outcome"] == "allow"  # 主模型裁决 safe → allow（非 deny 非 ask）
    assert res["ai_used"] is True
    assert broken.calls == 3  # 专用模型重试全败（既有重试语义不变）
    assert main.calls == 1  # 主模型回落裁决一次
    assert res["record"]["verdict"] == "safe"  # 审计字段取自主模型裁决
    assert "使用主模型回落裁决" in res["record"]["note"]
    lines = _audit_lines(Path(env.tmp) / "audit_292fb.jsonl")
    assert len(lines) == 1
    assert lines[0]["outcome"] == "allow" and lines[0]["verdict"] == "safe"
    assert "使用主模型回落裁决" in lines[0]["note"]  # 验收 4：审计可感知
    warns = [r for r in caplog.records if "使用主模型回落裁决" in r.getMessage()]
    assert len(warns) == 1


def test_292_fallback_warning_once_per_state(env, caplog):
    """验收 4：同 state 多次回落 → 告警仅一次（防日志刷屏），裁决均走主模型。"""
    broken = FakeModel(content="", error=RuntimeError("boom"))
    main = FakeModel(SAFE_JSON)
    io, state = _make_state(env, broken, audit="audit_292once.jsonl")
    state[pr.PROXY_REVIEW_FALLBACK_MODEL_KEY] = main
    with caplog.at_level(logging.WARNING, logger="src.proxy_reviewer"):
        r1 = _run(state, "curl http://a.example")
        r2 = _run(state, "curl http://b.example")
    assert r1["outcome"] == "allow" and r2["outcome"] == "allow"
    assert main.calls == 2  # 每条命令都实际由主模型裁决
    warns = [r for r in caplog.records if "使用主模型回落裁决" in r.getMessage()]
    assert len(warns) == 1


def test_292_fallback_also_unavailable_still_deny(env):
    """验收 3 / D7 地板：主模型回落亦失败 → 仍 deny（无任何可用模型时 fail-closed）。"""
    broken = FakeModel(content="", error=RuntimeError("boom"))
    broken_fb = FakeModel(content="", error=RuntimeError("boom2"))
    io, state = _make_state(env, broken, retries=3, audit="audit_292both.jsonl")
    state[pr.PROXY_REVIEW_FALLBACK_MODEL_KEY] = broken_fb
    res = _run(state, N_CMD)
    assert res["outcome"] == "deny"
    assert res["record"]["verdict"] == ""
    assert "fail-closed" in res["record"]["note"]
    assert "主模型回落亦失败" in res["record"]["note"]
    assert broken.calls == 3 and broken_fb.calls == 3


def test_292_real_verdict_not_overridden_by_fallback(env):
    """验收 3：专用模型给出真实裁决（risky → deny）→ 不回落（真实 deny 非「不可用」）。"""
    dedicated = FakeModel(RISKY_JSON)
    main = FakeModel(SAFE_JSON)
    io, state = _make_state(env, dedicated, audit="audit_292real.jsonl")
    state[pr.PROXY_REVIEW_FALLBACK_MODEL_KEY] = main
    res = _run(state, N_CMD)
    assert res["outcome"] == "deny"
    assert res["record"]["verdict"] == "risky"
    assert main.calls == 0  # 有真实裁决 → 回落不触发


def test_292_parse_failure_also_falls_back(env):
    """验收 2：专用模型输出不可解析（配错模型常表现为非 JSON 输出）→ 同样回落主模型。"""
    garbage = FakeModel(content="抱歉，我只会聊天，不会输出 JSON。")
    main = FakeModel(SAFE_JSON)
    io, state = _make_state(env, garbage, audit="audit_292parse.jsonl")
    state[pr.PROXY_REVIEW_FALLBACK_MODEL_KEY] = main
    res = _run(state, N_CMD)
    assert res["outcome"] == "allow"
    assert garbage.calls == 1  # 解析失败不重试（有输出但不可解析）
    assert main.calls == 1
    assert "使用主模型回落裁决" in res["record"]["note"]


def test_292_fallback_same_object_as_model_no_self_loop(env):
    """防御：回落键 == 专用模型自身（装配层误注入）→ 不自回落，行为 = 无回落。"""
    broken = FakeModel(content="", error=RuntimeError("boom"))
    io, state = _make_state(env, broken, retries=3, audit="audit_292self.jsonl")
    state[pr.PROXY_REVIEW_FALLBACK_MODEL_KEY] = broken  # 同对象
    res = _run(state, N_CMD)
    assert res["outcome"] == "deny"
    assert broken.calls == 3  # 无额外调用（不自回落）
    assert "使用主模型回落裁决" not in res["record"]["note"]

