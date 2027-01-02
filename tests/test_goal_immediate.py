"""#410 — /goal 子命令即时化：回合中状态即时 + kick 分流 + 并发护栏集成测试。

AC 映射：
① 回合运行中 /goal pause → 状态行当场翻 paused（长工具调用未返回时状态已 paused）；
   回合收尾 after_turn 读到 paused → 续跑链断，模型层不再收到 [目标续跑]
   （内核时序断言 + TUI 真 app 集成）。
② 回合运行中 /goal <新目标> / /goal edit → 状态当场写盘；kick 经 jump_in 通道投递
   （GUI registry.push / TUI 插队缓存 queue.push，均不走 start_turn/_goal_kick
   → 不重复启动）；after_turn 续跑链按新目标继续、每回合恰一轮
   （内核单轮断言 + TUI kick 恰一次到达模型层）。
③ 回合运行中 /goal status → 立即输出、不排队（GUI 无锁路径、无「已排队」chip）。
④ 空闲 create/resume/edit 行为与旧版一致 → 既有 goal 测试族为回归面
   （test_goals / test_goal_tools / test_tui_goal / test_gui_goal / test_goal_chain_fix），
   本文件另钉 GUI 空闲==运行中路由分岔（空闲仍 start_turn）。
⑤ 命令写 × after_turn 记账并发撞车不静默覆盖 → 护栏快照重试一次 + 再撞显式失败；
   Event/Barrier 并发断言（pause/clear/budget 各撞记账，外部写入存活、无丢失更新）。

测试纪律：禁用 tmp_path/tempfile（宿主 base temp WinError 5 中毒史）——.scratch 自建目录；
并发同步 threading.Event/Barrier 确定性屏障 + 有界 join（≤30s）；GUI offscreen Qt；
TUI 时序断言一律轮询实际效应（状态落盘 / 日志行 / 模型层输入），不靠固定 sleep。
"""
import json
import logging
import os
import shutil
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from src import goals
from src.gui.events import UiBridge
from src.gui.main_window import MainWindow
from src.gui.runtime import GuiPresenter
from src.jump_in_queue import JumpInRegistry
from tests.test_gui_presenter import _fake_runtime, wait_until
from tests.test_tui import FakeAgent, _FakeStream, _type_and_enter
from tests.test_tui_goal import _kick_text, _RecordingAgent

# ---------- fixtures 与小工具 ----------


@pytest.fixture
def goal_store(monkeypatch):
    """goals.json 全局存储隔离：仓库根自建目录（tmp_path 禁用）；绝对锚定不依赖 CWD。"""
    base = str(Path(__file__).resolve().parents[1] / ".scratch" / "goal-immediate-tmp" / str(uuid.uuid4()))
    os.makedirs(base, exist_ok=True)
    target = Path(base) / "goals.json"
    monkeypatch.setattr(goals, "goals_path", lambda: target)
    monkeypatch.setenv("JARVIS_HOME", str(base))
    try:
        yield Path(base)
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _turn_stub(tools=1, outcome="complete", termination_source=None, last_usage=None):
    """after_turn / continuation_decision 的鸭子类型轮桩。"""
    return SimpleNamespace(
        outcome=outcome,
        tool_calls_count=tools,
        termination_source=termination_source,
        last_usage=last_usage,
    )


class _RecordingRegistry(JumpInRegistry):
    """JumpInRegistry + push 记录（GUI kick 分流断言面）。"""

    def __init__(self):
        super().__init__()
        self.pushed: list[tuple[str, str]] = []

    def push(self, tid: str, msg: str) -> int:
        self.pushed.append((tid, msg))
        return super().push(tid, msg)


def _gui_win(qapp):
    """GUI 测试窗口：_fake_runtime + GuiPresenter + MainWindow（test_gui_slash_immediate 同构）。"""
    rt = _fake_runtime()
    p = GuiPresenter(rt, UiBridge())
    win = MainWindow(p, p.bridge)
    win.active_tid = "t-1"
    win._main_slot_tid = "t-1"
    return win, p, rt


