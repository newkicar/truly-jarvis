"""toast 三态通知（工单 10）：_notify_on_done 降级 / 三态标题 / 邮件状态行 / 面板签名。"""
from __future__ import annotations

import inspect

import pytest

from src import scheduler
from src.gui.notify_policy import STATUS_ZH, TaskDoneEvent, email_content

TASK = {"id": "t1"}


def test_notify_on_done_three_arg_receiver():
    calls = []

    def recv(task, ok, detail):
        calls.append((task, ok, detail))

    scheduler._notify_on_done(recv, TASK, True, "d")
    assert calls == [(TASK, True, "d")]


def test_notify_on_done_four_arg_receiver():
    calls = []

    def recv(task, ok, detail, status=""):
        calls.append((task, ok, detail, status))

    scheduler._notify_on_done(recv, TASK, True, "d", "pending")
    assert calls == [(TASK, True, "d", "pending")]


def test_notify_on_done_vararg_receiver():
    calls = []

    def recv(*args):
        calls.append(args)

    scheduler._notify_on_done(recv, TASK, False, "d", "skipped")
    assert len(calls[0]) == 4
    assert calls[0][3] == "skipped"


def test_notify_on_done_none_noop():
    scheduler._notify_on_done(None, TASK, True, "d", "ok")  # 不抛即可


def test_notify_on_done_receiver_exception_swallowed():
    def recv(task, ok, detail):
        raise RuntimeError("boom")

    scheduler._notify_on_done(recv, TASK, True, "d")  # 通知失败不影响任务结果


def test_task_done_event_title_pending():
    ev = TaskDoneEvent(kind="scheduled", thread_id="sched-x", ok=False, status="pending")
    assert ev.title == "定时任务 x 等待审批（pending）"


def test_task_done_event_title_skipped():
    ev = TaskDoneEvent(kind="scheduled", thread_id="sched-x", ok=False, status="skipped")
    assert ev.title == "定时任务 x 已跳过"


def test_task_done_event_title_legacy():
    ev = TaskDoneEvent(kind="scheduled", thread_id="sched-x", ok=True)
    assert ev.title == "定时任务 x 完成"
    ev2 = TaskDoneEvent(kind="scheduled", thread_id="sched-x", ok=False)
    assert ev2.title == "定时任务 x 失败"


def test_email_content_status_line():
    ev = TaskDoneEvent(kind="scheduled", thread_id="sched-x", ok=False, status="pending")
    assert "状态：等待审批" in email_content(ev)
    ev2 = TaskDoneEvent(kind="scheduled", thread_id="sched-x", ok=True)
    assert "状态：成功" in email_content(ev2)
    assert STATUS_ZH["skipped"] == "已跳过"


def test_scheduler_panel_on_task_done_has_status_param():
    pytest.importorskip("PySide6")
    from src.gui.scheduler_panel import SchedulerPanel

    params = inspect.signature(SchedulerPanel._on_task_done).parameters
    assert "status" in params