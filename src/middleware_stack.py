"""中间件栈注册 module——顺序契约单源（ADR-0027 / #298）。

背景：中间件顺序契约（ToolErrorBoundary 最外、SystemHead 最内、停滞→无进展→
doom-loop→截断四级守卫链相对序）此前在 3 处手抄（agent.py / subagents.py /
config_agents.py），各抄各的子集与位置，已实证多次漂移（SanitizeHistory 漏挂
子代理、deny 位置三处三种、状态性双标……）。本 module 把「顺序 + 成员 +
状态性 + 条件 inclusion」四类知识收进单一注册表；装配点退化为薄 adapter
（只构造需站点接线的实例 → 组 prepared dict → 调 `build_middleware_stack`）。

设计要点（详见 docs/adr/0027-中间件栈注册.md）：
- **单入口** `build_middleware_stack(role, prepared)`：role ∈ ROLES（字符串键，
  guards dict 同款惯用法）；prepared = 已构造实例的 dict，**缺键或 None 值 =
  该槽跳过**（条件 inclusion 的表达，无需另设 context 参数）。
- **摆放 not 构造**：需站点接线的实例（DoomLoop 回调 / JarvisSkills
  backend+skills+flagged / PlanMode permission_state / compaction model+backend /
  guards 6 个）由调用方造好注入；`_build_guard_middlewares` 保持原样，作为
  prepared 的一部分。无参槽（TodoList / SystemHead / 停滞 / 无进展 /
  CodeInterpreter）由 registry 现造。
- **状态性单源**：无状态类全进程单例（ToolErrorBoundary / SanitizeHistory /
  TruncationGuard）；有状态类每代理 fresh（Stagnation / NoProgress；
  DoomLoop / StepBudget 需站点接线，归 prepared 由调用方 fresh 构造）。
- **成员 per-role 不增删**：只重排位置到规范序；keeper 仍无三级守卫链、
  researcher 仍无 DoomLoop、子代理仍无 SystemHead（成员问题另开 issue）。
- **deepagents 合并语义**（docs-langchain 核实，deepagents 0.7.6
  `_apply_custom_middleware`）：用户 middleware list 按序 merge——`.name` 命中
  base 栈内置层则原地替换（compaction 层同名 "SummarizationMiddleware" 即此
  机制，**其在 list 中的位置无关**，终栈位置由原生层决定）；未命中者按 list
  顺序落在核心栈之后。故本 registry 产出的 list 相对序 = 终栈相对序。
- **冻结面清单（改本注册表——增删槽/调序/改成员——必查同步）**：tests/
  test_middleware_stack.py（注册表契约）+ test_config_agents.py（config_agent
  实装形状）+ test_issue181_build_agent.py（主代理实装形状）+
  test_plugin_security.py（boundary/truncation 地板位置）。#346/#348 教训：
  扩展共享表未全面检索其全部冻结断言必漏更（docs/agent-mistakes.md 同类
  两条台账）。
"""
from __future__ import annotations

import threading
from typing import Any, Callable, NamedTuple

from langchain.agents.middleware import TodoListMiddleware

from src.execute_workdir import ExecuteWorkdirMiddleware
from src.resilience import (
    NoProgressGuardMiddleware,
    StagnationGuardMiddleware,
    ToolErrorBoundaryMiddleware,
)
from src.sanitize_history import SanitizeHistoryMiddleware
from src.system_head import SystemHeadMiddleware
from src.truncation_guard import TruncationGuardMiddleware
from src.worktrees import WorktreeIsolationMiddleware

# 便携版剥离 JS 代码解释器时 ImportError（与旧 agent.py 同款回落纪律）；
# None = 可选依赖缺失，registry 跳过该槽（条件 inclusion）。
try:
    from langchain_quickjs import (
        CodeInterpreterMiddleware as _CodeInterpreterMiddleware,
    )
except ImportError:  # pragma: no cover - 便携版打包路径
    _CodeInterpreterMiddleware = None

# 角色键（guards dict 同款惯用法：字符串键，缺键 = 跳过）。
ROLES = ("main", "researcher", "knowledge_keeper", "config_agent")

_ALL = frozenset(ROLES)
_MAIN = frozenset({"main"})
# 停滞/无进展守卫链：主代理 + researcher（keeper/config 无三级守卫链——成员冻结）。
_MAIN_RESEARCHER = frozenset({"main", "researcher"})
# vault_guard / inbox_snapshot：主代理（guards dict）+ knowledge_keeper（自建实例）。
_MAIN_KEEPER = frozenset({"main", "knowledge_keeper"})


class _Slot(NamedTuple):
    """一个规范槽位：prepared 键 + 角色成员 + 状态性来源 + 现造工厂 + 位置理由。"""

    key: str  # prepared dict 查找键（singleton/fresh 槽仅作单例缓存键/标签）
    roles: frozenset  # 含该槽的角色集合（成员表：per-role 不增删，只重排）
    source: str  # "singleton" | "fresh" | "prepared"
    factory: Callable[[], Any] | None  # registry 现造工厂（singleton 缓存 / fresh 每次）
    why: str  # 为什么在这（一行位置理由，ADR-0027 决策 5：无注释差异清零）


