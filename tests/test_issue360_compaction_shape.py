"""#360 压缩形态测试：七节结构化摘要模板 + nudge 校验 + 二次压缩（update 模式）
+ 最近逐字保留（compaction.keep_recent）+ 工具输出修剪替代截参数。

纪律（硬规则）：
- 全内存 fake（脚本化摘要模型），无网络、无真实 LLM、不依赖真模型文采；
- 需要磁盘的用例自建目录（os.makedirs + pid/uuid 唯一命名，用完即删），
  禁用 tmp_path / tempfile.mkdtemp（pytest 基 temp 目录 WinError 5 中毒纪律）；
- AC 覆盖对照见各用例 docstring 的「AC」标注。
"""

import asyncio
import os
import shutil
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.context_compaction import (
    JARVIS_COMPACT_PROMPT,
    JARVIS_COMPACT_UPDATE_PROMPT,
    NUDGE_PROMPT,
    KeepFirstCompactionMiddleware,
    build_compaction_middleware,
    missing_sections,
)
from tests.conftest import make_fake_config
from tests.test_context_compaction import VALID_SUMMARY, _FakeBackend


class _ScriptedModel:
    """脚本化摘要模型：按调用次序吐出预设响应（str=文本，Exception=抛出）。

    记录每次 invoke/ainvoke 的 prompt 原样（str 或消息 list），供 nudge /
    update 模式断言。with_retry 返回自身（与 _FakeModel 同纪律）。
    """

    def __init__(self, responses=None, async_responses=None):
        self._llm_type = "scripted-fake"
        self.profile = None
        self._responses = list(responses or [])
        self._async_responses = list(async_responses or [])
        self.calls = []
        self.acalls = []

    def with_retry(self, *args, **kwargs):
        return self

    def _next(self, queue: list, calls: list, prompt) -> str:
        calls.append(prompt)
        if not queue:
            return VALID_SUMMARY
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def invoke(self, prompt, config=None, **kwargs):
        return SimpleNamespace(text=self._next(self._responses, self.calls, prompt))

    async def ainvoke(self, prompt, config=None, **kwargs):
        return SimpleNamespace(text=self._next(self._async_responses, self.acalls, prompt))


def _prior_summary_message(inner_text: str, *, wrapped: bool = True):
    """构造旧摘要消息（lc_source=summarization）；wrapped=True 用 deepagents 带档路径包装形态。"""
    from langchain_core.messages import HumanMessage

    if wrapped:
        content = (
            "You are in the middle of a conversation that has been summarized.\n\n"
            "The full conversation history has been saved to /conversation_history/session_x.md "
            "should you need to refer back to it for details.\n\n"
            "A condensed summary follows:\n\n"
            f"<summary>\n{inner_text}\n</summary>"
        )
    else:
        content = f"Here is a summary of the conversation to date:\n\n{inner_text}"
    return HumanMessage(content=content, additional_kwargs={"lc_source": "summarization"})


# ---------------------------------------------------------------------------
# missing_sections 纯函数（nudge 校验口径）
# ---------------------------------------------------------------------------


def test_missing_sections_all_present():
    assert missing_sections(VALID_SUMMARY) == []


def test_missing_sections_lists_gaps_in_order():
    text = "## Objective\n- x\n## Work State\n### Completed\n- y"
    assert missing_sections(text) == [
        "## Requirements",
        "## Decisions",
        "### Active",
        "### Blocked",
        "## Next Move",
        "## Relevant Files",
        "## Important Context",
    ]


def test_missing_sections_empty_text_reports_all():
    from src.context_compaction import _REQUIRED_HEADINGS

    assert missing_sections("") == list(_REQUIRED_HEADINGS)
    assert missing_sections(None) == list(_REQUIRED_HEADINGS)


# ---------------------------------------------------------------------------
# 首次压缩：模板与规则进 prompt（AC：七节+三子节齐全；Relevant Files ≤15 规则在 prompt）
# ---------------------------------------------------------------------------


