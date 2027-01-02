"""定时检索调度器（二期，APScheduler）。

从 schedules/*.json 读取任务配置（时间/任务/保存路径/要求），用 APScheduler
注册定时触发；到点时调用主代理执行研究任务，把最终回答按 save_path 写文件。

save_path 前缀约定（工单 10，路径放开）：
- `vault:`      → 相对 Obsidian vault 根；必须落在可写区（顶层 Inbox / Reports
                   及其子路径，如 `vault:Inbox/`），`..` 逃逸拒绝
- `workspace:`  → 相对项目根（如 `workspace:out/`）
- 其它          → 相对项目根；绝对路径 / 盘符 / `..` 逃逸拒绝
- 缺键          → 默认 `vault:Inbox`；显式空串 `""` 拒绝（fail-fast，想改默认请删键）
- 未配置知识库（knowledge_base 留空）→ vault: 目标不可用，改用 workspace: 路径

#218 目录契约：save_path 恒为输出目录（不按扩展名推断类型）：
- 产物 = <save_path>/<task_id>-<stamp>.md；pending 标记 <task_id>-<stamp>.pending.md 同目录
- 结构化记录 <schedules_dir>/<task_id>.pending，处置入口 /sched-pending（#217）
- 文件形输入（末段带扩展名且无尾斜杠）校验即拒，提示改目录形式
- 含点目录名（out.v1/）须尾斜杠；文件输出能力 = 后续独立票，本票不实现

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
import weakref
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

from src import (
    commands,
    inbox_snapshots,
    proxy_reviewer,
    sched_autonomy,
    sched_goals,
    sched_idle,
)
from src.commands import project_root
from src.config import Config
from src.proxy_decide import AUTONOMY_CHOICES


class ScheduleConfigError(ValueError):
    pass


class HitlInterruptError(RuntimeError):
    """工单 06：HITL 地板异常——strict 档中断不重试，但仍走原结算路径。

    重试无意义（必然再次中断）；.error.md + runs failed + on_done + raise
    结算照常。RuntimeError 子类，既有 pytest.raises(RuntimeError) 兼容。
    """


RUN_RETRY_DELAY_S = 5.0  # 工单 06：瞬时失败后的重试固定延迟（测试可 monkeypatch 为 0）
MAX_RUN_ATTEMPTS = 2  # 工单 06：首跑 + 失败重试 1 次
IDLE_POLL_S = 5.0  # 工单 06：空闲门控轮询间隔
IDLE_MAX_WAIT_S = 30 * 60  # 工单 06：门控最长等待（超时放弃本次触发）
CATCH_UP_WINDOW_HOURS = 24.0  # 工单 06：catch-up 补跑回看窗口
JOB_LOCK_STALE_S = 2 * 3600  # 工单 06：跨进程锁陈旧判定阈值（宁可多判新，误判=重复跑）

# 工单 06：at 归档需移除进程内 job；#290：弱引用集合——调度器 shutdown/弃置
# （无强引用）后自动逐出，不再被登记列表钉住（旧 list 实现只增不减 → 慢泄漏：
# GUI 每项目各建一个 scheduler，旧实例连同 job store / executor 引用被永久保留）。
_LIVE_SCHEDULERS: weakref.WeakSet = weakref.WeakSet()
_PROC_JOB_LOCKS: dict = {}
_PROC_JOB_LOCKS_GUARD = threading.Lock()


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


class _FileSkipped(Exception):
    """#286：单文件跳过信号（_load_schedule_data / _validate_schedule_task 抛出）。

    reason=None → 静默跳过（strict 的 JSON 解析失败 / disabled 任务）；
    reason 为告警行 → 由 _load_schedule_files 收进 skipped 列表。
    """

    def __init__(self, reason: str | None = None) -> None:
        super().__init__(reason or "")
        self.reason = reason


def _load_schedule_data(path: Path, strict: bool) -> dict:
    """读取单个任务文件并做基础校验（#286，自 _load_schedule_files 拆出）。

    返回解析后的 JSON 对象；失败抛 _FileSkipped（JSON 解析失败：strict 静默、
    隔离路径带告警行）/ 非对象 JSON（strict 抛 ScheduleConfigError，隔离路径带
    告警行）/ disabled 任务（两模式均静默）。
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        if strict:
            raise _FileSkipped() from e  # strict：JSON 解析失败照旧静默跳过
        raise _FileSkipped(f"{path.name}: JSON 解析失败（{e}），已跳过") from e
    if not isinstance(data, dict):
        if strict:
            raise ScheduleConfigError(f"{path.name}: 内容不是 JSON 对象")
        raise _FileSkipped(f"{path.name}: 内容不是 JSON 对象，已跳过")
    if not data.get("enabled", True):
        raise _FileSkipped()  # disabled 任务静默跳过
    return data


def _validate_schedule_task(path: Path, data: dict, strict: bool) -> dict:
    """单个任务文件的字段校验（#286，自 _load_schedule_files 拆出）。

    缺 id/task / save_path 非法 / cron 无法构建触发器（仅隔离路径预检）→
    strict 抛 ScheduleConfigError（fail-fast），隔离路径抛 _FileSkipped（告警行）；
    成功返回带 file 名的任务 dict。
    """
    if not data.get("id") or not data.get("task"):
        if strict:
            raise ScheduleConfigError(f"{path.name}: 缺少 id 或 task")
        raise _FileSkipped(f"{path.name}: 缺少 id 或 task，已跳过")
    try:
        validate_schedule_save_path(str(data.get("save_path", "vault:Inbox/")))
    except ScheduleConfigError as e:
        if strict:
            raise ScheduleConfigError(f"{path.name}: {e}") from e
        raise _FileSkipped(f"{path.name}: {e}，已跳过") from e
    if not strict:
        # #286：register_jobs 会以 cron 构建 CronTrigger——隔离路径预检拦截，
        # 坏 cron 文件不再在移除全部 job 之后才炸（str() 归一非字符串 cron，
        # 与 register_jobs 的 task.get("cron", 默认) 取值口径一致）。
        try:
            CronTrigger.from_crontab(str(data.get("cron", "0 8 * * *")))
        except (ValueError, TypeError) as e:
            raise _FileSkipped(f"{path.name}: cron 表达式无效（{e}），已跳过") from e
    return {"file": path.name, **data}


def _load_schedule_files(schedules_dir: Path, strict: bool) -> tuple[list[dict], list[str]]:
    """schedules/*.json 逐文件加载内核（#286）。

    返回 (tasks, skipped)。strict=True（load_schedules 契约，启动/只读盘点
    路径）：缺 id/task / save_path 非法 / 非对象 JSON → raise
    ScheduleConfigError（fail-fast，#243 契约）；JSON 解析失败照旧静默跳过。

    strict=False（reload_schedules 隔离路径）：单个坏文件不再拖垮整次重载——
    JSON 解析失败 / 非对象 / 缺 id/task / save_path 非法 / cron 无法构建触发器
    → 跳过该文件并把告警行收进 skipped，好文件继续返回。cron 预检仅隔离路径
    做（strict 路径维持现状：坏 cron 延后到 register_jobs 抛错，_find_task /
    plan_catch_ups 等只读调用方不被无关坏文件拖垮）。
    """
    tasks: list[dict] = []
    skipped: list[str] = []
    schedules_dir = Path(schedules_dir)
    if not schedules_dir.exists():
        return tasks, skipped
    for path in sorted(schedules_dir.glob("*.json")):
        if ".example." in path.name:
            continue  # 跳过示例模板（*.example.json）
        try:
            data = _load_schedule_data(path, strict)
            tasks.append(_validate_schedule_task(path, data, strict))
        except _FileSkipped as s:
            if s.reason:
                skipped.append(s.reason)
    return tasks, skipped


def load_schedules(schedules_dir: Path) -> list[dict]:
    """读取 schedules/ 下所有 *.json 任务配置，过滤 disabled。"""
    tasks, _ = _load_schedule_files(schedules_dir, strict=True)
    return tasks


def _reject_bad_relative(rel: str, raw: str, label: str) -> None:
    """工单 10：拒绝逃逸目标根的相对路径（绝对 / 盘符 / 含 .. 段）。"""
    norm = rel.replace("\\", "/")
    if norm.startswith("/"):
        raise ScheduleConfigError(f"{label} 不接受绝对路径，当前为 {raw!r}")
    if len(norm) >= 2 and norm[1] == ":":
        raise ScheduleConfigError(f"{label} 不接受盘符路径，当前为 {raw!r}")
    if ".." in norm.split("/"):
        raise ScheduleConfigError(f"{label} 不能含 .. 逃逸，当前为 {raw!r}")


