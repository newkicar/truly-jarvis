"""#345 第一步：系统侧上下文计量（可见性——先量再砍）。

对每轮请求开局注入 system 侧的各段做字符数计量，供 /doctor 展示
（CLI/TUI/GUI 经 commands.format_doctor_report 共用）。

口径：
- 提示词类段（主提示词/环境块/AGENTS/harness suffix）= 注入文本精确字符数；
- memory = 按当前注入形态（full：deepagents MemoryMiddleware 全文 + 模板）估算；
- skills 清单 / 工具 schema = 估算（公式见各 helper docstring），标注「估算」。

诊断纪律：任何一段计量失败不得炸穿 /doctor——逐段 fail-soft（记 0 + 失败注记）。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

from src.config import Config
from src.project_paths import user_home

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BudgetSection:
    """系统侧上下文的一个计量段。"""

    label: str
    chars: int
    note: str = ""
    sub_lines: tuple[str, ...] = ()


def _read_level_file_chars(base_dir: Path, max_kb: int) -> int:
    """一级指令文件实际注入字符数（#345 第三步护栏后口径，含截断标记）；无 → 0。"""
    from src.project_paths import instructions_injected_chars

    return instructions_injected_chars(base_dir, max_kb)


def _section_main_prompt(config: Config) -> BudgetSection:
    from src.agent import MAIN_SYSTEM_PROMPT

    return BudgetSection("主提示词", len(MAIN_SYSTEM_PROMPT))


def _section_environment_block(config: Config) -> BudgetSection:
    from src.agent import build_environment_block, build_tooling_block

    # #363: 环境块拆为工具块 + 环境块两段，计量口径 = 两段之和（总量守恒）
    return BudgetSection(
        "环境+工具块",
        len(build_tooling_block(config)) + len(build_environment_block(config)),
    )


def _section_global_agents(config: Config) -> BudgetSection:
    chars = _read_level_file_chars(user_home(), config.instructions_max_kb)
    return BudgetSection("全局 AGENTS", chars, note="" if chars else "未配置")


def _section_project_agents(config: Config) -> BudgetSection:
    chars = _read_level_file_chars(Path(config.project_root), config.instructions_max_kb)
    return BudgetSection("项目 AGENTS", chars, note="" if chars else "未配置")


def _section_harness(config: Config) -> BudgetSection:
    from src.agent import _harness_suffix_for_model

    return BudgetSection("harness suffix", len(_harness_suffix_for_model(config.model_id)))


def _memory_display_name(config: Config, entry: str) -> str:
    """索引/清单展示名：memory_dir 内 → 相对名；外（profile 记忆目录）→ posix 全路径。"""
    from src.agent import _memory_entry_path

    p = _memory_entry_path(entry)
    try:
        return p.relative_to(Path(config.memory_dir).resolve()).as_posix()
    except ValueError:
        return entry.replace("\\", "/")


def _memory_full_inject_chars(contents: list[tuple[str, str]]) -> int:
    """full 模式注入估算：复刻 deepagents MemoryMiddleware 的模板+正文拼装。"""
    from deepagents.middleware.memory import MEMORY_SYSTEM_PROMPT

    if not contents:
        return len(MEMORY_SYSTEM_PROMPT.replace("{agent_memory}", "(No memory loaded)"))
    sections = "\n\n".join(f"{path}\n\n{text.rstrip()}" for path, text in contents)
    return len(MEMORY_SYSTEM_PROMPT.replace("{agent_memory}", sections))


def _section_memory(config: Config) -> BudgetSection:
    """memory 段：逐文件列名+大小；合计 = 当前注入模式估算（index 缺省索引 / full 逃生门全文）。"""
    from src.agent import (
        _collect_memory_files,
        _memory_entry_path,
        build_memory_index_text,
    )

    files = _collect_memory_files(config, None)
    sub_lines: list[str] = []
    contents: list[tuple[str, str]] = []
    for entry in files:
        p = _memory_entry_path(entry)
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            sub_lines.append(f"- {_memory_display_name(config, entry)}: 读取失败")
            continue
        contents.append((entry, text))
        sub_lines.append(f"- {_memory_display_name(config, entry)}: {len(text)} 字")
    if getattr(config, "memory_inject", "index") != "full":
        return BudgetSection(
            "memory",
            len(build_memory_index_text(config, files)),
            note=f"index 模式（常驻索引，全文按需 read_file），{len(files)} 文件",
            sub_lines=tuple(sub_lines),
        )
    try:
        chars = _memory_full_inject_chars(contents)
    except Exception:  # noqa: BLE001 - 模板不可得时回落正文字数合计
        chars = sum(len(text) for _, text in contents)
    return BudgetSection(
        "memory",
        chars,
        note=f"full 模式（全文常驻，含 deepagents 模板），{len(files)} 文件",
        sub_lines=tuple(sub_lines),
    )


