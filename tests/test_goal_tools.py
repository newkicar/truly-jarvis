"""tests/test_goal_tools.py — 票 04：模型侧 goal 工具 ×5（create_goal/complete_goal/get_goal/update_goal#28/report_progress#404）。

目录纪律：.scratch/goal-tool-test-tmp/<uuid> + os.makedirs，fixture 末尾 rmtree；
禁 tmp_path/tempfile（WinError5 中毒预存红族）。
"""
from __future__ import annotations

import json
import os
import shutil
import uuid
from pathlib import Path

import pytest

from src import goals
from src.goal_audit import GoalAuditResult
from src.goal_tools import build_goal_tools

_ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRATCH = os.path.join(_ROOT_DIR, ".scratch", "goal-tool-test-tmp")

_GOAL_TOOL_NAMES = {"create_goal", "complete_goal", "get_goal", "update_goal", "report_progress"}


@pytest.fixture()
def goals_env(monkeypatch):
    """自建 scratch 目录做 goals.json 落盘点（不走 ~/.jarvis）。"""
    base = os.path.join(_SCRATCH, uuid.uuid4().hex[:12])
    os.makedirs(base, exist_ok=True)
    from src.permissions import build_permission_interrupts

    _interrupt_on, state = build_permission_interrupts(None, project_root=Path(base))
    state["thread_id"] = "test-thread-1"
    yield {"base": base, "goals_path": os.path.join(base, "goals.json"), "state": state}
    shutil.rmtree(base, ignore_errors=True)


def _tools(goals_env, default_max_turns=None, **audit_kwargs):
    by_name = {}
    for t in build_goal_tools(
        goals_env["state"],
        goals_path=goals_env["goals_path"],
        default_max_turns=default_max_turns,
        **audit_kwargs,
    ):
        by_name[t.name] = t
    assert set(by_name) == _GOAL_TOOL_NAMES
    return by_name


def _disk(goals_env, tid="test-thread-1"):
    p = goals_env["goals_path"]
    if not os.path.isfile(p):
        return None
    raw = json.loads(open(p, encoding="utf-8").read())
    return raw.get(tid)


# ① create 成功 shape：返回文本 + 盘上核对
def test_create_goal_success_shape(goals_env):
    tools = _tools(goals_env)
    out = tools["create_goal"].invoke({"objective": "修完三处 bug"})
    assert "目标已创建（#1）" in out
    assert "修完三处 bug" in out
    assert "进行中" in out
    assert "回合预算：0/200" in out
    rec = _disk(goals_env)
    assert rec is not None
    assert rec["goal_id"] == 1
    assert rec["status"] == "active"
    assert rec["max_turns"] == 200
    assert rec["turns_used"] == 0


# ② 重复 create（预置 active）→ 文本含「在途目标」
def test_create_goal_rejected_when_active(goals_env):
    goals.goal_set(path=goals_env["goals_path"], thread_id="test-thread-1", objective="已有目标")
    tools = _tools(goals_env)
    out = tools["create_goal"].invoke({"objective": "再来一个"})
    assert "在途目标" in out
    assert _disk(goals_env)["objective"] == "已有目标"  # 原记录未被覆盖


# ③ 终态 create → 文本含「已终态」
def test_create_goal_rejected_when_terminal(goals_env):
    goals.goal_set(path=goals_env["goals_path"], thread_id="test-thread-1", objective="旧目标")
    goals.goal_complete(path=goals_env["goals_path"], thread_id="test-thread-1", audit_evidence="证据")
    tools = _tools(goals_env)
    out = tools["create_goal"].invoke({"objective": "新目标"})
    assert "已终态" in out


# ④ complete 空白证据 → 文本含「必须附审计证据」且盘上 status 仍 active
def test_complete_goal_requires_evidence(goals_env):
    goals.goal_set(path=goals_env["goals_path"], thread_id="test-thread-1", objective="目标")
    tools = _tools(goals_env)
    out = tools["complete_goal"].invoke({"audit_evidence": "   "})
    assert "必须附审计证据" in out
    assert _disk(goals_env)["status"] == "active"