def validate_schedule_save_path(save_path: str) -> None:
    """工单 10：save_path 三分支校验（vault 可写区 / workspace 相对 / 裸相对）。

    - vault:  相对路径 + 必须落在 vault 可写区（顶层 Inbox / Reports 及子路径，
              复用 vault_guard.is_writable_vault_path；.. 逃逸先拒）
    - workspace: / 裸相对：拒绝绝对路径、盘符、.. 逃逸
    - 空串拒绝（缺键时默认为 vault:Inbox；想改默认请删键而非写空串）
    - 目录契约（#218）：末段带文件扩展名且无尾斜杠 → 拒绝（save_path 是输出目录）
    """
    raw = (save_path or "").strip()
    if not raw:
        raise ScheduleConfigError(
            "save_path 不能为空（缺键时默认为 vault:Inbox；想改默认请删键而非写空串）"
        )
    norm = raw.replace("\\", "/")
    if not norm.endswith("/") and _FILE_LIKE_RE.search(norm.rsplit("/", 1)[-1]):
        raise ScheduleConfigError(
            f"save_path 是输出目录（产物写 <save_path>/<task_id>-<stamp>.md），"
            f"不接受文件路径 {raw!r}；请改为目录形式（含点目录名须尾斜杠，如 out.v1/）"
        )
    if norm.startswith("vault:"):
        rel = norm[len("vault:") :].strip("/")
        if ".." in rel.split("/"):
            raise ScheduleConfigError(
                f"save_path 不在 vault 可写区（vault 顶层 Inbox / Reports 及其子路径），"
                f"当前为 {raw!r}"
            )
        from src.vault_guard import is_writable_vault_path

        if not is_writable_vault_path(f"/vault/{rel}"):
            raise ScheduleConfigError(
                f"save_path 不在 vault 可写区（vault 顶层 Inbox / Reports 及其子路径），"
                f"当前为 {raw!r}"
            )
        return
    if norm.startswith("workspace:"):
        _reject_bad_relative(norm[len("workspace:") :], raw, "workspace: 目标")
        return
    _reject_bad_relative(norm, raw, "save_path")


# #242：大小写不敏感文件系统（Windows NTFS / macOS APFS）——真实目标比较用大小写不敏感
# 等价，与 vault_guard 可写区判定互认大小写变体的口径（#179）保持一致。
_CI_FS = os.path.normcase("A") == os.path.normcase("a")


def _resolved_under(target: Path, root: Path) -> bool:
    """#242：真实目标是否等于真实根或位于其内（ci 文件系统大小写不敏感比较）。"""
    t, b = str(target), str(root)
    if _CI_FS:
        t, b = t.lower(), b.lower()
    return t == b or t.startswith(b.rstrip(os.sep) + os.sep)


def _actual_top_segment(target: Path, root: Path) -> str:
    """#242：真实目标在真实根下的首个实际路径段；空串 = 目标即根本身。"""
    t, b = str(target), str(root)
    if _CI_FS:
        tl, bl = t.lower(), b.lower()
        if tl == bl:
            return ""
        base = bl.rstrip(os.sep) + os.sep
        if not tl.startswith(base):
            return ""
        return tl[len(base) :].split(os.sep)[0]
    if target == root:
        return ""
    try:
        return target.relative_to(root).parts[0]
    except ValueError:
        return ""


def _post_resolution_guard(
    resolved: Path, actual_root: Path, raw: str, vault_writable: bool
) -> None:
    """#242：symlink/junction 解析后对真实目标复检；任务启动前 fail。

    `Path.resolve()` 会跟随符号链接/junction，词法合法的目标可能真实越界：
    - vault：真实目标须仍在真实 vault 根内，且顶层实际段落在可写区
      Inbox/Reports（复用 vault_guard.is_writable_vault_path 判据）——同时拒
      「vault 内 symlink 指向可写区外」与「vault 根自身为 symlink/junction」；
    - workspace: / 裸相对：真实目标须仍在真实 project_root 内
      （workspace: 空 rel 允许根本身）。

    不存在的末级目录同被覆盖：resolve() 只跟随已存在的父链、尾段按词法追加，
    故「父目录 symlink + 新建子目录」逃逸被同一检查捕获。失败抛
    ScheduleConfigError：不创建目录、不写产物、不留下误导性 ok/pending 状态
    （抛出点在 _run_task_body 第一步 / dispose 产物落盘前）。
    """
    if not _resolved_under(resolved, actual_root):
        raise ScheduleConfigError(
            f"save_path {raw!r} 经 symlink/junction 解析到 {resolved}，"
            f"已逃逸真实根（{actual_root}），拒绝写入（#242）"
        )
    if not vault_writable:
        return
    top = _actual_top_segment(resolved, actual_root)
    from src.vault_guard import is_writable_vault_path

    if not is_writable_vault_path(f"/vault/{top}/" if top else "/vault/"):
        raise ScheduleConfigError(
            f"save_path {raw!r} 经 symlink/junction 解析到 {resolved}，"
            "顶层实际段不在 vault 可写区（Inbox/Reports），拒绝写入（#242）"
        )


_ID_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*$")

# #218：save_path 目录契约——文件形输入检测（末段带文件扩展名且无尾斜杠 = 拒绝）
_FILE_LIKE_RE = re.compile(r"\.[A-Za-z0-9]{1,8}$")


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
def _notify_on_done(on_done, task: dict, ok: bool, detail: str, status: str = "") -> None:
    """工单 10：on_done 通知出口统一（三态 status = ok/failed/pending/skipped）。

    3 参旧 receiver 自动降级（inspect 签名探测；探测异常按 3 参处理）；
    on_done is None 最先短路；钩子调用异常整层吞掉，不影响任务结果。
    """
    if on_done is None:
        return
    import inspect

    nargs = 3
    try:
        params = list(inspect.signature(on_done).parameters.values())
        if any(
            p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
            for p in params
        ):
            nargs = 4
        elif len(
            [p for p in params if p.kind == inspect.Parameter.POSITIONAL_OR_KEYWORD]
        ) >= 4:
            nargs = 4
    except (TypeError, ValueError):
        nargs = 3
    try:
        if nargs == 4:
            on_done(task, ok, detail, status)
        else:
            on_done(task, ok, detail)
    except Exception:  # 通知钩子失败不影响任务结果
        pass


def resolve_save_path(config: Config, save_path: str) -> Path:
    """把 save_path 前缀解析为绝对路径（工单 10；#242：解析后真实目标复检防 symlink 逃逸）。"""
    raw = (save_path or "").strip() or "vault:Inbox"
    validate_schedule_save_path(raw)
    norm = raw.replace("\\", "/")
    if norm.startswith("vault:"):
        if config.vault_path is None:
            raise ScheduleConfigError(
                "save_path 指向 vault，但 jarvis.json 未配置知识库（knowledge_base）；"
                "请配置知识库或把 save_path 改为 workspace: 路径"
            )
        rel = norm[len("vault:") :].strip("/")
        resolved = (config.vault_path / rel).resolve()
        _post_resolution_guard(resolved, config.vault_path.resolve(), raw, True)
    elif norm.startswith("workspace:"):
        resolved = (config.project_root / norm[len("workspace:") :]).resolve()
        _post_resolution_guard(resolved, config.project_root.resolve(), raw, False)
    else:
        resolved = (config.project_root / norm).resolve()
        _post_resolution_guard(resolved, config.project_root.resolve(), raw, False)
    # #218 目录契约：目标已存在时必须是目录（指向已存在文件 = 配置错误，明确报错）
    if resolved.is_file():
        raise ScheduleConfigError(
            f"save_path 是输出目录（产物写 <save_path>/<task_id>-<stamp>.md），"
            f"当前指向已存在的文件 {str(resolved)!r}；请改指其所在目录（或父目录）"
        )
    return resolved


def _proc_lock(task_id: str) -> threading.Lock:
    """工单 06：per-任务进程内锁（懒创建；同进程重复触发串行去重）。"""
    with _PROC_JOB_LOCKS_GUARD:
        lock = _PROC_JOB_LOCKS.get(task_id)
        if lock is None:
            lock = threading.Lock()
            _PROC_JOB_LOCKS[task_id] = lock
        return lock


