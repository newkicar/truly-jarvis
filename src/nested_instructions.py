"""#359: 嵌套 AGENTS.md 指令按需注入（nested instructions on-demand injection）。

问题：项目指令此前只有启动注入的两级——全局 ~/.jarvis/AGENTS.md +
{project_root}/AGENTS.md（build_main_prompt → load_project_instructions，#345 护栏）；
项目子目录里的 AGENTS.md 模型必须自己 read_file 才能看到。本模块做按需注入：

- **触发面**（wrap_tool_call，按工具名观察）：read_file/edit_file/write_file/grep
  **实际执行成功**后记录目标位置（不解析 execute 命令、不看结果内容——#355 等同名
  工具替换天然兼容）。发现失败绝不影响工具执行（opencode read.ts 同款纪律：
  "Discovery failures never fail the read"）。
- **注入面**（before_model）：下一次模型调用前，从记录位置向上走到项目根（含），
  收集未注入过的指令文件（每级 AGENTS.md 优先、legacy JARVIS.md 回落，复用
  project_paths._read_instructions_raw；**项目根级跳过**——启动已注入），以
  SystemMessage（带 `[指令: <rel>]` 来源标记，外→内序）注入历史；SystemHeadMiddleware
  （最内层）调用时合并进唯一 system 头——wire 恰好一个 System 在 0 位（#181 网关
  硬规则），checkpoint/undo/转录不受影响。
- **变更检测**：per-thread 台账记内容哈希；已注入文件会话中被修改 → 下次注入
  diff 摘要（增删行 + 路径，#345 护栏截断），绝不全文重发。
- **配置开关**：jarvis.json `instructions.nested`（缺省 true）；off = agent.py 不
  prepared 该键 = 槽跳过 = 行为与现状完全一致（根 AGENTS.md 启动注入不变）。

台账落点：permission_state["nested_instructions"]，线程分片 {tid: {files, pending}}
（thread_modes/yolo_threads 同惯例）——跨线程/会话隔离、随 agent 重建存活
（/model 切换不重复注入），纯内存不落盘、重启即空（历史里的 SystemMessage 仍在，
history-marker 扫描防重注）。

明确不做（边界）：
- 不注入项目根外的 AGENTS.md（walk 止于项目根；路径解析后做根内 boundary 检查，
  界外 = 忽略）；
- 不启动预加载子目录指令（仅按需）；
- 不改变权限语义（指令是提示不是授权）；
- 仅主代理（子代理栈无 SystemHead 槽，挂上会散落 System 触发 400）；
- grep 以搜索目录（path 参数）为锚，不解析命中文件清单（output_mode 三形态 +
  max_count 截断使解析脆弱；目录链覆盖已足够）；
- 指令文件被删除不提示（walk 链中消失，旧文本留在历史直到压缩）——已知限制。
"""
from __future__ import annotations

import difflib
import hashlib
import logging
from pathlib import Path

from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import SystemMessage

from src.project_paths import (
    INSTRUCTIONS_DEFAULT_MAX_KB,
    _read_instructions_raw,
    apply_instructions_cap,
)
from src.tool_call import arg_value, tool_call_view

__all__ = [
    "MAX_PENDING",
    "NESTED_KEY",
    "NestedInstructionsMiddleware",
    "discover_chain",
    "diff_summary",
    "resolve_target",
]

logger = logging.getLogger(__name__)

# 观察面：文件工具按 file_path 参数锚定；grep 按 path（搜索目录）锚定。
WATCHED_TOOLS = frozenset({"read_file", "edit_file", "write_file"})
WATCHED_SEARCH_TOOLS = frozenset({"grep"})

# permission_state 键（线程分片台账，thread_modes 同惯例）。
NESTED_KEY = "nested_instructions"

# per-thread pending 上限（before_model 每轮排空，正常远小于此；防极端堆积）。
MAX_PENDING = 200

# 注入消息来源标记（history-marker 扫描与模型可见归因共用）。
MARKER_FULL = "[指令: {rel}]"
MARKER_DIFF = "[指令变更: {rel}]"


