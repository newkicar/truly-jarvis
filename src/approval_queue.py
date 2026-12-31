"""#378 并发审批队列——批量允许资格判定 + 审批超时配置解析（纯函数，三前端共享）。

批量允许（「本批全部允许一次」）的资格边界（issue #378 红线）：
- 仅 execute 工具且命令为只读低风险（exec_tiers T0 内置只读 或 permissions 只读
  启发式表命中）；
- 写/删/编辑/合并/推送类一律不入批（非 execute 工具直接不合格）；
- 复用既有分类器，不新造权限面、不默认放宽任何规则。

超时（AC3）：``permissions.approval_timeout_seconds``（jarvis.json，缺省 600s）；
显式 ≤0 = 禁用超时；坏值回落缺省（fail-safe 不永挂也不误判）。
"""
from __future__ import annotations

DEFAULT_APPROVAL_TIMEOUT_SECONDS = 600.0


def is_batch_eligible(inv) -> bool:
    """审批请求是否可入「本批全部允许」（同类低风险只读 execute）。

    inv 为 commands.ToolInvocation（鸭子类型：name/args）。任何异常 → False
    （fail-closed：不确定即不可批量）。
    """
    try:
        if getattr(inv, "name", None) != "execute":
            return False
        args = getattr(inv, "args", None) or {}
        cmd = args.get("command", args.get("cmd", ""))
        if not isinstance(cmd, str) or not cmd.strip():
            return False
        from src import exec_tiers
        from src.permissions import heuristic_safe

        if heuristic_safe(cmd):
            return True
        tier, _evidence = exec_tiers.classify_execution(cmd)
        return tier == exec_tiers.TIER_T0
    except Exception:  # noqa: BLE001 — 分类器故障不得阻断审批（退回逐卡）
        return False


def approval_timeout_seconds(permissions: dict | None) -> float:
    """permissions 段的审批超时秒数。

    缺省/坏值 → 600.0；显式 ≤0 → 0.0（禁用超时，调用方以 0/None 判「不超时」）。
    """
    raw = (permissions or {}).get("approval_timeout_seconds", DEFAULT_APPROVAL_TIMEOUT_SECONDS)
    if isinstance(raw, bool):  # bool 是 int 子类——显式排除
        return DEFAULT_APPROVAL_TIMEOUT_SECONDS
    if isinstance(raw, (int, float)):
        return float(raw) if raw > 0 else 0.0
    return DEFAULT_APPROVAL_TIMEOUT_SECONDS


def queue_stats(interrupts) -> dict:
    """#378: 本轮审批队列统计——{"total": 总卡数, "batch": 可批量允许卡数}。

    前端（TUI/GUI/CLI）据此渲染「审批请求 k/N」位置标记与批量按钮显隐
    （batch ≥2 才显示「本批全部允许」；内核逐卡复核资格，此处仅展示层预估）。
    interrupts 为 stream 中断列表（鸭子类型：.value.action_requests）。
    """
    from src.commands import ToolInvocation

    total = 0
    batch = 0
    for intr in interrupts or []:
        value = getattr(intr, "value", None) or {}
        for action in value.get("action_requests", []):
            total += 1
            try:
                if is_batch_eligible(ToolInvocation.from_action(action)):
                    batch += 1
            except Exception:  # noqa: BLE001 — 单卡分类故障不影响其余计数
                pass
    return {"total": total, "batch": batch}