"""#144 P0 护栏套件单测（模块 A 工具结果护栏 + 模块 C WAL 收尾 + 模块 D 高水位 + 配置覆盖）。

纪律：tests/.tmp_tool_guard/<uuid8> 自建目录（os.makedirs，禁用 tmp_path/mkdtemp），
每个用例 teardown rmtree 清理；1GB 级稀疏大文件用 truncate 秒建（NTFS 稀疏）。
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import ToolMessage

from src import commands
from src.checkpoint_router import (
    _WAL_ATEXIT_DIRS,
    checkpoint_highwater_line,
    install_wal_checkpoint_atexit,
    wal_checkpoint_dir,
)
from src.config import load_config
from src.resilience import ToolResultGuardMiddleware

_MB = 1024 * 1024


class _Case:
    """每用例自建目录（本机 pytest 基 temp 目录中毒 → 禁用 tmp_path/mkdtemp）。"""

    def __init__(self) -> None:
        self.dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            ".tmp_tool_guard",
            uuid.uuid4().hex[:8],
        )
        os.makedirs(self.dir, exist_ok=True)

    def teardown(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    def mk_file(self, name: str, size: int) -> str:
        p = os.path.join(self.dir, name)
        with open(p, "wb") as f:
            f.truncate(size)
        return p


def _req(file_path: str, tool: str = "read_file") -> ToolCallRequest:
    return ToolCallRequest(
        tool_call={"name": tool, "args": {"file_path": file_path}, "id": "1"},
        tool=None, state=None, runtime=None,
    )


def _handler(called: list, content: object = "ok"):
    def _h(request):
        called.append(request)
        return ToolMessage(content=content, name="read_file", tool_call_id="1")
    return _h


def _guard(
    dir: str, limit_kb: int = 256, block_mb: int = 10, dump_dir: str | None = None
) -> ToolResultGuardMiddleware:
    return ToolResultGuardMiddleware(
        limit_kb=limit_kb, block_mb=block_mb,
        path_roots=[dir], virtual_roots={"/workspace/": dir},
        dump_dir=dump_dir,
    )


# ---------------------------------------------------------------------------
# 模块 A · L1：read_file 大二进制预拦截
# ---------------------------------------------------------------------------

def test_l1_blocks_large_binary():
    c = _Case()
    try:
        p = c.mk_file("big.pptx", 11 * _MB)
        guard = _guard(c.dir)
        called: list = []
        out = guard.wrap_tool_call(_req(p), _handler(called))
        assert called == []  # 预拦截：handler 根本没跑
        assert out.status == "error"
        assert "未执行" in out.content
        assert "execute" in out.content and ".md" in out.content
    finally:
        c.teardown()


def test_l1_virtual_prefix_blocks():
    c = _Case()
    try:
        c.mk_file("big.pptx", 11 * _MB)
        guard = _guard(c.dir)
        called: list = []
        out = guard.wrap_tool_call(_req("/workspace/big.pptx"), _handler(called))
        assert called == [] and out.status == "error"
    finally:
        c.teardown()


def test_l1_allows_large_text():
    c = _Case()
    try:
        p = c.mk_file("notes.md", 11 * _MB)  # 已知文本后缀 -> 永不阻断
        guard = _guard(c.dir)
        called: list = []
        guard.wrap_tool_call(_req(p), _handler(called))
        assert len(called) == 1
    finally:
        c.teardown()


def test_l1_allows_below_limit():
    c = _Case()
    try:
        p = c.mk_file("small.pptx", 9 * _MB)
        guard = _guard(c.dir)
        called: list = []
        guard.wrap_tool_call(_req(p), _handler(called))
        assert len(called) == 1
    finally:
        c.teardown()


def test_l1_allows_exactly_limit():
    """判 `>` 非 `>=`：恰好 10MB 放行。"""
    c = _Case()
    try:
        p = c.mk_file("edge.pptx", 10 * _MB)
        guard = _guard(c.dir)
        called: list = []
        guard.wrap_tool_call(_req(p), _handler(called))
        assert len(called) == 1
    finally:
        c.teardown()


def test_l1_missing_file_passes():
    c = _Case()
    try:
        guard = _guard(c.dir)
        called: list = []
        guard.wrap_tool_call(_req("nope.pptx"), _handler(called))
        assert len(called) == 1  # 不可解析/不存在 -> 放行，L2 兜底
    finally:
        c.teardown()


def test_l1_ignores_other_tools():
    c = _Case()
    try:
        p = c.mk_file("big.pptx", 11 * _MB)
        guard = _guard(c.dir)
        called: list = []
        out = guard.wrap_tool_call(_req(p, tool="execute"), _handler(called))
        assert len(called) == 1 and out.status != "error"
    finally:
        c.teardown()


def test_l1_custom_block_mb():
    c = _Case()
    try:
        p = c.mk_file("mid.pptx", int(1.5 * _MB))
        guard = _guard(c.dir, block_mb=1)
        called: list = []
        out = guard.wrap_tool_call(_req(p), _handler(called))
        assert called == [] and out.status == "error"
        assert "限额 1MB" in out.content
    finally:
        c.teardown()


def test_l1_async_blocks():
    c = _Case()
    try:
        p = c.mk_file("big.pptx", 11 * _MB)
        guard = _guard(c.dir)
        called: list = []

        async def _run() -> object:
            async def _h(request):
                called.append(request)
                return ToolMessage(content="ok", name="read_file", tool_call_id="1")

            return await guard.awrap_tool_call(_req(p), _h)

        out = asyncio.run(_run())
        assert called == [] and out.status == "error"
    finally:
        c.teardown()


# ---------------------------------------------------------------------------
# 模块 A · L2：结果 payload 截断
# ---------------------------------------------------------------------------

def test_l2_truncates_large_str():
    c = _Case()
    try:
        s = "x" * (300 * 1024)
        guard = _guard(c.dir)
        result = ToolMessage(content=s, name="execute", tool_call_id="t1")
        out = guard.wrap_tool_call(_req("irrelevant"), lambda r: result)
        assert out is not result
        assert out.status != "error"
        content = out.content
        assert content.startswith(s[:4096]) and content.endswith(s[-8192:])
        assert f"原始结果 {300 * 1024} 字节" in content
        assert "> 限额 256KB" in content
    finally:
        c.teardown()


def test_l2_truncates_blocks_list():
    c = _Case()
    try:
        data = "A" * 300_000
        content = [
            {"type": "text", "text": "前导"},
            {"type": "binary", "mime_type": "application/octet-stream", "data": data},
        ]
        guard = _guard(c.dir)
        result = ToolMessage(content=content, name="read_file", tool_call_id="t1")
        out = guard.wrap_tool_call(_req("irrelevant"), lambda r: result)
        assert out is not result
        assert isinstance(out.content, str)
        assert "原始结果" in out.content and ("A" * 4000) in out.content
    finally:
        c.teardown()


def test_l2_small_result_untouched():
    c = _Case()
    try:
        s = "y" * (250 * 1024)
        guard = _guard(c.dir)
        result = ToolMessage(content=s, name="execute", tool_call_id="t1")
        out = guard.wrap_tool_call(_req("irrelevant"), lambda r: result)
        assert out is result  # 未超限 -> 原对象零开销
    finally:
        c.teardown()


def test_l2_exact_limit_not_truncated():
    c = _Case()
    try:
        s = "z" * (256 * 1024)
        guard = _guard(c.dir)
        result = ToolMessage(content=s, name="execute", tool_call_id="t1")
        out = guard.wrap_tool_call(_req("irrelevant"), lambda r: result)
        assert out is result  # `>` 判：恰好 256KB 不截断
    finally:
        c.teardown()


def test_l2_default_64kb_truncates_100kb_but_explicit_256_does_not():
    """#348 AC：100KB 结果在缺省 64KB 下截断；显式配 256 的旧配置不受影响。"""
    c = _Case()
    try:
        s = "k" * (100 * 1024)
        default_guard = _guard(c.dir, limit_kb=64)  # 缺省档（config 缺省已测 = 64）
        result = ToolMessage(content=s, name="execute", tool_call_id="t1")
        out = default_guard.wrap_tool_call(_req("irrelevant"), lambda r: result)
        assert out is not result  # 64KB 缺省：100KB 截断
        assert "限额 64KB" in out.content
        explicit_guard = _guard(c.dir, limit_kb=256)  # 显式旧配置档
        out2 = explicit_guard.wrap_tool_call(_req("irrelevant"), lambda r: result)
        assert out2 is result  # 显式 256：100KB 不截断（旧配置不受影响）
    finally:
        c.teardown()


