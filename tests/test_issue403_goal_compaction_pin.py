"""#403 压缩钉住目标测试：摘要注入 Goal 固定段 + 压缩后首轮续跑提醒。

AC 对照（Issue #403 正文）：
- AC1「有 active 目标时触发压缩，摘要含 Goal 段且 objective 与原文逐字一致」→
  test_active_goal_summary_contains_goal_section_verbatim /
  test_wrap_model_call_summary_message_contains_goal_section（全路径）；
- AC2「无目标压缩输出与旧版一致」→ 本文件零变化用例（no_goal / terminal /
  无线程上下文 / 读取失败 fail-safe）+ 既有 test_context_compaction /
  test_issue360_compaction_shape 套件整条回归线（断言零改动）；
- AC3「压缩后首轮续跑输入含目标状态」→
  test_after_turn_first_continuation_has_goal_state（after_turn prompt 内容断言）。

纪律（硬规则）：
- 全内存 fake（脚本化摘要模型），无网络、无真实 LLM；
- 磁盘用例自建目录（.scratch 基 + uuid 唯一命名，用完即删），禁
  tmp_path/tempfile.mkdtemp（pytest 基 temp WinError 5 中毒纪律）；
- turn ContextVar 设置/清理成对（tid_ctx fixture）；goals 模块级旗标由
  conftest autouse + 用例内 clear_compactions 双保险清理。
"""

import asyncio
import os
import shutil
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import goals as g
from src.context_compaction import KeepFirstCompactionMiddleware, _strip_goal_section
from src.jump_in_queue import set_current_thread_id
from tests.test_context_compaction import VALID_SUMMARY, _FakeBackend
from tests.test_issue360_compaction_shape import _ScriptedModel

BASE = Path(__file__).resolve().parent.parent / ".scratch" / "goal403-test-tmp"

OBJECTIVE = "实现 Issue #403：压缩钉住目标——摘要注入 Goal 固定段（objective 原文逐字）"


@contextmanager
def _tmp_dir(name="g403"):
    """自建目录（WinError5 中毒纪律）；调用方负责清理。"""
    d = BASE / f"{name}-{uuid.uuid4().hex[:8]}"
    os.makedirs(d)
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture()
def goal_dir():
    with _tmp_dir() as d:
        yield Path(d) / "goals.json"


@pytest.fixture()
def _home(goal_dir, monkeypatch):
    """压缩侧/after_turn 无 path 参 → 模块全局 goals_path 隔离到 goal_dir（禁碰真实 ~/.jarvis）。"""
    monkeypatch.setattr(g, "goals_path", lambda: goal_dir)


@pytest.fixture()
def tid_ctx():
    """turn 线程 ContextVar 设置/清理成对（压缩侧 thread 解析来源；#89 同款通道）。"""
    set_current_thread_id("t403")
    try:
        yield "t403"
    finally:
        set_current_thread_id(None)


def _mw(model=None, **kwargs):
    return KeepFirstCompactionMiddleware(
        model or _ScriptedModel([VALID_SUMMARY]), backend=_FakeBackend(), **kwargs
    )


def _turn(tool_calls_count=1, outcome="ok"):
    """after_turn 鸭子类型 turn（同 test_goals._Turn 约定）。"""
    return SimpleNamespace(
        outcome=outcome,
        tool_calls_count=tool_calls_count,
        last_usage=None,
        termination_source=None,
    )


def _h(text):
    from langchain_core.messages import HumanMessage

    return HumanMessage(content=text)


def _a(text):
    from langchain_core.messages import AIMessage

    return AIMessage(content=text)


# ---------------------------------------------------------------------------
# AC1：有在途目标 → 摘要含 Goal 段，objective 逐字一致
# ---------------------------------------------------------------------------


