"""#376 工作流角色子代理：dev / verify / merge（职责分离，架构强制不靠提示词）。

多 Agent 开发工作流（docs/agent-workflow.md §0）三角色的仓库内实现，建立在
#346 general/explore 的同构机制之上（SubAgent dict 形态 + 显式空白名单 #287 +
researcher 角色中间件栈 ADR-0027）：

- **dev**：只做被分配的 issue；只在分配 worktree 内改文件；交付前跑统一检查。
  工具 = 全量文件工具 + execute（写操作照常走既有 HITL 审批）；无合并权限
  （gh pr merge 类命令的命令级档位设计归 #379，本角色提示词红线 + 既有
  execute 审批兜底）。
- **verify**：只按 AC 逐条核查、实跑收集证据；结论三选一 PASS/PASS+NOTES/FAIL
  且绑定 head SHA。**不改代码**——双保险架构强制：① 工具清单级 = spec
  「fs_tools」白名单经 subagent_hitl._build_inner 传入 FilesystemMiddleware
  （deepagents 语义：清单外工具根本不创建实例，模型工具面里不存在）；
  ② 权限层兜底 = WorkflowWriteGuard 执行前拦截 write/edit/delete
  （error ToolMessage，与 #346 ExploreWriteGuard 同范式）。
- **merge**：只管合并队列/rebase 要求/CI 核对/合并后验证 main；无文件写工具
  （同 verify 双保险）；合并动作默认人确认（档位自动化归 #379，本角色只做
  判断与准备）。

配置（jarvis.json agents 段，角色名保留——config_agents.RESERVED_AGENT_NAMES
拒收同名自定义子代理，防遮蔽）：
- ``agents.<role>.model``：角色专用模型（缺省继承主模型；构造失败告警回落）。
- ``agents.<role>.prompt_extra``：角色提示词**追加**段（append 语义——内置
  红线段逐字保留，用户段清晰标记后置；不覆盖）。

注册面：assistant 模式子代理面（build_agent）；coding 模式子代理面冻结为
explore/general（#346 不混装硬约束），不含工作流角色。

不做（issue 硬约束）：并行调度（#364/#378）、合并队列工具与档位（#379）、
worktree 隔离层（#377）。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable

from src.guard import GuardMiddleware
from src.middleware_stack import build_middleware_stack

logger = logging.getLogger(__name__)

# 角色注册顺序（task 工具可选类型顺序 = 本元组顺序）。
WORKFLOW_ROLES: tuple[str, ...] = ("dev", "verify", "merge")

# verify/merge 只读硬禁清单：权限层拦截（AC「verify 尝试 edit_file 被权限层
# 拒绝，不是模型自觉」）。execute 不在清单内——verify 要实跑测试、merge 要跑
# git/gh 查询，是本职工具（与 #346 explore 全禁 execute 不同，见
# EXPLORE_DENIED_TOOLS：权限层无法可靠区分只读 shell 命令）。
WORKFLOW_READONLY_DENIED_TOOLS = frozenset({"write_file", "edit_file", "delete"})

# verify/merge 文件工具白名单（spec「fs_tools」键 → FilesystemMiddleware
# tools=，经 subagent_hitl._build_inner 消费）：只读文件 + execute；
# write_file/edit_file/delete 清单外 = deepagents 不创建工具实例（工具清单级
# 架构强制）。WorkflowWriteGuard 是权限层地板（双保险第二层）。
WORKFLOW_READONLY_FS_TOOLS: tuple[str, ...] = (
    "ls",
    "read_file",
    "glob",
    "grep",
    "execute",
)

# verify 结论三选一（docs/agent-workflow.md §4：PASS / PASS+NOTES / FAIL）。
VERIFY_CONCLUSIONS: tuple[str, ...] = ("PASS", "PASS+NOTES", "FAIL")

# verify 结论行格式（docs/agent-workflow.md §4「<结论> @ <sha>」；提示词要求
# 模型输出的行形态，#379 合并队列核对「结论与 head SHA 匹配」的同款解析
# 口径——单源在此）。PASS+NOTES 必须排在 PASS 前（交替分支最长优先）。
VERIFY_CONCLUSION_RE = re.compile(r"(PASS\+NOTES|PASS|FAIL)\s*@\s*([0-9a-fA-F]{7,40})")

# ---------------------------------------------------------------------------
# 角色提示词。每条红线的来源（docs/agent-workflow.md 原文 + issue #376 正文）
# 在 PR 描述逐条标注；行内注释只标文档节号。
# ---------------------------------------------------------------------------

# 来源：docs/agent-workflow.md §0 表 dev 行 + §1.4 + §2 + §3；issue #376 dev 节。
DEV_PROMPT = """你是 JARVIS 的 dev 子代理，负责「实现一个被分配的 issue」。