def test_l2_dump_writes_full_content_and_marker_has_path():
    """#348：截断前全文落盘（工具名命名），标记行含路径；头尾仍在结果里。"""
    c = _Case()
    try:
        dump_dir = os.path.join(c.dir, "tool-output")
        s = "HEAD-MARK." + "m" * (300 * 1024) + ".TAIL-MARK"
        guard = _guard(c.dir, dump_dir=dump_dir)
        result = ToolMessage(content=s, name="execute", tool_call_id="t1")
        out = guard.wrap_tool_call(_req("irrelevant"), lambda r: result)
        assert out is not result
        logs = list(Path(dump_dir).glob("*.log"))
        assert len(logs) == 1
        assert logs[0].name.endswith("-execute.log")  # <时间戳>-<工具名>.log
        assert logs[0].read_text(encoding="utf-8") == s  # 全文完整
        assert str(logs[0]) in out.content  # 标记行含落盘路径
        assert out.content.startswith("HEAD-MARK.")  # 头保留
        assert out.content.endswith(".TAIL-MARK")  # 尾保留
    finally:
        c.teardown()


def test_l2_dump_failure_degrades_gracefully():
    """落盘目录不可写 → 标记行降级，截断照常，不炸工具主流程。"""
    c = _Case()
    try:
        blocker = os.path.join(c.dir, "blocker")
        with open(blocker, "w", encoding="utf-8") as f:
            f.write("x")
        guard = _guard(c.dir, dump_dir=blocker)  # 目录位置是文件 → mkdir 失败
        s = "y" * (300 * 1024)
        result = ToolMessage(content=s, name="execute", tool_call_id="t1")
        out = guard.wrap_tool_call(_req("irrelevant"), lambda r: result)
        assert out is not result
        assert "落盘失败" in out.content
        assert out.content.startswith("y" * 100)  # 头尾仍可用
    finally:
        c.teardown()


