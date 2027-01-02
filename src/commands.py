"""命令分发与会话管理纯逻辑（CLI 与 TUI 共用）。

从 main.py 抽取：不依赖终端交互（无 input()/print()），
所有函数「接收 agent/thread_id → 返回文本」，可被 CLI 与 TUI 直接复用。
"""
import json
import logging
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from src import time_travel
from src.project_paths import (
    ENV_JARVIS_HOME,
    ENV_PROJECT_ROOT,
    JARVIS_JSON,
    install_root,
    resolve_env_file,
    resolve_jarvis_json,
    user_home,
)

logger = logging.getLogger(__name__)


def thread_config(thread_id: str, checkpoint_id: str | None = None) -> dict:
    """LangGraph checkpoint 配置字面量的唯一出处（消掉散落各处的重复）。"""
    configurable: dict = {"thread_id": thread_id, "checkpoint_ns": ""}
    if checkpoint_id:
        configurable["checkpoint_id"] = checkpoint_id
    return {"configurable": configurable}


# #143: checkpoint 保留策略（execution.checkpoint_keep，GC 保留最近 N 个边界点）。
# #428: 缓存按项目根键控（dict，键 = resolve 后的 Path 或无根哨兵）——GUI 多项目下
# 各项目值互不污染（旧实现为进程级单值，先读的项目值永久生效）；无根读取走哨兵键，
# 等价旧进程级单值语义（单项目 CLI/TUI 零回归）。键控经 resolve 归一大小写/分隔符/
# `.`/`..` 段（RULES path-compare-normalize）。
# 惰性读 config：本模块被 CLI/TUI/GUI 共用于启动前路径，避免顶部触发 load_config；
# 异常回落默认 50，永不阻断命令分发。
_CHECKPOINT_KEEP_CACHE: dict = {}
_UNROOTED_CACHE_KEY = object()  # 无根 legacy 裸读的缓存键（非 Path，不与任何项目根碰撞）


def _keep_cache_key(root: Path | None):
    """checkpoint_keep 缓存键：root 给出 → resolve 归一路径；无根 → 哨兵。"""
    if root is None:
        return _UNROOTED_CACHE_KEY
    try:
        return Path(root).resolve()
    except OSError:
        return Path(root)


def checkpoint_keep(root: Path | None = None) -> int:
    """#143/#428: execution.checkpoint_keep（按项目根缓存）。

    root 给出（会话绑定，#427 纯读 seam sync_runtime=False）→ 读该项目 jarvis.json、
    按根键控缓存、不踩进程全局根；缺省 → 旧版无根裸读回落（逐字节一致，缓存走哨兵键）。
    异常回落默认 50，永不阻断命令分发。
    """
    key = _keep_cache_key(root)
    cached = _CHECKPOINT_KEEP_CACHE.get(key)
    if cached is not None:
        return cached
    value = 50
    try:
        from src.config import load_config

        if root is not None:
            cfg = load_config(project_root=Path(root), sync_runtime=False)
        else:
            cfg = load_config()
        value = int(cfg.execution_checkpoint_keep)
    except Exception:  # noqa: BLE001
        value = 50
    _CHECKPOINT_KEEP_CACHE[key] = value
    return value


def snapshot_auto_enabled(root: Path | None = None) -> bool:
    """#361/#428: 回合边界自动快照开关（jarvis.json snapshot.auto，缺省 True）。

    不缓存（undo/回合入口低频调用；缓存会毒化测试）。#428：root 给出（会话绑定）→
    sync_runtime=False 纯读、不踩进程全局根；缺省 → 旧版无根裸读回落。配置读取失败
    （缺 .env 等）→ False（保守回落消息层撤回语义，不在诊断不可用时做文件回退）。
    """
    try:
        from src.config import load_config

        if root is not None:
            return bool(load_config(project_root=Path(root), sync_runtime=False).snapshot_auto)
        return bool(load_config().snapshot_auto)
    except Exception:  # noqa: BLE001
        return False


# #361: undo/redo 单层栈（线程级，纯内存）——backup = /undo 前状态备份行，
# target = 回退目标行。新回合开始（streaming 钩子）/ 手动 /snapshot / 删除会话
# 作废（用户继续前进，redo 语义失效）；/redo 成功即弹出。重启不保留（/snapshots
# 仍可见备份行，但 /redo 仅在本进程内 undo 后可用——见 redo docstring）。
_UNDO_LAYERS: dict[str, dict] = {}


def invalidate_undo_layer(thread_id: str) -> None:
    """作废该线程的 undo/redo 栈（无栈 no-op）。"""
    _UNDO_LAYERS.pop(thread_id, None)

_HELP_COMMANDS = """\
命令：
  /exit           退出
  /sessions       列出历史会话
  /delete-session [thread_id]  删除历史会话（可写序号；省略 id 则删当前）
  /new  新建会话（当前 UI 清屏，项目配置保留）
  /resume [序号或 thread_id]  恢复历史会话（无参列出；短 id 前缀唯一匹配）
  /archive [序号或 thread_id] [--yes]  归档会话（默认需确认）
  /copy-session   复制当前会话 ID 到剪贴板
  /copy           复制最近 AI 回复 / 代码块 / 整段会话到剪贴板（TUI）
  /doctor         诊断配置与会话健康（模型/权限/checkpoint）
  /history        查看当前会话时间线（带序号，可用于回退；GC 仅保留最近 50 个边界点；input 边界=该轮提问瞬间，末轮未完成时标签回落上一轮）
  /replay <id>    从指定 checkpoint 重跑（序号 / 短 id / 完整 id；GC 仅保留最近 50 个边界点）
  /fork <id>      从指定 checkpoint 分叉出新分支（序号 / 短 id / 完整 id；GC 仅保留最近 50 个边界点）
  /undo       一键回退：自动快照可用时文件+会话对齐回退到上一快照（/redo 恢复）；否则撤回最近 1 条消息（仅消息层）
  /redo       恢复上一次 /undo（文件+会话对齐回撤回前；仅 /undo 后、新回合开始前可用）
  /skills       列出可用 skills（manual 需 /use 手动触发）
  /plugins      插件管理：列 / 校验 / 启停 / marketplace 安装（写回 jarvis.json plugins 段，重启生效）
  /use <skill> [说明]  手动调用 manual-only skill（注入完整指令）
  /yolo on | off  YOLO 模式开关：本会话所有动作免审批（仅当前会话、重启即关）
  /model [名称] [档位]  运行中切模型（无参列候选；live 切换优先、必要时整 agent 重建回落）
  /mode [assistant|coding]  运行中切模式（无参显示当前；编码模式=短提示词+工具裁剪+explore/general 子代理；重建生效、重启回配置）
  /proxy on | off  替我审批开关：只读/安全命令 ⚡ 静默放行、危险命令 ⛔ 自动拦截、中性命令 [代批] 弹窗审批；文件工具受信区写/改/删随 /proxy 交 AI 判定（区外/递归删除/超大内容地板回落审批）（仅当前会话、重启即关）
  /proxy-log [n]  代批查账：最近 n 条 S/D/N 代批决策（线程隔离、不进模型上下文；默认 20，上限 200）
  /goal <objective>|status|pause|resume|clear|edit|budget <额度|off>|timeout <时长|off>|confirm|history [序号]  持久目标：创建（可带 --budget/--timeout flag；objective 或 @文件 读入）/查询/暂停/恢复/清除/变更/预算调整/人工确认完成/历史查询（预算内自动续跑、跨重启持久、终态自动关旧建新；@文件 = UTF-8 文本 ≤4000 字符）
  /worktree [list]｜/worktree create <issue#> [fix|feature] [基线分支]｜/worktree remove <issue#> [--force]  worktree 隔离层（issue 级隔离工作区；--force = 确认丢弃未提交变更）
  /side | /side close  开/关侧边会话（继承历史，只读，禁 sub-agents 与 execute；关=删除会话）
  /compact [提示]  压缩当前会话历史为一条延续性摘要写回（可选文字提示压缩倾向）
  /dream   梦境沉淀：回顾近期会话，蒸馏可复用知识到 梦境知识库（默认全局 ~/.jarvis/memory/dream/）
  /snapshot       记录当前文件状态到当前 checkpoint（git 快照）
  /snapshots      列出文件快照（git）
  /diff [file]     对比工作区与最近 /snapshot 基线（无参=文件级变更清单，带文件=单文件 diff）
  /rollback <id>  按 checkpoint 回退项目文件到对应 git 提交（序号 / 短 id / 完整 id；歧义前缀不执行回退；GC 仅保留最近 50 个边界点）
  /reload-schedules  重载 schedules/*.json 定时任务配置（无需重启）
  /schedule <自然语言>  自然语言建定时任务（预览 → /schedule-confirm 保存 / /schedule-cancel 取消）
  /schedule-confirm  确认保存 /schedule 解析出的待确认定时任务
  /schedule-cancel   取消 /schedule 解析出的待确认定时任务
  /sched-pending [list|approve|reject|cancel <task_id>]  处置待审批定时运行（无参=列 pending；approve=断点恢复，reject/cancel=显式终结）
  /templates [名称]  列出/安装内置定时任务模板到 schedules/（热重载生效）
  /init        生成项目指令 AGENTS.md（确定性扫描草稿，已存在则不覆盖）
  /permissions [del <tool> <pattern>]  列出已学放行模式 / 逐条删除（删除后恢复逐次审批）
  /profiles [id] [--validate]  诊断 Agent Profile（列/校验/记忆/skill/权限）
  /usage          查看上下文占用与会话 token/成本
直接输入文字开始对话。
"""

CLI_HELP = (
    _HELP_COMMANDS
    + "审批操作时: [y]本次放行 [n]拒绝 [e]编辑参数 [a]始终允许(模式)(q 放弃本轮)；\n"
    + f"也可直接编辑 {JARVIS_JSON} 的 permissions 段（allow/ask/deny）。\n"
    + "proxy.review（LLM 替我审批）：放行显示 ⚡ 标记；回落人工审批时审批提示显示审查注记。\n"
)

TUI_HELP = (
    _HELP_COMMANDS
    + "会话：侧边栏点选后 Y 复制 ID、D 删除；或 /delete-session 2 按序号删。\n"
    + f"复制：对话区鼠标拖选（松开自动复制，{JARVIS_JSON} tui.copy_on_select）；"
    + "/copy 或 Ctrl+Shift+Y 选择复制内容（AI 回复 / 代码块 / 整段会话）；"
    + "Ctrl+Insert / Y（侧边栏会话）；/copy-session 复制 thread_id。\n"
    + "退出：Ctrl+Q 立即；Ctrl+C 需 1.5s 内按两次（单次不退出）；"
     + "集成终端若 Ctrl+C 直接杀进程，请用 /exit。\n"
    + "Esc 三段（运行中）：Esc#1 提醒取消 → 1.5s 内 Esc#2 取消本轮 → 收尾后 1.5s 内 Esc#3 撤回上一轮。\n"
    + "撤回：/undo 一键回退（自动快照可用时文件+会话对齐回退到上一快照，/redo 恢复；无快照时撤回最近 1 条消息）；TUI 空闲时双 Esc（1.5s 内）撤回上一轮，单 Esc 不退出。\n"
    + "HITL 审批时: 点击按钮选择（放行/始终允许/拒绝/编辑参数），Esc 放弃。\n"
    + "proxy.review（LLM 替我审批）：transcript 放行显示 ⚡ 标记；回落人工审批时弹窗显示注记。\n"
)


GUI_HELP = (
    _HELP_COMMANDS
    + "会话：左栏点选切换；右键会话条目可重命名 / 删除；「命令 > 显示已归档会话」切换归档视图。\n"
    + "命令：菜单栏「命令」直达（含全部 / 命令）；「筛选命令…」按名称快速定位。\n"
    + "复制：/copy-session 复制会话 ID；/copy 复制最近 AI 回复 / 代码块 / 整段会话。\n"
    + "自检：/doctor 以对话框展示（可滚动、可选中），不进状态栏。\n"
    + "HITL 审批时: 审批卡片点击按钮选择（放行/始终允许/拒绝/编辑参数/放弃本轮）。\n"
    + "退出：/exit 或关闭窗口。\n"
    + "proxy.review（LLM 替我审批）：开启后安全审批自动放行，危险回落人工审批（GUI 卡片注记后续工单）。\n"
    + "侧边会话：侧栏仅 /help /use /doctor /side close；默认 Plan + 替我审批（不可更改）；/side close 关闭即删除并回主线。\n"
)

@dataclass(frozen=True)
class ToolInvocation:
    """HITL 审批的工具调用信息（tool 名称 + 路径/命令 + 参数）。"""

    name: str
    path: str
    args: dict
    requester: dict | None = None
    #347: 审批注记（中断 payload 的 note 键，如 doom 守卫「已同参连发 N 次」）；
    # 前端有注记通道即显示，None 不显示。常规权限审批无此键。
    note: str | None = None

    @classmethod
    def from_action(cls, action: dict, requester: dict | None = None) -> "ToolInvocation":
        """从 stream.interrupts 的 action_requests 项构造。

        ①c: requester 取中断 payload 的 "requester"（{subagent_name, task_desc}），
        供审批卡片展示请求方（子代理）与 proxy 裁决层注入；主线调用为 None。
        #347: note 取 action 项的 "note" 键（doom 守卫询问上下文），无则 None。"""
        name = action.get("name", "?")
        args = action.get("args", {})
        if name == "execute":
            path = str(args.get("command", args.get("cmd", "")))
        else:
            path = str(args.get("file_path", args.get("path", "")))
        note = action.get("note")
        return cls(
            name=name,
            path=path,
            args=args,
            requester=requester,
            note=str(note) if note else None,
        )


from src.project_paths import get_project_root  # noqa: E402


def project_root() -> Path:
    return get_project_root()


def _state_root(permission_state: dict | None) -> Path:
    """会话绑定项目根：permission_state["project_root"] 优先（三前端 runtime 构造时
    写入、每轮 sync_permission_context 同步）；缺省回落进程全局（单项目 CLI/TUI 与旧测试）。

    GUI 多项目下进程全局会被任意裸 load_config() 踩成 cwd 发现目录，命令层必须读
    会话绑定根（对标 codex thread cwd / opencode InstanceState context）。"""
    root = (permission_state or {}).get("project_root")
    if root is not None:
        return Path(root)
    return project_root()


def _session_root(permission_state: dict | None) -> tuple[Path, str]:
    """_state_root + 根来源标签（/init 等文案向用户解释根怎么来的）。"""
    root = (permission_state or {}).get("project_root")
    if root is not None:
        return Path(root), "会话绑定项目根"
    return project_root(), "启动目录发现（jarvis.json 向上查找）"


def _session_config(permission_state: dict | None):
    """#427: 会话绑定配置读取——命令层唯一配置入口（取代裸 load_config()）。

    permission_state["project_root"] 在（三前端 runtime 构造时写入、每轮
    sync_permission_context 同步）→ load_config(project_root=…, sync_runtime=False)：
    GUI 多项目下读对项目的 jarvis.json/.env，且不把进程全局根踩成 cwd 发现目录；
    缺省 → 裸 load_config()（旧路径逐字节不变，CLI/TUI 单项目零变化）。
    与 _state_root 同一判定源（对标 codex TurnContext.cwd / opencode InstanceState
    context：配置是会话绑定属性，不是进程可变全局）。
    load_config 调用时 import：保持测试 monkeypatch 面（src.config.load_config）。
    """
    from src.config import load_config

    root = (permission_state or {}).get("project_root")
    if root is not None:
        return load_config(project_root=Path(root), sync_runtime=False)
    return load_config()


def content_to_text(content) -> str:
    """把 AI message content（str 或 content blocks 列表）转为可展示纯文本。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                block_type = block.get("type")
                if block_type == "text":
                    parts.append(str(block.get("text", "")))
                # tool_call / tool_use 等由 tool_calls 通道展示，跳过
        return "".join(parts)
    return str(content)


def render(messages) -> str:
    """取最后一条 AI 消息的可展示文本（忽略 tool_call blocks）。"""
    for msg in reversed(messages):
        if msg.type == "ai":
            return content_to_text(getattr(msg, "content", ""))
    return ""


def render_markdown(text: str):
    """Rich Markdown 渲染对象（供 TUI RichLog 使用）。"""
    from src.tui_format import render_markdown as _render_markdown

    return _render_markdown(text)


def checkpoint_short_id(cid: str) -> str:
    return cid[:13] if cid else cid


def boundary_checkpoints(agent, thread_id: str):
    """返回会话的「边界点」checkpoint，从旧到新。

    边界点 = source in (input, fork, update)，即每次用户提问 / 分叉 / 状态更新的
    起点；过滤掉中间的 loop 超步骤（工具调用、子代理等），避免 90+ 条噪音。
    """
    keep_sources = {"input", "fork", "update"}
    out = []
    try:
        for s in agent.get_state_history(config=thread_config(thread_id)):
            if (s.metadata or {}).get("source") in keep_sources:
                out.append(s)
    except Exception:
        return out
    out.reverse()  # get_state_history 从新到旧，反转成从旧到新
    return out


def resolve_checkpoint_id(agent, thread_id: str, raw: str):
    """把用户输入解析成完整 checkpoint_id。

    支持：/history 序号（1 起）、完整 id、短 id 前缀唯一匹配。
    """
    raw = raw.strip()
    if not raw:
        return None
    if raw.isdigit():
        checkpoints = boundary_checkpoints(agent, thread_id)
        idx = int(raw)
        if 1 <= idx <= len(checkpoints):
            return checkpoints[idx - 1].config.get("configurable", {}).get("checkpoint_id")
        return None
    prefix_matches: list[str] = []
    for s in agent.get_state_history(config=thread_config(thread_id)):
        cid = s.config.get("configurable", {}).get("checkpoint_id")
        if cid == raw:
            return cid
        if cid and cid.startswith(raw):
            prefix_matches.append(cid)
    if len(prefix_matches) == 1:
        return prefix_matches[0]
    return None


def _rollback_resolve(
    agent, thread_id: str, raw: str, root: Path | None = None
) -> tuple[str | None, str | None]:
    """#202: /rollback 三分诊断解析，返回 (full_id, err_text)。

    成功 err_text=None；否则可行动诊断（均不执行回退）：序号越界 → GC 指引；
    live 前缀歧义 → 未执行 + 更长前缀；live 无命中 → 对照映射表（GC 后记录
    仍可用 / 映射表歧义 / 全无）。
    """
    raw = raw.strip()
    if not raw:
        return None, (
            "用法: /rollback <checkpoint 短 id / 序号 / 完整 id>"
            "（裸命令不执行回退；/snapshots 查文件快照清单）"
        )
    if raw.isdigit():
        checkpoints = boundary_checkpoints(agent, thread_id)
        idx = int(raw)
        if 1 <= idx <= len(checkpoints):
            return (
                checkpoints[idx - 1].config.get("configurable", {}).get("checkpoint_id"),
                None,
            )
        return None, (
            f"无效序号 {raw}：当前会话有 {len(checkpoints)} 个边界点"
            f"（GC 策略仅保留最近 {checkpoint_keep(root)} 个）。该点可能已被 GC 清理；"
            "/snapshots 查看是否仍留有文件快照记录"
        )
    exact, prefix_matches = _live_checkpoint_matches(agent, thread_id, raw)
    if exact is not None:
        return exact, None
    if len(prefix_matches) == 1:
        return prefix_matches[0], None
    if len(prefix_matches) > 1:
        return None, (
            f"歧义: 前缀 '{raw}' 匹配 {len(prefix_matches)} 个 live checkpoint，未执行回退。"
            "请用更长前缀或完整 id（/history 查序号清单）"
        )
    return _rollback_mapping_match(raw, root)


def _live_checkpoint_matches(agent, thread_id: str, raw: str) -> tuple[str | None, list[str]]:
    """#202: 扫描 live 会话历史：(精确命中 id, 前缀命中列表)。"""
    exact: str | None = None
    prefix_matches: list[str] = []
    for s in agent.get_state_history(config=thread_config(thread_id)):
        cid = s.config.get("configurable", {}).get("checkpoint_id")
        if not cid:
            continue
        if cid == raw:
            exact = cid
        elif cid.startswith(raw):
            prefix_matches.append(cid)
    return exact, prefix_matches


def _rollback_mapping_match(raw: str, root: Path | None = None) -> tuple[str | None, str | None]:
    """#202: live 历史无命中时对照文件快照映射表（GC 清理后记录仍可用）。"""
    status, commit = time_travel.snapshot_checkpoint_match(root or project_root(), raw)
    if status in ("exact", "unique") and commit is not None:
        return None, (
            f"checkpoint {raw} 已不在会话历史（GC 清理；策略仅保留最近 "
            f"{checkpoint_keep(root)} 个边界点），未执行回退。"
            f"文件快照记录仍在: commit {commit[:10]}（/snapshots 可查）。"
            f"如需手动恢复项目文件: git reset --hard {commit[:10]}"
            "（会话层不可用，checkpoint 已清理）"
        )
    if status == "ambiguous":
        return None, (
            f"歧义: 前缀 '{raw}' 匹配多条文件快照记录，未执行回退。"
            "请用更长前缀或完整 id（/snapshots 查记录清单）"
        )
    return None, (
        f"未找到 checkpoint {raw}：会话历史与文件快照记录均无匹配。"
        "/history 查边界点序号清单，/snapshots 查文件快照"
    )


def last_human_text(values) -> str:
    """从 checkpoint 的 messages 里取最后一条用户消息文本（截断 50 字）。"""
    for msg in reversed(values.get("messages", [])):
        if getattr(msg, "type", "") == "human":
            content = getattr(msg, "content", "") or ""
            if isinstance(content, str):
                return content.strip().replace("\n", " ")[:50]
    return ""


def thread_history_text(agent, thread_id: str, max_messages: int = 20) -> list[tuple[str, str]]:
    """取指定 thread 的对话历史（供切换会话时加载到显示栏）。

    返回 [(role, content), ...] 列表（从旧到新），role 为 "user" 或 "ai"。
    用 get_state_history 取最新 checkpoint 的重建状态。
    最多返回 max_messages 条（从末尾截取）。
    """
    try:
        history = list(agent.get_state_history(config=thread_config(thread_id)))
    except Exception:
        return []
    if not history:
        return []
    messages = (history[0].values or {}).get("messages") or []
    result: list[tuple[str, str]] = []
    for msg in messages:
        role = getattr(msg, "type", "")
        if role not in ("human", "ai"):
            continue
        content = getattr(msg, "content", "")
        # deepagents 消息 content 可能是 list[dict]（多模态块），取 text
        if isinstance(content, list) and content:
            first = content[0]
            content = first.get("text", "") if isinstance(first, dict) else str(first)
        if isinstance(content, str) and content.strip():
            display_role = "user" if role == "human" else "ai"
            result.append((display_role, content.strip()))
    return result[-max_messages:]


