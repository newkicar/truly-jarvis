"""Markdown → Qt 富文本渲染（QLabel 文本框用）。

- md_to_qt_html：QTextDocument.setMarkdown 转 HTML，code 块套等宽+底色 span，
  语义色注入（#304：标题/链接/行内代码/代码块/表格单元格，色值全取当前主题
  token，7 主题自动跟随；纯字符串操作，不构造 Qt 重对象），
  长 token 强制断行（横向不溢出对话框区域）。
- soft_break：纯文本长段强制断行（保留既有换行；超限段每 every 字符硬切）。
- soft_break_html：HTML 富文本纯文本段强制插入 <br>（标签原样透传）。
- wrap_every：控件像素宽 → 动态断行字数（gui-ux21 宽度自适应，QFontMetrics 采样）。
- mono_font：工具/参数等宽字体。
（思考块 / 工具详情由 pane.ThinkingBox / pane.ToolLineWidget 直接构造，见 pane.py）
"""
from __future__ import annotations

import re

from PySide6.QtGui import QFont, QTextDocument

from src.gui import theme

__all__ = ["md_to_qt_html", "mono_font", "soft_break", "soft_break_html", "wrap_every"]


def soft_break(text: str, every: int = 60) -> str:
    """长无空格 token 每 every 字符强制断行。

    既有换行原样保留；超限段每 every 字符硬切。PySide6 6.12 的 QLabel 未暴露
    WordWrapMode.BreakWord：不换行长 token 会把 minimumSizeHint 顶到数千 px，
    显式断行后 wordWrap 生效、最小宽塌缩（2026-10-28 报障「审批栏太宽」同源）。
    """
    out: list[str] = []
    for seg in str(text).split("\n"):
        while len(seg) > every:
            out.append(seg[:every])
            seg = seg[every:]
        out.append(seg)
    return "\n".join(out)


def soft_break_html(html: str, every: int = 80) -> str:
    """HTML 富文本里的纯文本段强制插入 <br>（标签原样透传，绝不断入标签内）。"""
    parts = re.split(r"(<[^>]*>)", html or "")
    out: list[str] = []
    for i, part in enumerate(parts):
        if i % 2 == 1:  # 奇数段 = 标签，原样
            out.append(part)
            continue
        while len(part) > every:
            out.append(part[:every])
            out.append("<br>")
            part = part[every:]
        out.append(part)
    return "".join(out)


def wrap_every(font, width_px: int, min_chars: int = 8, cap: int = 160) -> int:
    """控件像素宽 → 动态断行字数（gui-ux21 宽度自适应换行）。

    QFontMetrics.horizontalAdvance 对混合样本串（ASCII/空格/中文）取平均字宽，
    像素宽换算成字数并 clamp 到 [min_chars, cap]。width_px <= 0（offscreen /
    未布局）返回 cap：调用方沿用传统固定初值（48/80），首次真实 resize 才自校正。
    （对标 TUI tui-ux20 内容区宽自适应；GUI 侧此前按固定 48/80 字硬切，
    窄窗大量浪费 / 宽窗提前折行，视觉不自然。）
    """
    from PySide6.QtGui import QFontMetrics

    if width_px <= 0:
        return cap
    fm = QFontMetrics(font)
    sample = "am x中"
    total = sum(fm.horizontalAdvance(c) for c in sample)
    avg = total / len(sample)
    if avg <= 0:
        return cap
    return max(min_chars, min(cap, int(width_px / avg)))


def _code_span() -> str:
    """code 块底色 span（随当前主题 token 取色，暗深底亮字 / 明浅底深字）。"""
    tok = theme.current_tokens()
    return (
        "<span style=\"font-family: Consolas, 'Courier New', monospace; "
        f"background-color: {tok['deep']}; color: {tok['text']};\">"
    )


# ---- #304 语义色注入（纯字符串操作；色值全部经 theme.current_tokens()，零新增 hex）----
# Qt 行内代码 / 代码块内层 monospace span 的精确形态（issue #304 背景 §4 探针实证）
_QT_MONO_SPAN = "<span style=\" font-family:'monospace';\">"
# Qt 硬编码链接色：toHtml 输出中仅来自链接 span（探针实证），只作为被替换目标出现
_LINK_BLUE_RE = re.compile(r"color:\s*#0000ff")
# <pre[^>]*> 兼容 style 属性（修死正则：Qt 6.x 实际输出 <pre style="...">）；
# 内层 span 可选消费——取纯文本前仍须剥残留标签，防 soft_break 按字切切进标签
_PRE_RE = re.compile(r"<pre[^>]*>(?:<span[^>]*>)?(.*?)(?:</span>)?</pre>", re.S)
# 锚在 h 标签（h 标签后紧跟 span）上，正文 bold span（<p> 内）不受影响（硬约束 #3）
_HEADING_RE = re.compile(r"(<h[1-6][^>]*><span style=\")([^\"]*)(\")")
_TD_RE = re.compile(r"<td\b([^>]*)>")
_TAG_RE = re.compile(r"<[^>]*>")