def test_l2_custom_limit_kb():
    c = _Case()
    try:
        s = "q" * (2 * 1024)
        guard = _guard(c.dir, limit_kb=1)
        result = ToolMessage(content=s, name="execute", tool_call_id="t1")
        out = guard.wrap_tool_call(_req("irrelevant"), lambda r: result)
        assert out is not result
        assert "限额 1KB" in out.content
    finally:
        c.teardown()


# ---------------------------------------------------------------------------
# 模块 C：WAL atexit 收尾
# ---------------------------------------------------------------------------

def test_wal_checkpoint_dir_truncates_nonempty_wal():
    c = _Case()
    try:
        db = os.path.join(c.dir, "t1.db")
        conn = sqlite3.connect(db)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE x (v TEXT)")
        conn.execute("INSERT INTO x VALUES (?)", ("data" * 1000,))
        conn.commit()
        wal = db + "-wal"
        assert os.path.getsize(wal) > 0  # 连接保持 -> wal 未 auto-truncate
        processed = wal_checkpoint_dir(c.dir)
        assert [p.name for p in processed] == ["t1.db"]
        assert os.path.getsize(wal) == 0  # TRUNCATE 后置 0
        conn.close()
    finally:
        c.teardown()


def test_wal_checkpoint_dir_skips_empty_and_subdirs():
    c = _Case()
    try:
        db2 = os.path.join(c.dir, "t2.db")
        sqlite3.connect(db2).close()
        Path(db2 + "-wal").write_bytes(b"")  # 0 字节 wal -> 跳过
        db3 = os.path.join(c.dir, "t3.db")
        sqlite3.connect(db3).close()  # 无 -wal -> 跳过
        sub = os.path.join(c.dir, "archived")
        os.makedirs(sub)
        dba = os.path.join(sub, "old.db")
        conn = sqlite3.connect(dba)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE x (v INTEGER)")
        conn.execute("INSERT INTO x VALUES (1)")
        conn.commit()
        conn.close()
        processed = wal_checkpoint_dir(c.dir)
        assert [p.name for p in processed] == []  # 顶层无非空 wal；子目录不递归
    finally:
        c.teardown()


