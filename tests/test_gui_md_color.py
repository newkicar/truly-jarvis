"""#304 — GUI Markdown 语义配色（md_to_qt_html 注入主题 token 色）offscreen 测试。

D1 配色映射（全部经 theme.current_tokens()，零新增 hex）：
- h1–h3 accent / h4–h6 muted（Qt 已带 bold+字号，只加色）
- 链接 Qt 硬编码 #0000ff → accent
- 行内代码 + 代码块 deep 底（代码块 Consolas 串，死正则修复后复活）
- 表格 <td> raised 底（Qt 不输出 <th>，整表可辨识）

D3 主题切换重渲染：ChatPane.rerender_markdown 换色生效 + 停车审批卡存活
（不复用 rebuild_from_records——重建会销毁停车卡）。

D2 死正则回归：Qt 6.x 实际输出 <pre style="...">（带属性），旧正则字面 <pre> 永不命中
→ 代码块底色承诺早已失效。首条断言在修复前必红（issue 背景 §3 实证，先红后绿钉死）。

纪律：全部 offscreen（QT_QPA_PLATFORM=offscreen）；禁用 tmp_path / tempfile。
"""
import html as html_lib
import os
import re
import types

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtGui import QTextDocument  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from src.gui import md_render, theme  # noqa: E402

MIXED_MD = (
    "# Title\n\n"
    "some `code` and [link](http://x.io) text\n\n"
    "```sh\nls -la\n```\n\n"
    "| k | v |\n| - | - |\n| a | b |\n"
)


@pytest.fixture()
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app
    # 复位全局主题态（_applied 模块级；不泄漏进其他 GUI 测试文件）
    theme.apply_theme(app, "dark")


def _tohtml_raw(md: str) -> str:
    """复刻注入前形态（与 md_to_qt_html 内部同源：setMarkdown → toHtml）。"""
    doc = QTextDocument()
    doc.setMarkdown(md)
    return doc.toHtml()


_TAG_STRIP_RE = re.compile(r"<[^>]*>")


def _plain_body(html: str) -> str:
    """body 纯文本：去 <br> 与全部标签、实体还原（文本守恒断言辅助）。"""
    m = re.search(r"<body[^>]*>(.*)</body>", html, re.S)
    body = m.group(1) if m else html
    body = body.replace("<br>", "")
    return html_lib.unescape(_TAG_STRIP_RE.sub("", body))


# ---- D2 死正则回归（先红后绿钉死）-------------------------------------------------
def test_code_block_dead_regex_regression(qapp):
    """围栏代码样本 → 输出含 Consolas 且含 background-color（当前 HEAD 必红：
    Qt 输出 <pre style="..."> 带属性，旧正则字面 <pre> 永不命中）。"""
    theme.apply_theme(qapp, "dark")
    html = md_render.md_to_qt_html("```python\nprint('hi')\n```\n")
    assert "Consolas" in html
    assert "background-color" in html


# ---- 1. 标题分级色（h1–h3 accent / h4–h6 muted；正文 bold 不串染）----------------
HEADINGS_MD = "\n\n".join(f"{'#' * i} H{i}" for i in range(1, 7)) + "\n\n**bold text**\n"


def test_heading_level_colors(qapp):
    theme.apply_theme(qapp, "dark")
    tok = theme.current_tokens()
    html = md_render.md_to_qt_html(HEADINGS_MD)
    styles = {
        int(m.group(1)): m.group(2)
        for m in re.finditer(r"<h([1-6])[^>]*><span style=\"([^\"]*)\"", html)
    }
    assert sorted(styles) == [1, 2, 3, 4, 5, 6]
    for lv in (1, 2, 3):
        assert tok["accent"] in styles[lv], f"h{lv} 未注入 accent"
    for lv in (4, 5, 6):
        assert tok["muted"] in styles[lv], f"h{lv} 未注入 muted"
    # 正文 bold span 不含注入色（注入锚在 h 标签，<p> 内 bold 不受影响）
    m = re.search(r"<span style=\"([^\"]*font-weight:700[^\"]*)\">bold text</span>", html)
    assert m is not None, "正文 bold span 形态变化（Qt 输出版本差异）"
    assert "color:" not in m.group(1)


# ---- 2. 链接（#0000ff → accent）---------------------------------------------------
def test_link_accent_replaces_qt_blue(qapp):
    theme.apply_theme(qapp, "dark")
    tok = theme.current_tokens()
    html = md_render.md_to_qt_html("see [jarvis](https://example.com/path) ok\n")
    assert "#0000ff" not in html.lower()
    assert f"color: {tok['accent']}" in html
    assert "<a href=" in html  # 锚点本体保留（下划线走 Qt anchor 默认）


# ---- 3. 行内代码 + 代码块互不串染 --------------------------------------------------
def test_inline_code_background(qapp):
    theme.apply_theme(qapp, "dark")
    tok = theme.current_tokens()
    html = md_render.md_to_qt_html("run `git status` now\n")
    assert f"background-color: {tok['deep']}" in html
    assert "git status" in html


