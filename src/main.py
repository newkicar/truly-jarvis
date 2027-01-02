"""JARVIS 入口。

默认启动 Textual TUI；`--cli` 参数回退到标准库 input 交互循环。
`--init [目录]` 在当前或指定目录初始化 javis.json 与目录结构。
CLI 支持 /exit、/sessions、/delete-session、/use、/skills、/history、/replay、/fork、/snapshot、/rollback 等命令。
"""
import os
import sys

from src import checkpoint_gc, cli_approval, commands, scheduler, startup, streaming
from src.agent import build_agent
from src.checkpoint_router import RoutingCheckpointer, install_wal_checkpoint_atexit
from src.config import ConfigError, ensure_utf8_stdout, load_config
from src.config_report import report_config_error
from src.mcps import load_mcp_tools_with_budget
from src.permissions import build_permission_interrupts, register_dynamic_tools
from src.plugins import load_plugin_wiring
from src.project_init import run_init_cli

ensure_utf8_stdout()

PROMPT = "JARVIS> "


def _cli_tool_line(name, args, err, output, depth=0, state=None, tid=""):
    from rich.text import Text

    from src.tui_format import format_tool_call

    line = format_tool_call(name, args, error=err, output=output, indent=depth)
    # Rich markup → plain for CLI（format_tool_call 已 escape 动态片段，
    # Text.from_markup 解析剩余 [dim] 意图后取纯文本，对转义序列免疫）
    print(Text.from_markup(line).plain)
    # #20: proxy-review 放行标记（最近裁决为 allow 时显示 ⚡ 行，否则静默）
    if state is not None and not err:
        from src.proxy_reviewer import review_last_record

        rec = review_last_record(state, name, tid)
        if rec and rec.get("outcome") == "allow":
            print("  " * depth + f"⚡ proxy-review 放行 {str(rec.get('rationale') or '')[:60]}".strip())
    # #52/#54: 三档判定 S 档静默放行标记（FIFO 消费本 thread 的 S 事件账本）
    if state is not None and not err and name == "execute":
        evs = (state.get("proxy_s_events") or {}).get(tid or "") or []
        if evs:
            ev = evs.pop(0)
            print("  " * depth + f"⚡ 代批放行 [{ev.get('rule') or '?'}] {ev.get('cmd') or ''}")


def _cli_goal_ask(old_objective: str, new_objective: str) -> bool:
    """#34 CLI 确认面：/goal 变更非终态在途目标时控制台询问（回车=保留、y=变更；EOF/中断 → 保留 fail-safe）。"""
    try:
        answer = input(f"变更在途目标“{old_objective}”为“{new_objective}”？[回车=保留, y=变更] ")
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer.strip().lower() in ("y", "yes")


def _run_session(agent, thread_id: str, sched=None, permission_state: dict | None = None, config=None):  # noqa: C901
    """交互循环。agent 已装配，thread_id 即会话标识。sched 为定时调度器。"""
    print("JARVIS 就绪。输入 /help 查看命令，/exit 退出。")
    while True:
        try:
            user_input = input(PROMPT).strip()
        except EOFError:
            print()
            break

        if not user_input:
            continue
        if user_input == "/exit":
            break
        if user_input == "/help":
            print(commands.CLI_HELP)
            continue

        if user_input.startswith("/") and user_input.split(None, 1)[0] == "/use":
            # #09: /use <skill> [说明] 手动调用 manual-only skill（完整指令作为本轮 user 消息）
            msg, err = commands.expand_use_command(config, user_input)
            if err is not None:
                print(err)
                continue
            print("使用 skill…")
            _stream_turn(agent, thread_id, msg, permission_state, config)
            continue

        if user_input.startswith("/"):
            goal_confirm = commands.goal_confirm_if_goal(user_input, _cli_goal_ask)
            is_goal_cmd = goal_confirm is not None  # helper: 非 /goal 命令返回 None
            agent_box = [agent]  # #111: /model 重建回落在此换引用
            text, new_thread, replay_cid = commands.dispatch_command(
                agent, thread_id, user_input, sched,
                permission_state=permission_state,
                goal_confirm=goal_confirm,
                agent_box=agent_box,
            )
            if agent_box[0] is not agent:
                # #111: /model 重建后换循环局部引用（下一轮重新装箱）
                agent = agent_box[0]
            if replay_cid:
                _stream_replay(agent, thread_id, replay_cid, permission_state, config)
            elif text:
                print(text)
            if new_thread:
                thread_id = new_thread
                print(f"已切换到会话 {thread_id}")
            if is_goal_cmd:
                # diagnosing-bugs /goal 修复：create/resume 后若自动续跑链断裂（如 3 连空回合），
                # 以续跑 prompt 立即重开一轮（不打印 prompt 原文——回合内 _cli_goal_step 会打印目标行）
                kick = commands.goal_kick_prompt(
                    thread_id, user_input, goal_confirm=goal_confirm,
                    dispatch_text=text, root=config.project_root,
                )
                if kick is not None:
                    _stream_turn(agent, thread_id, kick, permission_state, config)
            continue

        _stream_turn(agent, thread_id, user_input, permission_state, config)


