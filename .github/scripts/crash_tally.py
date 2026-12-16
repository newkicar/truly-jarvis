"""CI exit-time crash observer (Issue #184): tallies teardown-crash runs independently.

Design goals (Issue #184 acceptance criteria):
1. 即使容忍退出崩溃也保留证据: this script always writes a machine-readable
   crash-report.json, regardless of whether a tolerated outcome was accepted.
2. 独立统计崩溃: crash signatures are scanned independently of the bash
   139/134 tolerance logic; the decision is recorded per pytest run.
3. 真实测试失败不可放行: rc != 0 and not tolerated -> exit 1 + ::error::.
4. 以证据移除容忍: anomaly flags (crash signature with exit 0; tolerated exit
   code without signature) accumulate evidence for later removing the tolerance.

Pure stdlib; no network; runs as a plain CI step (shell: bash, if: always()).
Usage:
    python .github/scripts/crash_tally.py --report crash-report.json
        --tolerate-codes 139,134 --run non-gui rc-nongui.txt pytest-output.txt
        --run gui rc-gui.txt pytest-output-gui.txt
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

#: 严格崩溃签名清单（已验证：pytest -q stdout 无误报；
#: 仅 tests/conftest.py 的 docstring 提及该族，docstring 不进 stdout）。
CRASH_SIGNATURES: tuple[str, ...] = (
    "Fatal Python error:",
    "Segmentation fault (core dumped)",
    "Aborted (core dumped)",
    "core dumped",
)

_SUMMARY_RE = re.compile(r"^[0-9]+ (passed|failed|error)")


def scan_signatures(text: str) -> list[str]:
    """Return crash signatures found in *text* (in CRASH_SIGNATURES order)."""
    return [sig for sig in CRASH_SIGNATURES if sig in text]


def parse_summary(text: str) -> tuple[str | None, bool]:
    """Replicate the bash tolerance parse: last summary line in the final 100 lines.

    Returns (summary_line, all_passed). No summary line -> (None, False):
    无摘要行则容忍不成立（与 bash 逻辑一致）。
    """
    tail = text.splitlines()[-100:]
    matches = [line for line in tail if _SUMMARY_RE.match(line)]
    if not matches:
        return None, False
    line = matches[-1]
    all_passed = "passed" in line and not ("failed" in line or "error" in line)
    return line, all_passed


def evaluate_run(
    name: str,
    exit_code: int | None,
    output_text: str,
    tolerate_codes: set[int],
    missing_files: tuple[str, ...] = (),
) -> dict:
    """One per-run decision record (decision table in module docstring).

    exit_code None (rc file missing) fails closed: not tolerated, all_green False.
    """
    sigs = scan_signatures(output_text)
    summary_line, all_passed = parse_summary(output_text)
    tolerated_rc = exit_code in tolerate_codes  # None is never in an int set
    crash_observed = tolerated_rc or bool(sigs)
    tolerated = tolerated_rc and all_passed and crash_observed
    anomalies: list[str] = []
    if exit_code == 0 and sigs:
        anomalies.append("crash signature observed with clean exit code 0")
    if tolerated_rc and not sigs:
        anomalies.append("tolerated exit code without crash signature")
    record: dict = {
        "name": name,
        "exit_code": exit_code,
        "summary_line": summary_line,
        "all_passed": all_passed,
        "crash_signatures": sigs,
        "crash_observed": crash_observed,
        "tolerated": tolerated,
        "anomaly": bool(anomalies),
        "anomaly_reasons": anomalies,
    }
    if missing_files:
        record["missing_files"] = list(missing_files)
    return record


def build_report(runs: list[dict]) -> dict:
    return {
        "runs": runs,
        "crash_total": sum(1 for r in runs if r["crash_observed"]),
        "tolerated_total": sum(1 for r in runs if r["tolerated"]),
        "all_green": all((r["exit_code"] == 0 or r["tolerated"]) for r in runs),
    }


def _read_rc(path: Path) -> int | None:
    if not path.is_file():
        return None
    raw = path.read_text(encoding="utf-8", errors="replace").strip()
    try:
        return int(raw)
    except ValueError:
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Independent CI exit-time crash tally (Issue #184).")
    parser.add_argument("--report", required=True, help="path of the JSON crash report to write")
    parser.add_argument(
        "--tolerate-codes",
        default="",
        help="comma-separated tolerated exit codes (empty/omitted = none)",
    )
    parser.add_argument(
        "--run",
        action="append",
        nargs=3,
        metavar=("NAME", "RCFILE", "OUTFILE"),
        default=[],
        help="repeatable: NAME rc-file output-file",
    )
    args = parser.parse_args(argv)

    tolerate: set[int] = set()
    for chunk in args.tolerate_codes.split(","):
        chunk = chunk.strip()
        if chunk:
            tolerate.add(int(chunk))

    runs: list[dict] = []
    for name, rc_file, out_file in args.run:
        rc_path, out_path = Path(rc_file), Path(out_file)
        missing = [str(p) for p in (rc_path, out_path) if not p.is_file()]
        exit_code = _read_rc(rc_path)
        text = out_path.read_text(encoding="utf-8", errors="replace") if out_path.is_file() else ""
        runs.append(evaluate_run(name, exit_code, text, tolerate, tuple(missing)))

    report = build_report(runs)
    Path(args.report).write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    for r in report["runs"]:
        label = f"[crash-tally] {r['name']}"
        if r["tolerated"]:
            summary_note = f", summary: {r['summary_line']}" if r["summary_line"] else ""
            print(
                f"::warning::{label} tolerated teardown crash (exit {r['exit_code']}, "
                f"all-pass{summary_note}); evidence in {args.report}"
            )
        elif r["exit_code"] == 0:
            print(f"::notice::{label} clean exit (0)")
        else:
            print(
                f"::error::{label} real failure (exit {r['exit_code']}, "
                f"all_passed={r['all_passed']}); not tolerated"
            )
        if r["anomaly"]:
            print(f"::warning::{label} anomaly: " + "; ".join(r["anomaly_reasons"]))

    return 0 if report["all_green"] else 1


if __name__ == "__main__":
    sys.exit(main())