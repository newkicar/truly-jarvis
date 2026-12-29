"""#337 证据：SVG 截图 element→颜色类映射（从 export_screenshot SVG 反查每个元素的 CSS fill）。

运行：`python .scratch/evidence-issue-337/map-elements.py`（capture.py 之后）。
输出：screenshots/element-color-map.md（before/after × flexoki/tokyo-night 逐元素对照）。
"""
from __future__ import annotations

import html
import pathlib
import re

HERE = pathlib.Path(__file__).resolve().parent
SHOTS = HERE / "screenshots"

# (元素说明, 定位 needle)；needle 为 ("exact", s) 时按 <text> 去空白全等匹配
ELEMENTS = [
    ("h1 季度总结报告", "季度总结报告"),
    ("h2 一、核心指标", "一、核心指标"),
    ("h3 1. 性能优化", "1. 性能优化"),
    ("h4 2. 稳定性建设", "2. 稳定性建设"),
    ("h5 下阶段计划", "下阶段计划"),
    ("bullet •", "•"),
    ("number 1.", ("exact", "1")),
    ("加粗 3 项", ("exact", "3 项")),
    ("行内代码 850ms", "850ms"),
    ("代码块 sync_once", "sync_once"),
    ("表头 事项", "事项"),
    ("表体 数据库组", "数据库组"),
    ("表格边框 ─", "─"),
    ("角色头 ▌（冻结参照）", ("exact", "▌")),
    ("引用 ▌", ("raw", "▌ ")),
    ("hr 分隔线", "----"),
]


def parse_svg(path: pathlib.Path):
    text = path.read_text(encoding="utf-8")
    css = re.search(r"<style[^>]*>(.*?)</style>", text, re.S)
    rules = {}
    if css:
        for sel, body in re.findall(r"([^{}]+)\{([^}]*)\}", css.group(1)):
            sel = sel.strip()
            fill = re.search(r"fill:\s*([^;}]+)", body)
            if fill and sel.startswith(".terminal"):
                extra = []
                if "font-weight: bold" in body:
                    extra.append("bold")
                if "font-style: italic" in body:
                    extra.append("italic")
                rules[sel.split()[-1].lstrip(".")] = (
                    fill.group(1).strip() + (" (" + "+".join(extra) + ")" if extra else "")
                )
    return text, rules


def find_class_for(text: str, rules: dict, needle) -> str | None:
    """找包含 needle 的 <text> 元素的 class → CSS 值（("exact", s)=去空白全等）。"""
    for m in re.finditer(r'<text[^>]*class="([^"]+)"[^>]*>(.*?)</text>', text, re.S):
        cls, inner = m.group(1), m.group(2)
        plain = html.unescape(re.sub(r"<[^>]+>", "", inner)).replace("\u00a0", " ")
        if isinstance(needle, tuple):
            kind, val = needle
            if kind == "exact":
                matched = plain.strip() == val
            else:  # raw：不去空白全等（区分「▌」角色头与「▌ 」引用条）
                matched = plain == val
        elif needle == "----":
            matched = plain.strip("-") == "" and len(plain.strip()) >= 3
        else:
            matched = needle in plain
        if matched:
            for c in cls.split():
                if c in rules:
                    return rules[c]
    return None


def main() -> None:
    lines = ["# #337 截图证据：element → 颜色映射（SVG 反查）", ""]
    for theme in ("flexoki", "tokyo-night"):
        rows = []
        for state in ("before", "after"):
            path = SHOTS / f"{state}-{theme}.svg"
            if not path.exists():
                continue
            text, rules = parse_svg(path)
            for label, needle in ELEMENTS:
                val = find_class_for(text, rules, needle)
                rows.append((theme, state, label, val or "（未定位）"))
        lines.append(f"## {theme}")
        lines.append("")
        lines.append("| 状态 | 元素 | SVG fill |")
        lines.append("|---|---|---|")
        for theme_, state, label, val in rows:
            lines.append(f"| {state} | {label} | `{val}` |")
        lines.append("")
    (SHOTS / "element-color-map.md").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
