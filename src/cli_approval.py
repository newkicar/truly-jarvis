"""CLI 终端审批 UI（#302 D1：从 src/streaming.py 外移，逻辑零改动）。

职责：CLI/TUI-无头路径的「问人」交互——print/input 审批头、y/n/e/a/q 选择、
always-approve 前缀读取、参数编辑、非交互 stdin 安全拒绝（#199），以及
cli_handle_interrupts 统一入口（合并 main.py 原三份审批闭包的公共体）。

依赖方向（#302 D1-6，单向）：
- 本模块 **可以** import streaming 的决策组装（collect_interrupt_decisions 等，
  三前端共享的「组装」层留在 streaming）；
- **streaming 不得 import 本模块**（streaming 是 CLI/TUI/GUI 共用内核，
  不得依赖 CLI 专属 UI）。

不搬的（留 streaming，三前端共享）：collect_interrupt_decisions 及决策组装
helpers、format_agent_error（共用展示层）。
"""
from __future__ import annotations

import sys
from collections.abc import Callable

from src import commands, streaming


def is_noninteractive_stdin() -> bool:
    """stdin 是否非交互通道（管道/重定向/已关闭输入）。

    正常终端 isatty()=True（交互，守卫不触发）；管道任务/pytest 等非 tty
    上下文 isatty()=False；stdin 状态异常（detached 等）isatty() 可能抛
    ValueError/OSError，同样按非交互处理。
    """
    try:
        return not sys.stdin.isatty()
    except (ValueError, OSError):
        return True


_noninteractive_hint_shown = False


def reset_noninteractive_hint() -> None:
    """测试钩子：清除进程级一次性「审批不可用」提示标志。"""
    global _noninteractive_hint_shown
    _noninteractive_hint_shown = False


def note_noninteractive_approvals() -> None:
    """进程级一次性提示：非交互环境审批不可用，gated 操作全部安全拒绝（并给指引）。"""
    global _noninteractive_hint_shown
    if _noninteractive_hint_shown:
        return
    _noninteractive_hint_shown = True
    print(
        "    [非交互 stdin] 审批不可用，本次及后续 gated 操作将全部安全拒绝（不放行）。"
        "需交互审批请在终端运行，或使用 /yolo on 免审批。"
    )
def _cli_source_line(req: dict | None) -> str | None:
    """#378: 子代理来源标记行（名称 + 任务描述 + worktree 绑定）；无请求方 → None。

    提取为纯函数：_cli_prompt_header 复杂度控制（C901 门禁）+ 可单测。
    """
    if not req:
        return None
    name = str(req.get("subagent_name") or "子代理")
    desc = str(req.get("task_desc") or "")
    wt = str(req.get("worktree") or "")
    line = f"    [来源] 子代理 {name}"
    if desc:
        line += f"（{desc}）"
    if wt:
        line += f" @ {wt}"
    return line


def _cli_prompt_header(
    inv: commands.ToolInvocation,
    *,
    input_fn,
    vault_path,
    workspace_root,
    review_note: str | None,
    queue_pos: int = 0,
    queue_total: int = 0,
) -> dict | None:
    """打印 [审批] 头 + 预览/参数；非交互 stdin 直接返回安全拒绝，否则返回 None。

    #378: queue_pos/queue_total > 0 时打印「审批请求 k/N」队列位置行；
    子代理审批（requester 非空）打印来源行（名称 + 任务 + worktree）。
    """
    from src.tui_format import permission_preview

    print(f"\n  [审批] {inv.name}")
    # #378: 队列位置标记（并发审批排队呈现；无队列上下文不显示）
    if queue_total >= 1:
        print(f"    [审批请求 {queue_pos}/{queue_total}]")
    # #378: 来源标记——子代理审批显示请求方（名称 + 任务描述 + worktree 绑定）
    src_line = _cli_source_line(getattr(inv, "requester", None))
    if src_line:
        print(src_line)
    # #20: proxy-review 回落注记（裁决 ask 时说明为何未自动放行）
    if review_note:
        print(f"    [proxy-review] {review_note}")
    #347: 守卫询问注记（doom「已同参连发 N 次」；note 自带 [守卫] 前缀标签）
    if getattr(inv, "note", None):
        print(f"    {inv.note}")
    preview = permission_preview(inv, vault_path=vault_path, workspace_root=workspace_root)
    if preview:
        print(preview)
    elif inv.args:
        for k, v in inv.args.items():
            print(f"    {k}: {str(v)[:120]}")
    if input_fn is None and is_noninteractive_stdin():
        # #199: 非交互 stdin —— 审批不可用。不消费任何管道文本（后续输入不误作
        # 审批决定，"y"/"/exit" 一律不读），直接安全拒绝（不放行、不悬挂、不抛异常）。
        note_noninteractive_approvals()
        print("    [安全拒绝] 审批不可用（非交互 stdin），本操作未放行。")
        return {"decision": "reject"}
    return None


