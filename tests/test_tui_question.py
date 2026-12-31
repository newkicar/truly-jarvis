"""#356 QuestionModal 按键交互 + JarvisApp 提问桥测试。

Modal 层：单选数字键 / 方向键+回车 / 自由文本原样 / 多选切换+确认 / 空确认拒绝 /
Esc 取消（含自由文本焦点态）。桥层：on_mount 注册 handler、worker 线程阻塞 →
modal 裁决 → 回喂（AC 端到端）、sched-* 回落、退出/Esc#2 唤醒、按线程定界。
全部脚本化按键，不触真实 LLM；测试纪律：Event/join 有界等待，不用 sleep 盲等。
"""

import threading

import pytest
from textual.app import App, ComposeResult
from textual.widgets import Input, Label, Static

from src import question_tool
from src.question_tool import QuestionOutcome
from src.tui import JarvisApp, QuestionModal, _QuestionSession
from tests.test_tui import FakeAgent

_Q1 = {
    "question": "选哪个数据库？",
    "options": [{"label": "SQLite", "description": "轻量文件型"}, {"label": "PostgreSQL（推荐）"}],
}
_Q2 = {
    "question": "部署方式？",
    "options": [{"label": "Docker"}, {"label": "裸机"}],
}
_MULTI = {
    "question": "启用哪些功能？",
    "options": [{"label": "功能A"}, {"label": "功能B"}, {"label": "功能C"}],
    "multiple": True,
}


class _ModalHost(App):
    """测试宿主：push QuestionModal 做按键断言（不起完整 JarvisApp）。"""

    def compose(self) -> ComposeResult:
        yield Static("host")


def _push(host: App, questions: list) -> dict:
    box: dict = {}
    host.push_screen(QuestionModal(questions), lambda r: box.setdefault("outcome", r))
    return box


def _text(w: Label) -> str:
    return str(w.render())


def _make_app() -> JarvisApp:
    return JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})


async def _wait_screen(pilot, app, predicate, tries: int = 50) -> bool:
    """有界等待：call_from_thread 送达 + modal 上屏（不靠 sleep 盲等）。"""
    for _ in range(tries):
        await pilot.pause()
        if predicate():
            return True
    return predicate()


@pytest.fixture(autouse=True)
def _clean_question_handler():
    """handler 注册表进程级全局——每测试前后清空（与 test_question_tool 同纪律）。"""
    question_tool.clear_handler()
    yield
    question_tool.clear_handler()


# ---------------------------------------------------------------------------
# Modal 层：单选 / 方向键 / 自由文本 / 多选 / Esc
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_progress_title_and_description_render():
    app = _ModalHost()
    async with app.run_test(size=(60, 20)) as pilot:
        _push(app, [_Q1, _Q2])
        await pilot.pause()
        modal = app.screen
        assert isinstance(modal, QuestionModal)
        assert _text(modal.query_one("#q_progress", Label)) == "问题 1/2"
        assert _text(modal.query_one("#q_title", Label)) == "选哪个数据库？"
        assert "轻量文件型" in _text(modal.query_one("#q_row_0", Label))  # description 随行展示
        # 未用行池隐藏（2 选项 + 自己输入 = 3 行可见，行 3+ display:none）
        assert modal.query_one("#q_row_3", Label).styles.display == "none"


@pytest.mark.asyncio
async def test_single_select_number_key_advances_and_finishes():
    app = _ModalHost()
    async with app.run_test(size=(60, 20)) as pilot:
        box = _push(app, [_Q1, _Q2])
        await pilot.pause()
        modal = app.screen
        await pilot.press("2")  # 数字键 = 单选当场作答
        await pilot.pause()
        assert _text(modal.query_one("#q_progress", Label)) == "问题 2/2"  # 进下一题
        await pilot.press("1")
        await pilot.pause()
        outcome = box.get("outcome")
        assert isinstance(outcome, QuestionOutcome)
        assert outcome.cancelled is False
        assert outcome.answers == ["PostgreSQL（推荐）", "Docker"]


@pytest.mark.asyncio
async def test_arrow_down_and_enter_answers():
    app = _ModalHost()
    async with app.run_test(size=(60, 20)) as pilot:
        box = _push(app, [_Q1])
        await pilot.pause()
        await pilot.press("down")  # 游标 → 选项2
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert box["outcome"].answers == ["PostgreSQL（推荐）"]


