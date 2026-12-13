"""工单 08（#157，#149 子任务）GUI 测试：定时任务面板 autonomy 列 + proxy 判定摘要列 + 断路器降级标红与人工恢复入口。

Seams（offscreen Qt，pytest-qt qapp）：
- SchedulerPanel 行：默认 autonomy 列（strict/proxy/proxy+review）+ proxy 判定摘要列
  （数据源 runs.jsonl 最近 3 条判定链 + 最新非空 reasoning；全量明细进 tooltip）
- 断路器降级（downgrades.jsonl 末事件 = downgrade）→ autonomy 列标红（strict）
  + 「恢复 autonomy」按钮 → QMessageBox 人工确认 → sched_autonomy.restore_task
  （只动 downgrades.jsonl，不走 gate.reload/_commit）→ 刷新回原档 + notify
- 回归：blocked 目标行「续跑」按钮（#156）在列布局变更后仍可用
- 摘要列与 runs.jsonl 一致：append_run 后 refresh_scheduler emit 立即刷新可见

纪律：home/schedules 自建目录（tests/gui_fakes new_home，不用 tmp_path——
本机 WinError 5 中毒，见 AGENTS.md 已知问题）。
"""
import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QLabel, QPushButton  # noqa: E402
from PySide6.QtWidgets import QMessageBox as _RealQMessageBox  # noqa: E402

from src import goals, sched_autonomy  # noqa: E402
from src.gui import scheduler_panel as _sp  # noqa: E402
from src.gui.events import UiBridge  # noqa: E402
from src.gui.runtime import GuiPresenter  # noqa: E402
from src.gui.scheduler_panel import SchedulerPanel  # noqa: E402
from tests.gui_fakes import cleanup_home, new_home  # noqa: E402
from tests.test_gui_presenter import _fake_runtime  # noqa: E402

_FIX_TS = "2026-12-12T05:00:00+00:00"


class _StubBox:
    """QMessageBox 替身：确认 OK 不阻塞 offscreen，记录文本供断言。"""

    StandardButton = _RealQMessageBox.StandardButton
    instances = []

    def __init__(self, parent=None) -> None:
        self.text = ""
        self.title = ""
        _StubBox.instances.append(self)

    def setWindowTitle(self, title: str) -> None:
        self.title = title

    def setText(self, text: str) -> None:
        self.text = text

    def setStandardButtons(self, _buttons) -> None:
        pass

    def exec(self):  # noqa: A003
        return _RealQMessageBox.StandardButton.Ok


