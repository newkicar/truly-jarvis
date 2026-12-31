"""审批权限配置（对标 opencode permission）。

javis.json 的 "permissions" 段控制哪些工具调用需要人工审批：
  - "allow"        自动放行（等价 opencode "allow"）
  - "ask"          每次调用都请求审批（等价 opencode "ask"，默认）
  - "deny"         直接拒绝（等价 opencode "deny"）
  - 对象形态：{ "<模式>": "<动作>", ... } 按规则集匹配（最后匹配胜出），
    用于按命令前缀/路径模式做精细控制（如 {"*": "ask", "git *": "allow"}）。

关键设计：_build_interrupt_on 返回 (interrupt_on, state)。state 是可变 dict，
运行时「always approve」只改 state 并写回 javis.json，when 谓词闭包引用它，
下次调用自动生效，无需重建 agent。
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
import shlex
from datetime import datetime, timezone
from pathlib import Path

from src.guard import GuardMiddleware
from src.tool_call import ToolCallView, arg_value, command

logger = logging.getLogger(__name__)

# 需要审批的工具（deepagents 默认 gated tools）；read/glob/grep 只读工具不审批。
GATED_TOOLS = ("execute", "write_file", "edit_file", "delete")

VALID_ACTIONS = ("allow", "ask", "deny")

# ticket 05: state key holding profile-scoped (non-gated) rule tools.
EXTRA_RULE_TOOLS_KEY = "extra_rule_tools"

# #254: 动态工具（MCP server 前缀名等）的注册键。
# 由 main.py 装配点经 register_dynamic_tools 写入；plan/side 门、deny 中间件
# 与 interrupt_on 拦截面共享该读点；缺省 allow 保 Act 现状（注册即不进门控、
# 零新审批）。
DYNAMIC_TOOLS_KEY = "dynamic_tools"

# YOLO 模式（tui-ux12）：线程级免审批。
# state["yolo_threads"] = 当前开启 YOLO 的 thread_id 集合（app 内共享、纯内存、
# 不落盘，重启即全关）。on/off 只动集合成员，从不修改 state["tools"] 规则，
# 因此 /yolo off 后原 permissions 规则原样生效（零快照、零 agent 重建）。
YOLO_THREADS_KEY = "yolo_threads"

# 替我审批模式（ADR-0014）：线程级「放行安全、拦住危险」。
# 与 yolo_threads 同惯例：纯内存、不落盘、重启全关；on/off 只动集合成员，
# 零 agent 重建。区别：yolo 全放行，proxy 按 #53 判定层三档判定 execute
# （S 静默放行 / D 自动拦截 / N 回落 HITL 审批，ADR-0014 升级语义）；
# 文件工具（write_file/edit_file/delete）#244 起缺省纳入 /proxy 判定层（file_tools 缺省开）；
# 显式关闭或 floor 命中仍回落 ask。
PROXY_THREADS_KEY = "proxy_threads"

# 裁决层依赖（proxy.review，LLM 替我审批，工单 #18）：注入共享 permission
# state 的三个键。与上方 PROXY_THREADS_KEY（ADR-0014 确定性「替我审批」，
# 规则表转发）不同：裁决层由 #19 的 LLM 裁决 middleware 消费；#18 仅做
# 装配注入，这些键不参与 _action_for_args 门链路，纯 expand 零行为变化。
# state[PROXY_REVIEW_KEY] = 裁决层完整配置 dict（缺省 {}；#19 读到 enabled 才启用）；
# state[PROXY_REVIEW_MODEL_KEY] = 裁决层模型客户端（BaseChatModel 或 None）；
# state[PROXY_REVIEW_LAST_KEY] = 最近一次裁决记录 dict（#19 写 / #20 呈现；缺省 {}）；
# state[PROXY_REVIEW_OVERRIDES_KEY] = tid -> 已用一次性覆盖次数（#21 写，上限 10）；
# state[PROXY_REVIEW_BREAKERS_KEY] = tid -> {"streak","window","tripped"} 断路器（#21 写）。
PROXY_REVIEW_KEY = "proxy_review"
PROXY_REVIEW_MODEL_KEY = "proxy_review_model"
PROXY_REVIEW_LAST_KEY = "proxy_review_last"
PROXY_REVIEW_OVERRIDES_KEY = "proxy_review_overrides"
PROXY_REVIEW_BREAKERS_KEY = "proxy_review_breakers"

# 替我审批三档判定用户规则（Issue #52/#54）：jarvis.json proxy.safe_rules /
# proxy.danger_rules（fnmatch，与 permissions 同一匹配器；D 侧 append-only，
# 内置危险表不可降级）的 state 透传键。取值原样（str/list/dict/None），
# judge_command 内部 _normalize_rules 归一——调用方不做预处理。
# state[PROXY_S_EVENTS_KEY] = tid -> S 档静默放行事件列表
# （每条 {"ts","cmd","rule"}，cmd 截 80 字；FIFO；状态行呈现 + #55 查账账本，
# 纯内存，不进 checkpoint 历史）。
PROXY_SAFE_RULES_KEY = "proxy_safe_rules"
PROXY_DANGER_RULES_KEY = "proxy_danger_rules"
PROXY_S_EVENTS_KEY = "proxy_s_events"
# #55 代批查账账本 + 回合计数（纯内存、线程隔离、不进 checkpoint/模型上下文）：
# state[PROXY_LEDGER_KEY] = tid -> [账本条目, ...]，每条
# {"ts","turn","tier","cmd"(截 80 字),"rule","outcome"}，FIFO 上限 PROXY_LEDGER_CAP；
# state[PROXY_TURN_COUNT_KEY] = tid -> int（回合号，单调递增，proxy 未开也递增，
# 保持账本轮次标识单调可定位）。
PROXY_LEDGER_KEY = "proxy_ledger"
PROXY_TURN_COUNT_KEY = "proxy_turn_count"
PROXY_LEDGER_CAP = 500

# #121 P2: execution-trust tiering (proxy.tiers) + classify cache, pure memory:
# state[PROXY_TIERS_KEY] = resolved tier policy dict (defaults T1-T3 review /
# T4 deny; T0 has no key - readonly, no policy); state[PROXY_CLASSIFY_KEY] =
# tid -> {"tier": T0..T4, "label": tier_label(...)} written by the _proxy_action
# N branch (P4b-gated allow aside, P2 only honors "deny" at the gate).
PROXY_TIERS_KEY = "proxy_tiers"
PROXY_CLASSIFY_KEY = "proxy_classify"
# #126 P4b: hard-sandbox capability caps (injected into the shared permission
# state at startup; the T3->allow single-knob gate reads
# state[PROXY_HARD_SANDBOX_KEY][active]).
PROXY_HARD_SANDBOX_KEY = "proxy_hard_sandbox"
# #149 工单 01: 代理决策核心（地板清单 + neutral_as 旋钮）state 透传键。
# 工单 01 只定义键 + 注入，零行为变更；工单 02 接 N 分支
#（地板命中 -> ask 携带 AI verdict / AI 主判 -> allow/deny fail-closed），
# 工单 03 调度侧消费。
# state[PROXY_FLOOR_PATTERNS_KEY] = tuple[str, ...] 地板 pattern（缺省 = 5 种子族）；
# state[PROXY_NEUTRAL_AS_KEY] = "n" | "s" | "s-no-structural"（缺省 n = 现状）。
PROXY_FLOOR_PATTERNS_KEY = "proxy_floor_patterns"
PROXY_NEUTRAL_AS_KEY = "proxy_neutral_as"

# #176: 知识库（vault/knowledge_base）真实盘路径，None = 未配置；
# expanduser 在注入侧（inject_proxy_vault_root），normcase/abspath 归一在消费侧
# （src.proxy_decide）。纯扩键：仅 file_tools 开启时参与文件工具地板判定。
PROXY_VAULT_ROOT_KEY = "proxy_vault_root"

# /side 侧边会话（side-chat，2026-11-16）：线程级 side 标记。
# state["side_threads"] = 当前所有 side thread_id 集合；
# state["side_parents"] = side tid -> 主线 parent tid 映射。
# 与 yolo_threads 同惯例：纯内存、不落盘、重启全清；side_open/side_close
# 只动集合成员，零 agent 重建。
SIDE_THREADS_KEY = "side_threads"
SIDE_PARENTS_KEY = "side_parents"

# 子代理 HITL 审批三件套（#98 ①）：线程级子代理 pending 审批账本。
# state["subagent_pending"] = 主线 tid -> {sub_key: 登记 dict}（#378: 按子代理 id 索引，
# 并发子代理并存不互相覆盖；旧扁平形状读侧兼容）
# 登记 dict 形如 {"subagent_name", "task_desc", "payload", "ts"}：payload 为携带
# requester 扩展的完整 interrupt payload，再水合（#41 对齐）时据此重建卡片，
# 不必重跑子代理图。与 yolo/proxy/side 同惯例：纯内存、不落盘、重启即清；
# 键缺失（旧 state 引用）时各查询函数安全回落，零行为变化。
SUBAGENT_PENDING_KEY = "subagent_pending"

# #378: 审批超时秒数（jarvis.json permissions.approval_timeout_seconds，缺省 600；
# 显式 ≤0 = 禁用）。三前端等待审批时读取，超时按拒绝处理并通知主代理。
APPROVAL_TIMEOUT_KEY = "approval_timeout_seconds"


def _match_pattern(pattern: str, value: str) -> bool:
    """通配匹配：* 任意多字符，? 单字符；用 fnmatch 实现（opencode 同语义）。

    #362 追加「尾随空格模式」特例：形如 "git status *" 的模式（fnmatch 字面
    要求尾随空格，裸命令 "git status" 不命中）额外匹配「前缀 + 空白」形态的
    裸命令（value 以 pattern 去掉尾随 " *" 的前缀开头，且其后紧跟空白或结尾）。
    只增匹配面、不减（原 fnmatch 命中仍命中）；文件工具 "**" 模式无尾随
    空格，不受影响；marketplace 复用 resolve_tool_action 同样受益。
    """
    if fnmatch.fnmatch(value, pattern):
        return True
    if pattern.endswith(" *"):
        prefix = pattern[:-2]
        if value == prefix or value.startswith(prefix + " "):
            return True
    return False


def resolve_tool_action(rule: object, value: str) -> str:
    """按规则集解析一次具体调用应走的动作（allow/ask/deny）。

    rule 形态：
      - 字符串：直接作为动作。
      - dict：{模式: 动作}，按插入序匹配 value，最后匹配者胜（opencode 语义）。
      未匹配到任何模式时返回默认 "ask"（用户要求「不配置即审批」）。
    """
    if isinstance(rule, str):
        return rule if rule in VALID_ACTIONS else "ask"
    if isinstance(rule, dict):
        action = "ask"
        for pattern, act in rule.items():
            if isinstance(act, str) and act in VALID_ACTIONS and _match_pattern(pattern, value):
                action = act
        return action
    return "ask"


# Shell 包装命令：首 token → 识别旗标。经这些包装执行时，真正的前缀要在两级之后
# （"powershell -Command git ..." → git），否则前缀规则记不到真实命令。
SHELL_WRAPPER_PREFIXES = {
    "cmd": ("/c",),
    "powershell": ("-command", "-c"),
    "pwsh": ("-command", "-c"),
    "bash": ("-c",),
    "sh": ("-c",),
    "wsl": ("-e",),
}


def extract_command_prefix(cmd: str) -> str:
    """提取可审批的命令前缀：首 token（小写）；shell 包装两级剥离。

    回落语义（#255 文档修正，与实现一致）：
    - 空 / 非 str / 全空白 → "*"（调用方回落整工具放行）；
    - shlex 引号错配（ValueError）→ 回落空格切分，首 token 原样返回
      （可能保留引号字符，如 '"git'）——带引号前缀经 fnmatch 匹配不到
      任何真实命令，保守不产生意外宽泛授权；
    - shell 包装内部命令为空 → "*"。
    """
    if not isinstance(cmd, str) or not cmd.strip():
        return "*"
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.strip().split()
    if not tokens:
        return "*"
    head = tokens[0].lower()
    flags = SHELL_WRAPPER_PREFIXES.get(head)
    rest = tokens[1:]
    if flags and rest and rest[0].lower() in flags:
        inner = rest[1:]
        if inner and inner[0].strip():
            return inner[0].strip().split()[0].lower()
        return "*"
    return head


# 只读启发式表（工单 05）：permissions.heuristics 开启时，命中这些命令 → 自动放行。
# 小写元组；含空格的条目按前两 token 匹配（git status），否则按首 token。
HEURISTIC_SAFE_COMMANDS = (
    "get-date", "whoami", "hostname", "get-location", "pwd",
    "ls", "dir", "get-childitem", "get-content",
    "git status", "git log", "git diff",
    "get-process", "tasklist", "echo",
)


def heuristic_safe(cmd: str) -> bool:
    """命令是否命中只读启发式表（大小写不敏感，前 1–2 token）。"""
    if not isinstance(cmd, str):
        return False
    toks = cmd.lower().split()
    if not toks:
        return False
    one, two = toks[0], " ".join(toks[:2])
    return any(one == item if " " not in item else two == item for item in HEURISTIC_SAFE_COMMANDS)


def yolo_on(state: dict, thread_id: str) -> bool:
    """为指定 thread 开启 YOLO（幂等）。空 id 为 no-op，返回 False。

    Issue #9 互斥：YOLO 与 替我审批(proxy) 后开者为准——开 YOLO 自动关同 thread 的 proxy。
    """
    tid = str(thread_id or "")
    if not tid:
        return False
    state.setdefault(YOLO_THREADS_KEY, set()).add(tid)
    proxy_off(state, tid)  # Issue #9：互斥，开一个自动关另一个（同 thread）
    return True


def yolo_off(state: dict, thread_id: str) -> None:
    """为指定 thread 关闭 YOLO（幂等，缺失不报错）。空 id 为 no-op。"""
    tid = str(thread_id or "")
    if not tid:
        return
    threads = state.get(YOLO_THREADS_KEY)
    if isinstance(threads, set):
        threads.discard(tid)


def yolo_active(state: dict, thread_id: str) -> bool:
    """指定 thread 是否处于 YOLO 模式。

    空 id → False；state 缺 yolo_threads 键（旧引用防御）→ False。
    """
    tid = str(thread_id or "")
    if not tid:
        return False
    threads = state.get(YOLO_THREADS_KEY)
    return bool(threads is not None and tid in threads)


DOOM_HITL_KEY = "doom_hitl"
#347: 交互前端（TUI/CLI/GUI）能力标记——doom 守卫达阈值时走既有 HITL 通道询问用户。
# headless/evals 自建 state 不登记（无标记 → DoomLoop 保持拦截路径，fail-safe）；
# 定时任务 sched-* 线程即使共享本 state 也被 DoomLoop 前缀排除（无人审批）。


def enable_doom_hitl(state: dict | None) -> None:
    """登记本进程的 doom HITL 询问能力（交互前端启动时调用，幂等）。"""
    if state is not None:
        state[DOOM_HITL_KEY] = True


def doom_hitl_enabled(state: dict | None) -> bool:
    """state 是否登记了 doom HITL 询问能力（缺键 → False，旧引用防御）。"""
    return bool((state or {}).get(DOOM_HITL_KEY))

def proxy_on(state: dict, thread_id: str) -> bool:
    """为指定 thread 开启替我审批（幂等）。空 id 为 no-op，返回 False。

    Issue #9 互斥：YOLO 与 替我审批(proxy) 后开者为准——开 proxy 自动关同 thread 的 YOLO。
    """
    tid = str(thread_id or "")
    if not tid:
        return False
    state.setdefault(PROXY_THREADS_KEY, set()).add(tid)
    yolo_off(state, tid)  # Issue #9：互斥，开一个自动关另一个（同 thread）
    return True


def proxy_off(state: dict, thread_id: str) -> None:
    """为指定 thread 关闭替我审批（幂等，缺失不报错）。空 id 为 no-op。"""
    tid = str(thread_id or "")
    if not tid:
        return
    threads = state.get(PROXY_THREADS_KEY)
    if isinstance(threads, set):
        threads.discard(tid)


def proxy_active(state: dict, thread_id: str) -> bool:
    """指定 thread 是否处于替我审批模式。

    空 id → False；state 缺 proxy_threads 键（旧引用防御）→ False。
    """
    tid = str(thread_id or "")
    if not tid:
        return False
    threads = state.get(PROXY_THREADS_KEY)
    return bool(threads is not None and tid in threads)


def register_dynamic_tools(
    state: dict | None,
    tool_names: list | tuple,
    permissions: dict | None = None,
) -> tuple:
    """#254: 把动态工具（MCP server 名等）注册进共享权限 state。
    唯一生产调用点 = main.py 装配点（build_permission_interrupts 之后）。
    幂等（重复名去重）；state["tools"] 中已设规则不被覆盖：permissions
    参数中该名有显式规则优先写入，否则回落通配 "*" 规则，再缺省 "allow"
    （保 Act 现状：注册动态工具不进门控，零新审批）。
    ``tool_names`` 可混入带 ``.name`` 的对象（如 langchain BaseTool）；
    取不到名字的元被跳过。返回当前完整注册名元组。"""
    if state is None:
        return ()
    permissions = permissions or {}
    names: list = []
    for raw in tool_names or ():
        name = raw if isinstance(raw, str) else getattr(raw, "name", None)
        if isinstance(name, str) and name:
            names.append(name)
    existing = tuple(state.get(DYNAMIC_TOOLS_KEY) or ())
    state[DYNAMIC_TOOLS_KEY] = tuple(dict.fromkeys(list(existing) + names))
    tools = state.setdefault("tools", {})
    for name in names:
        if name in tools:
            continue  # 幂等：已设规则不覆盖
        if name in permissions:
            tools[name] = permissions[name]
        elif "*" in permissions:
            tools[name] = permissions["*"]
        else:
            tools[name] = "allow"
    return state[DYNAMIC_TOOLS_KEY]


def dynamic_tools(state: dict | None) -> tuple:
    """#254: 已注册动态工具名（plan/side 门与 deny 检查共享读点）；缺键 -> ()。"""
    if not state:
        return ()
    return tuple(state.get(DYNAMIC_TOOLS_KEY) or ())