def _section_skills(config: Config) -> BudgetSection:
    """skills 清单估算：deepagents 模板骨架 + 每 skill 两行（name/description + 读取路径）。"""
    from deepagents.middleware.skills import SKILLS_SYSTEM_PROMPT

    from src.skill_discovery import discover_skill_catalog
    from src.skill_paths import skill_virtual_sources

    catalog = [s for s in discover_skill_catalog(config) if not s.manual_only]
    sources = skill_virtual_sources(config)
    base = (
        len(SKILLS_SYSTEM_PROMPT)
        - len("{skills_locations}")
        - len("{skills_load_warnings}")
        - len("{skills_list}")
    )
    loc_chars = sum(len(p) + 30 for p in sources)
    list_chars = 0
    for s in catalog:
        list_chars += len(f"- **{s.name}**: {s.description}") + 4
        list_chars += len(f"  -> Read `{s.virtual_path}` for full instructions") + 1
    return BudgetSection(
        "skills 清单",
        base + loc_chars + list_chars,
        note=f"估算，{len(catalog)} skill（不含 manual-only）",
    )


def _tool_schema_chars(tools) -> tuple[int, int]:
    """一组工具的 OpenAI schema 字符数合计（不可计量的工具跳过）。"""
    from langchain_core.utils.function_calling import convert_to_openai_tool

    total = 0
    count = 0
    for t in tools:
        try:
            total += len(json.dumps(convert_to_openai_tool(t), ensure_ascii=False))
            count += 1
        except Exception:  # noqa: BLE001 - 单工具 schema 不可得跳过，不断整段
            continue
    return total, count


def _section_tool_schema(config: Config) -> BudgetSection:
    """工具 schema 估算：本地可构造工具（文件工具+execute/write_todos/quick_search/goal×4/worktree×3）；
    task（子代理工具）与 MCP（动态加载）不可静态计量，注记排除。"""
    from deepagents.backends import FilesystemBackend
    from deepagents.middleware.filesystem import FilesystemMiddleware
    from langchain.agents.middleware import TodoListMiddleware

    from src.goal_tools import build_goal_tools
    from src.tools import make_quick_search_tool
    from src.worktrees import build_worktree_tools

    groups = [
        FilesystemMiddleware(
            backend=FilesystemBackend(root_dir=str(config.project_root), virtual_mode=False)
        ).tools,
        TodoListMiddleware().tools,
        [make_quick_search_tool(config.tavily_key)]
        + build_goal_tools({}, default_max_turns=config.goals_max_turns)
        + build_worktree_tools({}, config.project_root),
    ]
    total = 0
    count = 0
    for group in groups:
        g_total, g_count = _tool_schema_chars(group)
        total += g_total
        count += g_count
    return BudgetSection("工具 schema", total, note=f"估算，{count} 工具；task/MCP 未计")


_SECTION_BUILDERS = (
    _section_main_prompt,
    _section_environment_block,
    _section_global_agents,
    _section_project_agents,
    _section_harness,
    _section_memory,
    _section_skills,
    _section_tool_schema,
)


def measure_context_budget(config: Config) -> list[BudgetSection]:
    """逐段计量系统侧上下文；单段失败 → 0 + 「计量失败」注记（诊断不炸穿）。"""
    sections: list[BudgetSection] = []
    for builder in _SECTION_BUILDERS:
        try:
            sections.append(builder(config))
        except Exception as exc:  # noqa: BLE001 - 诊断 fail-soft，绝不上抛
            logger.warning("上下文计量段失败（%s）: %s", getattr(builder, "__name__", "?"), exc)
            label = getattr(builder, "__name__", "?").removeprefix("_section_").replace("_", " ")
            sections.append(BudgetSection(label, 0, note="计量失败"))
    return sections


def format_context_budget_lines(config: Config) -> list[str]:
    """/doctor 用：上下文预算行（沿用现有诊断输出格式）。"""
    sections = measure_context_budget(config)
    lines = ["上下文预算（系统侧字符，估算）:"]
    for section in sections:
        value = str(section.chars) if section.chars or not section.note else section.note
        if section.note and section.chars:
            value = f"{section.chars}（{section.note}）"
        lines.append(f"  {section.label}: {value}")
        for sub in section.sub_lines:
            lines.append(f"    {sub}")
    total = sum(s.chars for s in sections)
    lines.append(f"  合计:   {total}")
    return lines
