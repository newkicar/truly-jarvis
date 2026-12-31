"""#364 后台子代理 + resume 追问测试。

覆盖 issue #364 验收口径（AC①-⑤）：
- AC① background=true 立即返回任务 id；完成结果经 jump_in 注入主会话（脚本化子代理）
- AC② resume_id 追问续接同一子线程（携带历史；子代理收到追问内容）
- AC③ 后台 HITL 挂起 + 通知，绝不静默放行；拒绝 → 任务以失败结果回主会话
- AC④ 并发超限返回可行动错误；会话取消/退出无僵尸线程（join 断言）
- AC⑤ background=false 委托上游 task 工具（旧行为零漂移）+ 既有套件回归

测试纪律（AGENTS.md）：自建目录（tmp_path 基 temp WinError-5 中毒史）；
同步一律 threading.Event（禁 sleep）；守护线程 join 有界超时。
"""

import json
import os
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.types import Command

from src.background_subagents import (
    STATUS_AWAITING,
    STATUS_CANCELLED,
    STATUS_DONE,
    STATUS_FAILED,
    BackgroundLimitError,
    BackgroundTaskRegistry,
    TaskToolSchema364,
    build_task_tool,
)

# ---------------------------------------------------------------------------
# 公共固件（fake 子代理图 / jump_in / checkpointer / 事件等待）
# ---------------------------------------------------------------------------

_TIMEOUT = 10.0  # 有界等待上限（CI 慢机余量；超时 = 测试失败，不盲等）

_BG_SEQ = 0


def _bg_base() -> Path:
    """#364 自建目录纪律（test_agent._agent18_base 同款：不依赖 tmp_path fixture）。"""
    global _BG_SEQ
    _BG_SEQ += 1
    base = (
        Path(tempfile.gettempdir())
        / f"jarvis_bg364_{os.getpid()}_{int(time.time() * 1000)}_{_BG_SEQ}_{uuid.uuid4().hex[:6]}"
    )
    os.makedirs(base / "jh")
    os.makedirs(base / "vault")
    os.makedirs(base / "memory")
    return base


def _wait(event: threading.Event) -> bool:
    return event.wait(_TIMEOUT)


class _FakeInner:
    """脚本化子代理图：invoke 按序返回预设结果；记录全部 (input, cfg) 调用。

    脚本项 = dict（直接返回）或 callable(input, cfg) → dict（门控/断言用）。
    """

    def __init__(self, script):
        self._script = list(script)
        self.calls: list = []
        self._lock = threading.Lock()

    def invoke(self, inp, cfg=None):
        with self._lock:
            self.calls.append((inp, cfg))
            idx = len(self.calls) - 1
        if idx >= len(self._script):
            raise AssertionError(
                f"FakeInner 调用次数超出脚本（{len(self._script)} 次封顶，第 {idx + 1} 次）"
            )
        item = self._script[idx]
        return item(inp, cfg) if callable(item) else item


class _FakeJumpIn:
    """jump_in 注入通道假件：记录 (tid, msg)；push 即置事件（完成注入等待用）。"""

    def __init__(self):
        self.pushed: list = []
        self.event = threading.Event()
        self._lock = threading.Lock()

    def push(self, tid: str, msg: str) -> int:
        with self._lock:
            self.pushed.append((tid, msg))
        self.event.set()
        return 1


class _FakeCheckpointer:
    """purge 调用记录假件（cancel 清理子线程断言用）。"""

    def __init__(self):
        self.purged: list = []

    def purge_thread(self, tid: str) -> None:
        self.purged.append(tid)


