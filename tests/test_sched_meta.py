"""周度元规划（工单 09，#158，#149 子任务）单测：三档判定 + plan 零任务文件写 + 批准/拒绝闭环。

纪律：自建目录（tempfile.gettempdir + pid + time_ns，不用 pytest tmp_path——
本机 WinError 5 中毒，见 AGENTS.md 已知问题）；走全局 goals 路径的用例自设
JARVIS_HOME 保确定性。
"""
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

try:
    from apscheduler.exceptions import SchedulerNotRunningError
except ModuleNotFoundError:  # APScheduler>=3.11 布局：exceptions 并入 schedulers 包
    from apscheduler.schedulers import SchedulerNotRunningError


from apscheduler.schedulers.background import BackgroundScheduler

from src import sched_autonomy, sched_meta


def _root() -> Path:
    """自建临时根（schedules/ 目录随建），调用方 finally 清。"""
    root = Path(tempfile.gettempdir()) / f"jarvis_sched_meta_{os.getpid()}_{time.time_ns()}"
    (root / "schedules").mkdir(parents=True)
    return root


def _write_task(sched: Path, tid: str, **extra) -> Path:
    data = {
        "id": tid,
        "task": f"任务 {tid}",
        "cron": "0 8 * * *",
        "save_path": "vault:Inbox/",
        "enabled": True,
    }
    data.update(extra)
    path = sched / f"{tid}.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _runs(sched: Path, tid: str, statuses: list[str], error: str = "boom") -> None:
    for s in statuses:
        status = "ok" if s == "o" else "failed"
        rec = sched_autonomy.make_run_record(tid, status, "proxy")
        if status == "failed":
            rec["error"] = error
        sched_autonomy.append_run(sched, rec)


def _write_goals(path: Path, tid: str, status: str, **extra) -> None:
    rec = {
        "thread_id": f"t-{tid}",
        "goal_id": f"g-{tid}",
        "objective": f"目标 {tid}",
        "status": status,
    }
    rec.update(extra)
    data: dict = {}
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
    data[f"sched-{tid}"] = rec
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _cleanup(root: Path) -> None:
    shutil.rmtree(root, ignore_errors=True)


def test_plan_empty_no_proposals():
    """空 schedules（无任务/无 runs/无目标）→ 0 提案。"""
    root = _root()
    try:
        props = sched_meta.plan_meta_proposals(root / "schedules", root / "goals.json")
        assert props == []
    finally:
        _cleanup(root)


def test_retire_by_failure_rate():
    """近 7 天 8 次 6 败（失败率 75%）→ retire（action op=retire, task_data None）。"""
    root = _root()
    try:
        sched = root / "schedules"
        _write_task(sched, "t1")
        _runs(sched, "t1", ["f", "f", "o", "f", "f", "o", "f", "f"])
        props = sched_meta.plan_meta_proposals(sched, root / "goals.json")
        assert len(props) == 1
        prop = props[0]
        assert prop["kind"] == "retire" and prop["task_id"] == "t1"
        assert prop["action"] == {"op": "retire", "task_data": None}
        assert "75%" in prop["reason"]
        ev = prop["evidence"]
        assert ev["total"] == 8 and ev["failed"] == 6
        assert ev["failure_rate"] == 0.75 and ev["streak"] == 2
        assert ev["last_error"] == "boom"
    finally:
        _cleanup(root)


def test_retire_by_streak():
    """连续 3 败（总次数未达 4 次阈值）→ 仍 retire（streak 优先）。"""
    root = _root()
    try:
        sched = root / "schedules"
        _write_task(sched, "t1")
        _runs(sched, "t1", ["o", "o", "f", "f", "f"])
        props = sched_meta.plan_meta_proposals(sched, root / "goals.json")
        assert len(props) == 1
        assert props[0]["kind"] == "retire"
        assert props[0]["evidence"]["streak"] == 3
        assert "连续 3 败" in props[0]["reason"]
    finally:
        _cleanup(root)


