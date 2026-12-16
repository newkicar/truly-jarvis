"""#192 RCA 确定性复现 + #193 截断占位符护栏套件。

事故背景（#191 母票）：deepagents SummarizationMiddleware 压缩旧工具调用时
把 write_file 的长参数截成 43 字节占位（20 字符原文前缀 + "...(argument truncated)"），
模型在压缩后轮次把截断副本当"原文"重发 → 磁盘上的 7168 字节长文件被静默覆盖。

纪律：tests/.tmp_truncation_guard/<uuid8> 自建目录（os.makedirs，禁用 tmp_path/mkdtemp），
每个用例 teardown rmtree 清理。

分组（票映射）：
- A（#192）：三组对照 + 参数流转证据关联（无护栏真实写盘，钉死事故机制 + 43 字节归因）
- B/C/D/E/F（#193）：护栏单元 / async / YOLO 不绕过 / 拒绝无磁盘副作用 / HITL 最终入参
- G（#193 红测）：接线 — 主代理与 researcher/knowledge_keeper/config 子代理全部挂载，
  且位置在 DoomLoop/NoProgress 之后（最终工具执行边界）
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import uuid
from pathlib import Path

from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from src.permissions import build_permission_interrupts, yolo_active, yolo_off, yolo_on
from src.truncation_guard import TruncationGuardMiddleware

# ---------------------------------------------------------------------------
# #192 事故形态常量（长度断言钉死；SHA 由常量现算，不抄旧值）
# ---------------------------------------------------------------------------
_HEADER20 = "# -*- coding: utf-8 "  # 20 字符（末位空格）
LONG_CONTENT = _HEADER20 + "#\n" + "A" * 7146  # 7168 字符 = 7168 UTF-8 字节（全 ASCII）
LONG_SHA = hashlib.sha256(LONG_CONTENT.encode("utf-8")).hexdigest()

UPSTREAM_MARKER = "...(argument truncated)"  # 23 字符（上游 L610 默认，无空格）
PLACEHOLDER = LONG_CONTENT[:20] + UPSTREAM_MARKER  # 43 字符 = 43 UTF-8 字节（= 事故数字）
PH_SHA = hashlib.sha256(PLACEHOLDER.encode("utf-8")).hexdigest()

UPSTREAM_MARKER2 = "...(truncated)"  # 14 字符（上游 doc 示例形态）


def _assert_lengths() -> None:
    assert len(_HEADER20) == 20
    assert len(LONG_CONTENT) == 7168
    assert len(UPSTREAM_MARKER) == 23
    assert len(UPSTREAM_MARKER2) == 14
    assert len(PLACEHOLDER) == 43
    assert len(PLACEHOLDER.encode("utf-8")) == 43
    assert PH_SHA != LONG_SHA


_assert_lengths()


# ---------------------------------------------------------------------------
# 基础设施：自建目录 / 假模型 / 假磁盘 backend / handler
# ---------------------------------------------------------------------------
class _Case:
    """每用例自建目录（本机 pytest 基 temp 目录中毒 → 禁用 tmp_path/mkdtemp）。"""

    def __init__(self) -> None:
        self.dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            ".tmp_truncation_guard",
            uuid.uuid4().hex[:8],
        )
        os.makedirs(self.dir, exist_ok=True)

    def teardown(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    def read(self, name: str) -> str:
        with open(os.path.join(self.dir, name), encoding="utf-8") as f:
            return f.read()

# ---------------------------------------------------------------------------
# p02 基础设施：假模型 / 假磁盘 backend / handler / 请求构造
# ---------------------------------------------------------------------------


class ResendFakeModel(BaseChatModel):
    """#192 重发假模型：压缩后把给定参数原样重发为一个工具调用。"""

    tool_call_args: dict
    tool_name: str = "write_file"
    tool_call_id: str = "tc-rca-192"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        tc = {
            "name": self.tool_name,
            "args": self.tool_call_args,
            "id": self.tool_call_id,
            "type": "tool_call",
        }
        return ChatResult(
            generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[tc]))]
        )

    @property
    def _llm_type(self) -> str:
        return "resend-fake"


def _model_tool_call(args, tool_name="write_file"):
    """取假模型输出的 tool_calls[0]（验证参数流转：模型 → 工具调用）。"""
    model = ResendFakeModel(tool_call_args=args, tool_name=tool_name)
    out = model.invoke([])
    tc = out.tool_calls[0]
    assert tc["name"] == tool_name
    assert tc["args"] == args
    return tc


