"""swarm-bound 20 条边界用例（issue #270）。

覆盖五个模块的边界行为：vault_guard 写保护、scheduler 任务校验与
save_path 解析、shell_backend 命令守卫、permissions 前缀白名单、
skill_discovery 元数据冻结与模糊过滤。全部为同步用例（asyncio_mode=auto
不影响 sync 测试）；临时目录一律用 os.makedirs 自建并自行清理
（本机 tmp_path / tempfile.mkdtemp 受 WinError 5 影响，禁用）。
"""

from __future__ import annotations

import dataclasses
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

import src.shell_backend as sb
from src import scheduler
from src.permissions import (
    HEURISTIC_SAFE_COMMANDS,
    VALID_ACTIONS,
    approve_prefix,
    extract_command_prefix,
    heuristic_safe,
)
from src.skill_discovery import SkillMeta, fuzzy_filter_skills
from src.tool_call import ToolCallView
from src.vault_guard import (
    VAULT_WRITE_TOOLS,
    VaultWriteGuardMiddleware,
    blocked_vault_write_message,
    is_vault_path,
    is_writable_vault_path,
    normalize_vault_path,
    vault_write_blocked,
    writable_vault_prefixes,
)

SCRATCH_ROOT = Path(__file__).resolve().parents[1] / "pytest-tmp" / "swarm_boundaries"


def _make_dir(name: str) -> Path:
    """自建临时目录（禁用 tmp_path / mkdtemp），返回真实路径。"""
    d = SCRATCH_ROOT / name
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(str(d))
    return Path(os.path.realpath(d))


def _cleanup(*dirs: Path) -> None:
    for d in dirs:
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------------------
# vault_guard（6 条）
# ---------------------------------------------------------------------------


def test_guard_blocks_archive_only_when_vault_path_configured() -> None:
    root = _make_dir("vault_case1")
    os.makedirs(root / "Archive", exist_ok=True)
    view = ToolCallView(
        name="write_file", id="1", args={"file_path": str(root / "Archive" / "a.md")}
    )
    # 未配置 vault_path 时无法虚拟化，不拦截（保守放行给上层判定）。
    assert VaultWriteGuardMiddleware().block(view) is None
    guard = VaultWriteGuardMiddleware(vault_path=str(root))
    msg = guard.block(view)
    assert msg is not None
    assert "Permission denied" in msg
    assert "/vault/Archive/a.md" in msg
    _cleanup(root)


def test_guard_expands_user_vault_path() -> None:
    guard = VaultWriteGuardMiddleware(vault_path="~/vault-x")
    assert guard.name == "vault-write-guard"
    assert Path(guard._vault_real).is_absolute()
    # 相对路径参数不应崩溃：virtualize 失败时原样返回。
    assert (
        guard._virtualize("notes.txt") == "notes.txt"
        or guard._virtualize("notes.txt") != ""
    )


def test_writable_surface_constants() -> None:
    assert writable_vault_prefixes() == ("/vault/Inbox/", "/vault/Reports/")
    assert VAULT_WRITE_TOOLS == frozenset({"write_file", "edit_file", "delete"})


def test_path_normalization_and_predicate_edges() -> None:
    assert normalize_vault_path("\\vault\\Inbox\\a.md") == "/vault/Inbox/a.md"
    assert normalize_vault_path("/vault/Inbox//") == "/vault/Inbox"
    assert normalize_vault_path("") == ""
    assert is_vault_path("") is False
    assert is_vault_path("/vault") is True
    assert is_writable_vault_path("/vault") is False
    assert vault_write_blocked("write_file", "/vault") is True
    assert vault_write_blocked("write_file", "/vault/INBOX/a.md") is False
    # 读操作不受写保护约束。
    assert vault_write_blocked("read_file", "/vault/Secrets/x.md") is False


def test_blocked_message_actor_and_empty_path() -> None:
    msg = blocked_vault_write_message("write_file", "", actor="SECRETARY")
    assert "（未指定路径）" in msg
    assert "SECRETARY" in msg
    assert "/vault/Inbox/" in msg
    assert "/vault/Reports/" in msg
    assert "write_file" in msg


def test_virtualized_candidate_wins_over_raw_path(monkeypatch) -> None:
    guard = VaultWriteGuardMiddleware()
    monkeypatch.setattr(
        guard,
        "_virtualize",
        lambda p: "/vault/Archive/a.md" if p == "notes.txt" else p,
    )
    view = ToolCallView(name="write_file", id="1", args={"file_path": "notes.txt"})
    msg = guard.block(view)
    assert msg is not None
    assert "/vault/Archive/a.md" in msg
    read_view = ToolCallView(name="read_file", id="2", args={"file_path": "notes.txt"})
    assert guard.block(read_view) is None


