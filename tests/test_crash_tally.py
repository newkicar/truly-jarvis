"""Unit tests for .github/scripts/crash_tally.py (Issue #184: CI 退出期崩溃可观测性).

纪律（AGENTS.md）：本机 pytest 基 temp 目录 WinError 5 中毒 → 本模块不用
tmp_path / tempfile.mkdtemp；文件夹具用 os.makedirs 自建 .scratch/issue184-tally/。
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / ".github" / "scripts"
SCRATCH = REPO / ".scratch" / "issue184-tally"


def _load_crash_tally():
    spec = importlib.util.spec_from_file_location("crash_tally", SCRIPTS / "crash_tally.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ct = _load_crash_tally()

TOLERATE = {139, 134}
GREEN = "202 passed in 300.12s"
FAILED = "3 failed, 199 passed in 300.12s"


# ---- 签名检测 -------------------------------------------------------------


def test_scan_signatures_positive():
    assert ct.scan_signatures("Fatal Python error: Segmentation fault") == ["Fatal Python error:"]
    s = ct.scan_signatures("Segmentation fault (core dumped)")
    assert "Segmentation fault (core dumped)" in s
    assert "core dumped" in s
    assert ct.scan_signatures("Aborted (core dumped)") == ["Aborted (core dumped)", "core dumped"]


def test_scan_signatures_negative():
    assert ct.scan_signatures(GREEN) == []
    assert ct.scan_signatures("::warning::pytest teardown tolerated") == []
    assert ct.scan_signatures("") == []


# ---- 摘要解析（镜像 bash tail -n 100 逻辑） --------------------------------


def test_parse_summary_all_green():
    line, ok = ct.parse_summary(GREEN)
    assert line == GREEN and ok is True


def test_parse_summary_failed_or_error():
    assert ct.parse_summary(FAILED)[1] is False
    assert ct.parse_summary("1 error in 1.2s")[1] is False


def test_parse_summary_missing():
    assert ct.parse_summary("no summary line here") == (None, False)
    assert ct.parse_summary("") == (None, False)


def test_parse_summary_last_of_multiple():
    text = "100 passed in 1.0s\n" + "\n".join(f"filler {i}" for i in range(50)) + "\n1 failed, 99 passed in 2.0s"
    line, ok = ct.parse_summary(text)
    assert line == "1 failed, 99 passed in 2.0s" and ok is False


def test_parse_summary_100_line_window():
    # faulthandler C 栈 trace 把摘要行挤出最近 100 行窗口 → 容忍不成立（镜像 bash）。
    text = GREEN + "\n" + "\n".join(f"C-frame {i}" for i in range(150))
    assert ct.parse_summary(text) == (None, False)


# ---- 单 run 决策矩阵 -------------------------------------------------------


def test_evaluate_clean_run():
    r = ct.evaluate_run("non-gui", 0, GREEN, TOLERATE)
    assert r["crash_observed"] is False and r["tolerated"] is False and r["anomaly"] is False


def test_evaluate_tolerated_crash_all_green():
    r = ct.evaluate_run("gui", 139, "Fatal Python error: Segmentation fault\n" + GREEN, TOLERATE)
    assert r["crash_observed"] is True and r["tolerated"] is True and r["anomaly"] is False


def test_evaluate_tolerated_rc_without_signature_is_anomaly():
    r = ct.evaluate_run("gui", 139, GREEN, TOLERATE)
    assert r["tolerated"] is True
    assert r["anomaly"] is True
    assert "tolerated exit code without crash signature" in r["anomaly_reasons"]


def test_evaluate_crash_rc_with_failures_not_tolerated():
    r = ct.evaluate_run("gui", 139, "Fatal Python error: Segmentation fault\n" + FAILED, TOLERATE)
    assert r["all_passed"] is False and r["tolerated"] is False


def test_evaluate_real_failure_rc1():
    r = ct.evaluate_run("non-gui", 1, FAILED, TOLERATE)
    assert r["tolerated"] is False and r["anomaly"] is False


def test_evaluate_clean_exit_with_signature_anomaly():
    r = ct.evaluate_run("non-gui", 0, "core dumped\n" + GREEN, TOLERATE)
    assert r["crash_observed"] is True and r["tolerated"] is False and r["anomaly"] is True


def test_evaluate_missing_rc_fails_closed():
    r = ct.evaluate_run("gui", None, GREEN, TOLERATE, missing_files=("rc-gui.txt",))
    assert r["tolerated"] is False
    assert r["missing_files"] == ["rc-gui.txt"]
    assert ct.build_report([r])["all_green"] is False


def test_build_report_totals():
    runs = [
        ct.evaluate_run("non-gui", 0, GREEN, TOLERATE),
        ct.evaluate_run("gui", 139, "Fatal Python error: Segmentation fault\n" + GREEN, TOLERATE),
        ct.evaluate_run("win", 1, FAILED, set()),
    ]
    rep = ct.build_report(runs)
    assert rep["crash_total"] == 1
    assert rep["tolerated_total"] == 1
    assert rep["all_green"] is False
    assert ct.build_report([runs[0], runs[1]])["all_green"] is True


# ---- CLI（子进程；os.makedirs 自建目录，不用 tmp_path） ----------------------


@pytest.fixture()
def scratch():
    shutil.rmtree(SCRATCH, ignore_errors=True)
    os.makedirs(SCRATCH)
    return SCRATCH


def _run_cli(d: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "crash_tally.py"), *args],
        cwd=d,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _make_case(d: Path, name: str, rc: int | None, out: str) -> None:
    (d / f"{name}.out").write_text(out, encoding="utf-8")
    if rc is not None:
        (d / f"{name}.rc").write_text(str(rc), encoding="utf-8")


def test_cli_tolerated_crash_exits_zero(scratch):
    _make_case(scratch, "non-gui", 0, GREEN)
    _make_case(scratch, "gui", 139, "Fatal Python error: Segmentation fault\n" + GREEN)
    report = scratch / "crash-report.json"
    proc = _run_cli(
        scratch,
        "--report", str(report),
        "--tolerate-codes", "139,134",
        "--run", "non-gui", "non-gui.rc", "non-gui.out",
        "--run", "gui", "gui.rc", "gui.out",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["all_green"] is True and data["crash_total"] == 1 and data["tolerated_total"] == 1
    assert "::warning::" in proc.stdout


def test_cli_real_failure_exits_one(scratch):
    _make_case(scratch, "windows", 1, FAILED)
    report = scratch / "crash-report.json"
    proc = _run_cli(scratch, "--report", str(report), "--run", "windows", "windows.rc", "windows.out")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "::error::" in proc.stdout
    assert json.loads(report.read_text(encoding="utf-8"))["all_green"] is False


def test_cli_clean_run(scratch):
    _make_case(scratch, "windows", 0, GREEN)
    report = scratch / "crash-report.json"
    proc = _run_cli(scratch, "--report", str(report), "--run", "windows", "windows.rc", "windows.out")
    assert proc.returncode == 0
    assert "::notice::" in proc.stdout


def test_cli_without_tolerance_refuses_139(scratch):
    # Windows job 语义：无 --tolerate-codes 时 139 视为真实失败。
    _make_case(scratch, "windows", 139, "Fatal Python error: Segmentation fault\n" + GREEN)
    report = scratch / "crash-report.json"
    proc = _run_cli(scratch, "--report", str(report), "--run", "windows", "windows.rc", "windows.out")
    assert proc.returncode == 1
    assert json.loads(report.read_text(encoding="utf-8"))["all_green"] is False


def test_cli_missing_rc_file_fails_closed(scratch):
    _make_case(scratch, "gui", None, GREEN)  # 不写 rc 文件
    report = scratch / "crash-report.json"
    proc = _run_cli(
        scratch,
        "--report", str(report),
        "--tolerate-codes", "139,134",
        "--run", "gui", "gui.rc", "gui.out",
    )
    assert proc.returncode == 1
    run = json.loads(report.read_text(encoding="utf-8"))["runs"][0]
    assert run["exit_code"] is None and "missing_files" in run