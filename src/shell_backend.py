"""Windows 就绪的 LocalShellBackend 子类。

deepagents 的 LocalShellBackend 默认 inherit_env=False（子进程环境为空 dict），
导致 Windows 下 cmd 找不到 python/where/powershell 等任何程序；且 execute 硬编码
text=True 无 errors 参数，父进程开 UTF-8 模式时 GBK 控制台输出会 UnicodeDecodeError。

本子类：
1. 强制继承父进程环境（HITL 审批仍是唯一安全边界，环境继承不改变权限面）；
2. 解码容错：locale 编码 + errors="replace"，GBK 中文输出不再炸管道；
3. 虚拟前缀守卫：execute 收到 /workspace/ 等文件工具专用前缀时，执行前拦截并
   返回可行动的错误（cmd 会把 /workspace 当开关静默忽略，模型永远猜不到根因——
   0006 课原则：提示词是建议，代码才是边界）。
4. 多行拦截：Windows 下 shell 为 cmd，不支持多行命令（换行被静默截断，
   症状 = exit 0 但无输出）；execute 执行前预拦截并返回可行动指引
   （执行韧性四期四层防线第 1 层，详见 AGENTS.md）。
5. 进程树跟踪（gui15 条目7）：execute 改 Popen + _ACTIVE_PROCS 注册表；
   cancel/Esc 调 kill_active() 立即停掉整个进程树（Windows taskkill /T /F、POSIX killpg），
   对应 execute 返回 <killed> 结果 exit 130（独特标记，不再「等当前步骤跑完才停」）。
   #180：holder 记 owner（turn 所属会话 thread_id，经 jump_in_queue ContextVar）；
   kill_active(owner=tid) 按会话定界只杀本 thread 进程树，取消 A 不再连坐 B。
6. 软沙箱钩子（#121 P4a，src/soft_sandbox.py）：构造时可注入 SoftSandbox 实例；
   execute 执行前调 before_execute（预判越界路径片段，纯读零成本短路），执行后调
   after_execute（git porcelain 差 + 越界片段磁盘态对比），检出越界写疑似时仅往
   输出尾部追加 [soft-sandbox] 提示块并记 proxy ledger——不阻断、不改 exit_code
   （workspace-write 语义的「标记而非拦截」）。
7. virtual_mode=False 路径解析规则（#10「绝对路径按原样解析」契约，i252 根因修复 2026-12-19）：
   POSIX 下 deepagents 给相对写补的 / 仅重锚到 cwd（目标不存在且单组件 /foo 或父目录不存在）；
   父目录已存在的新文件绝对路径（/tmp/x/probe.txt 形态）与已存在绝对路径原样返回。
    详见 resolve_virtual_mode_false_path。
 8. #348 workdir 参数：execute 接受 workdir（显式参数 > ExecuteWorkdirMiddleware
    ContextVar > 项目根）；相对路径以项目根为基准，目录不存在/不是目录返回可行动
    错误（不静默回落项目根）。deepagents ExecuteSchema 无此字段，广告面在工具描述。
 9. #348 结构化超时：超时不再只回一句 Error——含超时上限/已运行秒数/已捕获输出
    尾部（exit 124 不变）。
10. #348 输出落盘：输出超 max_output_bytes 时全文落盘
    .jarvis/tool-output/<时间戳>-execute.log（清理保留最近 50 个，src/tool_output.py），
    结果只回尾部 50 行 + 全文路径 + 原始大小/总行数，模型可 read_file 按需读。
"""
from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from deepagents.backends.local_shell import DEFAULT_EXECUTE_TIMEOUT, LocalShellBackend
from deepagents.backends.protocol import ExecuteResponse

from src.tool_output import dump_tool_output, tool_output_dir

if TYPE_CHECKING:
    from src.hard_sandbox import HardSandbox
    from src.soft_sandbox import SoftSandbox


def _console_encoding() -> str | None:
    """Windows 控制台输出用系统 ANSI 码页（中文 Windows=GBK/mbcs），确定性解码。"""
    return "mbcs" if sys.platform == "win32" else None


_IS_WINDOWS = os.name == "nt"
# 测试 monkeypatch 目标：直接改本模块属性（见 tests/test_shell_backend.py）。
# _IS_POSIX：测试 monkeypatch 目标，同 _IS_WINDOWS（见 tests/test_shell_backend.py）。
_IS_POSIX = os.name == "posix"

# #348：结构化超时消息保留的输出尾部字节上限；输出超限时结果保留的尾部行数。
TIMEOUT_TAIL_BYTES = 4096
EXECUTE_OUTPUT_TAIL_LINES = 50


