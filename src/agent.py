"""主代理组装。

model + CompositeBackend（default=InheritedEnvShellBackend 无限制；/workspace(虚拟) /vault /memories /skills /shared-skills 路由）
+ subagents + memory + checkpointer(SqliteSaver) + store。见设计文档 §5.2/§6。
"""
import logging
import sys
from datetime import datetime
from pathlib import Path

from deepagents import (
    GeneralPurposeSubagentProfile,
    HarnessProfile,
    create_deep_agent,
    register_harness_profile,
)
from deepagents.backends import (
    CompositeBackend,
    FilesystemBackend,
    LocalShellBackend,
)
from langchain_core.language_models.chat_models import BaseChatModel
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.base import BaseStore
from langgraph.store.memory import InMemoryStore
from pydantic import SecretStr

from src import model_switch, reasoning_translator
from src.config import Config, load_config
from src.config_agents import build_config_subagents
from src.deprecated_paths import DeprecatedPathMiddleware
from src.inbox_snapshot_middleware import InboxSnapshotMiddleware
from src.media_guard import MediaGuardMiddleware
from src.model_client import JarvisChatOpenAI
from src.permissions import (
    GATED_TOOLS,
    SideTaskGuardMiddleware,
    build_permission_deny_middleware,
    build_permission_interrupts,
    build_permission_interrupts_extended,
    build_permission_interrupts_from_state,
    inject_hard_sandbox_state,
    inject_proxy_decide,
    inject_proxy_review_deps,
    inject_proxy_rules,
    inject_proxy_tiers,
    inject_proxy_vault_root,
    merge_permissions_deny_wins,
)
from src.plugins import load_plugin_wiring
from src.prompts_coding import (
    CODING_HARNESS_SUFFIX,
    CODING_TOOL_DESCRIPTION_OVERRIDES,
    build_coding_main_prompt,
)
from src.proxy_reviewer import PROXY_REVIEW_FALLBACK_MODEL_KEY
from src.rag import make_semantic_search_tool
from src.resilience import ToolResultGuardMiddleware
from src.skill_discovery import manual_only_skill_names
from src.skill_paths import skill_backend_routes, skill_virtual_sources
from src.subagent_hitl import wrap_subagents_with_hitl
from src.subagents import (
    build_explore,
    build_general,
    build_knowledge_keeper,
    build_researcher,
)
from src.tools import make_deep_search_tool, make_quick_search_tool, make_search_tool
from src.vault_guard import VaultWriteGuardMiddleware
from src.wiki import make_wiki_tools
from src.workflow_agents import build_workflow_specs

# #395: 包装 openai 块转换器，让网关非标准 reasoning_content 进入 content_blocks
# 派生链 → stream_events 投影 .reasoning 不再恒空（GUI 思考通道 on_thinking 增量）。
# 幂等；import 本模块即触发 langchain 内置 translator 注册，故 openai 转换器必在。
reasoning_translator.install_reasoning_translator()

_WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")

_HARNESS_REGISTERED: dict[str, tuple] = {}  # 注册键 → (模式, 档案 token)（#346 mode / #358 用户档案变化须重注册）

# deepagents HarnessProfile：对抗性推理约束（对标 opencode beast.txt——
# 逐条打击模型已知弱点，不是语气加强；见 .scratch 教程笔记 0002 课）
JARVIS_HARNESS_SUFFIX = """\
## Harness（执行纪律，逐条强制）
- 先弄清本轮交付物；≥3 步的任务先用 write_todos 分解（每项带可核对的完成标准），执行中随进度更新状态。
- 当你说「接下来我会运行/创建/检查 X」时，必须真的调用工具完成 X，再进入下一句——只说不做等于没做。
- **报错原文里写着根因**：工具失败后，先引用报错原文的关键行，再决定动作。路径被空格劈断、文件不存在、权限拒绝、语法错误，各有不同解法。没读报错就重试 = 瞎撞。
- **同一方案失败 2 次 = 方案错误**。第 3 次必须换**方法类别**（换工具 / 换路径形态 / 换入口 / 换数据源）——只微调参数、引号、斜杠方向不算换方案。
- **路径约定**：文件工具（ls/read/write/edit/glob/grep）接受任意磁盘路径——绝对路径直接用，相对路径以项目根为基准；/workspace/（=项目根）、/vault/、/memories/、/skills/、/shared-skills/（共享 agent skills，只读挂载）等前缀仍是快捷方式（自动映射对应目录）。写操作走审批。execute 的 shell 工作目录缺省为项目根，可用 workdir 参数切到子目录（相对路径以项目根为基准；目录不存在会报错而非静默回落）——shell 命令里用真实/相对路径，**禁止**带 /workspace/ 等虚拟前缀（shell 不认识，cmd 会把它当开关静默忽略）。
- 可验证的事实：先工具、后结论。不凭训练记忆硬答，不在能自行获取时先反问用户，不问「是否需要我查询」——直接查。
- **认识论纪律**：凡答案依赖本机/实时状态（时间、位置、版本、文件状态），唯一合法来源是 execute/工具实测。工具成功但结果不可用 → 换查询词/升档/换数据源/换工具类别；「我没拿到」不等于「不存在」。报告失败必须引用实际报错原文；无证据的归因 = 编造。
- **唯一停下条件**：同一目标已用 ≥3 种**不同方法类别**尝试仍失败——向用户报告「已尝试清单 + 报错原文 + 卡点 + 建议」。
- **Windows 多行禁令**：本机 shell 是 cmd，只支持单行命令——多行命令会被静默截断（症状「exit 0 但无输出」，成功但没输出其实是失败）；多行脚本先 write_file 落盘（如 tmp_read_docx.py），再单行 execute：python tmp_read_docx.py；python -c 只许单行；多个操作用 && 单行链接。
- 完成声明必须附验证证据（测试/命令输出原文）；无法验证时明确说明未验证，不谎称已完成。
- 匹配任务时先读相关 SKILL.md（read_file），再按 skill 步骤选 tool / task(researcher)。
- eval / CodeInterpreter 仅用于代码计算与 fan-out，不用于读取系统环境。"""

MUSE_HARNESS_EXTRA = """\
- 你是 agent：优先 tool call，再文字回答。外部/实时/本机事实 → quick_search 或 execute 或 task(researcher)，不要先问用户能否帮你查。"""

TOOL_DESCRIPTION_OVERRIDES = {
    "quick_search": (
        "Search the public internet for facts not in local files or conversation. "
        "Use when the answer depends on external, location-specific, or time-sensitive information. "
        "Call before answering factual questions you cannot verify from context."
    ),
    "execute": (
        "Run a shell command on the local machine. "
        "Use to inspect environment, run programs, or gather facts (time, paths, command output). "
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
        "Do not use CodeInterpreter/eval for environment reads. "
        "On Windows the shell is cmd: single-line commands only — multi-line commands are silently truncated (exit 0 but no output means failure, not success); for multi-line scripts write the .py file first via write_file, then run `python <file>`; `python -c` must stay on one line; chain operations with && on one line."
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
        "Use subagentType researcher for web + /vault/ research, multi-source synthesis, or deep search; "
        "use knowledge_keeper when the user wants to save vetted knowledge to /vault/Inbox/. "
        "Workflow roles (multi-agent delivery): use dev to implement one assigned issue inside its "
        "assigned worktree (dev runs the unified checks and reports results verbatim); "
        "use verify to independently check delivered code against the acceptance criteria "
        "(read-only; conclusion PASS/PASS+NOTES/FAIL bound to head SHA); "
        "use merge for merge-queue ordering, rebase requirements, CI status and post-merge main "
        "verification (no file-write tools; merges need human confirmation). "
        "Dev/verify/merge dispatch prompts must include the acceptance criteria and the worktree path. "
        "Pass the user's intent verbatim in the description."
    ),
    "write_todos": (
        "Create or update a structured task list for multi-step work in this session. "
        "Use when the user request has 3+ distinct steps or asks for planning; "
        "give each item a verifiable completion criterion; "
        "mark items in_progress before working and completed only after verifying."
    ),
}

MAIN_SYSTEM_PROMPT = """你是 JARVIS，个人 AI 助手，专注扩展用户的心智。

**身份（用户问「你是谁」时）：**
- 你是 **JARVIS**，用户的个人 AI 助手；**不要**自称 muse-spark、mimo、GPT、DeepSeek 等底层模型名。
- 仅当用户**明确**问底层模型 / API / 技术实现时，才可说明当前 `MODEL_ID` 配置。

## 目标
准确完成用户**本轮**提出的问题或任务，不擅自扩大范围。

## 工作方式
接到提问或任务时，先弄清要交付什么，再选工具或子代理执行。
**可直接文字作答的**仅限：今天日期/星期（见「当前会话」）、纯概念解释、用户已在本轮给出的信息。
**其余**（实时事实、本机状态、vault 内容、需运行验证的任务）→ 先 read_file 匹配 skill、或 quick_search / execute / task(researcher)，再总结。
多步任务：先用 write_todos 分解，再逐项执行；每步核对结果，失败先诊断根因再修正重试，不卡死也不跳步。

**环境与可核实事实：**
- 本提示词「当前会话」仅提供今天日期与星期；精确时间/本机信息用 execute。
- 不要读 `javis.json` 或 `/memories/user-profile.md` 推断用户状况。
- Skills：启动时已 discovery 各 SKILL.md 的 name/description；相关时用 read_file 读完整 SKILL.md 再行动。

## 完成标准
- **事实**：有可靠来源再答；没有则说明不确定，不编造。
- **调研**：需要联网或检索 vault 时用 quick_search 或 task(researcher)；覆盖用户原问题即可，不自动升级成报告或写入 vault。
- **落盘**：仅当用户明确要求保存、沉淀或整理报告时，才写 `/vault/Inbox/` 或 `/vault/Reports/`。
- **可验证任务**：能跑则跑（测试、命令输出），声称完成前附上验证输出；无法验证时说明建议的检查步骤，不谎称已完成。

## 约束
- 文件路径：任意磁盘路径均可（绝对路径直接用；相对路径以项目根为基准）；`/workspace/`（项目）、`/vault/`（Obsidian）、`/memories/`（用户记忆）、`/skills/`（用户全局 skill）、`/shared-skills/`（共享 agent skill，只读挂载）前缀仍可用作快捷方式。
- 值得长期保留或用户要求记住 → task(knowledge_keeper, …)。
- 委派时传递用户原意，不扩写成「全面调研 / 行业动态报告」。
- 多角度并行**研究**可用 CodeInterpreter + `task()` fan-out 多个 researcher，再合并。

## 输出
简体中文，简洁有结构。引用本地知识时用 `/vault/` 路径。
"""


