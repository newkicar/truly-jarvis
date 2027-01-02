"""周度元规划（工单 09，#158，G4）：调度器自产「任务调优提案」，人批准后写任务文件。

三档提案（plan 阶段零任务文件直写，验收 4）：
- retire：近 7 天失败率 >= 75%（且执行 >= 4 次）或连续 3 败 → 退役（enabled=False）；
- tune ①：goal 任务目标 blocked / budget_limited → goal_max_turns 上浮 1.5 倍（封顶 9999）；
- tune ②：非 goal 的 proxy 任务连续 2 败 → autonomy 收紧为 strict；
- create：goals.json 里 sched-* 目标 active/blocked 但无同名 enabled 任务 → 建议新建。

批准闭环（验收 2）：apply_proposal 走工单 04 原子通道写任务文件
（validate_task_data + atomic_write_task 留 .bak / set_task_enabled），
归档 .proposals/archive/（decision=approved）并删 pending；
拒绝（验收 3）：reject_proposal 仅归档（decision=rejected）零任务写，留痕可查。

register_meta_job 注册周度 cron（默认 0 9 * * 0）进 APScheduler
（与 register_dream_job 同路）；_meta_job 执行时 plan + 写提案并打摘要到 stderr。
"""
from __future__ import annotations

import json
import math
import sys
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from src import goals as _goals
from src import sched_autonomy as _sched_autonomy
from src.proxy_decide import parse_task_config as _parse_task_config

# ---------- 常量 ----------

META_JOB_ID = "javis-sched-meta"
META_CRON = "0 9 * * 0"  # 每周一 09:00（describe_cron 不识别 5 段带 dow → 原样展示）
PROP_DIRNAME = ".proposals"
ARCHIVE_DIRNAME = "archive"
WINDOW_DAYS = 7
RUNS_CAP = 200  # 每任务取最近 200 条 runs（长历史不拖慢扫描）
RETIRE_TOTAL_MIN = 4
RETIRE_FAIL_RATE = 0.75
STREAK_RETIRE = 3
TUNE_STREAK = 2
TURN_CAP = 9999
GOAL_PREFIX = "sched-"

PROP_KEYS = ("id", "ts", "kind", "task_id", "reason", "evidence", "action")
EVIDENCE_KEYS = (
    "window_days",
    "total",
    "failed",
    "failure_rate",
    "streak",
    "goal_state",
    "last_error",
    "source",
)


# ---------- 只读扫描（plan 阶段零任务文件写） ----------


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _read_tasks(schedules_dir: Path) -> dict[str, dict]:
    """读 schedules/*.json（含 disabled），跳示例 / 坏 JSON / 无 id；key = 任务原 id。"""
    tasks: dict[str, dict] = {}
    base = Path(schedules_dir)
    if not base.is_dir():
        return tasks
    for path in sorted(base.glob("*.json")):
        if ".example." in path.name.lower():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if not isinstance(data, dict) or not str(data.get("id") or "").strip():
            continue
        tasks[str(data["id"])] = data
    return tasks


def _goal_map(goals_path: Path | None) -> dict[str, dict]:
    """全局 goals.json → 去 sched- 前缀 → {task_id: goal 记录}（非 sched- 键跳过）。

    goals_path 为 None 走 goals.goals_path()（JARVIS_HOME/goals.json，调用时读 env）。
    """
    goals = _goals.load_goals(goals_path)
    out: dict[str, dict] = {}
    for key, rec in goals.items():
        if isinstance(rec, dict) and key.startswith(GOAL_PREFIX):
            out[key[len(GOAL_PREFIX):]] = rec
    return out


