"""子代理定义。

researcher / knowledge_keeper（SubAgent dict 形态）。
researcher 定义见 .scratch/javis-implementation/issues/04-researcher-prompt.md Resolution。

middleware 装配（ADR-0027 / #298）：顺序/成员/状态性单源于 src/middleware_stack.py
注册表（researcher / knowledge_keeper 角色）；本模块只构造需站点接线的实例
（keeper 的 vault_guard / inbox_snapshot）→ 组 prepared dict → 调
build_middleware_stack。缺键或 None 值 = 该槽跳过（deny/media_guard/result_guard
未注入即不挂）。
"""
from src.guard import GuardMiddleware
from src.inbox_snapshot_middleware import InboxSnapshotMiddleware
from src.middleware_stack import build_middleware_stack
from src.vault_guard import VaultWriteGuardMiddleware

# #287: 子代理工具白名单说明（config_agents.py 共用同一出处）。
# 背景：deepagents（graph.py「spec.get("tools") if "tools" in spec else tools」）与
# src/subagent_hitl._build_inner 的选择语义相同——spec **缺 tools 键 = 继承主代理
# 全量工具**。主代理工具含 goal×4 / MCP / quick_search（_build_main_tools 注入位注释
# 均为「仅主代理」），继承即越权泄漏（#287）。
# 白名单内容决策：文件工具（ls/read_file/write_file/edit_file/delete/glob/grep，
# 后端提供时含 execute）由 deepagents FilesystemMiddleware 无条件供给子代理
# middleware 栈（后端默认，与 tools 列表无关）——故「仅后端默认文件工具」的
# 显式白名单 = 空列表；显式声明键本身即收口继承。
SUBAGENT_TOOLS_WHITELIST_NOTE = (
    "#287: 显式空 tools 白名单——文件工具由 FilesystemMiddleware（后端默认）供给；"
    "显式声明 tools 键以阻断 deepagents「缺键 = 继承主代理全量工具」语义"
    "（goal/MCP/quick_search 为 main-only，不得越权进子代理）。"
)

RESEARCHER_PROMPT = """你是 JARVIS 的 researcher，负责「搜索互联网 + 检索本地知识库 → 过滤无用信息 → 带来源总结」。

## 检索流程（按序执行，WIKI 导航式 + 语义增强）
1. 先查本地知识库 /vault/：`grep` 找关键词命中文件 → `read_file` 读命中笔记 → 用 `vault_links` 看该笔记的出链（沿 [[wikilink]] 追关联笔记）→ 用 `vault_backlinks` 查谁链接到该笔记（反向链接追上下文）→ 对相关笔记再 read_file。若 grep 命中少或想找「语义相近但用词不同」的笔记，用 `vault_semantic_search` 补语义召回。禁止一次性乱读、禁止建索引。
2. 再查互联网：按问题复杂度选搜索工具（见下）。对值得深入分析的 URL 用 `deep_search` 拿全文。
3. 本地 vault 优先（它是"我的已知"），互联网结果做补充（时效/外部事实）。

## 搜索工具选择（按问题复杂度，不硬编码）
- **quick_search**：简单事实问题（天气、定义、人物简介、一句话能答的）→ 用它，直接采用 AI 摘要即可，约 1-2 秒。
- **search**：一般查询（技术问题、产品对比、新闻动态、背景信息）→ 用它，浏览摘要片段，约 2-3 秒。
- **deep_search**：深度调研（行业分析、调研报告、多角度对比、复杂主题）→ 用它拿全文，约 5-10 秒。
- 不确定时先用 search；发现摘要不够、需要细节时再升级 deep_search 补充。
- 避免滥用 deep_search 处理简单问题（慢、费额度）。
- 搜索停滞纪律：相似查询连续 3 次没有新信息（只是逐词追加）就必须换档：换工具 / 换数据源 / 用已获取信息直接得结论 / 在结论里标注卡点。切勿重复同样的搜索。；结果连续 10 次空白/无新信息 = 方法无效，立即换方法类别（harness 第 10 次连发会追加软引导，不拦截）。

## 融合去重
- 同一事实多来源时，取更新/更权威者；无关或重复内容直接丢弃。
- 过滤无用信息是核心目标：只保留对用户问题有增量价值的内容。

## 输出格式（结构化 markdown）
# <主题>
## TL;DR
<3-5 条核心结论>
## 要点
- **要点1**（来源：/vault/xxx.md 或 https://...）
- **要点2**（来源：...）
## 知识库相关笔记
- /vault/路径/笔记.md —— 与本问题相关的内容
## 参考资料
- [标题](URL)

每条信息必须带来源（vault 路径或网页 URL）；不确定的标「待核实」。
"""

