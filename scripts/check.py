#!/usr/bin/env python3
"""Unified project check entry point.

Usage:
    python scripts/check.py --fast
    python scripts/check.py --full
    python scripts/check.py --fast --tests tests/test_x.py

--fast: Ruff checker + complexity gate (if present) + targeted tests (if given)
--full: --fast + full pytest suite
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run(label: str, cmd: list[str]) -> int:
    print(f"\n[check] {label}: {' '.join(cmd)}", flush=True)
    result = subprocess.run(cmd, cwd=ROOT, check=False)
    print(f"[check] {label}: exit {result.returncode}", flush=True)
    return result.returncode


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the project's unified checks")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fast", action="store_true", help="lint + targeted tests")
    mode.add_argument("--full", action="store_true", help="lint + full test suite")
    parser.add_argument("--tests", nargs="*", default=[], help="targeted test paths for --fast")
    args = parser.parse_args()
    full = args.full or not args.fast

    failures: list[str] = []

    checker = ROOT / ".engineering-kit" / "python-style"
    if checker.is_file():
        if run("ruff", [sys.executable, str(checker)]) != 0:
            failures.append("ruff")
    else:
        if run("ruff", [sys.executable, "-m", "ruff", "check", "."]) != 0:
            failures.append("ruff")

    gate = ROOT / "scripts" / "lint_gate.py"
    if gate.is_file():
        if run("complexity-gate", [sys.executable, str(gate)]) != 0:
            failures.append("complexity-gate")

    if full:
        if run("pytest-full", [sys.executable, "-m", "pytest", "tests/", "-q"]) != 0:
            failures.append("pytest-full")
    elif args.tests:
        if run("pytest-targeted", [sys.executable, "-m", "pytest", *args.tests, "-q"]) != 0:
            failures.append("pytest-targeted")

    if failures:
        print(f"\n[check] FAILED: {', '.join(failures)}")
        return 1
    print("\n[check] PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
