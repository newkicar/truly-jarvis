"""TUI 格式化纯函数测试。"""

from src.commands import ToolInvocation
from src.tui_format import (
    AiStreamThrottler,
    ai_stream_renderable,
    format_file_diff,
    format_tool_call,
    permission_preview,
    truncate_lines,
)


def test_ai_stream_throttler_batches_deltas():
    t = AiStreamThrottler(interval=10.0)
    t.append("hel")
    assert t.due() is True
    t.mark_refreshed()
    t.append("lo")
    assert t.due() is False
    assert t.buffer == "hello"


def test_ai_stream_renderable_includes_header():
    group = ai_stream_renderable("# Title\n\nbody")
    assert group is not None
    assert len(group.renderables) == 2


def test_truncate_lines():
    text = "\n".join(f"line{i}" for i in range(15))
    out = truncate_lines(text, max_lines=10)
    assert "line9" in out
    assert "已截断" in out
    assert "line14" not in out


def test_format_tool_call_with_output():
    line = format_tool_call("grep", "pattern=x", output="a\nb\nc", indent=1)
    assert "grep" in line
    assert "a" in line
    assert "✓" in line


def test_permission_preview_execute():
    inv = ToolInvocation.from_action({"name": "execute", "args": {"command": "echo hi"}})
    assert "echo hi" in permission_preview(inv)


def test_permission_preview_write_new_file(tmp_path):
    inv = ToolInvocation.from_action(
        {
            "name": "write_file",
            "args": {"file_path": "/vault/Inbox/n.md", "content": "# Title\n\nbody"},
        }
    )
    text = permission_preview(
        inv,
        vault_path=tmp_path / "vault",
        workspace_root=tmp_path,
    )
    assert "新建文件" in text
    assert "Title" in text
    assert "body" in text


def test_permission_preview_edit_unified_diff(tmp_path):
    vault = tmp_path / "vault" / "Inbox"
    vault.mkdir(parents=True)
    f = vault / "note.md"
    f.write_text("line one\nline two\n", encoding="utf-8")
    inv = ToolInvocation.from_action(
        {
            "name": "edit_file",
            "args": {
                "file_path": "/vault/Inbox/note.md",
                "old_string": "line two",
                "new_string": "line TWO",
            },
        }
    )
    text = permission_preview(inv, vault_path=tmp_path / "vault", workspace_root=tmp_path)
    assert "---" in text
    assert "-line two" in text or "-line two\n" in text
    assert "+line TWO" in text


def test_format_file_diff_truncates_long_diff():
    before = "\n".join(f"old{i}" for i in range(50))
    after = "\n".join(f"new{i}" for i in range(50))
    text = format_file_diff(before, after, path="/vault/Inbox/x.md", max_lines=10)
    assert "已截断" in text


def test_permission_preview_write_content(tmp_path):
    inv = ToolInvocation.from_action(
        {
            "name": "write_file",
            "args": {"file_path": "/vault/Inbox/n.md", "content": "# Title\n\nbody"},
        }
    )
    text = permission_preview(
        inv,
        vault_path=tmp_path / "vault",
        workspace_root=tmp_path,
    )
    assert "新建文件" in text
    assert "Title" in text