def side_open(state: dict, thread_id: str, parent: str) -> None:
    """登记一个 side 会话（幂等）。空 id 为 no-op。

    同时写 side_threads 集合与 side_parents 映射（parent 存主线 tid）。
    """
    tid = str(thread_id or "")
    if not tid:
        return
    state.setdefault(SIDE_THREADS_KEY, set()).add(tid)
    state.setdefault(SIDE_PARENTS_KEY, {})[tid] = str(parent or "")


def side_close(state: dict, thread_id: str) -> None:
    """注销一个 side 会话（幂等，缺失不报错）。空 id 为 no-op。"""
    tid = str(thread_id or "")
    if not tid:
        return
    threads = state.get(SIDE_THREADS_KEY)
    if isinstance(threads, set):
        threads.discard(tid)
    parents = state.get(SIDE_PARENTS_KEY)
    if isinstance(parents, dict):
        parents.pop(tid, None)


def side_active(state: dict, thread_id: str) -> bool:
    """指定 thread 是否处于 side 会话。

    空 id -> False；state 缺 side_threads 键（旧引用防御）-> False。
    """
    tid = str(thread_id or "")
    if not tid:
        return False
    threads = state.get(SIDE_THREADS_KEY)
    return bool(threads is not None and tid in threads)


def side_parent(state: dict, thread_id: str) -> str | None:
    """side 会话归属的主线 thread_id；非 side 会话 -> None。"""
    tid = str(thread_id or "")
    if not tid:
        return None
    parents = state.get(SIDE_PARENTS_KEY)
    if isinstance(parents, dict) and tid in parents:
        return parents[tid]
    return None