def _stream_replay(agent, thread_id: str, checkpoint_id: str, permission_state: dict | None = None, config=None):
    """从 checkpoint 用 stream_events(v3) 重跑，实时打印子代理/工具/最终回答。"""
    print()
    vault_path = getattr(config, "vault_path", None) if config else None
    workspace_root = config.project_root if config else None

    def on_always_approve(name: str) -> None:
        print(f"    已永久放行 {name}（已写入 jarvis.json，以后自动放行）")

    streaming.run_agent_turn(
        agent,
        thread_id,
        None,
        checkpoint_id=checkpoint_id,
        # #302 D1: 审批闭包归一——原 prompt_with_note + collect 内联闭包 → cli_handle_interrupts
        handle_interrupts=lambda interrupts: cli_approval.cli_handle_interrupts(
            interrupts,
            permission_state=permission_state,
            thread_id=thread_id,
            on_always_approve=on_always_approve,
            vault_path=vault_path,
            workspace_root=workspace_root,
        ),
        callbacks={
            "on_subagent": lambda name, status, depth=0: print(f"{'  ' * depth}  [{name}] {status}"),
            "on_tool_call": lambda name, args, err, output=None, depth=0: _cli_tool_line(
                name, args, err, output, depth,
                state=permission_state, tid=thread_id,
            ),
            "on_message_delta": lambda delta: print(delta, end="", flush=True),
            "on_status": _cli_status_line,
        },
        on_fallback_message=lambda text: print(text),
        permission_state=permission_state,
        project_root=workspace_root,
        max_steps=int(getattr(config, "execution_max_steps", 200)) if config else 200,
        usage_model_label=getattr(config, "model_id", None),
    )
    print("\n")


def _cli_status_line(text: str) -> None:
    print(f"\n  … {text}")


def _cli_goal_step(
    thread_id: str,
    user_input,
    turn,
    permission_state: dict | None,
    progress_every_turns: int | None = None,
    no_progress_repeat: int | None = None,
    no_change_turns: int | None = None,
) -> str | None:
    """#goal 06: CLI 目标自动续跑收口（纯函数）。返回续跑 prompt 或 None。

    序列统一在 goals.after_turn 收口（CLI 无运行环境收尾门，active 恒 True）：
    - continuation/budget → 记账 + 打印目标行 + 返回下轮 prompt
    - 消耗预算交接 prompt（[目标预算耗尽 n/m]）的回合跑完 → 标 budget_limited 终态
      （独立于该轮续跑判定——预算轮判定必为 none/turns≥max，放在 kind 门后不可达）
    - 无 goal / 终态 / 3 连空回合 / cancel / Plan 模式等 → None

    progress_every_turns（#404）：None → goals.PROGRESS_EVERY_TURNS_DEFAULT 缺省；
    由 _stream_turn 从 Config.goals_progress_every_turns 传入（jarvis.json 可调）。
    no_progress_repeat / no_change_turns（#406）：同款透传（Config.goals_no_progress_repeat /
    goals_no_change_turns；None → goals 内核缺省 4 / 8）。
    """
    from src import commands, goals
    from src.plan_mode import effective_mode

    plan_mode = (
        effective_mode(permission_state, thread_id) == "plan"
        if permission_state is not None
        else False
    )
    every = goals.PROGRESS_EVERY_TURNS_DEFAULT if progress_every_turns is None else progress_every_turns
    repeat = goals.NO_PROGRESS_REPEAT_DEFAULT if no_progress_repeat is None else no_progress_repeat
    nochange = goals.NO_CHANGE_TURNS_DEFAULT if no_change_turns is None else no_change_turns
    result = goals.after_turn(
        thread_id,
        turn,
        user_input,
        plan_mode=plan_mode,
        progress_every_turns=every,
        no_progress_repeat=repeat,
        no_change_turns=nochange,
    )
    if result.prompt:
        print(commands.goal_text(thread_id))
    if result.paused:
        status = goals.goal_status(thread_id)
        reason = (status.last_stop_reason if status else "") or goals.DOOM_PAUSE_STOP_REASON
        print(f"\n  [目标已暂停] {reason}；/goal resume 续跑")
    return result.prompt