def session_date_line(*, now: datetime | None = None) -> str:
    """启动时会话日期行（仅日期+星期，不含时分秒）。"""
    current = now or datetime.now()
    return (
        f"今天是 {current.strftime('%Y-%m-%d')} {_WEEKDAYS[current.weekday()]}。"
        "（用户问今天日期/星期几时，可直接用本行作答。）"
    )


def build_tooling_block(config: Config) -> str:
    """#363: 工具相关说明块（稳定层——工具/MCP 配置不变则逐字不变）。

    从 build_environment_block 拆出：工具/子代理/Skills 行与运行环境无关，
    紧跟主提示词放在最稳前缀，最小化网关前缀缓存的失配面；整体顺序见
    build_main_prompt。
    """
    mcp_n = len((config.mcps or {}).get("servers") or {}) if isinstance(config.mcps, dict) else 0
    return "\n".join(
        [
            "## 工具与技能",
            "- 主代理工具: quick_search, execute, read/grep/glob/ls, task, write_todos"
            + (f", MCP×{mcp_n}" if mcp_n else ""),
            "- 子代理: researcher（联网+vault）, knowledge_keeper（Inbox 沉淀）, "
            "dev/verify/merge（开发工作流：实现/独立验证/合并管理，详见 task 工具说明）",
            "- Skills: deepagents 已 discovery frontmatter；相关任务 read_file 对应 SKILL.md",
        ]
    )


def build_environment_block(config: Config) -> str:
    """轻量运行环境（对标 OpenCode environment；不含用户所在地，ADR-0003）。

    #363: 工具相关行拆入 build_tooling_block（稳定层）；本块只保留
    平台/项目根/知识库/记忆等环境行，置于日期行之前（易变端）。
    """
    platform = sys.platform
    vault_line = (
        f"- 知识库 /vault/: {config.vault_path}"
        if config.vault_path is not None
        else "- 知识库: 未配置（本次会话没有 /vault/，忽略一切知识库检索与沉淀任务）"
    )
    return "\n".join(
        [
            "## 运行环境",
            f"- 平台: {platform}",
            f"- 项目根 /workspace/: {config.project_root}",
            vault_line,
            f"- 记忆 /memories/: {config.memory_dir}",
        ]
    )


def build_main_prompt(
    *,
    config: Config | None = None,
    now: datetime | None = None,
    memory_index_text: str = "",
) -> str:
    """主系统提示词——#363 按缓存稳定性排序组装（前稳后变）：

    主提示词 → 工具相关说明 → AGENTS.md 项目指令 → memory 索引 → 运行环境 → 会话日期。
    输入不变的相邻两轮文本逐字节一致（日期行日粒度、跨天才变），前缀缓存命中面最大。
    harness suffix 由 deepagents 追加在末尾、profile 后缀由 _build_system_prompt
    追加在末尾，均不在本函数职责内。
    """
    parts = [MAIN_SYSTEM_PROMPT]
    if config is not None:
        parts.append(build_tooling_block(config))
        from src.project_paths import load_project_instructions

        # #345 第三步：单文件体积护栏（instructions.max_kb，缺省 32KB）
        instructions = load_project_instructions(
            config.project_root, max_kb=config.instructions_max_kb
        )
        if instructions:
            parts.append(f"## 项目指令（AGENTS.md，优先级高于你的默认习惯）\n{instructions}")
    if memory_index_text:
        parts.append(memory_index_text)
    if config is not None:
        parts.append(build_environment_block(config))
    parts.append(f"## 当前会话\n{session_date_line(now=now)}")
    return "\n\n".join(parts)


def _harness_suffix_for_model(model_id: str, config: object | None = None) -> str:
    """模型 → harness suffix（#358：家族档案后缀追加；generic/无档案 = 旧版逐字不变）。

    config 传入时解析用户档案（jarvis.json model.profiles 覆盖）；缺省 = 仅内置表
    （test_context_budget._section_harness 等单参调用点零改动）。
    """
    mid = (model_id or "").lower()
    if "muse" in mid:
        return JARVIS_HARNESS_SUFFIX + MUSE_HARNESS_EXTRA
    from src.model_profiles import resolve_model_profile

    prof, _source = resolve_model_profile(model_id, config)
    if prof.prompt_suffix:
        return JARVIS_HARNESS_SUFFIX + "\n" + prof.prompt_suffix
    return JARVIS_HARNESS_SUFFIX


def _tool_overrides_for_model(model_id: str, config: object | None = None) -> dict[str, str]:
    """模型 → 工具描述覆盖（#358：家族档案覆盖合并到通用覆盖之上；generic = 旧版原样）。"""
    from src.model_profiles import resolve_model_profile

    prof, _source = resolve_model_profile(model_id, config)
    if not prof.tool_description_overrides:
        return dict(TOOL_DESCRIPTION_OVERRIDES)
    merged = dict(TOOL_DESCRIPTION_OVERRIDES)
    merged.update(prof.tool_description_overrides)
    return merged


def _register_jarvis_harness(model_id: str, mode: str = "assistant", config: object | None = None) -> None:
    """为当前模型注册 HarnessProfile（deepagents 标准扩展点，非场景 middleware）。

    deepagents 对预构建模型实例按 `provider:model` 键查表（如 openai:mimo-v2.5），
    对 spec 字符串按原文查表——两个键都要注册，否则 suffix/工具描述覆盖静默失效。

    #346: mode 感知——coding 模式注册编码 suffix + 编码工具描述覆盖 +
    默认 GP 子代理禁用（general_purpose_subagent.enabled=False，coding 子代理面
    = explore/general）。register_harness_profile 为增量合并（scalar 字段
    prefer-new、tool_description_overrides 按键合并、GP 字段按侧显式值胜出），
    故模式切换对同一键重注册即完成替换；_HARNESS_REGISTERED 记录注册时模式，
    模式不同则重注册。助手模式注册内容逐字不变（切回助手时 suffix/覆盖键
    execute/task/write_todos 全部重写回助手值；GP enabled=False 残留对助手
    无影响——wrap_subagents_with_hitl 恒供给具名 general-purpose，deepagents
    自动添加条件不成立）。

    #358: config 传入时解析用户档案（model.profiles 覆盖内置家族），suffix/工具
    描述覆盖随用户配置变化；_HARNESS_REGISTERED 值改为 (mode, profile_token)，
    token 变化（用户档案增删改）即重注册——同 mode 同 token 跳过（幂等不变）。
    """
    if mode == "coding":
        profile = HarnessProfile(
            system_prompt_suffix=CODING_HARNESS_SUFFIX,
            tool_description_overrides=dict(CODING_TOOL_DESCRIPTION_OVERRIDES),
            general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False),
        )
    else:
        profile = HarnessProfile(
            system_prompt_suffix=_harness_suffix_for_model(model_id, config),
            tool_description_overrides=_tool_overrides_for_model(model_id, config),
        )
    from src.model_profiles import profile_token

    token = profile_token(model_id, mode, config)
    for key in (model_id, f"openai:{model_id}"):
        if _HARNESS_REGISTERED.get(key) == (mode, token):
            continue
        register_harness_profile(key, profile)
        _HARNESS_REGISTERED[key] = (mode, token)


def _register_coding_harness(model_id: str) -> None:
    """#346: coding 模式注册入口（_register_harness 分支调用；助手路径零改动）。"""
    _register_jarvis_harness(model_id, mode="coding")


def harness_profile_loaded(model_id: str) -> bool:
    return model_id in _HARNESS_REGISTERED or f"openai:{model_id}" in _HARNESS_REGISTERED


def _make_model(config: Config, model_id: str | None = None) -> BaseChatModel:
    # dotdir: context_limit > 0 时挂 profile.max_input_tokens，deepagents 压缩中间件
    # 按 0.85/0.10 比例推导压缩时机，不再依赖超模型上限的固定默认值。
    # #358: 三级参数优先级（用户显式 config > 家族档案 defaults > 全局默认）；
    # 模型名缺省 = config.model_id（与下方构造参数同源，档案按同一模型解析）。
    from src.model_profiles import resolve_model_profile, resolve_param_defaults

    _eff_model_id = model_id or config.model_id
    _prof, _source = resolve_model_profile(_eff_model_id, config)
    _raw_ctx = int(getattr(config, "context_limit", 0) or 0)
    _params = resolve_param_defaults(
        explicit={
            "temperature": getattr(config, "temperature", None),
            "reasoning_effort": getattr(config, "reasoning_effort", None),
            "context_limit": _raw_ctx,
        },
        profile=_prof,
        config=config,
    )
    # profile.max_input_tokens 挂载语义（保持旧版）：config 显式 context_limit=0 =
    # 「不启用压缩」，profile/全局默认不得覆盖该显式禁用；>0 时取三级解析结果
    # （用户显式 > 档案 defaults > 全局默认，#358）。
    _ctx = 0 if _raw_ctx == 0 else int(_params.get("context_limit") or 0)
    # #343: JarvisChatOpenAI = ChatOpenAI + reasoning 捕获/回传（捕获恒开；
    # 回传由 model.reasoning_passthrough 开关控制，缺省 True）。
    # #344: temperature 不再写死 0——配置未设（None）时不传该参数（网关/模型自己的
    # 默认；恢复旧行为在 jarvis.json model 段配 "temperature": 0）。reasoning_effort
    # 缺省 high；网关对该参数 400 时 JarvisChatOpenAI 去掉参数重试一次（见 model_client.py）。
    return JarvisChatOpenAI(
        base_url=config.base_url,
        api_key=SecretStr(config.api_key),
        model=_eff_model_id,
        temperature=_params.get("temperature"),
        reasoning_effort=_params.get("reasoning_effort", "high"),
        # HTTP 层瞬断自愈（流中断后的业务级重试在 src/resilience.py 决策表）。
        max_retries=3,
        timeout=120,
        reasoning_passthrough=bool(getattr(config, "reasoning_passthrough", True)),
        **({"profile": {"max_input_tokens": _ctx}} if _ctx > 0 else {}),
    )