def _write_task(sched: Path, tid: str, **extra) -> None:
    data = {
        "id": tid,
        "task": f"任务 {tid}",
        "cron": "0 8 * * *",
        "save_path": "vault:Inbox/",
        "enabled": True,
    }
    data.update(extra)
    (sched / f"{tid}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _run_row(sched: Path, tid: str, status: str, **kw) -> None:
    rec = sched_autonomy.make_run_record(tid, status, "proxy")
    rec["ts"] = _FIX_TS
    for k, v in kw.items():
        rec[k] = v
    sched_autonomy.append_run(sched, rec)


def _labels(panel) -> set:
    return {l.text() for l in panel.findChildren(QLabel)}


def _red_labels(panel) -> list:
    return [l for l in panel.findChildren(QLabel) if "red" in (l.styleSheet() or "")]


def _restore_btns(panel) -> list:
    return [b for b in panel.findChildren(QPushButton) if b.text() == "恢复 autonomy"]


def test_default_autonomy_and_proxy_summary_columns(qapp):
    """默认列：autonomy 列（proxy / proxy+review）+ 摘要列「无判定」；
    未降级无「恢复 autonomy」按钮、无红色 label。"""
    home = new_home()
    rt = None
    try:
        sched = home / "schedules"
        sched.mkdir()
        _write_task(sched, "a")
        _write_task(sched, "b", autonomy="proxy+review")

        rt = _fake_runtime()
        rt.config.schedules_dir = sched
        p = GuiPresenter(rt, UiBridge())
        panel = SchedulerPanel(p)

        labels = _labels(panel)
        assert "autonomy: proxy" in labels
        assert "autonomy: proxy+review" in labels
        assert "无判定" in labels
        assert not _restore_btns(panel)
        assert not _red_labels(panel)
    finally:
        cleanup_home(home)
        if rt is not None and getattr(rt, "_home", None) is not None:
            cleanup_home(rt._home)


def test_downgrade_red_label_restore_flow(qapp, monkeypatch):
    """断路器降级 → autonomy 列标红（strict）+「恢复 autonomy」按钮；
    点击确认（QMessageBox OK）→ restore_task（只动 downgrades.jsonl）
    → 刷新回原档（无红、无按钮）+ notify「已恢复原 autonomy 档」。"""
    home = new_home()
    rt = None
    try:
        sched = home / "schedules"
        sched.mkdir()
        _write_task(sched, "d")

        rt = _fake_runtime()
        rt.config.schedules_dir = sched
        p = GuiPresenter(rt, UiBridge())
        notes: list = []
        p.bridge.notify.connect(lambda s, t="": notes.append(s))

        panel = SchedulerPanel(p)
        assert not _red_labels(panel)
        assert not _restore_btns(panel)

        # 断路器降级：downgrades.jsonl 末事件 = downgrade
        sched_autonomy.record_downgrade(sched, "d", reason="execute 熔断")
        assert sched_autonomy.is_downgraded(sched, "d")
        p.bridge.refresh_scheduler.emit()

        assert len(_red_labels(panel)) == 1
        assert _red_labels(panel)[0].text() == "autonomy: strict（断路器降级，原 proxy）"
        assert len(_restore_btns(panel)) == 1

        _StubBox.instances.clear()
        monkeypatch.setattr(_sp, "QMessageBox", _StubBox)
        _restore_btns(panel)[0].click()

        assert not sched_autonomy.is_downgraded(sched, "d")
        assert _StubBox.instances and "恢复 autonomy" in _StubBox.instances[-1].title
        assert any("已恢复原 autonomy 档" in n for n in notes)

        # 刷新后回原档：无红、无恢复按钮，label 回默认
        assert not _red_labels(panel)
        assert not _restore_btns(panel)
        assert "autonomy: proxy" in _labels(panel)
        assert "无判定" in _labels(panel)
    finally:
        cleanup_home(home)
        if rt is not None and getattr(rt, "_home", None) is not None:
            cleanup_home(rt._home)


def test_proxy_summary_column_matches_runs(qapp):
    """摘要列与 runs.jsonl 一致：最近 3 条判定链 + 最新非空 reasoning；
    refresh_scheduler emit 后立即刷新可见；未运行任务保持「无判定」。"""
    home = new_home()
    rt = None
    try:
        sched = home / "schedules"
        sched.mkdir()
        _write_task(sched, "a")
        _write_task(sched, "b")

        rt = _fake_runtime()
        rt.config.schedules_dir = sched
        p = GuiPresenter(rt, UiBridge())
        panel = SchedulerPanel(p)
        assert "无判定" in _labels(panel)

        _run_row(sched, "a", "ok")
        rec = sched_autonomy.make_run_record("a", "ok", "proxy")
        rec["ts"] = _FIX_TS
        rec["verdict"] = "safe"
        rec["reasoning"] = "只读命令"
        sched_autonomy.append_run(sched, rec)
        p.bridge.refresh_scheduler.emit()

        labels = _labels(panel)
        assert "最近 2 判定: — → safe（只读命令）" in labels
        assert "无判定" in labels
    finally:
        cleanup_home(home)
        if rt is not None and getattr(rt, "_home", None) is not None:
            cleanup_home(rt._home)


def test_blocked_goal_resume_regression(qapp):
    """回归（#156）：列布局变更后，blocked 目标行仍带 [目标: 已阻断]
    +「续跑」按钮。"""
    home = new_home()
    rt = None
    try:
        sched = home / "schedules"
        sched.mkdir()
        _write_task(sched, "t-goal", goal="完成季度报告", goal_max_turns=2)

        gp = home / "goals.json"
        goals.goal_set(gp, "sched-t-goal", objective="完成季度报告", max_turns=2)
        goals.goal_block(gp, "sched-t-goal", reason="execute 熔断")
        monkeypatch_setenv = os.environ["JARVIS_HOME"] = str(home)

        rt = _fake_runtime()
        rt.config.schedules_dir = sched
        p = GuiPresenter(rt, UiBridge())
        panel = SchedulerPanel(p)

        labels = _labels(panel)
        assert any("t-goal" in t and "[目标: 已阻断]" in t for t in labels)
        btns = [b for b in panel.findChildren(QPushButton) if b.text() == "续跑"]
        assert len(btns) == 1
    finally:
        os.environ.pop("JARVIS_HOME", None)
        cleanup_home(home)
        if rt is not None and getattr(rt, "_home", None) is not None:
            cleanup_home(rt._home)
