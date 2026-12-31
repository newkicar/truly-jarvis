"""子代理 HITL 审批三件套（②）——共享 checkpointer 的子代理包装，审批可挂起/恢复。

deepagents 的 ``create_sub_agent`` 不给子代理图传 ``checkpointer``，导致挂在子代理
上的 HITL（``interrupt_on``）一旦 interrupt，主线恢复时审批值无处落点——子代理审批
永远悬空。本模块把每个 raw 子代理 spec 包成 :class:`SubAgentHitlWrapper` 补偿：

- 子线程 id = ``{main_tid}:sub:{subagent_name}``（独立线程；顶层图会忽略 cfg 的
  ``checkpoint_ns`` 统一落到 ns=""，同 tid+ns 两图互撞——实证验证过唯一可用的设计，
  见 ADR-0024）；
- 包装器与主代理共享同一 checkpointer 实例（RoutingCheckpointer 按 tid 路由各自
  .db 文件，子线程天然是独立存储）；
- fresh invoke 遇到子图 pending interrupt 时，携带 ``requester``（子代理名 + 任务
  描述）经 ``interrupt(payload)`` 挂起主图；``resilience.py`` 的 ① GraphInterrupt
  边界修复保证 GraphInterrupt 穿透工具边界直达主图挂点；
- 主线恢复后实例 ledger 命中，``inner.invoke(Command(resume=decisions))`` 断点
  恢复（工具恰好执行一次，不重跑）；reject/放弃（空决策列表在 wrapper 内归一化为\n  全量 reject，规避子图 HITL「决策数==悬挂数」校验）返回标记消息，模型不再被调用；
- 双账本：实例 ``ledger``（内存 main tid -> pending 条目，断点恢复用）+
  ``permission_state`` 的 ``subagent_pending`` 登记（①b 纯函数，纯内存不落盘；
  再水合重建卡片的唯一数据来源，#41 惯例对齐）。

``wrap_subagents_with_hitl`` 同时补一个 general-purpose 包装条目——传入名为
"general-purpose" 的 spec 会压制 create_deep_agent 的自动 GP（自动 GP 编译时不带
checkpointer，即本 bug 的默认面）。
"""
import logging
import time
from typing import Any

from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.messages import AIMessage
from langchain_core.runnables import Runnable
from langgraph.types import Command, interrupt

from src.permissions import subagent_pending_clear, subagent_pending_set

_GP_NAME = "general-purpose"

logger = logging.getLogger(__name__)


def _task_desc(state: Any, limit: int = 80) -> str:
    """task 工具 prep 语义：subagent_state["messages"] 末尾是单条 HumanMessage(任务描述)。"""
    text = ""
    for m in reversed(((state or {}).get("messages")) or []):
        c = getattr(m, "content", "")
        text = c.strip() if isinstance(c, str) else str(c or "").strip()
        if text:
            break
    return text[:limit]


def _first_interrupt_value(res: Any) -> dict | None:
    """子图直接 invoke 的挂起出口：输出 dict 携带 ``__interrupt__`` 元组。"""
    its = (res or {}).get("__interrupt__")
    if not its:
        return None
    first = its[0]
    return getattr(first, "value", first)


def _pending_snapshot_value(snap: Any) -> dict | None:
    """子线程 get_state：main 重启后子线程 checkpoint 仍在共享 checkpointer 里。"""
    if snap is None or not getattr(snap, "next", None):
        return None
    for task in getattr(snap, "tasks", None) or ():
        its = getattr(task, "interrupts", None)
        if its:
            return getattr(its[0], "value", None)
    return None