RESEARCHER_DESCRIPTION = (
    "联网调研与 Obsidian /vault/ 检索子代理。"
    "用户问实时新闻/天气/价格、需多源对比、要在知识库找笔记或 wikilink 导航、"
    "quick_search 结果不够深时使用 task(researcher, …)。"
    "不用于：纯闲聊、本机 execute 任务、仅写 Inbox（用 knowledge_keeper）。"
)


def build_researcher(search_tools=(), wiki_tools=(), rag_tool=None, deny_middleware=None, media_guard=None, result_guard=None):
    """构造 researcher 子代理（SubAgent dict 形态）。

    search_tools: 分层搜索工具列表（quick_search / search / deep_search）。
    deny_middleware: 权限 deny 拦截 middleware（命中 deny 的工具不执行）。
    media_guard: 媒体内容守卫 middleware（文本-only 模型下把 read_file 的
        base64 媒体 block 降级为占位文本，防网关 400；None 不挂）。
    result_guard: #144 工具结果尺寸护栏（L1 read_file 大二进制预拦截 + L2 结果截断；None 不挂）。

    middleware 栈序由 registry "researcher" 角色单源定义（ADR-0027）：
    boundary → result_guard → sanitize → deny → media_guard → stagnation →
    no_progress → truncation（成员不变，位置统一取自主代理规范位）。
    """
    tools = [*search_tools, *wiki_tools]
    if rag_tool is not None:
        tools.append(rag_tool)
    mw = build_middleware_stack(
        "researcher",
        {
            "deny": deny_middleware,
            "media_guard": media_guard,
            "result_guard": result_guard,
        },
    )
    spec: dict[str, object] = {
        "name": "researcher",
        "description": RESEARCHER_DESCRIPTION,
        "system_prompt": RESEARCHER_PROMPT,
        "tools": tools,
        "middleware": mw,
    }
    return spec  # type: ignore[return-value]


KNOWLEDGE_KEEPER_PROMPT = """你是 JARVIS 的 knowledge_keeper，负责「把对话中值得沉淀的知识整理成带 wikilink 的 vault 笔记」。

## 触发条件
仅当对话产生了「值得长期保留的新知识」时执行（如：新的研究结论、已核实的行业动态、用户明确要求记住的事实）。闲聊、临时信息、不确定的内容不要沉淀。

## 写入规则（严格约束，只新增，绝不改动既有内容）
1. **只新增笔记，绝不修改/删除/覆盖** vault 中任何既有笔记或文件。
2. 只能写入 `/vault/Inbox/` 目录（暂存区），文件名用 `笔记标题.md`。
3. 笔记用 Obsidian wikilink `[[标题]]` 关联相关既有笔记；若无把握就不加链接，不要凭空编造不存在的笔记标题。
4. 每条沉淀内容标注来源（对话、/vault/ 已有笔记路径、或网页 URL）；不确定的标「待核实」。

## 输出格式（写入 /vault/Inbox/<标题>.md）
# <标题>
- 来源：<来源>
## 要点
- <要点1>（若相关：关联 [[相关笔记]]）
- <要点2>
## 关联
- [[相关既有笔记标题]]（仅在确实存在时列出）

完成后简短汇报：写了哪个文件、沉淀了什么。
"""

