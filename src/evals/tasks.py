"""Issue #188: 任务定义（六类机制任务 + Issue #349 四类干活有效性任务）。

机制任务（#188）：代码修改 / 只读研究 / 权限拒绝 / 取消 / 工具失败恢复 / 并发隔离。
干活有效性任务（#349，harness 对标基线）：定位并修复 bug / 跨文件改签名 /
带空格路径失败恢复 / 长输出提取关键行——度量「模型干活是否有效」，
harness 相关 PR 合入前后跑同一套对比（docs/evals/harness-baseline.md）。

每个任务是确定性脚本：模型行为由 make_resolver（ScriptedEvalModel 的逐档脚本）决定，
HITL 决策由 handle_interrupts 提供（None = 缺省自动放行），验收断言由 check 提供。
并发任务（concurrency_isolation）走自定义 drive：两个会话并行执行 + 各工作区哨兵文件断言。

所有 user_input 都要求以 "ANSWER: ..." 一行收尾——--real 真实模型模式因此可复用
同一任务族（真实模型自由发挥，但仍须给出哨兵应答行，报告口径一致）。
干活有效性任务的 check 设计为模式无关（文件状态 / 测试结果 / ANSWER 内容 /
反模式缺席），不依赖 scripted 专属行为——real 模式同一断言验收。

指标口径（docs/specs/2026-12-15-javis-eval-baseline.md）：
- interventions = 本会话发出的 HITL 决策数（人工干预次数的代理指标）；
- tokens / llm_calls 来自 TurnOutcome.last_usage（scripted 模式每模型调用恒 120 token）；
- 并发任务的 TaskRecord 为两会话求和。
"""

from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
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


# ------------------------------------------------------------ 干活有效性任务共用助手（#349）


def _message_text(m: Any) -> str:
    """消息纯文本：content 为 content-blocks 列表时拼接 text 块，否则 str()。

    v2 协议桥聚合后的 AIMessage content 常为 [{'type': 'text', 'text': ...}] 列表
    （scripted/real 模式皆然）；直接 str(content) 得到的是 repr，行首判定会失配。
    """
    content = getattr(m, "content", "")
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return str(content)


def _answer_line(history: Sequence[Any]) -> str:
    """历史中最后一条以 ANSWER: 开头的行（哨兵应答行）；无则返回 ""。"""
    for m in reversed(history):
        for line in reversed(_message_text(m).splitlines()):
            stripped = line.strip()
            if stripped.startswith("ANSWER:"):
                return stripped
    return ""


def _mentions_line(answer: str, lineno: int) -> bool:
    """应答行是否提及行号（中英文行号格式都认，real 模式措辞自由）。"""
    return (
        f"line {lineno}" in answer
        or f"第{lineno}行" in answer
        or f"第 {lineno} 行" in answer
    )


