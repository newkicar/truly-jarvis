"""#355 文件工具容差层：edit_file 容错匹配 + grep 正则（主代理级，包装而非 fork）。

设计（issue #355「wrap, never fork」）：
- 本模块不复制 deepagents FilesystemMiddleware 工具实现，而是提供**同名替换**：
  langchain ToolNode 的 `_tools_by_name` 是按名 dict、后注册者胜，且模型可见工具
  清单取自该 dict 的 values → `create_deep_agent(tools=...)` 传入同名工具即在
  模型清单与分发两处同时替换 FilesystemMiddleware 版本。工具名保持不变 =
  按名键控的守卫链（HITL interrupt_on / PermissionDenyMiddleware /
  PlanModeMiddleware / VaultWriteGuardMiddleware / DoomLoop 签名）全部照常生效。
- edit_file：上游精确匹配优先（含 CRLF→LF 归一，语义对齐 FilesystemBackend.edit）；
  失败后走行窗口容差匹配（NORMALIZATION_MAP 字符映射 + 行尾空白 + 前导缩进等价）；
  0 命中 → top-3 候选行（行号 + 相似度 + read_file 指引）；多命中 → 逐处行号 +
  上下文行、绝不自动选择；成功 → 改动行号范围 + diff 摘要。
- grep：Python `re` 正则（`literal=true` 切换纯文本）；非法正则 → 明确报错而非
  静默无匹配；结果 = `文件路径:行号:匹配行`；截断附总命中数；无匹配回显 pattern。
  文件发现走 `backend.glob` + 逐文件 `backend.read` → CompositeBackend 虚拟路由
  （/vault/ /memories/ /workspace/ …）解析保持不变。
- read_file：上游 0.7.6 已满足 offset/limit 分页 + 行号 + 续读指针
  （`_remaining_lines_notice` 输出 `[Read N lines (lines X-Y of T total).
  M lines remaining from offset Z.]`）→ 按 issue「不满足才包装」原则**不包装**；
  契约钉死测试见 tests/test_file_tools.py::test_read_file_pagination_*。
- 路径策略：复用 src/path_policy.validate_path（盘符路径放行、`..`/`~` traversal
  仍拦截，与上游 middleware 工具同款校验），不新增任何权限面；file_guard /
  vault_guard / plan_mode 均按工具名拦截，天然覆盖本模块工具。
"""

from __future__ import annotations

import difflib
import re
import time
from typing import TYPE_CHECKING

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from src.path_policy import validate_path

if TYPE_CHECKING:
    from deepagents.backends.protocol import BackendProtocol

# ---------------------------------------------------------------------------
# 归一化映射（数据驱动 dict；#355 AC 四类：弯引号→直引号 / 全角横线与空格 /
# 行尾空白 / Tab-空格缩进等价。前两类是字符映射，后两类是 normalize_line 的
# 行级规则——strip 尾空白 + strip 前导缩进）。
# ---------------------------------------------------------------------------

NORMALIZATION_MAP: dict[str, str] = {
    # 弯引号 / 单引号变体 → 直引号
    "\u2018": "'",
    "\u2019": "'",
    "\u201A": "'",
    "\u201B": "'",
    "\u201C": '"',
    "\u201D": '"',
    "\u201E": '"',
    "\u201F": '"',
    # 横线变体（en/em/hyphen/unicode 减号）→ ASCII 连字符
    "\u2013": "-",
    "\u2014": "-",
    "\u2015": "-",
    "\u2212": "-",
    # 全角空格 / 不换行空格 → ASCII 空格
    "\u3000": " ",
    "\u00A0": " ",
    # 零宽字符 → 移除
    "\u200B": "",
    "\u200C": "",
    "\u200D": "",
    "\uFEFF": "",
}
# 全角 ASCII 变体（U+FF01..U+FF5E，如 （），：；）→ 半角；数据驱动区段展开
NORMALIZATION_MAP.update({chr(c): chr(c - 0xFEE0) for c in range(0xFF01, 0xFF5F)})


