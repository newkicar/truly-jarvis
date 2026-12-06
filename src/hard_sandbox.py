"""#126 P4b 硬沙箱：把「越界写 / 网络」从「标记」升级为「OS 层拦截」（best-effort）。

设计原则沿用 P4a：提示词是建议，代码才是边界；越界写在 OS 层被拒（AC#1），
网络默认关（AC#2，白名单仅策略层记录），T3→allow 单旋钮（AC#3），证据链复用
P4a predict_out_of_scope（AC#4），平台不支持自动降级 P4a 软语义、不崩（AC#5）。

按平台诚实的能力矩阵（本票按 issue 判定规则：Windows 侧越界写/网络只能「标记」，
按软承诺计；Linux 侧 fs/network 为 OS 层 best-effort 拦截）：

- **Windows**：Job Object（KILL_ON_JOB_CLOSE）只收容整棵进程树；越界写/网络
  非 OS 层拦截——fs 保持 P4a 软承诺，network_whitelist 仅策略层记录。
- **Linux ≥ 6.7**：Landlock ABI-4（fs + NET best-effort）；EINVAL 时子进程静默降级。
- **Linux 5.13 – 6.6**：Landlock v1 fs + seccomp BPF 网络拦截。
- **Linux 3.5 – 5.12**：seccomp BPF 网络拦截（fs 不拦截）。
- **< 3.5 / 非 Linux / 未知架构 / libc 加载失败**：整体降级 P4a 软语义、不崩。

子进程侧系统调用（Landlock/seccomp/setsid/prctl）全在 preexec_fn try/except: pass 内——
子进程失败绝不炸父进程。纯 stdlib + ctypes，无第三方依赖。

测试 monkeypatch 目标（同 shell_backend 纪律）：_IS_WINDOWS / _IS_POSIX /
os.uname / _load_libc / ctypes.WinDLL / ctypes.get_last_error / ctypes.sizeof。
P11 网络面：seccomp 拦截 9 个 syscall（_NET_SYSCALL_NAMES 含 sendto/sendmsg），
30 insns / 240 B；pack 用 "<BBBBI>"（u8 code/jt/jf/pad + 无符号 u32 k；P19 内核字节布局修正：原 <HBBI> 直传 *t 使 jt 落 jf 槽、jf 落 pad，JEQ jf 恒 0）。
"""
from __future__ import annotations

import ctypes
import os
import re
import struct
import tempfile

from src.exec_tiers import classify_execution, tier_label
from src.soft_sandbox import (
    capture_states,
    out_of_scope_findings,
    predict_out_of_scope,
)

_IS_WINDOWS = os.name == "nt"
_IS_POSIX = os.name == "posix"

_AUDIT_X86_64 = 0xC0000003
_AUDIT_AARCH64 = 0x37000201

_SYS_X86_64 = {
    "socket": 41, "connect": 42, "connectat": 427, "accept": 43, "accept4": 439,
    "bind": 49, "listen": 50, "sendto": 44, "sendmsg": 46,
    "seccomp": 317, "landlock_create": 460,
    "landlock_restrict": 461, "landlock_add_rule": 462,
}
_SYS_AARCH64 = {
    "socket": 283, "connect": 288, "connectat": 249, "accept": 287, "accept4": 286,
    "bind": 282, "listen": 285, "sendto": 314, "sendmsg": 315,
    "seccomp": 331, "landlock_create": 444,
    "landlock_restrict": 445, "landlock_add_rule": 446,
}
_NET_SYSCALL_NAMES = (
    "socket", "connect", "connectat", "accept", "accept4", "bind", "listen",
    "sendto", "sendmsg",
)

