"""#400: GUI 目标卡片——嵌在槽位对话区顶部的常驻目标卡（issue #400）。

设计约束（issue「不要做」+ 执行须知）：
- 不做独立窗口/弹窗：GoalCard 是 QFrame，由 main_window 嵌在左右槽 pane 栈上方；
- 数据与状态行同源：状态/进度/耗时全读 src.goals.goal_status 的 Goal 字段
  （格式化与 commands.goal_text 状态行同款口径），不另算一套；
- 按钮不新造状态写路径：on_action(slash_text) 是唯一出口——main_window 转发既有
  /goal 命令面（_execute_slash → commands.dispatch_command → goals 状态机），
  卡片自身零写盘、零模型权限；
- 终态（complete/budget_limited）只留 clear 入口；无目标 → set_goal(None) 整卡隐藏；
- 卡片不区分主/侧：展示哪个线程的目标由 main_window 按 #119 口径解析
  （侧槽 = 其主线 tid），卡片只认传入的 Goal。
"""
from __future__ import annotations

from typing import Callable

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from src import goals
from src.gui.pane import CapLabel

# 长 objective 折叠阈值（字符）：超过即截断加 …，点击展开全文
_OBJECTIVE_CAP = 80


def card_progress_text(goal: goals.Goal) -> str:
    """进度行：回合 / tokens / 已耗时——与 commands.goal_text 状态行同源（读 Goal 字段）。

    token 段：设了 token_budget 显「已用/额度」（0 = ∞ 不限），未设只显已用；
    时间段：设了 time_budget 显「已用/限制」，未设只显已用（#401 口径平移）。
    """
    turns = f"回合 {goal.turns_used}/{goals.goal_max_turns_label(goal.max_turns)}"
    if goal.token_budget is not None:
        budget = "∞" if goal.token_budget == 0 else str(goal.token_budget)
        tokens = f"tokens {goal.tokens_used}/{budget}"
    else:
        tokens = f"tokens 已用 {goal.tokens_used}"
    elapsed = goals.format_duration(goals.goal_active_seconds(goal))
    if goal.time_budget is not None:
        limit = "∞" if goal.time_budget == 0 else goals.format_duration(goal.time_budget)
        time_seg = f"已耗时 {elapsed}/{limit}"
    else:
        time_seg = f"已耗时 {elapsed}"
    return f"{turns} · {tokens} · {time_seg}"


def card_note_text(goal: goals.Goal) -> str:
    """注记行：待审批 / 已停原因 / 完成证据（互斥优先级与 goal_text 尾注一致）。"""
    if goal.status == goals.GOAL_ACTIVE and getattr(goal, "pending_approval", False):
        return "待审批：该轮以审批未决收尾，该线程下条消息自动续跑"
    if goal.status in (goals.GOAL_ACTIVE, goals.GOAL_BLOCKED) and getattr(
        goal, "last_stop_reason", None
    ):
        return f"已停：{goal.last_stop_reason}（可 resume 重启）"
    if goal.status == goals.GOAL_COMPLETE and goal.audit_evidence:
        return f"证据：{goal.audit_evidence}"
    return ""


def card_button_visibility(status: str, has_stop_handle: bool) -> dict[str, bool]:
    """按钮可见性规则（issue：终态只显示 clear/新建入口）。

    - pause：仅 active；
    - resume：paused/blocked（goal_resume 接受集），或 active 且带断链留痕
      （goal_text「已停：…（/goal resume 重启）」同款重启手柄语义）；
    - edit：非终态（#29 /goal edit 原地变更）；
    - clear：恒显（终态的唯一入口——clear 后重建即「新建入口」）。
    """
    terminal = status in goals.TERMINAL_STATUSES
    return {
        "pause": status == goals.GOAL_ACTIVE,
        "resume": (not terminal)
        and (
            status in (goals.GOAL_PAUSED, goals.GOAL_BLOCKED)
            or has_stop_handle
        ),
        "edit": not terminal,
        "clear": True,
    }


