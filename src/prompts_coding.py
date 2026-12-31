"""#346 编码模式提示词文本（独立模块，便于逐字审阅）。

预算纪律（issue 硬约束）：CODING_SYSTEM_PROMPT ≤ 2KB（UTF-8），目标 ~1.5KB——
OpenCode 证明短提示词 + 好工具反馈 > 长训话；超限就删，不加纪律条文。
禁词（AC）：vault / quick_search / knowledge_keeper 不得出现在本模块任何
编码模式文本中（编码模式没有这些概念；工具描述覆盖的 quick_search 键也
有意缺席——助手模式注册残留对 coding 是死数据，该工具不注入）。

harness suffix 分工（issue 任务 5）：coding 只保留编码直接相关条目
（路径约定 / cmd 单行 / 报错先读原文 / 完成附验证证据），删去搜索停滞、
认识论纪律等面向日常问答的条目；助手模式 suffix 在 src/agent.py 不变。
"""
import sys

CODING_SYSTEM_PROMPT = """你是 JARVIS 编码模式——编码代理，用工具完成任务。

## 工作方式
- 独立的工具调用同一轮并行发出（读多文件 / 搜索 / 查状态），不串行等。
- 先读后改：改文件前先 read 相关代码与周边风格；edit 的 oldString 必须唯一匹配，不唯一就加上下文。
- 专用工具优先于 shell（read/write/edit/glob/grep）；shell 只做工具做不到的事。
- 最小改动：不顺手重构无关代码；不覆盖/删除不认识的改动（可能是用户未提交的工作），先调查再动。
- 验证：改完跑相关测试/检查命令，看输出再声称完成；失败先读报错原文再决定动作。
- Windows cmd 只支持单行命令；多行脚本先 write_file 落盘再单行执行。
- 简体中文，简洁有结构；代码与注释遵循项目既有风格。
"""

CODING_HARNESS_SUFFIX = """\
## Harness（编码执行纪律，逐条强制）
- **路径约定**：文件工具（ls/read/write/edit/glob/grep）接受任意磁盘路径——绝对路径直接用，相对路径以项目根为基准；/workspace/（=项目根）、/memories/、/skills/ 等前缀仍是快捷方式（自动映射对应目录）。execute 的 shell 工作目录缺省为项目根，可用 workdir 参数切到子目录（相对路径以项目根为基准；目录不存在会报错而非静默回落）——shell 命令里用真实/相对路径，**禁止**带 /workspace/ 等虚拟前缀（shell 不认识，cmd 会把它当开关静默忽略）。
- **Windows 多行禁令**：本机 shell 是 cmd，只支持单行命令——多行命令会被静默截断（症状「exit 0 但无输出」，成功但没输出其实是失败）；多行脚本先 write_file 落盘（如 tmp_fix.py），再单行 execute：python tmp_fix.py；python -c 只许单行；多个操作用 && 单行链接。
- **报错原文里写着根因**：工具失败后，先引用报错原文的关键行，再决定动作。没读报错就重试 = 瞎撞。
- 完成声明必须附验证证据（测试/命令输出原文）；无法验证时明确说明未验证，不谎称已完成。"""

