"""TUI 骨架测试：app 启动/退出、输入路由、命令分发到 commands.py。"""

import asyncio
import threading
import time
import types
from contextlib import contextmanager

import pytest
from textual.widgets import Button, Label, Static

from src import commands
from src.esc_phase import EscPhaseMachine
from src.tui import (
    EditParamsModal,
    JarvisApp,
    JarvisTextArea,
    ModalTextArea,
    PathCompletionOverlay,
    PermissionModal,
    ReportModal,
    SessionSidebar,
)
from src.tui_log import CopyableRichLog
from tests._tui_wait import screen_diag, wait_until


class _FakeMsg:
    def __init__(self, text):
        self.text = text if isinstance(text, list) else list(text)


class _FakeToolCall:
    def __init__(self, name, input="", output=None, error=None):
        self.tool_name = name
        self.input = input
        self.output = output
        self.error = error


class _FakeSubagent:
    def __init__(self, name, status, tool_calls=None):
        self.name = name
        self.status = status
        self.tool_calls = tool_calls or []


class _FakeInterrupt:
    def __init__(self, tool="execute", args=None):
        self.value = {"action_requests": [{"name": tool, "args": args or {}}]}


class _FakeStream:
    def __init__(self, text, interrupted=False, interrupts=None):
        self._items = [("messages", _FakeMsg(text))]
        self.interrupted = interrupted
        self.interrupts = interrupts
        self.output = None

    def interleave(self, *kinds):
        for item in self._items:
            yield item


class FakeAgent:
    checkpointer = None

    def __init__(self, reply="AI 你好", interrupted=False, interrupts=None):
        self._reply = reply
        self._interrupted = interrupted
        self._interrupts = interrupts
        self._calls = 0

    def get_state_history(self, config=None):
        return iter([])

    def stream_events(self, *args, **kwargs):
        self._calls += 1
        interrupted = self._interrupted and self._calls == 1
        return _FakeStream(self._reply, interrupted, self._interrupts)


async def _type_and_enter(pilot, text):
    input_widget = pilot.app.query_one("#input", JarvisTextArea)
    input_widget.focus()
    input_widget.text = text
    await pilot.pause()
    await pilot.press("enter")


async def _wait_streaming_active(pilot, app, timeout=5.0):
    """前置等待：按 Esc 取消前确保流式 worker 进行中（CI 时序漂移面消除）。

    CI 事件循环延迟可能让短流提前跑完；worker 已结束再按 Esc 会落入
    「空闲双 Esc 撤回」路径（_undo_worker 重建/清空 transcript），取消类
    断言即成 flake（CI test_escape_cancels_streaming 实证）。
    """
    deadline = time.monotonic() + timeout
    while True:
        worker = app._turn_workers.get(app.thread_id)
        if worker is not None and not worker.is_finished:
            return
        if time.monotonic() >= deadline:
            pytest.fail("流式 worker 未在超时内进入进行中状态")
        await pilot.pause()


@pytest.mark.asyncio
async def test_app_starts_and_quits():
    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        assert isinstance(pilot.app.query_one("#messages"), CopyableRichLog)
        assert isinstance(pilot.app.query_one("#input", JarvisTextArea), JarvisTextArea)
        await pilot.pause()


@pytest.mark.asyncio
async def test_slash_command_runs_in_background_worker():
    """/history 等命令不得在 UI 线程阻塞（/replay 等同理）。"""

    class SlowHistoryAgent(FakeAgent):
        checkpointer = None

        def get_state_history(self, config=None):
            time.sleep(0.4)
            return iter([])

    app = JarvisApp(None, SlowHistoryAgent(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "/history")
        await pilot.pause()
        assert app._turn_workers
        await asyncio.sleep(0.55)
        await pilot.pause()
        log = pilot.app.query_one(CopyableRichLog)
        joined = "".join(ln.text for ln in log.lines)
        assert "暂无历史" in joined
        assert "正在执行 /history" in joined


@pytest.mark.asyncio
async def test_history_command_shows_result():
    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "/history")
        await pilot.pause()
        await asyncio.sleep(0.15)
        await pilot.pause()
        log = pilot.app.query_one(CopyableRichLog)
        joined = "".join(ln.text for ln in log.lines)
        assert "暂无历史" in joined


@pytest.mark.asyncio
async def test_unknown_command_routes_to_dispatch():
    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "/bogus")
        await pilot.pause()
        await asyncio.sleep(0.15)
        await pilot.pause()
        log = pilot.app.query_one(CopyableRichLog)
        joined = "".join(ln.text for ln in log.lines)
        assert "未知命令" in joined


@pytest.mark.asyncio
async def test_streaming_renders_markdown_not_typing_placeholder():
    app = JarvisApp(
        None,
        FakeAgent(reply="## 标题\n\n**正文**"),
        {"default": "ask", "tools": {}},
    )
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "流式")
        await pilot.pause()
        await asyncio.sleep(0.35)
        await pilot.pause()
        log = pilot.app.query_one(CopyableRichLog)
        joined = "".join(ln.text for ln in log.lines)
        assert "正在思考" not in joined
        assert "JARVIS" in joined
        assert "正文" in joined
        stream = pilot.app.query_one("#ai_stream", Static)
        assert not stream.has_class("-active")


@pytest.mark.asyncio
async def test_plain_text_streams_reply():
    app = JarvisApp(None, FakeAgent(reply="你好，我是 JARVIS"), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "你好")
        await pilot.pause()
        await asyncio.sleep(0.3)
        await pilot.pause()
        log = pilot.app.query_one(CopyableRichLog)
        joined = "".join(ln.text for ln in log.lines)
        assert "你好" in joined
        assert "JARVIS" in joined


@pytest.mark.asyncio
async def test_new_session_action():
    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}}, thread_id="default")
    async with app.run_test() as pilot:
        app.action_new_session()
        await pilot.pause()
        assert app.thread_id.startswith("session-")
        assert app.sub_title.startswith(app.thread_id)  # #08: 尾部追加 Act/Plan 模式名


@pytest.mark.asyncio
async def test_escape_cancels_streaming():
    class SlowAgent(FakeAgent):
        def stream_events(self, *args, **kwargs):
            class S(_FakeStream):
                interrupted = False
                interrupts = None
                output = None

                def __init__(self):
                    self._items = [
                        ("messages", _FakeMsg("正在思考")),
                        ("messages", _FakeMsg("…")),
                    ]

                def interleave(self, *kinds):
                    for item in self._items:
                        time.sleep(0.6)
                        yield item

            return S()

    app = JarvisApp(None, SlowAgent(reply=""), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "慢请求")
        await pilot.pause()
        await asyncio.sleep(0.1)
        await _wait_streaming_active(pilot, app)
        app.action_cancel()  # tui-ux15：Esc#1 prime 取消（仅提醒，不取消）
        assert "已取消" not in "".join(ln.text for ln in pilot.app.query_one(CopyableRichLog).lines)
        app.action_cancel()  # Esc#2 实际取消（drain 收尾）
        await pilot.pause()
        await asyncio.sleep(0.4)
        await pilot.pause()
        log = pilot.app.query_one(CopyableRichLog)
        joined = "".join(ln.text for ln in log.lines)
        assert "已取消" in joined


@pytest.mark.asyncio
async def test_escape_cancel_banner_replaces_spinner():
    """tui-ux7 #01: Esc 取消后 spinner 立即变「已取消」banner（无「思考中」）；drain 收尾结束自动清空。"""

    class SlowAgent(FakeAgent):
        def stream_events(self, *args, **kwargs):
            class S(_FakeStream):
                interrupted = False
                interrupts = None
                output = None

                def __init__(self):
                    self._items = [
                        ("messages", _FakeMsg("正在思考")),
                        ("messages", _FakeMsg("…")),
                    ]

                def interleave(self, *kinds):
                    for item in self._items:
                        time.sleep(0.6)
                        yield item

            return S()

    app = JarvisApp(None, SlowAgent(reply=""), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "慢请求")
        await pilot.pause()
        await asyncio.sleep(0.1)
        await _wait_streaming_active(pilot, app)
        app.action_cancel()  # tui-ux15：Esc#1 prime 取消（不写 banner）
        app.action_cancel()  # Esc#2 实际取消（同步写 banner）
        # tui-ux7 CI-flake 修复：banner 由 action_cancel 在 UI 线程*同步*写入
        # （_show_cancel_banner）；worker 的 _hide_spinner 只能经事件循环（call_from_thread）
        # 执行。故此处*不* yield 事件循环（去掉原 pilot.pause）——同步读 spinner 必为
        # 「已取消」banner（drain 收尾尚未发生），彻底消除「drain 提前 _hide_spinner 清空」的
        # CI 时序竞态。
        spinner = pilot.app.query_one("#status_spinner", Static)
        banner_text = str(spinner.render())
        assert "思考中" not in banner_text
        assert "已取消" in banner_text
        await asyncio.sleep(1.4)  # 流 0.6x2=1.2s；t_esc<1.2s 时 t_esc+1.4 恒覆盖 drain 收尾
        await pilot.pause()
        spinner = pilot.app.query_one("#status_spinner", Static)
        assert not str(spinner.render())
        log = pilot.app.query_one(CopyableRichLog)
        joined = "".join(ln.text for ln in log.lines)
        assert joined.count("已取消") == 1


