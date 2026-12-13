"""定时任务模板（工单 10）：校验通过 / 安装落盘 / 重复安装不覆盖 / 未知模板。"""
from __future__ import annotations

import pytest

from src import sched_templates
from src.scheduler import load_schedules, validate_task_data
from tests.conftest import make_fake_config


def test_all_templates_pass_validate():
    names = sched_templates.list_templates()
    assert len(names) == 4
    for name in names:
        data = sched_templates.get_template(name)
        validate_task_data(data)  # 不抛 = 模板合法


def test_install_template_writes_and_loads(tmp_path):
    cfg = make_fake_config(tmp_path)
    msg = sched_templates.install_template("morning-report", cfg.schedules_dir)
    assert "morning-report.json" in msg
    path = cfg.schedules_dir / "morning-report.json"
    assert path.exists()
    tasks = load_schedules(cfg.schedules_dir)
    assert [t["id"] for t in tasks] == ["morning-report"]


def test_install_template_repeat_no_overwrite(tmp_path):
    cfg = make_fake_config(tmp_path)
    path = cfg.schedules_dir / "daily-review.json"
    sched_templates.install_template("daily-review", cfg.schedules_dir)
    path.write_text("X", encoding="utf-8")
    msg = sched_templates.install_template("daily-review", cfg.schedules_dir)
    assert "已安装" in msg
    assert "未覆盖" in msg
    assert path.read_text(encoding="utf-8") == "X"


def test_get_template_unknown():
    with pytest.raises(sched_templates.TemplateNotFound) as excinfo:
        sched_templates.get_template("nope")
    assert isinstance(excinfo.value, KeyError)
    assert "nope" in str(excinfo.value)


def test_list_templates_sorted():
    names = sched_templates.list_templates()
    assert names == sorted(names)
    assert "morning-report" in names
    assert "inbox-cleanup" in names


def test_templates_report_mentions_all():
    report = sched_templates.templates_report()
    for name in sched_templates.list_templates():
        assert name in report