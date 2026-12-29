"""#305 TUI Markdown 语义配色主题测试——四类断言（issue 施工图第 3 节）。

1. 单元级：Console(theme=JARVIS_MARKDOWN_THEME) 渲染样本 → 语义键
   （h1/h2/link/block_quote/hr/kbd）segment 样式带预期色/属性；
2. 行内代码可见性（D2 验收钉死，单元层）：行内代码段与正文段样式可区分；
3. compositor strips 级：最小 App + 同 console push → render_strips 产出的
   segment 带主题色 + 行内代码与正文样式差（widget→compositor 链路断言先例：
   tests/test_tui.py::test_yolo_badge_compositor_strips）；
4. 复制缓冲不变量：主题 push 后 CopyableRichLog 纯文本缓冲与无主题 push
   逐字节一致（纯样式层改动：样式不污染文本、y 复制/拖选源 plain_text 不受影响）。

测试纪律：禁用 tmp_path/tempfile.mkdtemp；pilot 探针式断言沿用 test_tui.py 既有模式。
"""
import pytest
from rich.console import Console
from rich.markdown import Markdown

from src.tui_format import JARVIS_MARKDOWN_THEME, render_markdown
from src.tui_log import CopyableRichLog

SAMPLE = (
    "# 一级标题\n"
    "\n"
    "## 二级标题\n"
    "\n"
    "正文 `inline_code` 结束\n"
    "\n"
    "[链接文字](https://example.com)\n"
    "\n"
    "> 引用内容\n"
    "\n"
    "---\n"
    "\n"
    "<kbd>Enter</kbd>\n"
)


def _render_segments(markdown_text: str):
    """Console(theme=JARVIS_MARKDOWN_THEME) 渲染 → 非空文本 segment 列表（单元级，无 App）。"""
    console = Console(
        theme=JARVIS_MARKDOWN_THEME,
        force_terminal=True,
        color_system="truecolor",
        width=100,
    )
    return [
        seg
        for seg in console.render(Markdown(markdown_text))
        if seg.text and seg.text.strip()
    ]


def _find(segments, needle):
    for seg in segments:
        if needle in seg.text:
            return seg
    raise AssertionError(f"未找到含 {needle!r} 的 segment")


# ---------------------------------------------------------------------------
# 1. 单元级样式断言
# ---------------------------------------------------------------------------


def test_theme_semantic_keys_unit():
    """h1/h2 品红族、链接 cyan+下划线、引用 dim italic、hr dim、kbd green。"""
    segs = _render_segments(SAMPLE)
    h1 = _find(segs, "一级标题").style
    assert h1 is not None and h1.bold is True
    assert h1.color is not None and h1.color.name == "bright_magenta"
    h2 = _find(segs, "二级标题").style
    assert h2 is not None and h2.bold is True
    assert h2.color is not None and h2.color.name == "magenta"
    # rich 15 hyperlinks=True（默认）时链接标签实际生效键 = markdown.link_url（+ link meta）
    link = _find(segs, "链接文字").style
    assert link is not None and link.underline is True
    assert link.color is not None and link.color.name == "cyan"
    quote = _find(segs, "引用内容").style
    assert quote is not None and quote.italic is True and quote.dim is True
    hr = next(
        seg
        for seg in segs
        if seg.text.strip("-") == "" and len(seg.text.strip()) >= 3
    ).style
    assert hr is not None and hr.dim is True
    kbd = _find(segs, "Enter").style
    assert kbd is not None and kbd.bold is True
    assert kbd.color is not None and kbd.color.name == "green"


# ---------------------------------------------------------------------------
# 2. 行内代码可见性（D2 验收钉死——单元层）
# ---------------------------------------------------------------------------


def test_inline_code_visible_difference_unit():
    """行内代码段与正文段样式可区分（D2 候选 a：markdown.code 主题键覆盖）。"""
    segs = _render_segments("正文 `inline_code` 结束")
    body = _find(segs, "正文").style
    code = _find(segs, "inline_code").style
    assert code is not None
    assert code != body
    assert code.bold is True
    assert code.color is not None and code.color.name == "bright_yellow"
    assert code.bgcolor is not None  # grey15 底色 chip（颜色或底色可见差）


