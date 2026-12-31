"""上下文压缩 keep-first（默认 0）单元测试。
覆盖默认（纯上游）与钉头行为、工厂 trigger/trim 语义。全内存 fake，零磁盘。
"""

import asyncio
from types import SimpleNamespace

from langchain.agents.middleware.types import ModelRequest
from langchain_core.messages import AIMessage, HumanMessage

from src.context_compaction import (
    KeepFirstCompactionMiddleware,
    build_compaction_middleware,
)

# #360: nudge 校验要求七节 + Work State 三子节标题齐全；fake 模型返回固定
# 合模板摘要，使既有行为测试不被 nudge 重试干扰（nudge 本身由
# tests/test_issue360_compaction_shape.py 单独覆盖）。
VALID_SUMMARY = """## Objective
- （none）
## Requirements
- （none）
## Decisions
- （none）
## Work State
### Completed
- （none）
### Active
- （none）
### Blocked
- （none）
## Next Move
1. （none）
## Relevant Files
- （none）
## Important Context
- （none）"""


class _FakeModel:
    def __init__(self, profile=None):
        self.profile = profile
        self._llm_type = "openai-chat"
        self.calls = []
        self.acalls = []

    def with_retry(self, *args, **kwargs):
        """langchain 1.3.x calls with_retry() with no args; 1.5.x passes
        retry_if_exception_type=...; accept both, return self to keep invoke logging."""
        return self

    def invoke(self, prompt, config=None, **kwargs):
        self.calls.append(prompt)
        return SimpleNamespace(text="SUMMARY-%d\n%s" % (len(self.calls), VALID_SUMMARY))

    async def ainvoke(self, prompt, config=None, **kwargs):
        self.acalls.append(prompt)
        return SimpleNamespace(text="ASYM-%d\n%s" % (len(self.acalls), VALID_SUMMARY))


class _FakeBackend:
    def __init__(self):
        self.written = []
        self.downloaded = []

    def download_files(self, *args, **kwargs):
        self.downloaded.append((args, kwargs))
        return []

    def write(self, *args, **kwargs):
        self.written.append((args, kwargs))
        return SimpleNamespace(error=None)

    def edit(self, *args, **kwargs):
        return SimpleNamespace(error=None)

    async def adownload_files(self, *args, **kwargs):
        self.downloaded.append((args, kwargs))
        return []

    async def awrite(self, *args, **kwargs):
        self.written.append((args, kwargs))
        return SimpleNamespace(error=None)

    async def aedit(self, *args, **kwargs):
        return SimpleNamespace(error=None)


def _msgs():
    return [HumanMessage(content="HEAD-0"), HumanMessage(content="MID-1"), AIMessage(content="MID-2")]


# ---- 默认 keep_first=0：纯上游，全量进 LLM prompt，结果无 Pinned 段
def test_default_no_pinned():
    model = _FakeModel()
    mw = KeepFirstCompactionMiddleware(model, backend=_FakeBackend())
    out = mw._create_summary(_msgs())
    assert len(model.calls) == 1
    assert "HEAD-0" in model.calls[0]
    assert "MID-1" in model.calls[0]
    assert "MID-2" in model.calls[0]
    assert "Pinned conversation head" not in out


# ---- keep_first=1：开头逐字钉住，LLM 只处理 middle
def test_pinned_head():
    model = _FakeModel()
    mw = KeepFirstCompactionMiddleware(model, backend=_FakeBackend(), keep_first=1)
    out = mw._create_summary(_msgs())
    assert len(model.calls) == 1
    assert "Pinned conversation head" in out
    assert "HEAD-0" in out
    assert "MID-1" in model.calls[0]
    assert "MID-2" in model.calls[0]
    assert "HEAD-0" not in model.calls[0]


# ---- keep_first=1 且 middle 空：0 次 LLM + 占位 + 仍钉 head
def test_pinned_middle_empty():
    model = _FakeModel()
    mw = KeepFirstCompactionMiddleware(model, backend=_FakeBackend(), keep_first=1)
    out = mw._create_summary([HumanMessage(content="ONLY")])
    assert len(model.calls) == 0
    assert "ONLY" in out
    assert "No previous conversation history" in out
    assert "Pinned conversation head" in out