def _build_inner(
    *,
    spec: dict,
    model: Any,
    default_tools: Any,
    interrupt_on: Any,
    checkpointer: Any,
    backend: Any,
) -> Any:
    """复刻 create_deep_agent 的 subagent base3 栈并补上共享 checkpointer。

    base3 = FilesystemMiddleware + 摘要 + PatchToolCalls（与 deepagents raw-spec
    路径一致），随后是 spec 自带 middleware（researcher/knowledge_keeper 的错误边界、
    停滞守卫、sanitize 等原样保留），HITL 殿后（与 ``create_sub_agent`` 顺序一致）。
    差异（无 profile extra / prompt caching / excluded-middleware 过滤）记录于 ADR-0024。
    """
    from deepagents._models import resolve_model
    from deepagents.middleware.filesystem import FilesystemMiddleware
    from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
    from deepagents.middleware.summarization import create_summarization_middleware

    model_sub = resolve_model(spec.get("model", model))
    # #376: 可选 fs_tools 键——FilesystemMiddleware 工具清单白名单（verify/merge
    # 只读角色：write/edit/delete 清单外 = 工具实例根本不创建，「Excluded tools
    # are omitted entirely, not just hidden」——工具清单级架构强制）。缺键 =
    # 默认全量供给（既有子代理行为逐字不变）。权限层兜底另由 spec middleware
    # 里的 WorkflowWriteGuard 承担（双保险，见 workflow_agents.py）。
    fs_tools = spec.get("fs_tools")
    middleware: list[Any] = [
        FilesystemMiddleware(
            backend=backend,
            _permissions=None,
            **({"tools": list(fs_tools)} if fs_tools is not None else {}),
        ),
        create_summarization_middleware(model_sub, backend),
        PatchToolCallsMiddleware(),
    ]
    middleware.extend(list(spec.get("middleware") or []))
    # create_deep_agent raw-spec 语义：spec 无 interrupt_on 键 -> 回落主代理的；
    # 有键但为 None -> 该子代理不挂 HITL。
    effective = spec.get("interrupt_on") if "interrupt_on" in spec else interrupt_on
    if effective:
        middleware.append(HumanInTheLoopMiddleware(interrupt_on=effective))
    tools = spec.get("tools") if "tools" in spec else (default_tools or [])
    return create_agent(
        model_sub,
        system_prompt=spec.get("system_prompt") or "",
        tools=tools or [],
        name=spec.get("name"),
        middleware=middleware,
        checkpointer=checkpointer,
    )