def _make_proxy_review_model(
    config: Config,
    main_model: BaseChatModel | None = None,
) -> BaseChatModel | None:
    """#18: 裁决层模型客户端。config.proxy_review.model 空 → 复用主模型客户端
    （main_model）；非空 → _make_model(config, model_id=该值)（同端点/凭据，
    可含 context_limit profile）。返回 None 时 #19 侧按「未配置客户端」降级。

    #292: 专用模型构造失败（抛异常）→ 告警 + 回落主模型（main_model），不再让
    装配炸穿或静默留下不可用客户端；main_model 也为 None 时仍返回 None
    （#19 侧 fail-closed，D7 语义不变）。"""
    review_id = str((config.proxy_review or {}).get("model") or "").strip()
    if review_id:
        try:
            return _make_model(config, model_id=review_id)
        except Exception as exc:  # noqa: BLE001 - 构造失败回落主模型，告警可操作
            logging.warning(
                "专用裁决模型 %s 构造失败（%s: %s），回落主模型裁决；"
                "请检查 jarvis.json proxy.review.model 配置",
                review_id,
                type(exc).__name__,
                exc,
            )
            return main_model
    return main_model


def _make_small_model(config: Config) -> BaseChatModel | None:
    """#363: 杂务小模型客户端（压缩摘要/会话命名/梦境沉淀//compact）。

    config.model_small 未配置（resolve_model_small 返回 {}）→ None（杂务照走
    主模型，零行为变化）；配置 → 与主模型同端点/凭据，model_id/temperature/
    reasoning_effort 取 small 段（#344 语义，档位缺省 low——杂务不需要深推理）；
    不挂 profile（max_input_tokens 属主模型上下文）。构造失败 → warning + None
    （杂务回落主模型，绝不阻塞启动）。
    """
    small = getattr(config, "model_small", None) or {}
    small_id = str(small.get("model_id") or "").strip()
    if not small_id:
        return None
    try:
        return JarvisChatOpenAI(
            base_url=config.base_url,
            api_key=SecretStr(config.api_key),
            model=small_id,
            temperature=small.get("temperature"),
            reasoning_effort=str(small.get("reasoning_effort") or "low"),
            max_retries=3,
            timeout=120,
            reasoning_passthrough=bool(getattr(config, "reasoning_passthrough", True)),
        )
    except Exception as exc:  # noqa: BLE001 - 构造失败回落主模型干杂务，告警可操作
        logging.warning(
            "杂务小模型 %s 构造失败（%s: %s），杂务将走主模型；"
            "请检查 jarvis.json model.small 配置",
            small_id,
            type(exc).__name__,
            exc,
        )
        return None


def _make_backend(config: Config, extra_skill_routes=None, *, soft_sandbox=None, hard_sandbox=None) -> CompositeBackend:
    from src.path_policy import apply_unrestricted_paths
    from src.shell_backend import InheritedEnvShellBackend

    # #10: 解锁 deepagents middleware 对 Windows 盘符路径的工具层拦截
    # （backend virtual_mode=False 只解决 root 锚定；跨盘符靠此适配放行）。
    apply_unrestricted_paths()

    routes: dict[str, FilesystemBackend | LocalShellBackend] = {
        "/memories/": FilesystemBackend(root_dir=str(config.memory_dir), virtual_mode=True),
        # .jarvis/ 项目状态目录（checkpoints/conversation_history 外置等，virtual_mode=True 锚定项目根）
        "/.jarvis/": FilesystemBackend(
            root_dir=str(config.project_root / ".jarvis"), virtual_mode=True
        ),
    }
    if config.vault_path is not None:
        routes["/vault/"] = FilesystemBackend(
            root_dir=str(config.vault_path), virtual_mode=True
        )
    for vpath, fs_path in skill_backend_routes(config).items():
        routes[vpath] = FilesystemBackend(root_dir=str(fs_path), virtual_mode=True)
    # ticket 02: profile skill routes (ticket 03 fills spec.skill_routes).
    for vpath, fs_path in (extra_skill_routes or ()):
        routes.setdefault(vpath, FilesystemBackend(root_dir=str(fs_path), virtual_mode=True))
    # #04: 虚拟前缀 → 真实目录映射（shell 守卫报错指路 + @ 引用锚点行/双路径补全）。
    prefix_map: dict[str, str] = {"/memories/": str(config.memory_dir)}
    if config.vault_path is not None:
        prefix_map["/vault/"] = str(config.vault_path)
    for vpath, fs_path in skill_backend_routes(config).items():
        prefix_map.setdefault(vpath, str(fs_path))
    for vpath, fs_path in (extra_skill_routes or ()):
        prefix_map.setdefault(vpath, str(fs_path))
    prefix_map.setdefault("/workspace/", str(config.project_root))
    prefix_map.setdefault("/.jarvis/", str(config.project_root / ".jarvis"))
    # 虚拟前缀守卫：execute 收到这些前缀时执行前拦截（shell 不认识虚拟路径）。
    # virtual_mode=False（#10）：文件工具接受任意磁盘路径——绝对路径按原样解析、
    # 相对路径以项目根为基准；虚拟前缀路由仍优先匹配，降级为快捷方式。
    # 安全边界 = HITL permissions（write/edit/delete 默认 ask）+ vault 写保护，
    # 不靠 backend 锁死路径（deepagents 官方 unrestricted 语义，对标 opencode
    # external_directory 权限模型）。
    workspace = InheritedEnvShellBackend(
        root_dir=str(config.project_root),
        virtual_mode=False,
        virtual_prefixes=("/workspace/", *routes.keys()),
        prefix_map=prefix_map,
        # #121 P4a：软沙箱（越界写标记而非拦截）；None = 未启用（零开销，harness_capabilities 探测路径）。
        soft_sandbox=soft_sandbox,
        # #126 P4b：硬沙箱（OS 层拦截 best-effort）；None = 未启用（零开销）。
        hard_sandbox=hard_sandbox,
    )
    # tui-ux4-hotfix #04: /workspace/ 路由专用虚拟模式 FilesystemBackend——
    # 共享 InheritedEnvShellBackend(virtual_mode=False) 时 ls/glob 上报真实磁盘绝对路径，
    # CompositeBackend 重拼前缀产出 /workspaceD:\... 破坏路径，模型 read_file 失败（@ 引用卡点）。
    # 虚拟模式下条目上报 /<相对路径> 再被干净重拼为 /workspace/...。
    # default 仍是 InheritedEnvShellBackend（#10 路径放开 + execute 守卫不变）。
    routes["/workspace/"] = FilesystemBackend(
        root_dir=str(config.project_root),
        virtual_mode=True,
    )
    # 压缩外置落点：deepagents SummarizationMiddleware 经 artifacts_root 推 .jarvis/conversation_history/
    return CompositeBackend(default=workspace, routes=routes, artifacts_root="/.jarvis/")


def harness_capabilities(config: Config) -> dict[str, bool]:
    """Codex harness 能力探测（/doctor 等只读诊断用）。"""
    from deepagents.middleware.filesystem import supports_execution

    return {
        "execute": supports_execution(_make_backend(config)),
        "write_todos": True,
        "tavily": bool(str(config.tavily_key or "").strip()),
    }


def _goal_execute_failure_watch():
    """#27: DoomLoop on_streak 观测器 → goal 触发源 3（3 连同名同参 execute 失败阻断目标）。

    返回传给 DoomLoopMiddleware(on_streak=) 的回调（仅主代理挂载；
    子代理不挂 DoomLoop，其 execute 失败不计入 #27 范围）：
    - 非 execute 工具签名 → 忽略（触发源 3 只认 execute）；
    - 成功（failed=False）→ 清零该 thread×goal×签名 计数；
    - 无 goal / goal 非 active → 忽略（计数不落盘，goal_id 换代自然失效）；
    - 第 EXEC_FAILURE_TOLERANCE 次观测到的同名同参失败 → goal_block
      （GoalError 吞没，观测 best-effort 不扰动工具链）。
    """

    def on_streak(signature: tuple[str, str], failed: bool, thread_id: str) -> None:
        if str(signature[0]) != "execute":
            return
        from src import goals as g

        tid = str(thread_id)
        goal = g.goal_status(thread_id=tid)
        if goal is None or goal.status != g.GOAL_ACTIVE:
            return
        sig_key = f"{signature[0]}|{signature[1]}"
        count = g.note_execute_failure(tid, goal.goal_id, sig_key, failed)
        if failed and count >= g.EXEC_FAILURE_TOLERANCE:
            try:
                g.goal_block(thread_id=tid, reason=g.EXEC_FAILURE_STOP_REASON)
            except g.GoalError:
                pass

    return on_streak


