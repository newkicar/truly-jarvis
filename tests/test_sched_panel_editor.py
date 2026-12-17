'''
工单 04（#153）：定时任务面板任务编辑器——增/删/改/enable 全闭环 + 原子写/.bak + 自动热重载。

分层：kernel 层（src/scheduler 新增函数，不碰 Qt）验证 validate_task_data 全字段
校验与 atomic_write_task/delete_task_file/restore_task_bak 的 .bak 语义；GUI 层
offscreen 走 FakeGate（reload 计数 + 真实 BackgroundScheduler 的 javis-* job
注册验证）与 TaskEditorDialog 子类 exec 接缝（panel._last_dialog 可断言）。

自建目录纪律：gui_fakes.new_home()（.scratch/gui-test-tmp/），禁用 tmp_path。
'''
import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

import src.gui.scheduler_panel as sp
from src import scheduler as _sched_mod
from src.proxy_decide import parse_task_config
from tests.gui_fakes import cleanup_home, new_home
from tests.test_gui_presenter import _fake_runtime

# ---------------------------------------------------------------- kernel 层（不碰 Qt）


@pytest.fixture()
def sched_home():
    home = new_home()
    sched = home / "schedules"
    sched.mkdir()
    try:
        yield sched
    finally:
        cleanup_home(home)


def _mk_task_file(sched, name="a.json", **over):
    data = {"id": "a", "task": "早间简报", "cron": "0 8 * * *",
            "save_path": "vault:Inbox/", "enabled": True}
    data.update(over)
    p = sched / name
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return p


def test_atomic_write_new_file_no_bak(sched_home):
    p = _sched_mod.atomic_write_task(
        sched_home / "t1.json",
        {"id": "t1", "task": "x", "cron": "0 8 * * *", "save_path": "vault:Inbox/"},
    )
    assert p.exists()
    assert json.loads(p.read_text(encoding="utf-8"))["id"] == "t1"
    assert not (sched_home / "t1.json.bak").exists()
    assert not list(sched_home.glob(".t1.json.tmp"))


def test_atomic_write_modify_keeps_bak(sched_home):
    old = {"id": "t2", "task": "旧", "cron": "0 8 * * *", "save_path": "vault:Inbox/"}
    p = sched_home / "t2.json"
    p.write_text(json.dumps(old), encoding="utf-8")
    _sched_mod.atomic_write_task(p, dict(old, task="新"))
    assert json.loads(p.read_text(encoding="utf-8"))["task"] == "新"
    assert json.loads((sched_home / "t2.json.bak").read_text(encoding="utf-8"))["task"] == "旧"


def test_atomic_write_failure_leaves_no_half_file(sched_home, monkeypatch):
    import shutil

    def _boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(shutil, "copy2", _boom)
    p = _mk_task_file(sched_home, "t3.json")
    before = p.read_text(encoding="utf-8")
    try:
        _sched_mod.atomic_write_task(
            p, {"id": "t3", "task": "改", "cron": "0 8 * * *", "save_path": "vault:Inbox/"}
        )
        raise AssertionError("应当失败")
    except OSError:
        pass
    assert p.read_text(encoding="utf-8") == before            # 原文件原样
    assert not (sched_home / "t3.json.bak").exists()          # 备份未生成
    assert not list(sched_home.glob(".t3.json.tmp"))          # 无半截临时文件


def test_delete_creates_bak_and_restore_roundtrip(sched_home):
    p = _mk_task_file(sched_home, "t4.json")
    bak = _sched_mod.delete_task_file(p)
    assert not p.exists() and bak.name == "t4.json.bak"
    restored = _sched_mod.restore_task_bak(p)
    assert restored.exists() and not bak.exists()
    assert json.loads(p.read_text(encoding="utf-8"))["id"] == "a"


def test_restore_without_bak_raises(sched_home):
    p = _mk_task_file(sched_home, "t5.json")
    try:
        _sched_mod.restore_task_bak(p)
        raise AssertionError("无 .bak 应当报错")
    except _sched_mod.ScheduleConfigError as exc:
        assert "没有可恢复的备份" in str(exc)


