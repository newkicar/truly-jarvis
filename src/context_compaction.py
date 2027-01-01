"""上下文压缩（keep-first + 结构化摘要）：deepagents 原生 SummarizationMiddleware 的"钉住开头"子类。

deepagents 的压缩 = 触发阈值达到后，把旧消息交给 LLM 生成 summary，summary 替换旧消息，
被裁历史外置到 backend 的 conversation_history/{session_id}.md。

上游行为的一个已知缺陷：summary 里不包含对话开头的原文——开头的任务描述/约定如果落在
被裁区间里，就只剩 LLM 转述，逐字保真度丢失。本模块的子类在 summary 生成时把开头
keep_first 条消息（默认 0 即不钉；keep_first>0 才逐字钉开头 N 条）**逐字**（XML 序列化）钉进 summary 文本，中间段仍走上游
LLM 总结。

#360 压缩形态（对标 OpenCode compaction.ts）：
1. 结构化摘要——summary prompt 固定为七节模板（## Objective / ## Requirements /
   ## Decisions / ## Work State（### Completed/### Active/### Blocked）/ ## Next Move /
   ## Relevant Files / ## Important Context），章节标题英文、内容语言跟随会话；摘要返回后
   校验节齐全（missing_sections），缺节发一次 nudge 纠正（NUDGE_PROMPT，对话形式重试一次），
   仍不合格接受原文并日志留痕——不阻塞会话、不无限重试。
2. 二次压缩（update 模式）——旧摘要（HumanMessage，lc_source=summarization）提取内部文本
   进 <previous_summary> 作合并输入，合并规则要求新历史优先、对账 Work State 与 Next Move；
   旧摘要落在钉头段仍逐字钉住（链式传播不变），落在中间段则从 XML 排除（避免双份输入）。
3. 工具输出修剪——被摘要区间的超长工具结果只留头尾+落盘路径（复用 #348 落盘，见
   _trim_tool_results）；工具调用参数（文件路径、命令）完整保留进摘要输入——工厂禁用上游
   截参数（truncate_args_settings=None），让摘要能准确写出「改动过的文件」。

链式传播：第二次压缩时，上一条 summary（HumanMessage，lc_source=summarization）本身成为
新的 head 候选，其中钉住的更早原文随 head 再次逐字传播——首条原文在整个压缩链中不丢。

#363 杂务小模型：工厂接受 summary_model（jarvis.json model.small）——配置后摘要调用
优先走它（with_retry 包装与上游 _summary_model 同法），调用失败告警回落主模型；
未配置 = 旧行为（仅主模型）。self.model 恒为主模型（trigger 推导/profile 缺省不变）。

#403 压缩钉住目标：摘要生成后，若本会话有在途目标（active/paused/blocked，GOAL_PIN_STATUSES），
由 harness 注入固定「Goal」段（goals.goal_compaction_section，不经模型改写；与模型生成的
Objective 节不一致时以固定段为准——段内说明写明）；thread 上下文取 turn 入口 ContextVar
（与 jump_in_queue/permissions 同源），只读 goals.json，不写新存储。注入成功同时置
goals.note_compaction 旗，after_turn 出压缩后首轮续跑输入时消费（附目标状态与已完成条目
提醒，防重做）。无目标/终态/读取异常 → 摘要原样返回（零变化 fail-safe）。

行为开关：
- keep_first=0 或待裁列表为空 → 空列表占位文案与上游一致（"No previous conversation history."，
  不调 LLM）；
- 中间段 trim 后为空 → 上游占位 "Previous conversation was too long to summarize."（不调 LLM）。

风险记录：本模块覆写的钩子（_create_summary/_acreate_summary）与上游私有 _lc_helper 委托绑定，
#360 起还直接使用 _lc_helper._summary_model（with_retry 包装，重试语义随 langchain 版本走）与
_lc_helper._trim_messages_for_summary（摘要输入 token 预算），deepagents/langchain 升级若改委托
结构或这些私有方法，需同步调整（单测 pin 住当前行为）。
"""

from __future__ import annotations

import logging
import re
from typing import Any