def _gui_hermetic(monkeypatch, rt):
    """命令输出依赖真实路径/配置 → hermetic（项目根/配置/skill 层全假）。

    goals_max_turns=5 / goals_token_budget=None：/goal create 路径读的配置面
    （goal_command_text 的 cfg.goals_max_turns / cfg.goals_token_budget）。
    """
    from src import project_paths

    cfg = SimpleNamespace(
        project_root=rt._home,
        skills=[],
        share_agent_skills=False,
        goals_max_turns=5,
        goals_token_budget=None,
        goals_time_budget=None,
    )
    monkeypatch.setattr(project_paths, "_runtime_project_root", rt._home)
    monkeypatch.setattr("src.config.load_config", lambda: cfg)
    monkeypatch.setattr("src.skill_paths.user_home", lambda: rt._home / ".jarvis")


def _run_two(fn_a, fn_b):
    """Barrier(2) 同步两线程执行 fn_a/fn_b + 有界 join（≤30s）；返回逃逸异常列表。"""
    barrier = threading.Barrier(2)
    errors: list = []

    def wrap(fn):
        def run():
            barrier.wait(timeout=5)
            try:
                fn()
            except Exception as exc:
                errors.append(exc)

        return run

    ts = [threading.Thread(target=wrap(fn_a)), threading.Thread(target=wrap(fn_b))]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in ts), "并发线程未在有界 join 内结束"
    return errors


# ---------- AC⑤ 并发护栏：快照重试一次 + 再撞显式失败 ----------


def test_guard_retries_once_with_fresh_snapshot(goal_store):
    """mutate 期间他进程改写盘 → 携新快照重试一次：外部 paused 存活、我方变更仍落盘。"""
    path = goal_store / "goals.json"
    goals.goal_set(thread_id="t-g", objective="A", max_turns=5)
    calls: list[dict] = []

    def mutate(goals_map: dict, rec: dict) -> bool:
        calls.append(dict(rec))
        if len(calls) == 1:
            # 模拟我方读与写之间，另一进程直接改写盘上 status
            raw = json.loads(path.read_text(encoding="utf-8"))
            raw["t-g"]["status"] = goals.GOAL_PAUSED
            path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        rec["objective"] = "B"
        goals_map["t-g"] = rec
        return True

    goals._guarded_mutate(None, "t-g", mutate)
    assert len(calls) == 2, "应携新快照重试一次"
    final = json.loads(path.read_text(encoding="utf-8"))["t-g"]
    assert final["status"] == goals.GOAL_PAUSED, "不得静默覆盖外部 paused"
    assert final["objective"] == "B", "自身变更应仍落盘（重试携新快照）"


def test_guard_raises_stale_after_second_conflict(goal_store):
    """重试一次仍冲突 → StaleGoalVersion 显式失败，自身写入不得落盘。

    外部写入每次写递增值（ext1/ext2）：attempt 1 的重读仍与 attempt 1 起始快照
    不一致 → 二次冲突显式失败（若外部写入恒定值，重读会命中快照而放行）。
    """
    path = goal_store / "goals.json"
    goals.goal_set(thread_id="t-s", objective="A")
    calls: list[int] = []

    def mutate(goals_map: dict, rec: dict) -> bool:
        calls.append(1)
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["t-s"]["status"] = goals.GOAL_PAUSED
        raw["t-s"]["objective"] = "ext" + str(len(calls))
        path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        rec["objective"] = "B"
        goals_map["t-s"] = rec
        return True

    with pytest.raises(goals.StaleGoalVersion):
        goals._guarded_mutate(None, "t-s", mutate)
    assert len(calls) == 2, "应恰重试一次"
    final = json.loads(path.read_text(encoding="utf-8"))["t-s"]
    assert final["objective"] == "ext2", "冲突失败不得落盘自身写入（objective=B 未落盘）"
    assert final["status"] == goals.GOAL_PAUSED


