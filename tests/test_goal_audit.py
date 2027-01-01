"""tests/test_goal_audit.py — #402 完成审计独立化：审计模块纯函数与 runner 派发 seam 单测。

无真模型 / 无真子代理派发：runner 用 fake wrapper（记录 invoke 输入、返回脚本化消息）。
"""
import re
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from src.goal_audit import (
    AUDIT_CONCLUSION_ERROR,
    AUDIT_CONCLUSION_MANUAL,
    AUDIT_PASS_CONCLUSIONS,
    GoalAuditRequest,
    audit_thread_key,
    build_audit_prompt,
    build_verify_audit_runner,
    current_head_sha,
    final_message_text,
    parse_audit_conclusion,
)

_SHA = "abc1234def5678"


def _req(**overrides):
    base = dict(
        thread_id="t1",
        goal_id=3,
        objective="修完三处 bug",
        audit_evidence="pytest 全绿",
        requested_at="2027-01-01T00:00:00+00:00",
    )
    base.update(overrides)
    return GoalAuditRequest(**base)


class _FakeWrapper:
    """SubAgentHitlWrapper 替身：记录 invoke 输入并返回脚本化结果。"""

    def __init__(self, result):
        self.result = result
        self.calls = []

    def invoke(self, input, config):
        self.calls.append((input, config))
        return self.result


# --- 审计专属子线程键 -------------------------------------------------------


def test_audit_thread_key_isolated_from_task_tool():
    assert audit_thread_key(_req()) == "t1:audit:3"
    # 与 task 工具的 {tid}:sub:verify 隔离——完成审计与任务派发并发不串台账
    assert audit_thread_key(_req()) != "t1:sub:verify"


# --- 结论解析（单源 = VERIFY_CONCLUSION_RE，最后匹配胜出）--------------------


def test_parse_conclusion_last_match_wins():
    text = "先看旧结论：\n结论：FAIL @ " + _SHA + "\n重跑后：\n结论：PASS @ " + _SHA
    assert parse_audit_conclusion(text) == ("PASS", _SHA)


def test_parse_conclusion_pass_with_notes():
    assert parse_audit_conclusion("结论：PASS+NOTES @ " + _SHA) == ("PASS+NOTES", _SHA)


def test_parse_conclusion_none_when_absent():
    assert parse_audit_conclusion("没有结论行") is None
    assert parse_audit_conclusion("") is None
    assert parse_audit_conclusion(None) is None


def test_audit_prompt_template_does_not_false_parse():
    """prompt 里的结论模板回显（尖括号/竖线包裹）不得被误解析成真结论。"""
    prompt = build_audit_prompt(_req(), _SHA)
    assert parse_audit_conclusion(prompt) is None


def test_build_audit_prompt_contains_contract():
    prompt = build_audit_prompt(_req(), _SHA)
    assert "修完三处 bug" in prompt  # objective 逐条核对
    assert "pytest 全绿" in prompt  # 证据必须实跑复现
    assert _SHA in prompt  # 结论绑定 head SHA
    assert "结论：" in prompt  # 结论格式模板
    assert "逐条" in prompt


def test_build_audit_prompt_git_fallback_note():
    prompt = build_audit_prompt(_req(), "0000000")
    assert "git 不可用" in prompt  # 占位 SHA 时向 verify 说明语义


# --- head SHA best-effort ---------------------------------------------------


def test_current_head_sha_in_repo():
    root = Path(__file__).resolve().parent.parent
    assert re.fullmatch(r"[0-9a-fA-F]{7,40}", current_head_sha(root))


# --- 子代理返回消息文本提取 --------------------------------------------------


def test_final_message_text_last_non_empty_ai():
    msgs = [
        AIMessage(content=""),
        AIMessage(content="中间报告"),
        AIMessage(content="最终报告\n结论：PASS @ " + _SHA),
    ]
    assert final_message_text(msgs).startswith("最终报告")


def test_final_message_text_content_parts_list():
    msgs = [AIMessage(content=[{"type": "text", "text": "部分"}, {"type": "text", "text": "文本"}])]
    assert final_message_text(msgs) == "部分文本"


def test_final_message_text_ignores_non_ai_and_empty():
    assert final_message_text([HumanMessage(content="用户")]) == ""
    assert final_message_text([]) == ""
    assert final_message_text(None) == ""


# --- runner 派发 seam（fake wrapper，无真派发）-------------------------------


def test_runner_dispatches_verify_and_parses():
    wrapper = _FakeWrapper({"messages": [AIMessage(content="核对完毕\n结论：PASS @ " + _SHA)]})
    runner = build_verify_audit_runner(lambda: wrapper, project_root=".")
    res = runner(_req())
    assert res.conclusion == "PASS"
    assert _SHA in res.raw
    # 派发契约：单条 HumanMessage prompt + 审计专属子线程键
    assert len(wrapper.calls) == 1
    inp, cfg = wrapper.calls[0]
    assert len(inp["messages"]) == 1
    assert "修完三处 bug" in inp["messages"][0].content
    assert cfg["configurable"]["thread_id"] == "t1:audit:3"


def test_runner_unparseable_conclusion_is_error():
    wrapper = _FakeWrapper({"messages": [AIMessage(content="我觉得差不多行了")]})
    runner = build_verify_audit_runner(lambda: wrapper, ".")
    res = runner(_req())
    assert res.conclusion == AUDIT_CONCLUSION_ERROR
    assert "格式" in res.details


def test_runner_missing_wrapper_raises():
    runner = build_verify_audit_runner(lambda: None, ".")
    with pytest.raises(RuntimeError):
        runner(_req())


# --- 常量契约 ---------------------------------------------------------------


def test_constants():
    assert AUDIT_PASS_CONCLUSIONS == ("PASS", "PASS+NOTES")
    assert AUDIT_CONCLUSION_MANUAL == "人工确认"