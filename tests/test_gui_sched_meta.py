"""工单 09（#158，#149 子任务）GUI 测试：面板元规划提案 + 批准/拒绝审批闭环。

Seams（offscreen Qt，pytest-qt qapp）：
- 空提案区占位（无 .proposals）+「生成提案」按钮存在、无「批准」/「拒绝」
- retire 提案行：【退役】 {tid}: {reason} label + [批准] [拒绝] 按钮
- 批准 → QMessageBox 确认 → apply_proposal（retire = set_task_enabled 原子通道
  带 .bak）+ 归档 approved + 删 pending + _commit 热重载闭环（gate 未启用 → 提示）
- 拒绝 → 任务文件字节不变（零写）+ 归档 rejected + 删 pending
-「生成提案」按钮 → run_meta_planning（三连败 → retire 提案落盘）

纪律：home/schedules 自建目录（gui_fakes new_home，不用 tmp_path——
本机 pytest temp 目录 WinError 5 中毒，见 AGENTS.md 已知问题）；goals 的 JARVIS_HOME
指向自建 home（无 goals.json → create 提案零干扰）。
"""
import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QLabel, QPushButton  # noqa: E402
from PySide6.QtWidgets import QMessageBox as _RealQMessageBox  # noqa: E402

from src import sched_autonomy, sched_meta  # noqa: E402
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


def _retire_prop(tid: str = "t1", prop_id: str = "prop-20261213000001-1") -> dict:
    prop = {
        "id": prop_id,
        "ts": "2026-12-13T09:00:00+00:00",
        "kind": "retire",
        "task_id": tid,
        "reason": "近 7 天执行 8 次失败 6 次（失败率 75%），连续 2 败；建议退役（enabled=False，保留文件与历史）",
        "evidence": {
            "window_days": 7,
            "total": 8,
            "failed": 6,
            "failure_rate": 0.75,
            "streak": 2,
            "goal_state": "",
            "last_error": "exit 1",
            "source": "runs",
        },
        "action": {"op": "retire", "task_data": None},
    }
    assert list(prop) == list(sched_meta.PROP_KEYS)
    assert list(prop["evidence"]) == list(sched_meta.EVIDENCE_KEYS)
    return prop


