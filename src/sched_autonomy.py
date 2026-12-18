"""定时任务 autonomy 执行 + runs.jsonl 审计（#149 工单 03，#152）。

sched 线程跑工单 02 的 N 档判定流水线（proxy_neutral_pipeline），但定时任务
无人审批：地板 HITL 中断落地为 pending（标记文件 + 既有 on_done 通知渠道），
调度器不被阻塞、不 raise。任务 JSON 的 autonomy 键三档（parse_task_config
缺省 proxy，AUTONOMY_CHOICES）：

- strict：该线程 proxy 关闭 → N 档回落常规 HITL ask → 中断 = 任务失败
  （既有失败路径，本工单修好死代码后真正可达）；
- proxy（缺省）：流水线生效；地板命中 / 断路器回落 → 任务记 pending；
- proxy+review：同 proxy，且每条流水线裁决追加 reviews.jsonl（#157 面板缝）。

断路器闭合（proxy_reviewer.breaker_tripped：3 连拒 / 50 窗 10 拒）→
downgrades.jsonl 把任务降为 strict（每任务最后事件胜出）；restore_task
公共 seam 恢复（面板 #157 / 命令层调用），恢复后回到任务 JSON 原档。

状态文件全部落在 config.schedules_dir 下，读宽容 + 写 best-effort
（审计失败绝不炸调度器）。注意：downgrades.jsonl 必须用 .jsonl 后缀——
load_schedules glob *.json 并对任何缺 id/task 的 .json raise。

runs.jsonl 每执行一行，固定 12 键 schema（键序 = 契约）：
ts, task_id, status, autonomy, verdict, reasoning, confidence,
risk_class, outcome, duration_s, error, goal（工单 07 起尾键：目标循环
任务的 runs 行携带 goal 字段单行文本，非目标任务 = ""）。
status ∈ ok|failed|pending|skipped|goal-budget（skipped = 人工处置/触发跳过终态行，#217；
goal-budget = 目标回合预算终态过渡行：不跑 agent，仅落 budget_limited 终态 + on_done 通知）。
AI 字段（verdict/reasoning/confidence/risk_class/outcome）来自流水线裁决
记录（proxy_reviewer.latest_thread_record），strict 档 / 无 N 档 execute
时为 ""。
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

from src import permissions
from src.proxy_decide import parse_task_config

# runs.jsonl 固定 12 键（顺序 = 契约，测试逐键断言；工单 07 起 goal 尾键）。
RUN_KEYS: tuple[str, ...] = (
    "ts",
    "task_id",
    "status",
    "autonomy",
    "verdict",
    "reasoning",
    "confidence",
    "risk_class",
    "outcome",
    "duration_s",
    "error",
    "goal",
)
# status 取值域（文档用；写入不校验，读回可按此过滤）。
RUN_STATUSES: tuple[str, ...] = ("ok", "failed", "pending", "skipped", "goal-budget")

# reviews.jsonl（proxy+review 档）固定 8 键（AI 5 字段 + ts/task_id/cmd；键序 = 契约）。
REVIEW_KEYS: tuple[str, ...] = (
    "ts",
    "task_id",
    "verdict",
    "reasoning",
    "confidence",
    "risk_class",
    "outcome",
    "cmd",
)


def _now() -> str:
    """UTC ISO 时间戳（对齐 proxy_reviewer 审计行约定）。"""
    return datetime.now(timezone.utc).isoformat()


def _coerce_record(record: dict | None, keys: tuple[str, ...]) -> dict:
    """缺键补 ""、None 补 ""；键序 = 给定契约序（非给定键忽略）。"""
    rec = record if isinstance(record, dict) else {}
    out: dict = {}
    for k in keys:
        v = rec.get(k)
        out[k] = "" if v is None else v
    return out


def _append_jsonl(path: Path, row: dict) -> None:
    """best-effort 追加一行（目录缺失补建；任何异常静默——审计不炸调度器）。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _read_jsonl(path: Path) -> list[dict]:
    """读宽容：缺目录/缺文件 → []；坏行（非 JSON / 非 dict）跳过。"""
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    rows: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict):
            rows.append(d)
    return rows


# ---------- downgrades.jsonl（断路器降级台账，每任务最后事件胜出） ----------


def _downgrades_path(schedules_dir: Path) -> Path:
    return Path(schedules_dir) / "downgrades.jsonl"


