"""release 索引纯函数模块（工单 #210）。

从 release notes 目录（如 docs/releases/）构建「语义化版本降序」索引。

规则（工单 #210 权威规格）：
- releases_dir 不存在或不是目录 → 返回 []；
- 仅保留常规 .md 文件（is_file()），非 .md 文件 / 同名目录忽略；
- 每项 {"version": 文件名去 .md（Path.stem）, "summary": str}；
- summary：文件按 UTF-8 + errors="replace" 读取（坏字节不得崩溃）；
  H1 判定 = strip 后以单个 # 开头且其后不紧跟第二个 #（正则 ^#(?!#)，
  ## 及更深不是 H1）；summary = 首个 H1 之后文本去首尾空白（空文本 H1
  → ""，不做回退）；无 H1 → 首个非空行；空文件 / 全空白 → ""；
- 排序 = 语义化版本降序：版本键去掉可选前导 v/V 后按 . 分段、数字段
  转 int、非数字段记 0（(0,1,10) > (0,1,9) 数值比较而非字符串序）；
  不可解析文件名（去前缀后无版本段）沉底；同键按版本字符串升序
  （码点序，确定性兜底）。

模块无全局状态；磁盘访问仅限 build_release_index 对给定目录的只读
扫描（同一输入目录两次调用结果一致）。
"""

from __future__ import annotations

import os
import re
from functools import cmp_to_key
from pathlib import Path

# H1：单个 # 开头，其后不紧跟第二个 #（## 及更深不是 H1）。
_H1_RE = re.compile(r"^#(?!#)")


def _parse_version_key(version: str) -> tuple[int, ...] | None:
    """语义化版本键：去可选前导 v/V，按 . 分段；数字段 int、非数字段 0。

    返回 None = 不可解析（去前缀后无版本段），排序时沉底。
    """
    body = version[1:] if version[:1] in ("v", "V") else version
    if not body:
        return None
    return tuple(int(seg) if seg.isdigit() else 0 for seg in body.split("."))


def _extract_summary(text: str) -> str:
    """从 release notes 文本提取 summary。

    首个 H1 命中即定值（空文本 H1 → ""，不回退）；无 H1 → 首个非空行；
    空文本 → ""。
    """
    h1: str | None = None
    first_nonempty = ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if h1 is None and _H1_RE.match(stripped):
            h1 = stripped[1:].strip()
            break
        if not first_nonempty:
            first_nonempty = stripped
    return h1 if h1 is not None else first_nonempty


def _cmp_entry(a: dict, b: dict) -> int:
    """排序比较器：可解析的按版本键降序；不可解析沉底；同键字符串升序。"""
    ka = _parse_version_key(a["version"])
    kb = _parse_version_key(b["version"])
    if (ka is None) != (kb is None):
        return 1 if ka is None else -1
    if ka is not None and ka != kb:
        return -1 if ka > kb else 1
    if a["version"] != b["version"]:
        return -1 if a["version"] < b["version"] else 1
    return 0


def build_release_index(releases_dir: str | os.PathLike) -> list[dict[str, str]]:
    """构建 release notes 目录的语义化版本降序索引。

    releases_dir 不存在或不是目录 → []；目录内 glob *.md 常规文件，
    每项 {"version": Path.stem, "summary": 提取摘要}，排序规则见模块
    docstring。对给定目录做只读扫描，无其他副作用。
    """
    d = Path(releases_dir)
    if not d.is_dir():
        return []
    entries: list[dict[str, str]] = []
    for path in d.glob("*.md"):
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        entries.append({"version": path.stem, "summary": _extract_summary(text)})
    entries.sort(key=cmp_to_key(_cmp_entry))
    return entries