# ---------------------------------------------------------------------------
# 3. compositor strips 级（widget→compositor 链路 + 颜色到达 strips）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_theme_reaches_compositor_strips(monkeypatch):
    """最小 App + 同 console push → render_strips segment 带主题色（#305 D1 验收）。

    NO_COLOR=1 会让 Textual App 安装 Monochrome 行滤镜（headless 脱色根因，
    textual/app.py App.__init__ 读 os.environ 实证，tui-ux14 注释同源）；
    delenv 还原颜色链后断言色相。"""
    monkeypatch.delenv("NO_COLOR", raising=False)
    from textual.app import App, ComposeResult
    from textual.widgets import RichLog

    class _MiniMarkdownApp(App):
        def __init__(self) -> None:
            super().__init__()
            # 与 JarvisApp.on_mount 同款单点 push（#305 D1-2：无 per-write push/pop）
            self.console.push_theme(JARVIS_MARKDOWN_THEME)

        def compose(self) -> ComposeResult:
            yield RichLog(id="log", markup=True, min_width=1)

    app = _MiniMarkdownApp()
    async with app.run_test(size=(80, 12)) as pilot:
        log = app.query_one("#log", RichLog)
        log.write(render_markdown("# 语义标题\n\n正文 `code` 文本"))
        await pilot.pause()
        strips = app.screen._compositor.render_strips(app.screen.size)
        segs = [
            seg
            for strip in strips
            if strip is not None
            for seg in strip._segments  # yolo badge strips 先例同款访问面
            if seg.text and seg.text.strip()
        ]
        heading = _find(segs, "语义标题")
        body = _find(segs, "正文")
        code = _find(segs, "code")
        # h1 品红族：ANSIToTruecolor 把标准色映射为终端主题真彩 triplet（品红 triplet）
        h_style = heading.style
        assert h_style is not None and h_style.color is not None
        h_color = h_style.color
        triplet = h_color.triplet
        if triplet is not None:
            assert triplet.red > triplet.green and triplet.blue > triplet.green
        else:
            assert h_color.name in {"bright_magenta", "magenta"}
        # 行内代码 vs 正文：可见样式差（颜色+底色），D2 strips 级钉死
        assert code.style is not None and body.style is not None
        assert code.style != body.style
        assert code.style.bold is True
        assert code.style.bgcolor is not None


# ---------------------------------------------------------------------------
# 4. 复制缓冲不变量（纯文本 == 源文本渲染结果；主题零影响）
# ---------------------------------------------------------------------------


async def _copy_buffer_plain(*, push_theme: bool, markdown_text: str) -> str:
    """最小 App + CopyableRichLog 写 markdown → plain_text()（y 复制/拖选源）。"""
    from textual.app import App, ComposeResult

    class _MiniCopyApp(App):
        def __init__(self) -> None:
            super().__init__()
            if push_theme:
                self.console.push_theme(JARVIS_MARKDOWN_THEME)

        def compose(self) -> ComposeResult:
            yield CopyableRichLog(id="log", markup=True, min_width=1, wrap=True)

    app = _MiniCopyApp()
    async with app.run_test(size=(80, 12)) as pilot:
        log = app.query_one("#log", CopyableRichLog)
        await pilot.pause()  # on_show 落定 → 预布局 FIFO drain（tui-ux20 链路）
        log.write(render_markdown(markdown_text))
        await pilot.pause()
        return log.plain_text()


@pytest.mark.asyncio
async def test_copy_plain_buffer_invariant():
    """主题 push 后纯文本缓冲与无主题 push 逐字节一致 + 无 ANSI 逃逸 + 可见文本保留。"""
    md = "# 标题\n\n正文 `code` 结束\n\n> 引用\n"
    with_theme = await _copy_buffer_plain(push_theme=True, markdown_text=md)
    without_theme = await _copy_buffer_plain(push_theme=False, markdown_text=md)
    assert with_theme == without_theme  # 纯样式层：主题对复制缓冲零影响
    assert "\x1b" not in with_theme  # 样式不污染文本（无 ANSI 逃逸）
    for needle in ("标题", "code", "引用"):
        assert needle in with_theme