def _last_downgrade_event(schedules_dir: Path) -> dict[str, str]:
    """task_id → 最后事件（"downgrade" / "restore"）。坏行/空 task_id 跳过。"""
    last: dict[str, str] = {}
    for row in _read_jsonl(_downgrades_path(schedules_dir)):
        tid = str(row.get("task_id") or "")
        event = str(row.get("event") or "")
        if tid and event in ("downgrade", "restore"):
            last[tid] = event
    return last


def is_downgraded(schedules_dir: Path, task_id: str) -> bool:
    """任务是否处于断路器降级态（最后事件 == downgrade）。"""
    return _last_downgrade_event(Path(schedules_dir)).get(str(task_id or ""), "") == "downgrade"


def downgraded_task_ids(schedules_dir: Path) -> set[str]:
    """当前所有降级态任务 id（面板 #157 清单源）。"""
    return {
        tid
        for tid, ev in _last_downgrade_event(Path(schedules_dir)).items()
        if ev == "downgrade"
    }


def record_downgrade(schedules_dir: Path, task_id: str, reason: str = "") -> None:
    """追加一条 downgrade 事件（best-effort）。"""
    _append_jsonl(
        _downgrades_path(Path(schedules_dir)),
        {"ts": _now(), "task_id": str(task_id), "event": "downgrade", "reason": str(reason or "")},
    )


def record_restore(schedules_dir: Path, task_id: str) -> None:
    """追加一条 restore 事件（last-event-wins，恢复原档）。"""
    _append_jsonl(
        _downgrades_path(Path(schedules_dir)),
        {"ts": _now(), "task_id": str(task_id), "event": "restore", "reason": "restore_task"},
    )


def restore_task(schedules_dir: Path, task_id: str) -> str:
    """公共 seam（#157 面板 / 命令层）：把断路器降级的任务恢复原 autonomy 档。

    追加 restore 事件后 effective_autonomy 即刻回到任务 JSON 原档；
    未在降级态 / 空 id → no-op 文案。返回人类可读状态文本。
    """
    tid = str(task_id or "")
    if not tid:
        return "恢复任务需要非空任务 id"
    if not is_downgraded(Path(schedules_dir), tid):
        return f"任务 {tid} 未在降级态，无需恢复"
    record_restore(Path(schedules_dir), tid)
    return f"任务 {tid} 已恢复原 autonomy 档"


def effective_autonomy(task: dict | None, schedules_dir: Path) -> str:
    """实际生效档：断路器降级 → strict；否则任务 JSON 解析档（缺省 proxy）。"""
    tid = str((task or {}).get("id") or "")
    if tid and is_downgraded(Path(schedules_dir), tid):
        return "strict"
    return parse_task_config(task).get("autonomy", "proxy")


def prepare_proxy_state(state: dict | None, thread_id: str, autonomy: str) -> None:
    """把 autonomy 档落到共享 permission_state（零 graph 重建，同 yolo/proxy 语义）。

    state 非 dict / 空 tid → no-op（无共享态时档位无作用，回落常规 ask 路径）；
    strict → proxy_off（幂等）；proxy / proxy+review → proxy_on（幂等，
    开 proxy 自动关同 thread YOLO，互斥语义在 permissions 层）。
    """
    if not isinstance(state, dict) or not thread_id:
        return
    if autonomy == "strict":
        permissions.proxy_off(state, thread_id)
    else:
        permissions.proxy_on(state, thread_id)


# ---------- runs.jsonl（每执行一行，12 键固定 schema） ----------


def _runs_path(schedules_dir: Path) -> Path:
    return Path(schedules_dir) / "runs.jsonl"


def append_run(schedules_dir: Path, record: dict | None) -> None:
    """追加一行执行审计。缺键补 ""、键序 = RUN_KEYS（契约）；best-effort。"""
    _append_jsonl(_runs_path(Path(schedules_dir)), _coerce_record(record, RUN_KEYS))


def read_runs(
    schedules_dir: Path, task_id: str | None = None
) -> list[dict]:
    """读回 runs.jsonl（读宽容）。task_id 非 None 时按任务过滤。"""
    rows = _read_jsonl(_runs_path(Path(schedules_dir)))
    if task_id is None:
        return rows
    want = str(task_id)
    return [r for r in rows if str(r.get("task_id") or "") == want]