def test_bookkeep_stale_swallowed_with_warning(caplog, goal_store):
    """_bookkeep：StaleGoalVersion → False + warning 留痕（记账跳过、人类命令写入存活）。"""

    def boom(*a, **kw):
        raise goals.StaleGoalVersion("并发写冲突")

    with caplog.at_level(logging.WARNING):
        ok = goals._bookkeep(boom)
    assert ok is False
    assert any("并发写冲突" in r.getMessage() for r in caplog.records)


def test_bookkeep_other_goal_error_swallowed(caplog, goal_store):
    """_bookkeep：其余 GoalError（NoGoal/Terminal 等）→ False 静默（既有契约：存储异常续跑链不断）。"""

    def boom(*a, **kw):
        raise goals.NoGoalError("无记录")

    with caplog.at_level(logging.WARNING):
        ok = goals._bookkeep(boom)
    assert ok is False
    assert not [r for r in caplog.records if "并发写冲突" in r.getMessage()]


# ---------- AC⑤ 真 mutator 并发：Event/Barrier 同步 + 有界 join ----------


def test_concurrent_note_turn_vs_pause_no_lost_update(goal_store):
    """AC⑤：pause（命令写）× note_turn（记账）并发——无丢失更新，pause 不被覆盖。"""
    tid = "t-c1"
    goals.goal_set(thread_id=tid, objective="X", max_turns=0)
    n = 30

    def notes():
        for _ in range(n):
            goals.goal_note_turn(thread_id=tid)

    errors = _run_two(notes, lambda: goals.goal_pause(thread_id=tid))
    assert errors == [], f"不应有异常逃逸: {errors}"
    g = goals.goal_status(thread_id=tid)
    assert g.status == goals.GOAL_PAUSED, "pause 不得被记账静默覆盖"
    assert g.turns_used == n, f"turns_used 应无丢失更新（得 {g.turns_used} 期望 {n}）"


def test_concurrent_note_turn_vs_clear_record_stays_gone(goal_store):
    """AC⑤：clear（命令写）× note_turn（记账）并发——墓碑不得被记账写回记录。"""
    tid = "t-c2"
    goals.goal_set(thread_id=tid, objective="X", max_turns=0)

    def notes():
        for _ in range(20):
            try:
                goals.goal_note_turn(thread_id=tid)
            except goals.GoalError:
                pass  # clear 后 note_turn 撞墓碑 → NoGoalError 为预期显式失败

    errors = _run_two(notes, lambda: goals.goal_clear(thread_id=tid))
    assert all(isinstance(e, goals.GoalError) for e in errors), f"非 GoalError 逃逸: {errors}"
    assert goals.goal_status(thread_id=tid) is None, "clear 后墓碑不得被记账写回"


def test_concurrent_budget_mark_vs_note_tokens(goal_store):
    """AC⑤：预算终态标记 × token 记账并发——终态不被覆盖；标记后 note_tokens 显式失败。"""
    tid = "t-c3"
    goals.goal_set(thread_id=tid, objective="X", max_turns=0, token_budget=1000)

    def tokens():
        for _ in range(20):
            try:
                goals.goal_note_tokens(thread_id=tid, delta=5)
            except goals.GoalError:
                pass  # 预算标记后非 active 拒绝为预期显式失败

    errors = _run_two(tokens, lambda: goals.goal_mark_budget_exhausted(thread_id=tid))
    assert errors == [], f"不应有意外异常逃逸: {errors}"
    g = goals.goal_status(thread_id=tid)
    assert g.status == goals.GOAL_BUDGET_LIMITED, "预算终态标记不得被 token 记账静默覆盖"
    assert g.tokens_used <= 100, "token 记账不得超过总增量上限"


# ---------- AC①/② 内核侧：after_turn 收口读状态 → 续跑链按新状态分流 ----------


