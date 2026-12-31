"""src/question_tool.py — 模型侧结构化提问工具（question，#356）。

对标 OpenCode packages/core/src/tool/plugin/question.ts：把歧义变成选项——
模型出题 + 选项（推荐项标注、可多选），用户点选，答案以固定格式回喂。
HITL 审批（permissions/cli_approval）是「批不批」的二值通道，与本「选哪个」
决策通道语义不同，不复用（混用会让审批计数与 eval interventions 失真）。

注入契约（#356）：
- 仅主代理：agent.py _build_main_tools 注入（助手/编码两模式都可用，issue 要求），
  build_agent 把 question 从 default_tools 滤出 → GP 子代理不继承；
  researcher / knowledge_keeper / explore / general / config 自定义子代理
  均持 #287 显式白名单，不含 question。子代理不直接问用户。
- 呈现归前端：TUI 启动时 set_handler 注册阻塞桥（worker 线程等 QuestionModal
  裁决，_goal_change_ask 同款形态）；GUI/CLI 不注册 → 工具返回非交互回落
  提示（不挂死）。sched-* 定时任务线程由 TUI handler 直接回落。
- 问答不持久化到 memory（除非用户明确要求记住）。
- 工具层异常一律转为 str 文本返回（模型可见），不 raise（goal_tools 同款纪律）。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from langchain_core.tools import tool

# 入参规模上限（issue #356：一次最多 4 题、每题 2–5 个选项）
MAX_QUESTIONS = 4
MIN_OPTIONS = 2
MAX_OPTIONS = 5

# UI 自动追加的自由文本项（对标 OpenCode 的「自己输入」）
FREE_TEXT_LABEL = "自己输入"

# 固定回喂/回落文案（AC 精确字符串，勿改）
NONINTERACTIVE_RESULT = "当前为非交互模式，请按推荐项或最合理默认继续并说明假设"
CANCELLED_RESULT = "用户取消了提问"

TOOL_NAME = "question"


@dataclass
class QuestionOutcome:
    """一次 question 工具调用的 UI 侧裁决。

    cancelled=True → 用户取消（Esc）；answers 与 questions 一一对应
    （多选题由 UI 把各选项以「、」连接后填入；自由文本原样带回）。
    """

    cancelled: bool = False
    answers: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------
# handler 注册表（进程级；TUI 启动注册，GUI/CLI 不注册 → 非交互回落）
# --------------------------------------------------------------------------

_handler: Callable[[list[dict]], QuestionOutcome | None] | None = None


def set_handler(handler: Callable[[list[dict]], QuestionOutcome | None] | None) -> None:
    """注册前端提问 handler（worker 线程侧调用；返回 None = 非交互回落）。"""
    global _handler
    _handler = handler


def get_handler() -> Callable[[list[dict]], QuestionOutcome | None] | None:
    """当前 handler（未注册 → None）。"""
    return _handler


def clear_handler() -> None:
    """注销 handler（app 收尾防跨实例泄漏；未注册时 no-op）。"""
    global _handler
    _handler = None


# --------------------------------------------------------------------------
# 纯逻辑：入参校验 + 固定回喂格式（无 Textual 依赖，可单测）
# --------------------------------------------------------------------------


def validate_questions(questions: object) -> str | None:
    """校验模型入参；非法 → 可行动错误文本（告诉模型怎么改），合法 → None。

    规模/形状校验（0 题、单题 1 选项、超 4 题等）是 AC 硬要求；
    「能自己查到的事实不要问」只写进工具描述，不做硬拦截（issue 不要做清单）。
    """
    if not isinstance(questions, list):
        return (
            f"入参错误：questions 必须是数组（收到 {type(questions).__name__}）。"
            f"请传 1–{MAX_QUESTIONS} 个问题，每题形如 "
            "{{question, options: [{label, description?}], multiple?}}。"
        )
    if not questions:
        return (
            "入参错误：questions 不能为空。"
            f"请传 1–{MAX_QUESTIONS} 个问题（每题 {MIN_OPTIONS}–{MAX_OPTIONS} 个选项）。"
        )
    if len(questions) > MAX_QUESTIONS:
        return (
            f"入参错误：一次最多 {MAX_QUESTIONS} 个问题（收到 {len(questions)} 个）。"
            "请拆分成多次调用，只保留必须由用户决策的部分。"
        )
    for i, q in enumerate(questions):
        err = _validate_one_question(i, q)
        if err:
            return err
    return None


def _validate_one_question(i: int, q: object) -> str | None:
    """单题校验（_validate_one_question 名含序号避免与外层循环变量混淆）。"""
    if not isinstance(q, dict):
        return (
            f"入参错误：第 {i + 1} 题必须是对象（收到 {type(q).__name__}），"
            "形如 {question, options: [{label, description?}], multiple?}。"
        )
    text = q.get("question")
    if not isinstance(text, str) or not text.strip():
        return f"入参错误：第 {i + 1} 题缺少非空的 question 文本。"
    options = q.get("options")
    if not isinstance(options, list):
        return (
            f"入参错误：第 {i + 1} 题的 options 必须是数组，"
            f"请传 {MIN_OPTIONS}–{MAX_OPTIONS} 个 {{label, description?}} 选项。"
        )
    if not MIN_OPTIONS <= len(options) <= MAX_OPTIONS:
        return (
            f"入参错误：第 {i + 1} 题有 {len(options)} 个选项，"
            f"每题必须 {MIN_OPTIONS}–{MAX_OPTIONS} 个选项。"
        )
    for j, opt in enumerate(options):
        if not isinstance(opt, dict) or not str(opt.get("label", "")).strip():
            return (
                f"入参错误：第 {i + 1} 题的第 {j + 1} 个选项非法，"
                "选项必须是 {label, description?} 且 label 非空。"
            )
    multiple = q.get("multiple", False)
    if not isinstance(multiple, bool):
        return f"入参错误：第 {i + 1} 题的 multiple 字段必须是布尔值（true=多选）。"
    return None


def format_answers(questions: list[dict], answers: list[str]) -> str:
    """固定回喂格式（AC 精确字符串）：

    用户已回答： "问题"="选项label"；...。请按答案继续。

    自由文本原样落在 label 位置（UI 不做改写）；多选题各选项由 UI 以「、」连接。
    """
    pairs = []
    for q, a in zip(questions, answers):
        pairs.append('"' + str(q.get("question", "")) + '"="' + str(a) + '"')
    return "用户已回答： " + "；".join(pairs) + "。请按答案继续。"


# --------------------------------------------------------------------------
# 工具工厂（agent.py _build_main_tools 注入；主代理 only）
# --------------------------------------------------------------------------


def build_question_tool():
    """构造 question 工具（无参；handler 经模块级注册表调用时读取）。"""

    @tool
    def question(questions: list[dict]) -> str:
        """向用户提出结构化问题——把歧义变成选项，用户点选而非模型乱猜。

        何时用：需求歧义、方案取舍、偏好确认——只有用户能拍板的决策。
        何时不用：能自己用 read_file/grep/execute/搜索查到的事实不要问，先查再问。

        入参 questions：[{question, options: [{label, description?}], multiple?}]，
        一次最多 4 题、每题 2–5 个选项；推荐项放第一位并在 label 后标「（推荐）」。
        UI 自动追加「自己输入」自由文本项；multiple=true 时用户可勾选多项后确认。

        返回：用户答案按固定格式回喂——
        用户已回答： "问题"="选项label"；...。请按答案继续。
        （自由文本原样带回；多选取项以「、」连接）。用户取消 → 返回
        「用户取消了提问」，此时应按最合理默认继续并说明假设；
        非交互模式（无头/脚本/无 UI）→ 返回按推荐项或最合理默认继续的提示，不挂死。
        """
        try:
            err = validate_questions(questions)
            if err:
                return err
            handler = get_handler()
            if handler is None:
                return NONINTERACTIVE_RESULT
            outcome = handler(questions)
            if outcome is None:
                return NONINTERACTIVE_RESULT
            if outcome.cancelled:
                return CANCELLED_RESULT
            return format_answers(questions, list(outcome.answers))
        except Exception as exc:  # noqa: BLE001 工具层边界：异常转文本不 raise（goal_tools 同款）
            return f"question 工具执行失败：{exc}"

    return question