def side_child(state: dict, main_tid: str) -> str | None:
    """指定主线会话持有的 side 会话 tid；无 side / 无登记 -> None。

    遍历 side_parents 找 parent == main_tid 的登记项（纯读、零索引；
    主线同时挂多个 side 时返回首个登记者，与本线登记序一致）。
    """
    tid = str(main_tid or "")
    if not tid:
        return None
    parents = state.get(SIDE_PARENTS_KEY)
    if isinstance(parents, dict):
        for side, parent in parents.items():
            if str(parent) == tid:
                return side
    return None

def _pending_bucket(state: dict, thread_id: str) -> dict:
    """#378: 取主线线程的 pending 桶（{sub_key: entry} 嵌套形状）。

    旧扁平形状（迁移前 state：{tid: entry}）读侧兼容——识别为单条目桶
    （键 ""）；脏值 → 空桶（不炸调用方）。
    """
    pending = state.get(SUBAGENT_PENDING_KEY)
    if not isinstance(pending, dict):
        return {}
    bucket = pending.get(str(thread_id or ""))
    if not isinstance(bucket, dict):
        return {}
    # 嵌套桶：值皆 entry dict（含 subagent_name/payload 键）；旧扁平：值皆标量/payload
    if bucket and all(
        isinstance(v, dict) and ("subagent_name" in v or "payload" in v)
        for v in bucket.values()
    ):
        return bucket
    if bucket:
        return {"": bucket}
    return {}


def _approval_timeout_seconds(permissions: dict | None) -> float:
    """#378: 超时配置解析（委托 approval_queue 单一真源；导入失败回落缺省）。"""
    try:
        from src.approval_queue import approval_timeout_seconds

        return approval_timeout_seconds(permissions)
    except Exception:  # noqa: BLE001 — 配置解析故障不得阻断 agent 构建
        return 600.0


def subagent_pending_set(
    state: dict, thread_id: str, entry: dict, sub_key: str | None = None
) -> None:
    """在主线线程登记一条 pending 子代理审批（#378: 按子代理 id 索引）。

    entry 形如 {"subagent_name", "task_desc", "payload", "ts"}；payload 是
    完整 interrupt payload（含 requester），供再水合重建卡片。空 id 为 no-op。
    sub_key 缺省取 entry 的 subagent_name（旧调用方兼容）；同 sub_key 幂等覆盖，
    不同子代理并存不互相覆盖（并发审批队列的地基）。
    """
    tid = str(thread_id or "")
    if not tid:
        return
    entry = dict(entry or {})
    key = str(sub_key) if sub_key is not None else str(entry.get("subagent_name") or "")
    state.setdefault(SUBAGENT_PENDING_KEY, {}).setdefault(tid, {})[key] = entry


def subagent_pending_clear(state: dict, thread_id: str, sub_key: str | None = None) -> None:
    """注销 pending 子代理审批（幂等，缺失不报错）。空 id 为 no-op。

    sub_key 给出 → 只清该子代理条目；None → 全清该线程（旧语义）。
    """
    tid = str(thread_id or "")
    if not tid:
        return
    pending = state.get(SUBAGENT_PENDING_KEY)
    if not isinstance(pending, dict):
        return
    if sub_key is None:
        pending.pop(tid, None)
        return
    bucket = pending.get(tid)
    if isinstance(bucket, dict):
        bucket.pop(str(sub_key), None)
        if not bucket:
            pending.pop(tid, None)


def subagent_pending_active(state: dict, thread_id: str) -> bool:
    """主线线程是否有 pending 子代理审批（空 id / 缺键 -> False）。"""
    tid = str(thread_id or "")
    if not tid:
        return False
    pending = state.get(SUBAGENT_PENDING_KEY)
    if not isinstance(pending, dict) or tid not in pending:
        return False
    return bool(_pending_bucket(state, tid))


def subagent_pending_entries(state: dict, thread_id: str) -> dict[str, dict]:
    """#378: 主线线程全部 pending 条目（{sub_key: entry}；无登记 -> {}）。"""
    tid = str(thread_id or "")
    if not tid:
        return {}
    return dict(_pending_bucket(state, tid))


def subagent_pending_entry(
    state: dict, thread_id: str, sub_key: str | None = None
) -> dict | None:
    """主线线程的 pending 登记条目；无登记 -> None。

    sub_key 给出 → 该子代理条目；None → ts 最新一条（proxy_reviewer 单数消费面，
    并发多卡时取最近登记者）。
    """
    tid = str(thread_id or "")
    if not tid:
        return None
    bucket = _pending_bucket(state, tid)
    if not bucket:
        return None
    if sub_key is not None:
        return bucket.get(str(sub_key))
    newest: dict | None = None
    newest_ts = float("-inf")
    for entry in bucket.values():
        try:
            ts = float(entry.get("ts", 0) or 0)
        except (TypeError, ValueError):
            ts = 0.0
        if ts >= newest_ts:
            newest, newest_ts = entry, ts
    return newest


def current_turn_tid(state: dict) -> str:
    """工单 #4：当前回合真实 thread_id（门判定双真源收敛）。

    门读点（YOLO/proxy/side）优先取 turn 线程上下文——streaming.run_agent_turn
    在 worker 线程入口 set_current_thread_id（finally 成对清理）；#89 起用
    ContextVar 而非 threading.local：Pregel BackgroundExecutor 对每个 pool 任务
    执行 copy_context().run，turn tid 随 context 传进 pool 线程（before_model/
    门判定钩子所在），免疫并发 side/sched 回合对共享键 state["thread_id"] 的
    覆写（覆写会让门落到错误 tid，而 TUI 徽标按显示线程判 → 门/徽标分歧）。
    无 turn 上下文（GUI 未走 run_agent_turn、测试直调）→ 回落共享键；#107 起共享键唯一
    生产写路径已移除，回落恒 ""（fail-safe 更严），不回归。jump_in_queue 不 import
    permissions，函数内惰性 import 无循环依赖。
    #51 起公开：plan/act 门（plan_mode.PlanModeMiddleware 的 block/_prepare）
    收敛到同一读法，不再直接消费共享键 state["thread_id"]。
    """
    from src.jump_in_queue import get_current_thread_id
    return str(get_current_thread_id() or state.get("thread_id") or "")


