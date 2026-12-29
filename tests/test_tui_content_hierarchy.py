"""#337 AI 回复 Markdown 内容视觉层级增强测试（#334 方向决策）。

用户真机反馈「仅能看出来标题级别的文本变色了」——本文件钉死非标题元素的
层级可感知契约（单元级 + compositor strips 级，#305 同款双层断言模式）：

1. 主题键契约：#337 改动键的解析后样式（bold/色相/dim）逐项断言；
2. h3–h6 字重梯度：h3 bold cyan → h4 cyan → h5 dim cyan → h6 dim
   （h1/h2/行内代码 chip 回归锁——#305 现状不动）；
3. 列表标记双通道：bullet「•」/number「1.」= bold cyan（字重+色相）；
4. 表格：表头 bold cyan、边框 cyan、**正文单元格零串染**（style None）；
5. 零 truecolor：全部 markdown.* 键 color/bgcolor 仅 STANDARD/EIGHT_BIT 命名色；
6. escape-first：markup 样文本字面渲染（主题层不触内容解析，#331 结论）；
7. no-color 降级：符号（•/1./▌）与正文自足（#322 降级模式）；
8. strips 级：新键颜色到达 render_strips（widget→compositor 链路）。

测试纪律：禁用 tmp_path/tempfile.mkdtemp（宿主 base temp 中毒史）；
NO_COLOR delenv 与 test_tui_markdown_theme.py 同源（Monochrome 行滤镜根因）。
"""
import pytest
from rich.color import ColorType
from rich.console import Console
from rich.markdown import Markdown

from src.tui_format import JARVIS_MARKDOWN_THEME

HEADING_MD = "# H1\n\n## H2\n\n### H3\n\n#### H4\n\n##### H5\n\n###### H6\n"
LIST_MD = "- 无序甲\n- 无序乙\n\n1. 有序甲\n2. 有序乙\n"
TABLE_MD = "| 列A | 列B |\n|----|----|\n| 甲 | 乙 |\n"
STRIPS_MD = "- 甲\n\n| 列A | 列B |\n|----|----|\n| 甲 | 乙 |\n"


def _render_segments(md_text: str, *, color_system: str | None = "truecolor"):
    """Console(theme=JARVIS_MARKDOWN_THEME) 渲染 → 非空文本 segment 列表。

    color_system=None 模拟 no-color 终端（#322 降级通道）。
    """
    console = Console(
        theme=JARVIS_MARKDOWN_THEME,
        force_terminal=color_system is not None,
        color_system=color_system,
        width=80,
    )
    return [
        seg
        for seg in console.render(Markdown(md_text))
        if seg.text and seg.text.strip()
    ]


def _find(segments, needle):
    for seg in segments:
        if needle in seg.text:
            return seg
    raise AssertionError(f"未找到含 {needle!r} 的 segment")


def _is_cyan(color) -> bool:
    """named cyan 或主题映射后的青族 triplet（G/B 高于 R，先例 #305 strips 测试）。"""
    if color is None:
        return False
    if color.name == "cyan":
        return True
    triplet = color.triplet
    return triplet is not None and triplet.green > triplet.red and triplet.blue > triplet.red


# ---------------------------------------------------------------------------
# 1. 主题键契约（解析后样式逐项）
# ---------------------------------------------------------------------------


def test_theme_key_contract_337():
    """#337 改动键：bullet/number=bold cyan、表头 bold cyan、边框 cyan、h4–h6 梯度。"""
    styles = JARVIS_MARKDOWN_THEME.styles
    bullet = styles["markdown.item.bullet"]
    assert bullet.bold is True and bullet.color.name == "cyan"
    number = styles["markdown.item.number"]
    assert number.bold is True and number.color.name == "cyan"
    header = styles["markdown.table.header"]
    assert header.bold is True and header.color.name == "cyan"
    border = styles["markdown.table.border"]
    assert border.color.name == "cyan"
    assert styles["markdown.h3"].bold is True
    assert styles["markdown.h4"].bold is not True
    assert styles["markdown.h5"].dim is True
    assert styles["markdown.h6"].dim is True and styles["markdown.h6"].color is None


def test_theme_key_contract_unchanged_keys():
    """#305 现状回归锁：h1/h2 品红族、行内代码黄 chip、链接青+下划线、引用 dim italic。"""
    styles = JARVIS_MARKDOWN_THEME.styles
    assert styles["markdown.h1"].color.name == "bright_magenta"
    assert styles["markdown.h1"].bold is True
    assert styles["markdown.h2"].color.name == "magenta"
    code = styles["markdown.code"]
    assert code.color.name == "bright_yellow" and code.bgcolor is not None
    link = styles["markdown.link_url"]
    assert link.color.name == "cyan" and link.underline is True
    quote = styles["markdown.block_quote"]
    assert quote.dim is True and quote.italic is True


# ---------------------------------------------------------------------------
# 2. 标题层级（渲染级）
# ---------------------------------------------------------------------------


def test_heading_gradient_h3_to_h6():
    """h3 bold cyan → h4 cyan → h5 dim cyan → h6 dim：字重/明度梯度逐级可辨。"""
    segs = _render_segments(HEADING_MD)
    h3 = _find(segs, "H3").style
    assert h3.bold is True and h3.color.name == "cyan"
    h4 = _find(segs, "H4").style
    assert h4.bold is not True and h4.color.name == "cyan"
    h5 = _find(segs, "H5").style
    assert h5.dim is True and h5.color.name == "cyan"
    h6 = _find(segs, "H6").style
    assert h6.dim is True and h6.color is None
    # 梯度严格递减：h3 bold > h4 常规 > h5 dim；四级样式两两不同
    assert len({str(h3), str(h4), str(h5), str(h6)}) == 4