def test_after_turn_mid_turn_pause_breaks_chain(goal_store):
    """AC①：运行中 pause → after_turn 收口读到 paused → kind=none、无 prompt、不记账。"""
    tid = "t-p1"
    goals.goal_set(thread_id=tid, objective="修好 CI", max_turns=5)
    goals.goal_pause(thread_id=tid)  # 运行中命令写（即时生效）
    result = goals.after_turn(tid, _turn_stub(tools=1), "原始任务")
    assert result.kind == "none"
    assert result.prompt is None, "paused 必须断开续跑链"
    g = goals.goal_status(thread_id=tid)
    assert g.status == goals.GOAL_PAUSED
    assert g.turns_used == 0, "断链轮不得 note_turn 记账"


def test_edit_mid_turn_after_turn_continues_with_new_objective_once(goal_store):
    """AC②：运行中 edit 即时写盘 → after_turn 续跑链按新目标继续、每回合恰一轮。"""
    tid = "t-e1"
    goals.goal_set(thread_id=tid, objective="原目标", max_turns=5)
    goals.goal_edit(thread_id=tid, objective="新目标B")  # 运行中命令写
    result = goals.after_turn(tid, _turn_stub(tools=1), "原始任务")
    assert result.kind == "continuation"
    assert result.prompt is not None
    assert "[目标续跑 1/5]" in result.prompt
    assert "新目标B" in result.prompt, "续跑链应按新目标继续"
    g = goals.goal_status(thread_id=tid)
    assert g.turns_used == 1, "note_turn 每回合恰记一次"


# ---------- AC③ GUI：运行中 status 立即输出不排队 ----------


def test_gui_goal_status_mid_turn_immediate_no_chip(qapp, monkeypatch, goal_store):
    """AC③：回合运行中（持锁 + gate is_running）/goal status → 立即输出、无「已排队」chip。"""
    win, p, rt = _gui_win(qapp)
    _gui_hermetic(monkeypatch, rt)
    notes: list = []
    p.bridge.notify.connect(lambda text, tid="": notes.append((tid, text)))
    monkeypatch.setattr(p.gate, "is_running", lambda tid: True)
    goals.goal_set(thread_id="t-1", objective="修好 CI", max_turns=5)
    lk = p._get_lock("t-1")
    lk.acquire()
    try:
        win._execute_slash("/goal status", "t-1")
        assert wait_until(lambda: len(notes) == 1, 5.0), "/goal status 应回合中即时输出（不等锁）"
    finally:
        lk.release()
    assert not win._queued_slash_cmds.get("t-1"), "即时族不得出「已排队」chip"
    assert notes[0][0] == "t-1"
    assert "修好 CI" in notes[0][1]
    assert wait_until(lambda: "修好 CI" in win._slot_persistent.get("main", ""), 2.0), \
        "常驻状态行应为目标行"


# ---------- AC②/④ GUI：kick 分流（运行中 registry / 空闲 start_turn） ----------


def test_gui_goal_edit_mid_turn_kick_via_registry(qapp, monkeypatch, goal_store):
    """AC②：运行中 /goal edit → 状态即时写盘 + kick 经 registry（jump_in），不走 start_turn。"""
    win, p, rt = _gui_win(qapp)
    _gui_hermetic(monkeypatch, rt)
    reg = _RecordingRegistry()
    rt.registry = reg
    monkeypatch.setattr(p.gate, "is_running", lambda tid: True)
    started: list = []
    monkeypatch.setattr(p, "start_turn", lambda tid, kick, **kw: started.append((tid, kick)))
    goals.goal_set(thread_id="t-1", objective="原目标", max_turns=5)
    lk = p._get_lock("t-1")
    lk.acquire()
    try:
        win._execute_slash("/goal edit 新目标B", "t-1")
        assert wait_until(lambda: reg.pushed, 5.0), "kick 应推入 jump_in registry"
    finally:
        lk.release()
    # 状态当场写盘（不等回合结束）
    g = goals.goal_status(thread_id="t-1")
    assert g.objective == "新目标B" and g.goal_id == 2 and g.status == goals.GOAL_ACTIVE
    # 路由排他：不走 start_turn（不重复启动）、不排队
    assert started == [], "运行中不得走 start_turn（避免重复启动回合）"
    assert not win._queued_slash_cmds.get("t-1")
    kick = reg.pushed[0][1]
    assert kick.startswith("[目标变更] ") and "新目标：新目标B" in kick
    # kick 可被 registry 弹出（MessageQueueJumpInMiddleware drain 面）
    assert reg.pop_first("t-1") == kick