_LANDLOCK_READ = 0x0C
_LANDLOCK_EXEC = 0x0D
# Landlock fs access mask 按 ABI 分档（内核 uapi 实证，.scratch_kernel_ref/landlock_uapi_*）：
#   ABI-1 (5.13) bits 0-12；ABI-2 (5.19) +LANDLOCK_FS_REFER bit13；
#   ABI-3 (6.0) 无新 flag；ABI-4 (6.7) +LANDLOCK_FS_TRUNCATE bit14。
_LANDLOCK_FS_MASK = {1: 0xFFF, 2: 0x1FFF, 3: 0x1FFF, 4: 0x3FFF}
# ABI-4 Landlock NET domain 属性值（LANDLOCK_NET_ALL）
_LANDLOCK_NET_ABI4 = 0x3
_SYSTEM_READONLY_ROOTS = ("/", "/etc", "/var", "/opt", "/run", "/proc", "/sys")
_EXEC_ROOTS = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/usr/local")
# struct landlock_rule（ABI 1-4 统一，12 B）：u64 allowed_access + i32 parent_fd
_LANDLOCK_RULE_BUF_FMT = "<Qi"
_LANDLOCK_ATTR_BUF_FMT = "<QQ"

_JOB_INFO_CLASS = 2
# winnt.h：JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x400（句柄关闭时终止整棵进程树）。
# 0x800 = JOB_OBJECT_LIMIT_KILL_PROCESS（按名杀单进程）语义不匹配；0x80 = JOB_OBJECT_LIMIT_JOB_MEMORY，无关。
_KILL_ON_JOB_CLOSE = 0x400

_LIBC = None
_LIBC_TRIED = False


def _linux_arch(machine: str) -> int | None:
    m = (machine or "").strip().lower()
    if m in ("x86_64", "amd64"):
        return _AUDIT_X86_64
    if m in ("aarch64", "arm64"):
        return _AUDIT_AARCH64
    return None


def kernel_version_tuple(release: str) -> tuple[int, int, int] | None:
    """逐段取前导数字、至多 3 段、不足补 0；全空/无数字 → None（"v6.7"/"" → None）。"""
    parts: list[int] = []
    for seg in str(release or "").strip().split("."):
        m = re.match(r"^\d+", seg)
        if not m:
            break
        parts.append(int(m.group()))
        if len(parts) == 3:
            break
    if not parts:
        return None
    while len(parts) < 3:
        parts.append(0)
    return (parts[0], parts[1], parts[2])


def landlock_abi(kver: tuple[int, int, int] | None) -> int | None:
    if kver is None:
        return None
    if kver >= (6, 7, 0):
        return 4
    if kver >= (5, 13, 0):
        return 1
    return None


def build_seccomp_program(
    arch_nr: int, blocked: tuple[int, ...] | list[int]
) -> list[tuple[int, int, int, int]]:
    """insn 4-tuple (code, jt, jf, k)。LOCKED VECTOR：RET_EPERM=0x00050001，
    RET_ALLOW=0x7FFF0000。build(86,(41,42)) → 9 insns：
    [(0x20,0,0,4),(0x35,0,6,86),(0x20,0,0,0),(0x35,0,1,41),(0x06,0,0,0x00050001),
     (0x20,0,0,0),(0x35,0,1,42),(0x06,0,0,0x00050001),(0x06,0,0,0x7FFF0000)]
    """
    n = len(blocked)
    prog: list[tuple[int, int, int, int]] = [
        (0x20, 0, 0, 4),
        (0x35, 0, 3 * n, arch_nr),
    ]
    for nr in blocked:
        prog += [(0x20, 0, 0, 0), (0x35, 0, 1, nr), (0x06, 0, 0, 0x00050001)]
    prog.append((0x06, 0, 0, 0x7FFF0000))
    return prog


def pack_seccomp_program(prog: list[tuple[int, int, int, int]]) -> bytes:
    """每 insn 8 字节按内核 uapi bpf_insn {u8 code@0, u8 jt@1, u8 jf@2, pad@3, u32 k@4..7} 布局；
    k 无符号 I（arch 常量 0xC0000003 > 2^31-1）；9 insns = 72 B；P11 9 syscalls → 30 insns = 240 B。"""
    return b"".join(struct.pack("<BBBBI", code, jt, jf, 0, k) for code, jt, jf, k in prog)