def _style_code_blocks(html: str, every: int) -> str:
    """代码块：修死正则（<pre> 带 style 属性）+ 复活底色 span（_code_span）。

    必须先剥掉 Qt 内层 monospace span 再取纯文本，否则 soft_break 按字切会切进
    标签内（死正则复活时的连带问题）。输出 span 用 Consolas 字体串（与 Qt 的
    'monospace' 串不同），防行内代码步骤二次注入。"""

    def _sub(m: re.Match[str]) -> str:
        text = _TAG_RE.sub("", m.group(1))  # 剥残留标签取纯文本（实体 &lt; 等原样保留）
        # 逐源码行 every 字断行 + 既有换行 → <br>；Qt 富文本只认 <br> 不认裸 \n
        wrapped = [
            soft_break(line, every).replace("\n", "<br>") for line in text.split("\n")
        ]
        body = "<br>".join(wrapped)
        return _code_span() + body + "</span>"

    return _PRE_RE.sub(_sub, html)


def _style_inline_code(html: str, deep: str) -> str:
    """行内代码：Qt monospace span 追加 background-color（与代码块同底色语言）。

    此步在代码块步骤之后（pre 内容已被消费替换为 Consolas span），精确前缀匹配
    不会误伤。"""
    replacement = (
        "<span style=\" font-family:'monospace'; "
        f"background-color: {deep};\">"
    )
    return html.replace(_QT_MONO_SPAN, replacement)


def _style_headings(html: str, strong: str, weak: str) -> str:
    """标题 h1–h6：内层 span 注入 color（h1–h3 strong / h4–h6 weak；Qt 已带
    bold+字号，只加色）。锚在 h 标签上，正文 bold span 不受影响。"""

    def _sub(m: re.Match[str]) -> str:
        level = int(m.group(0)[2])  # group(0) 以 '<hN' 起（正则保证 h[1-6]），取级数
        color = strong if level <= 3 else weak
        return f"{m.group(1)}{m.group(2)} color: {color};{m.group(3)}"

    return _HEADING_RE.sub(_sub, html)


def _style_links(html: str, accent: str) -> str:
    """链接：Qt 硬编码 #0000ff → 主题 accent（暗色主题不再刺眼；下划线保留
    Qt anchor 默认）。"""
    return _LINK_BLUE_RE.sub(f"color: {accent}", html)


def _style_table_cells(html: str, raised: str) -> str:
    """表格单元格：<td> 注入 background-color（Qt 不输出 <th>，整表可辨识）。

    已有 style 属性则合并进属性值，无则新增；已含 background-color 跳过
    （不重复注入）。"""

    def _sub(m: re.Match[str]) -> str:
        attrs = m.group(1)
        if "background-color" in attrs:
            return m.group(0)
        style_m = re.search(r"style=\"([^\"]*)\"", attrs)
        if style_m is not None:
            merged = f"{style_m.group(1)} background-color: {raised};"
            attrs = f"{attrs[: style_m.start()]}style=\"{merged}\"{attrs[style_m.end():]}"
        else:
            attrs = f'{attrs} style="background-color: {raised};"'
        return f"<td{attrs}>"

    return _TD_RE.sub(_sub, html)


def md_to_qt_html(md: str, every: int = 80) -> str:
    """Markdown → Qt 富文本。gui-ux21：断行字数参数化（pre 块与整体统一收敛 every），
    调用方按控件实测宽度算出 every 传入（wrap_every），未布局沿用 80 初值。

    #304：语义色注入按 D1 固定装配序：代码块 → 行内代码 → 标题 → 链接 → 表格；
    色值在调用时经 theme.current_tokens() 读取（主题切换 + pane.rerender_markdown
    重渲自动跟随新色板）。soft_break_html 恒为最后一步（标签原样透传，绝不切入
    注入属性）。toHtml 后先剥 <head>/<style> 只留 body 内容再进注入管线（见下方
    注释）。全部纯字符串操作，不构造 QTextDocument 等重对象（流式合批预算）。"""
    doc = QTextDocument()
    doc.setMarkdown(md or "")
    html = doc.toHtml()

    # toHtml() 返回完整 HTML 文档（含 <head>/<style> 里的 Qt 默认 CSS）。
    # soft_break_html 按 (<[^>]*>) 切段处理，会把 <style> 内的 CSS 当普通文本
    # 插入 <br>（实测：li.unchecked::marker 被切成 li.unchec<br>ked::marker），
    # CSS 被破坏后 QLabel(RichText) 解析异常——真机 Windows 拖选复制时
    # text/plain 开头吐出一个换行（offscreen 简化剪贴板不复现）。
    # 只保留 <body> 内容：CSS 不被触碰，复制产物干净；#304 的语义色注入同样
    # 受益——_LINK_BLUE_RE 等按 CSS 值匹配的正则只作用于 body，不被默认 CSS 干扰。
    body_m = re.search(r"<body[^>]*>(.*)</body>", html, re.S)
    if body_m:
        html = body_m.group(1)

    tok = theme.current_tokens()
    html = _style_code_blocks(html, every)
    html = _style_inline_code(html, tok["deep"])
    html = _style_headings(html, tok["accent"], tok["muted"])
    html = _style_links(html, tok["accent"])
    html = _style_table_cells(html, tok["raised"])
    # 长 token（URL/哈希/单行代码）横向不溢出：纯文本段 every 字强制 <br>
    return soft_break_html(html, every)


def mono_font() -> QFont:
    f = QFont("Consolas")
    f.setStyleHint(QFont.StyleHint.Monospace)
    # #265：随当前字体缩放系数（setPointSizeF 保小数系数精度；scale=1.0 时 10pt 与现状一致）
    f.setPointSizeF(10 * theme.current_scale())
    return f