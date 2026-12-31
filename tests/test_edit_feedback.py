"""#357 编辑反馈测试：edit_file/write_file 成功后「[自动检查]」小节附尾。

覆盖 issue #357 全部 AC：
- AC① 未用 import → 诊断含行号 + 规则码（真 ruff 集成）；
- AC② 格式不规范 → 文件被格式化 + 反馈含「已自动格式化」（真 ruff 集成）；
- AC③ 干净文件 → 「ruff 检查通过。」（真 ruff 集成）；
- AC④ 配置关 = 缺键跳过（注册表契约见 test_middleware_stack）+ ruff 缺失编辑照常成功；
- AC⑤ 非 Python 文件不受影响；
- AC⑥ check.py --fast 全绿（另行执行）。
另钉死禁令面：不回滚/不标失败/不 --fix/vault 不格式化/超时静默跳过。

纪律（AGENTS.md 测试纪律）：不用 tmp_path / tempfile.mkdtemp（宿主中毒史）；
os.makedirs 自建 .scratch/test_edit_feedback/ 目录、用例 finally 清理。
真 ruff 集成用例在 ruff 不可用时 skip（CI test job 装 requirements-dev ruff）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import ToolMessage

import src.edit_feedback as ef
from src.config import load_config
from src.edit_feedback import EditFeedbackMiddleware, resolve_ruff, run_feedback

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRATCH_ROOT = os.path.join(REPO_ROOT, ".scratch", "test_edit_feedback")

RUFF_AVAILABLE = resolve_ruff() is not None
needs_ruff = pytest.mark.skipif(not RUFF_AVAILABLE, reason="ruff 不可用")

SUCCESS_EDIT = "Successfully edited 'a.py': 1 replacement(s) via exact matching.\nChanged line(s): 1"
SUCCESS_WRITE = "Updated file a.py"


@contextmanager
def _ws():
    """自建工作目录（禁 tmp_path 纪律）；用例结束即清理。"""
    d = os.path.join(SCRATCH_ROOT, uuid.uuid4().hex[:12])
    os.makedirs(d, exist_ok=True)
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _write(d: str, name: str, text: str) -> Path:
    p = os.path.join(d, name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
    return Path(p)


def _cfg(root: str, **overrides) -> SimpleNamespace:
    base = {
        "project_root": root,
        "vault_path": "",
        "memory_dir": None,
        "execution_edit_feedback_max": 10,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _req(name: str, args: dict, tid: str = "t1") -> SimpleNamespace:
    return SimpleNamespace(tool_call={"name": name, "args": args, "id": tid})


def _tm(content: str, status: str = "success", name: str = "edit_file") -> ToolMessage:
    return ToolMessage(content=content, tool_call_id="t1", name=name, status=status)


def _fake_proc(args, rc: int, stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args, rc, stdout=stdout, stderr="")


# ---------------------------------------------------------------------------
# A. run_feedback 管线（fake _run_ruff：确定性、快、可断言调用形状）
# ---------------------------------------------------------------------------


def test_format_change_and_diagnostics_assembled(monkeypatch):
    """AC②① 组装面：格式化说明 + 诊断行（行号+规则码）+ 修完再继续提示。"""
    with _ws() as d:
        p = _write(d, "a.py", "import os\nx=1\n")
        calls: list[list[str]] = []

        def fake(ruff, args, path, timeout_s):
            calls.append(list(args))
            if args[0] == "format":
                path.write_text("import os\n\nx = 1\n", encoding="utf-8")
                return _fake_proc(args, 0, "1 file reformatted\n")
            return _fake_proc(
                args,
                1,
                json.dumps(
                    [
                        {"code": "F401", "message": "`os` imported but unused", "location": {"row": 1}},
                        {"code": "E722", "message": "do not use bare except", "location": {"row": 5}},
                    ]
                ),
            )

        monkeypatch.setattr(ef, "_run_ruff", fake)
        section = run_feedback(p, ruff=["ruff"])
        assert section is not None
        assert "已自动格式化" in section
        assert "L1 [F401] `os` imported but unused" in section
        assert "L5 [E722]" in section
        assert "ruff 检查发现 2 个问题" in section
        assert "请先修这些再继续" in section
        # 禁令钉死：只 format + check，绝不 --fix；--no-cache 零副作用
        assert calls[0] == ["format", "--no-cache"]
        assert calls[1] == ["check", "--output-format", "json", "--no-cache"]
        assert "--fix" not in [a for call in calls for a in call]


def test_clean_file_pass_line(monkeypatch):
    """AC③：无问题 → 一行通过标记（缺省附，正反馈）。"""
    with _ws() as d:
        p = _write(d, "a.py", "import sys\n\nprint(sys.version)\n")

        def fake(ruff, args, path, timeout_s):
            if args[0] == "check":
                return _fake_proc(args, 0, "[]")
            return _fake_proc(args, 0, "1 file left unchanged\n")

        monkeypatch.setattr(ef, "_run_ruff", fake)
        assert run_feedback(p, ruff=["ruff"]) == "[自动检查] ruff 检查通过。"


def test_formatted_and_clean(monkeypatch):
    """格式化改动 + 检查干净 → 两说明合并一行。"""
    with _ws() as d:
        p = _write(d, "a.py", "x=1\n")

        def fake(ruff, args, path, timeout_s):
            if args[0] == "format":
                path.write_text("x = 1\n", encoding="utf-8")
                return _fake_proc(args, 0, "1 file reformatted\n")
            return _fake_proc(args, 0, "[]")

        monkeypatch.setattr(ef, "_run_ruff", fake)
        assert run_feedback(p, ruff=["ruff"]) == "[自动检查] 已自动格式化（ruff format）；ruff 检查通过。"


def test_diagnostics_capped_and_overflow_note(monkeypatch):
    """前 N 条截断（N=2）+ 「另有 M 个未列出」尾注。"""
    with _ws() as d:
        p = _write(d, "a.py", "import os\n")
        items = [
            {"code": "F401", "message": f"unused {i}", "location": {"row": i + 1}} for i in range(3)
        ]

        def fake(ruff, args, path, timeout_s):
            if args[0] == "format":
                return _fake_proc(args, 0, "1 file left unchanged\n")
            return _fake_proc(args, 1, json.dumps(items))

        monkeypatch.setattr(ef, "_run_ruff", fake)
        section = run_feedback(p, ruff=["ruff"], max_diagnostics=2)
        assert section is not None
        assert "unused 0" in section and "unused 1" in section
        assert "unused 2" not in section
        assert "（另有 1 个问题未列出）" in section


def test_message_capped_at_160(monkeypatch):
    """诊断一句话超长 → 截断 + 省略号（上下文经济）。"""
    with _ws() as d:
        p = _write(d, "a.py", "import os\n")
        item = {"code": "F401", "message": "x" * 200, "location": {"row": 1}}

        def fake(ruff, args, path, timeout_s):
            if args[0] == "format":
                return _fake_proc(args, 0, "")
            return _fake_proc(args, 1, json.dumps([item]))

        monkeypatch.setattr(ef, "_run_ruff", fake)
        section = run_feedback(p, ruff=["ruff"])
        assert section is not None
        assert "x" * 160 + "…" in section
        assert "x" * 161 not in section


def test_file_level_diagnostic_no_row(monkeypatch):
    """无 location.row（文件级诊断）→ 「(文件级)」标记不崩。"""
    with _ws() as d:
        p = _write(d, "a.py", "import os\n")

        def fake(ruff, args, path, timeout_s):
            if args[0] == "format":
                return _fake_proc(args, 0, "")
            return _fake_proc(args, 1, json.dumps([{"code": "E902", "message": "IO error"}]))

        monkeypatch.setattr(ef, "_run_ruff", fake)
        section = run_feedback(p, ruff=["ruff"])
        assert "(文件级) [E902] IO error" in section


def test_syntax_error_still_reports(monkeypatch):
    """语法错误：format exit=2（文件不改）仍走 check → invalid-syntax 诊断。"""
    with _ws() as d:
        p = _write(d, "broken.py", "def f(:\n    pass\n")
        before = p.read_bytes()

        def fake(ruff, args, path, timeout_s):
            if args[0] == "format":
                return _fake_proc(args, 2, "")  # 解析失败：文件未动
            return _fake_proc(
                args, 1, json.dumps([{"code": "invalid-syntax", "message": "Expected ...", "location": {"row": 1}}])
            )

        monkeypatch.setattr(ef, "_run_ruff", fake)
        section = run_feedback(p, ruff=["ruff"])
        assert section is not None
        assert "invalid-syntax" in section
        assert "已自动格式化" not in section
        assert p.read_bytes() == before  # 语法错误文件不被 format 动


def test_non_python_extension_skipped(monkeypatch):
    """AC⑤：非 Python 扩展名 → None，ruff 根本不被调用。"""
    with _ws() as d:
        p = _write(d, "notes.md", "# whatever\n")
        calls: list = []
        monkeypatch.setattr(ef, "_run_ruff", lambda *a, **k: calls.append(a))
        assert run_feedback(p, ruff=["ruff"]) is None
        assert calls == []


def test_ruff_missing_skips(monkeypatch):
    """AC④：ruff 不可用 → None（编辑照常成功，反馈静默缺席）。"""
    with _ws() as d:
        p = _write(d, "a.py", "import os\n")
        monkeypatch.setattr(ef, "resolve_ruff", lambda: None)
        assert run_feedback(p) is None


def test_timeout_skips_and_file_untouched(monkeypatch, caplog):
    """超时（subprocess timeout，非 sleep 轮询）→ None + 日志留痕 + 文件未动。"""
    with _ws() as d:
        p = _write(d, "a.py", "import os\n")
        before = p.read_bytes()

        def boom(*a, **k):
            raise subprocess.TimeoutExpired(cmd="ruff", timeout=0.1)

        monkeypatch.setattr(ef.subprocess, "run", boom)
        with caplog.at_level(logging.WARNING):
            assert run_feedback(p, ruff=["ruff"], timeout_s=0.1) is None
        assert "超时" in caplog.text
        assert p.read_bytes() == before


def test_unparsable_check_output_skips(monkeypatch):
    """check 输出不可解析 → None（静默跳过不阻塞）。"""
    with _ws() as d:
        p = _write(d, "a.py", "import os\n")

        def fake(ruff, args, path, timeout_s):
            if args[0] == "format":
                return _fake_proc(args, 0, "")
            return _fake_proc(args, 1, "not json{{")

        monkeypatch.setattr(ef, "_run_ruff", fake)
        assert run_feedback(p, ruff=["ruff"]) is None


def test_missing_file_skips():
    """文件不存在（并发删除/映射未命中）→ None 不崩。"""
    assert run_feedback(Path(".scratch/definitely-missing-357.py"), ruff=["ruff"]) is None


# ---------------------------------------------------------------------------
# B. 中间件门控（fake run_feedback：只验触发/跳过判定与附尾形态）
# ---------------------------------------------------------------------------


def _mw_and_recorder(monkeypatch, root: str, **cfg_overrides):
    """构造中间件 + 记录 run_feedback 调用的假管线（返回哨兵小节文本）。"""
    calls: list[Path] = []

    def fake_run(path, **kw):
        calls.append(path)
        return "SECTION"

    monkeypatch.setattr(ef, "run_feedback", fake_run)
    mw = EditFeedbackMiddleware(_cfg(root, **cfg_overrides))
    return mw, calls


def test_only_watched_tools(monkeypatch):
    """read_file/grep 等成功串也不触发（观察面 = edit_file/write_file）。"""
    with _ws() as d:
        mw, calls = _mw_and_recorder(monkeypatch, d)
        p = _write(d, "a.py", "x = 1\n")
        result = _tm(SUCCESS_EDIT)
        req = _req("read_file", {"file_path": str(p)})
        out = mw.wrap_tool_call(req, lambda r: result)
        assert out is result and calls == []


def test_error_status_skipped(monkeypatch):
    with _ws() as d:
        mw, calls = _mw_and_recorder(monkeypatch, d)
        p = _write(d, "a.py", "x = 1\n")
        result = _tm("boom", status="error")
        req = _req("edit_file", {"file_path": str(p)})
        assert mw.wrap_tool_call(req, lambda r: result) is result
        assert calls == []


def test_error_prefix_skipped(monkeypatch):
    """#355 失败串（status 仍 success 的 str 形态）→ 无反馈。"""
    with _ws() as d:
        mw, calls = _mw_and_recorder(monkeypatch, d)
        p = _write(d, "a.py", "x = 1\n")
        result = _tm("Error: old_string not found in 'a.py' (exact and normalized matching both failed)")
        req = _req("edit_file", {"file_path": str(p)})
        assert mw.wrap_tool_call(req, lambda r: result) is result
        assert calls == []


