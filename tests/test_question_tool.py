"""#356 question 工具测试：入参校验 / 固定回喂格式 / handler 契约 / 非交互回落 / 装配契约。

纯逻辑 + 工具工厂（本文件）与 TUI 呈现层（tests/test_tui_question.py：
QuestionModal 按键、worker 桥、退出唤醒）分置两文件；全部走 fake handler，
不触真实 LLM、不触网。
"""

import os
import threading
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import question_tool
from src.question_tool import (
    CANCELLED_RESULT,
    FREE_TEXT_LABEL,
    NONINTERACTIVE_RESULT,
    QuestionOutcome,
    build_question_tool,
    format_answers,
    validate_questions,
)


@pytest.fixture(autouse=True)
def _clean_handler():
    """handler 注册表是进程级全局——每测试前后清空，防跨测试/跨文件泄漏。"""
    question_tool.clear_handler()
    yield
    question_tool.clear_handler()


def _q(text: str = "选哪个数据库？", options: list | None = None, multiple: bool = False) -> dict:
    return {
        "question": text,
        "options": options or [{"label": "SQLite"}, {"label": "PostgreSQL（推荐）"}],
        "multiple": multiple,
    }


def _scratch_dir() -> Path:
    """自建 scratch 目录（测试纪律：禁用 tmp_path/mkdtemp，宿主 base temp 有 WinError-5 中毒史）。"""
    base = Path(".scratch") / f"q-tool-{uuid.uuid4().hex[:8]}"
    os.makedirs(base, exist_ok=True)
    return base


# ---------------------------------------------------------------------------
# 入参校验（AC：0 题 / 单题 1 选项 / 超 4 题 → 可行动错误）
# ---------------------------------------------------------------------------


def test_validate_zero_questions_actionable():
    err = validate_questions([])
    assert err is not None
    assert "不能为空" in err  # 可行动：告诉模型错在哪、怎么改


def test_validate_single_option_actionable():
    err = validate_questions([_q(options=[{"label": "只有一个"}])])
    assert err is not None
    assert "2" in err and "5" in err  # 给出 2–5 的合法区间


def test_validate_too_many_questions_actionable():
    err = validate_questions([_q(text=f"q{i}") for i in range(5)])
    assert err is not None
    assert "4" in err


def test_validate_too_many_options():
    err = validate_questions([_q(options=[{"label": f"o{i}"} for i in range(6)])])
    assert err is not None
    assert "2" in err and "5" in err


def test_validate_non_list_input():
    err = validate_questions("notalist")
    assert err is not None
    assert "数组" in err


def test_validate_malformed_inner_shapes():
    # 空题面 / 缺题面 / options 非数组 / 空 label / multiple 非布尔 / 题非对象
    assert validate_questions([_q(text="   ")]) is not None
    assert validate_questions([{"options": [{"label": "a"}, {"label": "b"}]}]) is not None
    assert validate_questions([{"question": "q", "options": "no"}]) is not None
    assert validate_questions([{"question": "q", "options": [{"label": ""}, {"label": "b"}]}]) is not None
    assert validate_questions([_q(multiple="yes")]) is not None
    assert validate_questions(["not a dict"]) is not None


def test_validate_legal_shapes_pass():
    assert validate_questions([_q()]) is None
    # description 可选 + multiple 可选 + 边界规模（4 题 / 2 选项 / 5 选项）全合法
    assert validate_questions([
        {"question": "q", "options": [{"label": "a", "description": "d"}, {"label": "b"}], "multiple": True}
    ]) is None
    assert validate_questions([_q(text=f"q{i}") for i in range(4)]) is None
    assert validate_questions([_q(options=[{"label": "a"}, {"label": "b", "description": "x"}])]) is None
    assert validate_questions([_q(options=[{"label": f"o{i}"} for i in range(5)])]) is None


# ---------------------------------------------------------------------------
# 固定回喂格式（AC 精确字符串）
# ---------------------------------------------------------------------------