def _takeover_or_reject_lock_dir(
    lock_dir, lock: threading.Lock, pid: str, stale_seconds: float
) -> bool:
    """目录锁已存在：判定 自己残留 / 他人 fresh / 陈旧接管（#250 RC4）。

    由 acquire_job_lock 的 FileExistsError 分支原样抽出（语义逐行不变）：
    owner == 自己 pid → 自己残留（崩在释放前），保留进程锁；他人且未陈旧
    → 释放返回 False；陈旧 → 写自己 pid 接管 + 回读校验（败者不 rmtree），
    成功后刷新目录 mtime（os.utime best-effort，失败仅不刷新）。
    返回 True = 调用方保留进程锁；返回 False = 此处已释放进程锁。
    """
    pid_file = lock_dir / "pid"
    try:
        owner = pid_file.read_text(encoding="utf-8").strip()
    except OSError:
        owner = ""
    try:
        mtime = lock_dir.stat().st_mtime
    except OSError:
        lock.release()
        return False
    if owner == pid:
        return True  # 自己上次残留的锁（进程崩在释放前）
    if time.time() - mtime <= stale_seconds:
        lock.release()
        return False
    try:  # 陈旧锁接管：写自己 pid，回读校验（败者不 rmtree）
        pid_file.write_text(pid, encoding="utf-8")
        if pid_file.read_text(encoding="utf-8").strip() != pid:
            lock.release()
            return False
    except OSError:
        lock.release()
        return False
    # #250：接管成功后刷新目录 mtime，使后续「陈旧接管」被 fresh 判定挡掉
    try:
        os.utime(lock_dir)
    except OSError:
        pass
    return True


def acquire_job_lock(sched_dir, task_id: str, stale_seconds: float = JOB_LOCK_STALE_S) -> bool:
    """工单 06：per-job 跨进程/跨线程锁（schedules/.lock-<task>/pid 目录锁）。

    两级：① 进程内 per-任务 Lock 非阻塞（同进程重复触发立即跳过）；
    ② 目录锁：自己残留 → 重新持有；他人且未陈旧 → False；陈旧（>stale）
    → 写自己 pid 接管并回读校验（竞态败者不删他人目录）。
    成功 = True（需 release_job_lock）；失败 = False。
    """
    lock = _proc_lock(task_id)
    if not lock.acquire(blocking=False):
        return False
    try:
        sched_dir = Path(sched_dir)
        sched_dir.mkdir(parents=True, exist_ok=True)
        lock_dir = sched_dir / f".lock-{task_id}"
        pid = str(os.getpid())
        try:
            lock_dir.mkdir()
        except FileExistsError:
            return _takeover_or_reject_lock_dir(lock_dir, lock, pid, stale_seconds)
        (lock_dir / "pid").write_text(pid, encoding="utf-8")
        return True
    except OSError:
        lock.release()
        return False


def release_job_lock(sched_dir, task_id: str) -> None:
    """工单 06：释放 per-job 锁（进程内 + 目录锁；仅删 owner 为自己/空的目录）。

    #250：改为「先清目录，后放进程锁」——旧顺序在 release 窗口存在双持有
    （第二个持有者可同时拿到进程锁与目录，T7 RED 复现）；清目录失败仍放
    进程锁（只删 owner 自己的目录），不死锁。
    """
    try:
        lock_dir = Path(sched_dir) / f".lock-{task_id}"
        pid_file = lock_dir / "pid"
        try:
            owner = pid_file.read_text(encoding="utf-8").strip()
        except OSError:
            owner = ""
        if owner in ("", str(os.getpid())):
            pid_file.unlink(missing_ok=True)
            lock_dir.rmdir()
        # owner 是他人 → 不动（接管窗口里新 owner 可能已写入）
    except OSError:
        pass
    with _PROC_JOB_LOCKS_GUARD:
        lock = _PROC_JOB_LOCKS.get(task_id)
    if lock is not None:
        try:
            lock.release()
        except RuntimeError:
            pass


def idle_gate_wait(is_busy, poll_s=IDLE_POLL_S, max_wait_s=IDLE_MAX_WAIT_S, sleep=time.sleep) -> bool:
    """工单 06：交互空闲门控——轮询 is_busy 直至空闲或超 max_wait_s。

    fail-open：is_busy 自身抛异常 = 当空闲；判「waited + poll_s >= max_wait_s」
    先于 sleep；poll_s/max_wait_s/sleep 全走参数（def 时绑定，monkeypatch 生效）。
    返回 True = 空闲（或 fail-open）可执行；False = 超时放弃本次触发。
    """
    waited = 0.0
    while True:
        try:
            busy = bool(is_busy())
        except Exception:  # fail-open：门本身坏 = 当空闲
            return True
        if not busy:
            return True
        if waited + poll_s >= max_wait_s:
            return False
        sleep(poll_s)
        waited += poll_s


def _idle_gated_run(agent, config: Config, task: dict, on_done=None):
    """工单 06：cron tick 空闲门控包装（job callable；register_jobs / 重载 / at 注册共用）。

    门不过（交互会话一直忙碌）→ stderr + on_done(False) 放弃本次触发（不写
    runs、不跑 kernel）；过了 → _run_task（跨进程锁 wrapper）；一次性 at 任务
    跑完自动归档（enabled=False + 移除进程内 job，归档失败不影响已出结果）。
    """
    if not idle_gate_wait(sched_idle.interactive_busy, poll_s=IDLE_POLL_S, max_wait_s=IDLE_MAX_WAIT_S):
        detail = "交互会话一直忙碌，放弃本次触发（工单 06 空闲门控）"
        print(f"[定时任务 {task.get('id')}] {detail}", file=sys.stderr, flush=True)
        _notify_on_done(on_done, task, False, detail, "skipped")
        return
    _run_task(agent, config, task, on_done=on_done)
    if task.get("at"):
        try:
            archive_at_task(config, task)
        except Exception:  # 归档失败不影响本次执行结果
            traceback.print_exc(file=sys.stderr)


def parse_at(raw) -> datetime | None:
    """工单 06：解析一次性任务 at 字段（ISO 8601；Z → UTC；aware → 本地 naive）。

    空 / 坏值 → None（调用侧按「无 at」处理，不影响 cron 注册）。
    """
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def register_at_jobs(scheduler: BackgroundScheduler, agent, config: Config, on_done=None, tasks: list[dict] | None = None) -> list[str]:
    """工单 06：注册一次性 (at) 任务（DateTrigger；仅 at > now；job id javis-at-{id}）。

    叠加在 cron job 上（at 任务的 cron 条目仍由 register_jobs 照常注册）；
    过期 / 坏 at 值静默跳过。返回易读描述清单。
    tasks：#286 重载隔离路径传入已逐文件校验的任务清单；None = 现读。
    """
    lines = []
    now = datetime.now()
    if tasks is None:
        tasks = load_schedules(config.schedules_dir)
    for task in tasks:
        at_dt = parse_at(task.get("at"))
        if at_dt is None or at_dt <= now:
            continue
        scheduler.add_job(
            _idle_gated_run,
            DateTrigger(run_date=at_dt),
            args=[agent, config, task, on_done],
            id=f"javis-at-{task['id']}",
            replace_existing=True,
        )
        lines.append(f"{task['id']}（一次性 {at_dt:%Y-%m-%d %H:%M} 触发，cron {describe_cron(task.get('cron', '0 8 * * *'))}）")
    return lines


def archive_at_task(config: Config, task: dict) -> None:
    """工单 06：一次性 at 任务终态归档——enabled=False 原子写（工单 04 路径，
    文件没了静默）+ dict 同步 + 移除全部活调度器的 javis-at-{id}/javis-{id} job（容错）。"""
    task_id = str(task.get("id") or "")
    target = Path(config.schedules_dir) / str(task.get("file") or f"{task_id}.json")
    if target.exists():
        set_task_enabled(target, False)
        task["enabled"] = False
    # #290：list() 快照迭代——WeakSet 遍历中实例被逐出（GC）不影响快照；
    # 快照持强引用，遍历期间实例不会被回收，remove_job 容错已兜住陈旧条目。
    for live in list(_LIVE_SCHEDULERS):
        for job_id in (f"javis-at-{task_id}", f"javis-{task_id}"):
            try:
                live.remove_job(job_id)
            except JobLookupError:
                pass