def test_no_change_prefix_skipped(monkeypatch):
    """no-op（new_string 相同，文件未动）→ 无反馈。"""
    with _ws() as d:
        mw, calls = _mw_and_recorder(monkeypatch, d)
        p = _write(d, "a.py", "x = 1\n")
        result = _tm("No change: new_string is identical to the matched text in 'a.py'")
        req = _req("edit_file", {"file_path": str(p)})
        assert mw.wrap_tool_call(req, lambda r: result) is result
        assert calls == []


def test_edit_success_appends_section(monkeypatch):
    """AC 主链路：成功串尾附小节；原对象不变（model_copy）、status/id/name 保留。"""
    with _ws() as d:
        mw, calls = _mw_and_recorder(monkeypatch, d)
        p = _write(d, "a.py", "x = 1\n")
        result = _tm(SUCCESS_EDIT)
        req = _req("edit_file", {"file_path": str(p)})
        out = mw.wrap_tool_call(req, lambda r: result)
        assert out is not result
        assert result.content == SUCCESS_EDIT  # 原对象未被就地改写
        assert out.content == SUCCESS_EDIT + "\n\nSECTION"
        assert out.status == "success" and out.tool_call_id == "t1" and out.name == "edit_file"
        assert calls == [p.resolve()]


def test_write_file_success_appends(monkeypatch):
    """上游 write_file 成功串（Updated file）同链路。"""
    with _ws() as d:
        mw, calls = _mw_and_recorder(monkeypatch, d)
        p = _write(d, "a.py", "x = 1\n")
        result = _tm(SUCCESS_WRITE, name="write_file")
        req = _req("write_file", {"file_path": str(p), "content": "x = 1\n"})
        out = mw.wrap_tool_call(req, lambda r: result)
        assert out.content.endswith("\n\nSECTION")
        assert calls == [p.resolve()]