from deepagents.middleware.summarization import (
    SummarizationMiddleware,
    compute_summarization_defaults,
)
from langchain.agents.middleware.internal_call_transformer import internal_call_metadata
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    ToolMessage,
    get_buffer_string,
)

from src.tool_output import dump_tool_output

logger = logging.getLogger(__name__)

# 上游对空列表/trim 后为空的占位文案（与 langchain LC 侧行为一致，直接复用文案）
_EMPTY_HISTORY_PLACEHOLDER = "No previous conversation history."
_TOO_LONG_PLACEHOLDER = "Previous conversation was too long to summarize."

# #360: compaction.keep_recent 缺省值（最近逐字保留的消息条数）
_DEFAULT_KEEP_RECENT = 6

# #360: 摘要输入的工具输出修剪阈值（字符）——被摘要区间的超长工具结果只留
# 头尾 + 落盘路径（复用 #348 落盘），替代上游截断工具调用参数（参数完整
# 保留，工厂 truncate_args_settings=None）。风格对齐 resilience.ToolResultGuard。
_TRIM_TOOL_RESULT_LIMIT = 8000
_TRIM_HEAD_CHARS = 3000
_TRIM_TAIL_CHARS = 3000
_TRIM_MARKER = "\n\n…（工具输出过长，中间已省略）…\n\n"
_TRIM_NOTE_DUMPED = "\n\n完整内容已落盘：{path}——用 read_file 按需读（offset/limit 分页）"
_TRIM_NOTE_FAILED = "\n\n落盘失败（目录不可写），仅头尾可用"
_TRIM_NOTE_NO_DIR = "\n\n未配置落盘目录，仅头尾可用"

# ---------------------------------------------------------------------------
# #360 七节结构化摘要模板。章节标题保留英文（与 OpenCode compaction.ts 一致，
# 便于以后对照与解析），内容语言跟随会话。模板骨架与两套规则在首次压缩与
# update（二次压缩）prompt 间共享，避免双份漂移。
# ---------------------------------------------------------------------------

_TEMPLATE_SKELETON = """\
严格按以下章节输出（标题逐字使用，不得省略、不得改名、不得合并；章节内容为空时写「无」）：

## Objective
- 一两句：用户要达成什么
## Requirements
- 用户给的约束/偏好/范围边界；无则 (none)
## Decisions
- 已做的决定及原因；无则 (none)
## Work State
### Completed
### Active
### Blocked
## Next Move
1. 有序的下一步动作
## Relevant Files
- `路径`: 为什么重要（最多 15 个，按重要性排，不要罗列每个读过/改过的文件）
## Important Context
- 下一个 agent 不知道就没法继续、且自己查不到的事实"""

_RULES = """\
摘要规则：
- 每节简洁：单行短句 bullet，不要散文段落、不要嵌套列表。
- 能从代码/文件自己查到的信息可以省略；精确标识符必须原样保留：文件路径、符号名、命令、错误原文、URL、issue/PR 编号、commit SHA。
- 只带走未回答/待行动的用户问题，已被后续对话解决的不重复；带走时保留原话。
- 保留工作流状态：改动是未提交/已提交/已推送/评审中/已合并，必须写清。
- 不提摘要过程本身，不说"上下文已压缩"。
- 不复述 AGENTS.md 等指令文件内容（下一轮会重新注入当前版本），只总结用户与助手说过、做过的事。"""

_MERGE_RULES = """\
合并规则（update 模式，二次压缩）：
- 新历史优先于旧摘要；旧信息除非被新历史明确推翻/解决/过期，否则保留；不再相关的可以删。
- 对账 Work State 与 Next Move：已完成的移出 Active，已解决的 blocker 和已回答的问题删除，未决的保留。
- 只输出更新后的章节，不复述旧摘要的包装标记。"""

JARVIS_COMPACT_PROMPT = (
    "你是会话摘要器。把 <messages> 中的对话压缩成一份结构化交接摘要，供下一个接手的 agent 继续工作。\n\n"
    + _TEMPLATE_SKELETON
    + "\n\n"
    + _RULES
    + "\n\n<messages>\n{messages}\n</messages>\n"
)