def test_heading_h1_h2_render_unchanged():
    """h1/h2 品红族渲染回归（#305 现状——用户已确认可见，不动）。"""
    segs = _render_segments(HEADING_MD)
    h1 = _find(segs, "H1").style
    assert h1.bold is True and h1.color.name == "bright_magenta"
    h2 = _find(segs, "H2").style
    assert h2.bold is True and h2.color.name == "magenta"


# ---------------------------------------------------------------------------
# 3. 列表标记（渲染级）
# ---------------------------------------------------------------------------


def test_list_markers_bold_cyan():
    """bullet「•」与 number「1.」= bold cyan 双通道（#337 核心增强）。"""
    segs = _render_segments(LIST_MD)
    bullet = _find(segs, "•").style
    assert bullet is not None and bullet.bold is True
    assert bullet.color is not None and bullet.color.name == "cyan"
    number = _find(segs, "1").style
    assert number is not None and number.bold is True
    assert number.color is not None and number.color.name == "cyan"
    # 列表正文不受标记色串染（内容保持默认前景）
    body = _find(segs, "无序甲").style
    assert body is None or body.color is None


# ---------------------------------------------------------------------------
# 4. 表格（渲染级）
# ---------------------------------------------------------------------------


def test_table_header_border_and_body_purity():
    """表头 bold cyan、边框 cyan、正文单元格零串染（style None）。"""
    segs = _render_segments(TABLE_MD)
    header = _find(segs, "列A").style
    assert header.bold is True and header.color.name == "cyan"
    border = next(seg for seg in segs if "─" in seg.text).style
    assert border.color.name == "cyan"
    for cell in ("甲", "乙"):
        assert _find(segs, cell).style is None  # 底色/颜色不串染正文（底色待拍板项不实施）


# ---------------------------------------------------------------------------
# 5. 零 truecolor（AC：命名色 only，规范 §4.1-1）
# ---------------------------------------------------------------------------


def test_no_truecolor_in_markdown_keys():
    """全部 markdown.* 键（含继承的 rich 默认）color/bgcolor 仅 STANDARD/EIGHT_BIT。"""
    for name, style in JARVIS_MARKDOWN_THEME.styles.items():
        if not name.startswith("markdown."):
            continue
        for color in (style.color, style.bgcolor):
            if color is None:
                continue
            assert color.type in (ColorType.STANDARD, ColorType.EIGHT_BIT), (
                f"{name} 含非命名色: {color!r}"
            )


# ---------------------------------------------------------------------------
# 6. escape-first（AC：零 markup 注入）
# ---------------------------------------------------------------------------


def test_markup_like_text_renders_literal():
    """不可信 markup 样文本经 Markdown 渲染为字面文本（主题层不触内容解析）。"""
    segs = _render_segments("[red]x[/red] 与 [bold]y[/bold]")
    plain = "".join(seg.text for seg in segs)
    assert "[red]x[/red]" in plain
    assert "[bold]y[/bold]" in plain


# ---------------------------------------------------------------------------
# 7. no-color 降级（AC：符号/结构自足，#322 降级测试模式）
# ---------------------------------------------------------------------------


def test_no_color_degradation_symbols_self_sufficient():
    """color_system=None：结构符号（•/1./▌/表格线）与正文全部保留；
    降级只丢色不丢内容——no-color 渲染纯文本与彩色渲染逐字一致（#322 降级模式）。"""
    md = HEADING_MD + "\n" + LIST_MD + "\n" + TABLE_MD + "\n> 引用\n"
    segs = _render_segments(md, color_system=None)
    plain = "".join(seg.text for seg in segs)
    for needle in ("•", "1", "▌", "─", "H3", "无序甲", "列A", "甲", "引用"):
        assert needle in plain, f"no-color 降级丢失结构要素: {needle!r}"
    colored_plain = "".join(seg.text for seg in _render_segments(md))
    assert plain == colored_plain  # 内容守恒：色相是唯一差异通道


# ---------------------------------------------------------------------------
# 8. compositor strips 级（widget→compositor 链路，#305 同款先例）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_new_keys_reach_compositor_strips(monkeypatch):
    """最小 App + 同 console push → render_strips 的 bullet/表头 segment 带 bold cyan。"""
    monkeypatch.delenv("NO_COLOR", raising=False)
    from textual.app import App, ComposeResult
    from textual.widgets import RichLog

    class _MiniHierarchyApp(App):
        def __init__(self) -> None:
            super().__init__()
            self.console.push_theme(JARVIS_MARKDOWN_THEME)  # JarvisApp.on_mount 同款单点 push

        def compose(self) -> ComposeResult:
            yield RichLog(id="log", markup=True, min_width=1)

    app = _MiniHierarchyApp()
    async with app.run_test(size=(90, 24)) as pilot:
        log = app.query_one("#log", RichLog)
        log.write(Markdown(STRIPS_MD))
        await pilot.pause()
        strips = app.screen._compositor.render_strips(app.screen.size)
        segs = [
            seg
            for strip in strips
            if strip is not None
            for seg in strip._segments
            if seg.text and seg.text.strip()
        ]
        bullet = _find(segs, "•").style
        assert bullet is not None and bullet.bold is True
        assert _is_cyan(bullet.color)
        header = _find(segs, "列A").style
        assert header is not None and header.bold is True
        assert _is_cyan(header.color)