def test_non_str_content_skipped(monkeypatch):
    """多模态 list content（防御面）→ 不附、不崩。"""
    with _ws() as d:
        mw, calls = _mw_and_recorder(monkeypatch, d)
        p = _write(d, "a.py", "x = 1\n")
        result = ToolMessage(content=[{"type": "text", "text": SUCCESS_EDIT}], tool_call_id="t1")
        req = _req("edit_file", {"file_path": str(p)})
        assert mw.wrap_tool_call(req, lambda r: result) is result
        assert calls == []


def test_vault_path_never_formatted(monkeypatch):
    """issue 禁令：vault 内文件（绝对路径与 /vault/ 前缀两形态）一律不反馈。"""
    with _ws() as d:
        vault = os.path.join(d, "vault")
        os.makedirs(vault, exist_ok=True)
        vp = _write(vault, "notes.py", "x = 1\n")
        mw, calls = _mw_and_recorder(monkeypatch, d, vault_path=vault)
        req_abs = _req("edit_file", {"file_path": str(vp)})
        result = _tm(SUCCESS_EDIT)
        assert mw.wrap_tool_call(req_abs, lambda r: result) is result
        req_prefix = _req("edit_file", {"file_path": "/vault/notes.py"})
        assert mw.wrap_tool_call(req_prefix, lambda r: result) is result
        assert calls == []


