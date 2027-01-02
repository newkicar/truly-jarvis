"""src/goals.py — /goal 持久目标 + 自动续跑纯逻辑（CLI/TUI/GUI 共用，不 import 任何前端）。

设计对标（spec Further Notes 锁定）：codex-rs goals/continuation.md + budget_limit.md。
- 存储：~/.jarvis/goals.json（JARVIS_HOME 可覆盖），顶层 dict 按 thread_id 键，
  原子写（同目录 tmp + rename）；缺文件 / 损坏 / 非 dict → warning + 空 dict（不崩）。
- 状态机：active / paused / budget_limited / complete / blocked（#27 新增 blocked，非终态，/goal resume 重启并清触发计数；budget_limited / complete 为终态）；
  每会话一个目标（goal_set 遇在途目标拒写）；complete 唯一写路径 = goal_complete。
- goal_id 乐观版本：每次 set 新建记录 id+1；写操作可携带 expected_goal_id
  （= 调用方所知"磁盘上现存记录的 goal_id"，认为无记录时传 0），不匹配 →
  StaleGoalVersion 显式失败（不静默覆盖）。
- continuation_decision 为纯函数（续跑判定唯一事实源，#302 收口）；turn 鸭子类型
  （.outcome/.tool_calls_count/.last_usage），与 streaming.TurnOutcome 结构兼容但本模块
  不 import streaming。ctx 约定：{"thread_id": str, "plan_mode": bool,
  "pending_interrupt": bool, "empty_turn_count": int, "bg_inflight": list[str]}，
  缺键视为 False/空（#405 bg_inflight = 在途后台子代理名清单，非空 → 续跑
  prompt 附等待明示）。
- 收口：after_turn（文件尾「回合后收口」区）把 判定→记账→预算终态标记
  序列统一成单一入口（CLI/TUI/GUI 三前端只做薄适配：入队/打印/重投留在
  适配器），active 门控记账+出 prompt，预算终态标记无门控。
- 纪律（双 prompt）：微调参数≠换方案；harness 拦截只拦本次、参数实质变化即自动恢复；complete
  必须附审计证据；预算耗尽轮 = 收尾交接轮（禁开新工作）。
- 进度汇报（#404）：report_progress 工具写 goal 记录 progress 字段（format_progress_report
  稳定单行格式带时间戳；只留最新 + 上一份）；连续 N 轮无汇报
  （goals.progress_every_turns，缺省 10）续跑输入附「先汇报再继续」索取——只提醒不门禁。
- 目标历史（#407）：goals.json 顶层 sibling 键 "history:<thread_id>" 存该会话目标历史
  （列表，旧→新，最多 HISTORY_MAX_ENTRIES=20 条）；记录时机 = 终态迁移（complete /
  budget_limited）与清除（clear，goal_id 去重防双记）。历史只读（不注入模型上下文/续跑
  prompt、不可复活——复活仅当前目标经预算调整路径）；旧 goals.json 无该键 = 空历史。
"""
from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from src.project_paths import user_home

GOALS_FILENAME = "goals.json"

GOAL_ACTIVE = "active"
GOAL_PAUSED = "paused"
GOAL_BUDGET_LIMITED = "budget_limited"
GOAL_COMPLETE = "complete"
GOAL_BLOCKED = "blocked"
TERMINAL_STATUSES = frozenset({GOAL_BUDGET_LIMITED, GOAL_COMPLETE})
# #403: 压缩钉住 Goal 段的入选状态——全部非终态（active/paused/blocked）；
# budget_limited/complete 为终态不钉。与 TERMINAL_STATUSES 互补（已知状态集内）。
GOAL_PIN_STATUSES = frozenset({GOAL_ACTIVE, GOAL_PAUSED, GOAL_BLOCKED})
# #28 模型侧 update_goal 状态白名单：仅可写 blocked（complete 只能走 complete_goal；
# pause/resume 是 /goal 人类命令面）
GOAL_UPDATE_STATUSES = frozenset({GOAL_BLOCKED})

# #goal 05: 状态中文标签（CLI/TUI/GUI 共用；TUI 徽章与命令文案同源，
# 原 commands._GOAL_STATUS_CN 私有 dict 上收至此）
GOAL_STATUS_CN = {
    GOAL_ACTIVE: "进行中",
    GOAL_PAUSED: "已暂停",
    GOAL_COMPLETE: "已完成",
    GOAL_BUDGET_LIMITED: "回合预算耗尽",
    GOAL_BLOCKED: "已阻断",
}
DEFAULT_GOAL_MAX_TURNS = 200
# #404: 「连续无进度汇报」索取阈值默认（jarvis.json goals.progress_every_turns 可改；
# 0 = 从不索取）。与 Config.goals_progress_every_turns 缺省同源（test_goals 漂移守卫钉测）。
PROGRESS_EVERY_TURNS_DEFAULT = 10

# #407: 目标历史——goals.json 顶层 sibling 键前缀（"history:<thread_id>" → 条目列表，
# 旧→新）。sibling 键设计：goal_clear 的 int 墓碑只影响 goals[thread_id] 本键，历史在
# 清除后存活（AC①「完成清除后历史可查」）；_guarded_mutate 冲突检查只比对 thread_id
# 本键条目，sibling 写入不参与竞态判定。load_goals 只收 dict 值 → 历史列表对其透明。
HISTORY_KEY_PREFIX = "history:"
HISTORY_MAX_ENTRIES = 20

# #401: 预算解析（命令面 /goal --budget|budget|timeout 共用；纯 stdlib regex，无新解析依赖）。
# 记法：纯数字 / k（千）/ m（百万），如 500k、1.5m、500000；时长 m/h/d（裸数字=分钟），如 30m、2h、1d；
# off = 不限（存储语义 0）。非法 → None（命令面回用法提示，不写盘）。
_BUDGET_UNIT_MULTIPLIERS = {"k": 1_000, "m": 1_000_000}
_DURATION_UNIT_SECONDS = {"m": 60, "h": 3600, "d": 86400}
_MAX_TOKEN_BUDGET = 9_999_999_999
_MAX_TIME_BUDGET = 366 * 86400  # 一年钳顶（防误输超长时长）
_BUDGET_TEXT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([km]?)")
_DURATION_TEXT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([mhd]?)")

# #401: budget_limited 终态成因标签（状态行区分时间/token 耗尽；回合耗尽无标记走默认标签）
_BUDGET_EXHAUSTED_LABELS = {"tokens": "token 预算耗尽", "time": "时间预算耗尽"}


def parse_budget_text(text) -> int | None:
    """#401: token 额度文本 → 整数。'500k'→500000、'1.5m'→1500000、'500000'→500000、
    'off'/'0'→0（不限）；空/非法/负数/超上限 → None（调用方回用法提示）。大小写不敏感。"""
    s = str(text or "").strip().lower()
    if not s:
        return None
    if s == "off":
        return 0
    m = _BUDGET_TEXT_RE.fullmatch(s)
    if m is None:
        return None
    value = int(round(float(m.group(1)) * _BUDGET_UNIT_MULTIPLIERS.get(m.group(2), 1)))
    if value < 0 or value > _MAX_TOKEN_BUDGET:
        return None
    return value


def parse_duration_text(text) -> int | None:
    """#401: 时长文本 → 秒。'2h'→7200、'30m'→1800、'1d'→86400、裸数字=分钟（'90'→5400）、
    'off'→0（不限）；空/非法单位/超一年钳顶 → None。大小写不敏感。"""
    s = str(text or "").strip().lower()
    if not s:
        return None
    if s == "off":
        return 0
    m = _DURATION_TEXT_RE.fullmatch(s)
    if m is None:
        return None
    seconds = int(round(float(m.group(1)) * _DURATION_UNIT_SECONDS.get(m.group(2), 60)))
    if seconds < 0 or seconds > _MAX_TIME_BUDGET:
        return None
    return seconds


def format_duration(seconds) -> str:
    """#401: 秒 → 人类可读（'1h2m3s'；0 → '0s'；展示层 goal_text/get_goal 共用）。"""
    s = max(0, int(seconds))
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, sec = divmod(s, 60)
    parts = []
    if d:
        parts.append(f"{d}d")
    if h:
        parts.append(f"{h}h")
    if m:
        parts.append(f"{m}m")
    if sec or not parts:
        parts.append(f"{sec}s")
    return "".join(parts)


# #goal 05: 续跑轮输入前缀（与 continuation_prompt/budget_prompt 字面量对应），
# 前端展示层据此把自动续跑输入渲染成 dim 系统行而非用户消息行。
_GOAL_INPUT_RE = re.compile(r"^\[目标(续跑|预算耗尽) (\d+)/(\u221e|\d+)\]")


# #29: /goal edit 变更轮输入前缀（与 goal_change_prompt 字面量对应），
# 前端展示层据此把目标变更输入渲染成 dim 系统行并带「目标变更」短标签。
_GOAL_CHANGE_PREFIX = "[目标变更] "


# #25: 空回合容忍——3 连空回合（零工具调用）才断链；前 2 空回合续跑并附 nudge。
# 计数仅内存（NoProgressGuard 同款作用域，不落盘）：thread_id × goal_id。
EMPTY_TURN_TOLERANCE = 3
EMPTY_TURN_STOP_REASON = f"{EMPTY_TURN_TOLERANCE} 连空回合（零工具调用）"
# #47: 状态行 3 分支断链文案（源 B 分支经 no_stop_mark 走 pending_approval 标记，不写 last_stop_reason）
CANCEL_STOP_REASON = "用户取消本轮（Esc），链断开"
INTERRUPT_PENDING_STOP_REASON = "待审批：该轮以审批未决收尾，该线程下条消息自动续跑"
_EMPTY_TURN_COUNTS: dict[str, dict[int, int]] = {}


def note_turn_activity(thread_id: str, goal_id, had_tool_calls: bool) -> int:
    """回合后更新该 thread×goal 的空回合计数（仅内存，#25）。

    - goal_id 为 None → 返回 0 不写
    - 有任一工具调用（had_tool_calls=True）→ 清零
    - 零工具调用 → +1
    返回变更后的计数。
    """
    if goal_id is None:
        return 0
    counts = _EMPTY_TURN_COUNTS.setdefault(str(thread_id), {})
    counts[goal_id] = 0 if had_tool_calls else counts.get(goal_id, 0) + 1
    return counts[goal_id]


def empty_turn_count(thread_id: str, goal_id=None) -> int:
    """只读当前空回合计数（cancel/abandon 轮等不动计数）；goal_id 为 None → 0。"""
    if goal_id is None:
        return 0
    return _EMPTY_TURN_COUNTS.get(str(thread_id), {}).get(goal_id, 0)


def clear_empty_turns(thread_id: str | None = None) -> None:
    """清空回合计数：thread_id=None 全清；否则仅清该线程。用于测试清理；生产不主动回收，条目随进程寿命缓增（量级小）。"""
    if thread_id is None:
        _EMPTY_TURN_COUNTS.clear()
    else:
        _EMPTY_TURN_COUNTS.pop(str(thread_id), None)


def empty_turn_nudge(count: int) -> str:
    """前 2 空回合续跑提示尾注（精确文案，测试断言依赖字面量）。"""
    return f"{int(count)}/{EMPTY_TURN_TOLERANCE} 连空回合。请继续推进目标。"


# #27: 3 连 execute 失败（同名同参）阻断目标（blocked 态非终态，
# 计数仅内存 NoProgressGuard 同款作用域：thread_id × goal_id × 签名）。
EXEC_FAILURE_TOLERANCE = 3
EXEC_FAILURE_STOP_REASON = f"{EXEC_FAILURE_TOLERANCE} 连 execute 失败（同名同参）"
_EXEC_FAILURE_STREAKS: dict[str, dict[int, dict[str, int]]] = {}


def note_execute_failure(thread_id: str, goal_id, signature: str, failed: bool) -> int:
    """工具调用后更新该 thread×goal×签名 的 execute 失败连击（仅内存，#27）。

    - goal_id 为 None → 返回 0 不写
    - 成功（failed=False）→ 清零该签名
    - 失败（failed=True）→ +1
    返回变更后的计数。
    """
    if goal_id is None:
        return 0
    by_goal = _EXEC_FAILURE_STREAKS.setdefault(str(thread_id), {})
    by_sig = by_goal.setdefault(goal_id, {})
    by_sig[signature] = 0 if not failed else by_sig.get(signature, 0) + 1
    return by_sig[signature]


def execute_failure_count(thread_id: str, goal_id=None, signature: str = "") -> int:
    """只读当前 execute 失败连击；goal_id 为 None 或 signature 为空 → 0。"""
    if goal_id is None or not signature:
        return 0
    return _EXEC_FAILURE_STREAKS.get(str(thread_id), {}).get(goal_id, {}).get(signature, 0)


def clear_execute_failures(thread_id: str | None = None) -> None:
    """清 execute 失败计数：thread_id=None 全清；否则仅清该线程。用于 /goal resume 重启清零与测试清理。"""
    if thread_id is None:
        _EXEC_FAILURE_STREAKS.clear()
    else:
        _EXEC_FAILURE_STREAKS.pop(str(thread_id), None)


# #66: harness 拦截信号（DoomLoop on_block 精确参数命中）连击 pending → 目标自动暂停。
# 仅内存 flag，作用域同 #27：thread_id × goal_id；after_turn 消费即清，goal_resume 清旗。
DOOM_PAUSE_TOLERANCE = 8
DOOM_PAUSE_STOP_REASON = "harness 拦截信号（同名同参拦截连击）"
_DOOM_PAUSE_FLAGS: dict[str, dict[int, bool]] = {}


def note_doom_pause(thread_id: str, goal_id=None) -> None:
    """goal 拦截后记 pending doom 暂停 flag（仅内存；after_turn 消费即清）。goal_id None → no-op。"""
    if goal_id is None:
        return
    _DOOM_PAUSE_FLAGS.setdefault(str(thread_id), {})[goal_id] = True


def doom_pause_flag(thread_id: str, goal_id=None) -> bool:
    """只读当前 doom 暂停 pending flag；goal_id None → False。"""
    if goal_id is None:
        return False
    return bool(_DOOM_PAUSE_FLAGS.get(str(thread_id), {}).get(goal_id, False))


def clear_doom_pause(thread_id: str | None = None) -> None:
    """清 doom 暂停 flag：thread_id=None 全清；否则仅清该线程。用于 after_turn 消费后 / goal_resume 重启与测试清理。"""
    if thread_id is None:
        _DOOM_PAUSE_FLAGS.clear()
    else:
        _DOOM_PAUSE_FLAGS.pop(str(thread_id), None)


