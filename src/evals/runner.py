"""Issue #188: 评估 harness 统一驱动（标准任务 / 并发任务）与指标采集。

管线（docs/specs/2026-12-15-javis-eval-baseline.md）：
1. fixtures 建立 hermetic 环境（JARVIS_HOME / AGENTS_HOME + 哨兵 .env / jarvis.json）；
2. load_config → build_permission_interrupts → build_agent（InMemorySaver，零网络）；
3. 单会话经 run_agent_turn 驱动——HITL 决策来自 task.handle_interrupts，
   缺省自动放行；决策数计入 interventions，工具事件入 ctx.tool_events；
4. 并发任务走 task.drive（两会话并行，各自独立工作区 / 线程 / agent / 权限 state）；
5. TaskRecord 聚合 success / elapsed / tokens / llm_calls / tool_calls / interventions /
   termination_source，供 report 生成 JSON + Markdown。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver

from src import commands
from src.agent import build_agent
from src.config import load_config
from src.evals import fixtures
from src.evals.scripted_model import ScriptedEvalModel
from src.evals.tasks import ALL_TASKS, TASK_BY_ID, TaskContext, TaskSpec
from src.permissions import build_permission_interrupts

TaskFactory = Any  # Callable[[TaskSpec, TaskContext], BaseChatModel]


@dataclass
class TaskRecord:
    """单任务评估结果（并发任务 = 两会话求和口径）。"""

    task_id: str
    name: str
    success: bool
    elapsed_ms: int
    tokens: int
    llm_calls: int
    tool_calls: int
    interventions: int
    termination_source: str | None
    checks: list[dict] = field(default_factory=list)
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        d: dict[str, Any] = {
            "task_id": self.task_id,
            "name": self.name,
            "success": self.success,
            "elapsed_ms": self.elapsed_ms,
            "tokens": self.tokens,
            "llm_calls": self.llm_calls,
            "tool_calls": self.tool_calls,
            "interventions": self.interventions,
            "termination_source": self.termination_source,
            "checks": self.checks,
        }
        if self.extra:
            d["extra"] = self.extra
        return d


def execute_session(
    ctx: TaskContext,
    agent: Any,
    thread_id: str,
    user_input: str,
    *,
    state: dict,
    project_root: Path,
    model_label: str,
    handle_interrupts_spec: Any = None,
) -> Any:
    """驱动一个会话回合；HITL 决策计数（interventions）与工具事件入 ctx。"""
    from src import streaming

    def handle(interrupts: Any) -> dict | None:
        if handle_interrupts_spec is None:
            n = len(interrupts)
            ctx.interventions += n
            return {"decisions": [{"type": "approve"} for _ in interrupts]}
        result = handle_interrupts_spec(ctx, interrupts)
        if result is None:
            return None
        n = len(result.get("decisions", [])) if isinstance(result, dict) else 0
        ctx.interventions += n
        return result

    def on_tool_call(name: Any, args_str: Any, err: Any, output: Any, depth: Any) -> None:
        ctx.tool_events.append((str(name), str(args_str), bool(err), output, int(depth)))

    def on_subagent(name: Any, status: Any, depth: Any) -> None:
        pass

    return streaming.run_agent_turn(
        agent,
        thread_id,
        user_input,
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


def _read_history(agent: Any, thread_id: str) -> list:
    state = agent.get_state(commands.thread_config(thread_id))
    values = getattr(state, "values", None) or {}
    return list(values.get("messages") or [])


def _build_session(task: TaskSpec, out_root: Path, thread_id: str, ws: Path, ctx: TaskContext):
    """工作区 + 配置 + 权限 state + agent 构建；返回 (cfg, state, model, agent)。"""
    fixtures.write_fixture_env(ws)
    fixtures.write_fixture_jarvis_json(ws, permissions=task.permissions)
    cfg = load_config(
        env_file=ws / ".env",
        json_file=ws / "jarvis.json",
        project_root=ws,
        env_overrides=dict(fixtures.SENTINEL_ENV),
    )
    # #357 回归修复：edit_feedback 缺省开 → ruff format 会改写被编辑的 Python 文件
    # （单引号→双引号），污染本 harness 的磁盘精确等值断言（code_edit disk_write，
    # CI run 52907091554 红）。评估评的是任务行为而非格式化反馈链，整体关闭；
    # 产品缺省语义不变（主代理仍缺省开）。Config frozen → dataclasses.replace
    # （gui/main_window.py 同款先例）；standard/conc/effectiveness 全任务路径共用
    # 本函数，一处关闭全部免疫。
    cfg = replace(cfg, execution_edit_feedback=False)
    _, state = build_permission_interrupts(task.permissions, hooks=cfg.hooks, project_root=ws)
    agent = build_agent(cfg, model=ctx.model, checkpointer=InMemorySaver(), permission_state=state)
    return cfg, state, agent


def _run_standard_task(task: TaskSpec, out_root: Path, model_factory: TaskFactory) -> TaskRecord:
    run_dir = out_root / "runs" / task.id
    ws = run_dir / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    thread_id = f"eval-{task.id}"
    ctx = TaskContext(ws=ws, task=task, thread_id=thread_id)
    if task.make_fixture is not None:
        task.make_fixture(ctx)
    cfg, state, agent = _build_session(task, out_root, thread_id, ws, _attach_model(task, ctx, model_factory))
    t0 = time.perf_counter()
    outcome = execute_session(
        ctx,
        agent,
        thread_id,
        task.user_input,
        state=state,
        project_root=ws,
        model_label=cfg.model_id,
        handle_interrupts_spec=task.handle_interrupts,
    )
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    history = _read_history(agent, thread_id)
    results = task.check(ctx, outcome, history) if task.check is not None else []
    usage = outcome.last_usage or {}
    return TaskRecord(
        task_id=task.id,
        name=task.name,
        success=all(r.passed for r in results),
        elapsed_ms=elapsed_ms,
        tokens=int(usage.get("delta_tokens", 0)),
        llm_calls=int(usage.get("llm_calls", 0)),
        tool_calls=outcome.tool_calls_count,
        interventions=ctx.interventions,
        termination_source=outcome.termination_source,
        checks=[{"label": r.label, "passed": r.passed, "detail": r.detail} for r in results],
    )


def _attach_model(task: TaskSpec, ctx: TaskContext, model_factory: TaskFactory) -> TaskContext:
    ctx.model = model_factory(task, ctx)  # type: ignore[attr-defined]
    return ctx


def _build_conc_session(
    task: TaskSpec, out_root: Path, suffix: str, sentinel: str, model_factory: TaskFactory
) -> tuple:
    """并发任务单会话构建；返回 drive 约定的 6 元组 (ctx, agent, thread_id, state, project_root, model_label)。"""
    ws = out_root / "runs" / task.id / f"ws_{suffix}"
    ws.mkdir(parents=True, exist_ok=True)
    thread_id = f"eval-{task.id}-{suffix}"
    ctx = TaskContext(ws=ws, task=task, thread_id=thread_id, payload={"sentinel": sentinel})
    if task.make_fixture is not None:
        task.make_fixture(ctx)
    cfg, state, agent = _build_session(task, out_root, thread_id, ws, _attach_model(task, ctx, model_factory))
    return ctx, agent, thread_id, state, ws, cfg.model_id


def _run_concurrency_task(task: TaskSpec, out_root: Path, model_factory: TaskFactory) -> TaskRecord:
    run_dir = out_root / "runs" / task.id
    run_dir.mkdir(parents=True, exist_ok=True)
    suite_ctx = TaskContext(ws=run_dir, task=task, thread_id=f"eval-{task.id}-suite")
    t0 = time.perf_counter()
    checks, extra = task.drive(suite_ctx, lambda s, v: _build_conc_session(task, out_root, s, v, model_factory))
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    outcomes: dict = extra.get("outcomes", {})
    sessions: list = extra.get("sessions", [])
    tokens = llm_calls = tool_calls = 0
    all_complete = True
    rows: list[dict] = []
    for suffix in sorted(outcomes):
        outcome = outcomes[suffix]
        usage = outcome.last_usage or {}
        s_tokens = int(usage.get("delta_tokens", 0))
        s_llm = int(usage.get("llm_calls", 0))
        tokens += s_tokens
        llm_calls += s_llm
        tool_calls += outcome.tool_calls_count
        complete = bool(outcome.ok) and outcome.outcome == "complete"
        all_complete = all_complete and complete
        rows.append(
            {
                "suffix": suffix,
                "ok": outcome.ok,
                "outcome": outcome.outcome,
                "tokens": s_tokens,
                "llm_calls": s_llm,
                "tool_calls": outcome.tool_calls_count,
            }
        )
    return TaskRecord(
        task_id=task.id,
        name=task.name,
        success=all(c.passed for c in checks),
        elapsed_ms=elapsed_ms,
        tokens=tokens,
        llm_calls=llm_calls,
        tool_calls=tool_calls,
        interventions=sum(ctx.interventions for ctx in sessions),
        termination_source=None if all_complete else "mixed",
        checks=[{"label": c.label, "passed": c.passed, "detail": c.detail} for c in checks],
        extra={"sessions": rows},
    )


def run_suite(out_root: Path | str, task_ids: list[str] | None = None, model_factory: TaskFactory = None) -> list[TaskRecord]:
    """跑全部（或指定）任务；hermetic 环境在调用期间生效，finally 还原。"""
    out_root = Path(out_root)
    out_root.mkdir(parents=True, exist_ok=True)
    home = out_root / "home"
    home.mkdir(exist_ok=True)
    agents_dir = out_root / "agents"  # 故意不创建：共享 skill 层按「仅目录存在时挂载」被跳过
    prev = fixtures.set_eval_env(home, agents_dir)
    try:
        selected = ALL_TASKS if task_ids is None else [TASK_BY_ID[i] for i in task_ids]
        factory = model_factory or (lambda task, ctx: ScriptedEvalModel(task.make_resolver(ctx)))
        return [
            _run_concurrency_task(t, out_root, factory) if t.drive is not None else _run_standard_task(t, out_root, factory)
            for t in selected
        ]
    finally:
        fixtures.restore_eval_env(prev)