@pytest.mark.asyncio
async def test_esc_cancel_triggers_kill_active_immediately(monkeypatch):
    """tui-ux22 + #180: Esc#2 取消立即按当前会话定界 kill_active(owner=self.thread_id)
    （与 GUI cancel 对齐，进程树硬杀；不再连坐其他 thread 的 shell 任务）。"""
    import src.shell_backend as _sb

    calls = []

    def _fake_kill(owner=None):
        calls.append(owner)
        return len(calls)

    monkeypatch.setattr(_sb, "kill_active", _fake_kill)

    class SlowAgent(FakeAgent):
        def stream_events(self, *args, **kwargs):
            class S(_FakeStream):
                interrupted = False
                interrupts = None
                output = None

                def __init__(self):
                    self._items = [
                        ("messages", _FakeMsg("正在思考")),
                        ("messages", _FakeMsg("…")),
                    ]

                def interleave(self, *kinds):
                    for item in self._items:
                        time.sleep(0.6)
                        yield item

            return S()

    app = JarvisApp(None, SlowAgent(reply=""), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "慢请求")
        await pilot.pause()
        await asyncio.sleep(0.1)
        await _wait_streaming_active(pilot, app)
        app.action_cancel()  # Esc#1 prime：不触发 kill_active
        assert len(calls) == 0
        app.action_cancel()  # Esc#2 取消：立即按会话定界 kill_active（drain 语义仍管 LLM/graph）
        assert len(calls) == 1
        # #180：定界键 = 当前会话 thread_id（本测试未传，默认 "default"）
        assert calls[0] == app.thread_id, f"kill_active 应按会话定界，owner={calls[0]!r}"
        banner_text = str(pilot.app.query_one("#status_spinner", Static).render())
        assert "已取消" in banner_text
        assert "立即终止" in banner_text


@pytest.mark.asyncio
async def test_idle_double_esc_does_not_kill_active(monkeypatch):
    """tui-ux22 边界：无活跃 worker 时双 Esc（空闲撤回路径）不调 kill_active，且不崩。"""
    import src.shell_backend as _sb

    calls = []

    def _fake_kill(owner=None):
        calls.append(owner)
        return len(calls)

    monkeypatch.setattr(_sb, "kill_active", _fake_kill)

    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test():
        app.action_cancel()  # 空闲 Esc#1：仅 prime
        app.action_cancel()  # 空闲 Esc#2：撤回（无目标即 no-op），均不调 kill_active
        assert len(calls) == 0


@pytest.mark.asyncio
async def test_cancel_banner_noop_when_spinner_style_none():
    """tui-ux7 #01 附属: spinner_style="none" 时 banner 同步 no-op（不崩）。"""
    cfg = types.SimpleNamespace(tui={"animations": True, "spinner_style": "none"})
    app = JarvisApp(cfg, FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        app._show_cancel_banner()
        spinner = pilot.app.query_one("#status_spinner", Static)
        assert not str(spinner.render())
        assert "-active" not in spinner.classes


@pytest.mark.asyncio
async def test_interrupt_pops_permission_modal_and_approves():
    intr = _FakeInterrupt("execute", {"command": "rm -rf /"})
    app = JarvisApp(
        None,
        FakeAgent(reply="已执行", interrupted=True, interrupts=[intr]),
        {"default": "ask", "tools": {}},
    )
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "删除文件")
        await pilot.pause()
        await asyncio.sleep(0.2)
        await pilot.pause()
        assert isinstance(app.screen, PermissionModal)
        # 放行
        app.screen.dismiss({"decision": "approve"})
        await pilot.pause()
        await asyncio.sleep(0.2)
        await pilot.pause()
        log = pilot.app.query_one(CopyableRichLog)
        assert "model" in "".join(ln.text for ln in log.lines)


@pytest.mark.asyncio
async def test_interrupt_reject_shows_message():
    intr = _FakeInterrupt("write_file", {"file_path": "/tmp/x.py"})
    app = JarvisApp(
        None,
        FakeAgent(reply="", interrupted=True, interrupts=[intr]),
        {"default": "ask", "tools": {}},
    )
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "写文件")
        await pilot.pause()
        await asyncio.sleep(0.2)
        await pilot.pause()
        assert isinstance(app.screen, PermissionModal)
        app.screen.dismiss({"decision": "reject"})
        await pilot.pause()
        await asyncio.sleep(0.2)
        await pilot.pause()
        log = pilot.app.query_one(CopyableRichLog)
        assert "已放弃" not in "".join(ln.text for ln in log.lines)


@pytest.mark.asyncio
async def test_exit_command_quits():
    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "/exit")
        await pilot.pause()
        assert not app.is_running


class _FakeConfig:
    def __init__(self, vault_path, memory_dir=None, model_id="test-model"):
        self.vault_path = vault_path
        self.memory_dir = memory_dir or (vault_path.parent / "memory")
        self.model_id = model_id


class _FakeCheckpointer:
    def __init__(self, threads):
        self._threads = threads

    @property
    def conn(self):
        return self

    def execute(self, sql):
        return self

    def fetchall(self):
        return [(t,) for t in self._threads]

    @contextmanager
    def cursor(self, transaction=True):
        yield self


class _SidebarAgent(FakeAgent):
    def __init__(self, threads, **kwargs):
        super().__init__(**kwargs)
        self.checkpointer = _FakeCheckpointer(threads)


@pytest.mark.asyncio
async def test_path_completion_overlay_not_in_main_layout():
    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        assert pilot.app.query_one("#path_completion", PathCompletionOverlay) is not None
        assert not pilot.app.query("#editor_column")


@pytest.mark.asyncio
async def test_session_sidebar_lists_and_switches_thread():
    app = JarvisApp(
        None,
        _SidebarAgent(["default", "session-old"]),
        {"default": "ask", "tools": {}},
        thread_id="default",
    )
    async with app.run_test() as pilot:
        sidebar = pilot.app.query_one("#session_sidebar", SessionSidebar)
        assert sidebar.option_count == 2
        assert "▸ default" in str(sidebar.get_option_at_index(0).prompt)

        sidebar.highlighted = 1
        sidebar.action_select()
        await pilot.pause()

        assert app.thread_id == "session-old"
        assert "session-old" in app.sub_title
        log = pilot.app.query_one(CopyableRichLog)
        assert "已切换到会话 session-old" in "".join(ln.text for ln in log.lines)