def missed_fire_times(cron: str, now: datetime | None = None, window_hours: float = CATCH_UP_WINDOW_HOURS) -> list[datetime]:
    """工单 06：回看窗口内 cron 已过的到点（坏 cron → []；上限 10000 个）。

    CronTrigger.get_next_fire_time 从 ref - window 起递推，收 <= ref 的到点；
    aware ref 转本地 naive（触发器系统全程 naive 本地时）。
    """
    ref = now if now is not None else datetime.now()
    if ref.tzinfo is not None:
        ref = ref.astimezone().replace(tzinfo=None)
    try:
        trigger = CronTrigger.from_crontab(str(cron))
    except (ValueError, TypeError):
        return []
    fires: list[datetime] = []
    nxt = trigger.get_next_fire_time(None, ref - timedelta(hours=window_hours))
    while nxt is not None and len(fires) < 10000:
        naive_nxt = nxt.replace(tzinfo=None) if nxt.tzinfo is not None else nxt
        if naive_nxt > ref:
            break
        fires.append(naive_nxt)
        nxt = trigger.get_next_fire_time(nxt, nxt)
    return fires


def _catched_marker(sched_dir, task_id: str) -> Path:
    """工单 06：catch-up 已补跑标记（.catched-{id} 隐藏文件，非 .json，不碰 loader glob）。"""
    return Path(sched_dir) / f".catched-{task_id}"


def _last_catched_ts(sched_dir, task_id: str):
    """工单 06：最近 catch-up 标记时间戳（mtime）；无标记 = None。"""
    try:
        return _catched_marker(sched_dir, task_id).stat().st_mtime
    except OSError:
        return None


def mark_catched(sched_dir, task_id: str) -> None:
    """工单 06：写 catch-up 标记（先于 kernel 落盘；失败不阻断任务执行）。"""
    try:
        Path(sched_dir).mkdir(parents=True, exist_ok=True)
        _catched_marker(sched_dir, task_id).write_text("", encoding="utf-8")
    except OSError:
        pass


def catch_up_due(sched_dir, task: dict, now: datetime | None = None) -> bool:
    """工单 06：任务是否需 catch-up 补跑（catch_up=true 且窗口内有未标记的到点）。

    无标记 = 需补；有标记 = 只补晚于标记的到点。
    """
    if not task.get("catch_up"):
        return False
    ref = now if now is not None else datetime.now()
    last = _last_catched_ts(sched_dir, str(task.get("id") or ""))
    for fire in missed_fire_times(task.get("cron", "0 8 * * *"), now=ref):
        if last is None or fire.timestamp() > last:
            return True
    return False


def plan_catch_ups(config: Config) -> list[dict]:
    """工单 06：列出需 catch-up 补跑的任务（load_schedules 已滤 enabled）。"""
    sched_dir = Path(config.schedules_dir)
    return [task for task in load_schedules(sched_dir) if catch_up_due(sched_dir, task)]


def run_catch_ups(agent, config: Config, on_done=None) -> int:
    """工单 06：启动时对窗口回跑 catch-up 补跑（daemon 线程逐任务串行）。

    门控不过 → 放弃该任务（stderr + on_done(False)，不标记、不跑 kernel）；
    过了 → 先 mark_catched 再 _run_task（kernel 异常吞掉，审计先行落盘）。
    返回需补跑任务数（0 = 不起线程）。
    """
    due = plan_catch_ups(config)
    if not due:
        return 0

    def _run_all() -> None:
        for task in due:
            task_id = str(task.get("id") or "")
            if not idle_gate_wait(sched_idle.interactive_busy, poll_s=IDLE_POLL_S, max_wait_s=IDLE_MAX_WAIT_S):
                detail = "交互会话一直忙碌，放弃本次 catch-up 补跑（工单 06）"
                print(f"[定时任务 {task_id}] {detail}", file=sys.stderr, flush=True)
                _notify_on_done(on_done, task, False, detail, "skipped")
                continue
            mark_catched(config.schedules_dir, task_id)
            try:
                _run_task(agent, config, task, on_done=on_done)
            except Exception:  # kernel 已落审计 + 通知，这里吞掉防线程崩
                traceback.print_exc(file=sys.stderr)

    th = threading.Thread(target=_run_all, name="javis-catch-up", daemon=True)
    th.start()
    return len(due)


def _run_task(agent, config: Config, task: dict, on_done=None):
    """工单 06：_run_task_body 外层 per-job 跨进程锁（目录锁 + 进程内 Lock）。

    拿不到锁（他人进程/线程在跑）→ 跳过本次执行（stderr + on_done(False)，
    不写 runs）；拿到 → _run_task_body + finally 释放。run_task_now 亦走此 wrapper。
    """
    task_id = str(task.get("id") or "untitled")
    sched_dir = Path(config.schedules_dir)
    if not acquire_job_lock(sched_dir, task_id):
        detail = "已被其他进程/线程执行，跳过本次执行"
        print(f"[定时任务 {task_id}] {detail}（工单 06 跨进程锁）", file=sys.stderr, flush=True)
        _notify_on_done(on_done, task, False, detail, "skipped")
        return
    try:
        _run_task_body(agent, config, task, on_done=on_done)
    finally:
        release_job_lock(sched_dir, task_id)


@dataclass
class _TaskRunContext:
    """#303 原地分段：_prepare_task_run 产出的 run 上下文（纯搬家载体，无逻辑）。

    字段与原 _run_task_body 行段 853-870 一一对应，供后续 stage 复用。
    """

    save_path: Path
    stamp: str
    task_id: str
    sched_tid: str
    sched_dir: Path
    t0: float
    state: object | None
    autonomy: str


@dataclass
class _TaskRunGovern:
    """#303 原地分段：_govern_task_run 产出的治理决定（纯搬家载体，无逻辑）。

    proceed=False = 治理段已完成早退序列（写审计 + finish_goal_run +
    _notify_on_done + return）或静默跳过，编排壳直接 return。
    """

    proceed: bool
    gplan: sched_goals.GoalPlan | None = None
    prev_art_note: str = ""


def _prepare_task_run(agent, config: Config, task: dict) -> _TaskRunContext:
    """#303 原地分段（原 _run_task_body 行段 853-870）：save_path 解析/mkdir +
    命名计时 + autonomy 注入；返回 run 上下文（stamp/sched_tid/paths/autonomy 态）。
    """
    save_path = resolve_save_path(config, str(task.get("save_path", "")))
    try:
        save_path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ScheduleConfigError(f"save_path 目录不可创建（{exc}）：{save_path}") from exc
    # #168: tick 产物秒级时间戳（同日多 tick 不再互相覆盖产物；
    # .error.md / .pending.md / inbox 快照 checkpoint_id 继承同一命名）。
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")
    task_id = str(task.get("id") or "")
    sched_tid = f"sched-{task_id}"
    sched_dir = Path(config.schedules_dir)
    t0 = time.monotonic()

    # #149 工单 03：把 autonomy 档落到共享 permission_state（零重建，
    # 与 yolo/proxy 同一引用语义）；state 缺失时 no-op，回落常规 ask 路径。
    state = getattr(agent, "permission_state", None)
    autonomy = sched_autonomy.effective_autonomy(task, sched_dir)
    sched_autonomy.prepare_proxy_state(state, sched_tid, autonomy)
    return _TaskRunContext(
        save_path=save_path,
        stamp=stamp,
        task_id=task_id,
        sched_tid=sched_tid,
        sched_dir=sched_dir,
        t0=t0,
        state=state,
        autonomy=autonomy,
    )