def _make_code_interpreter() -> Any | None:
    """CodeInterpreter 槽工厂：可选依赖缺失（None）→ 返回 None = 跳过该槽。"""
    if _CodeInterpreterMiddleware is None:
        return None
    return _CodeInterpreterMiddleware(subagents=True)


# ---------------------------------------------------------------------------
# 规范槽位序（外→内，权威参照 = 主代理栈；每槽一行「为什么在这」）
# ---------------------------------------------------------------------------
_SLOTS: tuple[_Slot, ...] = (
    _Slot(
        "boundary", _ALL, "singleton", ToolErrorBoundaryMiddleware,
        "异常兜底最外层：任何工具/内层中间件的异常都转成错误数据，不炸穿整轮（#181）",
    ),
    _Slot(
        "execute_workdir", _ALL, "singleton", ExecuteWorkdirMiddleware,
        "execute workdir 参数透传（ContextVar seam，#348）：deepagents ExecuteSchema 无此"
        "字段，中间件从原始 args 提取、工具执行前 set/后 reset；子代理也有 execute → _ALL；"
        "无状态单例",
    ),
    _Slot(
        "worktree_isolation", _ALL, "singleton", WorktreeIsolationMiddleware,
        "worktree 隔离（#377）：绑定子代理的文件工具路径规则 + execute 默认根切到 worktree；"
        "无绑定逐字 no-op（主代理零影响）；必须在 execute_workdir 之内层——无显式 workdir 时"
        "本槽 set 的 worktree 根后行生效、显式相对 workdir 的解析结果覆盖原始串；无状态单例",
    ),
    _Slot(
        "result_guard", _ALL, "prepared", None,
        "结果护栏放错误边界内层（第一个看到工具结果的层，先于停滞/无进展指纹器）（#144）",
    ),
    _Slot(
        "sanitize", _ALL, "singleton", SanitizeHistoryMiddleware,
        "400 自愈：每次模型调用前清洗历史里的畸形工具调用（invalid_tool_calls）及其引用 "
        "ToolMessage；主代理与子代理子图各自独立会话，故 per-role 全挂",
    ),
    _Slot(
        "code_interpreter", _MAIN, "fresh", _make_code_interpreter,
        "JS 代码解释器 / fan-out（eval 仅计算，不读系统环境）；仅主代理，可选依赖缺失跳过",
    ),
    _Slot(
        "todo_list", _MAIN, "fresh", TodoListMiddleware,
        "write_todos 计划工具（deepagents v0.7 起 task planning 为 opt-in，显式传入）；仅主代理",
    ),
    _Slot(
        "deny", _ALL, "prepared", None,
        "权限 deny 拦截：与 interrupt_on 共享同一 permission_state 引用，命中 deny 的工具"
        "执行前拦截；per-agent permissions 分支注入重建实例（config_agent 坍缩点）",
    ),
    _Slot(
        "plan_mode", _MAIN, "prepared", None,
        "Plan/Act 模式闸门（#08）：与 deny 共享同一 permission_state 引用，切换零重建",
    ),
    _Slot(
        "side_task_guard", _MAIN, "prepared", None,
        "side 会话只读守卫：side 线程 task/execute/动态工具拦截，读放行（per-thread 判定）",
    ),
    _Slot(
        "deprecated_guard", _MAIN, "prepared", None,
        "已删除 system-context skill 路径的访问阻止（guards dict）",
    ),
    _Slot(
        "system_context_enforcer", _MAIN, "prepared", None,
        "系统上下文纯日期 short-circuit；eval 时钟探测在工具层重定向（guards dict）",
    ),
    _Slot(
        "vault_guard", _MAIN_KEEPER, "prepared", None,
        "vault 写保护地板：拦截非可写区 write/edit/delete；keeper 用 "
        "actor=knowledge_keeper 实例（仅 /vault/Inbox/ 可写）",
    ),
    _Slot(
        "media_guard", _ALL, "prepared", None,
        "媒体守卫：文本-only 模型下把二进制媒体 block 降级占位文本，防网关 400"
        "（model_image_input=on 真多模态不挂 = prepared 缺键）",
    ),
    _Slot(
        "workspace_file_guard", _MAIN, "prepared", None,
        "profile workspace_only：文件工具 confined 到 profile workspace（ticket 05，可选）",
    ),
    _Slot(
        "compaction", _MAIN, "prepared", None,
        "keep-first 上下文压缩：与原生 SummarizationMiddleware 同名 → deepagents 原地替换"
        "（list 内位置无关，终栈位置由原生层决定）；默认配置/环境不可用 = 缺键跳过（#194）",
    ),
    _Slot(
        "step_budget", _MAIN, "prepared", None,
        "步数预算软着陆提醒（jarvis.json execution.max_steps；调用方读 config 构造，有状态 fresh）",
    ),
    _Slot(
        "stagnation", _MAIN_RESEARCHER, "fresh", StagnationGuardMiddleware,
        "停滞防御（近似成功循环第 4 次起软引导，不拦截），放 DoomLoop 之外；有状态实例每代理 fresh",
    ),
    _Slot(
        "no_progress", _MAIN_RESEARCHER, "fresh", NoProgressGuardMiddleware,
        "无进展守卫（结果级：第 10 次起软引导，不拦截）；有状态实例每代理 fresh",
    ),
    _Slot(
        "doom_loop", _MAIN, "prepared", None,
        "doom-loop 熔断（同名同参失败连击拦截），携 goal 回调 on_streak/on_block（#66）；"
        "有状态 fresh 由调用方构造；仅主代理",
    ),
    _Slot(
        "edit_feedback", _MAIN, "prepared", None,
        "编辑反馈（#357）：edit_file/write_file 成功结果尾附「[自动检查]」小节"
        "（ruff format/check 单文件管线）；放 truncation 之外——反馈行须经截断"
        "边界完整放行，放 doom-loop 之内——被拦截结果不经本层；"
        "execution.edit_feedback=false = 缺键跳过",
    ),
    _Slot(
        "truncation", _ALL, "singleton", TruncationGuardMiddleware,
        "截断占位符护栏：最终工具执行边界，DoomLoop/NoProgress 之后（#193）",
    ),
    _Slot(
        "jarvis_skills", _MAIN, "prepared", None,
        "manual-only skill 不进模型上下文（backend+sources+flagged 站点接线注入）；仅主代理（ADR-0007）",
    ),
    _Slot(
        "inbox_snapshot", _MAIN_KEEPER, "prepared", None,
        "Inbox 写边界快照：主代理经 guards dict（vault 配置时），keeper 自建 "
        "project_root+vault_path 实例；无 vault = 缺键跳过",
    ),
    _Slot(
        "message_queue_jump_in", _MAIN, "prepared", None,
        "插队消息缓存：before_model 整批注入当前 thread 排队消息（tui-ux14）；"
        "子代理无 queue 概念，仅主代理且 jump_in_registry 非 None 时挂",
    ),
    _Slot(
        "nested_instructions", _MAIN, "prepared", None,
        "嵌套指令按需注入（#359）：wrap_tool_call 观察文件工具实际执行成功 → "
        "before_model 注入该目录链 AGENTS.md（SystemMessage+来源标记，SystemHead "
        "最内合并进唯一 system 头）；仅主代理（子代理无 SystemHead）；"
        "instructions.nested=false = 缺键跳过",
    ),
    _Slot(
        "system_head", _MAIN, "fresh", SystemHeadMiddleware,
        "400 自愈（双 System 硬规则）殿后最内层：散落 SystemMessage（side 边界/compact 摘要）"
        "模型调用时合并进唯一 system 头，不写历史（#181）",
    ),
)

