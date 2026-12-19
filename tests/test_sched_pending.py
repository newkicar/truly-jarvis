"""#217 pending 审批生命周期测试：pending 去重堆积治理 / 处置入口 / 重启识别 + #218 save_path 目录契约。

Seams：

- src.sched_autonomy（pending 记录 JSON 读写 + runs.jsonl skipped 终态行）
- src.scheduler._run_task（内核：proxy 中断 → pending；已有 pending → skipped 合并）
- src.scheduler.pending_report / dispose_pending（/sched-pending 处置入口）
- src.scheduler.validate_schedule_save_path / resolve_save_path（#218 目录契约）

纪律：全部自建目录（禁 tmp_path——本机 pytest 基 temp 目录 WinError 5 中毒），
目录名带 pid + 纳秒时戳避免同机并发撞名。
"""

import os
import shutil
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import sched_autonomy, scheduler
from tests.conftest import make_fake_config

# ---------------------------------------------------------------- 自建基目录


_BASES: list[Path] = []


def _new_base() -> Path:
    base = Path(tempfile.gettempdir()) / f"jarvis_sched_pend_{os.getpid()}_{time.time_ns()}"
    base.mkdir(parents=True)
    (base / "schedules").mkdir()
    _BASES.append(base)
    return base


@pytest.fixture(autouse=True)
def _cleanup_bases():
    yield
    for base in _BASES:
        shutil.rmtree(base, ignore_errors=True)
    _BASES.clear()


# ---------------------------------------------------------------- 测试替身


class FakeCheckpointer:
    """线程键控内存 checkpoint：delete_thread 真实删除对应 state（#217，防删后假阳性读取）。"""

    def __init__(self, states: dict | None = None) -> None:
        self.states: dict[str, object] = dict(states or {})
        self.deleted: list[str] = []

    def delete_thread(self, thread_id: str) -> None:
        self.deleted.append(thread_id)
        self.states.pop(thread_id, None)

    def get_state(self, cfg):  # noqa: ANN001
        return self.states.get((cfg or {}).get("configurable", {}).get("thread_id"))


class FakeAgent:
    """results = 脚本化 invoke 序列（>1 条逐次弹出，单条恒定返回）。"""

    def __init__(self, results, checkpointer=None, permission_state=None):
        self.results = list(results)
        self.checkpointer = checkpointer
        if permission_state is not None:
            self.permission_state = permission_state
        self.calls: list = []

    def invoke(self, input, config=None):  # noqa: ANN001, A002
        self.calls.append(input)
        if len(self.results) > 1:
            return self.results.pop(0)
        return self.results[0]


def _ai_result(body: str = "产物正文") -> dict:
    return {"messages": [type("M", (), {"type": "ai", "content": body})()]}


def _interrupt_result(names: tuple[str, ...] = ("execute",)) -> dict:
    items = tuple(
        SimpleNamespace(
            value={
                "action_requests": [
                    {"name": n, "args": {"command": "curl https://example.com"}} for n in names
                ]
            }
        )
        for _ in range(1)
    )
    return {"__interrupt__": items, "messages": []}


def _snap(names: tuple[str, ...]) -> SimpleNamespace:
    """checkpoint 快照（中断仍挂）：SimpleNamespace(interrupts=[...])。"""
    return SimpleNamespace(
        interrupts=[
            SimpleNamespace(value={"action_requests": [{"name": n} for n in names]})
        ]
    )


def _task(autonomy: str | None = None, tid: str = "t1") -> dict:
    t = {"id": tid, "task": "调研 X", "save_path": "vault:Inbox/", "requirements": "输出中文"}
    if autonomy is not None:
        t["autonomy"] = autonomy
    return t


def _seed_verdict(state: dict, tid: str, ts: str = "2026-12-12T08:00:01+00:00") -> dict:
    """往 state 的 N 档流水线裁决桶塞一条完整记录（模拟 invoke 期间写入）。"""
    from src import proxy_reviewer

    rec = {
        "ts": ts,
        "tool": "execute",
        "outcome": "deny",
        "verdict": "unsafe",
        "reasoning": "触碰敏感路径",
        "confidence": "high",
        "risk_class": "D",
        "note": "AI 裁决",
        "cmd": "rm -rf /tmp/x",
        "fingerprint": "fp-1",
        "thread_id": tid,
        "task_id": "t1",
        "cache_hit": False,
        "ai_used": True,
    }
    state.setdefault(proxy_reviewer._PIPELINE_DECISIONS_KEY, {}).setdefault(tid, {})[
        rec["fingerprint"]
    ] = rec
    return rec