def _stream_turn(agent, thread_id: str, user_input: str, permission_state: dict | None = None, config=None):
    """用 event streaming(v3) 跑一轮对话，实时打印子代理/工具/最终回答。

    #goal 06: 目标自动续跑（while；_stream_replay 不续）——run_agent_turn 接
    TurnOutcome 后走 _cli_goal_step 判定，续跑 prompt 替换 user_input 再跑。
    """
    vault_path = getattr(config, "vault_path", None) if config else None
    workspace_root = config.project_root if config else None
    max_steps = int(getattr(config, "execution_max_steps", 200)) if config else 200
    auto_compact_on = bool(getattr(config, "execution_auto_compact_on_overflow", True)) if config else True
    auto_compact_attempts = int(getattr(config, "execution_auto_compact_max_attempts", 1)) if config else 1

    def on_always_approve(name: str) -> None:
        print(f"    已永久放行 {name}（已写入 jarvis.json，以后自动放行）")

    while True:
        print()
        try:
            turn = streaming.run_agent_turn(
                agent,
                thread_id,
                user_input,
                # #302 D1: 审批闭包归一——原 prompt_with_note + collect 内联闭包 → cli_handle_interrupts
                handle_interrupts=lambda interrupts: cli_approval.cli_handle_interrupts(
                    interrupts,
                    permission_state=permission_state,
                    thread_id=thread_id,
                    on_always_approve=on_always_approve,
                    vault_path=vault_path,
                    workspace_root=workspace_root,
                ),
                callbacks={
                    "on_subagent": lambda name, status, depth=0: print(f"{'  ' * depth}  [{name}] {status}"),
                    "on_tool_call": lambda name, args, err, output=None, depth=0: _cli_tool_line(
                        name, args, err, output, depth,
                        state=permission_state, tid=thread_id,
                    ),
                    "on_message_delta": lambda delta: print(delta, end="", flush=True),
                    "on_status": _cli_status_line,
                },
                on_fallback_message=lambda text: print(text),
                permission_state=permission_state,
                project_root=workspace_root,
                max_steps=max_steps,
                auto_compact_on_overflow=auto_compact_on,
                auto_compact_max_attempts=auto_compact_attempts,
                usage_model_label=getattr(config, "model_id", None),
            )
        except Exception as exc:
            print(f"\n错误: {streaming.format_agent_error(exc)}\n")
            # #27 触发源 1：回合 fatal error → goal 进 blocked（best-effort，块失败不掩盖原错误）
            try:
                from src import goals as _goals

                _goals.goal_block(thread_id=thread_id, reason=f"回合致命错误（{type(exc).__name__}）")
            except Exception:
                pass
            break
        # #404: 无汇报索取阈值从 Config 透传（fake config 缺字段 → None → 内核缺省 10）
        progress_every = (
            getattr(config, "goals_progress_every_turns", None) if config is not None else None
        )
        # #406: 无进展检测阈值同款透传（缺字段 → None → 内核缺省 4 / 8）
        np_repeat = (
            getattr(config, "goals_no_progress_repeat", None) if config is not None else None
        )
        np_nochange = (
            getattr(config, "goals_no_change_turns", None) if config is not None else None
        )
        nxt = _cli_goal_step(
            thread_id, user_input, turn, permission_state, progress_every, np_repeat, np_nochange
        )
        if nxt is None:
            break
        user_input = nxt
    print("\n")


def _cli_bg_event(task, status: str) -> None:
    """#364: CLI 后台子代理事件 → stdout 行（后台线程直调 print，短行原子）。

    CLI 无审批面：on_approval 不接 → 后台 HITL 任务保持挂起（绝不静默放行），
    退出时 main() finally cancel_all 取消。结果注入仍走 jump_in（下一轮可见）。
    """
    from src.background_subagents import (
        STATUS_AWAITING,
        STATUS_CANCELLED,
        STATUS_DONE,
        STATUS_FAILED,
    )

    name = getattr(task, "subagent_name", "?")
    tid = getattr(task, "task_id", "?")
    if status == "submitted":
        msg = f"[后台任务 {tid}] 已启动（{name}）"
    elif status == STATUS_AWAITING:
        msg = f"[后台任务 {tid}]（{name}）等待审批（CLI 无审批面，任务挂起至退出）"
    elif status == STATUS_DONE:
        msg = f"[后台任务 {tid}] 完成，结果将注入下一轮"
    elif status == STATUS_FAILED:
        msg = f"[后台任务 {tid}] 失败：{getattr(task, 'error', '') or '未知错误'}"
    elif status == STATUS_CANCELLED:
        msg = f"[后台任务 {tid}] 已取消"
    else:
        return
    try:
        print(msg, flush=True)
    except Exception:  # noqa: BLE001 — 收尾期输出失败不影响后台线程
        pass