def _record_proxy_s_event(state: dict, tid: str, cmd: str, rule: str | None) -> None:
    """#54: 记一条 S 档静默放行事件（FIFO，供状态行呈现 / #55 回合汇总查账）。

    state[PROXY_S_EVENTS_KEY] = tid -> [{"ts","cmd","rule"}, ...]；cmd 截 80 字，
    rule = 命中规则标签（内置表名 / 用户模式 / "safe chain"），None = 无标签。
    空 tid no-op；每线程桶上限 200 条防无界增长。纯内存，不落盘。
    """
    tid = str(tid or "")
    if not tid:
        return
    events = state.setdefault(PROXY_S_EVENTS_KEY, {})
    bucket = events.setdefault(tid, [])
    bucket.append({
        "ts": datetime.now(timezone.utc).isoformat(),
        "cmd": str(cmd or "")[:80],
        "rule": rule,
    })
    if len(bucket) > 200:
        del bucket[: len(bucket) - 200]


def proxy_next_turn(state: dict, tid: str) -> int:
    """#55: 递增该线程代批回合计数，返回新序号。

    proxy 未开也递增（run_agent_turn 每回合入口无条件调用），保证账本
    轮次标识单调；按 tid 分桶。空 tid → 0（不递增）。纯内存，不落盘。
    """
    tid = str(tid or "")
    if not tid:
        return 0
    counts = state.setdefault(PROXY_TURN_COUNT_KEY, {})
    counts[tid] = int(counts.get(tid, 0)) + 1
    return counts[tid]


def proxy_current_turn(state: dict, tid: str) -> int:
    """#55: 只读该线程当前回合号；缺失键/非 dict/非 int → 0（容忍性读，不改 state）。"""
    tid = str(tid or "")
    if not tid:
        return 0
    counts = state.get(PROXY_TURN_COUNT_KEY)
    if not isinstance(counts, dict):
        return 0
    value = counts.get(tid, 0)
    return int(value) if isinstance(value, int) else 0


def proxy_record_event(
    state: dict,
    tid: str,
    tier: str,
    cmd: str,
    rule: str | None,
    outcome: str,
    evidence: str | None = None,
) -> dict | None:
    """#55: 记一条该线程 S/D/N 代批决策账本。

    条目 {"ts","turn","tier","cmd"(截 80),"rule","outcome",可选 "evidence"}；
    turn 取当前线程
    回合计数；桶 FIFO 上限 PROXY_LEDGER_CAP；空 tid → None（不记）。
    返回条目引用（N 条目由 streaming 层后续原地改 outcome 为
    已批准/已拒绝/已放弃）。纯内存，不落盘。
    """
    tid = str(tid or "")
    if not tid:
        return None
    ledger = state.setdefault(PROXY_LEDGER_KEY, {})
    bucket = ledger.setdefault(tid, [])
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "turn": proxy_current_turn(state, tid),
        "tier": tier,
        "cmd": str(cmd or "")[:80],
        "rule": rule,
        "outcome": outcome,
    }
    if evidence is not None:  # #121 P1：可选命中规则标签，None 时省略键保持旧 shape
        entry["evidence"] = str(evidence)[:80]
    bucket.append(entry)
    if len(bucket) > PROXY_LEDGER_CAP:
        del bucket[: len(bucket) - PROXY_LEDGER_CAP]
    return entry


def proxy_ledger_entries(state: dict, tid: str) -> list[dict]:
    """#55: 只读该线程账本条目（浅拷贝、时间序）。

    容忍缺失键/非 list/非 dict 条目（返回 [] 或过滤后结果）。
    """
    tid = str(tid or "")
    if not tid:
        return []
    ledger = state.get(PROXY_LEDGER_KEY)
    if not isinstance(ledger, dict):
        return []
    bucket = ledger.get(tid)
    if not isinstance(bucket, list):
        return []
    return [dict(e) for e in bucket if isinstance(e, dict)]


def _proxy_action(
    state: dict, tool: str, value, action: str, args: dict | None = None,
    request: object = None,
) -> str | None:
    """替我审批三档判定（Issue #52/#54）+ N 档判定流水线（#149 工单 02）
    + 文件工具裁决层（#176）：门控 = action 解析为 ask + 当前 thread proxy_active。

    execute 语义不变：S 静默放行（⚡ S 事件与查账账本由 block 层单一 choke point
    落账，#55）；D 自动拦截（返回 "deny"，deny 中间件层附 ⛔ 代批拦截引导）；
    N 入判定流水线（缓存 → 地板 → neutral_as 旋钮 → 断路器回落 → AI 主判）。
    #176/#244: 文件工具（write_file/edit_file/delete，file_tools 缺省开）跳过
    命令 S/N/D 分级，直接进 N 流水线文件分支（零模型地板 + LLM 裁决；
    fail-closed = ask 回落，绝不 deny）。
    不变量：deny 已在规则解析阶段定案、绝不被覆盖；yolo 短路（_action_for_args 顶）
    优先；门控不满足时本路径字节不变、流水线永不跑。
    """
    if action != "ask" or not proxy_active(state, _current_turn_tid(state)):
        return None
    # #176/#244: 文件工具分支（file_tools 缺省开 + 裁决层 enabled）
    from src.proxy_decide import FILE_TOOLS  # 惰性 import 防循环

    cfg0 = state.get(PROXY_REVIEW_KEY) or {}
    if (
        tool in FILE_TOOLS
        and bool(cfg0.get("file_tools"))
        and bool(cfg0.get("enabled", True))
    ):
        from src.proxy_reviewer import proxy_neutral_pipeline  # 惰性 import 防循环

        res = proxy_neutral_pipeline(
            state, args if isinstance(args, dict) else {}, tool=tool,
            request=request,
        )
        if res["outcome"] == "allow":
            return "allow"
        return None  # ask = 地板 / 断路器回落 / 模型不可用；弹窗经 LAST 记录携带 AI 注记
    if tool != "execute":
        return None
    from src.proxy_policy import TIER_D, TIER_S, judge_command  # 惰性 import 防循环

    tier, _label = judge_command(
        value,
        state.get(PROXY_SAFE_RULES_KEY),
        state.get(PROXY_DANGER_RULES_KEY),
    )
    if tier == TIER_S:
        # #55: 落账移到 block() 单一 choke point（when 谓词与 deny 中间件各跑一次
        # _action_for_args，在此记会双记）；⚡ S 事件同处落账。
        return "allow"
    if tier == TIER_D:
        return "deny"
    # #121 P2: N branch -> execution-trust tiering. classify_execution is
    # pure-stdlib, fail-closed to N; T4 preempts policy; only "deny" is
    # honored at the gate (P4b-gated allow stays review/ask).
    from src.exec_tiers import (
        TIER_N as _TIER_N_FAIL,
    )
    from src.exec_tiers import (
        TIER_T4,
        classify_execution,
        tier_label,
    )

    ctier, cev = classify_execution(value, state.get("project_root"))
    if ctier != _TIER_N_FAIL:
        cache = state.setdefault(PROXY_CLASSIFY_KEY, {})
        cache[_current_turn_tid(state)] = {
            "tier": ctier,
            "label": tier_label(ctier, cev),
            "evidence": cev,  # #121 P3: 裁决层 script_aware 读目标脚本（T3）
        }
    tiers = state.get(PROXY_TIERS_KEY)
    policy = tiers.get(ctier) if isinstance(tiers, dict) else None
    if ctier == TIER_T4 or policy == "deny":
        return "deny"
    # #126 P4b: T3->allow single knob - honored only when hard-sandbox caps
    # are active (state[PROXY_HARD_SANDBOX_KEY][active]); default (no caps
    # key) = zero behavior change (AC#3).
    if policy == "allow" and hard_sandbox_active(state):
        return "allow"
    # #149 工单 02: N 档判定流水线（地板 HITL / neutral_as 旋钮 / AI 主判；
    # 顶部门控三条件保证 /proxy off 时本路径字节不变、流水线永不跑）。
    # 门控扩展：L1 裁决层 enabled=False（一期语义「裁决层整体关闭」）→
    # N 流水线整体不跑、回落基础 ask（零模型 / 零审计 / LAST {}）；
    # enabled 缺省 True → 流水线生效（fail-closed 等语义不变）。
    if not bool((state.get(PROXY_REVIEW_KEY) or {}).get("enabled", True)):
        return None
    from src.proxy_reviewer import proxy_neutral_pipeline  # 惰性 import 防循环

    res = proxy_neutral_pipeline(state, {"command": value}, tool=tool,
        request=request)
    if res["outcome"] == "allow":
        return "allow"
    if res["outcome"] == "deny":
        return "deny"
    return None  # ask = 地板 HITL / 断路器回落；弹窗经 LAST 记录携带 AI 注记


def _current_turn_tid(state: dict) -> str:
    """既有私有读法（工单 #4）：委托 current_turn_tid，旧调用点
    （proxy_reviewer / 测试）保持可用。"""
    return current_turn_tid(state)


def _arg_value(tool: str, args: dict):
    """#55: 从工具调用 args 取权限规则匹配值（execute=命令串，其余=路径/pattern）。"""
    if tool == "execute":
        return command(args)
    return arg_value(args, "file_path", "path", "pattern", "command")