def _goal_doom_pause_watch():
    """#66: DoomLoop 拦截回调 -> harness 拦截信号（同名同参）精确命中连击达
    goals.DOOM_PAUSE_TOLERANCE（8）时置内存 pending flag（活动目标自动暂停）。

    仅主代理挂载（subagents.py 不挂 DoomLoop，子代理无此回调）；best-effort——
    中间件吞掉回调异常（resilience on_block 调用处），flag 纯内存，由
    goals.after_turn 消费一次即清，goal_resume 重启清旗。
    非 active goal / 连击未达阈值 -> no-op。
    """

    def on_block(signature, thread_id, exact_count, is_exact):
        if not is_exact:
            return
        from src import goals as g

        if int(exact_count) < g.DOOM_PAUSE_TOLERANCE:
            return
        tid = str(thread_id)
        goal = g.goal_status(thread_id=tid)
        if goal is None or goal.status != g.GOAL_ACTIVE:
            return
        g.note_doom_pause(tid, goal.goal_id)

    return on_block


def _goal_no_progress_watch():
    """#406: DoomLoop on_call 观测器 → goal 无进展检测（检测 1 连击 + 检测 2 变更旗）。

    仅主代理挂载（subagents.py 不挂 DoomLoop，子代理工具调用不计入 #406——
    已知边界，Issue #406 PR 说明）；best-effort——中间件吞掉回调异常
    （resilience on_call 调用处），观测器再防 goal_status 存储异常扰动工具链。
    无 goal / goal 非 active → 忽略（计数不落盘，goal_id 换代自然失效）。
    检测 2 的连击推进与 nudge/暂停判定在 goals._no_progress_scan（after_turn 消费）。
    """

    def on_call(signature, args, result_fp, thread_id):
        from src import goals as g

        tid = str(thread_id)
        goal = g.goal_status(thread_id=tid)
        if goal is None or goal.status != g.GOAL_ACTIVE:
            return
        if g.is_file_change(signature[0], args):
            g.note_file_change(tid)
        g.note_tool_observation(
            tid, goal.goal_id, (str(signature[0]), str(signature[1]), str(result_fp))
        )

    return on_call


def _resolve_model_stores(config, model, checkpointer, store, profile_spec):
    """解析模型/checkpointer/store 三件套（ticket 02：profile 分支用 profile 的 model_id）。"""
    if profile_spec is not None:
        model = model or _make_model(config, model_id=profile_spec.model_id)
    else:
        model = model or _make_model(config)
    checkpointer = checkpointer or InMemorySaver()
    store = store or InMemoryStore()
    return model, checkpointer, store


def _resolve_permissions(config, model, permission_state, profile_spec):
    """审批三分支裁决 + 六件依赖注入；返回 (interrupt_on, permission_state, deny_middleware)。"""
    if permission_state is not None:
        interrupt_on = build_permission_interrupts_from_state(permission_state)
    elif profile_spec is not None:
        # ticket 02: merge profile rules on top of config permissions;
        # setdefault keeps config rules winning for already-configured
        # deny tools (deny-wins refinement lands in ticket 05).
        # ticket 05: profile rules may only tighten config permissions
        # (deny-wins), and profile-scoped tools become gated as well
        # (fail-closed ask).
        base_permissions = merge_permissions_deny_wins(
            config.permissions,
            profile_spec.permission_extra_rules,
            profile_spec.tool_deny,
        )
        _extra = tuple(
            _k for _k in base_permissions if _k not in GATED_TOOLS and _k not in ("*", "heuristics")
        )
        interrupt_on, permission_state = build_permission_interrupts_extended(
            base_permissions,
            extra_tools=_extra,
            hooks=config.hooks,
            project_root=config.project_root,
        )
    else:
        interrupt_on, permission_state = build_permission_interrupts(
            config.permissions,
            hooks=config.hooks,
            project_root=config.project_root,
        )
    # #18: 裁决层依赖注入共享 permission state（纯 expand；三分支含外部
    # state 都汇到此处，model 在分支前已解析，profile 分支亦正确）。
    # #292: review_model = 专用裁决模型；未配 / 构造失败 → 已是主模型（同一对象）。
    review_model = _make_proxy_review_model(config, main_model=model)
    inject_proxy_review_deps(
        permission_state,
        config.proxy_review,
        review_model,
    )
    # #292: 专用裁决模型运行时不可用的回落引用 = 主模型（proxy_reviewer 在专用
    # 模型重试全败/输出不可解析时回落主模型 + 一次性告警）；未配专用模型 /
    # 构造失败已回落主模型 / 无主模型 → None（无回落可用，D7 fail-closed 不变）。
    permission_state[PROXY_REVIEW_FALLBACK_MODEL_KEY] = (
        model
        if review_model is not None and review_model is not model
        else None
    )
    # #52/#54: 三档判定层用户规则（jarvis.json proxy.safe_rules / danger_rules）
    # 注入共享 permission state（原样透传，None = 仅用 #53 内置两表）
    inject_proxy_rules(
        permission_state,
        config.proxy_safe_rules,
        config.proxy_danger_rules,
    )
    # #121 P2: execution-trust tier policy (config.proxy_tiers) into shared state
    inject_proxy_tiers(permission_state, config.proxy_tiers)
    inject_proxy_decide(permission_state, config.proxy_floor_patterns, config.proxy_neutral_as)
    # #176: 知识库真实盘路径注入共享 permission state（file_tools 地板判定用；
    # 未配置 vault = None = 不判 vault 区，零行为变化）
    inject_proxy_vault_root(permission_state, config.vault_path)
    deny_middleware = build_permission_deny_middleware(permission_state)
    return interrupt_on, permission_state, deny_middleware


def _build_guard_middlewares(config):
    """构造守卫层中间件（#181：dict 形态，键即消费名，不新增类）。"""
    deprecated_guard = DeprecatedPathMiddleware()
    from src.system_context_enforcer import SystemContextEnforcerMiddleware

    system_context_enforcer = SystemContextEnforcerMiddleware()
    vault_guard = VaultWriteGuardMiddleware(vault_path=config.vault_path)
    root = config.project_root
    inbox_snapshot = (
        InboxSnapshotMiddleware(root, config.vault_path)
        if config.vault_path is not None
        else None
    )
    # 媒体守卫：文本-only 模型下 deepagents 把二进制文件的 base64 媒体块塞进
    # ToolMessage，网关回传即 400「Unsupported content part」（整轮死亡）。
    # auto/off 自动降级为占位文本继续运行；model_image_input="on"（真多模态）不挂载。
    media_guard = None if config.model_image_input == "on" else MediaGuardMiddleware()
    # #144 模块 A：工具结果尺寸护栏（L1 read_file 大二进制预拦截 + L2 全工具结果截断）。
    # 无状态，一份实例共享主代理 + 全部子代理（media_guard 同款纪律）。
    # #348：L2 截断前全文落盘 .jarvis/tool-output/（与 execute 超限同目录同命名），
    # 标记行带路径，模型可 read_file 按需读。
    from src.tool_output import tool_output_dir

    _result_guard_vroots = {"/workspace/": str(root), "/memories/": str(config.memory_dir)}
    if config.vault_path is not None:
        _result_guard_vroots["/vault/"] = str(config.vault_path)
    result_guard = ToolResultGuardMiddleware(
        limit_kb=config.execution_tool_result_limit_kb,
        block_mb=config.execution_read_file_block_above_mb,
        path_roots=[str(root)],
        virtual_roots=_result_guard_vroots,
        dump_dir=str(tool_output_dir(root)),
    )
    return {
        "deprecated_guard": deprecated_guard,
        "system_context_enforcer": system_context_enforcer,
        "vault_guard": vault_guard,
        "inbox_snapshot": inbox_snapshot,
        "media_guard": media_guard,
        "result_guard": result_guard,
    }


def _sandbox_record_fields(record):
    """取沙箱事件账本字段（tier / cmd / evidence；evidence 空串归 None）。"""
    return (
        str(record.get("tier") or "N"),
        str(record.get("cmd") or ""),
        str(record.get("evidence") or "") or None,
    )


def _make_sandbox_sinks(permission_state):
    """构造软/硬沙箱两个写账 sink；返回 (_soft_sandbox_sink, _hard_sandbox_sink)。

    # #121 P4a 软沙箱：execute 前后「标记而非拦截」越界写；事件进 proxy
    # ledger（rule=soft-sandbox）。sink 在工具调用线程内写账：tid 用
    # current_turn_tid（ContextVar 优先、共享键回落，#89 同读法）。
    """
    from src.permissions import current_turn_tid, proxy_record_event

    def _emit(rule, record, outcome):
        if permission_state is None:  # 防御：该点结构上恒非 None（参数签名 dict | None）
            return
        tier, cmd, evidence = _sandbox_record_fields(record)
        proxy_record_event(
            permission_state,
            current_turn_tid(permission_state),
            tier,
            cmd,
            rule=rule,
            outcome=outcome,
            evidence=evidence,
        )

    def _soft_sandbox_sink(record):
        _emit("soft-sandbox", record, "越界标记")

    def _hard_sandbox_sink(record):
        # #126 P4b 硬沙箱：越界写 OS 层拦截（Windows Job 收容 / Linux Landlock+seccomp）；
        # 事件进 proxy ledger（rule=hard-sandbox）；平台不支持自动降级 P4a 软语义（AC#5）。
        _emit(
            "hard-sandbox",
            record,
            "OS层处置" if record.get("active") else "降级软语义",
        )

    return _soft_sandbox_sink, _hard_sandbox_sink


def _build_sandboxes(config, permission_state):
    """构造软/硬沙箱实例 + 硬 caps 注入共享 state；返回 (soft_sandbox, hard_sandbox)。"""
    from src.hard_sandbox import HardSandbox
    from src.soft_sandbox import SoftSandbox

    soft_sink, hard_sink = _make_sandbox_sinks(permission_state)
    soft_sandbox = SoftSandbox(
        config.project_root,
        tiers=config.proxy_tiers,
        ledger_sink=soft_sink,
    )
    sandbox_cfg = config.sandbox if isinstance(getattr(config, "sandbox", None), dict) else {}
    hard_sandbox = None
    if bool(sandbox_cfg.get("hard", True)):
        hard_sandbox = HardSandbox(
            config.project_root,
            write_roots=tuple(sandbox_cfg.get("write_roots") or ("project", "temp")),
            network_default_off=bool(sandbox_cfg.get("network_default_off", True)),
            network_whitelist=tuple(sandbox_cfg.get("network_whitelist") or ()),
            ledger_sink=hard_sink,
        )
    inject_hard_sandbox_state(
        permission_state,
        hard_sandbox.caps if hard_sandbox is not None else None,
    )
    return soft_sandbox, hard_sandbox


