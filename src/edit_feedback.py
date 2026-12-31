"""#357: 编辑后自动格式化 + 单文件检查反馈（edit feedback）。

问题（对标 OpenCode formatter 体系）：小模型改完文件，缩进错、括号没闭合、
import 顺序乱，要等它自己想起来跑测试才暴露，中间已经叠了好几步错误。
OpenCode 改完文件自动格式化（packages/core/src/formatter/builtins.ts 按语言
注册格式化器）。本模块补齐该缺口：

- **触发面**（wrap_tool_call，按工具名观察，#359 nested_instructions 同款纪律）：
  edit_file/write_file **实际执行成功**（成功串前缀匹配：Successfully edited /
  Updated file）后，对被改文件跑反馈管线，结果以「[自动检查]」独立小节附在
  工具返回值尾部；Error:/No change:（no-op）/error status/未知形态一律不给
  反馈。发现与检查失败绝不影响工具执行（原 result 原样返回）。
- **Python 管线**：`ruff format <file>`（前后字节比较判定「已自动格式化」）→
  `ruff check <file> --output-format json --no-cache`（前 N 条诊断：行号 +
  规则码 + 一句话，N = execution.edit_feedback_max 缺省 10）+「请先修这些再
  继续」提示；无问题 → 一行「ruff 检查通过。」（正反馈，缺省附）。语法错误
  （format exit=2、文件不改）仍走 check 阶段，报 invalid-syntax 诊断。
- **禁令（issue #357 不要做）**：不因检查不通过回滚编辑或把工具结果标失败
  （反馈是信息不是门禁，模型自己决定怎么修）；不自动修复（只 format，绝不
  `ruff check --fix`）；不对 vault 路径跑格式化；格式化只作用于本次被改的
  单个文件，禁止全仓格式化。
- **其他语言**：EXT_LANGUAGE 注册表预留「扩展名 → 语言管线」映射，本期只内置
  python；未注册扩展名 = 无反馈（注册表结构为后续 .ts/.go 等命令模板留位）。
- **跳过纪律**：ruff 不可用 / 子进程超时（缺省 10s，subprocess timeout 不用
  sleep 轮询）/ 输出不可解析 / 文件不可读 → 静默跳过 + 日志留痕，不阻塞编辑。
- **配置开关**：jarvis.json `execution.edit_feedback`（缺省 true）/
  `execution.edit_feedback_max`（缺省 10）；off = agent.py 不 prepared 该键 =
  注册表槽跳过 = 行为与现状完全一致。

接线：middleware_stack 注册表 edit_feedback 槽（doom_loop 之外、truncation 之
内——反馈行尾附在成功结果尾部，须经 TruncationGuard 完整放行不被截断；被熔断
拦截的结果不经本层）。仅主代理（成员冻结，子代理不挂）。无状态（config 构造
后不变）→ 单实例共享。Windows 子进程编码 utf-8/errors=replace（shell_backend
同款纪律）+ CREATE_NO_WINDOW（GUI 无控制台闪烁）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import subprocess
import sys
from pathlib import Path

from langchain.agents.middleware import AgentMiddleware

from src.nested_instructions import _apply_virtual_prefix, build_prefix_map
from src.tool_call import arg_value, tool_call_view

__all__ = [
    "DEFAULT_MAX_DIAGNOSTICS",
    "EDIT_FEEDBACK_TIMEOUT_S",
    "EXT_LANGUAGE",
    "WATCHED_TOOLS",
    "EditFeedbackMiddleware",
    "resolve_ruff",
    "run_feedback",
]

logger = logging.getLogger(__name__)

# 观察面：仅编辑/写入两类工具（read_file 不改内容、delete 无文件可查）。
WATCHED_TOOLS = frozenset({"edit_file", "write_file"})

# 成功串前缀（edit_file=#355 容差层 / write_file=deepagents 上游契约）。
# Error:/No change:（no-op，文件未动）/未知形态一律不匹配 = 无反馈（fail-safe）。
_SUCCESS_PREFIXES = ("Successfully edited", "Updated file")

# 诊断一句话消息截断上限（字符）。
_MESSAGE_CAP = 160

# 缺省值（jarvis.json execution 段可覆盖；config 层另有钳制）。
DEFAULT_MAX_DIAGNOSTICS = 10
EDIT_FEEDBACK_TIMEOUT_S = 10.0

# 预留注册表：扩展名 → 语言管线键（本期只内置 python；后续语言在此增条目 +
# _PIPELINES 增命令模板实现，其余管线逻辑不变）。
EXT_LANGUAGE: dict[str, str] = {".py": "python"}

_IS_WINDOWS = sys.platform == "win32"


def resolve_ruff() -> list[str] | None:
    """ruff 调用形态：PATH 优先，否则当前解释器 -m ruff；两者皆缺 → None。

    与 scripts/check.py resolve_ruff 同源（CI parity），但缺失时返回 None 而非
    硬回落——「ruff 不存在时编辑照常成功」要求调用方能识别缺失并静默跳过。
    """
    if shutil.which("ruff"):
        return ["ruff"]
    try:
        import importlib.util

        if importlib.util.find_spec("ruff") is not None:
            return [sys.executable, "-m", "ruff"]
    except (ImportError, ValueError):  # 循环导入损坏等极端形态
        pass
    return None


def _read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None  # 文件不存在/不可读（并发删除等）= 静默跳过


def _run_ruff(
    ruff: list[str], args: list[str], path: Path, timeout_s: float
) -> subprocess.CompletedProcess | None:
    """单次 ruff 子进程：utf-8/replace 解码 + timeout + Windows 无窗口。

    超时/启动失败 → None + 日志留痕（调用方静默跳过，不阻塞编辑）。
    """
    cmd = [*ruff, *args, str(path)]
    kwargs: dict = {
        "capture_output": True,
        "timeout": timeout_s,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if _IS_WINDOWS:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        return subprocess.run(cmd, **kwargs)
    except subprocess.TimeoutExpired:
        logger.warning("编辑反馈 ruff 超时（%.0fs），跳过: %s", timeout_s, path)
    except OSError as exc:
        logger.warning("编辑反馈 ruff 调用失败，跳过: %s（%s）", path, exc)
    return None


def _format_stage(ruff: list[str], path: Path, timeout_s: float) -> bool:
    """ruff format 单文件（只作用本次被改文件，禁止全仓）。

    返回 False = 超时/调用失败/意外退出码（跳过反馈）；语法错误 exit=2
    （文件不改）仍返回 True——check 阶段会报 invalid-syntax 诊断（正是
    「括号没闭合」要抓的反馈）。
    """
    proc = _run_ruff(ruff, ["format", "--no-cache"], path, timeout_s)
    if proc is None:
        return False
    if proc.returncode not in (0, 2):
        logger.warning("ruff format exit=%s，跳过编辑反馈: %s", proc.returncode, path)
        return False
    return True


def _parse_diagnostics(stdout: str, max_diagnostics: int) -> tuple[list[str], int] | None:
    """ruff check JSON 输出 → (诊断行, 总数)；解析失败 → None（静默跳过）。"""
    try:
        items = json.loads(stdout or "[]")
    except ValueError:
        return None
    if not isinstance(items, list):
        return None
    lines: list[str] = []
    for item in items[:max_diagnostics]:
        if not isinstance(item, dict):
            continue
        row = (item.get("location") or {}).get("row")
        code = item.get("code") or "?"
        msg = str(item.get("message") or "").replace("\n", " ").strip()
        if len(msg) > _MESSAGE_CAP:
            msg = msg[:_MESSAGE_CAP] + "…"
        loc = f"L{row}" if isinstance(row, int) else "(文件级)"
        lines.append(f"  {loc} [{code}] {msg}")
    return lines, len(items)


def _check_stage(
    ruff: list[str], path: Path, timeout_s: float, max_diagnostics: int
) -> tuple[list[str], int] | None:
    """ruff check 单文件 JSON 诊断；exit 0（干净）/1（有诊断）之外跳过。"""
    proc = _run_ruff(ruff, ["check", "--output-format", "json", "--no-cache"], path, timeout_s)
    if proc is None:
        return None
    if proc.returncode not in (0, 1):
        logger.warning("ruff check exit=%s，跳过编辑反馈: %s", proc.returncode, path)
        return None
    return _parse_diagnostics(proc.stdout, max_diagnostics)


def _assemble(formatted: bool, lines: list[str], total: int) -> str:
    """反馈小节组装（「[自动检查]」独立小节，附在工具返回值尾部）。"""
    notes = "已自动格式化（ruff format）" if formatted else ""
    if lines:
        head = f"[自动检查] {notes + '；' if notes else ''}ruff 检查发现 {total} 个问题："
        body = [head, *lines]
        if total > len(lines):
            body.append(f"  （另有 {total - len(lines)} 个问题未列出）")
        body.append("  请先修这些再继续。")
        return "\n".join(body)
    tail = f"{notes}；ruff 检查通过。" if notes else "ruff 检查通过。"
    return f"[自动检查] {tail}"


def run_feedback(
    path: Path,
    *,
    max_diagnostics: int = DEFAULT_MAX_DIAGNOSTICS,
    timeout_s: float = EDIT_FEEDBACK_TIMEOUT_S,
    ruff: list[str] | None = None,
) -> str | None:
    """单文件反馈管线（format → check）→「[自动检查]」小节文本；跳过 → None。

    只附信息：绝不回滚、绝不标失败、绝不 --fix；格式化只作用本文件。
    """
    if EXT_LANGUAGE.get(path.suffix.lower()) != "python":
        return None  # 非 Python（本期）= 无反馈
    if ruff is None:
        ruff = resolve_ruff()
    if ruff is None:
        logger.info("ruff 不可用，跳过编辑反馈: %s", path)
        return None
    before = _read_bytes(path)
    if before is None:
        return None
    if not _format_stage(ruff, path, timeout_s):
        return None
    after = _read_bytes(path)
    if after is None:
        return None
    diagnostics = _check_stage(ruff, path, timeout_s, max_diagnostics)
    if diagnostics is None:
        return None
    lines, total = diagnostics
    return _assemble(after != before, lines, total)


class EditFeedbackMiddleware(AgentMiddleware):
    """#357: edit_file/write_file 成功结果尾部附「[自动检查]」反馈小节。

    触发面（wrap_tool_call，按工具名观察，#359 同款）：仅处理成功串前缀匹配
    的 ToolMessage；Error:/No change:（no-op）/error status/多模态 content/
    未知形态一律原样放行。vault 路径不格式化（issue 禁令）；#10 路径放开语义
    下不设项目根边界（界外绝对路径也反馈），以「文件存在 + 扩展名注册」为门。
    管线任何失败原样返回原 result（反馈是信息不是门禁）。无状态 → 单实例共享。
    """

    def __init__(self, config) -> None:
        self._project_root = Path(str(getattr(config, "project_root", ".") or "."))
        self._prefix_map = build_prefix_map(config)
        vault = getattr(config, "vault_path", None)
        self._vault_root: Path | None = None
        if vault:
            try:
                self._vault_root = Path(str(vault)).resolve()
            except OSError:
                self._vault_root = Path(str(vault))
        try:
            self._max_diag = max(
                1,
                int(getattr(config, "execution_edit_feedback_max", DEFAULT_MAX_DIAGNOSTICS)),
            )
        except (TypeError, ValueError):
            self._max_diag = DEFAULT_MAX_DIAGNOSTICS

    @property
    def name(self) -> str:
        return "edit-feedback"

    # ---- 路径解析与门禁 ----------------------------------------------------

    def _target(self, view) -> Path | None:
        """工具参数 file_path → 真实路径；不可解析/不存在/vault/非注册扩展 → None。

        虚拟前缀（/workspace/ 等）最长匹配 → 映射目录；相对 → 项目根基准；
        绝对 → 原样（#10 路径放开：不设项目根边界，与 #359 resolve_target 不同）。
        """
        raw = arg_value(view.args or {}, "file_path")
        if not raw:
            return None
        try:
            target, _hit = _apply_virtual_prefix(raw, self._prefix_map)
            if not target.is_absolute():
                target = self._project_root / target
            resolved = target.resolve()
        except (OSError, ValueError):
            return None
        if not resolved.is_file():
            return None  # 不存在（映射未命中/并发删除）= 静默跳过
        if self._vault_root is not None:
            try:
                resolved.relative_to(self._vault_root)
                return None  # vault 永不格式化（issue 禁令；纵深防御）
            except ValueError:
                pass
        if EXT_LANGUAGE.get(resolved.suffix.lower()) != "python":
            return None  # 未注册扩展名（本期只 Python）= 无反馈（与 run_feedback 双保险）
        return resolved

    # ---- 反馈判定与附尾 ----------------------------------------------------

    def _feedback_section(self, view, result) -> str | None:
        if view.name not in WATCHED_TOOLS or result is None:
            return None
        if getattr(result, "status", None) == "error":  # 工具失败 = 无反馈
            return None
        content = getattr(result, "content", None)
        if not isinstance(content, str) or not content.startswith(_SUCCESS_PREFIXES):
            return None  # Error:/No change:（no-op）/多模态/未知形态 = 无反馈
        path = self._target(view)
        if path is None:
            return None
        return run_feedback(path, max_diagnostics=self._max_diag)

    def _augment(self, request, result):
        """成功结果 → 尾附反馈小节的新 ToolMessage；任何失败原样返回原 result。"""
        try:
            view = tool_call_view(request)
            section = self._feedback_section(view, result)
            if not section:
                return result
            copy = getattr(result, "model_copy", None)
            if copy is None:  # 非 pydantic 形态（防御）= 不附
                return result
            return copy(update={"content": result.content + "\n\n" + section})
        except Exception:  # 反馈失败绝不影响工具执行（#359 同款纪律）
            logger.warning("编辑反馈失败（已忽略，工具结果不变）", exc_info=True)
            return result

    def wrap_tool_call(self, request, handler):
        result = handler(request)
        return self._augment(request, result)

    async def awrap_tool_call(self, request, handler):
        result = await handler(request)
        # 子进程管线放线程池执行，不阻塞事件循环（至多 timeout×2）
        return await asyncio.to_thread(self._augment, request, result)