def normalize_line(raw: str) -> str:
    """行级归一化：字符映射 → 去行尾空白 → 去前导缩进（Tab/空格等价）。

    行窗口匹配以归一化后的行为比较单位，命中区域映射回原文的行跨度，
    因此字符映射允许改变长度（如零宽移除），不影响位置还原。
    """
    mapped = "".join(NORMALIZATION_MAP.get(ch, ch) for ch in raw)
    return mapped.strip()


def _normalize_newlines(text: str) -> str:
    """CRLF/CR → LF（对齐 FilesystemBackend.edit：backend 文本读已做 universal newlines）。"""
    return text.replace("\r\n", "\n").replace("\r", "\n")


# ---------------------------------------------------------------------------
# 匹配内核（精确 + 归一化行窗口）
# ---------------------------------------------------------------------------


def _line_spans(content: str) -> list[tuple[int, int, str]]:
    """每行 `(起始偏移, 结束偏移, 原文)`；结束偏移不含换行符。"""
    spans: list[tuple[int, int, str]] = []
    pos = 0
    for raw in content.split("\n"):
        spans.append((pos, pos + len(raw), raw))
        pos += len(raw) + 1
    return spans


def _line_number_at(content: str, offset: int) -> int:
    """字符偏移 → 1-based 行号。"""
    return content.count("\n", 0, offset) + 1


def _find_exact(content: str, old: str) -> list[tuple[int, int]]:
    """全部不重叠精确命中 span（左到右，对齐 str.replace 语义）。"""
    spans: list[tuple[int, int]] = []
    step = max(len(old), 1)
    start = content.find(old)
    while start != -1:
        spans.append((start, start + len(old)))
        start = content.find(old, start + step)
    return spans


