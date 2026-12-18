"""文件执行边界截断占位符护栏（#193）。

deepagents SummarizationMiddleware 压缩旧工具调用时把长参数截为
``value[:20] + truncation_text``（默认 ``" ...(argument truncated)"`` /
``" ...(truncated)"``）。模型可能在后续轮次把这段截断副本当"原文"重发
给 write_file / edit_file，导致已有长文件被 43 字节占位符静默覆盖。

本守卫在最终工具执行边界拦截已知截断形态的重提交，返回 error ToolMessage
并附可行动恢复指引；拒绝发生在 backend 写入之前（不预写/不截断目标文件）。

2026-12-17 复核修复：
- 检测器抗挪位/抗追加：marker 不再要求严格 endswith —— 出现在「尾部附近」
  （marker 前缀 ≤ 24 字符 且 尾部 ≤ 16 字符）即判疑似截断；末尾追加
  空格/换行/标点/注释/任意字符均不构成完整性证明。
- 删除旧文案「在内容尾部追加任意字符即可确认」的误导指引。
- 合法含 marker 内容须经用户显式确认：调用 confirm_truncation_write()
  写审计记录（$JARVIS_HOME/memory/truncation_confirmations.jsonl，
  TTL 30 分钟，按 路径 + 内容 SHA256 精确匹配）才放行。该 API 无模型
  工具面：模型自行生成/追加的任何字符都不会命中。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

from src.guard import GuardMiddleware
from src.tool_call import ToolCallView

# deepagents 截断 marker（与上游 SummarizationMiddleware._truncate_tool_call 对齐）
_TRUNCATION_MARKERS: frozenset[str] = frozenset({
    "...(argument truncated)",
    "...(truncated)",
})
# 截断前保留的原文最大长度（上游 value[:20]），允许少量容差
_PRE_MARKER_MAX_LEN: int = 24
# 尾部挪位容忍窗口：marker 之后任意 ≤16 字符（空白/换行/标点/注释/备注）
# 仍判疑似截断 —— 尾部追加字符不构成完整性证明
_TRAILING_TOLERANCE: int = 16

_WRITE_TOOLS: frozenset[str] = frozenset({"write_file", "write"})
_EDIT_TOOLS: frozenset[str] = frozenset({"edit_file", "edit"})

# 显式确认审计记录（仅用户；模型无工具面可调）
_CONFIRM_TTL_SECONDS: int = 30 * 60
_CONFIRM_FUTURE_SLACK_SECONDS: int = 5
_CONFIRMATIONS_SUBPATH: tuple[str, ...] = ("memory", "truncation_confirmations.jsonl")

_ERROR_TEMPLATE = (
    "[truncation-guard] 拒绝写入：{tool} 参数 {field} 检测到疑似 deepagents 压缩占位符"
    "（「{marker}」出现在尾部附近，前缀 ≤ {limit} 字符、尾部 ≤ {tail} 字符）。"
    "这不是完整内容，直接写入会覆盖/损坏目标文件。\n"
    "注意：把 marker 挪开、在尾部追加空白/换行/标点/注释或任意字符都"
    "不构成确认，仍会被拒绝；请勿微调尾部重试。\n"
    "恢复指引：\n"
    "  1. 用 read_file 读取当前磁盘上的目标文件，确认现状；\n"
    "  2. 从压缩前的对话历史/checkpoint 或用户提供的源文件恢复完整原文，"
    "按原意重建完整内容；\n"
    "  3. 拿到完整内容后再执行 {tool}；不要盲目重用截断副本。\n"
    "  4. 若该串确为有意内容（合法引用/测试夹具）：需用户显式调用 "
    "confirm_truncation_write(file_path, 该内容) 写入审计记录"
    "（$JARVIS_HOME/memory/truncation_confirmations.jsonl，30 分钟有效）后方可放行；"
    "模型自行生成/追加的任何字符都不会命中该确认。"
)


def _is_truncated_placeholder(value: str) -> str | None:
    """若 value 匹配已知截断占位形态，返回命中的 marker；否则 None。

    抗挪位/抗追加：不要求 marker 严格 endswith —— 任一出现位置
    前缀 ≤ _PRE_MARKER_MAX_LEN 且 尾部 ≤ _TRAILING_TOLERANCE 即判定为
    疑似截断形态。
    """
    if not isinstance(value, str) or not value:
        return None
    for marker in _TRUNCATION_MARKERS:
        i = value.find(marker)
        while 0 <= i <= _PRE_MARKER_MAX_LEN:
            if len(value) - i - len(marker) <= _TRAILING_TOLERANCE:
                return marker
            i = value.find(marker, i + 1)
    return None


def _resolve_jarvis_home(jarvis_home: str | os.PathLike | None) -> Path:
    """审计记录根目录：显参 > env JARVIS_HOME > ~/.jarvis（检查时解析）。"""
    if jarvis_home is not None:
        return Path(jarvis_home).expanduser()
    env = os.environ.get("JARVIS_HOME", "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / ".jarvis"


def confirm_truncation_write(
    file_path: str,
    content: str,
    jarvis_home: str | os.PathLike | None = None,
    now: float | None = None,
) -> dict:
    """用户显式确认「该内容确为有意内容」并写一条审计记录（actor=user）。

    追加 JSONL 到 ``$JARVIS_HOME/memory/truncation_confirmations.jsonl``：
    字段 ts / actor / file_path / file_path_abspath / content_sha256 / content_len。
    TTL 窗口内，护栏仅放行 (路径匹配 + 内容 SHA256 精确匹配) 的疑似占位写入。
    本 API 无模型工具面：模型自行生成/追加的字符永远不会产生命中记录。
    """
    ts = time.time() if now is None else float(now)
    record = {
        "ts": ts,
        "actor": "user",
        "file_path": file_path,
        "file_path_abspath": os.path.abspath(file_path),
        "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "content_len": len(content),
    }
    audit_path = _resolve_jarvis_home(jarvis_home).joinpath(*_CONFIRMATIONS_SUBPATH)
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    with open(audit_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


class TruncationGuardMiddleware(GuardMiddleware):
    """最终工具执行边界：拒绝 write_file / edit_file 的截断占位符重提交。

    覆盖主/子代理、sync/async 路径。Yolo / Proxy 审批层不绕过本守卫
    （本守卫在 middleware 链中独立运行，不依赖 permission_state）。

    疑似占位内容若命中用户显式确认审计记录（confirm_truncation_write，
    路径 + 内容 SHA256 精确匹配且未过 TTL）则放行——合法含 marker 文件
    经独立可审计的确认流程可写入；拒绝发生在 backend 写入之前。
    """

    def __init__(self, jarvis_home: str | os.PathLike | None = None) -> None:
        # None = 检查时解析 env JARVIS_HOME / ~/.jarvis（无参构造兼容既有接线）
        self.jarvis_home = jarvis_home

    def block(self, view: ToolCallView) -> str | None:
        tool = view.name
        if tool in _WRITE_TOOLS:
            return self._check_write(view)
        if tool in _EDIT_TOOLS:
            return self._check_edit(view)
        return None

    # ------------------------------------------------------------------

    def _check_write(self, view: ToolCallView) -> str | None:
        content = view.args.get("content", "")
        if not isinstance(content, str):
            return None
        marker = _is_truncated_placeholder(content)
        if marker is None:
            return None
        if self._confirmation_hit(view.args.get("file_path", ""), content):
            return None
        return _ERROR_TEMPLATE.format(
            tool=view.name,
            field="content",
            marker=marker,
            limit=_PRE_MARKER_MAX_LEN,
            tail=_TRAILING_TOLERANCE,
        )

    def _check_edit(self, view: ToolCallView) -> str | None:
        for field in ("old_string", "new_string"):
            val = view.args.get(field, "")
            if not isinstance(val, str):
                continue
            marker = _is_truncated_placeholder(val)
            if marker is None:
                continue
            if self._confirmation_hit(view.args.get("file_path", ""), val):
                continue
            return _ERROR_TEMPLATE.format(
                tool=view.name,
                field=field,
                marker=marker,
                limit=_PRE_MARKER_MAX_LEN,
                tail=_TRAILING_TOLERANCE,
            )
        return None

    def _confirmation_hit(self, file_path: str, value: str) -> bool:
        """查审计记录：路径匹配（原串或 abspath）+ 内容 SHA256 精确 + TTL 未过期。"""
        if not isinstance(file_path, str) or not file_path:
            return False
        audit_path = _resolve_jarvis_home(self.jarvis_home).joinpath(*_CONFIRMATIONS_SUBPATH)
        try:
            lines = audit_path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            return False
        sha = hashlib.sha256(value.encode("utf-8")).hexdigest()
        req_abs = os.path.abspath(file_path)
        now = time.time()
        for line in lines:
            rec = _parse_confirmation_record(line)
            if rec is None:
                continue
            if rec.get("content_sha256") != sha:
                continue
            if not _confirmation_ts_fresh(rec.get("ts"), now):
                continue
            if rec.get("file_path") == file_path or rec.get("file_path_abspath") == req_abs:
                return True
        return False


def _parse_confirmation_record(line: str):
    """解析一行审计记录；仅接受 actor==user 的 JSON 对象，其余返回 None。"""
    line = line.strip()
    if not line:
        return None
    try:
        rec = json.loads(line)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(rec, dict) or rec.get("actor") != "user":
        return None
    return rec


def _confirmation_ts_fresh(ts, now: float) -> bool:
    """ts 必须是可信数值且在 TTL + 未来松弛窗口内。"""
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return False
    if ts > now + _CONFIRM_FUTURE_SLACK_SECONDS:
        return False
    return now - ts <= _CONFIRM_TTL_SECONDS


__all__ = ["TruncationGuardMiddleware", "_is_truncated_placeholder", "confirm_truncation_write"]