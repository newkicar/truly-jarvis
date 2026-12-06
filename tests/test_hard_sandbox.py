"""#126 P4b 硬沙箱单测（全内存：无 tmp_path / 无真 libc / 无真 Job 写；Windows 真机 ctor/attach 用 skipif 非 win；fake 一律 monkeypatch，不留磁盘痕迹）。"""
from __future__ import annotations

import ctypes
import os
import sys
from types import SimpleNamespace

import pytest

import src.hard_sandbox as hs

ROOT = r"C:\proj"


def _fake_libc():
    fake = SimpleNamespace(calls=[])

    def _mk(name):
        def _fn(*args):
            fake.calls.append((name, args))
            return 0
        return _fn

    fake.setsid = _mk("setsid")
    fake.prctl = _mk("prctl")
    fake.syscall = _mk("syscall")
    fake.close = _mk("close")
    fake.syscall.restype = ctypes.c_long
    return fake


def _kinds(calls):
    return [name for name, _ in calls]


def _nrs(calls):
    out = []
    for name, args in calls:
        if name != "syscall":
            continue
        x0 = args[0]
        out.append(int(x0.value if hasattr(x0, "value") else x0))
    return out


def _posix_env(monkeypatch, release, sysname="Linux", machine="x86_64"):
    fake = _fake_libc()
    monkeypatch.setattr(hs, "_IS_POSIX", True, raising=False)
    monkeypatch.setattr(hs, "_IS_WINDOWS", False, raising=False)
    monkeypatch.setattr(
        os, "uname",
        lambda: SimpleNamespace(sysname=sysname, node="t", release=release,
                                version="v", machine=machine),
        raising=False,
    )
    monkeypatch.setattr(hs, "_LIBC", fake, raising=False)
    monkeypatch.setattr(hs, "_LIBC_TRIED", True, raising=False)

    def _no_open(*a, **k):
        raise OSError("no preopen in unit tests")

    monkeypatch.setattr(os, "open", _no_open, raising=False)
    return fake


def _win_env(monkeypatch):
    monkeypatch.setattr(hs, "_IS_WINDOWS", True, raising=False)
    monkeypatch.setattr(hs, "_IS_POSIX", False, raising=False)
    k32 = SimpleNamespace()
    k32.CreateJobObjectW = lambda *a, **k: 42
    k32.SetInformationJobObject = lambda *a, **k: 0
    k32.AssignProcessToJobObject = lambda *a, **k: 0
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: k32, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 87, raising=False)
    return k32


def _skip_on_non_win(fn):
    return pytest.mark.skipif(
        not sys.platform.startswith("win"),
        reason="Windows 真机 Job 探测（CI ubuntu 自动跳过）",
    )(fn)


# ---------- T1: 纯函数（kernel tuple / abi / seccomp 向量 / P11 网络面） ----------

def test_t1_i_kernel_version_tuple():
    assert hs.kernel_version_tuple("6.7.9") == (6, 7, 9)
    assert hs.kernel_version_tuple("5.10.0-35-generic") == (5, 10, 0)
    assert hs.kernel_version_tuple("v5.13") is None
    assert hs.kernel_version_tuple("") is None


def test_t1_ii_landlock_abi():
    assert hs.landlock_abi((6, 7, 0)) == 4
    assert hs.landlock_abi((5, 13, 0)) == 1
    assert hs.landlock_abi((3, 5, 0)) is None
    assert hs.landlock_abi(None) is None


