"""Issue #188：评估报告（JSON + Markdown）与密钥泄漏扫描（fail-closed）。

报告形状（schema jarvis-eval-report/1）：
- aggregate：任务矩阵合计（成功率 / 总耗时 / 总 token / 模型调用 / 工具调用 / 人工干预）；
- records：每任务一条 TaskRecord.to_dict（并发任务 = 两会话求和 + extra.sessions 分会话指标）；
- meta：mode（scripted/real）、python_version、head_sha 等。

密钥扫描（scan_for_secrets）：遍历 out_dir 文本文件，凡命中 sk-... 形态
（8 位以上字符）且不在白名单（哨兵值 / 哨兵前缀）的 token 都报泄漏。
__main__ 在泄漏时以退出码 3 失败——fail-closed：真密钥绝不允许混入评估工件。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from src.evals.fixtures import (
    REJECTED_API_KEY_PREFIXES,
    REJECTED_API_KEYS,
    SENTINEL_ENV,
)

SCHEMA = "jarvis-eval-report/1"

_SECRET_RE = re.compile(r"sk-[A-Za-z0-9_-]{8,}")
_BINARY_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".pdf", ".zip", ".pyc",
    ".db", ".sqlite", ".sqlite3", ".so", ".dll", ".exe",
    ".mp4", ".wav", ".mp3",
})
_META_SKIP = ("generated_at", "schema", "aggregate", "records")


def build_report(records: list, meta: dict) -> dict:
    """任务记录（TaskRecord）聚合成报告 dict；records 保留 to_dict() 可序列化形态。"""
    total = len(records)
    succeeded = sum(1 for r in records if r.success)
    aggregate = {
        "tasks": total,
        "succeeded": succeeded,
        "success_rate": round(succeeded / total, 4) if total else 0.0,
        "total_elapsed_ms": sum(r.elapsed_ms for r in records),
        "total_tokens": sum(r.tokens for r in records),
        "total_llm_calls": sum(r.llm_calls for r in records),
        "total_tool_calls": sum(r.tool_calls for r in records),
        "total_interventions": sum(r.interventions for r in records),
    }
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "schema": SCHEMA,
        **meta,
        "aggregate": aggregate,
        "records": [r.to_dict() for r in records],
    }


def render_markdown(report: dict) -> str:
    """报告渲染为 Markdown：meta 行 + aggregate 表 + 每任务块（失败检查展开原因）。"""
    lines: list[str] = []
    lines.append("# JARVIS 评估报告")
    lines.append("")
    lines.append(f"- generated_at: {report.get('generated_at')}")
    lines.append(f"- schema: {report.get('schema')}")
    for key, value in report.items():
        if key in _META_SKIP or key.startswith("_"):
            continue
        lines.append(f"- {key}: {value}")
    agg = report.get("aggregate", {})
    lines.append("")
    lines.append("## Aggregate")
    lines.append("")
    lines.append("| tasks | succeeded | success_rate | total_elapsed_ms | total_tokens | total_llm_calls | total_tool_calls | total_interventions |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    lines.append(
        f"| {agg.get('tasks', 0)} | {agg.get('succeeded', 0)} | {agg.get('success_rate', 0.0)} | "
        f"{agg.get('total_elapsed_ms', 0)} | {agg.get('total_tokens', 0)} | "
        f"{agg.get('total_llm_calls', 0)} | {agg.get('total_tool_calls', 0)} | "
        f"{agg.get('total_interventions', 0)} |"
    )
    lines.append("")
    lines.append("## Tasks")
    for rec in report.get("records", []):
        status = "PASS" if rec.get("success") else "FAIL"
        lines.append("")
        lines.append(f"### [{status}] {rec.get('task_id')} ({rec.get('name')})")
        lines.append("")
        lines.append(
            f"- tokens={rec.get('tokens', 0)} llm_calls={rec.get('llm_calls', 0)} "
            f"tool_calls={rec.get('tool_calls', 0)} interventions={rec.get('interventions', 0)} "
            f"elapsed_ms={rec.get('elapsed_ms', 0)} termination={rec.get('termination_source')}"
        )
        extra = rec.get("extra")
        if extra:
            lines.append(f"- extra: {json.dumps(extra, ensure_ascii=False)}")
        for chk in rec.get("checks", []):
            if not chk.get("passed"):
                lines.append(f"- failed check: {chk.get('label')}: {chk.get('detail')}")
    lines.append("")
    return "\n".join(lines)


def scan_for_secrets(out_dir: Path) -> list[str]:
    """遍历 out_dir 文本文件，报白名单外的 sk-... token；返回 ['<relpath>: <token>']。

    白名单 = fixture 哨兵值 + REJECTED_API_KEYS + 哨兵前缀：评估工件允许
    只出现哨兵 token；其余一律视为真密钥泄漏。
    """
    out_dir = Path(out_dir)
    if not out_dir.is_dir():
        return []
    allowed = set(REJECTED_API_KEYS)
    allowed.update(str(v) for v in SENTINEL_ENV.values())
    leaks: list[str] = []
    for path in sorted(out_dir.rglob("*")):
        if not path.is_file() or path.suffix.lower() in _BINARY_SUFFIXES:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for token in _SECRET_RE.findall(text):
            if token in allowed or token.startswith(REJECTED_API_KEY_PREFIXES):
                continue
            leaks.append(f"{path.relative_to(out_dir).as_posix()}: {token}")
    return leaks