def _base_action(state: dict, tool: str, args: dict, value) -> str:
    """#55: 配置规则 + 只读启发式解析的基础动作（allow/ask/deny）。

    不含 yolo/hooks/proxy 覆盖（它们留在 _action_for_args 调用点）——
    「基础 ask」即本调用确实由 proxy 代用户裁定的判据（账本落账门）。
    """
    active_rule = state["tools"].get(tool, state["default"])
    if isinstance(active_rule, str):
        action = active_rule if active_rule in VALID_ACTIONS else "ask"
    else:
        action = resolve_tool_action(active_rule, value)
    # 只读启发式（工单 05）：permissions.heuristics 开启时，只读命令免逐次审批
    if (
        action == "ask"
        and tool == "execute"
        and state.get("heuristics")
        and heuristic_safe(value)
    ):
        return "allow"
    return action


def _action_for_args(state: dict, tool: str, args: dict, request: object = None) -> str:
    """按 state 当前规则 + 一次工具调用的 args 解析动作（allow/ask/deny）。

    YOLO 模式（tui-ux12）：当前 thread 命中 yolo_threads 时一律 "allow"
    （置于 hooks 解析之前 = 最高权限语义，hook 判定同样 bypass）；
    ask 中断（when 谓词）与 deny 拦截（PermissionDenyMiddleware.block）
    双路汇入此函数，一处短路同时消灭「审批弹窗」与「拒绝」。

    Hook 优先于 javis.json permissions（Codex: Hooks → rules → User）。
    """
    if yolo_active(state, _current_turn_tid(state)):
        return "allow"
    hook_rules = state.get("hooks") or []
    if hook_rules and tool in GATED_TOOLS:
        from src.permission_hooks import resolve_permission_hook

        hook = resolve_permission_hook(
            hook_rules,
            tool,
            args if isinstance(args, dict) else {},
            thread_id=_current_turn_tid(state),
            project_root=state.get("project_root"),
        )
        if hook is not None:
            decision, _msg = hook
            if decision in VALID_ACTIONS:
                return decision

    value = _arg_value(tool, args)
    action = _base_action(state, tool, args, value)
    # 替我审批三档判定（Issue #52/#54）：当前 thread 命中 proxy_threads 且
    # action 解析为 ask 时，execute 走 #53 判定层（语义不变，拆出 _proxy_action
    # 以控制 _action_for_args 复杂度）。
    override = _proxy_action(
        state, tool, value, action, args if isinstance(args, dict) else None,
        request=request,
    )
    if override is not None:
        return override
    return action


def _extract_args_from_request(request) -> dict:
    """从 ToolCallRequest（或兼容对象）提取 args dict。"""
    tool_call = getattr(request, "tool_call", None)
    if isinstance(tool_call, dict) and "name" in tool_call:
        return tool_call.get("args", {}) or {}
    return getattr(request, "args", None) or {}


def _log_pattern_skip(state: dict, tool: str, args: dict) -> None:
    """#362 日志留痕：调用命中具体模式规则（非整工具 "*"）免弹卡时记一行 info。

    只读扫描当前规则集取**最后命中**的 allow 模式（与 resolve_tool_action
    「最后匹配胜出」同口径）；整工具 allow / YOLO / 启发式免审批无具体模式
    → 不留痕（留痕语义 = 「学过的模式在替你挡卡片」，可审计可排查）。
    任何异常吞掉不影响裁决（留痕是旁路观测）。
    """
    try:
        value = _arg_value(tool, args)
        rule = (state.get("tools") or {}).get(tool)
        if not isinstance(rule, dict) or not value:
            return
        matched = None
        for pattern, act in rule.items():
            if (
                isinstance(act, str)
                and act == "allow"
                and pattern != "*"
                and _match_pattern(pattern, str(value))
            ):
                matched = pattern
        if matched is not None:
            logger.info(
                "[permissions] 模式命中免审批: %s(%r) → %r", tool, str(value)[:120], matched
            )
    except Exception:  # noqa: BLE001
        pass


def _build_when(state: dict, tool: str, rule: object):
    """构造 when 谓词：按 state 里该工具的当前规则 + 调用参数决定是否中断。

    只有 action=="ask" 才中断（返回 True）；allow/deny 不中断（deny 由
    PermissionDenyMiddleware 在工具层拦截）。

    #149 工单 02: N 档定案于 _proxy_action 内流水线（execute N + proxy 线程：
    地板 / neutral_as 旋钮 / AI 主判，allow/deny 直接定案）；谓词返回 True
    （ask）= 地板 HITL / 断路器回落 / 覆盖上限，弹窗经 LAST 记录携带 AI
    注记。文件工具（#176/#244 file_tools 缺省开：地板零模型、无地板走 AI 主判、
    fail-closed = ask）；YOLO 短路 / 地板 / 显式 deny /
    只读启发式均在 ask 之前定案，!= "ask" 短路保证这些
    路径正交。
    """
    def when(request) -> bool:
        args = _extract_args_from_request(request)
        # #244: 透传 request（用户意图上下文）进文件工具裁决 prompt；block 层
        # 保持 request=None——缓存键不含 request，同轮 when/block 模型只调一次。
        action = _action_for_args(state, tool, args, request)
        if action == "allow":
            # #362: 免弹卡留痕（命中具体模式规则时记日志；整工具/YOLO 不留）
            _log_pattern_skip(state, tool, args)
        return action == "ask"
    return when


def sync_permission_context(
    state: dict | None,
    *,
    project_root: Path | None = None,
) -> None:
    """每轮对话前写入 project_root，供 permission hooks 使用。

    #107: 共享键 state["thread_id"] 的唯一生产写路径即本函数，现已封死（turn tid 经
    jump_in_queue.set_current_thread_id ContextVar）；vestigial 键读侧回落恒 ""（更严格
    fail-safe）。
    """
    if state is None:
        return
    if project_root is not None:
        state["project_root"] = project_root


def build_permission_interrupts(
    permissions: dict | None,
    *,
    hooks: dict | None = None,
    project_root: Path | None = None,
    proxy_review: dict | None = None,
    proxy_review_model: object = None,
    proxy_safe_rules: object = None,
    proxy_danger_rules: object = None,
    proxy_tiers: object = None,
    proxy_floor_patterns: object = None,
    proxy_neutral_as: object = None,
) -> tuple[dict, dict]:
    """把 javis.json 的 permissions 配置转成 deepagents 的 interrupt_on。

    返回 (interrupt_on, state)：
      - interrupt_on：传给 create_deep_agent 的 dict。
      - state：{"tools": {tool: rule}, "default": rule} 可变引用，运行时改它即改行为。

    permissions 缺省/为 None 时，所有 gated tool 默认 "ask"（每次都审批）。
    proxy_review / proxy_review_model（#18，纯 expand）：裁决层配置与模型客户端，
    注入 state 的 PROXY_REVIEW_KEY / PROXY_REVIEW_MODEL_KEY，供 #19 裁决 middleware 消费。
    """
    from src.permission_hooks import parse_permission_hooks
    from src.proxy_decide import normalize_floor_patterns, normalize_neutral_as

    permissions = permissions or {}
    default = permissions.get("*", "ask")
    hook_rules = parse_permission_hooks(hooks or {}, project_root=project_root)
    state = {
        "default": default,
        "tools": {t: permissions.get(t, default) for t in GATED_TOOLS},
        "hooks": hook_rules,
        "thread_id": "",  # #107 vestigial：唯一生产写路径已封死，读侧回落恒 ""（fail-safe）
        "project_root": project_root,
        "heuristics": bool(permissions.get("heuristics", False)),
        "yolo_threads": set(),
        PROXY_THREADS_KEY: set(),
        SIDE_THREADS_KEY: set(),
        SIDE_PARENTS_KEY: {},
        SUBAGENT_PENDING_KEY: {},
        APPROVAL_TIMEOUT_KEY: _approval_timeout_seconds(permissions),
        EXTRA_RULE_TOOLS_KEY: (),
        DYNAMIC_TOOLS_KEY: (),
        PROXY_REVIEW_KEY: proxy_review if isinstance(proxy_review, dict) else {},
        PROXY_REVIEW_MODEL_KEY: proxy_review_model,
        PROXY_REVIEW_LAST_KEY: {},
        PROXY_REVIEW_OVERRIDES_KEY: {},
        PROXY_REVIEW_BREAKERS_KEY: {},
        PROXY_SAFE_RULES_KEY: proxy_safe_rules,
        PROXY_DANGER_RULES_KEY: proxy_danger_rules,
        PROXY_S_EVENTS_KEY: {},
        PROXY_TIERS_KEY: proxy_tiers if isinstance(proxy_tiers, dict) else {},
        PROXY_CLASSIFY_KEY: {},
        PROXY_HARD_SANDBOX_KEY: {},
        PROXY_FLOOR_PATTERNS_KEY: normalize_floor_patterns(proxy_floor_patterns),
        PROXY_NEUTRAL_AS_KEY: normalize_neutral_as(proxy_neutral_as),
        PROXY_VAULT_ROOT_KEY: None,
        PROXY_LEDGER_KEY: {},
        PROXY_TURN_COUNT_KEY: {},
    }
    return _build_interrupt_on(state), state