def _mk_registry(
    *,
    inner=None,
    wrappers=None,
    jump=None,
    cp=None,
    max_bg=2,
    pstate=None,
    on_event=None,
    on_approval=None,
) -> BackgroundTaskRegistry:
    if wrappers is None:
        if inner is None:
            inner = _FakeInner([{"messages": [AIMessage(content="ok")]}])
        wrappers = {"researcher": SimpleNamespace(inner=inner)}
    return BackgroundTaskRegistry(
        max_background=max_bg,
        wrappers=wrappers,
        checkpointer=cp,
        jump_in_registry=jump,
        permission_state=pstate if pstate is not None else {"thread_id": "main-tid"},
        on_event=on_event,
        on_approval=on_approval,
    )


def _terminal_eventer(done_ids=None):
    """on_event 工厂：终结态（done/failed/cancelled）置事件。"""
    ev = threading.Event()

    def cb(task, status):
        if status in (STATUS_DONE, STATUS_FAILED, STATUS_CANCELLED):
            if done_ids is None or task.task_id in done_ids:
                ev.set()

    return ev, cb


def _join_dead(task, timeout=_TIMEOUT):
    """AC④ 无僵尸线程：运行器线程有界 join 后必须已退出。"""
    t = task._thread
    assert t is not None
    t.join(timeout)
    assert not t.is_alive(), f"后台线程 {t.name} 未退出（僵尸）"


def _no_bg_threads_left():
    return [t for t in threading.enumerate() if t.name.startswith("jarvis-bg-")]


# ---------------------------------------------------------------------------
# AC① 完成 + 注入；AC④ 超限；AC③④ HITL 挂起/拒绝/取消
# ---------------------------------------------------------------------------


def test_bg_task_completes_and_injects_result():
    """AC①：background 任务完成 → 结果经 jump_in 注入主会话；子线程 id 与同步路径区分。"""
    jump = _FakeJumpIn()
    inner = _FakeInner([{"messages": [AIMessage(content="研究完成：42")]}])
    ev, cb = _terminal_eventer()
    reg = _mk_registry(inner=inner, jump=jump, on_event=cb)
    task = reg.submit(main_tid="main-tid", subagent_name="researcher", description="查 X")
    assert _wait(ev)
    assert task.status == STATUS_DONE
    assert task.result_text == "研究完成：42"
    # 子线程 id = {main}:sub:{name}:bg:{task_id}（区别于同步 {main}:sub:{name}）
    assert task.sub_tid == "main-tid:sub:researcher:bg:bg-1"
    assert task.resume_of is None
    # 注入断言：主线 tid + 文案含任务 id 与结果
    assert len(jump.pushed) == 1
    tid, msg = jump.pushed[0]
    assert tid == "main-tid"
    assert "bg-1" in msg and "研究完成：42" in msg
    _join_dead(task)


def test_bg_limit_enforced_with_actionable_error():
    """AC④：并发超限 → BackgroundLimitError 含可行动指引（等待/取消/调配置）。"""
    entered = threading.Event()
    release = threading.Event()

    def _block(inp, cfg):
        entered.set()
        release.wait(_TIMEOUT)
        return {"messages": [AIMessage(content="released")]}

    inner = _FakeInner([_block])
    reg = _mk_registry(inner=inner, max_bg=1)
    t1 = reg.submit(main_tid="main-tid", subagent_name="researcher", description="first")
    assert _wait(entered)
    with pytest.raises(BackgroundLimitError) as ei:
        reg.submit(main_tid="main-tid", subagent_name="researcher", description="second")
    msg = str(ei.value)
    assert "并发已达上限" in msg
    assert "max_background=1" in msg
    assert "jarvis.json" in msg  # 可行动：指出配置旋钮
    # 超限提交不占任务位
    assert reg.task_ids() == ["bg-1"]
    release.set()
    _join_dead(t1)


def test_bg_unknown_subagent_lists_available():
    """AC④：不存在的子代理名 → 可行动错误列出可用类型。"""
    reg = _mk_registry()
    with pytest.raises(BackgroundLimitError) as ei:
        reg.submit(main_tid="m", subagent_name="nope", description="x")
    assert "nope" in str(ei.value) and "researcher" in str(ei.value)


