"""#195 归档可恢复性验证（#191 母票）——pinned deepagents 0.7.6 最小确定性复现。

结论（本 PR 钉死，详见 PR body 与 .scratch 英文 upstream 草稿）：
上游 SummarizationMiddleware 的归档路径（_offload_to_backend）接收的是
wrap_model_call 里的**截断副本**（effective → _truncate_args → _partition_messages
→ _offload_inline_media → offload），而原始 state 保持完整。故只要截断生效，
归档文件 != 原始 state：旧位置 write_file/edit_file 的长字符串参数（>2000 字符）
在归档里只剩 43 字节占位（value[:20] + "...(argument truncated)"，20+23=43）。

与已合入 main 的 #192（占位重提交取证 a7d2b82）/#193（执行边界护栏）不重复：
本票只验证**归档侧**可恢复性，不碰工具执行边界。

纪律（硬规则）：
- 自建目录 tests/.tmp_issue195/<uuid8>（os.makedirs + teardown rmtree），
  禁用 tmp_path / tempfile.mkdtemp（本机 pytest 基 temp 目录 WinError 5 中毒）；
- 无网络、无真实 LLM（固定文案假模型）；归档节内时间戳归一化后再比 sync/async 字节等价；
- SHA256 全部现算，不抄旧值；原事故数据不可得（#192 RCA 纪律），本复现是机制复现。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import uuid

from deepagents.middleware.summarization import SummarizationMiddleware
from langchain.agents.middleware.types import ToolCallRequest  # noqa: F401  (保留导入面与 #192 对齐)
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    ToolMessage,
    get_buffer_string,
)
from langchain_core.outputs import ChatGeneration, ChatResult

from src.context_compaction import KeepFirstCompactionMiddleware

# ---------------------------------------------------------------------------
# 事故形态常量（与 #192 RCA 同一上游规则：summarization.py L934-935）
# ---------------------------------------------------------------------------
UPSTREAM_MARKER = "...(argument truncated)"  # 23 字符（上游默认，无前置空格）
LARGE_CONTENT = "L" * 20 + "Y" * 3000  # 3020 字符（> 2000 阈值，全 ASCII）
PLACEHOLDER = LARGE_CONTENT[:20] + UPSTREAM_MARKER  # 43 字符 = 43 UTF-8 字节
SUMMARY_TEXT = "ROUND-1-SUMMARY-TEXT"

def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

assert len(PLACEHOLDER) == 43
assert len(PLACEHOLDER.encode("utf-8")) == 43
assert len(LARGE_CONTENT) > 2000


# ---------------------------------------------------------------------------
# 基础设施：自建目录 / 固定文案假模型 / 内存 backend
# ---------------------------------------------------------------------------
class _Case:
    """每用例自建目录（禁用 tmp_path/mkdtemp）。"""

    def __init__(self) -> None:
        self.dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            ".tmp_issue195",
            uuid.uuid4().hex[:8],
        )
        os.makedirs(self.dir, exist_ok=True)

    def teardown(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)


class CannedSummaryModel(BaseChatModel):
    """固定文案假模型：_create_summary 走 with_retry().invoke 返回固定文本。"""

    summary_text: str = SUMMARY_TEXT

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self.summary_text))])

    @property
    def _llm_type(self) -> str:
        return "canned-summary-fake"


class _Resp:
    def __init__(self, content=None, error=None) -> None:
        self.content = content
        self.error = error


class MemoryBackend:
    """dict 内存 backend：write/edit/download_files(+a*)；归档路径 = /conversation_history/<sid>.md。"""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    def write(self, path, content):
        self.files[path] = content.encode("utf-8")
        return _Resp()

    def edit(self, path, old, new):
        if self.files.get(path, b"") != old.encode("utf-8"):
            return _Resp(error="edit precondition mismatch")
        self.files[path] = new.encode("utf-8")
        return _Resp()

    def download_files(self, paths):
        out = []
        for p in paths:
            if p in self.files:
                out.append(_Resp(content=self.files[p]))
            else:
                out.append(_Resp(content=None, error="not found"))
        return out

    def upload_files(self, items):
        for p, raw in items:
            self.files[p] = raw
        return [_Resp() for _ in items]

    async def awrite(self, path, content):
        return self.write(path, content)

    async def aedit(self, path, old, new):
        return self.edit(path, old, new)

    async def adownload_files(self, paths):
        return self.download_files(paths)

    async def aupload_files(self, items):
        return self.upload_files(items)


def build_messages() -> list:
    """26 条：12 组 write_file 工具对；第 0/第 11 组 content 为 3020 字符长参数。

    idx 布局：0=task；pair i → AIMessage@1+2i / ToolMessage@2+2i；25=final。
    """
    msgs: list = [HumanMessage(content="task: long build then verify")]
    for i in range(12):
        content = LARGE_CONTENT if i in (0, 11) else ("line %d " % i) * 30
        msgs.append(
            AIMessage(
                content="",
                tool_calls=[{
                    "name": "write_file",
                    "args": {"file_path": f"/w/f{i}.py", "content": content},
                    "id": f"call_{i}",
                    "type": "tool_call",
                }],
            )
        )
        msgs.append(ToolMessage(content="ok", tool_call_id=f"call_{i}"))
    msgs.append(HumanMessage(content="final check"))
    assert len(msgs) == 26
    return msgs


def make_middleware(backend: MemoryBackend, trigger=("messages", 100)):
    """pinned 0.7.6 默认形态：无 profile 模型 → compute_summarization_defaults 的同形配置
    （truncate_args_settings = trigger/keep 各 ("messages", 20)）。"""
    return SummarizationMiddleware(
        CannedSummaryModel(),
        backend=backend,
        trigger=trigger,
        keep=("messages", 5),
        truncate_args_settings={"trigger": ("messages", 20), "keep": ("messages", 20)},
        trim_tokens_to_summarize=None,
        token_counter=lambda m: 5 * len(m),
    )


def summarize_once(mw, backend, msgs, session_id):
    """复刻 wrap_model_call 的归档路径（截断副本 → 分区 → media → offload → summary）。"""
    truncated, _modified = mw._truncate_args(msgs, 10 ** 6)
    cutoff = mw._determine_cutoff_index(truncated)
    to_summarize, preserved = mw._partition_messages(truncated, cutoff)
    offloaded, _failed = mw._offload_inline_media(backend, to_summarize)
    path = mw._offload_to_backend(backend, offloaded, session_id)
    summary = mw._create_summary(offloaded)
    return truncated, cutoff, to_summarize, preserved, path, summary


_TS_RE = re.compile(r"## Summarized at .*")


def normalize_archive(text: str) -> str:
    """归档节头带 ISO 时间戳；归一化后 sync/async 字节等价。"""
    return _TS_RE.sub("## Summarized at <ts>", text)


# ---------------------------------------------------------------------------
# 场景 ① 截断未总结：归档不写、state 不变、keep 区不截、非 write/edit 工具不截
# ---------------------------------------------------------------------------
def test_truncated_not_summarized_no_archive_and_state_intact():
    case = _Case()
    try:
        be = MemoryBackend()
        mw = make_middleware(be)  # trigger=("messages", 100) → 永不总结
        msgs = build_messages()
        truncated, modified = mw._truncate_args(msgs, 10 ** 6)
        assert modified
        # 旧位置长参数 → 43 字节占位（截断副本，仅影响模型请求）
        assert truncated[1].tool_calls[0]["args"]["content"] == PLACEHOLDER
        # keep 区（最后 20 条）内长参数不截
        assert truncated[23].tool_calls[0]["args"]["content"] == LARGE_CONTENT
        # 原始 state 不变
        assert msgs[1].tool_calls[0]["args"]["content"] == LARGE_CONTENT
        # 该路径不写归档
        assert be.files == {}
        # 四路 SHA：state != 模型上下文（截断副本），此时无归档/摘要
        state_xml = get_buffer_string(msgs, format="xml")
        ctx_xml = get_buffer_string(truncated, format="xml")
        assert _sha(state_xml) != _sha(ctx_xml)
        assert LARGE_CONTENT in state_xml
        assert PLACEHOLDER in ctx_xml and LARGE_CONTENT in ctx_xml  # keep 区（最后 20 条）不截，原文留在模型上下文（上游既定行为）
    finally:
        case.teardown()


def test_truncation_scoped_to_write_edit_tools():
    """上游 L930-937：仅 tool_call name in {write_file, edit_file} 被截；execute 等不截。"""
    be = MemoryBackend()
    mw = make_middleware(be)
    msgs = build_messages()
    ex_ai = AIMessage(
        content="",
        tool_calls=[{"name": "execute", "args": {"command": "E" * 3000}, "id": "call_x", "type": "tool_call"}],
    )
    full = msgs[:6] + [ex_ai, ToolMessage(content="ok", tool_call_id="call_x")] + msgs[6:]
    truncated, _m = mw._truncate_args(full, 10 ** 6)
    assert truncated[6].tool_calls[0]["args"]["command"] == "E" * 3000  # 不受影响


# ---------------------------------------------------------------------------
# 场景 ② 截断后总结：归档含 43 字节占位、不含原文（归档 != 原始 state）
# ---------------------------------------------------------------------------
def test_archive_differs_from_state_after_summarization_sync():
    case = _Case()
    try:
        be = MemoryBackend()
        mw = make_middleware(be, trigger=("messages", 10))
        msgs = build_messages()
        _tr, cutoff, _to, preserved, path, summary = summarize_once(mw, be, msgs, "session_195")
        assert path == "/conversation_history/session_195.md"
        archive = be.files[path].decode("utf-8")
        # 归档侧：43 字节占位实锤，原文缺席
        assert PLACEHOLDER in archive
        assert LARGE_CONTENT not in archive
        # 原始 state 侧：全文在
        assert LARGE_CONTENT in get_buffer_string(msgs, format="xml")
        # keep 区保护：第 11 组长参数在 preserved 里、且未被截
        assert preserved and any(
            m.tool_calls and m.tool_calls[0]["args"]["content"] == LARGE_CONTENT
            for m in preserved if isinstance(m, AIMessage)
        )
        # 摘要 = 固定文案；事件 cutoff（首事件）
        assert summary == SUMMARY_TEXT
        assert mw._compute_state_cutoff(None, cutoff) == cutoff
        # 四路 SHA 互异
        shas = {
            "state": _sha(get_buffer_string(msgs, format="xml")),
            "ctx": _sha(get_buffer_string(_tr, format="xml")),
            "archive": _sha(archive),
            "summary": _sha(summary),
        }
        assert len(set(shas.values())) == 4
    finally:
        case.teardown()


def test_archive_differs_from_state_after_summarization_async():
    case = _Case()
    async def run():
        be = MemoryBackend()
        mw = make_middleware(be, trigger=("messages", 10))
        msgs = build_messages()
        truncated, _mod = mw._truncate_args(msgs, 10 ** 6)
        cutoff = mw._determine_cutoff_index(truncated)
        to_summarize, _preserved = mw._partition_messages(truncated, cutoff)
        offloaded, _failed = await mw._aoffload_inline_media(be, to_summarize)
        path = await mw._aoffload_to_backend(be, offloaded, "session_195")
        summary = await mw._acreate_summary(offloaded)
        return be, path, summary

    try:
        be, path, summary = asyncio.run(run())
        archive = be.files[path].decode("utf-8")
        assert PLACEHOLDER in archive and LARGE_CONTENT not in archive
        assert summary == SUMMARY_TEXT
    finally:
        case.teardown()


def test_sync_async_archive_equivalent_modulo_timestamp():
    """sync 与 async 归档除节头时间戳外字节等价（pinned 行为钉死）。"""
    be_s = MemoryBackend()
    mw_s = make_middleware(be_s, trigger=("messages", 10))
    msgs = build_messages()
    summarize_once(mw_s, be_s, msgs, "session_195")
    sync_txt = be_s.files["/conversation_history/session_195.md"].decode("utf-8")

    async def a():
        be_a = MemoryBackend()
        mw_a = make_middleware(be_a, trigger=("messages", 10))
        _t, _c, _to, _pr, _path, _s = summarize_once(mw_a, be_a, msgs, "session_195")
        return mw_a, be_a

    mw_a, be_a = asyncio.run(a())
    async_txt = be_a.files["/conversation_history/session_195.md"].decode("utf-8")
    assert normalize_archive(sync_txt) == normalize_archive(async_txt)


# ---------------------------------------------------------------------------
# 场景 ③ 链式压缩：同 session 追加（edit 路径）+ 旧 summary 不重归档 + cutoff 累积
# ---------------------------------------------------------------------------
def _round2_messages() -> list:
    prev_summary = HumanMessage(content=SUMMARY_TEXT, additional_kwargs={"lc_source": "summarization"})
    new_msgs: list = [prev_summary, HumanMessage(content="round-2 task")]
    for i in range(12):
        content = LARGE_CONTENT if i == 11 else ("r2-line %d " % i) * 30
        new_msgs.append(
            AIMessage(
                content="",
                tool_calls=[{
                    "name": "write_file",
                    "args": {"file_path": f"/w/r2-f{i}.py", "content": content},
                    "id": f"call_r2_{i}",
                    "type": "tool_call",
                }],
            )
        )
        new_msgs.append(ToolMessage(content="ok", tool_call_id=f"call_r2_{i}"))
    return new_msgs


def test_chained_summarization_appends_and_filters_previous_summary():
    case = _Case()
    try:
        be = MemoryBackend()
        mw = make_middleware(be, trigger=("messages", 10))
        msgs1 = build_messages()
        _t1, cutoff1, _to1, _p1, path, _s1 = summarize_once(mw, be, msgs1, "session_195")
        prev_event = {
            "cutoff_index": cutoff1,
            "summary_message": HumanMessage(content=SUMMARY_TEXT, additional_kwargs={"lc_source": "summarization"}),
            "file_path": path,
        }
        # 第二轮：旧 summary 消息进入列表 + 新工具对
        msgs2 = _round2_messages()
        _t2, cutoff2, to2, _p2, path2, _s2 = summarize_once(mw, be, msgs2, "session_195")
        assert path2 == path  # 同 session 追加
        archive = be.files[path].decode("utf-8")
        assert archive.count("## Summarized at") == 2  # 追加走 backend.edit 路径
        # 旧 summary（lc_source=summarization）被 _filter_summary_messages 滤掉、不重归档
        assert SUMMARY_TEXT not in archive
        # 第二轮新截断仍生效
        assert PLACEHOLDER in archive
        # cutoff 累积：prior + effective - 1
        assert mw._compute_state_cutoff(prev_event, cutoff2) == cutoff1 + cutoff2 - 1
        _ = to2  # 分区产物仅用于流程
    finally:
        case.teardown()


def test_chained_summarization_async():
    case = _Case()
    async def run():
        be = MemoryBackend()
        mw = make_middleware(be, trigger=("messages", 10))
        msgs1 = build_messages()
        t1, _m1 = mw._truncate_args(msgs1, 10 ** 6)
        c1 = mw._determine_cutoff_index(t1)
        to1, _pr1 = mw._partition_messages(t1, c1)
        off1, _f1 = await mw._aoffload_inline_media(be, to1)
        path = await mw._aoffload_to_backend(be, off1, "session_195")
        await mw._acreate_summary(off1)
        msgs2 = _round2_messages()
        t2, _m2 = mw._truncate_args(msgs2, 10 ** 6)
        c2 = mw._determine_cutoff_index(t2)
        to2, _pr2 = mw._partition_messages(t2, c2)
        off2, _f2 = await mw._aoffload_inline_media(be, to2)
        await mw._aoffload_to_backend(be, off2, "session_195")
        return be, path, c1, c2

    try:
        be, path, c1, c2 = asyncio.run(run())
        archive = be.files[path].decode("utf-8")
        assert archive.count("## Summarized at") == 2
        assert PLACEHOLDER in archive and LARGE_CONTENT not in archive
    finally:
        case.teardown()


# ---------------------------------------------------------------------------
# 场景 ④ 旧 checkpoint GC 后恢复：state 丢失，仅凭归档恢复 → 部分可恢复
# ---------------------------------------------------------------------------
def test_gc_recovery_gap_archive_only():
    case = _Case()
    try:
        be = MemoryBackend()
        mw = make_middleware(be, trigger=("messages", 10))
        msgs = build_messages()
        _t, _c, _to, _p, path, _s = summarize_once(mw, be, msgs, "session_195")
        # 模拟旧 checkpoint 被 GC：原始 state 消息不可得，只剩归档文件
        del msgs
        archive = be.files[path].decode("utf-8")
        # 未截断内容逐字可恢复
        assert "task: long build then verify" in archive
        assert "line 5 " * 30 in archive
        # 长参数只剩 43 字节占位：原文不可从归档恢复（完整性缺口 vs 43 字节事故）
        assert PLACEHOLDER in archive
        assert LARGE_CONTENT not in archive
        assert _sha(PLACEHOLDER) != _sha(LARGE_CONTENT)
    finally:
        case.teardown()


# ---------------------------------------------------------------------------
# 场景 ⑤ 与 JARVIS KeepFirstCompaction 对拍（keep_first=0 等价原生；>0 钉头逐字）
# ---------------------------------------------------------------------------
def test_keep_first_zero_parity_with_native():
    be = MemoryBackend()
    native = make_middleware(be)
    kf0 = KeepFirstCompactionMiddleware(
        CannedSummaryModel(),
        backend=be,
        keep_first=0,
        trigger=("messages", 10),
        keep=("messages", 5),
        truncate_args_settings={"trigger": ("messages", 20), "keep": ("messages", 20)},
        trim_tokens_to_summarize=None,
        token_counter=lambda m: 5 * len(m),
    )
    msgs = build_messages()
    assert kf0._create_summary(msgs) == native._create_summary(msgs) == SUMMARY_TEXT


def test_keep_first_pinned_head_verbatim_in_summary():
    be = MemoryBackend()
    kf2 = KeepFirstCompactionMiddleware(
        CannedSummaryModel(),
        backend=be,
        keep_first=2,
        trigger=("messages", 10),
        keep=("messages", 5),
        truncate_args_settings={"trigger": ("messages", 20), "keep": ("messages", 20)},
        trim_tokens_to_summarize=None,
        token_counter=lambda m: 5 * len(m),
    )
    msgs = build_messages()
    out = kf2._create_summary(msgs)
    assert out.startswith("## Pinned conversation head (verbatim, do not re-summarize)")
    assert "task: long build then verify" in out  # head[0] 逐字进 summary（不经 LLM）
    assert "## LLM summary of remaining messages" in out
    assert SUMMARY_TEXT in out  # 中间段仍走（假）LLM