# #404: 连续无进度汇报计数（仅内存，thread×goal 作用域，_EMPTY_TURN_COUNTS 同款纪律：
# 不落盘、生产不主动回收）。report_progress 成功 → 置「本轮已汇报」旗并把连击清零
# （goal_note_progress 内聚，直调无 after_turn 也生效）；after_turn 每回合消费旗：
# 已汇报 → 清零，未汇报 → +1。/goal resume 重启清零（goal_resume）。
_PROGRESS_STREAKS: dict[str, dict[int, int]] = {}
_PROGRESS_REPORTED: dict[str, dict[int, bool]] = {}


def note_progress_reported(thread_id: str, goal_id) -> None:
    """标记该 thread×goal「本轮已汇报进度」（仅内存旗；after_turn 每回合消费一次清零连击）。goal_id None → no-op。"""
    if goal_id is None:
        return
    _PROGRESS_REPORTED.setdefault(str(thread_id), {})[goal_id] = True


def consume_progress_reported(thread_id: str, goal_id=None) -> bool:
    """读取并清除「本轮已汇报」旗（after_turn 每回合消费，防旗悬挂跨回合误清零）。goal_id None → False。"""
    if goal_id is None:
        return False
    return _PROGRESS_REPORTED.get(str(thread_id), {}).pop(goal_id, False)


def note_turn_progress(thread_id: str, goal_id, reported: bool) -> int:
    """回合后更新该 thread×goal 的无汇报连击（仅内存，#404）。

    - goal_id 为 None → 返回 0 不写
    - 本轮已汇报（reported=True）→ 清零
    - 未汇报 → +1
    返回变更后的连击。
    """
    if goal_id is None:
        return 0
    counts = _PROGRESS_STREAKS.setdefault(str(thread_id), {})
    counts[goal_id] = 0 if reported else counts.get(goal_id, 0) + 1
    return counts[goal_id]


def progress_streak(thread_id: str, goal_id=None) -> int:
    """只读当前无汇报连击；goal_id 为 None → 0。"""
    if goal_id is None:
        return 0
    return _PROGRESS_STREAKS.get(str(thread_id), {}).get(goal_id, 0)


def clear_progress_streaks(thread_id: str | None = None) -> None:
    """清无汇报连击与已汇报旗：thread_id=None 全清；否则仅清该线程。用于 /goal resume 重启与测试清理。"""
    if thread_id is None:
        _PROGRESS_STREAKS.clear()
        _PROGRESS_REPORTED.clear()
    else:
        _PROGRESS_STREAKS.pop(str(thread_id), None)
        _PROGRESS_REPORTED.pop(str(thread_id), None)


# #406: 无进展检测（两类检测器；计数仅内存、作用域 thread_id × goal_id，与
# #27/#66/#404 同款纪律：不落盘、/goal resume 重启清零、clear_* 供测试清理）。
# 检测 1 = 同工具+同参数+同结果哈希连续重复 NO_PROGRESS_REPEAT_DEFAULT 次
# （DoomLoop on_call 观测面 → agent.py watch 转发 note_tool_observation）；
# 检测 2 = 连续 NO_CHANGE_TURNS_DEFAULT 轮 token 消耗但零文件变更
# （write_file/edit_file/delete 调用与 execute 的 git commit/push、gh pr 类命令
# 记为变更——按调用尝试计数不论成败，保守防误伤；after_turn 每回合消费变更旗）。
# 两段式：达阈值先 → 续跑输入附 nudge（要求换路径或汇报）；nudge 后仍触发
# （连击继续增长）才 goal_pause（paused 非 blocked；该暂停路径压制 prompt 真正
# 断链，与 #66 的 prompt+paused 并存不同）。检测只看结构化信号（工具名/参数/
# 结果指纹/变更计数），不读模型文本。
NO_PROGRESS_REPEAT_DEFAULT = 4
NO_CHANGE_TURNS_DEFAULT = 8

# 检测 2: 文件变更工具名（与 file_guard._WRITE_TOOLS 同集合）
_FILE_CHANGE_TOOLS = frozenset({"write_file", "edit_file", "delete"})
# 检测 2: execute 命令的变更标记（git commit / git push / gh pr 类）
_CHANGE_CMD_RE = re.compile(r"\bgit\s+(?:commit|push)\b|\bgh\s+pr\b")

# 检测 1: thread → goal → {"sig": tuple|None, "streak": int, "nudged_at": int}
_NO_PROGRESS_REPEATS: dict[str, dict] = {}
# 检测 2: thread → goal → {"streak": int, "nudged_at": int}
_NO_CHANGE_STREAKS: dict[str, dict] = {}
# 检测 2 中间态: thread → 本轮已观测的文件变更动作数（after_turn 每回合消费即清）
_CHANGE_MARKS: dict[str, int] = {}


def is_file_change(tool, args) -> bool:
    """#406 检测 2: 工具调用是否算文件变更动作（纯函数）。

    write_file/edit_file/delete 按调用尝试计（不论成败——保守防误伤）；
    execute 只认 git commit / git push / gh pr 类命令；其余一律非变更。
    """
    if str(tool) in _FILE_CHANGE_TOOLS:
        return True
    if str(tool) == "execute" and isinstance(args, dict):
        return bool(_CHANGE_CMD_RE.search(str(args.get("command") or "")))
    return False


def no_progress_stop_reason(kind: str, n: int) -> str:
    """#406: 暂停原因文案（状态行与通知单一出处；kind ∈ {"repeat", "no_change"}）。"""
    if kind == "repeat":
        return f"无进展：同一工具调用连续重复 {int(n)} 次（同参数同结果）"
    return f"无进展：连续 {int(n)} 轮 token 消耗但零文件变更"


def no_progress_nudge(kind: str, n: int) -> str:
    """#406: 暂停前 nudge 文案（附续跑输入；要求换路径或汇报，不阻断本轮工作）。"""
    if kind == "repeat":
        return (
            f"[无进展提醒] 同一工具调用（同参数同结果）已连续重复 {int(n)} 次。"
            "下一步必须换路径：换方法类别、实质改变参数，或直接用已有信息作答；"
            "若确实没有可执行动作，请汇报现状并停止——继续重复将自动暂停目标。"
        )
    return (
        f"[无进展提醒] 已连续 {int(n)} 轮有 token 消耗但零文件变更。"
        "下一步必须产生实际文件变更（write/edit/delete 或 commit/push），"
        "或汇报现状并停止——继续空转将自动暂停目标。"
    )


def note_tool_observation(thread_id: str, goal_id, signature) -> int:
    """#406 检测 1: 工具调用观测（DoomLoop on_call → agent.py watch 转发；仅内存）。

    signature = (工具名, 规范化参数, 结果指纹) 三元组：同签名 → 连击 +1，
    签名变化 → 重新武装（=1，nudge 旗一并清）。goal_id None → 0 不写。
    返回变更后的连击。
    """
    if goal_id is None:
        return 0
    st = _NO_PROGRESS_REPEATS.setdefault(str(thread_id), {}).setdefault(
        goal_id, {"sig": None, "streak": 0, "nudged_at": 0}
    )
    sig = tuple(signature)
    if sig == st["sig"]:
        st["streak"] += 1
    else:
        st["sig"], st["streak"], st["nudged_at"] = sig, 1, 0
    return int(st["streak"])


def no_progress_repeat_state(thread_id: str, goal_id=None) -> tuple[int, int]:
    """#406 检测 1 只读: (连击, nudge 时连击；0=未 nudge)。goal_id None → (0, 0)。"""
    if goal_id is None:
        return (0, 0)
    st = _NO_PROGRESS_REPEATS.get(str(thread_id), {}).get(goal_id)
    if not st:
        return (0, 0)
    return (int(st["streak"]), int(st["nudged_at"]))


def mark_no_progress_nudged(thread_id: str, goal_id, streak: int) -> None:
    """#406 检测 1: 记 nudge 旗（nudged_at = nudge 时连击；其后增长 = 仍触发）。"""
    st = _NO_PROGRESS_REPEATS.get(str(thread_id), {}).get(goal_id) if goal_id is not None else None
    if st is not None:
        st["nudged_at"] = int(streak)


def note_file_change(thread_id: str) -> None:
    """#406 检测 2: 记一次文件变更动作（agent.py watch 经 is_file_change 命中后调用）。"""
    _CHANGE_MARKS[str(thread_id)] = _CHANGE_MARKS.get(str(thread_id), 0) + 1


def consume_file_changes(thread_id: str) -> int:
    """#406 检测 2: 读取并清除本轮文件变更动作计数（after_turn 每回合消费；未读旗不跨轮悬挂）。"""
    return _CHANGE_MARKS.pop(str(thread_id), 0)


def note_turn_no_change(thread_id: str, goal_id, changed: bool, spent_tokens: bool) -> int:
    """#406 检测 2: 回合后更新零变更连击（仅内存）。

    changed=True → 清零（nudge 旗一并清）；changed=False 且 spent_tokens=True → +1；
    其余不动（无 token 消耗的轮不算「消耗了却没产出」）。goal_id None → 0 不写。
    返回变更后的连击。
    """
    if goal_id is None:
        return 0
    st = _NO_CHANGE_STREAKS.setdefault(str(thread_id), {}).setdefault(
        goal_id, {"streak": 0, "nudged_at": 0}
    )
    if changed:
        st["streak"], st["nudged_at"] = 0, 0
    elif spent_tokens:
        st["streak"] += 1
    return int(st["streak"])


def no_change_state(thread_id: str, goal_id=None) -> tuple[int, int]:
    """#406 检测 2 只读: (零变更连击, nudge 时连击；0=未 nudge)。goal_id None → (0, 0)。"""
    if goal_id is None:
        return (0, 0)
    st = _NO_CHANGE_STREAKS.get(str(thread_id), {}).get(goal_id)
    if not st:
        return (0, 0)
    return (int(st["streak"]), int(st["nudged_at"]))


def mark_no_change_nudged(thread_id: str, goal_id, streak: int) -> None:
    """#406 检测 2: 记 nudge 旗（与 mark_no_progress_nudged 同款）。"""
    st = _NO_CHANGE_STREAKS.get(str(thread_id), {}).get(goal_id) if goal_id is not None else None
    if st is not None:
        st["nudged_at"] = int(streak)


def clear_no_progress(thread_id: str | None = None) -> None:
    """清 #406 无进展检测状态（两类连击 + nudge 旗 + 变更旗）：thread_id=None 全清。

    用于 /goal resume 重启清零与测试清理。
    """
    if thread_id is None:
        _NO_PROGRESS_REPEATS.clear()
        _NO_CHANGE_STREAKS.clear()
        _CHANGE_MARKS.clear()
    else:
        _NO_PROGRESS_REPEATS.pop(str(thread_id), None)
        _NO_CHANGE_STREAKS.pop(str(thread_id), None)
        _CHANGE_MARKS.pop(str(thread_id), None)


def format_progress_report(done: str, doing: str, blocked: str, reported_at: str) -> str:
    """#404: 进度汇报稳定格式（单一出处——#403 压缩钉住提醒 / #402 完成审计 / #407 历史 / GUI 卡片都引用本格式，勿自由发挥）。

    单行：``[<reported_at>] done: <done>; doing: <doing>; blocked: <blocked|none>``
    各段文本内部空白折叠为单空格并 strip（对换行/多空格稳定，分隔符无歧义）；
    blocked 空 → "none"。格式变更 = 跨 Issue 契约变更，须同步下游消费方。
    """

    def _flat(text) -> str:
        return " ".join(str(text or "").split())

    return "[{0}] done: {1}; doing: {2}; blocked: {3}".format(
        reported_at, _flat(done), _flat(doing), _flat(blocked) or "none"
    )


def goal_input_label(text: str | None) -> str | None:
    """text 以 [目标变更] / [目标续跑 n/m] / [目标预算耗尽 n/m] 开头 → 短标签，否则 None。

    纯函数（前端展示层共用，CLI/TUI/GUI 不重复实现）：
    - [目标变更] → "目标变更"（#29 /goal edit 注入行）
    - [目标续跑 n/m] → "目标续跑 n/m"
    - [目标预算耗尽 n/m] → "目标收尾 n/m"
    """
    if not isinstance(text, str):
        return None
    if text.startswith(_GOAL_CHANGE_PREFIX):
        return "目标变更"
    m = _GOAL_INPUT_RE.match(text)
    if m is None:
        return None
    verb = "目标续跑" if m.group(1) == "续跑" else "目标收尾"
    return f"{verb} {m.group(2)}/{m.group(3)}"


class GoalError(RuntimeError):
    """goal 状态机/存储错误（消息自带可操作指引）。"""


class NoGoalError(GoalError):
    """该线程无 goal 记录，须先 /goal <objective> 创建。"""


class GoalExistsError(GoalError):
    """该会话已有在途目标（一会话一目标），须先 pause 或 clear。"""


class TerminalGoalError(GoalError):
    """goal 已终态（budget_limited/complete），须 clear 后重建。"""


class StaleGoalVersion(GoalError):
    """乐观版本不符（引用过期或并发写），显式失败不静默覆盖。"""


class EvidenceRequiredError(GoalError):
    """complete 未附审计证据。"""


# ---------------------------------------------------------------- #410 并发护栏
# /goal 子命令即时化后，命令 worker 线程（状态类子命令立即执行）与回合 worker 线程
# （after_turn 记账/预算标记）会在同进程内并发写 goals.json（TUI/GUI 命令 worker ×
# turn worker）；跨进程同理（~/.jarvis/goals.json 全局存储，TUI+GUI 可并跑）。
# 护栏两道（#410 竞态契约「禁止静默覆盖」）：
# - _GOALS_WRITE_LOCK（RLock）：同进程读-改-写串行化，命令写与记账写不再交错；
# - 锁内 mutate 后重读盘比对 mutate 前记录全量快照：间隙内被其他进程改写 →
#   携新快照重试一次；再撞 → StaleGoalVersion 显式失败（记账侧经 _bookkeep
#   降级为 warning + 跳过——人类命令的写入存活，不得被记账静默覆盖）。
# 注意：goal_pause/resume/block 不 bump goal_id（既有契约），纯 goal_id 比对抓不到
# 这类并发写，故快照比对用记录全量内容（json 规范化序列化）。

_GOALS_WRITE_LOCK = threading.RLock()


