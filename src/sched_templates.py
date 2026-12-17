"""定时任务模板（工单 10）：4 个内置模板 + 安装（落 schedules/*.json）。

模板 = 完整任务 JSON（id/task/cron/save_path/enabled/requirements/autonomy；save_path = 输出目录，产物 <task_id>-<stamp>.md 写目录下，#218）。
安装走 scheduler.validate_task_data + atomic_write_task（原子写 + .bak），
目标文件已存在时绝不覆盖。
"""
from __future__ import annotations

import copy
from pathlib import Path

# 4 个内置模板：id = 模板名（兼任务文件名）。
# inbox-cleanup 是写操作类 → strict（不代批）；其余研究/回顾类 → proxy。
TEMPLATES: dict[str, dict] = {
    "morning-report": {
        "id": "morning-report",
        "task": "晨间简报：查询今日天气与科技要闻，整理成一段简短的中文简报",
        "cron": "0 8 * * *",
        "save_path": "vault:Inbox",
        "enabled": True,
        "requirements": "输出中文；500 字以内；存到指定路径",
        "autonomy": "proxy",
    },
    "daily-review": {
        "id": "daily-review",
        "task": "每日复盘：总结今天完成的事项与待办状态，列出明日改进点",
        "cron": "0 21 * * *",
        "save_path": "vault:Inbox",
        "enabled": True,
        "requirements": "结构：已完成 / 未完成 / 改进点",
        "autonomy": "proxy",
    },
    "weekly-planner": {
        "id": "weekly-planner",
        "task": "每周规划：回顾本周完成情况，制定下周目标（最多 3 项），每项标注优先级与预估耗时",
        "cron": "0 20 * * 0",
        "save_path": "vault:Inbox",
        "enabled": True,
        "requirements": "输出中文；每个目标 50 字以内",
        "autonomy": "proxy",
    },
    "inbox-cleanup": {
        "id": "inbox-cleanup",
        "task": "Inbox 清理：扫描 vault Inbox 中待处理的笔记，按主题归类并追加到周复盘清单",
        "cron": "0 */2 * * *",
        "save_path": "vault:Inbox",
        "enabled": True,
        "requirements": "不删除原笔记；只追加归类结果",
        "autonomy": "strict",
    },
}


class TemplateNotFound(KeyError):
    """请求的模板不存在。"""


def get_template(name: str) -> dict:
    """返回模板深拷贝（调用方可任意修改；TEMPLATES 本体只读）。"""
    data = TEMPLATES.get(name)
    if data is None:
        raise TemplateNotFound(
            f"未知模板 {name!r}（可用：{', '.join(sorted(TEMPLATES))}）"
        )
    return copy.deepcopy(data)


def list_templates() -> list[str]:
    """全部模板名（字典序）。"""
    return sorted(TEMPLATES)


def templates_report() -> str:
    """/templates 展示文本：每模板一行（名称 / cron / autonomy / 任务前 24 字）。"""
    lines = ["内置定时任务模板（/templates <名称> 安装）："]
    for name in sorted(TEMPLATES):
        d = TEMPLATES[name]
        task_body = str(d.get("task", ""))
        preview = task_body[:24] + ("…" if len(task_body) > 24 else "")
        lines.append(
            f"- {name}  {d.get('cron', '')}  {d.get('autonomy', 'strict')}  {preview}"
        )
    return "\n".join(lines)


def install_template(name: str, schedules_dir: Path | str) -> str:
    """把模板写入 schedules/<id>.json（校验 + 原子写；已存在不覆盖）。返回状态文案。"""
    data = get_template(name)
    from src.scheduler import atomic_write_task, validate_task_data

    target = Path(schedules_dir) / f"{data['id']}.json"
    if target.exists():
        return f"模板 {name} 已安装（{target.name}），未覆盖"
    validate_task_data(data, schedules_dir, ignore_file=target.name)
    atomic_write_task(target, data)
    return f"模板 {name} 已安装为 {target.name}"