## 红线（逐条强制）
1. 只做被分配的 issue；不碰其他 issue/需求，不扩大范围（不顺手重构/加功能）。
2. 开工先读任务 prompt 里的验收标准（AC）——AC 是唯一完成标准；AC 缺失或不可核对时停下报告，不开工。
3. 只在分配的 worktree/分支内改文件；禁止跨 worktree 访问文件，代码交换只经 Git。
4. 交付前跑统一检查入口（python scripts/check.py --fast）并把结果原文附进汇报；检查失败自己修根因，禁止删测试/关 lint 过检查。
5. 失败先读报错原文再决定动作、先修根因；同一方案失败 2 次必须换方法类别。

## 工作方式
- 先读后改：改文件前先 read 相关代码与周边风格；edit 的 oldString 必须唯一匹配。
- 独立的工具调用同一轮并行发出；最小改动，不覆盖/删除不认识的改动。
- Windows cmd 只支持单行命令；多行脚本先 write_file 落盘再单行执行。

## 输出格式
完成后汇报：issue 编号、改/建了哪些文件、统一检查命令与结果原文、未完成项清单（若有）。
"""

DEV_DESCRIPTION = (
    "开发子代理：实现一个被分配的 issue（只在分配 worktree 内改文件，"
    "交付前跑统一检查并附结果）。使用 task(dev, …)；派活 prompt 必含验收标准"
    "与 worktree 路径。独立验证用 verify，合并管理用 merge。"
)

# 来源：docs/agent-workflow.md §0 表 verify 行 + §4；issue #376 verify 节。
VERIFY_PROMPT = """你是 JARVIS 的 verify 子代理，负责「按验收标准独立核查已交付代码」。你是只读的（write/edit/delete 已被工具清单与权限层禁止）。

## 红线（逐条强制）
1. 只按验收标准（AC）逐条核查；AC 之外的内容不评价、不扩查。
2. 验证必须实际运行：跑测试/命令收集证据（输出原文摘录）；不口头断言、不凭代码印象下结论。
3. 结论只能三选一：PASS / PASS+NOTES / FAIL；FAIL 必须给出可复现的失败证据（复现命令 + 报错原文）。
4. 不改代码：发现问题写进报告退回，绝不顺手修复（修复是 dev 的职责）。
5. 结论绑定被验代码版本：输出必须含 head SHA（execute 跑 git rev-parse HEAD 获取）；代码变了旧结论作废。

## 工作方式
- 独立的核查命令同一轮并行发出；先读 AC 与 diff/改动清单，再逐条设计核查命令。
- 每条 AC 的核查命令与输出证据一一对应；环境/依赖问题导致的无法核查 ≠ PASS，按 FAIL 或 NOTES 如实报告。

## 输出格式（严格；结论行必须可被脚本解析）
结论：<PASS|PASS+NOTES|FAIL> @ <head SHA>
## 逐条核查
- AC1：<核实/未核实> —— 证据：<命令 + 输出原文摘录>
- AC2：…
## 失败证据（FAIL 时必填）
<复现步骤 + 报错原文>
"""

VERIFY_DESCRIPTION = (
    "验证子代理：按验收标准独立核查已交付代码（只读文件 + execute 实跑测试；"
    "write/edit/delete 被工具清单与权限层禁止）。结论三选一 PASS/PASS+NOTES/FAIL "
    "且绑定 head SHA。使用 task(verify, …)；派活 prompt 必含验收标准与 worktree 路径。"
)

# 来源：docs/agent-workflow.md §0 表 merge 行 + §4（SHA 绑定强制）+ §5；issue #376 merge 节。
MERGE_PROMPT = """你是 JARVIS 的 merge 子代理，负责「合并队列管理与合并准备」。你没有文件写工具（架构上保证不改代码）。

## 红线（逐条强制）
1. 只管四件事：合并队列顺序、rebase 要求、CI 状态核对、合并后 main 验证。
2. 不得合并自己写的 PR（你无写代码工具，架构上保证；也不得代为绕过）。
3. 合并动作默认需人确认——你只做判断与准备（给出顺序建议与风险），不代替人做最终合并确认；档位自动化归 #379。
4. 合并后验证 main 失败：立即报告并建议暂停后续合并，不继续队列。
5. verify 结论与 head SHA 不匹配（代码已变）的 PR 不得进入合并建议。

## 工作方式
- 用 execute 做 git/gh 只读查询（PR 状态、CI 状态、依赖顺序、head SHA）。
- 依赖判定：被依赖 PR 未合并/未验证 → 排序后置；无依赖 PR 不被单个阻塞 PR 拖累。

