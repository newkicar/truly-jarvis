"""#362 审批模式学习——纯函数单测（approval_patterns）。

纪律：纯内存、无 tmp_path / tempfile（自建目录纪律），目录用 os.makedirs
建在 .scratch/ 下（uuid 后缀防并发撞名），用完 rmtree。
"""
import os
import shutil
import uuid
from contextlib import contextmanager

from src.approval_patterns import (
    deny_conflict,
    file_pattern_for,
    is_dangerous_command,
    suggest_pattern,
    validate_pattern_edit,
)

BASE = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".scratch", "approval-patterns-tmp")


@contextmanager
def scratch_dir(name: str):
    d = os.path.join(BASE, f"{name}-{uuid.uuid4().hex[:8]}")
    os.makedirs(d, exist_ok=True)
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


# --- is_dangerous_command ---

def test_dangerous_table_hits():
    for cmd in ("rm -rf /", "del x", "git push origin main", "taskkill /f /im x", "Remove-Item x"):
        assert is_dangerous_command(cmd), cmd


def test_dangerous_table_misses():
    for cmd in ("git status", "git status --short", "git log --oneline", "ls", "echo hi"):
        assert not is_dangerous_command(cmd), cmd


def test_dangerous_empty_and_garbage():
    assert not is_dangerous_command("")
    assert not is_dangerous_command("   ")
    assert not is_dangerous_command(None)  # type: ignore[arg-type]
    # shlex 错配（ValueError）回落空格切分，不抛异常
    assert not is_dangerous_command('"unclosed git status')


# --- suggest_pattern: execute ---

def test_suggest_execute_two_tokens():
    assert suggest_pattern("execute", {"command": "git status --short"}) == "git status *"


def test_suggest_execute_single_token():
    assert suggest_pattern("execute", {"command": "whoami"}) == "whoami *"


def test_suggest_execute_dangerous_rejected():
    assert suggest_pattern("execute", {"command": "git push origin main"}) is None
    assert suggest_pattern("execute", {"command": "rm -rf /"}) is None


def test_suggest_execute_shell_wrapper():
    assert suggest_pattern("execute", {"command": "powershell -Command git status"}) == "git status *"
    assert suggest_pattern("execute", {"command": "cmd /c dir"}) == "dir *"


def test_suggest_execute_empty_command():
    assert suggest_pattern("execute", {"command": "  "}) is None
    assert suggest_pattern("execute", {}) is None
    assert suggest_pattern("execute", None) is None


# --- suggest_pattern: 文件工具（AC：项目内 → 目录通配；项目外/根 → None）---

def test_file_pattern_in_project():
    with scratch_dir("file-in") as root:
        os.makedirs(os.path.join(root, "src"), exist_ok=True)
        assert file_pattern_for(os.path.join(root, "src", "main.py"), root) == \
            os.path.join(root, "src").replace("\\", "/") + "/**"


def test_file_pattern_outside_project():
    with scratch_dir("file-out") as root:
        outside = os.path.join(os.path.dirname(root), "elsewhere.txt")
        assert file_pattern_for(outside, root) is None


def test_file_pattern_root_itself():
    with scratch_dir("file-root") as root:
        assert file_pattern_for(root, root) is None


def test_file_pattern_file_at_project_root():
    with scratch_dir("file-atroot") as root:
        # 文件直接位于项目根：dir == root ≈ 整工具放行 → 拒绝
        assert file_pattern_for(os.path.join(root, "notes.txt"), root) is None


def test_file_pattern_missing_root():
    with scratch_dir("file-noroot") as root:
        assert file_pattern_for(os.path.join(root, "a.txt"), None) is None
        assert file_pattern_for("a.txt", None) is None


def test_file_pattern_relative_path():
    with scratch_dir("file-rel") as root:
        os.makedirs(os.path.join(root, "src"), exist_ok=True)
        assert file_pattern_for("src/main.py", root) == \
            os.path.join(root, "src").replace("\\", "/") + "/**"


# --- suggest_pattern: 分派 ---

def test_suggest_dispatch_file_tools():
    with scratch_dir("dispatch") as root:
        os.makedirs(os.path.join(root, "a"), exist_ok=True)
        fp = os.path.join(root, "a", "b.txt").replace("\\", "/")
        for tool in ("write_file", "edit_file", "delete"):
            assert suggest_pattern(tool, {"file_path": fp}, project_root=root) == \
                os.path.join(root, "a").replace("\\", "/") + "/**", tool