def test_install_wal_checkpoint_atexit_idempotent():
    c = _Case()
    try:
        same = os.path.join(c.dir, "ckpt", "main.sqlite")
        other = os.path.join(c.dir, "other", "main.sqlite")
        install_wal_checkpoint_atexit(same)
        install_wal_checkpoint_atexit(same)  # 同目录幂等
        assert Path(same).parent in _WAL_ATEXIT_DIRS
        before = len(_WAL_ATEXIT_DIRS)
        install_wal_checkpoint_atexit(other)  # 不同目录新增
        assert len(_WAL_ATEXIT_DIRS) == before + 1
    finally:
        c.teardown()


# ---------------------------------------------------------------------------
# 模块 D：checkpoint 高水位监控
# ---------------------------------------------------------------------------

def _fake_cp(dir: str, db_name: str, gb: float):
    db = os.path.join(dir, db_name)
    os.makedirs(os.path.dirname(db), exist_ok=True)
    with open(db, "wb") as f:
        f.truncate(int(gb * 1024 ** 3))
    return SimpleNamespace(_dir=dir, get_tuple=lambda cfg: None)


def _fake_agent(cp):
    return SimpleNamespace(checkpointer=cp, get_state_history=lambda config: iter([]))


def test_highwater_line_over_threshold():
    c = _Case()
    try:
        cp = _fake_cp(c.dir, "big1.db", 1.05)
        line = checkpoint_highwater_line(cp, 1)
        assert line is not None
        assert "big1.db" in line and "阈值 1GB" in line and "1.05" in line
    finally:
        c.teardown()


def test_highwater_line_under_threshold():
    c = _Case()
    try:
        cp = _fake_cp(c.dir, "small.db", 0.5)
        assert checkpoint_highwater_line(cp, 1) is None
    finally:
        c.teardown()


def test_highwater_line_missing_dir():
    c = _Case()
    try:
        cp = SimpleNamespace(_dir=os.path.join(c.dir, "nope"), get_tuple=lambda cfg: None)
        assert checkpoint_highwater_line(cp, 1) is None
    finally:
        c.teardown()


def test_finalize_turn_reports_highwater():
    c = _Case()
    try:
        cp = _fake_cp(c.dir, "big1.db", 1.05)
        lines: list[str] = []
        ok = commands.finalize_turn(_fake_agent(cp), "t1", status_cb=lines.append, warn_gb=1)
        assert ok is False  # 空 history 早退；高水位检查先行
        assert len([ln for ln in lines if "高水位" in ln]) == 1
    finally:
        c.teardown()


def test_finalize_turn_silent_under_threshold():
    c = _Case()
    try:
        cp = _fake_cp(c.dir, "small.db", 0.5)
        lines: list[str] = []
        commands.finalize_turn(_fake_agent(cp), "t1", status_cb=lines.append, warn_gb=1)
        assert lines == []
    finally:
        c.teardown()


def test_doctor_highwater_lines():
    c = _Case()
    try:
        cfg = SimpleNamespace(execution_checkpoint_warn_gb=1)
        cp_over = _fake_cp(c.dir, "big1.db", 1.05)
        rows = commands._checkpoint_highwater_doctor_lines(cfg, _fake_agent(cp_over))
        assert len(rows) == 1 and rows[0].startswith("高水位:   ")
        cp_under = _fake_cp(os.path.join(c.dir, "u"), "s.db", 0.5)
        assert commands._checkpoint_highwater_doctor_lines(cfg, _fake_agent(cp_under)) == []
    finally:
        c.teardown()


# ---------------------------------------------------------------------------
# 配置：jarvis.json execution 段三键覆盖 + clamp + 回落
# ---------------------------------------------------------------------------