def _canonical(obj) -> str:
    """快照比对用规范化序列化（sort_keys 消除键序/缩进差异；int 墓碑与 dict 可区分）。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def _guarded_mutate(
    path: Path | None,
    thread_id: str,
    mutate,
    *,
    require_record: bool = True,
):
    """#410: goals.json 读-改-写串行化 + 乐观并发护栏（全部 mutator 的唯一写入口）。

    mutate(goals, rec) -> bool 回调约定：
    - goals = 刚读盘的原始顶层 dict（保留 int 墓碑等非 dict 值）；
    - rec = 该线程当前记录（require_record=False 且无记录/墓碑时为 {}）；
    - 回调负责把结果写回 goals[thread_id]（原地改 rec 或整体替换），返回 True；
    - 返回 False = no-op 不写盘（如 goal_note_tokens delta==0）；
    - 抛 GoalError 族（含 StaleGoalVersion）= 显式失败，立即透传不重试
      （状态机拒绝不是并发冲突，重试没有意义）。
    返回 mutate 后 goals[thread_id] 的最终值（调用方自行转 Goal；goal_clear 的
    墓碑是 int，被删记录需回调内经闭包捕获）。require_record=True 时记录缺失/
    墓碑 → NoGoalError（旧 _require_record 同款语义）。
    """
    target = _resolve_path(path)
    with _GOALS_WRITE_LOCK:
        for attempt in (0, 1):
            goals = _load_raw_goals(target)
            entry = goals.get(thread_id)
            if require_record and not isinstance(entry, dict):
                raise NoGoalError("该线程无 goal 记录，请先 /goal <objective> 创建")
            before = _canonical(entry)
            rec = entry if isinstance(entry, dict) else {}
            if mutate(goals, rec) is False:
                return rec
            # 冲突检查：mutate 期间文件被其他进程改写（盘上条目 ≠ mutate 前快照）→
            # 携新快照重试一次；第二次仍冲突 = 显式失败（禁止静默覆盖）
            current = _load_raw_goals(target).get(thread_id)
            if _canonical(current) != before:
                if attempt == 0:
                    continue
                raise StaleGoalVersion(
                    "goal 存储并发写冲突：变更期间文件被其他进程改写（已重试一次仍冲突）；"
                    "请重试 /goal 命令"
                )
            _atomic_write(target, goals)
            return goals.get(thread_id)


def _bookkeep(fn, *args, **kwargs) -> bool:
    """#410: after_turn best-effort 记账——成功 True；GoalError 族 False。

    StaleGoalVersion（并发冲突，护栏内已重试一次仍撞）单独 warning 留痕：
    记账跳过、人类命令的写入存活（禁止静默覆盖）；其余 GoalError（NoGoal/
    Terminal 等）照旧吞没（存储异常时续跑链不断，既有契约）。
    """
    try:
        fn(*args, **kwargs)
        return True
    except StaleGoalVersion as exc:
        logging.warning("goal 记账跳过（并发写冲突，已重试仍冲突）: %s", exc)
        return False
    except GoalError:
        return False


def _as_int(value, default: int) -> int:
    """容错 int 转换（损坏记录不炸）。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _put_opt(d: dict, pairs) -> None:
    """#402: 可选字段条件写——值非 None 才写入；键序 = pairs 顺序（序列化键序是行为契约）。

    从 Goal.to_dict 抽出满足 C901 复杂度门禁（行为保持重构：写入条件与键序逐字不变）。
    """
    for key, value in pairs:
        if value is not None:
            d[key] = value


@dataclass(frozen=True)
class Goal:
    """单个会话的持久目标记录（goals.json 值 shape）。"""

    thread_id: str
    goal_id: int
    objective: str
    status: str
    turns_used: int
    max_turns: int
    completed_at: str | None = None
    audit_evidence: str | None = None
    last_stop_reason: str | None = None
    token_budget: int | None = None
    tokens_used: int = 0
    # #401: 时间预算（秒；None=不限）+ 活动时长记账——active_seconds = 已结算秒数，
    # active_since = 当前打开的 active 段起点（ISO UTC）；pause/block/终态迁移时结算进
    # active_seconds 并清除，resume/复活/新建时重新打开（paused 期间不计时）
    time_budget: int | None = None
    active_seconds: int = 0
    active_since: str | None = None
    # #401: budget_limited 终态成因标记（"tokens"/"time"；回合预算耗尽无标记，
    # 状态行据此区分时间/token 耗尽；复活判定门控同源）
    budget_exhausted_kind: str | None = None
    # #47: 待审批标记（源 B：轮以悬挂 HITL 审批收尾且放弃——被拒/未响应；goal 保持 active，
    # 状态行带「待审批」尾注，该线程下条用户消息自动续跑；true 时落盘，false 不写键）
    pending_approval: bool = False
    # #402: 完成审计（两段式 complete）追加字段（纯追加，不改状态机；None 不写键）：
    # audit_requested_at = complete_goal 申请时间（待审计期间 goal 保持原状态）；
    # audit_conclusion = 最近一次审计结论（PASS/PASS+NOTES/FAIL/ERROR/人工确认）；
    # audit_details = FAIL 原因与未达条目 / NOTES / ERROR 信息；audit_checked_at = 结论落盘时间。
    audit_requested_at: str | None = None
    audit_conclusion: str | None = None
    audit_details: str | None = None
    audit_checked_at: str | None = None
    # #404: 最新进度汇报（format_progress_report 稳定单行格式，带 UTC 时间戳；
    # None = 从未汇报；非 None 才落盘。#403 completed_items_reminder 经候选字段
    # "progress" 直接拾取本字段——压缩钉住/完成审计引用，格式勿自由发挥）
    progress: str | None = None
    # #404: 上一份进度汇报（同格式；新汇报落盘时旧最新降级到此——只保留最新 +
    # 上一份，不建历史流水存储，历史归 #407）
    progress_prev: str | None = None
    # #405: token 构成记账——main_tokens = 主代理事件流路径（after_turn last_usage），
    # sub_tokens = 流外子代理路径（后台子代理任务 / verify 审计，registry/runner 记账）。
    # 两桶各自记实际消耗（不钳）；tokens_used 仍为钳顶后的总量（钳顶时两桶之和可大于它，
    # 构成行展示真实消耗）。仅在 >0 时写键（旧记录/默认 goal 序列化零漂移）。
    main_tokens: int = 0
    sub_tokens: int = 0
    # #407: 目标创建时间（UTC ISO；goal_set 写入，edit/resume 保留）——历史条目
    # 「起始时间」来源；旧记录无键 → None（历史 started_at 显示「未知」）
    created_at: str | None = None

    def to_dict(self) -> dict:
        d: dict = {
            "thread_id": self.thread_id,
            "goal_id": self.goal_id,
            "objective": self.objective,
            "status": self.status,
            "turns_used": self.turns_used,
            "max_turns": self.max_turns,
        }
        # #402: 条件写收拢进 _put_opt（分 3 段，段间恒写行与 truthy if 原位保留——
        # 序列化键序是行为契约，写入条件逐字不变）
        _put_opt(
            d,
            [
                ("completed_at", self.completed_at),
                ("audit_evidence", self.audit_evidence),
                ("last_stop_reason", self.last_stop_reason),
            ],
        )
        d["tokens_used"] = self.tokens_used
        # #405: 构成桶仅 >0 写键（同 active_seconds 纪律——无数据零漂移）
        if self.main_tokens:
            d["main_tokens"] = self.main_tokens
        if self.sub_tokens:
            d["sub_tokens"] = self.sub_tokens
        _put_opt(
            d,
            [
                ("token_budget", self.token_budget),
                ("time_budget", self.time_budget),
                ("active_since", self.active_since),
            ],
        )
        if self.active_seconds:
            d["active_seconds"] = self.active_seconds
        if self.budget_exhausted_kind:
            d["budget_exhausted_kind"] = self.budget_exhausted_kind
        if self.pending_approval:
            d["pending_approval"] = True
        _put_opt(
            d,
            [
                ("audit_requested_at", self.audit_requested_at),
                ("audit_conclusion", self.audit_conclusion),
                ("audit_details", self.audit_details),
                ("audit_checked_at", self.audit_checked_at),
            ],
        )
        if self.progress is not None:
            d["progress"] = self.progress
        if self.progress_prev is not None:
            d["progress_prev"] = self.progress_prev
        if self.created_at is not None:
            d["created_at"] = self.created_at
        return d

    @classmethod
    def from_dict(cls, d: dict, thread_id: str | None = None) -> "Goal":
        return cls(
            thread_id=thread_id or str(d.get("thread_id", "")),
            goal_id=_as_int(d.get("goal_id", 0), 0),
            objective=str(d.get("objective", "")),
            status=str(d.get("status", GOAL_ACTIVE)),
            turns_used=_as_int(d.get("turns_used", 0), 0),
            max_turns=_as_int(d.get("max_turns", DEFAULT_GOAL_MAX_TURNS), DEFAULT_GOAL_MAX_TURNS),
            completed_at=d.get("completed_at"),
            audit_evidence=d.get("audit_evidence"),
            last_stop_reason=d.get("last_stop_reason"),
            token_budget=_as_int(d.get("token_budget"), 0)
            if d.get("token_budget") is not None
            else None,
            tokens_used=_as_int(d.get("tokens_used", 0), 0),
            main_tokens=_as_int(d.get("main_tokens", 0), 0),
            sub_tokens=_as_int(d.get("sub_tokens", 0), 0),
            time_budget=_as_int(d.get("time_budget"), 0)
            if d.get("time_budget") is not None
            else None,
            active_seconds=_as_int(d.get("active_seconds", 0), 0),
            active_since=d.get("active_since") if isinstance(d.get("active_since"), str) else None,
            budget_exhausted_kind=(
                str(d["budget_exhausted_kind"]) if d.get("budget_exhausted_kind") else None
            ),
            pending_approval=bool(d.get("pending_approval", False)),
            audit_requested_at=d.get("audit_requested_at"),
            audit_conclusion=d.get("audit_conclusion"),
            audit_details=d.get("audit_details"),
            audit_checked_at=d.get("audit_checked_at"),
            progress=d.get("progress"),
            progress_prev=d.get("progress_prev"),
            created_at=d.get("created_at") if isinstance(d.get("created_at"), str) else None,
        )


def goals_path() -> Path:
    """全局 goal 存储路径（~/.jarvis/goals.json，JARVIS_HOME 可覆盖）。"""
    return user_home() / GOALS_FILENAME


# ---------------------------------------------------------------- #407 目标历史


def _history_entry(rec: dict, ended_by: str, now: datetime) -> dict:
    """从 goal 记录快照构造历史条目（字段集 = #407 契约：objective/终态/turns/tokens/
    耗时/审计证据与结论/起止时间）。rec 须已结算 active 段（耗时取结算后值）。"""
    return {
        "goal_id": _as_int(rec.get("goal_id", 0), 0),
        "objective": str(rec.get("objective", "")),
        "status": str(rec.get("status", GOAL_ACTIVE)),
        "ended_by": ended_by,
        "turns_used": _as_int(rec.get("turns_used", 0), 0),
        "max_turns": _as_int(rec.get("max_turns", DEFAULT_GOAL_MAX_TURNS), DEFAULT_GOAL_MAX_TURNS),
        "tokens_used": _as_int(rec.get("tokens_used", 0), 0),
        "active_seconds": _as_int(rec.get("active_seconds", 0), 0),
        "audit_evidence": rec.get("audit_evidence"),
        "audit_conclusion": rec.get("audit_conclusion"),
        "started_at": rec.get("created_at") if isinstance(rec.get("created_at"), str) else None,
        "ended_at": now.isoformat(),
    }


def _append_history(
    goals: dict,
    thread_id: str,
    rec: dict,
    ended_by: str,
    *,
    dedupe_goal_id: bool = True,
    now: datetime | None = None,
) -> None:
    """把 rec 追加进 goals["history:<thread_id>"]（旧→新，截尾留最近 HISTORY_MAX_ENTRIES 条）。

    只在 _guarded_mutate 的 mutate 回调内调用（sibling 键随同一次原子写落盘，
    冲突检查只比对 thread_id 本键、不受影响——唯一写入口不变量保持）。
    dedupe_goal_id=True：同 goal_id 已有条目 → 跳过（终态迁移已记录过，clear 不双记；
    复活后 goal_id+1 再迁移 = 新条目，不复用旧 goal_id）。损坏列表元素（非 dict）容错丢弃。
    """
    key = HISTORY_KEY_PREFIX + str(thread_id)
    raw_hist = goals.get(key)
    hist = [h for h in raw_hist if isinstance(h, dict)] if isinstance(raw_hist, list) else []
    if dedupe_goal_id:
        gid = _as_int(rec.get("goal_id", 0), 0)
        if any(_as_int(h.get("goal_id"), -1) == gid for h in hist):
            return
    hist.append(_history_entry(rec, ended_by, now or _utcnow()))
    goals[key] = hist[-HISTORY_MAX_ENTRIES:]


def goal_history(path: Path | None = None, thread_id: str = "") -> list[dict]:
    """#407: 读该线程目标历史（旧→新，至多 HISTORY_MAX_ENTRIES 条；无历史/旧格式/损坏 → []）。

    只读 API——历史不经 load_goals（列表值被其过滤）、不进模型上下文、不可复活。
    """
    raw = _load_raw_goals(_resolve_path(path))
    hist = raw.get(HISTORY_KEY_PREFIX + str(thread_id))
    if not isinstance(hist, list):
        return []
    return [h for h in hist if isinstance(h, dict)]


def load_goals(path: Path | None = None) -> dict[str, dict]:
    """读 goals.json；缺文件 / 损坏 / 非 dict / 值非 dict → warning + {}（不崩）。"""
    p = Path(path) if path else goals_path()
    if not p.is_file():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        logging.warning("goals.json 损坏/不可读，忽略: %s (%s)", p, exc)
        return {}
    if not isinstance(raw, dict):
        logging.warning("goals.json 顶层非 dict，忽略: %s", p)
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, dict)}


def _resolve_path(path: Path | None) -> Path:
    return Path(path) if path else goals_path()