def test_bg_depth_guard_blocks_nested_submit():
    """深度 1：运行器上下文内再提交后台任务 → 拒绝（嵌套构造上不可能，守卫双保险）。"""
    import src.background_subagents as bgs

    reg = _mk_registry()
    token = bgs._bg_depth.set(1)
    try:
        with pytest.raises(BackgroundLimitError) as ei:
            reg.submit(main_tid="m", subagent_name="researcher", description="nested")
        assert "深度上限" in str(ei.value)
        assert reg.task_ids() == []
    finally:
        bgs._bg_depth.reset(token)


def test_bg_approval_suspend_then_approve():
    """AC③：HITL 挂起（awaiting_approval + 通知）→ 放行后 resume 完成；绝不静默放行。"""
    payload = {"action_requests": [{"name": "execute", "args": {"command": "dir"}}]}
    asked = threading.Event()
    captured: dict = {}

    def on_approval(task, pl):
        captured["payload"] = pl
        asked.set()

    inner = _FakeInner(
        [
            lambda inp, cfg: {"messages": [], "__interrupt__": [SimpleNamespace(value=payload)]},
            {"messages": [AIMessage(content="审批后完成")]},
        ]
    )
    ev, cb = _terminal_eventer()
    reg = _mk_registry(inner=inner, on_event=cb, on_approval=on_approval)
    task = reg.submit(main_tid="main-tid", subagent_name="researcher", description="跑 dir")
    assert _wait(asked)
    assert task.status == STATUS_AWAITING
    # requester 补齐（审批卡展示请求方子代理；①c 放弃=拒绝语义依赖）
    assert captured["payload"]["requester"]["subagent_name"] == "researcher"
    assert task.approval_payload["requester"]["subagent_name"] == "researcher"
    # 挂起期间未放行：任务保持 awaiting（运行器阻塞在 Event 上）
    assert task.status == STATUS_AWAITING
    assert task._thread.is_alive()
    assert reg.resolve_approval(task.task_id, {"decisions": [{"type": "approve"}]})
    assert _wait(ev)
    assert task.status == STATUS_DONE
    assert task.result_text == "审批后完成"
    # 第二次调用 = Command(resume=...)（镜像同步路径恢复语义）
    assert isinstance(inner.calls[1][0], Command)
    _join_dead(task)


def test_bg_approval_reject_fails_task_back_to_main():
    """AC③：用户拒绝 → 任务以失败结果回主会话（注入文案含拒绝语义）。"""
    jump = _FakeJumpIn()
    payload = {"action_requests": [{"name": "write_file", "args": {"file_path": "/w/a.txt"}}]}
    asked = threading.Event()
    inner = _FakeInner(
        [
            lambda inp, cfg: {"messages": [], "__interrupt__": [SimpleNamespace(value=payload)]},
            {"messages": [AIMessage(content="不应被采用的输出")]},
        ]
    )
    ev, cb = _terminal_eventer()
    reg = _mk_registry(
        inner=inner,
        jump=jump,
        on_event=cb,
        on_approval=lambda t, pl: asked.set(),
    )
    task = reg.submit(main_tid="main-tid", subagent_name="researcher", description="写文件")
    assert _wait(asked)
    assert reg.reject_approval(task.task_id)
    assert _wait(ev)
    assert task.status == STATUS_FAILED
    assert task.error == "用户拒绝"
    # 拒绝结果回主会话：失败标记文案（不是子代理输出）
    assert len(jump.pushed) == 1
    _tid, msg = jump.pushed[0]
    assert "拒绝" in msg and "不应被采用的输出" not in msg
    _join_dead(task)


