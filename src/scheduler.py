"""定时检索调度器（二期，APScheduler）。

从 schedules/*.json 读取任务配置（时间/任务/保存路径/要求），用 APScheduler
注册定时触发；到点时调用主代理执行研究任务，把最终回答按 save_path 写文件。

save_path 前缀约定：
- `vault:`   → 相对 Obsidian vault 根（如 `vault:Inbox/`）
- `workspace:` → 相对项目根
- 其它      → 相对项目根

仅进程内调度，随 CLI 启动时挂载；不常驻。
改 schedules/*.json 后可用 CLI 的 /reload-schedules 重载（无需重启）。
"""
import json
import os
import re
import shutil
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from src import commands, inbox_snapshots, proxy_reviewer, sched_autonomy, sched_goals
from src.commands import project_root
from src.config import Config
from src.proxy_decide import AUTONOMY_CHOICES


class ScheduleConfigError(ValueError):
    pass


def describe_cron(cron: str) -> str:
    """把 cron 表达式转成易读中文描述（用于启动/重载时的打印）。

    支持常见形态：每天定点（'0 8 * * *'）、每隔 N 分钟/小时/天（'*/5 * * * *'）。
    无法识别的原样返回。
    """
    try:
        parts = cron.split()
        if len(parts) != 5:
            return cron
        minute, hour, dom, month, dow = parts
        if dom == "*" and month == "*" and dow == "*":
            if hour != "*" and minute != "*" and hour.isdigit() and minute.isdigit():
                return f"每天 {int(hour):02d}:{int(minute):02d}"
            if hour == "*" and minute.startswith("*/"):
                return f"每 {minute[2:]} 分钟"
        if minute == "0" and hour.startswith("*/") and dom == "*" and month == "*" and dow == "*":
            return f"每 {hour[2:]} 小时"
        if minute == "0" and hour == "0" and dom.startswith("*/") and month == "*" and dow == "*":
            return f"每 {dom[2:]} 天"
    except ValueError:
        pass
    return cron


def load_schedules(schedules_dir: Path) -> list[dict]:
    """读取 schedules/ 下所有 *.json 任务配置，过滤 disabled。"""
    schedules_dir = Path(schedules_dir)
    tasks = []
    if not schedules_dir.exists():
        return tasks
    for path in sorted(schedules_dir.glob("*.json")):
        if ".example." in path.name:
            continue  # 跳过示例模板（*.example.json）
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if not data.get("enabled", True):
            continue
        if not data.get("id") or not data.get("task"):
            raise ScheduleConfigError(f"{path.name}: 缺少 id 或 task")
        try:
            validate_schedule_save_path(str(data.get("save_path", "vault:Inbox/")))
        except ScheduleConfigError as e:
            raise ScheduleConfigError(f"{path.name}: {e}") from e
        tasks.append({"file": path.name, **data})
    return tasks


def validate_schedule_save_path(save_path: str) -> None:
    """定时任务 save_path 必须指向 Vault Inbox。"""
    raw = (save_path or "vault:Inbox/").strip()
    if not raw.startswith("vault:"):
        raise ScheduleConfigError(
            f"save_path 必须指向 Vault Inbox（如 vault:Inbox/），当前为 {raw!r}"
        )
    rel = raw[len("vault:") :].strip("/").replace("\\", "/")
    if rel != "Inbox" and not rel.startswith("Inbox/"):
        raise ScheduleConfigError(
            f"save_path 必须落在 Inbox 内（vault:Inbox/），当前为 {raw!r}"
        )


_ID_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*$")