def _atomic_write(path: Path, goals: dict[str, dict]) -> None:
    """原子写：同目录 tmp（name.tmp）→ json(ensure_ascii=False, indent=2) → replace。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(goals, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _load_raw_goals(path: Path | None) -> dict:
    """读 goals.json 原始顶层 dict（保留 int 墓碑等非 dict 值）；缺文件 / 损坏 / 非 dict → {}（不崩）。"""
    p = Path(path) if path else goals_path()
    if not p.is_file():
        return {}
    try:
        raw_map = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        logging.warning("goals.json 损坏/不可读，忽略: %s (%s)", p, exc)
        return {}
    if not isinstance(raw_map, dict):
        logging.warning("goals.json 顶层非 dict，忽略: %s", p)
        return {}
    return raw_map


def _check_version(rec: dict, expected_goal_id: int | None) -> None:
    """乐观版本校验：expected = 调用方所知"现存记录"的 goal_id（无记录视为 0）。"""
    if expected_goal_id is None:
        return
    cur = _as_int(rec.get("goal_id", 0), 0)
    if cur != int(expected_goal_id):
        raise StaleGoalVersion(
            "goal 乐观版本不符：引用 goal_id=" + str(expected_goal_id)
            + "，磁盘为 " + str(cur) + "；请刷新引用后重试"
        )


def _parse_budget(value: object, default: int | None, cap: int, label: str) -> int | None:
    """#410: 预算/回合数参数解析（自 goal_set 拆出，降 C901）。

    None → default；非数字 → warning 回落 default；数字 → 钳 [0, cap]。
    """
    if value is None:
        return default
    try:
        return max(0, min(int(value), cap))
    except (TypeError, ValueError):
        logging.warning("goal_set %s 非数字，回落 %s: %r", label, default, value)
        return default


def _goal_set_goal_id(goals: dict, thread_id: str, expected_goal_id: int | None) -> int:
    """#410: goal_set 写前状态校验 + goal_id 决议（自 goal_set 拆出，降 C901）。

    无记录（含 int 墓碑）：expected 非 0 → StaleGoalVersion 显式失败；
    goal_id = 墓碑 + 1（无墓碑 = 1）。已有记录：先乐观版本校验，再状态分流——
    终态（动态 TERMINAL_STATUSES，#27 blocked/未知状态护栏均落入）→ TerminalGoalError；
    非终态 → GoalExistsError（#34：交 commands.goal_command_text 确认路由 /goal edit 同 seam）；
    否则 goal_id = 旧值 + 1。
    """
    entry = goals.get(thread_id)
    if isinstance(entry, dict):
        status = str(entry.get("status", GOAL_ACTIVE))
        _check_version(entry, expected_goal_id)
        if status in TERMINAL_STATUSES:
            raise TerminalGoalError(
                "该会话目标已终态（" + status + "）；先 /goal clear 再新建"
            )
        raise GoalExistsError(
            "该会话已有在途目标（status=" + status + "），一会话一目标；/goal edit 变更目标，或先 /goal clear 再新建"
        )
    if expected_goal_id is not None and int(expected_goal_id) != 0:
        raise StaleGoalVersion(
            "goal 乐观版本不符：该线程无 goal 记录（无记录=0），"
            + "但你引用了 goal_id=" + str(expected_goal_id) + "；请刷新引用后重试"
        )
    counter = entry if type(entry) is int else None
    return counter + 1 if counter is not None else 1


def goal_set(
    path: Path | None = None,
    thread_id: str = "",
    objective: str = "",
    max_turns: int | None = None,
    expected_goal_id: int | None = None,
    token_budget: int | None = None,
    time_budget: int | None = None,
) -> Goal:
    """为该线程创建/新建目标（在途目标不可覆盖，一会话一目标）。

    - 已有记录 status 非终态（动态引用 TERMINAL_STATUSES，active/paused/blocked；
      未知状态护栏自动落入拒绝分支，#34）→ GoalExistsError
    - 已有记录 status ∈ 终态 → TerminalGoalError（须 /goal clear 后重建）
    - goal_id = 旧记录 goal_id + 1（无记录 = 1；clear 后 int 墓碑保持序列，下一次 = 最后 goal_id + 1）；
      expected_goal_id 为"调用方所知现存记录 goal_id"（认为无记录传 0），
      不匹配 → StaleGoalVersion
    - max_turns 缺省 DEFAULT_GOAL_MAX_TURNS；非数字 warning 回落；钳 [0, 9999]（0=不限）
    - token_budget（#24）缺省 None=不限；非数字 warning 回落 None；钳 [0, 9999999999]
    - time_budget（#401）缺省 None=不限；非数字 warning 回落 None；钳 [0, 一年]；
      新建即打开 active 时长段（active_since=now，paused 不计时的记账起点）

    #410: 写盘经 _guarded_mutate（require_record=False——无记录/int 墓碑合法）。
    """
    obj = (objective or "").strip()
    if not obj:
        raise GoalError("goal 目标文本不能为空")
    n = _parse_budget(max_turns, DEFAULT_GOAL_MAX_TURNS, 9999, "max_turns")
    tb = _parse_budget(token_budget, None, 9999999999, "token_budget")
    db = _parse_budget(time_budget, None, _MAX_TIME_BUDGET, "time_budget")
    out: list[Goal] = []

    def _mutate(goals: dict, rec: dict) -> bool:
        goal_id = _goal_set_goal_id(goals, thread_id, expected_goal_id)
        now_iso = _utcnow().isoformat()
        goal = Goal(
            thread_id, goal_id, obj, GOAL_ACTIVE, 0, n,
            token_budget=tb, tokens_used=0,
            time_budget=db, active_since=now_iso,
            created_at=now_iso,  # #407: 历史「起始时间」来源
        )
        goals[thread_id] = goal.to_dict()
        out.append(goal)
        return True

    _guarded_mutate(path, thread_id, _mutate, require_record=False)
    return out[-1]


def goal_pause(
    path: Path | None = None,
    thread_id: str = "",
    expected_goal_id: int | None = None,
    stop_reason: str = "",
) -> Goal:
    """active → paused；已 paused 显式报错；终态 → TerminalGoalError；无记录 → NoGoalError。

    stop_reason 非空（#66）→ 同一次原子写内 last_stop_reason 落痕 + pop pending_approval
    （/goal resume 重启手柄可读原因，#27 blocked 同款留痕方式）。
    """
    stop_reason = str(stop_reason).strip()
    out: list[dict] = []

    def _mutate(goals: dict, rec: dict) -> bool:
        status = str(rec.get("status", GOAL_ACTIVE))
        _check_version(rec, expected_goal_id)
        if status in TERMINAL_STATUSES:
            raise TerminalGoalError("goal 已终态（" + status + "），不可暂停；/goal clear 后重建")
        if status != GOAL_ACTIVE:
            raise GoalError("goal 已暂停，无需再 pause；继续请 /goal resume")
        if stop_reason:
            rec["last_stop_reason"] = stop_reason
            rec.pop("pending_approval", None)
        _close_active_segment(rec)  # #401: paused 期间不计时——结算当前 active 段
        rec["status"] = GOAL_PAUSED
        goals[thread_id] = rec
        out.append(rec)
        return True

    _guarded_mutate(path, thread_id, _mutate)
    return Goal.from_dict(out[-1], thread_id)


def goal_edit(
    path: Path | None = None,
    thread_id: str = "",
    objective: str = "",
    expected_goal_id: int | None = None,
) -> Goal:
    """#29: 在途目标 objective 原地变更（active/paused 均可）。

    - objective 替换 + goal_id+1（版本递增，乐观锁语义同 pause/resume）；
      status/turns_used/max_turns/completed_at/audit_evidence/last_stop_reason 全保留
      （paused 目标编辑后仍 paused，续跑链按新 objective 走）。
    - objective 空白 → GoalError（裸 GoalError，非子类）；无记录 → NoGoalError；
      终态 → TerminalGoalError（指路 clear 重建）；版本不符 → StaleGoalVersion。
    """
    obj = (objective or "").strip()
    if not obj:
        raise GoalError("goal 目标文本不能为空")
    out: list[dict] = []

    def _mutate(goals: dict, rec: dict) -> bool:
        status = str(rec.get("status", GOAL_ACTIVE))
        _check_version(rec, expected_goal_id)
        if status in TERMINAL_STATUSES:
            raise TerminalGoalError("goal 已终态（" + status + "），不可变更；/goal clear 后重建")
        rec["objective"] = obj
        rec["goal_id"] = _as_int(rec.get("goal_id", 0), 0) + 1
        goals[thread_id] = rec
        out.append(rec)
        return True

    _guarded_mutate(path, thread_id, _mutate)
    return Goal.from_dict(out[-1], thread_id)


def goal_resume(path: Path | None = None, thread_id: str = "", expected_goal_id: int | None = None) -> Goal:
    """paused/blocked → active（#27：blocked 亦可重启，清触发计数 + 断链留痕）；

    已 active 显式报错；终态 → TerminalGoalError；无记录 → NoGoalError。
    重启成功时同一次原子写内 pop last_stop_reason 并清空回合计数 / execute 失败连击 /
    无汇报连击（#404）/ 无进展检测连击与变更旗（#406），自动续跑链全量重启。

    #410: 内存计数清空（empty_turns/execute_failures/doom_pause/progress_streaks/
    no_progress）移到护栏成功之后——写盘失败/并发冲突时不得白白清掉触发计数
    （重启未生效则计数应保持）。
    """
    out: list[dict] = []

    def _mutate(goals: dict, rec: dict) -> bool:
        status = str(rec.get("status", GOAL_ACTIVE))
        _check_version(rec, expected_goal_id)
        if status in TERMINAL_STATUSES:
            raise TerminalGoalError("goal 已终态（" + status + "），不可恢复；/goal clear 后重建")
        if status not in (GOAL_PAUSED, GOAL_BLOCKED):
            raise GoalError("goal 已 active，无需 resume")
        rec.pop("last_stop_reason", None)
        rec.pop("pending_approval", None)  # #47
        _open_active_segment(rec)  # #401: 重启即打开新的 active 时长段（paused 期间已结算，不计入）
        rec["status"] = GOAL_ACTIVE
        goals[thread_id] = rec
        out.append(rec)
        return True

    _guarded_mutate(path, thread_id, _mutate)
    clear_empty_turns(thread_id)
    clear_execute_failures(thread_id)
    clear_doom_pause(thread_id)  # #66: harness 拦截自动暂停 pending flag
    clear_progress_streaks(thread_id)  # #404: 无汇报连击 + 已汇报旗（重启重新计数）
    clear_no_progress(thread_id)  # #406: 无进展检测两连击 + nudge 旗 + 变更旗（重启重新计数）
    return Goal.from_dict(out[-1], thread_id)


def goal_block(path: Path | None = None, thread_id: str = "", reason: str = "") -> Goal:
    """active → blocked（#27，非终态；/goal resume 重启并清触发计数）。

    三个触发源：回合 fatal error / 3 连空回合 / 3 连 execute 失败（同名同参）。
    reason strip 后为空 → GoalError；终态 → TerminalGoalError；
    非 active（paused/blocked）→ GoalError（指路 resume/clear）；无记录 → NoGoalError。
    status + last_stop_reason 一次原子写。
    """
    reason = str(reason).strip()
    if not reason:
        raise GoalError("block reason 为空，不阻断")
    out: list[dict] = []

    def _mutate(goals: dict, rec: dict) -> bool:
        status = str(rec.get("status", GOAL_ACTIVE))
        if status in TERMINAL_STATUSES:
            raise TerminalGoalError("goal 已终态（" + status + "），不可阻断；/goal clear 后重建")
        if status != GOAL_ACTIVE:
            raise GoalError("goal 非 active（status=" + status + "），无需阻断（/goal resume 重启或 /goal clear）")
        rec["status"] = GOAL_BLOCKED
        rec["last_stop_reason"] = reason
        rec.pop("pending_approval", None)  # #47
        _close_active_segment(rec)  # #401: blocked 非 active——结算当前 active 段（阻断期间不计时）
        goals[thread_id] = rec
        out.append(rec)
        return True

    _guarded_mutate(path, thread_id, _mutate)
    return Goal.from_dict(out[-1], thread_id)


def goal_update(
    path: Path | None = None,
    thread_id: str = "",
    status: str = "",
    reason: str = "",
    expected_goal_id: int | None = None,
) -> Goal:
    """#28 模型侧 goal_update（update_goal 工具）：active → blocked（status 白名单 = GOAL_UPDATE_STATUSES）。

    与 goal_block（harness 路径，不 bump 版本）的差异：
    - status 白名单仅 blocked（complete 只能走 complete_goal；pause/resume 是 /goal 人类命令面）；
    - reason 必填（strip 后非空）；goal_id +1（乐观版本 bump）；
    - 非终态：/goal resume 可重启（清触发计数并 pop last_stop_reason，见 goal_resume）。
    检查顺序：status 白名单 → 空 reason → 记录存在 → 终态 → active → 乐观版本。
    """
    st = str(status or "").strip().lower()
    if st not in GOAL_UPDATE_STATUSES:
        raise GoalError(
            "update_goal status 白名单仅可写 'blocked'（你传了 '" + st + "'）"
            " | complete 只能走 complete_goal；pause/resume 是 /goal 人类命令面"
        )
    reason = str(reason or "").strip()
    if not reason:
        raise GoalError("blocked reason 为空，不记录")
    out: list[dict] = []

    def _mutate(goals: dict, rec: dict) -> bool:
        status_now = str(rec.get("status", GOAL_ACTIVE))
        if status_now in TERMINAL_STATUSES:
            raise TerminalGoalError("goal 已终态（" + status_now + "），不可更新；/goal clear 后重建")
        if status_now != GOAL_ACTIVE:
            raise GoalError("goal 非 active（status=" + status_now + "）；/goal resume 重启或 /goal clear")
        _check_version(rec, expected_goal_id)
        rec["status"] = GOAL_BLOCKED
        rec["last_stop_reason"] = reason
        rec["goal_id"] = _as_int(rec.get("goal_id", 0), 0) + 1
        _close_active_segment(rec)  # #401: blocked 非 active——结算当前 active 段
        goals[thread_id] = rec
        out.append(rec)
        return True

    _guarded_mutate(path, thread_id, _mutate)
    return Goal.from_dict(out[-1], thread_id)


def goal_clear(path: Path | None = None, thread_id: str = "", expected_goal_id: int | None = None) -> Goal:
    """任意状态删除该线程 goal 记录（留 int 墓碑保持 goal_id +1 序列），返回被删 Goal；无记录 → NoGoalError。

    #407: 清除时记历史（ended_by="clear"，goal_id 去重——终态迁移已记录过不双记；
    历史存 sibling 键，墓碑清除后存活）。耗时口径 = 结算打开中 active 段后的快照
    （副本结算，rec 本体不动——返回 Goal 形状零变化）。
    """
    out: list[Goal] = []

    def _mutate(goals: dict, rec: dict) -> bool:
        _check_version(rec, expected_goal_id)
        out.append(Goal.from_dict(rec, thread_id))
        snap = dict(rec)
        _close_active_segment(snap)
        _append_history(goals, thread_id, snap, "clear")
        goals[thread_id] = _as_int(rec.get("goal_id", 0), 0)
        return True

    _guarded_mutate(path, thread_id, _mutate)
    return out[-1]


def goal_status(path: Path | None = None, thread_id: str = "") -> Goal | None:
    """只读查询该线程 goal（无记录 → None，不报错）。"""
    rec = load_goals(path).get(thread_id)
    if rec is None:
        return None
    return Goal.from_dict(rec, thread_id)


def goal_complete(
    path: Path | None = None,
    thread_id: str = "",
    audit_evidence: str = "",
    expected_goal_id: int | None = None,
    audit_conclusion: str | None = None,
    audit_details: str | None = None,
) -> Goal:
    """唯一 complete 写路径：active/paused → complete，记 audit_evidence + completed_at（UTC ISO）。

    evidence strip 后为空 → EvidenceRequiredError；终态 → TerminalGoalError；无记录 → NoGoalError。
    #402: audit_conclusion/audit_details 可选（完成审计结论 PASS/PASS+NOTES/人工确认 与
    verify 报告/未达条目一并记录；goal_request_audit 已写的 audit_requested_at 保留 = 完整审计周期）。
    """
    evidence = (audit_evidence or "").strip()
    if not evidence:
        raise EvidenceRequiredError("complete 必须附审计证据（命令输出/测试结果/文件变更清单）；无证据不得标记完成")
    out: list[dict] = []

    def _mutate(goals: dict, rec: dict) -> bool:
        status = str(rec.get("status", GOAL_ACTIVE))
        _check_version(rec, expected_goal_id)
        if status in TERMINAL_STATUSES:
            raise TerminalGoalError("goal 已终态（" + status + "）；/goal clear 后重建")
        rec["status"] = GOAL_COMPLETE
        rec["completed_at"] = datetime.now(timezone.utc).isoformat()
        rec["audit_evidence"] = evidence
        # #402: 审计结论（PASS/PASS+NOTES/人工确认 + verify 报告/未达条目；
        # goal_request_audit 已写的 audit_requested_at 保留 = 完整审计周期）
        if audit_conclusion and str(audit_conclusion).strip():
            rec["audit_conclusion"] = str(audit_conclusion).strip()
        if audit_details and str(audit_details).strip():
            rec["audit_details"] = str(audit_details).strip()
        _close_active_segment(rec)  # #401: 终态结算当前 active 段
        _append_history(goals, thread_id, rec, "complete")  # #407: 终态迁移记历史（goal_id 去重）
        goals[thread_id] = rec
        out.append(rec)
        return True

    _guarded_mutate(path, thread_id, _mutate)
    return Goal.from_dict(out[-1], thread_id)


def goal_request_audit(
    path: Path | None = None,
    thread_id: str = "",
    audit_evidence: str = "",
    expected_goal_id: int | None = None,
) -> Goal:
    """#402 两段式 complete 第一段：complete 申请 → 待审计（goal 保持原状态不翻）。

    记 audit_evidence + audit_requested_at（UTC ISO），并清旧审计结论（新申请 = 新审计周期）。
    幂等重放安全：已待审计（requested_at 在、无结论、同证据）→ 不重写时间戳原样返回
    （HITL 挂起/恢复会让工具层重入 complete_goal，不得重复记账）。
    证据空 → EvidenceRequiredError；终态 → TerminalGoalError；无记录 → NoGoalError（与 goal_complete 同门）。

    #410: 写盘经 _guarded_mutate（幂等重放 = mutate 返回 False no-op 不写盘）。
    """
    evidence = (audit_evidence or "").strip()
    if not evidence:
        raise EvidenceRequiredError("complete 必须附审计证据（命令输出/测试结果/文件变更清单）；无证据不得标记完成")
    out: list[dict] = []

    def _mutate(goals: dict, rec: dict) -> bool:
        status = str(rec.get("status", GOAL_ACTIVE))
        _check_version(rec, expected_goal_id)
        if status in TERMINAL_STATUSES:
            raise TerminalGoalError("goal 已终态（" + status + "）；/goal clear 后重建")
        if (
            rec.get("audit_requested_at")
            and not rec.get("audit_conclusion")
            and str(rec.get("audit_evidence") or "") == evidence
        ):
            return False  # 幂等重放：不重写申请时间戳（#410 护栏语义——no-op 不写盘）
        rec["audit_evidence"] = evidence
        rec["audit_requested_at"] = datetime.now(timezone.utc).isoformat()
        rec.pop("audit_conclusion", None)
        rec.pop("audit_details", None)
        rec.pop("audit_checked_at", None)
        goals[thread_id] = rec
        out.append(rec)
        return True

    rec = _guarded_mutate(path, thread_id, _mutate)
    if out:
        return Goal.from_dict(out[-1], thread_id)
    return Goal.from_dict(rec, thread_id)


def goal_record_audit_result(
    path: Path | None = None,
    thread_id: str = "",
    conclusion: str = "",
    details: str = "",
    expected_goal_id: int | None = None,
) -> Goal:
    """#402 两段式 complete：审计结论落盘（FAIL/ERROR 路径——goal 保持原状态，goal_id 不变）。

    纯追加字段（status/turns_used 不动）：audit_conclusion/audit_details/audit_checked_at。
    conclusion 空 → GoalError；终态 → TerminalGoalError（完成后不再追加）；无记录 → NoGoalError。

    #410: 写盘经 _guarded_mutate（全部 mutator 唯一写入口不变量）。
    """
    conclusion = str(conclusion or "").strip()
    if not conclusion:
        raise GoalError("审计结论为空，不记录")
    details = str(details or "").strip()  # 输入归一（纯字符串操作，#410 收口时外提避免嵌套作用域自引用）
    out: list[dict] = []

    def _mutate(goals: dict, rec: dict) -> bool:
        status = str(rec.get("status", GOAL_ACTIVE))
        _check_version(rec, expected_goal_id)
        if status in TERMINAL_STATUSES:
            raise TerminalGoalError("goal 已终态（" + status + "），不再记录审计结论")
        rec["audit_conclusion"] = conclusion
        if details:
            rec["audit_details"] = details
        else:
            rec.pop("audit_details", None)
        rec["audit_checked_at"] = datetime.now(timezone.utc).isoformat()
        goals[thread_id] = rec
        out.append(rec)
        return True

    _guarded_mutate(path, thread_id, _mutate)
    return Goal.from_dict(out[-1], thread_id)


def _detect_exhausted_kind(rec: dict) -> str | None:
    """#401: 终态成因判定（tokens → time → None=回合预算）；调用前须已结算 active 段。"""
    probe = Goal.from_dict(rec)
    if goal_tokens_exhausted(probe):
        return "tokens"
    if goal_time_exhausted(probe):
        return "time"
    return None


