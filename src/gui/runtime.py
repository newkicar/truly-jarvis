"""GUI runtime 装配 + 回合 worker（架构 A：进程内，与 TUI/CLI 同源装配）。

装配时序（对齐 main.py，GUI 差异点见注释）：
  config → RoutingCheckpointer（每线程独立 .db 文件，close() 统一释放）→ build_permission_interrupts
  → build_agent（主代理 + 子代理 + 中间件栈）→ JumpInRegistry（插队缓存）
  → McpLoader（可选）→ SchedulerGate（可选，默认关）。

回合模型：GuiPresenter.start_turn 起 daemon worker 跑 run_agent_turn，
事件经 UiBridge 信号回主线程；每 thread 回合门 + FIFO 队列（turn_gate.TurnGate）。
ask_action 是可插拔的：01 兜底 = 拒绝（不执行任何 gated 工具，安全默认），
04 换内联审批卡片。
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from threading import Lock, Thread
from typing import Any, Callable

from src import commands, goals, permissions, streaming
from src.agent import build_agent
from src.checkpoint_router import RoutingCheckpointer, install_wal_checkpoint_atexit
from src.config import Config
from src.gui.events import UiBridge
from src.gui.session_registry import (
    SessionRegistry,
    generate_session_name,
    registry_path,
)
from src.jump_in_queue import JumpInRegistry
from src.plan_mode import effective_mode
from src.turn_gate import TurnGate


@dataclass
class GuiRuntime:
    """GUI 装配产物（主窗口与 presenter 共享；close() 释放 checkpointer 连接）。"""

    config: Config
    agent: Any
    checkpointer: Any
    permission_state: dict
    registry: JumpInRegistry
    mcp_tool_count: int = 0
    mcp_injected: bool = False  # #141：--mcp 启动时 MCP 工具已注入 agent（菜单「未注入」叠加态）
    model_label: str = ""
    cancel_reasons: dict = field(default_factory=dict)
    saver_ctx: Any = None
    gate: "SchedulerGate" = None
    closed: bool = False  # close() 后 checkpointer 连接已关，DB 查询须降级
    task_done_hook: Callable | None = None  # 任务完成通知钩子（gui bgnotify；None=不通知，CLI/TUI 零影响）
    notifier_policy: Any = None  # gui 通知策略（NotificationPolicy；None=缺省 sound 开）

    def close(self) -> None:
        self.closed = True
        # #364: 取消本项目全部在途后台子代理任务（唤醒挂起 + 清子线程 checkpoint + 日志）。
        # 生命周期绑定 checkpointer：close 后子代理图写 checkpoint 必失败，主动取消比
        # 让任务以 DB 异常失败干净。注意：close_idle() 空闲回收（切项目）同样走此路径
        # → 切项目即取消该项目在途后台任务（TUI 单 agent 无此问题；GUI 多项目语义）。
        try:
            _bg_reg = getattr(self.agent, "_jarvis_bg_registry", None)
            if _bg_reg is not None:
                _bg_reg.cancel_all()
        except Exception:  # noqa: BLE001 — 清理尽力而为，不阻断 close 链
            pass
        # 级联关调度器门（SchedulerGate 由 build_runtime 挂在 runtime 上；不级联则
        # apscheduler 非 daemon 线程泄漏贯穿后续测试，CI GC 期 SIGSEGV 根因）。
        # RegistryEntry.close() 先 shutdown 再 close()，双调幂等（shutdown 置 _sched=None）。
        if self.gate is not None:
            try:
                self.gate.shutdown()
            except Exception:
                pass
        if self.saver_ctx is not None:
            self.saver_ctx.__exit__(None, None, None)
            self.saver_ctx = None
        # #91: RoutingCheckpointer 有 close()（幂等）；裸 SqliteSaver 测试直构时上方 saver_ctx.__exit__ 已释放
        closer = getattr(self.checkpointer, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:  # noqa: BLE001
                pass


def build_runtime(
    config: Config,
    *,
    model: Any | None = None,
    mcp_tools: list | None = None,
    enable_mcp: bool | None = None,  # #160: None=未指定 → 按 config.mcp_enabled 解析；显式 bool（--mcp flag）胜出
    enable_scheduled: bool = False,
    label: str | None = None,
    task_done_hook: Callable | None = None,
    notifier_policy: Any = None,
) -> tuple[GuiRuntime, "SchedulerGate"]:
    """装配 runtime + 可选 scheduler 门。enable_scheduled=False 时 scheduler 不启动（遗留 d）。"""
    config.checkpoint_db.parent.mkdir(parents=True, exist_ok=True)

    # #160: 优先级 显式 --mcp flag > 配置 mcp_enabled > 默认 True（flag 路径传 bool，未指定传 None）
    if enable_mcp is None:
        enable_mcp = bool(getattr(config, "mcp_enabled", True))

    if enable_mcp and mcp_tools is None:
        # #299: load + guard 合并入口（一次调用，预算守卫不再靠消费方自觉）
        from src.mcps import load_mcp_tools_with_budget

        mcp_tools = load_mcp_tools_with_budget(config.mcps, config.context_limit)

    # #91: 每线程独立 .db 文件（RoutingCheckpointer 懒建连接；app close() 统一释放），
    # 单文件 contextmanager 生命周期弃用（无需 __enter__/setup）。
    checkpointer = RoutingCheckpointer(config.checkpoint_db)
    # #144 模块 C：正常退出时 atexit 收尾 checkpoint db 的 -wal（best-effort、每目录幂等）
    install_wal_checkpoint_atexit(config.checkpoint_db)
    try:
        _, permission_state = permissions.build_permission_interrupts(
            config.permissions,
            hooks=config.hooks,
            project_root=config.project_root,
        )
        #347: GUI（交互前端）登记 doom HITL 询问能力（审批卡展示守卫注记）。
        permissions.enable_doom_hitl(permission_state)
        registry = JumpInRegistry()
        agent = build_agent(
            config,
            model=model,
            checkpointer=checkpointer,
            permission_state=permission_state,
            mcp_tools=mcp_tools,
            jump_in_registry=registry,
        )
    except Exception:
        checkpointer.close()
        raise
    # #143: checkpoint 保留策略 GC daemon（幂等注册表；触发点1=启动即跑一次、空闲触发点2自驱动；
    # P0 高水位接缝 on_high_watermark 属 #144-D；GUI 不显式 stop，daemon 随进程退出）
    from src import checkpoint_gc

    checkpoint_gc.spawn_gc(config.checkpoint_db.parent, config.execution_checkpoint_keep)
    runtime = GuiRuntime(
        config=config,
        agent=agent,
        checkpointer=checkpointer,
        permission_state=permission_state,
        registry=registry,
        mcp_tool_count=len(mcp_tools or []),
        mcp_injected=enable_mcp,  # #141
        model_label=label or config.model_id,
        saver_ctx=None,
    )
    runtime.task_done_hook = task_done_hook
    runtime.notifier_policy = notifier_policy

    def _sched_done(task: dict, ok: bool, detail: str, status: str = "") -> None:
        """定时任务完成 → task_done_hook（通知路径异常吞掉，不影响调度器）。"""
        if task_done_hook is None:
            return
        from src.gui.notify_policy import TaskDoneEvent

        ev = TaskDoneEvent(
            kind="scheduled",
            root=str(runtime.config.project_root),
            thread_id=f"sched-{task.get('id', '?')}",
            ok=bool(ok),
            detail=str(detail or ""),
            status=status or ("ok" if ok else "failed"),
        )
        try:
            task_done_hook(ev)
        except Exception:
            pass

    gate = SchedulerGate(runtime, enabled=enable_scheduled, on_task_done=_sched_done)
    runtime.gate = gate
    return runtime, gate


def build_runtime_for_config(home, *, model=None, enable_mcp=None, enable_scheduled=False) -> GuiRuntime:
    """测试 / 冒烟入口：home（含 jarvis.json + .env）→ runtime。"""
    from pathlib import Path as _Path

    from src.config import load_config

    config = load_config(project_root=_Path(home))
    rt, _gate = build_runtime(
        config, model=model, enable_mcp=enable_mcp, enable_scheduled=enable_scheduled
    )
    return rt


class SchedulerGate:
    """定时任务可选门（遗留 d）：enabled=False 时不启动 scheduler，单 scheduler 约束。"""

    def __init__(
        self,
        runtime: GuiRuntime,
        enabled: bool = False,
        *,
        on_task_done: Callable | None = None,
    ) -> None:
        self._sched = None
        self._runtime = runtime
        self._on_task_done = on_task_done
        if enabled:
            from src import scheduler

            self._sched = scheduler.make_scheduler(
                runtime.agent, runtime.config, on_done=self._on_task_done
            )
            self._sched.start()

    @property
    def enabled(self) -> bool:
        return self._sched is not None

    def enable(self) -> str:
        """幂等启动（遗留 d 单 scheduler 约束）：已运行 → 提示不双开。"""
        if self._sched is not None:
            return "scheduler 已在运行（单 scheduler，不会双开）"
        from src import scheduler

        self._sched = scheduler.make_scheduler(
            self._runtime.agent, self._runtime.config, on_done=self._on_task_done
        )
        self._sched.start()
        return "定时任务已启动（scheduler）"

    def jobs(self) -> list:
        return self._sched.get_jobs() if self._sched else []

    def reload(self) -> str:
        """热重载 schedules/*.json（kernel reload_schedules；未启用 → 提示文本）。"""
        from src import scheduler as _sched_mod

        if self._sched is None:
            return "定时任务未启用（本进程未 --scheduled 启动，无法热重载）"
        return _sched_mod.reload_schedules(
            self._sched, self._runtime.agent, self._runtime.config, on_done=self._on_task_done
        )

    def shutdown(self) -> None:
        if self._sched is not None:
            # wait=True：join apscheduler 主循环线程（非 daemon，不 join 则泄漏贯穿
            # 后续测试）；CI GC 期 SIGSEGV 根因之一（faulthandler 崩点时该线程存活）。
            # 测试场景无运行中 job，join 即时完成；生产退出也受益于干净 join
            # （只 join 主循环线程，job executor 线程池不在此等待范围）。
            self._sched.shutdown(wait=True)
            self._sched = None


# ---------------------------------------------------------------- 回合 worker


# #170: _turn_worker/_launch 的 pre_goal_status 缺省标记——None 是合法快照值
# （「该线程无 goal 记录」），只有未传（旧 4 参直调语义）才在 worker 侧重拍。
PRE_GOAL_UNSET: Any = object()


class GuiPresenter:
    """worker 线程宿主：start_turn 起 worker 跑 run_agent_turn，事件走 UiBridge。

    ask_action（HITL 取卡）可替换：set_ask_action(fn)；01 兜底 = 拒绝 + 提示。
    """

    def __init__(self, runtime: GuiRuntime, bridge: UiBridge) -> None:
        self.runtime = runtime
        self.bridge = bridge
        self.gate = TurnGate()
        self._ask_action: Callable[[Any, str], dict | None] | None = None
        self._turns: dict[str, Any] = {}
        self.session_registry = SessionRegistry(
            registry_path(runtime.config.project_root)
        )
        # 会话级串行锁（#undo 闪退修复）：#91 起每线程独立 .db 文件（路由检查点器），跨 tid
        # 不再共享文件/连接；按 tid 锁仍保留（图变更 worker 串行：turn/replay/fork/command）。
        self._tid_locks: dict[str, "Lock"] = {}
        self._locks_guard = Lock()
        # #170: 跨项目 goal 完成 notify 的 supplier（由 WorkspaceController 注入；
        # 未注入 = 单项目 / CLI / TUI 零影响）。active_root_supplier() → 当前活动窗口 root；
        # project_name_supplier(root) → 项目展示名（UI 展示语义，缺省回落 Path(project_root).name）。
        self._active_root_supplier: Callable[[], Any] | None = None
        self._project_name_supplier: Callable[[Any], str] | None = None
        # #364: 后台子代理生命周期事件 → 状态栏（后台线程直调；Qt signal 跨线程
        # queued connection 线程安全）。审批卡接线不做（GUI 卡片面复杂）：后台 HITL
        # 任务保持挂起 + 状态栏提示，runtime.close() 时取消（已知限制，见交付报告）。
        self._wire_bg_registry()

    def _wire_bg_registry(self) -> None:
        """#364: 给当前 agent 的后台注册表挂事件回调（幂等；重建换 agent 后由
        main_window 调用点补接——registry 同实例透传，通常无需重接）。"""
        # 防御：fake/第三方 runtime 可能无 agent 字段（#364 CI 回归：test_workspace_controller FakeRT）
        agent = getattr(self.runtime, "agent", None)
        if agent is None:
            return
        reg = getattr(agent, "_jarvis_bg_registry", None)
        if reg is None:
            return
        try:
            reg.set_callbacks(on_event=self._bg_task_event)
        except Exception:  # noqa: BLE001 — 接线失败不阻断（任务仍运行，仅无状态栏提示）
            pass

    def _bg_task_event(self, task, status: str) -> None:
        """#364: 后台任务事件 → 状态栏常驻提示（与 TUI _bg_task_event 同语义）。"""
        from src.background_subagents import (
            STATUS_AWAITING,
            STATUS_CANCELLED,
            STATUS_DONE,
            STATUS_FAILED,
        )

        name = getattr(task, "subagent_name", "?")
        tid = getattr(task, "task_id", "?")
        main_tid = getattr(task, "main_tid", "") or ""
        if status == "submitted":
            msg = f"后台任务 {tid} 已启动（{name}）"
        elif status == STATUS_AWAITING:
            msg = f"后台任务 {tid}（{name}）等待审批（GUI 暂无后台审批入口，退出时取消）"
        elif status == STATUS_DONE:
            msg = f"后台任务 {tid} 完成，结果将注入下一轮"
        elif status == STATUS_FAILED:
            msg = f"后台任务 {tid} 失败：{getattr(task, 'error', '') or '未知错误'}"
        elif status == STATUS_CANCELLED:
            msg = f"后台任务 {tid} 已取消"
        else:
            return
        try:
            self.bridge.status.emit(main_tid, msg)
        except Exception:  # noqa: BLE001 — 收尾期信号失败不影响后台线程
            pass

    def _get_lock(self, tid: str) -> "Lock":
        with self._locks_guard:
            lk = self._tid_locks.get(tid)
            if lk is None:
                lk = Lock()
                self._tid_locks[tid] = lk
            return lk

    @staticmethod
    def _pre_compact_probe(rt: Any, tid: str) -> tuple:
        """回合前 get_state 快照（压缩基线 pre 记录 + 消息总数）；失败 → ([], 0)。"""
        from src.gui import replay

        try:
            return replay.compact_probe(rt.agent, tid)
        except Exception:  # noqa: BLE001 — 快照失败不影响回合本身
            return [], 0

    def _clear_compact_baseline(self, tid: str) -> None:
        """删该会话压缩基线（会话删除 / undo 到空白时调用）。"""
        from src.gui import compact_baseline

        try:
            compact_baseline.clear_baseline(self.runtime.config.project_root, tid)
        except Exception:  # noqa: BLE001
            pass

    # ---- 会话命名（工单 05）
    def rename_session(self, tid: str, title: str) -> None:
        self.session_registry.rename(tid, title, ai_generated=False)
        self.bridge.refresh_sessions.emit()

    # ---- 会话管理（置顶/归档/克隆/删除；检查点操作走 checkpointer，注册表走 registry）
    def pin_session(self, tid: str, on: bool) -> None:
        self.session_registry.set_pinned(tid, on)
        self.bridge.refresh_sessions.emit()

    def archive_session(self, tid: str, on: bool) -> None:
        self.session_registry.set_archived(tid, on)
        self.bridge.refresh_sessions.emit()

    def clone_session(self, tid: str) -> tuple[str, str]:
        """检查点整线程复制 + 注册表「原名-副本」。返回 (说明, 新 tid)。

        复制失败不落注册表（不留「有名字没记录」的幽灵会话）：返回 (错误文案, "")。
        """
        new_tid = self.new_session_id()
        try:
            self.runtime.checkpointer.copy_thread(tid, new_tid)
        except Exception as exc:  # noqa: BLE001
            return f"克隆失败（检查点复制出错：{exc}）", ""
        title = (self.session_registry.get(tid) or {}).get("title", "").strip()
        if not title:
            title = commands.session_label(self.runtime.agent, tid)
        self.session_registry.rename(new_tid, f"{title}-副本", ai_generated=False)
        # 压缩基线/标记跟随副本（副本继承压缩后的检查点，不复制基线则副本丢屏幕历史）
        try:
            from src.gui import compact_baseline

            root = self.runtime.config.project_root
            base = compact_baseline.load_baseline(root, tid)
            if base:
                compact_baseline.save_baseline(root, new_tid, base)
            if self.session_registry.is_compacted(tid):
                self.session_registry.set_compacted(new_tid, True)
        except Exception:  # noqa: BLE001
            pass
        self.bridge.refresh_sessions.emit()
        return f"已克隆为「{title}-副本」", new_tid

    def delete_session(self, tid: str) -> str:
        """整会话删除：检查点线程 + 注册表条目（消息/文件/Inbox 不动）。"""
        try:
            self.runtime.checkpointer.delete_thread(tid)
        except Exception as exc:  # noqa: BLE001 — 检查点删失败也要清注册表，给可行动文案
            self.session_registry.delete(tid)
            self._clear_compact_baseline(tid)
            return f"会话记录已清，但检查点删除失败：{exc}"
        self.session_registry.delete(tid)
        self._clear_compact_baseline(tid)
        self.bridge.refresh_sessions.emit()
        return f"已删除会话 {tid}"

    # ---- 侧边会话（side-chat 工单 03：GUI 装配层，内核 = commands.open_side/close_side）
    def open_side(self, tid: str) -> tuple[str, str]:
        """开侧边会话：内核 fork 主线 head + 注入 side 边界 + 自动切 Plan（只读）。

        内核拒（空会话/已在 side/已有 side）-> (文案, "")，不动注册表。
        """
        text, new_tid = commands.open_side(
            self.runtime.agent, tid, self.runtime.permission_state
        )
        if new_tid is None:
            return text, ""
        title = (self.session_registry.get(tid) or {}).get("title", "").strip()
        if not title:
            title = commands.session_label(self.runtime.agent, tid)
        self.session_registry.rename(new_tid, f"{title}-side", ai_generated=False)
        self.bridge.refresh_sessions.emit()
        return text, new_tid

    def close_side(self, tid: str) -> tuple[str, str]:
        """回主线 = 删除 side 会话（关了就没了：checkpoint + 注册表均移除）。

        非 side 会话 -> 内核拒绝文案 + ""，不动注册表。
        """
        text, parent = commands.close_side(
            self.runtime.agent, tid, self.runtime.permission_state
        )
        if parent is None:
            return text, ""
        self.session_registry.delete(tid)
        self.bridge.refresh_sessions.emit()
        return text, parent

    def is_side(self, tid: str) -> bool:
        """指定会话是否处于 side 状态（线程级 permission_state）。"""
        state = self.runtime.permission_state
        return bool(state) and bool(permissions.side_active(state, tid))

    def side_parent(self, tid: str) -> str:
        """side 会话归属的主线 tid；非 side / 无状态 -> ""（None 归一）。"""
        state = self.runtime.permission_state
        if not state:
            return ""
        return permissions.side_parent(state, tid) or ""

    def side_child(self, tid: str) -> str:
        """指定主线会话持有的 side tid；无 / 无状态 -> ""（None 归一）。"""
        state = self.runtime.permission_state
        if not state:
            return ""
        return permissions.side_child(state, tid) or ""

    def _maybe_name(self, tid: str, ok: bool) -> None:
        """首轮成功结束 → 后台 AI 命名（已有短名/摘要的不动；失败静默回落）。"""
        if not ok:
            return
        if getattr(self.runtime, "closed", False):
            # 项目已释放（从列表移除 / app 收尾）：不读已关的 checkpointer DB，跳过命名
            return
        if self.session_registry.get(tid) is not None:
            return
        user_text = commands.first_human_text(self.runtime.agent, tid) or ""

        def _n() -> None:
            model = getattr(self.runtime.agent, "_jarvis_model", None)
            # #363: 命名优先杂务小模型（未配置 → None，照走主模型）
            small = getattr(self.runtime.agent, "_jarvis_small_model", None)
            name = generate_session_name(model, user_text, small_model=small)
            if name:
                self.session_registry.rename(tid, name, ai_generated=True)
                self.bridge.refresh_sessions.emit()

        Thread(target=_n, daemon=True, name=f"jarvis-gui-name-{tid[:10]}").start()

    # ---- HITL 取卡（01 兜底：拒绝，安全默认；04 换审批卡片）
    def set_ask_action(self, fn: Callable[[Any, str], dict | None]) -> None:
        self._ask_action = fn

    # ---- #170: 跨项目 goal 完成 notify supplier（WorkspaceController switch_project 注入）
    def set_active_root_supplier(self, fn: Callable[[], Any]) -> None:
        """fn(): 当前活动窗口的 root（无参 → 现在活动项目根）。"""
        self._active_root_supplier = fn

    def set_project_name_supplier(self, fn: Callable[[Any], str]) -> None:
        """fn(root) → 项目展示名（UI 展示语义；异常/空回落 Path(project_root).name）。"""
        self._project_name_supplier = fn

    @staticmethod
    def _goal_status_snapshot(thread_id: str) -> str | None:
        """该线程 goal 当前状态快照（无记录 / 异常 → None）——绝不能炸穿回合。"""
        # goals 走模块顶层导入（#170 修复）：worker 热路径首次 import 约 2.7ms，
        # 会拖慢 start_turn 起的 worker 线程、拖垮 idle 重投竞态（test_gui_queue_jump）；
        # 顶层导入把成本挪到 GUI 装配期，worker 侧只剩文件检查（约 0.2ms）。
        try:
            g = goals.goal_status(thread_id=thread_id)
        except Exception:  # noqa: BLE001 — 快照失败不影响回合本身
            return None
        return getattr(g, "status", None)

    def _emit_cross_project_goal_notice(
        self, kick_tid: str, pre_status: str | None
    ) -> None:
        """#170：回合正常收口后，若 goal 恰在本轮转入终态且活动窗口 owner ≠ goal 所属
        项目 → 发一条 app 级 notify（空 tid，走主槽路由，绕开 #43 的 per-thread _tid_owned
        门），文案「{项目名} 的 goal 任务已完成，切回查看」。

        pre/post 双快照是承重结构：只看 post 会在「goal 早已完成」的会话每次普通轮误发。
        任一 supplier 缺失 → 跳过（单项目 / CLI / TUI 零影响）。best-effort：整体
        try/except，失败绝不炸穿回合。"""
        try:
            if self._active_root_supplier is None or self._project_name_supplier is None:
                return
            if pre_status is None or pre_status in goals.TERMINAL_STATUSES:
                return  # 无 goal / 进回合前已终态 → 本轮不是「刚转入」，重复门
            post = self._goal_status_snapshot(kick_tid)
            if post is None or post not in goals.TERMINAL_STATUSES:
                return  # 本轮未收口（仍非终态）
            active_root = self._active_root_supplier()
            if not active_root:
                return
            from src.gui.runtime_registry import normalize_root_key

            own_root = self.runtime.config.project_root
            if normalize_root_key(active_root) == normalize_root_key(own_root):
                return  # owner 匹配 → 正常 [目标续跑] 卡已展示，不重复
            try:
                name = self._project_name_supplier(active_root)
            except Exception:  # noqa: BLE001
                name = None
            if not name:
                from pathlib import Path

                name = Path(str(own_root)).name
            self.bridge.notify.emit(f"{name} 的 goal 任务已完成，切回查看", "")
        except Exception:  # noqa: BLE001 — notify 是增强，失败不炸回合
            pass

    def _default_ask(self, inv: Any, tid: str) -> dict | None:
        self.bridge.notify.emit(
            f"工具 {inv.name} 需审批：GUI 审批卡片尚未启用（工单 04），本轮已拒绝执行。",
            tid,
        )
        return {"decision": "reject"}

    def _queue_aware_ask(self, its, tid: str):
        """#378: GUI 队列呈现包装——本轮 ≥2 张审批卡时逐卡前置「审批请求 k/N」
        位置标记（瞬态 notify；排队呈现）；单卡静默（旧单卡路径不变，AC4）。
        卡片来源标记（子代理名称/任务/worktree）由 ApprovalCard requester 行承载。"""
        from src.approval_queue import queue_stats

        stats = queue_stats(its)
        seen = {"n": 0}
        ask = self._ask_action or self._default_ask

        def _ask(inv: Any) -> dict | None:
            seen["n"] += 1
            if stats["total"] >= 2:
                self.bridge.notify.emit(f"审批请求 {seen['n']}/{stats['total']}", tid)
            return ask(inv, tid)

        return _ask

    def wake_parked(self, tid: str) -> int:
        """唤醒该线程停车中的审批卡片（= CardAsk 卡片「放弃」），
        使停止/重建路径能释放回合门；默认 _default_ask 无此属性 = no-op 返回 0。
        根因（#4）：回合停在 CardSession.wait 时点停止，gate 永不 finish，
        后续消息全部排队且永不发出。"""
        ask = self._ask_action or self._default_ask
        wake = getattr(ask, "wake_parked", None)
        return wake(tid) if callable(wake) else 0

    def parked_payloads(self, tid: str) -> list:
        """#41：该线程停车中的审批卡片 payload 只读视图（pane 冷建再水合用）；
        默认 _default_ask 无此属性 = 空列表（no-op）。"""
        ask = self._ask_action or self._default_ask
        get = getattr(ask, "parked_payloads", None)
        return get(tid) if callable(get) else []

    # ---- 提交
    def start_turn(
        self,
        tid: str,
        user_text: str,
        *,
        user_input: Any | None = None,
        user_input_fallback: str | None = None,
        images: list[str] | None = None,
    ) -> str:
        """入回合门。返回 'started' / 'queued'。queued 时该 thread 提示「已排队 N」。

        FIFO 重投：worker 结束时 gate.finish 出队下一条并再走 start_turn（重新入门）。
        """
        if user_input is None and images:
            from src.gui.image_strip import build_image_submit

            user_input, user_input_fallback, _ = build_image_submit(user_text, images)
        verdict = self.gate.try_start(tid, user_text, images=images)
        if verdict == "queued":
            n = self.gate.queued_count(tid)
            self.bridge.notify.emit(f"该会话回合进行中，消息已排队（当前第 {n} 条）。", tid)
            return verdict
        # #170: goal 进回合前快照在调用方（UI 线程）取——worker 热路径零新增（快照进
        # worker 会把 start_turn 起的线程拖慢，翻掉 idle 重投竞态，见 test_gui_queue_jump）。
        # 未注入 supplier（单项目 / CLI / TUI / 测试）时完全不取快照：主路径保持基线
        # 零成本，emit 端按「supplier 缺失」门跳过，None = 「该线程无 goal 记录」。
        if self._active_root_supplier is None or self._project_name_supplier is None:
            pre_goal_status = None
        else:
            pre_goal_status = self._goal_status_snapshot(self.side_parent(tid) or tid)
        self._launch(tid, user_text, user_input, user_input_fallback, pre_goal_status)
        return verdict

    def _launch(
        self,
        tid: str,
        user_text: str,
        user_input: Any | None,
        user_input_fallback: str | None,
        pre_goal_status: Any = PRE_GOAL_UNSET,
    ) -> None:
        th = Thread(
            target=self._turn_worker,
            args=(tid, user_text, user_input, user_input_fallback, pre_goal_status),
            daemon=True,
            name=f"jarvis-gui-turn-{tid[:10]}",
        )
        self._turns[tid] = th
        th.start()

    def cancel(self, tid: str) -> None:
        from src import shell_backend as _sb

        self.gate.request_cancel(tid)
        _sb.kill_active(owner=tid)  # gui15 条目7 + #180：按会话定界立即杀掉本 thread 的 execute 进程树（不再「等当前步骤跑完才停」，也不再连坐其他会话）
        self.wake_parked(tid)  # #4：停在审批卡片的回合必须被唤醒放弃，否则 gate 卡死、消息永排队
        self.bridge.status.emit(tid, "已停止")

    @staticmethod
    def _emit_task_done(rt, tid: str, ok: bool, cancelled: bool = False) -> None:
        """回合结束（非取消）→ task_done_hook 发 TaskDoneEvent（gui bgnotify；取消=用户有意识操作，不提醒）。"""
        if cancelled:
            return
        hook = getattr(rt, "task_done_hook", None)
        if hook is None:
            return
        from src.gui.notify_policy import TaskDoneEvent

        ev = TaskDoneEvent(
            kind="chat",
            root=str(getattr(rt.config, "project_root", "")),
            thread_id=tid,
            ok=bool(ok),
        )
        try:
            hook(ev)
        except Exception:
            pass

    @staticmethod
    def _turn_callbacks(b: UiBridge, tid: str) -> dict:
        """共享回调工厂（工单 06 思考块 + 去重）：on_thinking 增量已上屏，
        则 on_reasoning_end 不重发全文（防网关 finalize 型推理双显）；
        仅 finalize 型推理（增量未流出）时补发全文。每个消息块结束重置。"""
        streamed = [False]

        def on_thinking(d: str) -> None:
            if d:
                streamed[0] = True
            b.thinking.emit(tid, d)

        def on_reasoning_end(text: str) -> None:
            full = (text or "").strip()
            if full and not streamed[0]:
                b.thinking.emit(tid, full)
            streamed[0] = False

        return {
            "on_message_delta": lambda d: b.message_delta.emit(tid, d),
            "on_message_end": lambda t: b.message_end.emit(tid, t),
            "on_tool_call": lambda n, a, e, o=None, depth=0: b.tool_call.emit(
                tid, n, a, e, o or "", depth
            ),
            "on_subagent": lambda n, s, depth=0: b.subagent.emit(tid, n, s, depth),
            "on_status": lambda s: b.status.emit(tid, s),
            "on_thinking": on_thinking,
            "on_reasoning_end": on_reasoning_end,
        }

    # ---- worker（worker 线程；只 emit 信号 + 调 runtime，不碰 widget）
    def _turn_worker(
        self,
        tid: str,
        user_text: str,
        user_input: Any | None,
        user_input_fallback: str | None,
        pre_goal_status: Any = PRE_GOAL_UNSET,
    ) -> None:
        rt = self.runtime
        b = self.bridge
        # #119: goal auto-kick routing convergence——side session goal actions (fatal
        # goal_block / after_turn bookkeeping / prompt reinjection) all route to the mainline thread
        # (the single source of truth for goals); for mainline sessions kick_tid == tid, so original behavior is unchanged.
        kick_tid = self.side_parent(tid) or tid
        # #400: 续跑提示行——本回合输入是 goal 续跑/收尾/变更标签行（[目标续跑 n/m] 等）时
        # 通知前端在消息流渲染安静提示（main_window 去重：同一目标连续续跑不刷屏）。
        # goal_input_label 纯函数（startswith+regex），普通回合零成本；side 回合收敛主线
        # （kick_tid 同 #119 口径）。
        if goals.goal_input_label(user_text) is not None:
            b.goal_hint.emit(kick_tid, user_text)
        t0 = time.monotonic()
        ok = False
        turn = None
        pre_records: list = []
        pre_count = 0
        b.turn_started.emit(tid)
        with self._get_lock(tid):
            # 压缩基线 pre 快照（与回合同锁，防并发 get_state 交错）
            pre_records, pre_count = self._pre_compact_probe(rt, tid)
            # #170: goal 进回合前快照（start_turn 已在调用方取好传入，新回合热路径
            # 零新增；仅未传——旧 4 参直调语义——才在 worker 内补快照。None 是合法值
            # （「该线程无 goal 记录」），不得触发重拍（重复门承重，见 _emit_cross_project_goal_notice）
            if pre_goal_status is PRE_GOAL_UNSET:
                pre_goal_status = self._goal_status_snapshot(kick_tid)
            try:
                # #302 漂移 d（核实结论，不沉默）：TUI 的 filter_pending_interrupts 服务其
                # modal 世代机制（_resolved_hitl/_hitl_generation 抑制 replay 轮重问已决
                # interrupt）；GUI 无该机制、审批卡常驻且必经显式操作裁决——replay 重问
                # 是 fail-safe 方向（重走审批而非静默放行），确认非遗漏，不补过滤。
                turn = streaming.run_agent_turn(
                    rt.agent,
                    tid,
                    user_input if user_input is not None else user_text,
                    handle_interrupts=lambda its: streaming.collect_interrupt_decisions(
                        its,
                        self._queue_aware_ask(its, tid),
                        permission_state=rt.permission_state,
                        thread_id=tid,
                        on_always_approve=lambda n: b.notify.emit(
                            f"已永久放行 {n}（写入 jarvis.json，以后自动放行）",
                            tid,
                        ),
                    ),
                    callbacks=self._turn_callbacks(b, tid),
                    on_fallback_message=lambda t: b.fallback.emit(tid, t),
                    is_cancelled=lambda: self.gate.is_cancelled(tid),
                    permission_state=rt.permission_state,
                    project_root=rt.config.project_root,
                    max_steps=rt.config.execution_max_steps,
                    model_image_input=rt.config.model_image_input,
                    user_input_fallback=user_input_fallback,
                    auto_compact_on_overflow=bool(getattr(rt.config, "execution_auto_compact_on_overflow", True)),
                    auto_compact_max_attempts=int(getattr(rt.config, "execution_auto_compact_max_attempts", 1)),
                )
                ok = turn.ok
                # #7 验收 b：成功路径先 notify（一次性层顶出）后 turn_done（回落常驻层）
                self.bridge.notify.emit(f"回合{'完成' if ok else '放弃/取消'}（{time.monotonic() - t0:.1f}s）", tid)
                self.bridge.turn_done.emit(tid, bool(ok))
            except Exception as exc:  # noqa: BLE001 — worker 边界兜底，错误回主线程展示
                # #27 触发源 1：回合 fatal error → goal 进 blocked（best-effort，块失败不掩盖原错误）
                try:
                    from src import goals as _goals

                    # #119: block action converges on the mainline thread (side itself has no goal record;
                    # NoGoalError is swallowed by the outer except below, zero side effect)
                    _goals.goal_block(thread_id=kick_tid, reason=f"回合致命错误（{type(exc).__name__}）")
                except Exception:
                    pass
                b.turn_done.emit(tid, False)
                b.notify.emit(streaming.format_agent_error(exc), tid)
            finally:
                self._turns.pop(tid, None)
                b.refresh_sessions.emit()
                # #goal 06: 自动续跑收口（与 TUI 票 05 同款）——turn 正常结束（turn 非
                # None）时走 goals.after_turn 单一收口序列：active=runtime 未关闭
                # （closed 时不记账、不重投；预算终态标记无门，收口前行为不变）。
                # prompt 出收口后留在本适配器：入 TurnGate FIFO（此刻 tid 仍在 _running
                # → try_start 返回 queued；紧随 finish_full 弹头重投，零新机制）。
                if turn is not None:
                    from src import goals as _goals

                    # #119: goal bookkeeping / auto-kick converges to the mainline thread (kick_tid)——
                    # plan_mode is read on the mainline (side is forced plan; reading the side tid would misreport the mainline mode);
                    # when the mainline is running → put into that FIFO (reinject at mainline's finish_full, consistent
                    # with the legacy mainline path); when the mainline is not running (typical when the turn is in a side session)
                    # → start a new mainline turn, otherwise try_start's started branch would drop the prompt and the gate would get stuck.
                    result = _goals.after_turn(
                        kick_tid,
                        turn,
                        user_text,
                        plan_mode=effective_mode(rt.permission_state, kick_tid) == "plan",
                        active=not getattr(rt, "closed", False),
                        # #404: 无汇报索取阈值（runtime.config 缺字段 → 内核缺省 10）
                        progress_every_turns=int(
                            getattr(
                                rt.config,
                                "goals_progress_every_turns",
                                _goals.PROGRESS_EVERY_TURNS_DEFAULT,
                            )
                        ),
                        # #406: 无进展检测阈值（runtime.config 缺字段 → 内核缺省 4 / 8）
                        no_progress_repeat=int(
                            getattr(
                                rt.config,
                                "goals_no_progress_repeat",
                                _goals.NO_PROGRESS_REPEAT_DEFAULT,
                            )
                        ),
                        no_change_turns=int(
                            getattr(
                                rt.config,
                                "goals_no_change_turns",
                                _goals.NO_CHANGE_TURNS_DEFAULT,
                            )
                        ),
                    )
                    if result.prompt:
                        if self.gate.is_running(kick_tid):
                            self.gate.try_start(kick_tid, result.prompt)
                        else:
                            self.start_turn(kick_tid, result.prompt)
                    # #170: 跨项目 goal 完成 app 级 notify（owner ≠ goal 所属项目 → 空 tid 主槽）
                    self._emit_cross_project_goal_notice(kick_tid, pre_goal_status)
                # 首轮成功 → 后台 AI 命名（工单 05）
                self._maybe_name(tid, ok)
                # 非破坏性压缩基线（#compact 显示）：回合后消息数收缩 = 本轮压缩过，
                # 把 pre 记录追加进该会话基线 + 会话标记 compacted（标签行 🗜）。
                if pre_count and not getattr(rt, "closed", False):
                    try:
                        from src.gui import compact_baseline

                        root = rt.config.project_root
                        st = rt.agent.get_state(commands.thread_config(tid))
                        post_msgs = ((st.values or {}).get("messages")) or [] if st else []
                        if len(post_msgs) < pre_count:
                            compact_baseline.save_baseline(
                                root, tid,
                                compact_baseline.load_baseline(root, tid) + pre_records,
                            )
                            self.session_registry.set_compacted(tid, True)
                    except Exception:  # noqa: BLE001 — 基线是增强，不炸收尾
                        pass
                # 任务完成通知（必须在 gate.finish 前读取消位；取消不发）
                self._emit_task_done(rt, tid, ok, cancelled=self.gate.is_cancelled(tid))
                # FIFO 重投：出队下一条排队消息，重新入门起新回合（工单 03）
                nxt_full = self.gate.finish_full(tid)
                if nxt_full is not None and not getattr(rt, "closed", False):
                    # runtime 已关（项目从列表移除 / app 收尾）：不重投新回合，避免再读已关 DB；
                    # 释放路径已清过队列，这里是并发竞态兜底（残余项直接丢弃）
                    b.queued_flush.emit(tid, nxt_full[0], nxt_full[1])
                    self.start_turn(tid, nxt_full[0], images=nxt_full[1])

    # ---- 回放（时间旅行，ticket 09）
    def start_replay(self, tid: str, checkpoint_id: str) -> None:
        th = Thread(
            target=self._replay_worker,
            args=(tid, checkpoint_id),
            daemon=True,
            name=f"jarvis-gui-replay-{tid[:10]}",
        )
        th.start()

    def _replay_worker(self, tid: str, checkpoint_id: str) -> None:
        rt = self.runtime
        b = self.bridge
        b.status.emit(tid, f"从快照 {checkpoint_id[:10]} 重放…")
        with self._get_lock(tid):
            try:
                streaming.run_agent_turn(
                    rt.agent,
                    tid,
                    None,
                    checkpoint_id=checkpoint_id,
                    handle_interrupts=lambda its: streaming.collect_interrupt_decisions(
                        its,
                        self._queue_aware_ask(its, tid),
                        permission_state=rt.permission_state,
                        thread_id=tid,
                    ),
                    callbacks=self._turn_callbacks(b, tid),
                    on_fallback_message=lambda t: b.fallback.emit(tid, t),
                    permission_state=rt.permission_state,
                    project_root=rt.config.project_root,
                    max_steps=rt.config.execution_max_steps,
                )
            except Exception as exc:  # noqa: BLE001
                b.notify.emit(streaming.format_agent_error(exc), tid)
            finally:
                b.refresh_sessions.emit()

    # ---- 分支（工单 09：fork 出新 thread，主线程切换）
    def run_fork(self, tid: str, checkpoint_id: str) -> None:
        th = Thread(
            target=self._fork_worker, args=(tid, checkpoint_id),
            daemon=True, name=f"jarvis-gui-fork-{tid[:10]}",
        )
        th.start()

    def _fork_worker(self, tid: str, checkpoint_id: str) -> None:
        rt = self.runtime
        b = self.bridge
        with self._get_lock(tid):
            try:
                # #433: 会话绑定根透传（GUI 多项目 fork 的快照/GC 文案读对项目的配置）
                note, new_tid = commands.fork(
                    rt.agent, tid, checkpoint_id, root=rt.config.project_root
                )
                if new_tid:
                    b.switch_session.emit(new_tid, note)
                else:
                    b.notify.emit(note or "分叉失败", tid)
            except Exception as exc:  # noqa: BLE001
                b.notify.emit(f"分叉失败: {exc}", tid)
            finally:
                b.refresh_sessions.emit()

    # ---- 侧边会话（#94：/side 提交后台 worker，UI 不阻塞 P6；7 步流程；
    #      #107② 去 gate 快拒：回合运行中也可开；
    #      #118 无锁开侧：每 thread 独立 .db 路由，open_side 对源线程 DB 只读
    #      （get_state/get_state_history），side tid 为新线程走自己的写路由——不抢源线程回合锁）
    def submit_side_open(self, tid: str) -> None:
        th = Thread(
            target=self._side_open_worker,
            args=(tid,),
            daemon=True,
            name=f"jarvis-gui-side-{tid[:10]}",
        )
        th.start()

    def _side_open_worker(self, tid: str) -> None:
        rt = self.runtime
        b = self.bridge
        try:
            text, new_tid = commands.open_side(rt.agent, tid, rt.permission_state)
            if new_tid:
                title = (self.session_registry.get(tid) or {}).get("title", "").strip()
                if not title:
                    title = commands.session_label(rt.agent, tid)
                self.session_registry.rename(new_tid, f"{title}-side", ai_generated=False)
                b.switch_session.emit(new_tid, text)  # → _on_switch_session → _switch_to（右槽自动展开）
            else:
                b.notify.emit(text, tid)
        except Exception as exc:  # noqa: BLE001
            b.notify.emit(f"开侧边会话失败: {exc}", tid)
        finally:
            # #118：拒绝/异常也发完成信号 → 主线程清「开侧边会话（后台处理中…）」占位（精确串匹配才清）
            b.refresh_sessions.emit()
            b.side_open_finished.emit(tid)

    # ---- 命令 worker（undo/compact/snapshot 等消息层操作，ticket 08/09）
    def run_command(self, fn: Callable[[], str], tid: str) -> None:
        th = Thread(target=self._command_worker, args=(fn, tid), daemon=True)
        th.start()

    def _command_worker(self, fn: Callable[[], str], tid: str) -> None:
        b = self.bridge
        with self._get_lock(tid):
            try:
                result = fn()
                # #7：空结果零 notify；非空按 tid 路由主/侧槽
                if result:
                    b.notify.emit(result, tid)
            except Exception as exc:  # noqa: BLE001
                b.notify.emit(f"命令失败: {exc}", tid)
            finally:
                b.refresh_sessions.emit()

    # ---- 无锁即时命令 worker（Issue #70：只读档/内存开关档不抢 per-tid 锁，回合中不排队）
    def run_command_now(self, fn: Callable[[], str], tid: str) -> None:
        """无锁即时命令：不触碰回合状态的命令（只读档 checkpoint 快照读、
        内存开关档 permission_state 单键写）——契约同 run_command（结果 notify
        按 tid 路由、refresh_sessions 收尾），但不取 per-tid 回合锁，
        回合进行中即时执行即时输出。锁敏感命令必须继续走 run_command。"""
        th = Thread(
            target=self._command_worker_now, args=(fn, tid),
            daemon=True, name=f"jarvis-gui-immediate-{tid[:10]}",
        )
        th.start()

    def _command_worker_now(self, fn: Callable[[], str], tid: str) -> None:
        b = self.bridge
        try:
            result = fn()
            # #7：空结果零 notify；非空按 tid 路由主/侧槽
            if result:
                b.notify.emit(result, tid)
        except Exception as exc:  # noqa: BLE001
            b.notify.emit(f"命令失败: {exc}", tid)
        finally:
            b.refresh_sessions.emit()

    # ---- 会话（ticket 05）
    def new_session_id(self) -> str:
        return f"session-{uuid.uuid4().hex[:8]}"

    def session_ids(self) -> list[str]:
        # close() 后（或排队的 refresh_sessions 信号晚到）查已关 DB 会炸穿事件循环
        if getattr(self.runtime, "closed", False):
            return []
        return commands.session_thread_ids(self.runtime.agent)

    # ---- 会话标签（registry 优先；DB 已关时退化为 tid 短名）
    def session_label(self, tid: str) -> str:
        if getattr(self.runtime, "closed", False):
            return tid
        return self.session_registry.label(self.runtime.agent, tid)

    # ---- skill 补全池（工单 10：逐次重扫不缓存，新 skill 即现；异常 → []）
    def skills_catalog(self) -> list:
        from src.skill_discovery import discover_skill_catalog

        try:
            return discover_skill_catalog(self.runtime.config)
        except Exception:  # noqa: BLE001 — 补全池缺失不崩 app
            return []