# ---------------------------------------------------------------------------
# 状态性单源：无状态类全进程单例（懒构造 + 锁，双检省略——构造极轻、调用低频）
# ---------------------------------------------------------------------------
_SINGLETON_LOCK = threading.Lock()
_SINGLETONS: dict[str, Any] = {}


def _get_singleton(key: str, factory: Callable[[], Any]) -> Any:
    """全进程单例：同一进程内多次 build 取到同一实例（无状态类，共享安全）。"""
    with _SINGLETON_LOCK:
        if key not in _SINGLETONS:
            _SINGLETONS[key] = factory()
        return _SINGLETONS[key]


def build_middleware_stack(role: str, prepared: dict, exclude: frozenset = frozenset()) -> list:
    """按角色规范序装配中间件有序列表（外→内）。

    role ∈ ROLES；prepared = 已构造实例的 dict（guards 惯用法扩展）：
    - prepared 槽按键取实例，**缺键或 None 值 = 该槽跳过**（条件 inclusion）；
    - singleton 槽返回全进程单例；fresh 槽 registry 每次现造新实例；
    - 任何来源解析出 None（可选依赖缺失等）同样跳过该槽。
    - `exclude`：显式排除的槽 key 集合（#346 coding 模式剔 code_interpreter
      = eval 工具面不进 coding 栈）；缺省空集 = 助手模式栈逐槽不变。

    返回 list 直接传 `create_deep_agent(middleware=...)` / SubAgent spec 的
    `middleware` 键：deepagents 按 list 顺序 merge（同名原地替换，见模块
    docstring），list 相对序 = 终栈相对序。
    """
    if role not in ROLES:
        raise ValueError(f"未知角色: {role!r}（合法: {', '.join(ROLES)}）")
    stack: list = []
    for slot in _SLOTS:
        if role not in slot.roles:
            continue
        if slot.key in exclude:
            continue
        if slot.source == "prepared":
            inst = prepared.get(slot.key)
        elif slot.source == "singleton":
            inst = _get_singleton(slot.key, slot.factory)
        else:  # fresh
            inst = slot.factory()
        if inst is None:  # 缺键 / None 值 / 可选依赖缺失 = 该槽跳过
            continue
        stack.append(inst)
    return stack
