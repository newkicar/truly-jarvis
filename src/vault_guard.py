"""Vault 写边界：仅 Inbox / Reports 等指定目录可写。

#10 路径放开后，write/edit/delete 可以携带真实盘符路径（如
D:/Obsidian/MyVault/Secrets/x.md）绕开 /vault/ 前缀——本 middleware 构造时
接收 vault 真实路径，block() 前先把落在 vault 目录内的真实路径映射回
/vault/... 虚拟形式再走同一套可写区判定（MAJOR 评审项修复）。
"""
from __future__ import annotations

import os
from pathlib import Path

from src.guard import GuardMiddleware
from src.tool_call import ToolCallView

VAULT_PREFIX = "/vault/"
INBOX_PREFIX = "/vault/Inbox/"
REPORTS_PREFIX = "/vault/Reports/"
# 允许 write/edit/delete 的 vault 顶层目录（不含子路径以外的任意文件夹）
VAULT_WRITABLE_TOP_DIRS = frozenset({"Inbox", "Reports"})
VAULT_WRITE_TOOLS = frozenset({"write_file", "edit_file", "delete"})

# #179: 大小写不敏感文件系统（Windows NTFS / macOS APFS 默认）上目录名大小写互认：
# /vault/INBOX 在盘上就是可写 Inbox 区，须与可写区判定同判据放行，不误判为只读。
_CASE_INSENSITIVE_FS = os.path.normcase("A") == os.path.normcase("a")
_WRITABLE_TOP_FOLDCASE = frozenset(n.casefold() for n in VAULT_WRITABLE_TOP_DIRS)
_INBOX_FOLDCASE = frozenset({"inbox"})
_REPORTS_FOLDCASE = frozenset({"reports"})

def _top_dir_matches(top: str, names: frozenset[str], foldcase: frozenset[str]) -> bool:
    """顶层目录名匹配：精确优先；ci 文件系统上再做大写折叠匹配。"""
    if top in names:
        return True
    return _CASE_INSENSITIVE_FS and top.casefold() in foldcase


def normalize_vault_path(path: str) -> str:
    return path.replace("\\", "/").rstrip("/")


def is_vault_path(path: str) -> bool:
    norm = normalize_vault_path(path)
    return norm == "/vault" or norm.startswith(VAULT_PREFIX)


def is_inbox_path(path: str) -> bool:
    norm = normalize_vault_path(path)
    if not is_vault_path(norm):
        return False
    rest = norm[len("/vault") :].lstrip("/")
    if not rest:
        return False
    return _top_dir_matches(rest.split("/")[0], frozenset({"Inbox"}), _INBOX_FOLDCASE)


def is_reports_path(path: str) -> bool:
    norm = normalize_vault_path(path)
    if not is_vault_path(norm):
        return False
    rest = norm[len("/vault") :].lstrip("/")
    if not rest:
        return False
    return _top_dir_matches(rest.split("/")[0], frozenset({"Reports"}), _REPORTS_FOLDCASE)


def is_writable_vault_path(path: str) -> bool:
    """路径是否在允许 JARVIS 写入的 vault 目录内（Inbox、Reports 等）。"""
    norm = normalize_vault_path(path)
    if not is_vault_path(norm):
        return False
    rest = norm[len("/vault") :].lstrip("/")
    if not rest:
        return False
    top = rest.split("/")[0]
    return _top_dir_matches(top, VAULT_WRITABLE_TOP_DIRS, _WRITABLE_TOP_FOLDCASE)


def writable_vault_prefixes() -> tuple[str, ...]:
    return tuple(f"/vault/{name}/" for name in sorted(VAULT_WRITABLE_TOP_DIRS))


def vault_write_blocked(tool: str, path: str) -> bool:
    """Vault 非可写区路径的 write/edit/delete 应被拦截。"""
    if tool not in VAULT_WRITE_TOOLS:
        return False
    if not is_vault_path(path):
        return False
    return not is_writable_vault_path(path)


def blocked_vault_write_message(tool: str, path: str, *, actor: str = "JARVIS") -> str:
    shown = path or "（未指定路径）"
    allowed = "、".join(writable_vault_prefixes())
    return (
        f"Permission denied: {actor} 只能写入 Vault 的 {allowed}，"
        f"不能对 {shown} 执行 {tool}。Vault 其它文件夹只读。"
    )


class VaultWriteGuardMiddleware(GuardMiddleware):
    """拦截对 Vault 非可写区路径的 write_file / edit_file / delete。"""

    def __init__(self, *, actor: str = "JARVIS", vault_path=None):
        super().__init__()
        self.actor = actor
        # #179: vault 根同样按 realpath 归一（expanduser 保留旧 resolve() 语义；
        # 根本身是链接或相对路径时归到盘上真实目录，与 _virtualize 同一坐标系）
        self._vault_real = (
            Path(os.path.realpath(Path(vault_path).expanduser()))
            if vault_path
            else None
        )

    def _virtualize(self, path: str) -> str | None:
        """把工具参数路径统一映射为 /vault/... 虚拟形式；无法映射返回 None（fail-closed）。

        #179 复核（2026-12-17）两类入参：

        1. 虚拟形态（/vault/...）：旧实现对原字符串直接 os.path.realpath——
           该路径在盘上不存在，realpath 原样返回 → 相对 vault 真实根映射失败
           → 只剩字符串级首层判定：/vault/Inbox/alias/secret.md（alias 是
           junction/symlink → 禁止区）会被按 Inbox 放行，而底层 backend 真实
           写落点跟随链接进禁止区。现改为：虚拟尾段先拼到真实 vault 根，对
           完整目标（含父级链接 + .. 归一）做 os.path.realpath，再重判
           「解析后仍在 vault 根内」+「顶层属可写区」；逃出根（含链接指向
           根外）→ 返回 None，由 block() fail-closed 拦截。
        2. 真实绝对路径：按实际落点 realpath（跟随 symlink/junction + 绝对化
           + 归一化）映射回虚拟形式——入区链接指向禁止区仍拦截、vault 外别名
           指向可写区仍放行（既有能力保留）。
        """
        if self._vault_real is None or not path:
            return path
        norm = normalize_vault_path(path)
        if is_vault_path(norm):
            rest = norm[len("/vault") :].lstrip("/")
            if not rest:
                return norm
            real = Path(os.path.realpath(self._vault_real / rest))
            try:
                rel = real.relative_to(self._vault_real)
            except (ValueError, OSError):
                return None
            return "/vault/" + rel.as_posix()
        try:
            real = Path(os.path.realpath(path))
            rel = real.relative_to(self._vault_real)
        except (ValueError, OSError):
            return path
        return "/vault/" + rel.as_posix()

    @property
    def name(self) -> str:
        return "vault-write-guard"

    def block(self, view: ToolCallView) -> str | None:
        if view.name not in VAULT_WRITE_TOOLS:
            return None
        raw = view.arg_value("file_path", "path")
        virtualized = self._virtualize(raw)
        if virtualized is None:
            # 虚拟路由解析后逃出 vault 真实根（链接指向根外 / 解析失败）：
            # 在工具执行边界 fail-closed 拦截，不退回字符串级判定
            return blocked_vault_write_message(view.name, raw, actor=self.actor)
        for candidate in (virtualized, normalize_vault_path(raw)):
            if vault_write_blocked(view.name, candidate):
                return blocked_vault_write_message(view.name, candidate, actor=self.actor)
        return None


# 兼容旧名（knowledge_keeper 测试）
VaultInboxGuardMiddleware = VaultWriteGuardMiddleware