def test_active_goal_summary_contains_goal_section_verbatim(goal_dir, _home, tid_ctx):
    """AC1：active 目标 → 摘要末尾含 Goal 段；objective 与原文逐字一致；置提醒旗。"""
    g.goal_set(path=goal_dir, thread_id="t403", objective=OBJECTIVE, max_turns=10)
    g.goal_note_tokens(path=goal_dir, thread_id="t403", delta=1234)
    out = _mw()._create_summary([_h("干活"), _a("干完了")])
    assert out.startswith(VALID_SUMMARY)  # 模型正文原样，段附在末尾
    assert g.GOAL_PIN_SECTION_HEADING in out
    assert "- objective（原文）：" + OBJECTIVE in out  # 逐字一致（AC1 断言）
    assert "状态：进行中（active）" in out
    assert "回合 0/10 | token 1234/不限" in out
    assert "未完成，无审计证据" in out
    assert g.consume_compaction("t403") is True  # 压缩后提醒旗已置（此处消费，一次性）


@pytest.mark.parametrize("status", ["paused", "blocked"])
def test_non_terminal_statuses_also_pinned(goal_dir, _home, tid_ctx, status):
    """paused/blocked（非终态）同样钉住；状态标签随 GOAL_STATUS_CN。"""
    g.goal_set(path=goal_dir, thread_id="t403", objective=OBJECTIVE)
    if status == "paused":
        g.goal_pause(path=goal_dir, thread_id="t403")
    else:
        g.goal_block(path=goal_dir, thread_id="t403", reason="3 连 execute 失败（同名同参）")
    out = _mw()._create_summary([_h("x")])
    assert g.GOAL_PIN_SECTION_HEADING in out
    assert "状态：" + g.GOAL_STATUS_CN[status] + "（" + status + "）" in out
    g.clear_compactions("t403")


def test_wrap_model_call_summary_message_contains_goal_section(goal_dir, _home, tid_ctx):
    """AC1 全路径：wrap_model_call 触发压缩 → summary 消息内容含 Goal 段（经上游包装存活）。"""
    from langchain.agents.middleware.types import ModelRequest
    from langchain_core.messages import AIMessage, HumanMessage

    g.goal_set(path=goal_dir, thread_id="t403", objective=OBJECTIVE)
    model = _ScriptedModel([VALID_SUMMARY])
    mw = KeepFirstCompactionMiddleware(
        model, backend=_FakeBackend(), trigger=("messages", 4), keep=("messages", 2)
    )
    msgs = [
        HumanMessage(content="H0"),
        HumanMessage(content="H1"),
        AIMessage(content="A2"),
        HumanMessage(content="H3"),
        AIMessage(content="A4"),
        HumanMessage(content="H5"),
    ]
    seen = []

    def handler(req):
        seen.append(req)
        return SimpleNamespace(model=model, messages=[])

    mw.wrap_model_call(ModelRequest(model=model, messages=list(msgs), state={}), handler)
    summary_msg = seen[0].messages[0]
    assert g.GOAL_PIN_SECTION_HEADING in summary_msg.content
    assert "- objective（原文）：" + OBJECTIVE in summary_msg.content
    g.clear_compactions("t403")


def test_injection_after_pinned_head(goal_dir, _home, tid_ctx):
    """keep_first>0：Goal 段附在钉头摘要之后（注入点 = 最终摘要末尾）。"""
    from langchain_core.messages import AIMessage, HumanMessage

    g.goal_set(path=goal_dir, thread_id="t403", objective=OBJECTIVE)
    mw = _mw(keep_first=1)
    out = mw._create_summary(
        [HumanMessage(content="HEAD-0"), HumanMessage(content="MID-1"), AIMessage(content="MID-2")]
    )
    assert "Pinned conversation head" in out
    assert out.index(g.GOAL_PIN_SECTION_HEADING) > out.index("Pinned conversation head")
    g.clear_compactions("t403")