# =================== 一、pending 记录层（sched_autonomy） ====================


def test_pending_record_roundtrip_and_run_statuses():
    """write/read/list/clear roundtrip + 坏 JSON 读 fail-closed + skipped 入 RUN_STATUSES。"""
    base = _new_base()
    sdir = base / "schedules"
    sched_autonomy.write_pending_record(sdir, "t1", "sched-t1", "vault:Inbox/", "proxy",
                                       names="execute,write_file")
    rec = sched_autonomy.read_pending_record(sdir, "t1")
    assert rec is not None
    assert list(rec.keys()) == list(sched_autonomy.PENDING_KEYS)
    assert rec["task_id"] == "t1" and rec["thread_id"] == "sched-t1"
    assert rec["save_path"] == "vault:Inbox/" and rec["autonomy"] == "proxy"
    assert rec["names"] == "execute,write_file" and rec["ts"]  # ts 缺省自动填
    # #243：坏 JSON → 读端 fail-closed 上抛（不再静默 None；原文件原样保留）
    (sdir / "t2.pending").write_text("{broken", encoding="utf-8")
    with pytest.raises(sched_autonomy.PendingRecordCorrupt, match="t2"):
        sched_autonomy.read_pending_record(sdir, "t2")
    assert (sdir / "t2.pending").read_text(encoding="utf-8") == "{broken"
    sched_autonomy.write_pending_record(sdir, "t3", "sched-t3", "", "strict")
    assert sched_autonomy.read_pending_record(sdir, "t3")["names"] == ""
    assert "skipped" in sched_autonomy.RUN_STATUSES  # 残留改动衔接
    recs = sched_autonomy.list_pending(sdir)
    assert [r["task_id"] for r in recs] == ["t1", "t2", "t3"]  # 损坏项隔离列出
    assert recs[1] == {"task_id": "t2", "corrupt": True}
    assert sched_autonomy.clear_pending_record(sdir, "t3") is True
    assert sched_autonomy.read_pending_record(sdir, "t3") is None
    assert sched_autonomy.clear_pending_record(sdir, "no-such") is True  # 幂等



def test_pending_report_lists_disk_records():
    """重启识别：pending_report 纯磁盘列出待处置运行（两条记录 + 空态文案）。"""
    base = _new_base()
    cfg = make_fake_config(base)
    sched_autonomy.write_pending_record(cfg.schedules_dir, "t1", "sched-t1",
                                        "vault:Inbox/", "proxy", names="execute")
    sched_autonomy.write_pending_record(cfg.schedules_dir, "t2", "sched-t2",
                                        "workspace:out/", "proxy+review",
                                        names="write_file,delete")
    report = scheduler.pending_report(cfg)
    assert "待审批定时运行 2 条" in report
    assert "t1" in report and "t2" in report
    assert "execute" in report and "write_file,delete" in report
    assert "/sched-pending" in report  # 处置入口可发现
    base2 = _new_base()
    assert "无待处置 pending 定时运行" in scheduler.pending_report(make_fake_config(base2))


# =================== 二、#218 save_path 目录契约 ====================


def test_save_path_file_like_rejected():
    """文件形输入（末段扩展名且无尾斜杠）→ 拒绝 + 清晰反馈；含点目录名尾斜杠放行。"""
    with pytest.raises(scheduler.ScheduleConfigError, match="输出目录"):
        scheduler.validate_schedule_save_path("out/report.md")
    with pytest.raises(scheduler.ScheduleConfigError, match="输出目录"):
        scheduler.validate_schedule_save_path("out.v1")
    scheduler.validate_schedule_save_path("out.v1/")  # 含点目录 + 尾斜杠 = 合法目录
    scheduler.validate_schedule_save_path("vault:Inbox/")
    scheduler.validate_schedule_save_path("workspace:out/report/")


def test_save_path_existing_file_rejected():
    """save_path 指向已存在文件 → ScheduleConfigError 明确报错（不武断按扩展名推断）。"""
    base = _new_base()
    cfg = make_fake_config(base)
    (base / "out").write_text("x", encoding="utf-8")
    with pytest.raises(scheduler.ScheduleConfigError, match="已存在的文件"):
        scheduler.resolve_save_path(cfg, "out/")


