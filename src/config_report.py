"""启动 ConfigError 简明诊断（#227）。

可预期 ConfigError（项目 jarvis.json JSON 解析失败 / 顶层非对象）在启动入口：
- 默认：stderr 打印简明、可操作诊断块（文件 / 位置 / 原因 / 解决指引 / 提示），无裸 traceback；
- argv 含 --debug 或 JARVIS_DEBUG=1/true/yes（大小写不敏感）时：额外打印全量 traceback（含 cause 链）；
- 只输出 path/line/col/msg/类型名等结构化字段，绝不回显 JSONDecodeError.doc 或文件内容片段（敏感值保护）；
- 除打印外无 I/O 副作用；不覆盖/删除损坏文件，不静默回退默认配置。
"""
from __future__ import annotations

import os
import re
import sys
import traceback

from src.config import ConfigError

# JARVIS_DEBUG 生效值（大小写不敏感）
_DEBUG_ENV_VALUES = ("1", "true", "yes")
# not-dict ConfigError 消息固定措辞（src/config.py）中的顶层类型名提取
_TOP_TYPE_RE = re.compile(r"当前 ([A-Za-z_]\w*)：")


def startup_debug_enabled(argv: list[str] | None = None, environ: dict[str, str] | None = None) -> bool:
    """是否输出全量 traceback：argv 含 --debug，或 JARVIS_DEBUG ∈ {1,true,yes}（大小写不敏感）。"""
    if argv is not None and "--debug" in argv:
        return True
    env = os.environ if environ is None else environ
    return str(env.get("JARVIS_DEBUG", "")).strip().lower() in _DEBUG_ENV_VALUES


def _position_text(exc: ConfigError) -> str:
    """位置行：json-parse → 第 N 行第 M 列；not-dict → 顶层类型：X；其他 → 未知。"""
    if exc.kind == "json-parse" and exc.line is not None and exc.column is not None:
        return f"第 {exc.line} 行第 {exc.column} 列"
    if exc.kind == "not-dict":
        m = _TOP_TYPE_RE.search(str(exc))
        return f"顶层类型：{m.group(1) if m else '未知'}"
    return "未知"


def report_config_error(
    exc: ConfigError,
    argv: list[str] | None = None,
    environ: dict[str, str] | None = None,
) -> int:
    """stderr 打印简明诊断块；debug 开启（--debug / JARVIS_DEBUG）时追加全量 traceback。

    返回进程退出码 1（失败退出码语义由调用方返回，本函数自身不 sys.exit）。
    """
    debug = startup_debug_enabled(argv, environ)
    file_text = str(exc.file) if exc.file is not None else "未知"
    for line in (
        "[配置] jarvis.json 损坏，启动中止",
        f"文件：{file_text}",
        f"位置：{_position_text(exc)}",
        f"原因：{exc}",
        "解决：修正上述文件 JSON 语法，或删除该文件回落全局 ~/.jarvis/jarvis.json + 内置默认；"
        "Jarvis 不会自动删除/覆盖损坏文件",
        "提示：完整 traceback 请加 --debug 或设 JARVIS_DEBUG=1",
    ):
        print(line, file=sys.stderr)
    if debug:
        traceback.print_exception(exc, file=sys.stderr)
    return 1