def goal_mark_budget_exhausted(
    path: Path | None = None,
    thread_id: str = "",
    expected_goal_id: int | None = None,
    kind: str | None = None,
) -> Goal:
    """active/paused → budget_limited（预算轮结束后由前端调用；终态）。

    #401: 结算当前 active 段并落成因标记 budget_exhausted_kind（"tokens"/"time"；
    回合预算耗尽无标记）——状态行据此区分时间/token 耗尽，复活判定门控同源。
    kind 显式传入时以传入值为准（仅接受 "tokens"/"time"，其余忽略走自动判定）。
    """
    out: list[dict] = []

    def _mutate(goals: dict, rec: dict) -> bool:
        status = str(rec.get("status", GOAL_ACTIVE))
        _check_version(rec, expected_goal_id)
        if status in TERMINAL_STATUSES:
            raise TerminalGoalError("goal 已终态（" + status + "），不可再标 budget_limited")
        _close_active_segment(rec)
        exhausted_kind = kind
        if exhausted_kind not in ("tokens", "time"):
            exhausted_kind = _detect_exhausted_kind(rec)
        if exhausted_kind in ("tokens", "time"):
            rec["budget_exhausted_kind"] = exhausted_kind
        rec["status"] = GOAL_BUDGET_LIMITED
        _append_history(goals, thread_id, rec, "budget_limited")  # #407: 终态迁移记历史（复活后 goal_id+1 再迁移 = 新条目）
        goals[thread_id] = rec
        out.append(rec)
        return True

    _guarded_mutate(path, thread_id, _mutate)
    return Goal.from_dict(out[-1], thread_id)


def _clamp_budget_value(value, hi: int, field: str):
    """#401: 预算值容错钳制（None 透传=该维不变；非数字 warning 回落 None；钳 [0, hi]）。"""
    if value is None:
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        logging.warning("goal_adjust_budgets %s 非数字，该维不变: %r", field, value)
        return None
    return max(0, min(n, hi))


def _try_revive_budget_limited(rec: dict, cause: str | None) -> bool:
    """#401: budget_limited → active 复活判定（显式人类操作的唯一复活路径）。

    成因门控：仅 token/时间耗尽标记（cause，调用方在新预算写入**前**捕获/推断，
    旧记录无标记按旧已用值推断）可复活；回合预算（max_turns）耗尽不复活
    （max_turns 语义不变，不在本能力范围）。
    复活条件 = 新预算下任一维度都不再耗尽（调高或 off）；仍耗尽 → 保持终态。
    复活 = 清终态标记（status/budget_exhausted_kind/last_stop_reason/pending_approval）
    + 打开新 active 时长段 + goal_id+1（调用方负责）；turns_used/tokens_used/active_seconds 保留。
    返回是否复活。
    """
    if cause not in ("tokens", "time"):
        return False  # 回合预算耗尽或成因不明 → 不复活
    probe = Goal.from_dict(rec)
    if goal_tokens_exhausted(probe) or goal_time_exhausted(probe):
        return False  # 新预算仍耗尽（调低/未变）→ 保持终态
    rec["status"] = GOAL_ACTIVE
    rec.pop("budget_exhausted_kind", None)
    rec.pop("last_stop_reason", None)
    rec.pop("pending_approval", None)
    _open_active_segment(rec)
    return True


def goal_adjust_budgets(
    path: Path | None = None,
    thread_id: str = "",
    token_budget: int | None = None,
    time_budget: int | None = None,
    expected_goal_id: int | None = None,
) -> tuple[Goal, bool]:
    """#401: 调整目标 token/时间预算（人类命令面 /goal budget|timeout 共用；模型侧无此权限）。

    - token_budget/time_budget：None = 该维不变；0 = 不限（off）；>0 = 新预算。
      两者皆 None → GoalError（无调整维度）；非数字 warning 回落该维不变。
    - 无记录 → NoGoalError；complete（终态）→ TerminalGoalError；版本不符 → StaleGoalVersion。
    - budget_limited：新预算不再耗尽（调高/off）→ 复活 active（_try_revive_budget_limited：
      已用计数保留、终态标记清除、goal_id+1、打开新 active 段）；仍耗尽 → 保持终态。
    - active/paused/blocked：写入预算不翻状态；预算低于已用时 continuation_decision
      自然产出收尾交接轮（既有 budget 路径，收尾轮跑完后由 after_turn 落终态）。
    返回 (新 Goal, 是否复活)。任何成功调整 goal_id+1（版本语义同 goal_edit）。
    """
    if token_budget is None and time_budget is None:
        raise GoalError("无预算维度可调整（token_budget/time_budget 至少传一个）")
    out: list[tuple[Goal, bool]] = []

    def _mutate(goals: dict, rec: dict) -> bool:
        status = str(rec.get("status", GOAL_ACTIVE))
        _check_version(rec, expected_goal_id)
        if status == GOAL_COMPLETE:
            raise TerminalGoalError("goal 已完成（终态），预算不可调；/goal clear 清除后可新建")
        # #401: 成因在新预算写入**前**捕获（旧记录无标记按旧已用值推断——写入后推断会被新预算污染）
        cause = rec.get("budget_exhausted_kind")
        if status == GOAL_BUDGET_LIMITED and cause not in ("tokens", "time"):
            cause = _detect_exhausted_kind(rec)
        tb = _clamp_budget_value(token_budget, _MAX_TOKEN_BUDGET, "token_budget")
        db = _clamp_budget_value(time_budget, _MAX_TIME_BUDGET, "time_budget")
        if tb is not None:
            rec["token_budget"] = tb
        if db is not None:
            rec["time_budget"] = db
        revived = status == GOAL_BUDGET_LIMITED and _try_revive_budget_limited(rec, cause)
        rec["goal_id"] = _as_int(rec.get("goal_id", 0), 0) + 1
        goals[thread_id] = rec
        out.append((Goal.from_dict(rec, thread_id), revived))
        return True

    _guarded_mutate(path, thread_id, _mutate)
    return out[-1]


def goal_note_turn(path: Path | None = None, thread_id: str = "") -> Goal:
    """turns_used = min(+1, max_turns)（续跑入队后调用；max_turns=0 不限档不钳顶）；无记录 → NoGoalError。

    续跑链活着 = 上次停止原因作废（last_stop_reason 清除，status 行不再带「已停」尾注）。

    #410: 经并发护栏写入——与 /goal 命令写（pause/edit/clear）撞车时携新快照重试，
    不得把已 pause/clear 的记录静默覆盖回旧值（clear → 重试命中墓碑 → NoGoalError）。
    """
    out: list[dict] = []

    def _mutate(goals: dict, rec: dict) -> bool:
        m = _as_int(rec.get("max_turns", DEFAULT_GOAL_MAX_TURNS), DEFAULT_GOAL_MAX_TURNS)
        rec["turns_used"] = _as_int(rec.get("turns_used", 0), 0) + 1 if m == 0 else min(_as_int(rec.get("turns_used", 0), 0) + 1, m)
        rec.pop("last_stop_reason", None)
        rec.pop("pending_approval", None)  # #47: 续跑链活着 = 待审批注记同样作废
        goals[thread_id] = rec
        out.append(rec)
        return True

    _guarded_mutate(path, thread_id, _mutate)
    return Goal.from_dict(out[-1], thread_id)


def goal_note_stop_reason(path: Path | None = None, thread_id: str = "", reason: str = "") -> Goal:
    """链断裂留痕（diagnosing-bugs /goal 修复）：记录该轮未续跑的 reason（如「3 连空回合（零工具调用）」）。

    纯追加字段，不改 status/turns_used；commands.goal_text 与 /goal resume 重启手柄
    读此字段给断链原因与重启指引。无记录 → NoGoalError；非 active → 显式 GoalError。
    """
    reason = str(reason).strip()
    if not reason:
        raise GoalError("stop reason 为空，不记录")
    out: list[dict] = []

    def _mutate(goals: dict, rec: dict) -> bool:
        status = str(rec.get("status", GOAL_ACTIVE))
        if status in TERMINAL_STATUSES:
            raise TerminalGoalError("goal 已终态（" + status + "），不再记录停止原因")
        if status != GOAL_ACTIVE:
            raise GoalError("goal 非 active（status=" + status + "），无需记录停止原因")
        rec["last_stop_reason"] = reason
        rec.pop("pending_approval", None)  # #47: 新断链痕取代待审批注记（两标记互斥）
        goals[thread_id] = rec
        out.append(rec)
        return True

    _guarded_mutate(path, thread_id, _mutate)
    return Goal.from_dict(out[-1], thread_id)