def _govern_task_run(task: dict, on_done, run: _TaskRunContext) -> _TaskRunGovern:
    """#303 原地分段（原 _run_task_body 行段 872-942）：goal 分支 + pending 去重
    治理 + prev-artifact 注记；返回「继续 / 早退」决定（见 _TaskRunGovern）。
    """
    task_id = run.task_id
    sched_tid = run.sched_tid
    sched_dir = run.sched_dir
    t0 = run.t0
    autonomy = run.autonomy
    save_path = run.save_path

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
        _notify_on_done(on_done, task, False, gplan.notify_detail, "skipped")
        return _TaskRunGovern(proceed=False)
    if gplan is not None and gplan.mode.startswith("skip-"):
        # blocked/paused/终态：本 tick 静默跳过（无 runs 行、无通知）
        return _TaskRunGovern(proceed=False)

    # #217 重复触发治理：已有 pending 记录时后续 tick 合并/跳过（agent 零调用），
    # 记 skipped 终态行 + on_done 通知，同一待审批项不无限堆积。
    # #243 fail-closed：记录损坏/不可读 → 阻止自动重跑（人工处置），不猜记录内容。
    try:
        pending_rec = sched_autonomy.read_pending_record(sched_dir, task_id)
    except sched_autonomy.PendingRecordCorrupt as exc:
        detail = (
            f"pending 记录损坏/不可读，阻止自动重跑（#243 fail-closed）: {exc}；"
            "人工处置 = 检查/修复/删除记录文件后重触发"
        )
        print(f"[定时任务 {task_id}] {detail}", file=sys.stderr, flush=True)
        gfin = sched_goals.finish_goal_run(task, gplan)
        sched_autonomy.append_run(
            sched_dir,
            sched_autonomy.make_run_record(
                task_id, "skipped", autonomy,
                duration_s=round(time.monotonic() - t0, 3), error=detail,
                goal_field=(gfin.field if gfin else ""),
            ),
        )
        _notify_on_done(on_done, task, False, detail, "skipped")
        return _TaskRunGovern(proceed=False)
    if pending_rec is not None:
        detail = (
            f"合并入既有 pending（thread={sched_tid}），"
            "经 /sched-pending approve|reject|cancel 处置（#217 重复触发治理）"
        )
        print(f"[定时任务 {task_id}] {detail}", file=sys.stderr, flush=True)
        gfin = sched_goals.finish_goal_run(task, gplan)
        sched_autonomy.append_run(
            sched_dir,
            sched_autonomy.make_run_record(
                task_id, "skipped", autonomy,
                duration_s=round(time.monotonic() - t0, 3), error=detail,
                goal_field=(gfin.field if gfin else ""),
            ),
        )
        _notify_on_done(on_done, task, False, detail, "skipped")
        return _TaskRunGovern(proceed=False)

    # #168: run-continue / 预算收尾轮 prompt 携带上一 tick 产物指针
    # （先读再续做，不重做已确认完成的工作）。
    prev_art_note = ""
    if gplan is not None and gplan.mode in (sched_goals.MODE_RUN_CONTINUE, sched_goals.MODE_RUN_BUDGET):
        prev_art = _latest_artifact(save_path, task_id)
        if prev_art:
            prev_art_note = (
                "\n\n【上一 tick 产物】" + prev_art + "\n"
                "开始执行前先读取该文件，确认上一轮已完成与剩余工作，从那里接着做；"
                "不重做已确认完成的工作。"
            )

    return _TaskRunGovern(proceed=True, gplan=gplan, prev_art_note=prev_art_note)


def _run_task_with_retry(agent, config: Config, task: dict, on_done, run: _TaskRunContext, gplan, prev_art_note: str):
    """#303 原地分段（原 _run_task_body 行段 944-1072）：重试壳 + prompt 构造 +
    agent 调用 + verdict 抓取 + 成功检测 + 失败结算；HITL → pending 段落抽出为
    _park_hitl_pending（原行段 978-1036）。

    返回：成功 = (body, verdict_rec)；proxy 档 HITL pending 已结算 = None（编排壳
    直接 return）；失败 = 结算完成后 re-raise（原语义，调度器记录）。
    """
    save_path = run.save_path
    stamp = run.stamp
    task_id = run.task_id
    sched_tid = run.sched_tid
    sched_dir = run.sched_dir
    t0 = run.t0
    state = run.state
    autonomy = run.autonomy

    attempt = 0  # 工单 06：瞬时失败重试（MAX_RUN_ATTEMPTS = 首跑 + 1 次重试）
    while True:
        attempt += 1
        verdict_rec = None
        try:
            prompt = task["task"]
            req = task.get("requirements", "")
            if req:
                prompt = f"{prompt}\n\n要求：{req}"
            if gplan is not None and gplan.prompt_suffix:
                prompt = f"{prompt}\n\n{gplan.prompt_suffix}"
            if prev_art_note:
                prompt += prev_art_note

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
            # 注意：invoke 返回 dict，中断在 result["__interrupt__"]
            # （旧 getattr(result, "interrupts") 死读已修）。
            interrupts = (
                (result.get("__interrupt__") if isinstance(result, dict) else None)
                or getattr(result, "interrupts", None)
                or []
            )
            if interrupts:
                # HITL：定时任务无人审批。工单 03：proxy 档的中断落地 pending（无人可问），
                # 不再当失败；strict 档 / 无共享 state 仍走下方失败路径。
                _park_hitl_pending(agent, task, on_done, run, gplan, interrupts, verdict_rec)
                return None  # proxy 档 pending 已结算（标记+记录+审计+notify）；strict 档已在内部 raise
            texts = [m.content for m in result["messages"] if getattr(m, "type", "") == "ai"]
            if not texts:
                raise RuntimeError(f"任务 {task['id']} 未产出 AI 回答")
            body = texts[-1]
            break  # 工单 06：成功——落产物（重试只在失败时发生）
        except Exception as exc:
            if attempt < MAX_RUN_ATTEMPTS and not isinstance(exc, HitlInterruptError):
                print(
                    f"[定时任务 {task_id}] 瞬时失败（{exc!r}），{RUN_RETRY_DELAY_S:.0f}s 后重试（第 {attempt}/{MAX_RUN_ATTEMPTS} 次）",
                    file=sys.stderr, flush=True,
                )
                time.sleep(RUN_RETRY_DELAY_S)
                continue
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
            _notify_on_done(on_done, task, False, str(err_file), "failed")
            raise

    return body, verdict_rec


def _park_hitl_pending(agent, task: dict, on_done, run: _TaskRunContext, gplan, interrupts, verdict_rec) -> None:
    """#303 原地分段（原 _run_task_body 行段 978-1036）：HITL 中断处置。

    定时任务无人审批。工单 03：proxy 档的中断落地 pending（无人可问），不再当
    失败；strict 档 / 无共享 state raise HitlInterruptError（不重试，向上传入
    _run_task_with_retry 的失败结算路径）。
    """
    save_path = run.save_path
    stamp = run.stamp
    task_id = run.task_id
    sched_tid = run.sched_tid
    sched_dir = run.sched_dir
    t0 = run.t0
    state = run.state
    autonomy = run.autonomy

    names = _interrupt_names(interrupts)
    if autonomy in ("proxy", "proxy+review") and state is not None:
        pending_file = _write_pending_marker(
            save_path, task_id, stamp, task, names, verdict_rec
        )
        # #217：结构化 pending 记录（重启可识别 + /sched-pending 处置数据源）；
        # save_path 存配置原值（dispose 时经 resolve_save_path 再解析）。
        # #243：原子持久化——落盘失败必须显式上抛（不静默宣称 pending 成功，
        # 防「无记录却宣称可处置」误报）；HitlInterruptError 不重试（快失败）。
        try:
            sched_autonomy.write_pending_record(
                sched_dir, task_id, sched_tid,
                str(task.get("save_path") or "vault:Inbox"), autonomy,
                names=",".join(names),
            )
        except sched_autonomy.PendingRecordError as exc:
            raise HitlInterruptError(
                f"任务 {task['id']} 的 HITL 中断 pending 记录写入失败（{exc}）；"
                "本轮按失败处理（不宣称 pending 成功），人工检查磁盘/权限"
            ) from exc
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
        # #217: pending = 可恢复暂停，goal 缺省/非终态时线程保留供 approve
        # 断点恢复（清理只在 dispose 终态路径）。
        # #168 goal 门控（与成功路径同判据）：goal 终态（complete / budget_limited）
        # 下无 run-continue 可续 → 照旧清理，避免残留无用线程。
        if gplan is not None and not sched_goals.should_retain_thread(task_id):
            _cleanup_thread(agent, task_id)
        _notify_on_done(on_done, task, False, str(pending_file), "pending")
        return
    raise HitlInterruptError(
        f"任务 {task['id']} 触发了需人工审批的操作（{', '.join(names)}），"
        "定时任务无审批交互，已跳过。可在 javis.json permissions 设为 allow。"
    )


