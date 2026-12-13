"""#149 工单 06（#155 子任务）测试：空闲门控 sched_idle 忙碌跟踪 + idle_gate_wait。

Seams：
- src.sched_idle.BusyTracker：线程×回合嵌套计数（begin×2/end×1 仍忙；未知 tid
  end_turn 幂等不崩；多 tid 互不干扰；初始 interactive_busy False）
- 模块级转发 begin_turn / end_turn / interactive_busy（_reset_default 清场）
- src.streaming.run_agent_turn 薄封装：执行中 busy True，正常返回 / 抛异常后 False
- scheduler.idle_gate_wait 四态（poll_s / max_wait_s / sleep 全注入）：
  恒忙 poll=5/max=100 → 恰 19 次 sleep 后 False；[True,True,False] → 恰 2 次 True；
  is_busy 抛异常 → fail-open 立即 True 0 次；立即空闲 → True 0 次

纪律：纯内存无文件系统（不用 tmp_path——本机 pytest 基 temp 目录 WinError 5
中毒，见 AGENTS.md 已知问题）。
"""
import pytest

from src import sched_idle, scheduler, streaming


@pytest.fixture(autouse=True)
def _clean_tracker():
    sched_idle._reset_default()
    yield
    sched_idle._reset_default()


# ---------------------------------------------------------------- BusyTracker


def test_nested_counting():
    t = sched_idle.BusyTracker()
    assert t.interactive_busy() is False
    t.begin_turn("a")
    t.begin_turn("a")
    t.end_turn("a")
    assert t.interactive_busy() is True  # 嵌套：还剩 1 层
    t.end_turn("a")
    assert t.interactive_busy() is False


def test_multiple_tids_independent():
    t = sched_idle.BusyTracker()
    t.begin_turn("b")
    t.end_turn("a")  # 未知 tid 幂等不崩
    assert t.interactive_busy() is True  # b 仍忙
    t.end_turn("b")
    assert t.interactive_busy() is False


def test_module_forwarding():
    assert sched_idle.interactive_busy() is False
    sched_idle.begin_turn("leak")
    assert sched_idle.interactive_busy() is True
    sched_idle.end_turn("leak")
    assert sched_idle.interactive_busy() is False


# ---------------------------------------------------------------- streaming 薄封装


def test_run_agent_turn_marks_busy_during_and_after():
    def _fake_impl(agent, thread_id, user_input=None, **kwargs):
        assert sched_idle.interactive_busy() is True
        return "done"

    monkeypatched = pytest.MonkeyPatch()
    monkeypatched.setattr(streaming, "_run_agent_turn_impl", _fake_impl)
    try:
        assert streaming.run_agent_turn(object(), "t1") == "done"
        assert sched_idle.interactive_busy() is False
    finally:
        monkeypatched.undo()


def test_run_agent_turn_marks_cleared_on_exception():
    def _boom_impl(agent, thread_id, user_input=None, **kwargs):
        assert sched_idle.interactive_busy() is True
        raise RuntimeError("回合内故障")

    monkeypatched = pytest.MonkeyPatch()
    monkeypatched.setattr(streaming, "_run_agent_turn_impl", _boom_impl)
    try:
        with pytest.raises(RuntimeError, match="回合内故障"):
            streaming.run_agent_turn(object(), "t1")
        assert sched_idle.interactive_busy() is False
    finally:
        monkeypatched.undo()


# ---------------------------------------------------------------- idle_gate_wait


def test_gate_wait_always_busy_times_out():
    sleeps: list = []
    ok = scheduler.idle_gate_wait(
        lambda: True, poll_s=5, max_wait_s=100, sleep=sleeps.append
    )
    assert ok is False
    assert len(sleeps) == 19  # waited+poll>=max 先判：5×19=95 后第 20 轮判满


def test_gate_wait_releases_on_third_poll():
    seq = [True, True, False]
    sleeps: list = []

    def _busy():
        return seq.pop(0)

    ok = scheduler.idle_gate_wait(_busy, poll_s=5, max_wait_s=100, sleep=sleeps.append)
    assert ok is True
    assert len(sleeps) == 2


def test_gate_wait_fail_open_on_exception():
    def _broken():
        raise ValueError("门自身坏了")

    sleeps: list = []
    ok = scheduler.idle_gate_wait(_broken, poll_s=5, max_wait_s=100, sleep=sleeps.append)
    assert ok is True  # fail-open：门坏 = 当空闲
    assert sleeps == []


def test_gate_wait_immediately_idle():
    sleeps: list = []
    ok = scheduler.idle_gate_wait(lambda: False, poll_s=5, max_wait_s=100, sleep=sleeps.append)
    assert ok is True
    assert sleeps == []