def test_async_path_also_pins(goal_dir, _home, tid_ctx):
    """async 路径（_acreate_summary）与 sync 同契约：注入 Goal 段 + 置旗。"""
    from langchain_core.messages import HumanMessage

    g.goal_set(path=goal_dir, thread_id="t403", objective=OBJECTIVE)
    model = _ScriptedModel(async_responses=[VALID_SUMMARY])
    mw = KeepFirstCompactionMiddleware(model, backend=_FakeBackend())

    async def run():
        return await mw._acreate_summary([HumanMessage(content="x")])

    out = asyncio.run(run())
    assert g.GOAL_PIN_SECTION_HEADING in out
    assert "- objective（原文）：" + OBJECTIVE in out
    g.clear_compactions("t403")


# ---------------------------------------------------------------------------
# AC2：零变化回归线（无目标 / 终态 / 无线程上下文 / 读取异常）
# ---------------------------------------------------------------------------


def test_no_goal_summary_identical_no_flag(goal_dir, _home, tid_ctx):
    """AC2：无目标 → 摘要与旧版逐字一致 + 不置旗。"""
    from langchain_core.messages import HumanMessage

    out = _mw()._create_summary([HumanMessage(content="x")])
    assert out == VALID_SUMMARY
    assert g.consume_compaction("t403") is False


@pytest.mark.parametrize("terminal", ["complete", "budget_limited"])
def test_terminal_goal_not_pinned(goal_dir, _home, tid_ctx, terminal):
    """终态（complete/budget_limited）不钉住：输出零变化 + 不置旗。"""
    from langchain_core.messages import HumanMessage

    g.goal_set(path=goal_dir, thread_id="t403", objective=OBJECTIVE, max_turns=1)
    if terminal == "complete":
        g.goal_complete(path=goal_dir, thread_id="t403", audit_evidence="测试全绿")
    else:
        g.goal_note_turn(path=goal_dir, thread_id="t403")
        g.goal_mark_budget_exhausted(path=goal_dir, thread_id="t403")
    out = _mw()._create_summary([HumanMessage(content="x")])
    assert out == VALID_SUMMARY
    assert g.GOAL_PIN_SECTION_HEADING not in out
    assert g.consume_compaction("t403") is False


def test_no_thread_context_no_injection(goal_dir, _home):
    """ContextVar 未设置 → 不读 goals、不注入（零变化；生产外调用方的 fail-safe 面）。"""
    from langchain_core.messages import HumanMessage

    set_current_thread_id(None)
    g.goal_set(path=goal_dir, thread_id="t403", objective=OBJECTIVE)
    out = _mw()._create_summary([HumanMessage(content="x")])
    assert out == VALID_SUMMARY
    assert g.consume_compaction("t403") is False


def test_goal_read_failure_fail_safe(goal_dir, _home, tid_ctx, monkeypatch):
    """goal_status 异常 → 原样返回摘要（不阻塞压缩）、不置旗。"""

    def _boom(thread_id=""):
        raise RuntimeError("storage broken")

    monkeypatch.setattr(g, "goal_status", _boom)
    from langchain_core.messages import HumanMessage

    out = _mw()._create_summary([HumanMessage(content="x")])
    assert out == VALID_SUMMARY
    assert g.consume_compaction("t403") is False


# ---------------------------------------------------------------------------
# 二次压缩：合并输入剥除旧 harness 段（harness 每次重注最新状态）
# ---------------------------------------------------------------------------