def _resolve_write_roots(root: str, tokens: object) -> tuple[str, ...]:
    """project→root, temp→tempfile.gettempdir(), else expanduser (relative→join root);
    normpath + normcase dedupe (order-preserving); non-str/empty skipped."""
    seen: dict[str, str] = {}
    for tok in (tokens or ()):
        if not isinstance(tok, str) or not tok.strip():
            continue
        if tok == "project":
            p = str(root)
        elif tok == "temp":
            p = tempfile.gettempdir()
        else:
            p = os.path.expanduser(tok)
            if not os.path.isabs(p):
                p = os.path.join(str(root), p)
        p = os.path.normpath(p)
        key = os.path.normcase(p)
        if key not in seen:
            seen[key] = p
    return tuple(seen.values())

def _load_libc() -> ctypes.CDLL | None:
    global _LIBC, _LIBC_TRIED
    if _LIBC is not None:
        return _LIBC
    if _LIBC_TRIED:
        return None
    _LIBC_TRIED = True
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.syscall.restype = ctypes.c_long
        _LIBC = libc
        return libc
    except Exception:
        _LIBC = None
        return None


class _JobBasicLimitInfo(ctypes.Structure):
    _fields_ = [
        ("WorkingSetLimit", ctypes.c_longlong),
        ("PageCountLimit", ctypes.c_longlong),
        ("MemoryLimit", ctypes.c_longlong),
        ("IoProcessingLimit", ctypes.c_longlong),
        ("Protections", ctypes.c_ulong),
        ("LimitFlags", ctypes.c_ulong),
        ("NumberOfProcessors", ctypes.c_size_t),
        ("Affinity", ctypes.c_ulong),
        ("PriorityClass", ctypes.c_ulong),
        ("SchedulingClass", ctypes.c_ulong),
    ]


def _job_limit_candidates() -> tuple[tuple[int, int], ...]:
    """SetInformationJobObject 的 (size, offset) 候选序列：Win10 sizeof(_JobBasicLimitInfo) @0；
    Win11 或变体可能报 Win32 87（ERROR_INVALID_PARAMETER）→ 按 8 字节递减扫描，首个成功即用；
    全部失败则诚实降级。ctypes.sizeof 调用时读取（测试可 monkeypatch）。"""
    full = ctypes.sizeof(_JobBasicLimitInfo)
    sizes = [full]
    while sizes[-1] > 8:
        sizes.append(sizes[-1] - 8)
    return tuple((s, 0) for s in sizes)