def test_bg_approval_no_handler_stays_pending_and_cancel_wakes():
    """AC③/④：无审批面 = 挂起等待（绝不静默放行）；cancel_session 唤醒 + 清子线程 + 不注入。"""
    jump = _FakeJumpIn()
    cp = _FakeCheckpointer()
    asked = threading.Event()
    cancelled = threading.Event()

    def on_event(t, s):
        if s == "awaiting_approval":
            asked.set()
        elif s == STATUS_CANCELLED:
            cancelled.set()

    inner = _FakeInner(
        [
            lambda inp, cfg: {
                "messages": [],
                "__interrupt__": [
                    SimpleNamespace(value={"action_requests": [{"name": "execute", "args": {"command": "x"}}]})
                ],
            }
        ]
    )
    reg = _mk_registry(inner=inner, jump=jump, cp=cp, on_event=on_event)
    task = reg.submit(main_tid="main-tid", subagent_name="researcher", description="x")
    assert _wait(asked)
    assert task.status == STATUS_AWAITING
    assert task._thread.is_alive()  # 阻塞等裁决（无审批面 → 永不静默继续）
    assert reg.cancel_session("main-tid") == 1
    assert _wait(cancelled)
    assert task.status == STATUS_CANCELLED
    _join_dead(task)  # AC④ 无僵尸线程
    assert cp.purged == [task.sub_tid]  # 子线程 checkpoint 清理
    assert jump.pushed == []  # 取消结果不注入（会话已结束/删除）
    # 重复决策无效（终态拒绝）
    assert reg.resolve_approval(task.task_id, {"decisions": [{"type": "approve"}]}) is False


def test_bg_cancel_running_task_cooperative_exit():
    """AC④：运行中取消 = 协作退出（进行中调用跑完即退），不注入、清子线程。"""
    jump = _FakeJumpIn()
    cp = _FakeCheckpointer()
    entered = threading.Event()
    release = threading.Event()

    def _block(inp, cfg):
        entered.set()
        release.wait(_TIMEOUT)
        return {"messages": [AIMessage(content="late")]}

    inner = _FakeInner([_block])
    cancelled = threading.Event()
    reg = _mk_registry(
        inner=inner,
        jump=jump,
        cp=cp,
        on_event=lambda t, s: cancelled.set() if s == STATUS_CANCELLED else None,
    )
    task = reg.submit(main_tid="main-tid", subagent_name="researcher", description="long")
    assert _wait(entered)
    assert reg.cancel_session("main-tid") == 1
    assert _wait(cancelled)
    assert task.status == STATUS_CANCELLED
    release.set()  # 放行进行中的 invoke（协作退出语义）
    _join_dead(task)
    assert jump.pushed == []
    assert cp.purged == [task.sub_tid]


def test_bg_cancel_all_no_zombie_threads():
    """AC④：cancel_all（应用退出钩子）取消全部在途 + 线程清理断言。"""
    entered_count = {"n": 0}
    counter_lock = threading.Lock()
    both_entered = threading.Event()
    release = threading.Event()

    def _block(inp, cfg):
        with counter_lock:
            entered_count["n"] += 1
            n = entered_count["n"]
        if n >= 2:
            both_entered.set()
        release.wait(_TIMEOUT)
        return {"messages": [AIMessage(content="x")]}

    inner = _FakeInner([_block, _block])
    reg = _mk_registry(inner=inner, max_bg=2)
    t1 = reg.submit(main_tid="sess-a", subagent_name="researcher", description="one")
    t2 = reg.submit(main_tid="sess-b", subagent_name="researcher", description="two")
    assert _wait(both_entered)
    assert reg.cancel_all() == 2
    release.set()
    _join_dead(t1)
    _join_dead(t2)
    assert _no_bg_threads_left() == []
    assert all(t.status == STATUS_CANCELLED for t in (t1, t2))


# ---------------------------------------------------------------------------
# AC② resume_id 追问
# ---------------------------------------------------------------------------


