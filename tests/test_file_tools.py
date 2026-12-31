"""#355 文件工具容差层测试：edit_file 容错匹配 / grep 正则 / read 分页契约钉死。

覆盖 issue #355 全部 AC：
- AC① 弯/直引号容差编辑成功且内容正确（+ 四类归一化逐类用例）；
- AC② 0 命中给候选行号；多命中逐处行号且文件不修改；
- AC③ grep 正则命中 / literal=true 纯文本 / 非法正则明确报错 / 无匹配回显 pattern；
- AC④ read 分页续读指针（上游已满足 → 契约钉死测试，不包装）；
- AC⑤ 越界路径仍被既有 path_policy 拦截（盘符路径放行语义不变）。

纪律（AGENTS.md 测试纪律）：不用 tmp_path / tempfile.mkdtemp（宿主 base temp
WinError-5 中毒史）；os.makedirs 自建 .scratch/test_file_tools/ 目录、用例末尾清理。
"""

from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRATCH_ROOT = os.path.join(REPO_ROOT, ".scratch", "test_file_tools")


def _workspace() -> str:
    d = os.path.join(SCRATCH_ROOT, uuid.uuid4().hex[:12])
    os.makedirs(d, exist_ok=True)
    return d


def _write(d: str, name: str, text: str) -> str:
    p = os.path.join(d, name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
    return p


def _read(p: str) -> str:
    with open(p, "r", encoding="utf-8", newline="") as fh:
        return fh.read()


@pytest.fixture()
def tools():
    """(workspace 目录, backend, edit_tool, grep_tool)；自建目录、末尾清理。"""
    from deepagents.backends.filesystem import FilesystemBackend

    from src.file_tools import build_file_tools

    d = _workspace()
    try:
        backend = FilesystemBackend(root_dir=d, virtual_mode=False)
        edit_tool, grep_tool = build_file_tools(backend)
        yield d, backend, edit_tool, grep_tool
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------------------
# 归一化映射单元层（每类 ≥1 条：弯引号 / 全角横线与空格 / 行尾空白 / 缩进等价）
# ---------------------------------------------------------------------------


def test_normalize_line_quote_categories():
    from src.file_tools import normalize_line

    # 弯双引号变体 → 直双引号；弯单引号变体 → 直单引号
    assert normalize_line('print(\u201cx\u201d)') == 'print("x")'
    assert normalize_line("it\u2019s \u2018ok\u2019") == "it's 'ok'"


def test_normalize_line_dash_space_and_fullwidth_categories():
    from src.file_tools import normalize_line

    # 横线变体（en/em/hyphen/unicode 减号）→ ASCII 连字符
    assert normalize_line("a\u2013b\u2014c\u2212") == "a-b-c-"
    # 全角空格 / 不换行空格 → ASCII 空格
    assert normalize_line("x\u3000=\u00a01") == "x = 1"
    # 全角 ASCII 区段（U+FF01..FF5E，如全角冒号）→ 半角
    assert normalize_line("label\uff1avalue") == "label:value"
    # 零宽字符 → 移除
    assert normalize_line("zero\u200Bwidth\uFEFF") == "zerowidth"


def test_normalize_line_indent_and_trailing_whitespace():
    from src.file_tools import normalize_line

    # Tab / 空格缩进等价 + 行尾空白剔除（行级规则）
    assert normalize_line("\t\treturn 1  ") == normalize_line("    return 1\t") == "return 1"


# ---------------------------------------------------------------------------
# AC①：容差编辑（弯/直引号双向 + 四类归一化 + 缩进语义 + 精确优先）
# ---------------------------------------------------------------------------


def test_ac1_curly_old_matches_straight_quote_file(tools):
    d, _, edit_tool, _ = tools
    p = _write(d, "a.py", 'print("hello")\n')
    out = edit_tool.invoke(
        {"file_path": p, "old_string": "print(\u201chello\u201d)", "new_string": "print('hello')  # ok"}
    )
    assert "Successfully edited" in out
    assert "normalized" in out
    assert "Changed line(s): 1" in out
    assert _read(p) == "print('hello')  # ok\n"


def test_ac1_straight_old_matches_curly_quote_file(tools):
    d, _, edit_tool, _ = tools
    p = _write(d, "b.py", 'print(\u201chello\u201d)\n')
    out = edit_tool.invoke({"file_path": p, "old_string": 'print("hello")', "new_string": "print('hello')"})
    assert "Successfully edited" in out
    assert _read(p) == "print('hello')\n"


def test_edit_fullwidth_dash(tools):
    d, _, edit_tool, _ = tools
    p = _write(d, "c.py", "total = price \u2013 tax\n")
    out = edit_tool.invoke({"file_path": p, "old_string": "total = price - tax", "new_string": "total = price - tax  # calc"})
    assert "Successfully edited" in out
    assert _read(p) == "total = price - tax  # calc\n"


def test_edit_fullwidth_space(tools):
    d, _, edit_tool, _ = tools
    p = _write(d, "d.py", "name\u3000=\u30001\n")
    out = edit_tool.invoke({"file_path": p, "old_string": "name = 1", "new_string": "name = 2"})
    assert "Successfully edited" in out
    assert _read(p) == "name = 2\n"


def test_edit_fullwidth_punctuation(tools):
    d, _, edit_tool, _ = tools
    p = _write(d, "e.py", "label\uff1a jarvis\n")
    out = edit_tool.invoke({"file_path": p, "old_string": "label: jarvis", "new_string": "label: jarvis-v2"})
    assert "Successfully edited" in out
    assert _read(p) == "label: jarvis-v2\n"


def test_edit_trailing_whitespace(tools):
    d, _, edit_tool, _ = tools
    p = _write(d, "f.py", "def run():\n\tpass\n")
    # old 带行尾空白（文件没有）→ 精确子串不中，容差归一化命中
    # （反向「文件带尾空白 + old 不带」会被精确子串匹配接住，属上游语义）
    out = edit_tool.invoke({"file_path": p, "old_string": "def run():\t", "new_string": "def run():  # v2"})
    assert "Successfully edited" in out
    assert _read(p) == "def run():  # v2\n\tpass\n"


def test_edit_indent_old_has_indent_replaces_whole_line(tools):
    d, _, edit_tool, _ = tools
    p = _write(d, "g.py", "\treturn 1\n")
    # old 自带缩进（空格 vs 文件 Tab）→ 整行替换，new_string 全权控制新缩进
    out = edit_tool.invoke({"file_path": p, "old_string": "    return 1", "new_string": "    return 2"})
    assert "Successfully edited" in out
    assert _read(p) == "    return 2\n"


def test_edit_indent_old_without_indent_preserves_file_indent(tools):
    d, _, edit_tool, _ = tools
    p = _write(d, "h.py", '    print(\u201cx\u201d)\n')
    # old 不带缩进 → 收窄到行内容，文件原缩进保留（防丢缩进破坏语法）
    out = edit_tool.invoke({"file_path": p, "old_string": 'print("x")', "new_string": "print('y')"})
    assert "Successfully edited" in out
    assert _read(p) == "    print('y')\n"


def test_edit_multiline_window_reports_line_range(tools):
    d, _, edit_tool, _ = tools
    p = _write(d, "i.py", "def f():\n\treturn \u201c1\u201d\n")
    out = edit_tool.invoke(
        {"file_path": p, "old_string": 'def f():\n    return "1"\n', "new_string": "def f():\n    return 2"}
    )
    assert "Successfully edited" in out
    assert "Changed line(s): 1-2" in out
    assert _read(p) == "def f():\n    return 2\n"


def test_edit_exact_match_preferred_over_normalized(tools):
    d, _, edit_tool, _ = tools
    p = _write(d, "j.py", 'print("x")\nprint(\u201cx\u201d)\n')
    out = edit_tool.invoke({"file_path": p, "old_string": 'print("x")', "new_string": "print('x')"})
    assert "via exact matching" in out
    # 精确命中第 1 行；第 2 行（弯引号）不在精确匹配范围、保持原样
    assert _read(p) == "print('x')\nprint(\u201cx\u201d)\n"


# ---------------------------------------------------------------------------
# AC②：0 命中候选 / 多命中逐处报告 / replace_all
# ---------------------------------------------------------------------------


def test_ac2_zero_hit_gives_candidates_with_line_numbers(tools):
    d, _, edit_tool, _ = tools
    original = 'print("hello")\nx = compute_value(1)\nprint("world")\n'
    p = _write(d, "k.py", original)
    out = edit_tool.invoke({"file_path": p, "old_string": 'print("helo")', "new_string": 'print("helo2")'})
    assert "not found" in out
    assert "file NOT modified" in out
    assert "read_file" in out
    # 候选行带行号 + 相似度分数（第 1 行最相近）
    assert "1: 0." in out
    assert _read(p) == original


def test_ac2_multi_hit_exact_reports_each_line_unmodified(tools):
    d, _, edit_tool, _ = tools
    original = 'print("dup")\nx = 1\nprint("dup")\n'
    p = _write(d, "l.py", original)
    out = edit_tool.invoke({"file_path": p, "old_string": 'print("dup")', "new_string": 'print("uniq")'})
    assert "matches 2 location(s)" in out
    assert "file NOT modified" in out
    assert "line 1:" in out
    assert "line 3:" in out
    assert "replace_all=true" in out
    assert _read(p) == original


def test_ac2_multi_hit_normalized_reports_each_line_unmodified(tools):
    d, _, edit_tool, _ = tools
    original = 'print(\u201cdup\u201d)\nx = 1\nprint(\u201cdup\u201d)\n'
    p = _write(d, "m.py", original)
    out = edit_tool.invoke({"file_path": p, "old_string": 'print("dup")', "new_string": 'print("uniq")'})
    assert "matches 2 location(s)" in out
    assert "normalized matching" in out
    assert "line 1:" in out and "line 3:" in out
    assert _read(p) == original


def test_edit_replace_all_replaces_every_hit(tools):
    d, _, edit_tool, _ = tools
    p = _write(d, "n.py", 'print(\u201cdup\u201d)\nprint(\u201cdup\u201d)\n')
    out = edit_tool.invoke(
        {"file_path": p, "old_string": 'print("dup")', "new_string": 'print("uniq")', "replace_all": True}
    )
    assert "2 replacement(s)" in out
    assert _read(p) == 'print("uniq")\nprint("uniq")\n'


# ---------------------------------------------------------------------------
# AC③：grep 正则 / literal / 非法正则报错 / 无匹配回显 / 截断总数 / glob 过滤
# ---------------------------------------------------------------------------


def test_ac3_grep_regex_hits_with_path_line_content(tools):
    _, _, _, grep_tool = tools
    d, _, _, _ = tools
    p = _write(d, "t.py", "x = 1\ndef alpha_test():\n    pass\ndef beta_other():\n    pass\n")
    out = grep_tool.invoke({"pattern": r"def \w+_test", "path": d})
    assert f"{p}:2:" in out
    assert "def alpha_test():" in out
    assert "beta_other" not in out


def test_ac3_grep_literal_mode_matches_plain_text(tools):
    d, _, _, grep_tool = tools
    _write(d, "u.txt", "a.b here\naab here\n")
    lit = grep_tool.invoke({"pattern": "a.b", "path": d, "literal": True})
    assert "a.b here" in lit
    assert "aab here" not in lit
    rx = grep_tool.invoke({"pattern": "a.b", "path": d})
    assert "a.b here" in rx
    assert "aab here" in rx


def test_ac3_grep_invalid_regex_returns_explicit_error(tools):
    d, _, _, grep_tool = tools
    out = grep_tool.invoke({"pattern": "(", "path": d})
    assert out.startswith("Error: invalid regex")
    assert "literal=true" in out


def test_ac3_grep_no_match_echoes_pattern(tools):
    d, _, _, grep_tool = tools
    _write(d, "v.txt", "nothing relevant\n")
    out = grep_tool.invoke({"pattern": "zzz_never", "path": d})
    assert "No matches" in out
    assert "'zzz_never'" in out


def test_grep_truncation_reports_total_count(tools):
    d, _, _, grep_tool = tools
    _write(d, "w.txt", "\n".join(f"hit line {i}" for i in range(1, 6)) + "\n")
    out = grep_tool.invoke({"pattern": "hit line", "path": d, "max_count": 2})
    assert "showing 2 of 5 total matches" in out


def test_grep_glob_filter_narrows_files(tools):
    d, _, _, grep_tool = tools
    _write(d, "a.py", "needle = 1\n")
    _write(d, "b.txt", "needle = 2\n")
    out = grep_tool.invoke({"pattern": "needle", "path": d, "glob": "*.py"})
    assert "a.py" in out
    assert "b.txt" not in out


def test_grep_empty_pattern_error(tools):
    d, _, _, grep_tool = tools
    out = grep_tool.invoke({"pattern": "", "path": d})
    assert out.startswith("Error: pattern must not be empty")


# ---------------------------------------------------------------------------
# AC④：read 分页契约钉死（上游 0.7.6 已满足 → 不包装，只钉契约）
# ---------------------------------------------------------------------------


def test_ac4_read_pagination_contract_and_continuation(tools):
    d, backend, _, _ = tools
    _write(d, "big.txt", "\n".join(f"line-{i}" for i in range(1, 151)) + "\n")
    p = os.path.join(d, "big.txt")
    from deepagents.middleware.filesystem import _remaining_lines_notice

    r = backend.read(p, offset=0, limit=10)
    assert (r.start_line, r.end_line, r.total_lines, r.next_offset) == (1, 10, 150, 10)
    notice = _remaining_lines_notice(r)
    assert "[Read 10 lines (lines 1-10 of 150 total)." in notice
    assert "140 lines remaining from offset 10" in notice
    # 续读指针可用：从 next_offset 读即接上第 11 行
    r2 = backend.read(p, offset=r.next_offset, limit=10)
    assert r2.start_line == 11
    assert "line-11" in r2.file_data["content"]


def test_ac4_read_file_tool_schema_has_offset_limit():
    from deepagents.backends.filesystem import FilesystemBackend
    from deepagents.middleware.filesystem import FilesystemMiddleware

    mw = FilesystemMiddleware(backend=FilesystemBackend(root_dir=".", virtual_mode=True))
    read_tool = next(t for t in mw.tools if t.name == "read_file")
    assert "offset" in read_tool.args
    assert "limit" in read_tool.args


# ---------------------------------------------------------------------------
# AC⑤：路径策略复用（traversal 拦截不变；盘符绝对路径放行语义不变）
# ---------------------------------------------------------------------------


def test_ac5_edit_relative_traversal_blocked(tools):
    d, _, edit_tool, _ = tools
    out = edit_tool.invoke({"file_path": "../escape_355.py", "old_string": "x", "new_string": "y"})
    assert out.startswith("Error:")
    assert "traversal" in out.lower()
    assert not os.path.exists(os.path.join(os.path.dirname(d), "escape_355.py"))


def test_ac5_grep_traversal_blocked(tools):
    _, _, _, grep_tool = tools
    out = grep_tool.invoke({"pattern": "x", "path": "../../etc"})
    assert out.startswith("Error:")
    assert "traversal" in out.lower()


def test_ac5_drive_letter_absolute_path_passes_policy(tools):
    from src.path_policy import validate_path

    d, _, edit_tool, _ = tools
    p = _write(d, "o.py", "keep = 1\n")
    # #10 语义：盘符路径原样放行（跨盘符访问），不做 traversal 复检
    assert validate_path(p) == p
    out = edit_tool.invoke({"file_path": p, "old_string": "keep = 1", "new_string": "keep = 2"})
    assert "Successfully edited" in out


# ---------------------------------------------------------------------------
# 注册机制钉死：ToolNode 同名替换 + build_agent 端到端 + file_guard 参数面
# ---------------------------------------------------------------------------


def test_tool_node_replaces_upstream_same_named_tools():
    from deepagents.backends.filesystem import FilesystemBackend
    from deepagents.middleware.filesystem import FilesystemMiddleware
    from langgraph.prebuilt import ToolNode

    from src.file_tools import build_file_tools

    d = _workspace()
    try:
        backend = FilesystemBackend(root_dir=d, virtual_mode=False)
        ours = build_file_tools(backend)
        node = ToolNode([*FilesystemMiddleware(backend=backend).tools, *ours])
        # 后注册者胜：模型清单与分发同时替换为 #355 版本
        assert node.tools_by_name["edit_file"] is ours[0]
        assert node.tools_by_name["grep"] is ours[1]
        assert ours[0].metadata == {"jarvis_file_tools": "355"}
        # file_guard 按 `pattern` 参数审计 grep —— 参数面必须保留
        assert "pattern" in ours[1].args
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_build_agent_tools_node_dispatches_replacement_tools(monkeypatch):
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    from src.agent import build_agent
    from tests.conftest import make_fake_config

    class FakeModel(BaseChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, **kwargs):
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])

        @property
        def _llm_type(self) -> str:
            return "fake"

    d = _workspace()
    try:
        monkeypatch.setenv("JARVIS_HOME", os.path.join(d, "jh"))
        cfg = make_fake_config(Path(d))
        agent = build_agent(cfg, model=FakeModel())
        tool_node = agent.nodes["tools"].bound
        assert tool_node.tools_by_name["edit_file"].metadata == {"jarvis_file_tools": "355"}
        assert tool_node.tools_by_name["grep"].metadata == {"jarvis_file_tools": "355"}
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------------------
# 健壮性：空 old / 缺文件 / 二进制 / 空文件
# ---------------------------------------------------------------------------


