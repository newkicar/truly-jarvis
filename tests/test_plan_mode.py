"""#08 Plan/Act 模式：middleware 拦截 + system 注入 + TUI 切换。"""
import pytest
from langchain_core.messages import SystemMessage

from src.plan_mode import (
    PLAN_TOOLS,
    PlanModeMiddleware,
    current_mode,
    effective_mode,
    set_mode,
    thread_mode,
)


def _req(tool_call=None):
    from types import SimpleNamespace

    return SimpleNamespace(tool_call=tool_call or {})


def _handler_marker(marker):
    def handler(request):
        marker.append("called")
        return "ok"

    return handler


class _Req:
    """wrap_model_call 的最小 request：system_message + override。"""

    def __init__(self, system_text="base"):
        self.system_message = SystemMessage(content=system_text)
        self.messages = []

    def override(self, *, system_message):
        self.system_message = system_message
        return self


def test_default_mode_is_act():
    state = {}
    assert current_mode(state) == "act"


def test_set_mode_toggles():
    state = {}
    set_mode(state, "plan")
    assert current_mode(state) == "plan"
    set_mode(state, "act")
    assert current_mode(state) == "act"


def test_act_mode_does_not_block_writes():
    state = {}
    mw = PlanModeMiddleware(state)
    marker: list = []
    res = mw.wrap_tool_call(_req({"name": "write_file", "id": "c1"}), _handler_marker(marker))
    assert res == "ok" and marker == ["called"]


def test_plan_mode_blocks_write_tools():
    state = {}
    set_mode(state, "plan")
    mw = PlanModeMiddleware(state)
    for tool in PLAN_TOOLS:
        res = mw.wrap_tool_call(_req({"name": tool, "id": "c1"}), lambda r: "should-not-run")
        assert getattr(res, "status", "") == "error", tool
        assert "Plan" in str(res.content)


def test_plan_mode_allows_read_tools():
    """write/edit/delete 被拦；execute/read 文件工具放行。"""
    state = {}
    set_mode(state, "plan")
    mw = PlanModeMiddleware(state)
    marker: list = []
    for tool in ("read_file", "ls", "grep", "glob", "execute"):
        res = mw.wrap_tool_call(_req({"name": tool, "id": "c1"}), _handler_marker(marker))
        assert res == "ok", tool
    assert len(marker) == 5


@pytest.mark.asyncio
async def test_plan_mode_async_block():
    state = {}
    set_mode(state, "plan")
    mw = PlanModeMiddleware(state)
    res = await mw.awrap_tool_call(
        _req({"name": "write_file", "id": "c1"}), lambda r: "no"
    )
    assert getattr(res, "status", "") == "error"


def test_plan_mode_injects_system_prompt():
    state = {}
    set_mode(state, "plan")
    mw = PlanModeMiddleware(state)
    req = _Req("base prompt")
    out = mw.wrap_model_call(req, lambda r: r.system_message.content)
    assert "base prompt" in out and "Plan" in out


def test_act_mode_no_injection():
    state = {}
    mw = PlanModeMiddleware(state)
    req = _Req("base prompt")
    out = mw.wrap_model_call(req, lambda r: r.system_message.content)
    assert out == "base prompt"


# ---- TUI 切换 ----

from tests.test_tui import FakeAgent  # noqa: E402


@pytest.mark.asyncio
async def test_tab_toggles_mode_and_ui():

    from src.tui import JarvisApp

    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        frame = app.query_one("#editor_frame")
        await pilot.press("tab")
        await pilot.pause()
        assert thread_mode(app.permission_state, str(app.thread_id or "")) == "plan"
        assert "-plan" in frame.classes
        assert "Plan" in app.sub_title
        await pilot.press("tab")
        await pilot.pause()
        assert thread_mode(app.permission_state, str(app.thread_id or "")) == "act"
        assert "-plan" not in frame.classes
        await pilot.press("shift+tab")
        await pilot.pause()
        assert thread_mode(app.permission_state, str(app.thread_id or "")) == "plan"
        # #92：plan 按线程分片，全局 "mode" 键未动（旧调用点零回归）
        assert "mode" not in app.permission_state


@pytest.mark.asyncio
async def test_completion_active_tab_still_accepts():
    from unittest.mock import patch

    from src.tui import JarvisApp

    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        # 构造补全活跃状态：Tab 应走接受建议，不切模式
        app._completion_active = True

        class _Overlay:
            def hide(self):
                pass

        app._path_completion_overlay = lambda: _Overlay()
        with patch.object(app, "action_accept_suggestion") as mock_accept:
            await pilot.press("tab")
            mock_accept.assert_called_once()
        assert current_mode(app.permission_state) == "act"


@pytest.mark.asyncio
async def test_ai_header_carries_mode():
    state = {}
    set_mode(state, "plan")
    from src.tui_format import ai_message_header_markup

    header = ai_message_header_markup(mode=current_mode(state))
    assert "[Plan]" in header
    header_act = ai_message_header_markup(mode="act")
    assert "[Act]" in header_act