def test_first_compaction_prompt_has_template_and_rules():
    model = _ScriptedModel([VALID_SUMMARY])
    mw = KeepFirstCompactionMiddleware(model, backend=_FakeBackend())
    from langchain_core.messages import AIMessage, HumanMessage

    out = mw._create_summary([HumanMessage(content="干活"), AIMessage(content="干完了")])
    assert out == VALID_SUMMARY
    prompt = model.calls[0]
    assert isinstance(prompt, str)
    # 七节 + Work State 三子节标题都在模板里
    for heading in (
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
    ):
        assert heading in prompt
    # 摘要规则关键条款（issue #360 补充节原文要点）
    assert "最多 15 个" in prompt
    assert "未提交/已提交/已推送/评审中/已合并" in prompt
    assert "issue/PR 编号" in prompt and "commit SHA" in prompt
    assert "AGENTS.md" in prompt
    assert "<messages>" in prompt and "干活" in prompt
    # 首次压缩不带 previous_summary 段
    assert "<previous_summary>" not in prompt


def test_update_prompt_template_has_previous_summary_slot():
    assert "<previous_summary>" in JARVIS_COMPACT_UPDATE_PROMPT
    assert "{previous_summary}" in JARVIS_COMPACT_UPDATE_PROMPT
    assert "{messages}" in JARVIS_COMPACT_UPDATE_PROMPT
    assert "{messages}" in JARVIS_COMPACT_PROMPT
    assert "合并规则" in JARVIS_COMPACT_UPDATE_PROMPT
    assert "对账 Work State 与 Next Move" in JARVIS_COMPACT_UPDATE_PROMPT


def test_wrap_model_call_summary_has_all_sections():
    """AC：构造长对话触发压缩 → 摘要含固定章节（脚本化合模板摘要器断言结构）。"""
    from langchain.agents.middleware.types import ModelRequest
    from langchain_core.messages import AIMessage, HumanMessage

    model = _ScriptedModel([VALID_SUMMARY])
    mw = KeepFirstCompactionMiddleware(
        model,
        backend=_FakeBackend(),
        trigger=("messages", 4),
        keep=("messages", 2),
    )
    msgs = [
        HumanMessage(content="H0 修 bug"),
        HumanMessage(content="H1 加测试"),
        AIMessage(content="A2 改了 src/thing.py"),
        HumanMessage(content="H3 继续"),
        AIMessage(content="A4 完成"),
        HumanMessage(content="H5 收尾"),
    ]
    seen = []

    def handler(req):
        seen.append(req)
        return SimpleNamespace(model=model, messages=[])

    resp = mw.wrap_model_call(ModelRequest(model=model, messages=list(msgs), state={}), handler)
    summary_msg = seen[0].messages[0]
    assert summary_msg.additional_kwargs["lc_source"] == "summarization"
    for heading in (
        "## Objective",
        "## Work State",
        "### Completed",
        "### Active",
        "### Blocked",
        "## Next Move",
        "## Relevant Files",
        "## Important Context",
    ):
        assert heading in summary_msg.content
    assert resp.command.update["_summarization_event"]["cutoff_index"] == 4


# ---------------------------------------------------------------------------
# nudge 重试（AC：模型第一次不按模板输出时触发 nudge 重试——脚本化模型断言）
# ---------------------------------------------------------------------------


def test_nudge_retry_on_invalid_first_output():
    from langchain_core.messages import AIMessage, HumanMessage

    invalid = "抱歉，我不能按你要的格式输出。"
    model = _ScriptedModel([invalid, VALID_SUMMARY])
    mw = KeepFirstCompactionMiddleware(model, backend=_FakeBackend())
    out = mw._create_summary([HumanMessage(content="hi")])
    assert out == VALID_SUMMARY
    assert len(model.calls) == 2
    # 第二次调用 = 对话形式纠正：原 prompt + 初稿 + nudge 文案
    retry = model.calls[1]
    assert isinstance(retry, list)
    assert len(retry) == 3
    assert isinstance(retry[0], HumanMessage) and retry[0].content == model.calls[0]
    assert isinstance(retry[1], AIMessage) and retry[1].content == invalid
    assert isinstance(retry[2], HumanMessage) and retry[2].content == NUDGE_PROMPT
    assert NUDGE_PROMPT == "上一条没按模板填，不要调用工具，按确切章节标题重写"