JARVIS_COMPACT_UPDATE_PROMPT = (
    "你是会话摘要器。这是对已有摘要的更新（二次压缩）：把 <previous_summary> 中的旧摘要与 "
    "<messages> 中的新对话合并成一份更新后的结构化交接摘要。\n\n"
    + _TEMPLATE_SKELETON
    + "\n\n"
    + _RULES
    + "\n\n"
    + _MERGE_RULES
    + "\n\n<previous_summary>\n{previous_summary}\n</previous_summary>\n\n<messages>\n{messages}\n</messages>\n"
)

# 摘要必须齐的节标题（七节 + Work State 三子节；nudge 校验口径，按整行精确匹配）
_REQUIRED_HEADINGS = (
    "## Objective",
    "## Requirements",
    "## Decisions",
    "## Work State",
    "### Completed",
    "### Active",
    "### Blocked",
    "## Next Move",
    "## Relevant Files",
    "## Important Context",
)

# 缺节时的一次性纠正提示（issue #360 规定文案；对话形式 = 原 prompt + 初稿 + 本条）
NUDGE_PROMPT = "上一条没按模板填，不要调用工具，按确切章节标题重写"

# 旧摘要的两种包装形态（deepagents _build_new_messages_with_path / langchain _build_new_messages）
_SUMMARY_WRAPPED_RE = re.compile(r"<summary>\n?(.*?)\n?</summary>", re.DOTALL)
_SUMMARY_NOFILE_PREFIX = "Here is a summary of the conversation to date:"


def missing_sections(text: str) -> list[str]:
    """返回缺失的节标题列表（strip 后整行精确匹配；#360 nudge 校验口径）。"""
    lines = {line.strip() for line in (text or "").splitlines()}
    return [heading for heading in _REQUIRED_HEADINGS if heading not in lines]