def test_set_task_enabled_preserves_other_fields(sched_home):
    p = _mk_task_file(sched_home, "t6.json", requirements="只看新闻")
    _sched_mod.set_task_enabled(p, False)
    data = json.loads(p.read_text(encoding="utf-8"))
    assert data["enabled"] is False and data["requirements"] == "只看新闻"
    assert (sched_home / "t6.json.bak").exists()  # 写回也走原子写 + .bak


def test_validate_bad_cron_blocked(sched_home):
    try:
        _sched_mod.validate_task_data(
            {"id": "x", "task": "t", "cron": "99 99 * * *", "save_path": "vault:Inbox/"},
            schedules_dir=sched_home,
        )
        raise AssertionError("坏 cron 应被拦截")
    except _sched_mod.ScheduleConfigError as exc:
        assert "cron" in str(exc)


def test_validate_bad_save_path_blocked(sched_home):
    for bad in ("vault:Out/", "C:\\x"):
        try:
            _sched_mod.validate_task_data(
                {"id": "x", "task": "t", "cron": "0 8 * * *", "save_path": bad},
                schedules_dir=sched_home,
            )
            raise AssertionError(f"save_path {bad!r} 应被拦截")
        except _sched_mod.ScheduleConfigError:
            pass
    # 工单 10：save_path 放开——vault 可写区外的目录仍拦，workspace: / 裸相对合法
    for good in ("workspace:x", "out/reports/"):
        _sched_mod.validate_task_data(
            {"id": "x", "task": "t", "cron": "0 8 * * *", "save_path": good},
            schedules_dir=sched_home,
        )
    # #218 目录契约：末段带扩展名且无尾斜杠 = 文件形 → 拒绝 + 目录指引（文件输出另开独立票）
    try:
        _sched_mod.validate_task_data(
            {"id": "x", "task": "t", "cron": "0 8 * * *", "save_path": "out/reports.md"},
            schedules_dir=sched_home,
        )
        raise AssertionError("文件形 save_path（out/reports.md）应被目录契约拒绝")
    except _sched_mod.ScheduleConfigError:
        pass


def test_validate_bad_autonomy_at_turns_blocked(sched_home):
    base = {"id": "x", "task": "t", "cron": "0 8 * * *", "save_path": "vault:Inbox/"}
    for bad in (
        dict(base, autonomy="yolo"),
        dict(base, at="2026-13-99"),
        dict(base, goal_max_turns=0),
        dict(base, goal_max_turns=True),
    ):
        try:
            _sched_mod.validate_task_data(bad, schedules_dir=sched_home)
            raise AssertionError(f"{bad} 应被拦截")
        except _sched_mod.ScheduleConfigError:
            pass


def test_validate_id_rules(sched_home):
    base = {"task": "t", "cron": "0 8 * * *", "save_path": "vault:Inbox/"}
    for bad_id in ("", "a b", "a/b", "x.example.y"):
        try:
            _sched_mod.validate_task_data(dict(base, id=bad_id), schedules_dir=sched_home)
            raise AssertionError(f"id {bad_id!r} 应被拦截")
        except _sched_mod.ScheduleConfigError:
            pass


def test_validate_sibling_collision_and_ignore(sched_home):
    _mk_task_file(sched_home, "a.json")
    payload = {"id": "a", "task": "新", "cron": "0 8 * * *", "save_path": "vault:Inbox/"}
    try:
        _sched_mod.validate_task_data(payload, schedules_dir=sched_home)
        raise AssertionError("兄弟撞车应被拦截")
    except _sched_mod.ScheduleConfigError as exc:
        assert "同名已存在" in str(exc)
    # 编辑自己（ignore_file 命中 stem）= 放行
    _sched_mod.validate_task_data(payload, schedules_dir=sched_home, ignore_file="a.json")