def _config_env(case_dir: str, monkeypatch: pytest.MonkeyPatch, execution: dict, home_dir: str) -> object:
    """自建 JARVIS_HOME 隔离真实全局配置（tmp_path 中毒纪律同 test_config 的 _isolated_jarvis_home）。"""
    os.makedirs(case_dir, exist_ok=True)
    monkeypatch.setenv("JARVIS_HOME", home_dir)
    env_file = os.path.join(case_dir, ".env")
    Path(env_file).write_text(
        "base_url:https://opencode.ai/zen/go/v1\napi_key:sk-test\n"
        "model_id:test-model\ntavily_key:tvly-test\n",
        encoding="utf-8",
    )
    json_file = os.path.join(case_dir, "jarvis.json")
    Path(json_file).write_text(
        json.dumps({
            "model": {
                "base_url_env": "BASE_URL",
                "api_key_env": "API_KEY",
                "model_id_env": "MODEL_ID",
            },
            "obsidian_vault": "",
            "memory_dir": "memory",
            "skills": ["skills/"],
            "mcps": {"servers": {}},
            "schedules": [],
            "execution": execution,
        }),
        encoding="utf-8",
    )
    return load_config(env_file=env_file, json_file=json_file)


def test_config_execution_overrides(monkeypatch: pytest.MonkeyPatch):
    c = _Case()
    try:
        case_dir = os.path.join(c.dir, "cfg")
        home_dir = os.path.join(c.dir, "jarvis_home")
        os.makedirs(home_dir)
        cfg = _config_env(case_dir, monkeypatch, {
            "tool_result_limit_kb": 64,
            "read_file_block_above_mb": 2,
            "checkpoint_warn_gb": 8,
        }, home_dir)
        assert cfg.execution_tool_result_limit_kb == 64
        assert cfg.execution_read_file_block_above_mb == 2
        assert cfg.execution_checkpoint_warn_gb == 8
    finally:
        c.teardown()


def test_config_defaults_when_absent(monkeypatch: pytest.MonkeyPatch):
    c = _Case()
    try:
        case_dir = os.path.join(c.dir, "cfg")
        home_dir = os.path.join(c.dir, "jarvis_home")
        os.makedirs(home_dir)
        cfg = _config_env(case_dir, monkeypatch, {"max_steps": 100}, home_dir)
        assert cfg.execution_tool_result_limit_kb == 64  # #348：缺省 256→64
        assert cfg.execution_read_file_block_above_mb == 10
        assert cfg.execution_checkpoint_warn_gb == 1
    finally:
        c.teardown()


def test_config_clamp_ranges(monkeypatch: pytest.MonkeyPatch):
    c = _Case()
    try:
        home_dir = os.path.join(c.dir, "jarvis_home")
        os.makedirs(home_dir)
        case_dir = os.path.join(c.dir, "cfg")
        cfg = _config_env(case_dir, monkeypatch, {
            "tool_result_limit_kb": 99999,      # 越上 -> 10240
            "read_file_block_above_mb": 99999,  # 越上 -> 1024
            "checkpoint_warn_gb": 99999,        # 越上 -> 4096
        }, home_dir)
        assert cfg.execution_tool_result_limit_kb == 10240
        assert cfg.execution_read_file_block_above_mb == 1024
        assert cfg.execution_checkpoint_warn_gb == 4096
        cfg2_dir = os.path.join(c.dir, "cfg2")
        cfg2 = _config_env(cfg2_dir, monkeypatch, {
            "tool_result_limit_kb": 0,       # 越下 -> 1
            "read_file_block_above_mb": 0,
            "checkpoint_warn_gb": 0,
        }, home_dir)
        assert cfg2.execution_tool_result_limit_kb == 1
        assert cfg2.execution_read_file_block_above_mb == 1
        assert cfg2.execution_checkpoint_warn_gb == 1
    finally:
        c.teardown()


def test_config_non_integer_fallback(monkeypatch: pytest.MonkeyPatch):
    c = _Case()
    try:
        case_dir = os.path.join(c.dir, "cfg")
        home_dir = os.path.join(c.dir, "jarvis_home")
        os.makedirs(home_dir)
        cfg = _config_env(case_dir, monkeypatch, {
            "tool_result_limit_kb": "abc",
            "read_file_block_above_mb": "x",
            "checkpoint_warn_gb": None,
        }, home_dir)
        assert cfg.execution_tool_result_limit_kb == 64  # #348：缺省 256→64
        assert cfg.execution_read_file_block_above_mb == 10
        assert cfg.execution_checkpoint_warn_gb == 1
    finally:
        c.teardown()