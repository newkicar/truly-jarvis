"""#34: 非终态 /goal <新目标> 弹窗确认原地变更（红绿切片）。

工单: 非终态（active/paused/blocked）下 /goal <新> = 确认面弹窗「变更/保留」（默认焦点=保留,
fail-safe）；确认 → 路由 #29 /goal edit 同 seam + [目标变更] kick；取消/无确认面 → fail-closed
保留旧目标 + 指路文案。确认面接口 = commands.GoalChangeConfirm（ask 回调，缓存幂等；无 confirmed 只读——kick 层按 dispatch 文案前缀判别）。
验收（spec .scratch/javis-goal/spec.md #34 行）：active/paused × 确认/取消 四行 + 无确认面
fail-closed + #27 blocked 态前瞻行 + goals 层未知状态护栏 + 同 objective 短路 + TUI modal
AUTO_FOCUS=保留。
目录纪律: os.makedirs 自建目录（tmp_path 禁用，WinError5 中毒先例）。
"""
import json
import os

from src import commands
from src import goals as g
from tests._goal_harness import goal_tmp as _goal_tmp


def _seed(d, status, objective="A", goal_id=1, turns_used=0, max_turns=5, thread_id="t1"):
    p = d / "goals.json"
    p.write_text(
        json.dumps({thread_id: {"thread_id": thread_id, "goal_id": goal_id, "objective": objective,
                               "status": status, "turns_used": turns_used, "max_turns": max_turns}}),
        encoding="utf-8",
    )
    return p


def _confirm(ans):
    return commands.GoalChangeConfirm(ask=lambda old, new: ans)


# AC1: active + 确认 → 变更 + 版本+1 + [目标变更] kick
def test_active_confirm_changes_and_kicks():
    with _goal_tmp("confirm-active-yes") as d:
        p = _seed(d, "active")
        out = commands.goal_command_text("t1", "/goal C", p, goal_confirm=_confirm(True))
        assert out.startswith("目标已变更：'C'")
        assert "版本 2" in out
        cur = g.goal_status(path=p, thread_id="t1")
        assert cur.objective == "C" and cur.status == g.GOAL_ACTIVE
        assert cur.goal_id == 2 and cur.turns_used == 0
        kick = commands.goal_kick_prompt("t1", "/goal C", p, goal_confirm=_confirm(True))
        assert kick is not None
        assert kick.startswith("[目标变更]")
        assert "新目标：C" in kick


# AC2: active + 取消 → 旧目标未动 + 指路文案 + 无 kick（#33 边界消除）
def test_active_cancel_keeps_old():
    with _goal_tmp("confirm-active-no") as d:
        p = _seed(d, "active")
        out = commands.goal_command_text("t1", "/goal C", p, goal_confirm=_confirm(False))
        assert "目标已存在（进行中：'A'）" in out
        assert "/goal edit 变更目标" in out and "/goal clear 替换" in out
        cur = g.goal_status(path=p, thread_id="t1")
        assert cur.objective == "A" and cur.goal_id == 1
        assert commands.goal_kick_prompt("t1", "/goal C", p, goal_confirm=_confirm(False)) is None


# AC3: paused + 确认 → 变更 + 状态仍 paused + [目标变更] kick（续跑链休眠）
def test_paused_confirm_changes_keeps_paused():
    with _goal_tmp("confirm-paused-yes") as d:
        p = _seed(d, "paused")
        out = commands.goal_command_text("t1", "/goal C", p, goal_confirm=_confirm(True))
        assert out.startswith("目标已变更：'C'")
        assert "已暂停" in out
        cur = g.goal_status(path=p, thread_id="t1")
        assert cur.status == g.GOAL_PAUSED and cur.objective == "C"
        kick = commands.goal_kick_prompt("t1", "/goal C", p, goal_confirm=_confirm(True))
        assert kick is not None and kick.startswith("[目标变更]")


# AC4: paused + 取消 → 旧目标未动 + 无 kick
def test_paused_cancel_keeps_old():
    with _goal_tmp("confirm-paused-no") as d:
        p = _seed(d, "paused")
        out = commands.goal_command_text("t1", "/goal C", p, goal_confirm=_confirm(False))
        assert "目标已存在（已暂停：'A'）" in out
        cur = g.goal_status(path=p, thread_id="t1")
        assert cur.objective == "A" and cur.status == g.GOAL_PAUSED
        assert commands.goal_kick_prompt("t1", "/goal C", p, goal_confirm=_confirm(False)) is None


# AC5: 无确认面（goal_confirm=None）→ fail-closed 保留 + 指路（#33 基线不变）
def test_no_confirm_surface_fail_closed():
    with _goal_tmp("confirm-none") as d:
        p = _seed(d, "active")
        out = commands.goal_command_text("t1", "/goal C", p)
        assert "目标已存在（进行中：'A'）" in out
        assert "/goal edit 变更目标" in out
        cur = g.goal_status(path=p, thread_id="t1")
        assert cur.objective == "A" and cur.goal_id == 1
        assert commands.goal_kick_prompt("t1", "/goal C", p) is None


# #27 前瞻行: blocked 态（经 TERMINAL_STATUSES 动态引用自动落弹窗分支，零返工）
def test_blocked_state_forward_compat():
    with _goal_tmp("confirm-blocked") as d:
        p = _seed(d, "blocked")
        out = commands.goal_command_text("t1", "/goal C", p, goal_confirm=_confirm(True))
        assert out.startswith("目标已变更：'C'")
        assert g.goal_status(path=p, thread_id="t1").status == "blocked"
        kick = commands.goal_kick_prompt("t1", "/goal C", p, goal_confirm=_confirm(True))
        assert kick is not None and kick.startswith("[目标变更]")
        sub = d / "blocked2"
        os.makedirs(sub, exist_ok=True)
        p2 = _seed(sub, "blocked", thread_id="t2")
        out2 = commands.goal_command_text("t2", "/goal C", p2, goal_confirm=_confirm(False))
        assert "目标已存在" in out2
        assert commands.goal_kick_prompt("t2", "/goal C", p2, goal_confirm=_confirm(False)) is None