def test_nudge_exhausted_accepts_original():
    """AC：仍不合格则接受原文并日志留痕，不无限重试、不阻塞。"""
    from langchain_core.messages import HumanMessage

    first, second = "乱写一通没有章节", "还是没章节"
    model = _ScriptedModel([first, second])
    mw = KeepFirstCompactionMiddleware(model, backend=_FakeBackend())
    out = mw._create_summary([HumanMessage(content="hi")])
    assert out == first  # 接受原文（第一次输出），不是第二次的
    assert len(model.calls) == 2  # 恰好一次重试，不无限


def test_nudge_invoke_failure_accepts_original(caplog):
    import logging

    from langchain_core.messages import HumanMessage

    first = "没有章节的输出"
    model = _ScriptedModel([first, RuntimeError("gateway 500")])
    mw = KeepFirstCompactionMiddleware(model, backend=_FakeBackend())
    with caplog.at_level(logging.WARNING):
        out = mw._create_summary([HumanMessage(content="hi")])
    assert out == first
    assert len(model.calls) == 2
    assert any("nudge" in r.message for r in caplog.records)


def test_valid_first_output_no_nudge():
    from langchain_core.messages import HumanMessage

    model = _ScriptedModel([VALID_SUMMARY])
    mw = KeepFirstCompactionMiddleware(model, backend=_FakeBackend())
    out = mw._create_summary([HumanMessage(content="hi")])
    assert out == VALID_SUMMARY
    assert len(model.calls) == 1


# ---------------------------------------------------------------------------
# 二次压缩（update 模式）：合并规则 + 对账 + 不嵌套包装标记
# ---------------------------------------------------------------------------


def test_update_mode_prompt_carries_old_summary_and_merge_rules():
    from langchain_core.messages import AIMessage, HumanMessage

    old_inner = "## Objective\n- 旧目标：修 login bug\n## Work State\n### Active\n- 旧 Active 项"
    model = _ScriptedModel([VALID_SUMMARY])
    mw = KeepFirstCompactionMiddleware(model, backend=_FakeBackend())
    msgs = [
        _prior_summary_message(old_inner),
        HumanMessage(content="新对话：继续修 bug"),
        AIMessage(content="新进展：定位到 token 刷新"),
    ]
    out = mw._create_summary(msgs)
    assert out == VALID_SUMMARY
    prompt = model.calls[0]
    assert isinstance(prompt, str)
    # 旧摘要内部文本进 previous_summary
    assert "<previous_summary>" in prompt
    assert "旧目标：修 login bug" in prompt
    # 包装形态的_intro_（含档路径）不进 prompt（避免双份输入）
    assert "You are in the middle of a conversation" not in prompt
    assert "/conversation_history/session_x.md" not in prompt
    # 新历史进 messages 段
    assert "继续修 bug" in prompt and "定位到 token 刷新" in prompt
    # 合并规则三条都在
    assert "新历史优先于旧摘要" in prompt
    assert "已完成的移出 Active" in prompt
    assert "不复述旧摘要的包装标记" in prompt


def test_update_mode_unwrapped_prior_form():
    """langchain 无档路径形态（Here is a summary...）也能提取内部文本。"""
    from langchain_core.messages import HumanMessage

    model = _ScriptedModel([VALID_SUMMARY])
    mw = KeepFirstCompactionMiddleware(model, backend=_FakeBackend())
    msgs = [_prior_summary_message("旧正文X", wrapped=False), HumanMessage(content="新")]
    mw._create_summary(msgs)
    prompt = model.calls[0]
    assert "旧正文X" in prompt
    assert "<previous_summary>" in prompt


def test_update_mode_no_nested_wrapper_markers():
    """AC：二次压缩后不出现摘要套摘要的嵌套标记。"""
    from langchain_core.messages import HumanMessage

    old_inner = "## Objective\n- 旧目标\n### Active\n- 旧活动项"
    model = _ScriptedModel([VALID_SUMMARY])
    mw = KeepFirstCompactionMiddleware(model, backend=_FakeBackend())
    out = mw._create_summary([_prior_summary_message(old_inner), HumanMessage(content="新")])
    assert "<summary>" not in out
    assert "</summary>" not in out
    assert "You are in the middle of a conversation" not in out
    assert "Here is a summary of the conversation to date" not in out


