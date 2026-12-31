"""#362 审批模式学习（approval pattern learning）：纯函数模式生成 + 校验。

「始终允许」不再存整工具 allow，而是按本次调用自动生成**细粒度模式建议**，
用户确认（可改窄）后才写入 jarvis.json permissions 段（规则集形态不变：
``{模式: "allow"}``，fnmatch 最后匹配胜出）。

设计定案（详见 issue #362 / 实现报告）：
- 模式即现有 fnmatch 规则值；execute 模式保持 ``"<前两个 token> *"`` 形态——
  fnmatch 的 ``*`` 可匹配空串，故 ``"git status *"`` 同时命中裸 ``git status``
  与 ``git status --short``；裸命令命中依赖 permissions._match_pattern 的
  尾随空格模式特例（#362 唯一匹配器改动，只增匹配面不减）；
- 文件模式 = 目标文件所在目录 ``"<dir>/**"``（fnmatch 下 ``*`` 含 ``/``，
  目录通配即覆盖整棵子树；项目根目录本身不放行，见下）；
- 安全红线（issue #362）：危险前缀拒绝生成建议（DANGEROUS_COMMANDS 表）；
  文件模式不得覆盖项目外路径（越界 / 项目根本身 → None）；
  模式不得以通配开头（调用方 UI 编辑校验同样拦截）；
- 全部函数纯内存、不抛异常（异常输入返回 None），可单测。
"""
from __future__ import annotations

import fnmatch
import shlex
from pathlib import Path

from src.permissions import SHELL_WRAPPER_PREFIXES
from src.tool_call import arg_value

# 危险命令前缀表（#362 安全红线）：命中 → 不生成「始终允许」建议，
# 审批卡只保留 允许一次/拒绝。首 token 小写比对（与 extract_command_prefix
# 同口径）；含空格的条目按前两 token 比对（如 "git push"）。
DANGEROUS_COMMANDS = (
    "rm",
    "del",
    "erase",
    "format",
    "rd",
    "rmdir",
    "mv",
    "move",
    "ren",
    "rename",
    "kill",
    "taskkill",
    "shutdown",
    "reg",
    "mklink",
    "takeown",
    "icacls",
    "chmod",
    "chown",
    "dd",
    "diskpart",
    "fdisk",
    "git push",
    "git reset",
    "git clean",
    "git checkout",
    "git restore",
    "git switch",
    "git rm",
    "git rebase",
    "remove-item",
    "clear-content",
    "set-content",
    "out-file",
    "new-item",
    "rm-item",
)

# 匹配值键（与 permissions._arg_value 同序）：file_path → path → pattern → command
_VALUE_KEYS = ("file_path", "path", "pattern", "command")


def is_dangerous_command(cmd: str) -> bool:
    """命令是否命中危险前缀表（含空格条目按前两 token 比对）。"""
    if not isinstance(cmd, str) or not cmd.strip():
        return False
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.strip().split()
    if not tokens:
        return False
    head = tokens[0].lower()
    second = tokens[1].lower() if len(tokens) > 1 else ""
    for entry in DANGEROUS_COMMANDS:
        parts = entry.split()
        if len(parts) == 1:
            if head == parts[0]:
                return True
        elif len(tokens) > 1 and head == parts[0] and second == parts[1]:
            return True
    return False


def _norm_case(path_str: str) -> str:
    """大小写不敏感比对键（Windows 口径；跨平台统一走此函数）。"""
    return path_str.replace("\\", "/").lower()


def _command_pattern(cmd: str) -> str | None:
    """execute 命令模式：前两个 token + " *"；单 token → "<cmd> *"。

    shell 包装（powershell -Command git status）：首 token 与首参均为包装
    识别项时，真实命令 = 旗标后的第一个实体 token + 其后的 token
    （extract_command_prefix 同语义）；其余场景直接取原命令前两段。
    """
    if not isinstance(cmd, str) or not cmd.strip():
        return None
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.strip().split()
    if not tokens:
        return None
    head = tokens[0].lower()
    flags = SHELL_WRAPPER_PREFIXES.get(head)
    rest = tokens[1:]
    if flags and rest and rest[0].lower() in flags:
        inner = rest[1:]
        if inner and inner[0].strip():
            real = inner
        else:
            return None
    else:
        real = tokens
    if len(real) >= 2:
        return f"{real[0].lower()} {real[1].lower()} *"
    return f"{real[0].lower()} *"