def main(argv=None) -> int:  # noqa: C901
    raw_args = argv if argv is not None else sys.argv
    args = raw_args[1:]

    if "--init" in args:
        init_args = [
            a
            for a in args
            if a not in ("--init", "--cli", "--tui", "-n", "--new", "--force", "--continue")
        ]
        if "--force" in args:
            init_args = ["--force", *init_args]
        # #201: pass the (possibly empty) list explicitly; None would make
        # argparse re-read sys.argv and exit 2 unexpectedly
        return run_init_cli(init_args)

    if "--profiles" in args:
        from src.profiles.diagnostics import profiles_cli

        code, text = profiles_cli(args, user_home=None)
        print(text)
        return int(code)

    from src.project_paths import ensure_user_home
    ensure_user_home()  # 确保 ~/.jarvis/jarvis.json 存在（冷启动时全局配置合并需要）

    try:
        config = load_config()
    except ConfigError as exc:
        # #227：可预期配置损坏 → 简明诊断块（默认无裸 traceback；--debug/JARVIS_DEBUG 全量）
        return report_config_error(exc, args, os.environ)
    except (KeyError, FileNotFoundError):
        # P2: 首次运行——自动生成项目配置 + skills/ + 全局目录
        # tui-ux27: 首启 .env 自动引导（TUI/CLI 侧兜底；GUI 侧为 gui-ux26 向导）
        from src.env_bootstrap import (
            bootstrap_missing_env,
            guidance_text,
            missing_env_report,
        )
        from src.project_init import auto_init_project

        auto_init_project()
        bootstrap_missing_env()
        try:
            config = load_config()
        except ConfigError as exc:
            return report_config_error(exc, args, os.environ)
        except KeyError as exc:
            target, missing = missing_env_report()
            print(f"[配置] {exc}", file=sys.stderr)
            print(guidance_text(target, missing), file=sys.stderr)
            return 1

    # .jarvis/ dotdir: one-time migration of legacy checkpoints/ + sessions.json into .jarvis/ (idempotent, never clobbers)
    try:
        from src.project_paths import migrate_project_dotdir

        for _note in migrate_project_dotdir(config):
            print(f"[dotdir] {_note}", file=sys.stderr)
    except Exception as _e:  # migration failure must not block startup
        print(f"[dotdir] migration warning: {str(_e)}", file=sys.stderr)
    # javis-global-memory: one-time migration of old project-dir memory/ to global ~/.jarvis/memory/ (idempotent, never deletes target)
    try:
        from src.memory_dir import maybe_migrate_memory

        for _note in maybe_migrate_memory(config):
            print(f"[memory] {_note}", file=sys.stderr)
    except Exception as _e:  # migration failure must not block startup
        print(f"[memory] migration warning: {str(_e)}", file=sys.stderr)

    thread_id = "default"
    use_tui = "--cli" not in args
    if "-n" in args or "--new" in args:
        import uuid

        thread_id = f"session-{uuid.uuid4().hex[:8]}"
    elif args:
        rest = [a for a in args if a not in ("--cli", "--tui", "--continue", "--debug")]
        if rest:
            thread_id = rest[0]

    config.checkpoint_db.parent.mkdir(parents=True, exist_ok=True)
    plugin_wiring = load_plugin_wiring(config)
    for _w in plugin_wiring.warnings:
        print(f"[plugins] {_w}", file=sys.stderr)
    # #299: load + guard 合并入口（一次调用，预算守卫不再靠消费方自觉）
    mcp_tools = load_mcp_tools_with_budget(plugin_wiring.mcps, config.context_limit)

    with RoutingCheckpointer(config.checkpoint_db) as checkpointer:
        # #144 模块 C：正常退出时 atexit 收尾 checkpoint db 的 -wal（best-effort、每目录幂等）
        install_wal_checkpoint_atexit(config.checkpoint_db)
        # tui-ux14 #04: 插队消息缓存（TUI 与主代理 before_model 注入共用；CLI 无排队 UI 恒空 → 零开销）
        from src.jump_in_queue import JumpInRegistry

        registry = JumpInRegistry()
        _, permission_state = build_permission_interrupts(
            config.permissions,
            hooks=config.hooks,
            project_root=config.project_root,
        )
        #347: 交互前端（CLI/TUI）登记 doom HITL 询问能力（doom 守卫达阈值弹审批询问；
        # headless/定时任务无此标记保持拦截路径）。
        from src.permissions import enable_doom_hitl

        enable_doom_hitl(permission_state)
        # #254: 动态 MCP 工具注册进共享权限 state（plan/side 门 + deny 检查 +
        # interrupt_on 拦截面）；缺省 allow 保 Act 现状，零新中间件。
        register_dynamic_tools(
            permission_state,
            [getattr(t, "name", None) for t in (mcp_tools or [])],
            config.permissions,
        )
        agent = build_agent(
            config,
            checkpointer=checkpointer,
            permission_state=permission_state,
            mcp_tools=mcp_tools,
            jump_in_registry=registry,
        )
        # #346: 启动日志模式行（AC：当前模式在启动日志可见；TUI 另有 [CODING] 徽章）
        print(
            f"[模式] {getattr(config, 'mode', 'assistant')}"
            "（/mode assistant|coding 运行时切换）",
            file=sys.stderr,
            flush=True,
        )

        _app_box: dict = {}

        def _sched_done_notify(task, ok, detail, status=""):
            """定时任务完成通知（工单 10）：TUI→notify / CLI→stderr；thread_id = sched-<id>。"""
            eff = status or ("ok" if ok else "failed")
            try:
                from src.gui.notify_policy import (
                    NotificationPolicy,
                    TaskDoneEvent,
                    TaskNotifier,
                )

                ev = TaskDoneEvent(
                    kind="scheduled",
                    root=str(config.project_root),
                    thread_id=f"sched-{task.get('id', '?')}",
                    ok=bool(ok),
                    detail=str(detail or ""),
                    status=eff,
                )
                TaskNotifier(
                    None, NotificationPolicy.from_config(getattr(config, "notifications", None))
                ).fire(ev)
                app = _app_box.get("app")
                if app is not None:
                    app.call_from_thread(lambda: app.notify(ev.title, title="定时任务通知"))
                else:
                    print(f"[定时任务] {ev.title}: {detail}", file=sys.stderr, flush=True)
            except Exception:
                pass

        sched = scheduler.make_scheduler(agent, config, on_done=_sched_done_notify)
        sched.start()
        # #143: checkpoint 保留策略 GC daemon（幂等注册表；触发点1=启动即跑一次；
        # 空闲 30min 触发点2 由 daemon 自驱动；P0 高水位接缝 on_high_watermark 属 #144-D）
        gc_handle = checkpoint_gc.spawn_gc(config.checkpoint_db.parent, config.execution_checkpoint_keep)
        jobs = sched.get_jobs()
        if (
            "--continue" in args
            and not ("-n" in args or "--new" in args)
            and thread_id == "default"
        ):
            continued = commands.continue_most_recent(agent)
            if continued:
                thread_id = continued
        startup_lines = startup.format_startup_lines(
            mcp_tool_count=len(mcp_tools),
            thread_id=thread_id,
            jobs=jobs,
            model_id=config.model_id,
            config=config,
        )
        if not use_tui:
            for line in startup_lines:
                print(line)
            # #364: CLI 后台子代理事件通知（stdout 行；无审批面 → HITL 任务挂起至退出取消）
            _bg_reg_cli = getattr(agent, "_jarvis_bg_registry", None)
            if _bg_reg_cli is not None:
                _bg_reg_cli.set_callbacks(on_event=_cli_bg_event)

        try:
            if use_tui:
                from src import ime_shim
                from src.tui import JarvisApp

                status = ime_shim.ensure()
                if sys.platform == "win32" and status != "installed":
                    startup_lines.append(
                        f"警告：IME 输入通道状态 {status}；中文输入可能受影响，详见 /doctor。"
                    )
                app = JarvisApp(
                    config,
                    agent,
                    permission_state,
                    sched,
                    thread_id,
                    mcp_tool_count=len(mcp_tools),
                    startup_lines=startup_lines,
                    jump_in_registry=registry,
                )
                _app_box["app"] = app
                app.run()
            else:
                _run_session(agent, thread_id, sched, permission_state, config)
        finally:
            # #364: 应用退出取消全部在途后台子代理任务（守护线程协作退出，无僵尸）
            try:
                _bg_reg = getattr(agent, "_jarvis_bg_registry", None)
                if _bg_reg is not None:
                    _bg_reg.cancel_all()
            except Exception:  # noqa: BLE001 — 清理纪律：收尾异常不阻断 shutdown 链
                pass
            try:
                gc_handle.stop()
            except Exception:  # noqa: BLE001 — GC 纪律：收尾异常不阻断 shutdown 链
                pass
            sched.shutdown(wait=False)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