def test_gui_goal_create_mid_turn_kick_via_registry(qapp, monkeypatch, goal_store):
    """AC②：运行中 /goal <新目标>（create）→ 状态即时写盘 + 续跑 kick 经 registry。"""
    win, p, rt = _gui_win(qapp)
    _gui_hermetic(monkeypatch, rt)
    reg = _RecordingRegistry()
    rt.registry = reg
    monkeypatch.setattr(p.gate, "is_running", lambda tid: True)
    started: list = []
    monkeypatch.setattr(p, "start_turn", lambda tid, kick, **kw: started.append((tid, kick)))
    lk = p._get_lock("t-1")
    lk.acquire()
    try:
        win._execute_slash("/goal 修好 CI", "t-1")
        assert wait_until(lambda: reg.pushed, 5.0), "create kick 应推入 jump_in registry"
    finally:
        lk.release()
    g = goals.goal_status(thread_id="t-1")
    assert g is not None and g.objective == "修好 CI" and g.status == goals.GOAL_ACTIVE
    assert started == [], "运行中不得走 start_turn"
    kick = reg.pushed[0][1]
    assert kick.startswith("[目标续跑 1/5]"), "create 应产续跑 kick（max_turns=5 来自配置桩）"


def test_gui_goal_edit_idle_still_start_turn(qapp, monkeypatch, goal_store):
    """AC④：空闲 /goal edit → 仍走 start_turn 立即开跑（旧行为不回归、不走 registry）。"""
    win, p, rt = _gui_win(qapp)
    _gui_hermetic(monkeypatch, rt)
    reg = _RecordingRegistry()
    rt.registry = reg
    monkeypatch.setattr(p.gate, "is_running", lambda tid: False)
    started: list = []
    monkeypatch.setattr(p, "start_turn", lambda tid, kick, **kw: started.append((tid, kick)) or "started")
    goals.goal_set(thread_id="t-1", objective="原目标", max_turns=5)
    win._execute_slash("/goal edit 新目标B", "t-1")
    assert wait_until(lambda: started, 5.0), "空闲 edit 应仍走 start_turn"
    assert not reg.pushed, "空闲不得走 registry"
    assert "[目标变更]" in started[0][1]


# ---------- AC① TUI 真 app：运行中 pause 状态即时 + 断链 ----------


class _BlockingAgent(FakeAgent):
    """模拟长工具调用：stream_events 阻塞在 release 直到测试放行（回合无法自行结束）。"""

    def __init__(self, release: threading.Event):
        super().__init__(reply="完成")
        self.release = release
        self.entered = threading.Event()
        self.recorded_inputs: list = []

    def stream_events(self, *args, **kwargs):
        self.recorded_inputs.append(args[0])
        self.entered.set()
        assert self.release.wait(10.0), "测试未及时放行长工具调用"
        return _FakeStream(self._reply)