def test_validate_full_d4_dict_passes_and_parse(sched_home):
    data = {
        "id": "d4", "task": "全字段", "cron": "0 3 * * *", "save_path": "vault:Inbox/",
        "enabled": False, "requirements": "严格", "autonomy": "strict",
        "full_autonomy": True, "goal": "做完周报", "goal_max_turns": 7,
        "catch_up": True, "at": "2026-12-31T08:00:00Z", "custom_future_key": 123,
    }
    _sched_mod.validate_task_data(data, schedules_dir=sched_home, ignore_file="d4.json")
    assert parse_task_config(data) == {
        "autonomy": "strict", "full_autonomy": True, "goal": "做完周报",
        "goal_max_turns": 7, "catch_up": True, "at": "2026-12-31T08:00:00Z",
    }


# ---------------------------------------------------------------- GUI 层（offscreen）


@pytest.fixture()
def gui_env(qapp):
    from apscheduler.schedulers.background import BackgroundScheduler

    from src.gui.events import UiBridge
    from src.gui.runtime import GuiPresenter

    home = new_home()
    sched = home / "schedules"
    sched.mkdir()
    rt = _fake_runtime()
    rt.config.schedules_dir = sched
    p = GuiPresenter(rt, UiBridge())
    bg = BackgroundScheduler()
    bg.start()
    rt.gate = _fake_gate(bg, rt)
    try:
        yield p, bg
    finally:
        bg.shutdown(wait=False)
        cleanup_home(home)
        cleanup_home(rt._home)


def _fake_gate(bg, rt):
    class FakeGate:
        enabled = True
        reload_calls = 0

        def reload(self):
            FakeGate.reload_calls += 1
            return _sched_mod.reload_schedules(bg, None, rt.config, on_done=None)

    return FakeGate()


def _make_editor(monkeypatch, preset):
    '''TaskEditorDialog 子类：exec 接缝 = 按 preset 填框 + save；成功返回
    QDialog.Accepted，校验失败返回 0（框保持打开，错误行显红字可断言）。'''
    from PySide6.QtWidgets import QDialog

    class Editor(sp.TaskEditorDialog):
        def exec(self):  # noqa: A003 - Qt API
            if "id" in preset:
                self.id_edit.setText(preset["id"])
            if "task" in preset:
                self.task_edit.setPlainText(preset["task"])
            if "cron" in preset:
                self.cron_edit.setText(preset["cron"])
            if "save_path" in preset:
                self.savepath_edit.setText(preset["save_path"])
            if "enabled" in preset:
                self.enabled_cb.setChecked(bool(preset["enabled"]))
            if "autonomy" in preset:
                i = self.autonomy_combo.findText(preset["autonomy"])
                if i >= 0:
                    self.autonomy_combo.setCurrentIndex(i)
            if "goal" in preset:
                self.goal_edit.setText(preset["goal"])
            if "turns" in preset:
                self.turns_spin.setValue(int(preset["turns"]))
            return QDialog.Accepted if self.save() == "" else 0

    monkeypatch.setattr(sp, "TaskEditorDialog", Editor)


def _row(panel, name):
    return next(r for r in panel._rows if r["name"] == name)


def test_panel_new_task_write_hot_reload_refresh(gui_env, monkeypatch):
    p, bg = gui_env
    _make_editor(monkeypatch, {"id": "daily-news", "task": "每日新闻简报", "cron": "0 8 * * *"})
    panel = sp.SchedulerPanel(p)
    panel._new_task()
    f = p.runtime.config.schedules_dir / "daily-news.json"
    data = json.loads(f.read_text(encoding="utf-8"))
    assert data["id"] == "daily-news"
    assert data["autonomy"] == "proxy"          # 缺省档显式写出
    assert data["goal_max_turns"] == 200
    assert "goal" not in data and "at" not in data
    ids = {j.id for j in bg.get_jobs()}
    assert {"javis-daily-news", "javis-dream"} <= ids   # 自动热重载 = job 已注册
    assert p.runtime.gate.reload_calls >= 1
    assert "daily-news" in [r["name"] for r in panel._rows]  # 列表自动刷新