def _message_text(msg: Any) -> str:
    """消息纯文本（str 原样；block 列表拼 text 块；其余 str()）。"""
    content = getattr(msg, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        return "\n".join(part for part in parts if part)
    return str(content)


def _extract_summary_text(msg: Any) -> str:
    """从旧摘要消息取摘要正文（剥两种上游包装形态；不识别时原样全文返回）。"""
    content = _message_text(msg)
    match = _SUMMARY_WRAPPED_RE.search(content)
    if match:
        return match.group(1).strip()
    if content.startswith(_SUMMARY_NOFILE_PREFIX):
        return content[len(_SUMMARY_NOFILE_PREFIX) :].strip()
    return content.strip()


def _wrap_summary_model(model: Any) -> Any:
    """#363: 给注入的小模型套 with_retry（与上游 _summary_model 同重试语义）。

    无 with_retry 方法的 fake、或包装失败 → 原样返回（小模型本体仍可用，不阻塞压缩）。
    """
    with_retry = getattr(model, "with_retry", None)
    if not callable(with_retry):
        return model
    try:
        return with_retry()
    except Exception:  # noqa: BLE001 - 包装失败降级用原对象
        return model


# ---------------------------------------------------------------------------
# #403 压缩钉住目标：摘要生成后 harness 注入固定「Goal」段（见模块 docstring）。
# 状态读取只读 goals.json；thread 上下文 = turn 入口 ContextVar（streaming 回合
# 入口 set_current_thread_id，Pregel pool 任务经 copy_context 继承——与
# jump_in_queue/permissions 取 thread 的同一条通道）。
# ---------------------------------------------------------------------------


def _resolve_pinnable_goal() -> Any:
    """只读解析当前 turn 线程的在途目标（active/paused/blocked）；解析不到 → None。

    无线程上下文 / 无目标 / 终态（budget_limited/complete）→ None（零变化路径）；
    任何读取异常 → None（fail-safe，不阻塞压缩）。
    """
    try:
        from src import goals as goals_mod
        from src.jump_in_queue import get_current_thread_id

        tid = get_current_thread_id()
        if not tid:
            return None
        goal = goals_mod.goal_status(thread_id=str(tid))
        if goal is None or goal.status not in goals_mod.GOAL_PIN_STATUSES:
            return None
        return goal
    except Exception:  # noqa: BLE001 - 目标读取失败不阻塞压缩
        logger.warning("#403 目标状态读取失败，跳过 Goal 段注入", exc_info=True)
        return None


def _strip_goal_section(text: str) -> str:
    """#403: 从旧摘要文本剥除先前 harness 注入的 Goal 段（该段恒在摘要末尾）。

    二次压缩（update 模式）的合并输入不携带旧 harness 段——harness 每次重新注入
    最新状态，避免旧段经模型转述漂移；模型生成正文不受影响。无标记/剥除异常 →
    原样返回（零变化）。
    """
    try:
        from src.goals import GOAL_PIN_SECTION_HEADING

        pattern = r"\n*" + re.escape(GOAL_PIN_SECTION_HEADING) + r"\n.*\Z"
        return re.sub(pattern, "", text, flags=re.DOTALL).rstrip()
    except Exception:  # noqa: BLE001 - 剥除失败降级为携带旧段（不阻塞压缩）
        logger.warning("#403 旧 Goal 段剥除失败，携带进合并输入", exc_info=True)
        return text


class KeepFirstCompactionMiddleware(SummarizationMiddleware):
    """压缩时钉住开头 keep_first 条消息（逐字进 summary，不经 LLM）+ #360 七节结构化摘要。

    触发、切点、外置备份、事件模型全部继承 deepagents 原生实现，本类只覆写
    summary 生成钩子（sync/async 两条 wrap_model_call 路径）：中间段走七节模板
    + nudge 校验；二次压缩进 update 模式（旧摘要内部文本作合并输入）。
    """

    def __init__(
        self,
        model: Any,
        *,
        backend: Any,
        keep_first: int = 0,
        dump_dir: str | None = None,
        summary_model: Any = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(model, backend=backend, **kwargs)
        try:
            keep_first = int(keep_first)
        except (TypeError, ValueError):
            keep_first = 0
        self.keep_first = max(0, keep_first)
        # #360: 超长工具输出落盘目录（None = 修剪但不落盘，标记行不含路径）
        self.dump_dir = dump_dir
        # #363: 杂务小模型——配置后摘要调用优先走它，失败回落主模型。
        # _lc_helper._summary_model 是 with_retry 包装后的主模型（langchain 建），
        # 原样留存作回落目标；self.model 恒为主模型（trigger/profile 缺省不变）。
        self._main_summary_model = self._lc_helper._summary_model
        self._small_summary_model = (
            _wrap_summary_model(summary_model) if summary_model is not None else None
        )

    @property
    def name(self) -> str:
        """#194: 与原生压缩层同名，经 deepagents `_apply_custom_middleware` 原地替换。

        上游子类回落 `type(self).__name__` (“KeepFirstCompactionMiddleware”)，与主代理 base 树里的
        原生 `SummarizationMiddleware` 层名不匹配 → 被 append 而非替换，
        双层自动压缩并存（#191 事故放大面）。显式返回原生层名
        = 注入即替换，每个需压缩 agent 的压缩层恒为单层。
        """
        return "SummarizationMiddleware"

    # ---------------------------------------------------------------- 钩子

    def _create_summary(self, messages_to_summarize: list[AnyMessage]) -> str:
        """结构化摘要生成（sync wrap_model_call 路径）。"""
        head, middle, old_summary = self._partition_for_summary(messages_to_summarize)
        if not middle:
            middle_text = old_summary if old_summary is not None else _EMPTY_HISTORY_PLACEHOLDER
        else:
            middle_text = self._summarize_middle(middle, old_summary)
        summary = self._compose_pinned_summary(head, middle_text) if head else middle_text
        return self._pin_goal_section(summary)

    async def _acreate_summary(self, messages_to_summarize: list[AnyMessage]) -> str:
        """结构化摘要生成（async wrap_model_call 路径，与 offload 并发）。"""
        head, middle, old_summary = self._partition_for_summary(messages_to_summarize)
        if not middle:
            middle_text = old_summary if old_summary is not None else _EMPTY_HISTORY_PLACEHOLDER
        else:
            middle_text = await self._asummarize_middle(middle, old_summary)
        summary = self._compose_pinned_summary(head, middle_text) if head else middle_text
        return self._pin_goal_section(summary)

    # ------------------------------------------------------------ 内部工具

    def _partition_for_summary(
        self, messages_to_summarize: list[AnyMessage]
    ) -> tuple[list[AnyMessage], list[AnyMessage], str | None]:
        """(钉头段, 待摘要中间段, 旧摘要内部文本|None)。

        旧摘要（lc_source=summarization）取最后一条的内部文本作 previous_summary：
        落在中间段时从 XML 排除（避免与 previous_summary 双份输入）；落在钉头段时
        仍逐字钉住（链式传播语义不变）。
        """
        messages = list(messages_to_summarize)
        head, middle = messages[: self.keep_first], messages[self.keep_first :]
        old_summary = None
        for msg in messages:
            if self._is_summary_message(msg):
                old_summary = _extract_summary_text(msg)
        if old_summary is not None:
            # #403: 合并输入不携带先前 harness 注入的 Goal 段（harness 每次重注最新状态）
            old_summary = _strip_goal_section(old_summary)
        kept_middle = [msg for msg in middle if not self._is_summary_message(msg)]
        return head, kept_middle, old_summary

    def _summarize_middle(self, middle: list[AnyMessage], old_summary: str | None) -> str:
        """中间段 → 摘要文本：工具输出修剪 → trim（token 预算）→ 模板 prompt → nudge 校验。"""
        prepared = self._prepare_middle(middle)
        trimmed = self._lc_helper._trim_messages_for_summary(prepared)
        if not trimmed:
            return _TOO_LONG_PLACEHOLDER
        return self._summary_with_nudge(self._build_prompt(trimmed, old_summary))

    async def _asummarize_middle(self, middle: list[AnyMessage], old_summary: str | None) -> str:
        """中间段 → 摘要文本（async 路径，与 sync 同逻辑、ainvoke 调用）。"""
        prepared = self._prepare_middle(middle)
        trimmed = self._lc_helper._trim_messages_for_summary(prepared)
        if not trimmed:
            return _TOO_LONG_PLACEHOLDER
        return await self._asummary_with_nudge(self._build_prompt(trimmed, old_summary))

    def _prepare_middle(self, middle: list[AnyMessage]) -> list[AnyMessage]:
        """摘要输入预处理：超长工具结果修剪（#360 第三件）。

        只影响摘要 LLM 输入——model_copy 出副本改写，原消息（含 state 与
        外置 conversation_history 归档；归档发生在 _create_summary 之前、
        用全文）不受影响。工具调用参数不动（工厂已禁用截参数，文件路径/
        命令完整进摘要输入，摘要才能准确写出「改动过的文件」）。
        """
        return [self._trim_one_tool_result(msg) for msg in middle]

    def _trim_one_tool_result(self, msg: AnyMessage) -> AnyMessage:
        """单条消息：str 内容超阈值的 ToolMessage → 头尾保留 + 落盘路径标记。"""
        content = getattr(msg, "content", None)
        if not isinstance(msg, ToolMessage) or not isinstance(content, str):
            return msg
        if len(content) <= _TRIM_TOOL_RESULT_LIMIT:
            return msg
        head = content[:_TRIM_HEAD_CHARS]
        tail = content[-_TRIM_TAIL_CHARS:]
        if self.dump_dir is None:
            note = _TRIM_NOTE_NO_DIR
        else:
            dumped = dump_tool_output(self.dump_dir, msg.name or "tool", content)
            note = _TRIM_NOTE_DUMPED.format(path=dumped) if dumped else _TRIM_NOTE_FAILED
        trimmed = head + _TRIM_MARKER + tail + note
        return msg.model_copy(update={"content": trimmed})

    def _build_prompt(self, messages: list[AnyMessage], old_summary: str | None) -> str:
        """按是否 update 模式选模板；消息 XML 序列化与上游同法（format="xml"）。"""
        xml = get_buffer_string(messages, format="xml")
        if old_summary is None:
            return JARVIS_COMPACT_PROMPT.format(messages=xml)
        return JARVIS_COMPACT_UPDATE_PROMPT.format(previous_summary=old_summary, messages=xml)

    def _invoke_summary(self, prompt: Any) -> str:
        """摘要模型单次调用（metadata 契约与 LC _create_summary 一致）。

        #363: 配置小模型时先走小模型；异常 → warning + 回落主模型重试一次；
        主模型失败照旧上抛（旧行为）。nudge 重试路径共用本回落语义。
        """
        if self._small_summary_model is not None:
            try:
                response = self._small_summary_model.invoke(
                    prompt,
                    config={"metadata": {"lc_source": "summarization", **internal_call_metadata()}},
                )
                return (getattr(response, "text", "") or "").strip()
            except Exception:  # noqa: BLE001 - 小模型失败回落主模型，不阻塞压缩
                logger.warning("#363 小模型摘要调用失败，回落主模型", exc_info=True)
        response = self._main_summary_model.invoke(
            prompt,
            config={"metadata": {"lc_source": "summarization", **internal_call_metadata()}},
        )
        return (getattr(response, "text", "") or "").strip()

    async def _ainvoke_summary(self, prompt: Any) -> str:
        """摘要模型单次调用（async）。#363: 小模型优先，失败回落主模型（与 sync 同语义）。"""
        if self._small_summary_model is not None:
            try:
                response = await self._small_summary_model.ainvoke(
                    prompt,
                    config={"metadata": {"lc_source": "summarization", **internal_call_metadata()}},
                )
                return (getattr(response, "text", "") or "").strip()
            except Exception:  # noqa: BLE001 - 小模型失败回落主模型，不阻塞压缩
                logger.warning("#363 小模型摘要调用失败，回落主模型", exc_info=True)
        response = await self._main_summary_model.ainvoke(
            prompt,
            config={"metadata": {"lc_source": "summarization", **internal_call_metadata()}},
        )
        return (getattr(response, "text", "") or "").strip()

    def _summary_with_nudge(self, prompt: str) -> str:
        """#360 nudge：缺节 → 对话形式纠正重试一次；仍不合格/异常 → 接受原文，不阻塞。"""
        text = self._invoke_summary(prompt)
        missing = missing_sections(text)
        if not missing:
            return text
        logger.warning("#360 压缩摘要缺节 %s，发一次 nudge 纠正重试", missing)
        try:
            retry_text = self._invoke_summary(
                [HumanMessage(content=prompt), AIMessage(content=text), HumanMessage(content=NUDGE_PROMPT)]
            )
            if not missing_sections(retry_text):
                return retry_text
            logger.warning("#360 nudge 重试仍不合模板，接受原文（不阻塞）")
        except Exception:  # noqa: BLE001  # nudge 尽力而为，失败降级接受原文
            logger.warning("#360 nudge 重试调用失败，接受原文（不阻塞）", exc_info=True)
        return text

    async def _asummary_with_nudge(self, prompt: str) -> str:
        """#360 nudge（async 路径，与 sync 同逻辑）。"""
        text = await self._ainvoke_summary(prompt)
        missing = missing_sections(text)
        if not missing:
            return text
        logger.warning("#360 压缩摘要缺节 %s，发一次 nudge 纠正重试", missing)
        try:
            retry_text = await self._ainvoke_summary(
                [HumanMessage(content=prompt), AIMessage(content=text), HumanMessage(content=NUDGE_PROMPT)]
            )
            if not missing_sections(retry_text):
                return retry_text
            logger.warning("#360 nudge 重试仍不合模板，接受原文（不阻塞）")
        except Exception:  # noqa: BLE001  # nudge 尽力而为，失败降级接受原文
            logger.warning("#360 nudge 重试调用失败，接受原文（不阻塞）", exc_info=True)
        return text

    def _compose_pinned_summary(self, head: list[AnyMessage], middle_text: str) -> str:
        """拼接最终 summary：head 逐字 XML + 中间段 LLM 文本。"""
        head_xml = get_buffer_string(head, format="xml")
        return (
            "## Pinned conversation head (verbatim, do not re-summarize)\n"
            f"{head_xml}\n\n"
            "## LLM summary of remaining messages\n"
            f"{middle_text}"
        )

    def _pin_goal_section(self, summary: str) -> str:
        """#403: 摘要生成后注入固定 Goal 段（harness 写入，不经模型）。

        无目标 / 终态 / 线程上下文缺失 / 任何异常 → 原样返回（零变化 fail-safe）。
        注入成功同时置本线程的压缩后提醒旗（goals.note_compaction），由 after_turn
        在出压缩后首轮续跑输入时消费（附目标状态与已完成条目提醒，防重做）。
        """
        try:
            goal = _resolve_pinnable_goal()
            if goal is None:
                return summary
            from src import goals as goals_mod

            goals_mod.note_compaction(goal.thread_id)
            return summary + "\n\n" + goals_mod.goal_compaction_section(goal)
        except Exception:  # noqa: BLE001 - 注入失败不阻塞压缩
            logger.warning("#403 Goal 段注入失败，返回原摘要", exc_info=True)
            return summary


def build_compaction_middleware(
    model: Any,
    backend: Any,
    *,
    keep_first: int = 0,
    auto_compaction: int = 0,
    keep_recent: int = 6,
    trim_tokens_to_summarize: int | None = None,
    token_counter: Any | None = None,
    dump_dir: str | None = None,
    summary_model: Any = None,
) -> KeepFirstCompactionMiddleware:
    """构造 keep-first 压缩中间件（create_summarization_middleware 的钉头版）。

    - auto_compaction > 0：trigger 固定为 ("tokens", auto_compaction)，其余走上游默认；
    - 否则：compute_summarization_defaults(model) 取 trigger（profile 有
      max_input_tokens 时 fraction 0.85，否则 tokens 170000 兜底），
      复刻 deepagents 原生 create_summarization_middleware 的触发语义。

    #360：summary prompt 不再是参数——摘要生成一律由本模块的七节模板接管
    （首次 JARVIS_COMPACT_PROMPT / 二次 JARVIS_COMPACT_UPDATE_PROMPT + nudge 校验）。
    #360：keep 一律为 ("messages", keep_recent)（jarvis.json compaction.keep_recent，
    默认 6 条最近消息逐字保留、不进摘要；与钉头 keep_first 并存）。工具调用/结果
    成对不拆由上游 _find_safe_cutoff_point 保证（切点落在 ToolMessage 时回退到
    父 AIMessage）。注意：profile 分支不再用 fraction 0.10 的 token 比例保留窗
    ——保留窗形态统一为消息条数（issue #360 规格）。
    #360：truncate_args_settings 一律 None——摘要输入不再截断工具调用参数
    （文件路径/命令完整保留，摘要才能准确写出「改动过的文件」）；超长工具
    *输出* 改走 _trim_one_tool_results 头尾修剪 + dump_dir 落盘（替代关系）。
    #363：summary_model（杂务小模型）透传实例——配置后摘要调用优先走它、
    失败回落主模型；未配置 = 旧行为。
    """
    from langchain_core.messages.utils import count_tokens_approximately

    if token_counter is None:
        token_counter = count_tokens_approximately
    try:
        keep_recent = max(1, int(keep_recent))
    except (TypeError, ValueError):
        keep_recent = _DEFAULT_KEEP_RECENT
    if auto_compaction > 0:
        kwargs: dict[str, Any] = dict(
            backend=backend,
            trigger=("tokens", int(auto_compaction)),
            keep=("messages", keep_recent),
            keep_first=keep_first,
            truncate_args_settings=None,
            dump_dir=dump_dir,
            summary_model=summary_model,
            token_counter=token_counter,
        )
        if trim_tokens_to_summarize is not None:
            kwargs["trim_tokens_to_summarize"] = trim_tokens_to_summarize
        return KeepFirstCompactionMiddleware(model, **kwargs)
    defaults = compute_summarization_defaults(model)
    return KeepFirstCompactionMiddleware(
        model,
        backend=backend,
        trigger=defaults["trigger"],
        keep=("messages", keep_recent),
        truncate_args_settings=None,
        keep_first=keep_first,
        dump_dir=dump_dir,
        summary_model=summary_model,
        trim_tokens_to_summarize=trim_tokens_to_summarize,
        token_counter=token_counter,
    )