def goal_note_pending_approval(path: Path | None = None, thread_id: str = "") -> Goal:
    """#47: 待审批标记（源 B：轮以悬挂 HITL 审批收尾且放弃——被拒/未响应）：pending_approval=True。

    纯追加字段，不改 status/turns_used，也不写 last_stop_reason（goal 保持 active、不算失败）；
    commands.goal_text 读此字段显示「待审批」尾注，续跑触发器 = 该线程下一条用户消息
    （不做立即自动重发，防同 gated 调用被拒死循环；continuation_decision 的
    outcome=abandon × src=interrupt-pending 路由不写断链痕，故自动续跑链不受此门影响）。
    无记录 → NoGoalError；终态 → TerminalGoalError；非 active → 显式 GoalError（与 goal_note_stop_reason 同门）。
    """
    out: list[dict] = []

    def _mutate(goals: dict, rec: dict) -> bool:
        status = str(rec.get("status", GOAL_ACTIVE))
        if status in TERMINAL_STATUSES:
            raise TerminalGoalError("goal 已终态（" + status + "），不再记录待审批")
        if status != GOAL_ACTIVE:
            raise GoalError("goal 非 active（status=" + status + "），无需记录待审批")
        rec["pending_approval"] = True
        rec.pop("last_stop_reason", None)  # #47: 待审批注记取代旧断链痕（两标记互斥）
        goals[thread_id] = rec
        out.append(rec)
        return True

    _guarded_mutate(path, thread_id, _mutate)
    return Goal.from_dict(out[-1], thread_id)


def goal_note_tokens(
    path: Path | None = None,
    thread_id: str = "",
    delta: int | float = 0,
    *,
    source: str = "main",
) -> Goal:
    """#24: token 记账（事件级汇总含子代理 LLM 调用）：tokens_used += delta（有预算时钳顶）。

    范式同 goal_note_stop_reason（纯追加字段，不改 status/turns_used）。
    - delta=int(delta) 失败 -> GoalError（消息带指引）；负数/零 -> no-op 不写盘
    - 记录缺 token_budget 键（旧记录）视为 0=不钳
    - 无记录 -> NoGoalError；终态 -> TerminalGoalError；非 active（paused）-> GoalError
    - #405: source ∈ {"main", "sub"}——构成桶记账（main=主代理事件流 / sub=流外子代理：
      后台任务与 verify 审计）；两桶记实际消耗不钳，tokens_used 钳顶口径不变；
      非法 source -> GoalError（代码级契约错误，响亮失败）
    """
    try:
        d = int(delta)
    except (TypeError, ValueError):
        raise GoalError("token delta 非数字（" + repr(delta) + "）；传整数 delta 或省略")
    if source not in ("main", "sub"):
        raise GoalError("token source 非法（" + repr(source) + "）；仅支持 main/sub")
    d = max(0, d)
    out: list[dict] = []

    def _mutate(goals: dict, rec: dict) -> bool:
        status = str(rec.get("status", GOAL_ACTIVE))
        if status in TERMINAL_STATUSES:
            raise TerminalGoalError("goal 已终态（" + status + "），不再记录 token")
        if status != GOAL_ACTIVE:
            raise GoalError("goal 非 active（status=" + status + "），无需记录 token")
        if d == 0:
            return False  # no-op 不写盘（#410: 护栏语义——状态门已过，零增量不落盘）
        used = _as_int(rec.get("tokens_used", 0), 0)
        b = _as_int(rec.get("token_budget", 0), 0)
        rec["tokens_used"] = min(used + d, b) if b > 0 else used + d
        # #405: 构成桶记实际消耗不钳（tokens_used 钳顶口径不变；source 校验已外提到护栏前）
        bucket = "sub_tokens" if source == "sub" else "main_tokens"
        rec[bucket] = _as_int(rec.get(bucket, 0), 0) + d
        goals[thread_id] = rec
        out.append(rec)
        return True

    rec = _guarded_mutate(path, thread_id, _mutate)
    if out:
        return Goal.from_dict(out[-1], thread_id)
    return Goal.from_dict(rec, thread_id)


def goal_note_progress(
    path: Path | None = None,
    thread_id: str = "",
    done: str = "",
    doing: str = "",
    blocked: str = "",
) -> Goal:
    """#404: 写入进度汇报（模型侧 report_progress 工具的唯一写路径；GUI 卡片/#402 审计同读此字段）。

    - done/doing 必填（空白折叠后非空，否则 GoalError）；blocked 可选（空 → 格式渲染 "none"）；
    - 写入 = 旧 progress 降级 progress_prev + 新 progress（format_progress_report 稳定
      单行格式带 UTC 时间戳）同一次原子写；只保留最新 + 上一份，不建历史流水（历史归 #407）；
    - 纯追加字段：不改 status/turns_used、不 bump goal_id（乐观版本不动，范式同
      goal_note_tokens/goal_note_stop_reason）；
    - 状态门：非终态（active/paused/blocked）均可写——进度是纯元数据，不影响续跑链，
      paused/blocked 会话手动对话时也可汇报；终态 → TerminalGoalError；无记录 → NoGoalError；
    - 成功后置「本轮已汇报」内存旗并把无汇报连击清零（after_turn 消费旗；直调本函数
      无 after_turn 也生效）。

    #410: 写盘经 _guarded_mutate（全部 mutator 唯一写入口不变量）；输入归一（done/doing
    空白折叠 + 空检查）外提到护栏前（范式同 goal_note_stop_reason）；内存旗/连击清零
    在护栏成功后执行（写盘失败/并发冲突不置旗不清零，与 goal_resume 内存清空同语义）。
    """
    done_flat = " ".join(str(done or "").split())
    doing_flat = " ".join(str(doing or "").split())
    if not done_flat:
        raise GoalError("progress 汇报 done 为空，不记录")
    if not doing_flat:
        raise GoalError("progress 汇报 doing 为空，不记录")
    out: list[dict] = []

    def _mutate(goals: dict, rec: dict) -> bool:
        status_now = str(rec.get("status", GOAL_ACTIVE))
        if status_now in TERMINAL_STATUSES:
            raise TerminalGoalError("goal 已终态（" + status_now + "），不再记录进度；/goal clear 后重建")
        reported_at = datetime.now(timezone.utc).isoformat()
        prev = rec.get("progress")
        if prev is not None:
            rec["progress_prev"] = prev
        rec["progress"] = format_progress_report(done, doing, blocked, reported_at)
        goals[thread_id] = rec
        out.append(rec)
        return True

    _guarded_mutate(path, thread_id, _mutate)
    goal = Goal.from_dict(out[-1], thread_id)
    # #404: 本轮「已汇报」旗 + 连击清零（after_turn 消费旗不再 +1；下一回合起重新计数）
    note_progress_reported(thread_id, goal.goal_id)
    _PROGRESS_STREAKS.setdefault(str(thread_id), {})[goal.goal_id] = 0
    return goal


def goal_tokens_composition(goal: Goal | None) -> str:
    """#405: token 构成行（「主代理 X + 子代理 Y」）；无构成数据返回 ""（展示端跳过）。

    数据门 = sub_tokens > 0：子代理记账（后台任务/verify 审计）存在时才区分构成；
    纯主代理消耗（旧记录/未派活）不显示——展示面零漂移。
    """
    if goal is None or goal.sub_tokens <= 0:
        return ""
    return "主代理 {0} + 子代理 {1}".format(goal.main_tokens, goal.sub_tokens)


# ---------------------------------------------------------------- #405 在途后台子代理台账
#
# 内存台账（main_tid -> {task_id: 子代理名}）：BackgroundTaskRegistry.submit 登记、
# _finalize 清除（含取消早退路径）；continuation_decision 经 ctx["bg_inflight"] 读取，
# 有在途任务时续跑 prompt 附「等待明示」（bg_wait_note）——防续跑轮重复派发同类任务。
# 纪律同 _COMPACTION_NOTED：仅内存、thread 作用域、生产不主动回收；进程重启即清空
# （在途任务线程同样不存活，台账与事实一致）。


_BG_INFLIGHT: dict[str, dict[str, str]] = {}


def note_bg_task(thread_id: str, task_id: str, subagent_name: str = "") -> None:
    """登记一个在途后台子代理任务（#405；registry.submit 调用）。"""
    tid = str(thread_id or "")
    if not tid or not str(task_id or ""):
        return
    _BG_INFLIGHT.setdefault(tid, {})[str(task_id)] = str(subagent_name or "")


def clear_bg_task(thread_id: str, task_id: str) -> None:
    """清除一个已终结后台任务的在途登记（#405；registry._finalize 调用，幂等）。"""
    tid = str(thread_id or "")
    entry = _BG_INFLIGHT.get(tid)
    if entry is None:
        return
    entry.pop(str(task_id or ""), None)
    if not entry:
        _BG_INFLIGHT.pop(tid, None)


def bg_inflight_names(thread_id: str) -> list[str]:
    """该会话在途后台子代理名清单（#405；排序去重——prompt 文本稳定可测）。"""
    entry = _BG_INFLIGHT.get(str(thread_id or ""))
    if not entry:
        return []
    return sorted({name for name in entry.values() if str(name).strip()})


def clear_bg_inflight(thread_id: str | None = None) -> None:
    """清在途台账：thread_id=None 全清；否则仅清该会话。用于测试清理；生产不主动回收。"""
    if thread_id is None:
        _BG_INFLIGHT.clear()
    else:
        _BG_INFLIGHT.pop(str(thread_id), None)


# ---------------------------------------------------------------- 触发判定（纯函数）


@dataclass(frozen=True)
class ContinuationDecision:
    """自动续跑决策：kind ∈ {continuation, budget, none}。

    - continuation：常规续跑轮，prompt 为续跑轮输入
    - budget：末轮（收尾交接轮），prompt 为交接轮输入
    - none：不续跑，reason 为一句话说明
    """

    kind: str
    prompt: str | None = None
    reason: str | None = None
    new_turns_used: int | None = None
    # #47: 断链不写 last_stop_reason 失败痕（源 B 待审批改走 goal_note_pending_approval）
    no_stop_mark: bool = False


def goal_turns_exhausted(goal: Goal | None) -> bool:
    """#23: 回合预算是否耗尽（max_turns=0 不限档恒 False；goal=None 亦 False）。"""
    if goal is None:
        return False
    m = goal.max_turns
    return m > 0 and goal.turns_used >= m


def goal_tokens_exhausted(goal: Goal | None) -> bool:
    """#24: token 预算是否耗尽（token_budget=0/None 不限档恒 False；goal=None 亦 False）。"""
    if goal is None:
        return False
    b = goal.token_budget
    return b is not None and b > 0 and goal.tokens_used >= b


def goal_max_turns_label(max_turns: int) -> str:
    """#23: 展示分母（max_turns=0 不限档 → ∞）。"""
    return "∞" if int(max_turns) == 0 else str(max_turns)


# ---------------------------------------------------------------- #401 活动时长记账


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(value) -> datetime | None:
    """ISO 时间戳容错解析（损坏/缺失 → None，不炸）；naive 时间按 UTC 处理。"""
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _close_active_segment(rec: dict, now: datetime | None = None) -> None:
    """把当前打开的 active 段结算进 active_seconds 并清除 active_since（幂等；时钟回拨钳 0）。"""
    since = _parse_iso(rec.get("active_since"))
    rec.pop("active_since", None)
    if since is None:
        return
    elapsed = max(0, int(((now or _utcnow()) - since).total_seconds()))
    rec["active_seconds"] = _as_int(rec.get("active_seconds", 0), 0) + elapsed


def _open_active_segment(rec: dict, now: datetime | None = None) -> None:
    """打开新的 active 段（active_since = now；新建/resume/复活调用）。"""
    rec["active_since"] = (now or _utcnow()).isoformat()


def goal_active_seconds(goal: Goal | None, now: datetime | None = None) -> int:
    """#401: 累计活动秒数 = 已结算 active_seconds + 当前打开段（若有）的流逝秒数。"""
    if goal is None:
        return 0
    total = goal.active_seconds
    since = _parse_iso(goal.active_since)
    if since is not None:
        total += max(0, int(((now or _utcnow()) - since).total_seconds()))
    return total


def goal_time_exhausted(goal: Goal | None, now: datetime | None = None) -> bool:
    """#401: 时间预算是否耗尽（time_budget=0/None 不限档恒 False；goal=None 亦 False）。"""
    if goal is None:
        return False
    b = goal.time_budget
    if b is None or b <= 0:
        return False
    return goal_active_seconds(goal, now) >= b


def goal_budget_label(goal: Goal | None) -> str:
    """#401: 状态标签（CLI/TUI/GUI 共用）：budget_limited 区分 token/时间/回合耗尽
    （优先落盘成因标记 budget_exhausted_kind，旧记录无标记按已用值推断）；
    其余状态与 GOAL_STATUS_CN 一致。"""
    if goal is None:
        return ""
    if goal.status != GOAL_BUDGET_LIMITED:
        return GOAL_STATUS_CN.get(goal.status, goal.status)
    kind = goal.budget_exhausted_kind
    if kind in _BUDGET_EXHAUSTED_LABELS:
        return _BUDGET_EXHAUSTED_LABELS[kind]
    if goal_tokens_exhausted(goal):
        return _BUDGET_EXHAUSTED_LABELS["tokens"]
    if goal_time_exhausted(goal):
        return _BUDGET_EXHAUSTED_LABELS["time"]
    return GOAL_STATUS_CN[GOAL_BUDGET_LIMITED]


def progress_request_nudge(goal: Goal | None, ctx: dict | None) -> str | None:
    """#404: 无进度汇报索取文案（None = 不索取）。

    触发条件：goal 为 active 且无汇报连击 ≥ 阈值。阈值读 ctx["progress_every_turns"]
    （缺省 PROGRESS_EVERY_TURNS_DEFAULT；≤0 = 从不索取），连击读 ctx["progress_streak"]。
    只作为续跑输入的提醒追加（不做审批/门禁：不汇报不阻断干活，汇报与工作同轮即可）。
    """
    if goal is None or goal.status != GOAL_ACTIVE:
        return None
    ctx = ctx or {}
    try:
        every = int(ctx.get("progress_every_turns", PROGRESS_EVERY_TURNS_DEFAULT))
    except (TypeError, ValueError):
        every = PROGRESS_EVERY_TURNS_DEFAULT
    if every <= 0:
        return None
    try:
        streak = int(ctx.get("progress_streak", 0))
    except (TypeError, ValueError):
        streak = 0
    if streak < every:
        return None
    return (
        "进度汇报索取：已连续 {0} 轮未调用 report_progress。"
        "请先调用 report_progress 汇报当前进度（done/doing/blocked 三段文本；"
        "与本轮工作同轮调用即可，不消耗额外回合），再继续推进目标。".format(streak)
    )


def bg_wait_note(names) -> str:
    """#405: 有在途后台子代理任务时的续跑等待明示（附续跑 prompt 尾部）。

    不改续跑纪律文案本身（continuation_prompt 原文不动），只附在途事实与
    「不要重复派活」指令——任务结果由 registry 经 jump_in 自动注入主会话。
    """
    shown = "、".join(str(n) for n in names if str(n).strip()) or "（未标注）"
    return (
        f"[等待后台子代理] 本会话有在途后台子代理任务（{shown}），结果会自动注入本会话；"
        "不要重复派发同类任务；本轮只核对已完成条目并汇报现状，待结果注入后再继续。"
    )


