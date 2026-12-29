"""#316（#300 方案 A）：TUI 回合门 / 插队双通道分离的路由契约。

双通道语义（各表其义）：
- gated 命令（/replay /undo /use /compact /dream /model）回合中 → **独立回合队列**
  （TurnGate 命令 FIFO，**重发语义**：回合结束后重投执行），**不进**插队 registry；
- 普通消息回合中 → **插队 registry**（JumpInRegistry，**注入语义**：
  MessageQueueJumpInMiddleware before_model drain 进当前回合），零变化；
- 门释放重投：**命令队首优先**，其后才是 registry 队首（跨通道 = 命令优先）。

本文件只钉双通道路由本身；面板/点击撤回/切会话集成见 tests/test_tui_jump_queue.py，
回合串行化见 tests/test_tui_turn_gate.py，gated 命令端到端执行见 tests/test_tui.py。
全部用例以「手动持门禁」构造确定性状态（不依赖 drain 时序，无竞态）。
"""
import pytest

from src.tui import JarvisApp
from tests.test_tui import FakeAgent

# 六 gated 命令（slash_policy TUI_GATE 集；带最小参数以贴近真实提交形态）
GATED_CMDS = ("/replay cid123", "/undo", "/use foo", "/compact", "/dream", "/model")


@pytest.mark.asyncio
async def test_gated_commands_do_not_enter_jump_in_registry():
    """#316：回合中六 gated 命令全进命令队列、零进插队 registry。

    旧合并态把 gated 命令 push 进 registry → 被 MessageQueueJumpInMiddleware
    before_model 当纯文本注入当前回合（而非回合结束后作为命令重执行）——本测试钉死修复。
    """
    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    tid = app.thread_id
    app._turn_gate.try_start(tid, "placeholder")  # 持门禁（不起 worker，仅占门）
    try:
        async with app.run_test() as pilot:
            for cmd in GATED_CMDS:
                app._handle_user_message(cmd)  # 门持有 → 路由进命令队列（不触 widget/分发）
            await pilot.pause()
            # 零进插队缓存 registry
            assert app._queue.count(tid) == 0, "gated 命令不得进插队缓存 registry"
            # 全进命令队列（FIFO 保序）
            assert app._turn_gate.queued_texts(tid) == list(GATED_CMDS)
    finally:
        app._turn_gate.release(tid)
    assert app.agent._calls == 0, "门持有时不应触发流式/分发"


@pytest.mark.asyncio
async def test_normal_message_still_enters_jump_in_registry():
    """#316 不变量 1：普通消息回合中仍进插队 registry（注入语义、零变化），
    且**不**进命令队列（双通道分离的普通消息侧）。"""
    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    tid = app.thread_id
    app._turn_gate.try_start(tid, "placeholder")  # 持门禁
    try:
        async with app.run_test() as pilot:
            app._handle_user_message("普通消息")  # 非 slash → 路由进 registry
            await pilot.pause()
            assert app._queue.count(tid) == 1, "普通消息应进插队缓存 registry"
            assert app._queued_messages == [(tid, "普通消息")]
            assert app._turn_gate.queued_count(tid) == 0, "普通消息不得进命令队列"
    finally:
        app._turn_gate.release(tid)


@pytest.mark.asyncio
async def test_release_redispatches_command_head_before_registry():
    """#316：门释放重投——命令队首优先（重发语义），命令队列排空后才轮到你 registry 队首。

    以 spy 替换 _handle_user_message 记录重投（不真执行，避免 gated 命令副作用），
    模拟「回合1结束 → 命令回合 → 回合2结束」的连续收尾次序。
    """
    app = JarvisApp(None, FakeAgent(), {"default": "ask", "tools": {}})
    tid = app.thread_id
    calls: list[str] = []
    app._handle_user_message = lambda raw, **kw: calls.append(raw)  # spy：只记录不执行
    app._turn_gate.try_start(tid, "placeholder")  # 回合1 持门禁
    app._turn_gate.try_start(tid, "/model")  # gated 命令 → 命令队列
    app._queue.push(tid, "第二条")  # 普通消息 → 插队 registry

    async with app.run_test():
        # 回合1 结束：命令队首优先重投；registry 队首本轮不动
        app._release_turn_gate(tid)
        assert calls == ["/model"], "命令应被优先重投"
        assert app._turn_gate.queued_count(tid) == 0, "命令队首应已弹出"
        assert app._queue.count(tid) == 1, "registry 队首本轮不得重投（命令优先）"

        # 模拟命令回合起→收：重新持门禁后再释放 → 命令队列空 → registry 队首重投
        app._turn_gate.try_start(tid, "/model")
        app._release_turn_gate(tid)
        assert calls == ["/model", "第二条"], "命令排空后应重投 registry 队首"
        assert app._queue.count(tid) == 0, "registry 队首应已消费"