def test_bg_resume_followup_same_sub_thread():
    """AC②：resume_id 追问续接同一子线程（checkpoint 历史载体）+ 追问内容送达子代理。"""
    jump = _FakeJumpIn()
    inner = _FakeInner(
        [
            {"messages": [AIMessage(content="first result")]},
            {"messages": [AIMessage(content="follow-up answer")]},
        ]
    )
    done1 = threading.Event()
    done2 = threading.Event()

    def on_event(t, s):
        if s == STATUS_DONE:
            (done1 if t.task_id == "bg-1" else done2).set()

    reg = _mk_registry(inner=inner, jump=jump, on_event=on_event)
    t1 = reg.submit(main_tid="main-tid", subagent_name="researcher", description="first")
    assert _wait(done1)
    t2 = reg.submit(
        main_tid="main-tid", subagent_name="researcher", description="追问?", resume_id="bg-1"
    )
    assert t2.resume_of == "bg-1"
    assert t2.sub_tid == t1.sub_tid  # 同一子线程 = 完整历史载体
    assert _wait(done2)
    assert t2.result_text == "follow-up answer"
    # 第二次 invoke：追问内容 + 同一 sub_tid（子代理收到历史的关键断言）
    second_inp, second_cfg = inner.calls[1]
    contents = [str(getattr(m, "content", "")) for m in second_inp["messages"]]
    assert any("追问?" in c for c in contents)
    assert second_cfg["configurable"]["thread_id"] == t1.sub_tid
    _join_dead(t1)
    _join_dead(t2)


def test_bg_resume_active_task_rejected():
    """AC②：在途任务不可追问 → 可行动错误（等待结束或取消）。"""
    entered = threading.Event()
    release = threading.Event()

    def _block(inp, cfg):
        entered.set()
        release.wait(_TIMEOUT)
        return {"messages": [AIMessage(content="x")]}

    inner = _FakeInner([_block])
    reg = _mk_registry(inner=inner, max_bg=1)
    t1 = reg.submit(main_tid="main-tid", subagent_name="researcher", description="first")
    assert _wait(entered)
    with pytest.raises(BackgroundLimitError) as ei:
        reg.submit(
            main_tid="main-tid", subagent_name="researcher", description="q", resume_id="bg-1"
        )
    assert "尚在运行" in str(ei.value)
    release.set()
    _join_dead(t1)


def test_bg_resume_cancelled_task_rejected():
    """AC②：已取消任务无历史可续 → 可行动错误。"""
    entered = threading.Event()
    release = threading.Event()

    def _block(inp, cfg):
        entered.set()
        release.wait(_TIMEOUT)
        return {"messages": [AIMessage(content="x")]}

    inner = _FakeInner([_block])
    reg = _mk_registry(inner=inner)
    t1 = reg.submit(main_tid="main-tid", subagent_name="researcher", description="first")
    assert _wait(entered)
    reg.cancel_session("main-tid")
    release.set()
    _join_dead(t1)
    with pytest.raises(BackgroundLimitError) as ei:
        reg.submit(
            main_tid="main-tid", subagent_name="researcher", description="q", resume_id="bg-1"
        )
    assert "已取消" in str(ei.value)


def test_bg_resume_unknown_id_lists_known():
    """AC②：未知 resume_id → 错误列出已知任务 id（可行动）。"""
    done1 = threading.Event()
    inner = _FakeInner([{"messages": [AIMessage(content="r1")]}])
    reg = _mk_registry(
        inner=inner,
        on_event=lambda t, s: done1.set() if s == STATUS_DONE else None,
    )
    t1 = reg.submit(main_tid="main-tid", subagent_name="researcher", description="first")
    assert _wait(done1)
    with pytest.raises(BackgroundLimitError) as ei:
        reg.submit(
            main_tid="main-tid", subagent_name="researcher", description="q", resume_id="bg-99"
        )
    msg = str(ei.value)
    assert "bg-99" in msg and "bg-1" in msg
    _join_dead(t1)


