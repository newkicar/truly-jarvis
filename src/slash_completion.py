"""Slash 命令补全。"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SlashCommand:
    name: str
    usage: str
    summary: str


SLASH_COMMANDS: tuple[SlashCommand, ...] = (
    SlashCommand("/help", "/help", "显示完整命令帮助"),
    SlashCommand("/exit", "/exit", "退出 JARVIS"),
    SlashCommand("/sessions", "/sessions", "列出历史会话"),
    SlashCommand("/skills", "/skills", "列出可用 skills（manual 需 /use 手动触发）"),
    SlashCommand("/plugins", "/plugins [list|validate|on <name>|off <name>|install <name> [--approve]]", "插件管理：列 / 校验 / 启停 / marketplace 安装（网络源 HITL；写回 jarvis.json plugins 段，重启生效）"),
    SlashCommand("/delete-session", "/delete-session [id]", "删除历史会话（可写序号）"),
    SlashCommand("/new", "/new", "新建会话（当前 UI 清屏，项目配置保留）"),
    SlashCommand("/resume", "/resume [序号或 thread_id]", "恢复历史会话（无参列出；短 id 前缀唯一匹配）"),
    SlashCommand("/archive", "/archive [序号或 thread_id] [--yes]", "归档会话（默认需确认）"),
    SlashCommand("/copy-session", "/copy-session", "复制当前会话 ID"),
    SlashCommand("/copy", "/copy", "复制 AI 回复 / 代码块 / 整段会话（TUI）"),
    SlashCommand("/doctor", "/doctor", "诊断配置与会话健康"),
    SlashCommand("/history", "/history", "当前会话边界点时间线（GC 仅保留最近 50 个边界点；input 边界=提问瞬间，末轮未完成时标签回落上一轮）"),
    SlashCommand("/replay", "/replay <id>", "从 checkpoint 重跑"),
    SlashCommand("/fork", "/fork <id>", "从 checkpoint 分叉新会话"),
    SlashCommand("/undo", "/undo", "一键回退：自动快照可用时文件+会话回退到上一快照（/redo 恢复）；否则撤回最近 1 条消息"),
    SlashCommand("/redo", "/redo", "恢复上一次 /undo（文件+会话对齐回撤回前；仅 /undo 后、新回合开始前可用）"),
    SlashCommand("/snapshot", "/snapshot", "记录项目 git 文件快照"),
    SlashCommand("/snapshots", "/snapshots", "列出 git 文件快照"),
    SlashCommand("/diff", "/diff [file]", "对比最近 /snapshot 基线的文件变更（无参=清单，带文件=单文件 diff）"),
    SlashCommand("/rollback", "/rollback <id>", "回退项目文件并还原 Inbox"),
    SlashCommand("/reload-schedules", "/reload-schedules", "热重载定时任务配置"),
    SlashCommand("/schedule", "/schedule <自然语言>", "自然语言建定时任务（预览 → /schedule-confirm 保存）"),
    SlashCommand("/schedule-confirm", "/schedule-confirm", "确认保存 /schedule 解析出的待确认定时任务"),
    SlashCommand("/schedule-cancel", "/schedule-cancel", "取消 /schedule 解析出的待确认定时任务"),
    SlashCommand("/sched-pending", "/sched-pending [list|approve|reject|cancel <task_id>]", "处置待审批定时运行（无参=列 pending；approve=断点恢复，reject/cancel=显式终结）"),
    SlashCommand("/templates", "/templates [名称]", "列出/安装内置定时任务模板"),
    SlashCommand("/use", "/use <skill> [说明]", "手动注入指定 skill（名称模糊补全）"),
    SlashCommand("/yolo", "/yolo on | off", "YOLO 模式开关（仅当前会话）"),
    SlashCommand("/model", "/model [名称] [档位]", "运行中切模型：无参列候选（jarvis.json models 段），档位 low/medium/high"),
    SlashCommand("/mode", "/mode [assistant|coding]", "运行中切模式：无参显示当前；coding=编码模式（短提示词+工具裁剪+explore/general 子代理），重启回配置"),
    SlashCommand("/proxy", "/proxy on | off", "替我审批开关（只读/安全 ⚡ 静默放行、危险 ⛔ 自动拦截、中性 [代批] 审批；仅当前会话）"),
    SlashCommand("/proxy-log", "/proxy-log [n]", "代批查账（最近 n 条 S/D/N 代批决策；线程隔离、默认 20 上限 200）"),
    SlashCommand("/goal", "/goal <objective>|@文件 | status | pause | resume | clear | edit <objective>|@文件 | budget <额度|off> | timeout <时长|off> | confirm | history [序号]", "持久目标：创建/查询/暂停/恢复/清除/变更/预算调整/人工确认完成/历史查询（预算内自动续跑、跨重启持久；预算 0=不限；@文件 = UTF-8 文本 ≤4000 字符）"),
    SlashCommand("/worktree", "/worktree [list] | create <issue#> [fix|feature] [基线] | remove <issue#> [--force]", "worktree 隔离层（issue 级隔离工作区：创建/列表/移除；--force 确认丢弃未提交变更）"),
    SlashCommand("/side", "/side | /side close", "开/关侧边会话（继承历史，只读，禁 sub-agents 与 execute；关=删除会话）"),
    SlashCommand("/compact", "/compact [提示]", "压缩当前会话上下文为延续性摘要（可选文字提示引导方向）"),
    SlashCommand("/dream", "/dream", "梦境沉淀：回顾近期会话，蒸馏可复用知识到 梦境知识库（默认全局 ~/.jarvis/memory/dream/）"),
    SlashCommand("/init", "/init", "生成项目指令 AGENTS.md（确定性扫描草稿，已存在则不覆盖）"),
    SlashCommand("/profiles", "/profiles [id] [--validate]", "诊断 Agent Profile（列/校验/记忆/skill/权限）"),
    SlashCommand("/usage", "/usage", "查看上下文占用与会话 token/成本"),
    SlashCommand("/permissions", "/permissions [del <tool> <pattern>]", "列出已学放行模式 / 逐条删除（删除后该模式恢复逐次审批；写回 jarvis.json 即时生效）"),

)


def slash_query(value: str, cursor: int | None = None) -> tuple[int, str] | None:
    """tui-ux21: anywhere-position slash completion (mirrors at_query). Returns (slash_index, query).

    Triggers when the nearest "/" before the cursor is at line start OR preceded by
    whitespace (typing space + "/" anywhere on any line pops the command list);
    a non-whitespace char before "/" (abc/, file:///) never triggers. The query after
    "/" closes on the first space (arg-typing stage, same semantics as "@").
    An empty query shows the full command list.
    """
    pos = len(value) if cursor is None else cursor
    idx = value.rfind("/", 0, pos)
    if idx == -1:
        return None
    if idx > 0 and not value[idx - 1].isspace():
        return None
    query = value[idx + 1 : pos]
    if any(ch.isspace() for ch in query):
        return None
    return idx, query



def filter_commands(
    commands: tuple[SlashCommand, ...] | None = None,
    query: str = "",
    *,
    limit: int = 20,
) -> list[SlashCommand]:
    pool = list(commands or SLASH_COMMANDS)
    q = query.casefold()
    if not q:
        return pool[:limit]
    matched = [c for c in pool if q in c.name[1:].casefold() or q in c.usage.casefold()]
    return matched[:limit]