@pytest.mark.asyncio
async def test_free_text_verbatim_single_select():
    app = _ModalHost()
    async with app.run_test(size=(60, 20)) as pilot:
        box = _push(app, [_Q1])
        await pilot.pause()
        # 行：选项1 / 选项2 / 自己输入 → down×2 到「自己输入」，回车展开输入框
        await pilot.press("down", "down", "enter")
        await pilot.pause()
        modal = app.screen
        inp = modal.query_one("#q_input", Input)
        assert inp.styles.display == "block"
        raw = "  用自己的 [草稿] v2  "
        inp.value = raw
        await pilot.press("enter")
        await pilot.pause()
        assert box["outcome"].answers == [raw]  # 自由文本原样带回（不 strip）


@pytest.mark.asyncio
async def test_free_text_empty_submission_returns_to_rows():
    app = _ModalHost()
    async with app.run_test(size=(60, 20)) as pilot:
        box = _push(app, [_Q1])
        await pilot.pause()
        await pilot.press("down", "down", "enter")  # 自己输入 → 输入框
        await pilot.pause()
        modal = app.screen
        await pilot.press("enter")  # 空输入提交 → 不产生空答案，回行选择
        await pilot.pause()
        assert "outcome" not in box
        assert modal.query_one("#q_input", Input).styles.display == "none"


@pytest.mark.asyncio
async def test_multi_select_toggle_and_confirm():
    app = _ModalHost()
    async with app.run_test(size=(60, 20)) as pilot:
        box = _push(app, [_MULTI])
        await pilot.pause()
        modal = app.screen
        await pilot.press("1")  # 勾 A（游标→行0）
        await pilot.press("3")  # 勾 C（游标→行2）
        await pilot.pause()
        assert "[✓]" in _text(modal.query_one("#q_row_0", Label))
        assert "[✓]" in _text(modal.query_one("#q_row_2", Label))
        assert "确认" in _text(modal.query_one("#q_row_4", Label))  # 3 选项 + 自己输入 + 确认
        await pilot.press("down", "down")  # 游标 2 → 4（确认行）
        await pilot.press("enter")
        await pilot.pause()
        assert box["outcome"].answers == ["功能A、功能C"]  # 多选「、」连接


@pytest.mark.asyncio
async def test_multi_confirm_empty_rejected_stays_on_question():
    app = _ModalHost()
    async with app.run_test(size=(60, 20)) as pilot:
        box = _push(app, [_MULTI])
        await pilot.pause()
        modal = app.screen
        await pilot.press("down", "down", "down", "down")  # 游标 0 → 4（确认行）
        await pilot.pause()
        await pilot.press("enter")  # 空确认 → 拒绝（notify），不 dismiss
        await pilot.pause()
        assert "outcome" not in box
        assert app.screen is modal
        assert _text(modal.query_one("#q_progress", Label)) == "问题 1/1"


@pytest.mark.asyncio
async def test_multi_select_free_text_appended():
    app = _ModalHost()
    async with app.run_test(size=(60, 20)) as pilot:
        box = _push(app, [_MULTI])
        await pilot.pause()
        await pilot.press("1")  # 勾 A
        await pilot.press("down", "down", "down")  # 游标 0 → 3（自己输入）
        await pilot.press("enter")
        await pilot.pause()
        modal = app.screen
        modal.query_one("#q_input", Input).value = "额外项"
        await pilot.press("enter")  # 自由文本作为补充项入选择集
        await pilot.pause()
        await pilot.press("down")  # 游标 3 → 4（确认行）
        await pilot.press("enter")
        await pilot.pause()
        assert box["outcome"].answers == ["功能A、额外项"]


@pytest.mark.asyncio
async def test_escape_cancels_whole_set_midway():
    app = _ModalHost()
    async with app.run_test(size=(60, 20)) as pilot:
        box = _push(app, [_Q1, _Q2])
        await pilot.pause()
        await pilot.press("1")  # 先答第 1 题
        await pilot.pause()
        await pilot.press("escape")  # 第 2 题 Esc → 整组取消
        await pilot.pause()
        outcome = box["outcome"]
        assert outcome.cancelled is True
        assert outcome.answers == []