def test_edit_empty_old_string_rejected(tools):
    d, _, edit_tool, _ = tools
    p = _write(d, "p.py", "x = 1\n")
    out = edit_tool.invoke({"file_path": p, "old_string": "   ", "new_string": "y"})
    assert out.startswith("Error: old_string must not be empty")
    assert _read(p) == "x = 1\n"


def test_edit_missing_file_reports_error_unmodified(tools):
    d, _, edit_tool, _ = tools
    out = edit_tool.invoke({"file_path": os.path.join(d, "nope.py"), "old_string": "x", "new_string": "y"})
    assert "not found" in out.lower()


def test_edit_binary_file_reports_error_unmodified(tools):
    d, _, edit_tool, _ = tools
    p = os.path.join(d, "q.bin.txt")
    with open(p, "wb") as fh:
        fh.write(b"\xff\xfe\x00\x01binary")
    out = edit_tool.invoke({"file_path": p, "old_string": "x", "new_string": "y"})
    assert "Error" in out
    with open(p, "rb") as fh:
        assert fh.read() == b"\xff\xfe\x00\x01binary"


def test_edit_empty_file_zero_hit(tools):
    d, _, edit_tool, _ = tools
    p = _write(d, "r.py", "")
    out = edit_tool.invoke({"file_path": p, "old_string": "x", "new_string": "y"})
    assert "not found" in out
    assert _read(p) == ""