def test_suggest_dispatch_unknown_tool():
    # web 类 / 非 gated 工具不在模式学习范围（#362 不做站点模式）
    assert suggest_pattern("web_search", {"query": "x"}) is None
    assert suggest_pattern("read_file", {"file_path": "/x"}) is None


# --- validate_pattern_edit（模式必须覆盖本次调用，且不得通配开头）---

def test_validate_execute_edit_covering_ok():
    # 覆盖本次调用（前缀语义）→ 放行（含改窄与「去掉尾参」两方向）
    assert validate_pattern_edit("execute", "git status --short *", "git status --short") is True
    assert validate_pattern_edit("execute", "git *", "git status --short") is True
    assert validate_pattern_edit("execute", "git status *", "git status --short") is True


def test_validate_execute_edit_non_covering_rejected():
    # 不覆盖本次调用 = 改了语义 → 拒
    assert validate_pattern_edit("execute", "git log *", "git status --short") is False
    assert validate_pattern_edit("execute", "npm *", "git status") is False


def test_validate_pattern_leading_wildcard_rejected():
    assert validate_pattern_edit("execute", "*", "git status") is False
    assert validate_pattern_edit("execute", "* status *", "git status") is False
    assert validate_pattern_edit("write_file", "/**", "/a/b/c.txt") is False


def test_validate_file_edit():
    assert validate_pattern_edit("write_file", "/a/b/**", "/a/b/c.txt") is True   # 改窄
    assert validate_pattern_edit("write_file", "/a/**", "/a/b/c.txt") is True     # 覆盖（含父目录）
    assert validate_pattern_edit("write_file", "/z/**", "/a/b/c.txt") is False    # 不覆盖 → 拒
    assert validate_pattern_edit("write_file", "", "/a/b/c.txt") is False


# --- #362 打磨（裁定 3）：deny_conflict——待存模式与既有 deny 规则相交判定 ---
# 双向 fnmatch 偏 fail-safe（两侧皆 glob 的完全判定不可行，检出即拒存）。

def test_deny_conflict_direction_denysqlaw_swallowed_by_pattern():
    """方向 1：fnmatch(D, pattern)——新模式吞掉 deny 目标（复现面核心例）。"""
    # "git status --short"（deny 目标）被 "git status *" 覆盖 → 冲突
    assert deny_conflict("git status *", {"git status --short": "deny"}) is True
    # 文件工具对称：deny 目标在待存模式目录内
    assert deny_conflict("src/**", {"src/secret.md": "deny"}) is True


def test_deny_conflict_direction_pattern_covers_denyslaw_as_glob():
    """方向 2：fnmatch(pattern, D)——deny 目标被新模式形态覆盖（反向例）。

    D="x?z" 作 glob 命中 name="xyz"；反向 fnmatch("x?z", "xyz") 为 False——
    仅方向 2 成立仍检出（双向覆盖两个方向）。
    """
    assert deny_conflict("xyz", {"x?z": "deny"}) is True
    assert deny_conflict("a*c", {"abc": "deny"}) is True  # 方向 1 例对照


def test_deny_conflict_no_deny_rules():
    """规则集无 deny 值（ask/allow 键）→ 不冲突（正常保存面）。"""
    assert deny_conflict("git status *", {"*": "ask", "git log *": "allow"}) is False
    assert deny_conflict("src/**", {"*": "ask"}) is False


def test_deny_conflict_string_rules():
    """字符串规则：整工具 "deny" → 与任何模式冲突（fail-safe）；其余不冲突。"""
    assert deny_conflict("git status *", "deny") is True
    assert deny_conflict("git status *", "allow") is False
    assert deny_conflict("git status *", "ask") is False


def test_deny_conflict_edge_inputs():
    """边界：空模式 / 非字符串 / None 规则集 / deny 键为空 → 不冲突或安全拒绝。"""
    assert deny_conflict("", {"x": "deny"}) is False
    assert deny_conflict(None, {"x": "deny"}) is False  # type: ignore[arg-type]
    assert deny_conflict("git *", None) is False
    assert deny_conflict("git *", {"": "deny"}) is False  # 空 deny 键无判定意义
    assert deny_conflict("git *", {"git *": "deny"}) is True  # 同串精确冲突
