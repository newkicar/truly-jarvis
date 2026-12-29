# -*- coding: utf-8 -*-
"""#322 语义视觉跨主题验证：JSON 契约完整性 + WCAG 对比度红线 + TUI 状态语义降级。

与既有测试分工（互补不重复）：
- test_gui_themes.py          结构层：REQUIRED_KEYS 完整性 / QSS 替换 / 主题循环切换
- test_gui_semantic_tokens.py 消费层：#320 token 落位 / 徽章拆色 / D4 护栏（dark 单主题）
- 本文件                       契约层 + 数值层：semantic_roles.json 驱动断言（规范 §8）、
  WCAG 对比度矩阵（§7，纯 stdlib 计算）、7 主题 GUI 工具行重着色、
  TUI 四态降级自足（§4.1-4/§6）、D1 ANSI 取证、§4.1-1 样式语法护栏。

纪律：offscreen Qt；.scratch/ 自建目录（禁 tmp_path/tempfile，WinError 5 中毒史）。
"""
import io
import json
import os
import re
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication
from rich.console import Console
from rich.style import Style
from rich.text import Text

from src import tui_format
from src.gui import theme
from src.gui.pane import ToolLineWidget

REPO_ROOT = Path(__file__).resolve().parents[1]
ROLES_JSON = REPO_ROOT / "docs" / "specs" / "semantic_roles.json"

ALL_THEMES = theme.THEMES
NEW_TOKENS = ("agent", "user", "tool", "path")
SURFACES = ("ground", "surface", "raised", "deep", "active", "user_bg", "ai_bg")
SECONDARY_SURFACES = ("surface", "raised", "user_bg")  # 规范 §7「所在表面」口径

TEXT_REDLINE = 4.5      # §7：状态语义色作文字 ≥4.5:1
COMPONENT_REDLINE = 3.0  # §7：符号/徽标/次级元数据 ≥3:1

# ---------------------------------------------------------------------------
# #322 对比度修订偏离登记：semantic_roles.json 是 #321 契约快照（值不改），
# theme.py 按 §7 实测调整。逐项理由全文见
# docs/specs/2026-12-29-semantic-visual-validation.md。
# key = (theme, token) → (json 值, 实现值, 理由)
# ---------------------------------------------------------------------------
TOKEN_DEVIATIONS = {
    ("dracula", "tool"): (
        "#6272a4",
        "#f1fa8c",
        "主选对 ground 仅 3.03:1（<4.5 文字红线）且与 faint 同值（身份冲突）；"
        "取规范备选 #f1fa8c（dracula 官方 yellow）：ground 12.74 / raised 8.19，"
        "与 warning #ffb86c Δhue 33.9°、ΔLum 0.323 可区分",
    ),
    ("gruvbox", "agent"): (
        "#458588",
        "#7fb4b7",
        "原值对 ground 3.88:1（<4.5）；同色相提亮（Δhue 0.5°）至 7.12:1，"
        "D3 bright_* 代偿先例；与 user 的邻近（mutual 1.17）属压缩主题既定妥协"
        "（身份靠结构：▌JARVIS vs ▌你）",
    ),
    ("nord", "path"): (
        "#b48ead",
        "#c19cb9",
        "原值对 ground 4.41:1 擦边；同色相提亮（Δhue 1.9°）至 5.19:1",
    ),
}

# 状态色对比度例外登记：(theme, token) → 放宽后的红线（附理由）。
# 未登记者一律按 TEXT_REDLINE 断言。
STATE_EXCEPTIONS = {
    # nord 唯一红 #bf616a（官方 aurora red）：提亮须自创色板外色值（违背
    # 「规范不自创色板」初衷）；ground 3.05:1 满足组件红线，✗ 符号 +
    # [YOLO] 文字自足（§6：色盲/单色终端不丢语义）。
    ("nord", "negative"): COMPONENT_REDLINE,
}


# ---------------------------------------------------------------------------
# 纯 stdlib WCAG 对比度计算（sRGB 线性化 → 相对亮度 → 对比度比）
# ---------------------------------------------------------------------------
def _srgb_to_linear(channel: float) -> float:
    return channel / 12.92 if channel <= 0.03928 else ((channel + 0.055) / 1.055) ** 2.4


def relative_luminance(hex_str: str) -> float:
    h = hex_str.lstrip("#")
    r, g, b = (int(h[i : i + 2], 16) / 255 for i in (0, 2, 4))
    return 0.2126 * _srgb_to_linear(r) + 0.7152 * _srgb_to_linear(g) + 0.0722 * _srgb_to_linear(b)