def test_format_single_select_exact_string():
    out = format_answers([_q(text="选哪个数据库？")], ["PostgreSQL（推荐）"])
    assert out == '用户已回答： "选哪个数据库？"="PostgreSQL（推荐）"。请按答案继续。'


def test_format_multi_pairs_joined_with_semicolon():
    out = format_answers([_q(text="q1"), _q(text="q2")], ["A", "B、C"])
    assert out == '用户已回答： "q1"="A"；"q2"="B、C"。请按答案继续。'


def test_format_free_text_verbatim():
    raw = "  用自己的 [草稿] v2  "
    out = format_answers([_q()], [raw])
    assert f'"{raw}"' in out  # 原样带回：不改写、不转义、不 strip


# ---------------------------------------------------------------------------
# handler 契约（单选 / 多选 / 自由文本 / 取消 / 非交互 / 异常）
# ---------------------------------------------------------------------------


def test_tool_single_select_feedback_contains_question_and_label():
    question_tool.set_handler(lambda qs: QuestionOutcome(answers=["选项B"]))
    out = build_question_tool().invoke(
        {"questions": [_q(text="选一个", options=[{"label": "选项A"}, {"label": "选项B"}])]}
    )
    # AC：工具结果含问题与所选 label，固定格式回喂（模型据此继续）
    assert out == '用户已回答： "选一个"="选项B"。请按答案继续。'


def test_tool_multi_select_answer_joined():
    # 多选「、」连接由 UI 层完成（QuestionModal._confirm_multi）；工具层按契约原样回喂
    question_tool.set_handler(lambda qs: QuestionOutcome(answers=["选项A、选项C"]))
    out = build_question_tool().invoke(
        {"questions": [_q(multiple=True, options=[{"label": "选项A"}, {"label": "选项B"}, {"label": "选项C"}])]}
    )
    assert '"选哪个数据库？"="选项A、选项C"' in out


def test_tool_free_text_answer_verbatim():
    question_tool.set_handler(lambda qs: QuestionOutcome(answers=["我自己的答案"]))
    out = build_question_tool().invoke({"questions": [_q()]})
    assert '"我自己的答案"' in out


def test_tool_cancelled_returns_result_not_raise():
    question_tool.set_handler(lambda qs: QuestionOutcome(cancelled=True))
    out = build_question_tool().invoke({"questions": [_q()]})
    assert out == CANCELLED_RESULT
    assert out == "用户取消了提问"


def test_tool_no_handler_noninteractive_no_hang():
    # AC：非交互模式调用不挂死——无 handler 时立即返回默认继续提示（worker 线程实证）
    results: list[str] = []

    def run() -> None:
        results.append(build_question_tool().invoke({"questions": [_q()]}))

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout=5)
    assert not t.is_alive()  # 挂死 → join 超时 → 红灯
    assert results == [NONINTERACTIVE_RESULT]
    assert results[0] == "当前为非交互模式，请按推荐项或最合理默认继续并说明假设"


def test_tool_handler_returns_none_noninteractive():
    # TUI 对 sched-* 定时任务线程 / 超时回落 None → 同非交互提示
    question_tool.set_handler(lambda qs: None)
    out = build_question_tool().invoke({"questions": [_q()]})
    assert out == NONINTERACTIVE_RESULT


def test_tool_handler_exception_becomes_text():
    def boom(qs):
        raise RuntimeError("bridge broken")

    question_tool.set_handler(boom)
    out = build_question_tool().invoke({"questions": [_q()]})
    assert "question 工具执行失败" in out
    assert "bridge broken" in out  # 异常转文本不 raise（goal_tools 同款纪律）


def test_tool_validation_errors_returned_not_raised():
    # AC 三例经工具入口同样返回可行动错误文本（非异常、非提示）
    t = build_question_tool()
    for bad in ([], [_q(options=[{"label": "只有一个"}])], [_q(text=f"q{i}") for i in range(5)]):
        out = t.invoke({"questions": bad})
        assert isinstance(out, str)
        assert "入参错误" in out


