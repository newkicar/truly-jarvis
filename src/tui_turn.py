"""回合编排 presenter（架构评审候选①）：per-turn 流式状态与回调的唯一归属地。

JarvisApp._stream_agent 原为 155 行方法内嵌 12 个闭包，共享 6 份 per-turn
可变状态。本 module 把它们提升为 TurnPresenter 的实例属性与方法——UI 动作
仍经由宿主 app 的既有方法完成（call_from_thread 编组不变），JarvisApp 只留
薄壳入口。渲染格式化继续走 tui_format 纯函数。
"""
from __future__ import annotations

import json
from time import time

from textual.css.query import NoMatches
from textual.widgets import RichLog
from textual.worker import get_current_worker

from src import commands, goals, streaming
from src.plan_mode import effective_mode
from src.tui_format import (
    AiStreamThrottler,
    format_tool_call,
    reasoning_block_markup,
    tool_detail_block,
    tool_detail_worth_expanding,
)


class TurnPresenter:
    """单轮对话的流式呈现与编排。

    持有 per-turn 可变状态（throttler / stream_active / cancel_notified /
    start_mode），把原 _stream_agent 的闭包团变成方法；宿主 app 引用仅在
    编排边界上使用。
    """

    def __init__(
        self,
        app,
        user_input: str | list | None,
        checkpoint_id: str | None,
        *,
        image_input: str | None = None,
        image_fallback: str | None = None,
        thread_id: str | None = None,
    ):
        self.app = app
        # tui-ux14 #03: spawn 时捕获本轮归属 thread（YOLO bg 切会话后 app.thread_id 已被换走）
        # tui-ux22 03: 双 pane——显式传入本轮 tid（侧栏回合）时优先于 app.thread_id
        self.thread_id = thread_id if thread_id is not None else app.thread_id
        self.user_input = user_input
        self.checkpoint_id = checkpoint_id
        self.image_input = image_input  # #03: model.image_input 能力门（None=读 config 默认）
        self.image_fallback = image_fallback  # #03: 被拒时改发的纯文本路径引用
        self.started = time()
        # 模式标注取流开始时的快照（中途 Tab 切换不改变本轮回复的归属）；
        # 先于 log 的 UI 往返捕获，与重构前顺序一致。
        self.start_mode = effective_mode(app.permission_state, self.thread_id)
        # #424: 本构造在流式 worker 线程内执行（_stream_agent）；app 收尾/拆屏时序下
        # #messages 可能已移除——NoMatches 经 future 回抛 worker 炸掉整个 turn
        # （#422 undo 路径同族）。守卫后 log=None，下游各使用点（write_line /
        # _finalize_ai_stream / write_tool_entry / always-approve / fallback）
        # None 守卫 no-op；只吞 NoMatches、其余异常照抛，正常路径零行为变化。
        try:
            self.log: RichLog | None = app.call_from_thread(
                app.query_one, "#messages", RichLog
            )
        except NoMatches:
            self.log = None
        self.throttler = AiStreamThrottler()
        self.stream_active = False
        self.cancel_notified = False
        self.worker = None  # run() 进入 worker 线程后填充
        self._turn_incomplete_seen = False  # #goal 05: HITL 悬挂中断标记（续跑判定排除链）

    # ---- 基础设施 ----

    def cancelled(self) -> bool:
        return bool(self.worker and self.worker.is_cancelled)

    def write_line(self, text: str) -> None:
        if self.log is None:
            return  # #424: 屏已拆（捕获期 NoMatches）——结果无处上屏，no-op
        if not self.cancelled():
            self.app.call_from_thread(self.log.write, text)

    def _finalize_log(self, text) -> None:
        """#424: 正文/回落收尾的共用出口——log=None（屏已拆）时整体 no-op。

        app._finalize_ai_stream 内部直接 log.write，传 None 会在 UI 线程炸
        AttributeError 回抛 worker；守卫收拢在本 presenter 侧，app 内核零改动。
        """
        if self.log is None:
            return
        self.app.call_from_thread(
            self.app._finalize_ai_stream, self.log, text, self.start_mode
        )

    def _fallback_message(self, text) -> None:
        """#424: run() 的 on_fallback_message——text 空时回落 throttler 缓冲。"""
        self._finalize_log(text or self.throttler.buffer)

    def _proxy_review_marker(self, name: str, depth: int, err: bool) -> str | None:
        # #20: 最近裁决为 allow 时显示 ⚡ proxy-review 放行标记；否则 None
        if err:
            return None
        from rich.markup import escape

        from src.proxy_reviewer import review_last_record

        rec = review_last_record(self.app.permission_state, name, self.thread_id or "")
        if not rec or rec.get("outcome") != "allow":
            return None
        v = str(rec.get("verdict") or "")
        detail = f"{v}：{rec.get('reasoning')}" if v else str(rec.get("rationale") or rec.get("note") or "")
        detail = str(detail)[:60]
        return f"\n{'  ' * depth}[yellow]⚡ proxy-review 放行 {escape(detail)}[/yellow]".rstrip()

    def _proxy_s_marker(self, name: str, depth: int, err: bool) -> str | None:
        # #52/#54: S 档静默放行显示 ⚡ 代批放行标记（FIFO 消费本 thread 的 S 事件账本首条）；
        # 非 execute / 失败 / 账本空 → None（不显示）
        if err or name != "execute":
            return None
        from rich.markup import escape

        from src.permissions import PROXY_S_EVENTS_KEY

        events = (
            (self.app.permission_state.get(PROXY_S_EVENTS_KEY) or {}).get(self.thread_id or "") or []
        )
        if not events:
            return None
        ev = events.pop(0)
        rule = escape(str(ev.get("rule") or "?"))
        cmd = escape(str(ev.get("cmd") or ""))
        return f"\n{'  ' * depth}[yellow]⚡ 代批放行 [{rule}] {cmd}[/yellow]".rstrip()

    # ---- 流式头部/正文 ----

    def reset_header(self) -> None:
        self.throttler.reset()
        self.stream_active = False
        self.app.call_from_thread(self.app._hide_ai_stream)

    def refresh_stream(self, force: bool = False) -> None:
        if self.cancelled() or not self.throttler.buffer:
            return
        if not self.stream_active:
            self.app.call_from_thread(self.app._show_ai_stream)
            self.stream_active = True
        if force or self.throttler.due():
            self.throttler.mark_refreshed()
            self.app.call_from_thread(self.app._update_ai_stream, self.throttler.buffer)

    # ---- 回调（对应原闭包）----

    def on_message_end(self, segment) -> None:
        if not isinstance(segment, str):
            segment = commands.content_to_text(segment)
        if self.cancelled() or not segment.strip():
            return
        self.refresh_stream(force=True)
        self._finalize_log(segment)
        self.throttler.reset()
        self.stream_active = False

    def on_message_delta(self, delta) -> None:
        if self.cancelled():
            if not self.cancel_notified:
                self.on_cancelled()
            return
        if not isinstance(delta, str):
            return
        self.throttler.append(delta)
        self.refresh_stream()

    def on_subagent(self, name: str, status: str, depth: int) -> None:
        indent = max(0, depth - 1)
        prefix = "  " * indent
        self.write_line(f"{prefix}[yellow]▌ [{name}] {status}[/yellow]")

    def on_tool_call(self, name: str, args: str, err: bool, output: str | None, depth: int) -> None:
        # tui-ux19: 值得展开（失败/有输出/长参数）→ 注册可点击工具条目（折叠态上屏 + 展开态待命）；
        # 否则普通单行调用（write_line 已含取消守卫）。
        detail = tool_detail_worth_expanding(name, args, error=err, output=output)
        collapsed = format_tool_call(name, args, error=err, output=output, indent=depth, detail=detail)
        marker = self._proxy_review_marker(name, depth, err)
        if marker:
            collapsed += marker
        s_marker = self._proxy_s_marker(name, depth, err)
        if s_marker:
            collapsed += s_marker
        if detail and not self.cancelled() and self.log is not None:
            expanded = tool_detail_block(name, args, error=err, output=output, indent=depth)
            if marker:
                expanded += marker
            if s_marker:
                expanded += s_marker
            self.app.call_from_thread(self.log.write_tool_entry, collapsed, expanded)
        else:
            self.write_line(collapsed)
        if name == "write_todos" and not self.cancelled():
            self.app.call_from_thread(self.app._refresh_todos_panel)
        # #goal 05: 目标建立即时 notify（spec story 21）；参数 JSON 取 objective，失败回落原文前 60 字
        if name == "create_goal" and not err and not self.cancelled():
            obj = None
            try:
                obj = json.loads(args).get("objective")
            except (ValueError, TypeError):
                pass
            if not obj:
                obj = (args or "")[:60]
            self.app.call_from_thread(self.app.notify, f"已设目标：{obj}", timeout=3)

    def on_reasoning_end(self, text: str) -> None:
        # tui-ux19: 思考内容上屏（💭 淡色斜体块，对标正文区分；正文之后渲染）
        if self.cancelled() or not (text or "").strip():
            return
        self.write_line(reasoning_block_markup(text.strip()))

    def on_status(self, text: str) -> None:
        self.write_line(f"[i][dim]… {text}[/dim][/i]")

    def on_cancelled(self) -> None:
        self.cancel_notified = True
        self.stream_active = False
        self.app.call_from_thread(self.app._hide_ai_stream)
        self.write_line("[i][dim]（已取消）[/dim][/i]")

    def handle_interrupts(self, interrupts):
        filtered = streaming.filter_pending_interrupts(
            interrupts,
            self.app._resolved_hitl.get(self.thread_id, set()),
        )
        if not filtered:
            return None
        self.app._pending_hitl_keys = {
            streaming.interrupt_action_key(action)
            for interrupt in filtered
            for action in (getattr(interrupt, "value", None) or {}).get("action_requests", [])
        }
        # #378 并发审批队列：本轮队列统计（总卡数 + 可批量允许卡数）→ 逐卡
        # 透传位置标记与批量按钮显隐；seen 计数按弹卡序递增（collect 单 worker
        # 线程串行调用，无竞态）。
        from src.approval_queue import queue_stats

        stats = queue_stats(filtered)
        seen = {"n": 0}

        def ask_action(inv):
            seen["n"] += 1
            return self.app.call_from_thread(
                self.app._wait_modal_dismiss,
                inv,
                thread_id=self.thread_id,
                queue_pos=seen["n"],
                queue_total=stats["total"],
                batch_n=stats["batch"],
            )

        return streaming.collect_interrupt_decisions(
            filtered,
            ask_action,
            permission_state=self.app.permission_state,
            thread_id=self.thread_id,
            on_always_approve=self._note_always_approve,
        )

    def _note_always_approve(self, name: str) -> None:
        """#424: always-approve 回执上屏；log=None（屏已拆）时 no-op。"""
        if self.log is None:
            return
        self.app.call_from_thread(
            self.log.write, f"[b]已设置 {name} = allow（已写入 javis.json）[/b]"
        )

    def on_turn_incomplete(self) -> None:
        # #goal 05: 悬挂 HITL interrupt 标记置位（finally 续跑判定排除链）；再走原通知路径
        self._turn_incomplete_seen = True
        self.app.call_from_thread(self.app._on_turn_incomplete, self.thread_id)

    def callbacks(self) -> dict:
        return {
            "on_subagent": self.on_subagent,
            "on_tool_call": self.on_tool_call,
            "on_message_delta": self.on_message_delta,
            "on_message_end": self.on_message_end,
            "on_reasoning_end": self.on_reasoning_end,
            "on_status": self.on_status,
        }

    # ---- #03 图片能力门 ----

    def _image_input_mode(self) -> str:
        """image_input 缺省时读 config.model_image_input（默认 auto）。"""
        if self.image_input:
            return self.image_input
        return getattr(self.app.config, "model_image_input", "auto")

    # ---- 主流程 ----

    def run(self) -> None:
        """在流式 worker 线程内驱动本轮（含异常兜底与收尾）。"""
        # tui-ux7 #02: 门键 = 本轮 thread_id（run 入口捕获）；收尾中用户切换会话时，
        # 释放仍落在旧 thread 上（_release_turn_gate 内部按 thread 判断）。
        # tui-ux14 #03: 归属 thread 于 TurnPresenter init（spawn）时捕获。
        turn_thread_id = self.thread_id
        self.worker = get_current_worker()
        ok = False
        turn = None
        try:
            turn = streaming.run_agent_turn(
                self.app.agent,
                self.thread_id,
                self.user_input,
                checkpoint_id=self.checkpoint_id,
                handle_interrupts=self.handle_interrupts,
                callbacks=self.callbacks(),
                is_cancelled=self.cancelled,
                on_fallback_message=self._fallback_message,
                on_stream_start=self.reset_header,
                on_cancelled=self.on_cancelled,
                on_turn_incomplete=self.on_turn_incomplete,
                permission_state=self.app.permission_state,
                project_root=self.app._workspace_root(),
                max_steps=int(getattr(self.app.config, "execution_max_steps", 200)),
                model_image_input=self._image_input_mode(),
                user_input_fallback=self.image_fallback,
                auto_compact_on_overflow=bool(getattr(self.app.config, "execution_auto_compact_on_overflow", True)),
                auto_compact_max_attempts=int(getattr(self.app.config, "execution_auto_compact_max_attempts", 1)),
                usage_model_label=getattr(self.app.config, "model_id", None),
            )
            ok = turn.ok
        except Exception as exc:  # noqa: BLE001
            self.reset_header()
            self.write_line(f"[bold red]错误[/bold red] {streaming.format_agent_error(exc)}")
            # #27 触发源 1：回合 fatal error → goal 进 blocked（best-effort，块失败不掩盖原错误）
            try:
                goals.goal_block(thread_id=turn_thread_id, reason=f"回合致命错误（{type(exc).__name__}）")
            except goals.GoalError:
                pass
            ok = False
        finally:
            elapsed = time() - self.started
            model = getattr(self.app.config, "model_id", "") or "model"
            self.app.call_from_thread(self.app._hide_ai_stream)
            self.app.call_from_thread(self.app._hide_spinner_if_idle, self.thread_id)
            self.app.call_from_thread(self.app._update_sub_title)
            if self.cancelled() and not self.cancel_notified:
                self.write_line("[i][dim]（已取消）[/dim][/i]")
            elif not ok and not self.cancelled():
                self.write_line("[i][dim]（已放弃本轮）[/dim][/i]")
            elif ok:
                label = goals.goal_input_label(self.user_input)
                if label:
                    self.write_line(f"[dim]▌ {model} ({elapsed:.1f}s) {label}[/dim]")
                else:
                    self.write_line(f"[dim]▌ {model} ({elapsed:.1f}s)[/dim]")
            self.app.call_from_thread(self.app._refresh_todos_panel)
            # #goal 05: 自动续跑收口——turn 正常结束（turn 非 None）时走 goals.after_turn
            # 单一收口序列：continuation/budget → 记账 + 出 prompt（入队留在本适配器：
            # _release_turn_gate 经 UI 线程重投队首，零新机制）；收尾交接轮跑完才后置
            # budget_limited 终态（过早标记会让收尾轮 complete_goal 抛 TerminalGoalError）。
            if turn is not None:
                # #302 漂移 e（记录待议）：TUI side 未实现 #119 主线归路由（GUI kick_tid
                # 收口同款）——side 回合的 goal 记账落在 side tid 上，疑似漂移，先记录。
                result = goals.after_turn(
                    turn_thread_id,
                    turn,
                    self.user_input,
                    plan_mode=self.start_mode == "plan",
                    # #47/#302 D2: 悬挂审批轮按终止源路由（interrupt-pending → no_stop_mark
                    # 待审批标记）已由 goals.after_turn 内核推导；_turn_incomplete_seen 仍
                    # 驱动 HITL UI notify（on_turn_incomplete），此处不再作续跑门
                    # #404: 无汇报索取阈值（config 缺字段 → 内核缺省 10）
                    progress_every_turns=int(
                        getattr(
                            self.app.config,
                            "goals_progress_every_turns",
                            goals.PROGRESS_EVERY_TURNS_DEFAULT,
                        )
                    ),
                    # #406: 无进展检测阈值（config 缺字段 → 内核缺省 4 / 8）
                    no_progress_repeat=int(
                        getattr(
                            self.app.config,
                            "goals_no_progress_repeat",
                            goals.NO_PROGRESS_REPEAT_DEFAULT,
                        )
                    ),
                    no_change_turns=int(
                        getattr(
                            self.app.config,
                            "goals_no_change_turns",
                            goals.NO_CHANGE_TURNS_DEFAULT,
                        )
                    ),
                )
                if result.prompt:
                    self.app.call_from_thread(self.app._queue.push, turn_thread_id, result.prompt)
                # #27/#66: goal 转 blocked / 自动 paused 时即时 notify（badge 由 _update_sub_title 联动）
                self._notify_goal_turn_result(result, turn_thread_id)
            self.app.call_from_thread(self.app._update_sub_title)
            # tui-ux7 #02: finally 恒执行 → 异常路径也释放本 thread 的回合门；
            # 若收尾期已排队，_release_turn_gate 经 UI 线程重投队首（FIFO）。
            self.app.call_from_thread(self.app._release_turn_gate, turn_thread_id)
            self.write_line("")

    def _notify_goal_turn_result(self, result, turn_thread_id: str) -> None:
        """#27/#66: 回合收尾时 goal 转 blocked / 自动 paused 的即时 notify（badge 由 _update_sub_title 联动）。"""
        # #27 触发源 2：3 连空回合升级 blocked 时即时 notify
        if result.blocked:
            st = goals.goal_status(turn_thread_id)
            reason = (st.last_stop_reason if st else "") or "执行受阻"
            self.app.call_from_thread(
                self.app.notify,
                f"目标已阻断（{reason}）；/goal resume 重启",
                timeout=5,
            )
        # #66: harness 拦截信号（同名同参拦截连击）自动暂停时即时 notify
        if result.paused:
            st = goals.goal_status(turn_thread_id)
            reason = (st.last_stop_reason if st else "") or goals.DOOM_PAUSE_STOP_REASON
            self.app.call_from_thread(
                self.app.notify,
                f"目标已暂停（{reason}）；/goal resume 续跑",
                timeout=5,
            )