def build_permission_interrupts_from_state(state: dict) -> dict:
    """从已构造的 state 重建 interrupt_on（供外部复用同一 state 引用时使用）。"""
    from src.proxy_decide import DEFAULT_FLOOR_PATTERNS
    state.setdefault(YOLO_THREADS_KEY, set())
    state.setdefault(PROXY_THREADS_KEY, set())
    state.setdefault(SIDE_THREADS_KEY, set())
    state.setdefault(SIDE_PARENTS_KEY, {})
    state.setdefault(SUBAGENT_PENDING_KEY, {})
    state.setdefault(EXTRA_RULE_TOOLS_KEY, ())
    state.setdefault(DYNAMIC_TOOLS_KEY, ())
    state.setdefault(PROXY_REVIEW_KEY, {})
    state.setdefault(PROXY_REVIEW_MODEL_KEY, None)
    state.setdefault(PROXY_REVIEW_LAST_KEY, {})
    state.setdefault(PROXY_REVIEW_OVERRIDES_KEY, {})
    state.setdefault(PROXY_REVIEW_BREAKERS_KEY, {})
    state.setdefault(PROXY_SAFE_RULES_KEY, None)
    state.setdefault(PROXY_DANGER_RULES_KEY, None)
    state.setdefault(PROXY_S_EVENTS_KEY, {})
    state.setdefault(PROXY_LEDGER_KEY, {})
    state.setdefault(PROXY_TIERS_KEY, {})
    state.setdefault(PROXY_CLASSIFY_KEY, {})
    state.setdefault(PROXY_HARD_SANDBOX_KEY, {})
    state.setdefault(PROXY_TURN_COUNT_KEY, {})
    state.setdefault(PROXY_FLOOR_PATTERNS_KEY, DEFAULT_FLOOR_PATTERNS)
    state.setdefault(PROXY_NEUTRAL_AS_KEY, "n")
    state.setdefault(PROXY_VAULT_ROOT_KEY, None)
    return _build_interrupt_on(state)


def _build_interrupt_on(state: dict) -> dict:
    interrupt_on: dict = {}
    tools = (
        tuple(GATED_TOOLS)
        + tuple(state.get(EXTRA_RULE_TOOLS_KEY) or ())
        + tuple(state.get(DYNAMIC_TOOLS_KEY) or ())
    )
    for tool in dict.fromkeys(tools):
        rule = state["tools"].get(tool, state["default"])
        if isinstance(rule, str) and rule == "allow":
            interrupt_on[tool] = False  # 自动放行
        elif isinstance(rule, str) and rule == "deny":
            interrupt_on[tool] = False  # deny 由工具层拦截；这里不中断
        else:
            # 全部 gated 工具开放 "edit" 决策：UI/CLI 已对所有工具提供「编辑参数」入口
            # （execute 改命令、delete 改目标路径等）；不对称配置会让 langchain 抛
            # "Decision type ... is not allowed for tool ..." ValueError，整轮被弃。
            decisions = ["approve", "reject", "edit"]
            interrupt_on[tool] = {
                "allowed_decisions": decisions,
                "description": f"审批：{tool} 工具调用",
                "when": _build_when(state, tool, rule),
            }
    return interrupt_on


def build_permission_interrupts_extended(
    permissions: dict | None,
    *,
    extra_tools: tuple = (),
    hooks: dict | None = None,
    project_root: Path | None = None,
    proxy_review: dict | None = None,
    proxy_review_model: object = None,
    proxy_safe_rules: object = None,
    proxy_danger_rules: object = None,
    proxy_tiers: object = None,
    proxy_floor_patterns: object = None,
    proxy_neutral_as: object = None,
) -> tuple[dict, dict]:
    """ticket 05: extend gated rules to profile-scoped tools (fail-closed ask).

    Extra tools without an explicit rule default to "ask" (never inherit a
    "*" default that may be "allow"); explicit rules are kept.
    """
    interrupt_on, state = build_permission_interrupts(
        permissions,
        hooks=hooks,
        project_root=project_root,
        proxy_review=proxy_review,
        proxy_review_model=proxy_review_model,
        proxy_safe_rules=proxy_safe_rules,
        proxy_danger_rules=proxy_danger_rules,
        proxy_tiers=proxy_tiers,
        proxy_floor_patterns=proxy_floor_patterns,
        proxy_neutral_as=proxy_neutral_as,
    )
    extra = tuple(dict.fromkeys(extra_tools))
    pool = permissions or {}
    for tool in extra:
        state["tools"].setdefault(tool, pool.get(tool) or "ask")
    state[EXTRA_RULE_TOOLS_KEY] = extra
    return _build_interrupt_on(state), state


def inject_proxy_review_deps(
    state: dict,
    review_config: object,
    review_model: object = None,
) -> None:
    """#18: 把裁决层依赖幂等注入共享 permission state。

    覆写两个键：PROXY_REVIEW_KEY（非 dict 配置归一为 {}）与
    PROXY_REVIEW_MODEL_KEY（模型客户端或 None）；并回填 PROXY_REVIEW_LAST_KEY
    （最近裁决记录 dict，缺省 {}）与 #21 的 PROXY_REVIEW_OVERRIDES_KEY /
    PROXY_REVIEW_BREAKERS_KEY（一次性覆盖计数 / 线程级断路器，缺省 {}）。
    纯扩键：这些键不参与
    _action_for_args 门链路，既有 allow/ask/deny/YOLO/proxy_threads
    行为零变化。外部 state（main.py 预建）与 from_state 回填的
    旧形态 state 注入后同样完整。
    """
    if state is None:
        return
    state[PROXY_REVIEW_KEY] = review_config if isinstance(review_config, dict) else {}
    state[PROXY_REVIEW_MODEL_KEY] = review_model
    state.setdefault(PROXY_REVIEW_LAST_KEY, {})
    state.setdefault(PROXY_REVIEW_OVERRIDES_KEY, {})
    state.setdefault(PROXY_REVIEW_BREAKERS_KEY, {})


def inject_proxy_rules(
    state: dict,
    safe_rules: object = None,
    danger_rules: object = None,
) -> None:
    """#54: 把三档判定用户规则幂等注入共享 permission state（原样透传）。

    覆写 state[PROXY_SAFE_RULES_KEY] / [PROXY_DANGER_RULES_KEY]（jarvis.json
    proxy.safe_rules / proxy.danger_rules 的原始值，str/list/dict/None 均可，
    judge_command 内部归一）；回填 PROXY_S_EVENTS_KEY / PROXY_LEDGER_KEY /
    PROXY_TURN_COUNT_KEY（S 档事件 + #55 查账账本 + 回合计数，缺省 {}）。
    纯扩键：规则仅在当前 thread 处于 proxy 模式且 execute 走判定链时参与
    _action_for_args，未开启或文件工具零行为变化；外部 state 与
    from_state 回填的旧形态 state 注入后同样完整。
    """
    if state is None:
        return
    state[PROXY_SAFE_RULES_KEY] = safe_rules
    state[PROXY_DANGER_RULES_KEY] = danger_rules
    state.setdefault(PROXY_S_EVENTS_KEY, {})
    state.setdefault(PROXY_LEDGER_KEY, {})
    state.setdefault(PROXY_TURN_COUNT_KEY, {})


def inject_proxy_tiers(state: dict | None, tiers: object = None) -> None:
    """#121 P2: inject execution-trust tier policy into shared permission state."""
    if state is None:
        return
    state[PROXY_TIERS_KEY] = tiers if isinstance(tiers, dict) else {}
    state.setdefault(PROXY_CLASSIFY_KEY, {})


def inject_proxy_decide(
    state: dict | None,
    floor_patterns: object = None,
    neutral_as: object = None,
) -> None:
    """#149 工单 01: 注入代理决策核心键（地板清单 + neutral_as 旋钮，零行为变更）。

    floor_patterns None -> 5 种子族默认；两键均经 normalize_* 归一后覆写，
    缺键回填由 build_permission_interrupts_from_state 的 setdefault 兜底。
    """
    if state is None:
        return
    from src.proxy_decide import normalize_floor_patterns, normalize_neutral_as

    state[PROXY_FLOOR_PATTERNS_KEY] = normalize_floor_patterns(floor_patterns)
    state[PROXY_NEUTRAL_AS_KEY] = normalize_neutral_as(neutral_as)