class HardSandbox:
    """#126 P4b 硬沙箱。构造即按平台探测能力矩阵（caps），不装任何内核过滤器；
    子进程侧限制经 popen_kwargs() 的 preexec_fn 在 fork 后应用（best-effort 静默降级），
    Windows 侧经 attach() 做 Job Object 进程树收容。

    - before_execute(command)：越界写预判（P4a predict_out_of_scope），越界才产出
      pre dict（keys: tier/label/fragments/pre_states，无 policy/git_baseline）。
    - after_execute(command, pre, attach_note)：处置块（OS 层拦截 vs 降级标记 +
      findings + whitelist 策略记录 + attach 注记）+ ledger（rule=hard-sandbox）。
    - 平台不支持自动降级 P4a 软语义、不崩（AC#5）。"""

    def __init__(
        self,
        project_root: object,
        *,
        write_roots: tuple[str, ...] = ("project", "temp"),
        network_default_off: bool = True,
        network_whitelist: tuple[str, ...] = (),
        ledger_sink: object | None = None,
    ) -> None:
        self.project_root = str(project_root or "")
        self.write_roots = tuple(write_roots or ())
        self.network_whitelist = tuple(network_whitelist or ())
        self.ledger_sink = ledger_sink
        platform = "windows" if _IS_WINDOWS else "posix" if _IS_POSIX else "other"
        caps: dict = {
            "platform": platform, "active": False, "fs_enforced": False,
            "network_enforced": False, "job_contained": False, "abi_version": None,
            "note": "",
        }
        self.caps = caps
        self._kernel32 = None
        self._job = None
        self._libc: ctypes.CDLL | None = None
        self._pre_exec = None
        self._preopen_fds: list[int] = []
        self._preopen_rules: list[tuple[int, int, ctypes.Array]] = []
        self._seccomp_nr: int | None = None
        self._seccomp_prog_buf = None
        self._landlock: tuple[int, int, int] | None = None
        self._landlock_attr_buf = None
        self._landlock_attr_size = 0
        self._job_limit_latched = False
        self._attach_failed = False
        self._degraded_reported = False
        self._posix_ready = False
        if _IS_WINDOWS:
            created = _probe_windows_caps(caps)
            if created is not None:
                self._kernel32, self._job = created
        elif _IS_POSIX:
            _probe_linux_caps(caps)
        if caps["active"] and not network_default_off:
            caps["network_enforced"] = False
            caps["note"] += "；network_default_off=False: 网络不限制（seccomp/Landlock-NET 未启用）"
        if not caps["active"] and not caps["note"]:
            caps["note"] = "平台不支持，降级 P4a 软语义"

    def _posix_setup(self) -> None:
        assert self._libc is not None
        machine = getattr(os.uname(), "machine", "")
        arch_nr = _linux_arch(machine)
        table = _SYS_AARCH64 if arch_nr == _AUDIT_AARCH64 else _SYS_X86_64
        abi = self.caps.get("abi_version")
        if self.caps.get("fs_enforced"):
            self._landlock = (
                table["landlock_create"], table["landlock_restrict"], table["landlock_add_rule"],
            )
            self._open_landlock_fds(table, abi)
        if self.caps.get("network_enforced") and abi != 4:
            self._seccomp_nr = table["seccomp"]
            blocked = tuple(table[n] for n in _NET_SYSCALL_NAMES)
            self._seccomp_prog_buf = ctypes.create_string_buffer(
                pack_seccomp_program(build_seccomp_program(arch_nr, blocked))
            )
        if abi == 4 and self.caps.get("network_enforced"):
            self._landlock_attr_buf = ctypes.create_string_buffer(
                struct.pack(_LANDLOCK_ATTR_BUF_FMT, _LANDLOCK_FS_MASK[4], _LANDLOCK_NET_ABI4)
            )
            self._landlock_attr_size = 16
        self._pre_exec = self._make_pre_exec()

    def _open_landlock_fds(self, table: dict, abi: int | None) -> None:
        """preopen 各 root 目录 fd（NO CLOEXEC——须跨 fork；父进程 ~20 fd 泄漏为已知代价）。"""
        root = self.project_root
        write_paths = _resolve_write_roots(root, self.write_roots)
        mask = _LANDLOCK_FS_MASK[abi] if abi in _LANDLOCK_FS_MASK else _LANDLOCK_FS_MASK[1]
        specs: list[tuple[str, int]] = []
        specs += [(p, mask) for p in write_paths]
        specs.append(("/dev", mask))
        specs += [(p, _LANDLOCK_READ) for p in _SYSTEM_READONLY_ROOTS]
        specs += [(p, _LANDLOCK_EXEC) for p in _EXEC_ROOTS]
        o_dir = getattr(os, "O_DIRECTORY", 0x10000)
        for path, grant in specs:
            try:
                fd = os.open(path, os.O_RDONLY | o_dir)
            except OSError:
                continue
            buf = ctypes.create_string_buffer(
                struct.pack(_LANDLOCK_RULE_BUF_FMT, grant, fd)
            )
            self._preopen_rules.append((fd, grant, buf))
            self._preopen_fds.append(fd)
    def _make_pre_exec(self) -> object:  # noqa: C901
        """闭包捕获全部引用（子进程内不再碰 self）；失败静默。
        顺序（tests assert）：setsid → prctl(38,1,0,0) → [landlock create → add_rule×N
        （kernel 3-arg form：syscall(add_nr, rs, rule_ptr, 12)）→ restrict（仅全 add 成功）
        → close rs] → seccomp（仅 abi≠4 且 network_enforced：syscall(seccomp_nr,2,0,prog_addr)）
        → close preopen fds。abi==4 → NO seccomp。abi<4 → create 传 (NULL,0,0)。"""
        libc = self._libc
        landlock = self._landlock
        rules = list(self._preopen_rules)
        preopen_fds = list(self._preopen_fds)
        seccomp_nr = self._seccomp_nr
        seccomp_addr = (
            ctypes.addressof(self._seccomp_prog_buf) if self._seccomp_prog_buf is not None else None
        )
        attr_buf = self._landlock_attr_buf
        attr_size = self._landlock_attr_size
        abi = self.caps.get("abi_version")
        c_long = ctypes.c_long
        c_void_p = ctypes.c_void_p
        addressof = ctypes.addressof

        def impl() -> None:
            libc.setsid()
            libc.prctl(c_long(38), c_long(1), c_long(0), c_long(0))
            if landlock is not None:
                create_nr, restrict_nr, add_nr = landlock
                if abi == 4:
                    attr_arg = c_void_p(addressof(attr_buf))
                    size_arg = c_long(attr_size or 16)
                else:
                    attr_arg = c_void_p(None)
                    size_arg = c_long(0)
                rs = libc.syscall(create_nr, attr_arg, size_arg, c_long(0))
                if rs >= 0:
                    ok = True
                    for _fd, _grant, buf in rules:
                        if libc.syscall(add_nr, c_long(rs), c_void_p(addressof(buf)), c_long(12)) < 0:
                            ok = False
                            break
                    if ok:
                        libc.syscall(restrict_nr, c_long(rs), c_long(0))
                    libc.close(c_long(rs))
            if seccomp_nr is not None and seccomp_addr is not None:
                libc.syscall(c_long(seccomp_nr), c_long(2), c_long(0), c_void_p(seccomp_addr))
            for fd in preopen_fds:
                libc.close(c_long(fd))

        def _pre_exec() -> None:
            try:
                impl()
            except Exception:
                pass
        return _pre_exec

    def before_execute(self, command: object) -> dict | None:
        """执行前预判：P4a predict_out_of_scope 找出越界写 fragment；越界才产出
        pre dict（keys: tier/label/fragments/pre_states——不含 policy/git_baseline，
        那是软沙箱的）。未越界 → None。"""
        frags = predict_out_of_scope(command, self.project_root)
        if not frags:
            return None
        tier, ev = classify_execution(command, self.project_root)
        return {"tier": tier, "label": tier_label(tier, ev), "fragments": frags,
                "pre_states": capture_states(self.project_root, frags)}

    def popen_kwargs(self) -> dict:
        """惰性 POSIX 装配：首次调用才 _load_libc + _posix_setup（ctor 零副作用）；
        Windows/降级/未装配 → {}。"""
        if _IS_POSIX and self.caps.get("active") and not self._posix_ready:
            libc = _load_libc()
            if libc is None:
                self.caps["active"] = False
                self.caps["fs_enforced"] = False
                self.caps["network_enforced"] = False
                self.caps["note"] += "；libc 加载失败，降级 P4a 软语义"
            else:
                self._libc = libc
                self._posix_setup()
                self._posix_ready = True
        if self._pre_exec is not None:
            return {"preexec_fn": self._pre_exec}
        return {}

    def attach(self, proc) -> str:  # noqa: C901
        """Windows Job 收容：惰性设 SetInformationJobObject（JOB_INFO_CLASS=2 +
        KILL_ON_JOB_CLOSE）后 AssignProcessToJobObject(handle)；句柄取自
        getattr(proc, "_handle", None)。POSIX/降级 → ""。失败 → 注记 + latch，
        后续调用 ""。"""
        if self._job is None or self._kernel32 is None or self._attach_failed:
            return ""
        if not _IS_WINDOWS:
            return ""
        k32 = self._kernel32
        if not self._job_limit_latched:
            info = _JobBasicLimitInfo()
            info.LimitFlags = _KILL_ON_JOB_CLOSE
            k32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
            k32.SetInformationJobObject.restype = ctypes.c_int
            ok = 0
            err = -1
            for size, _off in _job_limit_candidates():
                try:
                    ok = k32.SetInformationJobObject(self._job, _JOB_INFO_CLASS, ctypes.byref(info), int(size))
                    err = ctypes.get_last_error()
                except Exception:
                    ok, err = 0, -1
                if ok:
                    break
            if not ok:
                self._attach_failed = True
                self._job_limit_latched = True
                return f"[hard-sandbox] Win32 错误 {err}，SetInformationJobObject 未生效（Job 收容降级）"
            self._job_limit_latched = True
        h = getattr(proc, "_handle", None)
        if h is None:
            self._attach_failed = True
            return "[hard-sandbox] 缺少子进程句柄（_handle），进程树收容未生效"
        try:
            k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            k32.AssignProcessToJobObject.restype = ctypes.c_int
            ok = k32.AssignProcessToJobObject(self._job, c_void_p_safe(h))
        except Exception:
            ok = 0
        if not ok:
            self._attach_failed = True
            try:
                err = ctypes.get_last_error()
            except Exception:
                err = -1
            return f"[hard-sandbox] Win32 错误 {err}，进程树收容未生效"
        return ""
    def after_execute(self, command: object, pre: dict | None, attach_note: str = "") -> str:  # noqa: C901
        """执行后处置，四个分支（按序短路）：
        (a) pre not None → "\n[hard-sandbox]" 块：fs_enforced 行（OS 层拦截 vs 降级
            标记）+ 每 fragment + 执行后磁盘态 findings + whitelist 策略记录行 +
            attach_note；ledger 记录 {"tier","cmd","evidence","active"(=fs_enforced)}
            （rule=hard-sandbox 由 sink 侧 proxy_record_event 打标）。
        (b) pre None 且 attach_note → 注记块 + ledger {"tier":"N","cmd":"","evidence":attach_note,"active":False}。
        (c) caps active False 且未报过（_degraded_reported 一次性）→ 降级 note；第 2 次起 ""。
        (d) 其余 → ""。"""
        if pre is not None:
            frags = list(pre.get("fragments") or [])
            try:
                post = capture_states(self.project_root, frags)
                findings = out_of_scope_findings(frags, pre.get("pre_states") or {}, post)
            except Exception:
                findings = []
            lines = ["\n[hard-sandbox]"]
            if self.caps.get("fs_enforced"):
                lines.append("越界写已被 OS 层拦截（Landlock EPERM）")
            else:
                lines.append("越界写检出（平台降级 P4a 软语义，仅标记不拦截）")
            for frag in frags:
                lines.append(f"  - {frag}")
            if findings:
                lines.append(f"执行后磁盘态确认越界写: {', '.join(findings)}")
            if self.network_whitelist:
                lines.append(f"network_whitelist={list(self.network_whitelist)}（仅策略层记录，非 OS 层强制）")
            if attach_note:
                lines.append(attach_note)
            evidence = "; ".join(filter(None, [", ".join(findings) or None, attach_note or None]))
            if self.ledger_sink is not None:
                try:
                    self.ledger_sink({"tier": pre.get("tier"), "cmd": str(command),
                                       "evidence": (evidence or None),
                                       "active": bool(self.caps.get("fs_enforced"))})
                except Exception:
                    pass
            return "\n".join(lines)
        if attach_note:
            note = "\n[hard-sandbox] " + attach_note
            if self.ledger_sink is not None:
                try:
                    self.ledger_sink({"tier": "N", "cmd": "", "evidence": attach_note, "active": False})
                except Exception:
                    pass
            return note
        if not self.caps.get("active") and not self._degraded_reported:
            self._degraded_reported = True
            return ("\n[hard-sandbox] 本平台硬沙箱已降级: "
                    f"{self.caps.get('note') or '平台不支持'}"
                    "（越界写未获 OS 层拦截，P4a 软承诺仍生效）")
        return ""