def test_validate_task_data_rejects_file_save_path():
    """任务 JSON 校验同走目录契约（面板保存 / 自然语言解析共用）。"""
    with pytest.raises(scheduler.ScheduleConfigError):
        scheduler.validate_task_data(
            {"id": "t1", "task": "x", "cron": "0 8 * * *", "save_path": "out/report.md"}
        )


def test_nl_prompt_documents_dir_contract():
    """自然语言建任务提示词 + 预览文案明示目录语义（#218 契约面）。"""
    from src import schedule_nl

    assert "输出目录" in schedule_nl._SYSTEM_PROMPT
    assert "文件形路径拒绝" in schedule_nl._SYSTEM_PROMPT
    data = {"id": "x", "task": "t", "cron": "0 8 * * *", "save_path": "out/"}
    assert "输出目录" in schedule_nl.preview_text(data)


# =================== 三、内核三档矩阵（strict / proxy / proxy+review） ====================


def test_proxy_interrupt_writes_pending_record_and_run_row():
    """proxy 中断 → pending（记录 + pending 终态 runs 行 + on_done 通知），不 raise。"""
    base = _new_base()
    cfg = make_fake_config(base)
    task = _task()  # 缺省 proxy
    cp = FakeCheckpointer({"sched-t1": _snap(("execute",))})
    agent = FakeAgent([_interrupt_result()], checkpointer=cp, permission_state={})
    calls: list = []
    scheduler._run_task(agent, cfg, task, on_done=lambda *a: calls.append(a))
    assert len(agent.calls) == 1
    assert len(calls) == 1
    t, ok, path, status = calls[0]
    assert t is task and ok is False and status == "pending"
    assert Path(path).is_file() and Path(path).name.endswith(".pending.md")
    assert "execute" in Path(path).read_text(encoding="utf-8")
    # pending 记录落盘（重启识别数据源）
    rec = sched_autonomy.read_pending_record(cfg.schedules_dir, "t1")
    assert rec is not None and rec["thread_id"] == "sched-t1" and rec["names"] == "execute"
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "t1")
    assert [r["status"] for r in rows] == ["pending"]
    # #217：pending = 可恢复暂停，中断不再清线程（approve 断点恢复依赖 checkpoint）
    assert cp.deleted == [] and cp.states.get("sched-t1") is not None


def test_proxy_review_interrupt_writes_review_row():
    """proxy+review：pending 同落，AI 裁决行再追加 reviews.jsonl（三档区分）。"""
    base = _new_base()
    cfg = make_fake_config(base)
    task = _task(autonomy="proxy+review")
    state = {}
    _seed_verdict(state, "sched-t1")
    agent = FakeAgent([_interrupt_result()], checkpointer=FakeCheckpointer(), permission_state=state)
    calls: list = []
    scheduler._run_task(agent, cfg, task, on_done=lambda *a: calls.append(a))
    assert calls and calls[0][3] == "pending"
    assert sched_autonomy.read_pending_record(cfg.schedules_dir, "t1") is not None
    reviews = sched_autonomy.read_reviews(cfg.schedules_dir, "t1")
    assert len(reviews) == 1
    assert reviews[0]["verdict"] == "unsafe"  # AI 判定字段进审计行


def test_strict_interrupt_fails_without_pending_record():
    """strict：中断 = failed 终态行（无 pending 记录）；下一 tick 重新尝试（不堆积）。"""
    base = _new_base()
    cfg = make_fake_config(base)
    task = _task(autonomy="strict")
    agent = FakeAgent([_interrupt_result()], checkpointer=FakeCheckpointer(), permission_state={})
    with pytest.raises(RuntimeError):
        scheduler._run_task(agent, cfg, task)
    assert sched_autonomy.read_pending_record(cfg.schedules_dir, "t1") is None
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "t1")
    assert [r["status"] for r in rows] == ["failed"]
    # 无 pending 记录 → 下一 tick 照常重新 invoke（failed 终态，不锁死任务）
    with pytest.raises(RuntimeError):
        scheduler._run_task(agent, cfg, task)
    assert len(agent.calls) == 2