# ⑤ complete 成功（#402 开关关 = 旧行为回归 AC#4：证据非空即 complete，不写审计字段）
def test_complete_goal_success(goals_env):
    goals.goal_set(path=goals_env["goals_path"], thread_id="test-thread-1", objective="目标")
    tools = _tools(goals_env, audit_enabled=False)
    out = tools["complete_goal"].invoke({"audit_evidence": "pytest 956 全绿"})
    assert "目标已标记完成（#1）" in out
    assert "审计" not in out  # 旧行为文案零变化
    rec = _disk(goals_env)
    assert rec["status"] == "complete"
    assert rec["audit_evidence"] == "pytest 956 全绿"
    assert rec["completed_at"]
    assert "audit_requested_at" not in rec  # 开关关 = 不进两段式，无审计痕迹


# ⑥ get 无 goal → 「本会话无目标」；有 goal → 多行含 objective/状态/回合数/剩余
def test_get_goal_none_and_present(goals_env):
    tools = _tools(goals_env)
    assert "本会话无目标" in tools["get_goal"].invoke({})
    goals.goal_set(path=goals_env["goals_path"], thread_id="test-thread-1", objective="做四件事", max_turns=8)
    goals.goal_note_turn(path=goals_env["goals_path"], thread_id="test-thread-1")
    out = tools["get_goal"].invoke({})
    assert "做四件事" in out
    assert "进行中" in out
    assert "回合：1/8" in out
    assert "剩余预算：7" in out


# ⑥b #401: get_goal 展示 token/时间预算与剩余（未设置的维度不显示；0=不限）
def test_get_goal_shows_token_and_time_budget(goals_env):
    goals.goal_set(
        path=goals_env["goals_path"], thread_id="test-thread-1",
        objective="做四件事", max_turns=8, token_budget=500000, time_budget=7200,
    )
    out = _tools(goals_env)["get_goal"].invoke({})
    assert "token 预算：0/500000" in out
    assert "token 剩余：500000" in out
    assert "时间预算：" in out and "/2h" in out
    assert "时间剩余：2h" in out


def test_get_goal_unlimited_budgets(goals_env):
    goals.goal_set(
        path=goals_env["goals_path"], thread_id="test-thread-1",
        objective="o", token_budget=0, time_budget=0,
    )
    out = _tools(goals_env)["get_goal"].invoke({})
    assert "token 预算：不限" in out
    assert "时间预算：不限" in out


def test_get_goal_no_budget_keys_hidden(goals_env):
    goals.goal_set(path=goals_env["goals_path"], thread_id="test-thread-1", objective="o")
    out = _tools(goals_env)["get_goal"].invoke({})
    assert "token 预算" not in out
    assert "时间预算" not in out


# ⑦ permission_state=None → 四工具均返缺 thread_id 友好文本，不抛
def test_tools_without_permission_state(goals_env):
    for t in build_goal_tools(None):
        # #404: report_progress 的 done/doing 为必填（schema 校验先于函数体）——共用参数字典补齐；
        # 多余键（objective/audit_evidence/reason 等）langchain schema 忽略，各工具照旧友好文本
        args = {"objective": "x", "audit_evidence": "y", "reason": "y", "done": "d", "doing": "g"}
        out = t.invoke(args if t.name != "get_goal" else {})
        assert "缺少 thread_id" in out


# ⑧ 子代理 spec 不含 goal 工具
def test_subagent_specs_exclude_goal_tools(goals_env):
    from src.config_agents import build_config_subagents
    from src.subagents import build_knowledge_keeper, build_researcher

    r = build_researcher()
    assert "tools" in r
    assert not _GOAL_TOOL_NAMES & {getattr(t, "name", "") for t in r["tools"]}

    k = build_knowledge_keeper()
    assert k["tools"] == []  # #287 显式空白名单：工具=后端默认文件工具（FilesystemMiddleware 供给），不继承主代理工具面

    specs = build_config_subagents(
        {"my_agent": {"description": "d", "system_prompt": "s"}},
        default_deny_middleware=None,
    )
    assert len(specs) == 1
    assert specs[0]["tools"] == []  # #287 显式空白名单（同上）


# ⑨ build_agent 注入契约：主代理 tools 含 4 个 goal 工具（MCP 同款位）
def test_build_agent_injects_goal_tools(goals_env, monkeypatch):
    import src.agent as agent_mod
    from src.agent import create_deep_agent
    from tests.conftest import make_fake_config
    from tests.test_agent import ToolCapableFake

    captured = {}

    def spy(**kwargs):
        captured.update(kwargs)
        return create_deep_agent(**kwargs)

    monkeypatch.setattr(agent_mod, "create_deep_agent", spy)
    base = goals_env["base"]
    ws = Path(base) / "ws"
    os.makedirs(ws, exist_ok=True)
    cfg = make_fake_config(ws)
    agent_mod.build_agent(cfg, model=ToolCapableFake(reply="ok"), permission_state=goals_env["state"])
    names = {getattr(t, "name", "") for t in captured.get("tools", [])}
    assert _GOAL_TOOL_NAMES <= names