def inject_proxy_vault_root(state: dict | None, vault_path: object = None) -> None:
    """#176: 把知识库（vault/knowledge_base）真实盘路径注入共享 permission state。

    state[PROXY_VAULT_ROOT_KEY] = expanduser 后的路径串（空/None → None）；
    normcase/abspath 归一在消费侧（src.proxy_decide.resolve_target_path）。
    纯扩键：仅 file_tools 开启时参与文件工具地板判定。"""
    if state is None:
        return
    s = str(vault_path).strip() if vault_path not in (None, "") else ""
    s = os.path.expanduser(s).strip() if s else ""
    state[PROXY_VAULT_ROOT_KEY] = s or None


def hard_sandbox_active(state: dict) -> bool:
    """#126 P4b: hard-sandbox capability caps active?

    state[PROXY_HARD_SANDBOX_KEY]["active"]; missing key / non-dict -> False
    (zero behavior change, AC#3)."""
    caps = state.get(PROXY_HARD_SANDBOX_KEY)
    return bool(caps.get("active")) if isinstance(caps, dict) else False


def inject_hard_sandbox_state(state: dict | None, caps: object = None) -> None:
    """#126 P4b: inject hard-sandbox capability caps into the shared
    permission state (T3->"allow" single-knob gate material)."""
    if state is None:
        return
    state[PROXY_HARD_SANDBOX_KEY] = caps if isinstance(caps, dict) else {}


def merge_permissions_deny_wins(
    base: dict | None,
    extra_rules: dict | None,
    deny_tools: tuple = (),
) -> dict:
    """ticket 05: profile rules may only tighten, never relax project rules.

    - a base "deny" survives any non-deny profile rule for that tool;
    - any other profile rule overwrites the base value;
    - deny_tools are forced to "deny" last. Inputs are not mutated.
    """
    merged: dict = dict(base or {})
    for key, rule in (extra_rules or {}).items():
        if merged.get(key) == "deny" and rule != "deny":
            continue
        merged[key] = rule
    for tool in deny_tools or ():
        if merged.get(tool) != "deny":
            merged[tool] = "deny"
    return merged


def build_permission_deny_middleware(state: dict) -> PermissionDenyMiddleware:
    """构造 deny 拦截 middleware（与 interrupt_on 共享同一 state 引用）。"""
    return PermissionDenyMiddleware(state)


def apply_permission_override(state: dict, tool: str, action: str, value: str = "*") -> None:
    """运行时把某工具设为 allow/ask/deny（always approve 入口）。

    若该工具当前是规则集形态，则追加/更新一条全匹配规则；否则直接置字符串。
    """
    rule = state["tools"].get(tool, state["default"])
    if isinstance(rule, dict):
        rule[value] = action
    else:
        state["tools"][tool] = action


def approve_prefix(state: dict, prefix: str, *, tool: str = "execute") -> None:
    """按命令前缀永久放行（工单 03）：写回 "<prefix> *": allow。

    字符串规则先升格为 {"*": 原值}（保持原语义），再追加前缀规则；
    fnmatch 最后匹配胜出（前缀规则追加在尾部，命中即 allow）。
    prefix 为 ("", "*", "全") → 回落整工具 allow（与 always_approve 语义对齐）；
    带引号字符的前缀（如 shlex 错配产物 '"git'）写键 f"{prefix} *"（如 '"git *'），
    fnmatch 匹配不到真实命令 → 保守，不产生意外宽泛授权。
    """
    prefix = (prefix or "").strip()
    if prefix in ("", "*", "全"):
        # 空 / 提取失败 / 显式「全工具」→ 整工具 allow（与 commands.always_approve 语义对齐）
        apply_permission_override(state, tool, "allow")
        return
    rule = state["tools"].get(tool, state["default"])
    if isinstance(rule, dict):
        target = rule
    else:
        base = rule if isinstance(rule, str) and rule in VALID_ACTIONS else "ask"
        target = {"*": base}
        state["tools"][tool] = target
    target[f"{prefix} *"] = "allow"


def approve_pattern(state: dict, tool: str, pattern: str) -> None:
    """#362 模式放行：把用户确认的细粒度模式（如 "git status *" / "src/**"）
    原样写为规则键 {模式: "allow"}。

    与 approve_prefix 的区别：prefix 形态固定追加 " *"（execute 专用语义），
    pattern 是调用方已生成的完整模式文本（文件工具 "dir/**" 也走这里），
    **不做任何改写**。字符串规则先升格 {"*": 原值} 再追加（同 approve_prefix）。
    空 / 通配开头模式为无效输入，忽略（防御性，正常路径已被 validate_pattern_edit 拦截）。
    """
    pattern = (pattern or "").strip()
    if not pattern or pattern.startswith("*"):
        return
    rule = state["tools"].get(tool, state["default"])
    if isinstance(rule, dict):
        target = rule
    else:
        base = rule if isinstance(rule, str) and rule in VALID_ACTIONS else "ask"
        target = {"*": base}
        state["tools"][tool] = target
    target[pattern] = "allow"


def revoke_pattern(state: dict, tool: str, pattern: str) -> bool:
    """#362 撤销模式放行：从规则集删掉一条模式键（/permissions 删除入口）。

    返回 True = 确实删掉了一条（state 即时生效，重启后若 jarvis.json 已
    同步删除则不再恢复）；False = 规则集形态不符或键不存在（无操作）。
    字符串规则（整工具 allow 等）不动——撤销只针对模式键。
    """
    pattern = (pattern or "").strip()
    if not pattern:
        return False
    rule = state["tools"].get(tool, state["default"])
    if not isinstance(rule, dict):
        return False
    return rule.pop(pattern, None) is not None


def learned_patterns(state: dict) -> list[tuple[str, str]]:
    """#362 列出现有模式规则（/permissions 清单）：[(tool, pattern), ...]。

    只列 dict 规则集形态的键（工具级 "*" 键与字符串规则不算「学到的模式」；
    手动整工具 allow 是字符串形态，天然被排除）。顺序 = 工具插入序 × 规则插入序。
    """
    out: list[tuple[str, str]] = []
    tools = state.get("tools") or {}
    for tool, rule in tools.items():
        if isinstance(rule, dict):
            for pattern in rule:
                if pattern != "*":
                    out.append((tool, str(pattern)))
    return out


def _proxy_danger_prefix(state: dict, tool: str, args: object) -> str:
    """#54: 危险档命中拦截时给模型的回执加「⛔ 代批拦截」引导前缀；其余场景返回空串。

    仅当 tool == "execute" 且当前 thread 处于 proxy 模式且 judge_command 判定为
    D 档时返回引导句（带命中规则标签，模型可据此区分配置 deny 与代批拦截）；
    配置层 deny 与非 proxy 线程返回空 → _deny_message 回落通用文案。
    """
    if tool != "execute" or not proxy_active(state, _current_turn_tid(state)):
        return ""
    from src.proxy_policy import TIER_D, judge_command  # 惰性 import 防循环

    args = args if isinstance(args, dict) else {}
    value = command(args)
    # 与 _record_proxy_decision 同源落账门：基础动作（配置规则+启发式）非 ask
    # = 配置层直接 deny → 拦截归配置，回执不加「代批拦截」前缀（docstring 契约）。
    if _base_action(state, "execute", args, value) != "ask":
        return ""
    tier, label = judge_command(
        value,
        state.get(PROXY_SAFE_RULES_KEY),
        state.get(PROXY_DANGER_RULES_KEY),
    )
    if tier != TIER_D:
        return ""
    return (
        f"⛔ 代批拦截：命令命中危险规则「{label or "user danger rules"}」。"
        "/proxy 模式自动拦截破坏性命令，不弹窗，请更换方案。"
    )


def _proxy_neutral_prefix(state: dict, tool: str, args: object) -> str:
    """#149 工单 02: N 档流水线代批拦截（AI 主判 deny）时给模型的回执加
    「⛔ 代批拦截」引导前缀；其余场景返回空串。

    镜像 _proxy_danger_prefix：仅当 tool == "execute" + 当前 thread 处于
    proxy + 基础动作 ask + 命令档 N + LAST 记录为流水线 deny 且 cmd 字段与
    当次命令前 80 字精确匹配（防跨命令误挂；legacy 记录无 cmd 键 → 失配
    不挂）时返回；verdict 非空拼 AI 主判注记，否则回落 note（fail-closed
    文案）。
    """
    if tool != "execute" or not proxy_active(state, _current_turn_tid(state)):
        return ""
    from src.proxy_policy import TIER_N, judge_command_full  # 惰性 import 防循环
    from src.proxy_reviewer import review_last_record  # 惰性 import 防循环

    args = args if isinstance(args, dict) else {}
    value = command(args)
    if _base_action(state, "execute", args, value) != "ask":
        return ""
    tier, _label, _structural = judge_command_full(
        value,
        state.get(PROXY_SAFE_RULES_KEY),
        state.get(PROXY_DANGER_RULES_KEY),
    )
    if tier != TIER_N:
        return ""
    tid = _current_turn_tid(state)
    rec = review_last_record(state, "execute", tid)
    if not rec or rec.get("outcome") != "deny":
        return ""
    if str(rec.get("cmd") or "") != str(value)[:80]:
        return ""  # 跨命令误挂防御（legacy 记录无 cmd 键 → 不挂前缀）
    verdict = str(rec.get("verdict") or "")
    if verdict:
        return (
            f"⛔ 代批拦截：AI 主判 {verdict}（confidence "
            f"{rec.get('confidence') or 'low'}）："
            f"{str(rec.get('reasoning') or '')[:120]}。/proxy 模式自动拒绝，"
            "不弹窗，请更换方案。"
        )
    return (
        f"⛔ 代批拦截：{rec.get('note') or 'LLM 裁决层不可用，fail-closed 拒绝'}。"
        "/proxy 模式自动拒绝，不弹窗，请更换方案。"
    )


