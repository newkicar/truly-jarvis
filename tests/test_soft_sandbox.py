"""#121 P4a 软沙箱（Issue #125）：execute 越界写「标记而非拦截」。

测试纪律：
- 纯函数测试用假根 _PURE_ROOT（os.path 纯字符串操作，不需要真实目录）；
- 依赖真实 repo 的测试 skipif git 缺失；
- 不用 tmp_path/tempfile（本机 pytest 基 temp 中毒），自建 .scratch/ 目录；
- monkeypatch 目标同 shell_backend 纪律：ss._IS_WINDOWS / ss.subprocess /
  ss.git_status_porcelain。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import soft_sandbox as ss
from src.shell_backend import InheritedEnvShellBackend

_NT = os.name == "nt"
_HAVE_GIT = shutil.which("git") is not None
# 纯字符串测试不需要真实目录（os.path 操作的假根）。
_PURE_ROOT = r"C:\proj" if _NT else "/proj"
# 平台相关的 copy 命令（shell 接线测试：copy=cmd 内建 / cp=POSIX）。
_COPY = "copy" if _NT else "cp"
# cmd copy 在 NT 不接受正斜杠（rc 1 语法错误）；copy/cp 路径分隔符平台自适应。
_SEP = "\\" if _NT else "/"


def _git(cwd: str, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )


@pytest.fixture()
def workspace():
    """自建 .scratch/ 目录：proj（git 可用时为 git repo）+ esc 越界兄弟目录。"""
    base = Path(__file__).resolve().parent.parent / ".scratch" / "soft-sandbox-test"
    work = base / uuid.uuid4().hex[:12]
    proj = work / "proj"
    esc = work / "esc"
    proj.mkdir(parents=True)
    esc.mkdir()
    (proj / "in.txt").write_text("in\n", encoding="utf-8")
    (proj / "README.md").write_text("# r\n", encoding="utf-8")
    (esc / "seed.txt").write_text("seed\n", encoding="utf-8")
    if _HAVE_GIT:
        _git(str(proj), "init", "-q")
        _git(str(proj), "-c", "user.name=JARVIS", "-c", "user.email=jarvis@local", "add", "-A")
        _git(
            str(proj),
            "-c",
            "user.name=JARVIS",
            "-c",
            "user.email=jarvis@local",
            "commit",
            "-q",
            "-m",
            "init",
        )
    yield SimpleNamespace(proj=proj, esc=esc, proj_str=str(proj), esc_str=str(esc), work=work)
    shutil.rmtree(work, ignore_errors=True)
# ---------------- §A predict_out_of_scope ----------------


@pytest.mark.parametrize(
    "cmd",
    [
        "git status",
        "ls",
        "cat x",
        "cat ../missing99.txt",
        "python sub/../s.py",
        "pytest tests/test_x.py",
        "git add -A && git commit -m x",
        "echo 'abc",
        "python $HOME/x.py",
        "echo `id`",
    ],
)
def test_predict_readonly_or_unresolvable_returns_empty(cmd):
    assert ss.predict_out_of_scope(cmd, _PURE_ROOT) == []


def test_predict_non_str_or_blank_returns_empty():
    for cmd in (None, "", "   ", 123):
        assert ss.predict_out_of_scope(cmd, _PURE_ROOT) == []
    for root in ("", "   ", None):
        assert ss.predict_out_of_scope("cat x", root) == []


def test_predict_parent_escape_fragments():
    assert ss.predict_out_of_scope("python ../escape.py", _PURE_ROOT) == ["../escape.py"]
    assert ss.predict_out_of_scope("cd ..", _PURE_ROOT) == [".."]


def test_predict_posix_absolute_paths_flagged():
    assert ss.predict_out_of_scope(
        "cp /a/b/f.txt /c/other/g.txt", _PURE_ROOT
    ) == ["/a/b/f.txt", "/c/other/g.txt"]


def test_predict_dedupes_repeated_fragments():
    cmd = f"{_COPY} ../o.txt ../o.txt"
    assert ss.predict_out_of_scope(cmd, _PURE_ROOT) == ["../o.txt"]


def test_predict_caps_fragments_at_eight():
    cmd = "python " + " ".join(f"../f{i}.txt" for i in range(11))
    frags = ss.predict_out_of_scope(cmd, _PURE_ROOT)
    assert len(frags) == 8
    assert frags[0] == "../f0.txt"
    assert frags[-1] == "../f7.txt"


def test_predict_truncates_long_fragment_to_80():
    long = "../" + "a" * 200 + ".py"
    assert ss.predict_out_of_scope(f"python {long}", _PURE_ROOT) == [
        "../" + "a" * 77
    ]


def test_predict_single_slash_posix_gate(monkeypatch):
    monkeypatch.setattr(ss, "_IS_WINDOWS", False)
    assert ss.predict_out_of_scope("make /x", "/proj") == ["/x"]
    assert ss.predict_out_of_scope("cd /x", "/proj") == ["/x"]


@pytest.mark.skipif(not _NT, reason="short-switch gate is NT-only")
def test_predict_windows_short_switch_not_flagged():
    assert ss.predict_out_of_scope("make /x", _PURE_ROOT) == []
    assert ss.predict_out_of_scope("cd /x", _PURE_ROOT) == []


@pytest.mark.skipif(_NT, reason="single-slash flagging is POSIX-only")
def test_predict_cd_single_slash_posix_flagged():
    assert ss.predict_out_of_scope("cd /x", "/proj") == ["/x"]


@pytest.mark.skipif(not _NT, reason="drive-letter syntax is NT-only")
def test_predict_drive_letter_fragment_nt_only():
    # NT 非 posix 分词保留完整路径（posix 模式会把 backslash 当转义吃掉）
    assert ss.predict_out_of_scope("python D:\\o\\r.py", _PURE_ROOT) == [
        "D:\\o\\r.py"
    ]


@pytest.mark.skipif(not _NT, reason="env var percent expansion is NT-only")
def test_predict_env_var_percent_nt_only():
    assert ss.predict_out_of_scope("python %USERPROFILE%/x.py", _PURE_ROOT) == []


# ---------------- §B git_status_porcelain ----------------


@pytest.mark.skipif(not _HAVE_GIT, reason="git missing")
def test_git_status_porcelain_real_repo(workspace):
    (workspace.proj / "new.txt").write_text("new\n", encoding="utf-8")
    lines = ss.git_status_porcelain(workspace.proj_str)
    assert lines is not None
    assert "?? new.txt" in lines


def test_git_status_porcelain_blank_root_returns_none(monkeypatch):
    calls = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(ss, "subprocess", SimpleNamespace(run=fake_run))
    assert ss.git_status_porcelain("") is None
    assert ss.git_status_porcelain("   ") is None
    assert calls == []


@pytest.mark.parametrize("exc", [OSError("no git"), subprocess.SubprocessError()])
def test_git_status_porcelain_subprocess_error_returns_none(monkeypatch, exc):
    def fake_run(*args, **kwargs):
        raise exc

    monkeypatch.setattr(
        ss,
        "subprocess",
        SimpleNamespace(run=fake_run, SubprocessError=subprocess.SubprocessError),
    )
    assert ss.git_status_porcelain("/root/x") is None


def test_git_status_porcelain_nonzero_rc_returns_none(monkeypatch):
    def fake_run(*args, **kwargs):
        return SimpleNamespace(returncode=1, stdout="")

    monkeypatch.setattr(ss, "subprocess", SimpleNamespace(run=fake_run))
    assert ss.git_status_porcelain("/root/x") is None


def test_git_status_porcelain_filters_blank_and_passes_args(monkeypatch):
    seen: dict = {}

    def fake_run(args, **kwargs):
        seen["args"] = args
        seen.update(kwargs)
        return SimpleNamespace(returncode=0, stdout=" M a.txt\n\n?? b.txt\n")

    monkeypatch.setattr(ss, "subprocess", SimpleNamespace(run=fake_run))
    out = ss.git_status_porcelain("/root/x", timeout=2.5)
    assert out == [" M a.txt", "?? b.txt"]
    assert seen["args"] == ["git", "status", "--porcelain"]
    assert seen["cwd"] == "/root/x"
    assert seen["timeout"] == 2.5


# ---------------- §C pure utilities ----------------


def test_porcelain_delta_cases():
    assert ss.porcelain_delta([], []) == []
    assert ss.porcelain_delta([], [" M a.txt", " M a.txt", "?? b"]) == [
        " M a.txt",
        "?? b",
    ]
    assert ss.porcelain_delta(["a", "b"], ["b", "a", "c"]) == ["c"]
    assert ss.porcelain_delta(None, ["x"]) is None
    assert ss.porcelain_delta(["x"], None) is None


def test_capture_states(workspace):
    states = ss.capture_states(workspace.proj_str, ["in.txt", "no.txt"])
    assert states["in.txt"][0] is True
    assert states["in.txt"][1] > 0
    assert states["no.txt"] == (False, 0.0)


def test_out_of_scope_findings_rules():
    pre = {
        "f1": (False, 0.0),
        "f2": (True, 1.0),
        "f3": (True, 5.0),
        "f4": (False, 0.0),
    }
    post = {
        "f1": (True, 9.0),
        "f2": (True, 2.0),
        "f3": (True, 5.0),
        "f4": (False, 0.0),
    }
    assert ss.out_of_scope_findings(["f1", "f2", "f3", "f4"], pre, post) == [
        "f1",
        "f2",
    ]


# ---------------- §D SoftSandbox ----------------


def test_before_execute_t0_returns_none(monkeypatch):
    calls = []

    def fake_porcelain(root, **kwargs):
        calls.append(root)

    monkeypatch.setattr(ss, "git_status_porcelain", fake_porcelain)
    sb = ss.SoftSandbox(_PURE_ROOT, tiers={"T3": "deny"})
    assert sb.before_execute("git status") is None
    assert sb.before_execute("") is None
    assert sb.before_execute(123) is None
    assert calls == []


def test_before_execute_state_fields(monkeypatch):
    monkeypatch.setattr(
        ss, "git_status_porcelain", lambda root, **kw: [" M f.txt"]
    )
    sb = ss.SoftSandbox(_PURE_ROOT, tiers={"T3": "deny"})
    pre = sb.before_execute("python ../escape.py")
    assert pre is not None
    assert pre["tier"] == "T3"
    assert pre["label"].startswith("script:")
    assert pre["policy"] == "deny"
    assert pre["fragments"] == ["../escape.py"]
    assert pre["pre_states"]["../escape.py"] == (False, 0.0)
    assert pre["git_baseline"] == [" M f.txt"]


def test_before_execute_policy_unset():
    sb = ss.SoftSandbox(_PURE_ROOT, tiers={})
    pre = sb.before_execute("python ../escape.py")
    assert pre is not None
    assert pre["policy"] is None
def test_after_execute_none_pre_is_silent():
    sb = ss.SoftSandbox(_PURE_ROOT)
    assert sb.after_execute("python ../escape.py", None) == ""


def test_after_execute_clean_is_silent(monkeypatch):
    monkeypatch.setattr(ss, "git_status_porcelain", lambda root, **kw: [])
    sb = ss.SoftSandbox(_PURE_ROOT, tiers={"T3": "deny"})
    cmd = f"{_COPY} ../esc/out.txt ../esc/out2.txt"
    pre = sb.before_execute(cmd)
    assert pre is not None
    assert sb.after_execute(cmd, pre) == ""


def test_after_execute_marks_out_of_scope_write(monkeypatch, workspace):
    monkeypatch.setattr(ss, "git_status_porcelain", lambda root, **kw: [])
    sink: list = []
    sb = ss.SoftSandbox(
        workspace.proj_str, tiers={"T3": "deny"}, ledger_sink=sink.append
    )
    # copy 未分类->T2（P2 冻结分类）；T3 脚本命令对齐下方 tier/policy 断言
    cmd = "python ../esc/created.py"
    pre = sb.before_execute(cmd)
    assert pre is not None
    (workspace.esc / "created.py").write_text("x\n", encoding="utf-8")
    advisory = sb.after_execute(cmd, pre)
    assert "[soft-sandbox]" in advisory
    assert "越界写疑似" in advisory
    assert "不影响 exit_code" in advisory
    assert "  - ../esc/created.py" in advisory
    assert "tier T3" in advisory
    assert "policy deny" in advisory
    assert "rule=soft-sandbox" in advisory
    assert "/snapshot" in advisory
    assert "/rollback" in advisory
    assert sink == [
        {"tier": "T3", "cmd": cmd, "evidence": "越界: ../esc/created.py"}
    ]


def test_after_execute_git_delta_only(monkeypatch, workspace):
    rows = [[" M f.txt"], [" M f.txt", "?? g.txt"]]

    def fake_porcelain(root, **kwargs):
        return rows.pop(0)

    monkeypatch.setattr(ss, "git_status_porcelain", fake_porcelain)
    sink: list = []
    sb = ss.SoftSandbox(
        workspace.proj_str, tiers={"T3": "deny"}, ledger_sink=sink.append
    )
    cmd = f"{_COPY} ../esc/seed.txt ../esc/out2.txt"
    pre = sb.before_execute(cmd)
    assert pre is not None
    advisory = sb.after_execute(cmd, pre)
    assert advisory != ""
    assert "  - ../esc/out2.txt" in advisory
    assert "项目内 porcelain 差 1 行" in sink[0]["evidence"]
    assert "越界: " not in sink[0]["evidence"]


def test_after_execute_git_unavailable_note(monkeypatch, workspace):
    monkeypatch.setattr(ss, "git_status_porcelain", lambda root, **kw: None)
    sink: list = []
    sb = ss.SoftSandbox(
        workspace.proj_str, tiers={"T3": "deny"}, ledger_sink=sink.append
    )
    cmd = f"{_COPY} ../esc/seed.txt ../esc/created.py"
    pre = sb.before_execute(cmd)
    assert pre is not None
    (workspace.esc / "created.py").write_text("x\n", encoding="utf-8")
    advisory = sb.after_execute(cmd, pre)
    assert "[soft-sandbox]" in advisory
    evidence = sink[0]["evidence"]
    assert evidence == (
        "越界: ../esc/created.py; git 不可用（非 repo 或 git 缺失）"
    )


def test_after_execute_policy_unset_phrase(monkeypatch, workspace):
    monkeypatch.setattr(ss, "git_status_porcelain", lambda root, **kw: None)
    sb = ss.SoftSandbox(workspace.proj_str, tiers={})
    cmd = f"{_COPY} ../esc/seed.txt ../esc/out9.txt"
    pre = sb.before_execute(cmd)
    assert pre is not None
    (workspace.esc / "out9.txt").write_text("x\n", encoding="utf-8")
    advisory = sb.after_execute(cmd, pre)
    assert "policy 未配置" in advisory


def test_after_execute_raising_sink_does_not_break(monkeypatch, workspace):
    monkeypatch.setattr(ss, "git_status_porcelain", lambda root, **kw: None)

    def boom(_record):
        raise RuntimeError("sink down")

    sb = ss.SoftSandbox(
        workspace.proj_str, tiers={"T3": "deny"}, ledger_sink=boom
    )
    cmd = f"{_COPY} ../esc/seed.txt ../esc/out8.txt"
    pre = sb.before_execute(cmd)
    assert pre is not None
    (workspace.esc / "out8.txt").write_text("x\n", encoding="utf-8")
    advisory = sb.after_execute(cmd, pre)
    assert "[soft-sandbox]" in advisory
# ---------------- §E InheritedEnvShellBackend wiring ----------------


def _backend(workspace, with_sandbox: bool, sink=None):
    kw: dict = {}
    if with_sandbox:
        kw["soft_sandbox"] = ss.SoftSandbox(
            workspace.proj_str, tiers={"T3": "deny"}, ledger_sink=sink
        )
    return InheritedEnvShellBackend(
        root_dir=workspace.proj_str, virtual_mode=False, **kw
    )


def test_execute_marks_out_of_scope_write(workspace):
    backend = _backend(workspace, True)
    cmd = f"{_COPY} ..{_SEP}esc{_SEP}seed.txt ..{_SEP}esc{_SEP}out6.txt && exit 7"
    res = backend.execute(cmd)
    assert res.exit_code == 7
    assert "Exit code: 7" in res.output
    assert "[soft-sandbox]" in res.output
    assert f"  - ..{_SEP}esc{_SEP}out6.txt" in res.output
    assert (workspace.esc / "out6.txt").is_file()


def test_execute_t0_command_silent(workspace):
    backend = _backend(workspace, True)
    res = backend.execute("cat ../missing99.txt")
    assert res.exit_code != 0
    assert "[soft-sandbox]" not in res.output


def test_execute_failed_out_of_scope_copy_silent(workspace):
    sink: list = []
    backend = _backend(workspace, True, sink)
    res = backend.execute(
        f"{_COPY} ..{_SEP}esc{_SEP}missing99.txt ..{_SEP}esc{_SEP}out5.txt"
    )
    assert res.exit_code != 0
    assert not (workspace.esc / "out5.txt").exists()
    assert "[soft-sandbox]" not in res.output
    assert sink == []


def test_execute_in_project_write_silent(workspace):
    backend = _backend(workspace, True)
    res = backend.execute(f"{_COPY} in.txt in2.txt")
    assert res.exit_code == 0
    assert (workspace.proj / "in2.txt").is_file()
    assert "[soft-sandbox]" not in res.output


def test_execute_default_backend_no_advisory(workspace):
    backend = _backend(workspace, False)
    res = backend.execute(
        f"{_COPY} ..{_SEP}esc{_SEP}seed.txt ..{_SEP}esc{_SEP}out4.txt && exit 7"
    )
    assert res.exit_code == 7
    assert "[soft-sandbox]" not in res.output
    assert (workspace.esc / "out4.txt").is_file()


def test_shlex_tokens_nt_mode_keeps_backslash_paths(monkeypatch):
    # NT posix=False：backslash 非转义字符，NT 风格路径 token 保持完整。
    monkeypatch.setattr(ss, "_IS_WINDOWS", True)
    assert ss._shlex_tokens("copy ..\\esc\\out6.txt out") == [
        "copy", "..\\esc\\out6.txt", "out"
    ]


def test_shlex_tokens_posix_mode_strips_quotes(monkeypatch):
    # POSIX posix=True：引号被剥离，backslash 是转义字符。
    monkeypatch.setattr(ss, "_IS_WINDOWS", False)
    assert ss._shlex_tokens('cp a b "x y"') == ["cp", "a", "b", "x y"]