# ⑩ default_max_turns 透传：工厂传 7、create 不传 → 盘上 max_turns == 7
def test_default_max_turns_passthrough(goals_env):
    tools = _tools(goals_env, default_max_turns=7)
    tools["create_goal"].invoke({"objective": "目标"})
    assert _disk(goals_env)["max_turns"] == 7


# ⑪ #23: default_max_turns=0 → 不限档（∞ 展示 + 记账不钳顶 + 剩余预算「不限」）
def test_default_max_turns_zero_unlimited(goals_env):
    tools = _tools(goals_env, default_max_turns=0)
    out = tools["create_goal"].invoke({"objective": "不限目标"})
    assert "回合预算：0/∞" in out
    goals.goal_note_turn(path=goals_env["goals_path"], thread_id="test-thread-1")
    out = tools["get_goal"].invoke({})
    assert "回合：1/∞" in out
    assert "剩余预算：不限" in out


# ⑫ #28: update_goal 成功 → 盘上 status=blocked + goal_id +1 + reason strip 落盘（objective/max_turns 保留）
def test_update_goal_blocked_success(goals_env):
    tools = _tools(goals_env)
    tools["create_goal"].invoke({"objective": "做四件事", "max_turns": 8})
    out = tools["update_goal"].invoke({"reason": "  执行层熔断：execute 连失 5 次  ", "status": "blocked"})
    assert "已标记 blocked（#2）" in out
    assert "执行层熔断：execute 连失 5 次" in out
    rec = _disk(goals_env)
    assert rec["status"] == "blocked" and rec["goal_id"] == 2
    assert rec["last_stop_reason"] == "执行层熔断：execute 连失 5 次"
    assert rec["objective"] == "做四件事" and rec["max_turns"] == 8


# ⑬ #28: status 白名单仅 blocked：complete/paused → 文本含 complete_goal 指路，盘上不动
def test_update_goal_status_whitelist(goals_env):
    tools = _tools(goals_env)
    tools["create_goal"].invoke({"objective": "目标"})
    out = tools["update_goal"].invoke({"reason": "x", "status": "complete"})
    assert "complete_goal" in out and "blocked" in out
    rec = _disk(goals_env)
    assert rec["status"] == "active" and rec["goal_id"] == 1
    out = tools["update_goal"].invoke({"reason": "x", "status": "paused"})
    assert "complete_goal" in out
    assert _disk(goals_env)["status"] == "active"


# ⑭ #28: status 缺省 → 默认 "blocked"
def test_update_goal_default_status_blocked(goals_env):
    tools = _tools(goals_env)
    tools["create_goal"].invoke({"objective": "目标"})
    out = tools["update_goal"].invoke({"reason": "外部依赖缺失"})
    assert "已标记 blocked（#2）" in out
    rec = _disk(goals_env)
    assert rec["status"] == "blocked" and rec["goal_id"] == 2


# ⑮ #28: 守卫矩阵：无记录 / paused 非 active / 终态 → 各返回指路文本，不抛
def test_update_goal_guard_matrix(goals_env):
    tools = _tools(goals_env)
    out = tools["update_goal"].invoke({"reason": "r"})
    assert "无 goal 记录" in out
    goals.goal_set(path=goals_env["goals_path"], thread_id="test-thread-1", objective="目标")
    goals.goal_pause(path=goals_env["goals_path"], thread_id="test-thread-1")
    out = tools["update_goal"].invoke({"reason": "r"})
    assert "非 active" in out and "/goal resume" in out
    rec = _disk(goals_env)
    assert rec["status"] == "paused" and rec["goal_id"] == 1
    goals.goal_complete(path=goals_env["goals_path"], thread_id="test-thread-1", audit_evidence="e")
    out = tools["update_goal"].invoke({"reason": "r"})
    assert "已终态" in out