def _content_hash(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def build_prefix_map(config) -> dict[str, Path]:
    """虚拟前缀 → 真实目录（/workspace/、/vault/、/memories/；缺省跳过）。

    commands.virtual_path_mappings 的中间件侧精简版（避免 import commands 重层）；
    skill 层前缀不在表内（skill 目录多在项目根外或 .jarvis/ 下，链 walk 自然覆盖）。
    """
    mapping: dict[str, Path] = {}
    root = getattr(config, "project_root", None)
    if root:
        mapping["/workspace/"] = Path(root)
    vault = getattr(config, "vault_path", None)
    if vault:
        mapping["/vault/"] = Path(vault)
    mem = getattr(config, "memory_dir", None)
    if mem:
        mapping["/memories/"] = Path(mem)
    return mapping


def _apply_virtual_prefix(value: str, prefix_map: dict[str, Path]) -> tuple[Path, bool]:
    """虚拟前缀最长匹配 → (解析路径, 是否命中前缀)；未命中原样 Path(value)。"""
    norm = value.replace("\\", "/")
    best: str = ""
    for prefix in prefix_map:
        if norm.startswith(prefix) and len(prefix) > len(best):
            best = prefix
    if not best:
        return Path(value), False
    rest = norm[len(best):].lstrip("/")
    return prefix_map[best] / rest, True


def resolve_target(
    tool_name: str,
    args: dict,
    project_root: Path,
    prefix_map: dict[str, Path],
) -> Path | None:
    """工具参数 → 项目根内真实路径；界外/缺失/不可解析 → None（不注入）。

    - read_file/edit_file/write_file：file_path 参数；
    - grep：path 参数（搜索目录；缺省 = backend cwd，无锚不注入）；
    - 虚拟前缀（/workspace/ 等）→ 映射目录；相对路径 → 项目根基准；绝对 → 原样；
    - boundary：resolve 后必须落在项目根内（含根本身），否则 None。
    """
    if tool_name in WATCHED_TOOLS:
        raw = arg_value(args or {}, "file_path")
    elif tool_name in WATCHED_SEARCH_TOOLS:
        raw = arg_value(args or {}, "path")
    else:
        return None
    if not raw:
        return None
    try:
        target, _hit = _apply_virtual_prefix(raw, prefix_map)
        if not target.is_absolute():
            target = Path(project_root) / target
        root = Path(project_root).resolve()
        resolved = target.resolve()
        resolved.relative_to(root)  # 界外抛 ValueError → None
        return resolved
    except (OSError, ValueError):
        return None


def discover_chain(start_dir: Path, project_root: Path) -> list[tuple[Path, str]]:
    """从 start_dir 向上走到项目根（含），收集指令文件，外→内序。

    每级 AGENTS.md 优先、legacy JARVIS.md 回落、空文件跳过（_read_instructions_raw
    语义）；**项目根级跳过**（build_main_prompt 启动已注入全局+根两级）。
    start_dir 即项目根（或更高层）→ 空表。
    """
    root = Path(project_root).resolve()
    try:
        start = Path(start_dir).resolve()
        start.relative_to(root)
    except (OSError, ValueError):
        return []
    collected: list[tuple[Path, str]] = []
    current = start if start.is_dir() else start.parent
    while True:
        try:
            current.relative_to(root)
        except ValueError:
            break  # 走到根之外（理论上不会，root 含边界）
        if current != root:
            found = _read_instructions_raw(current)
            if found is not None:
                collected.append(found)
        if current == root:
            break
        current = current.parent
    collected.reverse()  # walk 内→外 → 返回外→内（AC① 注入顺序）
    return collected


def diff_summary(old: str, new: str) -> str:
    """旧→新统一 diff（n=0：只含增删行，无上下文——AC② 未变内容零出现）。

    lineterm="" 防双换行。无差异 → ""。
    """
    lines = difflib.unified_diff(
        old.splitlines(),
        new.splitlines(),
        fromfile="before",
        tofile="after",
        lineterm="",
        n=0,
    )
    return "\n".join(lines)


def has_diff_changes(diff_text: str) -> bool:
    """diff 是否含实际增删行（---/+++ 头与上下文行不算变化）。"""
    return any(
        line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
        for line in diff_text.splitlines()
    )


def _rel_label(path: Path, project_root: Path) -> str:
    """注入标记用的项目相对路径（posix 风格）；越界/不可算回落绝对路径。"""
    try:
        return path.resolve().relative_to(Path(project_root).resolve()).as_posix()
    except (OSError, ValueError):
        return str(path)


class NestedInstructionsMiddleware(AgentMiddleware):
    """主代理嵌套指令按需注入：wrap_tool_call 观察 + before_model 注入。

    台账（per-thread，落 permission_state[NESTED_KEY]）：
    ``{tid: {"files": {路径: {"hash", "text"}}, "pending": [起始目录, …]}}``。
    thread_id 解析：图内真源（langgraph get_config configurable.thread_id）优先，
    回落 current_turn_tid（ContextVar/共享键，plan_mode 同款读法）。
    """

    def __init__(self, config, permission_state: dict | None = None) -> None:
        super().__init__()
        self._project_root = Path(getattr(config, "project_root", ".")).resolve()
        self._prefix_map = build_prefix_map(config)
        self._max_kb = int(
            getattr(config, "instructions_max_kb", INSTRUCTIONS_DEFAULT_MAX_KB)
            or INSTRUCTIONS_DEFAULT_MAX_KB
        )
        self._state = permission_state if isinstance(permission_state, dict) else {}

    @property
    def name(self) -> str:
        return "nested-instructions"

    # ---- thread 作用域 ----------------------------------------------------

    def _tid(self) -> str:
        try:
            from langgraph.config import get_config

            cfg = get_config() or {}
            tid = str((cfg.get("configurable") or {}).get("thread_id") or "")
            if tid:
                return tid
        except Exception:  # 图外直调（测试/工具路径）无 config 上下文
            pass
        from src.permissions import current_turn_tid

        return current_turn_tid(self._state)

    def _bucket(self, tid: str) -> dict:
        table = self._state.setdefault(NESTED_KEY, {})
        return table.setdefault(tid, {"files": {}, "pending": []})

    # ---- 触发面：wrap_tool_call 观察 --------------------------------------

    def _observe(self, request, result) -> None:
        view = tool_call_view(request)
        if view.name not in WATCHED_TOOLS and view.name not in WATCHED_SEARCH_TOOLS:
            return
        if result is None:  # 无 ToolMessage 返回 = 异常路径，不发现
            return
        status = getattr(result, "status", None)
        if status == "error":  # 工具失败（文件不存在/权限拒绝等）= 未触及，不发现
            return
        target = resolve_target(
            view.name, view.args, self._project_root, self._prefix_map
        )
        if target is None:
            return
        start = target if view.name in WATCHED_SEARCH_TOOLS else target.parent
        tid = self._tid()
        if not tid:
            return  # 无 thread 上下文 = fail-safe 不注入（台账不跨会话共享）
        bucket = self._bucket(tid)
        pending = bucket["pending"]
        key = str(start)
        if key not in pending:
            pending.append(key)
            if len(pending) > MAX_PENDING:
                pending.pop(0)

    def wrap_tool_call(self, request, handler):
        result = handler(request)
        try:
            self._observe(request, result)
        except Exception:  # 发现失败绝不影响工具执行
            logger.warning("嵌套指令发现失败（已忽略）", exc_info=True)
        return result

    async def awrap_tool_call(self, request, handler):
        result = await handler(request)
        try:
            self._observe(request, result)
        except Exception:  # 发现失败绝不影响工具执行
            logger.warning("嵌套指令发现失败（已忽略）", exc_info=True)
        return result

    # ---- 注入面：before_model 排空 pending --------------------------------

    def _flush(self, state) -> list[SystemMessage] | None:
        tid = self._tid()
        if not tid:
            return None
        bucket = self._bucket(tid)
        pending = bucket["pending"]
        if not pending:
            return None
        bucket["pending"] = []
        messages = (state or {}).get("messages") or []
        out: list[SystemMessage] = []
        for start_str in pending:
            for f, text in discover_chain(Path(start_str), self._project_root):
                msg = self._process_file(f, text, bucket, messages)
                if msg is not None:
                    out.append(msg)
        return out or None

    def _process_file(self, f: Path, text: str, bucket: dict, messages: list):
        """单文件台账比对 → SystemMessage（全文/diff/None）；台账同步更新。"""
        rel = _rel_label(f, self._project_root)
        try:
            digest = _content_hash(f.read_bytes())
        except OSError:
            return None  # 读不到 = 跳过（下轮再试）
        entry = bucket["files"].get(str(f))
        if entry is not None and entry.get("hash") == digest:
            return None  # 已注入且未变
        capped = apply_instructions_cap(f, text, self._max_kb)
        if entry is None:
            return self._first_injection(f, rel, capped, digest, bucket, messages)
        # 已注入且内容变化 → diff 摘要（绝不全文重发）
        diff = diff_summary(str(entry.get("text") or ""), capped)
        bucket["files"][str(f)] = {"hash": digest, "text": capped}
        if not has_diff_changes(diff):
            return None  # 仅空白/截断标记级变化 = 无实质增删，静默更新台账
        body = apply_instructions_cap(f, diff, self._max_kb)
        return SystemMessage(
            content=(
                MARKER_DIFF.format(rel=rel)
                + f" 该目录指令已变更，diff 摘要如下（全文用 read_file 读：{f}）：\n{body}"
            )
        )

    def _first_injection(self, f: Path, rel: str, capped: str, digest: str, bucket: dict, messages: list):
        """首次注入：历史已含同文件标记（重启后台账丢失）→ 只补台账不重注。"""
        marker = MARKER_FULL.format(rel=rel)
        already = any(
            isinstance(m, SystemMessage) and marker in str(getattr(m, "content", "") or "")
            for m in messages
        )
        bucket["files"][str(f)] = {"hash": digest, "text": capped}
        if already:
            return None
        return SystemMessage(
            content=(
                marker
                + f" 以下是该目录的项目指令（自动发现；在 {rel} 下工作时适用。"
                + "指令是提示，不改变任何权限边界）：\n"
                + capped
            )
        )

    def before_model(self, state, runtime):
        msgs = self._flush(state)
        return {"messages": msgs} if msgs else None

    async def abefore_model(self, state, runtime):
        msgs = self._flush(state)
        return {"messages": msgs} if msgs else None
