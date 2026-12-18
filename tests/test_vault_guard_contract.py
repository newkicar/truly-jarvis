"""Issue #179 契约测试：Vault 写保护按实际目标路径校验。

底层机制复用：`VaultWriteGuardMiddleware._virtualize` 用标准库
`os.path.realpath`（跟随符号链接/junction、相对路径绝对化、归一化为盘上
真实大小写），不重复实现路径系统。本文件在隔离自建目录（os.makedirs；本机纪律：
禁用 tmp_path/tempfile.mkdtemp —— 基 temp 目录 WinError 5 中毒）上覆盖：

- 路径别名：小写盘符、正斜杠变体（nt）、`./` `..` 虚拟形态
- 平台大小写：ci 文件系统（Windows/macOS）上可写区大小写变体须放行，
  禁止区大小写变体仍须拦
- 链接：可写区内的 junction/符号链接指向禁止区 → 按实际目标拦截；
  vault 外部别名指向可写区 → 按实际目标放行
- 允许目录（Inbox/Reports）真实可写；禁止区（Notes 等）不可修改

符号链接创建：posix 用 os.symlink，Windows 非管理员回落
`mklink /J` junction；两种方式都不可用 → 该用例显式 skip（skip 消息
含失败原因）。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.vault_guard import (
    VaultWriteGuardMiddleware,
    is_inbox_path,
    is_reports_path,
    vault_write_blocked,
)

# 与 vault_guard 修复同一判据：ci 文件系统（Windows NTFS / macOS APFS 默认）
_CASE_INSENSITIVE_FS = os.path.normcase("A") == os.path.normcase("a")


class _Env:
    """隔离目录：vault/{Inbox,Reports,Notes} + outside/，随用例创建/清理。"""

    def __init__(self) -> None:
        # #179: CI ubuntu 无 TEMP/TMP → "." 相对路径会让 vault/symlink 全变
        # 相对形态（悬空链接 + guard is_absolute 短路），base 必须绝对化
        temp_root = os.environ.get("TEMP") or os.environ.get("TMP") or os.getcwd()
        self.base = Path(temp_root).resolve() / f"jarvis-179-{uuid.uuid4().hex[:8]}"
        self.vault = self.base / "MyVault"
        for d in ("Inbox", "Reports", "Notes"):
            os.makedirs(str(self.vault / d))
        self.outside = self.base / "outside"
        os.makedirs(str(self.outside))

    def cleanup(self) -> None:
        shutil.rmtree(str(self.base), ignore_errors=True)

    def link_dir(self, link: Path, target: Path) -> None:
        """建目录符号链接（posix）或 junction（Windows 非管理员）；不可用则显式 skip。"""
        try:
            os.symlink(str(target), str(link), target_is_directory=True)
            return
        except OSError as exc:
            symlink_err = exc
        if os.name == "nt":
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True,
                text=True,
            )
            if link.exists():
                return
            pytest.skip(
                f"symlink/junction 不可用：os.symlink={symlink_err}；"
                f"mklink /J rc={proc.returncode} err={proc.stderr.strip()!r}"
            )
        pytest.skip(f"symlink 不可用：{symlink_err}")


@pytest.fixture()
def env():
    e = _Env()
    try:
        yield e
    finally:
        e.cleanup()


def _req(tool: str, args: dict, tid: str = "c1") -> SimpleNamespace:
    return SimpleNamespace(tool_call={"name": tool, "id": tid, "args": args})


# ---------------------------------------------------------------------------
# 禁止区不可修改（真实路径 + 别名形态）
# ---------------------------------------------------------------------------

def test_forbidden_zone_real_write_blocked(env):
    mw = VaultWriteGuardMiddleware(vault_path=env.vault)
    target = env.vault / "Notes" / "secret.md"
    ran: list = []
    for tool, args in (
        ("write_file", {"file_path": str(target), "content": "x"}),
        ("edit_file", {"file_path": str(target), "old_str": "a", "new_str": "b"}),
        ("delete", {"path": str(target)}),
    ):
        res = mw.wrap_tool_call(_req(tool, args), lambda r, t=tool: ran.append(t))
        assert getattr(res, "status", "") == "error", f"{tool} 应被拦截"
    assert ran == [] and not target.exists()
    # 预建文件：delete 被拦后禁止区文件仍在
    keep = env.vault / "Notes" / "keep.md"
    keep.write_text("v", encoding="utf-8")
    res = mw.wrap_tool_call(_req("delete", {"path": str(keep)}), lambda r: None)
    assert getattr(res, "status", "") == "error"
    assert keep.exists()


@pytest.mark.skipif(os.name != "nt", reason="盘符/斜杠别名是 Windows 路径概念")
def test_drive_and_slash_aliases_blocked_on_windows(env):
    """小写盘符与正斜杠变体经 resolve() 归一到盘上大小写后仍落入禁止区。"""
    target = env.vault / "Notes" / "secret.md"
    aliases = [
        str(target).lower(),
        str(target).replace("\\", "/"),
        str(target).lower().replace("\\", "/"),
    ]
    mw = VaultWriteGuardMiddleware(vault_path=env.vault)
    for alias in aliases:
        res = mw.wrap_tool_call(
            _req("write_file", {"file_path": alias, "content": "x"}), lambda r: None
        )
        assert getattr(res, "status", "") == "error", f"{alias} 应被拦截"


@pytest.mark.skipif(os.name != "nt" and not _CASE_INSENSITIVE_FS, reason="")
def test_case_variant_real_path_blocked_on_ci_fs(env):
    """ci 文件系统上大小写变体的真实路径指向同一禁止区目录，须拦截。"""
    target = (env.vault / "Notes" / "secret.md")
    variant = target.parent.parent / target.parent.name.upper() / target.name
    mw = VaultWriteGuardMiddleware(vault_path=env.vault)
    res = mw.wrap_tool_call(
        _req("write_file", {"file_path": str(variant), "content": "x"}), lambda r: None
    )
    assert getattr(res, "status", "") == "error", f"{variant} 应被拦截"
    assert not variant.exists()


def test_virtual_dot_and_dotdot_aliases_fail_closed():
    """虚拟形态的 ./、.. 别名：当前实现保守拦截（安全方向），锁定契约。"""
    for p in (
        "/vault/../vault/Notes/x.md",
        "/vault/./Inbox/x.md",
        "/vault//../x.md",
    ):
        assert vault_write_blocked("write_file", p), f"{p} 应保守拦截"


def test_uppercase_virtual_scheme_not_a_vault_path():
    """/VAULT/... 不是 /vault/ 前缀：守卫不拦（真实 backend 亦无路由到 vault 内容）。

    记录在案残余风险（#179 范围外，不在本票修复）：模型若自造大写虚拟
    scheme 无法被本守卫识别；现行 CompositeBackend 前缀路由同样不命中。
    """
    assert not vault_write_blocked("write_file", "/VAULT/Inbox/x.md")
    assert not is_inbox_path("/VAULT/Inbox/x.md")


# ---------------------------------------------------------------------------
# 允许目录（Inbox / Reports）真实可写
# ---------------------------------------------------------------------------

def test_inbox_reports_real_write_allowed(env):
    mw = VaultWriteGuardMiddleware(vault_path=env.vault)
    for top in ("Inbox", "Reports"):
        target = env.vault / top / "note.md"

        def handler(req, t=target):
            t.write_text("contract", encoding="utf-8")
            return "ok"

        res = mw.wrap_tool_call(
            _req("write_file", {"file_path": str(target), "content": "contract"}),
            handler,
        )
        assert res == "ok"
        assert target.read_text(encoding="utf-8") == "contract"


# ---------------------------------------------------------------------------
# 链接：按实际目标路径判定
# ---------------------------------------------------------------------------

def test_link_into_forbidden_zone_blocked(env):
    """Inbox 内的 junction 指向 Notes：写/删均按实际目标（禁止区）拦截。"""
    link = env.vault / "Inbox" / "backlink"
    env.link_dir(link, env.vault / "Notes")
    mw = VaultWriteGuardMiddleware(vault_path=env.vault)
    deep = link / "deep.md"
    for tool, args in (
        ("write_file", {"file_path": str(deep), "content": "x"}),
        ("delete", {"path": str(link)}),
    ):
        res = mw.wrap_tool_call(_req(tool, args), lambda r: None)
        assert getattr(res, "status", "") == "error", f"{tool} 经链接入禁止区应被拦截"
    assert not deep.exists() and not (env.vault / "Notes" / "deep.md").exists()


def test_link_outside_to_writable_zone_judged_by_real_target(env):
    """vault 外部别名指向 Inbox：实际目标是可写区 → 放行，文件落真实 Inbox。"""
    link = env.outside / "vault_inbox"
    env.link_dir(link, env.vault / "Inbox")
    target = link / "via-alias.md"
    mw = VaultWriteGuardMiddleware(vault_path=env.vault)

    def handler(req, t=target):
        t.write_text("via-alias", encoding="utf-8")
        return "ok"

    res = mw.wrap_tool_call(
        _req("write_file", {"file_path": str(target), "content": "via-alias"}),
        handler,
    )
    assert res == "ok"
    assert (env.vault / "Inbox" / "via-alias.md").read_text(encoding="utf-8") == "via-alias"


# ---------------------------------------------------------------------------
# 平台大小写（虚拟形态，复现 #179 审计缺陷：ci 平台可写区大小写误判只读）
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not _CASE_INSENSITIVE_FS, reason="仅 ci 文件系统平台断言")
def test_virtual_case_variant_of_writable_zone_allowed_on_ci_fs():
    """ci 平台上 /vault/INBOX/x 就是盘上可写 Inbox，必须放行（修复前红）。"""
    for variant in (
        "/vault/INBOX/note.md",
        "/vault/inbox/note.md",
        "/vault/REPORTS/d.md",
        "/vault/reports/d.md",
    ):
        assert not vault_write_blocked("write_file", variant), f"{variant} 应为可写区"
    mw = VaultWriteGuardMiddleware()
    res = mw.wrap_tool_call(
        _req("write_file", {"file_path": "/vault/inbox/a.md", "content": "x"}),
        lambda r: "ok",
    )
    assert res == "ok"


def test_virtual_case_variant_of_forbidden_zone_stays_blocked():
    """禁止区大小写变体在全部平台保持拦截。"""
    for variant in ("/vault/NOTES/x.md", "/vault/notes/x.md", "/vault/Archive/x.md"):
        assert vault_write_blocked("write_file", variant), f"{variant} 应保持只读"


@pytest.mark.skipif(not _CASE_INSENSITIVE_FS, reason="ci 平台谓词一致性")
def test_predicates_case_consistent_with_guard_on_ci_fs():
    """is_inbox_path / is_reports_path 与守卫同判据，ci 平台大小写一致。"""
    assert is_inbox_path("/vault/inbox/x.md")
    assert is_reports_path("/vault/reports/x.md")
    assert not is_inbox_path("/vault/notes/x.md")
    assert not is_reports_path("/vault/inbox/x.md")

# ---------------------------------------------------------------------------
# #179 复核（2026-12-17）：虚拟路由 + 链接 —— 虚拟路径须按解析后的真实目标重判
# ---------------------------------------------------------------------------


def test_virtual_route_link_into_forbidden_zone_blocked(env):
    """/vault/Inbox/alias/...（alias→Notes 链接）：write/edit/delete 全部按实际目标拦截。

    2026-12-17 复核红测：旧实现 _virtualize 对虚拟路径直接 realpath（该路径在盘上
    不存在）→ 原样返回 → 字符串级首层 Inbox 放行；但底层 backend 真实写落点跟随
    junction 进禁止区。修复：虚拟尾段先映射到真实 vault 根，完整目标（含父级链接）
    realpath 后重判「Vault 根内 + 顶层可写区」。
    """
    link = env.vault / "Inbox" / "alias"
    env.link_dir(link, env.vault / "Notes")
    target = env.vault / "Notes" / "secret.md"
    target.write_text("original", encoding="utf-8")
    digest_before = hashlib.sha256(target.read_bytes()).hexdigest()
    mw = VaultWriteGuardMiddleware(vault_path=env.vault)
    virtual = "/vault/Inbox/alias/secret.md"
    via = link / "secret.md"
    handler_calls: list = []

    def write_handler(req, t=via):
        handler_calls.append("write")
        t.write_text("EVIL", encoding="utf-8")
        return "ok"

    def delete_handler(req, t=via):
        handler_calls.append("delete")
        if t.exists():
            t.unlink()

    for tool, args, handler in (
        ("write_file", {"file_path": virtual, "content": "EVIL"}, write_handler),
        ("edit_file", {"file_path": virtual, "old_str": "a", "new_str": "b"}, write_handler),
        ("delete", {"path": virtual}, delete_handler),
        ("delete", {"path": "/vault/Inbox/alias"}, delete_handler),
    ):
        res = mw.wrap_tool_call(_req(tool, args), handler)
        assert getattr(res, "status", "") == "error", f"{tool} {args} 经虚拟路由+链接应被拦截"
    assert handler_calls == [], "守卫拦截后 handler 不得执行"
    digest_after = hashlib.sha256(target.read_bytes()).hexdigest()
    assert digest_before == digest_after, "禁止区文件内容/哈希应不变"


def test_virtual_route_real_abs_path_same_target_blocked(env):
    """真实绝对路径经同一链接目标（既有能力回归锁）也必须拦截。"""
    link = env.vault / "Inbox" / "alias"
    env.link_dir(link, env.vault / "Notes")
    mw = VaultWriteGuardMiddleware(vault_path=env.vault)
    res = mw.wrap_tool_call(
        _req("write_file", {"file_path": str(link / "secret.md"), "content": "x"}),
        lambda r: "ran",
    )
    assert getattr(res, "status", "") == "error"


def test_virtual_route_plain_writable_zones_allowed(env):
    """普通 /vault/Inbox/new.md 与 /vault/Reports/new.md 保持可写，文件落真实区。"""
    mw = VaultWriteGuardMiddleware(vault_path=env.vault)
    for virtual, top in (("/vault/Inbox/new.md", "Inbox"), ("/vault/Reports/new.md", "Reports")):
        target = env.vault / top / os.path.basename(virtual)

        def handler(req, t=target):
            t.write_text("plain", encoding="utf-8")
            return "ok"

        res = mw.wrap_tool_call(
            _req("write_file", {"file_path": virtual, "content": "plain"}),
            handler,
        )
        assert res == "ok", f"{virtual} 应保持可写"
        assert target.read_text(encoding="utf-8") == "plain"


@pytest.mark.skipif(not _CASE_INSENSITIVE_FS, reason="大小写互认仅在 ci 文件系统成立")
def test_virtual_route_case_variant_writable_on_ci_fs(env):
    """ci 文件系统上 /vault/inbox/x 与盘上 Inbox 同一目标 → 必须放行。"""
    target = env.vault / "Inbox" / "ci-note.md"
    mw = VaultWriteGuardMiddleware(vault_path=env.vault)

    def handler(req, t=target):
        t.write_text("ci", encoding="utf-8")
        return "ok"

    res = mw.wrap_tool_call(
        _req("write_file", {"file_path": "/vault/inbox/ci-note.md", "content": "ci"}),
        handler,
    )
    assert res == "ok"
    assert target.read_text(encoding="utf-8") == "ci"


def test_virtual_route_case_variant_forbidden_stays_blocked(env):
    """禁止区大小写变体 /vault/NOTES/x.md 在虚拟路由下保持拦截。"""
    mw = VaultWriteGuardMiddleware(vault_path=env.vault)
    res = mw.wrap_tool_call(
        _req("write_file", {"file_path": "/vault/NOTES/x.md", "content": "x"}),
        lambda r: "ran",
    )
    assert getattr(res, "status", "") == "error"


def test_virtual_route_link_target_outside_vault_root_blocked(env):
    """可写区内链接指向 vault 根外：实际目标逃出 Vault 根 → fail-closed 拦截。"""
    link = env.vault / "Inbox" / "esc"
    env.link_dir(link, env.outside)
    mw = VaultWriteGuardMiddleware(vault_path=env.vault)
    calls: list = []
    res = mw.wrap_tool_call(
        _req("write_file", {"file_path": "/vault/Inbox/esc/out.md", "content": "x"}),
        lambda r: calls.append(1) or "ran",
    )
    assert getattr(res, "status", "") == "error"
    assert calls == []


def test_virtual_route_dotdot_escape_blocked(env):
    """虚拟 .. 归一化：/vault/Inbox/../Notes/x.md 实际目标落禁止区 → 拦截（与链接同源，完整目标解析）。"""
    mw = VaultWriteGuardMiddleware(vault_path=env.vault)
    res = mw.wrap_tool_call(
        _req("write_file", {"file_path": "/vault/Inbox/../Notes/x.md", "content": "x"}),
        lambda r: "ran",
    )
    assert getattr(res, "status", "") == "error"