def test_non_python_skipped_at_middleware(monkeypatch):
    """AC⑤ 中间件层：.md 成功编辑也不进管线。"""
    with _ws() as d:
        mw, calls = _mw_and_recorder(monkeypatch, d)
        p = _write(d, "notes.md", "# hi\n")
        result = _tm(SUCCESS_EDIT)
        req = _req("edit_file", {"file_path": str(p)})
        assert mw.wrap_tool_call(req, lambda r: result) is result
        assert calls == []


def test_virtual_prefix_and_relative_resolution(monkeypatch):
    """/workspace/ 前缀与项目根相对路径 → 解析到真实落点后进管线。"""
    with _ws() as d:
        sub = os.path.join(d, "sub")
        os.makedirs(sub, exist_ok=True)
        p = _write(sub, "a.py", "x = 1\n")
        mw, calls = _mw_and_recorder(monkeypatch, d)
        result = _tm(SUCCESS_EDIT)
        mw.wrap_tool_call(_req("edit_file", {"file_path": "/workspace/sub/a.py"}), lambda r: result)
        mw.wrap_tool_call(_req("edit_file", {"file_path": "sub/a.py"}), lambda r: result)
        assert calls == [p.resolve(), p.resolve()]


def test_absolute_outside_project_root_allowed(monkeypatch):
    """#10 路径放开语义：项目根外绝对路径也反馈（与 #359 boundary 不同）。"""
    with _ws() as d:
        outer = os.path.join(d, "outer")
        os.makedirs(outer, exist_ok=True)
        p = _write(outer, "b.py", "x = 1\n")
        mw, calls = _mw_and_recorder(monkeypatch, d)  # project_root = d（p 在界外）
        result = _tm(SUCCESS_EDIT)
        mw.wrap_tool_call(_req("edit_file", {"file_path": str(p)}), lambda r: result)
        assert calls == [p.resolve()]


