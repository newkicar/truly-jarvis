"""#337 截图证据包捕获脚本（offscreen，Textual pilot + export_screenshot SVG）。

before = origin/main 基线 JARVIS_MARKDOWN_THEME（git show 提取，importlib 加载）
after  = 当前分支 src.tui_format.JARVIS_MARKDOWN_THEME（live import）
主题   = flexoki（用户当前）+ tokyo-night，各 before/after 一张 SVG。

另存 segment 样式转储（单元级 truecolor Console）供逐元素比对。
运行：worktree 根目录 `python .scratch/evidence-issue-337/capture.py`
"""
from __future__ import annotations

import importlib.util
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ.pop("NO_COLOR", None)  # Monochrome 行滤镜根因（#305 测试先例）

HERE = pathlib.Path(__file__).resolve().parent
SHOTS = HERE / "screenshots"
SHOTS.mkdir(parents=True, exist_ok=True)
(HERE / "baseline").mkdir(parents=True, exist_ok=True)

SAMPLE = """# 季度总结报告

## 一、核心指标

### 1. 性能优化

本月完成 **3 项** 关键优化，平均响应时间下降 *40%*：

- 数据库索引重建，查询耗时从 `850ms` 降至 `120ms`
- 缓存命中率提升至 **92%**
- 前端资源包体积减少 `1.2MB`

#### 2. 稳定性建设

1. 修复线上缺陷 **7 个**
2. 新增监控告警 `15` 条
3. 完成灾备演练

幂等重试示例：

```python
for attempt in range(3):
    if sync_once(timeout=30):
        break
```

##### 下阶段计划

| 事项 | 负责人 | 期限 |
|------|--------|------|
| 索引自动巡检 | 数据库组 | 1月底 |
| 告警降噪 | SRE | 2月中 |

> 详细数据见 BI 看板，口径以财务对账后为准。

---

以上即本期全部进展，`有问题随时反馈`。
"""


def load_baseline_theme():
    """git show origin/main:src/tui_format.py → importlib 加载 → 基线主题对象。"""
    proc = subprocess.run(
        ["git", "show", "origin/main:src/tui_format.py"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=ROOT,
        check=True,
    )
    path = HERE / "baseline" / "tui_format_baseline.py"
    path.write_text(proc.stdout, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("tui_format_baseline", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.JARVIS_MARKDOWN_THEME


def dump_segments(theme, label: str) -> None:
    """单元级 truecolor 渲染 → segment 样式转储（逐元素比对证据）。"""
    from rich.console import Console
    from rich.markdown import Markdown

    console = Console(theme=theme, force_terminal=True, color_system="truecolor", width=90)
    lines = [f"# {label} — segment 样式转储（Console(theme=..., truecolor, w=90)）", ""]
    for seg in console.render(Markdown(SAMPLE)):
        if seg.text and seg.text.strip():
            lines.append(f"{seg.text[:36]!r:42} -> {seg.style!r}")
    (HERE / f"segments-{label}.txt").write_text("\n".join(lines), encoding="utf-8")


async def capture(theme, textual_theme: str, label: str) -> None:
    """最小 App（CopyableRichLog + 单点 push 主题，JarvisApp 同构）→ SVG 截图。"""
    from textual.app import App, ComposeResult

    from src.tui_format import ai_message_header_markup
    from src.tui_log import CopyableRichLog
    from src.tui_format import render_markdown

    class _EvidenceApp(App):
        def __init__(self) -> None:
            super().__init__()
            self.console.push_theme(theme)  # JarvisApp.on_mount 同款单点 push
            self.theme = textual_theme

        def compose(self) -> ComposeResult:
            yield CopyableRichLog(id="log", markup=True, min_width=1, wrap=True)

    app = _EvidenceApp()
    async with app.run_test(size=(100, 52)) as pilot:
        log = app.query_one("#log", CopyableRichLog)
        await pilot.pause()  # on_show 落定（预布局 FIFO，tui-ux20 链路）
        log.write(ai_message_header_markup())  # 角色头（冻结色，上下文参照）
        log.write(render_markdown(SAMPLE))
        await pilot.pause()
        await pilot.pause()
        svg = app.export_screenshot(title=f"issue-337 {label} ({textual_theme})")
        out = SHOTS / f"{label}-{textual_theme}.svg"
        out.write_text(svg, encoding="utf-8")
        print(f"[capture] {out.relative_to(ROOT)} ({len(svg)} bytes)")


async def main() -> None:
    from src.tui_format import JARVIS_MARKDOWN_THEME

    before = load_baseline_theme()
    dump_segments(before, "before")
    dump_segments(JARVIS_MARKDOWN_THEME, "after")
    for textual_theme in ("flexoki", "tokyo-night"):
        await capture(before, textual_theme, "before")
        await capture(JARVIS_MARKDOWN_THEME, textual_theme, "after")


if __name__ == "__main__":
    import asyncio

    asyncio.run(main())
