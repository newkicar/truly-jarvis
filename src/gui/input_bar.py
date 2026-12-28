"""输入区组件（工单 03 → 2026-10-28 规格更新）：固定 5 行高（旧 1 行基线拉高 5 倍）
+ 内容超 5 行时右侧垂直滚动条（鼠标滚轴 + 拖动 thumb，QPlainTextEdit 原生）。

Ctrl+C/V/X/A 走 Qt 原生（选中文本即复制，事件过滤焦点归还，不劫持）。
"""
from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QKeyEvent, QTextCursor
from PySide6.QtWidgets import (
    QHBoxLayout,
    QPlainTextEdit,
    QPushButton,
    QWidget,
)

# 输入框固定高度 = 5 行（用户裁定：旧 1 行太矮「连一行完整的字都看不见」，拉高 5 倍；
# 超出 5 行不继续长框，改用右侧滚动条：滚轴上下滚 + 按住滚动条拖动，均 Qt 原生）
FIXED_LINES = 5


def compute_input_height(line_h: int, top_pad: int = 4, lines: int = FIXED_LINES) -> int:
    """输入框固定高度 = lines × 行高 + 上下边距（不再随内容行数增长）。纯函数，TDD。"""
    return max(1, lines) * line_h + top_pad


class InputBar(QWidget):
    """多行输入 + 发送/取消按钮。submit_requested 携带原始文本（含换行）。"""

    submit_requested = Signal(str)
    cancel_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._image_paste_hook: "Callable[[], bool] | None" = None
        self._tab_hook: "Callable[[], bool] | None" = None
        self._esc_hook: "Callable[[], bool] | None" = None
        self.edit = QPlainTextEdit()
        self.edit.setObjectName("input-edit")
        self.edit.setTabChangesFocus(True)
        # 内容超出固定 5 行高度时：右侧垂直滚动条按需出现（滚轴上下滚 + 按住拖动，
        # QPlainTextEdit 原生行为；AsNeeded 为缺省但显式声明意图）
        self.edit.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.edit.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.edit.textChanged.connect(self._refit)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.setObjectName("btn-ghost")
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self.cancel_requested.emit)
        self.btn_send = QPushButton("发送")
        self.btn_send.setObjectName("btn-primary")
        self.btn_send.clicked.connect(self._submit)

        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.edit, stretch=1)
        row.addWidget(self.btn_cancel)
        row.addWidget(self.btn_send)

        self.edit.installEventFilter(self)
        self._refit()

    # ---- 高度（固定 5 行；内容超出走垂直滚动条，框不再增长）
    def _refit(self) -> None:
        fm = self.edit.fontMetrics()
        self.edit.setFixedHeight(compute_input_height(fm.height()))

    def set_image_paste_hook(self, hook) -> None:
        """Ctrl+V 时先调 hook()：True=已按图片/路径入附件条（消费），False=走原生粘贴。"""
        self._image_paste_hook = hook

    def set_tab_hook(self, hook) -> None:
        """裸 Tab：hook() True=消费（如补全弹层接受候选）；False=原生换焦点。"""
        self._tab_hook = hook

    def set_esc_hook(self, hook) -> None:
        """裸 Esc：hook() True=消费（如关掉补全弹层，保留文本）；False=原生（无操作）。"""
        self._esc_hook = hook

    # ---- 键位（事件过滤）：裸 Enter/Return=提交整框；Shift+Enter/Alt+Enter=框内换行。
    #      换行显式插入 \n（Alt+Return 原生 QPlainTextEdit 不换行——行为级测试实证，
    #      故不再依赖原生；选区在则替换选区，与原生按键语义一致）。
    #      Ctrl+C/V/X/A 等修饰组合不拦截，走 Qt 原生（选区复制保留）。
    def eventFilter(self, obj, event) -> bool:  # noqa: N802

        if obj is self.edit:
            if event.type() == QEvent.Type.FontChange:
                self._refit()  # #268：字体缩放（app font × 系数）→ 固定高度随新行高重算
            if isinstance(event, QKeyEvent) and event.type() == event.Type.KeyPress:
                if self._handle_key_press(event):
                    return True
        return super().eventFilter(obj, event)

    def _handle_key_press(self, event: QKeyEvent) -> bool:
        """按键派发：True=已消费（提交/换行/hook 生效）；False=未消费（调用方落 super）。"""
        key = event.key()
        if key in (Qt.Key_Return, Qt.Key_Enter):
            if event.modifiers() & (Qt.ShiftModifier | Qt.AltModifier):
                self._insert_newline()
                return True
            self._submit()
            return True
        if key == Qt.Key_Tab and not (event.modifiers() & (Qt.ShiftModifier | Qt.ControlModifier)):
            if self._tab_hook is not None and self._tab_hook():
                return True
        if key == Qt.Key_Escape and not event.modifiers():
            if self._esc_hook is not None and self._esc_hook():
                return True
        if key == Qt.Key_V and (event.modifiers() & Qt.ControlModifier):
            if self._image_paste_hook is not None and self._image_paste_hook():
                return True  # 图片/路径已入附件条
        return False

    def _insert_newline(self) -> None:
        """Shift+Enter / Alt+Enter：框内插入换行（选区在则替换选区，光标后追加 \n）。"""
        self.edit.insertPlainText("\n")

    def _submit(self) -> None:
        text = self.edit.toPlainText()
        if text.strip():
            self.submit_requested.emit(text)
            self.edit.clear()
            self._refit()

    def set_cancel_enabled(self, enabled: bool) -> None:
        self.btn_cancel.setEnabled(enabled)

    def fill_text(self, text: str) -> None:
        """undo 回填（gui-ux16）：仅输入框为空才写入（不覆盖进行中草稿），
        光标移到末尾并聚焦，用户可直接修改再提交。"""
        if not text or self.edit.toPlainText().strip():
            return
        self.edit.setPlainText(text)
        self.edit.moveCursor(QTextCursor.MoveOperation.End)
        self.edit.setFocus()
