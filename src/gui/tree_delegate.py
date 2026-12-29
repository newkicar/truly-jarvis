# -*- coding: utf-8 -*-
"""#332 项目树 ●/✗ 任务完成标记语义染色 delegate。

评估结论（issue #332）：**可行**，采用 QStyledItemDelegate 覆盖式着色。

三案对比（先例检索见 PR / issue 评论）：
  ① ForegroundRole / setForeground —— 否：只染整行（非仅 mark），且本仓库 QSS
     `QTreeWidget#session-list::item { color: $text; }` 优先级压过 data role（Qt forum #63715）。
  ② QTextDocument 富文本 delegate —— 否：与选中态渲染不兼容（Qt 团队 andre：
     deep rendering，"not feasible to work nicely with styled selection"，Qt forum #12408）。
  ③ QStyledItemDelegate 覆盖式 —— **取**：base paint 全保留（QSS 背景 / 选中态 /
     展开柄 / 文本省略不变），之后仅在 mark 字形位置以语义色重绘该字形
     （分段绘制范式先例：SO #55923137，Tobias Leupold 接受答案）。

mark 语义经自定义 data role（MARK_ROLE = (start, end, status)）传递，**不在 delegate
里解析文本找 ●/✗**（防会话名含该字符误染）；delegate 侧校验 text[start:end] 与 status
期望字形一致才绘制（role 滞后 / 错位防御，fail-safe = 不染色而非染错）。

文本原点：paint 时经 `style().subElementRect(SE_ItemViewItemText)` 查询样式真实文本
原点——这是 Qt 标准文本矩形 API，反映当前 QSS box model（实测顶层 / 子级恒为
rect.left + 9 = margin 3 + padding 6，字体无关几何），且天然跟随主题 / 缩放 / 选中态。
字形内偏移用运行时 `fm.horizontalAdvance(text[:start])`（生产环境真实字体度量，与
base delegate 逐字符累加同源 ⇒ 像素级对齐）。

验证边界（诚实记录）：本仓库 offscreen 测试平台 QFontDatabase 为空（无字体），文本
一律渲染为等宽豆腐块，**无法做像素级原点对齐验证**；本模块以纯函数单测（原点 / 省略 /
校验 / 配色）+ 语义色机制测试（染色像素出现 / 随主题切换）覆盖，真机视觉 QA 留人工。
"""
from __future__ import annotations

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QFontMetrics
from PySide6.QtWidgets import QStyle, QStyledItemDelegate, QStyleOptionViewItem

from src.gui import theme

# mark 语义 data role：(start, end, status)，status ∈ {"ok", "fail"}。
# 与 main_window._PROJ_ROLE(+100) / _TID_ROLE(+101) 同族，顺延 +102。
MARK_ROLE = Qt.ItemDataRole.UserRole + 102

# status → 期望字形（与 refresh_tree 的 mark 字典同源：ok=●、fail=✗）。
_STATUS_GLYPH = {"ok": "●", "fail": "✗"}
# status → 主题 token 键（规范 §5.3 / §6：success/error 语义色，色与符号成对）。
_STATUS_TOKEN = {"ok": "positive", "fail": "negative"}


def mark_span(label: str, status: str, glyph_at: int):
    """项目树三处 mark 拼接点的 (start, end, status) span；无标记 → None。

    纯函数：`glyph_at` 为 ●/✗ 字形在 label 中的下标，由调用点按其拼接结构给出——
      项目项（尾缀 " ●"/" ✗"）→ len(label) - 1；
      活动叶（前缀 "▸ "(2) / "   "(3) 后接 "● "/"✗ "）→ 2 或 3；
      非活动叶（首字符 "● "/"✗ "）→ 0。
    status 非 {"ok", "fail"} → None（无标记）。
    """
    if status not in _STATUS_GLYPH:
        return None
    return (glyph_at, glyph_at + 1, status)


def validate_mark(text: str, mark) -> bool:
    """(start, end, status) 与文本字形一致性校验（role 滞后 / 错位 / 越界防御）。

    纯函数：不依赖 Qt 渲染。任何形状异常 / 字形不符 → False（调用方跳过染色，
    fail-safe = 不染色而非染错字符）。
    """
    if not mark:
        return False
    try:
        start, end, status = mark
    except (TypeError, ValueError):
        return False
    glyph = _STATUS_GLYPH.get(status)
    if glyph is None:
        return False
    if not isinstance(start, int) or not isinstance(end, int) or isinstance(start, bool):
        return False
    if start < 0 or end > len(text) or end <= start:
        return False
    return text[start:end] == glyph


def mark_color(status: str, tokens: dict):
    """status → 当前主题语义色 hex；未知 status / 缺 token → None。

    纯函数：tokens 由调用方在 paint 时经 theme.current_tokens() 传入（切主题即跟随）。
    """
    key = _STATUS_TOKEN.get(status)
    if key is None:
        return None
    return tokens.get(key)


def mark_x(text_rect, fm, text: str, start: int):
    """mark 字形覆盖绘制 x 坐标；超出文本右缘（被省略）→ None。

    纯函数：x = 文本原点 + 前缀 advance。text_rect.right() 守卫省略场景——
    mark 在尾部且文本被省略时其名义 x ≥ 右缘，跳过（避免在 "…" 上画浮动字形）。
    """
    x = text_rect.left() + fm.horizontalAdvance(text[:start])
    if x >= text_rect.right():
        return None
    return x


class TreeMarkDelegate(QStyledItemDelegate):
    """项目树 ●/✗ 语义染色 delegate：base paint 之后覆盖绘制 mark 字形语义色。"""

    def paint(self, painter, option, index) -> None:
        super().paint(painter, option, index)
        # 编辑态让位给 inline editor（rename），不覆盖编辑器区域。
        if option.state.value & QStyle.State_Editing.value:
            return
        text = index.data(Qt.ItemDataRole.DisplayRole)
        mark = index.data(MARK_ROLE)
        if not isinstance(text, str) or not validate_mark(text, mark):
            return
        color = mark_color(mark[2], theme.current_tokens())
        if not color:
            return
        style = option.widget.style() if option.widget is not None else self.style()
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        text_rect = style.subElementRect(
            QStyle.SubElement.SE_ItemViewItemText, opt, option.widget
        )
        if not text_rect.isValid() or text_rect.width() <= 0:
            return  # 样式未给出文本矩形 → 跳过（fail-safe）
        fm = QFontMetrics(option.font)
        x = mark_x(text_rect, fm, text, mark[0])
        if x is None:
            return
        painter.save()
        painter.setFont(option.font)
        painter.setPen(QColor(color))
        painter.drawText(
            QRect(x, text_rect.top(), text_rect.right() - x + 1, text_rect.height()),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            text[mark[0]:mark[1]],
        )
        painter.restore()