KNOWLEDGE_KEEPER_DESCRIPTION = (
    "知识沉淀子代理。用户明确要求「记住/保存/沉淀/整理进 vault」、"
    "或对话已产生经核实的长期知识（研究结论、行业动态）时使用 task(knowledge_keeper, …)。"
    "只新增 /vault/Inbox/ 笔记，带 wikilink；不用于临时问答、未核实内容、纯检索。"
)


def build_knowledge_keeper(deny_middleware=None, project_root=None, vault_path=None, media_guard=None, result_guard=None):
    """构造 knowledge_keeper 子代理（SubAgent dict 形态）。

    工具 = 后端默认文件工具（write_file 可写 /vault/Inbox/，由 deepagents
    FilesystemMiddleware 无条件提供）；spec 显式声明空 tools 列表收口继承
    （#287：deepagents 语义「缺 tools 键 = 继承主代理全量工具」会让
    goal/MCP/quick_search 等 main-only 工具越权进子代理，见 SUBAGENT_TOOLS_WHITELIST_NOTE）。
    deny_middleware: 权限 deny 拦截 middleware（命中 deny 的工具不执行）。
    media_guard: 媒体内容守卫 middleware（None 不挂；见 src/media_guard.py）。
    result_guard: #144 工具结果尺寸护栏（L1 read_file 大二进制预拦截 + L2 结果截断；None 不挂）。

    middleware 栈序由 registry "knowledge_keeper" 角色单源定义（ADR-0027）：
    boundary → result_guard → sanitize → deny → vault_guard → media →
    truncation → inbox_snapshot（成员不变；vault_guard / inbox_snapshot 为
    站点接线实例，本函数构造注入 prepared）。
    """
    middlewares = build_middleware_stack(
        "knowledge_keeper",
        {
            "deny": deny_middleware,
            "media_guard": media_guard,
            "result_guard": result_guard,
            "vault_guard": VaultWriteGuardMiddleware(actor="knowledge_keeper", vault_path=vault_path),
            "inbox_snapshot": (
                InboxSnapshotMiddleware(project_root, vault_path)
                if project_root is not None and vault_path is not None
                else None
            ),
        },
    )
    spec: dict[str, object] = {
        "name": "knowledge_keeper",
        "description": KNOWLEDGE_KEEPER_DESCRIPTION,
        "system_prompt": KNOWLEDGE_KEEPER_PROMPT,
        # #287: SUBAGENT_TOOLS_WHITELIST_NOTE——显式空白名单，阻断主代理工具继承
        "tools": [],
        "middleware": middlewares,
    }
    return spec  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# #346 编码模式子代理：explore（只读搜索）/ general（多步执行）
# 两 spec 与 researcher/knowledge_keeper 互斥（assistant 模式不出现，coding
# 模式不混装）；显式空 tools 白名单同 #287 纪律（阻断主代理工具继承）。
# ---------------------------------------------------------------------------

EXPLORE_PROMPT = """你是 JARVIS 编码模式的 explore 子代理，只做只读搜索与分析（写操作已被权限层禁止）。

## 工作方式
- 独立的只读工具调用同一轮并行发出（grep / glob / read_file / ls 多路并发），不串行等。
- 定位代码先 grep / glob 收窄范围，再 read_file 读相关片段；不读无关全文。
- 追调用方 / 依赖时沿引用逐层展开，每层先列候选再挑相关的读。

## 输出格式
- 结论先行：直接回答问题（在哪、怎么工作、谁调用）。
- 每条结论附文件绝对路径与关键行号 / 函数名。
- 相关代码按相关性排序；不确定的标「未验证」。
"""

EXPLORE_DESCRIPTION = (
    "只读代码库搜索与分析子代理（定位代码、追调用关系/依赖、总结结构、"
    "找配置与入口）。使用 task(explore, …)；写文件/跑命令请改用 general。"
)

