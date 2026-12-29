"""Unit tests for the C901 incremental gate scripts/lint_gate.py (issue #183).

Repo discipline: new tests do not use tmp_path/tmpfile (local pytest base temp dir is
poisoned by WinError 5); paths that must be created use os.makedirs under .cache/ (gitignored).
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "jarvis_lint_gate", _REPO_ROOT / "scripts" / "lint_gate.py"
)
assert _SPEC is not None and _SPEC.loader is not None
lint_gate = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(lint_gate)


def _scratch() -> Path:
    """Self-created scratch dir under .cache/ (gitignored), reusable across runs."""
    path = _REPO_ROOT / ".cache" / "lint_gate_tests"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_baseline(root: Path, lines: str) -> None:
    base = root / "lint-baseline"
    base.mkdir(parents=True, exist_ok=True)
    (base / "c901-baseline.txt").write_text(lines, encoding="utf-8")


def test_parse_message_ok_and_reject() -> None:
    assert lint_gate.parse_message("`floor_hits` is too complex (11 > 10)") == ("floor_hits", 11)
    assert lint_gate.parse_message("not a c901 message") is None


def test_diff_new_and_paid_down() -> None:
    new, gone = lint_gate.diff({"a.py::f1", "b.py::f2"}, {"a.py::f1", "c.py::f3"})
    assert new == {"b.py::f2"}
    assert gone == {"c.py::f3"}


def test_baseline_roundtrip() -> None:
    scratch = _scratch()
    path = scratch / "roundtrip.txt"
    try:
        lint_gate.write_baseline(path, {"b/x.py::zeta": 11, "a.py::m": 13})
        assert lint_gate.load_baseline(path) == {"b/x.py::zeta", "a.py::m"}
    finally:
        path.unlink(missing_ok=True)


def test_committed_baseline_well_formed() -> None:
    keys = lint_gate.load_baseline(_REPO_ROOT / "lint-baseline" / "c901-baseline.txt")
    # 下限 = 误删 tripwire，随正当还债同批下调：#303 分段重构清偿
    # scheduler._run_task_body（C=24）后基线 10→9（lint gate diff 仍权威）
    assert len(keys) >= 9
    # high-debt anchors (not slated for payoff this cycle; gate diff stays authoritative)
    assert "src/scheduler.py::validate_task_data" in keys
    assert "tests/test_sched_panel_editor.py::_make_editor" in keys


def test_check_missing_baseline_fails_closed(monkeypatch) -> None:
    monkeypatch.setattr(lint_gate, "run_scan", lambda r: {"x.py::f": 11})
    assert lint_gate.check(_scratch() / "no_such_root") == 2


def test_check_blocks_new_violation(monkeypatch) -> None:
    root = _scratch() / "block_new"
    _write_baseline(root, "a.py::old  # C=11\n")
    monkeypatch.setattr(lint_gate, "run_scan", lambda r: {"a.py::old": 11, "b.py::new": 12})
    assert lint_gate.check(root) == 1


def test_check_ok_and_reports_paid_down(monkeypatch, capsys) -> None:
    root = _scratch() / "paid_down"
    _write_baseline(root, "a.py::old  # C=11\nc.py::paid  # C=13\n")
    monkeypatch.setattr(lint_gate, "run_scan", lambda r: {"a.py::old": 11})
    assert lint_gate.check(root) == 0
    assert "paid" in capsys.readouterr().out


def test_update_rewrites_baseline(monkeypatch) -> None:
    root = _scratch() / "upd"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(lint_gate, "run_scan", lambda r: {"z.py::f": 11, "a.py::m": 13})
    assert lint_gate.update(root) == 0
    keys = lint_gate.load_baseline(root / "lint-baseline" / "c901-baseline.txt")
    assert keys == {"z.py::f", "a.py::m"}


def test_malformed_baseline_key_fails_closed() -> None:
    scratch = _scratch()
    path = scratch / "bad_key.txt"
    path.write_text("not a valid key\n", encoding="utf-8")
    with pytest.raises(lint_gate.GateError):
        lint_gate.load_baseline(path)
    path.unlink(missing_ok=True)
