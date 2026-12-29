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


def planned_checks(full: bool, tests: list[str]) -> list[tuple[str, list[str]]]:
    checker = ROOT / ".engineering-kit" / "python-style"
    ruff_cmd = ([sys.executable, str(checker)] if checker.is_file()
                else [sys.executable, "-m", "ruff", "check", "."])
    checks = [("ruff", ruff_cmd)]
    gate = ROOT / "scripts" / "lint_gate.py"
    if gate.is_file():
        checks.append(("complexity-gate", [sys.executable, str(gate)]))
    if full:
        checks.append(("pytest-full", [sys.executable, "-m", "pytest", "tests/", "-q"]))
    elif tests:
        checks.append(("pytest-targeted",
                       [sys.executable, "-m", "pytest", *tests, "-q"]))
    return checks


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the project's unified checks")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fast", action="store_true", help="lint + targeted tests")
    mode.add_argument("--full", action="store_true", help="lint + full test suite")
    parser.add_argument("--tests", nargs="*", default=[], help="targeted test paths for --fast")
    args = parser.parse_args()
    full = args.full or not args.fast

    failures = [name for name, cmd in planned_checks(full, args.tests)
                if run(name, cmd) != 0]

    if failures:
        print(f"\n[check] FAILED: {', '.join(failures)}")
        return 1
    print("\n[check] PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