def _settle_task_success(agent, config: Config, task: dict, on_done, run: _TaskRunContext, gplan, body: str, verdict_rec) -> None:
    """#303 原地分段（原 _run_task_body 行段 1074-1135）：成功结算——产物写入 +
    vault Inbox 快照 + goal 结算 + 线程保留 + runs/reviews 审计 + 熔断降级 +
    on_done 通知。
    """
    save_path = run.save_path
    stamp = run.stamp
    task_id = run.task_id
    sched_tid = run.sched_tid
    sched_dir = run.sched_dir
    t0 = run.t0
    state = run.state
    autonomy = run.autonomy

    file_path = save_path / f"{task_id}-{stamp}.md"
    header = f"# {task_id} — {stamp}\n\n"
    thread_id = sched_tid
    # 工单 10：仅 vault 内目标写 inbox 快照（快照服务 /rollback；virtual_path 按
    # 实际相对位置动态推导，顺修旧版 Inbox 硬编码一层错位）；workspace / 裸相对
    # 目标 0 行快照，不污染 vault 回退语义。
    vault_root = Path(config.vault_path).resolve() if config.vault_path else None
    if vault_root is not None and file_path.is_relative_to(vault_root):
        virtual_path = "/vault/" + file_path.relative_to(vault_root).as_posix()
        pre_exists, pre_content = inbox_snapshots.read_pre_state(
            config.vault_path, virtual_path
        )
        inbox_snapshots.record_write(
            project_root(),
            thread_id=thread_id,
            checkpoint_id=f"sched-{task_id}-{stamp}",
            virtual_path=virtual_path,
            pre_exists=pre_exists,
            pre_content=pre_content,
        )
    file_path.write_text(header + body, encoding="utf-8")

    # #168: 先结算 gfin（RUN_BUDGET 副作用可把 goal 落 budget_limited 终态），
    # 再判定是否保留 checkpoint 线程：goal 非终态 → 保留（下 tick run-continue
    # 依赖该会话）；终态或无 goal → 照旧清理。
    gfin = sched_goals.finish_goal_run(
        task, gplan, artifact_path=str(file_path)
    ) if gplan else None
    if gplan is None or not sched_goals.should_retain_thread(task_id):
        _cleanup_thread(agent, task_id)

    # #149 工单 03：runs.jsonl ok 行 + proxy+review 档 reviews.jsonl 行 +
    # 断路器闭合 → 任务降级 strict（仅成功路径做后置检查；last-event-wins，
    # 恢复走 sched_autonomy.restore_task）。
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

    if gfin is not None and gfin.suppress_ok:
        # 工单 07 G3：blocked / 预算终态不算正常成功，改发降级通知
        _notify_on_done(on_done, task, False, gfin.detail, "skipped")
    else:
        _notify_on_done(on_done, task, True, str(file_path), "ok")


def _run_task_body(agent, config: Config, task: dict, on_done=None):
    """执行单个定时任务（kernel；工单 06 外层包 per-task 锁 + 瞬时失败重试）。
    autonomy 档（#149 工单 03）→ 跑 agent 研究 → 写结果到 save_path。

    - strict 档 / 无共享 state：地板 HITL 中断 = 任务失败（原失败路径，
      interrupts 读取修复后真正可达）；
    - proxy 档：中断 → pending（标记文件 + 既有 on_done 通知渠道，不 raise、
      不阻塞调度器）；
    - 每次执行追加 schedules/runs.jsonl 一行（12 键固定 schema，工单 07 目标任务携带 goal 尾键）；
      proxy+review 档再追加 reviews.jsonl 一行；断路器闭合 → 降级 strict。

    失败绝不静默：打印 traceback 到 stderr、在 save_path 写 .error.md 标记，
    再 re-raise 让调度器记录。

    #303 原地分段：本函数为编排壳，四个 stage 全部留在本模块——
    _prepare_task_run（save_path/命名计时/autonomy 注入）→ _govern_task_run
    （goal 分支 + pending 治理 + 产物注记）→ _run_task_with_retry（重试壳 +
    HITL，含 _park_hitl_pending）→ _settle_task_success（产物 + 快照 + 结算 +
    审计 + 通知）。语句逐行搬家，行为零变化。
    """
    run = _prepare_task_run(agent, config, task)

    govern = _govern_task_run(task, on_done, run)
    if not govern.proceed:
        return  # 治理段已完成早退序列（写审计 + finish_goal_run + notify）或静默跳过

    outcome = _run_task_with_retry(
        agent, config, task, on_done, run, govern.gplan, govern.prev_art_note
    )
    if outcome is None:
        return  # proxy 档 HITL pending 已结算（标记+记录+审计+notify），不再重试

    body, verdict_rec = outcome

    _settle_task_success(agent, config, task, on_done, run, govern.gplan, body, verdict_rec)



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


def _latest_artifact(save_path: Path, task_id: str) -> str | None:
    """#168：save_path 下该任务最新产物（{task_id}-*.md，排除 .error.md /
    .pending.md）；未找到返回 None。

    iterdir + 过滤而非 glob（task id 可能含 glob 特殊字符）；
    秒级精度唯一命名 → 字典序 = 时间序。
    """
    prefix = f"{task_id}-"
    try:
        cands = [
            p.name
            for p in save_path.iterdir()
            if p.is_file()
            and p.name.startswith(prefix)
            and p.name.endswith(".md")
            and not p.name.endswith((".error.md", ".pending.md"))
        ]
    except OSError:
        return None
    return str(save_path / max(cands)) if cands else None


@dataclass(frozen=True)
class ThreadCleanupOutcome:
    """#253：定时任务线程清理可区分结果（不再吞异常静默 / 不再谎报「线程已清」）。

    status: "success"=删除真实成功 / "skipped"=前置缺失、未执行清理 /
    "failed"=删除异常（best-effort 语义不变：失败不上抛，但调用方须按真实状态报词）。
    """

    status: str
    reason: str = ""


def _cleanup_thread(agent, task_id: str) -> ThreadCleanupOutcome:
    """删除定时任务自己的 checkpoint 线程，避免累积污染 /sessions 与 checkpoints 表。

    任务结果已写文件，会话过程无保留价值；保留 / 清理决策已上移到调用方
    （#168：goal 非终态任务保留线程）。
    #253：best-effort 语义不变（失败不上抛、不影响任务处置），但返回可区分的
    三态 ThreadCleanupOutcome（不再吞异常静默 / 不再无差别 None）——调用方按
    真实状态报词。
    """
    if agent is None:
        return ThreadCleanupOutcome("skipped", "无 agent，未执行线程清理")
    checkpointer = getattr(agent, "checkpointer", None)
    if checkpointer is None:
        return ThreadCleanupOutcome("skipped", "agent 无 checkpointer，未执行线程清理")
    try:
        checkpointer.delete_thread(f"sched-{task_id}")
    except Exception as exc:  # noqa: BLE001 — best-effort 不上抛，按真实状态回报
        return ThreadCleanupOutcome("failed", f"delete_thread 异常: {exc}")
    return ThreadCleanupOutcome("success", "")


def _interrupt_names(interrupts) -> list[str]:
    """HITL 中断值里的待审批工具名清单（去重钩子 / pending 记录共用，#217）。"""
    return [
        a.get("name", "?")
        for i in interrupts
        for a in ((getattr(i, "value", None) or {}).get("action_requests") or [])
    ]


def _find_task(schedules_dir, task_id: str) -> dict | None:
    """schedules/ 里找 enabled 任务（坏配置 ScheduleConfigError 视为无任务，读宽容）。"""
    try:
        tasks = load_schedules(Path(schedules_dir))
    except ScheduleConfigError:
        return None
    for t in tasks:
        if str(t.get("id") or "") == task_id:
            return t
    return None


def _safe_get_state(agent, tid: str):
    """线程 checkpoint 快照（重启识别 pending：线程被清理 / 重启丢失 → None，#217）。"""
    checkpointer = getattr(agent, "checkpointer", None)
    if checkpointer is None:
        return None
    try:
        return checkpointer.get_state(commands.thread_config(tid))
    except Exception:
        return None


def _resume_decision_count(rec: dict, interrupts) -> int:
    """resume 需的 approve 决策条数：HITL 中断 action_requests 总数；
    无快照（重启识别路径）回落 pending 记录 names（逗号串计数），再缺 >= 1。"""
    n = 0
    for i in interrupts or ():
        n += len(((getattr(i, "value", None) or {}).get("action_requests")) or [])
    if n:
        return n
    names = str(rec.get("names") or "").strip()
    if names:
        return len(names.split(","))
    return 1