def _parse_ts(value: object) -> datetime | None:
    s = str(value or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _window_stats(runs: list[dict]) -> dict:
    """单任务 7 天窗口统计：total/failed/failure_rate + 连续败 streak + 最近错误。

    - 连续败 streak：从最近一条反向走，首遇 ok 截止；首遇 failed 记 last_error；
    - 窗口：status in (ok, failed) 且 ts>=now-7d 计入（ts 解析失败保守计入，
      不静默丢弃未知龄期的失败）。
    """
    streak = 0
    last_error = ""
    for rec in reversed(runs):
        status = str(rec.get("status") or "")
        if status == "ok":
            break
        if status == "failed":
            streak += 1
            if not last_error:
                last_error = str(rec.get("error") or "")
    now = _now_utc()
    cutoff = now - timedelta(days=WINDOW_DAYS)
    total = 0
    failed = 0
    for rec in runs:
        status = str(rec.get("status") or "")
        if status not in ("ok", "failed"):
            continue
        ts = _parse_ts(rec.get("ts"))
        if ts is None or ts >= cutoff:
            total += 1
            if status == "failed":
                failed += 1
    rate = round(failed / total, 4) if total else 0.0
    return {
        "window_days": WINDOW_DAYS,
        "total": total,
        "failed": failed,
        "failure_rate": rate,
        "streak": streak,
        "last_error": last_error,
    }


def _make_evidence(stats: dict, goal_state: str, source: str) -> dict:
    """提案 evidence 定序 8 键（窗口统计 + goal 状态 + 判定数据源）。"""
    ev = {
        "window_days": stats.get("window_days", WINDOW_DAYS),
        "total": stats.get("total", 0),
        "failed": stats.get("failed", 0),
        "failure_rate": stats.get("failure_rate", 0.0),
        "streak": stats.get("streak", 0),
        "goal_state": goal_state,
        "last_error": str(stats.get("last_error") or "")[:80],
        "source": source,
    }
    return {k: ev[k] for k in EVIDENCE_KEYS}


def _plan_task_hit(task: dict, runs: list[dict], gmap: dict[str, dict]) -> dict | None:
    """单个 enabled 任务三档判定（retire 优先 tune）；无提案返回 None。"""
    if not task.get("enabled", True):
        return None
    cfg = _parse_task_config(task)
    tid = str(task.get("id") or "")
    grec = gmap.get(tid)
    gstate = str(grec.get("status") or "") if isinstance(grec, dict) else ""
    stats = _window_stats(runs)
    total = stats["total"]
    rate = stats["failure_rate"]
    streak = stats["streak"]
    rate_pct = f"{rate * 100:.0f}%"
    err = stats["last_error"]
    # ① retire：失败率阈值（窗口样本足量）或连续 3 败（优先于 tune）
    if (total >= RETIRE_TOTAL_MIN and rate >= RETIRE_FAIL_RATE) or streak >= STREAK_RETIRE:
        reason = (
            f"近 7 天执行 {total} 次失败 {stats['failed']} 次（失败率 {rate_pct}），"
            f"连续 {streak} 败"
            + (f"；最近错误: {err[:80]}" if err else "")
            + "；建议退役（enabled=False，保留文件与历史）"
        )
        return {
            "kind": "retire",
            "task_data": None,
            "reason": reason,
            "evidence": _make_evidence(stats, gstate, "runs"),
        }
    # ② tune①：goal 任务目标 blocked / budget_limited → goal_max_turns 上浮 1.5 倍
    if cfg["goal"] and gstate in ("blocked", "budget_limited") and isinstance(grec, dict):
        old = max(_goals._as_int(grec.get("max_turns"), _goals.DEFAULT_GOAL_MAX_TURNS), 1)
        new = min(TURN_CAP, math.ceil(old * 1.5))
        if new > old:
            task_data = dict(task)
            task_data["goal_max_turns"] = new
            return {
                "kind": "tune",
                "task_data": task_data,
                "reason": (
                    f"目标 {gstate}（步数 {old} 用尽），建议调参 goal_max_turns "
                    f"{old} → {new}（x1.5 上浮，封顶 {TURN_CAP}）"
                ),
                "evidence": _make_evidence(stats, gstate, "goals"),
            }
    # ③ tune②：非 goal 的 proxy 任务连续 2 败 → autonomy 收紧为 strict
    if not cfg["goal"] and streak >= TUNE_STREAK and cfg["autonomy"] == "proxy":
        reason = (
            f"连续 {streak} 败（近 7 天失败率 {rate_pct})"
            + (f"；最近错误: {err[:80]}" if err else "")
            + "；建议 autonomy 由 proxy 收紧为 strict"
        )
        task_data = dict(task)
        task_data["autonomy"] = "strict"
        return {
            "kind": "tune",
            "task_data": task_data,
            "reason": reason,
            "evidence": _make_evidence(stats, gstate, "runs"),
        }
    return None


def _plan_create_hit(tid: str, grec: dict, runs: list[dict]) -> dict | None:
    """目标 active/blocked 且 objective 非空 → 建议新建任务（每日 08:00, proxy, turns 下限 200）。"""
    status = str(grec.get("status") or "")
    objective = str(grec.get("objective") or "").strip()
    if status not in ("active", "blocked") or not objective:
        return None
    turns = max(_goals._as_int(grec.get("max_turns"), _goals.DEFAULT_GOAL_MAX_TURNS), 200)
    task_data = {
        "id": tid,
        "task": f"推进定时任务目标：{objective}",
        "cron": "0 8 * * *",
        "save_path": "vault:Inbox/",
        "enabled": True,
        "autonomy": "proxy",
        "goal_max_turns": turns,
    }
    reason = (
        f"目标 {GOAL_PREFIX}{tid} 为 {status}（objective: {objective[:50]}），"
        f"无对应 enabled 任务——建议新建（每日 08:00, autonomy=proxy, goal_max_turns {turns}）"
    )
    return {
        "kind": "create",
        "task_data": task_data,
        "reason": reason,
        "evidence": _make_evidence(_window_stats(runs), status, "goals"),
    }


def _make_proposal(seq: int, now: datetime, tid: str, hit: dict) -> dict:
    prop = {
        "id": f"prop-{now:%Y%m%d%H%M%S}-{seq}",
        "ts": now.isoformat(),
        "kind": hit["kind"],
        "task_id": tid,
        "reason": hit["reason"],
        "evidence": hit["evidence"],
        "action": {"op": hit["kind"], "task_data": hit["task_data"]},
    }
    return {k: prop[k] for k in PROP_KEYS}


def plan_meta_proposals(
    schedules_dir: Path, goals_path: Path | None = None
) -> list[dict]:
    """只读扫描任务 / runs / 全局目标，产三档提案列表（零文件写，验收 4）。

    遍 1：已 enabled 任务 → retire / tune；遍 2：goal 驱动 → create
    （任务存在且 enabled 才跳过；disabled 任务 + active 目标 = 重建提案）。
    """
    base = Path(schedules_dir)
    tasks = _read_tasks(base)
    try:
        all_runs = _sched_autonomy.read_runs(base)
    except Exception:  # noqa: BLE001  runs 读失败/缺失 → 空历史（宽容）
        all_runs = []
    runs_by: dict[str, list[dict]] = {}
    for rec in all_runs:
        runs_by.setdefault(str(rec.get("task_id") or ""), []).append(rec)
    gmap = _goal_map(goals_path)
    proposals: list[dict] = []
    now = _now_utc()
    seq = 0
    for tid in sorted(tasks):
        hit = _plan_task_hit(tasks[tid], runs_by.get(tid, [])[-RUNS_CAP:], gmap)
        if hit is not None:
            seq += 1
            proposals.append(_make_proposal(seq, now, tid, hit))
    for tid in sorted(gmap):
        task = tasks.get(tid)
        if task is not None and task.get("enabled", True):
            continue
        hit = _plan_create_hit(tid, gmap[tid], runs_by.get(tid, [])[-RUNS_CAP:])
        if hit is not None:
            seq += 1
            proposals.append(_make_proposal(seq, now, tid, hit))
    return proposals


def write_proposals(schedules_dir: Path, proposals: list[dict]) -> list[Path]:
    """每提案一 JSON（格式/理由/证据完整）写 .proposals/（plan 阶段不写任务文件）。"""
    out_dir = Path(schedules_dir) / PROP_DIRNAME
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for prop in proposals:
        p = out_dir / f"{prop['id']}.json"
        p.write_text(json.dumps(prop, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        paths.append(p)
    return paths


def run_meta_planning(schedules_dir: Path) -> str:
    """周度元规划主入口：plan + 写提案，返回摘要文本（供 stderr / 面板 notify）。"""
    props = plan_meta_proposals(schedules_dir)
    write_proposals(schedules_dir, props)
    lines = [f"元规划：生成 {len(props)} 条提案"]
    for prop in props:
        lines.append(f"  [{prop['kind']}] {prop['task_id']}: {prop['reason'][:60]}")
    return "\n".join(lines)


# ---------- 批准 / 拒绝（任务文件写唯一通道 = 工单 04 原子写） ----------


def _archive_proposal(base: Path, prop: dict, decision: str) -> None:
    """归档 = .proposals/archive/{id}.json（提案 + decision + decided_ts，留痕可查）。"""
    arch_dir = base / PROP_DIRNAME / ARCHIVE_DIRNAME
    arch_dir.mkdir(parents=True, exist_ok=True)
    archived = dict(prop)
    archived["decision"] = decision
    archived["decided_ts"] = _now_utc().isoformat()
    (arch_dir / f"{prop.get('id')}.json").write_text(
        json.dumps(archived, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _remove_pending(base: Path, prop: dict) -> None:
    (base / PROP_DIRNAME / f"{prop.get('id')}.json").unlink(missing_ok=True)


def apply_proposal(schedules_dir: Path, prop: dict) -> tuple[str, bool]:
    """批准提案：任务文件写走工单 04 原子通道 + 归档 approved + 删 pending。

    返回 (message, 是否改了任务文件)；create 撞名 / tune 任务缺失 / 未知 kind
    → (提示, False) 零写。
    """
    from src import scheduler as _scheduler

    base = Path(schedules_dir)
    action = prop.get("action") or {}
    kind = str(action.get("op") or prop.get("kind") or "")
    tid = str(prop.get("task_id") or "")
    target = base / f"{tid}.json"
    if kind == "create":
        if target.exists():
            return (f"目标任务 {tid} 已存在（过期提案，请重新生成）", False)
        data = dict(action.get("task_data") or {})
        data.setdefault("id", tid)
        _scheduler.validate_task_data(data, schedules_dir=base)
        _scheduler.atomic_write_task(target, data)
        _archive_proposal(base, prop, "approved")
        _remove_pending(base, prop)
        return (f"已新建任务 {tid}（元规划提案批准）", True)
    if kind == "tune":
        if not target.exists():
            return (f"过期提案：任务 {tid} 不存在", False)
        task_data = action.get("task_data")
        if not isinstance(task_data, dict):
            return ("提案缺少 task_data", False)
        data = dict(task_data)
        data.setdefault("id", tid)
        _scheduler.validate_task_data(data, schedules_dir=base, ignore_file=target.name)
        _scheduler.atomic_write_task(target, data)
        _archive_proposal(base, prop, "approved")
        _remove_pending(base, prop)
        return (f"已调参任务 {tid}（写回 {target.name}）", True)
    if kind == "retire":
        if not target.exists():
            return (f"过期提案：任务 {tid} 不存在", False)
        _scheduler.set_task_enabled(target, False)
        _archive_proposal(base, prop, "approved")
        _remove_pending(base, prop)
        return (f"已退役任务 {tid}（enabled=False，备份 {target.name}.bak）", True)
    return (f"未知提案 kind: {kind}", False)


def reject_proposal(schedules_dir: Path, prop: dict) -> tuple[str, bool]:
    """拒绝提案：仅归档（decision=rejected，留痕可查），零任务文件写。"""
    base = Path(schedules_dir)
    _archive_proposal(base, prop, "rejected")
    _remove_pending(base, prop)
    return (f"已拒绝提案 {prop.get('id') or ''}，归档至 {PROP_DIRNAME}/{ARCHIVE_DIRNAME}/", True)


# ---------- pending / archive 读回 ----------


def _load_dir_json(dir_path: Path) -> list[dict]:
    """*.json 定序读回；跳 .bak/.tmp 与 .example.；坏 JSON / 非 dict / 无 id 跳；缺目录 → []。"""
    out: list[dict] = []
    if not dir_path.is_dir():
        return out
    for path in sorted(dir_path.glob("*.json")):
        name = path.name
        if name.endswith(".bak") or name.endswith(".tmp") or ".example." in name.lower():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if isinstance(data, dict) and str(data.get("id") or "").strip():
            out.append(data)
    return out


def load_pending_proposals(schedules_dir: Path) -> list[dict]:
    """读回 .proposals/ 待审提案（定序）。"""
    return _load_dir_json(Path(schedules_dir) / PROP_DIRNAME)


def load_archived_proposals(schedules_dir: Path) -> list[dict]:
    """读回 .proposals/archive/ 归档提案（定序；批准/拒绝留痕）。"""
    return _load_dir_json(Path(schedules_dir) / PROP_DIRNAME / ARCHIVE_DIRNAME)


# ---------- APScheduler 注册（与 register_dream_job 同路） ----------


def _meta_job(config=None) -> None:
    """周度元规划进程内任务：消费注册时注入的属主 Config（#429，不再执行时裸读）；
    仅 config=None 回落裸读 jarvis.json（保旧行为）；异常不炸穿调度器（同 _dream_job 惯例）。"""
    try:
        if config is None:
            from src.config import load_config

            config = load_config()
        print(f"[sched-meta] {run_meta_planning(config.schedules_dir)}", file=sys.stderr)
    except Exception:  # noqa: BLE001
        traceback.print_exc(file=sys.stderr)


def register_meta_job(scheduler: BackgroundScheduler, config) -> str:
    """注册/替换周度元规划 cron（id=javis-sched-meta，默认 0 9 * * 0），返回状态文本。"""
    try:
        trigger = CronTrigger.from_crontab(META_CRON)
    except ValueError:
        return f"元规划：cron 表达式无效（{META_CRON!r}），未注册"
    scheduler.add_job(_meta_job, trigger, args=[config], id=META_JOB_ID, replace_existing=True)
    try:
        from src.scheduler import describe_cron

        return f"元规划({describe_cron(META_CRON)})"
    except Exception:  # noqa: BLE001
        return f"元规划({META_CRON})"