def test_code_block_and_inline_no_cross_contamination(qapp):
    theme.apply_theme(qapp, "dark")
    tok = theme.current_tokens()
    html = md_render.md_to_qt_html(MIXED_MD)  # 同时含行内 `code` 与 ```sh 块
    # 代码块输出不含裸 'monospace' Qt span 残留（内层已剥、替换为 Consolas span）；
    # 行内代码 span 保留 monospace 字体但已追加 deep 底（未被代码块步骤误消费，
    # 也未被二次注入——Consolas 串与 'monospace' 精确形态不同）
    assert md_render._QT_MONO_SPAN not in html
    assert "Consolas" in html
    assert (
        f"<span style=\" font-family:'monospace'; background-color: {tok['deep']};\">"
        in html
    )
    assert f"background-color: {tok['deep']}" in html


# ---- 4. 表格单元格（raised 底；带属性变体不重复注入）--------------------------------
def test_table_cells_raised_background(qapp):
    theme.apply_theme(qapp, "dark")
    tok = theme.current_tokens()
    html = md_render.md_to_qt_html("| k | v |\n| - | - |\n| a | b |\n")
    tds = re.findall(r"<td\b[^>]*>", html)
    assert len(tds) == 4  # Qt 输出裸 <td>（无 <th>），整表注入
    assert all(f"background-color: {tok['raised']}" in t for t in tds)


def test_table_cells_attr_variant_no_double_inject(qapp):
    theme.apply_theme(qapp, "dark")
    raised = theme.current_tokens()["raised"]
    src = '<td style="border:1px;">x</td>'
    once = md_render._style_table_cells(src, raised)
    assert once.count("background-color") == 1
    assert f'style="border:1px; background-color: {raised};"' in once  # 合并进已有 style
    twice = md_render._style_table_cells(once, raised)
    assert twice == once  # 幂等：已注入跳过，不重复


# ---- 5. 主题跟随（monkeypatch 换 token → 重调取新色）--------------------------------
def test_theme_switch_follows_new_tokens(qapp, monkeypatch):
    theme.apply_theme(qapp, "dark")
    dark = theme.current_tokens()
    md = "# T\n\n[x](http://y.io)\n\n`c`\n"
    html_dark = md_render.md_to_qt_html(md)
    assert dark["accent"] in html_dark
    monkeypatch.setattr(theme, "_applied", "light")
    light = theme.current_tokens()
    assert light != dark
    html_light = md_render.md_to_qt_html(md)
    assert light["accent"] in html_light
    assert dark["accent"] not in html_light  # 旧色板消失
    assert f"background-color: {light['deep']}" in html_light


# ---- 6. 文本守恒（注入纯样式：前后纯文本一致 + 源 markdown 关键内容可见）-----------
def test_text_conservation(qapp):
    theme.apply_theme(qapp, "dark")
    md = (
        "# Title\n\n"
        "some `code` and [link](http://x.io) text\n\n"
        "```sh\nls -la\nif a < b && c:\n```\n\n"
        "| k | v |\n| - | - |\n| a | b |\n"
    )
    raw = _tohtml_raw(md)
    final = md_render.md_to_qt_html(md)
    # 注入前后纯文本完全一致（注入只改样式属性，不增删任何文本）
    assert _plain_body(raw) == _plain_body(final)
    # 抽样：源 markdown 去标记的关键内容在终稿纯文本可见（防 regex 切肉）
    plain = _plain_body(final)
    for frag in ("Title", "code", "link", "ls -la", "if a < b && c:", "k", "v", "a", "b"):
        assert frag in plain, f"文本丢失: {frag!r}"


# ---- D3 主题切换重渲染（ChatPane.rerender_markdown）--------------------------------
def test_rerender_markdown_follows_theme(qapp, qtbot, monkeypatch):
    """换 token → rerender_markdown → AI 气泡即时取新色板（不换 source/不重建）。"""
    from src.gui import pane

    theme.apply_theme(qapp, "dark")
    p = pane.ChatPane("t-md304")
    qtbot.addWidget(p)
    p.append_fallback("# Heading\n\nbody `code`\n")
    lab = next(
        x for x in p.findChildren(pane.ReflowLabel) if x.objectName() == "bub-ai"
    )
    dark = theme.current_tokens()
    assert dark["accent"] in lab.text()
    monkeypatch.setattr(theme, "_applied", "light")
    light = theme.current_tokens()
    assert light != dark
    p.rerender_markdown()
    assert light["accent"] in lab.text()
    assert dark["accent"] not in lab.text()


def test_rerender_markdown_keeps_approval_card(qapp, qtbot, monkeypatch):
    """停车审批卡存活钉（对照 D3-3）：rerender 不走 rebuild_from_records——
    _clear_content 会销毁卡片（setParent(None)+deleteLater），轻量重渲必须零副作用。"""
    from src.gui import cards, pane

    theme.apply_theme(qapp, "dark")
    p = pane.ChatPane("t-card304")
    qtbot.addWidget(p)
    p.append_fallback("# H\n")
    inv = types.SimpleNamespace(name="execute", path=r"C:\x", args={"command": "git status"})
    card = cards.ApprovalCard(inv, "prev", lambda r: None, lambda: None)
    qtbot.addWidget(card)
    p.append_card(card)
    monkeypatch.setattr(theme, "_applied", "light")
    p.rerender_markdown()
    # 卡片存活：未脱离父部件、仍在布局中
    assert card.parent() is not None
    assert p._vbox.indexOf(card) >= 0
    # AI 气泡仍完成换色重渲
    lab = next(
        x for x in p.findChildren(pane.ReflowLabel) if x.objectName() == "bub-ai"
    )
    assert theme.current_tokens()["accent"] in lab.text()