# ---------------------------------------------------------------------------
# AC⑤/① task 工具代理（同步委托零漂移 + 后台 ack + tid 解析）
# ---------------------------------------------------------------------------


class _FakeOrigTool:
    """上游 task 工具假件：func 记录调用并返回固定标记。"""

    def __init__(self):
        self.calls: list = []
        self.description = "orig task description"

    def func(self, description, subagent_type, runtime):
        self.calls.append((description, subagent_type, runtime))
        return "SYNC_RESULT"

    coroutine = None


def test_task_tool_sync_path_delegates_verbatim():
    """AC⑤：background=false 且无 resume_id → 逐字委托上游工具，不占后台名额。"""
    orig = _FakeOrigTool()
    reg = _mk_registry()
    tool = build_task_tool(registry=reg, orig_tool=orig, permission_state={"thread_id": "m"})
    out = tool.invoke({"description": "do X", "subagent_type": "researcher"})
    assert out == "SYNC_RESULT"
    assert orig.calls == [("do X", "researcher", None)]
    assert reg.task_ids() == []  # 同步路径零后台足迹


def test_task_tool_background_returns_ack_and_injects():
    """AC①：background=true 立即返回任务 id ack；完成结果注入主会话。"""
    jump = _FakeJumpIn()
    inner = _FakeInner([{"messages": [AIMessage(content="bg result")]}])
    reg = _mk_registry(inner=inner, jump=jump)
    orig = _FakeOrigTool()
    tool = build_task_tool(
        registry=reg, orig_tool=orig, permission_state={"thread_id": "main-tid"}
    )
    out = tool.invoke(
        {"description": "async job", "subagent_type": "researcher", "background": True}
    )
    assert "后台任务已启动" in out and "bg-1" in out
    assert orig.calls == []  # 后台路径不走同步委托
    t = reg.get("bg-1")
    assert t is not None and t.main_tid == "main-tid"
    assert _wait(jump.event)
    assert jump.pushed[0][0] == "main-tid"
    assert "bg result" in jump.pushed[0][1]
    _join_dead(t)


def test_task_tool_background_without_tid_actionable_error():
    """AC①：无法确定主会话 thread（三级回落全空）→ 可行动错误文本，不炸图。"""
    from src.jump_in_queue import set_current_thread_id

    set_current_thread_id(None)
    try:
        reg = _mk_registry()
        tool = build_task_tool(registry=reg, orig_tool=_FakeOrigTool(), permission_state={})
        out = tool.invoke(
            {"description": "x", "subagent_type": "researcher", "background": True}
        )
        assert "无法确定当前会话 thread" in out
        assert reg.task_ids() == []
    finally:
        set_current_thread_id(None)


def test_task_tool_runtime_config_tid_priority():
    """tid 解析优先级：runtime.config > ContextVar > 共享键（fail-safe 链）。"""
    from src.jump_in_queue import set_current_thread_id

    set_current_thread_id(None)
    try:
        reg = _mk_registry()
        tool = build_task_tool(
            registry=reg,
            orig_tool=_FakeOrigTool(),
            permission_state={"thread_id": "shared-tid"},
        )
        rt = SimpleNamespace(config={"configurable": {"thread_id": "rt-tid"}})
        # #377 起第 4 位置参数为 worktree（schema 新字段）——runtime 显式关键字传
        out = tool.func("d", "researcher", True, None, runtime=rt)
        assert "bg-1" in out
        assert reg.get("bg-1").main_tid == "rt-tid"  # runtime.config 优先于共享键
        _join_dead(reg.get("bg-1"))
    finally:
        set_current_thread_id(None)