# =================== 四、重复触发治理（去重钩子） ====================


def test_duplicate_ticks_skip_without_piling_up():
    """已有 pending 时后续 cron tick 合并/跳过：skipped 终态行 + agent 零调用，不堆积。"""
    base = _new_base()
    cfg = make_fake_config(base)
    task = _task()
    agent = FakeAgent([_interrupt_result()], checkpointer=FakeCheckpointer(), permission_state={})
    calls: list = []
    # 第 1 tick：中断 → pending
    scheduler._run_task(agent, cfg, task, on_done=lambda *a: calls.append(a))
    assert sched_autonomy.read_pending_record(cfg.schedules_dir, "t1") is not None
    # 第 2/3/4 tick：合并入既有 pending（skipped 行），agent 调用数不增
    for _ in range(3):
        calls.clear()
        scheduler._run_task(agent, cfg, task, on_done=lambda *a: calls.append(a))
        t, ok, detail, status = calls[0]
        assert status == "skipped" and ok is False
        assert "合并入既有 pending" in detail
    assert len(agent.calls) == 1  # 后续 tick 零 agent 调用
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "t1")
    assert [r["status"] for r in rows] == ["pending", "skipped", "skipped", "skipped"]
    assert len(list(cfg.schedules_dir.glob("*.pending"))) == 1  # 磁盘只有一条 pending 记录


def test_run_task_now_dedups_pending():
    """立即运行（run_task_now）同走内核去重：已有 pending → skipped 行，不重跑 agent。"""
    base = _new_base()
    cfg = make_fake_config(base)
    task = _task(tid="t9")
    agent = FakeAgent([_interrupt_result()], checkpointer=FakeCheckpointer(), permission_state={})
    th1 = scheduler.run_task_now(agent, cfg, task)
    th1.join(timeout=30)
    assert sched_autonomy.read_pending_record(cfg.schedules_dir, "t9") is not None
    th2 = scheduler.run_task_now(agent, cfg, task)
    th2.join(timeout=30)
    assert len(agent.calls) == 1
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "t9")
    assert [r["status"] for r in rows] == ["pending", "skipped"]


# =================== 五、处置入口（dispose_pending） ====================


def test_dispose_reject_and_cancel_terminate(monkeypatch):
    """reject/cancel：skipped 终态行 + 记录清除 + 终态线程清理（#217）；不调 agent 重放。"""
    base = _new_base()
    cfg = make_fake_config(base)
    sdir = cfg.schedules_dir
    cp = FakeCheckpointer({"sched-t1": _snap(("execute",))})
    agent = FakeAgent([], checkpointer=cp)
    monkeypatch.setattr(scheduler.sched_goals, "should_retain_thread",
                       lambda task_id, goals_path=None: False)
    sched_autonomy.write_pending_record(sdir, "t1", "sched-t1", "vault:Inbox/", "proxy",
                                       names="execute")
    msg = scheduler.dispose_pending(agent, cfg, "t1", "reject")
    assert "拒绝终结" in msg and "无副作用" in msg
    assert sched_autonomy.read_pending_record(sdir, "t1") is None
    rows = sched_autonomy.read_runs(sdir, "t1")
    assert [r["status"] for r in rows] == ["skipped"] and "reject" in rows[0]["error"]
    assert agent.calls == []  # 拒绝后不继续、不重放
    assert cp.deleted == ["sched-t1"]  # #217：终态清理线程（retain 门控 → 清）
    # cancel 同族（显式取消语义）
    sched_autonomy.write_pending_record(sdir, "t1", "sched-t1", "vault:Inbox/", "proxy")
    cp.states["sched-t1"] = _snap(("execute",))
    msg = scheduler.dispose_pending(agent, cfg, "t1", "cancel")
    assert "取消终结" in msg
    assert sched_autonomy.read_pending_record(sdir, "t1") is None
    assert [r["status"] for r in sched_autonomy.read_runs(sdir, "t1")] == ["skipped", "skipped"]
    assert cp.deleted == ["sched-t1", "sched-t1"]  # 两次终态各清一次
    # 无记录处置 → 明确反馈（含当前盘点）
    msg = scheduler.dispose_pending(agent, cfg, "t9", "reject")
    assert "无 pending 记录" in msg