def test_pipeline_exception_returns_original(monkeypatch):
    """管线任何异常 → 原 result 原样返回（反馈是信息不是门禁）。"""
    with _ws() as d:
        def boom(path, **kw):
            raise RuntimeError("pipeline exploded")

        monkeypatch.setattr(ef, "run_feedback", boom)
        mw = EditFeedbackMiddleware(_cfg(d))
        p = _write(d, "a.py", "x = 1\n")
        result = _tm(SUCCESS_EDIT)
        req = _req("edit_file", {"file_path": str(p)})
        assert mw.wrap_tool_call(req, lambda r: result) is result


def test_async_path_appends_and_is_exception_safe(monkeypatch):
    """awrap_tool_call：附尾同语义 + 异常安全（asyncio.run 直驱，无需插件）。"""
    with _ws() as d:
        mw, calls = _mw_and_recorder(monkeypatch, d)
        p = _write(d, "a.py", "x = 1\n")
        req = _req("edit_file", {"file_path": str(p)})

        async def handler(r):
            return _tm(SUCCESS_EDIT)

        out = asyncio.run(mw.awrap_tool_call(req, handler))
        assert out.content == SUCCESS_EDIT + "\n\nSECTION"
        assert calls == [p.resolve()]

        def boom(path, **kw):
            raise RuntimeError("pipeline exploded")

        monkeypatch.setattr(ef, "run_feedback", boom)
        out2 = asyncio.run(mw.awrap_tool_call(req, handler))
        assert out2.content == SUCCESS_EDIT  # 异常 → 原样