def test_task_tool_resume_via_tool():
    """AC②（工具面）：resume_id 经工具提交 → 新任务续接同一子线程。"""
    inner = _FakeInner(
        [
            {"messages": [AIMessage(content="r1")]},
            {"messages": [AIMessage(content="r2")]},
        ]
    )
    done1 = threading.Event()
    done2 = threading.Event()

    def on_event(t, s):
        if s == STATUS_DONE:
            (done1 if t.task_id == "bg-1" else done2).set()

    reg = _mk_registry(inner=inner, on_event=on_event)
    tool = build_task_tool(registry=reg, orig_tool=_FakeOrigTool(), permission_state={"thread_id": "m"})
    out1 = tool.invoke(
        {"description": "first", "subagent_type": "researcher", "background": True}
    )
    assert "bg-1" in out1
    assert _wait(done1)
    out2 = tool.invoke(
        {"description": "follow?", "subagent_type": "researcher", "resume_id": "bg-1"}
    )
    assert "bg-2" in out2
    assert reg.get("bg-2").sub_tid == reg.get("bg-1").sub_tid
    assert _wait(done2)
    _join_dead(reg.get("bg-1"))
    _join_dead(reg.get("bg-2"))


def test_task_tool_schema_exposes_new_params():
    """工具入参 schema：上游两字段 + background/resume_id（默认值语义正确）。"""
    fields = TaskToolSchema364.model_fields
    assert {"description", "subagent_type", "background", "resume_id"} <= set(fields)
    assert fields["background"].default is False
    assert fields["resume_id"].default is None


def test_task_tool_limit_error_returns_text_not_raise():
    """AC④（工具面）：超限错误转可行动文本返回（不炸图）。"""
    entered = threading.Event()
    release = threading.Event()

    def _block(inp, cfg):
        entered.set()
        release.wait(_TIMEOUT)
        return {"messages": [AIMessage(content="x")]}

    inner = _FakeInner([_block])
    reg = _mk_registry(inner=inner, max_bg=1)
    tool = build_task_tool(registry=reg, orig_tool=_FakeOrigTool(), permission_state={"thread_id": "m"})
    t1 = tool.invoke(
        {"description": "first", "subagent_type": "researcher", "background": True}
    )
    assert "bg-1" in t1
    assert _wait(entered)
    out2 = tool.invoke(
        {"description": "second", "subagent_type": "researcher", "background": True}
    )
    assert "并发已达上限" in out2  # 文本返回（非异常）
    release.set()
    _join_dead(reg.get("bg-1"))


# ---------------------------------------------------------------------------
# 装配集成：build_agent 挂 registry + task 工具同名替换
# ---------------------------------------------------------------------------


class _TaskCapturingFake(BaseChatModel):
    """bind_tools 捕获假模型（验证模型可见面只有一个 task 工具且含新参数）。"""

    captured: list = []

    def bind_tools(self, tools, **kwargs):
        self.captured = list(tools)
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])

    @property
    def _llm_type(self) -> str:
        return "task-capturing-fake"