def test_panel_edit_preserves_unknown_keys(gui_env, monkeypatch):
    p, bg = gui_env
    sched = p.runtime.config.schedules_dir
    old = {"id": "old", "task": "旧任务", "cron": "0 9 * * *", "save_path": "vault:Inbox/",
           "enabled": True, "extra_keep": "保留我"}
    (sched / "old.json").write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
    _make_editor(monkeypatch, {"goal": "做完周报", "turns": 7, "autonomy": "strict"})
    panel = sp.SchedulerPanel(p)
    panel._edit_task(_row(panel, "old"))
    d = json.loads((sched / "old.json").read_text(encoding="utf-8"))
    assert d["extra_keep"] == "保留我"           # 未知键数据保真
    assert d["goal"] == "做完周报" and d["goal_max_turns"] == 7 and d["autonomy"] == "strict"
    assert (sched / "old.json.bak").exists()
    assert p.runtime.gate.reload_calls >= 1


def test_panel_bad_cron_blocked(gui_env, monkeypatch):
    p, bg = gui_env
    _make_editor(monkeypatch, {"id": "badcron", "task": "t", "cron": "99 99 * * *"})
    panel = sp.SchedulerPanel(p)
    panel._new_task()
    f = p.runtime.config.schedules_dir / "badcron.json"
    assert not f.exists()                        # 坏 cron 拦截，未落盘
    dlg = panel._last_dialog
    assert dlg is not None and "cron" in dlg._err_label.text()  # 明确报错
    assert not any(j.id == "javis-badcron" for j in bg.get_jobs())


def test_panel_delete_leaves_bak(gui_env, monkeypatch):
    p, bg = gui_env
    sched = p.runtime.config.schedules_dir
    (sched / "del.json").write_text(
        json.dumps({"id": "del", "task": "删我", "cron": "0 10 * * *",
                    "save_path": "vault:Inbox/", "enabled": True}),
        encoding="utf-8",
    )
    panel = sp.SchedulerPanel(p)
    panel._delete_task(_row(panel, "del"))
    assert not (sched / "del.json").exists()
    assert (sched / "del.json.bak").exists()    # 原子删除 = 改名留 .bak
    assert not any(j.id == "javis-del" for j in bg.get_jobs())
    assert "del" not in [r["name"] for r in panel._rows]
    assert p.runtime.gate.reload_calls >= 1


def test_panel_toggle_roundtrip(gui_env, monkeypatch):
    p, bg = gui_env
    sched = p.runtime.config.schedules_dir
    (sched / "tog.json").write_text(
        json.dumps({"id": "tog", "task": "开关", "cron": "*/5 * * * *",
                    "save_path": "vault:Inbox/", "enabled": True}),
        encoding="utf-8",
    )
    panel = sp.SchedulerPanel(p)
    panel._toggle(_row(panel, "tog"), False)
    d = json.loads((sched / "tog.json").read_text(encoding="utf-8"))
    assert d["enabled"] is False and d["task"] == "开关"
    assert not any(j.id == "javis-tog" for j in bg.get_jobs())  # 重载后消失
    assert _row(panel, "tog")["enabled"] is False               # 列表刷新
    panel._toggle(_row(panel, "tog"), True)
    d2 = json.loads((sched / "tog.json").read_text(encoding="utf-8"))
    assert d2["enabled"] is True
    assert any(j.id == "javis-tog" for j in bg.get_jobs())      # 重新注册


def test_panel_bad_json_row_refused(gui_env, monkeypatch):
    p, bg = gui_env
    (p.runtime.config.schedules_dir / "broken.json").write_text("{ not json", encoding="utf-8")
    panel = sp.SchedulerPanel(p)
    row = _row(panel, "broken")
    assert row["bad"] is True
    notes = []
    p.bridge.notify.connect(lambda s, t="": notes.append(s))
    panel._edit_task(row)
    assert panel._last_dialog is None           # 坏 JSON 行不弹编辑器
    assert any("不是合法 JSON" in n for n in notes)
