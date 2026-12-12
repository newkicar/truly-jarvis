"""工单 05（#154，#149 子任务）GUI 测试：定时任务面板历史列 + 立即运行。

Seams（offscreen Qt，pytest-qt qapp）：
- SchedulerPanel 行历史列：runs.jsonl 三态文案（missing/empty/data）——
  "最近 N 次" 状态链 + 最新 ts + AI 判定；全量明细（含 tooltip 截断）进 tooltip
- 立即运行按钮：坏行无按钮、坏 JSON 拒、代理未就绪 notify 守卫
- kernel 委托：monkeypatch scheduler.run_task_now 捕获同引用 → on_done
  结算 notify + refresh_scheduler 信号（测试自计数）→ 刷新后历史列可见

纪律：home/schedules 自建目录（tests/gui_fakes new_home，不用 tmp_path——
本机 WinError 5 中毒，见 AGENTS.md 已知问题）。
"""
import json
import os
import threading
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QLabel, QPushButton  # noqa: E402

from src import sched_autonomy, scheduler  # noqa: E402
from src.gui.events import UiBridge  # noqa: E402
from src.gui.runtime import GuiPresenter  # noqa: E402
from src.gui.scheduler_panel import SchedulerPanel  # noqa: E402
from tests.gui_fakes import cleanup_home, new_home  # noqa: E402
from tests.test_gui_presenter import _fake_runtime  # noqa: E402

_FIX_TS = "2026-12-12T06:00:00+00:00"


