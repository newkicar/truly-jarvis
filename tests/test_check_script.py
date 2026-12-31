"""Unit tests for the unified check entry scripts/check.py (issue #351).

Pin the CI-parity lint contract: the ruff step must be the plain project
base gate (`ruff check .` per ruff.toml) -- no engineering-kit checker, no
`--extend-select` / absolute C90 -- and the C901 incremental gate
(scripts/lint_gate.py) must stay part of the plan, and the surface-reminder
step (scripts/check_surface.py, #364) must stay in the plan for both modes.
Pure-function tests, no subprocess, no tmp_path (repo discipline: local base
temp dir is poisoned).
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "jarvis_check_script", _REPO_ROOT / "scripts" / "check.py"
)
assert _SPEC is not None and _SPEC.loader is not None
check_script = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check_script)


def _step(checks: list[tuple[str, list[str]]], name: str) -> list[str]:
    for step_name, cmd in checks:
        if step_name == name:
            return cmd
    raise AssertionError(f"no {name!r} step in planned checks")


def test_ruff_step_is_plain_base_gate() -> None:
    cmd = _step(check_script.planned_checks(False, []), "ruff")
    joined = " ".join(cmd)
    assert cmd[-2:] == ["check", "."]
    assert "--extend-select" not in joined
    assert "C90" not in joined
    assert "engineering-kit" not in joined
    assert "python-style" not in joined


def test_complexity_gate_step_retained() -> None:
    checks = check_script.planned_checks(False, [])
    names = [name for name, _ in checks]
    assert "complexity-gate" in names
    gate_cmd = _step(checks, "complexity-gate")
    assert Path(gate_cmd[-1]).name == "lint_gate.py"


def test_modes_only_add_pytest_steps() -> None:
    fast = [name for name, _ in check_script.planned_checks(False, ["tests/a.py"])]
    full = [name for name, _ in check_script.planned_checks(True, [])]
    # #364 第三轮：surface-reminder 插在 pytest 步骤之前，fast/full 双模式均在——
    # 本测试钉「模式间只增 pytest 步骤」，两清单仍仅 pytest 步骤不同（契约语义不变）。
    assert fast == ["ruff", "complexity-gate", "surface-reminder", "pytest-targeted"]
    assert full == ["ruff", "complexity-gate", "surface-reminder", "pytest-full"]