# ---------------------------------------------------------------------------
# 工具描述（何时用 / 何时不用 / 推荐项 / 自由文本——description-only，无硬拦截）
# ---------------------------------------------------------------------------


def test_tool_name_and_description_guidance():
    t = build_question_tool()
    assert t.name == question_tool.TOOL_NAME
    desc = t.description
    for kw in ("需求歧义", "方案取舍", "偏好确认"):  # 何时用
        assert kw in desc
    assert "不要问" in desc  # 何时不用：能自己查到的事实不要问
    assert "（推荐）" in desc  # 推荐项放第一并标注
    assert FREE_TEXT_LABEL in desc  # UI 自动追加自由文本项


# ---------------------------------------------------------------------------
# 装配契约（#356：主代理两模式都有；子代理 default_tools 滤出；profile 可 deny）
# ---------------------------------------------------------------------------


def test_question_tool_injected_in_both_modes():
    import src.agent as agent_mod
    from tests.conftest import make_fake_config

    cfg = make_fake_config(_scratch_dir())
    for mode in ("assistant", "coding"):
        names = {
            getattr(t, "name", "")
            for t in agent_mod._build_main_tools(cfg, [], {}, None, mode)
        }
        assert question_tool.TOOL_NAME in names, mode


def test_profile_deny_can_remove_question():
    import src.agent as agent_mod
    from tests.conftest import make_fake_config

    cfg = make_fake_config(_scratch_dir())
    spec = SimpleNamespace(tool_allow=None, tool_deny=["question"])
    names = {
        getattr(t, "name", "")
        for t in agent_mod._build_main_tools(cfg, [], {}, spec, "assistant")
    }
    assert question_tool.TOOL_NAME not in names  # profile 过滤仍在注入点之后生效


def test_subagent_default_tools_exclude_question(monkeypatch):
    """GP 泄漏修复：build_agent 传给 wrap_subagents_with_hitl 的 default_tools
    不含 question（GP spec 无 tools 键 → 继承 default_tools，subagent_hitl._build_inner）；
    主代理 tools 仍含。命名子代理（#287 显式白名单）不受影响。"""
    import src.agent as agent_mod
    from tests.conftest import make_fake_config, stub_subagent_capture
    from tests.test_agent import ToolCapableFake

    captured: dict = {}

    def spy_wrap(**kwargs):
        captured["default_tools"] = kwargs.get("default_tools")
        return []

    def spy_create(**kwargs):
        captured["tools"] = kwargs.get("tools")
        return SimpleNamespace()

    monkeypatch.setattr(agent_mod, "wrap_subagents_with_hitl", spy_wrap)
    monkeypatch.setattr(agent_mod, "create_deep_agent", spy_create)
    stub_subagent_capture(monkeypatch)
    monkeypatch.setenv("JARVIS_HOME", str(_scratch_dir() / "jh"))
    from src.permissions import build_permission_interrupts

    _, state = build_permission_interrupts(None, project_root=_scratch_dir() / "ws")
    cfg = make_fake_config(_scratch_dir() / "ws")
    agent_mod.build_agent(cfg, model=ToolCapableFake(reply="ok"), permission_state=state)
    main_names = {getattr(t, "name", "") for t in captured["tools"]}
    sub_names = {getattr(t, "name", "") for t in captured["default_tools"]}
    assert question_tool.TOOL_NAME in main_names  # 主代理有
    assert question_tool.TOOL_NAME not in sub_names  # 子代理面（含 GP）无


def test_config_mode_coding_still_injects_question():
    """coding 模式（jarvis.json mode=coding）同样注入——replace 造 coding 配置实证。"""
    import src.agent as agent_mod
    from tests.conftest import make_fake_config

    cfg = replace(make_fake_config(_scratch_dir()), mode="coding")
    assert cfg.mode == "coding"
    names = {
        getattr(t, "name", "")
        for t in agent_mod._build_main_tools(cfg, [], {}, None, cfg.mode)
    }
    assert question_tool.TOOL_NAME in names