def continuation_decision(goal: Goal | None, turn, ctx: dict | None = None) -> ContinuationDecision:  # noqa: C901
    """续跑判定唯一事实源（#302 D2 收口）：给出 kind + prompt + new_turns_used。"""
    ctx = ctx or {}
    tools = (getattr(turn, "tool_calls_count", 0) or 0)
    if goal is None:
        return ContinuationDecision("none", reason="无 goal")
    if goal.status != GOAL_ACTIVE:
        return ContinuationDecision("none", reason="goal 非 active（status=" + goal.status + "）")
    if goal_turns_exhausted(goal):
        return ContinuationDecision("none", reason="预算已耗尽")
    # #47: 断链条件按「轮终止源」分流（源 A 步数封顶 / 源 B 悬挂审批 / Esc 取消）
    src = getattr(turn, "termination_source", None)
    if getattr(turn, "outcome", None) == "cancel":
        return ContinuationDecision("none", reason=CANCEL_STOP_REASON)
    if getattr(turn, "outcome", None) == "abandon":
        if src == "interrupt-pending":
            return ContinuationDecision("none", reason=INTERRUPT_PENDING_STOP_REASON, no_stop_mark=True)
        if src != "step-cap":
            # 无终止源信息的旧式鸭子轮保持旧语义（记断链痕 + 不记账）
            return ContinuationDecision("none", reason="该轮 outcome=abandon")
        # 源 A（step-cap）落到下方各门：plan_mode / 悬挂 interrupt / sched / 空回合 / 预算
    if ctx.get("plan_mode"):
        return ContinuationDecision("none", reason="Plan 模式不续跑")
    if ctx.get("pending_interrupt"):
        return ContinuationDecision("none", reason="存在悬挂 HITL interrupt")
    if str(ctx.get("thread_id", "")).startswith("sched-"):
        return ContinuationDecision("none", reason="定时任务线程不续跑")
    if tools <= 0 and ctx.get("empty_turn_count", 0) >= EMPTY_TURN_TOLERANCE:
        return ContinuationDecision("none", reason=EMPTY_TURN_STOP_REASON)
    next_used = goal.turns_used + 1 if goal.max_turns == 0 else min(goal.turns_used + 1, goal.max_turns)
    if goal.max_turns > 0 and goal.turns_used + 1 >= goal.max_turns:
        return ContinuationDecision("budget", prompt=budget_prompt(goal, next_used), new_turns_used=next_used)
    if goal_tokens_exhausted(goal):
        return ContinuationDecision("budget", prompt=budget_prompt(goal, next_used), new_turns_used=next_used)
    if goal_time_exhausted(goal):
        # #401: 时间预算耗尽 → 同一收尾交接轮路径（终态标记由 after_turn 落，成因=time）
        return ContinuationDecision("budget", prompt=budget_prompt(goal, next_used), new_turns_used=next_used)
    prompt = continuation_prompt(goal, next_used)
    if tools <= 0 and ctx.get("empty_turn_count", 0) >= 1:
        prompt = prompt + "\n" + empty_turn_nudge(ctx.get("empty_turn_count", 0))
    # #404: 连续无汇报达阈值 → 追加「先汇报再继续」索取（只提醒不门禁；预算收尾轮不索取——
    # 收尾交接轮本身已要求结构化汇报）
    nudge = progress_request_nudge(goal, ctx)
    if nudge:
        prompt = prompt + "\n" + nudge
    # #406: 无进展 nudge（after_turn 经 _no_progress_scan 预算传入 ctx["np_nudges"]；
    # 只提醒不门禁——换路径或汇报；预算收尾轮不附——上方已早 return）
    for note_text in ctx.get("np_nudges") or []:
        note_text = str(note_text or "").strip()
        if note_text:
            prompt = prompt + "\n" + note_text
    # #405: 在途后台子代理 → 等待明示（防续跑轮重复派活；结果由 jump_in 自动注入）
    bg_names = [str(n) for n in (ctx.get("bg_inflight") or []) if str(n).strip()]
    if bg_names:
        prompt = prompt + "\n" + bg_wait_note(bg_names)
    return ContinuationDecision("continuation", prompt=prompt, new_turns_used=next_used)


def continuation_prompt(goal: Goal, next_turns_used: int | None = None) -> str:
    """自动续跑轮输入（codex continuation.md 纪律移植）。"""
    n = goal.turns_used + 1 if next_turns_used is None else int(next_turns_used)
    return (
        "[目标续跑 {0}/{1}] 自动续跑目标「{2}」。纪律：\n"
        "1) 只核对未完成条目：哪些还没完成、现在停在什么状态；已完成并确认的工作不重做；\n"
        "2) 对未完成部分继续执行——微调参数≠换方案；harness 拦截只拦本次，参数实质变化即自动恢复；不做目标外工作；\n"
        "3) 全部条目达成后必须调用 complete_goal 并附审计证据（命令输出/测试结果/文件变更清单），无证据不得标记完成；\n"
        "4) 若确实没有可执行动作则本轮不发起工具调用（自动续跑链自然终止）；\n"
        "5) 续跑不得缩小目标或更改成功标准；完成判定以原始 objective 为准；\n"
        "6) 不要从头再来：上一轮汇报里留了「下一步」的，就从那里接着做；没有留建议或已不适用的，直接换新路径继续。".format(
            n, goal_max_turns_label(goal.max_turns), goal.objective
        )
    )


def budget_prompt(goal: Goal, next_turns_used: int | None = None) -> str:
    """预算耗尽末轮（收尾交接轮）输入（codex budget_limit.md 纪律移植）。"""
    n = goal.turns_used + 1 if next_turns_used is None else int(next_turns_used)
    return (
        "[目标预算耗尽 {0}/{1}] 最后一续跑轮（收尾交接轮）。纪律：\n"
        "1) 禁止开新工作：不开新任务、不写新文件、不执行新命令；\n"
        "2) 产出结构化交接：\n"
        "## 已完成\n（逐条 + 证据：命令输出/测试结果/文件变更清单）\n"
        "## 未完成\n（逐条 + 原因 + 下一步）\n"
        "## 下一步\n（具体命令/文件清单，人可直接执行）\n"
        "3) 若目标实际已全部达成，仍可调用 complete_goal 并附审计证据；\n"
        "4) 不得因预算将尽标 complete；未完成部分写入报告与下一步。".format(
            n, goal_max_turns_label(goal.max_turns)
        )
    )


def goal_change_prompt(goal: Goal) -> str:
    """#29: /goal edit 链重启输入（[目标变更] 行，用户指令注入标记）。

    模型把该行当作用户指令而非自身状态读：以新目标为准，旧目标残局作废。
    objective 走位置参数 .format（objective 含字面花括号不炸）。
    """
    return (
        _GOAL_CHANGE_PREFIX + "新目标：{0}\n"
        "本行经 /goal edit 命令注入，是用户指令而非模型自身状态；请照此执行。\n"
        "纪律：\n"
        "1) 以新目标为准执行，旧目标残局与已排定的待办作废；\n"
        "2) 逐条审计已完成条目并附证据；可复用的成果不重做；\n"
        "3) 新目标全部达成后必须调用 complete_goal 并附审计证据，无证据不得标记完成。".format(
            goal.objective
        )
    )


# ---------------------------------------------------------------- #403 压缩钉住目标
#
# 压缩（src/context_compaction.py）生成摘要后，若本会话有在途目标（active/paused/
# blocked），由 harness 注入固定「Goal」段（不经模型改写）；同时置本线程的
# 「压缩后提醒」旗，after_turn 出续跑 prompt 时消费——压缩后首轮续跑输入附目标
# 状态与已完成条目提醒（若有），防重做。Goal 段只存在于摘要消息（checkpoint 历史），
# 不写 goals.json 之外的新存储；旗标仅内存。


# harness 注入的 Goal 段标题（harness 标记字面量：二次压缩识别并剥除旧段用，
# context_compaction._strip_goal_section 经本常量构造剥除模式——单一出处防漂移）。
GOAL_PIN_SECTION_HEADING = "## Goal (harness-injected, verbatim)"

# #403 接缝：已完成条目提醒的候选字段。#404（进度字段）/#402（审计记录）尚未合入——
# 防御式读取（completed_items_reminder 只读 goal 上存在的字段，不存在跳过）；
# 两 Issue 合入后在此扩展候选字段名（或给 Goal 加 dataclass 字段）即生效，
# 调用方无需改动。
_COMPLETED_ITEMS_ATTRS = ("progress", "progress_report", "completed_items")

# #403: 压缩后提醒旗（仅内存，thread_id 作用域；条目随进程寿命缓增，同
# _EMPTY_TURN_COUNTS 同款纪律，生产不主动回收）。压缩侧注入 Goal 段成功时置位，
# after_turn 出续跑 prompt 时消费（一次性：消费即清）。
_COMPACTION_NOTED: dict[str, bool] = {}


def note_compaction(thread_id: str) -> None:
    """标记该线程发生过带目标钉住的压缩（#403；压缩侧 context_compaction 调用）。"""
    tid = str(thread_id or "")
    if tid:
        _COMPACTION_NOTED[tid] = True


def consume_compaction(thread_id: str) -> bool:
    """读取并清除该线程的压缩旗（#403；一次性——第二次读 False）。"""
    return _COMPACTION_NOTED.pop(str(thread_id or ""), False)


def clear_compactions(thread_id: str | None = None) -> None:
    """清压缩旗：thread_id=None 全清；否则仅清该线程。用于测试清理；生产不主动回收。"""
    if thread_id is None:
        _COMPACTION_NOTED.clear()
    else:
        _COMPACTION_NOTED.pop(str(thread_id), None)


def _goal_usage_label(goal: Goal) -> str:
    """回合 + token 用量标签（Goal 段与压缩后提醒共用；max_turns=0 → ∞，无 token 预算 → 不限）。"""
    budget = str(goal.token_budget) if goal.token_budget else "不限"
    return "回合 {0}/{1} | token {2}/{3}".format(
        goal.turns_used, goal_max_turns_label(goal.max_turns), goal.tokens_used, budget
    )


def goal_compaction_section(goal: Goal) -> str:
    """#403: harness 在压缩摘要生成后注入的固定「Goal」段（不经模型改写）。

    内容 = objective 原文 + 状态 + 回合/token 用量 + complete 申请/审计状态。
    段内说明写明「与 Objective 节冲突时以本段为准」——模型生成的 Objective 节
    可能转述漂移，固定段（goals.json 只读快照）为准。标题带 harness 标记，
    供二次压缩识别并剥除旧段（context_compaction._strip_goal_section）。
    """
    evidence = goal.audit_evidence
    if isinstance(evidence, str) and evidence.strip():
        audit_line = "已记录审计证据：" + evidence.strip()
    else:
        audit_line = "未完成，无审计证据（complete_goal 必须附审计证据）"
    return "\n".join(
        (
            GOAL_PIN_SECTION_HEADING,
            "本段由 harness 在摘要生成后逐字注入、不经模型改写；与上文「## Objective」节"
            "不一致时以本段为准。",
            "- objective（原文）：" + goal.objective,
            "- 状态：{0}（{1}）".format(GOAL_STATUS_CN.get(goal.status, goal.status), goal.status),
            "- " + _goal_usage_label(goal),
            "- complete 申请/审计：" + audit_line,
        )
    )


