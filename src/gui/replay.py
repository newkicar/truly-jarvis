"""会话回放记录重建（工单 06：工具行持久化，切会话/重启 app 不丢）。

从检查点消息重建 user/AI 文本 + 工具行（AIMessage.tool_calls × ToolMessage
按 tool_call_id 配对；输出/错误态齐全；工具行默认折叠带「＋ 详情」）。
只读 get_state，不改检查点写入。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from src import commands


@dataclass
class ToolRecord:
    name: str
    args_text: str
    error: bool
    output: str
    depth: int = 0


@dataclass
class Record:
    kind: str  # user / thinking / ai / tool
    text: str = ""
    tool: ToolRecord | None = None


def _msg_reasoning(m: Any) -> str:
    """#395: 从检查点消息提取思考文本（回放折叠展示）。

    优先级与 streaming.extract_reasoning 一致：additional_kwargs["reasoning_content"]
    （网关常用字段，#343 捕获）优先，其次官方 reasoning dict 的 summary。全空返回 ""。
    """
    ak = getattr(m, "additional_kwargs", None)
    if not isinstance(ak, dict):
        return ""
    rc = ak.get("reasoning_content")
    if isinstance(rc, str) and rc.strip():
        return rc.strip()
    reasoning = ak.get("reasoning")
    if not isinstance(reasoning, dict):
        return ""
    parts: list[str] = []
    for part in reasoning.get("summary") or []:
        if isinstance(part, dict):
            pt = part.get("text")
            if isinstance(pt, str) and pt.strip():
                parts.append(pt.strip())
        elif isinstance(part, str) and part.strip():
            parts.append(part.strip())
    return "\n".join(parts)


def _msg_text(m: Any) -> str:
    c = getattr(m, "content", "")
    if isinstance(c, str):
        return c
    if isinstance(c, list):  # 多模态 content 块
        parts = []
        for b in c:
            if isinstance(b, dict) and b.get("type") in ("text", None):
                parts.append(str(b.get("text", "")))
            elif isinstance(b, str):
                parts.append(b)
        return "\n".join(p for p in parts if p)
    return str(c)


def thread_record(
    agent: Any, thread_id: str, max_messages: int = 500, skip_first: int = 0
) -> list[Record]:
    """检查点消息 → 展示记录序列（user/AI 文本 + 工具行，tool_call_id 配对）。

    #118 skip_first：侧边会话切掉 boundary SystemMessage + 继承的主线历史
    （1 + inherited_message_count），侧屏只显示本会话自己的新消息；
    切片在 max_messages 尾部窗口之前做（SystemMessage 本不产记录，继承
    主线历史则不应上侧屏）。
    """
    state = agent.get_state(commands.thread_config(thread_id))
    messages = ((state.values or {}).get("messages")) or [] if state else []
    if skip_first:
        messages = messages[skip_first:]
    if max_messages is not None and len(messages) > max_messages:
        messages = messages[-max_messages:]
    return _records_from_messages(messages)


def compact_probe(agent: Any, thread_id: str, max_records: int = 400) -> tuple[list[Record], int]:
    """回合前压缩基线快照（ADR-0014 ①④）：一次 get_state → (最新展示记录, 截断前消息总数)。

    回合结束后若 post 消息数 < pre_count → 本轮压缩过；UI 合并「基线 + 当前 live」
    重建 pane，压缩后历史不再空白（对标 codex：token 可压缩、记录仍在屏上）。
    get_state 异常由调用方兜底（本函数自身不吞异常）。
    """
    state = agent.get_state(commands.thread_config(thread_id))
    messages = ((state.values or {}).get("messages")) or [] if state else []
    pre_count = len(messages)
    records = _records_from_messages(messages)
    if max_records is not None and len(records) > max_records:
        records = records[-max_records:]
    return records, pre_count


def _records_from_messages(messages: list) -> list[Record]:  # noqa: C901
    """展示记录构建（user/AI 文本 + 工具行配对；悬挂 tool_call 出折叠行）。"""
    pending: dict[str, tuple[str, str]] = {}  # call_id → (name, args_text)
    records: list[Record] = []

    for m in messages:
        mtype = getattr(m, "type", "")
        if mtype == "human":
            t = _msg_text(m)
            if t:
                records.append(Record("user", t))
        elif mtype == "ai":
            # #395: 思考块在正文之前（默认折叠展示）；无思考则不产记录（不出空块）
            reasoning = _msg_reasoning(m)
            if reasoning:
                records.append(Record("thinking", reasoning))
            t = _msg_text(m)
            if t:
                records.append(Record("ai", t))
            for tc in getattr(m, "tool_calls", None) or []:
                name = tc.get("name", "?") if isinstance(tc, dict) else getattr(tc, "name", "?")
                args = tc.get("args", {}) if isinstance(tc, dict) else getattr(tc, "args", {})
                cid = (tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", "")) or ""
                try:
                    args_text = json.dumps(args, ensure_ascii=False)
                except (TypeError, ValueError):
                    args_text = str(args)
                if cid:
                    pending[cid] = (name, args_text)
                else:  # 无 id 的 tool_call（历史脏数据）：立即出一行
                    records.append(Record("tool", "", ToolRecord(name, args_text, False, "")))
        elif mtype == "tool":
            cid = getattr(m, "tool_call_id", "") or ""
            name, args_text = pending.pop(cid, ("?", ""))
            err = getattr(m, "status", None) == "error" or _looks_like_error(_msg_text(m))
            records.append(
                Record("tool", "", ToolRecord(name, args_text, err, _msg_text(m)))
            )
        # system / 其他 → 不展示
    # 悬挂 tool_call（中断轮 / 未回填结果）→ 也出一行（默认折叠，无输出）
    for name, args_text in pending.values():
        records.append(Record("tool", "", ToolRecord(name, args_text, False, "")))
    return records


def _looks_like_error(text: str) -> bool:
    t = (text or "")[:200]
    return t.startswith("[ERROR]") or t.startswith("[Command failed")