def test_dispose_approve_no_snapshot_keeps_record():
    """重启无快照（checkpointer.get_state → None）：诚实提示，不自动放行，记录保留。"""
    base = _new_base()
    cfg = make_fake_config(base)
    sdir = cfg.schedules_dir
    sched_autonomy.write_pending_record(sdir, "t1", "sched-t1", "vault:Inbox/", "proxy",
                                       names="execute")
    agent = FakeAgent([], checkpointer=FakeCheckpointer(), permission_state={})
    msg = scheduler.dispose_pending(agent, cfg, "t1", "approve")
    assert "不自动放行" in msg and "记录保留" in msg
    assert agent.calls == []  # 无快照不 resume（审批 floor 完整）
    assert sched_autonomy.read_pending_record(sdir, "t1") is not None


def test_dispose_approve_resumes_and_writes_artifact(monkeypatch):
    """checkpoint 完整 + 中断仍挂 → Command(resume) 断点续跑；产物落 save_path 目录。"""
    base = _new_base()
    cfg = make_fake_config(base)
    sdir = cfg.schedules_dir
    sched_autonomy.write_pending_record(sdir, "t1", "sched-t1", "vault:Inbox/", "proxy",
                                       names="execute")
    cp = FakeCheckpointer({"sched-t1": _snap(("execute",))})
    agent = FakeAgent([_ai_result()], checkpointer=cp, permission_state={})
    monkeypatch.setattr(scheduler.sched_goals, "should_retain_thread",
                       lambda task_id, goals_path=None: False)
    msg = scheduler.dispose_pending(agent, cfg, "t1", "approve")
    assert "审批恢复成功" in msg
    # resume = 全 approve，决策条数 = 快照 action_requests 总数（不重放已完成副作用）
    assert len(agent.calls) == 1
    assert agent.calls[0].resume["decisions"] == [{"type": "approve"}]
    # pending 记录已清 + 产物写 save_path 目录（t1-<stamp>.md）
    assert sched_autonomy.read_pending_record(sdir, "t1") is None
    arts = list((cfg.vault_path / "Inbox").glob("t1-*.md"))
    assert len(arts) == 1 and "产物正文" in arts[0].read_text(encoding="utf-8")
    rows = sched_autonomy.read_runs(sdir, "t1")
    assert rows[-1]["status"] == "ok"
    # #256 CI 修复：Windows 上 8.3 短/长名与盘符大小写使同一文件的 str 形式可不同
    # （GitHub runner 实证 RUNNER~1 vs runneradmin；本机实证 JADE45~1 vs uida0712：
    # 短名形式 str 包含为 False、os.path.samefile 为 True）；改为文件同一性断言，
    # 钉「runs ok 行 error 字段记录的就是该产物文件本身」，形式无关、对不同文件仍失败。
    assert os.path.samefile(rows[-1]["error"], arts[0])
    assert "sched-t1" in cp.deleted  # 非目标任务 → 线程清理


def test_dispose_approve_still_pending_rewrites_record():
    """恢复后仍有 HITL 中断 → 再次 pending：记录 names/ts 更新 + pending 行，不假成功。"""
    base = _new_base()
    cfg = make_fake_config(base)
    sdir = cfg.schedules_dir
    sched_autonomy.write_pending_record(sdir, "t1", "sched-t1", "vault:Inbox/", "proxy",
                                       names="execute")
    cp = FakeCheckpointer({"sched-t1": _snap(("execute",))})
    agent = FakeAgent([_interrupt_result(("write_file",))], checkpointer=cp, permission_state={})
    msg = scheduler.dispose_pending(agent, cfg, "t1", "approve")
    assert "再次 pending" in msg and "write_file" in msg
    rec = sched_autonomy.read_pending_record(sdir, "t1")
    assert rec is not None and rec["names"] == "write_file"
    rows = sched_autonomy.read_runs(sdir, "t1")
    assert rows[-1]["status"] == "pending"


