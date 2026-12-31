#!/usr/bin/env python3
"""Unified project check entry point.

Usage:
    python scripts/check.py --fast
    python scripts/check.py --full
    python scripts/check.py --fast --tests tests/test_x.py

--fast: Ruff base gate + complexity gate (if present) + surface reminder
  (if present) + targeted tests (if given)
--full: --fast + full pytest suite

Lint parity with CI (.github/workflows/ci.yml lint job, issue #351):
  - ruff step = base gate `ruff check .` honoring the project ruff.toml
    (select E4/E7/E9/F/I, C901 ignored), resolved like scripts/lint_gate.py
    (PATH ruff first, else `sys.executable -m ruff`).
  - C901 is enforced incrementally by the complexity-gate step
    (scripts/lint_gate.py against lint-baseline/c901-baseline.txt), exactly
    as CI does.
  - The engineering-kit checker (absolute C90 select) remains in use for the
    pre-commit hook and is intentionally NOT invoked from this entry point:
    its absolute C901 conflicts with the ruff.toml baseline-exemption design
    and would flag pre-existing debt on every clean tree.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run(label: str, cmd: list[str]) -> int:
    print(f"\n[check] {label}: {' '.join(cmd)}", flush=True)
    result = subprocess.run(cmd, cwd=ROOT, check=False)
    print(f"[check] {label}: exit {result.returncode}", flush=True)
    return result.returncode


def resolve_ruff() -> list[str]:
    """PATH ruff first, else the ruff module of the current interpreter.

    Mirrors scripts/lint_gate.resolve_ruff so both entry points (CI parity)
    pick up the same ruff binary.
    """
    if shutil.which("ruff"):
        return ["ruff"]
    return [sys.executable, "-m", "ruff"]


def planned_checks(full: bool, tests: list[str]) -> list[tuple[str, list[str]]]:
    checks = [("ruff", resolve_ruff() + ["check", "."])]
    gate = ROOT / "scripts" / "lint_gate.py"
    if gate.is_file():
        checks.append(("complexity-gate", [sys.executable, str(gate)]))
    surface = ROOT / "scripts" / "check_surface.py"
    if surface.is_file():
        checks.append(("surface-reminder", [sys.executable, str(surface)]))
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