def completed_items_reminder(goal) -> str | None:
    """#403: 已完成条目提醒（压缩后防重做；来自最近进度汇报/审计记录，若有）。

    防御式接缝：#404（进度字段）/#402（审计记录）尚未合入——只读 goal 上存在的
    候选字段（鸭子类型，同 continuation_decision 的 turn 约定），都不存在 → None
    （跳过）。#404/#402 合入后扩展 _COMPLETED_ITEMS_ATTRS 即生效，本函数与调用方
    （post_compaction_note）无需改动。
    """
    if goal is None:
        return None
    for attr in _COMPLETED_ITEMS_ATTRS:
        value = getattr(goal, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    evidence = getattr(goal, "audit_evidence", None)
    if isinstance(evidence, str) and evidence.strip():
        return evidence.strip()
    return None


def post_compaction_note(goal: Goal) -> str:
    """#403: 压缩后首轮续跑轮输入附注（after_turn 消费压缩旗后追加到续跑 prompt 尾部）。

    不改续跑纪律文案本身（纪律条款在 continuation_prompt/budget_prompt 原文不动），
    只附目标权威状态与已完成条目提醒（若有）。
    """
    lines = [
        "[压缩后提醒] 本会话刚经历上下文压缩。以下目标状态读自 goals.json，"
        "与摘要不一致时以本提醒为准：",
        "- objective：" + goal.objective,
        "- 状态：{0}（{1}） | {2}".format(
            GOAL_STATUS_CN.get(goal.status, goal.status), goal.status, _goal_usage_label(goal)
        ),
    ]
    reminder = completed_items_reminder(goal)
    if reminder:
        lines.append("- 已完成条目（不要重做）：" + reminder)
    return "\n".join(lines)


# ---------------------------------------------------------------- 回合后收口


@dataclass(frozen=True)
class AfterTurnResult:
    """回合后收口结果（CLI/TUI/GUI 三个适配器统一读取，前端不各自拼序列）。

    - kind: 续跑判定结论 "continuation" / "budget" / "none"（continuation_decision 原样透传）
    - prompt: kind ∈ {continuation, budget} 且 active=True 时为下轮输入（str），
      其余 None（active=False = 运行环境已收尾：不记账、不出 prompt；预算标记不受其门控）
    - budget_marked: 本轮输入带 [目标预算耗尽] 前缀且 goal_mark_budget_exhausted
      成功置终态（无记录 / 终态等 GoalError 吞没后保持 False）
    - blocked: #27 本轮 3 连空回合触发源把 goal 升级进 blocked 态成功（True；
      前端据此 notify；存储 GoalError 吞没后保持 False）
    - #47 no_stop_mark 路由：kind=none 且 no_stop_mark=True（源 B 待审批）走
      goal_note_pending_approval，goal 保持 active 且带 pending_approval 标记（不写
      last_stop_reason）；blocked=True 仅由 3 连空回合触发源产生
    - #66 paused: 本轮 harness 拦截信号（同名同参拦截连击达 DOOM_PAUSE_TOLERANCE）把 goal
      成功升级进 paused（True；前端据此 notify /goal resume 续跑）；存储 GoalError
      吞没后保持 False。#406 无进展暂停同走本字段（stop_reason 区分触发源；
      该路径 prompt 置 None 真正断链）
    """

    kind: str
    prompt: str | None = None
    budget_marked: bool = False
    blocked: bool = False
    paused: bool = False


def _budget_mark_text(user_input) -> str:
    """#302 D2 漂移 c：user_input 归一为纯文本再判预算标记前缀。

    提取规则：str 直取（现行路径零变化）；list 元素为 str 直取、dict 取
    "text" 键（仅当值为 str）、其余忽略，按序拼接；其他类型 → ""（永不命中）。
    list 路径从「静默跳过」变「显式判定」。
    """
    if isinstance(user_input, str):
        return user_input
    if isinstance(user_input, list):
        parts = []
        for item in user_input:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return ""


def _maybe_append_compaction_note(thread_id: str, goal: Goal | None, prompt: str | None) -> str | None:
    """#403: 消费本线程压缩旗——压缩后首轮续跑输入附目标状态注记。

    一次性语义：无论够不够附注，旗标即被消费（goal 缺失防御性跳过附注）。
    注记生成失败仅告警不断续跑链（返回原 prompt）。旗标由 context_compaction
    注入 Goal 段成功时置位（note_compaction）。
    """
    if not consume_compaction(thread_id) or goal is None:
        return prompt
    try:
        return (prompt or "") + "\n" + post_compaction_note(goal)
    except Exception:  # noqa: BLE001 - 注记失败不得断续跑链
        logging.warning("#403 压缩后提醒生成失败，使用原续跑输入", exc_info=True)
        return prompt


def _turn_delta_tokens(turn) -> int:
    """#406/#24: 本轮 token 消耗增量（last_usage.delta_tokens；容错 0）。"""
    lu = getattr(turn, "last_usage", None)
    if not isinstance(lu, dict):
        return 0
    try:
        return int(lu.get("delta_tokens", 0))
    except (TypeError, ValueError):
        return 0


def _no_progress_scan(thread_id, goal, active, turn, tdelta, repeat_threshold, change_threshold):
    """#406: 两类无进展检测（返回 = (附续跑输入的 nudge 文案列表, 暂停原因或 None)）。

    检测 2 先消费本轮文件变更旗再更新连击（cancel/abandon 轮不动计数，与
    note_turn_activity 同纪律；旗仍消费防跨轮悬挂）。阶段判定（暂停优先于
    nudge——暂停即断链，nudge 无意义）：
    - 连击 ≥ 阈值且未 nudge → nudge 文案（记 nudged_at，本轮不暂停）；
    - 已 nudge 且连击 > nudged_at（仍触发/升级）→ 暂停原因（检测 1 优先）。
    阈值 ≤0 = 对应检测禁用；goal 缺失/非 active / active=False → ([], None)。
    """
    changed = consume_file_changes(thread_id)
    if not active or goal is None or goal.status != GOAL_ACTIVE:
        return ([], None)
    if getattr(turn, "outcome", None) in ("cancel", "abandon"):
        return ([], None)
    gid = goal.goal_id
    streak1, nudged1 = no_progress_repeat_state(thread_id, gid)
    streak2 = note_turn_no_change(thread_id, gid, changed > 0, tdelta > 0)
    _, nudged2 = no_change_state(thread_id, gid)
    if repeat_threshold > 0 and streak1 >= repeat_threshold and nudged1 and streak1 > nudged1:
        return ([], no_progress_stop_reason("repeat", streak1))
    if change_threshold > 0 and streak2 >= change_threshold and nudged2 and streak2 > nudged2:
        return ([], no_progress_stop_reason("no_change", streak2))
    nudges: list[str] = []
    if repeat_threshold > 0 and streak1 >= repeat_threshold and not nudged1:
        mark_no_progress_nudged(thread_id, gid, streak1)
        nudges.append(no_progress_nudge("repeat", streak1))
    if change_threshold > 0 and streak2 >= change_threshold and not nudged2:
        mark_no_change_nudged(thread_id, gid, streak2)
        nudges.append(no_progress_nudge("no_change", streak2))
    return (nudges, None)


def _progress_count_after_turn(thread_id: str, goal: Goal | None, active: bool) -> int:
    """#404: 回合后更新无汇报连击（消费「本轮已汇报」旗：已汇报 → 清零，未汇报 → +1）。

    仅 goal active 时计数（索取只在 active 续跑面出现）；cancel/abandon 轮同样计数
    （该轮同样无汇报——索取只是提醒不阻断干活，多计无害）；active=False（运行环境
    收尾）或 goal 缺失/非 active → 只读不写（悬挂旗由 goal_resume 重启清零兜底）。
    """
    if active and goal is not None and goal.status == GOAL_ACTIVE:
        return note_turn_progress(
            thread_id, goal.goal_id, consume_progress_reported(thread_id, goal.goal_id)
        )
    return progress_streak(thread_id, goal.goal_id if goal is not None else None)


def after_turn(  # noqa: C901
    thread_id: str,
    turn,
    user_input,
    *,
    plan_mode: bool = False,
    active: bool = True,
    progress_every_turns: int = PROGRESS_EVERY_TURNS_DEFAULT,
    no_progress_repeat: int = NO_PROGRESS_REPEAT_DEFAULT,
    no_change_turns: int = NO_CHANGE_TURNS_DEFAULT,
) -> AfterTurnResult:
    """回合结束后的目标收口序列（CLI/TUI/GUI 单一收口点，纯逻辑不 import 任何前端）。

    序列（与各前端收口前手写实现的既有行为等价）：
    1. goal_status → continuation_decision（ctx 由本函数内部构造：
       thread_id / plan_mode / pending_interrupt（#302 D2：由
       turn.termination_source=="interrupt-pending" 内核推导，前端不再传参）/
       empty_turn_count（#25 内存计数）/ progress_streak + progress_every_turns
       （#404 无汇报连击与索取阈值），前端不再手拼 ctx）
    1b. #406: 两类无进展检测（_no_progress_scan）——nudge 经 ctx["np_nudges"]
        入 continuation_decision 附续跑输入；暂停原因 → goal_pause 断链
        （阈值 no_progress_repeat / no_change_turns 由前端从 Config 透传，
        缺省 goals.NO_PROGRESS_REPEAT_DEFAULT / NO_CHANGE_TURNS_DEFAULT）
    2. kind ∈ {continuation, budget} 且 active=True → goal_note_turn 记账
       （#410: _bookkeep——GoalError 族吞没（NoGoal/Terminal 等）仍出 prompt，
       续跑链不断；StaleGoalVersion（与 /goal 命令写撞车）warning 留痕后跳过，
       人类命令的写入存活）
    2b. #47: 空回合计数口径——cancel / 源 B 待审批 / 旧式 abandon 轮不动计数；
       源 A 步数封顶（outcome=abandon × termination_source=step-cap）做了实际工作，走
       note_turn_activity 可清零/累计
    3. user_input（#302 D2 list 归一，见 _budget_mark_text）以 [目标预算耗尽] 开头 →
       goal_mark_budget_exhausted 后置终态
       （独立于 kind 门与 active 门；#410: _bookkeep 吞没 GoalError 族——
       NoGoalError/TerminalGoalError 同为 GoalError 子类，StaleGoalVersion 留痕跳过）
    4. #47: 断链留痕分流——kind=none 且 no_stop_mark=True（源 B 待审批）→
       goal_note_pending_approval（pending_approval 标记，不写 last_stop_reason）；
       其余断链 → goal_note_stop_reason；3 连空回合触发源升级 blocked（goal_block）
    4b. #66: 内存 harness 拦截 pending flag（doom_pause_flag）active 且 goal active →
         goal_pause(stop_reason=DOOM_PAUSE_STOP_REASON) 自动暂停 + 清 flag（消费一次
         语义）；goal_pause 已写 last_stop_reason，本断链留痕跳过
    4c. #406: 无进展暂停原因非空且 #66 未先暂停 → goal_pause(stop_reason=原因)
        + prompt=None 真正断链（与 #66 的 prompt+paused 并存不同；计数清零由
        /goal resume 重启承担）
    入队 / 打印 / 重投等队列语义留在调用方适配器，本函数不碰队列。
    """
    goal = goal_status(thread_id=thread_id)
    # #25: 空回合计数（内存，thread×goal 作用域）：cancel/abandon 轮不动计数，
    # 其余轮有任一工具调用清零 / 零调用 +1；随 ctx 传入 continuation_decision
    if goal is None:
        empty_count = 0
    elif getattr(turn, "outcome", None) == "cancel" or (
        getattr(turn, "outcome", None) == "abandon"
        and getattr(turn, "termination_source", None) in (None, "interrupt-pending")
    ):
        # #47: cancel / 旧式 abandon / 源 B 待审批轮不动空回合计数；源 A（step-cap）轮做了实际工作 →
        # note_turn_activity（有工具调用可清零 / 累加空回合计数）
        empty_count = empty_turn_count(thread_id, goal.goal_id)
    else:
        empty_count = note_turn_activity(
            thread_id, goal.goal_id, (getattr(turn, "tool_calls_count", 0) or 0) > 0
        )
    # #302 D2 漂移 a：pending_interrupt 内核推导（与原 TUI 传参推导式逐字同源；
    # GUI/CLI 零传参即修复，abort 分支在 continuation_decision 内仍先于本 ctx 门）
    pending_interrupt = getattr(turn, "termination_source", None) == "interrupt-pending"
    # #404: 无汇报连击（内存，thread×goal 作用域）——消费本轮「已汇报」旗更新连击，
    # 随 ctx 传入 continuation_decision（达阈值时续跑 prompt 附「先汇报再继续」索取）
    progress_count = _progress_count_after_turn(thread_id, goal, active)
    # #406: 两类无进展检测——nudge 入 ctx 由 continuation_decision 附续跑输入；
    # 暂停原因在 #66 块之后消费（goal_pause 断链 + prompt=None）
    tdelta = _turn_delta_tokens(turn)
    np_nudges, np_pause = _no_progress_scan(
        thread_id, goal, active, turn, tdelta, no_progress_repeat, no_change_turns
    )
    decision = continuation_decision(
        goal,
        turn,
        {
            "thread_id": thread_id,
            "plan_mode": plan_mode,
            "pending_interrupt": pending_interrupt,
            "empty_turn_count": empty_count,
            "progress_streak": progress_count,
            "progress_every_turns": progress_every_turns,
            # #405: 在途后台子代理名清单（内存台账；有在途 → 续跑 prompt 附等待明示）
            "bg_inflight": bg_inflight_names(thread_id),
            # #406: 无进展 nudge 文案（_no_progress_scan 预算；空表 = 零附注）
            "np_nudges": np_nudges,
        },
    )
    prompt: str | None = None
    if decision.kind in ("continuation", "budget") and active:
        # #410: 记账经 _bookkeep——StaleGoalVersion（与 /goal 命令写撞车、护栏重试
        # 仍冲突）warning 留痕后跳过：人类命令的写入存活，不得静默覆盖
        _bookkeep(goal_note_turn, thread_id=thread_id)
        # #403: 压缩后首轮续跑——附目标状态注记（消费一次性压缩旗；纪律文案不动）
        prompt = _maybe_append_compaction_note(thread_id, goal, decision.prompt)
    budget_marked = False
    if _budget_mark_text(user_input).startswith("[目标预算耗尽 "):
        budget_marked = _bookkeep(goal_mark_budget_exhausted, thread_id=thread_id)
    # #24: token 记账（事件级汇总，last_usage 由 streaming 跨 HITL resume 轮累积）
    # #405: 主流水线路径记 source="main"（构成桶主代理）；流外子代理消耗
    # （后台任务/审计）由 src.background_subagents / src.goal_tools 记 source="sub"
    # #406: tdelta 已在 scan 前提取（_turn_delta_tokens），此处直接复用
    if active and goal is not None and goal.status == GOAL_ACTIVE and tdelta > 0:
        # #410: 经 _bookkeep（StaleGoalVersion warning 留痕跳过；GoalError 族吞没）；
        # #405: source="main" 显式（构成桶主代理；缺省同值，显式表意）
        _bookkeep(goal_note_tokens, thread_id=thread_id, delta=tdelta, source="main")
    # #24 防死循环：token 耗尽是稳定态——收尾轮标记终态后 decision 仍为 budget，
    # 若 prompt 重排则无限循环；终态已落盘即置 None（turns 流 budget_marked 时
    # decision 恒 none，零影响）。#401: 时间预算耗尽同构（成因=time 同样稳定）
    # turns 流不压制：turns 本质有限，标记终态后下一轮 decision 必为 none，
    # 不构成循环（仅 token/时间预算门驱动的 budget 决定需压制）
    if budget_marked and decision.kind == "budget" and (
        goal_tokens_exhausted(goal) or goal_time_exhausted(goal)
    ):
        prompt = None
    # #66: harness 拦截信号（DoomLoop on_block 精确命中连击达 DOOM_PAUSE_TOLERANCE）pending →
    # 目标自动暂停（内存 flag，本轮消费即清；goal_resume 重启清旗）。goal_pause 已写
    # last_stop_reason，存储异常吞没（前端展示 best-effort）。
    paused = False
    if (
        active
        and goal is not None
        and goal.status == GOAL_ACTIVE
        and doom_pause_flag(thread_id, goal.goal_id)
    ):
        paused = _bookkeep(goal_pause, thread_id=thread_id, stop_reason=DOOM_PAUSE_STOP_REASON)
        clear_doom_pause(thread_id)
    # #406: 无进展暂停（nudge 已经 ctx np_nudges 附进 prompt）——本暂停路径压制
    # prompt 真正断链（与 #66 的 prompt+paused 并存不同）；#66 已暂停则不重复暂停。
    # 计数/nudge 旗不清（goal_resume 重启统一清；paused 期间 scan 门早退天然失活）。
    if np_pause and not paused:
        paused = _bookkeep(goal_pause, thread_id=thread_id, stop_reason=np_pause)
        if paused:
            prompt = None
    # diagnosing-bugs /goal 修复：active 但本轮断链（kind=none、非存储/终态类）→ 留痕
    # （goal_text 带「已停」尾注 + /goal resume 重启手柄读此字段）；存储异常吞没（展示层 best-effort）。
    # #27：触发源「3 连空回合」升级进 blocked 态（非终态，/goal resume 重启并清计数）；
    # 其余 none reason（Plan 模式 / 悬挂 HITL / 定时任务线程等）保持留痕-only 不升级。
    blocked = False
    if (
        decision.kind == "none"
        and active
        and not paused
        and goal is not None
        and goal.status == GOAL_ACTIVE
        and not goal_turns_exhausted(goal)
        and decision.reason
    ):
        if decision.reason == EMPTY_TURN_STOP_REASON:
            blocked = _bookkeep(goal_block, thread_id=thread_id, reason=decision.reason)
        elif decision.no_stop_mark:
            # #47: 源 B 待审批——不记 last_stop_reason 失败痕，改 pending_approval 标记
            _bookkeep(goal_note_pending_approval, thread_id=thread_id)
        else:
            _bookkeep(goal_note_stop_reason, thread_id=thread_id, reason=decision.reason)
    return AfterTurnResult(
        kind=decision.kind,
        prompt=prompt,
        budget_marked=budget_marked,
        blocked=blocked,
        paused=paused,
    )