class _FakeDiskBackend:
    """模拟 deepagents write_file 的落盘语义：直接写盘，返回人类可读结果串。"""

    def __init__(self, root):
        self.root = root

    def write_file(self, file_path, content):
        target = os.path.join(self.root, os.path.basename(file_path))
        with open(target, "w", encoding="utf-8") as f:
            f.write(content)
        return f"written {len(content)} chars to {os.path.basename(file_path)}"


def _write_handler(backend, called):
    """真 handler：写盘 + 记录调用（证明护栏拒绝发生在写入之前）。"""

    def handler(request):
        tc = request.tool_call
        out = backend.write_file(tc["args"]["file_path"], tc["args"]["content"])
        called.append(tc)
        return ToolMessage(content=out, name=tc["name"], tool_call_id=tc["id"])

    return handler


def _passthrough_handler(called, tool_name="write_file"):
    """不碰盘 handler：记录调用并返回 ok（护栏单测放行路径）。"""

    def handler(request):
        tc = request.tool_call
        called.append(tc)
        return ToolMessage(content="ok", name=tc["name"], tool_call_id=tc["id"])

    return handler


def _req(tool, args, tc_id="tc-001"):
    return ToolCallRequest(
        tool_call={"name": tool, "args": args, "id": tc_id},
        tool=None,
        state=None,
        runtime=None,
    )

# ---------------------------------------------------------------------------
# A 组（#192）：三组对照 + 证据关联 —— 无护栏真实落盘
# 归因限制（必须同读）：
#   - 原事故文件内容/SHA 不可得，thread_id 为合成关联键（非真实事故会话）；
#   - 机制与 43 字节形态由 A1-A3 对照钉死，不拿 marker 时间 / proxy 零命中冒充因果。
# ---------------------------------------------------------------------------


def test_a1_resend_placeholder_corrupts_file():
    """A1：压缩后模型重发占位符 → 7168 字节文件被 43 字节占位符静默覆盖。"""
    c = _Case()
    try:
        backend = _FakeDiskBackend(c.dir)
        backend.write_file("report.txt", LONG_CONTENT)
        raw = c.read("report.txt").encode("utf-8")
        assert len(raw) == 7168
        assert hashlib.sha256(raw).hexdigest() == LONG_SHA
        # 压缩后模型把截断副本当"原文"重发（参数流转：模型 → tool_call）
        tc = _model_tool_call({"file_path": "report.txt", "content": PLACEHOLDER})
        out = backend.write_file(tc["args"]["file_path"], tc["args"]["content"])
        assert out.startswith("written 43 chars")
        raw2 = c.read("report.txt").encode("utf-8")
        assert len(raw2) == 43
        assert hashlib.sha256(raw2).hexdigest() == PH_SHA
        assert PH_SHA != LONG_SHA
    finally:
        c.teardown()


def test_a2_full_args_after_compression_ok():
    """A2：压缩后仍是全参重发 → 文件不变（对照组，无损坏）。"""
    c = _Case()
    try:
        backend = _FakeDiskBackend(c.dir)
        backend.write_file("report.txt", LONG_CONTENT)
        tc = _model_tool_call({"file_path": "report.txt", "content": LONG_CONTENT})
        out = backend.write_file(tc["args"]["file_path"], tc["args"]["content"])
        assert out.startswith("written 7168 chars")
        back = c.read("report.txt")
        assert back == LONG_CONTENT
        assert len(back.encode("utf-8")) == 7168
    finally:
        c.teardown()


def test_a3_baseline_write_full_content():
    """A3：基线 —— 原始长内容完整写入（未经压缩）。"""
    c = _Case()
    try:
        backend = _FakeDiskBackend(c.dir)
        out = backend.write_file("report.txt", LONG_CONTENT)
        assert out.startswith("written 7168 chars")
        back = c.read("report.txt")
        assert back == LONG_CONTENT
        assert hashlib.sha256(back.encode("utf-8")).hexdigest() == LONG_SHA
    finally:
        c.teardown()


