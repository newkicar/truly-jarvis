"""#330 — 工具详情区 _detail_html 全内容段 HTML 转义回归（offscreen）。

安全相关：渲染注入面加固。修复前 args/output 直接拼进 Qt 富文本 markup——
含 `<`/`>`/`&`/引号时标签被吞或注入非预期样式（工具输出恰是最常含代码片段 /
HTML / diff 的位置）。修复后全部内容段（args 原值、output 正文、截断注）经
_esc + 函数内引号补全转义后再拼接；语义分级（err=negative / 正文=text /
标签=muted / 截断注=muted）与布局不变。

断言分两层：
- markup 层：特殊字符以转义形态出现（&lt; &gt; &amp; &quot; &#39;），
  原始注入面（<script / <img 等）不存在；
- 渲染层：QTextDocument.setHtml 后 toPlainText() 原样还原 payload
  （实体解码为字面文本、不再被解析为标签）——证明「渲染为纯文本、无样式注入」。

纪律：全部 offscreen（QT_QPA_PLATFORM=offscreen）；禁用 tmp_path / tempfile。
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QTextDocument  # noqa: E402

from src.gui import theme  # noqa: E402
from src.gui.pane import ToolLineWidget, _detail_html  # noqa: E402

_PAYLOAD = '<script>alert("x&y")</script>'


def _plain(html: str, parent=None) -> str:
    """Qt 富文本解析后的渲染纯文本（用户实际看到的内容）。

    parent 挂 qapp：doc 作为子对象在 QApplication 析构内销毁（Qt 库仍存活），
    避免无父 doc 沦为循环垃圾、在 GC 禁用的解释器退出期被 shiboken finalizer
    析构撞已知崩溃族（tests/conftest.py 定案）。"""
    doc = QTextDocument(parent)
    doc.setHtml(html)
    return doc.toPlainText()


# ---- markup 层：转义 -----------------------------------------------------------------
def test_detail_html_escapes_script_and_amp(qapp):
    """<script> / & / <img> payload：原始注入面不存在，转义形态存在；静态标签保留。"""
    theme.apply_theme(qapp, "dark")
    html = _detail_html(_PAYLOAD, "<img src=x onerror=alert(1)> & <b>bold</b>", False, 0)
    assert "<script" not in html
    assert "&lt;script&gt;" in html
    assert "<img" not in html
    assert "&amp;" in html
    assert "&lt;b&gt;bold&lt;/b&gt;" in html
    # 静态语义标签不受转义影响（#320 分级结构原样）
    assert "<b>args</b>" in html and "<b>output</b>" in html


def test_detail_html_escapes_quotes(qapp):
    """引号：_esc 只覆盖 &<>，引号由 _detail_html 内补全（纵深防御，见其 docstring）。"""
    theme.apply_theme(qapp, "dark")
    html = _detail_html("{'path': 'C:\\a & b'}", 'he said "hi" & \'bye\'', False, 0)
    assert "&#39;path&#39;" in html
    assert "&quot;hi&quot;" in html
    assert "&#39;bye&#39;" in html
    assert "&amp;" in html  # 引号补全不破坏 _esc 的 & 转义（顺序：先 & 后引号）


def test_detail_html_cjk_mixed(qapp):
    """CJK 混排：汉字原样保留（不过度转义），特殊字符照常转义，\n 仍转 <br>。"""
    theme.apply_theme(qapp, "dark")
    html = _detail_html("read_file(path=<path/to/file>)", "第一行: <ok>\n第二行: 中文 & 中文", False, 2)
    assert "中文" in html
    assert "&lt;path/to/file&gt;" in html
    assert "第一行: &lt;ok&gt;" in html
    assert "<br>" in html


def test_detail_html_truncation_note_escaped(qapp):
    """截断注：muted 分级不变（两标签+截断注=3），截断后正文仍全量转义。"""
    theme.apply_theme(qapp, "dark")
    tok = theme.current_tokens()
    payload = "<x>" * 5000  # 15000 字符 > _DETAIL_OUTPUT_CAP(8000) → 触发截断
    html = _detail_html("a", payload, False, 0)
    assert "截断" in html
    assert html.count(f"color:{tok['muted']}") == 3
    assert "<x>" not in html
    assert "&lt;x&gt;" in html


def test_detail_html_err_grading_and_escaping_coexist(qapp):
    """#330 只转义不改分级：err 态正文/标签均 negative、无 muted，转义照常生效。"""
    theme.apply_theme(qapp, "dark")
    tok = theme.current_tokens()
    html = _detail_html("<cmd>", "traceback <line 1>", True, 0)
    assert f"color:{tok['negative']}" in html
    assert f"color:{tok['muted']}" not in html
    assert "&lt;cmd&gt;" in html
    assert "traceback &lt;line 1&gt;" in html


# ---- 渲染层：用户看到纯文本，无样式注入 ------------------------------------------------
def test_detail_html_renders_payload_as_plain_text(qapp):
    """QTextDocument 渲染：payload 原样还原为文本（实体解码），不再被解析为标签。"""
    theme.apply_theme(qapp, "dark")
    html = _detail_html(_PAYLOAD, "<b>bold</b> & <i>italic</i>", False, 0)
    plain = _plain(html, qapp)
    assert _PAYLOAD in plain
    assert "<b>bold</b> & <i>italic</i>" in plain


def test_tool_line_widget_detail_escaped(qapp, qtbot):
    """ToolLineWidget 端到端：展开详情后 markup 与渲染纯文本双层安全。"""
    theme.apply_theme(qapp, "dark")
    w = ToolLineWidget("execute", _PAYLOAD, False, "<img src=x> & 'q'")
    qtbot.addWidget(w)
    w.toggle()  # 展开详情（_detail.render() 走 _detail_html 闭包）
    html = w._detail.text()
    assert "<script" not in html
    assert "&lt;script&gt;" in html
    assert _PAYLOAD in _plain(html, qapp)
    assert "&quot;x&amp;y&quot;" in html  # payload 内引号/& 的转义形态