def test_pending_approve_full_lifecycle(monkeypatch):
    """#217 全生命周期：中断 pending 保留线程 → approve 断点恢复 → 终态清理。

    ① _run_task 中断 → pending：记录落盘、线程保留（旧代码此步清线程 → RED 回归钉）；
    ② dispose approve：resume 决策 = 快照中断数、产物落 Inbox、pending 清除、线程终态清理。
    """
    base = _new_base()
    cfg = make_fake_config(base)
    sdir = cfg.schedules_dir
    task = _task()
    cp = FakeCheckpointer({"sched-t1": _snap(("execute",))})
    agent = FakeAgent([_interrupt_result(), _ai_result()], checkpointer=cp, permission_state={})
    calls: list = []
    # ① 中断 → pending：线程保留（清理只在 dispose 终态路径）
    scheduler._run_task(agent, cfg, task, on_done=lambda *a: calls.append(a))
    assert calls[0][3] == "pending"
    assert sched_autonomy.read_pending_record(sdir, "t1") is not None
    assert cp.deleted == [] and cp.states.get("sched-t1") is not None
    # ② approve 断点恢复（retain 门控 → 终态清理）
    monkeypatch.setattr(scheduler.sched_goals, "should_retain_thread",
                       lambda task_id, goals_path=None: False)
    msg = scheduler.dispose_pending(agent, cfg, "t1", "approve")
    assert "审批恢复成功" in msg
    assert len(agent.calls) == 2
    assert agent.calls[1].resume["decisions"] == [{"type": "approve"}]
    assert sched_autonomy.read_pending_record(sdir, "t1") is None
    # 产物 = t1-<stamp>.md（§① 的 .pending.md 标记不算产物）
    arts = [a for a in (cfg.vault_path / "Inbox").glob("t1-*.md") if not a.name.endswith(".pending.md")]
    assert len(arts) == 1 and "产物正文" in arts[0].read_text(encoding="utf-8")
    rows = sched_autonomy.read_runs(sdir, "t1")
    assert [r["status"] for r in rows] == ["pending", "ok"]
    assert cp.deleted == ["sched-t1"]  # approve 成功 = 终态，线程清理


# =================== 六、命令面（/sched-pending） ====================


def test_dispatch_sched_pending_command(monkeypatch):
    """/sched-pending list/reject/approve 命令分发（load_config 打桩到自建 cfg）。"""
    import src.config

    base = _new_base()
    cfg = make_fake_config(base)
    sdir = base / "schedules"
    sched_autonomy.write_pending_record(sdir, "t1", "sched-t1", "vault:Inbox/", "proxy",
                                       names="execute")
    monkeypatch.setattr(src.config, "load_config", lambda: cfg)
    from src import commands

    text, _, _ = commands.dispatch_command(None, "t", "/sched-pending")
    assert "待审批定时运行 1 条" in text and "t1" in text and "用法" in text
    text, _, _ = commands.dispatch_command(None, "t", "/sched-pending list")
    assert "t1" in text
    text, _, _ = commands.dispatch_command(None, "t", "/sched-pending reject t1")
    assert "拒绝终结" in text
    assert sched_autonomy.read_pending_record(sdir, "t1") is None
    # approve 无运行 agent → 诚实提示（记录保留，不自动放行）
    sched_autonomy.write_pending_record(sdir, "t1", "sched-t1", "vault:Inbox/", "proxy")
    text, _, _ = commands.dispatch_command(None, "t", "/sched-pending approve t1")
    assert "需要运行中的 agent" in text
    assert sched_autonomy.read_pending_record(sdir, "t1") is not None


# =================== 七、#243 原子持久化 + 损坏 fail-closed ====================


def _refuse_fsync(*_a, **_k):
    raise OSError("fsync 拒绝（注入）")


def _refuse_unlink(self, *a, **k):
    raise OSError("unlink 拒绝（注入）")


def test_pending_write_failure_raises_explicit(monkeypatch):
    """#243 原子写：fsync 注入失败 → 显式 PendingRecordError；不留半写记录/旁路文件。"""
    base = _new_base()
    sdir = base / "schedules"
    monkeypatch.setattr("os.fsync", _refuse_fsync)
    with pytest.raises(sched_autonomy.PendingRecordError, match="t1"):
        sched_autonomy.write_pending_record(sdir, "t1", "sched-t1", "vault:Inbox/", "proxy")
    assert not (sdir / "t1.pending").exists()
    assert list(sdir.glob("*.tmp-*")) == []


