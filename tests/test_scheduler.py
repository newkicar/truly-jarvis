"""scheduler 模块测试。

Seam: src.scheduler.load_schedules / resolve_save_path / _run_task / make_scheduler。
验证：JSON 配置读取（含 disabled 过滤）、save_path 前缀解析、任务执行写文件、
make_scheduler 注册 job。用 fake agent 不触网。
"""
import json

from apscheduler.schedulers.background import BackgroundScheduler

from src import scheduler
from tests.conftest import make_fake_config


def _write_schedule(sdir, name, data):
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_load_schedules_filters_disabled(tmp_path):
    cfg = make_fake_config(tmp_path)
    _write_schedule(cfg.schedules_dir, "a.json", {"id": "a", "task": "t", "cron": "0 8 * * *"})
    _write_schedule(cfg.schedules_dir, "b.json", {"id": "b", "task": "t", "enabled": False})

    tasks = scheduler.load_schedules(cfg.schedules_dir)
    assert [t["id"] for t in tasks] == ["a"]


def test_load_schedules_skips_example_templates(tmp_path):
    """*.example.json 是共享模板，不应被当作真实任务加载。"""
    cfg = make_fake_config(tmp_path)
    _write_schedule(cfg.schedules_dir, "real.json", {"id": "real", "task": "t", "cron": "0 8 * * *"})
    # 即使 example 里 enabled: true，也应被跳过
    _write_schedule(cfg.schedules_dir, "demo.example.json", {"id": "demo", "task": "t", "enabled": True})

    tasks = scheduler.load_schedules(cfg.schedules_dir)
    assert [t["id"] for t in tasks] == ["real"]


def test_load_schedules_requires_id_and_task(tmp_path):
    cfg = make_fake_config(tmp_path)
    _write_schedule(cfg.schedules_dir, "bad.json", {"cron": "0 8 * * *"})
    try:
        scheduler.load_schedules(cfg.schedules_dir)
        assert False, "应当抛 ScheduleConfigError"
    except scheduler.ScheduleConfigError:
        pass


def test_resolve_save_path_inbox_only(tmp_path):
    cfg = make_fake_config(tmp_path)
    assert scheduler.resolve_save_path(cfg, "vault:Inbox/") == (cfg.vault_path / "Inbox").resolve()


def test_resolve_save_path_workspace_ok(tmp_path):
    """工单 10：save_path 放开，workspace:<相对路径> 指向项目根。"""
    cfg = make_fake_config(tmp_path)
    assert scheduler.resolve_save_path(cfg, "workspace:out/") == (cfg.project_root / "out").resolve()


def test_resolve_save_path_rejects_non_inbox_vault(tmp_path):
    """工单 10：非可写区（Inbox / Reports 之外）的 vault 路径仍拒绝，文案改「可写区」。"""
    cfg = make_fake_config(tmp_path)
    try:
        scheduler.resolve_save_path(cfg, "vault:Notes/")
        assert False, "应当拒绝非可写区的 vault save_path"
    except scheduler.ScheduleConfigError as e:
        assert "可写区" in str(e)


def test_load_schedules_rejects_bad_save_path(tmp_path):
    cfg = make_fake_config(tmp_path)
    _write_schedule(
        cfg.schedules_dir,
        "bad.json",
        {"id": "bad", "task": "t", "cron": "0 8 * * *", "save_path": "vault:Notes/"},
    )
    try:
        scheduler.load_schedules(cfg.schedules_dir)
        assert False, "应当拒绝非 Inbox save_path"
    except scheduler.ScheduleConfigError as e:
        assert "可写区" in str(e)


def test_run_task_writes_file(tmp_path):
    cfg = make_fake_config(tmp_path)

    class FakeAgent:
        def invoke(self, input, config=None):
            return {"messages": [type("M", (), {"type": "ai", "content": "调研结果正文"})()]}

    task = {
        "id": "t1",
        "task": "调研 X",
        "save_path": "vault:Inbox/",
        "requirements": "输出中文",
    }
    scheduler._run_task(FakeAgent(), cfg, task)
    files = list((cfg.vault_path / "Inbox").glob("t1-*.md"))
    assert len(files) == 1
    assert "调研结果正文" in files[0].read_text(encoding="utf-8")