@pytest.mark.asyncio
async def test_tui_goal_pause_mid_turn_immediate_chain_broken(monkeypatch, goal_store):
    """AC①：运行中 /goal pause → 状态行当场翻 paused（长工具调用未返回）；收尾后续跑链断。"""
    import asyncio

    from textual.widgets import RichLog

    from src.tui import JarvisApp

    tid = "default"
    goals.goal_set(thread_id=tid, objective="修好 CI", max_turns=5)
    release = threading.Event()
    agent = _BlockingAgent(release)
    app = JarvisApp(None, agent, {"default": "ask", "tools": {}}, thread_id=tid)
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "原始任务")
        # 等回合真正进入流（长工具调用进行中）
        deadline = time.monotonic() + 10.0
        while not agent.entered.is_set() and time.monotonic() < deadline:
            await pilot.pause()
            await asyncio.sleep(0.05)
        assert agent.entered.is_set(), "回合未进入流"
        # 回合运行中提交 /goal pause → 立即执行（命令 worker 独立于回合 worker）
        await _type_and_enter(pilot, "/goal pause")
        log = app.query_one("#messages", RichLog)
        paused_seen = False
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if "已暂停" in "".join(ln.text for ln in log.lines):
                paused_seen = True
                break
            await pilot.pause()
            await asyncio.sleep(0.05)
        assert paused_seen, "/goal pause 状态行未即时更新"
        # 时序断言：长工具调用尚未返回时状态已 paused（回合未被强行打断）
        assert not release.is_set()
        assert goals.goal_status(thread_id=tid).status == goals.GOAL_PAUSED
        # 放行长工具调用 → 回合收尾 → after_turn 读到 paused → 续跑链断
        release.set()
        deadline = time.monotonic() + 10.0
        while app._turn_gate.is_running(tid) and time.monotonic() < deadline:
            await pilot.pause()
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.5)
        # 模型层不得收到任何 goal kick（续跑链已断）
        assert agent.recorded_inputs, "原始轮应到达模型层"
        assert all("[目标续跑" not in _kick_text(i) for i in agent.recorded_inputs), \
            "paused 必须断开续跑链（不得出现 [目标续跑]）"


# ---------- AC② TUI 真 app：运行中 edit kick 经插队缓存恰一次 ----------


@pytest.mark.asyncio
async def test_tui_goal_edit_mid_turn_kick_queued_once(monkeypatch, goal_store):
    """AC②：运行中 /goal edit → 状态即时写盘 + kick 经插队缓存（queue.push）恰一次、
    不走 _goal_kick（不重复启动）；门释放后 kick 重投、恰一次到达模型层。"""
    import asyncio

    from src.tui import JarvisApp

    tid = "default"
    goals.goal_set(thread_id=tid, objective="原目标", max_turns=5)
    agent = _RecordingAgent(reply="好")
    app = JarvisApp(None, agent, {"default": "ask", "tools": {}}, thread_id=tid)

    pushed: list[tuple[str, str]] = []
    real_push = app._queue.push
    monkeypatch.setattr(app._queue, "push", lambda t, m: (pushed.append((t, m)), real_push(t, m))[1])
    kick_calls: list = []
    monkeypatch.setattr(app, "_goal_kick", lambda k: kick_calls.append(k))

    async with app.run_test() as pilot:
        # 持门模拟回合运行中（即时族命令不入门，照常分发）
        app._turn_gate.try_start(tid, "占位")
        await _type_and_enter(pilot, "/goal edit 新目标B")
        # 状态即时写盘 + kick 入插队缓存
        deadline = time.monotonic() + 10.0
        while not any("[目标变更]" in m for _, m in pushed) and time.monotonic() < deadline:
            await pilot.pause()
            await asyncio.sleep(0.05)
        assert any("[目标变更]" in m for _, m in pushed), "kick 应推入插队缓存"
        assert kick_calls == [], "运行中不得走 _goal_kick（避免重复启动回合）"
        g = goals.goal_status(thread_id=tid)
        assert g.objective == "新目标B" and g.status == goals.GOAL_ACTIVE and g.goal_id == 2
        assert app._turn_gate.is_running(tid), "命令不得动回合门"
        # 门释放 → 插队缓存队首重投 → kick 恰一次到达模型层
        app._release_turn_gate(tid)
        deadline = time.monotonic() + 10.0
        while (
            not any("[目标变更]" in _kick_text(i) for i in agent.recorded_inputs)
            and time.monotonic() < deadline
        ):
            await pilot.pause()
            await asyncio.sleep(0.05)
        kick_turns = [i for i in agent.recorded_inputs if "[目标变更]" in _kick_text(i)]
        assert len(kick_turns) == 1, "kick 应恰一次到达模型层（不重复）"