def _register_harness(config, profile_spec):
    """注册主模型（及 ticket 02：profile 模型若不同则追加）的 harness profile。

    #346: coding 模式走 _register_coding_harness（编码 suffix/覆盖/GP 禁用）；
    助手模式路径逐字不变（monkeypatch seam `_fake(name)` 单参调用兼容）。
    #358: config 透传给注册层解析用户档案（model.profiles 覆盖内置家族）。
    """
    if str(getattr(config, "mode", "assistant") or "assistant") == "coding":
        _register_coding_harness(config.model_id)
        if profile_spec is not None and profile_spec.model_id != config.model_id:
            _register_coding_harness(profile_spec.model_id)
        return
    _register_jarvis_harness(config.model_id, config=config)
    if profile_spec is not None and profile_spec.model_id != config.model_id:
        _register_jarvis_harness(profile_spec.model_id, config=config)


def _build_subagent_specs(config, guards, deny_middleware, mode: str = "assistant"):
    """构造子代理 spec：assistant = researcher / knowledge_keeper / 自定义；
    coding（#346）= explore / general（两种模式不混装，AC 硬约束）。"""
    if mode == "coding":
        # #346: coding 子代理面 = explore（只读搜索）+ general（多步执行）；
        # researcher/knowledge_keeper/自定义 agents 段不进 coding（不混装）。
        # 文件工具由 FilesystemMiddleware 供给；explore 写操作由
        # ExploreWriteGuard 权限层拦截（build_explore 内挂载）。
        return (
            build_explore(
                deny_middleware=deny_middleware,
                media_guard=guards["media_guard"],
                result_guard=guards["result_guard"],
            ),
            build_general(
                deny_middleware=deny_middleware,
                media_guard=guards["media_guard"],
                result_guard=guards["result_guard"],
            ),
            [],
        )
    search_tools = [
        make_quick_search_tool(config.tavily_key),
        make_search_tool(config.tavily_key),
        make_deep_search_tool(config.tavily_key),
    ]
    wiki_tools = make_wiki_tools(config.vault_path) if config.vault_path is not None else []
    rag_tool = None
    if config.vault_path is not None:
        rag_tool = make_semantic_search_tool(
            config.vault_path,
            config.memory_dir / "rag-index",
            base_url=config.rag_ollama_base_url,
            embed_model=config.rag_embed_model,
        )
    researcher = build_researcher(
        search_tools=search_tools,
        wiki_tools=wiki_tools,
        rag_tool=rag_tool,
        deny_middleware=deny_middleware,
        media_guard=guards["media_guard"],
        result_guard=guards["result_guard"],
    )
    knowledge_keeper = build_knowledge_keeper(
        deny_middleware=deny_middleware,
        project_root=config.project_root,
        vault_path=config.vault_path,
        media_guard=guards["media_guard"],
        result_guard=guards["result_guard"],
    )
    config_subagents = build_config_subagents(
        load_plugin_wiring(config).agents,
        default_deny_middleware=deny_middleware,
        media_guard=guards["media_guard"],
        result_guard=guards["result_guard"],
    )
    return researcher, knowledge_keeper, config_subagents


def _collect_memory_files(config, profile_spec):
    """收集 memory 文件清单（顶层 *.md 除 readme + 梦境知识 + ticket 02 profile 记忆目录）。"""
    memory_files = [
        str(f).replace("\\", "/")
        for f in sorted(config.memory_dir.glob("*.md"))
        if f.name.lower() != "readme.md"
    ]
    # tui-ux15: 梦境知识库（memory/dream/knowledge.md，顶层 glob 非递归）存在时显式补注入
    _dream_knowledge = config.memory_dir / "dream" / "knowledge.md"
    if _dream_knowledge.exists():
        memory_files.append(str(_dream_knowledge).replace("\\", "/"))
    # ticket 02: profile memory directories (global agent memory, task/
    # project namespaces); missing directories are skipped, *.md files
    # stay user-editable under the JARVIS home.
    if profile_spec is not None:
        for _mem_dir in profile_spec.memory_dirs:
            _mem_path = Path(_mem_dir)
            if _mem_path.is_dir():
                memory_files.extend(
                    str(f).replace("\\", "/")
                    for f in sorted(_mem_path.glob("*.md"))
                    if f.name.lower() != "readme.md"
                )
    return memory_files


# #345 第二步：index 模式索引条目的首行摘要长度上限
MEMORY_INDEX_SUMMARY_MAX = 60


def _memory_entry_path(entry: str) -> Path:
    """memory 清单条目 → 原生 Path（#366：禁止分隔符转换，唯一入口）。

    _collect_memory_files 条目统一为正斜杠形态；Windows pathlib 原生认 '/'、
    Linux '/' 即原生分隔符，两平台 Path(entry) 均正确。硬编码
    replace("/", "\\") 会在 Linux 把 posix 绝对路径变成含反斜杠的相对路径
    （读取失败 + 反斜杠污染索引文本，PR #366 Linux CI 退回根因）。
    """
    return Path(entry)


def _memory_virtual_path(config, entry: str) -> str:
    """索引展示路径：memory_dir 内 → /memories/<相对路径>；外（profile 记忆目录）→ posix 全路径。"""
    p = _memory_entry_path(entry)
    try:
        rel = p.resolve().relative_to(Path(config.memory_dir).resolve())
        return "/memories/" + rel.as_posix()
    except ValueError:
        return p.as_posix()


def _memory_first_line_summary(text: str) -> str:
    """首行标题/一句话摘要：首个非空行去 markdown 前缀（#/-/ *），截断到上限。"""
    for line in text.splitlines():
        s = line.strip().lstrip("#").lstrip("-* ").strip()
        if s:
            return s[:MEMORY_INDEX_SUMMARY_MAX] + ("…" if len(s) > MEMORY_INDEX_SUMMARY_MAX else "")
    return "（空文件）"


def build_memory_index_text(config: Config, memory_files: list[str]) -> str:
    """#345 第二步：memory 索引文本（index 模式缺省注入，替代全文常驻）。

    每文件一行「虚拟路径（N 字）：首行摘要」，尾部一行说明全文读取方式
    （read_file /memories/<文件名>）。空清单 → 空串（不注入该段）。
    dream 知识文件（memory/dream/knowledge.md）已在 _collect_memory_files
    清单内，随索引自然出现。
    """
    if not memory_files:
        return ""
    lines = ["## 长期记忆索引"]
    for entry in memory_files:
        vpath = _memory_virtual_path(config, entry)
        p = _memory_entry_path(entry)
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            lines.append(f"- {vpath}（读取失败）")
            continue
        lines.append(f"- {vpath}（{len(text)} 字）：{_memory_first_line_summary(text)}")
    lines.append("全文用 read_file 读：/memories/<文件名>（记忆目录外的文件按索引所示绝对路径）。")
    return "\n".join(lines)


def _build_backend_and_skills(config, profile_spec, soft_sandbox, hard_sandbox):
    """构造 CompositeBackend + skills 源清单（#08：一次构造共享）。"""
    backend = _make_backend(
        config,
        extra_skill_routes=profile_spec.skill_routes if profile_spec is not None else None,
        soft_sandbox=soft_sandbox,
        hard_sandbox=hard_sandbox,
    )  # #08: 构造一次，模型 backend 与 skills middleware 共享
    skills = list(
        dict.fromkeys(
            skill_virtual_sources(config)
            + (list(profile_spec.skill_vpaths) if profile_spec is not None else [])
        )
    )
    return backend, skills


def _apply_profile_tool_filter(tools: list, profile_spec) -> list:
    """profile tool allow/deny 过滤（ticket 02 语义：空 allow 清单 = 不受限，deny 永远移除）。

    #355: 抽出供 main_tools 与 file_tools（edit_file/grep 同名替换）共享同一治理面——
    file_tools 若在过滤之后才拼接进 tools=，会绕过 profile（restrictive allow 清单下
    edit_file/grep 漏进主代理清单）；两清单必须经过同一过滤，治理语义与 question 一致。
    """
    if profile_spec is None:
        return tools
    _tool_allow = profile_spec.tool_allow
    _tool_deny = set(profile_spec.tool_deny)
    return [
        t
        for t in tools
        if (not _tool_allow or getattr(t, "name", "") in _tool_allow)
        and getattr(t, "name", "") not in _tool_deny
    ]


