"""#348 工具输出落盘：execute 超限与结果护栏截断共用的 .jarvis/tool-output/。

背景（issue #348 第一/二件）：OpenCode 的 shell 在输出超限时给模型
"下一步能用的信息"（fullOutputPath 按需读）；Jarvis 此前只截断保留头部，
模型拿不到全文。本 module 提供唯一落盘实现，两个消费方：

- ``InheritedEnvShellBackend.execute``：输出超 ``max_output_bytes`` 时全文落盘，
  结果只回尾部 N 行 + 全文路径 + 原始大小（#348 第一件）；
- ``ToolResultGuardMiddleware`` L2 截断：超限结果全文落盘，标记行含路径
  （#348 第二件，「落盘复用第一件的目录与命名」）。

约定：
- 目录：``{project_root}/.jarvis/tool-output/``（项目级 dotdir，与 memory/ 同层；
  ``tool_output_dir()`` 单源）；
- 命名：``<YYYYmmdd-HHMMSS-微秒>-<工具名>.log``（工具名仅留安全字符，issue 命名
  ``<时间戳>-<工具名>.log``）；
- 清理策略（issue 执行须知「保留最近 50 个或 7 天，二选一写清」——**选 50 个**）：
  每次落盘后按 mtime 只保留最近 ``TOOL_OUTPUT_KEEP`` 个 .log——磁盘占用有上界、
  不依赖时间假设，活跃项目里留下的总是最近的调试现场；
- 落盘失败（目录不可写/磁盘满等 OSError）返回 None，调用方标记行降级为不含
  路径——绝不因落盘失败中断工具主流程。
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

# 清理策略：保留最近 50 个文件（按 mtime），多余的删除（#348 执行须知二选一）。
TOOL_OUTPUT_KEEP = 50

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]")


def tool_output_dir(project_root) -> Path:
    """落盘目录（单源）：``{project_root}/.jarvis/tool-output/``。"""
    return Path(project_root) / ".jarvis" / "tool-output"


def _prune(directory: Path, keep: int = TOOL_OUTPUT_KEEP) -> None:
    """按 mtime 只保留最近 ``keep`` 个 .log；best-effort，失败静默。"""
    try:
        logs = sorted(directory.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return
    for stale in logs[keep:]:
        try:
            stale.unlink()
        except OSError:
            pass


def dump_tool_output(directory, tool_name: str, content: str) -> Path | None:
    """把 ``content`` 写入 ``directory/<时间戳>-<工具名>.log`` 并清理旧文件。

    返回落盘路径；任何 OSError（建目录/写入/清理前）返回 None——调用方标记行
    降级为不含路径。文件名带微秒时间戳，同秒多次落盘不冲突。
    """
    directory = Path(directory)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        safe = _SAFE_NAME_RE.sub("_", str(tool_name))[:40] or "tool"
        path = directory / f"{stamp}-{safe}.log"
        path.write_text(content, encoding="utf-8", errors="replace")
    except OSError:
        return None
    _prune(directory)
    return path


__all__ = ["TOOL_OUTPUT_KEEP", "dump_tool_output", "tool_output_dir"]