def pending_report(config: Config) -> str:
    """/sched-pending 盘点（#217）：列出全部待审批定时运行（纯磁盘记录，重启可识别）。"""
    recs = sched_autonomy.list_pending(Path(config.schedules_dir))
    if not recs:
        return "无待处置 pending 定时运行。"
    lines = [f"待审批定时运行 {len(recs)} 条："]
    for rec in recs:
        if rec.get("corrupt"):
            lines.append(
                f"  - {rec.get('task_id', '?')}：记录损坏/不可读（#243 fail-closed 已隔离："
                "自动重跑已阻止；人工处置 = 检查/修复/删除记录文件后重触发）"
            )
            continue
        lines.append(
            f"  - {rec.get('task_id', '?')}: thread={rec.get('thread_id') or '(未记录)'}，"
            f"autonomy={rec.get('autonomy') or '?'}，"
            f"待审批工具={rec.get('names') or '(旧记录未记名，按 1 条审批)'}，"
            f"ts={rec.get('ts') or '?'}"
        )
    lines.append(
        "处置：/sched-pending approve <task_id>（断点恢复）"
        "或 reject|cancel <task_id>（显式终结，skipped 终态行）"
    )
    return "\n".join(lines)


def _dispose_terminate(schedules_dir: Path, rec: dict, action: str, agent=None) -> str:
    """reject/cancel：pending 项显式终结——skipped 终态行 + 清记录 + 终态线程清理（#217，不重放副作用）。"""
    task_id = str(rec.get("task_id") or "")
    autonomy = str(rec.get("autonomy") or "strict")
    names = str(rec.get("names") or "")
    verdict_text = "拒绝" if action == "reject" else "取消"
    detail = f"人工处置 /sched-pending {action}：待审批工具 [{names or '?'}] 未执行，pending 项显式终结"
    gfin = sched_goals.finish_goal_run(_find_task(schedules_dir, task_id), None)
    sched_autonomy.append_run(
        schedules_dir,
        sched_autonomy.make_run_record(
            task_id, "skipped", autonomy, error=detail,
            goal_field=(gfin.field if gfin else ""),
        ),
    )
    # #243：清除失败不再静默——skipped 终态行已写（处置本身有效），如实回报 + 提前返回
    # （记录仍在；下轮 cron 合并入既有 pending、不会重跑；线程清理留待清除成功路径）。
    if not sched_autonomy.clear_pending_record(schedules_dir, task_id):
        return (
            f"{task_id}：pending 项已{verdict_text}终结（skipped 终态行已写），"
            "但 pending 记录清除失败（记录仍在；下轮 cron 合并入既有 pending、不会重跑）；"
            "请人工检查磁盘/权限。"
        )
    # #217: 终态后线程清理同门控（#168 goal 非终态 → 保留；#253：按 _cleanup_thread
    # 真实三态报词——仅 success 才说「线程已清」，未执行/失败如实说明，不谎报）。
    thread_note = ""
    if not sched_goals.should_retain_thread(task_id):
        outcome = _cleanup_thread(agent, task_id)
        if outcome.status == "success":
            thread_note = " + 线程已清"
        elif outcome.status == "failed":
            thread_note = f" + 线程清理失败（{outcome.reason}）"
        else:
            thread_note = f" + 线程未清（{outcome.reason}）"
    return (
        f"{task_id}：pending 项已{verdict_text}终结（skipped 终态行 + 记录已清{thread_note}），"
"待审批工具未执行、无副作用；重跑 = 立即运行或等下轮 cron。"
    )


def _dispose_approve(agent, config: Config, rec: dict, action: str) -> str:
    """approve：尽力断点恢复（checkpoint 完整 + 中断仍挂 → Command(resume) 续跑，#217）；
    线程已清理 / 重启无快照 → 诚实提示 + 记录保留（不自动放行）；恢复再 pending → 重写记录。"""
    task_id = str(rec.get("task_id") or "")
    autonomy = str(rec.get("autonomy") or "strict")
    tid = str(rec.get("thread_id") or f"sched-{task_id}")
    snap = _safe_get_state(agent, tid)
    interrupts = getattr(snap, "interrupts", None) if snap is not None else None
    if snap is None or not interrupts:
        return (
            f"{task_id}：线程 checkpoint 不可用（线程已清理 / 重启后无快照），"
            "不自动放行；记录保留，请 /sched-pending cancel "
            f"{task_id} 后重触发（立即运行或等下轮 cron）。"
        )
    from langgraph.types import Command

    decisions_n = _resume_decision_count(rec, interrupts)
    try:
        result = agent.invoke(
            Command(resume={"decisions": [{"type": "approve"} for _ in range(decisions_n)]}),
            config={
                **commands.thread_config(tid),
                "recursion_limit": max(10, int(getattr(config, "execution_max_steps", 200))),
            },
        )
    except Exception as exc:
        sched_autonomy.append_run(
            Path(config.schedules_dir),
            sched_autonomy.make_run_record(
                task_id, "failed", autonomy, error=f"审批恢复异常: {exc}",
            ),
        )
        return f"{task_id}：审批恢复异常（{exc}），pending 记录保留，可重试或 cancel 后重触发。"
    new_interrupts = (
        (result.get("__interrupt__") if isinstance(result, dict) else None)
        or getattr(result, "interrupts", None)
        or []
    )
    if new_interrupts:
        names = ",".join(_interrupt_names(new_interrupts))
        # #243：终态行先落盘，记录持久化失败则提前回报（旧记录仍在 → 下轮 cron 合并、不重跑）。
        sched_autonomy.append_run(
            Path(config.schedules_dir),
            sched_autonomy.make_run_record(
                task_id, "pending", autonomy,
                error=f"审批恢复后再次 pending（待审批工具: {names}）",
            ),
        )
        try:
            sched_autonomy.write_pending_record(
                Path(config.schedules_dir), task_id, tid,
                str(rec.get("save_path") or ""), autonomy, names=names,
            )
        except sched_autonomy.PendingRecordError as exc:
            return (
                f"{task_id}：审批恢复后再次 pending（待审批工具: {names}），"
                f"但 pending 记录写入失败（{exc}）；旧 pending 记录未清"
                "（下轮 cron 合并入既有 pending、不会重跑）；请人工检查磁盘/权限。"
            )
        return f"{task_id}：恢复后仍有 HITL 中断，再次 pending（待审批工具: {names}），记录已更新。"
    texts = [m.content for m in (result.get("messages") or []) if getattr(m, "type", "") == "ai"]
    if not texts:
        return f"{task_id}：审批通过但本轮无 AI 产物，pending 记录保留（重跑 = 立即运行）。"
    sched_dir = Path(config.schedules_dir)
    try:
        target = resolve_save_path(config, str(rec.get("save_path") or ""))
        target.mkdir(parents=True, exist_ok=True)
    except (ScheduleConfigError, OSError) as exc:
        sched_autonomy.append_run(
            sched_dir,
            sched_autonomy.make_run_record(
                task_id, "failed", autonomy, error=f"审批产物落盘失败: {exc}",
            ),
        )
        return f"{task_id}：审批产物落盘失败（{exc}），pending 记录保留。"
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")
    art = target / f"{task_id}-{stamp}.md"
    art.write_text(
        f"# {task_id} — {stamp}\n\n（来源：/sched-pending approve 断点恢复；"
        f"原 pending 于 {rec.get('ts') or '?'} 落地）\n\n" + str(texts[-1]),
        encoding="utf-8",
    )
    gfin = sched_goals.finish_goal_run(_find_task(sched_dir, task_id), None)
    sched_autonomy.append_run(
        sched_dir,
        sched_autonomy.make_run_record(
            task_id, "ok", autonomy, error=str(art),
            goal_field=(gfin.field if gfin else ""),
        ),
    )
    # #243：清除失败不静默——产物与 ok 终态行已落盘（处置本身有效），如实双要素回报。
    if not sched_autonomy.clear_pending_record(sched_dir, task_id):
        return (
            f"{task_id}：审批恢复成功（产物 {art}），但 pending 记录清除失败"
            "（记录仍在；下轮 cron 合并入既有 pending、不会重跑）；请人工检查磁盘/权限。"
        )
    if not sched_goals.should_retain_thread(task_id):
        _cleanup_thread(agent, task_id)
    return f"{task_id}：审批恢复成功，产物 {art}，pending 记录已清。"