def test_run_task_cleans_own_thread(tmp_path):
    cfg = make_fake_config(tmp_path)
    deleted = []

    class FakeCheckpointer:
        def delete_thread(self, thread_id):
            deleted.append(thread_id)

    class FakeAgent:
        checkpointer = FakeCheckpointer()

        def invoke(self, input, config=None):
            return {"messages": [type("M", (), {"type": "ai", "content": "正文"})()]}

    task = {"id": "cleanme", "task": "调研 X", "save_path": "vault:Inbox/"}
    scheduler._run_task(FakeAgent(), cfg, task)
    assert deleted == ["sched-cleanme"]


def test_make_scheduler_registers_jobs(tmp_path):
    cfg = make_fake_config(tmp_path)
    _write_schedule(cfg.schedules_dir, "a.json", {"id": "a", "task": "t", "cron": "0 8 * * *"})
    sched = scheduler.make_scheduler(object(), cfg)
    assert isinstance(sched, BackgroundScheduler)
    assert sched.get_job("javis-a") is not None


def test_register_jobs_returns_list(tmp_path):
    cfg = make_fake_config(tmp_path)
    _write_schedule(cfg.schedules_dir, "a.json", {"id": "a", "task": "t", "cron": "0 8 * * *"})
    _write_schedule(cfg.schedules_dir, "b.json", {"id": "b", "task": "t", "cron": "0 8 * * *"})
    sched = scheduler.make_scheduler(object(), cfg)
    reg = scheduler.register_jobs(sched, object(), cfg)
    assert sched.get_job("javis-a") is not None
    assert sched.get_job("javis-b") is not None
    assert len(reg) == 2
    assert "a" in reg[0] and "b" in reg[1]


def test_reload_schedules_replaces_cron(tmp_path):
    from datetime import datetime, timezone

    cfg = make_fake_config(tmp_path)
    _write_schedule(cfg.schedules_dir, "a.json", {"id": "a", "task": "t", "cron": "*/1 * * * *"})
    sched = scheduler.make_scheduler(object(), cfg)
    # 固定基准时间（不用系统时间）：系统时刻落入 07:59:00–08:00:00 窗口时，
    # */1 的下次触发与每日 08:00 的下次触发重合（均为当日 08:00:00），
    # 断言 before != after 会随跑测时刻 flaky（CI 2026-10-21 08:00 UTC，run 39565743926 即此红）。
    now = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
    before = sched.get_job("javis-a").trigger.get_next_fire_time(None, now)

    _write_schedule(cfg.schedules_dir, "a.json", {"id": "a", "task": "t", "cron": "0 8 * * *"})
    msg = scheduler.reload_schedules(sched, object(), cfg)
    after = sched.get_job("javis-a").trigger.get_next_fire_time(None, now)
    assert before != after
    assert "已重载" in msg
    assert "a" in msg


def test_run_task_error_writes_error_marker(tmp_path, monkeypatch):
    cfg = make_fake_config(tmp_path)
    monkeypatch.setattr(scheduler, "RUN_RETRY_DELAY_S", 0)  # 工单 06：失败重试不睡眠

    class BoomAgent:
        def invoke(self, input, config=None):
            raise RuntimeError("网络失败")

    task = {"id": "err", "task": "调研 X", "save_path": "vault:Inbox/"}
    try:
        scheduler._run_task(BoomAgent(), cfg, task)
        assert False, "应当抛异常"
    except RuntimeError:
        pass
    err_files = list((cfg.vault_path / "Inbox").glob("err-*.error.md"))
    assert len(err_files) == 1
    assert "网络失败" in err_files[0].read_text(encoding="utf-8")