@pytest.mark.asyncio
async def test_toggle_sidebar_collapses():
    app = JarvisApp(None, _SidebarAgent(["default"]), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        sidebar = pilot.app.query_one("#session_sidebar", SessionSidebar)
        assert not sidebar.has_class("-collapsed")
        app.action_toggle_sidebar()
        await pilot.pause()
        assert sidebar.has_class("-collapsed")
        app.action_toggle_sidebar()
        await pilot.pause()
        assert not sidebar.has_class("-collapsed")


@pytest.mark.asyncio
async def test_startup_prompt_auto_submits_message():
    app = JarvisApp(
        None,
        FakeAgent(reply="收到"),
        {"default": "ask", "tools": {}},
        startup_prompt="自动冒烟问题",
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        await asyncio.sleep(0.35)
        await pilot.pause()
        log = pilot.app.query_one(CopyableRichLog)
        joined = "".join(ln.text for ln in log.lines)
        assert "自动冒烟问题" in joined


@pytest.mark.asyncio
async def test_at_completion_shows_candidates_and_inserts_path(tmp_path):
    vault = tmp_path / "vault"
    (vault / "Inbox").mkdir(parents=True)
    (vault / "Inbox" / "note.md").write_text("# note", encoding="utf-8")
    (vault / "other").mkdir()
    (vault / "other" / "x.md").write_text("# x", encoding="utf-8")
    ws = tmp_path / "project"
    (ws / "memory").mkdir(parents=True)
    (ws / "readme.md").write_text("# readme", encoding="utf-8")

    app = JarvisApp(
        _FakeConfig(vault, memory_dir=ws / "memory"),
        FakeAgent(),
        {"default": "ask", "tools": {}},
    )
    app._workspace_root = lambda: ws

    async with app.run_test() as pilot:
        inp = pilot.app.query_one("#input", JarvisTextArea)
        inp.focus()
        inp.text = "@"
        inp.cursor_location = (0, 1)
        pilot.app._refresh_suggestions()
        await pilot.pause()

        overlay = pilot.app.query_one("#path_completion", PathCompletionOverlay)
        assert overlay.visible_suggestions
        assert overlay.option_count >= 2
        prompts = [str(o.id) for o in overlay.options]
        assert "/vault/Inbox/note.md" in prompts

        await pilot.press("tab")
        await pilot.pause()
        assert any(p in inp.text for p in prompts)


@pytest.mark.asyncio
async def test_at_completion_escape_closes_overlay(tmp_path):
    vault = tmp_path / "vault"
    (vault / "Inbox").mkdir(parents=True)
    (vault / "Inbox" / "note.md").write_text("# note", encoding="utf-8")

    app = JarvisApp(_FakeConfig(vault), FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        inp = pilot.app.query_one("#input", JarvisTextArea)
        inp.text = "@In"
        inp.cursor_location = (0, 3)
        pilot.app._refresh_suggestions()
        await pilot.pause()
        overlay = pilot.app.query_one("#path_completion", PathCompletionOverlay)
        assert overlay.visible_suggestions

        await pilot.press("escape")
        await pilot.pause()
        assert not overlay.visible_suggestions
        assert inp.text == "@In"


@pytest.mark.asyncio
async def test_theme_persistence(tmp_path):
    import json

    config_file = tmp_path / "jarvis.json"
    config_file.write_text(json.dumps({"permissions": {"*": "ask"}, "theme": "dracula"}), encoding="utf-8")

    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    app._config_path = lambda: config_file
    app._restore_theme()

    async with app.run_test() as pilot:
        assert app.theme == "dracula"
        app.theme = "monokai"
        await pilot.pause()
        saved = json.loads(config_file.read_text(encoding="utf-8"))
        assert saved["theme"] == "monokai"

    app2 = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    app2._config_path = lambda: config_file
    app2._restore_theme()
    assert app2.theme == "monokai"


@pytest.mark.asyncio
async def test_switch_session_finalizes_old_thread(monkeypatch):
    """switch_session 原语契约：离开旧会话前必须 cancel worker + finalize_turn。"""
    from unittest.mock import patch

    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        calls: list[str] = []
        monkeypatch.setattr(
            commands, "finalize_turn",
            lambda agent, tid: calls.append(f"finalize:{tid}"),
        )
        with patch.object(app, "_cancel_stream_worker") as mock_cancel:
            await pilot.pause()
            app._switch_session("other-thread")
            await pilot.pause()
            mock_cancel.assert_called_once()
        assert "finalize:default" in calls
        assert app.thread_id == "other-thread"
        # 同 id 幂等：不再触发 leave 流程
        with patch.object(app, "_cancel_stream_worker") as mock_cancel2:
            app._switch_session("other-thread")
            mock_cancel2.assert_not_called()


@pytest.mark.asyncio
async def test_new_session_clears_old_display(monkeypatch):
    """#12: 新建会话时显示栏旧内容清空。"""
    from unittest.mock import patch

    app = JarvisApp(None, FakeAgent(reply="你好"), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        await pilot.pause()
        log = app.query_one("#messages")
        # 先写一些旧内容
        log.write("[b]旧会话的测试内容[/b]")
        joined = "".join(ln.text for ln in log.lines)
        assert "旧会话" in joined
        # monkeypatch finalize + uuid
        monkeypatch.setattr(commands, "finalize_turn", lambda agent, tid: None)
        with patch("uuid.uuid4", return_value=type("U", (), {"hex": "abc"})()):
            app.action_new_session()
        await pilot.pause()
        joined2 = "".join(ln.text for ln in log.lines)
        assert "旧会话" not in joined2, "旧内容应被清空"
        assert "新会话" in joined2 or "abc" in joined2


@pytest.mark.asyncio
async def test_switch_session_loads_last_ai_reply(monkeypatch):
    """#13: 切换会话时显示栏加载该会话最后一条 AI 回复。"""

    class _FakeState:
        values = {"messages": [
            type("M", (), {"type": "human", "content": "你好"})(),
            type("M", (), {"type": "ai", "content": "这是对方之前的回复"})(),
        ]}

    class _FakeAgentWithState:
        checkpointer = None
        def get_state(self, cfg):
            return _FakeState()
        def get_state_history(self, config=None):
            return iter([_FakeState()])
        def stream_events(self, *args, **kwargs):
            return iter([])

    app = JarvisApp(None, _FakeAgentWithState(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        log = app.query_one("#messages")
        log.write("[b]旧会话内容[/b]")
        monkeypatch.setattr(commands, "finalize_turn", lambda agent, tid: None)
        app._switch_session("target-thread")
        await pilot.pause()
        joined = "".join(ln.text for ln in log.lines)
        assert "对方之前的回复" in joined, f"应加载历史 AI 回复，实际: {joined[:100]}"
        assert "已切换" in joined
        assert app.thread_id == "target-thread"


class _UndoSnap:
    """undo 测试用的 checkpoint 快照 mock（工单 07）。"""

    def __init__(self, cid, source, messages):
        self.config = {"configurable": {"thread_id": "default", "checkpoint_id": cid}}
        self.metadata = {"source": source}
        self.values = {"messages": messages}
        self.next = ()


class _UndoAgentTui(FakeAgent):
    """带 checkpoint 历史的 FakeAgent：跑 commands.undo + transcript 重建（工单 07）。"""

    def __init__(self):
        super().__init__(reply="AI 好")
        from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage
        self._rm = RemoveMessage
        m1, a1 = HumanMessage("问题 1", id="m1"), AIMessage("回答 1", id="m2")
        m2, a2 = HumanMessage("问题 2", id="m3"), AIMessage("回答 2", id="m4")
        self._snaps = [
            _UndoSnap("c0", "input", [m1]),
            _UndoSnap("c1", "update", [m1, a1]),
            _UndoSnap("c2", "input", [m1, a1, m2]),
            _UndoSnap("c3", "update", [m1, a1, m2, a2]),
        ]
        self._head = self._snaps[-1]
        self.updates = []

    def get_state_history(self, config=None):
        return [self._head] + [s for s in reversed(self._snaps) if s is not self._head]

    def get_state(self, config):
        return self._head

    def update_state(self, config, values=None, as_node=None):
        self.updates.append((config, values, as_node))
        if values is None:
            cid = config["configurable"].get("checkpoint_id")
            self._head = next(
                s for s in self._snaps
                if s.config["configurable"]["checkpoint_id"] == cid
            )
        else:
            msgs = list(self._head.values["messages"])
            doomed = {rm.id for rm in values["messages"] if isinstance(rm, self._rm)}
            self._head = _UndoSnap(
                self._head.config["configurable"]["checkpoint_id"],
                "update",
                [m for m in msgs if m.id not in doomed],
            )
        return config


async def _wait_for_text(pilot, text: str, steps: int = 100) -> str:
    """轮询对话区直到出现目标文本（worker + call_from_thread 跨线程落地）。"""
    log = pilot.app.query_one(CopyableRichLog)
    joined = ""
    for _ in range(steps):
        joined = "".join(ln.text for ln in log.lines)
        if text in joined:
            return joined
        await pilot.pause()
    return joined


@pytest.mark.asyncio
async def test_slash_undo_command_rolls_back_and_rebuilds_transcript():
    agent = _UndoAgentTui()
    app = JarvisApp(None, agent, {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "/undo")
        joined = await _wait_for_text(pilot, "已撤回")
        assert "已撤回 1 条消息" in joined
        assert agent.updates, "undo 应触发 update_state"
        cfg, values, as_node = agent.updates[0]
        assert as_node is None  # head 保持终态 next=()（带 as_node="model" 会在下一轮 finalize_turn fork 回去、被撤消息复活）
        assert {rm.id for rm in values["messages"]} == {"m3", "m4"}
        assert cfg["configurable"].get("checkpoint_id") is None  # thread_config 唯一出处
        assert "▌ 你" in joined and "问题 1" in joined  # tui-ux19: transcript 已按回退后状态以新渲染格式重建
        assert "回答 1" in joined
        assert "问题 2" not in joined


@pytest.mark.asyncio
async def test_slash_undo_arg_validation():
    agent = _UndoAgentTui()
    app = JarvisApp(None, agent, {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "/undo abc")
        joined = await _wait_for_text(pilot, "用法")
        assert "用法: /undo（无参）" in joined
        assert not agent.updates


@pytest.mark.asyncio
async def test_slash_undo_file_tool_hint_shows_in_transcript():
    """2026-11-20（方向 A）：撤区段含文件写工具时，/undo 结果尾部的 /snapshot+
    /rollback 指引行经 _undo_worker → log 全文透出（TUI 零 UI 改动）。"""
    from langchain_core.messages import AIMessage

    agent = _UndoAgentTui()
    agent._head.values["messages"][3] = AIMessage(
        "回答 2",
        id="m4",
        tool_calls=[{"name": "write_file", "args": {"path": "/workspace/x"}, "id": "tc1"}],
    )
    app = JarvisApp(None, agent, {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "/undo")
        joined = await _wait_for_text(pilot, "提示：撤回区段含文件修改工具", steps=200)
        assert "已撤回 1 条消息" in joined
        assert "write_file" in joined
        assert "/snapshot" in joined and "/rollback" in joined


@pytest.mark.asyncio
async def test_idle_double_esc_undoes_last_turn():
    agent = _UndoAgentTui()
    app = JarvisApp(None, agent, {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        app.action_cancel()  # 第一次 Esc：置位（空闲无 worker），不撤回、不退出
        await pilot.pause()
        assert not agent.updates
        assert app.is_running
        app.action_cancel()  # 第二次 Esc（1.5s 窗口内）：隐式撤回上一轮
        joined = await _wait_for_text(pilot, "已撤回")
        assert "已撤回 1 条消息" in joined
        assert agent.updates


@pytest.mark.asyncio
async def test_esc_outside_window_only_notifies_no_exit():
    agent = _UndoAgentTui()
    app = JarvisApp(None, agent, {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        app._esc_machine.arm(EscPhaseMachine.UNDO_PRIMED, time.monotonic() - 2.0)  # 窗口已过期
        app.action_cancel()
        await pilot.pause()
        assert not agent.updates  # 仅 notify，不撤回
        assert app.is_running  # 空闲单 Esc 不退出应用


class _LastUserAgent(FakeAgent):
    """last_user_input 单测用最小 fake：get_state 返回指定消息列表。"""

    def __init__(self, messages, raise_exc=False):
        super().__init__()
        self._messages = messages
        self._raise = raise_exc

    def get_state(self, config):
        if self._raise:
            raise RuntimeError("checkpoint 不可用")
        return _UndoSnap("c9", "update", self._messages)


def test_last_user_input_str_content():
    from langchain_core.messages import AIMessage, HumanMessage

    agent = _LastUserAgent(
        [HumanMessage("问题 2", id="m3"), AIMessage("回答 2", id="m4")]
    )
    assert commands.last_user_input(agent, "default") == "问题 2"


def test_last_user_input_multimodal_content_joins_text_blocks():
    from langchain_core.messages import AIMessage, HumanMessage

    agent = _LastUserAgent(
        [
            HumanMessage(
                [
                    {"type": "text", "text": "第一行"},
                    {"type": "image", "url": "data:image/png;base64,xx"},
                    {"type": "text", "text": "第二行"},
                ],
                id="m9",
            ),
            AIMessage("ok", id="m10"),
        ]
    )
    assert commands.last_user_input(agent, "default") == "第一行\n第二行"


def test_last_user_input_no_human_returns_empty():
    from langchain_core.messages import AIMessage

    agent = _LastUserAgent([AIMessage("a1", id="m1"), AIMessage("a2", id="m2")])
    assert commands.last_user_input(agent, "default") == ""


def test_last_user_input_get_state_error_returns_empty():
    from langchain_core.messages import HumanMessage

    agent = _LastUserAgent([HumanMessage("x", id="m1")], raise_exc=True)
    assert commands.last_user_input(agent, "default") == ""


class _BrokenUndoAgent(FakeAgent):
    """undo/last_user_input 都会抛异常的 agent（模拟 checkpoint 不可用）。"""

    def get_state_history(self, config=None):
        raise RuntimeError("checkpoint 不可用")

    def get_state(self, config):
        raise RuntimeError("checkpoint 不可用")


@pytest.mark.asyncio
async def test_slash_undo_restores_user_message_to_input():
    agent = _UndoAgentTui()
    app = JarvisApp(None, agent, {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "/undo")
        await _wait_for_text(pilot, "已撤回")
        inp = pilot.app.query_one("#input", JarvisTextArea)
        assert inp.text == "问题 2"  # 被撤回的用户消息回填输入框（tui-ux13：光标 = (末行, 列)）
        assert inp.cursor_location == (0, len("问题 2"))


@pytest.mark.asyncio
async def test_double_esc_restores_user_message_to_input():
    agent = _UndoAgentTui()
    app = JarvisApp(None, agent, {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        app.action_cancel()
        await pilot.pause()
        app.action_cancel()  # 双 Esc：隐式撤回上一轮
        await _wait_for_text(pilot, "已撤回")
        inp = pilot.app.query_one("#input", JarvisTextArea)
        assert inp.text == "问题 2"


@pytest.mark.asyncio
async def test_undo_failure_does_not_restore_input():
    agent = _BrokenUndoAgent()
    app = JarvisApp(None, agent, {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "/undo")
        joined = await _wait_for_text(pilot, "撤回失败")
        assert "撤回失败" in joined
        assert pilot.app.query_one("#input", JarvisTextArea).text == ""


class _UseTuiConfig:
    """#09: /use 测试最小 Config（足以驱动 skill 发现）。"""

    def __init__(self, root):
        self.project_root = root
        self.skills = ()


class _UseAgentTui(FakeAgent):
    """#09: 记录 /use 投递给模型的 input（展开后的 skill 消息）。"""

    def __init__(self):
        super().__init__(reply="技能已执行")
        self.inputs = []

    def stream_events(self, *args, **kwargs):
        self.inputs.append(args[0] if args else kwargs.get("input"))
        return super().stream_events(*args, **kwargs)


def _write_tui_manual_skill(tmp_path, monkeypatch) -> None:
    jh = tmp_path / "jh"
    sk = jh / "skills" / "manual-skill"
    sk.mkdir(parents=True)
    (sk / "SKILL.md").write_text(
        "---\n"
        "name: manual-skill\n"
        "description: 手动专用 skill。\n"
        "disable-model-invocation: true\n"
        "---\n\n"
        "# M\n"
        "步骤一：做点事\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("JARVIS_HOME", str(jh))


@pytest.mark.asyncio
async def test_slash_use_missing_skill_shows_error(tmp_path, monkeypatch):
    _write_tui_manual_skill(tmp_path, monkeypatch)
    agent = FakeAgent()
    app = JarvisApp(None, agent, {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "/use no-such-skill")
        joined = await _wait_for_text(pilot, "未找到")
        assert "未找到 skill「no-such-skill」" in joined
        assert agent._calls == 0


@pytest.mark.asyncio
async def test_slash_use_manual_skill_streams_expanded_message(tmp_path, monkeypatch):
    _write_tui_manual_skill(tmp_path, monkeypatch)
    agent = _UseAgentTui()
    app = JarvisApp(_UseTuiConfig(tmp_path), agent, {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "/use manual-skill 请执行")
        await _wait_for_text(pilot, "技能已执行")
        assert agent.inputs, "stream_events 应被调用（/use 走流式路径）"
        msg = agent.inputs[0]
        if isinstance(msg, dict):
            msg = msg["messages"][-1]["content"]  # run_agent_turn 以消息 dict 投递
        assert isinstance(msg, str)
        assert msg.startswith("[skill:manual-skill]")
        assert "步骤一：做点事" in msg
        assert "任务：请执行" in msg


# ---- tui-ux13：输入框多行内换行（shift+enter/ctrl+j 插 \n；/ 命令多行门禁）----


class _MultiLineAgent(FakeAgent):
    """tui-ux13: 记录 stream_events 收到的 user_input（验证框内多行投递）。"""

    def __init__(self):
        super().__init__(reply="AI 收到")
        self.inputs = []

    def stream_events(self, *args, **kwargs):
        self.inputs.append(args[0] if args else kwargs.get("input"))
        return super().stream_events(*args, **kwargs)


def _last_stream_text(agent: _MultiLineAgent) -> str:
    """从投递 input 提取用户消息文本（run_agent_turn 以消息 dict 投递）。"""
    msg = agent.inputs[0]
    if isinstance(msg, dict):
        msg = msg["messages"][-1]["content"]
    if isinstance(msg, list):
        msg = "\n".join(
            b.get("text", "") for b in msg if isinstance(b, dict) and b.get("type") == "text"
        )
    return msg


@pytest.mark.asyncio
async def test_shift_enter_newline_in_box():
    """tui-ux13：shift+enter 在框内插 \n（旧行保留、可续编），裸 Enter 提交全量。"""
    agent = _MultiLineAgent()
    app = JarvisApp(None, agent, {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        inp = pilot.app.query_one("#input", JarvisTextArea)
        inp.focus()
        inp.text = "第一行"
        inp.cursor_location = (0, len("第一行"))  # TextArea.text setter resets cursor to (0,0); move it to end of line
        await pilot.press("shift+enter")
        await pilot.pause()
        assert inp.text == "第一行\n"
        # 旧行保留且可续编（光标在第 2 行）
        await pilot.press("a")
        await pilot.pause()
        assert inp.text == "第一行\na"
        inp.text = "第一行\n第二行"
        await pilot.press("enter")
        await _wait_for_text(pilot, "AI 收到")
        assert _last_stream_text(agent) == "第一行\n第二行"
        assert inp.text == ""  # 提交后清框


@pytest.mark.asyncio
async def test_ctrl_j_newline_synonym():
    agent = _MultiLineAgent()
    app = JarvisApp(None, agent, {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        inp = pilot.app.query_one("#input", JarvisTextArea)
        inp.focus()
        inp.text = "行 A"
        inp.cursor_location = (0, len("行 A"))  # TextArea.text setter resets cursor to (0,0); move it to end of line
        await pilot.press("ctrl+j")
        await pilot.pause()
        assert inp.text == "行 A\n"
        inp.text = "行 A\n行 B"
        await pilot.press("enter")
        await _wait_for_text(pilot, "AI 收到")
        assert _last_stream_text(agent) == "行 A\n行 B"


@pytest.mark.asyncio
async def test_alt_enter_newline_synonym():
    """tui-ux13 补强：alt+enter 与 shift+enter/ctrl+j 同义——框内插 \n（满足不同习惯用户）。"""
    agent = _MultiLineAgent()
    app = JarvisApp(None, agent, {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        inp = pilot.app.query_one("#input", JarvisTextArea)
        inp.focus()
        inp.text = "行 1"
        inp.cursor_location = (0, len("行 1"))  # TextArea.text setter resets cursor to (0,0); move it to end of line
        await pilot.press("alt+enter")
        await pilot.pause()
        assert inp.text == "行 1\n"
        await pilot.press("b")
        await pilot.pause()
        assert inp.text == "行 1\nb"  # 续行可编
        inp.text = "行 1\n行 2"
        await pilot.press("enter")
        await _wait_for_text(pilot, "AI 收到")
        assert _last_stream_text(agent) == "行 1\n行 2"
        assert inp.text == ""


@pytest.mark.asyncio
async def test_slash_command_multiline_rejected():
    """/ 命令多行 → build_submission 门禁拒收：框不清空、不投递、不执行。"""
    agent = _MultiLineAgent()
    app = JarvisApp(None, agent, {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        inp = pilot.app.query_one("#input", JarvisTextArea)
        inp.focus()
        inp.text = "/history"
        inp.cursor_location = (0, len("/history"))  # TextArea.text setter resets cursor to (0,0); move it to end of line
        await pilot.press("shift+enter")
        await pilot.pause()
        assert inp.text == "/history\n"  # 换行照常插入（门禁在提交时）
        inp.text = "/history\nx"
        await pilot.press("enter")
        await pilot.pause()
        assert inp.text == "/history\nx"  # 拒收不清框
        assert agent.inputs == []  # / 命令未被分发
        log = pilot.app.query_one("#messages", CopyableRichLog)
        joined = "".join(line.text for line in log.lines)
        assert "正在执行 /history" not in joined


@pytest.mark.asyncio
async def test_multiline_submission_strips_trailing_newlines():
    agent = _MultiLineAgent()
    app = JarvisApp(None, agent, {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        inp = pilot.app.query_one("#input", JarvisTextArea)
        inp.focus()
        inp.text = "第一行\na\n\n"
        await pilot.press("enter")
        await _wait_for_text(pilot, "AI 收到")
        assert _last_stream_text(agent) == "第一行\na"

# ---------------------------------------------------------------------------
# tui-ux8 #01：审批弹窗「放行」按钮默认焦点（diagnosing-bugs 红灯反馈环）
# ---------------------------------------------------------------------------


def _open_permission_modal(pilot):
    """发一条触发 HITL 审批的消息，等 PermissionModal 弹出。"""
    intr = _FakeInterrupt("execute", {"command": "whoami"})
    return intr


@pytest.mark.asyncio
async def test_permission_modal_default_focus_approve_button():
    """tui-ux8 #01 红灯测试：审批 Modal 打开后「放行」按钮必须默认聚焦。

    修复前：ModalScreen 默认焦点落在 DOM 顺序首个可聚焦部件 #perm_box
    （VerticalScroll.can_focus=True），Enter 打不开审批——用户须先 Tab/点选。
    """
    intr = _FakeInterrupt("execute", {"command": "whoami"})
    app = JarvisApp(
        None,
        FakeAgent(reply="approved-echo", interrupted=True, interrupts=[intr]),
        {"default": "ask", "tools": {}},
    )
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "跑命令")
        await pilot.pause()
        await asyncio.sleep(0.2)
        await pilot.pause()
        assert isinstance(app.screen, PermissionModal)
        # Textual 8.2.8：App 级 query_one 只搜默认屏，modal 内部件须从 screen 查
        approve = app.screen.query_one("#btn_approve", Button)
        assert pilot.app.focused is approve, (
            f"focused={pilot.app.focused!r} (screen={type(app.screen).__name__})"
        )


@pytest.mark.asyncio
async def test_permission_modal_enter_approves_directly():
    """tui-ux8 #01 红灯测试：「放行」默认聚焦时，单次 Enter 直接完成审批（用户原话症状）。"""
    intr = _FakeInterrupt("execute", {"command": "whoami"})
    app = JarvisApp(
        None,
        FakeAgent(reply="approved-echo", interrupted=True, interrupts=[intr]),
        {"default": "ask", "tools": {}},
    )
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "跑命令")
        await pilot.pause()
        await asyncio.sleep(0.2)
        await pilot.pause()
        assert isinstance(app.screen, PermissionModal)
        await pilot.press("enter")
        await pilot.pause()
        assert not isinstance(app.screen, PermissionModal), "Enter 未生效：Modal 仍打开"
        await asyncio.sleep(0.2)
        await pilot.pause()
        log = pilot.app.query_one(CopyableRichLog)
        joined = "".join(ln.text for ln in log.lines)
        assert "approved-echo" in joined, "审批后本轮未继续（decisions 未送达）"


# -------------------------------------------------------------------------
# diagnosing：编辑参数 Modal 无法向输入框写入文字（红灯反馈环）
# -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_edit_params_modal_typing_writes_to_input():
    """用户症状反馈环：审批 Modal 按 e 打开编辑参数 → 打字 → 输入值必须改变。

    修复前焦点落 DOM 首个可聚焦部件（#edit_box VerticalScroll，同 tui-ux8 的
    #perm_box 病灶），字符键被吞，Input 无字。"""
    intr = _FakeInterrupt("execute", {"command": "whoami"})
    app = JarvisApp(
        None,
        FakeAgent(reply="approved-echo", interrupted=True, interrupts=[intr]),
        {"default": "ask", "tools": {}},
    )
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "跑命令")
        await pilot.pause()
        await asyncio.sleep(0.2)
        await pilot.pause()
        assert isinstance(app.screen, PermissionModal)
        await pilot.press("e")  # 编辑参数
        await pilot.pause()
        assert isinstance(app.screen, EditParamsModal), f"screen={type(app.screen).__name__}"
        ta = app.screen.query_one("#param_0", ModalTextArea)
        assert ta.text == "whoami", f"编辑框未预填原值：{ta.text!r}"
        await pilot.press("x", "y", "z")
        await pilot.pause()
        assert ta.text != "whoami", (
            f"打字未写入编辑框：text={ta.text!r} focused={pilot.app.focused!r} "
            f"(screen={type(app.screen).__name__})"
        )
        # 看得见改：原文只读展示行（Label.content = 构造时传入的 str）
        show = app.screen.query_one(".param_show", Label)
        assert "whoami" in show.content, f"展示行缺原文：{show.content!r}"
        # 多行通道：TextArea 原生 enter 插 \n（_text_area.py insert_values）
        await pilot.press("enter")
        await pilot.pause()
        assert "\n" in ta.text, f"Enter 未插换行：{ta.text!r}"


# -------------------------------------------------------------------------
# tui-ux10 工单 02：编辑参数输入通道（多行退路 + OS 剪贴板 + 灰选态消解）
# -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_edit_params_ctrl_shift_enter_newline():
    """ctrl+shift+enter 屏级退路：焦点编辑框插入换行（多行通道②）。"""
    intr = _FakeInterrupt("execute", {"command": "whoami"})
    app = JarvisApp(
        None,
        FakeAgent(reply="approved-echo", interrupted=True, interrupts=[intr]),
        {"default": "ask", "tools": {}},
    )
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "跑命令")
        await pilot.pause()
        await asyncio.sleep(0.2)
        await pilot.pause()
        assert isinstance(app.screen, PermissionModal)
        await pilot.press("e")  # 编辑参数
        await pilot.pause()
        assert isinstance(app.screen, EditParamsModal)
        ta = app.screen.query_one("#param_0", ModalTextArea)
        before = ta.text.count("\n")
        await pilot.press("ctrl+shift+enter")
        await pilot.pause()
        assert ta.text.count("\n") == before + 1, (
            f"ctrl+shift+enter 未插换行：text={ta.text!r} focused={pilot.app.focused!r}"
        )


@pytest.mark.asyncio
async def test_edit_params_paste_os_clipboard(monkeypatch):
    """OS 剪贴板粘贴通道：ctrl+v 把外部复制的多行文本粘贴入编辑框（全选后整体替换；空选区则光标处插入）。"""
    monkeypatch.setattr("src.tui.read_os_clipboard", lambda: "a\nb")
    intr = _FakeInterrupt("execute", {"command": "whoami"})
    app = JarvisApp(
        None,
        FakeAgent(reply="approved-echo", interrupted=True, interrupts=[intr]),
        {"default": "ask", "tools": {}},
    )
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "跑命令")
        await pilot.pause()
        await asyncio.sleep(0.2)
        await pilot.pause()
        assert isinstance(app.screen, PermissionModal)
        await pilot.press("e")  # 编辑参数
        await pilot.pause()
        assert isinstance(app.screen, EditParamsModal)
        ta = app.screen.query_one("#param_0", ModalTextArea)
        ta.select_all()
        await pilot.pause()
        await pilot.press("ctrl+v")
        for _ in range(10):
            await pilot.pause()
        assert ta.text == "a\nb", f"OS 剪贴板未粘贴：text={ta.text!r}"


@pytest.mark.asyncio
async def test_edit_params_focus_no_selection():
    """灰选态结构消解：聚焦编辑框 = 光标就位、无选区（Input 点击即灰选）。"""
    intr = _FakeInterrupt("execute", {"command": "whoami"})
    app = JarvisApp(
        None,
        FakeAgent(reply="approved-echo", interrupted=True, interrupts=[intr]),
        {"default": "ask", "tools": {}},
    )
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "跑命令")
        await pilot.pause()
        await asyncio.sleep(0.2)
        await pilot.pause()
        assert isinstance(app.screen, PermissionModal)
        await pilot.press("e")  # 编辑参数
        await pilot.pause()
        assert isinstance(app.screen, EditParamsModal)
        ta = app.screen.query_one("#param_0", ModalTextArea)
        ta.focus()
        await pilot.pause()
        sel = ta.selection
        assert sel.start == sel.end, f"聚焦带选区（灰态未消解）：{sel!r}"

@pytest.mark.asyncio
async def test_edit_params_containers_not_focusable():
    """tui-ux8 focus-family root cause: the three VerticalScroll containers are
    built with can_focus=False (the CSS can-focus declaration is a no-op
    pseudo-class selector in Textual 8.2.8 - 'can-focus: no' is an illegal
    declaration that breaks the modal stylesheet)."""
    intr = _FakeInterrupt("execute", {"command": "whoami"})
    app = JarvisApp(
        None,
        FakeAgent(reply="approved-echo", interrupted=True, interrupts=[intr]),
        {"default": "ask", "tools": {}},
    )
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "run command")
        await pilot.pause()
        await asyncio.sleep(0.2)
        await pilot.pause()
        assert isinstance(app.screen, PermissionModal)
        perm_box = app.screen.query_one("#perm_box")
        assert perm_box.can_focus is False
        await pilot.press("e")
        await pilot.pause()
        assert isinstance(app.screen, EditParamsModal)
        edit_box = app.screen.query_one("#edit_box")
        assert edit_box.can_focus is False


@pytest.mark.asyncio
async def test_yolo_command_full_tui_flow():
    """tui-ux12: /yolo on/off 全 TUI 流——副标题 [YOLO] 联动 + 结果文案 + notify banner。"""
    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}}, thread_id="tyolo")
    async with app.run_test() as pilot:
        assert "[YOLO]" not in app.sub_title
        await _type_and_enter(pilot, "/yolo on")
        await pilot.pause()
        assert app._turn_workers
        await asyncio.sleep(0.55)
        await pilot.pause()
        log = pilot.app.query_one(CopyableRichLog)
        joined = "".join(ln.text for ln in log.lines)
        assert "YOLO 已开启" in joined
        assert "[YOLO]" in app.sub_title
        badge = pilot.app.query_one("#yolo_badge", Static)
        assert badge.has_class("-active")
        assert "YOLO Mode" in badge.content
        assert badge.size.height >= 1  # tui-ux14: 内容区高度塌 0 回归（空红框 bug）
        await _type_and_enter(pilot, "/yolo off")
        await pilot.pause()
        await asyncio.sleep(0.55)
        await pilot.pause()
        log = pilot.app.query_one(CopyableRichLog)
        joined = "".join(ln.text for ln in log.lines)
        assert "YOLO 已关闭" in joined
        assert "[YOLO]" not in app.sub_title
        assert badge.content == ""
        assert not badge.has_class("-active")


def test_yolo_notify_text():
    """tui-ux12: _yolo_notify_text——/yolo on/off 返回短 banner 文案；裸查询/非法参数不弹。"""
    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    assert app._yolo_notify_text("/yolo on") == "YOLO 已开启：本会话免审批"
    assert app._yolo_notify_text("/yolo off") == "YOLO 已关闭：恢复原 permissions 规则"
    assert app._yolo_notify_text("/yolo") is None
    assert app._yolo_notify_text("/yolo x") is None
    assert app._yolo_notify_text("/help") is None



@pytest.mark.asyncio
async def test_yolo_badge_reflects_state():
    """tui-ux14: YOLO 徽章——yolo_on 时显示红字 YOLO Mode（内容区不塌 0）；yolo_off 后隐藏。"""
    from src.permissions import yolo_off, yolo_on

    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        badge = pilot.app.query_one("#yolo_badge", Static)
        assert not badge.has_class("-active")
        assert badge.content == ""
        yolo_on(app.permission_state, app.thread_id)
        app._update_sub_title()
        await pilot.pause()
        assert badge.has_class("-active")
        assert "YOLO Mode" in badge.content
        assert badge.size.height >= 1  # tui-ux14: height:auto 前内容区塌 0（空红框 bug 回归）
        yolo_off(app.permission_state, app.thread_id)
        app._update_sub_title()
        await pilot.pause()
        assert not badge.has_class("-active")
        assert badge.content == ""


@pytest.mark.asyncio
async def test_yolo_badge_text_color_follows_theme_error():
    """tui-ux14 回归：YOLO 徽章文字色 = 主题 $error 变量（与边框同源的红），text-style bold；
    纯文本无真彩 markup（markup 里 #ff5555 真彩 hex 在终端不渲染 → 空红框 bug 根因）。
    断言走 widget.styles 的 CSS 颜色解析层（compositor render_strips 在 headless 下脱色，不能用于断言）。"""
    from src.permissions import yolo_on

    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        badge = pilot.app.query_one("#yolo_badge", Static)
        yolo_on(app.permission_state, app.thread_id)
        app._update_sub_title()
        await pilot.pause()
        assert badge.content.plain == "YOLO Mode"  # Text 富文本（bold red 内嵌 style），.plain 比对纯文本内容
        # #319/D6: YOLO=error 族（bold red，Text 内嵌命名色——真彩 hex 空框史坑规避）
        assert badge.content.style == "bold red"
        color = badge.styles.color
        assert color is not None
        assert color.r > color.g and color.r > color.b  # 红色系（主题 $error）
        assert not color.r == color.g == color.b  # 非灰（非默认前景）
        assert badge.styles.text_style.bold


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_yolo_badge_compositor_strips():
    """tui-ux14: YOLO 徽章文字必须到达合成 strips 层（终端输出的最后一道门）。
    空红框症状 = widget 已更新但合成层无文本；此测试锁死 widget -> compositor 链路：
    yolo_on 激活时 strip 文本含 'YOLO Mode'，yolo_off 后不含。"""
    from src.permissions import yolo_off, yolo_on

    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test(size=(100, 24)) as pilot:
        badge = app.query_one("#yolo_badge", Static)

        def _strip_texts():
            strips = app.screen._compositor.render_strips(app.screen.size)
            return [seg.text for s in strips if s is not None for seg in s._segments if seg.text]

        assert not badge.has_class("-active")
        assert "YOLO Mode" not in "\n".join(_strip_texts())
        yolo_on(app.permission_state, app.thread_id)
        app._update_sub_title()
        await pilot.pause()
        texts = _strip_texts()
        assert "YOLO Mode" in texts  # 合成层文本存在（颜色断言不在此层，headless 脱色）
        yolo_off(app.permission_state, app.thread_id)
        app._update_sub_title()
        await pilot.pause()
        assert not badge.has_class("-active")
        assert "YOLO Mode" not in "\n".join(_strip_texts())

async def test_yolo_badge_session_switch_linkage(monkeypatch):
    """tui-ux14: 切会话联动——切到非 YOLO 会话徽章隐藏；切回 YOLO 会话重新显示。"""
    from src.permissions import yolo_on

    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        monkeypatch.setattr(commands, "finalize_turn", lambda agent, tid: None)
        yolo_on(app.permission_state, "default")
        app._update_sub_title()
        await pilot.pause()
        badge = pilot.app.query_one("#yolo_badge", Static)
        assert badge.has_class("-active")
        app._switch_session("plain-thread")
        await pilot.pause()
        assert not badge.has_class("-active")
        app._switch_session("default")
        await pilot.pause()
        assert badge.has_class("-active")


# ---------------------------------------------------------------------------
# tui-ux15：Esc 三段（prime 取消 → 取消 → 撤回）与 Ctrl+C 二次确认退出
# ---------------------------------------------------------------------------


class _EscUndoAgent(FakeAgent):
    """慢流（取消后 drain 窗口仍在）+ 可撤回 checkpoint 历史，Esc 三段测试宿主。"""

    def __init__(self):
        super().__init__(reply="")
        from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage
        self._rm = RemoveMessage
        m1, a1 = HumanMessage("问题 1", id="m1"), AIMessage("回答 1", id="m2")
        self._snaps = [
            _UndoSnap("c0", "input", [m1]),
            _UndoSnap("c1", "update", [m1, a1]),
        ]
        self._head = self._snaps[-1]
        self.updates = []
        self._drain_started = False

    def stream_events(self, *args, **kwargs):
        self._calls += 1

        class S(_FakeStream):
            interrupted = False
            interrupts = None
            output = None

            def __init__(self):
                self._items = [("messages", _FakeMsg(f"思考 {i}")) for i in range(6)]

            def interleave(self, *kinds):
                agent = self_agent
                try:
                    for item in self._items:
                        time.sleep(0.15)
                        yield item
                finally:
                    agent._drain_started = True

        self_agent = self
        return S()

    def get_state_history(self, config=None):
        return [self._head] + [s for s in reversed(self._snaps) if s is not self._head]

    def get_state(self, config):
        return self._head

    def update_state(self, config, values=None, as_node=None):
        self.updates.append((config, values, as_node))
        return config


@pytest.mark.asyncio
async def test_single_esc_does_not_cancel_active_worker():
    """tui-ux15：运行中单按 Esc 只 prime（提醒），不取消（worker 继续）。"""
    agent = _EscUndoAgent()
    app = JarvisApp(None, agent, {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "慢请求")
        await pilot.pause()
        await asyncio.sleep(0.1)
        w = app._turn_workers.get(app.thread_id)
        assert w is not None and not w.is_finished, "worker 未启动"
        app.action_cancel()  # Esc#1：prime 取消
        await pilot.pause()
        w = app._turn_workers.get(app.thread_id)
        assert w is not None and not w.is_finished, "单 Esc 不得取消 worker"
        joined = "".join(ln.text for ln in pilot.app.query_one(CopyableRichLog).lines)
        assert "已取消" not in joined


@pytest.mark.asyncio
async def test_esc_three_fast_primes_undo_survives_gate_release():
    """tui-ux15：Esc×3 快速连按（#3 门占用撤回被拒、prime 保留）→ 门释放后单 Esc 即撤回。"""
    agent = _EscUndoAgent()
    app = JarvisApp(None, agent, {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "慢请求")
        await pilot.pause()
        await asyncio.sleep(0.1)
        app.action_cancel()  # Esc#1 prime 取消
        app.action_cancel()  # Esc#2 取消（drain）+ 撤回 prime
        app.action_cancel()  # Esc#3 门占用 → 撤回被拒，prime 保留
        # 门释放（drain 收尾 finally 释门，清阶段位、保留 prime）
        # #420：有界等待收口共享 helper（与 test_goal_immediate 同族用例共用 wait_until）
        released = await wait_until(
            pilot, lambda: not app._turn_gate.is_running(app.thread_id), timeout=15.0
        )
        assert released, "drain 收尾未释门"
        app.action_cancel()  # 门开后单 Esc：隐式撤回上一轮
        joined = await _wait_for_text(pilot, "已撤回")
        assert "已撤回 1 条消息" in joined
        assert agent.updates, "门保留 prime 后单 Esc 应触发撤回"


@pytest.mark.asyncio
async def test_ctrl_c_single_primes_no_exit():
    """tui-ux15：单按 Ctrl+C 只 prime（提醒），应用不退出。"""
    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        app.action_prime_quit()
        await pilot.pause()
        assert app.is_running, "单按 Ctrl+C 不得退出"
        assert app._quit_primed_at > 0, "prime 计时应置位"


@pytest.mark.asyncio
async def test_ctrl_c_double_exits():
    """tui-ux15：1.5s 内连按两次 Ctrl+C 才退出（action_quit 生效）。"""
    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        app.action_prime_quit()  # Ctrl+C #1 prime
        await pilot.pause()
        assert app.is_running
        app.action_prime_quit()  # Ctrl+C #2（窗口内）→ 退出
        await pilot.pause()
        assert not app.is_running, "窗口内双按 Ctrl+C 应退出"


@pytest.mark.asyncio
async def test_ctrl_c_expired_prime_reprimes_not_exit():
    """tui-ux15：prime 过期后按 Ctrl+C 重新 prime（不退出、计时刷新）。"""
    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        app._quit_primed_at = time.monotonic() - 2.0  # 窗口已过期
        app.action_prime_quit()
        await pilot.pause()
        assert app.is_running, "过期 prime 按下应重新 prime，不退出"
        assert app._quit_primed_at > 0, "重新 prime 应刷新计时"


class _CompactBlockModel:
    """tui-ux15：compact 期间阻塞直到测试放行（用于持有回合门做生命周期断言）。"""

    def __init__(self, release: "threading.Event"):
        self._release = release

    def invoke(self, msgs):
        from langchain_core.messages import AIMessage
        self._release.wait(20)
        return AIMessage(content="摘要：完成了任务")


class _CompactGateAgent(FakeAgent):
    """tui-ux15：带模型与状态的 FakeAgent（/compact 门控生命周期用）。"""

    def __init__(self):
        super().__init__()
        self._release = threading.Event()
        self.updated = None
        self._jarvis_model = _CompactBlockModel(self._release)

    def get_state(self, config=None):
        from langchain_core.messages import AIMessage, HumanMessage
        msgs = [
            HumanMessage("你好"),
            AIMessage("您好"),
            HumanMessage("做任务 A"),
            AIMessage("任务 A 完成"),
        ]

        class _Head:
            values = {"messages": msgs}

        return _Head()

    def update_state(self, config, values, as_node=None):
        self.updated = (config, values, as_node)
        return {}


@pytest.mark.asyncio
async def test_compact_gated_in_tui():
    """tui-ux15：/compact 走门控 worker（提交即加门、模型完成前持门、完成释门）。"""
    agent = _CompactGateAgent()
    app = JarvisApp(None, agent, {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "/compact")
        deadline = time.monotonic() + 15
        while not app._turn_gate.is_running(app.thread_id) and time.monotonic() < deadline:
            await pilot.pause()
            await asyncio.sleep(0.05)
        assert app._turn_gate.is_running(app.thread_id), "/compact 应立即加门"
        agent._release.set()
        deadline = time.monotonic() + 15
        while app._turn_gate.is_running(app.thread_id) and time.monotonic() < deadline:
            await pilot.pause()
            await asyncio.sleep(0.05)
        assert not app._turn_gate.is_running(app.thread_id), "门应在 /compact 完成后释放"
        assert agent.updated is not None, "compact 成功应写回状态"
        joined = "".join(ln.text for ln in pilot.app.query_one(CopyableRichLog).lines)
        assert "已压缩上下文" in joined


@pytest.mark.asyncio
async def test_doctor_command_opens_scrollable_report_modal(monkeypatch):
    """tui-ux21: /doctor 长诊断报告进可滚动 ReportModal，不写 #messages 日志区。

    报障根因：报告整份写进贴底 RichLog，上半截被顶出视区、新消息一来沉入
    scrollback；修复后报告进独立可滚动模态，日志区只剩一行「正在执行 /doctor…」；
    Esc 关闭焦点回输入框，第二次单次 Enter 关模态（默认焦点关闭按钮，tui-ux8 同族）。
    """

    def fake_dispatch(agent, thread_id, command, sched=None, permission_state=None):
        assert command == "/doctor"
        body = "Report" + chr(10) + chr(10).join(f"line-{i:03d}" for i in range(60))
        return body, None, None

    monkeypatch.setattr(commands, "dispatch_command", fake_dispatch)
    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        # 第一次：/doctor 后推出 ReportModal
        await _type_and_enter(pilot, "/doctor")
        for _ in range(40):
            if isinstance(app.screen, ReportModal):
                break
            await asyncio.sleep(0.05)
        assert isinstance(app.screen, ReportModal), "/doctor 后应推出 ReportModal"
        # 报告正文在模态内、不写日志区
        content = app.screen.query_one("#report_content", Static)
        assert "line-042" in str(content.render())
        log = pilot.app.query_one(CopyableRichLog)
        joined = "".join(ln.text for ln in log.lines)
        assert "line-042" not in joined, "报告正文不应写入 #messages"
        assert "正在执行 /doctor" in joined
        # Esc 关模态，焦点回输入框
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, ReportModal)
        assert pilot.app.focused is pilot.app.query_one("#input", JarvisTextArea)
        # 第二次：单次 Enter 关模态（默认焦点关闭按钮）
        await _type_and_enter(pilot, "/doctor")
        for _ in range(40):
            if isinstance(app.screen, ReportModal):
                break
            await asyncio.sleep(0.05)
        assert isinstance(app.screen, ReportModal)
        await pilot.press("enter")
        await pilot.pause()
        assert not isinstance(app.screen, ReportModal), "Enter 应能关模态"

# ---------------------------------------------------------------------------
# side-chat 工单02：[SIDE] 副标题 + 输入框 SIDE 徽章 + 侧栏 前缀
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_side_badge_reflects_state():
    """side-chat 工单02：side 线程输入框显示 SIDE 徽章 + [SIDE] 副标题；side_close 后隐藏。"""
    from src.permissions import side_close, side_open

    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}}, thread_id="tside")
    async with app.run_test() as pilot:
        badge = pilot.app.query_one("#side_badge", Static)
        side_open(app.permission_state, "tside", "tmain")
        app._update_sub_title()
        await pilot.pause()
        assert badge.has_class("-active")
        assert "SIDE" in badge.content
        # #319/D6: SIDE=warning 族（bold yellow，Text 内嵌命名色，yolo 同族模式）
        assert badge.content.style == "bold yellow"
        assert badge.size.height >= 1  # 内容区不塌 0（yolo 徽章同族回归）
        assert "[SIDE]" in app.sub_title
        side_close(app.permission_state, "tside")
        app._update_sub_title()
        await pilot.pause()
        assert not badge.has_class("-active")
        assert badge.content == ""
        assert "[SIDE]" not in app.sub_title


@pytest.mark.asyncio
async def test_session_sidebar_side_prefix():
    """side-chat 工单02：侧栏 side 线程标签加 前缀；旧签名（None）不崩且无前缀；主线不被误标。"""
    from src.permissions import side_open

    app = JarvisApp(
        None,
        _SidebarAgent(["main", "side-a"]),
        {"default": "ask", "tools": {}},
        thread_id="main",
    )
    async with app.run_test() as pilot:
        sidebar = pilot.app.query_one("#session_sidebar", SessionSidebar)
        sidebar.refresh_sessions(app.agent, "main")  # 旧签名兼容：permission_state 缺省 None
        labels = [str(sidebar.get_option_at_index(i).prompt) for i in range(sidebar.option_count)]
        assert "◇ " not in "".join(labels)
        side_open(app.permission_state, "side-a", "main")
        app._refresh_session_sidebar()
        labels = [str(sidebar.get_option_at_index(i).prompt) for i in range(sidebar.option_count)]
        joined = "\n".join(labels)
        assert "◇ side-a" in joined
        assert "◇ main" not in joined  # 主线不被误标


@pytest.mark.asyncio
async def test_side_badge_session_switch_linkage():
    """side-chat 工单02 + #50：徽章判据 = pane 显隐判据（主线有 side 开着即亮）。

    #50 后主 pane 恒绑主线 tid（切会话不再把 side tid adopt 进主 pane），
    旧语义「切回主线即隐藏」失效——改断言：side_open 后徽章亮（主/侧会话均亮），
    side_close 后才灭（徽章与 50/50 右 pane 显隐同源）。"""
    from src.permissions import side_close, side_open

    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        badge = pilot.app.query_one("#side_badge", Static)
        assert not badge.has_class("-active")  # 无 side 登记
        side_open(app.permission_state, "tside", "default")
        app._update_sub_title()
        await pilot.pause()
        assert badge.has_class("-active")  # #50：主线有 side 开着即亮（pane 显隐同源）
        app._switch_session("tside")
        await pilot.pause()
        assert badge.has_class("-active")
        app._switch_session("default")
        await pilot.pause()
        assert badge.has_class("-active")  # #50：回到主线 side 仍开着 -> 保持亮
        side_close(app.permission_state, "tside")
        app._update_sub_title()
        await pilot.pause()
        assert not badge.has_class("-active")


# ---------------------------------------------------------------------------
# issue-10：审批弹窗异常销毁时 HITL 等待兜底（回合不再永久挂起）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_permission_modal_loss_rescues_hang():
    """issue-10 红灯测试：审批弹窗被异常销毁（Textual 丢弃 result callback）时，
    _wait_modal_dismiss 在 3s 内以 None 解决（等待方认领，回合安全放弃）。

    修复前：App.pop_screen() 只丢弃回调从不触发 → done.wait() 永不置位，
    wait_for 超时（红灯）；回合 worker 卡在 HITL resume、turn gate 持续占用。
    """
    intr = _FakeInterrupt("execute", {"command": "whoami"})
    app = JarvisApp(
        None,
        FakeAgent(reply="approved-echo", interrupted=True, interrupts=[intr]),
        {"default": "ask", "tools": {}},
    )
    async with app.run_test() as pilot:
        await _type_and_enter(pilot, "跑命令")
        await pilot.pause()
        await asyncio.sleep(0.2)
        await pilot.pause()
        assert isinstance(app.screen, PermissionModal), "首个审批弹窗未打开"

        # 第二个 _wait_modal_dismiss（带 on_lost 兜底的新接线）。
        # 正常流程由 streaming.collect_interrupt_decisions 用 from_action 构造
        # ToolInvocation 传给 _wait_modal_dismiss；这里复刻同一入口契约。
        inv = commands.ToolInvocation.from_action(intr.value["action_requests"][0])
        task = asyncio.create_task(app._wait_modal_dismiss(inv))
        await pilot.pause()
        assert isinstance(app.screen, PermissionModal), "第二个弹窗未打开"

        # 异常销毁：pop 丢弃 result callback 不触发 → on_unmount 兜底认领 None
        app.pop_screen()
        result = await asyncio.wait_for(task, timeout=3)
        assert result is None, "异常销毁后等待方未在 3s 内解决（回合将永久挂起）"


@pytest.mark.asyncio
async def test_wait_modal_dismiss_timeout_auto_rejects(monkeypatch):
    """#378 AC3：审批超时（permission_state 注入 0.2s 小超时）→ _wait_modal_dismiss
    自动拒绝 + 通知（有界等待：超时机制本身即被测对象，非同步用 sleep）。

    #420：观察点改为「push 事件记录」——CI 高负载下单次 pilot.pause()（Textual
    wait_for_idle 墙钟预算最大 1s）可超过 0.2s 超时，超时自动拒绝已把 modal pop，
    断言 isinstance(app.screen, ...) 间歇红。push 记录在超时计时器启动前写入
    （生产代码 push_screen 先于 wait_for），对负载免疫；自动拒绝 + 通知断言不变
    （语义红线 #378 AC3）。失败消息附 screen 栈诊断（AC③）。
    """
    intr = _FakeInterrupt("execute", {"command": "whoami"})
    app = JarvisApp(
        None,
        FakeAgent(reply="x", interrupted=True, interrupts=[intr]),
        {"default": "ask", "tools": {}, "approval_timeout_seconds": 0.2},
    )
    notified: list = []
    app.notify = lambda message, **kw: notified.append(message)
    inv = commands.ToolInvocation.from_action(intr.value["action_requests"][0])
    # #420：包装 push_screen 记录弹窗 push 事件（monkeypatch 测试内局部、自动还原）
    pushed: list = []
    real_push = app.push_screen
    monkeypatch.setattr(
        app,
        "push_screen",
        lambda screen, *a, **kw: (pushed.append(screen), real_push(screen, *a, **kw))[1],
    )
    async with app.run_test() as pilot:
        task = asyncio.create_task(app._wait_modal_dismiss(inv))
        # 有界等待至弹窗被 push（共享 helper，test_goal_immediate 同族复用）
        opened = await wait_until(
            pilot,
            lambda: any(isinstance(s, PermissionModal) for s in pushed),
            timeout=10.0,
        )
        assert opened, (
            f"审批弹窗未打开（pushed={[type(s).__name__ for s in pushed]}，{screen_diag(app)}）"
        )
        result = await asyncio.wait_for(task, timeout=5)
        assert result == {"decision": "reject"}, "超时未自动拒绝"
        assert any("审批超时" in m for m in notified), "超时无通知"
        await pilot.pause()


@pytest.mark.asyncio
async def test_guard_notifier_lifecycle():
    """#347 守卫降噪：on_mount 登记守卫通知器、卸载注销；toast 走 markup=False。"""
    from src import resilience

    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    async with app.run_test() as pilot:
        assert app._guard_notify in resilience._guard_notifiers, "on_mount 未登记守卫通知器"
        calls = []
        app.notify = lambda message, **kw: calls.append((message, kw))
        app._guard_notify("[守卫] execute 已近似连发 4 次", "t1")
        assert calls and calls[0][0].startswith("[守卫]")
        # [守卫] 方括号前缀必须走纯文本通道（Rich markup 解析会炸/吞字）
        assert calls[0][1].get("markup") is False
        await pilot.pause()
    assert app._guard_notify not in resilience._guard_notifiers, "卸载未注销守卫通知器"