def file_pattern_for(path_str: str, project_root: Path | str | None) -> str | None:
    """文件工具模式：目标文件所在目录 ``"<dir>/**"``；越界/根目录/无效 → None。

    拒绝条件（#362 安全红线「写/删类工具的模式不得覆盖项目外路径」）：
    - project_root 未知（None / 空）→ None（无法证明在项目内，fail-safe）；
    - 目标解析后不在 project_root 内 → None；
    - 目标 = project_root 本身，或文件直接位于项目根 → None
      （dir == root 的 ``root/**`` ≈ 整工具放行，红线禁止）；
    - 无法安全解析（OSError）→ None。
    """
    if not isinstance(path_str, str) or not path_str.strip() or project_root is None:
        return None
    root = Path(str(project_root))
    if not str(root).strip():
        return None
    raw = path_str.strip()
    try:
        p = Path(raw)
        if not p.is_absolute():
            p = root / raw
        p = p.resolve()
        root_resolved = root.resolve()
    except OSError:
        return None
    norm_root = _norm_case(str(root_resolved))
    norm_p = _norm_case(str(p))
    if norm_p == norm_root:
        return None
    if not norm_p.startswith(norm_root.rstrip("/") + "/"):
        return None
    parent = p.parent
    if _norm_case(str(parent)) == norm_root:
        return None  # 文件直接位于项目根：dir == root ≈ 整工具，拒绝
    return f"{parent.as_posix()}/**"


def suggest_pattern(
    tool: str,
    args: dict | None,
    *,
    project_root: Path | str | None = None,
) -> str | None:
    """按本次调用生成「始终允许」模式建议；不可建议 → None（前端隐藏该档）。

    - execute：危险前缀 → None；否则 ``"<前两 token> *"`` / ``"<cmd> *"``；
    - write_file/edit_file/delete：目录 ``"<dir>/**"``；项目外/根 → None；
    - 其他工具（非 gated / web 类等）：None（不在模式学习范围）。
    """
    args = args if isinstance(args, dict) else {}
    if tool == "execute":
        cmd = arg_value(args, "command", "cmd")
        if not isinstance(cmd, str) or not cmd.strip():
            return None
        if is_dangerous_command(cmd):
            return None
        return _command_pattern(cmd)
    if tool in ("write_file", "edit_file", "delete"):
        value = arg_value(args, *_VALUE_KEYS)
        if not isinstance(value, str) or not value.strip():
            return None
        return file_pattern_for(value, project_root)
    return None


def validate_pattern_edit(tool: str, pattern: str, original_value: str) -> bool:
    """UI 编辑校验：改窄可以，改宽到「不覆盖本次调用」不行（issue #362）。

    - 空模式 / 通配开头（``"*"``）→ False（红线）；
    - execute：模式去掉尾部 ``" *"`` 后必须是本次命令串的前缀
      （``git status *`` 覆盖 ``git status --short``；``git log *`` 不覆盖）；
    - 文件工具：模式去掉尾部 ``/**`` 后必须是本次路径的前缀（大小写不敏感）。
    """
    if not isinstance(pattern, str):
        return False
    pat = pattern.strip()
    if not pat or not isinstance(original_value, str) or not original_value.strip():
        return False
    if pat.startswith("*"):
        return False  # 通配开头（如 "*"）= 整工具级，红线禁止
    if tool == "execute":
        body = pat[: -len(" *")] if pat.endswith(" *") else pat
        return bool(body) and original_value.lower().startswith(body.lower())
    body = pat[: -len("/**")] if pat.endswith("/**") else pat
    return bool(body) and _norm_case(original_value).startswith(_norm_case(body))


def deny_conflict(pattern: str, rules: object) -> bool:
    """#362 打磨（裁定 3）：待存模式与既有 deny 规则是否相交（fail-safe 检出即拒存）。

    背景：fnmatch「最后匹配胜出」下，先 deny ``git status --short`` 再经
    ``git status -s`` 学会 ``git status *`` 会把 deny 翻成 allow（deny 中间件与
    when 谓词同 resolver 同步翻转）——持久化前扫 deny 交集堵死该翻转面。

    ``rules`` 为某工具的规则集（``state["tools"][tool]`` 或 default，str 或 dict）：
    - str ``"deny"`` → 整工具 deny → 与任何模式相交（fail-safe）；
    - dict → 对每条值为 ``"deny"`` 的规则 D 做**双向** fnmatch：
      ``fnmatch(D, pattern)``（新模式吞掉 deny 目标）或
      ``fnmatch(pattern, D)``（deny 目标被新模式形态覆盖）任一为真 → 相交。
    两侧皆 glob 时交集空判定不可行，偏 fail-safe：检出即拒存
    （用户可 /permissions 手动处理或调整 deny 规则）；「全」整工具回落是
    显式逃生门（等价 /permissions 手动操作），**不走**本扫描（与存量
    approve_prefix 语义一致）。文件工具模式对称适用。
    """
    if not isinstance(pattern, str):
        return False
    pat = pattern.strip()
    if not pat:
        return False
    if isinstance(rules, str):
        return rules == "deny"
    if isinstance(rules, dict):
        for d, act in rules.items():
            if isinstance(act, str) and act == "deny" and isinstance(d, str) and d:
                if fnmatch.fnmatch(d, pat) or fnmatch.fnmatch(pat, d):
                    return True
    return False
