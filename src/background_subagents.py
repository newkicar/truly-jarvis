"""#364 后台子代理 + resume 追问——task 工具扩展（background/resume_id）+ 后台运行器。

设计（issue #364 验收口径）：

- **task 工具扩展**：新增 ``background: bool`` 与 ``resume_id: str | None`` 两参数。
  ``background=false`` 且无 ``resume_id`` = 旧行为逐字不变（委托捕获的上游 task 工具
  ``func``/``coroutine``，零行为漂移）；``background=true`` = 立即返回任务 id，子代理
  在守护线程后台执行；``resume_id`` = 追问既有后台任务（同一子线程 checkpoint 续聊，
  子代理收到完整历史）。
- **HITL 语义一致**：后台线程直接调 ``SubAgentHitlWrapper.inner``（编译子代理图），
  不用 ``interrupt()``（需图上下文）——遇 ``__interrupt__`` 置 ``awaiting_approval``
  + 触发 ``on_approval`` 回调（前端弹审批卡）+ ``threading.Event`` 阻塞等待；
  拒绝 → 全量 reject resume（镜像 wrapper 归一化）→ 任务以失败标记消息回主会话。
  **绝不静默放行**（无审批面 = 挂起等待，会话结束取消）。
- **结果注入**：完成/失败结果经 ``JumpInRegistry.push(main_tid, ...)`` 注入主代理
  下一轮（before_model drain → HumanMessage）；不写记忆/文件，子代理状态不进主线
  checkpoint。前端另经 ``on_event`` 回调做状态栏 notify。
- **并发上限**：``subagent.max_background``（缺省 2，按主会话计在途任务数）；超限
  返回可行动错误文本（等完成/取消，或调 jarvis.json）。
- **会话结束清理**：``cancel_session``/``cancel_all`` 标记取消 + 唤醒挂起 + 尽力清
  子线程 checkpoint + 日志留痕；守护线程协作退出（不硬杀，进行中模型调用跑完即退，
  语义同 Esc drain）。
- **深度 1**：子代理工具面（``subagent_default_tools``）不含 task 工具，嵌套构造上
  不可能；运行器内另设 ContextVar 深度守卫双保险。

子线程 id = ``{main_tid}:sub:{name}:bg:{task_id}``（区别于同步路径
``{main_tid}:sub:{name}``，互不冲突）；任务完成**不**清子线程 checkpoint
（resume_id 追问需要历史），清理发生在会话结束/取消。

#405 记账与等待（本模块两处 seam）：

- **token 记账**：每次 ``inner.invoke`` 返回后增量提取子代理 LLM 消耗
  （``usage.usage_delta_from_messages``，尾部增量防 resume 全量历史重复计账），
  累计到 ``task.usage_tokens``；``_finalize`` 经 ``goals.goal_note_tokens(source="sub")``
  记入本目标（**fail-open**——记账失败仅日志，不阻断结果注入/完成通知）。
  取消任务不计账（会话已结束，目标随删）。
- **在途台账**：``submit`` 登记 / ``_finalize`` 清除（含取消早退）到
  ``goals`` 内存台账；续跑判定据此在 prompt 附等待明示，防重复派活。

注意：本模块**不用** ``from __future__ import annotations``——langchain 的
ToolRuntime 注入检测（``_is_directly_injected_arg_type``）要求函数注解是真实类型
对象（``isinstance(type_, type)``）；字符串注解（PEP 563）会令注入失效。
"""

import contextvars
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from langchain.tools import ToolRuntime
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import StructuredTool
from langgraph.types import Command
from pydantic import BaseModel, Field

from src import goals
from src.usage import usage_delta_from_messages

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 状态常量
# ---------------------------------------------------------------------------

STATUS_RUNNING = "running"
STATUS_AWAITING = "awaiting_approval"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

#: 在途（占并发名额）状态
ACTIVE_STATUSES = (STATUS_RUNNING, STATUS_AWAITING)

#: resume 追问可续接的终态（取消 = 子线程已清，无历史可续）
RESUMABLE_STATUSES = (STATUS_DONE, STATUS_FAILED)

#: 结果注入主会话时的最大字符数（超出截断，防撑爆主线上下文）
MAX_RESULT_CHARS = 4000

#: 嵌套深度守卫（深度 1：后台运行器内禁止再提交后台任务）
_bg_depth = contextvars.ContextVar("jarvis_bg_subagent_depth", default=0)


class BackgroundLimitError(Exception):
    """并发超限 / 参数不可行（工具层转可行动错误文本返回，不炸图）。"""


_UNSET = object()  # set_callbacks 哨兵（区分「未传」与「显式 None」）


def _last_ai_text(res: Any) -> str:
    """取结果中最后一条非空 AIMessage 文本（镜像上游 _return_command_with_state_update）。"""
    content = ""
    for msg in reversed(((res or {}).get("messages")) or []):
        if isinstance(msg, AIMessage):
            text = msg.text.rstrip() if msg.text else ""
            if text:
                content = text
                break
    return content


def _first_interrupt_value(res: Any) -> dict | None:
    """子图直接 invoke 的挂起出口（镜像 subagent_hitl._first_interrupt_value）。"""
    its = (res or {}).get("__interrupt__")
    if not its:
        return None
    first = its[0]
    return getattr(first, "value", first)


def _rejected(decisions: Any) -> bool:
    """决策含任一 reject = 拒绝（镜像 SubAgentHitlWrapper._rejected）。"""
    if not decisions:
        return True
    ds = decisions.get("decisions") if isinstance(decisions, dict) else decisions
    if isinstance(ds, list):
        if not ds:
            return True
        return any(isinstance(d, dict) and d.get("type") == "reject" for d in ds)
    return False