def test_describe_cron():
    assert scheduler.describe_cron("0 8 * * *") == "每天 08:00"
    assert scheduler.describe_cron("*/5 * * * *") == "每 5 分钟"
    assert scheduler.describe_cron("30 14 * * *") == "每天 14:30"
    assert scheduler.describe_cron("0 */2 * * *") == "每 2 小时"
    assert scheduler.describe_cron("0 0 */2 * *") == "每 2 天"
    assert scheduler.describe_cron("0 8 * * 1") == "0 8 * * 1"

def test_resolve_save_path_vault_without_kb_raises(tmp_path):
    """知识库未配置时，vault: 保存路径明确报错（不静默崩溃）。"""
    import dataclasses

    cfg = dataclasses.replace(make_fake_config(tmp_path), vault_path=None)
    try:
        scheduler.resolve_save_path(cfg, "vault:Inbox/")
        assert False, "应当抛 ScheduleConfigError"
    except scheduler.ScheduleConfigError as e:
        assert "knowledge_base" in str(e)


def test_make_scheduler_registers_dream_job(tmp_path):
    cfg = make_fake_config(tmp_path)
    sched = scheduler.make_scheduler(object(), cfg)
    try:
        assert sched.get_job("javis-dream") is not None
    finally:
        try:
            sched.shutdown(wait=False)
        except Exception:
            pass


def test_register_dream_job_disabled_removes_job(tmp_path):
    import dataclasses

    cfg = dataclasses.replace(make_fake_config(tmp_path), dream={"enabled": False})
    sched = BackgroundScheduler()
    try:
        text = scheduler.register_dream_job(sched, object(), make_fake_config(tmp_path))
        assert "dream" in text  # 先注册
        assert sched.get_job("javis-dream") is not None
        text2 = scheduler.register_dream_job(sched, object(), cfg)
        assert text2 == "dream: 已停用"
        assert sched.get_job("javis-dream") is None
    finally:
        try:
            sched.shutdown(wait=False)
        except Exception:
            pass


def test_register_dream_job_disabled_no_existing_job(tmp_path):
    import dataclasses

    cfg = dataclasses.replace(make_fake_config(tmp_path), dream={"enabled": False})
    sched = BackgroundScheduler()
    try:
        # 无既有 job → JobLookupError 容忍，不抛
        assert scheduler.register_dream_job(sched, object(), cfg) == "dream: 已停用"
    finally:
        try:
            sched.shutdown(wait=False)
        except Exception:
            pass


def test_register_dream_job_bad_cron(tmp_path):
    import dataclasses

    cfg = dataclasses.replace(make_fake_config(tmp_path), dream={"cron": "not a cron"})
    sched = BackgroundScheduler()
    try:
        text = scheduler.register_dream_job(sched, object(), cfg)
        assert "cron 表达式无效" in text
        assert sched.get_job("javis-dream") is None
    finally:
        try:
            sched.shutdown(wait=False)
        except Exception:
            pass


def test_reload_schedules_reregisters_dream(tmp_path):
    cfg = make_fake_config(tmp_path)
    _write_schedule(cfg.schedules_dir, "a.json", {"id": "a", "task": "t", "cron": "0 8 * * *"})
    sched = BackgroundScheduler()
    try:
        assert scheduler.make_scheduler(object(), cfg).get_job("javis-dream") is not None
        text = scheduler.reload_schedules(sched, object(), cfg)
        assert "已重载 1 个定时任务" in text
        assert "dream" in text
        assert sched.get_job("javis-dream") is not None
    finally:
        try:
            sched.shutdown(wait=False)
        except Exception:
            pass