def test_agent_stack_off_skips_slot():
    """agent.py 装配点开关：off = 缺键 = 栈中无 EditFeedbackMiddleware；缺省在。"""
    from src import agent as agent_mod
    from src.agent import _build_middleware_stack
    from src.config import Config

    with _ws() as d:

        def _cfg_for(feedback: bool) -> Config:
            return Config(
                project_root=d,
                base_url="https://fake/v1",
                api_key="sk",
                model_id="m-357",
                tavily_key="tvly",
                vault_path=None,
                memory_dir=os.path.join(d, "memory"),
                checkpoint_db=os.path.join(d, "cp.sqlite"),
                schedules_dir=os.path.join(d, "schedules"),
                skills=(),
                mcps={},
                permissions={},
                hooks={},
                agents={},
                rag_ollama_base_url="http://localhost:11434",
                rag_embed_model="b",
                execution_max_steps=200,
                tui={},
                execution_edit_feedback=feedback,
            )

        cfg_on = _cfg_for(True)
        model = agent_mod._make_model(cfg_on)
        guards = agent_mod._build_guard_middlewares(cfg_on)
        stack_on = _build_middleware_stack(cfg_on, model, None, guards, None, {}, None, [], None, "assistant")
        stack_off = _build_middleware_stack(_cfg_for(False), model, None, guards, None, {}, None, [], None, "assistant")
        names_on = [type(m).__name__ for m in stack_on]
        names_off = [type(m).__name__ for m in stack_off]
        assert "EditFeedbackMiddleware" in names_on
        assert "EditFeedbackMiddleware" not in names_off


def test_stack_position_between_doom_loop_and_truncation(monkeypatch):
    """注册表位置钉死：doom_loop 之外一层、truncation 之内一层（反馈不被截断）。"""
    from src.middleware_stack import build_middleware_stack

    with _ws() as d:
        mw = EditFeedbackMiddleware(_cfg(d))
        doom = SimpleNamespace(label="doom")
        stack = build_middleware_stack("main", {"doom_loop": doom, "edit_feedback": mw})
        i_doom, i_mw = stack.index(doom), stack.index(mw)
        trunc = next(m for m in stack if type(m).__name__ == "TruncationGuardMiddleware")
        assert i_mw == i_doom + 1
        assert stack.index(trunc) == i_mw + 1


def test_agent_builder_wires_config(monkeypatch):
    """agent.py 装配点：builder 返回实例且 config 数值注入。"""
    from src.agent import _build_edit_feedback_middleware

    with _ws() as d:
        mw = _build_edit_feedback_middleware(_cfg(d, execution_edit_feedback_max=7))
        assert isinstance(mw, EditFeedbackMiddleware)
        assert mw._max_diag == 7
        bad = _build_edit_feedback_middleware(_cfg(d, execution_edit_feedback_max="abc"))
        assert bad._max_diag == 10  # 非法值回落缺省


# ---------------------------------------------------------------------------
# C. 真 ruff 集成（AC①②③⑤ 行为级；ruff 缺失时 skip）
# ---------------------------------------------------------------------------


@needs_ruff
def test_ac1_unused_import_diagnostic_real_ruff():
    """AC①：未用 import → 诊断含行号与规则码（真 ruff；单空行 = 本仓 I001 干净形态）。"""
    with _ws() as d:
        p = _write(d, "a.py", "import os\nimport sys\n\nprint(sys.version)\n")
        section = run_feedback(p)
        assert section is not None
        assert "F401" in section
        assert "L1" in section
        assert "请先修这些再继续" in section


@needs_ruff
def test_ac2_unformatted_file_gets_formatted_real_ruff():
    """AC②：格式不规范 → 文件被格式化 + 反馈含「已自动格式化」。"""
    with _ws() as d:
        p = _write(d, "a.py", "import sys\ndef f(  ):\n    x=1\n    return x\n")
        before = p.read_text(encoding="utf-8")
        section = run_feedback(p)
        after = p.read_text(encoding="utf-8")
        assert section is not None
        assert "已自动格式化" in section
        assert after != before
        assert "def f():" in after  # 真被 ruff format 规范化
        assert "x = 1" in after


@needs_ruff
def test_ac3_clean_file_pass_real_ruff():
    """AC③：干净文件 → 一行通过标记（单空行 = format no-op + check 干净）。"""
    with _ws() as d:
        p = _write(d, "a.py", "import sys\n\nprint(sys.version)\n")
        assert run_feedback(p) == "[自动检查] ruff 检查通过。"


