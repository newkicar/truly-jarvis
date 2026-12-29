#!/usr/bin/env python3
"""Evidence gate for pull requests (Python counterpart of check-pr.mjs).

Usage:
    python scripts/check_pr.py <evidence-dir> [--expected-scenario NAME]

The evidence directory must contain assertion-result.json with:
    status == "passed", non-empty assertions all passed, errors == [],
    revision matching GITHUB_SHA (when set), scenario matching expectation.
It must also contain non-empty proof files listed in REQUIRED_PROOF.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REQUIRED_PROOF = ["trace.zip", "screenshots/final.png"]


def verify_evidence(directory: Path, expected_revision: str | None,
                    expected_scenario: str | None) -> dict:
    result_file = directory / "assertion-result.json"
    if not result_file.is_file():
        raise ValueError(f"Missing evidence file: {result_file}")
    output = json.loads(result_file.read_text(encoding="utf-8"))
    assertions = output.get("assertions")
    if (
        output.get("status") != "passed"
        or not isinstance(assertions, list)
        or not assertions
        or any(item.get("passed") is not True for item in assertions)
        or output.get("errors") != []
    ):
        raise ValueError("Evidence must contain a passing run with recorded behavior assertions")
    if expected_revision and output.get("revision") != expected_revision:
        raise ValueError("Evidence belongs to a different Git revision")
    if expected_scenario and output.get("scenario") != expected_scenario:
        raise ValueError(
            f"Evidence belongs to a different scenario; expected {expected_scenario}"
        )
    for name in REQUIRED_PROOF:
        proof = directory / name
        if not proof.is_file() or proof.stat().st_size == 0:
            raise ValueError(f"Missing proof: {name}")
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify PR evidence")
    parser.add_argument("evidence_dir", nargs="?", default=os.environ.get("EVIDENCE_DIR"))
    parser.add_argument("--expected-scenario",
                        default=os.environ.get("EVIDENCE_EXPECTED_SCENARIO"))
    args = parser.parse_args()
    if not args.evidence_dir:
        print("Provide a generated evidence directory", file=sys.stderr)
        return 1
    try:
        evidence = verify_evidence(
            Path(args.evidence_dir), os.environ.get("GITHUB_SHA"), args.expected_scenario
        )
    except (ValueError, json.JSONDecodeError) as error:
        print(str(error), file=sys.stderr)
        return 1
    print(f"Evidence gate passed: {evidence.get('scenario')} "
          f"({len(evidence['assertions'])} assertions)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
