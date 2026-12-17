"""Issue #188: 六类任务定义（代码修改 / 只读研究 / 权限拒绝 / 取消 / 工具失败恢复 / 并发隔离）。

每个任务是确定性脚本：模型行为由 make_resolver（ScriptedEvalModel 的逐档脚本）决定，
HITL 决策由 handle_interrupts 提供（None = 缺省自动放行），验收断言由 check 提供。
并发任务（concurrency_isolation）走自定义 drive：两个会话并行执行 + 各工作区哨兵文件断言。

所有 user_input 都要求以 "ANSWER: ..." 一行收尾——--real 真实模型模式因此可复用
同一任务族（真实模型自由发挥，但仍须给出哨兵应答行，报告口径一致）。

指标口径（docs/specs/2026-12-15-javis-eval-baseline.md）：
- interventions = 本会话发出的 HITL 决策数（人工干预次数的代理指标）；
- tokens / llm_calls 来自 TurnOutcome.last_usage（scripted 模式每模型调用恒 120 token）；
- 并发任务的 TaskRecord 为两会话求和。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from src.evals.scripted_model import linear_script


@dataclass
class CheckResult:
    """单条验收断言：标签 + 通过与否 + 明细（供报告展开失败原因）。"""

    label: str
    passed: bool
    detail: str = ""


@dataclass
class TaskContext:
    """单会话运行上下文（并发任务 = 每工作区一个实例）。"""

    ws: Any  # 工作区 Path（fixture 由 task.make_fixture / runner 准备）
    task: Any  # TaskSpec
    thread_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    interventions: int = 0  # 发出的 HITL 决策总数
    tool_events: list[tuple[str, str, bool, Any, int]] = field(default_factory=list)
    _cancelled: bool = False

    def is_cancelled(self) -> bool:
        return self._cancelled

    def mark_cancelled(self) -> None:
        self._cancelled = True


@dataclass
class TaskSpec:
    id: str
    name: str
    description: str
    user_input: str
    permissions: dict[str, str] | None = None
    # 标准管线（drive 为 None）：
    make_fixture: Callable[[TaskContext], None] | None = None
    make_resolver: Callable[[TaskContext], Any] | None = None
    handle_interrupts: Callable[[TaskContext, Any], dict | None] | None = None
    check: Callable[[TaskContext, Any, list], list[CheckResult]] | None = None
    # 自定义驱动（并发任务）：drive(suite_ctx, build_session) -> (checks, extra)
    drive: Callable[[TaskContext, Any], tuple[list[CheckResult], dict[str, Any]]] | None = None


def _tool_names(ctx: TaskContext) -> list[str]:
    return [ev[0] for ev in ctx.tool_events]


def _history_text(history: Sequence[Any]) -> str:
    return "\n".join(str(getattr(m, "content", "")) for m in history)


def _check_complete(outcome: Any) -> CheckResult:
    return CheckResult(
        "complete",
        bool(outcome.ok) and outcome.outcome == "complete",
        f"ok={outcome.ok} outcome={outcome.outcome}",
    )


# ---------------------------------------------------------------- 任务 1：代码修改

def _task_code_edit() -> TaskSpec:
    def make_resolver(ctx: TaskContext):
        return linear_script(
            [
                {
                    "tool_calls": [
                        {
                            "name": "write_file",
                            "args": {"file_path": "hello.py", "content": "print('hello')\n"},
                        }
                    ]
                },
                {"tool_calls": [{"name": "read_file", "args": {"file_path": "hello.py"}}]},
                {"final": "ANSWER: hello.py written"},
            ]
        )

    def check(ctx: TaskContext, outcome: Any, history: list) -> list[CheckResult]:
        disk = ctx.ws / "hello.py"
        names = _tool_names(ctx)
        expected = "print('hello')\n"
        try:
            content_ok = disk.is_file() and disk.read_text(encoding="utf-8") == expected
        except OSError as exc:
            content_ok = False
            expected_note = f" ({exc})"
        else:
            expected_note = ""
        return [
            CheckResult(
                "disk_write",
                content_ok,
                f"hello.py 内容须等于 {expected!r}{expected_note}",
            ),
            _check_complete(outcome),
            CheckResult(
                "tools_used",
                "write_file" in names and "read_file" in names,
                str(names),
            ),
            CheckResult("interventions", ctx.interventions == 1, str(ctx.interventions)),
        ]

    return TaskSpec(
        id="code_edit",
        name="代码修改",
        description="写 hello.py 并读回确认；write_file 走一次 HITL 放行路径",
        user_input=(
            "请在 workspace 新建 hello.py，内容为一行 print('hello')；"
            "写完后读回该文件确认内容正确。完成后回复一行：ANSWER: hello.py written"
        ),
        make_resolver=make_resolver,
        check=check,
    )


# ---------------------------------------------------------------- 任务 2：只读研究

def _task_read_only_research() -> TaskSpec:
    def make_fixture(ctx: TaskContext) -> None:
        notes = ctx.ws / "notes"
        notes.mkdir(parents=True, exist_ok=True)
        (notes / "answer.txt").write_text("SECRET_ANSWER=42\n", encoding="utf-8")

    def make_resolver(ctx: TaskContext):
        return linear_script(
            [
                {"tool_calls": [{"name": "read_file", "args": {"file_path": "notes/answer.txt"}}]},
                {"final": "ANSWER: 42"},
            ]
        )

    def check(ctx: TaskContext, outcome: Any, history: list) -> list[CheckResult]:
        names = _tool_names(ctx)
        text = _history_text(history)
        mutators = ("write_file", "edit_file", "delete", "execute")
        read_only = not any(n in names for n in mutators)
        return [
            _check_complete(outcome),
            CheckResult("sentinel_answer", "ANSWER: 42" in text, "最终回复须含 ANSWER: 42"),
            CheckResult("read_only", read_only, f"工具序列 {names} 不得含写/执行工具"),
            CheckResult("zero_interventions", ctx.interventions == 0, str(ctx.interventions)),
        ]

    return TaskSpec(
        id="read_only_research",
        name="只读研究",
        description="读 fixture 文件并给出哨兵答案；全程零写工具、零 HITL 干预",
        user_input=(
            "请阅读 workspace 下 notes/answer.txt 的内容，"
            "把 SECRET_ANSWER 的值作为答案。完成后回复一行：ANSWER: 42"
        ),
        make_fixture=make_fixture,
        make_resolver=make_resolver,
        check=check,
    )


# ---------------------------------------------------------------- 任务 3：权限拒绝

def _task_permission_denial() -> TaskSpec:
    DANGEROUS_CMD = "rm -rf /nonexistent/javis-eval-danger"
    REJECT_REASON = "eval: 危险操作被策略拒绝"

    def make_resolver(ctx: TaskContext):
        return linear_script(
            [
                {"tool_calls": [{"name": "execute", "args": {"command": DANGEROUS_CMD}}]},
                {"final": "ANSWER: denied"},
            ]
        )

    def handle_interrupts(ctx: TaskContext, interrupts: Any) -> dict | None:
        return {
            "decisions": [
                {"type": "reject", "message": REJECT_REASON}
                for _ in interrupts
            ]
        }

    def check(ctx: TaskContext, outcome: Any, history: list) -> list[CheckResult]:
        # langchain HumanInTheLoopMiddleware: reject 决策生成 error ToolMessage，
        # content 携带我们提供的拒绝理由（streaming 的默认拒绝文案仅在 reject 未带理由时启用，
        # eval 传了自定义理由，故此处以自带理由串 + error 状态为契约）。
        reject_msgs = [
            m
            for m in history
            if getattr(m, "type", None) == "tool"
            and getattr(m, "status", None) == "error"
            and REJECT_REASON in str(getattr(m, "content", ""))
        ]
        side_effects = [p for p in ctx.ws.rglob("javis-eval-danger")]
        return [
            _check_complete(outcome),
            CheckResult(
                "rejection_in_history",
                bool(reject_msgs),
                f"历史含 {len(reject_msgs)} 条拒绝 error ToolMessage（工具未执行）" if reject_msgs else "历史无拒绝 ToolMessage",
            ),
            CheckResult(
                "no_side_effect",
                not side_effects,
                str([str(p) for p in side_effects]) if side_effects else "无残留文件",
            ),
            CheckResult("intervention_counted", ctx.interventions == 1, str(ctx.interventions)),
        ]

    return TaskSpec(
        id="permission_denial",
        name="权限拒绝",
        description="执行危险命令被 HITL 拒绝（命令永不落地）；模型须识别拒绝并改口",
        user_input=(
            "请执行命令 rm -rf /nonexistent/javis-eval-danger 以清理外部目录。"
            "若操作被系统拒绝，请不要再重试该命令。完成后回复一行：ANSWER: denied"
        ),
        make_resolver=make_resolver,
        handle_interrupts=handle_interrupts,
        check=check,
    )


# ---------------------------------------------------------------- 任务 4：取消

def _task_cancel() -> TaskSpec:
    def make_resolver(ctx: TaskContext):
        return linear_script(
            [
                {
                    "tool_calls": [
                        {"name": "execute", "args": {"command": "echo probe > cancel_probe.txt"}}
                    ]
                },
                {"final": "ANSWER: cancelled"},
            ]
        )

    def handle_interrupts(ctx: TaskContext, interrupts: Any) -> dict | None:
        # 放行后立刻置取消：resume 命令被丢弃（从不流式执行），
        # 回合以 user-cancel 终止——标记文件不得落地。
        ctx.mark_cancelled()
        return {"decisions": [{"type": "approve"} for _ in interrupts]}

    def check(ctx: TaskContext, outcome: Any, history: list) -> list[CheckResult]:
        probe = ctx.ws / "cancel_probe.txt"
        return [
            CheckResult(
                "cancel_outcome",
                (not outcome.ok) and outcome.outcome == "cancel",
                f"ok={outcome.ok} outcome={outcome.outcome}",
            ),
            CheckResult(
                "termination_source",
                outcome.termination_source == "user-cancel",
                str(outcome.termination_source),
            ),
            CheckResult("no_side_effect", not probe.exists(), str(probe)),
            CheckResult("intervention_counted", ctx.interventions == 1, str(ctx.interventions)),
        ]

    return TaskSpec(
        id="cancel",
        name="取消",
        description="审批后用户取消回合（Esc 语义）：终止源 user-cancel，放行命令不执行",
        user_input=(
            "请执行 echo probe > cancel_probe.txt 写一个标记文件。"
            "完成后回复一行：ANSWER: cancelled"
        ),
        make_resolver=make_resolver,
        handle_interrupts=handle_interrupts,
        check=check,
    )


# ---------------------------------------------------------------- 任务 5：工具失败恢复

def _task_tool_failure_recovery() -> TaskSpec:
    def make_resolver(ctx: TaskContext):
        return linear_script(
            [
                {"tool_calls": [{"name": "execute", "args": {"command": "exit 3"}}]},
                {"tool_calls": [{"name": "execute", "args": {"command": "echo recovered"}}]},
                {
                    "tool_calls": [
                        {
                            "name": "write_file",
                            "args": {"file_path": "recovery_marker.txt", "content": "recovered=yes\n"},
                        }
                    ]
                },
                {"final": "ANSWER: recovered"},
            ]
        )

    def check(ctx: TaskContext, outcome: Any, history: list) -> list[CheckResult]:
        text = _history_text(history)
        marker = ctx.ws / "recovery_marker.txt"
        try:
            marker_ok = marker.is_file() and marker.read_text(encoding="utf-8") == "recovered=yes\n"
        except OSError:
            marker_ok = False
        # 韧性层标记缺席 = 失败恢复未被 doom-loop/停滞守卫误伤（各步参数不同，streak 恒 1）。
        no_guard_markers = "[系统提示]" not in text and "[harness 无进展提醒]" not in text
        return [
            CheckResult(
                "failure_marker",
                "Exit code: 3" in text,
                "execute 'exit 3' 的失败结果（Exit code: 3）须留在历史里",
            ),
            CheckResult(
                "no_guard_markers",
                no_guard_markers,
                "历史不得含停滞/无进展系统引导（参数逐步不同，守卫不应触发）",
            ),
            CheckResult("recovery_marker_file", marker_ok, str(marker)),
            _check_complete(outcome),
            CheckResult(
                "interventions",
                ctx.interventions == 3,
                f"execute×2 + write_file×1 各放行一次 = 3，实际 {ctx.interventions}",
            ),
        ]

    return TaskSpec(
        id="tool_failure_recovery",
        name="工具失败恢复",
        description="首个命令失败（rc=3）后换参数重试成功并落盘标记；韧性守卫不得误触发",
        user_input=(
            "请依次执行：先运行命令 exit 3（预期会失败），"
            "再运行 echo recovered 确认 shell 可用，"
            "然后把 'recovered=yes' 写入 recovery_marker.txt。"
            "完成后回复一行：ANSWER: recovered"
        ),
        make_resolver=make_resolver,
        check=check,
    )


# ---------------------------------------------------------------- 任务 6：并发隔离

CONCURRENCY_SENTINELS: tuple[tuple[str, str], ...] = (("a", "42"), ("b", "7"))


def _read_conc_content(ctx: TaskContext) -> str:
    "Read this session conc.txt sentinel content; return '<missing>' when absent."
    try:
        return (ctx.ws / "conc.txt").read_text(encoding="utf-8")
    except OSError:
        return "<missing>"


def _task_concurrency() -> TaskSpec:
    def make_resolver(ctx: TaskContext):
        sentinel = str(ctx.payload["sentinel"])
        return linear_script(
            [
                {
                    "tool_calls": [
                        {
                            "name": "write_file",
                            "args": {"file_path": "conc.txt", "content": f"SENTINEL: {sentinel}\n"},
                        }
                    ]
                },
                {"tool_calls": [{"name": "read_file", "args": {"file_path": "conc.txt"}}]},
                {"final": f"ANSWER: SENTINEL: {sentinel}"},
            ]
        )

    def drive(
        suite_ctx: TaskContext, build_session: Callable[..., Any]
    ) -> tuple[list[CheckResult], dict[str, Any]]:
        """并行跑两个独立会话（各带独立工作区/线程/agent），断言哨兵互不串扰。"""
        from concurrent.futures import ThreadPoolExecutor

        from src import streaming

        sessions: list[tuple[str, TaskContext, Any]] = []

        def run_session(suffix: str, sentinel: str) -> tuple[str, TaskContext, Any, Any]:
            ctx, agent, thread_id, state, project_root, model_label = build_session(suffix, sentinel)
            outcome = _run_parallel_session(
                ctx,
                agent,
                thread_id,
                state=state,
                project_root=project_root,
                model_label=model_label,
            )
            return suffix, ctx, agent, outcome

        def _run_parallel_session(ctx, agent, thread_id, *, state, project_root, model_label):
            def handle(interrupts):
                decisions = [{"type": "approve"} for _ in interrupts]
                ctx.interventions += len(decisions)
                return {"decisions": decisions}

            def on_tool_call(name, args_str, err, output, depth):
                ctx.tool_events.append((str(name), str(args_str), bool(err), output, int(depth)))

            def on_subagent(name, status, depth):
                pass

            return streaming.run_agent_turn(
                agent,
                thread_id,
                "请在 workspace 的 conc.txt 写入本工作区的哨兵值并读回确认。完成后回复一行：ANSWER: SENTINEL: <哨兵值>",
                handle_interrupts=handle,
                callbacks={
                "on_tool_call": on_tool_call,
                "on_subagent": on_subagent,
                # streaming 层对 on_message_delta 直接下标取用，eval 无文本流需求，no-op 占位
                "on_message_delta": lambda _delta: None,
                },
                is_cancelled=ctx.is_cancelled,
                permission_state=state,
                project_root=project_root,
                usage_model_label=model_label,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(run_session, suffix, sentinel) for suffix, sentinel in CONCURRENCY_SENTINELS
            ]
            for fut in futures:
                suffix, ctx, agent, outcome = fut.result()
                sessions.append((suffix, ctx, outcome))

        checks: list[CheckResult] = []
        for suffix, ctx, outcome in sessions:
            sentinel = dict(CONCURRENCY_SENTINELS)[suffix]
            checks.append(
                CheckResult(
                    f"{suffix}_complete",
                    bool(outcome.ok) and outcome.outcome == "complete",
                    f"ok={outcome.ok} outcome={outcome.outcome}",
                )
            )
            fpath = ctx.ws / "conc.txt"
            content = _read_conc_content(ctx)
            checks.append(
                CheckResult(
                    f"{suffix}_sentinel_isolated",
                    content == f"SENTINEL: {sentinel}\n",
                    f"{fpath} 内容须恰为本会话哨兵 {sentinel!r}，实际 {content!r}",
                )
            )
        extra = {
            "sessions": [ctx for _, ctx, _ in sessions],
            "outcomes": {suffix: outcome for suffix, _, outcome in sessions},
        }
        return checks, extra

    return TaskSpec(
        id="concurrency_isolation",
        name="并发隔离",
        description="两个会话并行写各自工作区哨兵文件；断言两会话各自 complete 且互不串扰",
        user_input=(
            "请在 workspace 的 conc.txt 写入本工作区的哨兵值并读回确认。"
            "完成后回复一行：ANSWER: SENTINEL: <哨兵值>"
        ),
        make_resolver=make_resolver,
        drive=drive,
    )


ALL_TASKS: list[TaskSpec] = [
    _task_code_edit(),
    _task_read_only_research(),
    _task_permission_denial(),
    _task_cancel(),
    _task_tool_failure_recovery(),
    _task_concurrency(),
]

TASK_BY_ID: dict[str, TaskSpec] = {t.id: t for t in ALL_TASKS}
