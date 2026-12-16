"""Issue #188：评估基线入口（python -m src.evals）。

退出码：
- 0 = 全部任务通过且无密钥泄漏
- 1 = 有任务失败
- 2 = 真实模型凭据被拒绝（--real fail-closed）
- 3 = 评估工件发现密钥泄漏（scan_for_secrets）
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
from pathlib import Path

from src.evals import real_model, report
from src.evals.runner import run_suite


def _head_sha() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        return out.stdout.strip()
    except Exception:
        return "unknown"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.evals", description="JARVIS Agent 任务评估基线")
    parser.add_argument("--out", default="evals-out", help="输出目录（默认 evals-out）")
    parser.add_argument("--task", action="append", dest="task_ids", metavar="ID", help="只跑指定任务 id（可重复）")
    parser.add_argument("--real", action="store_true", help="真实模型模式：凭据仅取进程环境（fail-closed）")
    parser.add_argument("--model-id", dest="model_id", default=None, help="--real 时覆盖 MODEL_ID")
    args = parser.parse_args(argv)

    out_root = Path(args.out)
    meta: dict[str, object] = {
        "python_version": platform.python_version(),
        "head_sha": _head_sha(),
    }

    if args.real:
        try:
            if args.model_id:
                model = real_model.build_real_model(
                    os.environ.get("BASE_URL", ""),
                    os.environ.get("API_KEY", ""),
                    args.model_id,
                )
            else:
                model = real_model.real_model_from_env()
        except real_model.RealModelRejected as exc:
            print(f"[evals] --real rejected (fail-closed): {exc}", file=sys.stderr)
            return 2
        meta["mode"] = "real"
        def factory(task, ctx):
            return model
    else:
        meta["mode"] = "scripted"
        factory = None

    records = run_suite(out_root, args.task_ids, factory)

    rep = report.build_report(records, meta)
    json_path = out_root / "evals-report.json"
    md_path = out_root / "evals-report.md"
    json_path.write_text(json.dumps(rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(report.render_markdown(rep), encoding="utf-8")

    for rec in records:
        mark = "PASS" if rec.success else "FAIL"
        print(
            f"[{mark}] {rec.task_id}: tokens={rec.tokens} llm_calls={rec.llm_calls} "
            f"tools={rec.tool_calls} interventions={rec.interventions} "
            f"elapsed_ms={rec.elapsed_ms} termination={rec.termination_source}"
        )
    agg = rep["aggregate"]
    print(
        f"aggregate: tasks={agg['tasks']} succeeded={agg['succeeded']} "
        f"success_rate={agg['success_rate']} total_tokens={agg['total_tokens']} "
        f"total_llm_calls={agg['total_llm_calls']} total_interventions={agg['total_interventions']}"
    )
    print(f"report: {json_path} / {md_path}")

    leaks = report.scan_for_secrets(out_root)
    if leaks:
        for line in leaks:
            print(f"[secret-leak] {line}", file=sys.stderr)
        return 3
    failed = [r.task_id for r in records if not r.success]
    if failed:
        print(f"failed tasks: {', '.join(failed)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
