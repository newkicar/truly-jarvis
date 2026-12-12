"""工单 07（#156，#149 子任务）GUI 测试：定时任务面板 blocked 目标一键续跑。

Seams（offscreen Qt，pytest-qt qapp）：
- SchedulerPanel._build_row 目标行：label 尾 [目标: CN 状态]；blocked 行加
  「续跑」按钮 → _resume_task_row（确认对话框 → sched_goals.resume_goal →
  _commit/_refresh/notify）
- 终态（complete/budget_limited）行无续跑按钮；blocked 续跑后面板刷新后
  按钮消失、状态 label 变 进行中
- 目标状态从全局 goals.json 读（monkeypatch JARVIS_HOME；goals API
  goals_path=None 时调用时读 env，与本模块 test_sched_goals 同一 seam）

纪律：home/schedules 自建目录（tests/gui_fakes new_home，不用 tmp_path ——
本机 WinError 5 中毒，见 AGENTS.md 已知问题）。
"""
import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QLabel, QPushButton  # noqa: E402
from PySide6.QtWidgets import QMessageBox as _RealQMessageBox  # noqa: E402

from src import goals  # noqa: E402
from src.gui import scheduler_panel as _sp  # noqa: E402
from src.gui.events import UiBridge  # noqa: E402
from src.gui.runtime import GuiPresenter  # noqa: E402
from src.gui.scheduler_panel import SchedulerPanel  # noqa: E402
from tests.gui_fakes import cleanup_home, new_home  # noqa: E402
from tests.test_gui_presenter import _fake_runtime  # noqa: E402


class _StubBox:
    """QMessageBox 替身：确认 OK 不阻塞 offscreen，记录文本供断言。"""

    StandardButton = _RealQMessageBox.StandardButton
    instances = []

    def __init__(self, parent=None) -> None:
        self.text = ""
        _StubBox.instances.append(self)

    def setWindowTitle(self, _title: str) -> None:
        pass

    def setText(self, text: str) -> None:
        self.text = text

    def setStandardButtons(self, _buttons) -> None:
        pass

    def exec(self):  # noqa: A003
        return _RealQMessageBox.StandardButton.Ok


def _labels(panel) -> set[str]:
    return {l.text() for l in panel.findChildren(QLabel)}


def test_panel_blocked_goal_resume(qapp, monkeypatch):
    """blocked 行 = [目标: 已阻断] + 续跑按钮；点击确认 → goal_resume → active；
    刷新后按钮消失、label 变 [目标: 进行中]；通知含 解除 blocked。"""
    home = new_home()
    rt = None
    try:
        sched = home / "schedules"
        sched.mkdir()
        (sched / "t-goal.json").write_text(
            json.dumps(
                {
                    "id": "t-goal", "task": "做事", "goal": "完成季度报告",
                    "goal_max_turns": 2, "cron": "0 8 * * *",
                    "save_path": "vault:Inbox/", "enabled": True,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (sched / "t-done.json").write_text(
            json.dumps(
                {
                    "id": "t-done", "task": "旧任务", "goal": "旧目标",
                    "cron": "0 9 * * *",
                    "save_path": "vault:Inbox/", "enabled": True,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        gp = home / "goals.json"
        goals.goal_set(gp, "sched-t-goal", objective="完成季度报告", max_turns=2)
        goals.goal_block(gp, "sched-t-goal", reason="execute 熔断")
        goals.goal_set(gp, "sched-t-done", objective="旧目标", max_turns=2)
        goals.goal_complete(gp, "sched-t-done", audit_evidence="ev")
        monkeypatch.setenv("JARVIS_HOME", str(home))

        rt = _fake_runtime()
        rt.config.schedules_dir = sched
        p = GuiPresenter(rt, UiBridge())
        notes: list = []
        p.bridge.notify.connect(lambda s, t="": notes.append(s))

        _StubBox.instances.clear()
        monkeypatch.setattr(_sp, "QMessageBox", _StubBox)

        panel = SchedulerPanel(p)
        assert len(panel._rows) == 2

        # 初始态：blocked 行 [目标: 已阻断] + 唯一续跑按钮；终态行 [目标: 已完成] 无按钮
        labels = _labels(panel)
        assert any("t-goal" in t and "[目标: 已阻断]" in t for t in labels)
        assert any("t-done" in t and "[目标: 已完成]" in t for t in labels)
        btns = [b for b in panel.findChildren(QPushButton) if b.text() == "续跑"]
        assert len(btns) == 1

        # 一键续跑：确认对话框（OK）→ goal_resume（全局 goals.json）→ active
        btns[0].click()
        assert goals.goal_status(gp, "sched-t-goal").status == goals.GOAL_ACTIVE
        assert _StubBox.instances and "续跑" in _StubBox.instances[-1].text
        assert any("解除 blocked" in s and "t-goal" in s for s in notes)

        # _commit 后 _refresh 重建行：续跑按钮消失，状态 label 变 进行中
        assert not [b for b in panel.findChildren(QPushButton) if b.text() == "续跑"]
        labels2 = _labels(panel)
        assert any("t-goal" in t and "[目标: 进行中]" in t for t in labels2)
        # 终态行刷新后仍无续跑按钮（resume 不可用，仅展示）
        assert any("t-done" in t and "[目标: 已完成]" in t for t in labels2)
    finally:
        cleanup_home(home)
        if rt is not None and getattr(rt, "_home", None) is not None:
            cleanup_home(rt._home)