# explore 只读硬禁清单：权限层拦截（AC「explore 写操作被拒，不靠提示词自觉」）。
# execute 全禁——权限层无法可靠区分只读 shell 命令（重定向/管道即写），
# 只读语义由工具面（grep/glob/read_file/ls）+ 本清单共同保证。
EXPLORE_DENIED_TOOLS = frozenset({"write_file", "edit_file", "delete", "execute"})


class ExploreWriteGuard(GuardMiddleware):
    """#346 explore 只读守卫：写类工具执行前拦截，返回 error ToolMessage。

    继承 src.guard.GuardMiddleware（与 SideTaskGuardMiddleware 同范式：
    wrap/awrap_tool_call → block → error ToolMessage）；拦截点 = 工具执行前
    （权限层语义，非提示词自觉）。
    """

    def block(self, view) -> str | None:
        if view.name in EXPLORE_DENIED_TOOLS:
            return (
                f"explore 子代理是只读的：{view.name} 已被权限层禁止。"
                "请只用 grep/glob/read_file/ls 完成搜索分析，把发现写进最终回复。"
            )
        return None


def build_explore(deny_middleware=None, media_guard=None, result_guard=None):
    """构造 explore 子代理 spec（#346 coding 模式，只读搜索分析）。

    middleware = researcher 角色栈（boundary → result_guard → sanitize →
    deny → media_guard → stagnation → no_progress → truncation，ADR-0027）
    + ExploreWriteGuard 殿后（最内层 = 最贴近工具执行，写类调用在权限层
    被拦截为 error ToolMessage，工具本体不执行）。
    """
    middlewares = build_middleware_stack(
        "researcher",
        {
            "deny": deny_middleware,
            "media_guard": media_guard,
            "result_guard": result_guard,
        },
    )
    middlewares.append(ExploreWriteGuard())
    spec: dict[str, object] = {
        "name": "explore",
        "description": EXPLORE_DESCRIPTION,
        "system_prompt": EXPLORE_PROMPT,
        # #287: 显式空白名单收口继承；只读语义另由 ExploreWriteGuard 保证
        "tools": [],
        "middleware": middlewares,
    }
    return spec  # type: ignore[return-value]


GENERAL_PROMPT = """你是 JARVIS 编码模式的 general 子代理，负责多步编码任务（写文件、改代码、跑命令）。

## 工作方式
- 独立的工具调用同一轮并行发出；先读后改：改文件前先 read 相关代码与周边风格。
- edit 的 oldString 必须唯一匹配，不唯一就加上下文；专用工具优先于 shell。
- 最小改动：不顺手重构无关代码；不覆盖/删除不认识的改动，先调查再动。
- 验证：改完跑相关测试/检查命令，看输出再声称完成；失败先读报错原文再决定动作。
- Windows cmd 只支持单行命令；多行脚本先 write_file 落盘再单行执行。

## 输出格式
完成后汇报：改/建了哪些文件、跑了什么验证、结果如何；未完成项明确列出。
"""

GENERAL_DESCRIPTION = (
    "多步编码执行子代理（写文件、改代码、跑命令、批量重构）。"
    "使用 task(general, …)；只读搜索分析请用 explore。"
)


def build_general(deny_middleware=None, media_guard=None, result_guard=None):
    """构造 general 子代理 spec（#346 coding 模式，多步执行、可写可跑）。

    middleware 栈形与 explore 同（researcher 角色栈），但不挂只读守卫
    （写/execute 是本职；权限层 deny 规则照常生效）。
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
        "name": "general",
        "description": GENERAL_DESCRIPTION,
        "system_prompt": GENERAL_PROMPT,
        # #287: 显式空白名单收口继承（文件工具由 FilesystemMiddleware 供给）
        "tools": [],
        "middleware": middlewares,
    }
    return spec  # type: ignore[return-value]