@needs_ruff
def test_ac4_ruff_missing_edit_still_succeeds(monkeypatch):
    """AC④：ruff 缺失 → 工具结果逐字不变（编辑照常成功）。"""
    with _ws() as d:
        monkeypatch.setattr(ef, "resolve_ruff", lambda: None)
        mw = EditFeedbackMiddleware(_cfg(d))
        p = _write(d, "a.py", "import os\nx=1\n")
        result = _tm(SUCCESS_EDIT)
        req = _req("edit_file", {"file_path": str(p)})
        out = mw.wrap_tool_call(req, lambda r: result)
        assert out is result  # 无反馈 = 与旧版行为逐字节一致
        assert p.read_text(encoding="utf-8") == "import os\nx=1\n"  # 也没被格式化


@needs_ruff
def test_ac5_non_python_untouched_real_ruff():
    """AC⑤：markdown 编辑不受影响（内容/文件双不变）。"""
    with _ws() as d:
        mw = EditFeedbackMiddleware(_cfg(d))
        p = _write(d, "notes.md", "#    messy   md\n")
        before = p.read_bytes()
        result = _tm(SUCCESS_EDIT)
        req = _req("edit_file", {"file_path": str(p)})
        out = mw.wrap_tool_call(req, lambda r: result)
        assert out is result
        assert p.read_bytes() == before


@needs_ruff
def test_syntax_error_real_ruff():
    """语法错误（括号没闭合）→ invalid-syntax 诊断回喂，文件不被破坏。"""
    with _ws() as d:
        p = _write(d, "broken.py", "def f(:\n    pass\n")
        before = p.read_bytes()
        section = run_feedback(p)
        assert section is not None
        assert "invalid-syntax" in section
        assert p.read_bytes() == before


# ---------------------------------------------------------------------------
# D. 配置解析（execution.edit_feedback / edit_feedback_max）
# ---------------------------------------------------------------------------


def _load_cfg(monkeypatch, execution):
    """隔离 JARVIS_HOME + 显式 env/json 路径加载配置（自建目录纪律）。"""
    d = os.path.join(SCRATCH_ROOT, uuid.uuid4().hex[:12])
    os.makedirs(d, exist_ok=True)
    try:
        home = os.path.join(d, "jh")
        os.makedirs(home, exist_ok=True)
        monkeypatch.setenv("JARVIS_HOME", home)
        env_p = os.path.join(d, ".env")
        with open(env_p, "w", encoding="utf-8") as fh:
            fh.write("base_url:https://x.com\napi_key:k\nmodel_id:m\ntavily_key:t\n")
        data = {
            "model": {"base_url_env": "BASE_URL", "api_key_env": "API_KEY", "model_id_env": "MODEL_ID"}
        }
        if execution is not None:
            data["execution"] = execution
        jf = os.path.join(d, "jarvis.json")
        with open(jf, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        return load_config(env_file=env_p, json_file=jf)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_config_defaults(monkeypatch):
    """无 execution 段 → 缺省开 / 10 条。"""
    cfg = _load_cfg(monkeypatch, None)
    assert cfg.execution_edit_feedback is True
    assert cfg.execution_edit_feedback_max == 10


def test_config_explicit_values(monkeypatch):
    """显式 false / 5 生效。"""
    cfg = _load_cfg(monkeypatch, {"edit_feedback": False, "edit_feedback_max": 5})
    assert cfg.execution_edit_feedback is False
    assert cfg.execution_edit_feedback_max == 5


def test_config_invalid_falls_back(monkeypatch, caplog):
    """非法值 → 告警回落缺省（不炸启动）。"""
    with caplog.at_level(logging.WARNING):
        cfg = _load_cfg(monkeypatch, {"edit_feedback": "yes", "edit_feedback_max": "abc"})
    assert cfg.execution_edit_feedback is True
    assert cfg.execution_edit_feedback_max == 10
    assert "edit_feedback" in caplog.text


def test_config_clamp(monkeypatch):
    """钳制 [1, 50]：999 → 50、0 → 1。"""
    assert _load_cfg(monkeypatch, {"edit_feedback_max": 999}).execution_edit_feedback_max == 50
    assert _load_cfg(monkeypatch, {"edit_feedback_max": 0}).execution_edit_feedback_max == 1
