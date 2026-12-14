"""#168 bug 修复测试：goal 定时任务 tick 后保留 checkpoint 线程 + 产物唯一化。

bug 现象：成功 tick 后 _cleanup_thread 无条件删除 sched-{task_id} 线程 →
下个 tick run-continue 从空会话起步（失忆）；同日产物文件 {task_id}-{YMD}.md
被覆盖且未指向模型 → 重做已完成工作，goal 空转至 budget_limited。

验收（#168）：
- 主修：goal 任务 goal 非终态（active/paused/blocked）→ 成功/pending 路径
  保留线程；无 goal / complete / budget_limited → 照旧清理；失败路径不变
  （从不清理）。
- 加固：tick 产物名秒级精度（唯一，同日多 tick 不互相覆盖）；
  run-continue / 预算收尾轮 prompt 携带上一 tick 产物指针（先读再续做）。

纪律：全部自建目录（复用 test_sched_goals 的 _new_base/_new_home，不用
tmp_path / tempfile.mkdtemp——本机 pytest 基 temp 目录 WinError 5 中毒）。
"""
from datetime import datetime
from types import SimpleNamespace

from src import goals, sched_autonomy, sched_goals, scheduler
from tests.conftest import make_fake_config
from tests.test_sched_goals import TASK, TASK2, TID, RecAgent, _new_base, _new_home

# ---------------------------------------------------------------- 时钟替身


class _TickClock:
    """scheduler.datetime 替身：固定 2026-12-14 08:30，now() 每次秒 +1。

    两次 _run_task 得到两个不同秒 → 产物名不撞（验证唯一化）；
    fromisoformat 保持委托真 datetime（parse_at 路径完好）。
    """

    _n = 0

    def __init__(self):
        _TickClock._n = 0

    def now(self, tz=None):  # noqa: ANN001
        _TickClock._n += 1
        return datetime(2026, 12, 14, 8, 30, _TickClock._n)

    @staticmethod
    def fromisoformat(text):
        return datetime.fromisoformat(text)


class _FixedClock:
    """scheduler.datetime 替身：now() 恒返回固定时刻（验证秒级精度文件名）。"""

    def __init__(self, moment: datetime):
        self._m = moment

    def now(self, tz=None):  # noqa: ANN001
        return self._m

    @staticmethod
    def fromisoformat(text):
        return datetime.fromisoformat(text)


class _DeletedCP:
    """记录 delete_thread 调用的 checkpointer 替身。"""

    def __init__(self):
        self.deleted: list = []

    def delete_thread(self, thread_id):
        self.deleted.append(thread_id)


class PendingAgent:
    """invoke 返回 HITL 中断（无人可问）+ permission_state dict → proxy 档 pending 路径。

    after 回调模拟模型侧在 invoke 期间写 goals.json（complete 等）。"""

    def __init__(self, checkpointer=None, after=None):
        self.checkpointer = checkpointer
        self.permission_state = {}
        self.calls = 0
        self.after = after

    def invoke(self, payload, config=None):  # noqa: ANN001, A002
        self.calls += 1
        if self.after is not None:
            self.after()
        item = SimpleNamespace(value={"action_requests": [{"name": "execute"}]})
        return {"__interrupt__": (item,), "messages": []}


def _seed_active_continue(p, tid=TID, task=TASK, used=1):
    """预置 active 目标（turns_used=used < goal_max_turns）→ 下一 tick = run-continue。"""
    goals.goal_set(p, tid, objective=task["goal"], max_turns=task["goal_max_turns"])
    for _ in range(used):
        goals.goal_note_turn(p, tid)


# ==================== 一、主修：should_retain_thread 判定表 ====================


def test_should_retain_thread_table():
    """无记录/终态 → False；active/paused/blocked → True（存储异常保守 True）。"""
    base = _new_base()
    p = base / "goals.json"
    assert sched_goals.should_retain_thread("g-none", p) is False
    goals.goal_set(p, "sched-g-a", objective="x", max_turns=4)
    assert sched_goals.should_retain_thread("g-a", p) is True
    goals.goal_set(p, "sched-g-p", objective="x", max_turns=4)
    goals.goal_pause(p, "sched-g-p")
    assert sched_goals.should_retain_thread("g-p", p) is True
    goals.goal_set(p, "sched-g-b", objective="x", max_turns=4)
    goals.goal_block(p, "sched-g-b", reason="r")
    assert sched_goals.should_retain_thread("g-b", p) is True
    goals.goal_set(p, "sched-g-c", objective="x", max_turns=4)
    goals.goal_complete(p, "sched-g-c", audit_evidence="ev")
    assert sched_goals.should_retain_thread("g-c", p) is False
    goals.goal_set(p, "sched-g-x", objective="x", max_turns=4)
    goals.goal_mark_budget_exhausted(p, "sched-g-x")
    assert sched_goals.should_retain_thread("g-x", p) is False


# ==================== 二、主修：kernel 线程保留 / 清理接线 ====================


def test_kernel_goal_task_retains_thread_after_tick(monkeypatch):
    """goal 任务成功 tick 后 goal 仍 active（1/2）→ 保留 checkpoint 线程。"""
    base = _new_base()
    home = _new_home()
    monkeypatch.setenv("JARVIS_HOME", str(home))
    cfg = make_fake_config(base)
    cp = _DeletedCP()
    agent = RecAgent()
    agent.checkpointer = cp
    done: list = []
    scheduler._run_task(agent, cfg, TASK2, on_done=lambda *a: done.append(a))
    assert agent.calls == 1
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "t-goal")
    assert len(rows) == 1 and rows[0]["status"] == "ok"
    assert rows[0]["goal"] == "active 1/2"
    assert cp.deleted == []  # goal active → 线程不删（下 tick run-continue 依赖它）
    assert len(done) == 1 and done[0][1] is True