def _cli_read_execute_prefix(_read, inv, default: str):
    """execute 的 always-approve 前缀读取；EOF 返回 None（安全拒绝），否则返回前缀字符串。"""
    p = _read(f"    将写回 '{default} *': allow，命令前缀（回车=默认；输入「全」= 整工具） > ")
    if p is None:
        # #199: 前缀读 EOF —— 不持久化前缀，安全拒绝（不放行）。
        print("    [安全拒绝] stdin 已结束，无法持久化前缀，本操作未放行。")
        return None
    p = p.strip()
    if not p:
        return default
    if p == "全":
        return "*"
    return p


def _cli_read_pattern(_read, inv, suggested: str, tool: str) -> str | None:
    """#362 始终允许的模式读取：预填系统建议，回车=采纳建议；EOF → None（安全拒绝）。

    校验（validate_pattern_edit）失败则重新询问；输入「全」= 整工具放行（旧逃生门）。
    """
    from src.approval_patterns import validate_pattern_edit
    from src.tool_call import arg_value

    original = (
        arg_value(inv.args or {}, "command", "cmd")
        if tool == "execute"
        else arg_value(inv.args or {}, "file_path", "path", "pattern", "command")
    )
    while True:
        p = _read(f"    将写回 jarvis.json: \"{suggested}\": allow，模式（回车=采纳；输入「全」= 整工具） > ")
        if p is None:
            # #199: 模式读 EOF —— 不持久化，安全拒绝（不放行）。
            print("    [安全拒绝] stdin 已结束，无法持久化模式，本操作未放行。")
            return None
        p = p.strip()
        if not p:
            p = suggested
        if p == "全":
            return "*"
        if validate_pattern_edit(tool, p, str(original or "")):
            return p
        print("    模式必须覆盖本次调用（只能改窄，不能改宽）；请重新输入。")


def _cli_pattern_decision(inv, _read) -> dict | None:
    """#362 模式流：有建议 → 读模式并组装决策（EOF=安全拒绝 / 「全」=整工具 /
    其他=pattern）；无建议 → None（调用方回落旧前缀/整工具流）。"""
    from src.approval_patterns import suggest_pattern

    suggested = suggest_pattern(inv.name, inv.args, project_root=_cli_project_root())
    if not suggested:
        return None
    pat = _cli_read_pattern(_read, inv, suggested, inv.name)
    if pat is None:
        return {"decision": "reject"}
    if pat == "*":
        return {"decision": "always_approve", "prefix": "*"}
    return {"decision": "always_approve", "pattern": pat}