class SubAgentHitlWrapper(Runnable):
    """带共享 checkpointer + 主图 HITL 挂起的子代理 runnable。

    必须子类化 ``Runnable``（task 工具链上 ``_compile_spec`` 会对其
    ``with_config(...)``，裸 ``__call__`` 对象会在该处炸掉）。
    实例 ledger 不共享跨调用方——每个 spec 一个包装实例（_compile_spec
    对同名共享实例 with_config 出多个绑定，ledger 按 main tid 键控，互不干扰）。
    """

    def __init__(
        self,
        name: str,
        description: str,
        spec: dict,
        inner: Any,
        *,
        checkpointer: Any = None,
        permission_state: dict | None = None,
    ) -> None:
        self.name = str(name)
        self.description = description
        self.spec = dict(spec or {})
        self.inner = inner
        self.checkpointer = checkpointer
        self.permission_state = permission_state if isinstance(permission_state, dict) else {}
        self.ledger: dict[str, dict] = {}

    def _sub_config(self, main_tid: str) -> dict:
        return {"configurable": {"thread_id": f"{main_tid}:sub:{self.name}", "ls_agent_type": "subagent"}}

    def _reject_marker(self) -> dict:
        return {
            "messages": [
                AIMessage(
                    content=(
                        f"[子代理 {self.name} 任务被用户拒绝/放弃] 子任务未执行完成，无结果；"
                        "请换方案继续，或另起子代理任务补做。"
                    )
                )
            ]
        }

    def _set_pending(self, main_tid: str, desc: str, payload: dict) -> None:
        # #378: requester 附 worktree 绑定（队列条目来源标记：哪个代理在哪个工作树等审批）
        requester = dict(payload.get("requester") or {})
        try:
            from src.worktrees import current_binding

            binding = current_binding()
            if binding is not None and "worktree" not in requester:
                requester["worktree"] = binding.worktree
        except Exception:  # noqa: BLE001 — 绑定读取故障不得阻断挂起
            pass
        payload["requester"] = requester
        entry = {"subagent_name": self.name, "task_desc": desc, "payload": payload, "ts": time.time()}
        # #378: 按子代理 id 索引（sub_key=self.name）——并发子代理并存不互相覆盖
        subagent_pending_set(self.permission_state, main_tid, entry, sub_key=self.name)
        self.ledger[main_tid] = {"payload": payload, "task_desc": desc}

    def _cleanup_sub_thread(self, sub_cfg: dict) -> None:
        """M5 (#143): 子线程终结（task 正常返回且无 pending interrupt）时删子线程行数据
        + 其独占 .db（RoutingCheckpointer.purge_thread；无 purge 能力的 checkpointer
        回落 delete_thread）。

        双条件 fail-safe：get_state 异常 = 状态不确定，不删；子线程残留 pending
        interrupt（悬挂 HITL）不删——重启后审批卡片依赖子线程 checkpoint 再水化
        （ADR-0024/0026）。全程不向调用方抛。
        """
        try:
            snap = self.inner.get_state(sub_cfg)
        except Exception:  # noqa: BLE001
            return
        if _pending_snapshot_value(snap) is not None:
            return  # 残留 pending HITL：不删（重启再水化）
        if self.checkpointer is None:
            return
        try:
            sub_tid = str(((sub_cfg or {}).get("configurable") or {}).get("thread_id") or "")
            if not sub_tid:
                return
            cp = self.checkpointer
            if hasattr(cp, "purge_thread"):
                cp.purge_thread(sub_tid)
            else:
                cp.delete_thread(sub_tid)
        except Exception:  # noqa: BLE001
            logger.warning("subagent thread cleanup failed (%s)", self.name, exc_info=True)

    def _park(self, main_tid: str, desc: str, value: dict | None) -> Any:
        """挂起主图：登记双账本后 interrupt（GraphInterrupt 抛出，正常不返回）。"""
        payload = dict(value or {})
        payload["requester"] = {"subagent_name": self.name, "task_desc": desc}
        self._set_pending(main_tid, desc, payload)
        return interrupt(payload)

    @staticmethod
    def _rejected(decisions: Any) -> bool:
        if not decisions:
            return True  # resume 无值 = 放弃本轮 -> 按拒绝处理
        ds = decisions.get("decisions") if isinstance(decisions, dict) else decisions
        if isinstance(ds, list):
            if not ds:
                return True
            return any(isinstance(d, dict) and d.get("type") == "reject" for d in ds)
        return False

    def _ok(self, res: Any) -> dict:
        return {"messages": ((res or {}).get("messages")) or []}

    @staticmethod
    def _normalize_decisions(decisions: Any, payload: dict | None) -> Any:
        """放弃语义归一化：falsy / 空 decisions 列表 -> 全量 reject。

        子图 HITL 的 after_model 校验「决策数 == 悬挂 tool call 数」，空列表
        直接 ValueError 炸穿主流（实证）。pending 数取 payload["action_requests"]
        长度（缺省 1），每条 reject 携带用户放弃文案。非空决策原样透传。
        """
        ds = decisions.get("decisions") if isinstance(decisions, dict) else decisions
        if isinstance(ds, list) and ds:
            return decisions
        n = len(((payload or {}).get("action_requests")) or [None])
        return {
            "decisions": [
                {"type": "reject", "message": "用户放弃本轮（子代理任务未执行）"}
                for _ in range(max(n, 1))
            ]
        }

    def invoke(self, input: Any, config: Any = None, **kwargs: Any) -> dict:
        main_tid = str(((config or {}).get("configurable") or {}).get("thread_id") or "")
        desc = _task_desc(input)
        sub_cfg = self._sub_config(main_tid)
        if main_tid in self.ledger:
            # 主线恢复重放：interrupt() 返回审批决策 -> 子图断点恢复（恰好一次）
            entry = self.ledger.pop(main_tid)
            subagent_pending_clear(self.permission_state, main_tid, sub_key=self.name)
            decisions = interrupt(entry["payload"])
            decisions = self._normalize_decisions(decisions, entry["payload"])
            res = self.inner.invoke(Command(resume=decisions), sub_cfg)
            if _first_interrupt_value(res) is not None:
                self._park(main_tid, desc, _first_interrupt_value(res))  # 子代理中途再次挂起
            if self._rejected(decisions):
                self._cleanup_sub_thread(sub_cfg)
                return self._reject_marker()
            self._cleanup_sub_thread(sub_cfg)
            return self._ok(res)
        # fresh：先探子线程残留 pending（main 重启再浮现），有则直接重挂不新启
        pending = _pending_snapshot_value(self.inner.get_state(sub_cfg))
        if pending is not None:
            self._park(main_tid, desc, pending)
        res = self.inner.invoke({"messages": ((input or {}).get("messages")) or []}, sub_cfg)
        if _first_interrupt_value(res) is not None:
            self._park(main_tid, desc, _first_interrupt_value(res))
        self._cleanup_sub_thread(sub_cfg)
        return self._ok(res)

    async def ainvoke(self, input: Any, config: Any = None, **kwargs: Any) -> dict:
        main_tid = str(((config or {}).get("configurable") or {}).get("thread_id") or "")
        desc = _task_desc(input)
        sub_cfg = self._sub_config(main_tid)
        if main_tid in self.ledger:
            entry = self.ledger.pop(main_tid)
            subagent_pending_clear(self.permission_state, main_tid, sub_key=self.name)
            decisions = interrupt(entry["payload"])
            decisions = self._normalize_decisions(decisions, entry["payload"])
            res = await self.inner.ainvoke(Command(resume=decisions), sub_cfg)
            if _first_interrupt_value(res) is not None:
                self._park(main_tid, desc, _first_interrupt_value(res))
            if self._rejected(decisions):
                self._cleanup_sub_thread(sub_cfg)
                return self._reject_marker()
            self._cleanup_sub_thread(sub_cfg)
            return self._ok(res)
        pending = _pending_snapshot_value(self.inner.get_state(sub_cfg))
        if pending is not None:
            self._park(main_tid, desc, pending)
        res = await self.inner.ainvoke({"messages": ((input or {}).get("messages")) or []}, sub_cfg)
        if _first_interrupt_value(res) is not None:
            self._park(main_tid, desc, _first_interrupt_value(res))
        self._cleanup_sub_thread(sub_cfg)
        return self._ok(res)