def _msg_text(content) -> str:
    """消息 content 归一化为纯文本（deepagents 可能是 list[dict] 多模态块）。"""
    if isinstance(content, list) and content:
        first = content[0]
        content = first.get("text", "") if isinstance(first, dict) else str(first)
    return content if isinstance(content, str) else ""


def thread_history_entries(agent, thread_id: str, max_entries: int | None = 20) -> list[tuple]:  # noqa: C901
    """取指定 thread 的历史条目（含工具调用与思考），供切换会话/撤回后持久上屏。

    返回打标 tuple 列表（从旧到新，从末尾截取至多 max_entries 条）：
      ("user", text)
      ("reasoning", text)          # msg.additional_kwargs["reasoning_content"]
      ("ai", text)
      ("tool", name, args_json, err, output, depth)
    工具行在发起它的 AI 消息处展开（按 AIMessage.tool_calls），结果经 tool_call_id
    匹配后续 ToolMessage；err = status=="error" 或含 execute 失败状态行标记。
    """
    try:
        history = list(agent.get_state_history(config=thread_config(thread_id)))
    except Exception:
        return []
    if not history:
        return []
    messages = (history[0].values or {}).get("messages") or []

    tool_results: dict = {}
    for msg in messages:
        if getattr(msg, "type", "") == "tool":
            cid = getattr(msg, "tool_call_id", "") or ""
            if cid:
                tool_results[cid] = msg

    result: list[tuple] = []
    fail_marker = "[Command failed with exit code"
    for msg in messages:
        role = getattr(msg, "type", "")
        if role == "human":
            text = _msg_text(getattr(msg, "content", "")).strip()
            if text:
                result.append(("user", text))
        elif role == "ai":
            reasoning = (getattr(msg, "additional_kwargs", None) or {}).get("reasoning_content")
            if isinstance(reasoning, str) and reasoning.strip():
                result.append(("reasoning", reasoning.strip()))
            text = _msg_text(getattr(msg, "content", "")).strip()
            if text:
                result.append(("ai", text))
            for tc in getattr(msg, "tool_calls", None) or []:
                name = str(tc.get("name") or "?")
                args_json = json.dumps(tc.get("args", {}), ensure_ascii=False, default=str)
                res = tool_results.get(str(tc.get("id") or ""))
                if res is None:
                    result.append(("tool", name, args_json, False, None, 0))
                    continue
                out_text = _msg_text(getattr(res, "content", ""))
                err = getattr(res, "status", None) == "error" or fail_marker in out_text
                result.append(("tool", name, args_json, err, out_text or None, 0))
    if max_entries is None:
        return result
    return result[-max_entries:]


def last_ai_text(agent, thread_id: str, limit: int = 300) -> str:
    """取指定 thread 最后一条 AI 回复全文（向后兼容）。"""
    pairs = thread_history_text(agent, thread_id, max_messages=1)
    if pairs and pairs[-1][0] == "ai":
        return pairs[-1][1][:limit]
    return ""


def last_code_block(text: str) -> str:
    """取文本中最后一个围栏代码块（含围栏行）；无围栏返回空串（copy picker 用）。"""
    lines = (text or "").splitlines()
    last_block: list[str] = []
    i = 0
    while i < len(lines):
        if lines[i].lstrip().startswith("```"):
            block = [lines[i]]
            i += 1
            while i < len(lines) and not lines[i].lstrip().startswith("```"):
                block.append(lines[i])
                i += 1
            if i < len(lines):
                block.append(lines[i])
            last_block = block
        i += 1
    return "\n".join(last_block)


def render_session_text(agent, thread_id: str, max_messages: int = 500) -> str:
    """当前会话历史（user/AI，从旧到新）拼成可复制文本（copy picker 整段会话用）。"""
    pairs = thread_history_text(agent, thread_id, max_messages=max_messages)
    lines = []
    for role, content in pairs:
        prefix = "[user]" if role == "user" else "[JARVIS]"
        lines.append(f"{prefix} {content}")
    return "\n\n".join(lines)

def virtual_path_mappings(config) -> dict[str, str]:
    """/workspace/、/vault/、/memories/ 及各 skill 层虚拟前缀 → 真实磁盘目录的映射。

    用于「映射可见化」（#04）：@ 引用锚点行、shell 守卫报错指路、@ 补全双路径。
    config 为 None（未装配 Config 的兜底场景）返回空 dict。
    """
    if config is None:
        return {}
    mapping: dict[str, str] = {}
    root = getattr(config, "project_root", None)
    if root:
        mapping["/workspace/"] = str(Path(root))
    vault = getattr(config, "vault_path", None)
    if vault:
        mapping["/vault/"] = str(Path(vault))
    mem = getattr(config, "memory_dir", None)
    if mem:
        mapping["/memories/"] = str(Path(mem))
    try:
        from src.skill_paths import skill_backend_routes

        for vpath, fs_path in skill_backend_routes(config).items():
            mapping.setdefault(vpath, str(fs_path))
    except Exception:
        pass
    return mapping


def is_virtual_path_reference(text: str, mapping: dict[str, str] | None) -> bool:
    """text 首个空白分隔 token 是已知虚拟前缀路径引用时返回 True（#04）。

    前缀来自 virtual_path_mappings（/workspace/、/vault/、/memories/、各 skill 层）。
    供 TUI 区分「@ 引用等路径引用（发模型）」与「斜杠命令（走分发）」。
    """
    if not text or not mapping:
        return False
    tokens = text.split()
    if not tokens:
        return False
    first = tokens[0]
    prefixes = tuple(p for p in mapping if p.startswith("/"))
    return any(first.startswith(p) for p in prefixes)


def build_submission(raw: str, virtual_prefixes: tuple[str, ...] = ()) -> tuple[str | None, str | None]:
    """tui-ux13: 多行输入提交载荷（纯函数，可单测）：尾空白裁 + / 命令多行门禁。"""
    payload = raw.rstrip()
    if not payload:
        return None, None
    if "\n" in payload and payload.lstrip().startswith("/"):
        first = payload.split()[0]
        if not any(first.startswith(p) for p in virtual_prefixes):
            return None, "/ 命令请放一行"
    return payload, None


def path_anchor_lines(text: str, mapping: dict[str, str]) -> list[str]:
    """text 中出现的虚拟路径 → 真实路径的 dim 锚点行（去重，上限 5 条）。

    纯函数：mapping 为空或 text 无虚拟前缀命中时返回 []。
    前缀按长度倒序匹配（长前缀优先，避免短前缀先吃掉长前缀的命中）。
    """
    if not text or not mapping:
        return []
    prefixes = sorted(
        (p for p in mapping if p.startswith("/")), key=len, reverse=True
    )
    anchors: list[str] = []
    seen: set[str] = set()
    for prefix in prefixes:
        pat = re.compile(re.escape(prefix) + r"[\w./-]*")
        for m in pat.finditer(text):
            virtual = m.group(0)
            if virtual in seen:
                continue
            seen.add(virtual)
            root = mapping[prefix]
            rel = virtual[len(prefix):]
            real = str(Path(root) / rel) if rel else str(Path(root))
            anchors.append(f"[dim]路径锚点: {virtual} → {real}[/dim]")
            if len(anchors) >= 5:
                return anchors
    return anchors

def first_human_text(agent, thread_id: str, limit: int = 18) -> str:
    """取指定 thread 首条人类消息文本（压单行、截断 limit 字）；无消息或出错返回空串。

    limit 默认 18：侧边栏 width=22 减去左右 padding 各 1 后内容宽 20，
    当前会话行还需容纳 `▸ ` 前缀 2 字符。
    """
    try:
        state = agent.get_state(thread_config(thread_id))
    except Exception:
        return ""
    messages = (getattr(state, "values", None) or {}).get("messages") or []
    for msg in messages:
        if getattr(msg, "type", "") == "human":
            content = getattr(msg, "content", "") or ""
            if isinstance(content, str) and content.strip():
                return content.strip().replace("\n", " ")[:limit]
    return ""


def last_user_input(agent, thread_id: str) -> str:
    """取 thread 最后一条人类消息全文（撤回后回填 TUI 输入框，对标 codex/opencode）。

    - content 为 str：原样返回；
    - content 为多模态 list：拼接全部 text 块（换行分隔；图片等块无法回填文本框，丢弃）；
    - 无人类消息或读取异常：返回空串（调用方据此不回填）。
    """
    try:
        state = agent.get_state(thread_config(thread_id))
    except Exception:
        return ""
    messages = (getattr(state, "values", None) or {}).get("messages") or []
    for msg in reversed(messages):
        if getattr(msg, "type", "") != "human":
            continue
        content = getattr(msg, "content", "") or ""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = [
                block["text"]
                for block in content
                if isinstance(block, dict)
                and block.get("type") == "text"
                and block.get("text")
            ]
            return "\n".join(parts)
        return ""
    return ""


def session_label(agent, thread_id: str) -> str:
    """侧边栏显示标签：首条用户消息摘要优先，空则回落 thread_id。"""
    return first_human_text(agent, thread_id) or thread_id


def session_thread_ids(agent) -> list[str]:
    """从 checkpointer 拉取非 sched-* 的 thread_id 列表（供 TUI 侧边栏等）。

    按最新 checkpoint 时间降序（最新会话在最上面）。
    LangGraph checkpoint_id 内含时间戳，天然有序。
    """
    checkpointer = getattr(agent, "checkpointer", None)
    if checkpointer is None:
        return []
    if hasattr(checkpointer, "list_thread_ids"):
        # #91 路由检查点器（每线程独立 .db，无全局 cursor）：走文件扫描路径
        return checkpointer.list_thread_ids(exclude_prefix="sched-")
    with checkpointer.cursor() as cur:
        rows = cur.execute(
            """SELECT thread_id
               FROM checkpoints
               WHERE thread_id NOT LIKE 'sched-%'
               GROUP BY thread_id
               ORDER BY MAX(checkpoint_id) DESC"""
        ).fetchall()
    return [str(r[0]) for r in rows]


def _split_session_threads(agent) -> tuple[list[str], list[str]]:
    """把会话列表拆成（主线 tid, 临时侧线程 tid）。

    唯一依据 = fork_meta 侧车（.meta.json，#93/#94）：checkpointer 有
    fork_meta 能力且对 tid 返回 ephemeral=True 的 dict → 临时侧线程；
    其余全部按主线。session_thread_ids 本身不动（delete_session 的
    前缀匹配依赖它）；本函数只做分组。
    """
    threads = session_thread_ids(agent)
    cp = getattr(agent, "checkpointer", None)
    if cp is None or not hasattr(cp, "fork_meta"):
        return threads, []
    main_tids: list[str] = []
    eph_tids: list[str] = []
    for t in threads:
        meta = cp.fork_meta(t)
        if isinstance(meta, dict) and meta.get("ephemeral"):
            eph_tids.append(t)
        else:
            main_tids.append(t)
    return main_tids, eph_tids


def list_sessions(agent) -> str:
    main_tids, eph_tids = _split_session_threads(agent)
    checkpointer = getattr(agent, "checkpointer", None)
    if checkpointer is None:
        return "（无 checkpointer，无法列出会话）"
    if not hasattr(checkpointer, "list_thread_ids") and getattr(
        checkpointer, "conn", None
    ) is None:
        return "（无 checkpointer，无法列出会话）"
    if not main_tids and not eph_tids:
        return "（暂无历史会话）"
    lines = ["历史会话:"]
    for i, t in enumerate(main_tids, 1):
        summary = first_human_text(agent, t)
        label = f"{t} — {summary}" if summary and summary != t else t
        lines.append(f"  {i}. {label}")
    if eph_tids:
        lines.append("临时侧线程:")
        for i, t in enumerate(eph_tids, len(main_tids) + 1):
            summary = first_human_text(agent, t)
            label = f"{t} — {summary}" if summary and summary != t else t
            lines.append(f"  {i}. {label}")
    lines.append(
        "删除: /delete-session <序号或 thread_id>（省略 id 删当前；序号见上表）"
    )
    lines.append("复制当前会话 ID: /copy-session")
    return "\n".join(lines)


def resolve_session_target(agent, raw: str) -> str | None:
    """解析会话目标：序号（/sessions 列表）或 thread_id 前缀。"""
    raw = raw.strip()
    if not raw:
        return None
    main_tids, eph_tids = _split_session_threads(agent)
    ordered = main_tids + eph_tids
    if raw.isdigit():
        idx = int(raw)
        if 1 <= idx <= len(ordered):
            return ordered[idx - 1]
        return None
    return resolve_thread_id(agent, raw)


def copy_session_id_text(thread_id: str) -> str:
    """复制 thread_id 到系统剪贴板（Windows），并返回提示文本。"""
    from src.tui_log import copy_text_to_system_clipboard

    copy_text_to_system_clipboard(thread_id)
    return f"已复制会话 ID: {thread_id}"


def resolve_thread_id(agent, raw: str) -> str | None:
    """把用户输入解析成 thread_id（完整 id 或前缀唯一匹配）。"""
    raw = raw.strip()
    if not raw:
        return None
    threads = session_thread_ids(agent)
    if raw in threads:
        return raw
    matches = [t for t in threads if t.startswith(raw)]
    if len(matches) == 1:
        return matches[0]
    return None


def channel_values_stuck(channel_values: dict | None) -> bool:
    """checkpoint 是否卡在 graph 中断态（API 失败 mid-stream 后常见）。"""
    if not channel_values:
        return False
    if channel_values.get("__pregel_tasks"):
        return True
    return any(str(key).startswith("branch:to:") for key in channel_values)


def checkpoint_config_stuck(checkpointer, thread_id: str, *, checkpoint_id: str | None = None) -> bool:
    """读取 checkpointer 最新（或指定）checkpoint 是否处于中断态。"""
    if checkpointer is None or not hasattr(checkpointer, "get_tuple"):
        return False
    try:
        tup = checkpointer.get_tuple(thread_config(thread_id, checkpoint_id))
    except Exception:
        return False
    if not tup:
        return False
    cv = (tup.checkpoint or {}).get("channel_values") or {}
    return channel_values_stuck(cv)


def _rollback_thread_to_last_usable_checkpoint(agent, thread_id: str) -> bool:
    """回退到最近已完成（无 next、非 stuck）的 checkpoint；找不到则保留原样。"""
    base_config = thread_config(thread_id)
    try:
        for state in agent.get_state_history(base_config):
            cid = state.config.get("configurable", {}).get("checkpoint_id")
            if not cid:
                continue
            if checkpoint_config_stuck(getattr(agent, "checkpointer", None), thread_id, checkpoint_id=cid):
                continue
            if getattr(state, "next", None):
                continue
            agent.update_state(thread_config(thread_id, cid), None)
            return True
    except Exception:
        pass
    return False


def turn_needs_finalize(agent, thread_id: str) -> bool:
    """会话是否处于需清理的未完成 turn（stuck channel 或 pending next）。"""
    checkpointer = getattr(agent, "checkpointer", None)
    if checkpoint_config_stuck(checkpointer, thread_id):
        return True
    try:
        state = agent.get_state(thread_config(thread_id))
        return bool(getattr(state, "next", None))
    except Exception:
        return False




def _turn_state_present(agent, thread_id: str) -> bool:
    """线程是否已存在完整回合（>=2 个 checkpoint 且 next 非空）；异常视为无。"""
    try:
        count = 0
        for _ in agent.get_state_history(config=thread_config(thread_id)):
            count += 1
            if count > 1:
                break
        if count < 2:
            return False
        state = agent.get_state(thread_config(thread_id))
        return bool(getattr(state, "next", None))
    except Exception:
        return False


def _checkpoint_highwater_warn(
    checkpointer,
    warn_gb: int | None,
    status_cb: Callable[[str], None] | None,
) -> None:
    """#144 模块 D：checkpoint 库高水位检测（stat-only：只报警不 GC）。

    warn_gb / status_cb 任一为 None 时零自骤；超阈值 -> 日志 warning + status_cb 一行。
    """
    if warn_gb is None or status_cb is None:
        return
    from src.checkpoint_router import checkpoint_highwater_line

    hw_line = checkpoint_highwater_line(checkpointer, warn_gb)
    if hw_line is None:
        return
    warning = f"⚠ Checkpoint 库高水位: {hw_line}"
    logging.getLogger(__name__).warning(warning)
    status_cb(warning)


def finalize_turn(
    agent,
    thread_id: str,
    *,
    status_cb: Callable[[str], None] | None = None,
    warn_gb: int | None = None,
) -> bool:
    """Turn 结束清理：取消/放弃/HITL 中断后避免脏 checkpoint 污染下轮。返回是否做了 repair。

    新会话（只有1个 checkpoint，agent 第一轮还没跑完）直接跳过——
    没有「已完成 turn」可回退，回滚必然失败且可能导致会话丢失。
    sched-* 线程回滚失败时仍可 delete_thread（scheduler 清理契约）。

    #144 模块 D：warn_gb + status_cb 齐备时每次收尾跑 checkpoint 高水位检查
    （stat-only、只报警不 GC；早退路径也覆盖）：超阈值 -> 日志 + 状态行。
    """
    # #143: 回合结束 = 一次活动记录，驱动 checkpoint GC 的空闲触发点（30min 无活动才跑）
    try:
        from src import checkpoint_gc

        checkpoint_gc.note_activity()
    except Exception:  # noqa: BLE001 — GC 纪律：留痕失败不阻断回合收尾
        pass
    checkpointer = getattr(agent, "checkpointer", None)
    if checkpointer is None:
        return False
    _checkpoint_highwater_warn(checkpointer, warn_gb, status_cb)
    if checkpoint_config_stuck(checkpointer, thread_id):
        return _rollback_thread_to_last_usable_checkpoint(agent, thread_id)
    if not _turn_state_present(agent, thread_id):
        return False
    ok = _rollback_thread_to_last_usable_checkpoint(agent, thread_id)
    # sched-* 线程回滚失败时清理（scheduler 契约）；用户会话保留原样
    if not ok and thread_id.startswith("sched-"):
        try:
            checkpointer.delete_thread(thread_id)
            return True
        except Exception:
            pass
    return ok


HANDOFF_PROMPT = (
    "任务执行步数已达上限，被 harness 强制收尾。现在立即输出结构化交接，"
    "禁止再调用任何工具：\n"
    "1) 已完成——逐条列出，附证据（文件路径/命令输出原文）\n"
    "2) 未完成——逐条列出，附卡点与最后一条报错原文\n"
    "3) 建议的下一步——给用户可执行的具体动作"
)


def force_handoff(agent, thread_id: str, max_steps: int, *, history_tail: int = 30) -> str | None:
    """步数上限到顶时的结构化交接（对标 opencode「到顶不许摆烂」）。

    从 checkpoint 取最近消息尾部，直接调模型（不进 graph、不写历史）生成
    「已完成/未完成/下一步」交接文本；失败返回 None（调用方回落到原提示）。
    """
    model = getattr(agent, "_jarvis_model", None)
    if model is None:
        return None
    try:
        state = agent.get_state(thread_config(thread_id))
        messages = (state.values or {}).get("messages", []) if state else []
        tail = [
            m for m in messages[-history_tail:]
            if type(m).__name__ != "SystemMessage"
        ]
        if not tail:
            return None
        from langchain_core.messages import HumanMessage

        response = model.invoke([*tail, HumanMessage(content=HANDOFF_PROMPT)])
        text = str(getattr(response, "content", "") or "").strip()
        return text or None
    except Exception:
        return None


def repair_stuck_thread(agent, thread_id: str) -> bool:
    """把卡在 __pregel_tasks / branch:to:* 的会话回退到最近可用 checkpoint。"""
    checkpointer = getattr(agent, "checkpointer", None)
    if not checkpoint_config_stuck(checkpointer, thread_id):
        return False
    return _rollback_thread_to_last_usable_checkpoint(agent, thread_id)


def _mask_secret(value: str, *, prefix: int = 4) -> str:
    if not value:
        return "（空）"
    if len(value) <= prefix + 1:
        return "*" * len(value)
    return f"{value[:prefix]}…"


def _permissions_summary(permissions: dict | None) -> str:
    if not permissions:
        return "（未配置；gated 工具默认 ask）"
    default = permissions.get("*", "ask")
    extras = [f"{k}={v}" for k, v in permissions.items() if k != "*"]
    if not extras:
        return f"*={default}"
    tail = ", ".join(extras[:6])
    if len(extras) > 6:
        tail += ", …"
    return f"*={default}；{tail}"


def _config_layer_lines(project_root: Path) -> list[str]:
    """列出 effective 配置来源（只读，与 load_config 解析顺序一致）。"""
    lines: list[str] = []
    env_path = resolve_env_file(project_root)
    if env_path.is_file():
        lines.append(f"  .env ← {env_path}")
    else:
        lines.append(f"  .env ← （未找到；期望 {env_path} 或 {install_root() / '.env'}）")

    json_path = resolve_jarvis_json(project_root)
    if json_path.is_file():
        lines.append(f"  {JARVIS_JSON} ← {json_path}")
    else:
        lines.append(f"  {JARVIS_JSON} ← （未找到；期望 {project_root / JARVIS_JSON}）")

    lines.append(f"  用户全局目录 ← {user_home()}（skills；JARVIS_HOME 可覆盖）")
    if os.environ.get(ENV_PROJECT_ROOT, "").strip():
        lines.append(f"  环境变量 {ENV_PROJECT_ROOT}={os.environ[ENV_PROJECT_ROOT].strip()}")
    if os.environ.get(ENV_JARVIS_HOME, "").strip():
        lines.append(f"  环境变量 {ENV_JARVIS_HOME}={os.environ[ENV_JARVIS_HOME].strip()}")
    return lines