@pytest.mark.asyncio
async def test_escape_while_free_text_focused_cancels():
    app = _ModalHost()
    async with app.run_test(size=(60, 20)) as pilot:
        box = _push(app, [_Q1])
        await pilot.pause()
        await pilot.press("down", "down", "enter")  # 自己输入 → 输入框聚焦
        await pilot.pause()
        await pilot.press("escape")  # Esc 自 Input 冒泡至 modal → 取消
        await pilot.pause()
        assert box["outcome"].cancelled is True


# ---------------------------------------------------------------------------
# 桥层：handler 注册 / worker 阻塞裁决 / sched 回落 / 唤醒
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handler_registered_on_mount():
    app = _make_app()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        # 绑定方法每次属性访问生成新对象——比较用 ==（is 恒 False）
        assert question_tool.get_handler() == app._ask_question


@pytest.mark.asyncio
async def test_tool_e2e_single_select_feedback_text():
    """AC 端到端：脚本化模型侧 question 调用 → TUI 数字键选第 2 项 →
    工具结果 = 固定回喂文本（含问题与所选 label，模型据此继续）。"""
    app = _make_app()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        box: dict = {}
        questions = [
            {"question": "选哪个数据库？", "options": [{"label": "SQLite"}, {"label": "PostgreSQL"}]}
        ]

        def call_tool() -> None:
            box["out"] = question_tool.build_question_tool().invoke({"questions": questions})

        t = threading.Thread(target=call_tool, daemon=True)
        t.start()
        assert await _wait_screen(pilot, app, lambda: isinstance(app.screen, QuestionModal))
        await pilot.press("2")
        t.join(timeout=10)
        assert not t.is_alive()
        assert box["out"] == '用户已回答： "选哪个数据库？"="PostgreSQL"。请按答案继续。'


@pytest.mark.asyncio
async def test_bridge_multi_question_flow():
    """worker 桥跨题流：两题逐题作答 → answers 与 questions 一一对应。"""
    app = _make_app()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        box: dict = {}

        def call_tool() -> None:
            box["outcome"] = app._ask_question([_Q1, _Q2])

        t = threading.Thread(target=call_tool, daemon=True)
        t.start()
        assert await _wait_screen(pilot, app, lambda: isinstance(app.screen, QuestionModal))
        await pilot.press("2")  # Q1 → 选项2
        await pilot.pause()
        await pilot.press("1")  # Q2 → 选项1
        t.join(timeout=10)
        assert not t.is_alive()
        outcome = box["outcome"]
        assert isinstance(outcome, QuestionOutcome)
        assert outcome.answers == ["PostgreSQL（推荐）", "Docker"]


@pytest.mark.asyncio
async def test_wake_pending_questions_cancels_worker():
    """exit（on_unmount）/Esc#2 唤醒内核：阻塞 worker 得 cancelled 裁决，不挂死。"""
    app = _make_app()
    async with app.run_test(size=(80, 24)) as pilot:
        box: dict = {}

        def call_tool() -> None:
            box["outcome"] = app._ask_question([_Q1])

        t = threading.Thread(target=call_tool, daemon=True)
        t.start()
        assert await _wait_screen(pilot, app, lambda: bool(app._question_sessions))
        app._wake_pending_questions()  # on_unmount 全量唤醒同款内核
        t.join(timeout=10)
        assert not t.is_alive()
        outcome = box["outcome"]
        assert isinstance(outcome, QuestionOutcome)
        assert outcome.cancelled is True


def test_wake_only_tid_scopes_session():
    """Esc#2 按线程定界：只唤醒本 thread 会话，不连坐 YOLO 后台 / 其他会话。"""
    app = _make_app()
    s_mine = _QuestionSession(questions=[_Q1], tid=app.thread_id)
    s_other = _QuestionSession(questions=[_Q1], tid="session-other")
    app._question_sessions.extend([s_mine, s_other])
    app._wake_pending_questions(only_tid=app.thread_id)
    assert s_mine.done.is_set()
    assert s_mine.result.cancelled is True
    assert not s_other.done.is_set()


def test_sched_thread_returns_none_without_modal(monkeypatch):
    """sched-* 定时任务线程：无交互面 → None（工具回落非交互提示），不建会话。"""
    import src.jump_in_queue as ji

    app = _make_app()
    monkeypatch.setattr(ji, "get_current_thread_id", lambda: "sched-abc123")
    outcome = app._ask_question([_Q1])  # sched 分支在 call_from_thread 之前返回，无需 run_test
    assert outcome is None
    assert app._question_sessions == []
