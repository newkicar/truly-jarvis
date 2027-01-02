#!/usr/bin/env python3
r"""装配面模块 → 受影响测试检索（错误台账：#357 首次 / #364 第二次与第三次，「装配面变更→消费测试检索遗漏」族）。

装配面模块（主代理装配 / 流式内核 / 命令内核 / GUI presenter / 重建上下文）的
消费测试面广，改动时本地定向门禁往往未覆盖、CI 全量才兜底拦下。本脚本内置
manifest（src 装配面模块 + scripts/ 检查工具）：给定改动文件，
输出必须运行的消费测试文件清单。

用法：
    python scripts/check_surface.py src/agent.py [更多文件...]   # 列出消费测试
    python scripts/check_surface.py --run src/agent.py           # 列出 + pytest 执行
    python scripts/check_surface.py                              # 无参：扫描未提交改动（git diff HEAD）

grep 兜底（manifest 可能漂移时检索新消费者，发现后回填 SURFACE_MANIFEST）：
    grep -rln "_build_main_tools\|RebuildContext\|create_deep_agent\|GuiPresenter\|switch_mode" tests/

scripts/ 检查工具钉测检索（#364 第三轮教训：检查工具自身也在检索面内，
发现后回填 SURFACE_MANIFEST）：
    grep -rln "planned_checks\|lint_gate\|check_surface\|check_pr" tests/

check.py --fast 已挂 surface-reminder（无参模式 = 仅提醒不阻断）；
RULES.md 登记见 `agent-assembly-surface-search`。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 装配面模块 → 消费测试。种子 = #364 遗漏的 5 个消费者：
# test_issue194_compaction_single_layer / test_workspace_controller / test_coding_mode /
# test_agent_profile_runtime / test_question_tool；其余为既有冻结集面。
SURFACE_MANIFEST: dict[str, tuple[str, ...]] = {
    # 主代理装配面（build_agent / _build_main_tools / _apply_profile_tool_filter /
    # file_tools / MCP / goal / question / 子代理包装 / #364 task 扩展与捕获）
    "src/agent.py": (
        "tests/test_agent.py",
        "tests/test_agent_profile_runtime.py",
        "tests/test_coding_mode.py",
        "tests/test_question_tool.py",
        "tests/test_issue194_compaction_single_layer.py",
        "tests/test_file_tools.py",
        "tests/test_subagents.py",
        "tests/test_subagent_hitl.py",
        "tests/test_middleware_stack.py",
        "tests/test_background_subagent.py",
        "tests/test_edit_feedback.py",
        "tests/test_context_memory_index.py",
        "tests/test_evals.py",
    ),
    # 流式内核（stream_events / consume_stream_events / interrupt 收集 / 错误格式化）
    "src/streaming.py": (
        "tests/test_streaming.py",
        "tests/test_hitl.py",
        "tests/test_tui.py",
        "tests/test_tui_turn.py",
        "tests/test_gui_presenter.py",
    ),
    # 命令内核（CLI+TUI+GUI 共享 dispatch_command）
    "src/commands.py": (
        "tests/test_commands.py",
        "tests/test_coding_mode.py",
        "tests/test_slash_completion.py",
        "tests/test_undo.py",
        "tests/test_side.py",
        "tests/test_issue_428_scoped_keep_cache.py",
    ),
    # GUI 装配面（GuiPresenter / GuiRuntime / build_runtime / _wire_bg_registry）
    "src/gui/runtime.py": (
        "tests/test_workspace_controller.py",
        "tests/test_gui_assembly.py",
        "tests/test_gui_presenter.py",
    ),
    # 重建上下文（RebuildContext 字段 / 模式切换）
    "src/mode_switch.py": (
        "tests/test_coding_mode.py",
        "tests/test_side.py",
    ),
    "src/model_switch.py": (
        "tests/test_model_switch.py",
        "tests/test_coding_mode.py",
    ),
    # 检查工具自身（scripts/）→ 钉测（#364 第三轮教训：刚建的检查工具成了检索盲区
    # ——check.py 插 surface-reminder 步骤时漏了 test_check_script.py 契约断言）。
    # scripts/check_surface.py / scripts/check_pr.py 暂无钉测，docstring grep 兜底检索后回填。
    "scripts/check.py": ("tests/test_check_script.py",),
    "scripts/lint_gate.py": ("tests/test_lint_gate.py", "tests/test_check_script.py"),
    # 探针导入根守卫（#424 第二次「复现通道遮蔽」→ probe-import-root-lock 规则的自动检查载体）
    "scripts/probe_guard.py": ("tests/test_probe_guard.py",),
}


def _normalize(rel: str) -> str:
    """路径归一化：反斜杠 → 斜杠、去前导 ./（manifest 两侧均为仓库相对 posix 形）。"""
    return rel.replace("\\", "/").lstrip("./")


def _dirty_surface_files() -> list[str]:
    """git diff HEAD 未提交改动 ∩ manifest（非 git 环境降级 no-op）。"""
    try:
        out = subprocess.run(
            ["git", "diff", "--name-only", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except Exception:  # noqa: BLE001 — 无 git / 非仓库 → 不提醒，不阻断
        return []
    return [line.strip() for line in out.splitlines() if line.strip() in SURFACE_MANIFEST]


def _report(argv: list[str]) -> list[str]:
    """逐文件打印消费测试，返回去重清单（保持首见顺序）。"""
    consumers: list[str] = []
    for raw in argv:
        rel = _normalize(raw)
        hits = SURFACE_MANIFEST.get(rel)
        if hits:
            print(f"[surface] {rel} → {len(hits)} 个消费测试")
            consumers.extend(hits)
        else:
            print(
                f"[surface] {rel}: 非装配面模块（无 manifest 条目）"
                "——若确属新装配面请回填 SURFACE_MANIFEST"
            )
    seen: set[str] = set()
    unique: list[str] = []
    for t in consumers:
        if t not in seen:
            seen.add(t)
            unique.append(t)
    return unique


def _pytest_consumers(unique: list[str]) -> int:
    existing: list[str] = []
    for t in unique:
        if (ROOT / t).is_file():
            existing.append(t)
        else:
            print(f"[surface] 警告：manifest 条目不存在: {t}（请回填 manifest）")
    if not existing:
        return 0
    print(f"\n[surface] pytest {len(existing)} 个文件")
    return subprocess.call([sys.executable, "-m", "pytest", *existing, "-q"], cwd=ROOT)


def main(argv: list[str]) -> int:
    run_tests = "--run" in argv
    argv = [a for a in argv if a != "--run"]
    if not argv:
        argv = _dirty_surface_files()
        if not argv:
            print("[surface] 无未提交的装配面模块改动（git diff HEAD 干净或非 git 环境）——无需消费测试")
            return 0
        print(f"[surface] 未提交改动中的装配面模块: {', '.join(argv)}")
    unique = _report(argv)
    if not unique:
        return 0
    print("\n[surface] 必须运行的消费测试（去重）:")
    for t in unique:
        print(f"  {t}")
    if not run_tests:
        return 0
    return _pytest_consumers(unique)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