def test_update_mode_keeps_unresolved_and_drops_resolved_via_scripted_model():
    """AC（脚本化断言）：已回答问题消失、未决问题保留——合并由 prompt 规则要求，
    脚本化摘要器按规则产出，断言最终摘要只含未决问题。"""
    from langchain_core.messages import AIMessage, HumanMessage

    old_inner = (
        "## Objective\n- 修 bug\n## Important Context\n"
        "- 用户未决问题：要不要兼容旧格式？\n- 已回答：用哪个分支？→ main"
    )
    merged = VALID_SUMMARY.replace(
        "## Important Context\n- （none）",
        "## Important Context\n- 未决问题保留：要不要兼容旧格式？（用户原话：要不要兼容旧格式？）",
    )
    model = _ScriptedModel([merged])
    mw = KeepFirstCompactionMiddleware(model, backend=_FakeBackend())
    msgs = [
        _prior_summary_message(old_inner),
        HumanMessage(content="新对话解决了分支问题"),
        AIMessage(content="已切 main"),
    ]
    out = mw._create_summary(msgs)
    assert "要不要兼容旧格式" in out  # 未决保留
    assert "用哪个分支" not in out  # 已回答的不再重复
    prompt = model.calls[0]
    assert "只带走未回答/待行动的用户问题" in prompt  # 规则在 prompt 中


def test_async_update_mode_and_nudge():
    """async 路径与 sync 同契约：update 模式 + nudge 重试。"""
    from langchain_core.messages import HumanMessage

    invalid = "不合模板"
    model = _ScriptedModel(
        async_responses=[invalid, VALID_SUMMARY],
    )
    mw = KeepFirstCompactionMiddleware(model, backend=_FakeBackend())
    msgs = [_prior_summary_message("旧目标Y"), HumanMessage(content="新")]

    async def run():
        return await mw._acreate_summary(msgs)

    out = asyncio.run(run())
    assert out == VALID_SUMMARY
    assert len(model.acalls) == 2
    retry = model.acalls[1]
    assert isinstance(retry, list) and retry[2].content == NUDGE_PROMPT


# ---------------------------------------------------------------------------
# 精确标识符逐字保留（AC：PR 编号/commit SHA/错误原文）
# ---------------------------------------------------------------------------


def test_identifiers_preserved_verbatim():
    from langchain_core.messages import AIMessage, HumanMessage

    error_text = "Expected 'id' to be a string."
    echo = VALID_SUMMARY.replace(
        "## Important Context\n- （none）",
        f"## Important Context\n- 关联 PR #352，commit be6d0da，错误原文：{error_text}",
    )
    model = _ScriptedModel([echo])
    mw = KeepFirstCompactionMiddleware(model, backend=_FakeBackend())
    msgs = [
        HumanMessage(content="修 #352 的 400 报错"),
        AIMessage(content=f"已提交 be6d0da；网关报 {error_text}"),
    ]
    out = mw._create_summary(msgs)
    # 摘要输出逐字保留（脚本化摘要器按规则引用）
    assert "#352" in out
    assert "be6d0da" in out
    assert error_text in out
    # 摘要输入同样逐字保留（路径/编号/错误原文原样进 prompt）
    prompt = model.calls[0]
    assert "#352" in prompt and "be6d0da" in prompt and error_text in prompt


# ---------------------------------------------------------------------------
# 最近逐字保留 compaction.keep_recent（AC：最近 K 条逐字保留且工具调用/结果成对）
# ---------------------------------------------------------------------------


def test_factory_keep_recent_default_and_explicit():
    mw = build_compaction_middleware(_ScriptedModel(), _FakeBackend())
    assert mw._lc_helper.keep == ("messages", 6)  # 缺省 6
    mw3 = build_compaction_middleware(_ScriptedModel(), _FakeBackend(), keep_recent=3)
    assert mw3._lc_helper.keep == ("messages", 3)
    # 非法值回落缺省；0/负值钳到 1（LC 校验 messages 阈值必须 > 0）
    assert build_compaction_middleware(_ScriptedModel(), _FakeBackend(), keep_recent="abc")._lc_helper.keep == (
        "messages",
        6,
    )
    assert build_compaction_middleware(_ScriptedModel(), _FakeBackend(), keep_recent=0)._lc_helper.keep == (
        "messages",
        1,
    )