# ⑯ #28: 空 reason → 拒绝文本，盘上不动
def test_update_goal_empty_reason_rejected(goals_env):
    tools = _tools(goals_env)
    tools["create_goal"].invoke({"objective": "目标"})
    out = tools["update_goal"].invoke({"reason": "   "})
    assert "为空" in out
    rec = _disk(goals_env)
    assert rec["status"] == "active" and rec["goal_id"] == 1


# ---------------------------------------------------------------- #402 完成审计独立化
# scripted verify（不发真模型/真子代理派发）：runner 记录请求并返回脚本结论/抛异常。


def _scripted_runner(result):
    calls = []

    def runner(req):
        calls.append(req)
        if isinstance(result, BaseException):
            raise result
        return result

    runner.calls = calls
    return runner


def _seed_active(goals_env, objective="修完三处 bug"):
    goals.goal_set(path=goals_env["goals_path"], thread_id="test-thread-1", objective=objective)


# ⑰ #402 AC#1：未达成目标 → verify FAIL → 目标仍 active、未达条目作为工具结果喂回主代理
def test_complete_goal_audit_fail_keeps_active(goals_env):
    _seed_active(goals_env)
    runner = _scripted_runner(GoalAuditResult(conclusion="FAIL", details="未达条目：bug #3 未修复（测试仍红）"))
    tools = _tools(goals_env, audit_runner=runner)
    out = tools["complete_goal"].invoke({"audit_evidence": "自报：全部修完"})
    assert "完成审计未通过" in out
    assert "bug #3 未修复" in out  # 未达条目喂回（续跑输入）
    assert "审计不可绕过" in out
    rec = _disk(goals_env)
    assert rec["status"] == "active"  # 不落 complete
    assert rec["audit_conclusion"] == "FAIL"
    assert rec["audit_evidence"] == "自报：全部修完"  # 申请证据已记录
    assert rec["audit_requested_at"]  # 申请时间已记录
    assert rec["audit_checked_at"]
    # runner 收到完整请求契约（objective/evidence/goal_id 供 prompt 与子线程键）
    assert len(runner.calls) == 1
    req = runner.calls[0]
    assert req.objective == "修完三处 bug"
    assert req.audit_evidence == "自报：全部修完"
    assert req.goal_id == 1 and req.thread_id == "test-thread-1"
    assert req.requested_at == rec["audit_requested_at"]


# ⑱ #402 AC#2：达成目标 → PASS 后 complete，记录含证据 + verify 结论
def test_complete_goal_audit_pass_completes(goals_env):
    _seed_active(goals_env)
    runner = _scripted_runner(GoalAuditResult(conclusion="PASS", details="逐条核对通过，证据可复现"))
    tools = _tools(goals_env, audit_runner=runner)
    out = tools["complete_goal"].invoke({"audit_evidence": "pytest 956 全绿"})
    assert "目标已标记完成（#1）" in out
    assert "审计结论：PASS" in out
    rec = _disk(goals_env)
    assert rec["status"] == "complete"
    assert rec["audit_evidence"] == "pytest 956 全绿"
    assert rec["audit_conclusion"] == "PASS"
    assert rec["audit_details"] == "逐条核对通过，证据可复现"
    assert rec["completed_at"]
    assert rec["audit_requested_at"]  # 完整审计周期（申请时间保留）


# ⑲ PASS+NOTES → 同样落 complete，残留问题说明附上
def test_complete_goal_audit_pass_with_notes(goals_env):
    _seed_active(goals_env)
    runner = _scripted_runner(GoalAuditResult(conclusion="PASS+NOTES", details="残留：日志级别待调"))
    tools = _tools(goals_env, audit_runner=runner)
    out = tools["complete_goal"].invoke({"audit_evidence": "e"})
    assert "目标已标记完成（#1）" in out
    assert "审计结论：PASS+NOTES" in out
    assert "残留：日志级别待调" in out
    rec = _disk(goals_env)
    assert rec["status"] == "complete" and rec["audit_conclusion"] == "PASS+NOTES"