def test_a4_evidence_correlation_table():
    """参数流转证据关联表（长度 + SHA256；UTF-8 字节与字符分开记录）。

    thread_id 为合成关联键（非真实事故会话）；原事故文件内容不可得——
    归因限制见模块 docstring：机制由 A1-A3 对照钉死，不拿 marker 时间/proxy 零命中冒充因果。
    """
    rows = [
        {
            "thread_id": "thread-rca-192",
            "checkpoint_id": "ckpt-0001",
            "tool_call_id": "tc-001",
            "stage": "原始长内容写入",
            "content": LONG_CONTENT,
        },
        {
            "thread_id": "thread-rca-192",
            "checkpoint_id": "ckpt-0019",
            "tool_call_id": "tc-019",
            "stage": "压缩后占位符重发（损坏发生）",
            "content": PLACEHOLDER,
        },
        {
            "thread_id": "thread-rca-192",
            "checkpoint_id": "ckpt-0020",
            "tool_call_id": "tc-020",
            "stage": "恢复后完整重发",
            "content": LONG_CONTENT,
        },
    ]
    table = []
    for r in rows:
        raw = r["content"].encode("utf-8")
        table.append(
            {
                "thread_id": r["thread_id"],
                "checkpoint_id": r["checkpoint_id"],
                "tool_call_id": r["tool_call_id"],
                "stage": r["stage"],
                "char_len": len(r["content"]),
                "utf8_byte_len": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        )
    assert [t["sha256"] for t in table] == [LONG_SHA, PH_SHA, LONG_SHA]
    for t in table:
        assert t["char_len"] == t["utf8_byte_len"]  # 全 ASCII → 字符数 == 字节数
    assert table[0]["utf8_byte_len"] == 7168
    assert table[1]["utf8_byte_len"] == 43

# ---------------------------------------------------------------------------
# B 组（#193）：护栏单元 —— 不碰盘，均走 _passthrough_handler
# ---------------------------------------------------------------------------


def test_b_blocks_write_file_placeholder():
    guard = TruncationGuardMiddleware()
    called = []
    out = guard.wrap_tool_call(
        _req("write_file", {"file_path": "r.txt", "content": PLACEHOLDER}),
        _passthrough_handler(called),
    )
    assert out.status == "error"
    assert "truncation-guard" in out.content
    assert "read_file" in out.content
    assert out.name == "write_file"
    assert out.tool_call_id == "tc-001"
    assert called == []


def test_b_blocks_write_alias():
    """工具名别名 write 同规则覆盖。"""
    guard = TruncationGuardMiddleware()
    called = []
    out = guard.wrap_tool_call(
        _req("write", {"file_path": "r.txt", "content": LONG_CONTENT[:20] + UPSTREAM_MARKER2}),
        _passthrough_handler(called),
    )
    assert out.status == "error"
    assert "truncation-guard" in out.content
    assert called == []


def test_b_blocks_edit_strings():
    guard = TruncationGuardMiddleware()
    for field in ("old_string", "new_string"):
        called = []
        args = {"file_path": "r.txt"}
        args[field] = PLACEHOLDER
        out = guard.wrap_tool_call(
            _req("edit_file", args),
            _passthrough_handler(called),
        )
        assert out.status == "error"
        assert field in out.content
        assert called == []


def test_b_blocks_incident_43_byte_form():
    from src.truncation_guard import _is_truncated_placeholder

    assert _is_truncated_placeholder(PLACEHOLDER) == UPSTREAM_MARKER
    assert _is_truncated_placeholder(LONG_CONTENT[:20] + UPSTREAM_MARKER2) == UPSTREAM_MARKER2
    assert _is_truncated_placeholder(LONG_CONTENT) is None
    assert _is_truncated_placeholder("") is None
    assert _is_truncated_placeholder(123) is None


def test_b_passes_short_and_long_content():
    guard = TruncationGuardMiddleware()
    called = []
    handler = _passthrough_handler(called)
    ok1 = guard.wrap_tool_call(
        _req("write_file", {"file_path": "r.txt", "content": "hi"}),
        handler,
    )
    ok2 = guard.wrap_tool_call(
        _req("write_file", {"file_path": "r.txt", "content": LONG_CONTENT}),
        handler,
    )
    assert ok1.content == "ok"
    assert ok2.content == "ok"
    assert len(called) == 2


def test_b_passes_unicode_multiline():
    guard = TruncationGuardMiddleware()
    called = []
    content = "第一行 中文 α\n第二行 éè\n第三行 123\n"
    out = guard.wrap_tool_call(
        _req("write_file", {"file_path": "r.txt", "content": content}),
        _passthrough_handler(called),
    )
    assert out.content == "ok"
    assert len(called) == 1


def test_b_passes_marker_in_middle_of_text():
    """marker 出现在文本中间（非内容结尾）→ 放行；护栏只认结尾占位形态。"""
    guard = TruncationGuardMiddleware()
    called = []
    content = "line1\n" + UPSTREAM_MARKER + "\nline3\n" + UPSTREAM_MARKER2 + "end"
    out = guard.wrap_tool_call(
        _req("write_file", {"file_path": "r.txt", "content": content}),
        _passthrough_handler(called),
    )
    assert out.content == "ok"
    assert len(called) == 1


def test_b_passes_long_prefix_before_marker():
    """前缀 30 字符 > 24 容忍上限 → 放行（误放行权衡：合法长文本恰好同尾形态）。"""
    guard = TruncationGuardMiddleware()
    called = []
    out = guard.wrap_tool_call(
        _req("write_file", {"file_path": "r.txt", "content": "B" * 30 + UPSTREAM_MARKER}),
        _passthrough_handler(called),
    )
    assert out.content == "ok"
    assert len(called) == 1


def test_b_passes_non_str_and_missing_content():
    guard = TruncationGuardMiddleware()
    called = []
    handler = _passthrough_handler(called)
    out1 = guard.wrap_tool_call(
        _req("write_file", {"file_path": "r.txt", "content": 123}),
        handler,
    )
    out2 = guard.wrap_tool_call(
        _req("write_file", {"file_path": "r.txt"}),
        handler,
    )
    assert out1.content == "ok"
    assert out2.content == "ok"
    assert len(called) == 2


def test_b_ignores_non_write_tools():
    """护栏只管文件写边界；其他工具带占位参数照常放行。"""
    guard = TruncationGuardMiddleware()
    called = []
    handler = _passthrough_handler(called)
    for tool in ("read_file", "execute", "delete"):
        out = guard.wrap_tool_call(
            _req(tool, {"file_path": "r.txt", "content": PLACEHOLDER}),
            handler,
        )
        assert out.content == "ok"
    assert len(called) == 3

# ---------------------------------------------------------------------------
# C-F 组（#193）：async 路径 / YOLO 不绕过 / 拒绝无磁盘副作用 / HITL 最终入参
# ---------------------------------------------------------------------------


def test_c_async_path_blocks_and_passes():
    guard = TruncationGuardMiddleware()
    called = []

    async def async_handler(request):
        tc = request.tool_call
        called.append(tc)
        return ToolMessage(content="ok", name=tc["name"], tool_call_id=tc["id"])

    async def run():
        blocked = await guard.awrap_tool_call(
            _req("write_file", {"file_path": "r.txt", "content": PLACEHOLDER}),
            async_handler,
        )
        passed = await guard.awrap_tool_call(
            _req("write_file", {"file_path": "r.txt", "content": LONG_CONTENT}),
            async_handler,
        )
        return blocked, passed

    blocked, passed = asyncio.run(run())
    assert blocked.status == "error"
    assert "truncation-guard" in blocked.content
    assert passed.content == "ok"
    assert len(called) == 1


def test_d_yolo_on_off_do_not_bypass_guard():
    """护栏不读 permission_state → 与 YOLO/Proxy 审批层结构独立，YOLO 开/关均不绕过。"""
    _, state = build_permission_interrupts({})
    assert yolo_on(state, "t-yolo") is True
    assert yolo_active(state, "t-yolo") is True
    guard = TruncationGuardMiddleware()
    called = []
    out1 = guard.wrap_tool_call(
        _req("write_file", {"file_path": "r.txt", "content": PLACEHOLDER}),
        _passthrough_handler(called),
    )
    assert out1.status == "error"
    assert called == []
    assert yolo_off(state, "t-yolo") is None
    assert yolo_active(state, "t-yolo") is False
    out2 = guard.wrap_tool_call(
        _req("write_file", {"file_path": "r.txt", "content": PLACEHOLDER}),
        _passthrough_handler(called),
    )
    assert out2.status == "error"
    assert called == []


def test_e_rejection_has_no_disk_side_effects():
    """被拒后已有文件长度与 SHA 不变、不产生新文件；正对照全参写盘正常。"""
    c = _Case()
    try:
        backend = _FakeDiskBackend(c.dir)
        backend.write_file("keep.txt", LONG_CONTENT)
        before_files = sorted(os.listdir(c.dir))
        before_raw = c.read("keep.txt").encode("utf-8")
        assert len(before_raw) == 7168
        assert hashlib.sha256(before_raw).hexdigest() == LONG_SHA

        guard = TruncationGuardMiddleware()
        called = []
        out = guard.wrap_tool_call(
            _req("write_file", {"file_path": "keep.txt", "content": PLACEHOLDER}),
            _write_handler(backend, called),
        )
        # 拒绝发生在写入前：真 handler 不可达
        assert out.status == "error"
        assert called == []

        after_raw = c.read("keep.txt").encode("utf-8")
        assert len(after_raw) == 7168
        assert hashlib.sha256(after_raw).hexdigest() == LONG_SHA
        assert sorted(os.listdir(c.dir)) == before_files

        ok = guard.wrap_tool_call(
            _req("write_file", {"file_path": "keep.txt", "content": LONG_CONTENT}),
            _write_handler(backend, called),
        )
        assert ok.content == "written 7168 chars to keep.txt"
        assert len(called) == 1
    finally:
        c.teardown()


def test_f_hitl_edit_final_args():
    """langchain HITL「编辑参数」决策用编辑后 args 改写 tool_calls（保留原 id）；
    护栏在同一 id 的最终入参处复判。"""
    guard = TruncationGuardMiddleware()
    called = []
    out1 = guard.wrap_tool_call(
        _req("write_file", {"file_path": "r.txt", "content": PLACEHOLDER}, tc_id="tc-hitl"),
        _passthrough_handler(called),
    )
    assert out1.status == "error"
    assert out1.tool_call_id == "tc-hitl"
    assert called == []
    out2 = guard.wrap_tool_call(
        _req("write_file", {"file_path": "r.txt", "content": LONG_CONTENT}, tc_id="tc-hitl"),
        _passthrough_handler(called),
    )
    assert out2.content == "ok"
    assert len(called) == 1
    assert called[0]["id"] == "tc-hitl"

# ---------------------------------------------------------------------------
# G 组（#193 红测）：接线 —— 主代理 + researcher/knowledge_keeper/config 子代理全部挂载，
# 且位置在 DoomLoop/NoProgress 之后（列表越靠后 = 越内层 = 最终工具执行边界）
# ---------------------------------------------------------------------------


def test_g1_main_agent_guard_after_doomloop(monkeypatch):
    c = _Case()
    try:
        jh = os.path.join(c.dir, "jh")
        os.makedirs(jh, exist_ok=True)
        monkeypatch.setenv("JARVIS_HOME", jh)

        import src.agent as agent_mod
        from src.resilience import DoomLoopMiddleware
        from tests.conftest import make_fake_config
        from tests.test_agent import ToolCapableFake

        captured = {}
        orig = agent_mod.create_deep_agent

        def _spy(*args, **kwargs):
            captured.update(kwargs)
            return orig(*args, **kwargs)

        monkeypatch.setattr(agent_mod, "create_deep_agent", _spy)
        agent_mod.build_agent(
            make_fake_config(Path(c.dir)),
            model=ToolCapableFake(reply="ok"),
        )

        mws = captured["middleware"]
        guard_idx = [i for i, m in enumerate(mws) if isinstance(m, TruncationGuardMiddleware)]
        doom_idx = [i for i, m in enumerate(mws) if isinstance(m, DoomLoopMiddleware)]
        assert guard_idx and doom_idx
        assert guard_idx[0] > doom_idx[0]
    finally:
        c.teardown()


def test_g2_subagent_specs_all_have_guard():
    from src.config_agents import build_config_subagents
    from src.permissions import build_permission_deny_middleware
    from src.subagents import build_knowledge_keeper, build_researcher

    _, state = build_permission_interrupts({})
    deny = build_permission_deny_middleware(state)
    specs = [
        build_researcher(),
        build_researcher(deny_middleware=deny),
        build_knowledge_keeper(),
        build_knowledge_keeper(project_root="pr", vault_path="vp"),
        *build_config_subagents(
            {"reviewer": {"description": "d", "system_prompt": "s"}},
            default_deny_middleware=deny,
        ),
        *build_config_subagents(
            {
                "reviewer": {
                    "description": "d",
                    "system_prompt": "s",
                    "permissions": {"write_file": "deny"},
                }
            },
            default_deny_middleware=deny,
        ),
    ]
    assert len(specs) == 6
    for spec in specs:
        assert any(
            isinstance(m, TruncationGuardMiddleware) for m in spec["middleware"]
        ), spec["name"]


def test_g3_researcher_guard_after_noprogress():
    from src.resilience import NoProgressGuardMiddleware
    from src.subagents import build_researcher

    spec = build_researcher()
    mws = spec["middleware"]
    guard_idx = [i for i, m in enumerate(mws) if isinstance(m, TruncationGuardMiddleware)]
    no_idx = [i for i, m in enumerate(mws) if isinstance(m, NoProgressGuardMiddleware)]
    assert guard_idx and no_idx
    # 截断/护栏类放熔断器（NoProgress/DoomLoop）之后 = 更内层 = 最终工具执行边界
    assert guard_idx[0] > no_idx[0]