# goals 层护栏: 未知状态（非 active/paused 且非终态）goal_set 拒绝（不再静默覆盖）
def test_goal_set_unknown_status_rejected():
    with _goal_tmp("confirm-unknown") as d:
        p = _seed(d, "weird")
        try:
            g.goal_set(path=p, thread_id="t1", objective="C")
        except g.GoalExistsError:
            pass
        else:
            raise AssertionError("未知状态 goal_set 应拒绝（GoalExistsError），实际静默覆盖")
        assert g.goal_status(path=p, thread_id="t1").objective == "A"


# 同 objective 短路: 不弹确认、文案不变、active 同 objective 保持续跑 kick
def test_same_objective_short_circuit():
    calls = []

    def _ask(old, new):
        calls.append((old, new))
        return True

    with _goal_tmp("confirm-same") as d:
        p = _seed(d, "active")
        confirm = commands.GoalChangeConfirm(ask=_ask)
        out = commands.goal_command_text("t1", "/goal A", p, goal_confirm=confirm)
        assert "目标已存在（进行中：'A'）" in out
        assert calls == []
        kick = commands.goal_kick_prompt("t1", "/goal A", p)
        assert kick is not None and kick.startswith("[目标续跑")


# GoalChangeConfirm 单元: 无回调/异常回调 → False；同 new 缓存（回调只触发一次）
def test_goal_change_confirm_unit():
    assert commands.GoalChangeConfirm().ask("t", "old", "new") is False

    def _boom(old, new):
        raise RuntimeError("ask 崩溃")

    c = commands.GoalChangeConfirm(ask=_boom)
    assert c.ask("t", "old", "new") is False

    seen = []
    c2 = commands.GoalChangeConfirm(ask=lambda o, n: seen.append(n) or True)
    assert c2.ask("t", "old", "NEW ") is True
    assert c2.ask("t", "old", "NEW") is True  # 缓存命中（strip 后同键）
    assert seen == ["NEW "]
    assert c2.ask("u", "old", "NEW") is True  # 不同 thread = 不同缓存键 → 再问一次
    assert seen == ["NEW ", "NEW"]


# #34 回归修复：dispatch 文案前缀判别（命令面传 dispatch_text；test_tui_goal 红灯的单元级 pin）
def test_kick_dispatch_text_create_continues():
    with _goal_tmp("kick-create") as d:
        p = _seed(d, "active", objective="C")
        kick = commands.goal_kick_prompt(
            "t1", "/goal C", p, goal_confirm=_confirm(True),
            dispatch_text="目标已创建：'C'（最多 5 回合自动续跑，/goal status 查看）")
        assert kick is not None and kick.startswith("[目标续跑")
        sub = d / "recreate"
        os.makedirs(sub, exist_ok=True)
        p2 = _seed(sub, "active", objective="C")
        kick = commands.goal_kick_prompt(
            "t1", "/goal C", p2, goal_confirm=_confirm(True),
            dispatch_text="已关闭旧目标（已完成：'A'）并新建：'C'（版本 2，最多 5 回合自动续跑，/goal status 查看）")
        assert kick is not None and kick.startswith("[目标续跑")


def test_kick_dispatch_text_change_kicks():
    with _goal_tmp("kick-change") as d:
        p = _seed(d, "active", objective="C")
        kick = commands.goal_kick_prompt(
            "t1", "/goal C", p, goal_confirm=_confirm(True),
            dispatch_text="目标已变更：'C'（版本 2，最多 5 回合自动续跑，/goal status 查看）")
        assert kick is not None and kick.startswith("[目标变更]")


def test_kick_dispatch_text_cancel_fail_closed():
    with _goal_tmp("kick-cancel") as d:
        p = _seed(d, "active", objective="A")
        assert commands.goal_kick_prompt(
            "t1", "/goal C", p, goal_confirm=_confirm(False),
            dispatch_text="目标已存在（进行中：'A'）；/goal edit 变更目标，/goal clear 替换") is None
        sub = d / "same"
        os.makedirs(sub, exist_ok=True)
        p2 = _seed(sub, "active", objective="C")
        kick = commands.goal_kick_prompt(
            "t1", "/goal C", p2, goal_confirm=_confirm(True),
            dispatch_text="目标已存在（进行中：'C'）")
        assert kick is not None and kick.startswith("[目标续跑")


def test_kick_dispatch_text_unknown_prefix_none():
    with _goal_tmp("kick-other") as d:
        p = _seed(d, "active", objective="C")
        assert commands.goal_kick_prompt(
            "t1", "/goal C", p, goal_confirm=_confirm(True),
            dispatch_text="命令失败: RuntimeError('goal 写入失败')") is None


# SP-a: resume 面严格 GOAL_ACTIVE（与 goal_resume 接受集对齐）
def test_kick_resume_blocked_sp_a_none():
    with _goal_tmp("kick-resume-blocked") as d:
        p = _seed(d, "blocked")
        assert commands.goal_kick_prompt("t1", "/goal resume", p, goal_confirm=_confirm(True)) is None
        sub = d / "active"
        os.makedirs(sub, exist_ok=True)
        p2 = _seed(sub, "active")
        kick = commands.goal_kick_prompt("t1", "/goal resume", p2, goal_confirm=_confirm(True))
        assert kick is not None and kick.startswith("[目标续跑")