def _build_main_tools(config, mcp_tools, permission_state, profile_spec, mode: str = "assistant", worktree_occupancy=None, jump_in_registry=None, audit_enabled: bool = True, audit_runner=None):
    """构造主代理工具清单（快搜 + MCP + /goal + worktree + 合并队列；ticket 02 allow/deny 过滤）。

    #346: coding 模式裁剪——quick_search 与 goal×5（#404 增 report_progress）不注入（编码任务干扰项），
    MCP 保留（用户自配可能与编码相关）；文件工具/execute/write_todos/task 由
    deepagents 后端与注册表供给（不在本函数），eval 经中间件槽位 exclude 剔除
    （_build_middleware_stack coding 分支）。
    #356: question 工具两模式都注入（仅主代理——build_agent 已把其从子代理
    default_tools 滤出，GP 不继承）。
    #377: worktree×3（create/list/remove）两模式都注入（并行开发隔离层；issue
    # 硬要求「主代理不受影响」由绑定语义保证，非工具面差异），同过 allow/deny。
    #379: 合并队列 + PR/CI 状态工具 ×5 两模式都注入（verify-SHA 绑定 / CI 全绿 /
    # HITL 确认红线全在 runner 内部；auto 档位与合并方法只读 config，工具面不
    # 暴露参数——档位只能用户显式写 jarvis.json）；ci_wait 通知走 jump_in 通道。
    #402: goal 工具完成审计两段式——audit_enabled/audit_runner 透传
    # build_goal_tools（runner 由 build_agent 构造，verify 包装器装配后挂入）。
    """
    main_tools: list = []
    if mode != "coding":
        main_tools.append(make_quick_search_tool(config.tavily_key))
    if mcp_tools:
        main_tools.extend(mcp_tools)
    # /goal model-side tools x5 (create_goal/complete_goal/get_goal/update_goal#28/report_progress#404), same injection site as MCP (one-time at startup, main agent only);
    # thread_id read from the shared permission_state reference at call time (streaming writes it at each turn start)
    if mode != "coding":
        from src.goal_tools import build_goal_tools

        main_tools.extend(
            build_goal_tools(
                permission_state,
                default_max_turns=config.goals_max_turns,
                audit_enabled=audit_enabled,
                audit_runner=audit_runner,
            )
        )
    # #356: structured question tool — assistant/coding both modes (issue requirement);
    # still subject to the profile allow/deny filter below (profile can deny it).
    from src.question_tool import build_question_tool

    main_tools.append(build_question_tool())
    # #377: worktree 生命周期工具 ×3 — assistant/coding both modes（并行开发
    # 隔离层；force 移除 HITL 确认走 doom 同款 interrupt payload）。
    from src.worktrees import build_worktree_tools

    main_tools.extend(
        build_worktree_tools(
            permission_state,
            config.project_root,
            occupancy=worktree_occupancy,
        )
    )
    # #379: 合并队列 + PR/CI 状态工具 ×5（pr_status/ci_wait/enqueue/list/run）——
    # assistant/coding 两模式都注入；auto 档位/合并方法/跳过策略只读 config
    # （jarvis.json merge_queue 段），工具面不暴露；ci_wait 通知走 jump_in 通道。
    from src.merge_queue import build_merge_queue_tools

    main_tools.extend(
        build_merge_queue_tools(
            permission_state,
            config.project_root,
            jump_in=jump_in_registry,
            auto=bool(getattr(config, "mq_auto", False)),
            merge_method=str(getattr(config, "mq_merge_method", "squash")),
            skip_independent=bool(getattr(config, "mq_skip_independent", False)),
            ci_timeout=float(getattr(config, "mq_ci_timeout", 3600.0)),
            verify_main_cmd=str(getattr(config, "mq_verify_main_cmd", "python scripts/check.py --fast")),
            poll_interval=float(getattr(config, "mq_poll_interval", 30.0)),
            poll_max_interval=float(getattr(config, "mq_poll_max_interval", 120.0)),
        )
    )
    # ticket 02: profile tool allow/deny filter（#355: 与 file_tools 共享 _apply_profile_tool_filter）。
    main_tools = _apply_profile_tool_filter(main_tools, profile_spec)
    return main_tools


def _flagged_skills(config, profile_spec):
    """manual-only skill 名集合（模型上下文过滤；ticket 03 扫 profile 层 roots）。"""
    _flagged = manual_only_skill_names(config)
    # ticket 03: profile tier roots (agent/project/task) may ship manual-only
    # skills too; scan their SKILL.md frontmatter and keep them out of the
    # model context as well (legacy user/project roots already covered above).
    if profile_spec is not None and profile_spec.skill_routes:
        from src.profile_skills import scan_manual_only

        _flagged = _flagged | scan_manual_only([fs for _vp, fs in profile_spec.skill_routes])
    return _flagged


def _build_compaction_middleware(model, backend, config, small_model=None):
    """#194 上下文压缩：仅非默认配置（keep_first / auto_compaction > 0）时构造钉头版。

    返回构造好的实例（注入 registry compaction 槽）或 None（默认配置 / 环境
    不可用 → warning 跳过、不影响启动）。同名 "SummarizationMiddleware" 经
    deepagents `_apply_custom_middleware` 原地替换原生压缩层（位置无关），
    不产生双层并存。
    """
    # dotdir: 上下文压缩改走 deepagents 自带 summarizer（被裁历史外置 .jarvis/conversation_history/ + ContextOverflowError 自愈）
    # keep-first：压缩时开头 keep_first_messages（默认 0）条消息逐字钉进 summary，
    # 中间段走 LLM 总结（src/context_compaction.py；0 = 纯上游行为）。
    # #194: 主代理 base 树已含原生 SummarizationMiddleware 层，默认配置不重复注入
    _auto_compaction = int(getattr(config, "auto_compaction", 0) or 0)
    _kf_raw = getattr(config, "keep_first_messages", 0)
    try:
        _keep_first = max(0, int(_kf_raw))
    except (TypeError, ValueError):
        _keep_first = 0
    # #360: 最近逐字保留条数（compaction.keep_recent，默认 6；与钉头并存）
    try:
        _keep_recent = max(1, int(getattr(config, "compaction_keep_recent", 6) or 6))
    except (TypeError, ValueError):
        _keep_recent = 6
    # #194: 非默认配置才注入钉头版（keep_first>0 / auto_compaction>0）。
    # 默认配置不注入 → 复用 deepagents 原生 SummarizationMiddleware 层为唯一压缩层
    # （净代码减法）；非默认版经 name 同名原地替换原生层，不产生双层并存。
    if _keep_first > 0 or _auto_compaction > 0:
        try:
            from src.context_compaction import build_compaction_middleware
            from src.tool_output import tool_output_dir

            # #360: 超长工具输出修剪的落盘目录（复用 #348 .jarvis/tool-output/；
            # 落盘失败/目录缺失时标记行降级，不阻塞压缩）
            return build_compaction_middleware(
                model,
                backend,
                keep_first=_keep_first,
                auto_compaction=_auto_compaction,
                keep_recent=_keep_recent,
                dump_dir=str(tool_output_dir(config.project_root)),
                summary_model=small_model,  # #363: 杂务小模型（None = 主模型照旧）
            )
        except Exception as exc:  # noqa: BLE001 环境不可用时跳过压缩，不影响启动
            logging.warning("上下文压缩中间件不可用，跳过: %s", exc)
    return None


def _build_middleware_stack(
    config,
    model,
    backend,
    guards,
    deny_middleware,
    permission_state,
    profile_spec,
    skills,
    jump_in_registry,
    mode: str = "assistant",
    small_model=None,
):
    """装配主代理中间件栈（ADR-0027 / #298：顺序契约单源化）。

    顺序/成员/状态性/条件 inclusion 全部收在 src/middleware_stack.py 注册表；
    本函数只做薄 adapter：构造需站点接线的实例 → 组 prepared dict → 调
    `build_middleware_stack("main", prepared)`。缺键 = 该槽跳过（guards 里的
    media_guard/inbox_snapshot None 值同此语义）。

    #346: coding 模式 exclude code_interpreter 槽（eval 工具面不进 coding 栈）；
    助手模式 exclude 为空集 = 栈逐槽不变。
    """
    from src.middleware_stack import build_middleware_stack
    from src.plan_mode import PlanModeMiddleware
    from src.resilience import DoomLoopMiddleware, StepBudgetMiddleware

    prepared: dict = {
        # #08 Plan/Act 模式闸门（与 deny_middleware 共享同一 permission_state 引用）
        "deny": deny_middleware,
        "plan_mode": PlanModeMiddleware(permission_state),
        "side_task_guard": SideTaskGuardMiddleware(permission_state),
        "step_budget": StepBudgetMiddleware(config.execution_max_steps),
        "doom_loop": DoomLoopMiddleware(
            on_streak=_goal_execute_failure_watch(),
            # #66: 拦截信号（同名同参精确命中连击 8）-> 目标自动暂停 pending flag
            on_block=_goal_doom_pause_watch(),
            # #406: 每执行调用观测 -> 无进展检测（同签名连击 + 文件变更旗）
            on_call=_goal_no_progress_watch(),
            #347: 共享权限状态——交互前端登记 doom_hitl 标记后达阈值走 HITL 询问
            permission_state=permission_state,
        ),
        # #08: manual-only skill（disable-model-invocation）不进模型上下文；仅主代理挂
        "jarvis_skills": _build_skills_middleware(backend, config, profile_spec, skills),
        "compaction": _build_compaction_middleware(model, backend, config, small_model),
        # ticket 05: profile workspace_only confines file tools to the profile workspace
        **({} if profile_spec is None or not profile_spec.workspace_only else {
            "workspace_file_guard": _build_workspace_file_guard(profile_spec),
        }),
        # tui-ux14 #04: 插队消息缓存——before_model 整批注入当前 thread 的排队消息（仅主代理）
        **({} if jump_in_registry is None else {
            "message_queue_jump_in": _build_jump_in_middleware(jump_in_registry, permission_state),
        }),
        # #359: 嵌套指令按需注入（instructions.nested 缺省开；off = 缺键 = 槽跳过 = 现状行为）
        **({} if not getattr(config, "instructions_nested", True) else {
            "nested_instructions": _build_nested_instructions_middleware(config, permission_state),
        }),
        # #357: 编辑后自动格式化 + 单文件检查反馈（execution.edit_feedback 缺省开；off = 缺键 = 槽跳过 = 现状行为）
        **({} if not getattr(config, "execution_edit_feedback", True) else {
            "edit_feedback": _build_edit_feedback_middleware(config),
        }),
        # guards dict 六件（#181 诚实 seam，_build_guard_middlewares 原样）：
        # result_guard / media_guard / inbox_snapshot / deprecated_guard /
        # system_context_enforcer / vault_guard（None 值 = 该槽跳过）
        **guards,
    }
    exclude = frozenset({"code_interpreter"}) if mode == "coding" else frozenset()
    return build_middleware_stack("main", prepared, exclude=exclude)