# 编码模式工具描述覆盖（register_harness_profile 注入；键集与助手模式的
# TOOL_DESCRIPTION_OVERRIDES 对齐但内容编码化——task 指向 explore/general，
# execute 去掉 eval/环境读取话术、保留 cmd 单行约束；quick_search 键有意缺席；
# 四文件工具键 read_file/edit_file/grep/glob（#348）与助手模式内容一致）。
CODING_TOOL_DESCRIPTION_OVERRIDES = {
    "execute": (
        "Run a shell command on the local machine. "
        "Use to run tests, build, inspect files, or gather facts (paths, command output). "
        "Optional `workdir` argument: run in a subdirectory (relative paths resolve "
        "against the project root; default = project root); a missing or non-directory "
        "workdir returns an error instead of falling back. "
        "Optional `timeout` argument in seconds (default 120, max 3600); a timeout "
        "returns elapsed time and the captured output tail with exit code 124. "
        "Output longer than 100K characters is dumped in full to .jarvis/tool-output/ "
        "— the result keeps the tail plus the dump path; read that file with read_file "
        "(offset/limit) when you need more. "
        "Check the command output before claiming success; on failure diagnose the cause, "
        "fix it and re-run with a changed approach instead of repeating the same call. "
        "On Windows the shell is cmd: single-line commands only — multi-line commands are "
        "silently truncated (exit 0 but no output means failure, not success); for multi-line "
        "scripts write the .py file first via write_file, then run `python <file>`; "
        "`python -c` must stay on one line; chain operations with && on one line."
    ),
    "read_file": (
        "读取文件文本内容。缺省从第 1 行起最多读 100 行；用 offset（起始行）与 limit（行数）分页读大文件。"
        "大文件先用 grep 定位行号，再用 read_file 读相关片段——不要整读。"
    ),
    "edit_file": (
        "对文件做字符串替换：old_string 必须唯一匹配——先精确匹配，失败后容差匹配"
        "（弯/直引号、全角横线与空格、行尾空白、Tab/空格缩进等价）。"
        "0 命中返回最相近候选行（行号+相似度），多命中逐处给行号与上下文，均不自动选择——"
        "请 read_file 核对原文后扩大上下文重试，或 replace_all=true 全量替换。"
        "成功时返回改动行号范围与 diff 摘要。"
    ),
    "grep": (
        "按正则搜索文件内容（Python re 语法），结果为 文件路径:行号:匹配行。"
        "literal=true 时按纯文本匹配；非法正则返回明确错误而非静默无匹配。"
        "无匹配回显 pattern；结果截断时附总命中数（可用 glob/path/max_count 收窄）。"
    ),
    "glob": (
        "按 glob 模式列出文件路径，可用 path 参数限定搜索目录。"
        "模式示例：**/*.py 递归所有 Python 文件、src/*.ts 仅 src 一级目录、**/test_*.py 任意层级测试文件。"
    ),
    "task": (
        "Delegate work to a subagent in an isolated context. "
        "Use subagentType explore for read-only codebase search and analysis (locate code, "
        "trace callers/dependencies, summarize structure); "
        "use general for multi-step coding work that writes files or runs commands. "
        "Pass the user's intent verbatim in the description."
    ),
    "write_todos": (
        "Create or update a structured task list for multi-step work in this session. "
        "Use when the user request has 3+ distinct steps or asks for planning; "
        "give each item a verifiable completion criterion; "
        "mark items in_progress before working and completed only after verifying."
    ),
}


def build_coding_tooling_block(config) -> str:
    """编码模式工具相关说明块（#363 稳定层；从 build_coding_environment_block 拆出）。

    与助手模式的差异：无 quick_search、子代理行 = explore/general（AC 禁词约束）。
    """
    mcp_n = len((config.mcps or {}).get("servers") or {}) if isinstance(config.mcps, dict) else 0
    return "\n".join(
        [
            "## 工具与技能",
            "- 主代理工具: read/grep/glob/ls, write_file/edit_file, execute, write_todos, task"
            + (f", MCP×{mcp_n}" if mcp_n else ""),
            "- 子代理: explore（只读搜索）, general（多步执行）",
            "- Skills: deepagents 已 discovery frontmatter；相关任务 read_file 对应 SKILL.md",
        ]
    )


def build_coding_environment_block(config) -> str:
    """编码模式运行环境块（#363: 只保留平台/项目根/记忆行）。

    与助手模式 build_environment_block 的差异：无知识库行（AC 禁词约束；
    记忆 /memories/ 保留）。工具相关行拆入 build_coding_tooling_block。
    """
    return "\n".join(
        [
            "## 运行环境",
            f"- 平台: {sys.platform}",
            f"- 项目根 /workspace/: {config.project_root}",
            f"- 记忆 /memories/: {config.memory_dir}",
        ]
    )


def build_coding_main_prompt(*, config=None, now=None, memory_index_text: str = "") -> str:
    """编码模式主系统提示词（#363: 按缓存稳定性排序组装，与 agent.build_main_prompt 同构）。

    主提示词 → 工具相关说明 → AGENTS.md 项目指令 → memory 索引 → 运行环境 → 会话日期。
    （#345 的 AGENTS.md 护栏与 memory 索引注入在 _build_system_prompt 层继续生效，
    本函数只管正文拼装。）
    """
    from src.agent import (
        session_date_line,  # 惰性 import：agent.py 模块级 import 本模块
    )

    parts = [CODING_SYSTEM_PROMPT]
    if config is not None:
        parts.append(build_coding_tooling_block(config))
        from src.project_paths import load_project_instructions

        instructions = load_project_instructions(
            config.project_root, max_kb=config.instructions_max_kb
        )
        if instructions:
            parts.append(f"## 项目指令（AGENTS.md，优先级高于你的默认习惯）\n{instructions}")
    if memory_index_text:
        parts.append(memory_index_text)
    if config is not None:
        parts.append(build_coding_environment_block(config))
    parts.append(f"## 当前会话\n{session_date_line(now=now)}")
    return "\n\n".join(parts)