def test_keep_recent_pair_integrity():
    """AC：切点落在 ToolMessage 时回退到父 AIMessage——工具调用/结果成对保留，不拆对。"""
    from langchain.agents.middleware.types import ModelRequest
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    model = _ScriptedModel([VALID_SUMMARY])
    mw = KeepFirstCompactionMiddleware(
        model,
        backend=_FakeBackend(),
        trigger=("messages", 7),
        keep=("messages", 2),
    )
    # 朴素切点 = 7-2 = 5 落在 T3（ToolMessage）→ 上游回退到 A3（父 AIMessage）
    msgs = [
        HumanMessage(content="H0"),
        AIMessage(content="A1", tool_calls=[{"name": "execute", "args": {"command": "ls"}, "id": "tc1"}]),
        ToolMessage(content="out1", tool_call_id="tc1", name="execute"),
        HumanMessage(content="H2"),
        AIMessage(content="A3", tool_calls=[{"name": "execute", "args": {"command": "dir"}, "id": "tc2"}]),
        ToolMessage(content="out3", tool_call_id="tc2", name="execute"),
        HumanMessage(content="H3"),
    ]
    seen = []

    def handler(req):
        seen.append(req)
        return SimpleNamespace(model=model, messages=[])

    mw.wrap_model_call(ModelRequest(model=model, messages=list(msgs), state={}), handler)
    out_msgs = seen[0].messages
    # summary + 3 条保留（A3/T3/H3）：成对回退使保留窗扩到 3 条
    assert len(out_msgs) == 4
    assert out_msgs[0].additional_kwargs["lc_source"] == "summarization"
    kept_ai, kept_tool, kept_h = out_msgs[1], out_msgs[2], out_msgs[3]
    assert isinstance(kept_ai, AIMessage) and kept_ai.content == "A3"
    assert isinstance(kept_tool, ToolMessage) and kept_tool.tool_call_id == "tc2"
    assert kept_h.content == "H3"
    # 被摘要区间 = 切点前的 4 条（含 A1/tc1 对，不拆对）
    prompt = model.calls[0]
    assert "H0" in prompt and "A1" in prompt and "out1" in prompt
    assert "A3" not in prompt


def test_config_parses_keep_recent(workdir, monkeypatch):
    """jarvis.json compaction.keep_recent 解析：缺省 6 / 显式值 / 非法回落 / 非正值回落。"""
    import json

    from src.config import load_config

    home = workdir / "jh"
    home.mkdir()
    monkeypatch.setenv("JARVIS_HOME", str(home))
    env_file = workdir / ".env"
    env_file.write_text("base_url:https://x.com\napi_key:k\nmodel_id:m\ntavily_key:t\n", encoding="utf-8")

    def _load(compaction_section):
        json_file = workdir / f"jarvis-{uuid.uuid4().hex[:8]}.json"
        payload = {
            "model": {"base_url_env": "BASE_URL", "api_key_env": "API_KEY", "model_id_env": "MODEL_ID"},
            "obsidian_vault": str(workdir / "vault"),
            "memory_dir": "memory",
            "skills": [],
            "mcps": {"servers": {}},
            "schedules": [],
        }
        if compaction_section is not None:
            payload["compaction"] = compaction_section
        json_file.write_text(json.dumps(payload), encoding="utf-8")
        return load_config(env_file=env_file, json_file=json_file)

    assert _load(None).compaction_keep_recent == 6  # 缺省
    assert _load({}).compaction_keep_recent == 6
    assert _load({"keep_recent": 9}).compaction_keep_recent == 9
    assert _load({"keep_recent": "abc"}).compaction_keep_recent == 6  # 非整数回落
    assert _load({"keep_recent": 0}).compaction_keep_recent == 6  # 非正值回落
    assert _load({"keep_recent": -3}).compaction_keep_recent == 6
    assert _load("not-a-dict").compaction_keep_recent == 6  # 段非对象回落