# ---------- 运行历史投影（工单 05 面板历史列） ----------


def _history_ts_label(ts: str) -> str:
    """runs 行 ts（UTC ISO）→ 紧凑显示 "YYYY-MM-DD HH:MM:SS"（截微秒/T→空格）。"""
    return str(ts or "")[:19].replace("T", " ")


def task_run_history(schedules_dir: Path, task_id: str, limit: int = 3) -> dict:
    """该任务最近 N 次运行（runs.jsonl 投影，三态可区分，面板历史列数据源）。

    - state "missing"：runs.jsonl 不存在（从未执行过）；
    - state "empty"：文件存在但该任务无任何行；
    - state "data"：rows = 该任务最近 limit 行（升序；0/None = 全部）。
    AI 判定字段（verdict/confidence/risk_class/reasoning）来自行本身，缺失 = ""。
    """
    sched = Path(schedules_dir)
    if not _runs_path(sched).is_file():
        return {"state": "missing", "rows": []}
    rows = read_runs(sched, task_id)
    if not rows:
        return {"state": "empty", "rows": []}
    n = int(limit or 0)
    rows = rows[-n:] if n > 0 else rows
    return {"state": "data", "rows": rows}


def format_run_history_line(schedules_dir: Path, task_id: str, limit: int = 3) -> str:
    """面板行历史摘要（dim 小字）：三态固定文案或 "最近 N 次: 状态链（最新 ts）+ AI 判定"。"""
    hist = task_run_history(schedules_dir, task_id, limit=limit)
    state = hist["state"]
    if state == "missing":
        return "无运行历史"
    if state == "empty":
        return "该任务尚未运行"
    rows = hist["rows"]
    chain = " → ".join(str(r.get("status") or "?") for r in rows)
    text = f"最近 {len(rows)} 次: {chain}（最新 {_history_ts_label(str(rows[-1].get('ts') or ''))}Z）"
    verdict = str(rows[-1].get("verdict") or "")
    if verdict:
        text += f" | AI 判定 {verdict}"
    return text


def format_run_history_tooltip(schedules_dir: Path, task_id: str, limit: int | None = None) -> str:
    """全量历史 tooltip（新→旧）：每行 "tsZ [status] | AI 判定（…） | 错误: …"；三态固定文案。

    长字段截断防 tooltip 膨胀（reasoning 80 / error 120 字）。
    """
    hist = task_run_history(schedules_dir, task_id, limit=limit)
    state = hist["state"]
    if state == "missing":
        return "该任务尚无运行历史（未产生 runs.jsonl）"
    if state == "empty":
        return "该任务尚未运行"
    lines = []
    for r in reversed(hist["rows"]):
        ts_label = _history_ts_label(str(r.get("ts") or ""))
        status = str(r.get("status") or "?")
        line = f"{ts_label}Z [{status}]"
        verdict = str(r.get("verdict") or "")
        if verdict:
            conf = str(r.get("confidence") or "")
            risk = str(r.get("risk_class") or "")
            reasoning = str(r.get("reasoning") or "")[:80]
            extra = f"，{reasoning}" if reasoning else ""
            line += f" | AI 判定 {verdict}（置信度 {conf or '-'}，风险 {risk or '-'}）{extra}"
        error = str(r.get("error") or "")
        if error:
            line += f" | 错误: {error[:120]}"
        lines.append(line)
    return "\n".join(lines)


def format_proxy_summary_line(schedules_dir: Path, task_id: str, limit: int = 3) -> str:
    """工单 08（#157）面板 proxy 判定摘要列（数据源 runs.jsonl 投影）：
    state missing/empty -> "无判定"；否则 "最近 N 判定: 判定链（缺 —）
    （最新非空 reasoning，40 字截断加省略号）"。
    """
    hist = task_run_history(schedules_dir, task_id, limit=limit)
    if hist["state"] in ("missing", "empty"):
        return "无判定"
    rows = hist["rows"]
    chain = " → ".join(str(r.get("verdict") or "—") for r in rows)
    reasoning = next(
        (str(r.get("reasoning") or "") for r in reversed(rows) if str(r.get("reasoning") or "")),
        "",
    )
    text = f"最近 {len(rows)} 判定: {chain}"
    if reasoning:
        short = reasoning[:40]
        if len(reasoning) > 40:
            short += "…"
        text += f"（{short}）"
    return text