def test_update_mode_strips_previous_goal_section(goal_dir, _home, tid_ctx):
    """二次压缩：旧 Goal 段不进合并输入；新摘要仅含一份（最新注入的）Goal 段。"""
    from langchain_core.messages import HumanMessage

    g.goal_set(path=goal_dir, thread_id="t403", objective=OBJECTIVE, max_turns=10)
    first = _mw()._create_summary([HumanMessage(content="旧对话")])
    assert first.count(g.GOAL_PIN_SECTION_HEADING) == 1
    g.clear_compactions("t403")
    prior = HumanMessage(content=first, additional_kwargs={"lc_source": "summarization"})
    model2 = _ScriptedModel([VALID_SUMMARY])
    second = _mw(model2)._create_summary([prior, HumanMessage(content="新对话")])
    prompt = model2.calls[0]
    assert "<previous_summary>" in prompt
    assert g.GOAL_PIN_SECTION_HEADING not in prompt  # 旧段已剥除
    assert OBJECTIVE not in prompt  # 旧段正文（objective 行）一并不携带
    assert second.count(g.GOAL_PIN_SECTION_HEADING) == 1  # 仅新注入一份
    assert "- objective（原文）：" + OBJECTIVE in second
    g.clear_compactions("t403")


# ---------------------------------------------------------------------------
# AC3：压缩后首轮续跑输入含目标状态（after_turn prompt 内容断言）
# ---------------------------------------------------------------------------


def test_after_turn_first_continuation_has_goal_state(goal_dir, _home, tid_ctx):
    """AC3：压缩（注入 Goal 段 + 置旗）后，首轮续跑输入附目标状态注记；次轮不再附（一次性）。"""
    from langchain_core.messages import HumanMessage

    g.goal_set(path=goal_dir, thread_id="t403", objective=OBJECTIVE, max_turns=10)
    # 1) 压缩回合：Goal 段注入 + 旗置位
    first = _mw()._create_summary([HumanMessage(content="干活")])
    assert g.GOAL_PIN_SECTION_HEADING in first
    # 2) after_turn 出续跑 prompt → 附压缩后提醒（目标状态 + objective）
    r1 = g.after_turn("t403", _turn(), "干活")
    assert r1.kind == "continuation"
    assert r1.prompt.startswith("[目标续跑 1/10]")
    assert "[压缩后提醒]" in r1.prompt
    assert OBJECTIVE in r1.prompt
    assert "状态：进行中（active）" in r1.prompt
    assert "回合 0/10 | token 0/不限" in r1.prompt
    # 3) 续跑纪律文案原文不动（注记只附尾部）
    assert "只核对未完成条目" in r1.prompt
    # 4) 下一轮：旗已消费 → 无注记
    r2 = g.after_turn("t403", _turn(), "继续")
    assert r2.prompt.startswith("[目标续跑 2/10]")
    assert "[压缩后提醒]" not in (r2.prompt or "")


def test_after_turn_budget_round_also_noted(goal_dir, _home):
    """预算收尾轮（kind=budget）同样附注（消费同一一次性旗）。"""
    g.goal_set(path=goal_dir, thread_id="t403", objective=OBJECTIVE, max_turns=1)
    g.note_compaction("t403")  # 模拟该回合内发生压缩（旗置位）
    r = g.after_turn("t403", _turn(), "干活")
    assert r.kind == "budget"
    assert r.prompt.startswith("[目标预算耗尽 1/1]")
    assert "[压缩后提醒]" in r.prompt
    assert OBJECTIVE in r.prompt