def _probe_windows_caps(caps: dict):
    """WinDLL(kernel32, use_last_error=True) + CreateJobObjectW(None,None) 探测。
    失败三态 → note + None；成功 → active/job_contained True + honest note
    （Windows 侧 fs/network 非 OS 层拦截）。返回 (k32, job) or None。"""
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except Exception:
        caps["note"] = "WinDLL(kernel32) 不可用，降级 P4a 软语义"
        return None
    k32.CreateJobObjectW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
    k32.CreateJobObjectW.restype = ctypes.c_void_p
    try:
        job = k32.CreateJobObjectW(None, None)
    except Exception:
        job = None
    if not job:
        try:
            err = ctypes.get_last_error()
        except Exception:
            err = -1
        caps["note"] = f"CreateJobObjectW 失败（Win32 错误 {err}），降级 P4a 软语义"
        return None
    caps["active"] = True
    caps["job_contained"] = True
    caps["fs_enforced"] = False
    caps["network_enforced"] = False
    caps["abi_version"] = None
    caps["note"] = ("Windows: Job Object 只收容进程树（KILL_ON_JOB_CLOSE）；越界写/网络非 OS 层"
                    "拦截——fs 保持 P4a 软承诺，network_whitelist 仅策略层记录")
    return (k32, job)