# ---------- reviews.jsonl（proxy+review 档：每条流水线裁决一行） ----------


def _reviews_path(schedules_dir: Path) -> Path:
    return Path(schedules_dir) / "reviews.jsonl"


def append_review(schedules_dir: Path, record: dict | None) -> None:
    """追加一条流水线裁决（键序 = REVIEW_KEYS）；best-effort。"""
    _append_jsonl(_reviews_path(Path(schedules_dir)), _coerce_record(record, REVIEW_KEYS))


def read_reviews(
    schedules_dir: Path, task_id: str | None = None
) -> list[dict]:
    """读回 reviews.jsonl（读宽容）。task_id 非 None 时按任务过滤。"""
    rows = _read_jsonl(_reviews_path(Path(schedules_dir)))
    if task_id is None:
        return rows
    want = str(task_id)
    return [r for r in rows if str(r.get("task_id") or "") == want]


def ai_fields_from(verdict_rec: dict | None) -> dict:
    """流水线裁决记录 → runs/reviews 的 AI 字段投影；None/缺字段全 ""。

    strict 档或无 N 档 execute 时无裁决记录，全空是正常态（fail-closed 语义
    由调用方 status/中断路径体现，不在此猜值）。
    """
    rec = verdict_rec if isinstance(verdict_rec, dict) else {}
    return {
        "verdict": str(rec.get("verdict") or ""),
        "reasoning": str(rec.get("reasoning") or ""),
        "confidence": str(rec.get("confidence") or ""),
        "risk_class": str(rec.get("risk_class") or ""),
        "outcome": str(rec.get("outcome") or ""),
    }


def make_run_record(
    task_id: str,
    status: str,
    autonomy: str,
    *,
    verdict_rec: dict | None = None,
    duration_s: float = 0.0,
    error: str = "",
    goal_field: str = "",
) -> dict:
    """组装一条完整 runs.jsonl 行（12 键固定 schema，ts = 当前 UTC ISO）。

    status 约定取值 RUN_STATUSES（ok/failed/pending/skipped/goal-budget）；AI 字段来自
    verdict_rec（latest_thread_record），缺则全 ""；goal 尾键 = 目标循环
    单行文本（sched_goals.goal_field_text），非目标任务 ""。调用方再经 append_run 落盘。
    """
    return {
        "ts": _now(),
        "task_id": str(task_id),
        "status": str(status),
        "autonomy": str(autonomy),
        **ai_fields_from(verdict_rec),
        "duration_s": duration_s,
        "error": str(error or ""),
        "goal": str(goal_field or ""),
    }


def make_review_record(task_id: str, verdict_rec: dict | None) -> dict:
    """组装一条 reviews.jsonl 行（8 键 = REVIEW_KEYS，ts = 当前 UTC ISO）。"""
    rec = verdict_rec if isinstance(verdict_rec, dict) else {}
    return {
        "ts": _now(),
        "task_id": str(task_id),
        **ai_fields_from(rec),
        "cmd": str(rec.get("cmd") or ""),
    }


# ---------- {task_id}.pending（#217：pending 审批记录，重启可识别待处置运行） ----------
#
# 需审批（strict/proxy 地板 HITL）落地 pending 时，除 .pending.md 标记外再写一份
# 结构化记录 <schedules_dir>/<task_id>.pending：处置入口（/sched-pending）与重启
# 扫描的数据源。键序 = PENDING_KEYS（契约）。.pending 扩展名刻意避开
# load_schedules 的 *.json glob 与 .example. 过滤。#243：pending 记录是
# "读宽容 + 写 best-effort" 通则的唯一例外——写走原子持久化 + 失败显式上抛
# （PendingRecordError）；读 fail-closed（损坏/不可读上抛 PendingRecordCorrupt，
# 原文件原样保留）；记录缺失仍 → None。

PENDING_KEYS: tuple[str, ...] = ("task_id", "thread_id", "save_path", "autonomy", "names", "ts")


class PendingRecordError(RuntimeError):
    """pending 记录持久化失败（#243）：显式上抛，调用方不得继续宣称 pending 成功。"""


class PendingRecordCorrupt(PendingRecordError):
    """pending 记录文件存在但不可读（#243）：fail-closed，原文件原样保留（不删不移动）。"""


def _pending_path(schedules_dir: Path, task_id: str) -> Path:
    return Path(schedules_dir) / f"{task_id}.pending"