def _build_skills_middleware(backend, config, profile_spec, skills):
    """JarvisSkills 实例（backend+sources+flagged 站点接线；#08/ADR-0007）。"""
    from src.jarvis_skills import JarvisSkillsMiddleware

    return JarvisSkillsMiddleware(
        backend=backend,
        sources=skills,
        flagged=_flagged_skills(config, profile_spec),
    )


def _build_workspace_file_guard(profile_spec):
    """ticket 05: profile workspace_only 文件工具围栏实例。"""
    from src.file_guard import WorkspaceFileGuardMiddleware

    return WorkspaceFileGuardMiddleware(Path(profile_spec.workspace), block_read=True)


def _build_jump_in_middleware(jump_in_registry, permission_state):
    """tui-ux14 #04: 插队消息缓存中间件实例（仅主代理）。"""
    from src.jump_in_queue import MessageQueueJumpInMiddleware

    return MessageQueueJumpInMiddleware(jump_in_registry, permission_state)


def _build_nested_instructions_middleware(config, permission_state):
    """#359: 嵌套指令按需注入实例（仅主代理；台账落共享 permission_state 线程分片）。"""
    from src.nested_instructions import NestedInstructionsMiddleware

    return NestedInstructionsMiddleware(config, permission_state)


def _build_edit_feedback_middleware(config):
    """#357: 编辑反馈实例（仅主代理；无状态，config 构造后不变）。"""
    from src.edit_feedback import EditFeedbackMiddleware

    return EditFeedbackMiddleware(config)


def _build_system_prompt(config, profile_spec, memory_index_text: str = "", mode: str = "assistant"):
    """组装主 system prompt（基础 + #345 memory 索引段 + ticket 02 profile 后缀与冲突注记）。

    #346: coding 模式基础正文换 build_coding_main_prompt（编码环境块 + 编码
    提示词 + AGENTS.md 项目指令，#345 护栏继续生效）；memory 索引段与 profile
    后缀拼接逻辑两模式一致。
    #363: memory 索引段改传入 build_*_main_prompt 按稳定性排序落位
    （AGENTS.md 之后、环境块之前），不再整段追加在全文末尾。
    """
    if mode == "coding":
        system_prompt = build_coding_main_prompt(config=config, memory_index_text=memory_index_text)
    else:
        system_prompt = build_main_prompt(config=config, memory_index_text=memory_index_text)
    if profile_spec is not None:
        from src.profiles.spec import PROFILE_CONFLICT_NOTE

        system_prompt = (
            system_prompt + "\n" + profile_spec.prompt_suffix + "\n" + PROFILE_CONFLICT_NOTE
        )
    return system_prompt


def _attach_runtime_metadata(
    compiled,
    config,
    model,
    checkpointer,
    store,
    permission_state,
    mcp_tools,
    jump_in_registry,
    profile_spec,
    middleware,
    small_model=None,
    background_registry=None,
):
    """把 _jarvis_* 运行时元数据注入 compiled 对象（属性名即兼容契约）。

    消费者：streaming.force_handoff（_jarvis_model）、finalize_turn stat
    （_jarvis_checkpoint_warn_gb）、profile 快照（_jarvis_profile_snapshot）、
    中间件检视（_jarvis_middlewares）、/model 重建回落（_jarvis_rebuild_ctx）、
    scheduler autonomy（permission_state，getattr 读共享引用）。
    """
    # 步数上限强制交接（streaming.force_handoff）复用同一模型实例；
    # 不进 graph 状态，不污染历史。
    setattr(compiled, "_jarvis_model", model)
    # #144 模块 D：checkpoint 高水位阈值（finalize_turn stat 检查 + /doctor 展示；只报警不 GC）
    setattr(compiled, "_jarvis_checkpoint_warn_gb", config.execution_checkpoint_warn_gb)
    setattr(compiled, "_jarvis_profile_snapshot", profile_spec.snapshot if profile_spec is not None else None)
    setattr(compiled, "_jarvis_middlewares", middleware)
    # #363: 杂务小模型（压缩摘要/会话命名/梦境沉淀//compact 消费方 getattr 读；
    # 未配置 = None → 这些路径照走主模型）
    setattr(compiled, "_jarvis_small_model", small_model)
    # #111: /model 重建回落上下文（引用共享；live 切换不需要，重建路径用）
    setattr(compiled, "_jarvis_rebuild_ctx", model_switch.RebuildContext(
        config,
        checkpointer=checkpointer,
        store=store,
        permission_state=permission_state,
        mcp_tools=mcp_tools,
        jump_in_registry=jump_in_registry,
        profile_spec=profile_spec,
        # #364: 后台子代理注册表按引用透传（重建后在途任务与回调存活）
        background_registry=background_registry,
    ))
    # #364: 后台子代理注册表（前端/清理钩子 getattr 读；重建路径经
    # _jarvis_rebuild_ctx.background_registry 透传旧实例）
    setattr(compiled, "_jarvis_bg_registry", background_registry)
    # #149 工单 03: 定时任务 autonomy 执行——scheduler 经
    # getattr(agent, "permission_state") 读共享 state（prepare_proxy_state 置
    # proxy 档 / 断路器 / runs 审计），与 yolo/proxy 同一引用零重建语义。
    setattr(compiled, "permission_state", permission_state)