def _normalize_reject_decisions(payload: dict | None) -> dict:
    """全量 reject 归一化（镜像 SubAgentHitlWrapper._normalize_decisions 放弃分支）。"""
    n = len(((payload or {}).get("action_requests")) or [None])
    return {
        "decisions": [
            {"type": "reject", "message": "用户放弃了该后台子代理任务"} for _ in range(max(n, 1))
        ]
    }


def _split_resume_intents(decisions: Any) -> tuple[Any, list | None]:
    """#350 两阶段提交（阶段一）：从 resume 值剥离 always-approve 意图键。

    langchain HITL 只读 decisions；意图键在 resume 被成功消费后才由
    ``_apply_intents`` 落盘（异常路径不落 = fail-safe）。
    返回 ``(resume_value, intents|None)``。
    """
    from src.streaming import _ALWAYS_APPROVE_KEY

    if isinstance(decisions, dict) and _ALWAYS_APPROVE_KEY in decisions:
        return (
            {k: v for k, v in decisions.items() if k != _ALWAYS_APPROVE_KEY},
            decisions[_ALWAYS_APPROVE_KEY],
        )
    return decisions, None


# ---------------------------------------------------------------------------
# 任务对象
# ---------------------------------------------------------------------------


@dataclass
class BackgroundTask:
    """一个后台子代理任务（registry 持有；跨线程共享，状态字段变更持 registry 锁）。"""

    task_id: str
    main_tid: str
    subagent_name: str
    description: str
    sub_tid: str
    status: str = STATUS_RUNNING
    result_text: str = ""
    error: str = ""
    resume_of: str | None = None  # 追问续接的原任务 id（None = 新任务）
    worktree: str | None = None  # #377: 绑定的 worktree 绝对路径（None = 无绑定）
    worktree_project_root: str | None = None  # #377: 绑定解析时的项目根（指令文件例外基准）
    owner: str | None = None  # #377: 占用者文案（task 工具层登记占用表用）
    # #405: token 消耗记账——usage_tokens = 累计 delta（_finalize 记入 goal source="sub"）；
    # usage_seen = 子线程历史已计位置（增量口径防全量历史重复计账；resume 任务从
    # 原任务 seeding——子线程 checkpoint 续聊携带完整历史）
    usage_tokens: int = 0
    usage_seen: int = 0
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    approval_payload: dict | None = None  # 最近一次挂起的 HITL payload（前端卡片用）
    _any_reject: bool = False  # 多轮 interrupt 中任一决策含 reject = 任务失败（AC③）
    _approval_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _approval_decision: Any = None
    _thread: threading.Thread | None = field(default=None, repr=False)


# ---------------------------------------------------------------------------
# 结果消息文案
# ---------------------------------------------------------------------------