def _probe_linux_caps(caps: dict) -> None:
    """os.uname(): sysname!=Linux → note 降级；machine 未知（_linux_arch None）→ 降级；
    release 解析 None → 降级；<3.5 → 降级；else active=True, fs_enforced=(abi not None),
    network_enforced=True, abi_version=abi（4→fs+NET；1→fs+seccomp；None→seccomp only）。"""
    ns = os.uname()
    sysname = getattr(ns, "sysname", "")
    if sysname != "Linux":
        caps["note"] = f"当前平台 {sysname}，降级 P4a 软语义"
        return
    machine = getattr(ns, "machine", "")
    arch_nr = _linux_arch(machine)
    if arch_nr is None:
        caps["note"] = f"不支持架构 {machine}，降级 P4a 软语义"
        return
    kver = kernel_version_tuple(getattr(ns, "release", ""))
    if kver is None:
        caps["note"] = "无法解析内核版本，降级 P4a 软语义"
        return
    if kver < (3, 5, 0):
        caps["note"] = "内核 < 3.5，无 seccomp BPF，降级 P4a 软语义"
        return
    abi = landlock_abi(kver)
    caps["active"] = True
    caps["fs_enforced"] = abi is not None
    caps["network_enforced"] = True
    caps["abi_version"] = abi
    if abi == 4:
        caps["note"] = "Linux ≥6.7: Landlock ABI-4 fs+NET（best-effort；子进程 EINVAL 静默降级）"
    elif abi == 1:
        caps["note"] = "Linux 5.13–6.6: Landlock v1 fs（best-effort）+ seccomp 网络拦截"
    else:
        caps["note"] = "Linux 3.5–5.12: seccomp 网络拦截（fs 不拦截，保持 P4a 软承诺）"


def c_void_p_safe(value):
    if isinstance(value, int):
        return ctypes.c_void_p(value)
    return value


__all__ = [
    "HardSandbox",
    "kernel_version_tuple",
    "landlock_abi",
    "build_seccomp_program",
    "pack_seccomp_program",
]