def build_agent(
    config: Config,
    model: BaseChatModel | None = None,
    checkpointer: BaseCheckpointSaver | None = None,
    store: BaseStore | None = None,
    permission_state: dict | None = None,
    mcp_tools: list | None = None,
    jump_in_registry=None,
    profile_spec=None,
    background_registry=None,
):
    """组装主代理。

    未传 model 时用 config 构造真实模型；checkpointer 默认 InMemorySaver
    （生产用 SqliteSaver，由调用方在 with 块内传入）。
    permission_state 由外部传入（如 main.py）时复用同一引用，保证
    always approve 等运行时修改与 deny middleware / when 谓词联动。
    mcp_tools 为 MCP server 加载出的额外工具（仅主代理），由调用方
    （如 main.py 经 src.mcps.load_mcp_tools）在启动时一次性注入。
    jump_in_registry 为插队消息缓存（src.jump_in_queue.JumpInRegistry）：非 None 时
    主代理挂 MessageQueueJumpInMiddleware（before_model drain 当前 thread 缓存注入），
    子代理不挂（无队列概念）；CLI 传恒空 registry 时零开销安全。
    #364: background_registry 为后台子代理注册表（src.background_subagents.
    BackgroundTaskRegistry）：缺省 None = 本次构建新建；重建路径（/model 回落、
    模式切换、GUI runtime）传旧实例 = 刷新绑定（在途任务与前端回调存活）。
    #181: 组装逻辑按职责拆为 16 个模块级私有 helper（零新增类）；
    调用顺序与 _jarvis_* 元数据契约同旧版一致。
    """
    # #204 W1/OBS6-V2：启动诊断卫生（幂等、进程级一次安装）
    from src.diagnostics_hygiene import (
        install_beta_warning_filters,
        install_langsmith_log_limits,
    )

    install_beta_warning_filters()
    install_langsmith_log_limits()

    # #346: 工作模式（jarvis.json 顶层 mode；getattr 兼容第三方构造的 Config 桩）
    mode = str(getattr(config, "mode", "assistant") or "assistant")

    model, checkpointer, store = _resolve_model_stores(
        config, model, checkpointer, store, profile_spec
    )
    # #363: 杂务小模型（jarvis.json model.small；未配置 → None，杂务照走主模型）
    small_model = _make_small_model(config)
    interrupt_on, permission_state, deny_middleware = _resolve_permissions(
        config, model, permission_state, profile_spec
    )
    guards = _build_guard_middlewares(config)
    _register_harness(config, profile_spec)
    researcher, knowledge_keeper, config_subagents = _build_subagent_specs(
        config, guards, deny_middleware, mode
    )
    # #376: 工作流角色子代理（dev/verify/merge，src/workflow_agents.py）——仅
    # assistant 模式；coding 子代理面冻结为 explore/general（#346 不混装硬约束）。
    # 角色配置（agents.<role>.model/prompt_extra）与自定义子代理同命名空间但语义
    # 不同：角色名保留（config_agents.RESERVED_AGENT_NAMES），build_config_subagents
    # 拒收同名条目，本处经 role_config 专读。模型构造失败 → 告警回落主模型（#292 范式）。
    workflow_specs = (
        build_workflow_specs(
            load_plugin_wiring(config).agents,
            deny_middleware=deny_middleware,
            media_guard=guards["media_guard"],
            result_guard=guards["result_guard"],
            model_factory=lambda model_id: _make_model(config, model_id=model_id),
        )
        if mode != "coding"
        else []
    )
    memory_files = _collect_memory_files(config, profile_spec)
    # #345 第二步：memory 注入模式——index（缺省：停用 memory= 全文注入，
    # 索引文本拼进 system prompt，全文由模型 read_file 按需读）；
    # full（逃生门）：恢复旧行为（deepagents memory= 全文常驻）。
    memory_arg: list | None = memory_files
    memory_index_text = ""
    if config.memory_inject != "full":
        memory_arg = None
        memory_index_text = build_memory_index_text(config, memory_files)
    soft_sandbox, hard_sandbox = _build_sandboxes(config, permission_state)
    backend, skills = _build_backend_and_skills(config, profile_spec, soft_sandbox, hard_sandbox)
    # 工具面冻结面清单：改此处工具装配必跑 tests/test_agent.py /
    # test_coding_mode.py / test_agent_profile_runtime.py / test_question_tool.py /
    # test_file_tools.py（RULES.md: agent-tool-surface-frozen）；历史教训：
    # #346 slash_policy / #348 middleware 注册表 / #355 工具清单三次同犯。
    # #377: worktree 占用表 + 生命周期 manager（工具面/注册表面/task 工具共享
    # 同一占用表——冲突可行动错误的唯一真源；manager 供 task 工具解析 issue 号/路径）
    from src.worktrees import WorktreeManager, default_occupancy

    _wt_occupancy = default_occupancy()
    _wt_manager = WorktreeManager(config.project_root, occupancy=_wt_occupancy)
    # #402: 完成审计独立化——verify 审计链 holder（wrap_subagents_with_hitl 之后挂入
    # verify 包装器；runner 调用时读取——goal 工具触发必在装配完成后）。
    # coding 模式无 goal 工具/工作流角色，holder 恒 None（不注入审计 runner）。
    audit_holder: dict = {"runnable": None}
    audit_enabled = bool(getattr(config, "goals_complete_audit", True))
    audit_runner = None
    if audit_enabled and mode != "coding":
        from src.goal_audit import build_verify_audit_runner

        audit_runner = build_verify_audit_runner(lambda: audit_holder["runnable"], config.project_root)
    main_tools = _build_main_tools(
        config, mcp_tools, permission_state, profile_spec, mode,
        worktree_occupancy=_wt_occupancy,
        jump_in_registry=jump_in_registry,
        audit_enabled=audit_enabled,
        audit_runner=audit_runner,
    )
    # #355: edit_file/grep 同名替换（容错匹配 + 正则），仅注入主代理 tools=——
    # file_tools 不进 default_tools（subagent_default_tools），子代理维持上游
    # FilesystemMiddleware 工具面，零泄漏。治理面：与 main_tools 同过 profile
    # allow/deny 过滤（_apply_profile_tool_filter），杜绝过滤后拼接绕过 profile。
    from src.file_tools import build_file_tools

    file_tools = _apply_profile_tool_filter(build_file_tools(backend), profile_spec)
    middleware = _build_middleware_stack(
        config,
        model,
        backend,
        guards,
        deny_middleware,
        permission_state,
        profile_spec,
        skills,
        jump_in_registry,
        mode,
        small_model=small_model,
    )
    system_prompt = _build_system_prompt(config, profile_spec, memory_index_text, mode)
    # #356: 子代理面滤掉 question——GP（general-purpose）spec 无 tools 键，
    # 经 default_tools 继承主代理全量工具（subagent_hitl._build_inner）；命名子
    # 代理（#287）均持显式白名单不受影响。子代理不直接问用户（issue 硬要求）。
    subagent_default_tools = [t for t in main_tools if getattr(t, "name", "") != "question"]
    wrapped = wrap_subagents_with_hitl(
        model=model,
        specs=[researcher, knowledge_keeper, *config_subagents, *workflow_specs],
        interrupt_on=interrupt_on,
        checkpointer=checkpointer,
        permission_state=permission_state,
        default_tools=subagent_default_tools,
        backend=backend,
        extra_middleware=[deny_middleware],
        include_default_gp=mode != "coding",  # #346: coding 子代理面 = explore/general
    )  # #98 ② 子代理共享 checkpointer 包装（审批可挂起/恢复）
    # #364: 后台子代理注册表 + task 工具扩展（background/resume_id）。代理工具同名
    # 替换上游 task（ToolNode 按名 dict 后注册者胜，模型清单与分发同时生效，
    # #355 file_tools 同机制）；background=false 且无 resume_id 时逐字委托捕获的
    # 上游工具（旧行为零漂移）。注册表重建路径按引用透传（刷新绑定，在途任务存活）。
    from src.background_subagents import (
        BackgroundTaskRegistry,
        build_task_tool,
        capture_subagent_middleware,
    )
    from src.subagent_hitl import SubAgentHitlWrapper

    bg_max = max(0, int(getattr(config, "subagent_max_background", 2)))
    bg_wrappers = {
        str(s["name"]): s["runnable"]
        for s in wrapped
        if isinstance(s, dict) and isinstance(s.get("runnable"), SubAgentHitlWrapper)
    }
    # #402: 挂入完成审计用 verify 包装器（audit_runner 调用时经 holder 读取；
    # coding 模式无 goal 工具，holder 保持 None）
    if mode != "coding":
        audit_holder["runnable"] = bg_wrappers.get("verify")
    if background_registry is None:
        background_registry = BackgroundTaskRegistry(
            max_background=bg_max,
            wrappers=bg_wrappers,
            checkpointer=checkpointer,
            jump_in_registry=jump_in_registry,
            permission_state=permission_state,
            worktree_occupancy=_wt_occupancy,
        )
    else:
        background_registry.update_bindings(
            wrappers=bg_wrappers,
            checkpointer=checkpointer,
            jump_in_registry=jump_in_registry,
            max_background=bg_max,
            permission_state=permission_state,
            worktree_occupancy=_wt_occupancy,
        )
    _orig_task_cell: dict = {}
    task_tool = build_task_tool(
        registry=background_registry,
        permission_state=permission_state,
        orig_tool_factory=lambda: _orig_task_cell.get("tool"),
        worktree_manager=_wt_manager,
    )

    # #364: task 同经 profile allow/deny 治理——与 main_tools/file_tools 同一治理面
    # （#355 教训：过滤后拼接绕过 profile，restrictive allow 清单下 task 漏进清单）。
    _task_tools = _apply_profile_tool_filter([task_tool], profile_spec)

    def _create():
        return create_deep_agent(
            model=model,
            backend=backend,
            subagents=wrapped,
            system_prompt=system_prompt,
            # #355: 同名替换上游 edit_file/grep（ToolNode 按名 dict 后注册者胜，
            # 模型清单与分发同时生效；名字不变 → 按名守卫链照常）。
            # #364: task 工具扩展（background/resume_id）同名替换，机制相同。
            tools=[*main_tools, *file_tools, *_task_tools],
            middleware=middleware,  # type: ignore[list-item]
            memory=memory_arg,
            interrupt_on=interrupt_on,  # HITL 审批（javis.json permissions）
            checkpointer=checkpointer,
            store=store,
            name="javis",
        )

    compiled, _sub_mw = capture_subagent_middleware(_create)
    # #364: 上游 task 工具 final 版（private_state_keys setter 重建后）入惰性格
    # （委托时解析）；description 逐字复制（HarnessProfile 覆盖后的最终描述）。
    _orig_tools = list(getattr(_sub_mw, "tools", None) or [])
    if not _orig_tools:
        raise RuntimeError("#364 装配失败：SubAgentMiddleware 无 task 工具（上游结构变化）")
    _orig_task_cell["tool"] = _orig_tools[0]
    task_tool.description = _orig_tools[0].description
    _attach_runtime_metadata(
        compiled,
        config,
        model,
        checkpointer,
        store,
        permission_state,
        mcp_tools,
        jump_in_registry,
        profile_spec,
        middleware,
        small_model=small_model,
        background_registry=background_registry,
    )
    return compiled

def create_jarvis(
    workspace: str | Path,
    checkpointer: BaseCheckpointSaver | None = None,
    *,
    model: BaseChatModel | None = None,
    store: BaseStore | None = None,
    env_overrides: dict[str, str] | None = None,
    permission_state: dict | None = None,
    mcp_tools: list | None = None,
    profile_id: str | None = None,
    task_id: str | None = None,
    project_id: str | None = None,
    session_id: str | None = None,
):
    """ADR-0012 headless public entry point: build the Jarvis main agent rooted at an explicit workspace.

    Contract (docs/adr/0012-headless-adapter-contract.md):
    - The workspace argument is the only directory parameter: the file backend and shell tool are
      rooted at this directory. The engine never does os.chdir / cwd discovery, so multiple
      concurrent sessions do not interfere with each other.
    - The checkpointer is injected by the caller (embedder, e.g. Local Dots, passes
      SqliteSaver("data/checkpoints.db")); task_id as thread_id; the caller owns the lifecycle
      and there is no module-level singleton checkpointer inside Jarvis.
    - Headless: no TUI (textual) imports; importable from the jarvis package public entry point
      without affecting the interactive path.
    - Required configuration keys (BASE_URL/API_KEY/MODEL_ID/TAVILY_KEY) come from
      env_overrides, or from the workspace's .env / the global ~/.jarvis fallback.
    """
    root = Path(workspace)
    if not root.is_dir():
        raise FileNotFoundError(f"workspace does not exist or is not a directory: {workspace}")
    config = load_config(project_root=root, env_overrides=env_overrides)
    if profile_id is None:
        return build_agent(
            config,
            model=model,
            checkpointer=checkpointer,
            store=store,
            permission_state=permission_state,
            mcp_tools=mcp_tools,
        )
    # ticket 02: profile path. Registry + bake imports stay inside this
    # branch so the default path keeps zero behavior difference.
    # ticket 07: ops observability (the legacy path above emits nothing).
    from src.profiles.observability import ops_event
    from src.profiles.registry import ProfileRegistry
    from src.profiles.schema import ProfileError
    from src.profiles.spec import bake_spec

    registry = ProfileRegistry(workspace=root, jarvis_json_agents=config.agents)
    try:
        loaded = registry.load(profile_id)
    except ProfileError as exc:
        ops_event("profile_validation_failed", profile_id=profile_id, error=str(exc)[:500])
        raise
    spec = bake_spec(
        config,
        loaded.profile,
        str(root),
        task_id=task_id,
        project_id=project_id,
        session_id=session_id,
        agents_md_text=loaded.agents_md_text,
    )
    ops_event(
        "profile_loaded",
        profile_id=spec.profile_id,
        profile_version=spec.profile_version,
        profile_hash=spec.profile_hash,
    )
    ops_event(
        "tools_resolved",
        profile_id=spec.profile_id,
        tool_allow_count=len(spec.tool_allow),
        tool_deny_count=len(spec.tool_deny),
    )
    return build_agent(
        config,
        model=model,
        checkpointer=checkpointer,
        store=store,
        permission_state=permission_state,
        mcp_tools=mcp_tools,
        profile_spec=spec,
    )