def _truncate(text: str, limit: int = MAX_RESULT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…（结果过长，已截断，共 {len(text)} 字符）"


def format_result_message(task: BackgroundTask) -> str:
    """任务终结后注入主会话的消息文案（jump_in → HumanMessage）。"""
    head = f"[后台子代理任务 {task.task_id}（{task.subagent_name}）]"
    if task.status == STATUS_DONE:
        body = _truncate(task.result_text or "（子代理无文本输出）")
        return f"{head}已完成。结果如下：\n{body}"
    if task.status == STATUS_FAILED:
        return (
            f"{head}执行失败：{task.error or '未知错误'}。"
            "子任务未执行完成，无结果；请换方案继续，或另起任务补做。"
        )
    # 拒绝（用户裁决）——与同步路径 _reject_marker 语义一致
    return (
        f"{head}已被用户拒绝。子任务未执行完成，无结果；"
        "请换方案继续，或另起任务补做。"
    )


# ---------------------------------------------------------------------------
# 注册表
# ---------------------------------------------------------------------------


class BackgroundTaskRegistry:
    """后台子代理任务注册表（线程安全；回调一律锁外执行、异常被吞）。

    生命周期：``build_agent`` 创建并挂 compiled ``_jarvis_bg_registry``；
    重建路径（/model 回落、模式切换、GUI runtime）按引用透传旧 registry，
    在途任务与回调跨重建存活；会话结束（delete_session）/ 应用退出（cancel_all）
    取消清理。
    """

    def __init__(
        self,
        *,
        max_background: int = 2,
        wrappers: dict[str, Any] | None = None,
        checkpointer: Any = None,
        jump_in_registry: Any = None,
        permission_state: dict | None = None,
        on_event: Callable[[BackgroundTask, str], None] | None = None,
        on_approval: Callable[[BackgroundTask, dict], None] | None = None,
        worktree_occupancy: Any = None,
    ) -> None:
        self._lock = threading.RLock()
        self._tasks: dict[str, BackgroundTask] = {}
        self._counter = 0
        self.max_background = max(0, int(max_background))
        self._wrappers: dict[str, Any] = dict(wrappers or {})
        self._checkpointer = checkpointer
        self._jump_in = jump_in_registry
        self._permission_state = permission_state if isinstance(permission_state, dict) else {}
        self._on_event = on_event
        self._on_approval = on_approval
        # #377: worktree 占用表（与工具构建器共享同一实例；None = 不登记占用）
        self._worktree_occupancy = worktree_occupancy

    # -- 查询 ---------------------------------------------------------------

    def get(self, task_id: str) -> BackgroundTask | None:
        with self._lock:
            return self._tasks.get(task_id)

    def tasks_for(self, main_tid: str) -> list[BackgroundTask]:
        with self._lock:
            return [t for t in self._tasks.values() if t.main_tid == main_tid]

    def active_count(self, main_tid: str) -> int:
        with self._lock:
            return sum(
                1 for t in self._tasks.values() if t.main_tid == main_tid and t.status in ACTIVE_STATUSES
            )

    def task_ids(self) -> list[str]:
        with self._lock:
            return list(self._tasks.keys())

    # -- 重建/前端接线 ---------------------------------------------------------

    def update_bindings(
        self,
        *,
        wrappers: dict[str, Any] | None = None,
        checkpointer: Any = None,
        jump_in_registry: Any = None,
        max_background: int | None = None,
        permission_state: dict | None = None,
        worktree_occupancy: Any = None,
    ) -> None:
        """重建路径按引用透传旧 registry 时刷新绑定（在途任务不受影响：
        运行中线程持有提交时的 wrapper 局部引用，新任务用新绑定）。"""
        with self._lock:
            if wrappers is not None:
                self._wrappers = dict(wrappers)
            if checkpointer is not None:
                self._checkpointer = checkpointer
            if jump_in_registry is not None:
                self._jump_in = jump_in_registry
            if max_background is not None:
                self.max_background = max(0, int(max_background))
            if permission_state is not None:
                self._permission_state = permission_state
            # #377: worktree 占用表刷新（agent 重建传新实例时；None = 保持现状）
            if worktree_occupancy is not None:
                self._worktree_occupancy = worktree_occupancy

    def set_callbacks(self, on_event=_UNSET, on_approval=_UNSET) -> None:
        """前端注册回调（未传的参数保持现状；传 None = 显式清空）。"""
        with self._lock:
            if on_event is not _UNSET:
                self._on_event = on_event
            if on_approval is not _UNSET:
                self._on_approval = on_approval

    # -- 提交 ---------------------------------------------------------------

    def submit(
        self,
        *,
        main_tid: str,
        subagent_name: str,
        description: str,
        resume_id: str | None = None,
        worktree: str | None = None,
        worktree_project_root: str | None = None,
        worktree_owner: str | None = None,
    ) -> BackgroundTask:
        """提交后台任务；超限/参数不可行抛 :class:`BackgroundLimitError`。

        #377: ``worktree``（绝对路径，调用方经 WorktreeManager.lookup 解析）随任务
        持有（_run_task 在子代理 invoke 期间 set 绑定，_finalize 释放占用）；
        占用登记在本层锁内完成（thread.start 之前——竞态安全；冲突抛
        WorktreeConflict → 调用方转可行动文本）；
        resume 追问未显式传 worktree 时继承原任务的绑定。
        """
        if _bg_depth.get() >= 1:
            raise BackgroundLimitError("不允许嵌套后台子代理（深度上限 1）。")
        with self._lock:
            wrapper = self._wrappers.get(subagent_name)
            if wrapper is None:
                allowed = ", ".join(f"`{k}`" for k in self._wrappers) or "（无可用子代理）"
                raise BackgroundLimitError(
                    f"无法调用子代理 {subagent_name}：它不存在，可用类型为 {allowed}"
                )
            self._counter += 1
            task_id = f"bg-{self._counter}"
            resume_of: str | None = None
            usage_seen = 0  # #405: 增量记账位置（resume 从原任务 seeding，新任务从头）
            if resume_id:
                prev = self._tasks.get(resume_id)
                if prev is None:
                    known = ", ".join(self._tasks.keys()) or "（暂无后台任务）"
                    raise BackgroundLimitError(f"找不到后台任务 {resume_id}；已知任务 id：{known}")
                if prev.status in ACTIVE_STATUSES:
                    raise BackgroundLimitError(
                        f"原任务 {resume_id} 尚在运行（{prev.status}），请等待其结束或取消后再追问。"
                    )
                if prev.status not in RESUMABLE_STATUSES:
                    raise BackgroundLimitError(
                        f"原任务 {resume_id} 已取消（{prev.status}），子线程上下文已清理，无法追问。"
                    )
                resume_of = prev.task_id
                sub_tid = prev.sub_tid  # 追问续接同一子线程（携带完整历史）
                # #405: 增量记账位置从原任务 seeding（子线程历史含原任务消耗，
                # 已计位置不重置——否则追问轮把原任务消息重复计账）
                usage_seen = max(0, int(prev.usage_seen))
                # #377: 追问未显式传 worktree → 继承原任务的绑定（隔离语义跨追问连续）
                if worktree is None and prev.worktree:
                    worktree = prev.worktree
                    worktree_project_root = prev.worktree_project_root
            else:
                sub_tid = f"{main_tid}:sub:{subagent_name}:bg:{task_id}"
            active = sum(
                1 for t in self._tasks.values() if t.main_tid == main_tid and t.status in ACTIVE_STATUSES
            )
            if active >= self.max_background:
                raise BackgroundLimitError(
                    f"后台任务并发已达上限（max_background={self.max_background}，"
                    f"当前在途 {active} 个）。请等待在途任务完成或取消后再试；"
                    "也可在 jarvis.json 调大 subagent.max_background。"
                )
            # #377: 占用登记（锁内、thread.start 之前——竞态安全：任务线程放行前
            # 占用已登记，_finalize 必能释放；冲突抛 WorktreeConflict → 调用方转文本）
            if worktree and self._worktree_occupancy is not None:
                self._worktree_occupancy.bind(
                    worktree, worktree_owner or f"{subagent_name}(bg:{task_id})"
                )
            task = BackgroundTask(
                task_id=task_id,
                main_tid=main_tid,
                subagent_name=subagent_name,
                description=description,
                sub_tid=sub_tid,
                resume_of=resume_of,
                worktree=worktree,
                worktree_project_root=worktree_project_root,
                owner=worktree_owner,
                usage_seen=usage_seen,
            )
            self._tasks[task_id] = task
            # #405: 在途台账登记（续跑判定等待明示数据源；_finalize 清除——含取消路径）
            goals.note_bg_task(main_tid, task_id, subagent_name)
        self._fire_event(task, "submitted")
        thread = threading.Thread(
            target=self._run_task,
            args=(task,),
            name=f"jarvis-bg-{task.task_id}",
            daemon=True,
        )
        with self._lock:
            task._thread = thread
        thread.start()
        return task

    # -- 审批决策 ------------------------------------------------------------

    def resolve_approval(self, task_id: str, decisions: Any) -> bool:
        """提交审批决策（resume 值，``{"decisions": [...]}`` 形状）；非挂起态返回 False。"""
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.status != STATUS_AWAITING:
                return False
            task._approval_decision = decisions
        task._approval_event.set()
        return True

    def reject_approval(self, task_id: str) -> bool:
        """拒绝审批（全量 reject 归一化，镜像同步路径放弃语义）。"""
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.status != STATUS_AWAITING:
                return False
            payload = task.approval_payload
        return self.resolve_approval(task_id, _normalize_reject_decisions(payload))

    # -- 取消 -----------------------------------------------------------------

    def cancel_session(self, main_tid: str) -> int:
        """取消某会话全部在途后台任务（delete_session 钩子）；返回取消数。"""
        with self._lock:
            targets = [
                t for t in self._tasks.values() if t.main_tid == main_tid and t.status in ACTIVE_STATUSES
            ]
            for t in targets:
                t.status = STATUS_CANCELLED
                t.finished_at = time.time()
        for t in targets:
            t._approval_event.set()  # 唤醒挂起等待
            self._purge_sub_thread(t)
            logger.info(
                "background task cancelled: %s (%s, session %s)", t.task_id, t.subagent_name, main_tid
            )
            self._fire_event(t, "cancelled")
        return len(targets)

    def cancel_all(self) -> int:
        """取消全部在途任务（应用退出钩子）；返回取消数。"""
        with self._lock:
            targets = [t for t in self._tasks.values() if t.status in ACTIVE_STATUSES]
            for t in targets:
                t.status = STATUS_CANCELLED
                t.finished_at = time.time()
        for t in targets:
            t._approval_event.set()
            self._purge_sub_thread(t)
            logger.info("background task cancelled at shutdown: %s (%s)", t.task_id, t.subagent_name)
            self._fire_event(t, "cancelled")
        return len(targets)

    def _purge_sub_thread(self, task: BackgroundTask) -> None:
        """尽力清理任务子线程 checkpoint（不抛；运行中任务的并发写由运行器兜底）。"""
        cp = self._checkpointer
        if cp is None or not task.sub_tid:
            return
        try:
            if hasattr(cp, "purge_thread"):
                cp.purge_thread(task.sub_tid)
            elif hasattr(cp, "delete_thread"):
                cp.delete_thread(task.sub_tid)
        except Exception:  # noqa: BLE001 — 清理尽力而为，不影响主流程
            logger.warning("background sub-thread purge failed (%s)", task.sub_tid, exc_info=True)

    # -- 运行器 ---------------------------------------------------------------

    def _run_task(self, task: BackgroundTask) -> None:
        """后台守护线程主体：invoke 子代理图 → HITL 挂起循环 → 结果注入。"""
        wrapper = self._wrappers.get(task.subagent_name)
        token = _bg_depth.set(1)
        # #377: worktree 绑定（新线程空 context——显式 set；_finalize 前必复位）
        wt_token = None
        if task.worktree:
            from src.worktrees import WorktreeBinding, set_binding

            wt_token = set_binding(
                WorktreeBinding(
                    worktree=task.worktree,
                    project_root=task.worktree_project_root or "",
                    owner=task.owner or f"{task.subagent_name}(bg:{task.task_id})",
                )
            )
        try:
            if wrapper is None:  # 防御：submit 已校验，双保险
                raise RuntimeError(f"子代理 {task.subagent_name} 不可用")
            sub_cfg = {"configurable": {"thread_id": task.sub_tid, "ls_agent_type": "subagent"}}
            res = wrapper.inner.invoke({"messages": [HumanMessage(content=task.description)]}, sub_cfg)
            self._accumulate_usage(task, res)
            res = self._approval_loop(task, wrapper, sub_cfg, res)
            if res is not None:
                self._settle_status(task, res)
        except Exception as exc:  # noqa: BLE001 — 后台任务失败不回炸主会话，落失败结果
            with self._lock:
                if task.status != STATUS_CANCELLED:
                    task.status = STATUS_FAILED
                    task.error = f"{type(exc).__name__}: {exc}"
                    task.finished_at = time.time()
        finally:
            if wt_token is not None:
                from src.worktrees import reset_binding

                reset_binding(wt_token)
            _bg_depth.reset(token)
            self._finalize(task)

    def _approval_loop(self, task: BackgroundTask, wrapper: Any, sub_cfg: dict, res: Any) -> Any:
        """HITL 挂起循环（后台版）：interrupt() 不可用（需图上下文），Event 等待裁决。

        返回最终 invoke 结果；中途取消返回 None（调用方不落终态）。
        """
        while True:
            if task.status == STATUS_CANCELLED:
                return None
            value = _first_interrupt_value(res)
            if value is None:
                return res
            self._await_decision(task, dict(value or {}))
            if task.status == STATUS_CANCELLED:
                return None
            decisions = task._approval_decision
            # 任一决策含 reject = 任务失败（累计，镜像 AC③「拒绝后以失败结果回主会话」）
            if _rejected(decisions):
                task._any_reject = True
            resume_value, intents = _split_resume_intents(decisions)
            res = wrapper.inner.invoke(Command(resume=resume_value), sub_cfg)
            self._accumulate_usage(task, res)
            if intents:
                self._apply_intents(intents)

    def _accumulate_usage(self, task: BackgroundTask, res: Any) -> None:
        """#405: 单次 invoke 结果的 token 消耗增量累计到任务（fail-open）。

        子线程 invoke 返回全量历史 messages——只计 ``usage_seen`` 之后的新增尾部，
        防 resume/HITL 恢复重入重复计账。提取异常仅日志（记账失败不阻断任务）。
        """
        try:
            msgs = (res or {}).get("messages") or []
            delta = usage_delta_from_messages(msgs, after=task.usage_seen)
            task.usage_seen = len(msgs)
            if delta > 0:
                task.usage_tokens += delta
        except Exception:  # noqa: BLE001 — 记账失败不阻断后台任务
            logger.warning(
                "background task usage extraction failed (%s)", task.task_id, exc_info=True
            )

    def _await_decision(self, task: BackgroundTask, payload: dict) -> None:
        """挂起等待裁决：requester 补齐 → 标 awaiting → 通知前端 → 阻塞 Event。"""
        # requester 补齐（镜像 wrapper._park 语义：审批卡展示请求方子代理；
        # ①c 放弃=拒绝语义依赖 requester 非空）
        payload.setdefault(
            "requester",
            {"subagent_name": task.subagent_name, "task_desc": task.description[:80]},
        )
        task.status = STATUS_AWAITING
        task.approval_payload = payload
        self._fire_event(task, "awaiting_approval")
        # 传富化 payload（含 requester）：审批卡展示请求方子代理
        self._request_approval(task, payload)
        task._approval_event.wait()

    def _settle_status(self, task: BackgroundTask, res: Any) -> None:
        """落终态：取消优先；任一 reject → 失败；否则成功 + 结果文本。"""
        with self._lock:
            if task.status == STATUS_CANCELLED:
                return
            if task._any_reject:
                task.status = STATUS_FAILED
                task.error = "用户拒绝"
            else:
                task.status = STATUS_DONE
                task.result_text = _last_ai_text(res)
            task.finished_at = time.time()

    def _request_approval(self, task: BackgroundTask, payload: dict) -> None:
        """触发前端审批面（锁外；异常被吞——无审批面时任务保持挂起，绝不静默放行）。"""
        cb = self._on_approval
        if cb is None:
            logger.info(
                "background task %s awaiting approval (no approval handler; stays pending)",
                task.task_id,
            )
            return
        try:
            cb(task, payload)
        except Exception:  # noqa: BLE001 — 前端回调异常不得炸穿后台线程
            logger.warning("background approval callback failed (%s)", task.task_id, exc_info=True)

    def _apply_intents(self, intents: list) -> None:
        """#350 两阶段提交（阶段二）：resume 已被成功消费，落盘延迟的 always-approve
        意图（镜像 streaming._apply_deferred_approvals 的 commands.always_approve 路径）。

        permission_state 缺失 / 单次失败 = fail-safe：规则不持久化，用户下轮重新审批。
        """
        if not intents or not self._permission_state:
            return
        from src import commands

        try:
            for intent in intents:
                commands.always_approve(
                    self._permission_state,
                    intent["tool"],
                    args=intent.get("args"),
                    prefix=intent.get("prefix"),
                    pattern=intent.get("pattern"),
                )
        except Exception:  # noqa: BLE001 — 持久化失败不炸后台任务；规则不写入即 fail-safe
            logger.warning(
                "background always-approve intent persistence failed", exc_info=True
            )

    def _finalize(self, task: BackgroundTask) -> None:
        """任务终结：注入主会话（jump_in）+ 前端事件（锁外；取消不注入、不重复发事件）。

        #405: 终结第一步 = 清在途台账（含取消早退路径）+ token 记账（fail-open，
        先于 jump_in 注入——注入唤醒的续跑轮判定 sees 已记账的 tokens_used，
        子代理消耗触发预算耗尽时自然走收尾轮口径）。取消任务不计账
        （cancel_session/cancel_all 将会话终结，目标随删/进程退出，记账无的放矢）。
        """
        with self._lock:
            status = task.status
        try:
            goals.clear_bg_task(task.main_tid, task.task_id)
        except Exception:  # noqa: BLE001 — 台账清除失败不阻断终结（最坏多一次等待明示）
            logger.warning("bg in-flight clear failed (%s)", task.task_id, exc_info=True)
        if status != STATUS_CANCELLED and task.usage_tokens > 0:
            try:
                goals.goal_note_tokens(
                    thread_id=task.main_tid, delta=task.usage_tokens, source="sub"
                )
            except Exception:  # noqa: BLE001 — 记账失败不阻断完成通知（issue #405 红线）
                logger.warning(
                    "background subagent token accounting failed (%s)", task.task_id, exc_info=True
                )
        # #377: 占用释放（取消/失败/完成一律释放；注入之前——释放失败不阻注入；
        # 按 task.owner 精确释放——登记方为 task 工具层 _submit_and_ack）
        if task.worktree and self._worktree_occupancy is not None:
            try:
                self._worktree_occupancy.release(task.worktree)
            except Exception:  # noqa: BLE001
                logger.warning("worktree occupancy release failed (%s)", task.worktree, exc_info=True)
        if status == STATUS_CANCELLED:
            return  # 取消路径已发 cancelled 事件；结果不注入（会话已结束/删除）
        if self._jump_in is not None:
            try:
                self._jump_in.push(task.main_tid, format_result_message(task))
            except Exception:  # noqa: BLE001 — 注入失败不炸后台线程
                logger.warning("background result injection failed (%s)", task.task_id, exc_info=True)
        self._fire_event(task, status)

    def _fire_event(self, task: BackgroundTask, status: str) -> None:
        cb = self._on_event
        if cb is None:
            return
        try:
            cb(task, status)
        except Exception:  # noqa: BLE001 — 前端回调异常不得炸穿后台线程
            logger.warning("background event callback failed (%s)", task.task_id, exc_info=True)


# ---------------------------------------------------------------------------
# task 工具代理（#364 扩展：background / resume_id）
# ---------------------------------------------------------------------------


class TaskToolSchema364(BaseModel):
    """#364 扩展 task 工具入参（上游 TaskToolSchema 两字段 + background/resume_id）。"""

    description: str = Field(
        description=(
            "A detailed description of the task for the subagent to perform autonomously. "
            "Include all necessary context and specify the expected output format. "
            "When resuming (resume_id given), this is the follow-up question."
        )
    )
    subagent_type: str = Field(
        description=(
            "The type of subagent to use. Must be one of the available agent types "
            "listed in the tool description."
        )
    )
    background: bool = Field(
        default=False,
        description=(
            "Run the subagent in the background and return the task id immediately "
            "(the main agent continues working). The result is injected into the next "
            "turn when the task finishes. Default false = run synchronously and wait."
        ),
    )
    resume_id: Optional[str] = Field(
        default=None,
        description=(
            "Id of a finished background task (e.g. 'bg-1') to continue: the "
            "follow-up question in `description` is sent to the same subagent with "
            "its full history. Runs in the background like a normal background task."
        ),
    )
    worktree: Optional[str] = Field(
        default=None,
        description=(
            "Worktree binding (Issue #377): issue number (e.g. '377') or absolute "
            "worktree path of a tool-managed worktree (see worktree_list). The "
            "subagent's file tools and execute default root are scoped inside the "
            "worktree; one worktree = one subagent task at a time. Follow-up "
            "(resume_id) inherits the original binding."
        ),
    )


def _resolve_orig_tool(orig_tool: Any, orig_tool_factory: Callable[[], Any] | None) -> Any:
    """惰性解析上游 task 工具（恒为 private_state_keys setter 重建后的 final 版）。"""
    tool = orig_tool if orig_tool is not None else (orig_tool_factory() if orig_tool_factory else None)
    if tool is None or getattr(tool, "func", None) is None:
        raise RuntimeError("#364 装配不完整：上游 task 工具未就绪（捕获失败）")
    return tool


def _resolve_main_tid(runtime: Any, pstate: dict) -> str:
    """后台路径的主会话 thread_id 解析（三级回落，全空 = "" fail-safe）。"""
    tid = ""
    try:
        cfg = getattr(runtime, "config", None) or {}
        tid = str(((cfg.get("configurable") or {}).get("thread_id")) or "")
    except Exception:  # noqa: BLE001
        tid = ""
    if not tid:
        from src.jump_in_queue import get_current_thread_id

        tid = str(get_current_thread_id() or "")
    if not tid:
        tid = str(pstate.get("thread_id") or "")
    return tid


def _resolve_worktree_binding(worktree: str | None, manager: Any) -> tuple[Any, str | None, Any]:
    """#377: 解析 worktree 参数 → (binding | None, 错误文案 | None, 所用 manager | None)。

    manager 注入形态：WorktreeManager 鸭子类型（测试传桩）；生产路径传 None 时
    按项目根现造 WorktreeManager（占用表 = 进程级默认单例，与后台运行器共享）。
    返回 manager 供调用方在同步任务 finally 释放占用（绑定生命周期随任务闭合）。
    异常一律转可行动错误文本（不炸图）。
    """
    if not worktree or not str(worktree).strip():
        return None, None, None
    if manager is None:
        try:
            from src.project_paths import get_project_root
            from src.worktrees import WorktreeManager

            manager = WorktreeManager(get_project_root())
        except Exception as exc:  # noqa: BLE001
            return None, f"worktree 绑定失败：{type(exc).__name__}: {exc}", None
    try:
        record = manager.lookup(str(worktree).strip())
        owner = f"task(issue-{record.issue})"  # 冲突/审计文案用（同步路径短任务）
        binding = manager.resolve_binding(str(worktree).strip(), owner)
        return binding, None, manager
    except Exception as exc:  # noqa: BLE001 — WorktreeError/WorktreeConflict 转文本
        return None, str(exc), manager


def _release_sync_binding(manager: Any, binding: Any) -> None:
    """同步任务结束释放占用（不抛——清理失败不掩盖任务结果；后台路径由 _finalize 释放）。"""
    if binding is None or manager is None:
        return
    try:
        manager.occupancy.release(binding.worktree)
    except Exception:  # noqa: BLE001
        pass


def _resolve_bg_worktree(worktree: str | None, manager: Any) -> tuple[str | None, str | None, str | None]:
    """#377: 后台路径 worktree 参数 → (worktree 路径, 项目根, 错误文案 | None)。

    与 :func:`_resolve_worktree_binding` 的区别：后台路径**不**在此登记占用
    （占用登记在 registry.submit 锁内、thread.start 之前完成——竞态安全），
    只做 lookup 解析路径。异常一律转可行动错误文本（不炸图）。
    """
    if not worktree or not str(worktree).strip():
        return None, None, None
    if manager is None:
        try:
            from src.project_paths import get_project_root
            from src.worktrees import WorktreeManager

            manager = WorktreeManager(get_project_root())
        except Exception as exc:  # noqa: BLE001
            return None, None, f"worktree 绑定失败：{type(exc).__name__}: {exc}"
    try:
        record = manager.lookup(str(worktree).strip())
        return str(record.path), str(manager.project_root), None
    except Exception as exc:  # noqa: BLE001 — WorktreeError/WorktreeConflict 转文本
        return None, None, str(exc)


def _submit_and_ack(
    registry: BackgroundTaskRegistry,
    pstate: dict,
    description: str,
    subagent_type: str,
    resume_id: Optional[str],
    runtime: Any,
    worktree: Optional[str] = None,
    wt_manager: Any = None,
) -> str:
    """提交后台任务并返回 ack/错误文本（工具层异常一律转文本，不炸图）。"""
    main_tid = _resolve_main_tid(runtime, pstate)
    if not main_tid:
        return (
            "后台任务提交失败：无法确定当前会话 thread（缺少 turn 上下文）。"
            "请在正常对话回合内调用，或改用 background=false 同步执行。"
        )
    # #377: worktree 参数 → 绑定（issue 号或路径；占用登记在 registry.submit
    # 锁内完成——竞态安全；后台任务持有绑定，_run_task 消费；追问未显式传 →
    # 继承原任务绑定）。异常一律转可行动文本（不炸图）。
    wt_path, wt_root, wt_err = _resolve_bg_worktree(worktree, wt_manager)
    if wt_err is not None:
        return wt_err
    # #377: 占用登记在 registry.submit 内部完成（锁内、thread.start 之前——
    # 竞态安全：任务线程放行前占用已登记；_finalize 必能释放）。
    try:
        t = registry.submit(
            main_tid=main_tid,
            subagent_name=subagent_type,
            description=description,
            resume_id=resume_id,
            worktree=wt_path,
            worktree_project_root=wt_root,
            worktree_owner=f"{subagent_type}(pending)",
        )
    except BackgroundLimitError as exc:
        return str(exc)  # 可行动错误文本（超限/参数不可行/占用冲突）
    except Exception as exc:  # noqa: BLE001 — 提交失败转错误文本，不炸图
        return f"后台任务提交失败：{type(exc).__name__}: {exc}"
    # owner 文案定稿（task_id 已知；占用表按路径键——改写 owner 值即可；
    # 任务已终结则不重写——_finalize 已释放，重写即泄漏）
    if wt_path and t is not None:
        from src.background_subagents import ACTIVE_STATUSES

        t.owner = f"{subagent_type}(bg:{t.task_id})"
        reg = getattr(registry, "_worktree_occupancy", None)
        if reg is not None and t.status in ACTIVE_STATUSES:
            try:
                reg.release(wt_path)
                reg.bind(wt_path, t.owner)
            except Exception:  # noqa: BLE001 — 改写失败不阻任务（占位文案仍在，功能无损）
                pass
    bound = f"，已绑定 worktree {wt_path}" if wt_path else ""
    return (
        f"后台任务已启动：id={t.task_id}，子代理={t.subagent_name}{bound}。"
        f"任务在后台运行，完成后结果自动注入下一轮对话；"
        f"可用该 id 追问（resume_id={t.task_id}）。"
    )


def _run_sync_task(orig: Any, description: str, subagent_type: str, runtime: Any, binding: Any) -> Any:
    """同步委托上游 task 工具：有绑定 → binding_scope 包裹；无绑定 → 原样委托。

    从 _make_task_funcs.task 拆出（降 C901；行为逐字不变）。
    """
    if binding is None:
        return orig.func(description, subagent_type, runtime)
    from src.worktrees import binding_scope

    with binding_scope(binding):
        return orig.func(description, subagent_type, runtime)


async def _run_async_task(orig: Any, description: str, subagent_type: str, runtime: Any, binding: Any) -> Any:
    """异步委托上游 task 工具：有绑定 → binding_scope 包裹；无绑定 → 原样委托。

    从 _make_task_funcs.atask 拆出（降 C901；行为逐字不变）。
    """
    if binding is None:
        if getattr(orig, "coroutine", None) is None:
            return orig.func(description, subagent_type, runtime)
        return await orig.coroutine(description, subagent_type, runtime)
    from src.worktrees import binding_scope

    with binding_scope(binding):
        if getattr(orig, "coroutine", None) is None:
            return orig.func(description, subagent_type, runtime)
        return await orig.coroutine(description, subagent_type, runtime)


def _make_task_funcs(
    registry: BackgroundTaskRegistry,
    pstate: dict,
    orig_tool: Any,
    orig_tool_factory: Callable[[], Any] | None,
    worktree_manager: Any = None,
):
    """构建 task 工具的（同步, 异步）实现对（runtime 参数注解决定 ToolRuntime 注入）。

    #377: ``worktree_manager`` 注入形态（测试桩）；None = 生产路径按项目根现造。
    同步路径（background=false 且无 resume_id）绑定作用域 = 委托上游工具执行期
    （binding_scope with 块；中间件在子代理图内读绑定执行隔离）。
    """

    def task(
        description: str,
        subagent_type: str,
        background: bool = False,
        resume_id: Optional[str] = None,
        worktree: Optional[str] = None,
        runtime: ToolRuntime = None,
    ) -> Any:
        if not background and not resume_id:
            # 旧行为逐字不变：委托上游 task 工具（ambient config 合并语义原样保留）
            orig = _resolve_orig_tool(orig_tool, orig_tool_factory)
            binding, err, mgr = _resolve_worktree_binding(worktree, worktree_manager)
            if err is not None:
                return err
            try:
                return _run_sync_task(orig, description, subagent_type, runtime, binding)
            finally:
                _release_sync_binding(mgr, binding)  # #377: 同步任务结束释放占用
        return _submit_and_ack(
            registry, pstate, description, subagent_type, resume_id, runtime,
            worktree=worktree, wt_manager=worktree_manager,
        )

    async def atask(
        description: str,
        subagent_type: str,
        background: bool = False,
        resume_id: Optional[str] = None,
        worktree: Optional[str] = None,
        runtime: ToolRuntime = None,
    ) -> Any:
        if not background and not resume_id:
            orig = _resolve_orig_tool(orig_tool, orig_tool_factory)
            binding, err, mgr = _resolve_worktree_binding(worktree, worktree_manager)
            if err is not None:
                return err
            try:
                return await _run_async_task(orig, description, subagent_type, runtime, binding)
            finally:
                _release_sync_binding(mgr, binding)  # #377: 同步任务结束释放占用
        return _submit_and_ack(
            registry, pstate, description, subagent_type, resume_id, runtime,
            worktree=worktree, wt_manager=worktree_manager,
        )

    return task, atask


def build_task_tool(
    *,
    registry: BackgroundTaskRegistry,
    permission_state: dict | None = None,
    description: str | None = None,
    orig_tool: Any = None,
    orig_tool_factory: Callable[[], Any] | None = None,
    worktree_manager: Any = None,
) -> Any:
    """构建 #364 扩展 task 工具（同名替换上游 task 工具，tools= 后注册者胜）。

    - 上游 task 工具二选一：``orig_tool`` 直接引用，或 ``orig_tool_factory``
      惰性解析（#364 build 路径：代理工具须先于 create_deep_agent 就位，
      捕获在其完成后才可得）。``background=false`` 且无 ``resume_id`` 时逐字
      委托其 ``func``/``coroutine``（旧行为零漂移；调用时解析 = 恒为
      private_state_keys setter 重建后的 final 版）。
    - 工具层异常一律转可行动错误文本返回（不炸图）。
    - #377: ``worktree`` 参数（issue 号/路径）→ 同步路径 binding_scope 包裹委托、
      后台路径 submit 持有绑定；``worktree_manager`` 注入形态供测试，None = 生产。
    """
    if orig_tool is None and orig_tool_factory is None:
        raise ValueError("build_task_tool 需要 orig_tool 或 orig_tool_factory 之一（#364）")
    pstate = permission_state if isinstance(permission_state, dict) else {}
    task, atask = _make_task_funcs(
        registry, pstate, orig_tool, orig_tool_factory, worktree_manager=worktree_manager
    )

    tool_description = description
    if tool_description is None:
        try:
            tool_description = getattr(
                _resolve_orig_tool(orig_tool, orig_tool_factory), "description", None
            )
        except Exception:  # noqa: BLE001 — 描述解析失败不阻断构建（build 期工厂未就绪）
            tool_description = None
    if tool_description is None:
        tool_description = (
            "Delegate work to a subagent in an isolated context. "
            "Set background=true to run it asynchronously (result injected next turn), "
            "or pass resume_id to follow up a finished background task."
        )
    return StructuredTool.from_function(
        name="task",
        func=task,
        coroutine=atask,
        description=tool_description,
        infer_schema=False,
        args_schema=TaskToolSchema364,
    )


#: #391：类级 monkeypatch 窗口（patch → create_call → restore）是**进程级临界区**。
#: 无锁时并发 build_agent 交错：A patch → B patch（叠在 A_cap 上）→ A 构造 + finally
#: 还原 ``__init__=real``（把 B_cap 覆盖掉）→ B 构造走 real init → captured 为空 →
#: RuntimeError（后构建线程必炸，CI test_evals 间歇红签名）。全局锁把整个窗口串行化：
#: patch 永不叠加、restore 永不互相覆盖；代价 = 并发 build_agent 的构造串行（构造轻量，
#: evals/任务的并行在回合层不受影响）。不可重入：create_call 不得递归调用本函数
#: （当前唯一调用方 build_agent → create_deep_agent 无递归路径）。
_capture_lock = threading.Lock()


def capture_subagent_middleware(create_call: Callable[[], Any]) -> tuple[Any, Any]:
    """在 ``create_call()``（create_deep_agent）窗口内捕获 SubAgentMiddleware 实例。

    全局锁（:data:`_capture_lock`）把整个 patch → create_call → restore 窗口包成临界区
    （issue #391：无锁并发双线程 patch/restore 互相覆盖，后构建线程 captured 必空）；
    线程局部过滤捕获 + try/finally 还原；返回 ``(compiled, middleware)``，
    捕获失败抛 :class:`RuntimeError`（宁可构建期响亮失败，不静默行为漂移）。
    """
    from deepagents.middleware.subagents import SubAgentMiddleware

    captured: list[Any] = []
    me = threading.current_thread()
    with _capture_lock:
        orig_init = SubAgentMiddleware.__init__

        def _capture_init(self, *args: Any, **kwargs: Any) -> None:
            orig_init(self, *args, **kwargs)
            if threading.current_thread() is me:
                captured.append(self)

        SubAgentMiddleware.__init__ = _capture_init  # type: ignore[method-assign]
        try:
            compiled = create_call()
        finally:
            SubAgentMiddleware.__init__ = orig_init  # type: ignore[method-assign]
    if not captured:
        raise RuntimeError(
            "#364 装配失败：未捕获 SubAgentMiddleware 实例"
            "（create_deep_agent 未按预期构建子代理中间件）"
        )
    return compiled, captured[0]