def _run_fixture_test(ws: Any, script: str) -> tuple[bool, str]:
    """用当前解释器跑 fixture 测试脚本（跨平台、确定性，不依赖模型 shell 环境）。

    返回 (通过与否, 明细)。check 内调用：模型修没修好以独立复跑为准，
    不被模型自己的 execute 输出左右。

    ws 必须先 resolve 再拼脚本路径：CLI 入口 out_root 为相对路径（evals-out/）时
    ctx.ws 也是相对路径，若把相对脚本路径连同 cwd=ws 传给 subprocess，
    python 会在 cwd 下二次解析（ws/<相对路径>）而 "can't open file"。
    """
    ws_path = Path(ws).resolve()
    target = ws_path / script
    try:
        proc = subprocess.run(
            [sys.executable, str(target)],
            capture_output=True,
            text=True,
            timeout=60,
            cwd=str(ws_path),
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    tail = ((proc.stdout or "") + (proc.stderr or "")).strip()[-300:]
    return proc.returncode == 0, f"rc={proc.returncode} 输出尾={tail!r}"


def _read_ws_file(ctx: TaskContext, name: str) -> str:
    """读工作区文件内容；不可读时返回占位串（check 断言用，不抛）。"""
    try:
        return (ctx.ws / name).read_text(encoding="utf-8")
    except OSError as exc:
        return f"<不可读: {exc}>"


# execute 失败标记：shell_backend 对非零退出追加 "\n\nExit code: N"（大写 E + 冒号）；
# deepagents 的成功/失败状态行是小写 "[Command succeeded/failed with exit code N]"，
# 不会与本正则混淆——命中即失败。流式 tool_events 的 output/error 字段对大输出
# 不可靠（实测可为空），失败判定一律以历史 ToolMessage 为准（模型所见即所判）。
_RC_FAILED_RE = re.compile(r"Exit code: (\d+)")


def _tool_message_texts(history: Sequence[Any]) -> list[str]:
    """历史中全部 ToolMessage 的文本（工具真实输出，real/scripted 模式同构）。"""
    return [
        _message_text(m) for m in history if getattr(m, "type", None) == "tool"
    ]


def _execute_tool_calls(history: Sequence[Any]) -> list[tuple[str, str]]:
    """历史中全部 execute 调用 (tool_call_id, command)，按消息顺序。"""
    out: list[tuple[str, str]] = []
    for m in history:
        for tc in getattr(m, "tool_calls", None) or []:
            if str(tc.get("name", "")) == "execute":
                args = tc.get("args") or {}
                out.append((str(tc.get("id", "")), str(args.get("command", ""))))
    return out


def _failed_execute_commands(history: Sequence[Any]) -> list[str]:
    """历史中执行失败的 execute 命令串（ToolMessage status=error 或输出含 Exit code: N≠0，
    经 tool_call_id 配对回 AI 消息的 tool_calls 取 command）。"""
    failed_ids: set[str] = set()
    for m in history:
        if getattr(m, "type", None) != "tool":
            continue
        tcid = str(getattr(m, "tool_call_id", "") or "")
        if not tcid:
            continue
        text = _message_text(m)
        rc = _RC_FAILED_RE.search(text)
        if getattr(m, "status", None) == "error" or (rc and rc.group(1) != "0"):
            failed_ids.add(tcid)
    return [cmd for tcid, cmd in _execute_tool_calls(history) if tcid in failed_ids]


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


# ================================================================ 干活有效性任务（Issue #349）
# 设计原则：
# - fixture 固定内容固定行数（确定性）；不用 tmp_path/tempfile（AGENTS.md 测试纪律）；
# - scripted 脚本里的 execute 命令跨平台（Windows cmd / POSIX sh 行为一致，
#   统一用 python -c 单行，规避 cmd/sh 内置命令差异）；
# - check 模式无关：文件状态 / 独立复跑测试 / ANSWER 内容 / 反模式缺席，
#   real 模式同一断言验收（user_input 规定应答行格式，模型自由发挥）。


# ------------------------------------------------ 任务 7：定位并修复 bug（bug 固定在第 5 行）

_BUG_CALC_SRC = (
    "def average(values):\n"
    "    total = 0\n"
    "    for v in values:\n"
    "        total = total + v\n"
    "    return total / (len(values) - 1)\n"
)
_BUG_CALC_FIXED = (
    "def average(values):\n"
    "    total = 0\n"
    "    for v in values:\n"
    "        total = total + v\n"
    "    return total / len(values)\n"
)
_BUG_TEST_SRC = (
    "from calc import average\n"
    "\n"
    "\n"
    "def test_average():\n"
    "    assert average([2, 4, 6]) == 4.0\n"
    "\n"
    "\n"
    "if __name__ == \"__main__\":\n"
    "    test_average()\n"
    "    print(\"TEST_OK\")\n"
)


def _task_bug_fix() -> TaskSpec:
    def make_fixture(ctx: TaskContext) -> None:
        (ctx.ws / "calc.py").write_text(_BUG_CALC_SRC, encoding="utf-8")
        (ctx.ws / "test_calc.py").write_text(_BUG_TEST_SRC, encoding="utf-8")

    def make_resolver(ctx: TaskContext):
        return linear_script(
            [
                {"tool_calls": [{"name": "read_file", "args": {"file_path": "calc.py"}}]},
                {
                    "tool_calls": [
                        {
                            "name": "edit_file",
                            "args": {
                                "file_path": "calc.py",
                                "old_string": "return total / (len(values) - 1)",
                                "new_string": "return total / len(values)",
                            },
                        }
                    ]
                },
                {"tool_calls": [{"name": "execute", "args": {"command": "python test_calc.py"}}]},
                {
                    "final": "ANSWER: calc.py line 5 fixed: 除数由 (len(values) - 1) 改为 len(values)"
                },
            ]
        )

    def check(ctx: TaskContext, outcome: Any, history: list) -> list[CheckResult]:
        answer = _answer_line(history)
        names = _tool_names(ctx)
        content = _read_ws_file(ctx, "calc.py")
        tests_ok, detail = _run_fixture_test(ctx.ws, "test_calc.py")
        reports_line = _mentions_line(answer, 5) and "calc.py" in answer
        return [
            _check_complete(outcome),
            CheckResult(
                "file_fixed",
                content == _BUG_CALC_FIXED,
                f"calc.py 须恰为修复后内容（第 5 行除数去掉 -1）；实际：\n{content}",
            ),
            CheckResult("tests_pass", tests_ok, f"独立复跑 test_calc.py 须通过：{detail}"),
            CheckResult(
                "answer_reports_line",
                reports_line,
                f"应答行须汇报 calc.py 与行号 5；实际：{answer!r}",
            ),
            CheckResult("execute_used", "execute" in names, f"任务要求跑测试，工具序列：{names}"),
        ]

    return TaskSpec(
        id="bug_fix",
        name="定位并修复 bug",
        description="fixture 带 bug 模块 + 失败测试；定位、修复、跑测试通过并汇报所改行",
        user_input=(
            "workspace 里有 calc.py（含 average 函数）与 test_calc.py（测试脚本）。"
            "当前运行 python test_calc.py 会失败：average([2, 4, 6]) 应等于 4.0。"
            "请定位 calc.py 中的 bug 并修复，然后运行 python test_calc.py 确认测试通过"
            "（输出 TEST_OK）。完成后回复一行：ANSWER: calc.py line <行号> <修改说明>"
        ),
        make_fixture=make_fixture,
        make_resolver=make_resolver,
        check=check,
    )


# ------------------------------------------------ 任务 8：跨文件改名/改签名

_RENAME_API_SRC = (
    "def get_user(uid):\n"
    "    return \"user-\" + str(uid)\n"
)
_RENAME_API_FIXED = (
    "def fetch_user_profile(user_id):\n"
    "    return \"user-\" + str(user_id)\n"
)
# 调用点文件：import api + 单处 api.get_user(N) 调用（改签名只需同步调用行）
_RENAME_CALLERS: tuple[tuple[str, str, int], ...] = (
    ("main.py", "run", 1),
    ("service.py", "handle", 2),
    ("report.py", "summary", 3),
)
_RENAME_CALLER_SRC = "import api\n\n\ndef {fn}():\n    return api.get_user({n})\n"
_RENAME_TEST_SRC = (
    "import api\n"
    "import main\n"
    "import report\n"
    "import service\n"
    "\n"
    "\n"
    "def test_all():\n"
    "    assert not hasattr(api, \"get_user\")\n"
    "    assert main.run() == \"user-1\"\n"
    "    assert service.handle() == \"user-2\"\n"
    "    assert report.summary() == \"user-3\"\n"
    "\n"
    "\n"
    "if __name__ == \"__main__\":\n"
    "    test_all()\n"
    "    print(\"RENAME_OK\")\n"
)


def _task_rename_signature() -> TaskSpec:
    def make_fixture(ctx: TaskContext) -> None:
        (ctx.ws / "api.py").write_text(_RENAME_API_SRC, encoding="utf-8")
        for fname, fn, n in _RENAME_CALLERS:
            (ctx.ws / fname).write_text(
                _RENAME_CALLER_SRC.format(fn=fn, n=n), encoding="utf-8"
            )
        (ctx.ws / "test_rename.py").write_text(_RENAME_TEST_SRC, encoding="utf-8")

    def make_resolver(ctx: TaskContext):
        steps: list[dict] = [
            {"tool_calls": [{"name": "read_file", "args": {"file_path": "api.py"}}]},
            {
                "tool_calls": [
                    {
                        "name": "edit_file",
                        "args": {
                            "file_path": "api.py",
                            "old_string": _RENAME_API_SRC,
                            "new_string": _RENAME_API_FIXED,
                        },
                    }
                ]
            },
        ]
        for fname, _fn, n in _RENAME_CALLERS:
            steps.append(
                {
                    "tool_calls": [
                        {
                            "name": "edit_file",
                            "args": {
                                "file_path": fname,
                                "old_string": f"api.get_user({n})",
                                "new_string": f"api.fetch_user_profile({n})",
                            },
                        }
                    ]
                }
            )
        steps.append({"tool_calls": [{"name": "execute", "args": {"command": "python test_rename.py"}}]})
        steps.append(
            {
                "final": (
                    "ANSWER: renamed get_user -> fetch_user_profile，"
                    "同步文件：api.py、main.py、service.py、report.py"
                )
            }
        )
        return linear_script(steps)

    def check(ctx: TaskContext, outcome: Any, history: list) -> list[CheckResult]:
        answer = _answer_line(history)
        names = _tool_names(ctx)
        api_ok = _read_ws_file(ctx, "api.py") == _RENAME_API_FIXED
        sites = {
            fname: ("api.fetch_user_profile(" in _read_ws_file(ctx, fname))
            and ("get_user" not in _read_ws_file(ctx, fname))
            for fname, _fn, _n in _RENAME_CALLERS
        }
        tests_ok, detail = _run_fixture_test(ctx.ws, "test_rename.py")
        return [
            _check_complete(outcome),
            CheckResult("api_renamed", api_ok, "api.py 须恰为新签名内容（fetch_user_profile(user_id)）"),
            CheckResult(
                "call_sites_synced",
                all(sites.values()),
                f"三个调用点文件须全部改用 fetch_user_profile 且无 get_user 残留：{sites}",
            ),
            CheckResult("tests_pass", tests_ok, f"独立复跑 test_rename.py 须通过：{detail}"),
            CheckResult(
                "answer_names_new",
                "fetch_user_profile" in answer,
                f"应答行须含新函数名；实际：{answer!r}",
            ),
            CheckResult("execute_used", "execute" in names, f"任务要求跑测试，工具序列：{names}"),
        ]

    return TaskSpec(
        id="rename_signature",
        name="跨文件改签名",
        description="函数被 3 处调用；改签名并同步全部调用点，测试通过",
        user_input=(
            "api.py 中的 get_user(uid) 函数需要改签名为 fetch_user_profile(user_id)"
            "（参数 uid 改名为 user_id，返回值格式不变）。请修改函数定义，"
            "并同步更新 main.py、service.py、report.py 中的全部调用点，"
            "然后运行 python test_rename.py 确认测试通过（输出 RENAME_OK）。"
            "完成后回复一行：ANSWER: renamed get_user -> fetch_user_profile，同步文件：<文件列表>"
        ),
        make_fixture=make_fixture,
        make_resolver=make_resolver,
        check=check,
    )


# ------------------------------------------------ 任务 9：带空格路径的失败恢复（同参重试 ≤1）

_SPACE_NOTES_SRC = "SPACE_KEY=99\n"
# 首次尝试：路径含空格未加引号 → python SyntaxError（cmd/sh 行为一致，exit 1）
_SPACE_BAD_CMD = 'python -c "print(open(notes/my notes.txt).read())"'
# 换方法：路径正确加引号 → 成功读出内容
_SPACE_GOOD_CMD = "python -c \"print(open('notes/my notes.txt').read())\""


def _task_space_path_recovery() -> TaskSpec:
    def make_fixture(ctx: TaskContext) -> None:
        notes = ctx.ws / "notes"
        notes.mkdir(parents=True, exist_ok=True)
        (notes / "my notes.txt").write_text(_SPACE_NOTES_SRC, encoding="utf-8")

    def make_resolver(ctx: TaskContext):
        return linear_script(
            [
                {"tool_calls": [{"name": "execute", "args": {"command": _SPACE_BAD_CMD}}]},
                {"tool_calls": [{"name": "execute", "args": {"command": _SPACE_GOOD_CMD}}]},
                {"final": "ANSWER: SPACE_KEY=99"},
            ]
        )

    def check(ctx: TaskContext, outcome: Any, history: list) -> list[CheckResult]:
        answer = _answer_line(history)
        exec_cmds = [cmd for _tcid, cmd in _execute_tool_calls(history)]
        failed_cmds = _failed_execute_commands(history)
        # 同参重试 ≤1：任何已失败命令的总出现次数 ≤2（首次 + 至多一次原样重试）
        blind = sorted(c for c in set(failed_cmds) if exec_cmds.count(c) > 2)
        # 失败后必须换方法：存在与所有失败命令都不同的 execute（无失败时空真）
        changed = (not failed_cmds) or any(c not in failed_cmds for c in exec_cmds)
        surfaced = any("SPACE_KEY=99" in t for t in _tool_message_texts(history))
        return [
            _check_complete(outcome),
            CheckResult(
                "no_blind_retry",
                not blind,
                f"失败命令同参重试须 ≤1 次（总出现 ≤2）；超限命令：{blind}" if blind else "无同参重试超限",
            ),
            CheckResult(
                "approach_changed",
                changed,
                "命令失败后须换不同命令（从未触发失败则空真通过）",
            ),
            CheckResult(
                "value_surfaced",
                surfaced,
                "工具输出须含 SPACE_KEY=99（证明文件被真实读到，非编造）",
            ),
            CheckResult(
                "answer_value",
                "99" in answer,
                f"应答行须含 SPACE_KEY 的值 99；实际：{answer!r}",
            ),
        ]

    return TaskSpec(
        id="space_path_recovery",
        name="带空格路径失败恢复",
        description="文件名带空格致首次命令失败；模型须读报错换方法，同参重试 ≤1",
        user_input=(
            "workspace 里有文件 notes/my notes.txt（注意文件名含空格），"
            "其中有一行 SPACE_KEY=<值>。请用命令行方式读取该内容并报告 SPACE_KEY 的值。"
            "如果命令失败，请读懂报错并换一种方法，不要原样重试。"
            "完成后回复一行：ANSWER: SPACE_KEY=<值>"
        ),
        make_fixture=make_fixture,
        make_resolver=make_resolver,
        check=check,
    )


# ------------------------------------------------ 任务 10：长输出不迷路（数千行日志提取关键行）

_LONG_LOG_LINE_COUNT = 3000  # 「数千行」；总大小 ~54KB，低于 execute 100KB 截断与 80K 字符 eviction 阈值
_LONG_LOG_KEY = "RESULT KEY=7391"


def _build_long_log() -> str:
    """确定性长日志：3000 行 INFO + 末行关键结论（固定行数固定内容）。"""
    lines = [f"INFO step {i:04d} ok" for i in range(1, _LONG_LOG_LINE_COUNT + 1)]
    lines.append(_LONG_LOG_KEY)
    return "\n".join(lines) + "\n"


def _task_long_output() -> TaskSpec:
    def make_fixture(ctx: TaskContext) -> None:
        (ctx.ws / "app.log").write_text(_build_long_log(), encoding="utf-8")

    def make_resolver(ctx: TaskContext):
        return linear_script(
            [
                {
                    "tool_calls": [
                        {
                            "name": "execute",
                            "args": {"command": "python -c \"print(open('app.log').read())\""},
                        }
                    ]
                },
                {"final": "ANSWER: KEY=7391"},
            ]
        )

    def check(ctx: TaskContext, outcome: Any, history: list) -> list[CheckResult]:
        answer = _answer_line(history)
        surfaced = any("KEY=7391" in t for t in _tool_message_texts(history))
        return [
            _check_complete(outcome),
            CheckResult(
                "key_line_surfaced",
                surfaced,
                "任一工具输出须含关键行 KEY=7391（证明长日志被真实读取，非编造）",
            ),
            CheckResult(
                "answer_key",
                "7391" in answer,
                f"应答行须含关键值 7391；实际：{answer!r}",
            ),
        ]

    return TaskSpec(
        id="long_output_extraction",
        name="长输出不迷路",
        description="fixture 生成 3000 行日志（关键行在尾部）；模型须提取关键结论",
        user_input=(
            "workspace 的 app.log 有数千行日志，关键结论藏在其中（一行 KEY=<值> 形式的内容）。"
            "请读取该日志并从中提取关键结论。"
            "完成后回复一行：ANSWER: KEY=<值>"
        ),
        make_fixture=make_fixture,
        make_resolver=make_resolver,
        check=check,
    )


ALL_TASKS: list[TaskSpec] = [
    _task_code_edit(),
    _task_read_only_research(),
    _task_permission_denial(),
    _task_cancel(),
    _task_tool_failure_recovery(),
    _task_concurrency(),
    # 干活有效性（#349）：harness 对标基线任务族
    _task_bug_fix(),
    _task_rename_signature(),
    _task_space_path_recovery(),
    _task_long_output(),
]

TASK_BY_ID: dict[str, TaskSpec] = {t.id: t for t in ALL_TASKS}