# ---- 链式传播：更早的 head 原文随 summary 继续逐字保留
def test_chained_propagation():
    model = _FakeModel()
    mw = KeepFirstCompactionMiddleware(model, backend=_FakeBackend(), keep_first=1)
    first = mw._create_summary([HumanMessage(content="HEAD-0"), AIMessage(content="MID-1")])
    assert "HEAD-0" in first
    prior = HumanMessage(content=first, additional_kwargs={"lc_source": "summarization"})
    second = mw._create_summary([prior, HumanMessage(content="MA"), AIMessage(content="MB")])
    assert "HEAD-0" in second


# ---- async 与 sync 行为一致
def test_async_matches_sync():
    model = _FakeModel()
    mw = KeepFirstCompactionMiddleware(model, backend=_FakeBackend(), keep_first=1)
    msgs = [HumanMessage(content="HEAD-0"), HumanMessage(content="MID-1")]
    out = asyncio.run(mw._acreate_summary(msgs))
    assert len(model.acalls) == 1
    assert "HEAD-0" in out
    assert "MID-1" in model.acalls[0]
    assert "HEAD-0" not in model.acalls[0]


# ---- 工厂：默认（profile=None）走 tokens 170000 / messages 6，keep_first=0
def test_factory_default():
    mw = build_compaction_middleware(_FakeModel(), _FakeBackend())
    assert mw.keep_first == 0
    assert mw._lc_helper.trigger == ("tokens", 170000)
    assert mw._lc_helper.keep == ("messages", 6)


# ---- 工厂：profile 带 int max_input_tokens → trigger fraction 0.85；
# #360 起 keep 不再用 fraction 0.10 比例窗，统一 ("messages", keep_recent 默认 6)
def test_factory_profile_fraction():
    model = _FakeModel(profile={"max_input_tokens": 131072})
    mw = build_compaction_middleware(model, _FakeBackend())
    assert mw._lc_helper.trigger == ("fraction", 0.85)
    assert mw._lc_helper.keep == ("messages", 6)


# ---- 工厂：auto>0 → trigger=("tokens", N)
def test_factory_auto_tokens_trigger():
    mw = build_compaction_middleware(_FakeModel(), _FakeBackend(), auto_compaction=5)
    assert mw._lc_helper.trigger == ("tokens", 5)
    assert mw.keep_first == 0


# ---- 工厂：auto>0 未显式传 trim → 保留类默认 4000（修复透传漂移）
def test_factory_auto_trim_default_4000():
    mw = build_compaction_middleware(_FakeModel(), _FakeBackend(), auto_compaction=5)
    assert mw._lc_helper.trim_tokens_to_summarize == 4000


# ---- 工厂：auto>0 显式传 trim → 用传入值
def test_factory_auto_trim_explicit():
    mw = build_compaction_middleware(_FakeModel(), _FakeBackend(), auto_compaction=5, trim_tokens_to_summarize=123)
    assert mw._lc_helper.trim_tokens_to_summarize == 123

