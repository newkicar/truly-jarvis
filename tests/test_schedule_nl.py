"""自然语言 -> 定时任务 JSON（工单 10）：投影 7 键 / 缺省补齐 / 失败路径 / 预览文案。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from src.schedule_nl import (
    ScheduleNLInvalid,
    ScheduleNLUnavailable,
    parse_schedule_text,
    preview_text,
)


def _agent_with_content(content):
    model = SimpleNamespace(invoke=lambda msgs: SimpleNamespace(content=content))
    return SimpleNamespace(_jarvis_model=model)


def test_parse_all_seven_keys():
    content = json.dumps(
        {
            "id": "demo-task",
            "task": "调研 X",
            "cron": "0 9 * * *",
            "save_path": "vault:Inbox",
            "enabled": False,
            "requirements": "输出中文",
            "autonomy": "proxy",
        }
    )
    data = parse_schedule_text(_agent_with_content(content), "每天 9 点调研")
    assert data == {
        "id": "demo-task",
        "task": "调研 X",
        "cron": "0 9 * * *",
        "save_path": "vault:Inbox",
        "enabled": False,
        "requirements": "输出中文",
        "autonomy": "proxy",
    }
    assert len(data) == 7


def test_parse_minimal_keys_defaults():
    content = json.dumps({"id": "x", "task": "t", "cron": "0 9 * * *", "foo": 1})
    data = parse_schedule_text(_agent_with_content(content), "t")
    assert set(data) == {"id", "task", "cron", "save_path", "enabled"}
    assert data["save_path"] == "vault:Inbox"
    assert data["enabled"] is True
    assert "foo" not in data


def test_no_model_unavailable():
    with pytest.raises(ScheduleNLUnavailable) as excinfo:
        parse_schedule_text(SimpleNamespace(), "每天 9 点")
    assert "模型不可用" in str(excinfo.value)


def test_invoke_error_unavailable():
    def _boom(msgs):
        raise RuntimeError("boom")

    agent = SimpleNamespace(_jarvis_model=SimpleNamespace(invoke=_boom))
    with pytest.raises(ScheduleNLUnavailable) as excinfo:
        parse_schedule_text(agent, "每天 9 点")
    assert "boom" in str(excinfo.value)


def test_non_json_content_invalid():
    with pytest.raises(ScheduleNLInvalid):
        parse_schedule_text(_agent_with_content("hello"), "每天 9 点")


def test_bad_cron_invalid():
    content = json.dumps({"id": "x", "task": "t", "cron": "99 99 * * *"})
    with pytest.raises(ScheduleNLInvalid):
        parse_schedule_text(_agent_with_content(content), "t")


def test_preview_text():
    data = parse_schedule_text(
        _agent_with_content(json.dumps({"id": "x", "task": "t", "cron": "0 9 * * *"})),
        "t",
    )
    text = preview_text(data)
    assert "执行时间" in text
    assert "每天 09:00" in text
    assert "保存路径" in text
    assert "启用状态" in text