def _normalized_old_lines(old: str) -> list[str]:
    """old_string 的归一化行序列（去首尾空行——尾部换行伪影不算意图）。"""
    lines = [normalize_line(line) for line in _normalize_newlines(old).split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return lines


def _find_normalized(content: str, old: str) -> list[tuple[int, int]]:
    """行窗口归一化匹配：命中 span = 窗口首行起至末行止的原文跨度（含行间换行）。"""
    old_lines = _normalized_old_lines(old)
    if not old_lines:
        return []
    spans = _line_spans(content)
    norm_lines = [normalize_line(raw) for _, _, raw in spans]
    width = len(old_lines)
    hits: list[tuple[int, int]] = []
    for i in range(len(norm_lines) - width + 1):
        if norm_lines[i : i + width] == old_lines:
            hits.append((spans[i][0], spans[i + width - 1][1]))
    return hits


def _refine_single_line_hit(content: str, start: int, end: int, old: str) -> tuple[int, int]:
    """单行命中收窄：old_string 首行不带前导空白 → 替换区域缩进到行内容（保留原缩进）。

    对齐上游精确子串替换的粒度：模型 old_string 未含缩进时意图是只改行内容，
    文件原缩进应保留（防「改一行丢缩进 → Python IndentationError」）；old_string
    自带缩进（含全角空格映射后）则整行替换，new_string 全权控制新缩进。
    行窗口匹配要求整行归一化相等，故行尾内容（注释等）必在 old_string 语义内，
    收窄仅裁前导空白、不裁行尾。
    """
    raw = content[start:end]
    if "\n" in raw:
        return start, end
    first_old = old.split("\n", 1)[0]
    mapped = "".join(NORMALIZATION_MAP.get(ch, ch) for ch in first_old)
    if mapped[:1].isspace():
        return start, end
    stripped = raw.lstrip()
    if not stripped:
        return start, end
    return start + (len(raw) - len(stripped)), end


def _top_candidates(content: str, old: str, *, limit: int = 3) -> list[tuple[int, float, str]]:
    """0 命中兜底：按与 old_string 任一归一化行的相似度排序文件行（行号、分数、原文）。"""
    old_lines = _normalized_old_lines(old)
    if not old_lines:
        return []
    old_chars = {ch for line in old_lines for ch in line}
    scored: list[tuple[int, float, str]] = []
    for idx, (_, _, raw) in enumerate(_line_spans(content), start=1):
        norm = normalize_line(raw)
        if not norm or not (old_chars & set(norm)):
            continue
        score = max(difflib.SequenceMatcher(None, cand, norm).ratio() for cand in old_lines)
        if score > 0.0:
            scored.append((idx, score, raw))
    scored.sort(key=lambda item: (-item[1], item[0]))
    return scored[:limit]


def _apply_spans(content: str, spans: list[tuple[int, int]], new: str) -> str:
    """按序将各 span 原文替换为 new_string（逐字插入；replace_all 多点替换共用）。"""
    parts: list[str] = []
    prev = 0
    for start, end in sorted(spans):
        parts.append(content[prev:start])
        parts.append(new)
        prev = end
    parts.append(content[prev:])
    return "".join(parts)


# ---------------------------------------------------------------------------
# 文本读取（backend 文本模式 = universal newlines，CRLF→LF；写回 newline=""）
# ---------------------------------------------------------------------------

_FULL_READ_LIMIT = 10_000_000  # 行数上限：远超任何真实文件（backend 另有单文件体积上限）


def _read_text(backend: BackendProtocol, file_path: str) -> tuple[str | None, str | None]:
    """整读文本文件，返回 `(content, error)`。

    - 空 / 全空白文件：backend 返回占位提示且不附分页字段——以分页元数据缺席
      识别并归一为 `""`（避免把占位提示当文件内容参与匹配/搜索）。
    - 二进制 / 非 UTF-8：backend read 报错 → 透传 error（grep 侧按 ripgrep
      二进制惯例跳过该文件）。
    """
    result = backend.read(file_path, offset=0, limit=_FULL_READ_LIMIT)
    if result.error is not None:
        return None, result.error
    file_data = result.file_data
    if file_data is None or file_data.get("encoding") != "utf-8":
        return None, f"Error: '{file_path}' is not a UTF-8 text file; binary files cannot be edited."
    if result.total_lines is None and result.start_line is None:
        return "", None
    return file_data.get("content", ""), None


# ---------------------------------------------------------------------------
# edit_file：精确优先 → 归一化容差 → 候选/多命中反馈 → diff 摘要
# ---------------------------------------------------------------------------


def _diff_block(old_frag: str, new: str, *, limit: int = 16) -> str:
    """替换区域 before/after 的 unified diff（截断保护）。"""
    diff = list(
        difflib.unified_diff(old_frag.splitlines(), new.splitlines(), "before", "after", lineterm="", n=1)
    )
    if not diff:
        return ""
    if len(diff) > limit:
        return "\n".join(diff[:limit]) + f"\n... (diff truncated, {len(diff) - limit} line(s) omitted)"
    return "\n".join(diff)


def _format_multi_hit(vpath: str, content: str, spans: list[tuple[int, int]], mode: str) -> str:
    """多命中报告：逐处行号 + 首行上下文；绝不自动选择、不改文件。"""
    lines = [
        f"Error: old_string matches {len(spans)} location(s) in '{vpath}' "
        f"({mode} matching); file NOT modified."
    ]
    for i, (start, end) in enumerate(spans[:10], start=1):
        fragment = content[start:end]
        first_line = fragment.split("\n")[0]
        n_lines = fragment.count("\n")
        extra = f" (+{n_lines} more line(s))" if n_lines else ""
        lines.append(f"  hit {i}: line {_line_number_at(content, start)}: {first_line[:100]}{extra}")
    if len(spans) > 10:
        lines.append(f"  ... and {len(spans) - 10} more location(s)")
    lines.append(
        "Make old_string unique by adding surrounding context lines, "
        "or set replace_all=true to replace every occurrence."
    )
    return "\n".join(lines)


def _format_zero_hit(vpath: str, content: str, old_string: str) -> str:
    """0 命中报告：top-3 候选行（行号 + 相似度）+ read_file 先行指引；不改文件。"""
    lines = [
        f"Error: old_string not found in '{vpath}' (exact and normalized matching both failed); "
        "file NOT modified."
    ]
    candidates = _top_candidates(content, old_string)
    if candidates:
        lines.append("Closest lines (line no. | similarity | content):")
        for line_no, score, raw in candidates:
            lines.append(f"  {line_no}: {score:.2f} | {raw.strip()[:100]}")
    lines.append("Use read_file to inspect the file and copy the exact text, then retry with more unique context.")
    return "\n".join(lines)


def _commit_edit(
    backend: BackendProtocol,
    vpath: str,
    content: str,
    spans: list[tuple[int, int]],
    new: str,
    mode: str,
) -> str:
    """写入替换结果并返回 diff 摘要（哪些行改了）；写入失败透传 backend 错误。"""
    new_content = _apply_spans(content, spans, new)
    if new_content == content:
        return (
            f"No change: new_string is identical to the matched text in '{vpath}' "
            f"({len(spans)} location(s)); file left untouched."
        )
    result = backend.write(vpath, new_content)
    if result.error is not None:
        return result.error
    start, end = spans[0]
    first_line = _line_number_at(content, start)
    last_line = _line_number_at(content, max(end - 1, start))
    line_range = f"{first_line}" if first_line == last_line else f"{first_line}-{last_line}"
    extra = f" (+{len(spans) - 1} more location(s))" if len(spans) > 1 else ""
    mode_label = "exact" if mode == "exact" else "normalized (tolerant)"
    return (
        f"Successfully edited '{vpath}': {len(spans)} replacement(s) via {mode_label} matching.\n"
        f"Changed line(s): {line_range}{extra}.\n"
        f"{_diff_block(content[start:end], new)}"
    )


def _do_edit_normalized(
    backend: BackendProtocol,
    vpath: str,
    content: str,
    old: str,
    new: str,
    replace_all: bool,
) -> str:
    """精确 0 命中后的容差路径：0 → 候选；1 或 replace_all → 替换；多命中 → 逐处报告。"""
    hits = _find_normalized(content, old)
    if not hits:
        return _format_zero_hit(vpath, content, old)
    if len(hits) == 1 or replace_all:
        hits = [_refine_single_line_hit(content, s, e, old) for s, e in hits]
        return _commit_edit(backend, vpath, content, hits, new, "normalized")
    return _format_multi_hit(vpath, content, hits, "normalized")


def _do_edit(
    backend: BackendProtocol,
    vpath: str,
    content: str,
    old: str,
    new: str,
    replace_all: bool,
) -> str:
    """edit_file 主流程（old/new 已做 newline 归一、old 非空已校验）。"""
    exact = _find_exact(content, old)
    if exact:
        if len(exact) == 1 or replace_all:
            return _commit_edit(backend, vpath, content, exact, new, "exact")
        return _format_multi_hit(vpath, content, exact, "exact")
    return _do_edit_normalized(backend, vpath, content, old, new, replace_all)


# ---------------------------------------------------------------------------
# grep：Python re 正则 + literal 开关 + 显式报错 + 截断总数 + 无匹配回显
# ---------------------------------------------------------------------------

_GREP_MAX_COUNT_DEFAULT = 500
_GREP_LINE_DISPLAY_LIMIT = 300
_GREP_MAX_FILE_BYTES = 10 * 1024 * 1024  # 对齐 FilesystemBackend.max_file_size_mb 缺省
_GREP_SCAN_BUDGET_SECONDS = 60.0  # 墙钟预算（对齐上游 grep 超时语义；超时返回部分结果）


_GREP_INVALID_REGEX = (
    "Error: invalid regex pattern {pattern!r}: {exc}. "
    "Fix the pattern, or set literal=true to search for it as plain text."
)


def _compile_grep_pattern(pattern: str, literal: bool) -> tuple[re.Pattern[str] | None, str]:
    """返回 `(regex, mode_label)`；regex 为 None 时第二项是明确错误文案——绝不静默当无匹配。"""
    if literal:
        return re.compile(re.escape(pattern)), "literal"
    try:
        return re.compile(pattern), "regex"
    except re.error as exc:
        return None, _GREP_INVALID_REGEX.format(pattern=pattern, exc=exc)


def _grep_scan_file(
    backend: BackendProtocol,
    fpath: str,
    regex: re.Pattern[str],
    matches: list[str],
    cap: int,
) -> tuple[int, int]:
    """单文件扫描：返回 `(命中行数, 是否计入已扫描)`；二进制/不可读/空文件计入跳过。"""
    content, err = _read_text(backend, fpath)
    if err is not None or not content:
        return 0, 0  # ripgrep 二进制惯例：不可解码/空文件静默跳过
    hits = 0
    for line_no, line in enumerate(content.split("\n"), start=1):
        if regex.search(line):
            hits += 1
            if len(matches) < cap:
                shown = line if len(line) <= _GREP_LINE_DISPLAY_LIMIT else line[:_GREP_LINE_DISPLAY_LIMIT] + "…"
                matches.append(f"{fpath}:{line_no}: {shown}")
    return hits, 1


def _format_grep_output(
    pattern: str,
    mode_label: str,
    scope: str,
    matches: list[str],
    total: int,
    scanned: int,
    skipped: int,
    *,
    glob_truncated: bool,
    timed_out: bool,
) -> str:
    """grep 结果渲染：无匹配回显 pattern；截断附总命中数；跳过/超时附注。"""
    if total == 0:
        note = f" (scanned {scanned} file(s), skipped {skipped})" if scanned or skipped else ""
        return f"No matches for pattern {pattern!r} ({mode_label}) under {scope}{note}."
    lines = list(matches)
    if total > len(matches):
        lines.append(
            f"[truncated: showing {len(matches)} of {total} total matches; "
            "narrow with glob/path or raise max_count]"
        )
    if glob_truncated:
        lines.append("[warning: file list incomplete (glob budget exceeded); results are partial]")
    if timed_out:
        lines.append(f"[warning: scan budget ({_GREP_SCAN_BUDGET_SECONDS:g}s) exceeded; results are partial]")
    if skipped:
        lines.append(f"[skipped {skipped} unreadable/binary/oversized file(s); scanned {scanned}]")
    return "\n".join(lines)


def _do_grep(
    backend: BackendProtocol,
    pattern: str,
    path: str | None,
    glob: str | None,
    max_count: int | None,
    literal: bool,
) -> str:
    """grep 主流程：glob 发现文件（保留 CompositeBackend 路由）→ 逐文件 re 扫描。"""
    if not pattern:
        return "Error: pattern must not be empty."
    regex, label_or_error = _compile_grep_pattern(pattern, literal)
    if regex is None:
        return label_or_error
    mode_label = label_or_error
    try:
        vpath = validate_path(path) if path else None
    except ValueError as exc:
        return f"Error: {exc}"
    glob_result = backend.glob(glob or "**/*", vpath)
    if glob_result.error is not None:
        return f"Error: {glob_result.error}"
    cap = max_count if max_count is not None and max_count > 0 else _GREP_MAX_COUNT_DEFAULT
    matches: list[str] = []
    total = 0
    scanned = 0
    skipped = 0
    deadline = time.monotonic() + _GREP_SCAN_BUDGET_SECONDS
    timed_out = False
    for info in glob_result.matches or []:
        if time.monotonic() > deadline:
            timed_out = True
            break
        fpath = info.get("path", "")
        size = info.get("size")
        if size is not None and size > _GREP_MAX_FILE_BYTES:
            skipped += 1
            continue
        hits, was_scanned = _grep_scan_file(backend, fpath, regex, matches, cap)
        total += hits
        scanned += was_scanned
        if not was_scanned:
            skipped += 1
    scope = path or vpath or "all routes"
    return _format_grep_output(
        pattern,
        mode_label,
        scope,
        matches,
        total,
        scanned,
        skipped,
        glob_truncated=bool(glob_result.truncated),
        timed_out=timed_out,
    )


# ---------------------------------------------------------------------------
# 工具 schema 与装配
# ---------------------------------------------------------------------------


class EditFileInput(BaseModel):
    """edit_file 参数 schema（字段名与上游 FilesystemMiddleware 保持一致）。"""

    file_path: str = Field(description="文件路径：绝对路径 / 项目根相对路径 / 虚拟前缀（/workspace/、/vault/ 等）。")
    old_string: str = Field(description="被替换文本；须在文件中唯一匹配（先精确、失败后容差归一化）。")
    new_string: str = Field(description="替换文本（逐字插入，不再加工）。")
    replace_all: bool = Field(default=False, description="替换全部命中（缺省 False：仅唯一命中时替换）。")


class GrepInput(BaseModel):
    """grep 参数 schema（上游兼容 + #355 `literal` 开关）。"""

    pattern: str = Field(description="正则（Python re 语法）；literal=true 时按纯文本匹配。")
    path: str | None = Field(default=None, description="搜索根目录 / 虚拟路由（缺省：全部路由）。")
    glob: str | None = Field(default=None, description='文件过滤 glob，如 "*.py"、"**/*.ts"（缺省：全部文件）。')
    max_count: int | None = Field(
        default=None, description=f"最多展示命中数（缺省 {_GREP_MAX_COUNT_DEFAULT}；总命中数始终报告）。"
    )
    literal: bool = Field(default=False, description="true：pattern 按纯文本匹配（禁用正则）。")


EDIT_FILE_DESCRIPTION = (
    "对文件做字符串替换：old_string 唯一匹配——先精确匹配，失败后容差匹配"
    "（弯/直引号、全角横线与空格、行尾空白、Tab/空格缩进等价）。"
    "0 命中返回最相近候选行（行号+相似度），多命中逐处给行号与上下文——均不自动选择；"
    "成功返回改动行号范围与 diff 摘要；replace_all=true 替换全部命中。"
)

GREP_DESCRIPTION = (
    "按正则搜索文件内容（Python re 语法），结果为 文件路径:行号:匹配行。"
    "literal=true 时按纯文本匹配；非法正则返回明确错误而非静默无匹配。"
    "无匹配回显 pattern；截断时附总命中数（可用 glob/path/max_count 收窄）。"
)

_TOOL_MARKER = {"jarvis_file_tools": "355"}


def build_file_tools(backend: BackendProtocol) -> list[StructuredTool]:
    """构造 #355 替换文件工具（edit_file/grep），绑定给定 backend（CompositeBackend 路由不变）。

    在 `build_agent` 装配点调用，经 `create_deep_agent(tools=[*main_tools, *file_tools])`
    注入：ToolNode 按名后注册者胜 → 同名替换 FilesystemMiddleware 版本（模型清单与
    分发同时生效）。仅主代理注入；子代理维持上游工具面（issue 范围 = 主代理）。
    """

    def edit_file_impl(
        file_path: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> str:
        try:
            vpath = validate_path(file_path)
        except ValueError as exc:
            return f"Error: {exc}"
        content, err = _read_text(backend, vpath)
        if err is not None:
            return err
        old = _normalize_newlines(old_string)
        if not old.strip():
            return "Error: old_string must not be empty or whitespace-only."
        return _do_edit(backend, vpath, content, old, _normalize_newlines(new_string), replace_all)

    def grep_impl(
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        max_count: int | None = None,
        literal: bool = False,
    ) -> str:
        return _do_grep(backend, pattern, path, glob, max_count, literal)

    return [
        StructuredTool(
            name="edit_file",
            description=EDIT_FILE_DESCRIPTION,
            func=edit_file_impl,
            args_schema=EditFileInput,
            metadata=dict(_TOOL_MARKER),
        ),
        StructuredTool(
            name="grep",
            description=GREP_DESCRIPTION,
            func=grep_impl,
            args_schema=GrepInput,
            metadata=dict(_TOOL_MARKER),
        ),
    ]


__all__ = ["NORMALIZATION_MAP", "build_file_tools", "normalize_line"]