# ---------------------------------------------------------------- on_done 完成钩子（gui bgnotify）
def test_run_task_success_calls_on_done(tmp_path):
    cfg = make_fake_config(tmp_path)

    class FakeAgent:
        def invoke(self, input, config=None):
            return {"messages": [type("M", (), {"type": "ai", "content": "正文"})()]}

    calls = []
    task = {"id": "t1", "task": "调研 X", "save_path": "vault:Inbox/"}
    scheduler._run_task(FakeAgent(), cfg, task, on_done=lambda *a: calls.append(a))
    assert len(calls) == 1
    got_task, ok, detail, status = calls[0]
    assert got_task is task
    assert ok is True
    assert status == "ok"  # 工单 10：成功通知三态 status
    md = list((cfg.vault_path / "Inbox").glob("t1-*.md"))
    assert len(md) == 1 and detail == str(md[0])


def test_run_task_failure_calls_on_done_then_raises(tmp_path, monkeypatch):
    cfg = make_fake_config(tmp_path)
    monkeypatch.setattr(scheduler, "RUN_RETRY_DELAY_S", 0)  # 工单 06：失败重试不睡眠

    class BoomAgent:
        def invoke(self, input, config=None):
            raise RuntimeError("网络失败")

    calls = []
    task = {"id": "err", "task": "调研 X", "save_path": "vault:Inbox/"}
    try:
        scheduler._run_task(BoomAgent(), cfg, task, on_done=lambda *a: calls.append(a))
        assert False, "应当抛异常"
    except RuntimeError:
        pass
    assert len(calls) == 1
    got_task, ok, detail, status = calls[0]
    assert got_task is task
    assert ok is False
    assert status == "failed"  # 工单 10：失败通知三态 status
    err_files = list((cfg.vault_path / "Inbox").glob("err-*.error.md"))
    assert len(err_files) == 1 and detail == str(err_files[0])


def test_run_task_on_done_exception_swallowed(tmp_path, monkeypatch):
    cfg = make_fake_config(tmp_path)
    monkeypatch.setattr(scheduler, "RUN_RETRY_DELAY_S", 0)  # 工单 06：失败重试不睡眠

    class FakeAgent:
        def invoke(self, input, config=None):
            return {"messages": [type("M", (), {"type": "ai", "content": "正文"})()]}

    class BoomAgent:
        def invoke(self, input, config=None):
            raise RuntimeError("boom")

    def bad_hook(*a):
        raise OSError("通知钩子炸了")

    task = {"id": "ok", "task": "t", "save_path": "vault:Inbox/"}
    scheduler._run_task(FakeAgent(), cfg, task, on_done=bad_hook)  # 钩子异常不影响成功
    assert len(list((cfg.vault_path / "Inbox").glob("ok-*.md"))) == 1

    task2 = {"id": "fail", "task": "t", "save_path": "vault:Inbox/"}
    try:
        scheduler._run_task(BoomAgent(), cfg, task2, on_done=bad_hook)
        assert False, "应当抛 RuntimeError"
    except RuntimeError:
        pass
    assert len(list((cfg.vault_path / "Inbox").glob("fail-*.error.md"))) == 1


def test_make_scheduler_threads_on_done(tmp_path):
    cfg = make_fake_config(tmp_path)
    _write_schedule(cfg.schedules_dir, "a.json", {"id": "a", "task": "t", "cron": "0 8 * * *"})
    hook = lambda *a: None  # noqa: E731
    sched = scheduler.make_scheduler(object(), cfg, on_done=hook)
    try:
        assert sched.get_job("javis-a").args[-1] is hook
    finally:
        try:
            sched.shutdown(wait=False)
        except Exception:
            pass


def test_make_scheduler_default_on_done_none(tmp_path):
    """on_done 缺省 None（CLI/TUI 不传 hook → 零开销回归）。"""
    cfg = make_fake_config(tmp_path)
    _write_schedule(cfg.schedules_dir, "a.json", {"id": "a", "task": "t", "cron": "0 8 * * *"})
    sched = scheduler.make_scheduler(object(), cfg)
    try:
        assert sched.get_job("javis-a").args[3] is None
    finally:
        try:
            sched.shutdown(wait=False)
        except Exception:
            pass
