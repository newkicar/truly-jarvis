"""目标编辑对话框（#407）：多行编辑框预填当前 objective，保存 = /goal edit 同 seam。

对话框只收集文本；执行复用 MainWindow._execute_slash("/goal edit …") 同链——
goal_edit 原地变更（版本+1、状态/turns 保留）+ 目标变更注入 kick（#410：回合中经
jump_in 通道、空闲 start_turn）+ 状态行 /goal 目标行 + [GOAL] 徽标刷新，与 CLI/TUI
的 /goal edit <objective> 完全同构。空 objective → 红字错误行拦截（框不关）。
长文本不设字符上限（4000 上限只属于 @文件 读入面，与 /goal edit <文本> 语义一致）。
"""
from __future__ import annotations

from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)


class GoalEditDialog(QDialog):
    """当前目标 objective 编辑框（#407）：预填 current_objective，保存返回 objective()。"""

    def __init__(self, current_objective: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("编辑目标")
        self.resize(560, 360)
        root = QVBoxLayout(self)
        hint = QLabel("变更当前目标的 objective（保存后按 /goal edit 同层变更，并触发目标变更注入）：")
        hint.setWordWrap(True)
        root.addWidget(hint)
        self.edit = QPlainTextEdit()
        self.edit.setPlainText(current_objective)
        self.edit.setPlaceholderText("新 objective（可多行）…")
        root.addWidget(self.edit)
        self._err_label = QLabel("")
        self._err_label.setWordWrap(True)
        self._err_label.setStyleSheet("color: red;")
        root.addWidget(self._err_label)
        bar = QHBoxLayout()
        bar.addStretch(1)
        btn_save = QPushButton("保存")
        btn_save.setDefault(True)
        btn_save.clicked.connect(self._on_save)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        bar.addWidget(btn_save)
        bar.addWidget(btn_cancel)
        root.addLayout(bar)

    def objective(self) -> str:
        """编辑框当前文本（strip 后；调用方在 exec()==Accepted 后取用）。"""
        return self.edit.toPlainText().strip()

    def _on_save(self) -> None:
        if not self.objective():
            self._err_label.setText("objective 不能为空")
            return
        self.accept()