def _write_proposal(sched: Path, prop: dict) -> None:
    (sched / ".proposals").mkdir(parents=True, exist_ok=True)
    (sched / ".proposals" / f"{prop['id']}.json").write_text(
        json.dumps(prop, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _archived(sched: Path, prop_id: str) -> dict:
    raw = (sched / ".proposals" / "archive" / f"{prop_id}.json").read_text(encoding="utf-8")
    return json.loads(raw)


def _label_texts(panel) -> list[str]:
    return [lbl.text() for lbl in panel.findChildren(QLabel)]


def _btn_texts(panel) -> set:
    return {b.text() for b in panel.findChildren(QPushButton)}


def _find_btn(panel, text: str):
    btns = [b for b in panel.findChildren(QPushButton) if b.text() == text]
    assert len(btns) == 1, f"恰好一个 {text!r} 按钮，实际 {len(btns)} 个"
    return btns[0]


def _panel(home: Path, sched: Path):
    old_env = os.environ.get("JARVIS_HOME")
    os.environ["JARVIS_HOME"] = str(home)
    rt = _fake_runtime()
    rt.config.schedules_dir = sched
    p = GuiPresenter(rt, UiBridge())
    notes: list[str] = []
    p.bridge.notify.connect(lambda s, t="": notes.append(s))
    panel = SchedulerPanel(p)
    return p, panel, notes, rt, old_env


def _teardown(home: Path, rt, old_env) -> None:
    if old_env is None:
        os.environ.pop("JARVIS_HOME", None)
    else:
        os.environ["JARVIS_HOME"] = old_env
    cleanup_home(home)
    if rt is not None and getattr(rt, "_home", None) is not None:
        cleanup_home(rt._home)


def test_empty_proposal_area_placeholder(qapp):
    """.proposals 为空 → 占位 label + 无 批准/拒绝 按钮（只有「生成提案」）。"""
    home = new_home()
    rt = None
    old_env = None
    try:
        sched = home / "schedules"
        sched.mkdir()
        _write_task(sched, "a")
        _p, panel, _notes, rt, old_env = _panel(home, sched)
        labels = _label_texts(panel)
        assert any("（暂无元规划提案）" in t for t in labels)
        btns = _btn_texts(panel)
        assert "生成提案" in btns
        assert "批准" not in btns
        assert "拒绝" not in btns
    finally:
        _teardown(home, rt, old_env)


def test_retire_proposal_row_shown(qapp):
    """retire 提案 → 【退役】 {tid}: label 行 + [批准] [拒绝] 按钮。"""
    home = new_home()
    rt = None
    old_env = None
    try:
        sched = home / "schedules"
        sched.mkdir()
        _write_task(sched, "t1")
        _write_proposal(sched, _retire_prop())
        _p, panel, _notes, rt, old_env = _panel(home, sched)
        labels = _label_texts(panel)
        assert any(t.startswith("【退役】 t1:") for t in labels)
        btns = _btn_texts(panel)
        assert "批准" in btns
        assert "拒绝" in btns
        assert "生成提案" in btns
    finally:
        _teardown(home, rt, old_env)


def test_approve_retire_proposal_flow(qapp, monkeypatch):
    """批准 → apply_proposal：任务文件 enabled=False + .bak、归档 approved、
    删 pending、_commit 闭环（gate 未启用 → 提示文案）。"""
    home = new_home()
    rt = None
    old_env = None
    try:
        sched = home / "schedules"
        sched.mkdir()
        _write_task(sched, "t1")
        prop = _retire_prop()
        _write_proposal(sched, prop)
        _p, panel, notes, rt, old_env = _panel(home, sched)
        _StubBox.instances.clear()
        monkeypatch.setattr(_sp, "QMessageBox", _StubBox)
        _find_btn(panel, "批准").click()

        task = json.loads((sched / "t1.json").read_text(encoding="utf-8"))
        assert task["enabled"] is False
        assert task["id"] == "t1"
        assert (sched / "t1.json.bak").exists()
        archived = _archived(sched, prop["id"])
        assert archived["decision"] == "approved"
        assert archived["kind"] == "retire"
        assert not (sched / ".proposals" / f"{prop['id']}.json").exists()
        assert any("已退役任务 t1" in s for s in notes)
        assert any("定时任务未启用" in s for s in notes)
        assert _StubBox.instances, "批准未经过 QMessageBox 确认"
        labels = _label_texts(panel)
        assert any("（暂无元规划提案）" in t for t in labels)
    finally:
        _teardown(home, rt, old_env)


def test_reject_proposal_zero_task_write(qapp):
    """拒绝 → 归档 rejected + 删 pending，任务文件字节不变（零写）。"""
    home = new_home()
    rt = None
    old_env = None
    try:
        sched = home / "schedules"
        sched.mkdir()
        _write_task(sched, "t2")
        prop = _retire_prop(tid="t2", prop_id="prop-20261213000002-1")
        _write_proposal(sched, prop)
        before = (sched / "t2.json").read_bytes()
        _p, panel, notes, rt, old_env = _panel(home, sched)
        _find_btn(panel, "拒绝").click()

        assert (sched / "t2.json").read_bytes() == before
        archived = _archived(sched, prop["id"])
        assert archived["decision"] == "rejected"
        assert not (sched / ".proposals" / f"{prop['id']}.json").exists()
        assert any(s.startswith(f"已拒绝提案 {prop['id']}") for s in notes)
        labels = _label_texts(panel)
        assert any("（暂无元规划提案）" in t for t in labels)
    finally:
        _teardown(home, rt, old_env)


def test_generate_proposals_button_retire(qapp):
    """「生成提案」按钮 → run_meta_planning：三连败 → retire 提案落盘。"""
    home = new_home()
    rt = None
    old_env = None
    try:
        sched = home / "schedules"
        sched.mkdir()
        _write_task(sched, "t9")
        for _ in range(3):
            sched_autonomy.append_run(sched, sched_autonomy.make_run_record("t9", "failed", "proxy"))
        _p, panel, notes, rt, old_env = _panel(home, sched)
        _find_btn(panel, "生成提案").click()

        props = sched_meta.load_pending_proposals(sched)
        assert len(props) == 1
        prop = props[0]
        assert prop["kind"] == "retire"
        assert prop["task_id"] == "t9"
        assert prop["evidence"]["streak"] == 3
        assert any("元规划" in s for s in notes)
        labels = _label_texts(panel)
        assert any(t.startswith("【退役】 t9:") for t in labels)
    finally:
        _teardown(home, rt, old_env)