def validate_task_data(
    data: dict,
    schedules_dir=None,
    ignore_file: str | None = None,
) -> None:
    """工单 04：任务 JSON 全字段校验（面板编辑器保存共用；坏 cron / 坏 JSON 拦截）。

    检查 id / task / cron / save_path / enabled 与 D4 字段（autonomy /
    full_autonomy / goal / goal_max_turns / catch_up / at）；给了 schedules_dir
    再查兄弟文件防同名撞车（正在编辑的文件经 ignore_file 跳过）。未知键不拦
    （数据保真），违规抛带明确中文报错的 ScheduleConfigError。
    """
    if not isinstance(data, dict):
        raise ScheduleConfigError("任务配置必须是 JSON 对象")
    task_id = data.get("id")
    if not isinstance(task_id, str) or not task_id.strip():
        raise ScheduleConfigError("id 必须是非空字符串")
    task_id = task_id.strip()
    if not _ID_FILENAME_RE.match(task_id):
        raise ScheduleConfigError(
            f"id {task_id!r} 含非法字符（只允许字母/数字/_.-，不允许空格与 /）"
        )
    if ".example." in task_id.lower():
        raise ScheduleConfigError(f"id {task_id!r} 不能含 .example.（示例模板命名空间）")
    task_body = data.get("task")
    if not isinstance(task_body, str) or not task_body.strip():
        raise ScheduleConfigError("task（任务内容）不能为空")
    cron = data.get("cron")
    if not isinstance(cron, str) or not cron.strip():
        raise ScheduleConfigError("cron 必须是非空字符串")
    try:
        CronTrigger.from_crontab(cron.strip())
    except (ValueError, TypeError) as exc:
        raise ScheduleConfigError(f"cron 表达式无效: {cron!r}（{exc}）") from exc
    save_path = data.get("save_path", "vault:Inbox/")
    if not isinstance(save_path, str):
        raise ScheduleConfigError("save_path 必须是字符串")
    validate_schedule_save_path(save_path)
    if not isinstance(data.get("enabled", True), bool):
        raise ScheduleConfigError("enabled 必须是布尔值")
    for key in ("requirements", "goal"):
        v = data.get(key)
        if v is not None and not isinstance(v, str):
            raise ScheduleConfigError(f"{key} 必须是字符串")
    autonomy = data.get("autonomy")
    if autonomy is not None:
        if not isinstance(autonomy, str) or autonomy not in AUTONOMY_CHOICES:
            raise ScheduleConfigError(
                f"autonomy 必须是 {list(AUTONOMY_CHOICES)} 之一，当前为 {autonomy!r}"
            )
    for key in ("full_autonomy", "catch_up"):
        v = data.get(key)
        if v is not None and not isinstance(v, bool):
            raise ScheduleConfigError(f"{key} 必须是布尔值")
    gmax = data.get("goal_max_turns")
    if gmax is not None:
        if isinstance(gmax, bool) or not isinstance(gmax, int) or gmax < 1:
            raise ScheduleConfigError("goal_max_turns 必须是 >= 1 的整数")
    at = data.get("at")
    if at is not None:
        if not isinstance(at, str) or not at.strip():
            raise ScheduleConfigError("at 必须是非空 ISO 8601 时间字符串（或省略）")
        try:
            datetime.fromisoformat(at.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise ScheduleConfigError(f"at 不是合法 ISO 8601 时间: {at!r}") from exc
    if schedules_dir is not None:
        target = Path(schedules_dir) / f"{task_id}.json"
        ignore_stem = Path(ignore_file).stem if ignore_file else None
        if target.exists() and ignore_stem != task_id:
            raise ScheduleConfigError(f"任务同名已存在: {target.name}（换个 id 或直接编辑既有任务）")


def atomic_write_task(path, data: dict) -> Path:
    """工单 04：原子写任务文件（临时文件 → rename；旧版留 .bak；中途异常无半截文件）。

    先序列化（json.dumps 早失败）再落盘；tmp 名 `.<name>.tmp` 不匹配面板与
    loader 的 `*.json` glob；失败时 finally 清掉 tmp，目标文件保持不变。
    """
    path = Path(path)
    text = json.dumps(data, ensure_ascii=False, indent=2)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        if path.exists():
            shutil.copy2(path, path.with_name(path.name + ".bak"))
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def delete_task_file(path) -> Path:
    """工单 04：原子删除任务文件 = 改名留 .bak（可恢复；旧 .bak 被覆盖）。"""
    path = Path(path)
    if not path.exists():
        raise ScheduleConfigError(f"任务文件不存在: {path.name}")
    bak = path.with_name(path.name + ".bak")
    path.replace(bak)
    return bak


def restore_task_bak(path) -> Path:
    """工单 04：从 .bak 恢复任务文件（无 .bak 报错；恢复后 .bak 消失）。"""
    path = Path(path)
    bak = path.with_name(path.name + ".bak")
    if not bak.exists():
        raise ScheduleConfigError(f"没有可恢复的备份: {bak.name}")
    bak.replace(path)
    return path


def set_task_enabled(path, enabled: bool) -> None:
    """写回 enabled 键（保留文件其余内容；工单 04 起走原子写 + .bak）。"""
    p = Path(path)
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ScheduleConfigError(f"{p.name}: 任务配置必须是 JSON 对象")
    data["enabled"] = bool(enabled)
    atomic_write_task(p, data)
def resolve_save_path(config: Config, save_path: str) -> Path:
    """把 save_path 前缀解析为绝对路径。"""
    validate_schedule_save_path(save_path)
    save_path = (save_path or "vault:Inbox/").strip()
    if save_path.startswith("vault:"):
        if config.vault_path is None:
            raise ScheduleConfigError(
                "save_path 指向 vault，但 javis.json 未配置知识库（knowledge_base）；"
                "请配置知识库或把 save_path 改为 workspace: 路径"
            )
        return (config.vault_path / save_path[len("vault:"):]).resolve()
    if save_path.startswith("workspace:"):
        return (config.project_root / save_path[len("workspace:"):]).resolve()
    return (config.project_root / save_path).resolve()


def _run_task(agent, config: Config, task: dict, on_done=None):
    """执行单个定时任务：autonomy 档（#149 工单 03）→ 跑 agent 研究 → 写结果到 save_path。

    - strict 档 / 无共享 state：地板 HITL 中断 = 任务失败（原失败路径，
      interrupts 读取修复后真正可达）；
    - proxy 档：中断 → pending（标记文件 + 既有 on_done 通知渠道，不 raise、
      不阻塞调度器）；
    - 每次执行追加 schedules/runs.jsonl 一行（12 键固定 schema，工单 07 目标任务携带 goal 尾键）；
      proxy+review 档再追加 reviews.jsonl 一行；断路器闭合 → 降级 strict。

    失败绝不静默：打印 traceback 到 stderr、在 save_path 写 .error.md 标记，
    再 re-raise 让调度器记录。
    """
    save_path = resolve_save_path(config, str(task.get("save_path", "")))
    save_path.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d")
    task_id = str(task.get("id") or "")
    sched_tid = f"sched-{task_id}"
    sched_dir = Path(config.schedules_dir)
    t0 = time.monotonic()

    # #149 工单 03：把 autonomy 档落到共享 permission_state（零重建，
    # 与 yolo/proxy 同一引用语义）；state 缺失时 no-op，回落常规 ask 路径。
    state = getattr(agent, "permission_state", None)
    autonomy = sched_autonomy.effective_autonomy(task, sched_dir)
    sched_autonomy.prepare_proxy_state(state, sched_tid, autonomy)

    # #149 工单 07：目标循环模式（task 的 goal 字段非空）——kernel 驱动目标回合，
    # 状态从全局 goals.json 恢复（模型侧 complete/blocked/预算写入即生效）；
    # 预算终态 = budget-transition（不跑 agent，一行 runs + 通知），
    # blocked/paused/终态 = 静默跳过。
    gplan = sched_goals.prepare_goal_turn(task) if sched_goals.has_goal(task) else None
    if gplan is not None and gplan.mode == sched_goals.MODE_BUDGET_TRANSITION:
        sched_autonomy.append_run(
            sched_dir,
            sched_autonomy.make_run_record(
                task_id, "goal-budget", autonomy,
                duration_s=round(time.monotonic() - t0, 3),
                goal_field=gplan.goal_field,
            ),
        )
        if on_done is not None:
            try:
                on_done(task, False, gplan.notify_detail)
            except Exception:  # 通知钩子失败不影响任务结果
                pass
        return
    if gplan is not None and gplan.mode.startswith("skip-"):
        # blocked/paused/终态：本 tick 静默跳过（无 runs 行、无通知）
        return

    verdict_rec = None
    pending_file: Path | None = None
    try:
        prompt = task["task"]
        req = task.get("requirements", "")
        if req:
            prompt = f"{prompt}\n\n要求：{req}"
        if gplan is not None and gplan.prompt_suffix:
            prompt = f"{prompt}\n\n{gplan.prompt_suffix}"

        # #107: 定时回合 tid 走 turn ContextVar（门/插队判定源）；共享键写入已封死。
        # finally 成对清理。
        from src.jump_in_queue import set_current_thread_id

        set_current_thread_id(sched_tid)
        try:
            result = agent.invoke(
                {"messages": [{"role": "user", "content": prompt}]},
                config={
                    **commands.thread_config(sched_tid),
                    "recursion_limit": max(10, int(getattr(config, "execution_max_steps", 200))),
                },
            )
        finally:
            set_current_thread_id(None)
        # 工单 03：invoke 后取本 thread 的 N 档流水线裁决记录（strict 档无记录，
        # 全空是正常态）；strict / 无 state 时不取，避免误挂旧档残留记录。
        if state is not None and autonomy != "strict":
            verdict_rec = proxy_reviewer.latest_thread_record(state, sched_tid)
        # HITL：定时任务无人审批。工单 03：proxy 档的中断落地 pending（无人可问），
        # 不再当失败；strict 档 / 无共享 state 仍走下方失败路径。
        # 注意：invoke 返回 dict，中断在 result["__interrupt__"]
        # （旧 getattr(result, "interrupts") 死读已修）。
        interrupts = (
            (result.get("__interrupt__") if isinstance(result, dict) else None)
            or getattr(result, "interrupts", None)
            or []
        )
        if interrupts:
            names = [
                a.get("name", "?")
                for i in interrupts
                for a in ((getattr(i, "value", None) or {}).get("action_requests") or [])
            ]
            if autonomy in ("proxy", "proxy+review") and state is not None:
                pending_file = _write_pending_marker(
                    save_path, task_id, stamp, task, names, verdict_rec
                )
                gfin = sched_goals.finish_goal_run(task, gplan)
                sched_autonomy.append_run(
                    sched_dir,
                    sched_autonomy.make_run_record(
                        task_id,
                        "pending",
                        autonomy,
                        verdict_rec=verdict_rec,
                        duration_s=round(time.monotonic() - t0, 3),
                        goal_field=(gfin.field if gfin else ""),
                    ),
                )
                if autonomy == "proxy+review" and verdict_rec:
                    sched_autonomy.append_review(
                        sched_dir,
                        sched_autonomy.make_review_record(task_id, verdict_rec),
                    )
                _cleanup_thread(agent, task_id)
                if on_done is not None:
                    try:
                        on_done(task, False, str(pending_file))
                    except Exception:  # 通知钩子失败不影响任务结果
                        pass
                return
            raise RuntimeError(
                f"任务 {task['id']} 触发了需人工审批的操作（{', '.join(names)}），"
                "定时任务无审批交互，已跳过。可在 javis.json permissions 设为 allow。"
            )
        texts = [m.content for m in result["messages"] if getattr(m, "type", "") == "ai"]
        if not texts:
            raise RuntimeError(f"任务 {task['id']} 未产出 AI 回答")
        body = texts[-1]
    except Exception:
        err = traceback.format_exc()
        print(f"[定时任务 {task['id']}] 执行失败:\n{err}", file=sys.stderr, flush=True)
        err_file = save_path / f"{task['id']}-{stamp}.error.md"
        err_file.write_text(
            f"# 定时任务失败 — {task['id']} — {stamp}\n\n"
            f"任务：{task.get('task', '')}\n\n```\n{err}\n```\n",
            encoding="utf-8",
        )
        gfin = sched_goals.finish_goal_run(task, gplan)
        sched_autonomy.append_run(
            sched_dir,
            sched_autonomy.make_run_record(
                task_id,
                "failed",
                autonomy,
                verdict_rec=verdict_rec,
                duration_s=round(time.monotonic() - t0, 3),
                error=err[:2000],
                goal_field=(gfin.field if gfin else ""),
            ),
        )
        if on_done is not None:
            try:
                on_done(task, False, str(err_file))
            except Exception:  # 通知钩子失败不影响任务异常传播
                pass
        raise

    file_path = save_path / f"{task_id}-{stamp}.md"
    header = f"# {task_id} — {stamp}\n\n"
    thread_id = sched_tid
    virtual_path = f"/vault/Inbox/{file_path.name}"
    pre_exists, pre_content = inbox_snapshots.read_pre_state(config.vault_path, virtual_path)
    inbox_snapshots.record_write(
        project_root(),
        thread_id=thread_id,
        checkpoint_id=f"sched-{task_id}-{stamp}",
        virtual_path=virtual_path,
        pre_exists=pre_exists,
        pre_content=pre_content,
    )
    file_path.write_text(header + body, encoding="utf-8")

    _cleanup_thread(agent, task_id)

    # #149 工单 03：runs.jsonl ok 行 + proxy+review 档 reviews.jsonl 行 +
    # 断路器闭合 → 任务降级 strict（仅成功路径做后置检查；last-event-wins，
    # 恢复走 sched_autonomy.restore_task）。
    gfin = sched_goals.finish_goal_run(
        task, gplan, artifact_path=str(file_path)
    ) if gplan else None
    sched_autonomy.append_run(
        sched_dir,
        sched_autonomy.make_run_record(
            task_id,
            "ok",
            autonomy,
            verdict_rec=verdict_rec,
            duration_s=round(time.monotonic() - t0, 3),
            goal_field=(gfin.field if gfin else ""),
        ),
    )
    if autonomy == "proxy+review" and verdict_rec:
        sched_autonomy.append_review(
            sched_dir, sched_autonomy.make_review_record(task_id, verdict_rec)
        )
    if (
        state is not None
        and autonomy != "strict"
        and proxy_reviewer.breaker_tripped(state, sched_tid)
        and not sched_autonomy.is_downgraded(sched_dir, task_id)
    ):
        sched_autonomy.record_downgrade(sched_dir, task_id, "断路器闭合（3 连拒 / 50 窗 10 拒）")

    if on_done is not None:
        try:
            if gfin is not None and gfin.suppress_ok:
                # 工单 07 G3：blocked / 预算终态不算正常成功，改发降级通知
                on_done(task, False, gfin.detail)
            else:
                on_done(task, True, str(file_path))
        except Exception:  # 通知钩子失败不影响任务结果
            pass



def run_task_now(agent, config: Config, task: dict, on_done=None) -> threading.Thread:
    """工单 05：立即触发一次定时任务执行（面板「立即运行」按钮），不经 cron。

    与 cron tick 共用同一执行 kernel（_run_task）= 同一执行路径与审计
    （.error.md / runs.jsonl 行 / on_done 通知渠道全同）。后台 daemon 线程
    执行，kernel 失败路径 re-raise 在此被吞（审计已先行落盘 + on_done 已
    触发），不炸调用侧（面板 / 调用者）。返回 Thread（name=javis-now-{id}，
    测试可 join；生产侧 fire-and-forget）。
    """
    task_id = str(task.get("id") or "now")

    def _runner() -> None:
        try:
            _run_task(agent, config, task, on_done=on_done)
        except Exception:  # noqa: BLE001
            # kernel 已打印 traceback、落 .error.md + runs failed 行并触发
            # on_done(False)；此处吞掉 re-raise，daemon 线程不留栈。
            pass

    th = threading.Thread(target=_runner, name=f"javis-now-{task_id}", daemon=True)
    th.start()
    return th

def _write_pending_marker(
    save_path: Path, task_id: str, stamp: str, task: dict, names: list, verdict_rec
) -> Path:
    """工单 03：pending 标记文件（待审批工具名 + AI 判定注记 + 暂停说明）。

    返回标记路径；写失败向上抛（外层 except 结算为 failed 并补 runs 审计行）。
    """
    pending_file = save_path / f"{task_id}-{stamp}.pending.md"
    lines = [
        f"# 定时任务 pending — {task_id} — {stamp}",
        "",
        f"任务：{str(task.get('task', '')).strip()}",
        "",
        f"待审批工具：{', '.join(names) if names else '（未知）'}",
    ]
    rec = verdict_rec if isinstance(verdict_rec, dict) else {}
    if rec.get("verdict") or rec.get("reasoning"):
        lines += [
            "",
            "AI 判定："
            f"{str(rec.get('verdict') or '未知')}"
            f"（风险 {str(rec.get('risk_class') or '未知')}，"
            f"置信度 {str(rec.get('confidence') or '未知')}）",
            f"理由：{str(rec.get('reasoning') or '').strip()}",
        ]
    lines += ["", "定时任务无审批交互，本回合暂停 pending。", ""]
    pending_file.write_text("\n".join(lines), encoding="utf-8")
    return pending_file


def _cleanup_thread(agent, task_id: str):
    """删除定时任务自己的 checkpoint 线程，避免累积污染 /sessions 与 checkpoints 表。

    任务结果已写文件，会话过程无保留价值；失败也不影响（静默跳过）。
    """
    checkpointer = getattr(agent, "checkpointer", None)
    if checkpointer is None:
        return
    try:
        checkpointer.delete_thread(f"sched-{task_id}")
    except Exception:
        pass


def register_jobs(scheduler: BackgroundScheduler, agent, config: Config, on_done=None) -> list[str]:
    """读取 schedules/*.json 并为每个 enabled 任务注册/替换 job，返回易读清单。

    replace_existing=True：重载时同名 job 直接替换，天然覆盖旧 cron。
    """
    tasks = load_schedules(config.schedules_dir)
    for task in tasks:
        cron = task.get("cron", "0 8 * * *")
        scheduler.add_job(
            _run_task,
            CronTrigger.from_crontab(cron),
            args=[agent, config, task, on_done],
            id=f"javis-{task['id']}",
            replace_existing=True,
        )
    return [f"{t['id']}({describe_cron(t.get('cron', '0 8 * * *'))})" for t in tasks]



def _dream_job(agent):
    """梦境沉淀进程内任务：每次执行前重读 jarvis.json；异常不炸穿调度器。"""
    from src import dream

    try:
        from src.config import load_config
        config = load_config()
        enabled, _cron = dream.dream_job_config(config)
        if not enabled:
            return
        print(f"[dream] {dream.run_dream(agent, config)}", file=sys.stderr)
    except Exception:  # noqa: BLE001
        traceback.print_exc(file=sys.stderr)


def register_dream_job(scheduler: BackgroundScheduler, agent, config: Config) -> str:
    """注册/替换/停用梦境沉淀 cron 任务（id=javis-dream），返回状态文本。"""
    from src import dream

    enabled, cron = dream.dream_job_config(config)
    if not enabled:
        try:
            scheduler.remove_job("javis-dream")
        except JobLookupError:
            pass
        return "dream: 已停用"
    try:
        trigger = CronTrigger.from_crontab(cron)
    except ValueError:
        return f"dream: cron 表达式无效（{cron!r}），未注册梦境任务"
    scheduler.add_job(_dream_job, trigger, args=[agent], id="javis-dream", replace_existing=True)
    return f"dream({describe_cron(cron)})"


def make_scheduler(agent, config: Config, on_done=None) -> BackgroundScheduler:
    """装配调度器：为每个 enabled 任务注册 CronTrigger + 梦境沉淀任务。"""
    scheduler = BackgroundScheduler()
    register_jobs(scheduler, agent, config, on_done=on_done)
    register_dream_job(scheduler, agent, config)
    return scheduler


def reload_schedules(scheduler: BackgroundScheduler, agent, config: Config, on_done=None) -> str:
    """移除全部 javis-* job，按 schedules/*.json 当前内容重新注册。

    返回「已重载」文本；无任务时也返回空清单说明。
    """
    for job in scheduler.get_jobs():
        if job.id.startswith("javis-"):
            job.remove()
    registered = register_jobs(scheduler, agent, config, on_done=on_done)
    dream_line = register_dream_job(scheduler, agent, config)
    if not registered:
        return f"已重载：schedules/ 下无 enabled 定时任务。 {dream_line}。"
    lines = [f"已重载 {len(registered)} 个定时任务:"] + [f"  - {r}" for r in registered]
    lines.append(f"  - {dream_line}")
    return "\n".join(lines)