def contrast_ratio(fg: str, bg: str) -> float:
    a, b = relative_luminance(fg), relative_luminance(bg)
    if a < b:
        a, b = b, a
    return (a + 0.05) / (b + 0.05)


# ---------------------------------------------------------------------------
# §4.1-1 样式语法（标准命名色 + 属性；禁 truecolor hex / Textual 专名）
# ---------------------------------------------------------------------------
_ANSI16 = {"black", "red", "green", "yellow", "blue", "magenta", "cyan", "white"}
_BRIGHT16 = {f"bright_{c}" for c in ("black", "red", "green", "yellow", "blue", "magenta", "cyan", "white")}
_ATTRS = {"bold", "dim", "italic", "strike", "underline", "reverse"}
_GREY_RE = re.compile(r"grey(\d{1,3})\Z")


def _is_color_word(word: str) -> bool:
    if word in _ANSI16 or word in _BRIGHT16 or word == "default":
        return True
    m = _GREY_RE.match(word)
    return bool(m) and 0 <= int(m.group(1)) <= 100


def _assert_style_grammar(style: str) -> None:
    """§4.1-1：只允许 ANSI-16/bright_*/grey0..100/default + bold/dim/italic/strike/
    underline/reverse 属性；`on <颜色>` 背景；禁裸 truecolor hex（4a365c4/8fc7523
    事故：部分终端画空）。"""
    words = style.split()
    assert words, f"空样式: {style!r}"
    i = 0
    while i < len(words):
        word = words[i]
        assert "#" not in word, f"禁 truecolor hex: {style!r}"
        if word == "on":
            i += 1
            assert i < len(words), f"'on' 缺背景色: {style!r}"
            word = words[i]
            assert _is_color_word(word), f"'on' 后非法背景色: {style!r}"
            i += 1
            continue
        assert word in _ATTRS or _is_color_word(word), f"非法成分 {word!r}（{style!r}）"
        i += 1


