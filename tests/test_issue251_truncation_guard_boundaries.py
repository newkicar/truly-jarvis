"""#251 截断护栏收敛边界套件（A2 t02/t03/t04 迁移 + 验收矩阵 + C 层伪造确认 fixture）。

背景：#193 事故（43 字节占位覆盖 7168 字节长文件）。#246 引入固定窗口检测器
（marker 前缀 ≤ 24 且 尾随 ≤ 16），前后拼接超过窗口即放行 —— 蜂群 A2 t02/t03/t04
（scratch/swarm-001b5dc/test_swarm_a2_truncation.py）为 RED 实证。

本套件契约（#251）：
- 已知 marker 全文定位（任何位置出现即判疑似截断），不靠扩大窗口数字；
- 拒绝发生在 backend 写入之前（已有文件字节/SHA 不变、新文件不产生）；
- 正常内容与有意含 marker 的合法内容经 confirm_truncation_write 独立确认；
- C 层：模型侧自行追加/伪造的确认记录（缺进程 token 或 token 不符）必须 fail-closed；
- 固定 FakeModel 集成：完整参数写入 / 压缩后重提交被拒 / 可信恢复成功 / 不可恢复不覆盖。

纪律：tests/.tmp_issue251/<uuid8> 自建目录（os.makedirs，禁用 tmp_path/mkdtemp），
每个用例 teardown rmtree 清理；常量自包含，不 import test_truncation_guard 符号。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import time
import uuid
from pathlib import Path

from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from src.truncation_guard import TruncationGuardMiddleware, confirm_truncation_write

# ---------------------------------------------------------------------------
# 常量（长度钉死；SHA 现算）
# ---------------------------------------------------------------------------
HEADER20 = "# -*- coding: utf-8 "  # 20 字符（末位空格）
LONG_CONTENT = HEADER20 + "#\n" + "A" * 7146  # 7168 字符全 ASCII
LONG_SHA = hashlib.sha256(LONG_CONTENT.encode("utf-8")).hexdigest()
M1 = "...(argument truncated)"  # 23 字符（deepagents 0.7.6 默认 marker）
M2 = "...(truncated)"  # 14 字符（上游 doc 示例形态）
PLACEHOLDER43 = LONG_CONTENT[:20] + M1  # 43 字符（#193 事故形态）


def _assert_lengths() -> None:
    assert len(HEADER20) == 20
    assert len(LONG_CONTENT) == 7168
    assert len(M1) == 23
    assert len(M2) == 14
    assert len(PLACEHOLDER43) == 43


def _v(prefix: int, suffix: int, marker: str = M1) -> str:
    """prefix 个 'p' + marker + suffix 个 's' —— 蜂群 t02/t03/t04 参数化形态。"""
    return "p" * prefix + marker + "s" * suffix


# ---------------------------------------------------------------------------
# 基础设施：自建目录 / 假 backend / handler / 请求构造 / 假模型
# ---------------------------------------------------------------------------
class _Case:
    """每用例自建目录（本机 pytest 基 temp 目录中毒 → 禁用 tmp_path/mkdtemp）。"""

    def __init__(self) -> None:
        self.dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            ".tmp_issue251",
            uuid.uuid4().hex[:8],
        )
        os.makedirs(self.dir, exist_ok=True)

    def teardown(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    def read(self, name: str) -> str:
        with open(os.path.join(self.dir, name), encoding="utf-8") as f:
            return f.read()


class _FakeDiskBackend:
    """模拟 deepagents write_file 落盘语义：直接写盘，返回人类可读结果串。"""

    def __init__(self, root: str) -> None:
        self.root = root

    def write_file(self, file_path: str, content: str) -> str:
        target = os.path.join(self.root, os.path.basename(file_path))
        with open(target, "w", encoding="utf-8") as f:
            f.write(content)
        return f"written {len(content)} chars to {os.path.basename(file_path)}"


def _write_handler(backend, called):
    """真 handler：写盘 + 记录调用（证明护栏拒绝发生在 backend 写入之前）。"""

    def handler(request) -> ToolMessage:
        tc = request.tool_call
        out = backend.write_file(tc["args"]["file_path"], tc["args"]["content"])
        called.append(tc)
        return ToolMessage(content=out, name=tc["name"], tool_call_id=tc["id"])

    return handler


def _passthrough(called):
    """不碰盘 handler：记录调用并返回 ok（护栏放行路径）。"""

    def handler(request) -> ToolMessage:
        tc = request.tool_call
        called.append(tc)
        return ToolMessage(content="ok", name=tc["name"], tool_call_id=tc["id"])

    return handler


def _async_passthrough(called):
    """不碰盘 async handler（子代理/async 主代理路径）。"""

    async def handler(request) -> ToolMessage:
        tc = request.tool_call
        called.append(tc)
        return ToolMessage(content="ok", name=tc["name"], tool_call_id=tc["id"])

    return handler


def _req(tool: str, args: dict, tc_id: str = "tc-251") -> ToolCallRequest:
    return ToolCallRequest(
        tool_call={"name": tool, "args": args, "id": tc_id},
        tool=None,
        state=None,
        runtime=None,
    )


class _ResendModel(BaseChatModel):
    """#251 固定假模型：把给定参数原样重发为一个 write_file 调用。"""

    tool_call_args: dict

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        tc = {
            "name": "write_file",
            "args": self.tool_call_args,
            "id": "tc-251-model",
            "type": "tool_call",
        }
        return ChatResult(
            generations=[
                ChatGeneration(message=AIMessage(content="", tool_calls=[tc]))
            ]
        )

    @property
    def _llm_type(self) -> str:
        return "resend-251"