class _TrackedProc:
    """活跃 execute 进程句柄持有者（pid → holder，线程安全）。"""

    __slots__ = ("proc", "killed", "owner")

    def __init__(self, proc: subprocess.Popen, owner: str = "") -> None:
        self.proc = proc
        self.killed = False
        self.owner = owner


def _current_owner_key() -> str:
    """当前 execute 所属会话 owner（#180：kill_active(owner=…) 定界键）。

    函数内延迟导入 jump_in_queue（其顶层拖 langchain 依赖；shell_backend 是
    底层 shell 层，不新增顶层依赖）；turn 入口（streaming/scheduler）set 的
    ContextVar tid 经 Pregel copy_context 传进 pool 线程，execute 处读到即
    所属会话 thread_id。无 turn 上下文（未绑定/取不到）= ""（no-scope：
    仅全局 kill_active() 可停，不被会话 scoped kill 命中）。
    """
    try:
        from src.jump_in_queue import get_current_thread_id

        return get_current_thread_id() or ""
    except Exception:  # noqa: BLE001
        return ""


def _current_workdir() -> str | None:
    """ExecuteWorkdirMiddleware 为当前 execute 设置的 workdir（#348）。

    函数内延迟导入 execute_workdir（其顶层拖 langchain middleware 依赖；
    shell_backend 是底层 shell 层，与 _current_owner_key 同纪律）。无中间件
    上下文（直调/未挂载）= None → 用项目根。
    """
    try:
        from src.execute_workdir import workdir_context

        return workdir_context.get()
    except Exception:
        return None


_ACTIVE_PROCS: dict[int, _TrackedProc] = {}
_ACTIVE_LOCK = threading.Lock()


def _kill_tree(proc: subprocess.Popen) -> None:
    """停止进程树：Windows taskkill /T /F；POSIX killpg（Popen start_new_session 进程组）；兜底 proc.kill()。"""
    if proc.poll() is not None:
        return
    if _IS_WINDOWS:
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            check=False,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=10,
        )
        return
    if _IS_POSIX:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def kill_active(owner: str | None = None) -> int:
    """立即停止进行中的 execute 进程树（cancel/Esc 调用；gui15 条目7）。

    返回实际停止的进程数。被标记的 holder 由 holder.killed 识别，对应 execute
    返回 <killed> 结果 exit 130（独特标记，非 <no output>，NoProgressGuard/DoomLoop
    等结果级检测器不误判）。

    #180 owner 定界：None（裸调）= 停所有（旧全局语义，no-scope 进程兜底）；
    str = 只停 owner 相同的 holder（该会话 turn 注册的进程树），取消 thread A
    不再连坐 YOLO 后台回合 / sched-* 定时回合 / 其他会话的 execute。
    """
    with _ACTIVE_LOCK:
        victims: list[subprocess.Popen] = []
        for holder in _ACTIVE_PROCS.values():
            if owner is not None and holder.owner != owner:
                continue
            if holder.proc.poll() is None:
                holder.killed = True
                victims.append(holder.proc)
    for proc in victims:
        _kill_tree(proc)
    return len(victims)


def _posix_target_exists(key: str) -> bool:
    """POSIX 重锚定目标路径是否已存在（作 monkeypatch 目标，保证跨平台测试确定性）。"""
    return Path(key).exists()


def _posix_parent_exists(key: str) -> bool:
    """POSIX 重锚定目标路径的父目录是否存在（作 monkeypatch 目标，保证跨平台测试确定性）。"""
    return Path(key).parent.exists()


def resolve_virtual_mode_false_path(
    key: str,
    cwd: Path,
    *,
    is_posix: bool,
    target_exists: bool,
    parent_exists: bool = False,
) -> Path:
    """纯函数：把 virtual_mode=False 的文件工具 key 解析为真实磁盘路径。

    deepagents FilesystemMiddleware.validate_path 会把相对路径补前缀 / 再调 backend，
    故 POSIX 下模型 write_file('hello.txt') 到达 backend 是 write('/hello.txt')：
    - POSIX 且目标不存在、单组件（父 = 文件系统根，/hello.txt 形态）：视为补了 / 的相对写，
      重锚到 cwd（修非 root 用户 PermissionError 与 CI root 真写文件系统根的问题）；
    - POSIX 且目标不存在、父目录已存在（新文件 /tmp/x/probe.txt 形态）：原样返回
      （#10 契约：绝对路径按原样解析；i252 根因修复 2026-12-19）；
    - POSIX 且目标与父目录均不存在：重锚到 cwd（罕见 miss，接受）；
    - POSIX 且目标已存在：原样返回，不偷用户真实绝对路径；
    - Windows：无盘符 /foo 落 cwd（保持原行为）；跨盘符绝对路径原样返回。
    """
    p = Path(key)
    if p.is_absolute():
        if is_posix and not target_exists:
            if p.parent == Path("/") or not parent_exists:
                return (cwd / str(p).lstrip("/\\")).resolve()
            return p
        return p
    rel = str(p).lstrip("/\\")
    return (cwd / rel).resolve()