class PermissionDenyMiddleware(GuardMiddleware):
    """deny 规则拦截：命中 deny 的工具调用不执行，直接返回 permission-denied 错误。

    挂在 wrap_tool_call / awrap_tool_call（工具执行前），state 与 interrupt_on
    共享同一引用 —— always approve / 运行时改 state 立即生效，无需重建 agent。
    返回错误 ToolMessage 而非中断（无人工审批），覆盖 CLI / 定时任务 / invoke。
    """

    def __init__(self, state: dict):
        super().__init__()
        self.state = state

    @property
    def name(self) -> str:
        return "permission-deny"

    def block(self, view: ToolCallView) -> str | None:
        tool = view.name
        extra = tuple(self.state.get(EXTRA_RULE_TOOLS_KEY) or ()) + dynamic_tools(self.state)
        if tool not in GATED_TOOLS and tool not in extra:
            return None
        action = _action_for_args(self.state, tool, view.args)
        self._record_proxy_decision(view, action)
        if action != "deny":
            return None
        self._record_deny(view, tool)
        return self._deny_message(
            view,
            tool,
            prefix=(
                _proxy_danger_prefix(self.state, tool, view.args)
                or _proxy_neutral_prefix(self.state, tool, view.args)
            ),
        )

    def _record_proxy_decision(self, view: ToolCallView, action: str) -> None:
        """#55: S/D 落账单一 choke point——block() 在工具执行时运行。

        落账门（全部满足才记）：当前 thread proxy 开启、且基础动作（配置规则+
        启发式，排除 yolo/hooks/proxy 覆盖）解析为 ask——即本调用确实「由 proxy
        代用户裁定」：execute S 档+allow → ⚡ S 事件 + 账本「已放行」；D 档+deny
        → 账本「已拦截」。#176: 文件工具代批放行 → ⚡ S 样式事件（rule="file"）
        + 账本「已放行」（门：LAST 记录 outcome=allow 且匹配本调用）。
        配置直接 allow/deny 或 proxy 未开 → 不记账（非 proxy 代批）。
        """
        state = self.state
        args = view.args if isinstance(view.args, dict) else {}
        tid = _current_turn_tid(state)
        from src.proxy_decide import FILE_TOOLS  # 惰性 import 防循环

        if view.name in FILE_TOOLS:
            value = arg_value(args, "file_path", "path", "pattern", "command")
            if action != "allow" or not proxy_active(state, tid):
                return
            if _base_action(state, view.name, args, value) != "ask":
                return
            cfg = state.get(PROXY_REVIEW_KEY) or {}
            if not bool(cfg.get("file_tools")) or not bool(cfg.get("enabled", True)):
                return
            from src.proxy_policy import TIER_S  # 惰性 import 防循环
            from src.proxy_reviewer import review_last_record  # 惰性 import 防循环

            rec = review_last_record(state, view.name, tid)
            if not (
                rec
                and rec.get("outcome") == "allow"
                and str(rec.get("cmd") or "")[:80] == str(value or "")[:80]
            ):
                return
            _record_proxy_s_event(state, tid, str(value or ""), "file")
            proxy_record_event(state, tid, TIER_S, str(value or ""), "file", "已放行")
            return
        if view.name != "execute" or action not in ("allow", "deny"):
            return
        if not proxy_active(state, tid):
            return
        value = command(args)
        if _base_action(state, "execute", args, value) != "ask":
            return
        from src.proxy_policy import TIER_D, TIER_S, judge_command  # 惰性 import 防循环

        tier, label = judge_command(
            value,
            state.get(PROXY_SAFE_RULES_KEY),
            state.get(PROXY_DANGER_RULES_KEY),
        )
        if tier == TIER_S and action == "allow":
            _record_proxy_s_event(state, tid, value, label)
            proxy_record_event(state, tid, TIER_S, value, label, "已放行")
        elif tier == TIER_D and action == "deny":
            proxy_record_event(state, tid, TIER_D, value, label, "已拦截")

    def _record_deny(self, view: ToolCallView, tool: str) -> None:
        """ticket 05: best-effort deny audit line (hash + length, never raw args)."""
        try:
            value = (
                command(view.args)
                if tool == "execute"
                else arg_value(view.args, "file_path", "path", "pattern", "command")
            )
            record = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "tool": tool,
                "action": "deny",
                "prefix": extract_command_prefix(value) if tool == "execute" else "",
                "value_hash": hashlib.sha1(value.encode("utf-8", "replace")).hexdigest()[:12],
                "value_len": len(value),
                "thread_id": _current_turn_tid(self.state),
            }
            from src.project_paths import user_home

            audit_dir = user_home() / "audit"
            audit_dir.mkdir(parents=True, exist_ok=True)
            with (audit_dir / "permissions.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            from src.profiles.observability import ops_event

            ops_event(
                "tool_permission_denied",
                tool=tool,
                prefix=record["prefix"],
                thread_id=record["thread_id"],
            )
        except Exception:
            pass

    def _deny_message(self, view: ToolCallView, tool: str, *, prefix: str = "") -> str:
        """命中 deny 时生成给模型的错误消息。"""
        value = (
            command(view.args)
            if tool == "execute"
            else arg_value(view.args, "file_path", "path", "pattern", "command")
        )
        hook_msg = ""
        hook_rules = self.state.get("hooks") or []
        if hook_rules and tool in GATED_TOOLS:
            from src.permission_hooks import resolve_permission_hook

            hook = resolve_permission_hook(
                hook_rules,
                tool,
                view.args if isinstance(view.args, dict) else {},
                thread_id=_current_turn_tid(self.state),
                project_root=self.state.get("project_root"),
            )
            if hook and hook[0] == "deny" and hook[1]:
                hook_msg = f" Hook: {hook[1]}"
        lead = prefix or "Permission denied: 操作被 javis.json permissions 规则拒绝（deny）。"
        return (
            f"{lead}"
            f"工具 {tool}，参数 {value or view.args}。{hook_msg} 请更换方案或询问用户，不要重试相同调用。"
        )


class SideTaskGuardMiddleware(GuardMiddleware):
    """side 会话工具守卫：side 会话只读（仅读/搜，对标 codex side）。
    task（sub-agents）、execute（命令执行）与已注册动态工具（#254，MCP 等）被拦截；
    读/搜工具放行（第三方自报只读不受信任）。

    挂在主代理 wrap_tool_call / awrap_tool_call（工具执行前），state 与
    interrupt_on 共享同一引用 —— side_open/side_close 即时生效，无需重建 agent。
    门读点（工单 #4）改读 thread-local（streaming.run_agent_turn 每回合
    入口 set、finally 清），免疫并发 side/sched 回合对共享键 state["thread_id"]
    的覆写；未走 run_agent_turn 的路径回落共享键（旧行为），不回归。
    """

    def __init__(self, state: dict):
        super().__init__()
        self.state = state

    @property
    def name(self) -> str:
        return "side-task-guard"

    def block(self, view: ToolCallView) -> str | None:
        if not side_active(self.state, _current_turn_tid(self.state)):
            return None
        if view.name == "task":
            return ("Error: side 会话中不可用 sub-agents（task 工具）。"
                    "/side close 返回主线后再用。")
        if view.name == "execute":
            return ("Error: side 会话为只读（仅读/搜，对标 codex side），execute 被禁用。"
                    "/side close 返回主线后再执行命令。")
        if view.name in dynamic_tools(self.state):
            return ("Error: 动态工具 " + view.name + " 在 side 会话中被禁用（side 只读，"
                    "第三方自报只读不受信任，仅放行既有只读工具）。"
                    "/side close 返回主线后再用。")
        return None


def dump_permissions_json(permissions: dict, json_path: Path) -> None:
    """把当前内存 permissions 写回 javis.json（供 always approve 持久化）。"""
    data = json.loads(json_path.read_text(encoding="utf-8"))
    data["permissions"] = permissions
    json_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
