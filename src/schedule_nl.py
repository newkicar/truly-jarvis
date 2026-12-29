"""自然语言 → 定时任务 JSON（工单 10）：/schedule 解析 → 预览 → /schedule-confirm 保存。

走主代理 _jarvis_model 生成严格单 JSON；模型缺失 / 调用失败 =
ScheduleNLUnavailable（fail-closed，不保存）；解析结果校验不过 =
ScheduleNLInvalid。投影只保留 7 个已知键，save_path / enabled 缺省补齐。
"""
from __future__ import annotations

import json


class ScheduleNLUnavailable(RuntimeError):
    """模型不可用或调用失败：无法解析自然语言，不保存任何文件。"""


class ScheduleNLInvalid(ValueError):
    """解析结果不是合法任务 JSON。"""


_KNOWN_KEYS = ("id", "task", "cron", "save_path", "enabled", "requirements", "autonomy")
_DEFAULTS = {"save_path": "vault:Inbox", "enabled": True}

_SYSTEM_PROMPT = """你是定时任务系统的调度助手。把用户的自然语言描述转换成恰好一个 JSON 对象，只输出该 JSON（无 markdown 围栏、无解释文字）。

字段：
- id: 必填，kebab-case 标识（小写字母/数字/连字符）
- task: 必填，一句话任务描述
- cron: 必填，5 段 cron 表达式（分 时 日 月 周）；用户未给时间时给合理默认
- requirements: 执行要求（字符串，可为空串）
- save_path: 可选，输出目录（产物写 <save_path>/<task_id>-<stamp>.md；文件形路径拒绝，目录即目录）；缺省 "vault:Inbox"（也可 "workspace:<相对路径>"）
- enabled: 可选，布尔，缺省 true
- autonomy: 可选，执行自主性，strict / proxy / proxy+review 之一，缺省 "strict"

只输出 JSON 对象。"""

# 工单 10 / #303：/schedule 自然语言解析出的待确认任务 draft store（thread_id →
# 任务 JSON dict）。调度域状态住解析模块（原住 commands.py 命令分发层，
# #303 搬家）：/schedule-confirm 保存成功即弹出；保存失败放回供重试；
# /schedule-cancel 丢弃。内存态、进程重启丢失（持久化不在 #303 范围，另议）。
_pending_drafts: dict[str, dict] = {}


def store_pending(thread_id: str, data: dict) -> None:
    """存/放回待确认 draft（/schedule 解析成功、/schedule-confirm 保存失败放回）。"""
    _pending_drafts[thread_id] = data


def pop_pending(thread_id: str) -> dict | None:
    """弹出待确认 draft（/schedule-confirm 保存、/schedule-cancel 丢弃）；无则 None。"""
    return _pending_drafts.pop(thread_id, None)


def discard_pending(thread_id: str) -> None:
    """丢弃待确认 draft（语义同 pop_pending 但弃返回值，显式丢弃面）。"""
    _pending_drafts.pop(thread_id, None)


def parse_schedule_text(agent, text: str) -> dict:
    """自然语言 → 校验过的任务 JSON（7 个已知键投影 + 缺省补齐）。"""
    model = getattr(agent, "_jarvis_model", None)
    if model is None:
        raise ScheduleNLUnavailable("模型不可用（缺 _jarvis_model）")
    try:
        from langchain_core.messages import HumanMessage, SystemMessage

        response = model.invoke([SystemMessage(_SYSTEM_PROMPT), HumanMessage(str(text))])
    except Exception as exc:
        raise ScheduleNLUnavailable(f"自然语言解析调用失败: {exc}") from exc
    data = _extract_json(response)
    projected = {k: data[k] for k in _KNOWN_KEYS if k in data}
    for key, default in _DEFAULTS.items():
        projected.setdefault(key, default)
    from src.scheduler import validate_task_data

    try:
        validate_task_data(projected)
    except Exception as exc:
        raise ScheduleNLInvalid(str(exc)) from exc
    return projected


def _extract_json(response) -> dict:
    s = str(getattr(response, "content", "") or "")
    start = s.find("{")
    end = s.rfind("}")
    if start < 0 or end <= start:
        raise ScheduleNLInvalid("模型输出不含 JSON 对象")
    try:
        parsed = json.loads(s[start : end + 1])
    except json.JSONDecodeError as exc:
        raise ScheduleNLInvalid(f"模型输出不是合法 JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ScheduleNLInvalid("模型输出必须是 JSON 对象")
    return parsed


def preview_text(data: dict) -> str:
    """/schedule 预览文本：JSON 原文 + 人类可读字段（懒加载 scheduler.describe_cron）。"""
    from src.scheduler import describe_cron

    lines = [json.dumps(data, ensure_ascii=False, indent=2)]
    cron = str(data.get("cron", ""))
    lines.append(f"- 执行时间: {cron}（{describe_cron(cron)}）")
    lines.append(
        f"- 保存路径: {data.get('save_path', 'vault:Inbox')}（输出目录，产物写 <task_id>-<stamp>.md）"
    )
    lines.append(f"- 启用状态: {'启用' if data.get('enabled', True) else '停用'}")
    if data.get("requirements"):
        lines.append(f"- 要求: {data['requirements']}")
    if data.get("autonomy"):
        lines.append(f"- 自主性: {data['autonomy']}")
    return "\n".join(lines)