# ⑳ #402 AC#3：审计异常（runner 抛）→ 不落 complete 也不判死 + /goal confirm 指路；人工确认路径可用
def test_complete_goal_audit_error_manual_path(goals_env):
    _seed_active(goals_env)
    runner = _scripted_runner(RuntimeError("verify 链炸了"))
    tools = _tools(goals_env, audit_runner=runner)
    out = tools["complete_goal"].invoke({"audit_evidence": "e"})
    assert "完成审计异常" in out
    assert "RuntimeError: verify 链炸了" in out
    assert "/goal confirm" in out  # 人工确认指路
    assert "不自动放行、不自动判失败" in out
    rec = _disk(goals_env)
    assert rec["status"] == "active"  # 不落 complete
    assert rec["audit_conclusion"] == "ERROR"  # 也不判死（非终态）
    # 人工确认（与 /goal confirm 同存储 seam）→ complete + 记录为人工确认
    done = goals.goal_complete(
        path=goals_env["goals_path"],
        thread_id="test-thread-1",
        audit_evidence="人工确认（/goal confirm）",
        audit_conclusion="人工确认",
    )
    assert done.status == "complete"
    rec = _disk(goals_env)
    assert rec["status"] == "complete" and rec["audit_conclusion"] == "人工确认"


# ㉑ 审计链未装配（enabled 缺省但 runner=None）→ fail-closed 指路，不静默回落旧行为
def test_complete_goal_audit_runner_missing(goals_env):
    _seed_active(goals_env)
    tools = _tools(goals_env)  # 缺省 audit_enabled=True、无 runner
    out = tools["complete_goal"].invoke({"audit_evidence": "e"})
    assert "审计链未装配" in out
    assert "/goal confirm" in out
    rec = _disk(goals_env)
    assert rec["status"] == "active"  # 绝不静默 complete
    assert rec["audit_requested_at"]  # 申请已留痕（修好装配后重入幂等）


# ㉒ runner 返回意外结论（非三选一/ERROR）→ 按 ERROR 处置（防御 normalization）
def test_complete_goal_audit_unexpected_conclusion(goals_env):
    _seed_active(goals_env)
    runner = _scripted_runner(GoalAuditResult(conclusion="MAYBE", details="说不清"))
    tools = _tools(goals_env, audit_runner=runner)
    out = tools["complete_goal"].invoke({"audit_evidence": "e"})
    assert "完成审计异常" in out
    rec = _disk(goals_env)
    assert rec["status"] == "active" and rec["audit_conclusion"] == "ERROR"


# ㉓ 幂等重放（HITL 挂起/恢复工具层重入）：同证据二次申请不重写申请时间戳
def test_complete_goal_audit_request_idempotent_replay(goals_env):
    _seed_active(goals_env)
    first = goals.goal_request_audit(path=goals_env["goals_path"], thread_id="test-thread-1", audit_evidence="e1")
    ts = first.audit_requested_at
    second = goals.goal_request_audit(path=goals_env["goals_path"], thread_id="test-thread-1", audit_evidence="e1")
    assert second.audit_requested_at == ts  # 未重写
    # 证据变化 → 新审计周期（时间戳刷新、旧结论清空）
    goals.goal_record_audit_result(path=goals_env["goals_path"], thread_id="test-thread-1", conclusion="FAIL", details="x")
    third = goals.goal_request_audit(path=goals_env["goals_path"], thread_id="test-thread-1", audit_evidence="e2")
    assert third.audit_evidence == "e2"
    assert third.audit_conclusion is None  # 旧结论已清
    assert third.audit_requested_at


# ㉔ 开关关 + runner 在场 → 旧行为优先（审计不参与）
def test_complete_goal_audit_disabled_ignores_runner(goals_env):
    _seed_active(goals_env)
    runner = _scripted_runner(GoalAuditResult(conclusion="FAIL", details="不该被调用"))
    tools = _tools(goals_env, audit_enabled=False, audit_runner=runner)
    out = tools["complete_goal"].invoke({"audit_evidence": "e"})
    assert "目标已标记完成（#1）" in out
    assert runner.calls == []  # 审计未派发
    rec = _disk(goals_env)
    assert rec["status"] == "complete" and "audit_conclusion" not in rec


# ㉕ get_goal 显示审计状态（待审计 / 结论）
def test_get_goal_shows_audit_state(goals_env):
    _seed_active(goals_env)
    goals.goal_request_audit(path=goals_env["goals_path"], thread_id="test-thread-1", audit_evidence="e")
    tools = _tools(goals_env)
    out = tools["get_goal"].invoke({})
    assert "完成审计：待审计" in out
    goals.goal_record_audit_result(path=goals_env["goals_path"], thread_id="test-thread-1", conclusion="FAIL", details="未达")
    out = tools["get_goal"].invoke({})
    assert "审计结论：FAIL" in out