@pytest.mark.asyncio
async def test_prompt_marker_shows_mode_label():
    from textual.widgets import Static

    from src.tui import JarvisApp

    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        marker = app.query_one("#prompt", Static)
        # 默认 act：普通提示符
        assert "-plan" not in marker.classes
        await pilot.press("tab")
        await pilot.pause()
        assert "-plan" in marker.classes
        assert "PLAN" in str(marker.render())
        await pilot.press("tab")
        await pilot.pause()
        assert "-plan" not in marker.classes
        assert "PLAN" not in str(marker.render())


def test_effective_mode_side_membership_forces_plan():
    from src.permissions import side_open

    state = {"mode": "act", "thread_id": "t-main"}
    assert effective_mode(state, "t-main") == "act"
    assert effective_mode(state, "") == "act"
    assert effective_mode(state, None) == "act"
    side_open(state, "t-side", "t-main")
    assert effective_mode(state, "t-side") == "plan"


def test_effective_mode_non_side_follows_global():
    from src.permissions import side_open

    state = {"thread_id": "t-main"}
    side_open(state, "t-side", "t-main")
    # 全局 plan -> 主线与 side 都是 plan
    set_mode(state, "plan")
    assert effective_mode(state, "t-main") == "plan"
    assert effective_mode(state, "t-side") == "plan"
    # 全局切回 act -> 主线 act，side 成员仍 plan（强制只读）
    set_mode(state, "act")
    assert effective_mode(state, "t-main") == "act"
    assert effective_mode(state, "t-side") == "plan"

# ---- #51: plan/act 门 tid 读法收敛（thread-local 优先、共享键兜底）----

import contextlib  # noqa: E402

from src.tool_call import ToolCallView  # noqa: E402


@contextlib.contextmanager
def _tl_tid(tid):
    """测试线程内临时设置 thread-local tid，退出恢复原值（成对纪律，对齐
    test_permissions._thread_local_tid）。"""
    from src import jump_in_queue as jq

    prev = jq.get_current_thread_id()
    jq.set_current_thread_id(tid)
    try:
        yield
    finally:
        jq.set_current_thread_id(prev)


def test_plan_gate_immune_to_shared_key_side_residue():
    """#51 主 bug：主线回合（thread-local = 主线 tid），共享键被并发 side 回合
    clobber 成 side tid → plan 门按当轮真实 tid 判定，主线写工具不拦、
    无 plan prompt 注入、全局 mode 键不动。"""
    from src.permissions import side_open

    state = {"mode": "act", "thread_id": "t-side"}  # 共享键残留 side tid
    side_open(state, "t-side", "t-main")
    mw = PlanModeMiddleware(state)

    with _tl_tid("t-main"):
        view = ToolCallView(name="write_file", id="c1")
        assert mw.block(view) is None
        out = mw.wrap_model_call(
            _Req("base prompt"), lambda r: r.system_message.content
        )
        assert out == "base prompt"
    assert state["mode"] == "act"


def test_plan_gate_side_turn_still_readonly():
    """side 回合（thread-local = side tid）：写工具被拦 + plan prompt 注入——
    side 只读语义不回退（共享键是主线 tid 也不放行 side）。"""
    from src.permissions import side_open

    state = {"mode": "act", "thread_id": "t-main"}
    side_open(state, "t-side", "t-main")
    mw = PlanModeMiddleware(state)

    with _tl_tid("t-side"):
        view = ToolCallView(name="write_file", id="c1")
        msg = mw.block(view)
        assert msg is not None and "Plan" in msg
        out = mw.wrap_model_call(_Req("base"), lambda r: r.system_message.content)
        assert "Plan" in out
    # 非写工具在 side 回合仍放行
    with _tl_tid("t-side"):
        assert mw.block(ToolCallView(name="read_file", id="c2")) is None


def test_plan_gate_fallback_shared_key_without_thread_local():
    """无 thread-local（GUI 直调/测试旧路径）：回落共享键——主线 tid 不拦、
    side tid 拦（legacy 行为不回归）。"""
    from src.permissions import side_open

    state = {"mode": "act"}
    side_open(state, "t-side", "t-main")
    mw = PlanModeMiddleware(state)

    with _tl_tid(None):  # 显式清除 thread-local
        state["thread_id"] = "t-main"
        assert mw.block(ToolCallView(name="write_file", id="c1")) is None
        state["thread_id"] = "t-side"
        msg = mw.block(ToolCallView(name="write_file", id="c1"))
        assert msg is not None and "Plan" in msg
        # plan prompt 注入侧同读法
        out = mw.wrap_model_call(_Req("base"), lambda r: r.system_message.content)
        assert "Plan" in out
        state["thread_id"] = "t-main"
        out = mw.wrap_model_call(_Req("base"), lambda r: r.system_message.content)
        assert out == "base"