def test_after_turn_note_failure_keeps_prompt(goal_dir, _home, monkeypatch):
    """注记生成异常 → 原续跑 prompt 保留（不断链），旗仍被消费（一次性）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)
    g.note_compaction("t1")

    def _boom(goal):
        raise RuntimeError("note broken")

    monkeypatch.setattr(g, "post_compaction_note", _boom)
    r = g.after_turn("t1", _turn(), "干活")
    assert r.prompt.startswith("[目标续跑 1/5]")
    assert "[压缩后提醒]" not in r.prompt
    assert g.consume_compaction("t1") is False


def test_after_turn_no_flag_prompt_unchanged(goal_dir, _home):
    """无压缩旗（绝大多数回合）→ prompt 与旧版逐字一致（零变化回归）。"""
    g.goal_set(path=goal_dir, thread_id="t1", objective="o", max_turns=5)
    before = g.goal_status(path=goal_dir, thread_id="t1")
    r = g.after_turn("t1", _turn(), "干活")
    assert r.prompt == g.continuation_prompt(before, 1)  # 逐字一致（零变化）
    assert "[压缩后提醒]" not in r.prompt


# ---------------------------------------------------------------------------
# 已完成条目提醒接缝（#404 进度字段 / #402 审计记录：字段存在才读、不存在跳过）
# ---------------------------------------------------------------------------


def test_completed_items_reminder_seam_defensive():
    """接缝防御：Goal 无进度字段 → None；鸭子带 progress → 原样返回（#404/#402 合入即生效）。"""
    goal = g.Goal(
        thread_id="t", goal_id=1, objective="o", status=g.GOAL_ACTIVE, turns_used=0, max_turns=5
    )
    assert g.completed_items_reminder(goal) is None
    assert g.completed_items_reminder(None) is None
    duck = SimpleNamespace(
        objective="o",
        status="active",
        turns_used=2,
        max_turns=5,
        tokens_used=7,
        token_budget=None,
        audit_evidence=None,
        progress="已完成：A、B（证据：测试 12 绿）",
    )
    assert g.completed_items_reminder(duck) == "已完成：A、B（证据：测试 12 绿）"


def test_completed_items_reminder_falls_back_to_audit_evidence():
    """无进度字段但有审计证据（#402 接缝的现有回落）→ 返回证据文本。"""
    goal = g.Goal(
        thread_id="t",
        goal_id=1,
        objective="o",
        status=g.GOAL_BLOCKED,
        turns_used=0,
        max_turns=5,
        audit_evidence="证据片段",
    )
    assert g.completed_items_reminder(goal) == "证据片段"


def test_post_compaction_note_includes_reminder_when_present():
    """有已完成条目时注记附提醒行；用量标签随 duck 字段。"""
    duck = SimpleNamespace(
        objective="o",
        status=g.GOAL_ACTIVE,
        turns_used=2,
        max_turns=5,
        tokens_used=7,
        token_budget=100,
        audit_evidence=None,
        progress="已完成：A",
    )
    note = g.post_compaction_note(duck)
    assert "- 已完成条目（不要重做）：已完成：A" in note
    assert "回合 2/5 | token 7/100" in note
    assert "[压缩后提醒]" in note


def test_goal_compaction_section_without_progress_no_reminder_line():
    """Goal 段（摘要注入形态）不含「已完成条目」行——提醒属续跑输入侧（post_compaction_note）。"""
    section = g.goal_compaction_section(
        g.Goal(thread_id="t", goal_id=1, objective="o", status=g.GOAL_ACTIVE, turns_used=0, max_turns=5)
    )
    assert "已完成条目" not in section
    assert section.startswith(g.GOAL_PIN_SECTION_HEADING)


# ---------------------------------------------------------------------------
# 旗标语义 + 标题字面量单一出处
# ---------------------------------------------------------------------------


def test_compaction_flag_one_shot_and_thread_scoped():
    """旗一次性（消费即清）+ thread 作用域隔离；空 thread_id 不置旗。"""
    g.note_compaction("ta")
    assert g.consume_compaction("ta") is True
    assert g.consume_compaction("ta") is False
    assert g.consume_compaction("tb") is False
    g.note_compaction("")
    assert g.consume_compaction("") is False
    g.clear_compactions()


def test_goal_pin_heading_single_source():
    """GOAL_PIN_SECTION_HEADING 单一出处：段生成与旧段剥除共用（防字面量漂移）。"""
    section = g.goal_compaction_section(
        g.Goal(thread_id="t", goal_id=1, objective="o", status=g.GOAL_ACTIVE, turns_used=0, max_turns=5)
    )
    assert section.startswith(g.GOAL_PIN_SECTION_HEADING)
    assert _strip_goal_section("正文\n\n" + section) == "正文"