def _checkpoint_thread_stats(agent, thread_id: str) -> tuple[int | None, int | None]:
    """返回 (checkpoint 条数, 最大 blob 字节)，无 checkpointer 时为 (None, None)。"""
    checkpointer = getattr(agent, "checkpointer", None)
    if checkpointer is None:
        return None, None
    if hasattr(checkpointer, "thread_stats"):
        try:
            return checkpointer.thread_stats(thread_id)
        except Exception:
            return None, None
    try:
        with checkpointer.cursor() as cur:
            row = cur.execute(
                "SELECT COUNT(*), MAX(length(checkpoint)) FROM checkpoints WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
        if not row:
            return 0, 0
        return int(row[0] or 0), int(row[1] or 0)
    except Exception:
        return None, None


def _session_message_count(agent, thread_id: str) -> int | None:
    try:
        state = agent.get_state(thread_config(thread_id))
        messages = (state.values or {}).get("messages") or []
        return len(messages)
    except Exception:
        return None


def _mcp_enabled_count(mcps: dict) -> int:
    servers = mcps.get("servers") if isinstance(mcps, dict) else None
    if not isinstance(servers, dict):
        return 0
    count = 0
    for entry in servers.values():
        if isinstance(entry, dict) and entry.get("enabled", True):
            count += 1
    return count


def _checkpoint_highwater_doctor_lines(config, agent) -> list[str]:
    """#144 模块 D：/doctor 高水位行（仅超阈值时返回 1 行，否则 []）。"""
    checkpointer = getattr(agent, "checkpointer", None)
    if checkpointer is None:
        return []
    warn_gb = int(getattr(config, "execution_checkpoint_warn_gb", 1) or 1)
    from src.checkpoint_router import checkpoint_highwater_line

    line = checkpoint_highwater_line(checkpointer, warn_gb)
    if line is None:
        return []
    return [f"高水位:   {line}"]


def _model_params_doctor_text(config, agent) -> str:
    """#344: 生效模型参数行（/doctor）。

    temperature / reasoning_effort 优先读 live 模型实例（反映 /model 切换与
    400 自愈后的真实状态），无模型实例回落配置值；context_limit 读配置。
    temperature 未设 = 不传该参数（网关/模型默认，#344 行为变更）。
    """
    model = getattr(agent, "_jarvis_model", None)

    def _pick(attr: str, default):
        if model is not None and hasattr(model, attr):
            return getattr(model, attr)
        return getattr(config, attr, default)

    temp = _pick("temperature", None)
    temp_label = "未设置（网关默认）" if temp is None else f"{float(temp):g}"
    effort_cfg = getattr(config, "reasoning_effort", "high")
    effort = _pick("reasoning_effort", effort_cfg)
    effort_label = str(effort) if effort is not None else f"未设置（配置 {effort_cfg} 未生效）"
    ctx = int(getattr(config, "context_limit", 0) or 0)
    ctx_label = str(ctx) if ctx > 0 else "0（未启用压缩）"
    return f"temperature={temp_label} / reasoning_effort={effort_label} / context_limit={ctx_label}"


def _snapshot_doctor_line(config) -> str:
    """#361: /doctor 自动快照状态行（开启 / 关闭 / 不可用（非 git 仓库））。"""
    if not getattr(config, "snapshot_auto", True):
        return "自动快照: 关闭（snapshot.auto=false；/undo 回落消息层撤回）"
    root = Path(getattr(config, "project_root", ".") or ".")
    if (root / ".git").exists():
        return "自动快照: 开启（每回合边界快照；/undo 一键回退，/redo 恢复）"
    return "自动快照: 不可用（项目目录非 git 仓库；自动快照跳过，/undo 回落消息层撤回）"


def _small_model_doctor_lines(config) -> list[str]:
    """#363: /doctor 杂务小模型行（仅 model.small 配置时输出；未配置 = 报告零差异）。"""
    small = getattr(config, "model_small", None) or {}
    small_id = str(small.get("model_id") or "").strip()
    if not small_id:
        return []
    temp = small.get("temperature")
    temp_label = "未设置（网关默认）" if temp is None else f"{float(temp):g}"
    effort = str(small.get("reasoning_effort") or "low")
    return [f"小模型:     {small_id}（temperature={temp_label} / reasoning_effort={effort}）"]


def format_doctor_report(config, agent, thread_id: str, *, mcp_tool_count: int | None = None) -> str:
    """生成 /doctor 只读诊断报告（CLI/TUI 共用）。"""
    stuck = turn_needs_finalize(agent, thread_id)
    cp_count, cp_max = _checkpoint_thread_stats(agent, thread_id)
    msg_count = _session_message_count(agent, thread_id)
    mcp_servers = _mcp_enabled_count(config.mcps)
    if mcp_tool_count is None:
        mcp_tools_line = f"MCP servers（enabled）: {mcp_servers}"
    else:
        mcp_tools_line = f"MCP: {mcp_servers} server(s)，{mcp_tool_count} tool(s) 已加载"

    lines = [
        "JARVIS 诊断",
        "─────────────────────────────",
        f"项目根:     {config.project_root}",
        f"知识库:     {config.vault_path if config.vault_path is not None else '未配置（无 /vault/）'}",
        f"模型:       {config.model_id}",
        f"端点:       {config.base_url}",
        f"API Key:    {_mask_secret(config.api_key)}",
        # #344: 生效模型参数（temperature 未设 = 不传该参数；reasoning_effort 缺省 high）
        f"模型参数:   {_model_params_doctor_text(config, agent)}",
        # #363: 杂务小模型行（仅配置时显示；未配置 = 旧报告零差异）
        *_small_model_doctor_lines(config),
        mcp_tools_line,
        f"Checkpoint: {config.checkpoint_db}",
        *_checkpoint_highwater_doctor_lines(config, agent),
        _snapshot_doctor_line(config),
        "",
        "配置来源:",
        *_config_layer_lines(config.project_root),
        f"  permissions: {_permissions_summary(config.permissions)}",
    ]
    theme = config.tui.get("theme") if isinstance(config.tui, dict) else None
    if theme:
        lines.append(f"  theme: {theme}")

    from src.agent import harness_capabilities, harness_profile_loaded
    from src.permission_hooks import parse_permission_hooks, summarize_permission_hooks

    caps = harness_capabilities(config)
    exec_label = "已加载" if caps["execute"] else "未加载 ⚠"
    todos_label = "已加载" if caps["write_todos"] else "未加载 ⚠"
    tavily_label = "已配置" if caps.get("tavily") else "未配置 ⚠"
    profile_label = "已加载" if harness_profile_loaded(config.model_id) else "未注册 ⚠"
    hook_rules = parse_permission_hooks(config.hooks, project_root=config.project_root)
    hook_summary = summarize_permission_hooks(hook_rules).split("\n", 1)[0]
    from src.skill_discovery import discover_skill_catalog, summarize_skill_catalog

    skill_lines = summarize_skill_catalog(discover_skill_catalog(config)).split("\n")
    lines.append(
        f"Harness:    execute {exec_label}; write_todos {todos_label}; "
        f"quick_search {tavily_label}"
    )
    lines.append(f"HarnessProfile: {profile_label} ({config.model_id})")
    # #358: 当前模型档案（名称 + 来源：内置/用户覆盖）
    from src.model_profiles import profile_doctor_line

    lines.append(profile_doctor_line(config.model_id, config))
    lines.append(f"步数预算:   {getattr(config, 'execution_max_steps', 200)}（execution.max_steps）")
    lines.append(f"  {hook_summary}")
    lines.append(f"  {skill_lines[0]}")
    for skill_line in skill_lines[1:]:
        lines.append(f"  {skill_line}")

    # #345 第一步：系统侧上下文预算计量（先量再砍；逐段 fail-soft 不炸穿诊断）
    from src.context_budget import format_context_budget_lines

    lines.extend(format_context_budget_lines(config))

    lines.extend(
        [
            "",
            f"当前会话:   {thread_id}",
        ]
    )
    if msg_count is not None:
        lines.append(f"消息条数:   {msg_count}")
    if cp_count is not None:
        lines.append(f"Checkpoint: {cp_count} 条（最大 blob {cp_max} 字节）")

    if stuck:
        lines.extend(
            [
                "会话状态:   ⚠ 未完成 turn（stuck checkpoint 或 pending HITL）",
                "建议:       /delete-session 或 python -m src.main -n --cli 开新会话",
                "            （也可直接再发一条消息，系统会自动尝试 repair）",
            ]
        )
    else:
        lines.append("会话状态:   正常")

    from src.input_probe import doctor_input_channel_lines

    lines.extend(doctor_input_channel_lines())

    return "\n".join(lines)


def _cancel_bg_tasks(agent, resolved: str) -> int:
    """#364: 取消会话在途后台子代理任务（唤醒挂起 + 清子线程 checkpoint + 日志）。"""
    reg = getattr(agent, "_jarvis_bg_registry", None)
    if reg is None:
        return 0
    try:
        return reg.cancel_session(resolved)
    except Exception:  # noqa: BLE001 — 清理尽力而为，不阻断会话删除
        logging.getLogger(__name__).warning(
            "background task cancel failed on delete_session (%s)", resolved, exc_info=True
        )
        return 0


def _delete_session_extras(inbox_count: int, snap_count: int, bg_cancelled: int) -> str:
    """「一并清理」尾注组装（Inbox 快照 / 文件快照映射 / 后台子代理任务）。"""
    extras: list[str] = []
    if inbox_count:
        extras.append(f"Inbox 快照 {inbox_count} 条")
    if snap_count:
        extras.append(f"文件快照映射 {snap_count} 条")
    if bg_cancelled:
        extras.append(f"后台子代理任务 {bg_cancelled} 个")
    return f"（一并清理: {', '.join(extras)}）" if extras else ""


def delete_session(agent, target: str, current_thread_id: str, root: Path | None = None) -> tuple[str, str | None]:
    """删除指定会话 checkpoint；若删的是当前会话则返回新 thread_id。"""
    if target.startswith("sched-"):
        return "不能删除定时任务会话 sched-*", None

    resolved = resolve_session_target(agent, target)
    if resolved is None:
        threads = session_thread_ids(agent)
        if target.isdigit():
            return f"删除失败: 无效序号「{target}」（当前共 {len(threads)} 个会话）", None
        matches = [t for t in threads if t.startswith(target)]
        if len(matches) > 1:
            return f"删除失败: thread_id「{target}」歧义，匹配: {', '.join(matches)}", None
        return f"删除失败: 找不到会话「{target}」", None

    checkpointer = getattr(agent, "checkpointer", None)
    if checkpointer is None or not hasattr(checkpointer, "delete_thread"):
        return "（无 checkpointer，无法删除会话）", None

    checkpointer.delete_thread(resolved)

    # #364: 会话删除 → 该会话在途后台子代理任务取消（唤醒挂起 + 清子线程 checkpoint）
    bg_cancelled = _cancel_bg_tasks(agent, resolved)

    from src import inbox_snapshots

    root = root or project_root()
    inbox_count = inbox_snapshots.delete_writes_for_thread(root, resolved)
    snap_count = time_travel.delete_snapshots_for_thread(root, resolved)
    invalidate_undo_layer(resolved)  # #361: 会话删除 → undo/redo 栈作废
    from src import usage as _usage

    _usage.reset(resolved)
    extra_msg = _delete_session_extras(inbox_count, snap_count, bg_cancelled)

    if resolved == current_thread_id:
        import uuid

        new_thread = f"session-{uuid.uuid4().hex[:8]}"
        return f"已删除当前会话 {resolved}，并切换到新会话 {new_thread}{extra_msg}", new_thread
    return f"已删除会话 {resolved}{extra_msg}", None


def new_session(thread_id: str) -> tuple[str, str]:
    """/new 内核：新建会话 thread_id（纯生成，不写 checkpointer；项目配置保留）。"""
    import uuid

    new_thread = f"session-{uuid.uuid4().hex[:8]}"
    return f"已新建会话 {new_thread}（项目配置保留）", new_thread


def _session_target_error(action: str, agent, target: str) -> str:
    """/resume//archive 解析失败统一文案（无效序号 / 前缀歧义 / 找不到）。"""
    threads = session_thread_ids(agent)
    if target.isdigit():
        return f"{action}失败: 无效序号「{target}」（当前共 {len(threads)} 个会话）"
    matches = [t for t in threads if t.startswith(target)]
    if len(matches) > 1:
        return f"{action}失败: thread_id「{target}」歧义，匹配: {', '.join(matches)}"
    return f"{action}失败: 找不到会话「{target}」"


def _session_listing(agent) -> str:
    """会话列表文本（/resume、/archive 无参共用；序号与 /sessions 一致）。"""
    main_tids, eph_tids = _split_session_threads(agent)
    ordered = main_tids + eph_tids
    if not ordered:
        return "（暂无历史会话）"
    lines = ["历史会话:"]
    for i, t in enumerate(ordered, 1):
        lines.append(f"  {i}. {session_label(agent, t)}")
    return "\n".join(lines)


def resume_session(agent, thread_id: str, target: str | None) -> tuple[str, str | None]:
    """/resume 内核：恢复历史会话（无参列出；序号/短 id 前缀；已在该会话 → 提示）。"""
    if target is None:
        return _session_listing(agent) + "\n恢复: /resume <序号或 thread_id>", None
    resolved = resolve_session_target(agent, target)
    if resolved is None:
        return _session_target_error("恢复", agent, target), None
    if resolved == thread_id:
        return f"已在会话 {thread_id}（/resume 无需重复）", None
    return f"已恢复会话 {resolved}", resolved


def archive_session(
    agent, thread_id: str, target: str | None, *, confirm: bool = False, root: Path | None = None
) -> tuple[str, str | None]:
    """/archive 内核：归档会话到 archived/（逻辑停用；默认需 --yes 确认，零写预览）。"""
    if target is None:
        return _session_listing(agent) + "\n归档: /archive <序号或 thread_id> [--yes]", None
    resolved = resolve_session_target(agent, target)
    if resolved is None:
        return _session_target_error("归档", agent, target), None
    if resolved.startswith("sched-"):
        return f"不能归档定时任务会话 {resolved}", None
    checkpointer = getattr(agent, "checkpointer", None)
    if checkpointer is None or not hasattr(checkpointer, "archive_thread"):
        return f"当前 checkpointer 不支持归档（缺 archive_thread），无法归档 {resolved}", None
    if not confirm:
        return f"将归档会话 {resolved}（确认后执行：/archive {resolved} --yes）", None
    if not checkpointer.archive_thread(resolved):
        return f"会话 {resolved} 与其他会话共享 .db 文件，未归档", None
    if resolved == thread_id:
        from src import inbox_snapshots

        root = root or project_root()
        inbox_count = inbox_snapshots.delete_writes_for_thread(root, resolved)
        snap_count = time_travel.delete_snapshots_for_thread(root, resolved)
        invalidate_undo_layer(resolved)  # #361: 会话删除/归档 → undo/redo 栈作废
        extras: list[str] = []
        if inbox_count:
            extras.append(f"Inbox 快照 {inbox_count} 条")
        if snap_count:
            extras.append(f"文件快照映射 {snap_count} 条")
        extra_msg = f"（一并清理: {', '.join(extras)}）" if extras else ""
        import uuid

        new_thread = f"session-{uuid.uuid4().hex[:8]}"
        return (
            f"已归档会话 {resolved}，并切换到新会话 {new_thread}{extra_msg}",
            new_thread,
        )
    return f"已归档会话 {resolved}（archived/ 内不再被扫描，可手动移回文件恢复）", None


def continue_most_recent(agent) -> str | None:
    """/--continue 内核：最近的主线会话（最新优先）；无会话 → None。"""
    main_tids, _eph = _split_session_threads(agent)
    return main_tids[0] if main_tids else None


def list_history(agent, thread_id: str, root: Path | None = None) -> str:
    """#428: root = 会话绑定项目根（checkpoint_keep 文案按根读取；缺省 = 旧无根回落）。"""
    checkpoints = boundary_checkpoints(agent, thread_id)
    if not checkpoints:
        return "（暂无历史）"
    # input 边界 checkpoint 写于 __start__ 应用输入之前（langgraph 语义），其自身
    # values 是「本轮提问前」的状态。标签取时间上下一 checkpoint（更新）的 values，
    # 否则标签滞后一轮（末轮消息会显示在下一边界上）。边界本身已是最新 checkpoint
    # （末轮未完成）时无更新态可取，回落自身 values。
    next_values: dict = {}
    try:
        newest_first = list(agent.get_state_history(config=thread_config(thread_id)))
        for i, s in enumerate(newest_first):
            cid = s.config.get("configurable", {}).get("checkpoint_id")
            # 新→旧 序：更新（时间上更晚）的状态在 i-1；i==0 时边界自身即最新，无更新态可取
            if cid and i > 0:
                next_values[cid] = newest_first[i - 1].values
    except Exception:
        next_values = {}
    lines = ["当前会话时间线（从旧到新）:"]
    for i, s in enumerate(checkpoints, 1):
        cid = s.config.get("configurable", {}).get("checkpoint_id")
        src = (s.metadata or {}).get("source")
        step = s.metadata.get("step") if s.metadata else None
        short = checkpoint_short_id(cid)
        if src == "input":
            label = f"user: {last_human_text(next_values.get(cid, s.values))}"
        elif src == "fork":
            label = f"分叉点 (step {step})"
        else:  # update
            label = f"状态更新 (step {step})"
        lines.append(f"  {i}. [{src:5s}] {label:<60} {short}")
    last = len(checkpoints)
    lines.append(f"   → /replay {last} 或 /fork {last}（也可用短 id / 完整 id）")
    lines.append(f"   注：GC 保留策略只保留最近 {checkpoint_keep(root)} 个边界点，更早的已自动清理")
    lines.append(
        "   注：input 边界=该轮提问瞬间（用户消息自其后第一个 checkpoint 起生效）；"
        "末轮未结束时标签回落上一轮，/replay 会从该边界重跑"
    )
    return "\n".join(lines)


def prepare_replay(
    agent, thread_id: str, checkpoint_id: str, root: Path | None = None
) -> tuple[str | None, str | None]:
    """解析 /replay 目标 checkpoint。返回 (error_message, full_checkpoint_id)。

    #428: root = 会话绑定项目根（无效序号文案的 checkpoint_keep 按根读取）。
    """
    full_id = resolve_checkpoint_id(agent, thread_id, checkpoint_id)
    if full_id is None:
        if checkpoint_id.strip().isdigit():
            n = len(boundary_checkpoints(agent, thread_id))
            return f"重跑失败: 无效序号「{checkpoint_id}」（当前共 {n} 个边界点；GC 策略仅保留最近 {checkpoint_keep(root)} 个边界点）", None
        return f"重跑失败: 找不到 checkpoint {checkpoint_id}", None
    return None, full_id


def completed_turn_checkpoint(agent, thread_id: str, checkpoint_id: str):
    """同一轮里最新的 checkpoint；仅当该轮已结束（无 next）时返回，否则 None。

    /history 列出的是 input 边界（提问瞬间，next 通常仍指向模型）。
    从该点 stream_events(None) 会再执行 LLM。已完成的轮次应直接读保存的回答。
    """
    try:
        newest_first = list(
            agent.get_state_history(config=thread_config(thread_id))
        )
    except Exception:
        return None
    in_turn = False
    end = None
    for s in reversed(newest_first):
        cid = (s.config or {}).get("configurable", {}).get("checkpoint_id")
        src = (s.metadata or {}).get("source")
        if not in_turn:
            if cid == checkpoint_id:
                in_turn = True
                end = s
            continue
        if src == "input":
            break
        end = s
    if end is None or getattr(end, "next", None):
        return None
    return end


def fork(agent, thread_id: str, checkpoint_id: str, root: Path | None = None):  # noqa: C901
    """从指定 checkpoint 分叉出新分支，返回 (提示文本, 新 thread_id 或 None)。

    #428: root = 会话绑定项目根（无效序号文案的 checkpoint_keep 按根读取）。
    """
    base = thread_config(thread_id)
    full_id = resolve_checkpoint_id(agent, thread_id, checkpoint_id)
    if full_id is None:
        if checkpoint_id.strip().isdigit():
            n = len(boundary_checkpoints(agent, thread_id))
            return f"分叉失败: 无效序号「{checkpoint_id}」（当前共 {n} 个边界点；GC 策略仅保留最近 {checkpoint_keep(root)} 个边界点）", None
        return f"分叉失败: 找不到 checkpoint {checkpoint_id}", None
    try:
        target = None
        found_terminal = False
        for s in agent.get_state_history(config=base):
            if s.config["configurable"].get("checkpoint_id") == full_id:
                if s.next:
                    target = s
                else:
                    found_terminal = True
                break
        if target is None and found_terminal:
            # 目标 checkpoint 是终态（无待续节点），回退到最近有 pending 的节点
            for s in agent.get_state_history(config=base):
                if s.next:
                    target = s
                    break
        if target is None:
            return f"分叉失败: 找不到 checkpoint {full_id}", None
        # 显式新 tid：update_state 写入的是 config 里的 thread_id（真实 LangGraph 原样
        # 返回该 tid，不是「产生新 thread」）；新线程首写 = 历史全量继承
        # （add_messages 对空 channel 按 id 去重），绝不污染主线
        import uuid

        new_thread = f"fork-{uuid.uuid4().hex[:8]}"
        agent.update_state(
            thread_config(new_thread),
            values=target.values,
            as_node="model",
        )
    except Exception:
        return f"分叉失败: checkpoint {full_id}", None
    return f"已从 {full_id} 分叉（保留原历史），当前会话 {new_thread}", new_thread


def _find_terminal_checkpoint(agent, base, head):
    """找 terminal 检查点（codex ThroughTurn 语义）：head 是 terminal 直接用；
    head 悬挂（HITL pending）时回退历史里最近一个 terminal；
    无任何 terminal（回合进行中 / 首轮未完成）返回 None。只读，不写源线程 DB。"""
    if not head.next:
        return head
    for s in agent.get_state_history(config=base):
        if not s.next:
            return s
    return None


def _record_side_fork_meta(
    cp,
    new_tid: str,
    thread_id: str,
    terminal_checkpoint_id: str,
    inherited_message_count: int = 0,
) -> None:
    """(#93) 临时侧线程标记：写 fork_meta 侧车（源线程 / terminal 检查点 /
    时间戳 / ephemeral=true / #118 继承的主线轮数）；checkpointer 无此能力
    或写入失败时静默跳过。"""
    if cp is None or not hasattr(cp, "record_fork_meta"):
        return
    try:
        from datetime import datetime, timezone

        cp.record_fork_meta(
            new_tid,
            {
                "source_tid": thread_id,
                "terminal_checkpoint_id": terminal_checkpoint_id,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "ephemeral": True,
                "inherited_message_count": int(inherited_message_count or 0),
            },
        )
    except Exception:
        pass


def _strip_dangling_tool_calls(messages: list) -> list:
    """剥离 messages 中 AI 消息里没有对应 ToolMessage 的 tool_calls（悬挂 HITL 待批调用）。

    open_side fork 悬挂 head 快照（无 terminal 路径）时使用：主线未获批的
    调用不进入 side 会话，避免 assistant tool_calls 无结果在严格网关 400。
    纯函数，model_copy 出新对象，原消息零副作用。
    """
    from langchain_core.messages import AIMessage, ToolMessage

    answered = {
        getattr(tm, "tool_call_id", None)
        for tm in messages
        if isinstance(tm, ToolMessage) and getattr(tm, "tool_call_id", None)
    }
    out = []
    for m in messages:
        if isinstance(m, AIMessage) and m.tool_calls:
            keep = [tc for tc in m.tool_calls if tc.get("id") in answered]
            if len(keep) != len(m.tool_calls):
                out.append(m.model_copy(update={"tool_calls": keep, "invalid_tool_calls": []}))
                continue
        out.append(m)
    return out


def open_side(agent, thread_id: str, state: dict) -> tuple[str, str | None]:
    """/side 开侧边会话：有 terminal 检查点则 fork terminal（悬挂 head 回退最近
    terminal）；无任何 terminal（回合进行中 / 首轮未完成）→ fork head 快照 +
    剥离悬挂 tool_calls（对齐 codex ForkBoundary，任何时候可开），注入 [side]
    边界 SystemMessage；只读由 side 成员身份驱动（plan_mode.effective_mode，
    对标 codex），task/execute 由 SideTaskGuard 拦截。不碰全局 mode 键——主线
    模式零影响。

    门控序（spec；#118 空会话可开侧，N=0）：已在 side 拒 -> 已有 side 拒 ->
    一律开（fork 点 = terminal 优先 / head 快照兜底；空线程 fork 点 = head 本身）。
    fork 对源线程 DB 零写（#91 每线程 .db 路由；open_side 只读源线程）。
    返回 (指引文案, 新 thread_id | None)。
    """
    from src.permissions import proxy_on, side_active, side_open

    base = thread_config(thread_id)
    try:
        head = agent.get_state(base)
    except Exception:
        return f"side 开侧边会话失败: 无法读取会话 {thread_id} 状态", None
    if side_active(state, thread_id):
        return "已在 side 会话，用 /side close 返回主线", None
    existing = state.get("side_threads")
    if isinstance(existing, set) and existing:
        return "已有 side 会话，请先关闭再开新的", None

    # 定 fork 点：有 terminal 检查点 → fork terminal；无 terminal（回合进行中 /
    # 首轮未完成 / 悬挂 head）→ fork head 快照 + 剥离悬挂 tool_calls（对齐 codex
    # ForkBoundary，任何时候可开）。源线程 DB 零写。
    terminal = _find_terminal_checkpoint(agent, base, head)
    fork_head_snapshot = terminal is None
    target = terminal if terminal is not None else head
    terminal_checkpoint_id = (
        ""
        if fork_head_snapshot
        else str((((target.config or {}).get("configurable") or {}).get("checkpoint_id")) or "")
    )
    # 显式新 tid（同 fork 根因）：update_state 写入 config 里的 thread_id，
    # 真实 LangGraph 原样返回该 tid；必须显式新 tid + thread_config 首写继承
    import uuid

    new_tid = f"side-{uuid.uuid4().hex[:8]}"

    from langchain_core.messages import HumanMessage, SystemMessage

    boundary = SystemMessage(
        content=(
            f"本会话是主线 {thread_id} 的 side 侧边会话。历史消息继承自主线；"
            "你处在只读约定下：不做文件修改，不使用 sub-agents（task 工具不可用），不执行命令（execute 工具不可用）。关闭即删除本会话（关了就没了）。"
        )
    )
    # 单次写入：boundary SystemMessage 置消息列表 0 位（存储形式，越靠前越好）。
    # 网关硬规则（实证）：wire 请求必须恰好一个 System 且位于 index 0；
    # boundary 与请求级主 agent prompt 在调用时构成双 System，由
    # SystemHeadMiddleware（src/system_head.py）在模型调用时合并进唯一
    # system 头——不动存储，undo / fork / GUI 转录显示均不受影响。
    vals = dict(target.values or {})
    msgs = list(vals.get("messages") or [])
    if fork_head_snapshot:
        msgs = _strip_dangling_tool_calls(msgs)
    # #118：继承主线第 N 轮（N = 保留消息中的 HumanMessage 计数，空会话 N=0）
    n_rounds = sum(1 for m in msgs if isinstance(m, HumanMessage))
    vals["messages"] = [boundary] + msgs
    try:
        agent.update_state(thread_config(new_tid), values=vals, as_node="model")
    except Exception:
        return "side 开侧边会话失败: 无法分叉当前会话历史", None

    # (#93) 临时侧线程标记：写 fork_meta 侧车（源线程 / terminal 检查点 /
    # 时间戳 / ephemeral=true）；无此能力的 checkpointer 静默跳过。
    _record_side_fork_meta(
        getattr(agent, "checkpointer", None),
        new_tid,
        thread_id,
        terminal_checkpoint_id,
        inherited_message_count=n_rounds,
    )

    # 只读由 side 成员身份驱动（plan_mode.effective_mode，对标 codex）：
    # 全局 mode 键不碰——主线模式全程不受 side 开/关影响。
    side_open(state, new_tid, thread_id)
    # #120 侧线程初始态显式分片：plan=Plan + 替我审批（proxy），不可更改。
    # 线程分片不继承主线；effective_mode 先判 side 成员已强制 plan，此分片
    # 为双保险。proxy 按线程键控（无登记即关），proxy_on 自动 yolo_off 互斥；
    # goals 按 thread_id 键控，侧线程无 goal 记录。
    from src.plan_mode import set_mode

    set_mode(state, "plan", new_tid)
    proxy_on(state, new_tid)
    return (
        f"已开 side 会话 {new_tid}（继承主线历史，只读；基于主线第 {n_rounds} 轮；"
        "主线模式不受影响；默认 Plan + 替我审批，不可更改）；"
        "/side close 返回主线（side 会话即删除，不留存）",
        new_tid,
    )


def close_side(agent, thread_id: str, state: dict) -> tuple[str, str | None]:
    """/side close 回主线：关闭 = 删除（side 是临时问一嘴，关了就没了）。

    side tid 调用 -> 删该 side、回 parent 主线（第三参 = parent，
    保证「删当前会话则新建」逻辑不误触发、不误删主线）；
    主线 tid 调用（#50 主线感知）-> 寻其登记的 side_child，有则删该 side 并
    留在主线（返回 (文案, 主线 tid)），无则拒绝。只读随成员移除解除；
    主线 mode 键全程未被改动（side 隔离，对标 codex）。
    返回 (文案, parent_tid | None)。
    """
    from src.permissions import (
        proxy_off,
        side_child,
        side_close,
        side_parent,
        yolo_off,
    )

    parent = side_parent(state, thread_id)
    if parent is None:
        # #50 主线感知：主线 tid 挂着 side 时 /side close = 删该 side 并留在主线
        child = side_child(state, thread_id)
        if child is None:
            return "当前不在 side 会话", None
        delete_session(agent, child, thread_id)
        side_close(state, child)
        # #120 关闭即焚：一并清除 side 线程权限分片（proxy/yolo），不留残留
        proxy_off(state, child)
        yolo_off(state, child)
        return f"已删除 side 会话并返回主线 {thread_id}", thread_id
    delete_session(agent, thread_id, parent)
    side_close(state, thread_id)
    # #120 关闭即焚：一并清除 side 线程权限分片（proxy/yolo），不留残留
    proxy_off(state, thread_id)
    yolo_off(state, thread_id)
    return f"已删除 side 会话并返回主线 {parent}", parent


def is_side_command(text: str) -> bool:
    """/side 族命令识别（#50 主 pane 防 adopt 守卫）：与 dispatch 同源
    （parts = text.split()，cmd = parts[0]，大小写敏感）。"""
    parts = text.split()
    return bool(parts) and parts[0] == "/side"


def side_parent_status(agent, parent_tid: str, state: dict) -> str:
    """主线状态标签（内核两态）：head.next 非空 -> 进行中/待审批；terminal -> 已结束。

    TUI/GUI 可叠加 gate.is_running 细化（可选增强，非契约）。
    """
    try:
        head = agent.get_state(thread_config(parent_tid))
    except Exception:
        return "主线状态未知"
    if head.next:
        return "主线进行中/待审批"
    return "主线已结束"


# 2026-11-20（方向 A 用户决策）：undo 撤区段含文件写工具时，成功返回串追加
# /snapshot + /rollback 回退指引行（纯提示，不自动回退文件——消息层回落路径语义不变，
# ADR-0005 经 #361 修订：自动快照可用时 /undo 主路径已含文件回退，不走本提示；
# execute 改文件不可靠，不计入命中）
_UNDO_FILE_TOOLS = {"write_file", "edit_file", "delete"}


def _undo_file_hint(messages, cut: int) -> str:
    """撤回区段（messages[cut:]）含文件修改工具调用 → 返回以换行开头的指引行；无命中返回 ''。"""
    names: set = set()
    for m in messages[cut:]:
        for tc in (getattr(m, "tool_calls", None) or []):
            nm = tc.get("name") if isinstance(tc, dict) else getattr(tc, "name", None)
            if nm in _UNDO_FILE_TOOLS:
                names.add(nm)
    if not names:
        return ""
    joined = "、".join(sorted(names))
    return (
        f"\n提示：撤回区段含文件修改工具（{joined}），文件未随之回退；"
        "需回退文件请先 /snapshot 再 /rollback <快照短id>（/snapshots 查清单）。"
    )


def undo(agent, thread_id: str, n: int = 1, root: Path | None = None) -> str:
    """#361 语义合并：/undo 一键回退。

    - 自动快照可用（snapshot.auto 开 且 该线程有快照行）→ **文件+会话对齐**回退到
      最近快照（= 上一回合初状态），并留下 undo 前备份（/redo 恢复；单层栈）。
    - 否则回落旧消息层撤回（仅消息层；文件不动）——配置关 / 非 git 项目 / 线程
      从无自动快照（老会话、sched-*、测试桩）时语义与 #361 前完全一致。

    消息层撤回（n 参数仅作用于该回落路径）：基于 live head 状态的外科式删除
    （RemoveMessage 写回 head，不带 as_node——head 保持终态 next=()，否则下一轮
    finalize_turn 会 fork 回 undo 前终态 checkpoint、被撤消息复活）。反复调用每次
    再撤一轮，撤到空白后返回「没有可撤回的消息」而非异常。

    返回契约（UI 判成败的唯一依据，两条路径一致）：成功 ⇔ 以「已撤回」开头；
    「没有可撤回的消息」= 空白无目标；其余文案（含「撤回失败」）= 失败。
    UI 仅在成功且 last_user_input 非空时回填输入框。
    """
    if snapshot_auto_enabled(root):
        if thread_id in _UNDO_LAYERS:
            return "本会话已回退到上一快照；/redo 恢复，或开始新回合后再 /undo"
        text = _undo_snapshot(agent, thread_id, root)
        if text is not None:
            return text
        # None = 无可用自动快照（非 git / 线程无记录 / 探测异常）→ 回落消息层
    return _undo_messages(agent, thread_id, n)


def _undo_messages(agent, thread_id: str, n: int = 1) -> str:
    """消息层撤回（#361 前 undo 原语义；无快照线程的回落路径）。"""
    from langchain_core.messages import HumanMessage, RemoveMessage

    head = agent.get_state(thread_config(thread_id))
    messages = (head.values or {}).get("messages") or []
    human_idxs = [i for i, m in enumerate(messages) if isinstance(m, HumanMessage)]
    if not human_idxs:
        return "没有可撤回的消息"
    clamped = n > len(human_idxs)
    n = max(1, min(n, len(human_idxs)))
    cut = human_idxs[-n]
    removals = [RemoveMessage(id=m.id) for m in messages[cut:] if getattr(m, "id", None)]
    if not removals:
        # 目标区段消息全部无 id（RemoveMessage 需 id 定位）：未做任何修改，报失败而非假成功
        return "撤回失败：消息缺少 id，无法定位（请 /delete-session 新开会话）"
    # 不带 as_node：head 保持终态（next=()）。若带 as_node="model"，head.next 变成
    # model 的后继（非终态），下一轮 finalize_turn 会 fork 回 undo 前终态 checkpoint，
    # 被撤消息复活进上下文（对标 codex：undo 后模型必须看不到已撤消息）
    agent.update_state(thread_config(thread_id), {"messages": removals})
    suffix = "（已超出，撤回至空白）" if clamped else ""
    return f"已撤回 {n} 条消息（仅消息层；文件未动；HITL 悬挂已作废）{suffix}{_undo_file_hint(messages, cut)}"


def _checkpoint_in_history(agent, thread_id: str, cid: str) -> bool:
    """#361: 目标 checkpoint 是否还在历史（GC 清理预检，防「文件回了、会话对不齐」）。

    探测异常 → True（不挡回退；update_state 处仍有兜底诊断）。历史受 checkpoint GC
    界限（execution.checkpoint_keep）约束，扫描有界。
    """
    try:
        for st in agent.get_state_history(thread_config(thread_id)):
            if ((st.config or {}).get("configurable") or {}).get("checkpoint_id") == cid:
                return True
        return False
    except Exception:  # noqa: BLE001
        return True


def _undo_backup_current(agent, thread_id: str, root: Path, head_cid: str) -> dict | str:
    """#361: /undo 阶段 2a——备份当前状态（undo-pre 行，/redo 恢复源）。

    返回行 dict = 成功；返回 str = 失败诊断（调用方直接作为结果返回，
    此时未做任何文件回退、会话未动）。
    """
    try:
        backup = time_travel.auto_snapshot(
            root, thread_id, head_cid, marker=time_travel.MARKER_UNDO_PRE
        )
    except time_travel.TrackedRuntimeFilesError as exc:
        return _tracked_runtime_text(exc, tail="未做文件回退；会话未动。")
    except time_travel.GitCommandError as exc:
        return (
            f"撤回失败：备份当前状态出错（git {exc.op}）：{_git_failure_first_line(exc)}；"
            "未做文件回退；会话未动。"
        )
    if backup is None:
        return "撤回失败：无法备份当前状态（仓库状态异常）；未做文件回退；会话未动。"
    return backup


def _undo_snapshot(agent, thread_id: str, root: Path | None = None) -> str | None:
    """#361: 文件+会话对齐回退到最近快照行（/undo 主路径）。

    返回 None = 无可用目标（调用方回落消息层）；否则返回以「已撤回」开头的文本
    或失败诊断（失败时不做半套回退：备份/文件/会话三步任一步失败即停并说明状态）。

    阶段 1（只读探测；fake agent / 无 config 属性等异常一律回落消息层）；
    阶段 2（变更）：备份当前状态（undo-pre 行）→ git reset --hard 目标 commit →
    update_state 把 head 移到目标 checkpoint 的 values（langgraph 1.2.16 实证：
    新 head 终态 next=()、source=update，undo-terminal 不变量保持）。
    """
    root = root or project_root()
    try:
        head = agent.get_state(thread_config(thread_id))
        head_cid = ((getattr(head, "config", None) or {}).get("configurable") or {}).get(
            "checkpoint_id"
        )
        if not head_cid:
            return None
        target = time_travel.latest_snapshot_row(
            root, thread_id, exclude_markers=(time_travel.MARKER_UNDO_PRE,)
        )
        if target is None or not target.get("commit_hash"):
            return None
        if not _checkpoint_in_history(agent, thread_id, target["checkpoint_id"]):
            return (
                f"撤回失败：目标快照 {checkpoint_short_id(target['checkpoint_id'])} 的 "
                "checkpoint 已被 GC 清理，无法对齐会话（未做任何变更）；"
                f"可用 /rollback {checkpoint_short_id(target['checkpoint_id'])} 仅回退文件，"
                "或 /history 选更近的边界点"
            )
    except Exception:  # noqa: BLE001 — 探测阶段异常 = 无可用快照路径，回落消息层
        return None

    # 阶段 2a：备份当前状态（/redo 恢复源；脏树 → commit，干净 → HEAD 边界行）
    backup = _undo_backup_current(agent, thread_id, root, head_cid)
    if isinstance(backup, str):
        return backup

    # 阶段 2b：文件回退（复用 /rollback 通道：git reset --hard，只 commit 不 push）
    try:
        time_travel.rollback_commit(root, target["commit_hash"])
    except time_travel.TrackedRuntimeFilesError as exc:
        return _tracked_runtime_text(exc, tail="未做文件回退；会话未动。")
    except time_travel.GitCommandError as exc:
        return (
            _rollback_git_failure_text(exc, target["checkpoint_id"], target["commit_hash"])
            + "\n会话未动；确认工作区后可重试 /undo。"
        )

    # 阶段 2c：会话对齐（head 移到目标 checkpoint 的 values；终态 next=()）
    try:
        agent.update_state(thread_config(thread_id, target["checkpoint_id"]), None)
    except Exception as exc:  # noqa: BLE001
        return (
            f"已回退文件到 {target['commit_hash'][:10]}，但会话对齐失败（{exc}）；"
            "可用 /replay 对齐会话（/redo 栈未建立，备份行仍在 /snapshots）。"
        )

    _UNDO_LAYERS[thread_id] = {"backup": backup, "target": target}
    return (
        f"已撤回 1 轮到快照 {checkpoint_short_id(target['checkpoint_id'])}"
        f"（commit {target['commit_hash'][:10]}）：文件+会话已对齐到该回合初状态，"
        "悬挂 HITL 已作废；/redo 恢复到撤回前"
    )


def redo(agent, thread_id: str, root: Path | None = None) -> str:
    """#361: 恢复上一次 /undo（文件+会话对齐回备份状态）。

    仅在本进程内 /undo 后、且该线程尚无新回合/手动快照时可用（_UNDO_LAYERS 单层
    栈；新回合开始 / 手动 /snapshot / 删除会话作废——用户继续前进，redo 语义失效）。
    重启不保留栈（备份行仍在 /snapshots 可查，但不可 /redo——深回退用 /rollback）。
    """
    layer = _UNDO_LAYERS.get(thread_id)
    if layer is None:
        return "没有可恢复的撤回（/redo 仅在 /undo 后、新回合开始前可用）"
    root = root or project_root()
    backup = layer["backup"]
    try:
        time_travel.rollback_commit(root, backup["commit_hash"])
    except time_travel.TrackedRuntimeFilesError as exc:
        return _tracked_runtime_text(exc, tail="未恢复文件；会话未动，可重试 /redo。")
    except time_travel.GitCommandError as exc:
        return (
            _rollback_git_failure_text(exc, backup["checkpoint_id"], backup["commit_hash"])
            + "\n会话未动；可重试 /redo。"
        )
    try:
        agent.update_state(thread_config(thread_id, backup["checkpoint_id"]), None)
    except Exception as exc:  # noqa: BLE001
        return (
            f"文件已恢复到 {backup['commit_hash'][:10]}，但会话对齐失败（{exc}）；"
            "可用 /replay 对齐会话（/redo 栈保留，可重试）。"
        )
    _UNDO_LAYERS.pop(thread_id, None)
    return f"已恢复到撤回前状态（commit {backup['commit_hash'][:10]}，文件+会话已对齐）"


# ---- #169: compact token 预算防护（compact prompt 自身超模型上下文限时的二级裁剪阶梯）----
_COMPACT_MSG_WINDOW = 200
_COMPACT_MIN_COUNT = 10
_COMPACT_TRUNC_STEPS = (600, 300, 150, 80, 40, 0)
_COMPACT_SAFETY_FACTOR = 0.9
_COMPACT_FALLBACK_LIMIT = 131072


def _compact_token_budget(permission_state: dict | None = None) -> int:
    """#169: compact prompt 的 token 预算 = context_limit × 0.9（未知/读配异常回落 131072）。

    经 src.config 模块属性惰性读取（调用时 import，测试可 monkeypatch 该属性）；
    任何异常回落默认限额，永不阻断 /compact。
    #427: permission_state 可选——dispatch /compact 路径传入走 _session_config
    （会话绑定读、不写回全局根）；其余调用方（GUI 自动压缩 / streaming）不传 = 裸读旧路径。
    """
    limit = 0
    try:
        limit = int(getattr(_session_config(permission_state), "context_limit", 0) or 0)
    except Exception:
        limit = 0
    if limit <= 0:
        limit = _COMPACT_FALLBACK_LIMIT
    return max(1, int(limit * _COMPACT_SAFETY_FACTOR))


def _select_compact_messages(messages, count, drop_tools=False):
    """#169: 取最近 count 条；drop_tools 先整体滤掉 ToolMessage 再取尾段。"""
    from langchain_core.messages import ToolMessage

    sel = messages
    if drop_tools:
        sel = [m for m in sel if not isinstance(m, ToolMessage)]
    return sel[-count:]


def _compact_message_tag(m) -> str:
    """#169: 行首角色标签（[用户] / [JARVIS](+调用工具) / [工具:名] / [系统] / [ClassName]）。"""
    from langchain_core.messages import (
        AIMessage,
        HumanMessage,
        SystemMessage,
        ToolMessage,
    )

    if isinstance(m, HumanMessage):
        return "[用户]"
    if isinstance(m, AIMessage):
        calls = getattr(m, "tool_calls", None) or []
        if calls:
            return "[JARVIS]（调用工具: " + "、".join(str(c.get("name", "?")) for c in calls) + "）"
        return "[JARVIS]"
    if isinstance(m, ToolMessage):
        return "[工具:%s]" % (getattr(m, "name", None) or "?")
    if isinstance(m, SystemMessage):
        return "[系统]"
    return "[%s]" % type(m).__name__


def _compact_build_lines(sel, content_text, trunc: int) -> list:
    """#169: 逐条生成压缩行。

    trunc > 0：超长截断并附原文长度标记（标记统计的是截断前 txt 长度）；
    trunc = 0：只留角色骨架（标签 + 省略号）。空结果/工具调用/空消息保留空位标记。
    """
    from langchain_core.messages import ToolMessage

    lines: list = []
    for m in sel:
        tag = _compact_message_tag(m)
        if trunc <= 0:
            lines.append(tag + " …")
            continue
        txt = content_text(getattr(m, "content", ""))
        if len(txt) > trunc:
            txt = txt[:trunc] + "…（截断，原文 %d 字符）" % len(txt)
        if txt:
            lines.append(tag + " " + txt)
        elif isinstance(m, ToolMessage):
            lines.append(tag + " （空结果）")
        elif getattr(m, "tool_calls", None):
            lines.append(tag + " （工具调用）")
        else:
            lines.append(tag + " （空消息）")
    return lines


def _compact_estimate_tokens(role: str, human_text: str) -> int:
    """#169: compact prompt 的近似 token 估算（与测试/fake 模型同一口径，chars_per_token=2.0）。"""
    from langchain_core.messages import HumanMessage, SystemMessage
    from langchain_core.messages.utils import count_tokens_approximately

    return count_tokens_approximately(
        [SystemMessage(role), HumanMessage(human_text)], chars_per_token=2.0
    )


def compact(  # noqa: C901
    agent, thread_id: str, guide: str | None = None, *, permission_state: dict | None = None
) -> str:
    """压缩当前会话历史为一条延续性摘要，写回 checkpointer（纯消息层；文件/Inbox 不动）。

    序列化最近 200 条消息为「[用户]/[JARVIS]/[工具:名]」行（单条截 600 字），模型生成
    ≤800 字中文摘要；成功后以 REMOVE_ALL_MESSAGES + SystemMessage 整表重写（与
    sanitize_history 同手法，随 checkpoint 持久化）。模型摘要为空 → 本地简摘兜底（消息层不动）；模型调用异常 → 返回解决指引，历史不动。
    guide 非空时追加用户倾向提示，压缩优先保留相关细节。
    #169: compact prompt 自身超模型上下文限时不再裸 400——调用前按 context_limit × 0.9
    估算 token 预算（未知/读配异常回落 131072），超预算走二级裁剪阶梯（丢工具结果 →
    条数减半至 10 → 截断 600/300/150/80/40 → 单条留骨架）；裁剪至骨架仍超限则跳过
    模型调用，返回明确失败文案（含 /delete-session 指引），历史未改动。
    #427: permission_state 可选透传 _compact_token_budget（dispatch /compact 传入 →
    预算读会话根配置）；其余调用方缺省 = 裸读旧路径。
    """
    from langchain_core.messages import (
        AIMessage,
        BaseMessage,
        HumanMessage,
        SystemMessage,
        ToolMessage,
    )
    from langgraph.graph.message import REMOVE_ALL_MESSAGES, RemoveMessage

    model = getattr(agent, "_jarvis_model", None)
    if model is None:
        return "无法压缩上下文：模型不可用"
    # #363: 杂务小模型（配置时压缩摘要优先走它；调用失败回落主模型——主模型失败仍走外层 except）
    small_model = getattr(agent, "_jarvis_small_model", None)
    head = agent.get_state(thread_config(thread_id))
    messages = (head.values or {}).get("messages") or []
    if len(messages) < 4:
        return f"消息太少（{len(messages)} 条；至少 4 条），无需压缩"

    def line_content(raw) -> str:
        c = raw
        if isinstance(c, list):
            parts = []
            for b in c:
                if isinstance(b, str):
                    parts.append(b)
                elif isinstance(b, dict) and b.get("type") == "text":
                    parts.append(str(b.get("text", "")))
            c = " ".join(p for p in parts if p)
        return str(c).strip()

    def content_text(m: BaseMessage) -> str:
        return line_content(getattr(m, "content", ""))

    role = (
        "你是 JARVIS 代理的会话压缩器。把用户消息里的对话历史压缩为一段不超过 800 字的中文"
        "延续性摘要（markdown 列表）。必须保留：目标与约束、已完成事项、当前进度、未决问题、可复用的文件路径/命令/参数。"
        "必须额外写明「未完成任务」一节：当前进行到哪一步、下一步具体做什么（可执行指令形态）。"
        "摘要之后代理将立即继续执行未完成任务，不得停下等待新指令。只输出摘要本身，不要附加任何其他文字。\n"
    )
    guide_part = ("用户提示（压缩时优先保留与该提示相关的细节）：%s\n" % guide) if guide else ""
    # #169: compact prompt 预算防护——超预算走二级裁剪阶梯
    # （丢工具结果 → 条数减半至 10 → 截断 600/300/150/80/40 → 单条留骨架）
    budget = _compact_token_budget(permission_state)
    count = _COMPACT_MSG_WINDOW
    step_idx = 0
    trunc = _COMPACT_TRUNC_STEPS[step_idx]
    drop_tools = False
    sel = _select_compact_messages(messages, count, drop_tools)
    while True:
        lines = _compact_build_lines(sel, line_content, trunc)
        trunc_part = "单条截断 %d 字" % trunc if trunc > 0 else "单条留骨架"
        drop_note = "，已丢弃工具结果" if drop_tools else ""
        human_text = (
            guide_part
            + "对话历史（最近 %d 条，%s%s）：\n" % (len(sel), trunc_part, drop_note)
            + "\n".join(lines)
        )
        est = _compact_estimate_tokens(role, human_text)
        if est <= budget:
            break
        if not drop_tools and any(isinstance(m, ToolMessage) for m in sel):
            drop_tools = True
            sel = _select_compact_messages(messages, count, drop_tools)
            continue
        if count > _COMPACT_MIN_COUNT:
            count = max(_COMPACT_MIN_COUNT, count // 2)
            sel = _select_compact_messages(messages, count, drop_tools)
            continue
        if step_idx + 1 < len(_COMPACT_TRUNC_STEPS):
            step_idx += 1
            trunc = _COMPACT_TRUNC_STEPS[step_idx]
            continue
        return (
            "上下文压缩失败（历史未改动）：compact prompt 超出 token 预算（估算 %d > 预算 %d），"
            "裁剪至骨架仍超限。\n"
            "解决指引：① 本会话历史过大，/compact 无法压回预算内——执行 /delete-session 开新会话；"
            "② 或调高 jarvis.json 的 context_limit 放宽预算。" % (est, budget)
        )

    summary = ""
    note = ""

    def _invoke_summary_model():
        """#363: 配置小模型时压缩摘要优先走它；调用失败 → warning + 回落主模型。"""
        msgs = [SystemMessage(role), HumanMessage(human_text)]
        if small_model is not None and small_model is not model:
            try:
                return small_model.invoke(msgs)
            except Exception:  # noqa: BLE001 - 小模型失败回落主模型；主模型失败外抛（外层 except 处理）
                logging.warning("#363 /compact 小模型摘要调用失败，回落主模型", exc_info=True)
        return model.invoke(msgs)

    try:
        resp = _invoke_summary_model()
        summary = content_text(resp).strip()
        if not summary:
            brief = []
            for m in messages[-30:]:
                if isinstance(m, HumanMessage):
                    label = "用户："
                elif isinstance(m, AIMessage):
                    label = "JARVIS："
                else:
                    label = "工具:%s" % (getattr(m, "name", "") or "")
                text = content_text(m)
                item = (label + " " + text) if text else label + "（空）"
                brief.append(item[:120])
            summary = "（本地简摘，模型未产出摘要）\n" + "\n".join(brief)
            note = "；模型未产出摘要，已用本地简摘兜底"
    except Exception as exc:
        raw = str(exc)
        first_line = (raw.splitlines() or [""])[0][:200]
        return (
            "上下文压缩失败（历史未改动）：%s: %s\n"
            "解决指引：① 网关偶发 400/超时——稍后重试 /compact；"
            "② 检查 .env 的 BASE_URL/API_KEY/MODEL_ID 是否与套餐匹配；"
            "③ 反复失败说明本会话 checkpoint 可能损坏——执行 /delete-session 或开新会话。"
            % (
                type(exc).__name__,
                first_line,
            )
        )
    # 不带 as_node：head 保持终态（next=()）。若带 as_node="model"，head.next 变成
    # 非终态，下一轮 finalize_turn 会 fork 回 compact 前终态 checkpoint，
    # 压缩被撤销、旧历史复活（与 undo 同一复活根因）
    agent.update_state(
        thread_config(thread_id),
        {
            "messages": [
                RemoveMessage(id=REMOVE_ALL_MESSAGES),
                SystemMessage("[上下文压缩]\n" + summary),
            ]
        },
    )
    return "已压缩上下文：原 %d 条消息 → 摘要 %d 字，旧历史已覆盖（仅消息层）%s" % (len(messages), len(summary), note)


def _git_failure_first_line(exc: time_travel.GitCommandError) -> str:
    """原始 git stderr 首行（截 300 字），嵌入失败诊断头。"""
    lines = (exc.stderr or "").strip().splitlines()
    return lines[0][:300] if lines else "(无 stderr)"


def _snapshot_git_failure_text(exc: time_travel.GitCommandError, cid: str) -> str:
    """/snapshot git 失败可行动诊断（#200）。

    git 步骤非原子：失败时工作区可能停在「已部分暂存」中间态，给出核对指引
    与疑似被锁文件 + 原始 stderr；不自动重试破坏性命令。
    """
    state_hint = {
        "add -A": "工作区未被 git 暂存（add 失败，后续未产生 commit）",
        "commit": "工作区可能已部分暂存（add 成功、commit 失败），用 git status 核对",
    }.get(exc.op, "用 git status 核对工作区状态")
    lines = [
        f"快照失败（git {exc.op} rc={exc.returncode}）: {_git_failure_first_line(exc)}",
        f"中间状态: {state_hint}",
    ]
    locked = exc.locked_files
    if locked:
        lines.append(f"疑似被锁文件: {', '.join(locked)}（关闭占用进程后重试）")
    lines.append(f"原始 git stderr: {(exc.stderr or '').strip()[:300]}")
    lines.append("git 失败不会自动重试；确认工作区干净后重跑 /snapshot。")
    return "\n".join(lines)


def _rollback_git_failure_text(
    exc: time_travel.GitCommandError, full_id: str, commit: str
) -> str:
    """/rollback git 失败可行动诊断（#200）。

    reset --hard 非原子：失败时工作区可能部分变更，预警 + 核对指引；调用方
    跳过后续 Inbox/Reports 还原（避免文件/会话 split-brain）；不自动重试。
    """
    lines = [
        f"回退失败（git reset --hard rc={exc.returncode}）: {_git_failure_first_line(exc)}",
        f"目标 commit {commit[:10]} 未对齐（checkpoint {full_id}）；工作区可能已部分变更（reset --hard 非原子），用 git status / /diff 核对",
    ]
    locked = exc.locked_files
    if locked:
        lines.append(
            f"疑似被锁文件: {', '.join(locked)}（关闭占用进程后重试 /rollback {full_id[:13]}）"
        )
    lines.append(f"原始 git stderr: {(exc.stderr or '').strip()[:300]}")
    lines.append("破坏性 reset 不会自动重试；本次跳过其余回退步骤（含 Inbox/Reports 还原）。")
    return "\n".join(lines)


def _tracked_runtime_text(
    exc: "time_travel.TrackedRuntimeFilesError", tail: str = ""
) -> str:
    """#216: git 已跟踪 JARVIS 运行时产物 → 诊断 + 手动处置指引。

    不自动删文件、不重写 git 历史；给出手动 git rm --cached 迁移步骤。
    """
    shown = ", ".join(exc.files[:5])
    more = f"（共 {len(exc.files)} 个）" if len(exc.files) > 5 else ""
    example = " ".join(exc.files[:3]) + (" ..." if len(exc.files) > 3 else "")
    lines = [
        f"操作中止：git 已跟踪 {len(exc.files)} 个 JARVIS 运行时产物: {shown}{more}",
        f"继续 {exc.op} 会覆盖活动库（checkpoint/mapping SQLite，Windows 文件锁冲突）；未删文件、未改 git 历史。",
        "手动处置（停止跟踪但保留文件）:",
        "  1. 关闭当前 JARVIS 应用（释放 SQLite 文件锁）",
        f"  2. git rm --cached 上述文件（可批量，如 git rm --cached {example}）",
        "  3. git commit（新提交，不重写历史）",
        "  4. 重跑原命令",
    ]
    if tail:
        lines.append(tail)
    return "\n".join(lines)


def snapshot(agent, thread_id: str, root: Path | None = None) -> str:
    # #361: 手动快照 = 用户新的主动作 → 作废 undo/redo 栈（redo 语义失效）
    invalidate_undo_layer(thread_id)
    state = agent.get_state(thread_config(thread_id))
    cid = state.config.get("configurable", {}).get("checkpoint_id")
    if not cid:
        return "快照失败: 无法确定当前 checkpoint"
    try:
        commit = time_travel.snapshot(root or project_root(), thread_id, cid)
    except time_travel.TrackedRuntimeFilesError as exc:
        # #216: 运行时产物已被跟踪 → 诊断 + 手动指引（不自动删/不改历史）
        return _tracked_runtime_text(exc, tail="确认工作区干净后重跑 /snapshot。")
    except time_travel.GitCommandError as exc:
        return _snapshot_git_failure_text(exc, cid)
    if commit is None:
        return "项目文件无变更，未产生快照"
    return f"已记录文件快照: checkpoint {cid} -> {commit}"


_MARKER_TAGS = {
    time_travel.MARKER_AUTO: "[自动]",
    time_travel.MARKER_UNDO_PRE: "[撤回前备份]",
}


def list_snapshots(root: Path | None = None) -> str:
    rows = time_travel.list_snapshots(root or project_root())
    if not rows:
        return "（暂无文件快照）"
    existing = time_travel.commits_existing(
        root or project_root(), [row[2] for row in rows]
    )
    lines = ["文件快照 (从旧到新):"]
    for i, (cid, tid, commit, ts, marker) in enumerate(rows):
        short_cid = checkpoint_short_id(cid)
        tag = _MARKER_TAGS.get(marker, "")
        line = f"  {i}. [{ts}]  commit {commit[:10]}  thread: {tid}  {short_cid}"
        if tag:
            line += f"  {tag}"
        if existing is not None and commit not in existing:
            line += "  ⚠ 该 commit 已不在 git 历史（GC 清理，/rollback 不可用）"
        lines.append(line)
    lines.append(
        "   → 用短 cid（前 13 位）即可 /rollback，如 /rollback "
        + checkpoint_short_id(rows[-1][0])
    )
    lines.append(
        "   → [自动]=回合边界自动快照（snapshot.auto）；/undo 一键回退到最近快照，/redo 恢复"
    )
    return "\n".join(lines)


def diff_review(file: str | None = None, root: Path | None = None) -> str:
    """Issue #110: /diff 会话文件变更审查——工作区 vs 最近一条快照行基线。

    基线 = 最新一条快照行（rows[-1]，从旧到新排序）：手动 /snapshot、回合边界
    自动快照（jarvis-auto，#361）与撤回前备份（jarvis-undo-pre）行均会成为基线；
    snapshot.auto 开启时回合边界自动建行，「无基线」态通常仅现于非 git 项目或
    首次快照前——此时返回指路文案引导先 /snapshot 建立基线。

    无参 = 文件级 M/A/D 清单（含未跟踪）；带文件 = 单文件 diff
    （复用 diff_view.aligned_diff 内核，零新 diff 逻辑）。
    """
    root = (root or project_root()).resolve()
    rows = time_travel.list_snapshots(root)
    if not rows:
        return "无 /snapshot 基线：请先 /snapshot 建立基线（项目目录需为 git 仓库），再 /diff 查看变更"
    baseline = rows[-1][2]
    if file is None:
        return _diff_file_list(root, baseline)
    return _diff_single_file(root, baseline, file)


def _diff_git(root: Path, *args: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def _diff_file_list(root: Path, baseline: str) -> str:
    proc = _diff_git(root, "diff", "--name-status", "-M", baseline)
    if proc.returncode != 0:
        return f"对比失败（git diff rc={proc.returncode}）: {proc.stderr.strip()[:200]}"
    entries: list[str] = []
    for line in proc.stdout.splitlines():
        cols = line.split("\t")
        if len(cols) < 2:
            continue
        status = cols[0]
        if len(cols) >= 3 and status[0] in ("R", "C"):
            entries.append(f"{status[0]}  {cols[1]} → {cols[2]}")
        else:
            entries.append(f"{status}  {cols[1]}")
    st_proc = _diff_git(root, "status", "--porcelain")
    entries.extend(
        f"A  {ln[3:].strip()}（未跟踪）" for ln in st_proc.stdout.splitlines() if ln.startswith("?? ")
    )
    if not entries:
        return f"工作区与基线 {baseline[:10]} 一致（无文件变更）\n用 /diff <file> 查看单文件 diff"
    lines = [f"文件级变更（相对基线 {baseline[:10]}，M=修改 A=新增 D=删除 R/C=重命名/复制）:"]
    lines.extend(entries)
    lines.append("用 /diff <file> 查看单文件 diff")
    return "\n".join(lines)


def _diff_resolve_rel(root: Path, file: str) -> str | None:
    """把文件路径映射到项目根相对路径；None = 超出项目根。"""
    p = Path(file)
    try:
        if p.is_absolute():
            rel = p.resolve().relative_to(root)
        else:
            rel = (root / p).resolve().relative_to(root)
    except (ValueError, OSError):
        return None
    return rel.as_posix()


def _diff_single_file(root: Path, baseline: str, file: str) -> str:
    rel_path = _diff_resolve_rel(root, file)
    if rel_path is None:
        return f"无法查看 {file}：超出项目根（{root.name}/）"
    if rel_path in ("", "."):
        return f"无法查看 {file}：不是一个文件"
    old_proc = _diff_git(root, "show", f"{baseline}:{rel_path}")
    old_text = old_proc.stdout if old_proc.returncode == 0 else ""
    try:
        new_text = (root / rel_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        new_text = ""
    if old_text == new_text:
        return f"单文件 diff: {rel_path}（基线 {baseline[:10]} → 工作区）\n（无差异）"
    return _diff_render_lines(baseline, rel_path, old_text, new_text)


def _diff_render_lines(baseline: str, rel_path: str, old_text: str, new_text: str) -> str:
    from src.gui import diff_view

    rows = diff_view.aligned_diff(old_text, new_text)
    out: list[str] = [f"单文件 diff: {rel_path}（基线 {baseline[:10]} → 工作区）"]
    ins = dels = mods = 0
    run = 0
    truncated = False

    def flush_run() -> None:
        nonlocal run
        if run:
            out.append(f"… {run} 未变更行")
            run = 0

    for mark, left, right in rows:
        if mark == " ":
            run += 1
            continue
        flush_run()
        if mark == "-":
            dels += 1
            out.append(f"- {left}")
        elif mark == "+":
            ins += 1
            out.append(f"+ {right}")
        elif mark == "~":
            mods += 1
            out.append(f"- {left}")
            out.append(f"+ {right}")
        elif mark == "…":
            truncated = True
            out.append("… (已截断，还有更多行)")
    flush_run()
    stat = f"增 {ins} 行 / 删 {dels} 行 / 改 {mods} 行"
    if truncated:
        stat += "（diff 已截断）"
    out.append(stat)
    return "\n".join(out)


def rollback(
    agent, thread_id: str, checkpoint_id: str, vault_path: Path | None = None, root: Path | None = None
) -> str:
    full_id, err = _rollback_resolve(agent, thread_id, checkpoint_id, root)
    if err is not None:
        return err

    lines: list[str] = []
    root = root or project_root()
    commit = time_travel.resolve_commit(root, full_id)
    if commit is None:
        lines.append(f"未找到 checkpoint {checkpoint_id} 的项目 git 快照（跳过项目文件回退）")
    else:
        try:
            time_travel.rollback_commit(root, commit)
        except time_travel.TrackedRuntimeFilesError as exc:
            # #216: 运行时产物已被跟踪 → reset --hard 未执行，诊断 + 手动指引
            return "\n".join(
                [
                    _tracked_runtime_text(exc),
                    "注意：会话层可用 /replay 对齐，但项目文件层本次未回退。",
                ]
            )
        except time_travel.GitCommandError as exc:
            # #200: git 失败 → 可行动诊断，并跳过后续 Inbox 还原（避免 split-brain）
            return "\n".join(
                [
                    _rollback_git_failure_text(exc, full_id, commit),
                    "注意：会话层可用 /replay 对齐，但项目文件层本次未回退。",
                ]
            )
        lines.append(f"已回退项目文件到 {commit}（checkpoint {full_id}）")

    if vault_path is not None:
        from src import inbox_snapshots

        actions = inbox_snapshots.restore_inbox_for_rollback(
            root, vault_path, agent, thread_id, full_id
        )
        if actions:
            lines.append("Inbox/Reports 还原:")
            for vp, action in actions:
                lines.append(f"  - {action} {vp}")
        else:
            lines.append("Inbox/Reports：该会话无需要还原的文件")

    lines.append("注意：可用 /replay 对齐会话状态。")
    return "\n".join(lines)


def current_permissions(permission_state: dict) -> dict:
    """把内存 permission_state 还原成 jarvis.json 的 permissions 配置 dict。

    state 结构: {"default": rule, "tools": {tool: rule}}；
    default 视为 "*" 键，tools 里与 default 相同的规则可省略（保持文件简洁）。
    heuristics 为 True 时带 "heuristics": true 键（False 省略，不吞用户配置）。
    """
    out: dict = {}
    default = permission_state["default"]
    if default != "ask":
        out["*"] = default
    for tool, rule in permission_state["tools"].items():
        if rule == default:
            continue
        out[tool] = rule
    if permission_state.get("heuristics"):
        out["heuristics"] = True
    return out


def always_approve(
    permission_state: dict,
    tool: str,
    args: dict | None = None,
    prefix: str | None = None,
    pattern: str | None = None,
) -> bool:
    """永久放行并持久化到 jarvis.json（always approve 入口，工单 03/04 + #362）。

    - pattern 非空（#362 模式学习）：用户确认的细粒度模式原样写入
      {模式: "allow"}（execute "git status *" / 文件工具 "src/**"），
      不做前缀改写；无效模式（空/通配开头）回落整工具；
    - execute 且带 args/prefix（无 pattern）：按命令前缀写回 "<prefix> *": allow
      （前缀未显式给定时由 args 的 command 提取，shell 包装两级剥离）；
    - 其余（含 args=None 的旧调用）：整工具 allow，行为与旧版一致。

    返回 True 表示已持久化；False 表示未持久化——工具不在 gated 列表、
    或 #362 打磨（裁定 3）模式与既有 deny 规则相交被拒存（回落仅本次放行，
    不落任何规则，见下方 deny_conflict 注释）。
    仅改 state + 写回 jarvis.json，无需重建 agent（运行时即生效）。
    """
    from src.approval_patterns import deny_conflict, validate_pattern_edit
    from src.permissions import (
        GATED_TOOLS,
        apply_permission_override,
        approve_pattern,
        approve_prefix,
        dump_permissions_json,
        extract_command_prefix,
    )
    from src.tool_call import command

    if tool not in GATED_TOOLS:
        return False
    if pattern:
        # #362：模式直通（前端已做 validate_pattern_edit；此处防御性复验，
        # 不通过则回落整工具——宁可宽不可错，且写入前用户已确认过原建议）。
        original = command(args) if tool == "execute" else (args or {}).get(
            "file_path", (args or {}).get("path", "")
        )
        if validate_pattern_edit(tool, pattern, str(original or "")):
            # #362 打磨（裁定 3）：deny 交集扫描（fail-safe 检出即拒存）——
            # fnmatch「最后匹配胜出」下，后存的 allow 模式会翻转先存的 deny
            # （deny 中间件与 when 谓词同 resolver 同步翻转）。冲突 → 不存该
            # 模式、回落仅本次放行（不落任何规则）+ 日志留痕；「全」整工具
            # 回落（prefix="*"/无 pattern）是显式逃生门，不走本扫描。
            rule = (permission_state.get("tools") or {}).get(
                tool, permission_state.get("default")
            )
            if deny_conflict(pattern, rule):
                logger.info(
                    "[permissions] deny 冲突拒存模式: %s %r ↔ 既有 deny 规则；"
                    "本次已放行（仅本次），未写入规则",
                    tool,
                    pattern,
                )
                return False
            approve_pattern(permission_state, tool, pattern)
        else:
            apply_permission_override(permission_state, tool, "allow")
    elif tool == "execute" and (args or prefix):
        p = prefix or (extract_command_prefix(command(args)) if args else None)
        if p and p != "*":
            approve_prefix(permission_state, p)
        else:
            apply_permission_override(permission_state, tool, "allow")
    else:
        apply_permission_override(permission_state, tool, "allow")
    dump_permissions_json(
        current_permissions(permission_state),
        _state_root(permission_state) / "jarvis.json",
    )
    return True


def permissions_command_text(permission_state: dict | None, raw_command: str) -> str:
    """#362 /permissions：列出已学模式 / 逐条删除（写回 jarvis.json，即时生效）。

    - 无参：清单（工具 + 模式 + 删除用法）；
    - ``/permissions del <tool> <pattern>``：删除一条模式键（state 即时生效 +
      jarvis.json 持久化；重启后 jarvis.json 不再含该键 = 删除持久）。
      模式含空格须加引号（shlex 解析，引号剥离）。
    """
    import shlex

    from src.permissions import dump_permissions_json, learned_patterns, revoke_pattern

    if permission_state is None:
        return "权限层未初始化，无法管理模式"
    parts = shlex.split(raw_command)
    if len(parts) >= 1 and parts[0] == "/permissions":
        if len(parts) == 1:
            patterns = learned_patterns(permission_state)
            if not patterns:
                return "还没有学到的放行模式（审批卡选「始终允许」即自动学习）"
            lines = ["已学到的放行模式（删除后该模式恢复逐次审批）:"]
            for tool, pattern in patterns:
                lines.append(f"  {tool}: {pattern}    （删除: /permissions del {tool} \"{pattern}\"）")
            return "\n".join(lines)
        if len(parts) >= 2 and parts[1] == "del":
            if len(parts) != 4:
                return "用法: /permissions del <tool> <pattern>（模式含空格请加引号）"
            tool, pattern = parts[2], parts[3]
            if not revoke_pattern(permission_state, tool, pattern):
                return f"未找到模式规则: {tool}: {pattern}（/permissions 查清单）"
            try:
                dump_permissions_json(
                    current_permissions(permission_state),
                    _state_root(permission_state) / "jarvis.json",
                )
            except OSError as exc:
                return f"模式已从内存删除，但 jarvis.json 写回失败: {exc}"
            return f"已删除 {tool}: {pattern}（该模式恢复逐次审批）"
        return "用法: /permissions（清单）| /permissions del <tool> <pattern>（删除一条）"
    return "用法: /permissions（清单）| /permissions del <tool> <pattern>（删除一条）"


def expand_use_command(config, text: str) -> tuple[str | None, str | None]:
    """#09: /use <skill> [说明] → (模型消息, 错误文本)，二者恰一非 None。

    manual-only skill 不在模型上下文，只能由用户触发；说明用 maxsplit=2 保留多 token。
    """
    from src.skill_discovery import build_skill_use_message

    parts = text.split(None, 2)
    if len(parts) < 2:
        return None, "用法: /use <skill> [说明]（/skills 查看可用 skill）"
    skill_name = parts[1]
    extra = parts[2].strip() if len(parts) == 3 else ""
    msg = build_skill_use_message(config, skill_name, extra)
    if msg is None:
        return None, f"未找到 skill「{skill_name}」或其 SKILL.md 不可读（/skills 查看可用）"
    return msg, None


def skills_report(config) -> str:
    """#09: /skills — 列出可用 skills（manual 打 [manual]，模型不会自动调用）。"""
    from src.skill_discovery import discover_skill_catalog

    skills = discover_skill_catalog(config)
    if not skills:
        return "未发现 SKILL.md（skill 需含 name/description frontmatter 的 SKILL.md）"
    lines = [f"可用 skills（{len(skills)}）:"]
    for skill in skills:
        tag = " [manual]" if skill.manual_only else ""
        desc = skill.description[:60] + ("…" if len(skill.description) > 60 else "")
        lines.append(f"  - {skill.name}{tag}: {desc or '(无 description)'}")
    lines.append("[manual] = 模型不会自动调用；用 /use <skill> [说明] 手动触发；/use 也可指定任意 skill")
    return "\n".join(lines)




def plugins_list_report(cfg) -> str:
    """#136: /plugins list — 列出已发现（生效）插件及载荷概况（重启生效）。"""
    from src.plugins import active_plugin_manifests, disabled_plugin_names

    kept, _warnings = active_plugin_manifests(cfg)
    disabled = disabled_plugin_names(getattr(cfg, "plugins", None))
    lines: list[str]
    if not kept:
        lines = ["无生效插件（三层发现目录为空或全部被 jarvis.json 禁用）"]
    else:
        lines = [f"生效插件（{len(kept)}）:"]
        for m in kept:
            servers = m.mcps.get("servers", {}) if isinstance(m.mcps, dict) else {}
            n_mcp = len(servers) if isinstance(servers, dict) else 0
            n_ag = len(m.agents) if isinstance(m.agents, dict) else 0
            lines.append(f"  - {m.name}（{m.layer} 层）  MCP×{n_mcp} 子代理×{n_ag} skills×{len(m.skills)}")
    if disabled:
        lines.append("已禁用（jarvis.json plugins.<name>.enabled=false）: " + "、".join(disabled))
    lines.append("插件变更重启生效；启停用 /plugins on <name> | /plugins off <name>")

    from src.marketplace import load_marketplace_index

    entries, _index_warnings = load_marketplace_index(cfg.project_root)
    if entries:
        plugins_dir = cfg.project_root / ".jarvis" / "plugins"
        installed = {p.name for p in plugins_dir.iterdir() if p.is_dir()} if plugins_dir.is_dir() else set()
        lines.append(f"marketplace 索引（{len(entries)} 条）:")
        for e in entries:
            state = "已安装" if e.name in installed else "未安装"
            lines.append(f"  - {e.name} [{e.source_type}] {state}")
    return "\n".join(lines)


def plugins_validate_report(cfg) -> str:
    """#136: /plugins validate — manifest fail-soft 校验结果（全部警告可见）。"""
    from src.plugins import active_plugin_manifests

    _kept, warnings = active_plugin_manifests(cfg)
    if not warnings:
        return "manifest 校验通过（无 fail-soft 警告）"
    lines = [f"manifest 校验：{len(warnings)} 条 fail-soft 警告（已隔离，不影响启动）:"]
    lines.extend(f"  - {w}" for w in warnings)
    return "\n".join(lines)


def plugins_toggle_text(cfg, name: str, enable: bool) -> str:
    """#136: /plugins on|off <name> — 写回项目级 jarvis.json plugins.<name>.enabled。"""
    from src.config import save_plugin_enabled
    from src.plugins import active_plugin_manifests

    section = getattr(cfg, "plugins", None)
    kept, _warnings = active_plugin_manifests(cfg)
    known = {m.name for m in kept}
    known |= set(section) if isinstance(section, dict) else set()
    try:
        target = save_plugin_enabled(cfg.project_root, name, enable)
    except Exception as exc:
        return f"写回失败: {exc}"
    note = "" if name in known else f"（提示: {name} 不在已发现插件清单，配置已写入，插件出现后生效）"
    verb = "已启用" if enable else "已禁用"
    val = "true" if enable else "false"
    return (f"{verb}插件 {name}: 已写 plugins.{name}.enabled={val} → {target}{note}\n"
            "重启生效（内存配置不自动刷新）")


def plugins_install_report(cfg, name: str, approve: bool) -> str:
    """#137: /plugins install <name> [--approve] — 从 marketplace 索引安装插件（纯文件）。

    索引 = {project_root}/.jarvis/plugins/marketplace.json（local/url/git 三种源）。
    网络源走 HITL 门（permissions.marketplace，默认 ask；--approve 或 allow 规则放行，
    deny 为地板）；local 源免门。安装先进系统临时 staging、通过 manifest 校验才落盘。
    """
    from src.marketplace import (
        install_marketplace_entry,
        load_marketplace_index,
        resolve_marketplace_entry,
    )

    entries, warnings = load_marketplace_index(cfg.project_root)
    if not entries:
        lines = ["无 marketplace 索引（.jarvis/plugins/marketplace.json，先创建）"]
        lines.extend(warnings)
        return "\n".join(lines)
    entry = resolve_marketplace_entry(entries, name)
    if entry is None:
        lines = ["未找到插件 " + name + "；可用: " + "、".join(e.name for e in entries)]
        lines.extend(warnings)
        return "\n".join(lines)
    result = install_marketplace_entry(
        cfg.project_root, entry, approve=approve,
        permissions=getattr(cfg, "permissions", None),
    )
    if result.ok:
        out = [result.message, "插件已安装，重启生效"]
        if result.manifest_warning:
            out.append(result.manifest_warning)
        return "\n".join(out)
    return result.message


def plugins_command(cfg, parts: list[str]) -> str:
    """#136/#137: /plugins [list|validate|on <name>|off <name>|install <name> [--approve]] — 插件管理（CLI 与 TUI 共用）。"""
    sub = parts[1].lower() if len(parts) > 1 else "list"
    if sub in ("", "list"):
        return plugins_list_report(cfg)
    if sub == "validate":
        return plugins_validate_report(cfg)
    if sub in ("on", "off"):
        if len(parts) != 3:
            return "用法: /plugins on <name> | /plugins off <name>"
        return plugins_toggle_text(cfg, parts[2], sub == "on")
    if sub == "install":
        rest = parts[2:]
        if len(rest) < 1 or (len(rest) == 2 and rest[1] != "--approve"):
            return "用法: /plugins install <name> [--approve]"
        return plugins_install_report(cfg, rest[0], len(rest) == 2)
    return "用法: /plugins [list | validate | on <name> | off <name> | install <name> [--approve]]"


def yolo_command_text(permission_state: dict | None, thread_id: str, raw_command: str) -> str:
    """tui-ux12: /yolo on | off | 裸查询——线程级 YOLO 开关（本会话免审批）。

    YOLO 只短路 permissions 层 _action_for_args 的 ask/deny 判定（hooks 亦 bypass）；
    vault 写保护、步数预算、doom-loop 拦截（拦本次 + 自动恢复）不受影响（正交性断言见 test_vault_guard）。
    幂等：重复 on/off 各回对应短文案；裸 /yolo 只查询不改状态。
    permission_state 为 None 时报错不崩。
    """
    from src.permissions import proxy_active, yolo_active, yolo_off, yolo_on

    if permission_state is None:
        return "YOLO 开关不可用（权限层未初始化）"
    parts = raw_command.split()
    arg = parts[1].lower() if len(parts) > 1 else ""
    active = yolo_active(permission_state, thread_id)
    if arg == "on":
        was_proxy = proxy_active(permission_state, thread_id)  # Issue #9：互斥，开 YOLO 自动关 proxy
        yolo_on(permission_state, thread_id)
        if active:
            return "YOLO 已开启（本会话免审批；vault 写保护、步数预算与 harness 拦截仍生效）"
        base = "YOLO 已开启：本会话所有动作免审批（vault 写保护与步数/harness 拦截仍生效，/yolo off 关闭）"
        return base + "，替我审批已随之关闭" if was_proxy else base
    if arg == "off":
        yolo_off(permission_state, thread_id)
        if active:
            return "YOLO 已关闭：恢复本会话原 permissions 规则"
        return "YOLO 已关闭（本会话）"
    if arg == "":
        return "YOLO 状态：本会话已开启" if active else "YOLO 状态：本会话已关闭"
    return "用法: /yolo on | /yolo off"


def _file_review_line(permission_state: dict) -> str:
    """#244: /proxy on 文案的文件工具审查态（与 permissions 门控同构）：
    state 无 PROXY_REVIEW_KEY 或 file_tools/enabled 关 → 关（原权限规则）；
    开 → 列每工具受信区。"""
    from src.permissions import PROXY_REVIEW_KEY

    cfg = permission_state.get(PROXY_REVIEW_KEY) or {}
    if not bool(cfg.get("file_tools")) or not bool(cfg.get("enabled", True)):
        return "文件工具审查=关（仍按原权限规则审批）"
    fr = cfg.get("file_trusted_roots") or {}

    def _zone(tool: str) -> str:
        toks = fr.get(tool) if isinstance(fr, dict) else None
        return "、".join(str(t) for t in toks) if toks else "未设区"

    return (
        "文件工具审查=开（受信区 write_file: %s / edit_file: %s / delete: %s；"
        "区外/递归删除/超大内容回落审批）"
        % (_zone("write_file"), _zone("edit_file"), _zone("delete"))
    )


def proxy_command_text(permission_state: dict | None, thread_id: str, raw_command: str) -> str:
    """#52: /proxy on | off | 裸查询——线程级替我审批开关（execute 三档判定 S/N/D）。

    对标 codex 的 auto-approval 升级语义：execute 走 #53 判定层三档——
    S（只读/安全）⚡ 静默放行；D（危险）⛔ 自动拦截（不弹窗，引导模型换方案）；
    N（中性）回落 HITL 审批卡（标 [代批]）。文件工具（write_file/edit_file/delete）
    #244 起缺省随 /proxy 进 AI 判定（file_tools 缺省开；区外/递归删除/超大内容
    地板命中回落审批；proxy.review.file_tools=false 可显式关闭）。
    与 YOLO 互斥：开 proxy 自动关 YOLO，反之亦然。
    幂等：重复 on/off 各回对应短文案；裸 /proxy 只查询不改状态。
    permission_state 为 None 时报错不崩。
    """
    from src.permissions import proxy_active, proxy_off, proxy_on, yolo_active

    if permission_state is None:
        return "替我审批开关不可用（权限层未初始化）"
    parts = raw_command.split()
    arg = parts[1].lower() if len(parts) > 1 else ""
    active = proxy_active(permission_state, thread_id)
    if arg == "on":
        was_yolo = yolo_active(permission_state, thread_id)  # Issue #9：互斥，开 proxy 自动关 YOLO
        proxy_on(permission_state, thread_id)
        if active:
            return "替我审批已开启（只读/安全 ⚡ 静默放行、危险 ⛔ 自动拦截、中性 [代批] 审批；/proxy off 关闭）"
        base = "替我审批已开启：只读/安全命令 ⚡ 静默放行、危险命令 ⛔ 自动拦截、中性命令 [代批] 弹窗审批；" + _file_review_line(permission_state) + "（仅当前会话，重启即关）"
        return base + "，YOLO 已随之关闭" if was_yolo else base
    if arg == "off":
        proxy_off(permission_state, thread_id)
        if active:
            return "替我审批已关闭：恢复本会话原 permissions 规则"
        return "替我审批已关闭（本会话）"
    if arg == "":
        if active:
            return "替我审批状态：本会话已开启｜" + _file_review_line(permission_state)
        return "替我审批状态：本会话已关闭"
    return "用法: /proxy on | /proxy off"


def proxy_log_text(
    permission_state: dict | None, thread_id: str, raw_command: str, *, rich: bool = False
) -> str:
    """#55: /proxy-log [n] — 代批查账（本线程 S/D/N 代批决策账本读取）。

    账本纯内存（不落 checkpoint、不进模型上下文），按 tid 分桶线程隔离；
    默认显示最近 20 条，参数 n 上限 200；rich=True 时 ⚡/⛔/[代批] 带色
    标记，cmd/rule/evidence/outcome 经 escape 防 markup 注入。
    """
    from src.permissions import proxy_ledger_entries

    parts = raw_command.split()
    arg = parts[1] if len(parts) > 1 else ""
    limit = 20
    if arg:
        if not arg.isdigit():
            return "用法: /proxy-log [n]（n = 显示条数，默认 20，上限 200）"
        limit = max(1, min(int(arg), 200))
    if permission_state is None:
        return "代批查账不可用（权限层未初始化）"
    entries = proxy_ledger_entries(permission_state, thread_id)
    if not entries:
        return "本会话未使用 /proxy（无代批记录）"
    tail = entries[-limit:]
    lines = [
        f"代批账本（共 {len(entries)} 条 · 显示最近 {len(tail)} 条 · 会话 {str(thread_id)[:13]}）："
    ]
    for entry in tail:
        tier = str(entry.get("tier") or "")
        cmd = str(entry.get("cmd") or "")
        rule = entry.get("rule")
        outcome = str(entry.get("outcome") or "")
        turn = entry.get("turn", 0)
        rule_text = f"（{rule}）" if rule else ""
        evidence = entry.get("evidence")  # #121 P1：可选命中规则标签
        ev_text = f"〔{evidence}〕" if evidence else ""
        if rich:
            from rich.markup import escape

            if tier == "S":
                marker = "[green]⚡[/]"
            elif tier == "D":
                marker = "[red]⛔[/]"
            else:
                marker = "[yellow][代批][/]"
            lines.append(f"#{turn} {marker} {escape(cmd)}{escape(rule_text)}{escape(ev_text)} → {escape(outcome)}")
        else:
            marker = "⚡" if tier == "S" else ("⛔" if tier == "D" else "[代批]")
            lines.append(f"#{turn} {marker} {cmd}{rule_text}{ev_text} → {outcome}")
    return "\n".join(lines)



_GOAL_USAGE = (
    "用法: /goal [--budget <额度|off>] [--timeout <时长|off>] <objective|@文件>"
    " | status | pause | resume | clear | edit <objective|@文件>"
    " | budget <500k|off> | timeout <2h|off> | confirm | history [序号]"
    "（@文件 = 从 UTF-8 文本文件读 objective，≤4000 字符；history = 目标历史查询）"
)
# #401: 创建路径前导 flag 解析（--budget/--timeout 必须带值；值非法 → invalid）
_GOAL_FLAG_RE = re.compile(r"\s*(--budget|--timeout)\s+(\S+)\s*")


def _goal_parse_flags(rest: str):
    """#401: 解析 /goal 创建路径的前导 --budget/--timeout flag（可组合、顺序不限）。

    返回 (token_budget, time_budget, 剩余文本, invalid)。flag 缺值/值非法 → invalid=True
    （调用方回用法提示，不写盘）；非前导位置的同名 token 视作 objective 字面文本。
    """
    from src import goals as g

    tb = None
    db = None
    invalid = False
    while True:
        m = _GOAL_FLAG_RE.match(rest)
        if m is None:
            break
        parsed = g.parse_budget_text(m.group(2)) if m.group(1) == "--budget" else g.parse_duration_text(m.group(2))
        if parsed is None:
            invalid = True
            break
        if m.group(1) == "--budget":
            tb = parsed
        else:
            db = parsed
        rest = rest[m.end() :]
    stripped = rest.strip()
    if stripped.startswith("--budget") or stripped.startswith("--timeout"):
        invalid = True  # flag 残留但模式未匹配（缺值/粘连段，如 --timeout 在尾）
    return tb, db, rest, invalid


def _goal_budget_adjust_run(goals_path: Path | None, thread_id: str, kind: str, value_text: str) -> str:
    """#401: /goal budget|timeout <值|off> 调整执行（goal_command_text 子命令分支共用）。

    非法值 → 用法提示（不写盘、目标不变）；无目标 → 指路新建；complete 终态 → 存储层文案；
    budget_limited 复活 → 「目标已复活」前缀（kick 层据此续跑）；仍耗尽 → 保持终态说明；
    其余成功 → 「预算已调整」前缀。复活/调整均保留已用计数（goal_adjust_budgets 契约）。
    """
    from src import goals as g

    parsed = g.parse_budget_text(value_text) if kind == "budget" else g.parse_duration_text(value_text)
    if parsed is None:
        return f"非法 {kind} 值 '{value_text}'；{_GOAL_USAGE}"
    kwargs = {"token_budget": parsed} if kind == "budget" else {"time_budget": parsed}
    try:
        goal, revived = g.goal_adjust_budgets(path=goals_path, thread_id=thread_id, **kwargs)
    except g.NoGoalError:
        return "本会话无目标，无需调整预算；新建 /goal <objective>"
    except g.GoalError as exc:
        return str(exc)
    if revived:
        return (
            f"目标已复活：'{goal.objective}'（预算已上调，已用保留 "
            f"{goal.turns_used} 回合 / tokens {goal.tokens_used}，自动续跑链重启，/goal status 查看）"
        )
    if goal.status == g.GOAL_BUDGET_LIMITED:
        return (
            f"预算已更新，但目标仍处终态（新预算 ≤ 已用，不复活）；"
            f"/goal clear 重建，或 /goal {kind} <更大值|off> 继续上调"
        )
    segs = []
    if goal.token_budget is not None:
        segs.append("token 额度 " + ("不限" if goal.token_budget == 0 else str(goal.token_budget)))
    if goal.time_budget is not None:
        segs.append("时间 " + ("不限" if goal.time_budget == 0 else g.format_duration(goal.time_budget)))
    return f"预算已调整：{'，'.join(segs)}（/goal status 查看）"


def _goal_budget_kick(goals_path: Path | None, thread_id: str, dispatch_text: str | None) -> str | None:
    """#401: /goal budget|timeout 调整后的链重启判定（goal_kick_prompt 共用）。

    dispatch_text 在 → 仅成功前缀（「目标已复活」/「预算已调整」）才 kick；
    直调面（None，GUI 等）按状态重算。kick 内容按调整后状态：已耗尽 → 收尾交接轮
    （budget_prompt，after_turn 消费 [目标预算耗尽] 前缀落终态）；否则 → 续跑轮。
    无目标/终态（complete 或仍耗尽的 budget_limited）→ None。
    """
    from src import goals as g

    if dispatch_text is not None and not (
        dispatch_text.startswith("目标已复活") or dispatch_text.startswith("预算已调整")
    ):
        return None
    goal = g.goal_status(path=goals_path, thread_id=thread_id)
    if goal is None or goal.status in g.TERMINAL_STATUSES:
        return None
    if g.goal_tokens_exhausted(goal) or g.goal_time_exhausted(goal):
        return g.budget_prompt(goal, goal.turns_used + 1)
    return g.continuation_prompt(goal, goal.turns_used + 1)


def _goal_audit_segment(goal) -> str:
    """#402: /goal status 审计尾注（无审计痕迹返回 ""；不改既有状态行结构）。

    待审计（active + 已申请无结论）/ FAIL（未达继续干）/ ERROR（人工确认指路）/
    终态目标的审计结论（PASS/PASS+NOTES/人工确认）。
    """
    from src import goals as g

    conclusion = str(getattr(goal, "audit_conclusion", None) or "")
    if goal.status == g.GOAL_ACTIVE and getattr(goal, "audit_requested_at", None) and not conclusion:
        return "｜待审计：complete 已申请（verify 逐条核对中）"
    if conclusion == "FAIL":
        return "｜审计未通过：verify 判定未达成（按未达条目继续，完成后重新 complete_goal）"
    if conclusion == "ERROR":
        return "｜审计异常：不自动放行不自动判失败（/goal confirm 人工确认）"
    if conclusion and goal.status in (g.GOAL_COMPLETE, g.GOAL_BUDGET_LIMITED):
        return f"｜审计结论：{conclusion}"
    return ""


def goal_text(thread_id: str, goals_path: Path | None = None) -> str:
    """#goal 03: goal 状态行：objective + 状态 + turns N/M（无 goal = 引导文案）。

    #401: budget_limited 状态标签区分 token/时间/回合耗尽（goal_budget_label）；
    token_budget/time_budget 任一非 None 时追加对应额度段（tokens N/M、时间 用/限）。
    #405: 有子代理记账数据（sub_tokens>0）时追加「｜构成 主代理 X + 子代理 Y」段。
    """
    from src import goals as g

    goal = g.goal_status(path=goals_path, thread_id=thread_id)
    if goal is None:
        return "本会话无目标（/goal <objective> 创建）"
    label = g.goal_budget_label(goal)
    tokens_seg = ""
    if goal.token_budget is not None:
        tokens_seg = " tokens " + str(goal.tokens_used) + "/" + ("∞" if goal.token_budget == 0 else str(goal.token_budget))
    time_seg = ""
    if goal.time_budget is not None:
        time_seg = (
            " 时间 "
            + g.format_duration(g.goal_active_seconds(goal))
            + "/"
            + ("∞" if goal.time_budget == 0 else g.format_duration(goal.time_budget))
        )
    line = f"目标 [{label}] {goal.turns_used}/{g.goal_max_turns_label(goal.max_turns)}{tokens_seg}{time_seg}：{goal.objective}"
    # #405: 主/子代理构成（有子代理记账数据才追加；纯主代理消耗零漂移）
    comp = g.goal_tokens_composition(goal)
    if comp:
        line += f"｜构成 {comp}"
    if goal.status == g.GOAL_COMPLETE and goal.audit_evidence:
        line += f"｜证据: {goal.audit_evidence}"
    # #402: 完成审计尾注（待审计 / FAIL / ERROR / 审计结论）
    line += _goal_audit_segment(goal)
    # #47: 待审批注记（源 B）——不指路 /goal resume（该线程下条消息自动续跑），与 last_stop_reason 互斥
    if goal.status == g.GOAL_ACTIVE and getattr(goal, "pending_approval", False):
        line += "｜待审批：该轮以审批未决收尾，该线程下条消息自动续跑"
    # #27: blocked 态同样带「已停」尾注（/goal status 状态行显示阻断原因 + resume 手柄）
    # #406: paused 态（harness 自动暂停：#66 拦截 / #406 无进展）同带「已停」尾注——
    # 状态行写明触发原因（Issue #406「状态行与通知写明触发原因」）；手动 pause 无
    # stop_reason → 尾注不渲染（既有行为不变）
    if goal.status in (g.GOAL_ACTIVE, g.GOAL_BLOCKED, g.GOAL_PAUSED) and getattr(
        goal, "last_stop_reason", None
    ):
        line += f"｜已停：{goal.last_stop_reason}（/goal resume 重启）"
    # #404: 最新进度汇报（稳定单行格式带时间戳；GUI 目标卡片待 #400 合入后接线，先做 /goal status 显示）
    progress = getattr(goal, "progress", None)
    if isinstance(progress, str) and progress.strip():
        line += "｜进度: " + progress.strip()
    return line


# ---------------------------------------------------------------- #407 目标历史查询展示
_GOAL_HISTORY_SUMMARY_CHARS = 60
_GOAL_ENDED_CN = {"complete": "已完成", "budget_limited": "预算耗尽", "clear": "手动清除"}


def _goal_hist_int(entry: dict, key: str) -> int:
    """历史条目容错 int 读取（损坏/缺失 → 0）。"""
    try:
        return int(entry.get(key, 0) or 0)
    except (TypeError, ValueError):
        return 0


def _goal_history_time(value) -> str:
    """ISO 时间戳 → 紧凑展示（MM-DD HH:MM，存储为 UTC）；缺失/损坏 → '未知'/原样。"""
    if not isinstance(value, str) or not value:
        return "未知"
    try:
        return datetime.fromisoformat(value).strftime("%m-%d %H:%M")
    except ValueError:
        return value


def _goal_history_label(entry: dict) -> str:
    """条目终止标签：ended_by 中文 + clear 非终态附原状态（如「手动清除（原进行中）」）。"""
    from src import goals as g

    ended_by = str(entry.get("ended_by", ""))
    status = str(entry.get("status", ""))
    label = _GOAL_ENDED_CN.get(ended_by, ended_by or status or "未知")
    if ended_by == "clear" and status not in g.TERMINAL_STATUSES:
        label += "（原" + g.GOAL_STATUS_CN.get(status, status) + "）"
    return label


def _goal_history_summary_line(index: int, entry: dict) -> str:
    """历史摘要行（/goal history 列表）：#序号 [终止标签] objective 截断（用量 + 结束时间）。"""
    from src import goals as g

    obj = " ".join(str(entry.get("objective", "")).split())
    if len(obj) > _GOAL_HISTORY_SUMMARY_CHARS:
        obj = obj[:_GOAL_HISTORY_SUMMARY_CHARS] + "…"
    turns = f"{_goal_hist_int(entry, 'turns_used')}/{g.goal_max_turns_label(_goal_hist_int(entry, 'max_turns'))}"
    return (
        f"#{index} [{_goal_history_label(entry)}] {obj}"
        f"（回合 {turns} · tokens {_goal_hist_int(entry, 'tokens_used')}"
        f" · 耗时 {g.format_duration(_goal_hist_int(entry, 'active_seconds'))}"
        f" · 结束 {_goal_history_time(entry.get('ended_at'))}）"
    )


def _goal_history_detail(index: int, total: int, entry: dict) -> str:
    """历史详情块（/goal history <n>）：objective 全文 + 用量 + 起止时间 + 审计（有则显示）。"""
    from src import goals as g

    lines = [
        f"目标历史 #{index}/{total} [{_goal_history_label(entry)}]（goal_id {_goal_hist_int(entry, 'goal_id')}）",
        "objective：",
        str(entry.get("objective", "")) or "（空）",
        "回合 {0}/{1} | tokens {2} | 活动耗时 {3}".format(
            _goal_hist_int(entry, "turns_used"),
            g.goal_max_turns_label(_goal_hist_int(entry, "max_turns")),
            _goal_hist_int(entry, "tokens_used"),
            g.format_duration(_goal_hist_int(entry, "active_seconds")),
        ),
        "开始 {0} | 结束 {1}".format(
            _goal_history_time(entry.get("started_at")), _goal_history_time(entry.get("ended_at"))
        ),
    ]
    evidence = entry.get("audit_evidence")
    if isinstance(evidence, str) and evidence.strip():
        lines.append("审计证据：" + evidence.strip())
    conclusion = entry.get("audit_conclusion")
    if isinstance(conclusion, str) and conclusion.strip():
        lines.append("审计结论：" + conclusion.strip())
    return "\n".join(lines)


def goal_history_text(thread_id: str, goals_path: Path | None = None, arg: str = "") -> str:
    """#407: /goal history [序号]——目标历史查询（只读；序号 1 起、旧→新）。

    无参 = 摘要列表（每条一行）；序号 = 详情块；非法序号/越界 → 指路文案。
    历史为空（含旧 goals.json 无历史键）→ 引导文案。
    """
    from src import goals as g

    entries = g.goal_history(path=goals_path, thread_id=thread_id)
    if not entries:
        return "本会话暂无目标历史（目标 完成/预算耗尽/清除 时自动记录，最多保留最近 20 条；/goal history）"
    if not arg:
        lines = [f"目标历史（{len(entries)} 条，旧→新；/goal history <序号> 查看详情）："]
        lines.extend(_goal_history_summary_line(i, e) for i, e in enumerate(entries, 1))
        return "\n".join(lines)
    try:
        n = int(arg)
    except ValueError:
        return f"非法序号 '{arg}'；/goal history 看列表，/goal history <序号> 看详情（1–{len(entries)}）"
    if n < 1 or n > len(entries):
        return f"序号越界（1–{len(entries)}）；/goal history 看列表"
    return _goal_history_detail(n, len(entries), entries[n - 1])


def _goal_terminal_hint(thread_id: str, goals_path: Path | None = None, action: str = "") -> str:
    """#33 起 pause/resume/edit 被拒的统一文案：指路 clear 重建（create 终态已自动关旧建新，不走此处）。"""
    from src import goals as g

    goal = g.goal_status(path=goals_path, thread_id=thread_id)
    label = g.GOAL_STATUS_CN.get(goal.status, goal.status) if goal else "终态"
    verb = {"pause": "暂停", "resume": "恢复", "edit": "变更"}.get(action, "操作")
    return f"目标已终态（{label}），不可{verb}；/goal clear 清除后可新建"


# #407: @文件 objective 读入（/goal @文件 与 /goal edit @文件 共用）
_GOAL_FILE_MAX_CHARS = 4000
_DRIVE_PATH_RE = re.compile(r"^[a-zA-Z]:")


def _goal_read_file_text(candidate: Path) -> tuple[str, str | None]:
    """UTF-8 读文本文件；缺失/目录/非 UTF-8/读失败 → ("", 提示文案)（调用方保证目标未变更）。"""
    try:
        return candidate.read_text(encoding="utf-8"), None
    except FileNotFoundError:
        return "", f"文件不存在：{candidate}；目标未变更"
    except IsADirectoryError:
        return "", f"{candidate} 是目录不是文件；目标未变更"
    except UnicodeDecodeError:
        return "", f"文件不是 UTF-8 编码：{candidate}；目标未变更"
    except OSError as exc:
        return "", f"读取文件失败（{exc}）：{candidate}；目标未变更"


def _goal_file_is_absolute(path_text: str) -> bool:
    """#407/#418：@文件路径是否「绝对」= Windows 盘符形态（^[a-zA-Z]:）**或**平台原生
    绝对路径（POSIX 上 / 前缀；Windows 上 / 前缀非原生绝对、走相对分支落项目根）。

    独立 seam：探针/测试可替换为其他平台语义做跨平台推演（CI Linux 红回归，
    run 53236770534——此前只认盘符，POSIX 绝对路径被剥前导 / 拼项目根 → 前缀重复）。
    """
    return bool(_DRIVE_PATH_RE.match(path_text)) or Path(path_text).is_absolute()


def _goal_resolve_candidate(path_text: str, validated: str, root: Path | None = None) -> Path:
    """#407：@文件路径 → 候选 Path（path_policy 门已过，.. 与 ~ 已拦截）。

    - 绝对路径（盘符 / 平台原生绝对）原样解析——#10「绝对路径按原样解析」契约；
    - 相对路径与 Windows 下非原生绝对的 / 前缀路径：以项目根为基准（/dir/file 约定同源）。
    """
    if _goal_file_is_absolute(path_text):
        return Path(path_text)
    return (root or project_root()) / validated.lstrip("/")


def _goal_objective_from_file(text: str, root: Path | None = None) -> tuple[str, str | None]:
    """#407: "@<路径>" → (文件内容 strip 后, None)；失败 → ("", 提示文案)（目标保持不变）。

    - 路径门 = path_policy.validate_path（拒绝 .. 与 ~；#10 trusted-local 同款语义）；
      绝对路径原样解析、相对路径落项目根（见 _goal_resolve_candidate / #418 修复）。
    - 内容 UTF-8 读取；strip 后为空 / 超 _GOAL_FILE_MAX_CHARS → 提示（不静默截断）。
    """
    from src import path_policy

    path_text = text[1:].strip()
    if not path_text:
        return "", "请在 @ 后给出文件路径（例：/goal @notes/goal.txt）"
    try:
        validated = path_policy.validate_path(path_text)
    except ValueError:
        return "", f"路径 '{path_text}' 不合法（不允许 .. 与 ~）；目标未变更"
    candidate = _goal_resolve_candidate(path_text, validated, root)
    content, err = _goal_read_file_text(candidate)
    if err:
        return "", err
    obj = content.strip()
    if not obj:
        return "", f"文件内容为空：{candidate}；目标未变更"
    if len(obj) > _GOAL_FILE_MAX_CHARS:
        return "", (
            f"objective {len(obj)} 字符，超过 {_GOAL_FILE_MAX_CHARS} 字符上限；"
            f"请删减 {candidate} 内容后重试（不静默截断）；目标未变更"
        )
    return obj, None


def _goal_edit_objective(raw_command: str) -> str:
    """#29: /goal edit <objective> 的 objective 解析（goal_command_text 与 goal_kick_prompt 共用，防两处漂移）。

    裸 "/goal edit"（rest 恰为 edit）→ ""（调用方回用法提示 / 不 kick）；
    否则取 edit 之后的剩余（rest[4:]）：双空格 "/goal  edit x" 亦不炸；
    objective 首词恰为 edit（"/goal edit edit the docs"）时整体即新 objective。
    """
    rest = raw_command[len("/goal"):].strip()
    return "" if rest.lower() == "edit" else rest[4:].strip()


def _goal_confirm_note(raw_command: str) -> str:
    """#402: /goal confirm 的可选备注解析（"confirm" 之后剩余；裸 /goal confirm → ""）。"""
    rest = raw_command[len("/goal"):].strip()
    parts = rest.split(None, 1)
    return parts[1].strip() if len(parts) > 1 else ""


def _goal_confirm_run(goals_path: Path | None, thread_id: str, note: str = "") -> str:
    """#402 /goal confirm——人类 override 手动确认完成（审计异常/超时兜底，不经 verify）。

    记录为人工确认（audit_conclusion=人工确认，备注入 audit_details）；无目标 → 指路
    新建；终态 → 指路 clear；成功后自动续跑链关闭（终态）。"""
    from src import goals as g
    from src.goal_audit import AUDIT_CONCLUSION_MANUAL

    evidence = "人工确认（/goal confirm）" + ("：" + note if note else "")
    try:
        done = g.goal_complete(
            path=goals_path,
            thread_id=thread_id,
            audit_evidence=evidence,
            audit_conclusion=AUDIT_CONCLUSION_MANUAL,
            audit_details=note or None,
        )
    except g.NoGoalError:
        return "本会话无目标，无需确认；新建 /goal <objective>"
    except g.TerminalGoalError:
        return _goal_terminal_hint(thread_id, goals_path, "confirm")
    except g.GoalError as exc:
        return str(exc)
    return (
        f"目标已人工确认完成（#{done.goal_id}）：'{done.objective}'"
        "（记录为人工确认；自动续跑链关闭）"
    )


class GoalChangeConfirm:
    """#34: 非终态目标（active/paused/blocked 经动态 TERMINAL_STATUSES 自动覆盖，#27）
    /goal <新 objective> 的确认面接口：确认 → 路由 #29 /goal edit 同 seam 原地变更；
    取消 / 无确认面（未注入回调 / 回调崩溃）→ fail-closed 保留旧目标 + 指路文案（#33 基线）。

    - ``ask`` 回调可选：``(old_objective, new_objective) -> bool``；异常 → False（fail-safe=保留）。
    - 缓存键 = (thread_id, new_objective.strip())；同一确认面对同一新目标只问一次（幂等）。
    - kick 层不持只读状态——按 dispatch 文案前缀判别 kick 种类（见 goal_kick_prompt）。
    """

    def __init__(self, ask: Callable[[str, str], bool] | None = None) -> None:
        self._ask = ask
        self._cache: dict[tuple[str, str], bool] = {}

    def ask(self, thread_id: str, old_objective: str, new_objective: str) -> bool:
        key = (thread_id, new_objective.strip())
        if key in self._cache:
            return self._cache[key]
        result = False
        if self._ask is not None:
            try:
                result = bool(self._ask(old_objective, new_objective))
            except Exception:
                result = False
        self._cache[key] = result
        return result


def _goal_edit_run(goals_path: Path | None, thread_id: str, objective: str) -> str:
    """#29 /goal edit 同 seam 执行（/goal edit 子命令与 #34 确认变更后共用，不字符串重解析）：
    在途目标 objective 原地变更（版本+1、状态/turns 保留）；无目标 → 指路新建；
    终态 → 指路 clear；存储层其余错误 → 原样文案。"""
    from src import goals as g

    try:
        edited = g.goal_edit(path=goals_path, thread_id=thread_id, objective=objective)
    except g.NoGoalError:
        return "本会话无目标，无需变更；新建 /goal <objective>"
    except g.TerminalGoalError:
        return _goal_terminal_hint(thread_id, goals_path, "edit")
    except g.GoalError as exc:
        return str(exc)
    label = g.GOAL_STATUS_CN.get(edited.status, edited.status)
    return (
        f"目标已变更：'{edited.objective}'（版本 {edited.goal_id}，状态'{label}'、"
        f"{edited.turns_used}/{g.goal_max_turns_label(edited.max_turns)} 回合保留；/goal status 查看）"
    )


def goal_command_text(  # noqa: C901
    thread_id: str,
    raw_command: str,
    goals_path: Path | None = None,
    goal_confirm: GoalChangeConfirm | None = None,
    root: Path | None = None,
    *,
    permission_state: dict | None = None,
) -> str:
    """#goal 03: /goal <objective>|status|pause|resume|clear|edit <objective>——线程级持久目标（goals.json 跨重启持久）。

    四态幂等文案（yolo 先例）：子命令按状态回短文案；pause/resume 在终态显式报错指路 clear；
    goal_id 墓碑序列由存储层透明维护（命令层不传 expected_goal_id）。
    裸 /goal = status 查询；第二 token 恰为 status/pause/resume/clear/edit 才视作子命令，
    其余一律视作 objective（可多词句）。set 的 max_turns 取 jarvis.json goals.max_turns。
    #29: /goal edit <objective> = 在途目标 objective 原地变更（版本+1、状态保留）；
    终态拒绝指路 clear 重建，无目标/裸 edit 不写盘。
    #33: create 遇终态（complete/budget_limited）自动关旧建新（int 墓碑保留 goal_id 序列）并 kick 新目标；
    在途（active/paused）维持拒绝并指路 /goal edit（#33 基线）。
    #34: 非终态（动态 TERMINAL_STATUSES）/goal <新> 走 goal_confirm 确认面——
    确认 → _goal_edit_run 同 seam 原地变更；取消 / 无确认面 / 同 objective 短路
    → 保留旧目标 + 指路文案（fail-closed，#33 基线文案不变）。
    #402: /goal confirm = 人类 override 手动确认完成（审计异常/超时兜底，记录为
    人工确认；可选备注入 audit_details；无续跑 kick）。
    """
    from src import goals as g

    parts = raw_command.split()
    sub = ""
    if len(parts) == 2 and parts[1].lower() in ("status", "pause", "resume", "clear"):
        sub = parts[1].lower()
    if sub == "status" or len(parts) < 2:
        return goal_text(thread_id, goals_path)
    second = parts[1].lower() if len(parts) >= 2 else ""
    if second == "history":
        # #407: /goal history [序号]——只读历史查询（序号 1 起、旧→新）；>3 段 → 用法提示
        if len(parts) > 3:
            return _GOAL_USAGE
        return goal_history_text(thread_id, goals_path, parts[2] if len(parts) == 3 else "")
    if second == "edit":
        # #29: /goal edit <新 objective>——在途目标原地变更。second = 裸第二 token
        # （区别于 sub：sub 限 len==2 且命中子命令表，edit 不在其中故须裸取第二 token）。
        # #407: objective 以 @ 开头 → 从 UTF-8 文件读入（≤4000 字符；失败提示、目标不变）。
        new_objective = _goal_edit_objective(raw_command)
        if not new_objective:
            return _GOAL_USAGE
        if new_objective.startswith("@"):
            new_objective, file_err = _goal_objective_from_file(new_objective, root)
            if file_err:
                return file_err
        return _goal_edit_run(goals_path, thread_id, new_objective)
    if second in ("budget", "timeout"):
        # #401: /goal budget|timeout <值|off>——非恰 3 段（裸缺值/多参歧义）一律用法提示不写盘
        if len(parts) != 3:
            return _GOAL_USAGE
        return _goal_budget_adjust_run(goals_path, thread_id, second, parts[2])
    if second == "confirm":
        # #402: 人类 override——手动确认完成（审计异常/超时兜底；记录为人工确认）。
        # 可选备注：/goal confirm <备注>（入 audit_details）。
        return _goal_confirm_run(goals_path, thread_id, _goal_confirm_note(raw_command))
    if sub == "pause":
        try:
            paused = g.goal_pause(path=goals_path, thread_id=thread_id)
        except g.NoGoalError:
            return "本会话无目标，无需暂停"
        except g.TerminalGoalError:
            return _goal_terminal_hint(thread_id, goals_path, "pause")
        except g.GoalError as exc:  # 已暂停 → 存储层幂等文案
            return str(exc)
        return f"目标已暂停：'{paused.objective}'（{paused.turns_used}/{g.goal_max_turns_label(paused.max_turns)}，/goal resume 继续）"
    if sub == "resume":
        pre = g.goal_status(path=goals_path, thread_id=thread_id)
        try:
            resumed = g.goal_resume(path=goals_path, thread_id=thread_id)
        except g.NoGoalError:
            return "本会话无目标，无需恢复"
        except g.TerminalGoalError:
            return _goal_terminal_hint(thread_id, goals_path, "resume")
        except g.GoalError:
            # 已 active：链可能已断（零工具轮等）→ 给重启文案；预算耗尽等仍走原存储层文案
            cur = g.goal_status(path=goals_path, thread_id=thread_id)
            if (
                cur is not None
                and cur.status == g.GOAL_ACTIVE
                and not g.goal_turns_exhausted(cur)
            ):
                return (
                    f"目标已 active（{cur.turns_used}/{g.goal_max_turns_label(cur.max_turns)}），重新开跑目标「{cur.objective}」（自动续跑链重启，/goal status 查看）"
                )
            return "goal 已 active，无需 resume"
        if pre is not None and pre.status == g.GOAL_BLOCKED:
            # #27: 自 blocked 重启 → 显式说明触发计数已清零（阻断链全量重启）
            return (
                f"目标已重启：'{resumed.objective}'（{resumed.turns_used}/{g.goal_max_turns_label(resumed.max_turns)}，"
                "阻断计数已清零，自动续跑链重启）"
            )
        return f"目标已恢复：'{resumed.objective}'（{resumed.turns_used}/{g.goal_max_turns_label(resumed.max_turns)}，继续自动续跑）"
    if sub == "clear":
        try:
            cleared = g.goal_clear(path=goals_path, thread_id=thread_id)
        except g.NoGoalError:
            return "本会话无目标，无需清除"
        return f"目标已清除（{g.GOAL_STATUS_CN.get(cleared.status, cleared.status)}）：'{cleared.objective}'——/goal 可新建"
    flag_budget, flag_timeout, rest, flag_invalid = _goal_parse_flags(raw_command[len("/goal"):])
    if flag_invalid:
        return _GOAL_USAGE
    objective = rest.strip()
    # #407: objective 以 @ 开头 → 从 UTF-8 文件读入（≤4000 字符；失败提示、不写盘）
    if objective.startswith("@"):
        objective, file_err = _goal_objective_from_file(objective, root)
        if file_err:
            return file_err
    if not objective:
        return _GOAL_USAGE
    # #427: 仅 create 分支懒读配置（其余子命令零配置依赖）；会话绑定读、不写回全局根。
    cfg = _session_config(permission_state)
    max_turns = cfg.goals_max_turns
    # #401: --budget flag 优先于 jarvis.json goals.token_budget（off=0 亦覆盖）；无 flag → 配置缺省。
    # 时间预算无配置缺省，仅 flag / /goal timeout 显式指定。
    token_budget = flag_budget if flag_budget is not None else cfg.goals_token_budget
    time_budget = flag_timeout
    try:
        goal = g.goal_set(
            path=goals_path,
            thread_id=thread_id,
            objective=objective,
            max_turns=max_turns,
            token_budget=token_budget,
            time_budget=time_budget,
        )
    except g.GoalExistsError:
        cur = g.goal_status(path=goals_path, thread_id=thread_id)
        if cur is None:
            # fail-closed：记录不可用（并发变更/墓碑）不新建，指路 clear
            return "旧目标记录不可用（并发变更或墓碑）；请先 /goal clear 再 /goal <objective>"
        label = g.GOAL_STATUS_CN.get(cur.status, cur.status)
        # 同 objective 短路：无实质变更 → 不弹确认、不写盘（幂等）
        if cur.objective == objective:
            return f"目标已存在（{label}：'{cur.objective}'）；/goal edit 变更目标，/goal clear 替换"
        if goal_confirm is not None and goal_confirm.ask(thread_id, cur.objective, objective):
            # 确认 → #29 /goal edit 同 seam（状态/turns/预算全保留）
            return _goal_edit_run(goals_path, thread_id, objective)
        # 取消 / 无确认面 → 保留旧目标 + 指路文案（#33 基线文案不变）
        return f"目标已存在（{label}：'{cur.objective}'）；/goal edit 变更目标，/goal clear 替换"
    except g.TerminalGoalError:
        # #33: 终态 = 自动关旧建新（int 墓碑保留 goal_id 序列，无需手动 clear）；
        # 存储层契约：TerminalGoalError 时记录必为终态 dict（old 非 None）；clear/create 失败回落存储层文案
        old = g.goal_status(path=goals_path, thread_id=thread_id)
        if old is None:
            return "旧目标记录不可用（并发变更或墓碑）；请先 /goal clear 再 /goal <objective>"
        cleared = False
        try:
            g.goal_clear(path=goals_path, thread_id=thread_id)
            cleared = True
            goal = g.goal_set(
                path=goals_path,
                thread_id=thread_id,
                objective=objective,
                max_turns=max_turns,
                token_budget=token_budget,
                time_budget=time_budget,
            )
        except g.GoalError as exc:
            if cleared:
                return f"旧目标已清除但新建失败（{exc}）；请重试 /goal {objective} 重新创建"
            return str(exc)
        old_label = g.GOAL_STATUS_CN.get(old.status, old.status)
        budget_text = "不限回合自动续跑" if goal.max_turns == 0 else f"最多 {g.goal_max_turns_label(goal.max_turns)} 回合自动续跑"
        if goal.token_budget is not None:
            budget_text += "，额度 " + ("不限" if goal.token_budget == 0 else str(goal.token_budget))
        if goal.time_budget is not None:
            budget_text += "，时间 " + ("不限" if goal.time_budget == 0 else g.format_duration(goal.time_budget))
        return (
            f"已关闭旧目标（{old_label}：'{old.objective}'）"
            f"并新建：'{goal.objective}'（版本 {goal.goal_id}，{budget_text}，/goal status 查看）"
        )
    except g.GoalError as exc:
        return str(exc)
    budget_text = "不限回合自动续跑" if goal.max_turns == 0 else f"最多 {g.goal_max_turns_label(goal.max_turns)} 回合自动续跑"
    if goal.token_budget is not None:
        budget_text += "，额度 " + ("不限" if goal.token_budget == 0 else str(goal.token_budget))
    if goal.time_budget is not None:
        budget_text += "，时间 " + ("不限" if goal.time_budget == 0 else g.format_duration(goal.time_budget))
    return f"目标已创建：'{goal.objective}'（{budget_text}，/goal status 查看）"


def goal_kick_prompt(  # noqa: C901
    thread_id: str,
    raw_command: str,
    goals_path: Path | None = None,
    goal_confirm: GoalChangeConfirm | None = None,
    dispatch_text: str | None = None,
    root: Path | None = None,
) -> str | None:
    """#goal diagnosing-bugs 修复：/goal create & resume 的链重启手柄（纯只读，调用方在
    dispatch 已写盘后调用——paused→active 已生效可读；#33 起终态 create 已自动建新目标，
    重读盘必命中新 active 目标；#34 起在途 create 被拒不再 kick 旧目标（确认面路径），
    无确认面（goal_confirm=None）且同 objective 仍 kick 旧目标（见 ADR））。
    status/pause/clear/裸 /goal/无目标/非 active/预算耗尽 → None。
    #29: /goal edit <objective> 亦产 [目标变更] 注入行（读盘时 objective 已是新值；
    终态/预算耗尽/无目标/裸 edit → None）。
    #34: goal_confirm 在 → 门槛 = 非终态（动态 TERMINAL_STATUSES，#27 blocked 零返工）+ 预算未耗尽；
    resume → 续跑 kick；create 且目标 objective 已等于新 objective（确认已变更/重入）→ [目标变更] kick；
    create 且目标仍为旧 objective（取消/未确认）→ None（在途 create 被拒不 kick 旧目标，#33 边界消除）；
    goal_confirm=None（无确认面，GUI 等路径）同样 fail-closed：严格 GOAL_ACTIVE 门槛，异 objective 不 kick 旧目标（#33 基线实为“在途拒绝仍 kick 旧 active”已知边界，现行为与取消路径一致，边界消除）。
    #34 回归修复 + #27：确认面 resume 严格 GOAL_ACTIVE（SP-a，与 goal_resume 接受集对齐——
    goal_resume 现接受 paused/blocked（#27）：paused/blocked 经 dispatch 写回 active 仍命中；
    仅终态 resume 被 dispatch 拒绝，不注入续跑轮）；
    create 面 dispatch 后目标落盘态无法区分「新建」与「确认变更」→ 按 dispatch_text 前缀判别 kick 种类：
    「目标已创建：」/「已关闭旧目标（…）并新建：」→ 续跑 kick；「目标已变更：」→ [目标变更] kick；
    「目标已存在：」同 objective → 幂等重入续跑 kick，异 objective → fail-closed None；其余前缀 → None；
    dispatch_text=None 回落状态判定（直调面契约不变）。
    #401: /goal budget|timeout <值>（恰 3 段）→ 预算调整链重启手柄（_goal_budget_kick：
    dispatch_text 在则仅成功前缀 kick；按调整后状态出续跑轮或收尾交接轮）。"""
    from src import goals as g

    parts = raw_command.split()
    sub = ""
    if len(parts) == 2 and parts[1].lower() in ("status", "pause", "resume", "clear"):
        sub = parts[1].lower()
    if sub in ("status", "pause", "clear") or len(parts) < 2:
        return None
    second = parts[1].lower() if len(parts) >= 2 else ""
    if second == "history":
        return None  # #407: 历史查询只读，永不 kick（含 objective 恰为 "history" 的误判面）
    if second == "edit":
        new_objective = _goal_edit_objective(raw_command)
        if not new_objective:
            return None
        if new_objective.startswith("@"):
            # #407: 文件读入失败 → dispatch 已给提示、目标未变更，不注入变更轮
            new_objective, file_err = _goal_objective_from_file(new_objective, root)
            if file_err:
                return None
        goal = g.goal_status(path=goals_path, thread_id=thread_id)
        # #29 语义（test_goal_kick_prompt_edit_paused 定案）：变更即续跑，门槛 = 非终态
        # （goal.status in TERMINAL_STATUSES）——active/paused 均放行；状态本身不动
        # （paused 仍 paused，自动续跑链休眠），仅注入一轮 [目标变更]。
        if goal is None or goal.status in g.TERMINAL_STATUSES or g.goal_turns_exhausted(goal):
            return None
        return g.goal_change_prompt(goal)
    if second in ("budget", "timeout") and len(parts) == 3:
        # #401: 预算调整后的链重启手柄——成功前缀（目标已复活/预算已调整）才 kick，
        # 按调整后状态出续跑轮或收尾交接轮（仍耗尽时）；非法值/无目标/终态 → None
        return _goal_budget_kick(goals_path, thread_id, dispatch_text)
    if second == "confirm":
        return None  # #402: 手动确认完成 = 终态，无续跑 kick
    goal = g.goal_status(path=goals_path, thread_id=thread_id)
    if goal is None:
        return None
    new_objective = raw_command[len("/goal"):].strip()
    if new_objective.startswith("@"):
        # #407: create 面 @文件 → 与 dispatch 同法读入后再比对（读失败 → fail-closed 不 kick）
        new_objective, _file_err = _goal_objective_from_file(new_objective, root)
        if _file_err:
            return None
    is_resume = len(parts) == 2 and parts[1].lower() == "resume"
    if goal_confirm is not None:
        # 有确认面：门槛 = 非终态（动态 TERMINAL_STATUSES，#27 blocked 零返工）+ 预算未耗尽
        if goal.status in g.TERMINAL_STATUSES or g.goal_turns_exhausted(goal):
            return None
        if is_resume:
            # SP-a：严格 GOAL_ACTIVE（与 goal_resume 接受集对齐）——paused/blocked（#27）经
            # dispatch 已写回 active 仍命中；终态 resume 被 dispatch 拒绝，不注入续跑轮
            if goal.status != g.GOAL_ACTIVE:
                return None
            return g.continuation_prompt(goal, goal.turns_used + 1)
        # create：dispatch 后目标状态无法区分「新建」与「确认变更」，命令面按 dispatch_text 前缀
        # 判别 kick 种类；直调面（dispatch_text=None）回落状态判定
        if dispatch_text:
            if dispatch_text.startswith("目标已创建") or dispatch_text.startswith("已关闭旧目标"):
                return g.continuation_prompt(goal, goal.turns_used + 1)
            if dispatch_text.startswith("目标已变更"):
                return g.goal_change_prompt(goal)
            if dispatch_text.startswith("目标已存在"):
                # 同 objective 短路（幂等重入）→ 续跑 kick；在途取消（异 objective）→ fail-closed None
                if goal.objective == new_objective:
                    return g.continuation_prompt(goal, goal.turns_used + 1)
                return None
            # 其他前缀（含 "命令失败:" 异常路径）→ None
            return None
        # 直调面（goal_confirm 在但未传 dispatch_text）：同 objective → [目标变更] kick；异 → None
        if goal.objective == new_objective:
            return g.goal_change_prompt(goal)
        return None
    # 无确认面基线（#33）：严格 GOAL_ACTIVE；异 objective（在途 create 被拒）不 kick 旧目标
    if goal.status != g.GOAL_ACTIVE or g.goal_turns_exhausted(goal):
        return None
    if not is_resume and goal.objective != new_objective:
        return None
    return g.continuation_prompt(goal, goal.turns_used + 1)


def is_goal_command(text: str) -> bool:
    """#34: 是否 /goal 族命令（TUI/CLI 据此决定确认面 GoalChangeConfirm 是否随 dispatch 附带）。"""
    return text == "/goal" or text.startswith("/goal ")

def goal_confirm_if_goal(
    text: str, ask: Callable[[str, str], bool]
) -> GoalChangeConfirm | None:
    """#34: 仅 /goal 族命令附确认面（随 dispatch 注入）；其余命令 None（main.py/tui.py 共用）。"""
    return GoalChangeConfirm(ask=ask) if is_goal_command(text) else None


def init_project(
    target_root: Path | None = None, source: str = "启动目录发现（jarvis.json 向上查找）"
) -> str:
    """生成 {root}/AGENTS.md 项目指令草稿（确定性扫描，非 LLM）；已存在则不覆盖。

    target_root = 会话绑定项目根（dispatch 传 permission_state["project_root"]）；
    None 回落进程全局（单项目 CLI/TUI 与旧测试）。文案附根来源行（对标 codex 报错带 workspace root）。"""
    from src import project_init

    root = Path(target_root) if target_root is not None else project_root()
    text = project_init.init_project_instructions(root)
    return f"{text}\n当前项目根: {root}（判定来源: {source}）"


def dispatch_command(  # noqa: C901
    agent,
    thread_id: str,
    command: str,
    sched=None,
    vault_path: Path | None = None,
    *,
    permission_state: dict | None = None,
    goal_confirm: GoalChangeConfirm | None = None,
    rich: bool = False,
    agent_box: list | None = None,
):
    """处理会话命令，返回 (结果文本, 新 thread_id, replay_checkpoint_id)。

    replay_checkpoint_id 非空时 text 为 None，调用方应走 stream_events 重跑。
    """
    parts = command.split()
    cmd = parts[0]
    # 会话绑定项目根：permission_state["project_root"] 优先（三前端 runtime 构造时写入、
    # 每轮同步）；进程全局仅单项目入口回落（GUI 多项目下全局会被裸 load_config() 踩偏）。
    root, root_src = _session_root(permission_state)

    if cmd == "/sessions":
        return list_sessions(agent), None, None
    if cmd == "/delete-session":
        if len(parts) > 2:
            return "用法: /delete-session [thread_id]", None, None
        target = parts[1] if len(parts) == 2 else thread_id
        text, new_thread = delete_session(agent, target, thread_id, root)
        return text, new_thread, None
    if cmd == "/copy-session":
        return copy_session_id_text(thread_id), None, None
    if cmd == "/copy":
        return "/copy 是 TUI 交互命令（picker 选择复制内容）；CLI 请用 /copy-session 复制会话 ID", None, None
    if cmd == "/skills":
        try:
            cfg = _session_config(permission_state)
        except Exception as exc:
            return f"读取配置失败: {exc}", None, None
        return skills_report(cfg), None, None
    if cmd == "/plugins":
        try:
            cfg = _session_config(permission_state)
        except Exception as exc:
            return f"读取配置失败: {exc}", None, None
        return plugins_command(cfg, parts), None, None
    if cmd == "/doctor":
        from src.mcps import load_mcp_tools

        try:
            cfg = _session_config(permission_state)
        except Exception as exc:
            return f"诊断失败: {exc}", None, None
        # 有意不跑预算守卫（#299 显式决定，非漏调）：诊断路径只消费工具列表
        # （/doctor 仅取 len）；预算守卫见 guard_mcp_tool_budget / load_mcp_tools_with_budget。
        mcp_tools = load_mcp_tools(cfg.mcps)
        return format_doctor_report(cfg, agent, thread_id, mcp_tool_count=len(mcp_tools)), None, None
    if cmd == "/history":
        return list_history(agent, thread_id, root), None, None
    if cmd == "/replay":
        if len(parts) != 2:
            return "用法: /replay <checkpoint_id>", None, None
        err, full_id = prepare_replay(agent, thread_id, parts[1], root)
        if err:
            return err, None, None
        return None, None, full_id
    if cmd == "/fork":
        if len(parts) != 2:
            return "用法: /fork <checkpoint_id>（序号 / 短 id / 完整 id；/history 查清单）", None, None
        text, new_thread = fork(agent, thread_id, parts[1], root)
        return text, new_thread, None
    if cmd == "/undo":
        if len(parts) > 1:
            return "用法: /undo（无参）；自动快照可用时 = 文件+会话回退到上一快照（/redo 恢复）", None, None
        return undo(agent, thread_id, 1, root), None, None
    if cmd == "/redo":
        if len(parts) > 1:
            return "用法: /redo（无参）；恢复上一次 /undo（文件+会话）", None, None
        return redo(agent, thread_id, root), None, None
    if cmd == "/snapshot":
        return snapshot(agent, thread_id, root), None, None
    if cmd == "/snapshots":
        return list_snapshots(root), None, None
    if cmd == "/diff":
        if len(parts) > 2:
            return "用法: /diff [file]", None, None
        return diff_review(parts[1] if len(parts) == 2 else None, root), None, None
    if cmd == "/rollback":
        if len(parts) != 2:
            return (
                "用法: /rollback <checkpoint 短 id / 序号 / 完整 id>（裸命令不执行回退；"
                "/snapshots 查文件快照清单，/history 查会话序号清单）"
            ), None, None
        vp = vault_path
        if vp is None:
            try:
                vp = _session_config(permission_state).vault_path
            except Exception:
                vp = None
        return rollback(agent, thread_id, parts[1], vp, root), None, None
    if cmd == "/reload-schedules":
        if sched is None:
            return "调度器未启动，无法重载", None, None
        from src import scheduler

        return scheduler.reload_schedules(sched, agent, _session_config(permission_state)), None, None
    if cmd == "/schedule":
        nl_text = command[len("/schedule"):].strip()
        if not nl_text:
            return (
                "用法: /schedule <自然语言描述>（如「每天 9 点提醒我写日报，存 Inbox」）；"
                "解析出预览后 /schedule-confirm 保存、/schedule-cancel 取消"
            ), None, None
        from src import schedule_nl

        try:
            data = schedule_nl.parse_schedule_text(agent, nl_text)
        except schedule_nl.ScheduleNLUnavailable as exc:
            return f"无法解析自然语言（{exc}）；请改用 /templates 安装模板或手写 schedules/*.json", None, None
        except schedule_nl.ScheduleNLInvalid as exc:
            return f"解析结果不合法（{exc}）；未保存任何文件", None, None
        schedule_nl.store_pending(thread_id, data)
        return (
            "解析出定时任务（预览）：\n"
            + schedule_nl.preview_text(data)
            + "\n\n确认保存：/schedule-confirm   取消：/schedule-cancel"
        ), None, None
    if cmd == "/schedule-confirm":
        from src import schedule_nl

        pending = schedule_nl.pop_pending(thread_id)
        if pending is None:
            return "没有待确认任务（先 /schedule 自然语言建任务）", None, None
        from src import scheduler

        cfg = _session_config(permission_state)
        target = Path(cfg.schedules_dir) / f"{str(pending.get('id') or 'untitled')}.json"
        try:
            scheduler.validate_task_data(pending, cfg.schedules_dir, ignore_file=target.name)
            scheduler.atomic_write_task(target, pending)
        except Exception as exc:
            schedule_nl.store_pending(thread_id, pending)
            return f"保存失败（预览保留，可再 /schedule-confirm）：{exc}", None, None
        text = f"已保存 {target.name}"
        if sched is not None:
            try:
                text = f"{text}\n{scheduler.reload_schedules(sched, agent, cfg)}"
            except Exception as exc:
                text = f"{text}；热重载失败（{exc}），重启后生效"
        else:
            text = f"{text}（调度器未启动，重启后生效）"
        return text, None, None
    if cmd == "/schedule-cancel":
        from src import schedule_nl

        pending = schedule_nl.pop_pending(thread_id)
        if pending is None:
            return "没有待取消的待确认任务", None, None
        return f"已取消待确认任务（{pending.get('id')}），未保存任何文件", None, None
    if cmd == "/sched-pending":
        # #217：待审批定时运行处置入口（pending 记录在磁盘，重启可识别）
        from src import scheduler

        cfg = _session_config(permission_state)
        action = parts[1].lower() if len(parts) > 1 and parts[1] not in ("list",) else ""
        if len(parts) > 2 and action in ("approve", "reject", "cancel"):
            return scheduler.dispose_pending(agent, cfg, parts[2], action), None, None
        text = scheduler.pending_report(cfg)
        if not action:
            text += "\n用法：/sched-pending approve|reject|cancel <task_id>"
        return text, None, None
    if cmd == "/templates":
        from src import sched_templates, scheduler

        name_arg = parts[1] if len(parts) == 2 else ""
        if not name_arg:
            return sched_templates.templates_report(), None, None
        # #427: 会话绑定读一次配置（安装目标与热重载共用；原双次裸 load_config 合并）
        cfg = _session_config(permission_state)
        try:
            msg = sched_templates.install_template(name_arg, cfg.schedules_dir)
        except sched_templates.TemplateNotFound:
            return f"未知模板 {name_arg!r}。可用模板：\n" + sched_templates.templates_report(), None, None
        text = msg
        if sched is not None:
            try:
                text = f"{text}\n{scheduler.reload_schedules(sched, agent, cfg)}"
            except Exception as exc:
                text = f"{text}；热重载失败（{exc}），重启后生效"
        else:
            text = f"{text}（调度器未启动，重启后生效）"
        return text, None, None
    if cmd == "/compact":
        guide = command[len("/compact"):].strip() or None
        return compact(agent, thread_id, guide, permission_state=permission_state), None, None
    if cmd == "/dream":
        from src import dream

        return dream.run_dream(agent, _session_config(permission_state)), None, None
    if cmd == "/model":
        # #111: 运行中切模型（live 优先、重建回落）；重建时经 agent_box 换引用
        from src import model_switch

        try:
            cfg = _session_config(permission_state)
        except Exception as exc:  # noqa: BLE001
            return f"读取配置失败: {exc}", None, None
        text, new_agent = model_switch.model_command(
            agent,
            cfg,
            command,
            rebuild_ctx=getattr(agent, "_jarvis_rebuild_ctx", None),
        )
        if new_agent is not None and agent_box is not None:
            agent_box[0] = new_agent
        return text, None, None
    if cmd == "/mode":
        # #346: 运行中切模式（重建语义同 /model 回落路径；重建时经 agent_box 换引用）
        from src import mode_switch

        text, new_agent = mode_switch.mode_command(
            agent,
            command,
            rebuild_ctx=getattr(agent, "_jarvis_rebuild_ctx", None),
        )
        if new_agent is not None and agent_box is not None:
            agent_box[0] = new_agent
        return text, None, None
    if cmd == "/yolo":
        return yolo_command_text(permission_state, thread_id, command), None, None
    if cmd == "/permissions":
        return permissions_command_text(permission_state, command), None, None
    if cmd == "/proxy":
        return proxy_command_text(permission_state, thread_id, command), None, None
    if cmd == "/proxy-log":
        return proxy_log_text(permission_state, thread_id, command, rich=rich), None, None
    if cmd == "/goal":
        return goal_command_text(
            thread_id, command, goal_confirm=goal_confirm, root=root, permission_state=permission_state
        ), None, None
    if cmd == "/worktree":
        from src.worktrees import worktree_command_text

        return worktree_command_text(command), None, None
    if cmd == "/side":
        if permission_state is None:
            return "side 会话不可用（权限层未初始化）", None, None
        sub = parts[1] if len(parts) > 1 else ""
        if sub == "":
            text, new_thread = open_side(agent, thread_id, permission_state)
            return text, new_thread, None
        if sub == "close" and (
            len(parts) == 2 or (len(parts) == 3 and parts[2] == "--discard")
        ):
            # --discard 为遗留别名（关闭=删除已是默认），接受但忽略
            text, new_thread = close_side(agent, thread_id, permission_state)
            return text, new_thread, None
        return "用法: /side | /side close（关闭即删除 side 会话）", None, None
    if cmd == "/init":
        return init_project(root, root_src), None, None
    if cmd == "/profiles":
        from src.profiles.diagnostics import profiles_cli

        code, text = profiles_cli(parts, user_home=None)
        return text, None, None
    if cmd == "/new":
        if len(parts) > 1:
            return "用法: /new", None, None
        text, new_thread = new_session(thread_id)
        return text, new_thread, None
    if cmd == "/resume":
        if len(parts) > 2:
            return "用法: /resume [序号或 thread_id]", None, None
        target = parts[1] if len(parts) == 2 else None
        text, new_thread = resume_session(agent, thread_id, target)
        return text, new_thread, None
    if cmd == "/archive":
        targets = [p for p in parts[1:] if p not in ("--yes", "-y")]
        flags = [p for p in parts[1:] if p in ("--yes", "-y")]
        if len(targets) > 1:
            return "用法: /archive [序号或 thread_id] [--yes]", None, None
        text, new_thread = archive_session(
            agent, thread_id, targets[0] if targets else None, confirm=bool(flags), root=root
        )
        return text, new_thread, None
    if cmd == "/usage":
        from src import usage
        cfg = None
        try:
            cfg = _session_config(permission_state)
        except Exception:
            cfg = None
        return usage.usage_text(thread_id, cfg), None, None

    return f"未知命令: {cmd}（/help 查看帮助）", None, None