def _write_task(sched: Path, tid: str, bad: bool = False) -> None:
    if bad:
        (sched / f"{tid}.json").write_text("{not json", encoding="utf-8")
        return
    (sched / f"{tid}.json").write_text(
        json.dumps(
            {"id": tid, "task": f"任务 {tid}", "cron": "0 8 * * *",
             "save_path": "vault:Inbox/", "enabled": True},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _run_row(sched: Path, tid: str, status: str, **kw) -> None:
    rec = sched_autonomy.make_run_record(tid, status, "proxy")
    rec["ts"] = _FIX_TS
    for k, v in kw.items():
        rec[k] = v
    sched_autonomy.append_run(sched, rec)


def _labels(panel) -> set:
    return {l.text() for l in panel.findChildren(QLabel)}


def _tooltips(panel) -> set:
    return {w.toolTip() for w in panel.findChildren(QLabel) if w.toolTip()}


def test_history_column_three_states(qapp):
    """三态可区分：missing（无 runs.jsonl）/ empty（有文件无该任务行）/ data（状态链+AI 判定）。"""
    home = new_home()
    rt = None
    try:
        sched = home / "schedules"
        sched.mkdir()
        _write_task(sched, "a")
        _write_task(sched, "b")
        _write_task(sched, "c")

        rt = _fake_runtime()
        rt.config.schedules_dir = sched
        p = GuiPresenter(rt, UiBridge())
        panel = SchedulerPanel(p)

        # missing：runs.jsonl 不存在
        assert any("无运行历史" in t for t in _labels(panel))

        # a 两行（ok → pending + AI 判定）；b 一行 failed（error 进 tooltip）
        _run_row(sched, "a", "ok")
        _run_row(sched, "a", "pending", verdict="needs review", confidence="0.9", risk_class="B")
        _run_row(sched, "b", "failed", error="网络失败")
        p.bridge.refresh_scheduler.emit()  # 同线程 direct 连接 → 立即 _refresh

        labels = _labels(panel)
        assert any("最近 2 次: ok → pending（最新 2026-12-12 06:00:00Z） | AI 判定 needs review" in t for t in labels)
        assert any("最近 1 次: failed（最新 2026-12-12 06:00:00Z）" in t for t in labels)
        tips = _tooltips(panel)
        assert any("[pending]" in t and "AI 判定 needs review（置信度 0.9，风险 B）" in t for t in tips)
        assert any("网络失败" in t for t in tips)

        # empty：c 从未运行但 runs.jsonl 已存在 → 与 missing 文案不同
        assert any("该任务尚未运行" in t for t in _labels(panel))
    finally:
        cleanup_home(home)
        if rt is not None:
            cleanup_home(rt._home)


def test_run_now_guards(qapp):
    """坏行无「立即运行」按钮；代理未就绪（rt.agent None）点击 notify 拒。"""
    home = new_home()
    rt = None
    try:
        sched = home / "schedules"
        sched.mkdir()
        _write_task(sched, "ok-task")
        _write_task(sched, "bad", bad=True)

        rt = _fake_runtime()
        rt.config.schedules_dir = sched
        p = GuiPresenter(rt, UiBridge())
        notes: list = []
        p.bridge.notify.connect(lambda s, t="": notes.append(s))
        panel = SchedulerPanel(p)

        btns = [b for b in panel.findChildren(QPushButton) if b.text() == "立即运行"]
        assert len(btns) == 1  # 坏行无按钮，好行恰好 1 个
        btns[0].click()
        assert any("代理未就绪，无法立即运行" in n for n in notes)
        # 未进 kernel → 无审计行
        assert sched_autonomy.read_runs(sched, "ok-task") == []
    finally:
        cleanup_home(home)
        if rt is not None:
            cleanup_home(rt._home)


class _Agent:
    """最小 agent 替身（kernel 被 monkeypatch，不被真调用）。"""


def test_run_now_kernel_settlement_refresh(qapp, monkeypatch):
    """「立即运行」→ run_task_now 同引用委托；on_done 结算 notify + refresh_scheduler
    信号；刷新后历史列可见；失败结算文案区分。"""
    home = new_home()
    rt = None
    try:
        sched = home / "schedules"
        sched.mkdir()
        _write_task(sched, "now9")

        rt = _fake_runtime()
        rt.config.schedules_dir = sched
        rt.agent = _Agent()
        p = GuiPresenter(rt, UiBridge())
        notes: list = []
        p.bridge.notify.connect(lambda s, t="": notes.append(s))

        captured = {}

        def _fake_run_task_now(agent, config, task, on_done=None):
            captured["agent"] = agent
            captured["config"] = config
            captured["task"] = task
            captured["on_done"] = on_done
            return threading.Thread(daemon=True)

        monkeypatch.setattr(scheduler, "run_task_now", _fake_run_task_now)

        panel = SchedulerPanel(p)
        btns = [b for b in panel.findChildren(QPushButton) if b.text() == "立即运行"]
        assert len(btns) == 1
        btns[0].click()

        # kernel 收到同引用 agent/config；task = 文件键 + 任务 dict 合并
        assert captured["agent"] is rt.agent
        assert captured["config"] is rt.config
        assert captured["task"]["id"] == "now9"
        assert captured["task"]["file"] == "now9.json"
        assert any("立即运行已启动" in n for n in notes)

        # 结算：成功 → notify + refresh_scheduler 信号（面板 _refresh 之外的自计数）
        refreshed: list = []
        p.bridge.refresh_scheduler.connect(lambda: refreshed.append(1))
        captured["on_done"]({"id": "now9"}, True, "path/to/产物.md")
        # 工单 10：三态文案（word 前后有空格）：成功/未成功/等待审批/已跳过
        assert any("立即运行 成功" in n and "path/to/产物.md" in n for n in notes)
        assert len(refreshed) == 1

        # 运行完成写历史行 → emit 刷新 → 历史列可见
        _run_row(sched, "now9", "ok")
        p.bridge.refresh_scheduler.emit()
        assert any("最近 1 次: ok（最新 2026-12-12 06:00:00Z）" in t for t in _labels(panel))

        # 失败结算
        captured["on_done"]({"id": "now9"}, False, "pending 标记路径")
        assert any("立即运行 未成功" in n for n in notes)
        # 3 次 refresh_scheduler emit（成功结算 / 手动刷新 / 失败结算）均到达
        assert len(refreshed) == 3
    finally:
        cleanup_home(home)
        if rt is not None:
            cleanup_home(rt._home)