# ⑰ #404 AC1: report_progress 成功 → 盘上 progress 三段落盘 + 返回文本带进度；状态/版本不动
def test_report_progress_success_shape(goals_env):
    tools = _tools(goals_env)
    tools["create_goal"].invoke({"objective": "目标"})
    out = tools["report_progress"].invoke({"done": "完成 A", "doing": "在做 B", "blocked": "卡点 C"})
    assert "进度已记录（#1）" in out
    assert "done: 完成 A" in out and "doing: 在做 B" in out and "blocked: 卡点 C" in out
    rec = _disk(goals_env)
    assert "done: 完成 A" in rec["progress"]
    assert "doing: 在做 B" in rec["progress"]
    assert "blocked: 卡点 C" in rec["progress"]
    assert rec["progress"].startswith("[")  # 时间戳前缀
    assert rec["status"] == "active" and rec["goal_id"] == 1  # 纯追加：状态/版本不动


# ⑱ #404: blocked 可选（缺省 → 格式渲染 none）；第二次汇报旧最新降级 progress_prev
def test_report_progress_blocked_optional_and_rotation(goals_env):
    tools = _tools(goals_env)
    tools["create_goal"].invoke({"objective": "目标"})
    tools["report_progress"].invoke({"done": "d1", "doing": "g1"})
    rec1 = _disk(goals_env)["progress"]
    assert "blocked: none" in rec1
    tools["report_progress"].invoke({"done": "d2", "doing": "g2"})
    rec = _disk(goals_env)
    assert rec["progress_prev"] == rec1  # 只保留最新 + 上一份
    assert "done: d2" in rec["progress"]


# ⑲ #404 AC3: 无目标 → 友好文本不抛（指路用户创建，不误导模型自建）
def test_report_progress_no_goal_friendly(goals_env):
    tools = _tools(goals_env)
    out = tools["report_progress"].invoke({"done": "d", "doing": "g"})
    assert "本会话无目标" in out
    assert _disk(goals_env) is None  # 不创建记录


# ⑳ #404: done/doing 必填（空白 → 拒绝文本），盘上不动
def test_report_progress_required_fields_rejected(goals_env):
    tools = _tools(goals_env)
    tools["create_goal"].invoke({"objective": "目标"})
    out = tools["report_progress"].invoke({"done": "  ", "doing": "g"})
    assert "done 为空" in out
    out2 = tools["report_progress"].invoke({"done": "d", "doing": ""})
    assert "doing 为空" in out2
    rec = _disk(goals_env)
    assert "progress" not in rec  # 拒绝不写盘


# ㉑ #404: 终态目标 → 指路文本不抛；paused 非终态可写（纯元数据）
def test_report_progress_guard_matrix(goals_env):
    tools = _tools(goals_env)
    goals.goal_set(path=goals_env["goals_path"], thread_id="test-thread-1", objective="目标")
    goals.goal_complete(path=goals_env["goals_path"], thread_id="test-thread-1", audit_evidence="e")
    out = tools["report_progress"].invoke({"done": "d", "doing": "g"})
    assert "已终态" in out
    # paused（非终态）→ 可写
    goals.goal_set(path=goals_env["goals_path"], thread_id="test-thread-2", objective="目标2")
    state2 = dict(goals_env["state"])
    state2["thread_id"] = "test-thread-2"
    goals.goal_pause(path=goals_env["goals_path"], thread_id="test-thread-2")
    tools2 = {t.name: t for t in build_goal_tools(state2, goals_path=goals_env["goals_path"])}
    out2 = tools2["report_progress"].invoke({"done": "d", "doing": "g"})
    assert "进度已记录" in out2


# ㉒ #404: 汇报置「本轮已汇报」旗 + 无汇报连击清零（工具→内核链路）
def test_report_progress_resets_streak_and_sets_flag(goals_env):
    tools = _tools(goals_env)
    goals.goal_set(path=goals_env["goals_path"], thread_id="test-thread-1", objective="目标")
    for _ in range(4):
        goals.note_turn_progress("test-thread-1", 1, False)
    assert goals.progress_streak("test-thread-1", 1) == 4
    tools["report_progress"].invoke({"done": "d", "doing": "g"})
    assert goals.progress_streak("test-thread-1", 1) == 0
    assert goals.consume_progress_reported("test-thread-1", 1) is True
