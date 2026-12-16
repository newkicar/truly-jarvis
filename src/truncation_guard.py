"""文件执行边界截断占位符护栏（#193）。

deepagents SummarizationMiddleware 压缩旧工具调用时把长参数截为
``value[:20] + truncation_text``（默认 ``" ...(argument truncated)"`` /
``" ...(truncated)"``）。模型可能在后续轮次把这段截断副本当"原文"重发
给 write_file / edit_file，导致已有长文件被 43 字节占位符静默覆盖。

本守卫在最终工具执行边界拦截已知截断形态的重提交，返回 error ToolMessage
并附可行动恢复指引。
"""

from __future__ import annotations

from src.guard import GuardMiddleware
from src.tool_call import ToolCallView

# deepagents 截断 marker（与上游 SummarizationMiddleware._truncate_tool_call 对齐）
_TRUNCATION_MARKERS: frozenset[str] = frozenset({
    "...(argument truncated)",
    "...(truncated)",
})
# 截断前保留的原文最大长度（上游 value[:20]），允许少量容差
_PRE_MARKER_MAX_LEN: int = 24

_WRITE_TOOLS: frozenset[str] = frozenset({"write_file", "write"})
_EDIT_TOOLS: frozenset[str] = frozenset({"edit_file", "edit"})

_ERROR_TEMPLATE = (
    "[truncation-guard] 拒绝写入：{tool} 参数 {field} 检测到 deepagents 压缩占位符"
    "（以「{marker}」结尾且原文段 ≤ {limit} 字符）。"
    "这不是完整内容，直接写入会覆盖/损坏目标文件。\n"
    "恢复指引：\n"
    "  1. 用 read_file 读取当前磁盘上的目标文件，确认现状；\n"
    "  2. 从对话历史中定位完整原文（压缩前的 checkpoint），或从用户提供的源文件重新获取；\n"
    "  3. 拿到完整内容后再执行 write_file / edit_file。\n"
    "不要盲目重用截断副本作为写入内容。\n"
    "  4. 若该串确为有意内容（合法引用/测试夹具）：本守卫只拒绝已知占位形态"
    "（marker 末尾锚定 + 前缀 ≤ 24 字符），在内容尾部追加任意字符或重建全文后重提即可确认。"
)


def _is_truncated_placeholder(value: str) -> str | None:
    """若 value 匹配已知截断占位形态，返回命中的 marker；否则 None。"""
    if not isinstance(value, str) or not value:
        return None
    for marker in _TRUNCATION_MARKERS:
        if value.endswith(marker):
            pre = value[: -len(marker)]
            if len(pre) <= _PRE_MARKER_MAX_LEN:
                return marker
    return None


class TruncationGuardMiddleware(GuardMiddleware):
    """最终工具执行边界：拒绝 write_file / edit_file 的截断占位符重提交。

    覆盖主/子代理、sync/async 路径。Yolo / Proxy 审批层不绕过本守卫
    （本守卫在 middleware 链中独立运行，不依赖 permission_state）。
    """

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
        return _ERROR_TEMPLATE.format(
            tool=view.name,
            field="content",
            marker=marker,
            limit=_PRE_MARKER_MAX_LEN,
        )

    def _check_edit(self, view: ToolCallView) -> str | None:
        for field in ("old_string", "new_string"):
            val = view.args.get(field, "")
            if not isinstance(val, str):
                continue
            marker = _is_truncated_placeholder(val)
            if marker is not None:
                return _ERROR_TEMPLATE.format(
                    tool=view.name,
                    field=field,
                    marker=marker,
                    limit=_PRE_MARKER_MAX_LEN,
                )
        return None


__all__ = ["TruncationGuardMiddleware", "_is_truncated_placeholder"]