def test_build_agent_wires_background_registry_and_task_tool(monkeypatch):
    """build_agent：registry 挂载 + wrappers 齐备 + task 工具同名替换（含新参数）。

    模型可见面经 invoke 捕获（factory 在 request 期调 model.bind_tools(final_tools)，
    build 期不绑定；final 列表 = ToolNode.tools_by_name 值 = 后注册者胜的合并结果）。
    """
    from langchain_core.messages import HumanMessage

    from src.agent import build_agent
    from tests.conftest import make_fake_config

    base = _bg_base()
    try:
        monkeypatch.setenv("JARVIS_HOME", str(base / "jh"))
        cfg = make_fake_config(base)
        model = _TaskCapturingFake()
        agent = build_agent(cfg, model=model)
        reg = getattr(agent, "_jarvis_bg_registry", None)
        assert reg is not None, "build_agent 未挂载 _jarvis_bg_registry"
        # 内置子代理 wrappers 齐备（GP 默认开：mode != coding）
        assert {"researcher", "knowledge_keeper", "general-purpose"} <= set(reg._wrappers)
        # invoke 一轮捕获模型可见工具面
        agent.invoke(
            {"messages": [HumanMessage(content="hi")]},
            config={"configurable": {"thread_id": "t-bg364"}},
        )
        task_tools = [t for t in model.captured if getattr(t, "name", "") == "task"]
        assert len(task_tools) == 1, f"task 工具应恰好一个，实得 {len(task_tools)}"
        args = task_tools[0].args
        assert {"description", "subagent_type", "background", "resume_id"} <= set(args)
        # 描述非空（上游 final 版描述复制）
        assert task_tools[0].description
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_build_agent_registry_reused_across_rebuild(monkeypatch):
    """重建路径：传旧 registry → 同实例复用（在途任务与回调存活）+ 绑定刷新。"""
    from src.agent import build_agent
    from tests.conftest import make_fake_config

    base = _bg_base()
    try:
        monkeypatch.setenv("JARVIS_HOME", str(base / "jh"))
        cfg = make_fake_config(base)
        model = _TaskCapturingFake()
        agent1 = build_agent(cfg, model=model)
        reg1 = agent1._jarvis_bg_registry
        assert reg1 is not None
        agent2 = build_agent(cfg, model=model, background_registry=reg1)
        assert agent2._jarvis_bg_registry is reg1  # 同实例透传
    finally:
        shutil.rmtree(base, ignore_errors=True)


# ---------------------------------------------------------------------------
# config：subagent.max_background 解析（缺省 2 / 钳 [0, 50] / 非整数回落）
# ---------------------------------------------------------------------------


def _write_cfg_files(base: Path, monkeypatch, extra: dict):
    home = base / "jh"
    monkeypatch.setenv("JARVIS_HOME", str(home))
    env_file = base / ".env"
    env_file.write_text(
        "base_url:https://x.com\napi_key:k\nmodel_id:m\ntavily_key:t\n", encoding="utf-8"
    )
    data = {
        "model": {
            "base_url_env": "BASE_URL",
            "api_key_env": "API_KEY",
            "model_id_env": "MODEL_ID",
        },
        "obsidian_vault": str(base / "vault"),
        "memory_dir": "memory",
        "skills": [],
        "mcps": {"servers": {}},
        "schedules": [],
    }
    data.update(extra)
    jf = base / "jarvis.json"
    jf.write_text(json.dumps(data), encoding="utf-8")
    return env_file, jf


@pytest.mark.parametrize(
    "extra,expected",
    [
        ({}, 2),  # 缺省
        ({"subagent": {"max_background": 5}}, 5),
        ({"subagent": {"max_background": 999}}, 50),  # 上钳
        ({"subagent": {"max_background": 0}}, 0),  # 0 = 禁用
        ({"subagent": {"max_background": -3}}, 0),  # 下钳
        ({"subagent": {"max_background": "abc"}}, 2),  # 非整数回落
        ({"subagent": "not-a-dict"}, 2),  # 段非对象忽略
    ],
)
def test_subagent_max_background_parse(monkeypatch, extra, expected):
    from src.config import load_config

    base = _bg_base()
    try:
        env_file, jf = _write_cfg_files(base, monkeypatch, extra)
        cfg = load_config(env_file=env_file, json_file=jf)
        assert cfg.subagent_max_background == expected
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_subagent_key_coexists_with_goals_key(monkeypatch):
    """冻结面：subagent 段与既有 goals 段共存（#383/#385/#387 同款键不互踩）。"""
    from src.config import load_config

    base = _bg_base()
    try:
        env_file, jf = _write_cfg_files(
            base, monkeypatch, {"subagent": {"max_background": 3}, "goals": {"max_turns": 7}}
        )
        cfg = load_config(env_file=env_file, json_file=jf)
        assert cfg.subagent_max_background == 3
        assert cfg.goals_max_turns == 7
    finally:
        shutil.rmtree(base, ignore_errors=True)