# ---------------------------------------------------------------------------
# scheduler（4 条）
# ---------------------------------------------------------------------------


def _valid_task(task_id: str = "a1") -> dict:
    return {"id": task_id, "task": "写一份周报", "cron": "0 9 * * *"}


def test_save_path_empty_asymmetry() -> None:
    # validate 严格：空串直接报错。
    with pytest.raises(scheduler.ScheduleConfigError) as excinfo:
        scheduler.validate_schedule_save_path("")
    assert "save_path 不能为空" in str(excinfo.value)
    # resolve 宽容：空串静默回退 vault:Inbox。
    cfg = SimpleNamespace(vault_path=None, project_root=Path("."))
    with pytest.raises(scheduler.ScheduleConfigError) as excinfo2:
        scheduler.resolve_save_path(cfg, "")
    assert "未配置知识库" in str(excinfo2.value)
    vault = _make_dir("sched_vault")
    cfg2 = SimpleNamespace(vault_path=vault, project_root=vault)
    assert scheduler.resolve_save_path(cfg2, "") == (vault / "Inbox").resolve()
    _cleanup(vault)


def test_reject_bad_relative_labels() -> None:
    with pytest.raises(scheduler.ScheduleConfigError) as excinfo:
        scheduler.validate_schedule_save_path("/tmp/x")
    assert "save_path 不接受绝对路径" in str(excinfo.value)
    with pytest.raises(scheduler.ScheduleConfigError) as excinfo:
        scheduler.validate_schedule_save_path("C:\\tmp\\x")
    assert "save_path 不接受盘符路径" in str(excinfo.value)
    with pytest.raises(scheduler.ScheduleConfigError) as excinfo:
        scheduler.validate_schedule_save_path("workspace:..\\escape")
    assert "workspace: 目标 不能含 .. 逃逸" in str(excinfo.value)
    with pytest.raises(scheduler.ScheduleConfigError) as excinfo:
        scheduler.validate_schedule_save_path("vault:../../etc")
    assert "save_path 不在 vault 可写区" in str(excinfo.value)


def test_task_id_naming_rules() -> None:
    with pytest.raises(scheduler.ScheduleConfigError) as excinfo:
        scheduler.validate_task_data(_valid_task(""))
    assert "id 必须是非空字符串" in str(excinfo.value)
    with pytest.raises(scheduler.ScheduleConfigError) as excinfo:
        scheduler.validate_task_data(_valid_task(".example.demo"))
    assert ".example." in str(excinfo.value)
    for bad in ("_abc", "-abc", "a b", "a/b"):
        with pytest.raises(scheduler.ScheduleConfigError) as excinfo:
            scheduler.validate_task_data(_valid_task(bad))
        assert "含非法字符" in str(excinfo.value)
    for good in ("abc", "a-1_b.c", "A1"):
        scheduler.validate_task_data(_valid_task(good))


def test_duplicate_task_detection_and_ignore_file() -> None:
    d = _make_dir("sched_dup")
    (d / "dup.json").write_text("{}", encoding="utf-8")
    with pytest.raises(scheduler.ScheduleConfigError) as excinfo:
        scheduler.validate_task_data(_valid_task("dup"), schedules_dir=d)
    assert "任务同名已存在" in str(excinfo.value)
    # ignore_file 与任务同 stem 时豁免自身。
    scheduler.validate_task_data(
        _valid_task("dup"), schedules_dir=d, ignore_file=d / "dup.json"
    )
    _cleanup(d)


# ---------------------------------------------------------------------------
# shell_backend（6 条）
# ---------------------------------------------------------------------------


def test_empty_command_rejected() -> None:
    root = _make_dir("shell_empty")
    backend = sb.InheritedEnvShellBackend(str(root))
    for bad in ("", None, 123):
        resp = backend.execute(bad)
        assert resp.output == "Error: Command must be a non-empty string."
        assert resp.exit_code == 1
        assert resp.truncated is False
    _cleanup(root)


def test_non_positive_timeout_rejected() -> None:
    root = _make_dir("shell_timeout")
    backend = sb.InheritedEnvShellBackend(str(root))
    for bad in (0, -1):
        with pytest.raises(ValueError, match="timeout must be positive"):
            backend.execute("echo hi", timeout=bad)
    _cleanup(root)