def test_t1_iii_locked_seccomp_vector():
    prog = hs.build_seccomp_program(86, (41, 42))
    assert prog == [
        (0x20, 0, 0, 4),
        (0x35, 0, 6, 86),
        (0x20, 0, 0, 0),
        (0x35, 0, 1, 41),
        (0x06, 0, 0, 0x00050001),
        (0x20, 0, 0, 0),
        (0x35, 0, 1, 42),
        (0x06, 0, 0, 0x00050001),
        (0x06, 0, 0, 0x7FFF0000),
    ]
    blob = hs.pack_seccomp_program(prog)
    assert len(blob) == 72
    # P19 内核字节布局锁（bpf_insn: code@0 jt@1 jf@2 pad@3 k@4..7 LE）：
    assert blob[0:8] == b"\x20\x00\x00\x00\x04\x00\x00\x00"   # LOAD_IMM k=4
    assert blob[8:16] == b"\x35\x00\x06\x00\x56\x00\x00\x00"   # JEQ k=86, jf=6
    assert blob[24:32] == b"\x35\x00\x01\x00\x29\x00\x00\x00"  # JEQ k=41, jf=1
    assert blob[-8:] == b"\x06\x00\x00\x00\x00\x00\xff\x7f"    # RET k=0x7FFF0000 (little-endian)


def test_t1_iv_p11_net_tables_program():
    assert len(hs._NET_SYSCALL_NAMES) == 9
    assert hs._SYS_X86_64["sendto"] == 44
    assert hs._SYS_X86_64["sendmsg"] == 46
    assert hs._SYS_AARCH64["sendto"] == 314
    assert hs._SYS_AARCH64["sendmsg"] == 315
    blocked = tuple(hs._SYS_X86_64[n] for n in hs._NET_SYSCALL_NAMES)
    prog = hs.build_seccomp_program(hs._AUDIT_X86_64, blocked)
    assert len(prog) == 30
    assert len(hs.pack_seccomp_program(prog)) == 240
    assert any(t[3] == 0xC0000003 for t in prog)
    assert all(nr in {t[3] for t in prog} for nr in blocked)


# ---------- T2: ctor 能力矩阵（惰性、零副作用） ----------

def test_t2_i_ctor_abi4_lazy(monkeypatch):
    fake = _posix_env(monkeypatch, "6.7.0")
    sbx = hs.HardSandbox(ROOT)
    c = sbx.caps
    assert c["platform"] == "posix"
    assert c["active"] is True
    assert c["fs_enforced"] is True
    assert c["network_enforced"] is True
    assert c["abi_version"] == 4
    assert c["note"].startswith("Linux ≥6.7")
    assert sbx._posix_ready is False
    assert sbx._pre_exec is None
    assert sbx._libc is None
    assert fake.calls == []


def test_t2_ii_ctor_abi1(monkeypatch):
    _posix_env(monkeypatch, "5.13.0")
    c = hs.HardSandbox(ROOT).caps
    assert c["active"] is True
    assert c["fs_enforced"] is True
    assert c["network_enforced"] is True
    assert c["abi_version"] == 1
    assert c["note"].startswith("Linux 5.13–6.6")


def test_t2_iii_ctor_seccomp_only(monkeypatch):
    _posix_env(monkeypatch, "4.19.0")
    c = hs.HardSandbox(ROOT).caps
    assert c["active"] is True
    assert c["fs_enforced"] is False
    assert c["network_enforced"] is True
    assert c["abi_version"] is None
    assert c["note"].startswith("Linux 3.5–5.12")


def test_t2_iv_ctor_old_kernel_degrade(monkeypatch):
    _posix_env(monkeypatch, "3.4.0")
    c = hs.HardSandbox(ROOT).caps
    assert c["active"] is False
    assert c["note"] == "内核 < 3.5，无 seccomp BPF，降级 P4a 软语义"


def test_t2_v_ctor_non_linux_degrade(monkeypatch):
    _posix_env(monkeypatch, "23.0.0", sysname="Darwin")
    c = hs.HardSandbox(ROOT).caps
    assert c["active"] is False
    assert c["note"] == "当前平台 Darwin，降级 P4a 软语义"


def test_t2_vi_ctor_riscv_degrade(monkeypatch):
    _posix_env(monkeypatch, "6.7.0", machine="riscv64")
    c = hs.HardSandbox(ROOT).caps
    assert c["active"] is False
    assert c["note"] == "不支持架构 riscv64，降级 P4a 软语义"


def test_t2_vii_ctor_bad_release_degrade(monkeypatch):
    _posix_env(monkeypatch, "garbage")
    c = hs.HardSandbox(ROOT).caps
    assert c["active"] is False
    assert c["note"] == "无法解析内核版本，降级 P4a 软语义"