def test_agent_wiring_passes_keep_recent(workdir):
    """agent._build_compaction_middleware 把 config.compaction_keep_recent 传进工厂。"""
    import dataclasses

    from src.agent import _build_compaction_middleware

    cfg = make_fake_config(workdir)
    assert cfg.compaction_keep_recent == 6  # dataclass 缺省
    # 门控：keep_first/auto_compaction 均 0 → 不注入（#194 契约不变）
    assert _build_compaction_middleware(_ScriptedModel(), _FakeBackend(), cfg) is None
    cfg_auto = dataclasses.replace(cfg, auto_compaction=50000)
    mw = _build_compaction_middleware(_ScriptedModel(), _FakeBackend(), cfg_auto)
    assert mw is not None and mw._lc_helper.keep == ("messages", 6)
    cfg_k9 = dataclasses.replace(cfg_auto, compaction_keep_recent=9)
    mw9 = _build_compaction_middleware(_ScriptedModel(), _FakeBackend(), cfg_k9)
    assert mw9._lc_helper.keep == ("messages", 9)


# ---------------------------------------------------------------------------
# 磁盘用例的自建目录 fixture（commit 3 工具输出修剪用；commit 1/2 不触磁盘）
# ---------------------------------------------------------------------------


@pytest.fixture
def workdir():
    """自建工作目录（pid + uuid 唯一命名，用完即删；不走 pytest 基 temp）。"""
    base = os.path.join(tempfile.gettempdir(), f"jarvis360-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    os.makedirs(base, exist_ok=False)
    yield Path(base)
    shutil.rmtree(base, ignore_errors=True)


# ---------------------------------------------------------------------------
# 工具输出修剪替代截参数（commit 3；AC：超长工具结果只留头尾+落盘路径，
# 工具调用参数完整保留进摘要输入）
# ---------------------------------------------------------------------------


def _long_tool_message(characters: int = 9000):
    """构造超长工具结果消息组（head 唯一标记 + 中段唯一标记 + tail 唯一标记）。

    以 HumanMessage 开头：LC _trim_messages_for_summary 用 trim_messages
    (start_on="human", strategy="last")，摘要区间首条非 human 会被剥掉；
    真实压缩区间从会话首条（human）开始，测试构造对齐真实形态。
    """
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    head = "HEADMARK-" + "A" * (characters // 3)
    middle = "MIDMARK-" + "b" * (characters // 3)
    tail = "C" * (characters // 3) + "-TAILMARK"
    tool_call = {"name": "read_file", "args": {"file_path": "src/very_long_log.txt"}, "id": "tcL"}
    return [
        HumanMessage(content="看下这个大文件"),
        AIMessage(content="读大文件", tool_calls=[tool_call]),
        ToolMessage(content=head + middle + tail, tool_call_id="tcL", name="read_file"),
    ]


def test_tool_result_trim_head_tail_and_dump(workdir):
    from langchain_core.messages import HumanMessage

    from src.context_compaction import _TRIM_MARKER

    model = _ScriptedModel([VALID_SUMMARY])
    mw = KeepFirstCompactionMiddleware(
        model, backend=_FakeBackend(), dump_dir=str(workdir / "dumps")
    )
    msgs = _long_tool_message() + [HumanMessage(content="看完了")]
    original_content = msgs[2].content
    mw._create_summary(msgs)
    prompt = model.calls[0]
    # 头尾保留、中段被修剪标记替代
    assert "HEADMARK-" in prompt and "-TAILMARK" in prompt
    assert "MIDMARK-" not in prompt
    assert _TRIM_MARKER in prompt
    # 落盘路径进 prompt（模型可 read_file 按需读全文）
    assert "完整内容已落盘" in prompt
    dumps = list((workdir / "dumps").glob("*.log"))
    assert len(dumps) == 1
    assert str(dumps[0]) in prompt
    # 落盘文件 = 全文
    assert dumps[0].read_text(encoding="utf-8") == original_content
    # 工具调用参数完整保留（file_path 原样进摘要输入——摘要能写出「改动/读过的文件」）
    assert "src/very_long_log.txt" in prompt


def test_tool_result_trim_preserves_original_message(workdir):
    """修剪只影响摘要输入副本：原消息（state/归档用）内容不动。"""
    from langchain_core.messages import HumanMessage

    model = _ScriptedModel([VALID_SUMMARY])
    mw = KeepFirstCompactionMiddleware(
        model, backend=_FakeBackend(), dump_dir=str(workdir / "dumps")
    )
    msgs = _long_tool_message() + [HumanMessage(content="看完了")]
    mw._create_summary(msgs)
    assert msgs[2].content.startswith("HEADMARK-")
    assert "MIDMARK-" in msgs[2].content  # 原文未动


def test_tool_result_trim_no_dump_dir_degraded(workdir):
    """dump_dir=None：修剪仍生效，标记行降级为「未配置落盘目录」。"""
    from langchain_core.messages import HumanMessage

    model = _ScriptedModel([VALID_SUMMARY])
    mw = KeepFirstCompactionMiddleware(model, backend=_FakeBackend())  # 无 dump_dir
    msgs = _long_tool_message() + [HumanMessage(content="看完了")]
    mw._create_summary(msgs)
    prompt = model.calls[0]
    assert "HEADMARK-" in prompt and "MIDMARK-" not in prompt
    assert "未配置落盘目录，仅头尾可用" in prompt
    assert not (workdir / "dumps").exists()  # 没配目录就不落盘


def test_tool_result_trim_dump_failure_degraded(workdir):
    """落盘失败（目录不可写）：修剪仍生效，标记行降级为「落盘失败」。"""
    from langchain_core.messages import HumanMessage

    blocker = workdir / "blocker"
    blocker.write_text("i am a file", encoding="utf-8")
    model = _ScriptedModel([VALID_SUMMARY])
    mw = KeepFirstCompactionMiddleware(
        model, backend=_FakeBackend(), dump_dir=str(blocker / "sub")  # 父级是文件 → mkdir OSError
    )
    msgs = _long_tool_message() + [HumanMessage(content="看完了")]
    mw._create_summary(msgs)
    prompt = model.calls[0]
    assert "HEADMARK-" in prompt and "MIDMARK-" not in prompt
    assert "落盘失败（目录不可写），仅头尾可用" in prompt


def test_short_tool_result_not_trimmed():
    """未超阈值（8000 字符）的工具结果原样进摘要输入。"""
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    model = _ScriptedModel([VALID_SUMMARY])
    mw = KeepFirstCompactionMiddleware(model, backend=_FakeBackend(), dump_dir="ignored")
    short = "S" * 100
    msgs = [
        HumanMessage(content="搜一下"),
        AIMessage(
            content="x",
            tool_calls=[{"name": "grep", "args": {"pattern": "foo"}, "id": "tcs"}],
        ),
        ToolMessage(content=short, tool_call_id="tcs", name="grep"),
        HumanMessage(content="ok"),
    ]
    mw._create_summary(msgs)
    prompt = model.calls[0]
    assert short in prompt
    assert "工具输出过长" not in prompt


def test_factory_disables_truncate_args():
    """AC：工厂两个分支都禁用上游截参数（truncate_args_settings=None → trigger None）。"""
    mw_default = build_compaction_middleware(_ScriptedModel(), _FakeBackend())
    assert mw_default._truncate_args_trigger is None
    mw_auto = build_compaction_middleware(
        _ScriptedModel(), _FakeBackend(), auto_compaction=50000, dump_dir="d"
    )
    assert mw_auto._truncate_args_trigger is None
    assert mw_auto.dump_dir == "d"


def test_agent_wiring_passes_dump_dir(workdir):
    """agent._build_compaction_middleware 把 tool_output_dir(project_root) 传进工厂。"""
    import dataclasses

    from src.agent import _build_compaction_middleware

    cfg = dataclasses.replace(
        make_fake_config(workdir), auto_compaction=50000, keep_first_messages=0
    )
    mw = _build_compaction_middleware(_ScriptedModel(), _FakeBackend(), cfg)
    assert mw is not None
    expected = str(Path(cfg.project_root) / ".jarvis" / "tool-output")
    assert mw.dump_dir == expected