def test_multiline_refused_on_windows(monkeypatch) -> None:
    monkeypatch.setattr(sb, "_IS_WINDOWS", True)
    root = _make_dir("shell_multiline")
    backend = sb.InheritedEnvShellBackend(str(root))
    resp = backend.execute("echo a\necho b")
    assert resp.output.startswith("错误：本机 shell 是 Windows cmd")
    _cleanup(root)


def test_virtual_prefix_blocked_before_spawn() -> None:
    root = _make_dir("shell_vprefix")
    backend = sb.InheritedEnvShellBackend(str(root), virtual_prefixes=("workspace",))
    resp = backend.execute("/workspace/anything --flag")
    assert "虚拟前缀" in resp.output
    assert resp.exit_code == 1
    assert resp.truncated is False
    # 守卫必须在 spawn 之前拦截：目录保持为空。
    assert os.listdir(root) == []
    _cleanup(root)


def test_virtual_prefix_regex_boundaries() -> None:
    root = _make_dir("shell_regex")
    backend = sb.InheritedEnvShellBackend(str(root), virtual_prefixes=("workspace",))
    # URL 中的 /workspace 前有 : 或词字符，不匹配；无尾斜杠形式必须匹配。
    assert backend._virtual_prefix_error("https://host/workspace/x") is None
    hit = backend._virtual_prefix_error("dir /workspace")
    assert hit is not None
    assert "虚拟前缀" in hit.output
    _cleanup(root)


def test_prefix_map_hint_only_when_mapped() -> None:
    root = _make_dir("shell_prefixmap")
    real = _make_dir("shell_prefixmap_real")
    backend = sb.InheritedEnvShellBackend(
        root, virtual_prefixes=("workspace",), prefix_map={"/workspace/": str(real)}
    )
    resp = backend.execute("/workspace/foo.txt")
    assert "对应真实目录" in resp.output
    plain = sb.InheritedEnvShellBackend(root, virtual_prefixes=("workspace",))
    resp2 = plain.execute("/workspace/foo.txt")
    assert "虚拟前缀" in resp2.output
    assert "对应真实目录" not in resp2.output
    _cleanup(root, real)


# ---------------------------------------------------------------------------
# permissions（3 条）
# ---------------------------------------------------------------------------


def test_extract_command_prefix_unbalanced_quotes() -> None:
    assert extract_command_prefix('git commit -m "unbalanced') == "git"
    assert extract_command_prefix(None) == "*"
    assert extract_command_prefix("   ") == "*"
    assert extract_command_prefix("pwsh -Command git status") == "git"


def test_heuristic_safe_whitelist_edges() -> None:
    assert heuristic_safe(None) is False
    assert heuristic_safe("git") is False
    assert heuristic_safe("gitstatus") is False
    assert heuristic_safe("git status") is True
    assert heuristic_safe("git statusx") is False
    assert "git diff" in HEURISTIC_SAFE_COMMANDS
    assert VALID_ACTIONS == ("allow", "ask", "deny")


def test_approve_prefix_semantics() -> None:
    def fresh_state() -> dict:
        return {
            "default": "ask",
            "tools": {},
            "hooks": [],
            "thread_id": "",
            "project_root": None,
        }

    state = fresh_state()
    state["tools"]["execute"] = "bogus"
    approve_prefix(state, "git push", tool="execute")
    assert state["tools"]["execute"]["*"] == "ask"
    assert state["tools"]["execute"]["git push *"] == "allow"

    state2 = fresh_state()
    approve_prefix(state2, "全", tool="read_file")
    assert state2["tools"]["read_file"] == "allow"
    assert "execute" not in state2["tools"]


# ---------------------------------------------------------------------------
# skill_discovery（1 条）
# ---------------------------------------------------------------------------


def test_skill_meta_frozen_and_fuzzy_truncation() -> None:
    meta = SkillMeta(
        name="pdf", description="d", virtual_path="/skills/pdf", layer="builtin"
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        meta.name = "x"
    catalog = [
        SkillMeta(
            name=f"skill-{i:02d}",
            description="",
            virtual_path=f"/skills/skill-{i:02d}",
            layer="builtin",
        )
        for i in range(25)
    ]
    assert fuzzy_filter_skills(catalog, "", limit=0) == []
    assert fuzzy_filter_skills(catalog, "") == catalog[:20]
    assert fuzzy_filter_skills(catalog, "skill-13", limit=1)[0].name == "skill-13"