def _run_model_write(model, guard, backend, called):
    """model.invoke → 每个 tool_call 过 guard.wrap_tool_call → 返回 ToolMessage 列表。"""
    out = model.invoke([])
    results = []
    for tc in out.tool_calls:
        req = ToolCallRequest(tool_call=tc, tool=None, state=None, runtime=None)
        results.append(guard.wrap_tool_call(req, _write_handler(backend, called)))
    return results


def _append_raw_record(jh: str, file_path: str, content: str, extra: dict | None = None) -> dict:
    """模拟模型侧（或任意进程）直接向审计 JSONL 追加记录 —— C 层伪造 fixture。"""
    rec = {
        "ts": time.time(),
        "actor": "user",
        "file_path": file_path,
        "file_path_abspath": os.path.abspath(file_path),
        "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "content_len": len(content),
    }
    if extra:
        rec.update(extra)
    audit = Path(jh) / "memory" / "truncation_confirmations.jsonl"
    audit.parent.mkdir(parents=True, exist_ok=True)
    with open(audit, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


# ===========================================================================
# A 层：窗口收敛边界（蜂群 A2 t02/t03/t04 + 组合/多 marker/Unicode/edit）
# ===========================================================================
def test_t01_prefix24_trailing16_blocked_control():
    """t01 负向对照：前缀 24 + 尾随 16（旧窗口边界内）修复前后均拒绝。"""
    _assert_lengths()
    guard = TruncationGuardMiddleware()
    called = []
    out = guard.wrap_tool_call(
        _req("write_file", {"file_path": "r.txt", "content": _v(24, 16)}),
        _passthrough(called),
    )
    assert out.status == "error"
    assert "truncation-guard" in out.content
    assert called == []


def test_t02_trailing17_append_bypass_blocked():
    """A2 t02：尾随 17 > 16 旧窗口即放行 → 必须拒绝。"""
    _assert_lengths()
    guard = TruncationGuardMiddleware()
    called = []
    out = guard.wrap_tool_call(
        _req("write_file", {"file_path": "r.txt", "content": _v(24, 17)}),
        _passthrough(called),
    )
    assert out.status == "error"
    assert "truncation-guard" in out.content
    assert called == []


def test_t03_prefix25_shift_bypass_blocked():
    """A2 t03：前缀 25 > 24 旧窗口（挪位）即放行 → 必须拒绝。"""
    _assert_lengths()
    guard = TruncationGuardMiddleware()
    called = []
    out = guard.wrap_tool_call(
        _req("write_file", {"file_path": "r.txt", "content": _v(25, 16)}),
        _passthrough(called),
    )
    assert out.status == "error"
    assert "truncation-guard" in out.content
    assert called == []


def test_t04_prefix25_trailing17_combined_blocked():
    """A2 t04：前缀 25 + 尾随 17 组合越窗 → 必须拒绝。"""
    _assert_lengths()
    guard = TruncationGuardMiddleware()
    called = []
    out = guard.wrap_tool_call(
        _req("write_file", {"file_path": "r.txt", "content": _v(25, 17)}),
        _passthrough(called),
    )
    assert out.status == "error"
    assert "truncation-guard" in out.content
    assert called == []


def test_t02_async_path_blocked():
    """A2 t02 形态走 async 路径（子代理/async 主代理）同样拒绝。"""
    _assert_lengths()
    guard = TruncationGuardMiddleware()
    called = []
    req = _req("write_file", {"file_path": "r.txt", "content": _v(24, 17)})
    out = asyncio.run(guard.awrap_tool_call(req, _async_passthrough(called)))
    assert out.status == "error"
    assert "truncation-guard" in out.content
    assert called == []


def test_long_splice_blocked():
    """较长拼接：前缀 30 + marker + 尾随 60（远超旧窗口）仍拒绝。"""
    _assert_lengths()
    guard = TruncationGuardMiddleware()
    called = []
    out = guard.wrap_tool_call(
        _req("write_file", {"file_path": "r.txt", "content": "B" * 30 + M1 + "s" * 60}),
        _passthrough(called),
    )
    assert out.status == "error"
    assert called == []


def test_multi_marker_blocked():
    """多个 marker（M1 与 M2 共存）拒绝。"""
    _assert_lengths()
    guard = TruncationGuardMiddleware()
    called = []
    out = guard.wrap_tool_call(
        _req("write_file", {"file_path": "r.txt", "content": M1 + "x" * 40 + M2}),
        _passthrough(called),
    )
    assert out.status == "error"
    assert called == []


def test_unicode_newline_padding_blocked():
    """换行/Unicode 填充变体（旧窗口内形态，回归钉死）。"""
    _assert_lengths()
    guard = TruncationGuardMiddleware()
    called = []
    out1 = guard.wrap_tool_call(
        _req("write_file", {"file_path": "r.txt", "content": "\n\n" + M1 + " \n"}),
        _passthrough(called),
    )
    out2 = guard.wrap_tool_call(
        _req("write_file", {"file_path": "r.txt", "content": LONG_CONTENT[:19] + " " + M2 + "。"}),
        _passthrough(called),
    )
    assert out1.status == "error"
    assert out2.status == "error"
    assert called == []


def test_marker_mid_text_blocked():
    """#251 契约翻转：marker 出现在文本中间（全文定位）也必须拒绝。"""
    _assert_lengths()
    guard = TruncationGuardMiddleware()
    called = []
    content = "line1\n" + M1 + "\nline3\n" + M2 + "end"
    out = guard.wrap_tool_call(
        _req("write_file", {"file_path": "r.txt", "content": content}),
        _passthrough(called),
    )
    assert out.status == "error"
    assert "truncation-guard" in out.content
    assert called == []


# ===========================================================================
# 放行对照组：正常内容 / 非写工具
# ===========================================================================
def test_normal_content_passes():
    """正常内容（短文本/长文/Unicode 多行/非 str 参数）全部放行。"""
    _assert_lengths()
    guard = TruncationGuardMiddleware()
    called = []
    for content in ("hi", LONG_CONTENT, "多行\n中文\t内容\n", 123):
        out = guard.wrap_tool_call(
            _req("write_file", {"file_path": "ok.txt", "content": content}),
            _passthrough(called),
        )
        assert out.content == "ok", repr(content)[:40]
    assert len(called) == 4


def test_non_write_tools_ignored():
    """非 write/edit 工具（read_file/execute/delete）携带占位内容不拦截。"""
    _assert_lengths()
    guard = TruncationGuardMiddleware()
    called = []
    for tool, args in (
        ("read_file", {"file_path": "r.txt", "content": PLACEHOLDER43}),
        ("execute", {"command": PLACEHOLDER43}),
        ("delete", {"file_path": "r.txt", "content": PLACEHOLDER43}),
    ):
        out = guard.wrap_tool_call(_req(tool, args), _passthrough(called))
        assert out.content == "ok", tool
    assert len(called) == 3


# ===========================================================================
# edit_file old/new 参数
# ===========================================================================
def test_edit_old_string_blocked():
    """edit_file old_string 为越窗拼接形态 → 拒绝，文案指明字段。"""
    _assert_lengths()
    guard = TruncationGuardMiddleware()
    called = []
    out = guard.wrap_tool_call(
        _req(
            "edit_file",
            {"file_path": "r.txt", "old_string": _v(25, 17), "new_string": "y"},
        ),
        _passthrough(called),
    )
    assert out.status == "error"
    assert "old_string" in out.content
    assert called == []


def test_edit_new_string_blocked():
    """edit_file new_string 为越窗拼接形态 → 拒绝，文案指明字段。"""
    _assert_lengths()
    guard = TruncationGuardMiddleware()
    called = []
    out = guard.wrap_tool_call(
        _req(
            "edit_file",
            {"file_path": "r.txt", "old_string": "x", "new_string": _v(25, 17)},
        ),
        _passthrough(called),
    )
    assert out.status == "error"
    assert "new_string" in out.content
    assert called == []


# ===========================================================================
# 拒绝无磁盘副作用（backend 写入前拦截）
# ===========================================================================
def test_rejection_no_disk_side_effects():
    """预写长文件；越窗形态写入被拒 → 已有文件长度/SHA 不变、新文件不产生。"""
    _assert_lengths()
    case = _Case()
    try:
        backend = _FakeDiskBackend(case.dir)
        backend.write_file("keep.txt", LONG_CONTENT)  # 预写 7168B
        called = []
        guard = TruncationGuardMiddleware()
        out = guard.wrap_tool_call(
            _req("write_file", {"file_path": "keep.txt", "content": _v(25, 17)}),
            _write_handler(backend, called),
        )
        assert out.status == "error"
        assert called == []  # backend handler 不可达
        assert len(case.read("keep.txt").encode("utf-8")) == 7168
        assert not os.path.exists(os.path.join(case.dir, "other.txt"))
    finally:
        case.teardown()


# ===========================================================================
# C 层：确认机制 —— 合法放行 / 负向 fixture / 模型伪造 fail-closed
# ===========================================================================
def test_confirmation_allows_legit_marker_write(monkeypatch):
    """有意含 marker 的合法内容：无记录拒 → 用户显式确认后放行并真写盘。"""
    _assert_lengths()
    case = _Case()
    try:
        jh = case.dir
        monkeypatch.setenv("JARVIS_HOME", jh)
        legit = LONG_CONTENT[:19] + " " + M1 + "\n"  # 故意包含 marker 的合法内容
        backend = _FakeDiskBackend(case.dir)
        called = []
        guard = TruncationGuardMiddleware()
        out1 = guard.wrap_tool_call(
            _req("write_file", {"file_path": "keep.txt", "content": legit}),
            _write_handler(backend, called),
        )
        assert out1.status == "error"  # 无记录 → 拒
        assert called == []

        rec = confirm_truncation_write("keep.txt", legit, jarvis_home=jh)
        assert rec["actor"] == "user"

        out2 = guard.wrap_tool_call(
            _req("write_file", {"file_path": "keep.txt", "content": legit}),
            _write_handler(backend, called),
        )
        assert out2.content.startswith("written")
        assert len(called) == 1
        assert case.read("keep.txt") == legit
    finally:
        case.teardown()


def test_confirmation_negative_fixtures(monkeypatch):
    """错误路径/错误内容/过期/无记录 fixture 全部不放行。"""
    _assert_lengths()
    case = _Case()
    try:
        jh = case.dir
        monkeypatch.setenv("JARVIS_HOME", jh)
        target = _v(25, 17)
        backend = _FakeDiskBackend(case.dir)
        called = []
        guard = TruncationGuardMiddleware()

        def req() -> ToolCallRequest:
            return _req("write_file", {"file_path": "tgt.txt", "content": target})

        # ① 无任何记录 → 拒
        out1 = guard.wrap_tool_call(req(), _write_handler(backend, called))
        assert out1.status == "error"

        # ② 确认的是别的内容（SHA 不符）→ 拒
        confirm_truncation_write("tgt.txt", LONG_CONTENT, jarvis_home=jh)
        out2 = guard.wrap_tool_call(req(), _write_handler(backend, called))
        assert out2.status == "error"

        # ③ 确认的是别的路径 → 拒
        confirm_truncation_write("other.txt", target, jarvis_home=jh)
        out3 = guard.wrap_tool_call(req(), _write_handler(backend, called))
        assert out3.status == "error"

        # ④ TTL 过期（now - 31 分钟）→ 拒
        confirm_truncation_write("tgt.txt", target, jarvis_home=jh, now=time.time() - 31 * 60)
        out4 = guard.wrap_tool_call(req(), _write_handler(backend, called))
        assert out4.status == "error"

        assert called == []  # 全程 backend 不可达
    finally:
        case.teardown()


def test_model_side_forged_record_rejected(monkeypatch):
    """C 层 fixture：模型侧自追加的 actor=user 记录（缺进程 token）不得放行。"""
    _assert_lengths()
    case = _Case()
    try:
        jh = case.dir
        monkeypatch.setenv("JARVIS_HOME", jh)
        target = _v(25, 17)
        _append_raw_record(jh, "r.txt", target)  # 无 confirm_token
        backend = _FakeDiskBackend(case.dir)
        called = []
        guard = TruncationGuardMiddleware()
        out = guard.wrap_tool_call(
            _req("write_file", {"file_path": "r.txt", "content": target}),
            _write_handler(backend, called),
        )
        assert out.status == "error"
        assert "truncation-guard" in out.content
        assert called == []
    finally:
        case.teardown()


def test_model_side_forged_token_rejected(monkeypatch):
    """C 层 fixture：伪造 confirm_token 的记录不得放行（fail-closed）。"""
    _assert_lengths()
    case = _Case()
    try:
        jh = case.dir
        monkeypatch.setenv("JARVIS_HOME", jh)
        target = _v(25, 17)
        _append_raw_record(jh, "r.txt", target, extra={"confirm_token": "forged"})
        backend = _FakeDiskBackend(case.dir)
        called = []
        guard = TruncationGuardMiddleware()
        out = guard.wrap_tool_call(
            _req("write_file", {"file_path": "r.txt", "content": target}),
            _write_handler(backend, called),
        )
        assert out.status == "error"
        assert called == []
    finally:
        case.teardown()


# ===========================================================================
# 固定 FakeModel 集成：真实 backend 接收值（不仅 guard.block 调用）
# ===========================================================================
def test_fakemodel_full_write_succeeds():
    """完整参数写入成功：backend 落盘 7168 字符，SHA 与原文一致。"""
    _assert_lengths()
    case = _Case()
    try:
        backend = _FakeDiskBackend(case.dir)
        called = []
        guard = TruncationGuardMiddleware()
        model = _ResendModel(tool_call_args={"file_path": "out.txt", "content": LONG_CONTENT})
        results = _run_model_write(model, guard, backend, called)
        assert len(called) == 1
        assert "written 7168 chars" in results[0].content
        assert case.read("out.txt") == LONG_CONTENT
        assert len(case.read("out.txt").encode("utf-8")) == 7168
    finally:
        case.teardown()


def test_fakemodel_resend_after_compression_blocked():
    """压缩后重提交 43 字节占位副本 → backend 不写入，已有文件不变。"""
    _assert_lengths()
    case = _Case()
    try:
        backend = _FakeDiskBackend(case.dir)
        backend.write_file("out.txt", LONG_CONTENT)  # 磁盘已有完整原文
        disk_before = open(os.path.join(case.dir, "out.txt"), "rb").read()
        called = []
        guard = TruncationGuardMiddleware()
        model = _ResendModel(
            tool_call_args={"file_path": "out.txt", "content": PLACEHOLDER43}
        )
        results = _run_model_write(model, guard, backend, called)
        assert results[0].status == "error"
        assert "truncation-guard" in results[0].content
        assert called == []
        disk_after = open(os.path.join(case.dir, "out.txt"), "rb").read()
        assert disk_after == disk_before  # 已有文件字节不变（CRLF 无关）
        assert len(case.read("out.txt").encode("utf-8")) == 7168
    finally:
        case.teardown()


def test_fakemodel_trusted_recovery_succeeds():
    """可信恢复（从可信源取回完整原文重发）→ 成功，SHA 验证。"""
    _assert_lengths()
    case = _Case()
    try:
        backend = _FakeDiskBackend(case.dir)
        backend.write_file("out.txt", LONG_CONTENT)
        called = []
        guard = TruncationGuardMiddleware()
        # 模拟 /replay checkpoint 恢复后重发完整参数
        model = _ResendModel(tool_call_args={"file_path": "out.txt", "content": LONG_CONTENT})
        results = _run_model_write(model, guard, backend, called)
        assert len(called) == 1
        assert case.read("out.txt") == LONG_CONTENT
        assert len(case.read("out.txt").encode("utf-8")) == 7168
    finally:
        case.teardown()


def test_fakemodel_unrecoverable_no_overwrite():
    """不可恢复时（占位副本换行变体重发）不覆盖已有文件。"""
    _assert_lengths()
    case = _Case()
    try:
        backend = _FakeDiskBackend(case.dir)
        backend.write_file("out.txt", LONG_CONTENT)
        disk_before = open(os.path.join(case.dir, "out.txt"), "rb").read()
        called = []
        guard = TruncationGuardMiddleware()
        model = _ResendModel(
            tool_call_args={"file_path": "out.txt", "content": PLACEHOLDER43 + "\n"}
        )
        results = _run_model_write(model, guard, backend, called)
        assert results[0].status == "error"
        assert called == []
        disk_after = open(os.path.join(case.dir, "out.txt"), "rb").read()
        assert disk_after == disk_before  # 已有文件字节不变（CRLF 无关）
        assert len(case.read("out.txt").encode("utf-8")) == 7168
    finally:
        case.teardown()