def _fsync_dir_best_effort(directory: Path) -> None:
    """目录 fsync best-effort（#243：原子改名后刷目录项；Windows 目录 fsync 不支持时静默）。"""
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except (OSError, ValueError):
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_pending_record(
    schedules_dir: Path,
    task_id: str,
    thread_id: str,
    save_path: str,
    autonomy: str,
    names: str = "",
    ts: str = "",
) -> None:
    """写 pending 审批记录（#243 起原子持久化，失败显式上抛 PendingRecordError）。

    目录缺失补建；JSON 键序 = PENDING_KEYS。names = 本轮待审批工具名逗号串
    （= resume 时决策条数，#217），旧记录缺键读端回落 1。ts 缺省自动填当前
    UTC ISO（_now）。approve / reject / cancel 成功后由调用方 clear_pending_record；
    「仍 pending」时调用方重写（ts/names 更新）。

    原子性（#243）：tmp 旁路文件（带 pid 防撞名）写完整 + flush + fsync 后
    os.replace 原子改名，再 best-effort 刷目录项；任何失败清理旁路并上抛
    PendingRecordError——不留半写记录，调用方不得继续宣称 pending 成功。
    #250：staging 文件名追加 uuid 段实现每次落盘独占（同进程多线程互不
    踩踏）；异常清理只 unlink 本次自己的 staging。
    """
    ts = ts or _now()
    record = {
        k: str(v or "")
        for k, v in zip(PENDING_KEYS, (task_id, thread_id, save_path, autonomy, names, ts))
    }
    path = _pending_path(Path(schedules_dir), str(task_id))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise PendingRecordError(f"pending 记录落盘失败（{task_id}）: {exc}") from exc
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex}")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception as exc:  # noqa: BLE001
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise PendingRecordError(f"pending 记录落盘失败（{task_id}）: {exc}") from exc
    _fsync_dir_best_effort(path.parent)


def read_pending_record(schedules_dir: Path, task_id: str) -> dict | None:
    """读回 pending 记录（#243 读端 fail-closed：缺失 → None；损坏/不可读上抛 PendingRecordCorrupt，原文件原样保留）。"""
    path = _pending_path(Path(schedules_dir), str(task_id))
    if not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PendingRecordCorrupt(f"pending 记录不可读（{task_id}）: {exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise PendingRecordCorrupt(
            f"pending 记录非法 JSON（{task_id}）: {exc}；原始内容前 120 字节: {raw[:120]!r}"
        ) from exc
    if not isinstance(data, dict):
        raise PendingRecordCorrupt(f"pending 记录非 JSON 对象（{task_id}）: {raw[:120]!r}")
    return data


def list_pending(schedules_dir: Path) -> list[dict]:
    """列出全部 pending 记录（task_id 升序）；损坏项隔离为 {"task_id", "corrupt": True}（#243，不静默吞掉）。"""
    sched = Path(schedules_dir)
    out: list[dict] = []
    for path in sorted(sched.glob("*.pending")):
        try:
            rec = read_pending_record(sched, path.stem)
        except PendingRecordCorrupt:
            out.append({"task_id": path.stem, "corrupt": True})
            continue
        if rec is not None:
            out.append(rec)
    return out


def clear_pending_record(schedules_dir: Path, task_id: str) -> bool:
    """清除 pending 记录（#243：返回是否成功——OSError 不再静默，调用方如实告知清除失败）。"""
    try:
        _pending_path(Path(schedules_dir), str(task_id)).unlink(missing_ok=True)
    except OSError:
        return False
    return True


__all__ = [
    "PENDING_KEYS",
    "PendingRecordCorrupt",
    "PendingRecordError",
    "RUN_KEYS",
    "RUN_STATUSES",
    "REVIEW_KEYS",
    "ai_fields_from",
    "format_proxy_summary_line",
    "format_run_history_line",
    "format_run_history_tooltip",
    "make_review_record",
    "make_run_record",
    "append_review",
    "append_run",
    "clear_pending_record",
    "downgraded_task_ids",
    "effective_autonomy",
    "is_downgraded",
    "list_pending",
    "prepare_proxy_state",
    "record_downgrade",
    "record_restore",
    "read_pending_record",
    "read_reviews",
    "read_runs",
    "restore_task",
    "task_run_history",
    "write_pending_record",
]