def dispose_pending(agent, config: Config, task_id: str, action: str) -> str:
    """/sched-pending 处置入口（#217）：approve=断点恢复 / reject|cancel=显式终结 / 空|list=盘点。

    #250：approve/reject/cancel 全程持有 per-job 锁（覆盖 读/验证/处置/状态
    提交）：同一 pending generation 的两个处置者互斥（单消费者）；busy 时
    明确拒绝（不假成功、不排队）；不同 task 仍可并行；list 盘点不加锁。
    """
    action = (action or "list").strip().lower()
    sched_dir = Path(config.schedules_dir)
    if action in ("reject", "cancel"):
        if not acquire_job_lock(sched_dir, task_id):
            return (
                f"{task_id}：任务正在执行（per-job 锁 busy），{action} 处置被明确拒绝"
                "（不假成功、不排队）；请待运行结束后重试（/sched-pending list 可盘点当前 pending）。"
            )
        try:
            try:
                rec = sched_autonomy.read_pending_record(sched_dir, task_id)
            except sched_autonomy.PendingRecordCorrupt as exc:
                action_cn = "拒绝" if action == "reject" else "取消"
                return (
                    f"{task_id}：pending 记录损坏/不可读（{exc}），{action} 处置被拒绝"
                    f"（#243 fail-closed：不验记录内容不{action_cn}）；"
                    f"人工处置 = 检查/修复/删除记录文件 {sched_dir / f'{task_id}.pending'}"
                )
            if rec is None:
                return f"{task_id}：无 pending 记录；当前：\n{pending_report(config)}"
            return _dispose_terminate(sched_dir, rec, action, agent)
        finally:
            release_job_lock(sched_dir, task_id)
    if action == "approve":
        if not acquire_job_lock(sched_dir, task_id):
            return (
                f"{task_id}：任务正在执行（per-job 锁 busy），{action} 处置被明确拒绝"
                "（不假成功、不排队）；请待运行结束后重试（/sched-pending list 可盘点当前 pending）。"
            )
        try:
            try:
                rec = sched_autonomy.read_pending_record(sched_dir, task_id)
            except sched_autonomy.PendingRecordCorrupt as exc:
                return (
                    f"{task_id}：pending 记录损坏/不可读（{exc}），approve 处置被拒绝"
                    "（#243 fail-closed：不验记录内容不放行）；"
                    f"人工处置 = 检查/修复/删除记录文件 {sched_dir / f'{task_id}.pending'}"
                )
            if rec is None:
                return f"{task_id}：无 pending 记录可 approve；当前：\n{pending_report(config)}"
            if agent is None:
                return f"{task_id}：approve 需要运行中的 agent（断点恢复走 checkpointer），pending 记录保留。"
            return _dispose_approve(agent, config, rec, action)
        finally:
            release_job_lock(sched_dir, task_id)
    return pending_report(config) + "\n用法：/sched-pending [list|approve|reject|cancel <task_id>]"

def register_jobs(scheduler: BackgroundScheduler, agent, config: Config, on_done=None, tasks: list[dict] | None = None) -> list[str]:
    """读取 schedules/*.json 并为每个 enabled 任务注册/替换 job，返回易读清单。

    replace_existing=True：重载时同名 job 直接替换，天然覆盖旧 cron。
    tasks：#286 重载隔离路径传入已逐文件校验的任务清单；None = 现读
    （启动路径 fail-fast，坏文件照旧抛 ScheduleConfigError）。
    """
    if tasks is None:
        tasks = load_schedules(config.schedules_dir)
    for task in tasks:
        cron = task.get("cron", "0 8 * * *")
        scheduler.add_job(
            _idle_gated_run,  # 工单 06：cron tick 走空闲门控（run_task_now 仍直调锁 wrapper）
            CronTrigger.from_crontab(cron),
            args=[agent, config, task, on_done],
            id=f"javis-{task['id']}",
            replace_existing=True,
        )
    return [f"{t['id']}({describe_cron(t.get('cron', '0 8 * * *'))})" for t in tasks]



def _dream_job(agent, config: Config):
    """梦境沉淀进程内任务：消费注册时注入的属主 Config（#429，不再执行时裸读
    load_config——GUI 多项目下 cwd 发现会读错属主配置）；异常不炸穿调度器。"""
    from src import dream

    try:
        enabled, _cron = dream.dream_job_config(config)
        if not enabled:
            return
        print(f"[dream] {dream.run_dream(agent, config)}", file=sys.stderr)
    except Exception:  # noqa: BLE001
        traceback.print_exc(file=sys.stderr)


def register_dream_job(scheduler: BackgroundScheduler, agent, config: Config) -> str:
    """注册/替换/停用梦境沉淀 cron 任务（id=javis-dream），返回状态文本。

    #429：属主 config 注入 job args——执行时 _dream_job 消费注入值，不再裸读。
    """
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
    scheduler.add_job(_dream_job, trigger, args=[agent, config], id="javis-dream", replace_existing=True)
    return f"dream({describe_cron(cron)})"


def make_scheduler(agent, config: Config, on_done=None) -> BackgroundScheduler:
    """装配调度器：cron 任务 + 一次性 (at) 任务 + 梦境沉淀 + catch-up 补跑 + 周度元规划。
    实例登记 _LIVE_SCHEDULERS（archive_at_task 终态移除 at job）；
    启动时对窗口回跑一次 catch-up 补跑（工单 06）。"""
    scheduler = BackgroundScheduler()
    register_jobs(scheduler, agent, config, on_done=on_done)
    register_at_jobs(scheduler, agent, config, on_done=on_done)
    register_dream_job(scheduler, agent, config)
    from src import sched_meta

    sched_meta.register_meta_job(scheduler, config)
    _LIVE_SCHEDULERS.add(scheduler)  # #290：WeakSet.add 幂等；弱引用，弃置自动逐出
    run_catch_ups(agent, config, on_done=on_done)
    return scheduler


def reload_schedules(scheduler: BackgroundScheduler, agent, config: Config, on_done=None) -> str:
    """移除全部 javis-* job，按 schedules/*.json 当前内容重新注册。

    #286：逐文件隔离——坏任务文件（JSON 损坏 / 缺 id/task / save_path 非法 /
    cron 无效）跳过并在返回文本告警，健康任务与 dream/meta job 照常注册。
    此前单个坏文件使 register_jobs 抛 ScheduleConfigError，而此时全部 javis-*
    job（含 javis-dream / javis-sched-meta）已被移除且不再注册 → 调度器静默
    清空，一个坏文件 = 全部定时任务停摆。

    返回「已重载」文本；无任务时也返回空清单说明（有坏文件时附告警段）。
    """
    tasks, skipped = _load_schedule_files(config.schedules_dir, strict=False)
    for job in scheduler.get_jobs():
        if job.id.startswith("javis-"):
            job.remove()
    registered = register_jobs(scheduler, agent, config, on_done=on_done, tasks=tasks)
    at_lines = register_at_jobs(scheduler, agent, config, on_done=on_done, tasks=tasks)
    dream_line = register_dream_job(scheduler, agent, config)
    from src import sched_meta

    meta_line = sched_meta.register_meta_job(scheduler, config)
    warn_lines: list[str] = []
    if skipped:
        warn_lines.append(f"⚠ {len(skipped)} 个任务文件加载失败被跳过（其余任务不受影响）:")
        warn_lines += [f"  - {s}" for s in skipped]
    if not registered and not at_lines:
        if skipped:
            base = (
                f"已重载：无可用定时任务（{len(skipped)} 个任务文件加载失败被跳过，"
                f"详见下方告警）。 {dream_line} {meta_line}。"
            )
        else:
            base = f"已重载：schedules/ 下无 enabled 定时任务。 {dream_line} {meta_line}。"
        return "\n".join([base, *warn_lines])
    lines = [f"已重载 {len(registered)} 个定时任务:"] + [f"  - {r}" for r in registered]
    if at_lines:
        lines.append(f"已重载 {len(at_lines)} 个一次性 (at) 任务:")
        lines += [f"  - {a}" for a in at_lines]
    lines.append(f"  - {dream_line}")
    lines.append(f"  - {meta_line}")
    return "\n".join([*lines, *warn_lines])