def _roles_data() -> dict:
    return json.loads(ROLES_JSON.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 渲染工具（no-color 降级 / ANSI 取证）
# ---------------------------------------------------------------------------
def _render_plain(markup: str) -> str:
    """no_color 通道渲染：markup 标签被消费、无 ANSI 残留（§4.1-4 降级语义）。

    用 Text.from_markup + highlight=False：Text 是 renderable，绕开 Console.print(str)
    的 render_str→highlighter→regex 编译路径（该路径在 PySide6 同进程下触发过
    GC 期 native Aborted，已知崩溃族；且高亮对断言无意义）。
    """
    buf = io.StringIO()
    Console(file=buf, width=300, no_color=True, highlight=False).print(Text.from_markup(markup))
    return buf.getvalue()


def _render_ansi(markup: str) -> str:
    """强制 standard 色深 + 显式 no_color=False（宿主 NO_COLOR 环境变量的确定性覆盖）。"""
    buf = io.StringIO()
    Console(
        file=buf, width=300, no_color=False, force_terminal=True, color_system="standard", highlight=False
    ).print(Text.from_markup(markup))
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. JSON 契约完整性（规范 §8 断言口径）
# ---------------------------------------------------------------------------
def test_json_theme_list_matches_implementation():
    data = _roles_data()
    assert data["themes"] == list(ALL_THEMES)


def test_roles_structure_complete_and_ids_unique():
    data = _roles_data()
    ids = set()
    for role in data["roles"]:
        assert {"id", "meaning", "tui_style", "gui_tokens", "symbols"} <= set(role)
        assert role["id"] and role["id"] not in ids, f"role id 重复/缺失: {role}"
        ids.add(role["id"])
        assert role["tui_style"].strip(), f"{role['id']} tui_style 为空"
    # 4 个新 token 都必须被某角色认领（契约闭环）
    claimed = {t for role in data["roles"] for t in role["gui_tokens"]}
    for tok in data["gui_tokens_new"]:
        assert tok in claimed, f"新 token {tok} 无角色认领"


def test_roles_gui_tokens_exist_in_every_theme():
    """§8：每个 role 的 gui_tokens 必须存在于全部 7 个 TOKENS[theme]。"""
    data = _roles_data()
    for role in data["roles"]:
        for tok in role["gui_tokens"]:
            for t in ALL_THEMES:
                assert tok in theme.TOKENS[t], f"role {role['id']} 的 token {tok} 在 {t} 缺失"


def test_roles_tui_style_only_411_components():
    """§8 + §4.1-1：tui_style 非空且只含标准命名色/属性成分，并经 rich 实测可解析
    （规范撰写同源方法：fantasy 名如 teal/turquoise 会被 Style.parse 拒绝）。"""
    data = _roles_data()
    for role in data["roles"]:
        style = role["tui_style"]
        assert "#" not in style, f"{role['id']} tui_style 含 truecolor hex: {style!r}"
        _assert_style_grammar(style)
        Style.parse(style)  # rich 实测（不可解析即抛）


def test_new_tokens_match_json_except_registered_deviations():
    """4 新 token × 7 主题与 semantic_roles.json 逐字一致，偏离仅限 TOKEN_DEVIATIONS
    登记项（#321 契约快照不改值；theme.py 调整须登记理由）。"""
    data = _roles_data()
    mismatches = []
    for tok in data["gui_tokens_new"]:
        for t in ALL_THEMES:
            json_v = data["gui_token_values"][tok][t].lower()
            impl_v = theme.TOKENS[t][tok].lower()
            dev = TOKEN_DEVIATIONS.get((t, tok))
            if dev is None:
                if json_v != impl_v:
                    mismatches.append(f"{t}.{tok}: json={json_v} impl={impl_v}（未登记）")
            elif not (json_v == dev[0].lower() and impl_v == dev[1].lower()):
                mismatches.append(f"{t}.{tok}: json={json_v} impl={impl_v} 登记={dev[:2]}")
    assert not mismatches, "JSON-vs-实现偏离未登记/登记过期:\n" + "\n".join(mismatches)


def test_registered_deviations_are_real_and_reasoned():
    """反向护栏：登记每条必须真实存在（json=旧值、实现=新值）且附理由——
    防登记簿 stale / 空洞条目。"""
    data = _roles_data()
    for (t, tok), (old, new, reason) in TOKEN_DEVIATIONS.items():
        assert tok in data["gui_token_values"], f"登记项 {t}.{tok} 不在契约 4 token 内"
        assert data["gui_token_values"][tok][t].lower() == old.lower(), f"{t}.{tok} json 旧值不符"
        assert theme.TOKENS[t][tok].lower() == new.lower(), f"{t}.{tok} 实现新值不符"
        assert reason.strip(), f"{t}.{tok} 登记缺理由"


# ---------------------------------------------------------------------------
# 2. WCAG 对比度红线（规范 §7；#322 修订后全量复测）
# ---------------------------------------------------------------------------
def test_contrast_helpers_sanity():
    """计算函数自检（已知 WCAG 锚值），防红线断言建在错误实现上。"""
    assert relative_luminance("#000000") == pytest.approx(0.0)
    assert relative_luminance("#ffffff") == pytest.approx(1.0)
    assert contrast_ratio("#000000", "#ffffff") == pytest.approx(21.0, abs=0.01)
    assert contrast_ratio("#ffffff", "#ffffff") == pytest.approx(1.0)
    # 经典 WCAG AA 边界灰：#767676 on white ≈ 4.54:1
    assert contrast_ratio("#767676", "#ffffff") == pytest.approx(4.54, abs=0.05)


@pytest.mark.parametrize("name", ALL_THEMES)
def test_text_meets_wcag_aa_on_every_surface(name):
    """§7 正文红线：text on 全部表面栈 ≥4.5:1。"""
    tok = theme.TOKENS[name]
    for surf in SURFACES:
        r = contrast_ratio(tok["text"], tok[surf])
        assert r >= TEXT_REDLINE, f"{name}: text on {surf} = {r:.2f} < {TEXT_REDLINE}"


@pytest.mark.parametrize("name", ALL_THEMES)
@pytest.mark.parametrize("tok_name", ("positive", "negative", "warning"))
def test_state_colors_on_ground_meet_redline(name, tok_name):
    """§7 状态语义色作文字 ≥4.5:1（on ground；例外见 STATE_EXCEPTIONS 登记）。"""
    tok = theme.TOKENS[name]
    floor = STATE_EXCEPTIONS.get((name, tok_name), TEXT_REDLINE)
    r = contrast_ratio(tok[tok_name], tok["ground"])
    assert r >= floor, f"{name}.{tok_name} on ground = {r:.2f} < {floor}"


@pytest.mark.parametrize("name", ALL_THEMES)
@pytest.mark.parametrize("tok_name", NEW_TOKENS)
def test_new_tokens_on_ground_meet_text_redline(name, tok_name):
    """§7：4 新 token（身份/工具名/路径，均作文字）on ground ≥4.5:1。
    light 主题深档设计（§7）与暗色亮档规律同守此线。"""
    tok = theme.TOKENS[name]
    r = contrast_ratio(tok[tok_name], tok["ground"])
    assert r >= TEXT_REDLINE, f"{name}.{tok_name} on ground = {r:.2f} < {TEXT_REDLINE}"


@pytest.mark.parametrize("name", ALL_THEMES)
@pytest.mark.parametrize("tok_name", NEW_TOKENS)
@pytest.mark.parametrize("surf", SECONDARY_SURFACES)
def test_new_tokens_on_secondary_surfaces_meet_component_floor(name, tok_name, surf):
    """§7 #322 断言口径（规范第 170 行）：新增 token × 7 主题 × 所在表面
    （surface/raised/user_bg），组件红线 ≥3:1。"""
    tok = theme.TOKENS[name]
    r = contrast_ratio(tok[tok_name], tok[surf])
    assert r >= COMPONENT_REDLINE, f"{name}.{tok_name} on {surf} = {r:.2f} < {COMPONENT_REDLINE}"


@pytest.mark.parametrize("name", ALL_THEMES)
@pytest.mark.parametrize("tok_name", ("muted", "faint"))
def test_muted_faint_on_ground_meet_component_floor(name, tok_name):
    """§7：muted/faint（次级元数据，不承载唯一语义）≥3:1 即可。"""
    tok = theme.TOKENS[name]
    r = contrast_ratio(tok[tok_name], tok["ground"])
    assert r >= COMPONENT_REDLINE, f"{name}.{tok_name} on ground = {r:.2f} < {COMPONENT_REDLINE}"


# ---------------------------------------------------------------------------
# 3. GUI 7 主题工具行重着色（#320 只测 dark；此处跨全主题）
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app
    theme.apply_theme(app, "dark", 1.0)  # 复位全局主题态，防跨文件泄漏


@pytest.mark.parametrize("name", ALL_THEMES)
def test_tool_line_recolors_across_all_themes(qapp, name):
    """工具行语义分层（✓positive/名 tool/正文 text/失败 ✗negative）在全部 7 主题
    下都取到本主题 token 值（无模块级冻结、无跨主题串色）。"""
    theme.apply_theme(qapp, name)
    tok = theme.tokens(name)
    ok = ToolLineWidget("read_file", "path=/a.md", False, "body")
    html = ok._summary.text()
    assert tok["tool"] in html, f"{name}: 工具名未用本主题 tool token"
    assert tok["positive"] in html, f"{name}: 成功符号未用本主题 positive"
    assert tok["text"] in html, f"{name}: 正文未用本主题 text"
    err = ToolLineWidget("execute", "ls", True, "boom")
    err_html = err._summary.text()
    assert tok["negative"] in err_html, f"{name}: 失败行未用本主题 negative"
    assert tok["positive"] not in err_html, f"{name}: 失败行混入成功色"


# ---------------------------------------------------------------------------
# 4. TUI 状态语义：spinner 合法样式回归 + §4.1-1 全模块语法护栏
# ---------------------------------------------------------------------------
def test_spinner_line_uses_valid_rich_style():
    """#322 回归：[warning] 非合法 rich/Textual 样式名（两通道实测 ColorParseError，
    渲染期被静默丢弃 → spinner 恒无彩）；契约 warning 角色 = yellow（§4.2）。
    原「spinner_line 例外（Textual 通道）」前提在 rich 15.0.0 / Textual 8.2.8 不成立。"""
    line = tui_format.spinner_line(0)
    assert "[warning]" not in line
    assert "[yellow]" in line
    out = _render_ansi(line)
    assert "\x1b[33m" in out, f"spinner 未产生 yellow ANSI（仍被静默丢弃？）: {out!r}"


def test_tui_format_markup_only_411_components():
    """§4.1-1/2 全模块护栏：tui_format 各纯函数产出的 markup 只含标准命名色/属性
    （无 truecolor hex、无 warning/error 等 Textual 专名）——防 [warning] 型回归。"""
    samples = [
        tui_format.format_tool_call("read_file", "path=/a.md", output="body", indent=1),
        tui_format.format_tool_call("execute", "ls", error=True, detail=True),
        tui_format.tool_detail_block("read_file", "path=x", output="out"),
        tui_format.tool_detail_block("execute", "ls", error=True),
        tui_format.format_todos_panel(
            [
                {"content": "a", "status": "pending"},
                {"content": "b", "status": "in_progress"},
                {"content": "c", "status": "completed"},
                {"content": "d", "status": "failed"},
            ]
        ),
        tui_format.reasoning_block_markup("a\nb"),
        tui_format.system_message_markup("x", info=True),
        tui_format.system_message_markup("x"),
        tui_format.path_markup("/vault/n.md"),
        tui_format.user_message_markup("hi"),
        tui_format.ai_message_header_markup("plan"),
        tui_format.ai_message_header_markup("act"),
        tui_format.ai_typing_markup(),
        tui_format.spinner_line(0),
        tui_format.spinner_line(0, animations=False),
    ]
    tag_re = re.compile(r"(?<!\\)\[(/?)([a-z_][a-z0-9_ ]*)\]")
    for markup in samples:
        for match in tag_re.finditer(markup):
            style = match.group(2)
            _assert_style_grammar(style)
            Style.parse(style)  # rich 实测可解析（静默丢弃 = 无彩渲染，等同失效）


# ---------------------------------------------------------------------------
# 5. TUI 四态降级自足（§4.1-4/§6：无色终端语义不丢）
# ---------------------------------------------------------------------------
def test_tool_line_states_self_sufficient_without_color():
    """no_color 通道：✓/✗ 符号 + 工具名 + args 自足，无 ANSI 残留，成功/失败互斥。"""
    ok = _render_plain(tui_format.format_tool_call("read_file", "path=/a.md", output="body", indent=1))
    bad = _render_plain(tui_format.format_tool_call("execute", "ls", error=True))
    for out in (ok, bad):
        assert "\x1b[" not in out, f"no_color 通道残留 ANSI: {out!r}"
    assert "✓" in ok and "read_file" in ok and "path=/a.md" in ok and "body" in ok
    assert "✗" in bad and "execute" in bad and "ls" in bad
    assert "✓" not in bad, "失败行混入成功符号"


def test_todos_spinner_headers_self_sufficient_without_color():
    """todos 四态 ○◐●✗ / spinner ⋯ / 身份条 ▌你·JARVIS / [Plan] 徽章在 no_color
    通道全部以符号或文字自足（色盲/单色终端不丢语义）。"""
    todos = _render_plain(
        tui_format.format_todos_panel(
            [
                {"content": "a", "status": "pending"},
                {"content": "b", "status": "in_progress"},
                {"content": "c", "status": "completed"},
                {"content": "d", "status": "failed"},
            ]
        )
    )
    assert "\x1b[" not in todos
    for sym in ("○", "◐", "●", "✗"):
        assert sym in todos, f"todo 状态符号 {sym} 缺失"
    spin = _render_plain(tui_format.spinner_line(0, animations=False))
    assert "⋯" in spin and "思考中" in spin and "\x1b[" not in spin
    hdr = _render_plain(tui_format.ai_message_header_markup("plan"))
    assert "▌" in hdr and "JARVIS" in hdr and "[Plan]" in hdr and "\x1b[" not in hdr
    usr = _render_plain(tui_format.user_message_markup("hello"))
    assert "▌" in usr and "你" in usr and "hello" in usr and "\x1b[" not in usr


# ---------------------------------------------------------------------------
# 6. D1 程序化取证：user cyan vs tool bright_cyan
# ---------------------------------------------------------------------------
def test_d1_user_vs_tool_ansi_codes_distinct():
    """D1 取证（程序化部分）：user=cyan → ANSI-36、tool=bright_cyan → ANSI-96，
    type-1 标准色零降级差异；结构区分锚（▌你 vs ✓/✗ name(args)）在 no_color 通道
    仍成立。真机肉眼区分度为人工验收项（见验证报告遗留清单）。"""
    buf_cy, buf_bcy = io.StringIO(), io.StringIO()
    Console(file=buf_cy, width=10, no_color=False, force_terminal=True, color_system="standard").print(Text("X", style="cyan"))
    Console(file=buf_bcy, width=10, no_color=False, force_terminal=True, color_system="standard").print(Text("X", style="bright_cyan"))
    assert "\x1b[36m" in buf_cy.getvalue(), f"cyan 未映射 ANSI-36: {buf_cy.getvalue()!r}"
    assert "\x1b[96m" in buf_bcy.getvalue(), f"bright_cyan 未映射 ANSI-96: {buf_bcy.getvalue()!r}"
    assert buf_cy.getvalue() != buf_bcy.getvalue()
    # 结构区分锚：user 行有 ▌/你；工具行有 name(args) 形态
    usr = _render_plain(tui_format.user_message_markup("x"))
    assert "▌" in usr and "你" in usr
    tool_plain = _render_plain(tui_format.format_tool_call("read_file", "p"))
    assert "read_file(p)" in tool_plain