def _resolve_workdir(workdir: str, root: Path) -> tuple[str, str]:
    """解析 workdir 为存在目录：返回 (目录路径, "")；失败返回 ("", 错误消息)。

    相对路径以 root（项目根）为基准，绝对路径原样。目录不存在/不是目录 →
    可行动错误（原参数 + 解析后路径 + 基准说明），不静默回落项目根（#348 AC）。
    """
    p = Path(workdir)
    if not p.is_absolute():
        p = root / p
    try:
        p = p.resolve()
    except OSError:
        pass
    if not p.exists():
        virtual_hint = (
            "\n提示：shell 不认识 /workspace/ 等虚拟前缀——workdir 请用项目根相对路径"
            "（如 tmp/x）或真实磁盘路径。"
            if workdir.startswith("/")
            else ""
        )
        return "", (
            f"Error: workdir 目录不存在: {workdir!r}（解析为 {p}；相对路径以项目根 "
            f"{root} 为基准）。本次命令未执行——请先用 ls/glob 确认路径，"
            f"或省略 workdir 使用项目根。{virtual_hint}"
        )
    if not p.is_dir():
        return "", f"Error: workdir 不是目录: {p}——请传目录路径。"
    return str(p), ""


def _tail_bytes(s: str, n: int) -> str:
    """字节安全尾部 n 字节（不截断半个多字节字符）。"""
    return s.encode("utf-8", "replace")[-n:].decode("utf-8", "ignore")


def _combine_stream(out: str | None, err: str | None) -> str:
    """stdout + stderr（stderr 逐行加 [stderr] 前缀）；两者皆空 → ""。"""
    parts: list[str] = []
    if out:
        parts.append(out)
    if err:
        parts.extend(f"[stderr] {line}" for line in err.strip().split("\n"))
    return "\n".join(parts)