# ---------- T3: Windows 真机 Job attach（双 latch + 第二次 ""） ----------

def test_t3_win_real_attach_latch():
    sbx = hs.HardSandbox(ROOT)
    note = sbx.attach(SimpleNamespace(_handle=42))
    assert note == "" or "SetInformationJobObject 未生效" in note or "进程树收容未生效" in note
    assert sbx._job_limit_latched is True
    assert sbx._attach_failed is True
    assert sbx.attach(SimpleNamespace(_handle=42)) == ""


# ---------- T4: popen_kwargs 惰性装配 + preexec 序列 ----------

def test_t4_i_lazy_popen_kwargs(monkeypatch):
    fake = _posix_env(monkeypatch, "6.7.0")
    sbx = hs.HardSandbox(ROOT)
    assert sbx._posix_ready is False
    assert sbx._pre_exec is None
    kw = sbx.popen_kwargs()
    assert kw.get("preexec_fn") is not None
    assert sbx._posix_ready is True
    assert sbx._libc is fake
    kw2 = sbx.popen_kwargs()
    assert kw2["preexec_fn"] is kw["preexec_fn"]


def test_t4_ii_abi4_pre_exec(monkeypatch):
    fake = _posix_env(monkeypatch, "6.7.0")
    sbx = hs.HardSandbox(ROOT)
    sbx.popen_kwargs()
    fake.calls.clear()
    sbx._pre_exec()
    assert _kinds(fake.calls) == ["setsid", "prctl", "syscall", "syscall", "close"]
    assert _nrs(fake.calls) == [460, 461]


def test_t4_iii_abi1_pre_exec(monkeypatch):
    fake = _posix_env(monkeypatch, "5.13.0")
    sbx = hs.HardSandbox(ROOT)
    sbx.popen_kwargs()
    fake.calls.clear()
    sbx._pre_exec()
    assert _kinds(fake.calls) == ["setsid", "prctl", "syscall", "syscall", "close", "syscall"]
    assert _nrs(fake.calls) == [460, 461, 317]


def test_t4_iv_abi1_seccomp_buf(monkeypatch):
    _posix_env(monkeypatch, "5.13.0")
    sbx = hs.HardSandbox(ROOT)
    sbx.popen_kwargs()
    assert sbx._seccomp_nr == 317
    assert len(sbx._seccomp_prog_buf.raw) == 241   # 240 B program + 1 B NUL (create_string_buffer)


def test_t4_v_degraded_popen_empty(monkeypatch):
    _posix_env(monkeypatch, "3.4.0")
    sbx = hs.HardSandbox(ROOT)
    assert sbx.popen_kwargs() == {}
    assert sbx._posix_ready is False


# ---------- T5: before_execute 预判（P4a 复用，越界才产出 pre dict） ----------

def test_t5_before_execute(monkeypatch):
    _win_env(monkeypatch)
    root = ROOT if os.name == "nt" else "/proj"   # 跨平台安全：posix 下 normpath 走 /proj
    sbx = hs.HardSandbox(root)
    pre = sbx.before_execute("echo x > ../outside/file.txt")
    assert pre is not None
    assert pre["fragments"] == ["../outside/file.txt"]
    assert {"tier", "label", "fragments", "pre_states"} <= set(pre)
    assert "policy" not in pre
    assert "git_baseline" not in pre
    assert sbx.before_execute("echo hi > notes.txt") is None


# ---------- T6: after_execute 处置 + ledger（rule=hard-sandbox 由 sink 打标） ----------

