"""tests/test_goal_tools.py — 票 04：模型侧 goal 工具 ×4（create_goal/complete_goal/get_goal/update_goal#28）。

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
from src.goal_tools import build_goal_tools

_ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRATCH = os.path.join(_ROOT_DIR, ".scratch", "goal-tool-test-tmp")

_GOAL_TOOL_NAMES = {"create_goal", "complete_goal", "get_goal", "update_goal"}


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


def _tools(goals_env, default_max_turns=None):
    by_name = {}
    for t in build_goal_tools(goals_env["state"], goals_path=goals_env["goals_path"], default_max_turns=default_max_turns):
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


# ⑤ complete 成功 → 盘上 status=complete / audit_evidence / completed_at 非空
def test_complete_goal_success(goals_env):
    goals.goal_set(path=goals_env["goals_path"], thread_id="test-thread-1", objective="目标")
    tools = _tools(goals_env)
    out = tools["complete_goal"].invoke({"audit_evidence": "pytest 956 全绿"})
    assert "目标已标记完成（#1）" in out
    rec = _disk(goals_env)
    assert rec["status"] == "complete"
    assert rec["audit_evidence"] == "pytest 956 全绿"
    assert rec["completed_at"]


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
        out = t.invoke({"objective": "x", "audit_evidence": "y", "reason": "y"} if t.name != "get_goal" else {})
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