def test_disabled_task_no_proposals():
    """disabled 任务不产 retire/tune（runs 三连败也不产）。"""
    root = _root()
    try:
        sched = root / "schedules"
        _write_task(sched, "t1", enabled=False)
        _runs(sched, "t1", ["f", "f", "f"])
        props = sched_meta.plan_meta_proposals(sched, root / "goals.json")
        assert props == []
    finally:
        _cleanup(root)


def test_tune_goal_blocked_max_turns():
    """goal 任务目标 blocked（max_turns=50）→ tune：goal_max_turns 50 → 75。"""
    root = _root()
    try:
        sched = root / "schedules"
        gpath = root / "goals.json"
        _write_task(sched, "t1", goal="季度报告", goal_max_turns=50)
        _runs(sched, "t1", ["f"])
        _write_goals(gpath, "t1", "blocked", max_turns=50)
        props = sched_meta.plan_meta_proposals(sched, gpath)
        assert len(props) == 1
        assert props[0]["kind"] == "tune"
        assert props[0]["action"]["task_data"]["goal_max_turns"] == 75
        assert props[0]["evidence"]["goal_state"] == "blocked"
        assert "75" in props[0]["reason"]
    finally:
        _cleanup(root)


def test_tune_goal_budget_limited_default_max_turns():
    """goal 记录缺 max_turns（默认 200）+ budget_limited → tune 300。"""
    root = _root()
    try:
        sched = root / "schedules"
        gpath = root / "goals.json"
        _write_task(sched, "t1", goal="数据同步", goal_max_turns=200)
        _runs(sched, "t1", ["f"])
        _write_goals(gpath, "t1", "budget_limited")
        props = sched_meta.plan_meta_proposals(sched, gpath)
        assert len(props) == 1
        assert props[0]["kind"] == "tune"
        assert props[0]["action"]["task_data"]["goal_max_turns"] == 300
    finally:
        _cleanup(root)


def test_tune_non_goal_proxy_streak_to_strict():
    """非 goal 的 proxy 任务连续 2 败 → tune：autonomy 收紧 strict。"""
    root = _root()
    try:
        sched = root / "schedules"
        _write_task(sched, "t1", autonomy="proxy")
        _runs(sched, "t1", ["o", "f", "f"])
        props = sched_meta.plan_meta_proposals(sched, root / "goals.json")
        assert len(props) == 1
        assert props[0]["kind"] == "tune"
        assert props[0]["action"]["task_data"]["autonomy"] == "strict"
        assert "由 proxy 收紧为 strict" in props[0]["reason"]
    finally:
        _cleanup(root)


def test_non_goal_strict_no_proposal():
    """非 goal 任务 autonomy 已是 strict（连续 2 败）→ 不产提案。"""
    root = _root()
    try:
        sched = root / "schedules"
        _write_task(sched, "t1", autonomy="strict")
        _runs(sched, "t1", ["f", "f"])
        props = sched_meta.plan_meta_proposals(sched, root / "goals.json")
        assert props == []
    finally:
        _cleanup(root)


def test_create_from_active_goal():
    """goal active + objective 非空 + 无任务 → create（turns 下限 200，键序定序）。"""
    root = _root()
    try:
        sched = root / "schedules"
        gpath = root / "goals.json"
        _write_goals(gpath, "t2", "active", max_turns=100)
        props = sched_meta.plan_meta_proposals(sched, gpath)
        assert len(props) == 1
        prop = props[0]
        assert prop["kind"] == "create"
        task_data = prop["action"]["task_data"]
        assert list(task_data) == ["id", "task", "cron", "save_path", "enabled", "autonomy", "goal_max_turns"]
        assert task_data["goal_max_turns"] == 200
        assert task_data["enabled"] is True and task_data["autonomy"] == "proxy"
        assert "sched-t2" in prop["reason"]
        assert list(prop["evidence"]) == list(sched_meta.EVIDENCE_KEYS)
        assert list(prop) == list(sched_meta.PROP_KEYS)
    finally:
        _cleanup(root)