# ---- wrap_model_call 全路径：触发→钉头 summary→保留尾部→备份落盘→事件
def test_wrap_model_call_full_path():
    model = _FakeModel()
    backend = _FakeBackend()
    mw = KeepFirstCompactionMiddleware(
        model,
        backend=backend,
        trigger=("messages", 4),
        keep=("messages", 2),
        keep_first=1,
    )
    # middle（keep_first=1 之后的待裁段）须以 human 开头：上游 trim_messages
    # 用 start_on="human"，前导 ai 消息会被丢弃，故此处排布为 human 起头。
    msgs = [
        HumanMessage(content="HEAD-0"),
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

    request = ModelRequest(model=model, messages=list(msgs), state={})
    resp = mw.wrap_model_call(request, handler)
    assert len(seen) == 1
    out_msgs = seen[0].messages
    assert len(out_msgs) == 3
    summary_msg, kept_a, kept_b = out_msgs
    assert summary_msg.additional_kwargs["lc_source"] == "summarization"
    assert "Pinned conversation head" in summary_msg.content
    assert "HEAD-0" in summary_msg.content
    assert kept_a.content == "A4" and kept_b.content == "H5"
    # 备份已落盘（write 被调用，路径含 conversation_history）
    assert any("conversation_history" in str(a) for a, _ in backend.written)
    # 事件携带 cutoff 与 summary message
    ev = resp.command.update["_summarization_event"]
    assert ev["cutoff_index"] == 4
    assert ev["summary_message"] is summary_msg
    assert "HEAD-0" not in model.calls[0]
    assert "H1" in model.calls[0]


# ---------------------------------------------------------------------------
# #363: 杂务小模型（summary_model 注入 + 失败回落主模型）
# ---------------------------------------------------------------------------


class _RaisingModel:
    """必抛异常的小模型（回落路径用；with_retry 返回自身，与 _FakeModel 同纪律）。"""

    def __init__(self):
        self._llm_type = "raising-fake"
        self.profile = None
        self.calls = 0

    def with_retry(self, *args, **kwargs):
        return self

    def invoke(self, prompt, config=None, **kwargs):
        self.calls += 1
        raise RuntimeError("small down")

    async def ainvoke(self, prompt, config=None, **kwargs):
        self.calls += 1
        raise RuntimeError("small down")


def test_small_model_preferred_for_summary():
    """#363 AC③: 配置小模型 → 摘要调用走小模型（主模型零调用，mock 断言）。"""
    main = _FakeModel()
    small = _FakeModel()
    mw = KeepFirstCompactionMiddleware(main, backend=_FakeBackend(), summary_model=small)
    out = mw._create_summary(_msgs())
    assert len(small.calls) == 1
    assert main.calls == []
    assert "SUMMARY" in out


def test_small_model_failure_falls_back_to_main():
    """#363 AC③: 小模型调用失败 → 回落主模型，压缩照常成功。"""
    main = _FakeModel()
    small = _RaisingModel()
    mw = KeepFirstCompactionMiddleware(main, backend=_FakeBackend(), summary_model=small)
    out = mw._create_summary(_msgs())
    assert small.calls == 1
    assert len(main.calls) == 1
    assert "SUMMARY" in out


def test_no_small_model_old_behavior():
    """#363 AC④: 未配置 summary_model → 仅主模型（与旧行为一字不差）。"""
    main = _FakeModel()
    mw = KeepFirstCompactionMiddleware(main, backend=_FakeBackend())
    assert mw._small_summary_model is None
    mw._create_summary(_msgs())
    assert len(main.calls) == 1


def test_async_small_model_and_fallback():
    """#363: async 路径同语义——小模型优先 / 失败回落主模型。"""
    main = _FakeModel()
    small = _FakeModel()
    mw = KeepFirstCompactionMiddleware(main, backend=_FakeBackend(), summary_model=small)
    out = asyncio.run(mw._acreate_summary(_msgs()))
    assert len(small.acalls) == 1
    assert main.acalls == []
    assert "ASYM" in out

    main2 = _FakeModel()
    small2 = _RaisingModel()
    mw2 = KeepFirstCompactionMiddleware(main2, backend=_FakeBackend(), summary_model=small2)
    out2 = asyncio.run(mw2._acreate_summary(_msgs()))
    assert small2.calls == 1
    assert len(main2.acalls) == 1
    assert "ASYM" in out2


def test_factory_passes_summary_model():
    """#363: 工厂两个分支（auto_compaction / defaults）都透传 summary_model。"""
    small = _FakeModel()
    mw = build_compaction_middleware(_FakeModel(), _FakeBackend(), keep_first=1, summary_model=small)
    assert mw._small_summary_model is small  # with_retry 返回自身（fake 纪律）
    mw2 = build_compaction_middleware(_FakeModel(), _FakeBackend(), keep_first=1)
    assert mw2._small_summary_model is None
    mw3 = build_compaction_middleware(_FakeModel(), _FakeBackend(), summary_model=small)
    assert mw3._small_summary_model is small