def _compile_wrapped_spec(
    spec: dict,
    *,
    model: Any,
    default_tools: Any,
    interrupt_on: Any,
    checkpointer: Any,
    permission_state: dict | None,
    backend: Any,
) -> dict:
    name = spec.get("name") or "subagent"
    inner = _build_inner(
        spec=spec,
        model=model,
        default_tools=default_tools,
        interrupt_on=interrupt_on,
        checkpointer=checkpointer,
        backend=backend,
    )
    wrapper = SubAgentHitlWrapper(
        name=name,
        description=spec.get("description") or "",
        spec=spec,
        inner=inner,
        checkpointer=checkpointer,
        permission_state=permission_state,
    )
    return {
        "name": name,
        "description": wrapper.description,
        "runnable": wrapper,
        # 元数据镜像：spec 自带 middleware 原样保留——deepagents 对含 "runnable"
        # 的 spec 只取 name/description/runnable（subagents _compile_spec），其余键
        # 忽略；保留该键供 agent 侧 spy/审计读取（test_agent 契约），不影响图行为。
        "middleware": list(spec.get("middleware") or []),
    }


def wrap_subagents_with_hitl(
    *,
    model: Any,
    specs: list[dict],
    interrupt_on: Any = None,
    checkpointer: Any = None,
    permission_state: dict | None = None,
    default_tools: Any = None,
    backend: Any = None,
    extra_middleware: list[Any] | None = None,
    include_default_gp: bool = True,
) -> list[dict]:
    """把 raw 子代理 spec 列表包成带共享 checkpointer 的 HITL runnable。

    - 已含 ``"runnable"`` 的 CompiledSubAgent 原样透传；
    - ``checkpointer`` 为 None 时整体透传（保留现状行为，不引入回归）；
    - 无任何 spec 名为 general-purpose 时补一个 GP 包装条目（主模型 + 主工具 +
      默认 GP 提示词），既压制自动 GP，也让 GP 自带 HITL 挂起能力；
      ``extra_middleware``（如 permission deny）只注入自动补入的 GP 条目，
      内部链 = base3 + extra_middleware + HITL，与 researcher/kk 的 deny 挂载对齐
      （test_agent 契约：全部子代理条目均挂 deny middleware）。
    - ``include_default_gp=False``（#346 coding 模式）：跳过自动 GP 补入——
      coding 子代理面 = explore/general，不混装通用 GP；deepagents 侧的默认
      GP 自动添加另由 coding harness profile 的
      general_purpose_subagent.enabled=False 压制（agent._register_coding_harness）。
      缺省 True = 助手模式行为逐字不变。
    """
    out: list[dict] = []
    raw: list[dict] = []
    for spec in specs or []:
        if isinstance(spec, dict) and "runnable" in spec:
            out.append(spec)
        else:
            raw.append(spec)
    if checkpointer is None:
        out.extend(raw)
        return out
    names = {s.get("name") for s in (specs or []) if isinstance(s, dict)}  # 全部 spec 名（含已编译 GP），避免重复 GP 条目
    for spec in raw:
        out.append(
            _compile_wrapped_spec(
                spec,
                model=model,
                default_tools=default_tools,
                interrupt_on=interrupt_on,
                checkpointer=checkpointer,
                permission_state=permission_state,
                backend=backend,
            )
        )
    if include_default_gp and _GP_NAME not in names:
        from deepagents.middleware.subagents import GENERAL_PURPOSE_SUBAGENT

        gp_spec = {
            "name": _GP_NAME,
            "description": GENERAL_PURPOSE_SUBAGENT["description"],
            "system_prompt": GENERAL_PURPOSE_SUBAGENT["system_prompt"],
        }
        if extra_middleware:
            gp_spec["middleware"] = list(extra_middleware)
        out.insert(
            0,
            _compile_wrapped_spec(
                gp_spec,
                model=model,
                default_tools=default_tools,
                interrupt_on=interrupt_on,
                checkpointer=checkpointer,
                permission_state=permission_state,
                backend=backend,
            ),
        )
    return out