def test_create_from_disabled_task():
    """disabled 任务 + active 目标 → create（重建提案）。"""
    root = _root()
    try:
        sched = root / "schedules"
        gpath = root / "goals.json"
        _write_task(sched, "t3", enabled=False)
        _write_goals(gpath, "t3", "active")
        props = sched_meta.plan_meta_proposals(sched, gpath)
        assert len(props) == 1
        assert props[0]["kind"] == "create" and props[0]["task_id"] == "t3"
    finally:
        _cleanup(root)


def test_create_skipped_when_enabled_task_exists():
    """goal active 但同名任务 enabled → 不产 create。"""
    root = _root()
    try:
        sched = root / "schedules"
        gpath = root / "goals.json"
        _write_task(sched, "t4")
        _write_goals(gpath, "t4", "active")
        props = sched_meta.plan_meta_proposals(sched, gpath)
        assert props == []
    finally:
        _cleanup(root)


def test_retire_beats_tune():
    """retire 优先：goal blocked + 三连败 → 出 retire（task_data None），不出 tune。"""
    root = _root()
    try:
        sched = root / "schedules"
        gpath = root / "goals.json"
        _write_task(sched, "t1", goal="G", goal_max_turns=50)
        _runs(sched, "t1", ["f", "f", "f"])
        _write_goals(gpath, "t1", "blocked", max_turns=50)
        props = sched_meta.plan_meta_proposals(sched, gpath)
        assert len(props) == 1
        assert props[0]["kind"] == "retire"
        assert props[0]["action"]["task_data"] is None
    finally:
        _cleanup(root)


def test_plan_write_zero_task_file_writes():
    """验收 4：plan + 写提案全程零任务文件直写（tasks/runs/goals bytes 不变）。"""
    root = _root()
    try:
        sched = root / "schedules"
        gpath = root / "goals.json"
        _write_task(sched, "ta", goal="G", goal_max_turns=50)
        _write_task(sched, "tb")
        _write_task(sched, "tc", enabled=False)
        _runs(sched, "ta", ["f"])
        _runs(sched, "tb", ["f", "f", "f"])
        _write_goals(gpath, "ta", "blocked", max_turns=50)
        _write_goals(gpath, "tc", "active")

        def snap() -> dict:
            out = {f.name: f.read_bytes() for f in sorted(sched.iterdir()) if f.is_file()}
            out["goals.json"] = gpath.read_bytes()
            return out

        before = snap()
        props = sched_meta.plan_meta_proposals(sched, gpath)
        written = sched_meta.write_proposals(sched, props)
        assert len(props) == 3
        assert len(written) == 3
        assert snap() == before  # 任务文件 / runs / goals 零写
        assert sorted(p_["kind"] for p_ in props) == ["create", "retire", "tune"]
        pend = sched / sched_meta.PROP_DIRNAME
        assert sorted(f_.name for f_ in pend.iterdir()) == [w.name for w in written]
        arch = pend / sched_meta.ARCHIVE_DIRNAME
        assert not arch.exists() or not list(arch.iterdir())
    finally:
        _cleanup(root)