class InheritedEnvShellBackend(LocalShellBackend):
    """继承父进程环境的本地 shell backend（Windows 中文环境安全）。"""

    def __init__(
        self,
        root_dir: str | Any,
        *,
        virtual_mode: bool = True,
        timeout: int = DEFAULT_EXECUTE_TIMEOUT,
        max_output_bytes: int = 100_000,
        env: dict[str, str] | None = None,
        virtual_prefixes: tuple[str, ...] = (),
        prefix_map: dict[str, str] | None = None,
        soft_sandbox: SoftSandbox | None = None,
        hard_sandbox: HardSandbox | None = None,
    ) -> None:
        super().__init__(
            root_dir=root_dir,
            virtual_mode=virtual_mode,
            timeout=timeout,
            max_output_bytes=max_output_bytes,
            env=env,
            inherit_env=True,
        )
        self._virtual_prefixes = tuple(p.strip("/") for p in virtual_prefixes if p.strip("/"))
        # #04: 虚拟前缀 → 真实目录映射（key 形如 "/workspace/"），守卫报错指路用。
        self._prefix_map = dict(prefix_map or {})
        # (?<![:\w]) 排除 URL 路径段（https://x/workspace/）；
        # (?![\w]) 兼容无尾斜杠形式（dir /workspace、cd "/vault"）。
        alt = "|".join(re.escape(p) for p in self._virtual_prefixes) or r"(?!)"
        self._virtual_path_re = re.compile(rf"(?<![:\w])/(?:{alt})(?![\w])", re.IGNORECASE)
        # #121 P4a：软沙箱（越界写标记而非拦截）；None = 未启用（零开销）。
        self.soft_sandbox = soft_sandbox
        # #126 P4b：硬沙箱（OS 层拦截 best-effort）；None = 未启用（零开销）。
        self.hard_sandbox = hard_sandbox

    def _resolve_path(self, key: str) -> Path:
        """覆写 virtual_mode=False 的路径解析（规则见 resolve_virtual_mode_false_path）。

            POSIX：deepagents 补 / 的相对写，目标不存在（单组件或父目录不存在）时重锚到 cwd；
            已存在绝对路径与父目录已存在的新文件路径原样返回（#10 契约）。
            Windows：无盘符/相对路径行为不变；跨盘符绝对路径不受影响。
        """
        target_exists = _posix_target_exists(key) if _IS_POSIX else False
        parent_exists = _posix_parent_exists(key) if _IS_POSIX else False
        return resolve_virtual_mode_false_path(
            key,
            self.cwd,
            is_posix=_IS_POSIX,
            target_exists=target_exists,
            parent_exists=parent_exists,
        )

    def _virtual_prefix_error(self, command: str) -> ExecuteResponse | None:
        m = self._virtual_path_re.search(command)
        if not m:
            return None
        prefix = m.group(0)
        hint = ""
        root = self._prefix_map.get(prefix.rstrip("/") + "/")
        if root:
            hint = (
                f"\n虚拟前缀 {prefix}/ 对应真实目录：{root}——"
                "shell 里请改用项目根相对路径或真实路径，"
                f"{prefix}/ 前缀只用于文件工具（write_file/ls/read_file 等）。"
            )
        return ExecuteResponse(
            output=(
                f"Error: shell 命令包含文件工具专用的虚拟前缀 {prefix!r}——shell 不认识虚拟路径，"
                "cmd 会把它当开关参数静默忽略或报语法错误。\n"
                f"shell 的工作目录就是项目根（{self.cwd}）。请改用相对路径"
                "（如 tmp-javis-demo/xxx）或真实磁盘路径；/workspace/ 前缀只用于文件工具"
                f"（write_file/ls/read_file 等，会自动创建父目录）。{hint}"
            ),
            exit_code=1,
            truncated=False,
        )

    def execute(  # noqa: C901
        self,
        command: str,
        *,
        timeout: int | None = None,
        workdir: str | None = None,
    ) -> ExecuteResponse:
        if not command or not isinstance(command, str):
            return ExecuteResponse(
                output="Error: Command must be a non-empty string.",
                exit_code=1,
                truncated=False,
            )

        guard = self._virtual_prefix_error(command)
        if guard is not None:
            return guard

        if _IS_WINDOWS and "\n" in command:
            return ExecuteResponse(
                output=(
                    "错误：本机 shell 是 Windows cmd，不支持多行命令——命令中的换行被静默截断，"
                    "结果为 exit 0 且无输出（这是失败，不是成功）。请换方法：\n"
                    "1) 多行脚本：先用 write_file 落盘（如 tmp_read_docx.py），再单行执行：python tmp_read_docx.py\n"
                    "2) 多个操作：用 && 或 ; 链接成单行\n"
                    "3) python -c 只允许单行；需要多行请用方法 1"
                ),
                exit_code=1,
                truncated=False,
            )

        effective_timeout = timeout if timeout is not None else self._default_timeout
        if effective_timeout <= 0:
            msg = f"timeout must be positive, got {effective_timeout}"
            raise ValueError(msg)

        # #348：workdir 三级解析——显式参数 > ExecuteWorkdirMiddleware ContextVar
        # > 项目根。目录不存在/不是目录 → 可行动错误，不静默回落（AC）。
        wd_cwd = str(self.cwd)
        wd_raw = workdir if workdir is not None else _current_workdir()
        if wd_raw is not None:
            wd_cwd, wd_error = _resolve_workdir(wd_raw, self.cwd)
            if wd_error:
                return ExecuteResponse(output=wd_error, exit_code=1, truncated=False)

        # #121 P4a：执行前软沙箱预判（T0 纯读返回 None 零成本；不碰 git）。
        sandbox_pre = (
            self.soft_sandbox.before_execute(command)
            if self.soft_sandbox is not None
            else None
        )
        # #126 P4b：执行前硬沙箱预判（越界才产出 pre dict；POSIX preexec 材料就绪）。
        hard_sbx = self.hard_sandbox
        hard_pre = hard_sbx.before_execute(command) if hard_sbx is not None else None
        hard_pre_exec = (hard_sbx.popen_kwargs() or {}).get("preexec_fn") if hard_sbx is not None else None

        try:
            proc = subprocess.Popen(  # noqa: S603
                command,
                shell=True,  # Intentional: LLM-controlled shell execution
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding=_console_encoding(),
                errors="replace",  # GBK/UTF-8 混杂输出不炸管道（deepagents 未传此参）
                env=self._env,
                cwd=wd_cwd,  # #348：workdir 解析结果（缺省 = 项目根 self.cwd）
                start_new_session=(_IS_POSIX and hard_pre_exec is None),  # #126 P4b 硬沙箱 preexec 自调 setsid，与 start_new_session 互斥；Windows 为 no-op
                preexec_fn=hard_pre_exec,  # #126 P4b：POSIX 子进程侧 Landlock+seccomp；None=旧行为，Windows 上 Popen 忽略此参
            )
        except Exception as e:  # noqa: BLE001
            return ExecuteResponse(
                output=f"Error executing command ({type(e).__name__}): {e}",
                exit_code=1,
                truncated=False,
            )

        holder = _TrackedProc(proc, _current_owner_key())
        with _ACTIVE_LOCK:
            _ACTIVE_PROCS[holder.proc.pid] = holder
        # #126 P4b：Windows Job 进程树收容（惰性 SetInformationJobObject +
        # AssignProcessToJobObject）；POSIX/降级 → ""。失败注记一次性 latch。
        hard_attach_note = hard_sbx.attach(holder.proc) if hard_sbx is not None else ""
        timed_out = False
        t_start = time.monotonic()  # #348：结构化超时的已运行秒数
        try:
            try:
                out, err = holder.proc.communicate(timeout=effective_timeout)
            except subprocess.TimeoutExpired:
                _kill_tree(holder.proc)
                out, err = holder.proc.communicate()  # 停止后排空残余管道
                timed_out = True
        finally:
            with _ACTIVE_LOCK:
                _ACTIVE_PROCS.pop(holder.proc.pid, None)

        if timed_out:
            # #348：结构化超时——超时上限/已运行秒数/已捕获输出尾部（不再一句 Error）。
            elapsed = time.monotonic() - t_start
            advice = (
                "The command may be stuck or require more time."
                if timeout is not None
                else f"For long-running commands, raise the timeout parameter (default {effective_timeout}s)."
            )
            msg = (
                f"[timeout] Command timed out (timed out): timeout={effective_timeout}s, "
                f"elapsed≈{elapsed:.1f}s, process tree killed, exit code 124. {advice}"
            )
            combined = _combine_stream(out, err)
            if combined:
                tail = _tail_bytes(combined, TIMEOUT_TAIL_BYTES)
                msg += f"\nCaptured output tail (last {TIMEOUT_TAIL_BYTES} bytes):\n{tail}"
            return ExecuteResponse(output=msg, exit_code=124, truncated=False)

        if holder.killed:
            return ExecuteResponse(
                output=(
                    f"<killed> 用户已取消执行（pid={holder.proc.pid}，进程树已停止）；"
                    "当前步骤已终止，后续步骤已跳过。请基于用户最新输入继续。"
                ),
                exit_code=130,
                truncated=False,
            )

        output = _combine_stream(out, err) or "<no output>"

        truncated = False
        if len(output) > self._max_output_bytes:
            # #348：输出超限——全文落盘 .jarvis/tool-output/，结果只回尾部 N 行 +
            # 全文路径 + 原始大小/总行数（清理策略保留最近 50 个，src/tool_output.py）。
            dump_path = dump_tool_output(tool_output_dir(self.cwd), "execute", output)
            lines = output.splitlines()
            tail = "\n".join(lines[-EXECUTE_OUTPUT_TAIL_LINES:])
            note = (
                f"\n\n[output 超限] 总 {len(output)} 字符 / {len(lines)} 行，"
                f"超过上限 {self._max_output_bytes}，仅保留最后 {EXECUTE_OUTPUT_TAIL_LINES} 行。"
            )
            if dump_path is not None:
                note += f"\n全文已落盘：{dump_path}——用 read_file 按需读（offset/limit 分页）。"
            else:
                note += "\n落盘失败（目录不可写），仅尾部可用。"
            output = tail + note
            truncated = True

        if holder.proc.returncode != 0:
            output = f"{output.rstrip()}\n\nExit code: {holder.proc.returncode}"

        # #121 P4a：执行后软沙箱检出（仅提示 + ledger；124/130/Popen 失败早退路径不检）。
        if self.soft_sandbox is not None:
            advisory = self.soft_sandbox.after_execute(command, sandbox_pre)
            if advisory:
                output = output + advisory
        # #126 P4b：执行后硬沙箱处置（OS 层拦截/降级标记 + ledger rule=hard-sandbox；
        # Popen 失败早退路径不附，与软沙箱同纪律）。
        if hard_sbx is not None:
            hnote = hard_sbx.after_execute(command, hard_pre, hard_attach_note)
            if hnote:
                output = output + hnote

        return ExecuteResponse(
            output=output,
            exit_code=holder.proc.returncode,
            truncated=truncated,
        )


__all__ = ["InheritedEnvShellBackend", "kill_active", "resolve_virtual_mode_false_path"]