def test_permission_preview_reads_existing_file_as_diff(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    f = vault / "note.md"
    f.write_text("existing content", encoding="utf-8")
    inv = ToolInvocation.from_action(
        {
            "name": "edit_file",
            "args": {
                "file_path": "/vault/note.md",
                "old_string": "existing",
                "new_string": "updated",
            },
        }
    )
    text = permission_preview(inv, vault_path=vault, workspace_root=tmp_path)
    assert "---" in text
    assert "existing" in text
    assert "updated" in text


def test_format_tool_call_markup_safe_with_unsafe_args():
    """工具行经 log.write → Rich markup 渲染：args/output 含 [ ' = 字符（pandas 式命令）
    直接嵌进 [dim]...[/dim] markup 串 → MarkupError 崩流式渲染。
    修复：动态片段 escape()，既有 [dim] 意图保留，渲染后原文不丢。"""
    from rich.console import Console

    unsafe = "cells=[" + "str(c) + '=' + str(ws.max_column)" + " for c in ws.columns]"
    args = "{'command': " + repr(unsafe) + "}"
    out = format_tool_call("execute", args, output="ok " + unsafe, indent=1)
    console = Console(record=True, width=200)
    console.print(out)  # 修复前：MarkupError
    plain = console.export_text()
    assert unsafe in plain, f"渲染后丢失原文: {plain!r}"


from src.tui_format import (  # noqa: E402
    REASONING_DISPLAY_CAP_LINES,
    TOOL_DETAIL_ARG_CAP,
    TOOL_DETAIL_OUT_CAP_LINES,
    reasoning_block_markup,
    tool_detail_block,
    tool_detail_worth_expanding,
)

# ---------------- tui-ux19: 工具详情展开 / 思考块 纯函数 ----------------

def test_tool_detail_worth_expanding_truth_table():
    """error / 非空输出 / 长参数 → True；普通短调用无输出 → False。"""
    assert tool_detail_worth_expanding("execute", "ls", error=True) is True
    assert tool_detail_worth_expanding("read_file", "path=x", output="abc") is True
    assert tool_detail_worth_expanding("grep", "q") is False
    long_args = "q" * 81
    assert tool_detail_worth_expanding("grep", long_args) is True
    assert tool_detail_worth_expanding("grep", "q" * 80) is False
    # 空白输出不算有输出 → 回落到参数长度判断
    assert tool_detail_worth_expanding("grep", "q", output="   ") is False


def test_format_tool_call_detail_marker():
    line = format_tool_call("execute", "ls", detail=True)
    assert "＋ 详情（点击展开/收起）" in line
    plain = format_tool_call("execute", "ls")
    assert "＋ 详情" not in plain


def test_tool_detail_block_markers_and_caps():
    block = tool_detail_block("read_file", "path=x")
    assert "参数: path=x" in block
    assert "＋ 收起（点击收起）" in block
    # 参数超 cap 截断 + 总字数尾注
    big = "a" * (TOOL_DETAIL_ARG_CAP + 50)
    block2 = tool_detail_block("grep", big)
    assert "截断，共 %d 字符）" % len(big) in block2
    assert "a" * (TOOL_DETAIL_ARG_CAP + 50) not in block2
    # 输出超行数截断
    out = "\n".join(f"l{i}" for i in range(TOOL_DETAIL_OUT_CAP_LINES + 20))
    block3 = tool_detail_block("execute", "ls", output=out)
    assert f"l{TOOL_DETAIL_OUT_CAP_LINES - 1}" in block3
    assert f"l{TOOL_DETAIL_OUT_CAP_LINES + 19}" not in block3


def test_reasoning_block_markup_cap_and_truncation_note():
    short = reasoning_block_markup("line1\nline2")
    assert "💭 思考" in short
    assert "line1" in short and "line2" in short
    lines = [f"t{i}" for i in range(REASONING_DISPLAY_CAP_LINES + 5)]
    capped = reasoning_block_markup("\n".join(lines))
    assert f"t{REASONING_DISPLAY_CAP_LINES + 4}" not in capped
    assert f"共 {REASONING_DISPLAY_CAP_LINES + 5} 行，已截断" in capped
    # 空文本只有标题
    assert reasoning_block_markup("") == "[dim italic]💭 思考[/dim italic]"
    assert reasoning_block_markup(None) == "[dim italic]💭 思考[/dim italic]"


# ---------------- #319: 工具行语义分层 / 角色色落位 ----------------
# 契约 = docs/specs/2026-12-29-semantic-visual-system.md §4.2/§6/§10③：
# 符号（✓green/✗red）→ 工具名（bright_cyan）→ args/output（默认前景）→
# 截断注/标记行（dim）；禁止整行再 dim；escape-first 与命名色 only 两条硬约束。

from src.tui_format import (  # noqa: E402
    TOOL_PREVIEW_MAX_LINES,
    ai_message_header_markup,
    format_todos_panel,
    path_markup,
    system_message_markup,
)


def _style_at(line: str, substr: str) -> str:
    """line（markup）渲染后 substr 首 occurrence 处的 style（空串=默认前景）。"""
    from rich.text import Text

    t = Text.from_markup(line)
    i = t.plain.find(substr)
    assert i >= 0, f"substr 不在渲染文本中: {substr!r} vs {t.plain!r}"
    for s in t.spans:
        if s.start <= i < s.end:
            return s.style
    return ""


def test_format_tool_call_success_layering():
    """#319 根因回归：✓=green 独立、工具名=bright_cyan、args/output 默认前景；整行 dim 废除。"""
    line = format_tool_call("read_file", "path=/a.md", output="body", indent=1)
    assert "[green]✓[/green]" in line  # success 符号独立色（§6 符号+色成对）
    assert "[bright_cyan]read_file[/bright_cyan]" in line  # tool 角色
    assert "[dim]" not in line  # 重要内容禁入 muted（#319 根因）
    assert "path=/a.md" in line
    assert "body" in line
    # span 级：色只落在符号/名上，args 无样式
    assert _style_at(line, "✓") == "green"
    assert _style_at(line, "read_file") == "bright_cyan"
    assert _style_at(line, "path=/a.md") == ""


def test_format_tool_call_error_symbol_red():
    """#319/§6：失败符号 ✗=red 从 dim 提出；与 ✓ 互斥。"""
    line = format_tool_call("execute", "ls", error=True)
    assert "[red]✗[/red]" in line
    assert "[green]" not in line
    assert "[dim]" not in line
    assert _style_at(line, "✗") == "red"
    assert _style_at(line, "execute") == "bright_cyan"


def test_format_tool_call_detail_marker_stays_dim():
    """#319：折叠标记行属 chrome，维持 dim italic（muted 收窄后仍覆盖标记行）。"""
    line = format_tool_call("execute", "ls", detail=True)
    assert "[dim italic]＋ 详情（点击展开/收起）[/dim italic]" in line


def test_format_tool_call_output_truncation_note_dim():
    """#319：输出预览截断注归 dim，正文默认前景（截断注=muted 角色）。"""
    out = "\n".join(f"l{i}" for i in range(TOOL_PREVIEW_MAX_LINES + 5))
    line = format_tool_call("execute", "ls", output=out)
    note = f"…（共 {TOOL_PREVIEW_MAX_LINES + 5} 行，已截断）"
    assert f"[dim]{note}[/dim]" in line
    assert f"l{TOOL_PREVIEW_MAX_LINES - 1}" in line
    assert f"l{TOOL_PREVIEW_MAX_LINES + 4}" not in line


def test_tool_detail_block_layering():
    """#319：详情块同层——符号/名独立色、参数/输出正文默认前景、截断注/标记行 dim。"""
    block = tool_detail_block("read_file", "path=x", output="out-line")
    assert "[green]✓[/green] [bright_cyan]read_file[/bright_cyan]" in block
    assert "  参数: path=x" in block
    assert "  输出:" in block
    assert "out-line" in block
    assert "[dim italic]＋ 收起（点击收起）[/dim italic]" in block
    # 参数截断注 dim + 总字数尾注保留
    big = "a" * (TOOL_DETAIL_ARG_CAP + 10)
    block2 = tool_detail_block("grep", big)
    assert f"[dim]…（截断，共 {len(big)} 字符）[/dim]" in block2
    assert "a" * (TOOL_DETAIL_ARG_CAP + 10) not in block2
    # 失败态符号
    block3 = tool_detail_block("execute", "ls", error=True)
    assert "[red]✗[/red]" in block3
    assert "[green]" not in block3
    # 输出行截断注 dim
    out = "\n".join(f"l{i}" for i in range(TOOL_DETAIL_OUT_CAP_LINES + 3))
    block4 = tool_detail_block("execute", "ls", output=out)
    assert f"[dim]…（共 {TOOL_DETAIL_OUT_CAP_LINES + 3} 行，已截断）[/dim]" in block4


def test_format_tool_call_escape_regression_with_layers():
    """#319 分层不破坏 escape-first（崩溃.txt/pandas 先例）：失败态 + 输出下
    不可信参数/输出仍渲染为纯文本、无 MarkupError、原文不丢。"""
    from rich.console import Console

    unsafe = "cells=[" + "str(c) + '=' + str(ws.max_column)" + " for c in ws.columns]"
    args = "{'command': " + repr(unsafe) + "}"
    line = format_tool_call("execute", args, error=True, output="ok " + unsafe)
    console = Console(record=True, width=200)
    console.print(line)  # 修复前/回归：MarkupError
    plain = console.export_text()
    assert unsafe in plain, f"渲染后丢失原文: {plain!r}"
    assert "✗" in plain  # 符号自足（§6：单色终端语义不丢）


def test_system_message_markup_info_vs_muted():
    """#319/D2：状态通知行=bold 默认前景（无色相）；纯回显/提示=dim（muted）。"""
    assert system_message_markup("正在执行 /history…", info=True) == "[bold]正在执行 /history…[/bold]"
    assert system_message_markup("JARVIS 就绪") == "[dim]JARVIS 就绪[/dim]"
    # info 分支不带任何色相标签（D2：无色相）
    info = system_message_markup("x", info=True)
    for hue in ("red", "green", "yellow", "blue", "magenta", "cyan"):
        assert hue not in info


def test_format_todos_panel_states_symbols():
    """#319/§6：○◐●(+strike) 现状保留 + failed ✗(red) 补充；符号自足非仅色。"""
    text = format_todos_panel(
        [
            {"content": "a", "status": "pending"},
            {"content": "b", "status": "in_progress"},
            {"content": "c", "status": "completed"},
            {"content": "d", "status": "failed"},
        ]
    )
    assert "○ a" in text
    assert "◐ b" in text
    assert "[strike dim]● c[/strike dim]" in text
    assert "[red]✗ d[/red]" in text


def test_format_todos_panel_escapes_content():
    """#319 硬约束：todo content 为模型生成文本，入 markup 前 escape（不炸渲染、原文保留）。"""
    from rich.console import Console

    text = format_todos_panel([{"content": "[bold]x[/bold]", "status": "pending"}])
    console = Console(record=True, width=200)
    console.print(text)  # 未 escape 时 [bold] 会被当 markup（静默注入）
    assert "[bold]x[/bold]" in console.export_text()


def test_path_markup_magenta_and_escape():
    """#319/§4.2 path 角色：magenta + escape-first（受控提取点专用）。"""
    assert path_markup("/vault/note.md") == "[magenta]/vault/note.md[/magenta]"
    # 不可信字符先 escape：[bold] 序列渲染为字面文本而非样式注入
    escaped = path_markup("a[bold]b")
    assert escaped.startswith("[magenta]") and "\\[bold]" in escaped
    from rich.console import Console

    console = Console(record=True, width=200)
    console.print(escaped)
    assert "a[bold]b" in console.export_text()


def test_ai_header_badge_roles():
    """#319/D6 徽章归属：[Plan]=warning(yellow)、[Act]=agent(blue)、身份条 blue 保留。"""
    plan = ai_message_header_markup("plan")
    act = ai_message_header_markup("act")
    assert "[bold blue]▌[/bold blue]" in plan and "[bold blue]▌[/bold blue]" in act  # agent 身份条
    assert "[yellow][Plan][/yellow]" in plan
    assert "[blue][Act][/blue]" in act
    assert "[Plan]" not in act and "[Act]" not in plan