def test_apply_create():
    """批准 create：落盘任务文件 + 归档 approved + 删 pending；二次批准幂等（过期）。"""
    root = _root()
    try:
        sched = root / "schedules"
        gpath = root / "goals.json"
        _write_goals(gpath, "t2", "active", max_turns=100)
        props = sched_meta.plan_meta_proposals(sched, gpath)
        prop = props[0]
        target = sched / "t2.json"
        assert not target.exists()
        msg, changed = sched_meta.apply_proposal(sched, prop)
        assert changed and "已新建任务 t2" in msg
        data = json.loads(target.read_text(encoding="utf-8"))
        assert data["goal_max_turns"] == 200 and data["enabled"] is True
        arch = sched / sched_meta.PROP_DIRNAME / sched_meta.ARCHIVE_DIRNAME / f"{prop['id']}.json"
        assert json.loads(arch.read_text(encoding="utf-8"))["decision"] == "approved"
        assert not (sched / sched_meta.PROP_DIRNAME / f"{prop['id']}.json").exists()
        before = target.read_bytes()
        msg2, changed2 = sched_meta.apply_proposal(sched, prop)
        assert not changed2 and "已存在" in msg2
        assert target.read_bytes() == before
        assert len(list((sched / sched_meta.PROP_DIRNAME / sched_meta.ARCHIVE_DIRNAME).iterdir())) == 1
    finally:
        _cleanup(root)


def test_apply_tune_with_bak():
    """批准 tune：原子写回任务文件（goal_max_turns=75）+ 留 .bak。"""
    root = _root()
    try:
        sched = root / "schedules"
        gpath = root / "goals.json"
        _write_task(sched, "ta", goal="G", goal_max_turns=50)
        _runs(sched, "ta", ["f"])
        _write_goals(gpath, "ta", "blocked", max_turns=50)
        prop = sched_meta.plan_meta_proposals(sched, gpath)[0]
        msg, changed = sched_meta.apply_proposal(sched, prop)
        assert changed and "已调参任务 ta" in msg
        data = json.loads((sched / "ta.json").read_text(encoding="utf-8"))
        assert data["goal_max_turns"] == 75 and data["goal"] == "G"
        assert (sched / "ta.json.bak").exists()
    finally:
        _cleanup(root)


def test_apply_retire():
    """批准 retire：set_task_enabled(False)（task/cron 保留）+ 留 .bak + 归档。"""
    root = _root()
    try:
        sched = root / "schedules"
        _write_task(sched, "tb")
        _runs(sched, "tb", ["f", "f", "f"])
        prop = sched_meta.plan_meta_proposals(sched, root / "goals.json")[0]
        msg, changed = sched_meta.apply_proposal(sched, prop)
        assert changed and "已退役任务 tb" in msg
        data = json.loads((sched / "tb.json").read_text(encoding="utf-8"))
        assert data["enabled"] is False
        assert data["task"] == "任务 tb" and data["cron"] == "0 8 * * *"
        assert (sched / "tb.json.bak").exists()
    finally:
        _cleanup(root)


def test_apply_expired_tune():
    """过期提案（任务文件已删）→ (提示, False) 零写、无归档。"""
    root = _root()
    try:
        sched = root / "schedules"
        (sched / sched_meta.PROP_DIRNAME).mkdir(parents=True)
        prop = {
            "id": "prop-expired-1",
            "ts": "2026-12-13T09:00:00+00:00",
            "kind": "tune",
            "task_id": "t9",
            "reason": "过期",
            "evidence": {k: "" for k in sched_meta.EVIDENCE_KEYS},
            "action": {
                "op": "tune",
                "task_data": {"id": "t9", "task": "t", "cron": "0 8 * * *", "enabled": True},
            },
        }
        (sched / sched_meta.PROP_DIRNAME / f"{prop['id']}.json").write_text(
            json.dumps(prop, ensure_ascii=False), encoding="utf-8"
        )
        msg, changed = sched_meta.apply_proposal(sched, prop)
        assert not changed and "不存在" in msg
        arch = sched / sched_meta.PROP_DIRNAME / sched_meta.ARCHIVE_DIRNAME
        assert not arch.exists() or not list(arch.iterdir())
        assert not (sched / "t9.json").exists()
    finally:
        _cleanup(root)