class _ObjectiveLabel(CapLabel):
    """objective 标签：点击展开/收起切换（issue：objective 可折叠长文本）。

    CapLabel 基类钳制 minimumSizeHint——长文本展开换行不撑宽窗口（gui-ux21 纪律）。
    """

    clicked = Signal()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class GoalCard(QFrame):
    """#400: 常驻目标卡片（槽位对话区顶部嵌入；无目标 = 整卡隐藏）。

    on_action(slash_text)：按钮动作唯一出口（main_window 转发既有 /goal 命令面，
    含 #410 kick 分流 / 状态行 / 徽标刷新——卡片不复制这些路由）。
    """

    def __init__(self, on_action: Callable[[str], None], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("goal-card")
        self._on_action = on_action
        self._goal: goals.Goal | None = None
        self._tid = ""
        self._expanded = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 4, 8, 4)
        outer.setSpacing(2)

        # 首行：状态徽标 + objective（stretch 占满，点击折叠/展开）
        head = QHBoxLayout()
        head.setSpacing(6)
        self._status_label = QLabel("")
        self._status_label.setObjectName("goal-status")
        head.addWidget(self._status_label)
        self._objective = _ObjectiveLabel("")
        self._objective.setObjectName("goal-objective")
        self._objective.setCursor(Qt.CursorShape.PointingHandCursor)
        self._objective.clicked.connect(self._toggle_objective)
        head.addWidget(self._objective, stretch=1)
        outer.addLayout(head)

        # 次行：进度（回合/tokens/已耗时，与状态行同源）
        self._progress = QLabel("")
        self._progress.setObjectName("goal-progress")
        outer.addWidget(self._progress)

        # 三行（条件）：注记（待审批/已停原因/证据）
        self._note = QLabel("")
        self._note.setObjectName("goal-note")
        self._note.setWordWrap(True)
        self._note.setVisible(False)
        outer.addWidget(self._note)

        # 按钮行（右对齐）：pause / resume / edit / clear
        btns = QHBoxLayout()
        btns.setSpacing(6)
        btns.addStretch(1)
        self._btn_pause = self._make_button("暂停", "goal-pause", self._click_pause)
        self._btn_resume = self._make_button("恢复", "goal-resume", self._click_resume)
        self._btn_edit = self._make_button("编辑", "goal-edit", self._click_edit)
        self._btn_clear = self._make_button("清除", "goal-clear", self._click_clear)
        for b in (self._btn_pause, self._btn_resume, self._btn_edit, self._btn_clear):
            btns.addWidget(b)
        outer.addLayout(btns)

        # 编辑行（默认隐藏）：原地变更 objective = /goal edit <新 objective>（#29 语义）
        self._edit_widget = QWidget()
        edit_row = QHBoxLayout(self._edit_widget)
        edit_row.setContentsMargins(0, 2, 0, 0)
        edit_row.setSpacing(6)
        self._edit_input = QLineEdit("")
        self._edit_input.setObjectName("goal-edit-input")
        self._edit_input.setPlaceholderText("输入新 objective，回车或「确认」提交")
        self._edit_input.returnPressed.connect(self._confirm_edit)
        self._btn_edit_ok = self._make_button("确认", "goal-edit-ok", self._confirm_edit)
        self._btn_edit_cancel = self._make_button("取消", "goal-edit-cancel", self._cancel_edit)
        edit_row.addWidget(self._edit_input, stretch=1)
        edit_row.addWidget(self._btn_edit_ok)
        edit_row.addWidget(self._btn_edit_cancel)
        self._edit_widget.setVisible(False)
        outer.addWidget(self._edit_widget)

        self.hide()  # 初始无目标 = 不显示（AC：无目标时不显示卡片）

    # ---- 公共 API
    def set_goal(self, goal: goals.Goal | None, tid: str = "") -> None:
        """刷新卡片数据并显隐：goal=None（无目标/读取失败）→ 整卡隐藏。"""
        self._goal = goal
        self._tid = tid or ""
        if goal is None:
            self._cancel_edit()
            self.hide()
            return
        self._render()
        self.show()

    @property
    def bound_tid(self) -> str:
        """当前绑定的目标线程（side 卡 = 主线 tid；main_window 解析后传入）。"""
        return self._tid

    # ---- 渲染
    def _render(self) -> None:
        goal = self._goal
        if goal is None:
            return
        self._status_label.setText(f"目标 · {goals.goal_budget_label(goal)}")
        self._objective.setText(self._objective_display())
        self._objective.setWordWrap(self._expanded)
        self._objective.setToolTip(str(goal.objective or ""))
        self._progress.setText(card_progress_text(goal))
        note = card_note_text(goal)
        self._note.setText(note)
        self._note.setVisible(bool(note))
        vis = card_button_visibility(goal.status, bool(getattr(goal, "last_stop_reason", None)))
        self._btn_pause.setVisible(vis["pause"])
        self._btn_resume.setVisible(vis["resume"])
        self._btn_edit.setVisible(vis["edit"])
        self._btn_clear.setVisible(vis["clear"])

    def _objective_display(self) -> str:
        text = str(self._goal.objective or "") if self._goal is not None else ""
        if self._expanded or len(text) <= _OBJECTIVE_CAP:
            return text
        return text[:_OBJECTIVE_CAP] + "…"

    def _toggle_objective(self) -> None:
        self._expanded = not self._expanded
        if self._goal is not None:
            self._objective.setText(self._objective_display())
            self._objective.setWordWrap(self._expanded)

    # ---- 按钮动作（只合成 /goal slash 文本，零状态写）
    @staticmethod
    def _make_button(text: str, object_name: str, slot: Callable[[], None]) -> QPushButton:
        b = QPushButton(text)
        b.setObjectName(object_name)
        b.clicked.connect(lambda _checked=False: slot())
        return b

    def _click_pause(self) -> None:
        self._on_action("/goal pause")

    def _click_resume(self) -> None:
        self._on_action("/goal resume")

    def _click_clear(self) -> None:
        self._on_action("/goal clear")

    def _click_edit(self) -> None:
        if self._goal is None:
            return
        self._edit_input.setText(str(self._goal.objective or ""))
        self._edit_widget.setVisible(True)
        self._edit_input.setFocus()
        self._edit_input.selectAll()

    def _cancel_edit(self) -> None:
        self._edit_widget.setVisible(False)
        self._edit_input.clear()

    def _confirm_edit(self) -> None:
        text = self._edit_input.text().strip()
        if not text:
            self._cancel_edit()
            return
        self._cancel_edit()
        self._on_action("/goal edit " + text)