"""tests/test_issue405_subagent_ledger.py — #405 子代理记账与等待。

验收口径（issue #405 AC）：
- AC① 子代理消耗后目标 tokens_used 增加对应量（mock usage 断言）；跨会话不串账
- AC② 有在途后台子代理时续跑不重复派活（prompt 含等待明示）；失败结果同样喂回主代理
- AC③ 子代理用量触发预算耗尽时走收尾轮口径；get_goal/status 区分主/子代理构成（有数据才显示）

测试纪律（AGENTS.md）：自建目录 .scratch（禁 tmp_path/tempfile.mkdtemp）；
并发同步一律 threading.Event（禁 sleep）；后台线程有界 join。
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import uuid
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from src import commands
from src import goals as g
from src import usage as usage_mod
from src.background_subagents import (
    STATUS_DONE,
    STATUS_FAILED,
    BackgroundTaskRegistry,
)
from src.goal_audit import GoalAuditRequest, GoalAuditResult, build_verify_audit_runner
from src.goal_tools import build_goal_tools

_ROOT = Path(__file__).resolve().parent.parent
_BASE = _ROOT / ".scratch" / "issue405-test-tmp"
_TIMEOUT = 10.0


# ---------------------------------------------------------------------------
# 固件：自建目录 + goals_path 隔离 + 事件等待
# ---------------------------------------------------------------------------


def _tmp_goals_dir(name="case"):
    d = _BASE / f"{name}-{uuid.uuid4().hex[:8]}"
    os.makedirs(d, exist_ok=True)
    return d


@pytest.fixture()
def goals_dir(monkeypatch):
    """自建目录做 goals.json 落盘点；模块全局 goals_path 隔离（禁碰真实 ~/.jarvis）。"""
    d = _tmp_goals_dir()
    monkeypatch.setattr(g, "goals_path", lambda: d / "goals.json")
    g.clear_bg_inflight()
    try:
        yield d
    finally:
        g.clear_bg_inflight()
        shutil.rmtree(d, ignore_errors=True)


def _wait(ev: threading.Event) -> bool:
    return ev.wait(_TIMEOUT)


def _usage_msg(text: str, inp: int, out: int, cached: int = 0) -> AIMessage:
    return AIMessage(
        content=text,
        usage_metadata={
            "input_tokens": inp,
            "output_tokens": out,
            "total_tokens": inp + out,
            "input_token_details": {"cached_tokens": cached},
        },
    )


class _FakeInner:
    """脚本化子代理图：invoke 按序返回；callable 项支持门控（Event 同步）。"""

    def __init__(self, script):
        self._script = list(script)
        self.calls: list = []
        self._lock = threading.Lock()

    def invoke(self, inp, cfg=None):
        with self._lock:
            self.calls.append((inp, cfg))
            idx = len(self.calls) - 1
        if idx >= len(self._script):
            raise AssertionError(f"FakeInner 超出脚本（{len(self._script)} 次封顶）")
        item = self._script[idx]
        return item(inp, cfg) if callable(item) else item


class _FakeJumpIn:
    def __init__(self):
        self.pushed: list = []
        self.event = threading.Event()
        self._lock = threading.Lock()

    def push(self, tid: str, msg: str) -> int:
        with self._lock:
            self.pushed.append((tid, msg))
        self.event.set()
        return 1


def _mk_registry(*, inner, jump=None, max_bg=2, on_event=None):
    return BackgroundTaskRegistry(
        max_background=max_bg,
        wrappers={"researcher": type("W", (), {"inner": inner})()},
        checkpointer=None,
        jump_in_registry=jump,
        permission_state={"thread_id": "t1"},
        on_event=on_event,
    )


def _terminal_eventer():
    ev = threading.Event()

    def cb(task, status):
        if status in (STATUS_DONE, STATUS_FAILED, "cancelled"):
            ev.set()

    return ev, cb


def _join(task):
    t = task._thread
    assert t is not None
    t.join(_TIMEOUT)
    assert not t.is_alive()


def _disk(goals_dir: Path, tid: str):
    p = goals_dir / "goals.json"
    if not p.is_file():
        return None
    raw = json.loads(p.read_text(encoding="utf-8"))
    return raw.get(tid)


# ---------------------------------------------------------------------------
# usage 公式单一出处（streaming 委托 / 消息级增量提取）
# ---------------------------------------------------------------------------


def test_usage_delta_formula_moved_to_usage_module():
    """公式迁移零漂移：streaming._usage_delta 与 usage.usage_delta 同值（含钳零/容错）。"""
    from src import streaming

    cases = [
        {"input_tokens": 10, "output_tokens": 5, "input_token_details": {"cached_tokens": 2}},
        {"input_tokens": 0, "output_tokens": 1, "input_token_details": {"cached_tokens": 5}},
        {"input_tokens": "x", "output_tokens": "y"},
        {"input_tokens": 2, "output_tokens": 1, "input_token_details": "junk"},
    ]
    for um in cases:
        assert streaming._usage_delta(um) == usage_mod.usage_delta(um)
    assert usage_mod.usage_delta(cases[0]) == 13


def test_usage_delta_from_messages_incremental():
    """尾部增量口径：after 之前不计；无/坏 usage_metadata 跳过；None 安全。"""
    msgs = [
        _usage_msg("a", 100, 20),  # 120
        _usage_msg("b", 50, 10),  # 60
        AIMessage(content="no-usage"),
    ]
    assert usage_mod.usage_delta_from_messages(msgs) == 180
    assert usage_mod.usage_delta_from_messages(msgs, after=1) == 60
    assert usage_mod.usage_delta_from_messages(msgs, after=3) == 0
    assert usage_mod.usage_delta_from_messages(None) == 0
    # 非 dict usage_metadata（pydantic 拦构造，用鸭子替身验证提取层容错）
    from types import SimpleNamespace

    bad = [SimpleNamespace(usage_metadata="junk"), SimpleNamespace(usage_metadata=None)]
    assert usage_mod.usage_delta_from_messages(bad) == 0


# ---------------------------------------------------------------------------
# AC① goal_note_tokens source 分桶 + 跨会话不串账
# ---------------------------------------------------------------------------


def test_note_tokens_source_buckets(goals_dir):
    """source="sub"/"main" 分别记入 sub_tokens/main_tokens，tokens_used 为总和。"""
    g.goal_set(path=goals_dir / "goals.json", thread_id="t1", objective="o", token_budget=1000)
    g.goal_note_tokens(path=goals_dir / "goals.json", thread_id="t1", delta=120, source="sub")
    rec = _disk(goals_dir, "t1")
    assert rec["tokens_used"] == 120
    assert rec["sub_tokens"] == 120
    assert "main_tokens" not in rec  # 0 不写键（序列化零漂移纪律）
    g.goal_note_tokens(path=goals_dir / "goals.json", thread_id="t1", delta=80, source="main")
    rec = _disk(goals_dir, "t1")
    assert rec["tokens_used"] == 200
    assert rec["main_tokens"] == 80
    assert rec["sub_tokens"] == 120


def test_note_tokens_default_source_is_main(goals_dir):
    """缺省 source="main"——after_turn 主路调用方零改动语义不变。"""
    p = goals_dir / "goals.json"
    g.goal_set(path=p, thread_id="t1", objective="o", token_budget=1000)
    g.goal_note_tokens(path=p, thread_id="t1", delta=42)
    rec = _disk(goals_dir, "t1")
    assert rec["main_tokens"] == 42
    assert "sub_tokens" not in rec


def test_note_tokens_invalid_source_raises(goals_dir):
    p = goals_dir / "goals.json"
    g.goal_set(path=p, thread_id="t1", objective="o")
    with pytest.raises(g.GoalError):
        g.goal_note_tokens(path=p, thread_id="t1", delta=10, source="worker")


def test_composition_persisted_and_roundtrip(goals_dir):
    """构成桶落盘可读回；旧记录（无键）回落 0。"""
    p = goals_dir / "goals.json"
    g.goal_set(path=p, thread_id="t1", objective="o", token_budget=1000)
    g.goal_note_tokens(path=p, thread_id="t1", delta=70, source="sub")
    goal = g.goal_status(path=p, thread_id="t1")
    assert (goal.main_tokens, goal.sub_tokens, goal.tokens_used) == (0, 70, 70)
    legacy = g.Goal.from_dict({"thread_id": "t9", "goal_id": 1, "objective": "x", "status": "active",
                               "turns_used": 0, "max_turns": 200, "tokens_used": 500})
    assert (legacy.main_tokens, legacy.sub_tokens) == (0, 0)


# ---------------------------------------------------------------------------
# AC① 后台子代理任务用量 → tokens_used（mock usage 断言）+ 不串账 + fail-open
# ---------------------------------------------------------------------------


def test_bg_task_usage_counted_into_goal(goals_dir):
    """AC①：后台任务 mock usage（input 100 + output 20）→ 目标 tokens_used +120、sub_tokens +120。"""
    p = goals_dir / "goals.json"
    g.goal_set(path=p, thread_id="t1", objective="o", token_budget=10000)
    inner = _FakeInner([{"messages": [_usage_msg("研究完成", 100, 20)]}])
    jump = _FakeJumpIn()
    ev, cb = _terminal_eventer()
    reg = _mk_registry(inner=inner, jump=jump, on_event=cb)
    task = reg.submit(main_tid="t1", subagent_name="researcher", description="查 X")
    assert _wait(ev)
    _join(task)
    assert task.status == STATUS_DONE
    assert task.usage_tokens == 120
    rec = _disk(goals_dir, "t1")
    assert rec["tokens_used"] == 120
    assert rec["sub_tokens"] == 120
    assert "main_tokens" not in rec


def test_bg_usage_no_cross_session(goals_dir):
    """AC①：跨会话不串账——t1 的任务消耗只记 t1，t2 目标分毫不动。"""
    p = goals_dir / "goals.json"
    g.goal_set(path=p, thread_id="t1", objective="o1", token_budget=10000)
    g.goal_set(path=p, thread_id="t2", objective="o2", token_budget=10000)
    inner = _FakeInner([{"messages": [_usage_msg("ok", 300, 50)]}])
    ev, cb = _terminal_eventer()
    reg = _mk_registry(inner=inner, jump=_FakeJumpIn(), on_event=cb)
    task = reg.submit(main_tid="t1", subagent_name="researcher", description="查 X")
    assert _wait(ev)
    _join(task)
    assert _disk(goals_dir, "t1")["tokens_used"] == 350
    assert _disk(goals_dir, "t2")["tokens_used"] == 0
    assert "sub_tokens" not in _disk(goals_dir, "t2")


def test_bg_usage_fail_open_accounting_error(goals_dir, monkeypatch):
    """红线：记账失败不阻断子代理完成通知——goal_note_tokens 炸 → 任务照常 done + 注入。"""
    p = goals_dir / "goals.json"
    g.goal_set(path=p, thread_id="t1", objective="o", token_budget=10000)

    def _boom(**kwargs):
        raise RuntimeError("storage on fire")

    monkeypatch.setattr(g, "goal_note_tokens", _boom)
    inner = _FakeInner([{"messages": [_usage_msg("ok", 10, 5)]}])
    jump = _FakeJumpIn()
    ev, cb = _terminal_eventer()
    reg = _mk_registry(inner=inner, jump=jump, on_event=cb)
    task = reg.submit(main_tid="t1", subagent_name="researcher", description="查 X")
    assert _wait(ev)
    _join(task)
    assert task.status == STATUS_DONE
    assert len(jump.pushed) == 1  # 完成通知不受记账失败影响


def test_bg_usage_no_goal_recorded_silently(goals_dir):
    """无 goal 记录的会话派后台任务：NoGoalError 吞没，任务照常完成注入。"""
    inner = _FakeInner([{"messages": [_usage_msg("ok", 10, 5)]}])
    jump = _FakeJumpIn()
    ev, cb = _terminal_eventer()
    reg = _mk_registry(inner=inner, jump=jump, on_event=cb)
    task = reg.submit(main_tid="no-goal-tid", subagent_name="researcher", description="查 X")
    assert _wait(ev)
    _join(task)
    assert task.status == STATUS_DONE
    assert len(jump.pushed) == 1


def test_bg_resume_usage_not_double_counted(goals_dir):
    """AC① 增量口径：resume 追问返回全量历史（含原任务消息）——只计新增尾部，不重复计账。"""
    p = goals_dir / "goals.json"
    g.goal_set(path=p, thread_id="t1", objective="o", token_budget=10000)
    # 任务 1：两条带 usage 消息（120 + 60 = 180）
    inner1 = _FakeInner([{"messages": [_usage_msg("a", 100, 20), _usage_msg("b", 50, 10)]}])
    ev1, cb1 = _terminal_eventer()
    reg = _mk_registry(inner=inner1, jump=_FakeJumpIn(), on_event=cb1)
    t1 = reg.submit(main_tid="t1", subagent_name="researcher", description="第一轮")
    assert _wait(ev1)
    _join(t1)
    assert t1.usage_tokens == 180
    assert _disk(goals_dir, "t1")["tokens_used"] == 180
    # 追问脚本：invoke 返回全量历史 [a, b, c(40)] → 只计 c（swap 在 submit 之前——
    # 提交即起线程，晚 swap 会与运行器抢 wrapper）
    hist = [_usage_msg("a", 100, 20), _usage_msg("b", 50, 10), _usage_msg("c", 30, 10)]
    inner2 = _FakeInner([{"messages": hist}])
    with reg._lock:
        reg._wrappers["researcher"] = type("W", (), {"inner": inner2})()
    ev2, cb2 = _terminal_eventer()
    reg.set_callbacks(on_event=cb2)
    t2 = reg.submit(main_tid="t1", subagent_name="researcher", description="追问", resume_id=t1.task_id)
    assert _wait(ev2)
    _join(t2)
    assert t2.usage_seen == 3
    assert t2.usage_tokens == 40  # 只计新增尾部（非 220 全量）
    assert _disk(goals_dir, "t1")["tokens_used"] == 220


def test_bg_failed_task_result_fed_back(goals_dir):
    """AC② 附句：子代理失败结果同样喂回主代理，不静默丢。"""
    p = goals_dir / "goals.json"
    g.goal_set(path=p, thread_id="t1", objective="o", token_budget=10000)

    def _raise(inp, cfg):
        raise RuntimeError("模型不可达")

    jump = _FakeJumpIn()
    ev, cb = _terminal_eventer()
    reg = _mk_registry(inner=_FakeInner([_raise]), jump=jump, on_event=cb)
    task = reg.submit(main_tid="t1", subagent_name="researcher", description="查 X")
    assert _wait(ev)
    _join(task)
    assert task.status == STATUS_FAILED
    assert len(jump.pushed) == 1
    tid, msg = jump.pushed[0]
    assert tid == "t1" and "失败" in msg


# ---------------------------------------------------------------------------
# AC② 在途台账 → 续跑等待明示
# ---------------------------------------------------------------------------


class _Turn:
    def __init__(self, tool_calls=1, last_usage=None, outcome="done"):
        self.tool_calls_count = tool_calls
        self.last_usage = last_usage
        self.outcome = outcome
        self.termination_source = None


def test_after_turn_prompt_contains_wait_note(goals_dir, monkeypatch):
    """AC②：有在途后台子代理 → 续跑 prompt 含等待明示（子代理名 + 不重复派发）。"""
    monkeypatch.setattr(g, "goals_path", lambda: goals_dir / "goals.json")
    g.goal_set(path=goals_dir / "goals.json", thread_id="t1", objective="o")
    g.note_bg_task("t1", "bg-1", "researcher")
    r = g.after_turn("t1", _Turn(tool_calls=2), "干活")
    assert r.kind == "continuation"
    assert "等待后台子代理" in r.prompt
    assert "researcher" in r.prompt
    assert "不要重复派发" in r.prompt


def test_after_turn_no_wait_note_after_clear(goals_dir):
    """台账清除后等待明示消失（一次性事实，非持久文案）。"""
    g.goal_set(path=goals_dir / "goals.json", thread_id="t1", objective="o")
    g.note_bg_task("t1", "bg-1", "researcher")
    g.clear_bg_task("t1", "bg-1")
    r = g.after_turn("t1", _Turn(tool_calls=2), "干活")
    assert r.kind == "continuation"
    assert "等待后台子代理" not in (r.prompt or "")


def test_bg_inflight_names_sorted_dedup(goals_dir):
    g.note_bg_task("t1", "bg-1", "researcher")
    g.note_bg_task("t1", "bg-2", "knowledge_keeper")
    g.note_bg_task("t1", "bg-3", "researcher")
    assert g.bg_inflight_names("t1") == ["knowledge_keeper", "researcher"]
    assert g.bg_inflight_names("t2") == []


def test_registry_inflight_lifecycle(goals_dir):
    """AC② 集成：submit 登记 → 运行中可查 → 终结清除（线程真实跑完）。"""
    entered = threading.Event()
    release = threading.Event()

    def _block(inp, cfg):
        entered.set()
        release.wait(_TIMEOUT)
        return {"messages": [_usage_msg("ok", 1, 1)]}

    inner = _FakeInner([_block])
    ev, cb = _terminal_eventer()
    reg = _mk_registry(inner=inner, jump=_FakeJumpIn(), on_event=cb)
    task = reg.submit(main_tid="t1", subagent_name="researcher", description="查 X")
    assert _wait(entered)
    assert g.bg_inflight_names("t1") == ["researcher"]
    release.set()
    assert _wait(ev)
    _join(task)
    assert g.bg_inflight_names("t1") == []


def test_registry_cancelled_task_clears_inflight(goals_dir):
    """取消路径同样清台账（_finalize 早退前清除）。"""
    entered = threading.Event()
    release = threading.Event()

    def _block(inp, cfg):
        entered.set()
        release.wait(_TIMEOUT)
        return {"messages": []}

    inner = _FakeInner([_block])
    reg = _mk_registry(inner=inner, jump=_FakeJumpIn())
    task = reg.submit(main_tid="t1", subagent_name="researcher", description="查 X")
    assert _wait(entered)
    assert g.bg_inflight_names("t1") == ["researcher"]
    assert reg.cancel_session("t1") == 1
    release.set()  # 放行脚本阻塞（取消已置位，运行器协作退出走 _finalize）
    _join(task)
    assert g.bg_inflight_names("t1") == []


def test_continuation_decision_pure_ctx_bg_inflight(goals_dir):
    """纯函数 seam：ctx["bg_inflight"] 非空 → prompt 附等待明示；缺键零变化。"""
    g.goal_set(path=goals_dir / "goals.json", thread_id="t1", objective="o")
    goal = g.goal_status(path=goals_dir / "goals.json", thread_id="t1")
    d1 = g.continuation_decision(goal, _Turn(tool_calls=1), {"bg_inflight": ["researcher"]})
    assert d1.kind == "continuation"
    assert "等待后台子代理" in d1.prompt and "researcher" in d1.prompt
    d2 = g.continuation_decision(goal, _Turn(tool_calls=1), {})
    assert "等待后台子代理" not in (d2.prompt or "")
    d3 = g.continuation_decision(goal, _Turn(tool_calls=1), {"bg_inflight": ["  ", ""]})
    assert "等待后台子代理" not in (d3.prompt or "")


# ---------------------------------------------------------------------------
# AC③ 子代理用量触发预算耗尽 → 收尾轮口径
# ---------------------------------------------------------------------------


def test_sub_usage_triggers_budget_settlement(goals_dir):
    """AC③：主路 80 + 子代理 50、预算 100 → 钳顶 100；after_turn 判定 = budget（收尾交接轮）。"""
    p = goals_dir / "goals.json"
    g.goal_set(path=p, thread_id="t1", objective="o", token_budget=100)
    g.goal_note_tokens(path=p, thread_id="t1", delta=80, source="main")
    inner = _FakeInner([{"messages": [_usage_msg("超耗", 40, 10)]}])
    ev, cb = _terminal_eventer()
    reg = _mk_registry(inner=inner, jump=_FakeJumpIn(), on_event=cb)
    task = reg.submit(main_tid="t1", subagent_name="researcher", description="查 X")
    assert _wait(ev)
    _join(task)
    rec = _disk(goals_dir, "t1")
    assert rec["tokens_used"] == 100  # 钳顶（实际消耗 130 > 预算）
    assert rec["sub_tokens"] == 50  # 构成桶记实际消耗（不钳）
    r = g.after_turn("t1", _Turn(tool_calls=1), "干活")
    assert r.kind == "budget"
    assert r.prompt.startswith("[目标预算耗尽")


def test_budget_settlement_via_audit_usage(goals_dir):
    """AC③ 审计路径：verify 审计消耗把目标推过预算线 → 下一次判定走收尾轮。"""
    p = goals_dir / "goals.json"
    g.goal_set(path=p, thread_id="t1", objective="o", token_budget=100)
    g.goal_note_tokens(path=p, thread_id="t1", delta=90, source="main")
    # 审计消耗 50（> 剩余 10）：钳顶 100
    wrapper_msgs = {"messages": [_usage_msg("核对完毕\n结论：PASS @ abc1234", 40, 10)]}

    class _W:
        def invoke(self, inp, cfg=None):
            return wrapper_msgs

    runner = build_verify_audit_runner(lambda: _W(), project_root=".")
    tools = {t.name: t for t in build_goal_tools({"thread_id": "t1"}, goals_path=str(p),
                                                 audit_runner=runner)}
    out = tools["complete_goal"].invoke({"audit_evidence": "pytest 全绿"})
    assert "目标已标记完成" in out  # 审计 PASS 照常落完成（记账不阻断结论）
    # 钳顶后 tokens_used=100；完成态不再记 token（终态），但构成桶已记实际消耗
    rec = _disk(goals_dir, "t1")
    assert rec["tokens_used"] == 100
    assert rec["sub_tokens"] == 50
    assert rec["status"] == "complete"


# ---------------------------------------------------------------------------
# AC③ 构成展示：get_goal / goal_text（有数据才显示）
# ---------------------------------------------------------------------------


def _mk_tools(goals_dir, **kw):
    return {t.name: t for t in build_goal_tools({"thread_id": "t1"},
                                                goals_path=str(goals_dir / "goals.json"), **kw)}


def test_get_goal_shows_composition_only_with_data(goals_dir):
    p = goals_dir / "goals.json"
    tools = _mk_tools(goals_dir)
    g.goal_set(path=p, thread_id="t1", objective="o", token_budget=1000)
    # 无子代理数据 → 不显示构成行（零漂移）
    assert "token 构成" not in tools["get_goal"].invoke({})
    g.goal_note_tokens(path=p, thread_id="t1", delta=80, source="main")
    g.goal_note_tokens(path=p, thread_id="t1", delta=50, source="sub")
    out = tools["get_goal"].invoke({})
    assert "token 构成：主代理 80 + 子代理 50" in out


def test_goal_text_composition_segment(goals_dir):
    p = goals_dir / "goals.json"
    g.goal_set(path=p, thread_id="t1", objective="修 bug", token_budget=1000)
    assert "构成" not in commands.goal_text("t1", goals_path=p)
    g.goal_note_tokens(path=p, thread_id="t1", delta=80, source="main")
    g.goal_note_tokens(path=p, thread_id="t1", delta=50, source="sub")
    line = commands.goal_text("t1", goals_path=p)
    assert "｜构成 主代理 80 + 子代理 50" in line


# ---------------------------------------------------------------------------
# 审计 runner 用量提取（#402 seam 上的纯追加）
# ---------------------------------------------------------------------------


def test_audit_runner_extracts_usage():
    """runner 从 verify 返回消息提取 usage_tokens（mock usage）。"""
    msgs = {"messages": [_usage_msg("核对完毕\n结论：PASS @ abc1234", 100, 30)]}

    class _W:
        def invoke(self, inp, cfg=None):
            return msgs

    runner = build_verify_audit_runner(lambda: _W(), project_root=".")
    req = GoalAuditRequest(thread_id="t1", goal_id=1, objective="o",
                           audit_evidence="e", requested_at="2027-01-01T00:00:00+00:00")
    res = runner(req)
    assert res.conclusion == "PASS"
    assert res.usage_tokens == 130


def test_audit_usage_counted_into_goal_via_complete(goals_dir):
    """complete_goal 审计路径：GoalAuditResult.usage_tokens 记入目标 source="sub"。"""

    def _fake_runner(req):
        return GoalAuditResult(conclusion="PASS", details="ok", raw="ok", usage_tokens=77)

    p = goals_dir / "goals.json"
    g.goal_set(path=p, thread_id="t1", objective="o", token_budget=10000)
    tools = _mk_tools(goals_dir, audit_runner=_fake_runner)
    out = tools["complete_goal"].invoke({"audit_evidence": "证据"})
    assert "目标已标记完成" in out
    rec = _disk(goals_dir, "t1")
    assert rec["tokens_used"] == 77
    assert rec["sub_tokens"] == 77


def test_audit_usage_fail_open(goals_dir, monkeypatch):
    """红线：审计记账失败不阻断完成——goal_note_tokens 炸 → PASS 文案照常。"""
    p = goals_dir / "goals.json"
    g.goal_set(path=p, thread_id="t1", objective="o", token_budget=10000)

    def _boom(**kwargs):
        raise RuntimeError("storage on fire")

    monkeypatch.setattr(g, "goal_note_tokens", _boom)

    def _fake_runner(req):
        return GoalAuditResult(conclusion="PASS", details="ok", raw="ok", usage_tokens=77)

    tools = _mk_tools(goals_dir, audit_runner=_fake_runner)
    out = tools["complete_goal"].invoke({"audit_evidence": "证据"})
    assert "目标已标记完成" in out