def test_t6_a_after_execute_out_of_scope_ledger(monkeypatch):
    _win_env(monkeypatch)
    ledger = []
    sbx = hs.HardSandbox(ROOT, network_whitelist=("example.com",),
                          ledger_sink=ledger.append)
    pre = {"tier": "T3", "label": "x", "fragments": ["../outside/file.txt"],
           "pre_states": {}}
    out = sbx.after_execute("cmd", pre, "")
    assert out.startswith("\n[hard-sandbox]")
    lines = out.splitlines()
    assert "越界写检出（平台降级 P4a 软语义，仅标记不拦截）" in lines
    assert "  - ../outside/file.txt" in lines
    assert "network_whitelist=['example.com']（仅策略层记录，非 OS 层强制）" in lines
    assert len(ledger) == 1
    rec = ledger[0]
    assert {"tier", "cmd", "evidence", "active"} <= set(rec)
    assert rec["cmd"] == "cmd"
    assert rec["evidence"] is None     # pre_states={} → findings 恒 [] → evidence None
    assert rec["active"] is False


def test_t6_b_after_execute_attach_note_only(monkeypatch):
    _win_env(monkeypatch)
    ledger = []
    sbx = hs.HardSandbox(ROOT, ledger_sink=ledger.append)
    out = sbx.after_execute("cmd", None, "Job 收容注记")
    assert out == "\n[hard-sandbox] Job 收容注记"
    assert ledger == [{"tier": "N", "cmd": "", "evidence": "Job 收容注记", "active": False}]


# ---------- T7: Windows 能力矩阵 + 处置块组合 ----------

def test_t7_i_ctor_real_windows():
    sbx = hs.HardSandbox(ROOT)
    c = sbx.caps
    assert c["platform"] == "windows"
    assert c["active"] is True
    assert c["job_contained"] is True
    assert c["fs_enforced"] is False
    assert c["network_enforced"] is False
    assert c["abi_version"] is None


def test_t7_ii_after_execute_note_and_whitelist(monkeypatch):
    _win_env(monkeypatch)
    sbx = hs.HardSandbox(ROOT, network_whitelist=("example.com",))
    pre = {"tier": "T3", "label": "x", "fragments": ["../outside/file.txt"],
           "pre_states": {}}
    lines = sbx.after_execute("cmd", pre, "Job 注记").splitlines()
    assert "越界写检出（平台降级 P4a 软语义，仅标记不拦截）" in lines
    assert "  - ../outside/file.txt" in lines
    assert "network_whitelist=['example.com']（仅策略层记录，非 OS 层强制）" in lines
    assert "Job 注记" in lines


# ---------- T8: 降级一次性 / Win attach 87 降级 latch / Job 候选扫描 ----------

def test_t8_i_degraded_after_execute_once(monkeypatch):
    _posix_env(monkeypatch, "3.4.0")
    sbx = hs.HardSandbox(ROOT)
    out1 = sbx.after_execute("cmd", None, "")
    assert out1 == (
        "\n[hard-sandbox] 本平台硬沙箱已降级: 内核 < 3.5，无 seccomp BPF，"
        "降级 P4a 软语义（越界写未获 OS 层拦截，P4a 软承诺仍生效）"
    )
    assert sbx.after_execute("cmd", None, "") == ""


def test_t8_ii_win_attach_degrade_latch(monkeypatch):
    _win_env(monkeypatch)
    sbx = hs.HardSandbox(ROOT)
    note = sbx.attach(SimpleNamespace(_handle=42))
    assert note == "[hard-sandbox] Win32 错误 87，SetInformationJobObject 未生效（Job 收容降级）"
    assert sbx._job_limit_latched is True
    assert sbx._attach_failed is True
    assert sbx.attach(SimpleNamespace(_handle=42)) == ""


def test_t8_iii_job_limit_candidates(monkeypatch):
    monkeypatch.setattr(ctypes, "sizeof", lambda obj: 40, raising=False)
    assert hs._job_limit_candidates() == ((40, 0), (32, 0), (24, 0), (16, 0), (8, 0))
    monkeypatch.setattr(ctypes, "sizeof", lambda obj: 16, raising=False)
    assert hs._job_limit_candidates() == ((16, 0), (8, 0))


# 真机用例：CI ubuntu 自动 skip（=pass），不 xfail
test_t3_win_real_attach_latch = _skip_on_non_win(test_t3_win_real_attach_latch)
test_t7_i_ctor_real_windows = _skip_on_non_win(test_t7_i_ctor_real_windows)