def test_pending_write_failure_kernel_marks_failed(monkeypatch):
    """#243 kernel 语义：记录写失败 → HitlInterruptError 快失败（不重试/不 sleep），
    failed 终态行 + on_done failed；不宣称 pending 成功。"""
    base = _new_base()
    cfg = make_fake_config(base)
    agent = FakeAgent([_interrupt_result()], checkpointer=FakeCheckpointer(), permission_state={})
    calls: list = []
    monkeypatch.setattr("os.fsync", _refuse_fsync)
    with pytest.raises(scheduler.HitlInterruptError):
        scheduler._run_task(agent, cfg, _task(), on_done=lambda *a: calls.append(a))
    assert len(agent.calls) == 1
    assert sched_autonomy.read_pending_record(cfg.schedules_dir, "t1") is None
    rows = sched_autonomy.read_runs(cfg.schedules_dir, "t1")
    assert [r["status"] for r in rows] == ["failed"]
    assert len(calls) == 1 and calls[0][1] is False and calls[0][3] == "failed"


def test_corrupt_record_fails_closed():
    """#243 读端 fail-closed：损坏记录 → agent 零调用 + skipped 终态行 + 通知。"""
    base = _new_base()
    cfg = make_fake_config(base)
    sdir = cfg.schedules_dir
    sched_autonomy.write_pending_record(sdir, "t1", "sched-t1", "vault:Inbox/", "proxy")
    (sdir / "t1.pending").write_text("{broken", encoding="utf-8")
    with pytest.raises(sched_autonomy.PendingRecordCorrupt, match="t1"):
        sched_autonomy.read_pending_record(sdir, "t1")
    assert sched_autonomy.list_pending(sdir) == [{"task_id": "t1", "corrupt": True}]
    assert "记录损坏" in scheduler.pending_report(cfg)
    agent = FakeAgent([], checkpointer=FakeCheckpointer(), permission_state={})
    calls: list = []
    scheduler._run_task(agent, cfg, _task(), on_done=lambda *a: calls.append(a))
    assert agent.calls == []
    assert calls[0][3] == "skipped" and "损坏" in calls[0][2]
    rows = sched_autonomy.read_runs(sdir, "t1")
    assert [r["status"] for r in rows] == ["skipped"] and "损坏" in rows[0]["error"]


def test_terminate_clear_failure_keeps_record(monkeypatch):
    """#243 清除失败：reject/cancel 终态行照写但记录仍在、线程不清理、提前返回。"""
    base = _new_base()
    cfg = make_fake_config(base)
    sdir = cfg.schedules_dir
    cp = FakeCheckpointer({"sched-t1": _snap(("execute",))})
    agent = FakeAgent([], checkpointer=cp)
    monkeypatch.setattr(scheduler.sched_goals, "should_retain_thread",
                        lambda task_id, goals_path=None: False)
    monkeypatch.setattr(Path, "unlink", _refuse_unlink)
    sched_autonomy.write_pending_record(sdir, "t1", "sched-t1", "vault:Inbox/", "proxy",
                                       names="execute")
    msg = scheduler.dispose_pending(agent, cfg, "t1", "reject")
    assert "清除失败" in msg
    assert (sdir / "t1.pending").is_file()
    assert cp.deleted == []
    msg = scheduler.dispose_pending(agent, cfg, "t1", "cancel")
    assert "清除失败" in msg
    assert cp.deleted == []


def test_approve_clear_failure_honest_msg(monkeypatch):
    """#243 approve 成功尾段清除失败：产物落盘 + ok 行照写，双要素诚实文案。"""
    base = _new_base()
    cfg = make_fake_config(base)
    sdir = cfg.schedules_dir
    cp = FakeCheckpointer({"sched-t1": _snap(("execute",))})
    agent = FakeAgent([_ai_result()], checkpointer=cp, permission_state={})
    monkeypatch.setattr(scheduler.sched_goals, "should_retain_thread",
                        lambda task_id, goals_path=None: False)
    monkeypatch.setattr(Path, "unlink", _refuse_unlink)
    sched_autonomy.write_pending_record(sdir, "t1", "sched-t1", "vault:Inbox/", "proxy",
                                       names="execute")
    msg = scheduler.dispose_pending(agent, cfg, "t1", "approve")
    assert "审批恢复成功" in msg and "清除失败" in msg
    assert (sdir / "t1.pending").is_file()
    assert cp.deleted == []
    arts = [a for a in (cfg.vault_path / "Inbox").glob("t1-*.md")
            if not a.name.endswith(".pending.md")]
    assert len(arts) == 1