def _cli_always_approve(inv, permission_state: dict | None, _read) -> dict:
    from src.approval_patterns import is_dangerous_command
    from src.permissions import GATED_TOOLS, extract_command_prefix
    from src.tool_call import command as _command

    if permission_state is None or inv.name not in GATED_TOOLS:
        print(f"    无法持久化 {inv.name} 的 always approve（非 gated tool 或未配置）")
        return {"decision": "always_approve"}
    # #362 合规边界：子代理审批（requester 非空）不学模式，走旧前缀/整工具流
    # （subagent_hitl 链路的决策形状与 #362 前逐字一致）。
    if not getattr(inv, "requester", None):
        # #362 打磨（裁定 4）：危险命令与 TUI/GUI 对齐（无建议档、按钮禁用）——
        # 拒绝存任何前缀/模式（回落旧前缀流回车=默认仍可存 "rm *" 的洞堵死），
        # 仅 [y] 本次放行 / [n] 拒绝可用；[a] 提示后重选（_CLI_RETRY 回主循环）。
        # 复用 suggest_pattern 同源判定（is_dangerous_command/DANGEROUS_COMMANDS），
        # 避免两套名单。子代理旧流（requester）不受影响（#362 前行为冻结）。
        if inv.name == "execute" and is_dangerous_command(_command(inv.args or {})):
            print("    危险命令不支持持久放行（仅 [y] 本次放行 / [n] 拒绝可用）")
            return _CLI_RETRY
        decided = _cli_pattern_decision(inv, _read)
        if decided is not None:
            return decided
    if inv.name == "execute":
        # 建议缺失（危险前缀/config 不可用）回落旧「命令前缀」流程
        # （「全」= 整工具逃生门在两个流程都保留）。
        default = extract_command_prefix(_command(inv.args or {}))
        p = _cli_read_execute_prefix(_read, inv, default)
        if p is None:
            return {"decision": "reject"}
        return {"decision": "always_approve", "prefix": p}
    # 文件工具：子代理 或 无建议（项目外/根路径/config 不可用）→ 整工具（旧行为）
    return {"decision": "always_approve"}


def _cli_project_root():
    """CLI 侧项目根（模式生成的越界判定基准）；读取失败 → None（fail-safe 不生成）。"""
    try:
        from src.config import load_config

        return load_config().project_root
    except Exception:
        return None


def _cli_edit_choice(inv, _read) -> dict:
    print("    编辑参数（留空使用原值）:")
    edited = dict(inv.args or {})
    for k in list(edited.keys()):
        new_v = _read(f"    {k} [原: {str(edited[k])[:60]}] > ")
        if new_v is None:
            # #199: 参数读 EOF —— 编辑中止，安全拒绝（原参数不执行、编辑丢弃）。
            print("    [安全拒绝] stdin 已结束，参数编辑中止，本操作未放行。")
            return {"decision": "reject"}
        new_v = new_v.strip()
        if new_v:
            edited[k] = new_v
    return {"decision": "edit", "edited": edited}


_CLI_RETRY = object()


def _cli_prompt_choice(choice: str, inv, permission_state: dict | None, _read, *, batch_ok: bool = False):
    if choice == "y":
        return {"decision": "approve"}
    if choice == "n":
        return {"decision": "reject"}
    if choice == "q":
        return None
    if choice == "b":
        # #378: 本批全部允许一次——仅 eligible 卡提供（batch_ok）；
        # 内核另有防御（非 eligible 的 approve_batch 按单次放行处理）
        if batch_ok:
            return {"decision": "approve_batch"}
        print("    当前审批不可批量允许（仅只读 execute 且本批 ≥2 张可入批）")
        return _CLI_RETRY
    if choice == "a":
        return _cli_always_approve(inv, permission_state, _read)
    if choice == "e":
        return _cli_edit_choice(inv, _read)
    print("    无效输入")
    return _CLI_RETRY