def test_kernel_goal_complete_during_tick_cleans_thread(monkeypatch):
    """轮内 goal_complete（模型侧写回）→ complete 终态 → 照旧清理线程。"""
    base = _new_base()
    home = _new_home()
    monkeypatch.setenv("JARVIS_HOME", str(home))
    cfg = make_fake_config(base)
    gp = home / "goals.json"
    cp = _DeletedCP()

    def complete() -> None:
        goals.goal_complete(gp, TID, audit_evidence="pytest green")

    agent = RecAgent(blocker=complete)
    agent.checkpointer = cp
    done: list = []
    scheduler._run_task(agent, cfg, TASK2, on_done=lambda *a: done.append(a))
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "t-goal")
    assert len(rows) == 1 and rows[0]["status"] == "ok"
    # 成功路径 gfin 携带 artifact_path → goal 字段尾缀 artifact=（既有 goal_field_text 契约）
    assert rows[0]["goal"].startswith("complete 1/2 evidence=pytest green artifact=")
    assert cp.deleted == [TID]
    assert len(done) == 1 and done[0][1] is True


def test_kernel_no_goal_task_cleans_thread_as_before(monkeypatch):
    """不变式：无 goal 任务保持原清理语义（与 test_scheduler 同契约，kernel 侧再钉死）。"""
    base = _new_base()
    home = _new_home()
    monkeypatch.setenv("JARVIS_HOME", str(home))
    cfg = make_fake_config(base)
    task = dict(TASK)
    task.pop("goal")
    task.pop("goal_max_turns")
    cp = _DeletedCP()
    agent = RecAgent()
    agent.checkpointer = cp
    scheduler._run_task(agent, cfg, task)
    assert cp.deleted == [f"sched-{task['id']}"]


def test_kernel_pending_goal_retains_thread(monkeypatch):
    """proxy 档 tick 落 pending + goal 仍 active → 保留线程（pending 路径同门控）。"""
    base = _new_base()
    home = _new_home()
    monkeypatch.setenv("JARVIS_HOME", str(home))
    cfg = make_fake_config(base)
    _seed_active_continue(home / "goals.json")
    cp = _DeletedCP()
    agent = PendingAgent(checkpointer=cp)
    done: list = []
    scheduler._run_task(agent, cfg, TASK, on_done=lambda *a: done.append(a))
    assert agent.calls == 1
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "t-goal")
    assert len(rows) == 1 and rows[0]["status"] == "pending"
    assert cp.deleted == []  # goal active（run-continue 待续）→ 线程不删
    assert len(done) == 1 and done[0][1] is False and done[0][3] == "pending"
    assert list((cfg.vault_path / "Inbox").glob("t-goal-*.pending.md"))


def test_kernel_pending_goal_complete_during_tick_cleans_thread(monkeypatch):
    """pending 终态侧：轮内 goal_complete → 终态 → 照旧清理。"""
    base = _new_base()
    home = _new_home()
    monkeypatch.setenv("JARVIS_HOME", str(home))
    cfg = make_fake_config(base)
    gp = home / "goals.json"
    _seed_active_continue(gp)
    cp = _DeletedCP()

    def complete() -> None:
        goals.goal_complete(gp, TID, audit_evidence="ev")

    agent = PendingAgent(checkpointer=cp, after=complete)
    scheduler._run_task(agent, cfg, TASK)
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "t-goal")
    assert len(rows) == 1 and rows[0]["status"] == "pending"
    # prepare（run-continue）先消费第 2 回合（1/4 → 2/4），complete 落在 2/4 上
    assert rows[0]["goal"] == "complete 2/4 evidence=ev"
    assert cp.deleted == [TID]


# ==================== 三、加固：产物唯一化 + 续跑指针 ====================


def test_kernel_continue_tick_cites_previous_artifact(monkeypatch):
    """产物名秒级唯一（两 tick 不互相覆盖）；run-continue 轮 prompt 携带
    【上一 tick 产物】指针（先读再续做，不重做已完成工作）。"""
    base = _new_base()
    home = _new_home()
    monkeypatch.setenv("JARVIS_HOME", str(home))
    cfg = make_fake_config(base)
    monkeypatch.setattr(scheduler, "datetime", _TickClock())
    agent = RecAgent()
    done: list = []
    scheduler._run_task(agent, cfg, TASK, on_done=lambda *a: done.append(a))
    scheduler._run_task(agent, cfg, TASK, on_done=lambda *a: done.append(a))
    assert agent.calls == 2
    arts = sorted(p.name for p in (cfg.vault_path / "Inbox").iterdir())
    assert arts == ["t-goal-2026-12-14-083001.md", "t-goal-2026-12-14-083002.md"]
    assert "上一 tick 产物" not in agent.prompts[0]  # 首跑无前产可指
    assert "【上一 tick 产物】" in agent.prompts[1]
    assert "t-goal-2026-12-14-083001.md" in agent.prompts[1]


def test_tick_artifact_stamp_second_precision(monkeypatch):
    """产物文件名秒级精度（唯一，同日不覆盖）——无 goal 任务同享新命名。"""
    base = _new_base()
    cfg = make_fake_config(base)
    monkeypatch.setattr(scheduler, "datetime", _FixedClock(datetime(2026, 12, 14, 8, 30, 45)))
    task = {"id": "t1", "task": "调研 X", "save_path": "vault:Inbox/"}
    scheduler._run_task(RecAgent(), cfg, task)
    assert [p.name for p in (cfg.vault_path / "Inbox").iterdir()] == [
        "t1-2026-12-14-083045.md"
    ]