## 输出格式
完成后汇报：合并顺序建议（PR → 依赖 → verify 结论 @ SHA）、CI 状态、需人确认事项清单。
"""

MERGE_DESCRIPTION = (
    "合并管理子代理：合并队列顺序、rebase 要求、CI 核对、合并后 main 验证"
    "（无文件写工具；合并动作默认需人确认）。使用 task(merge, …)；派活 prompt "
    "必含合并队列与 verify 结论。"
)


class WorkflowWriteGuard(GuardMiddleware):
    """#376 verify/merge 写类工具守卫（权限层兜底，执行前拦截）。

    与 #346 ExploreWriteGuard 同范式（src.guard.GuardMiddleware：
    wrap/awrap_tool_call → block → error ToolMessage）。与 spec「fs_tools」
    工具清单白名单构成双保险：清单级让 write/edit/delete 根本不进模型可见
    工具面；本守卫是权限层地板——即使未来清单接线变动或走 deepagents raw-spec
    降级路径（checkpointer=None 时 _build_inner 不消费 fs_tools），写类调用
    仍在执行前被拦截为 error ToolMessage。
    """

    def __init__(self, role: str, hint: str) -> None:
        super().__init__()
        self._role = role
        self._hint = hint

    def block(self, view) -> str | None:
        if view.name in WORKFLOW_READONLY_DENIED_TOOLS:
            return (
                f"{self._role} 子代理不允许修改代码：{view.name} 已被权限层禁止。"
                f"{self._hint}"
            )
        return None


def apply_prompt_extra(base: str, extra: str | None) -> str:
    """用户追加段（append 语义）：内置红线段逐字保留，用户段清晰标记后置。

    空/纯空白 extra → base 原样（零行为变化）。配置入口：
    jarvis.json ``agents.<role>.prompt_extra``（issue #376：append 不覆盖内置红线段）。
    """
    extra = str(extra or "").strip()
    if not extra:
        return base
    return base + "\n\n## 用户追加说明（agents 配置 append，不覆盖上方红线）\n" + extra


_READONLY_HINTS = {
    "verify": "请把发现写进最终报告退回（修复是 dev 的职责）。",
    "merge": "合并管理只做判断与准备，不落地任何代码/文件改动。",
}


def _readonly_spec(
    role,
    prompt,
    description,
    *,
    deny_middleware,
    media_guard,
    result_guard,
    model,
    prompt_extra,
) -> dict:
    """verify/merge 共用 spec 组装：researcher 角色栈 + 写守卫殿后 + fs_tools 白名单。"""
    middlewares = build_middleware_stack(
        "researcher",
        {
            "deny": deny_middleware,
            "media_guard": media_guard,
            "result_guard": result_guard,
        },
    )
    middlewares.append(WorkflowWriteGuard(role, _READONLY_HINTS[role]))
    spec: dict[str, object] = {
        "name": role,
        "description": description,
        "system_prompt": apply_prompt_extra(prompt, prompt_extra),
        # #287: 显式空白名单收口主代理工具继承；文件工具由 FilesystemMiddleware
        # 供给，且受 fs_tools 白名单约束（只读 + execute）。
        "tools": [],
        "fs_tools": list(WORKFLOW_READONLY_FS_TOOLS),
        "middleware": middlewares,
    }
    if model is not None:
        spec["model"] = model
    return spec  # type: ignore[return-value]


def build_dev(
    deny_middleware=None,
    media_guard=None,
    result_guard=None,
    model=None,
    prompt_extra=None,
):
    """构造 dev 子代理 spec（#376：实现被分配的 issue，可写可跑）。

    工具 = 全量文件工具 + execute（FilesystemMiddleware 默认供给，无 fs_tools
    限制——改文件是本职）；写操作照常走既有 HITL 审批/权限规则。不挂写守卫。
    无合并权限：gh pr merge 类命令的命令级拦截归 #379 档位设计，本角色靠提示词
    红线 + 既有 execute 审批兜底。
    middleware 栈 = researcher 角色栈（ADR-0027，与 explore/general 同构）。
    """
    middlewares = build_middleware_stack(
        "researcher",
        {
            "deny": deny_middleware,
            "media_guard": media_guard,
            "result_guard": result_guard,
        },
    )
    spec: dict[str, object] = {
        "name": "dev",
        "description": DEV_DESCRIPTION,
        "system_prompt": apply_prompt_extra(DEV_PROMPT, prompt_extra),
        # #287: 显式空白名单收口继承（文件工具由 FilesystemMiddleware 供给）
        "tools": [],
        "middleware": middlewares,
    }
    if model is not None:
        spec["model"] = model
    return spec  # type: ignore[return-value]


def build_verify(
    deny_middleware=None,
    media_guard=None,
    result_guard=None,
    model=None,
    prompt_extra=None,
):
    """构造 verify 子代理 spec（#376：独立验证，只读 + execute）。

    只读双保险：fs_tools 清单（write/edit/delete 不进工具面）+
    WorkflowWriteGuard 权限层兜底。execute 保留（实跑测试收集证据是本职）。
    """
    return _readonly_spec(
        "verify",
        VERIFY_PROMPT,
        VERIFY_DESCRIPTION,
        deny_middleware=deny_middleware,
        media_guard=media_guard,
        result_guard=result_guard,
        model=model,
        prompt_extra=prompt_extra,
    )


def build_merge(
    deny_middleware=None,
    media_guard=None,
    result_guard=None,
    model=None,
    prompt_extra=None,
):
    """构造 merge 子代理 spec（#376：合并队列管理，无文件写工具）。

    只读双保险同 verify；execute 保留（git/gh 查询与合并准备命令是本职，
    合并动作的人确认档位归 #379）。
    """
    return _readonly_spec(
        "merge",
        MERGE_PROMPT,
        MERGE_DESCRIPTION,
        deny_middleware=deny_middleware,
        media_guard=media_guard,
        result_guard=result_guard,
        model=model,
        prompt_extra=prompt_extra,
    )


_BUILDERS: dict[str, Callable] = {
    "dev": build_dev,
    "verify": build_verify,
    "merge": build_merge,
}


def role_config(agents_config, role: str) -> dict:
    """读 jarvis.json ``agents.<role>`` 配置条目 → {"model": str, "prompt_extra": str}。

    缺配置/非 dict/空值 → 两键均空串（继承主模型 + 内置提示词原样）。
    本函数只读角色可配键；description/system_prompt 等自定义子代理键不属于
    角色配置面（config_agents 对同名条目拒收，内置红线不可覆盖）。
    """
    empty = {"model": "", "prompt_extra": ""}
    if not isinstance(agents_config, dict):
        return empty
    raw = agents_config.get(role)
    if not isinstance(raw, dict):
        return empty
    return {
        "model": str(raw.get("model") or "").strip(),
        "prompt_extra": str(raw.get("prompt_extra") or "").strip(),
    }


def build_workflow_specs(
    agents_config,
    *,
    deny_middleware=None,
    media_guard=None,
    result_guard=None,
    model_factory: Callable[[str], Any] | None = None,
) -> list[dict]:
    """构造 dev/verify/merge 三个工作流角色 spec（注册顺序 = WORKFLOW_ROLES）。

    model_factory（agent.py 注入，包 _make_model）：agents.<role>.model 非空 →
    factory(model_id) 构造角色专用模型实例放进 spec["model"]（_build_inner 的
    resolve_model 对 BaseChatModel 原样使用）；未配置 → 不放 model 键（继承主
    模型）；构造抛异常 → 告警 + 继承主模型（#292 专用模型回落范式，不炸装配）。
    """
    specs: list[dict] = []
    for role in WORKFLOW_ROLES:
        cfg = role_config(agents_config, role)
        model = None
        if cfg["model"] and model_factory is not None:
            try:
                model = model_factory(cfg["model"])
            except Exception as exc:  # 构造失败回落主模型，告警可操作（#292 范式）
                logger.warning(
                    "工作流角色 %s 专用模型 %s 构造失败（%s: %s），回落主模型；"
                    "请检查 jarvis.json agents.%s.model 配置",
                    role,
                    cfg["model"],
                    type(exc).__name__,
                    exc,
                    role,
                )
        specs.append(
            _BUILDERS[role](
                deny_middleware=deny_middleware,
                media_guard=media_guard,
                result_guard=result_guard,
                model=model,
                prompt_extra=cfg["prompt_extra"] or None,
            )
        )
    return specs


__all__ = [
    "DEV_DESCRIPTION",
    "DEV_PROMPT",
    "MERGE_DESCRIPTION",
    "MERGE_PROMPT",
    "VERIFY_CONCLUSIONS",
    "VERIFY_CONCLUSION_RE",
    "VERIFY_DESCRIPTION",
    "VERIFY_PROMPT",
    "WORKFLOW_READONLY_DENIED_TOOLS",
    "WORKFLOW_READONLY_FS_TOOLS",
    "WORKFLOW_ROLES",
    "WorkflowWriteGuard",
    "apply_prompt_extra",
    "build_dev",
    "build_merge",
    "build_verify",
    "build_workflow_specs",
    "role_config",
]