def test_reject_archives():
    """拒绝：仅归档 rejected + 删 pending，任务文件 bytes 不变。"""
    root = _root()
    try:
        sched = root / "schedules"
        task_file = _write_task(sched, "tb")
        before = task_file.read_bytes()
        _runs(sched, "tb", ["f", "f", "f"])
        prop = sched_meta.plan_meta_proposals(sched, root / "goals.json")[0]
        (sched / sched_meta.PROP_DIRNAME).mkdir(parents=True, exist_ok=True)
        (sched / sched_meta.PROP_DIRNAME / f"{prop['id']}.json").write_text(
            json.dumps(prop, ensure_ascii=False), encoding="utf-8"
        )
        msg, changed = sched_meta.reject_proposal(sched, prop)
        assert changed and "已拒绝提案" in msg
        assert task_file.read_bytes() == before
        arch = sched / sched_meta.PROP_DIRNAME / sched_meta.ARCHIVE_DIRNAME / f"{prop['id']}.json"
        assert json.loads(arch.read_text(encoding="utf-8"))["decision"] == "rejected"
        assert not (sched / sched_meta.PROP_DIRNAME / f"{prop['id']}.json").exists()
    finally:
        _cleanup(root)


def test_load_pending_and_archived_ordered():
    """pending / archive 读回定序（*.json sorted）；坏 JSON / .bak 跳过。"""
    root = _root()
    try:
        sched = root / "schedules"
        pend_dir = sched / sched_meta.PROP_DIRNAME
        pend_dir.mkdir(parents=True)
        for tid in ("zz", "aa"):
            prop = {
                "id": f"prop-{tid}",
                "ts": "2026-12-13T09:00:00+00:00",
                "kind": "tune",
                "task_id": tid,
                "reason": "x",
                "evidence": {k: "" for k in sched_meta.EVIDENCE_KEYS},
                "action": {"op": "tune", "task_data": None},
            }
            (pend_dir / f"{prop['id']}.json").write_text(json.dumps(prop), encoding="utf-8")
        (pend_dir / "x.bak").write_text("{}", encoding="utf-8")
        (pend_dir / "bad.json").write_text("{坏", encoding="utf-8")
        props = sched_meta.load_pending_proposals(sched)
        assert [p_["id"] for p_ in props] == ["prop-aa", "prop-zz"]
        for p_ in list(sched_meta.load_pending_proposals(sched)):
            sched_meta.reject_proposal(sched, p_)
        assert [a["id"] for a in sched_meta.load_archived_proposals(sched)] == ["prop-aa", "prop-zz"]
    finally:
        _cleanup(root)


def test_register_meta_job():
    """未 start 的 BackgroundScheduler 可注册周度 job（与 register_dream_job 同路）。"""
    sh = BackgroundScheduler()
    try:
        text = sched_meta.register_meta_job(sh, object())
        assert sh.get_job(sched_meta.META_JOB_ID) is not None
        assert text.startswith("元规划(")
    finally:
        try:
            sh.shutdown(wait=False)
        except SchedulerNotRunningError:
            pass


def test_run_meta_planning_summary():
    """run_meta_planning（全局 goals 路径）：摘要文案 + .proposals/ 落盘。"""
    root = _root()
    try:
        sched = root / "schedules"
        jarvis_home = root / ".jarvis"
        jarvis_home.mkdir()
        _write_task(sched, "t1")
        _runs(sched, "t1", ["f", "f", "f"])
        _write_goals(jarvis_home / "goals.json", "t1", "blocked", max_turns=50)
        old = os.environ.get("JARVIS_HOME")
        os.environ["JARVIS_HOME"] = str(jarvis_home)
        try:
            text = sched_meta.run_meta_planning(sched)
        finally:
            if old is None:
                os.environ.pop("JARVIS_HOME", None)
            else:
                os.environ["JARVIS_HOME"] = old
        lines = text.split("\n")
        assert lines[0] == "元规划：生成 1 条提案"
        assert any("[retire]" in ln for ln in lines[1:])
        assert len(sched_meta.load_pending_proposals(sched)) == 1
    finally:
        _cleanup(root)