def cli_prompt_action(
    inv: commands.ToolInvocation,
    *,
    permission_state: dict | None,
    input_fn: Callable[[str], str] | None = None,
    on_always_approve: Callable[[str], None] | None = None,
    vault_path=None,
    workspace_root=None,
    review_note: str | None = None,
    queue_pos: int = 0,
    queue_total: int = 0,
    batch_n: int = 0,
) -> dict | None:
    """CLI 终端逐条审批，返回 modal 同构结果 dict。

    #378: queue_pos/queue_total/batch_n = 并发审批队列上下文（位置标记 +
    [b] 批量选项显隐；缺省 0 = 旧版选项行不变）。
    """
    read = input_fn or input

    def _read(prompt: str) -> str | None:
        """#199: 读一行输入；EOF（管道结束/输入耗尽）返回 None，由调用方安全收尾审批。"""
        try:
            return read(prompt)
        except EOFError:
            return None

    header = _cli_prompt_header(
        inv,
        input_fn=input_fn,
        vault_path=vault_path,
        workspace_root=workspace_root,
        review_note=review_note,
        queue_pos=queue_pos,
        queue_total=queue_total,
    )
    if header is not None:
        return header
    # #378: [b] 选项仅当本卡 eligible 且本批 ≥2 张 eligible 卡时出现
    batch_ok = False
    if batch_n >= 2:
        from src.approval_queue import is_batch_eligible

        batch_ok = is_batch_eligible(inv)
    choice_line = "    操作: [y]本次放行 [n]拒绝 [e]编辑参数 [a]始终允许(模式)"
    if batch_ok:
        choice_line += " [b]本批全部允许一次"
    choice_line += "(q 放弃本轮) > "
    while True:
        raw = _read(choice_line)
        if raw is None:
            # #199: stdin 已耗尽 —— 安全拒绝，不裸抛 EOFError 杀回合（goal 不误 blocked）。
            print("    [安全拒绝] stdin 已结束，审批不可用，本操作未放行。")
            return {"decision": "reject"}
        outcome = _cli_prompt_choice(
            raw.strip().lower(), inv, permission_state, _read, batch_ok=batch_ok
        )
        if outcome is not _CLI_RETRY:
            return outcome


def cli_handle_interrupts(
    interrupts,
    *,
    permission_state: dict | None = None,
    thread_id: str = "",
    on_always_approve: Callable[[str], None] | None = None,
    vault_path=None,
    workspace_root=None,
    note: str | None = None,
) -> dict | None:
    """CLI HITL 中断统一入口（#302 D1：合并 main.py 原三份审批闭包的公共体）。

    - proxy-review 注记（#20/#21：ask→说明；deny→一次性覆盖提示）：note 为
      None 时逐条经 proxy_review_note 自动计算（原三闭包同款）；显式给 str
      则原样透传（测试/特殊路径接缝）。
    - cli_prompt_action 与 collect_interrupt_decisions 的调用参数逐字保持
      （原 live 闭包全量传参；原 main.py 死代码闭包的缺省项即 None，等价）。
    - 决策**组装**留在 streaming.collect_interrupt_decisions（三前端共享，
      单向依赖：本模块 → streaming）。
    """

    # #378 并发审批队列：本轮队列统计（总卡数 + 可批量允许卡数）→ 逐卡透传
    # 位置标记与 [b] 选项显隐；seen 计数按弹卡序递增（collect 单线程串行调用）。
    from src.approval_queue import queue_stats

    stats = queue_stats(interrupts)
    seen = {"n": 0}

    def prompt_with_note(inv):
        # #20/#21: proxy-review 注记（ask→说明；deny→一次性覆盖提示）
        if note is None:
            from src.proxy_reviewer import proxy_review_note

            resolved_note, _ = proxy_review_note(
                permission_state, inv.name, thread_id, override_hint=True
            )
        else:
            resolved_note = note
        seen["n"] += 1
        return cli_prompt_action(
            inv,
            permission_state=permission_state,
            on_always_approve=on_always_approve,
            vault_path=vault_path,
            workspace_root=workspace_root,
            review_note=resolved_note,
            queue_pos=seen["n"],
            queue_total=stats["total"],
            batch_n=stats["batch"],
        )

    return streaming.collect_interrupt_decisions(
        interrupts,
        prompt_with_note,
        permission_state=permission_state,
        thread_id=thread_id,
        on_always_approve=on_always_approve,
    )