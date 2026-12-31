"""swarm-bound（边界条件 + 功能正确性）：行为基线 20 条（初版 f92f86b；
收编入 main 时对 9ab24b9 复验 20/20 全绿，无 API 漂移）。

覆盖：
- vault_guard（#179 虚拟路由按链接真实落点重判）：根内 junction 放行 / 根外 fail-closed
  / junction 套 junction / 可写区顶层边界 / .. 段归一 / 真实绝对路径回归；
- scheduler.save_path（#242 解析后真实目标复检）：junction 越界拒 / 根内 junction
  不误伤 / 先建后判 TOCTOU 面（父 junction + 新尾巴）/ 定时任务绕过可写区原始场景；
- shell_backend L1 + 虚拟前缀守卫：\\n / \\r\\n 多行拦截、尾随换行边界、&& 单行不误伤、
  POSIX 原样放行、虚拟前缀执行前拦截与守卫顺序；
- permissions：extract_command_prefix 两级 shell 包装 + 边界回落；approve_prefix
  字符串规则升格 + fnmatch 最后匹配胜出边界；
- skill_discovery：fuzzy_filter_skills 四档 + 子序列档 tie-breaker + 空 query/limit 边界。

纪律（swarm-bound R1–R7）：不修改 src/ 与既有文件；不用 tmp_path / tempfile.mkdtemp
（本机 WinError 5），自建 .swarm_tmp_bound 目录并在 teardown 清理；junction 用
`mklink /J`（无需 SeCreateSymbolicLink），构造失败即 pytest.skip。
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from src.config import Config
from src.permissions import (
    HEURISTIC_SAFE_COMMANDS,
    approve_prefix,
    extract_command_prefix,
    heuristic_safe,
    resolve_tool_action,
)
from src.scheduler import (
    ScheduleConfigError,
    resolve_save_path,
    validate_schedule_save_path,
)
from src.shell_backend import InheritedEnvShellBackend
from src.skill_discovery import SkillMeta, fuzzy_filter_skills
from src.tool_call import ToolCallView
from src.vault_guard import _CASE_INSENSITIVE_FS, VaultWriteGuardMiddleware

WORKDIR = Path(__file__).resolve().parent.parent
BASE = WORKDIR / ".swarm_tmp_bound"


# ---------------------------------------------------------------- 基础设施（R3）


class _JunctionError(RuntimeError):
    """junction 构造失败（非 Windows / mklink 失败）→ 调用方 pytest.skip。"""


def _is_reparse(p: Path) -> bool:
    """junction/symlink 的 reparse point 权威判据（FILE_ATTRIBUTE_REPARSE_POINT）。

    本机 Python 3.14/Windows 实证：目录 junction 的 os.path.islink() 返回 False
    （仅真 symlink 为 True）；故构造校验与残留清理一律走
    st_file_attributes & 0x400，避免误把 junction 当普通目录 rmtree 跟进目标。
    """
    try:
        return bool(os.lstat(p).st_file_attributes & 0x400)
    except OSError:
        return False


def _mk_junction(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if _is_reparse(link):
        # os.rmdir 只摘除 junction 点本身，不跟进目标（Win32 RemoveDirectory 语义）
        os.rmdir(link)
    elif link.exists():
        if link.is_dir():
            shutil.rmtree(link)
        else:
            link.unlink()
    # 目录 junction 无需 SeCreateSymbolicLink 权限；target 须为目录
    rc = os.system(f'cmd /c mklink /J "{link}" "{target.resolve()}"')
    if rc != 0 or not _is_reparse(link):
        raise _JunctionError(f"mklink /J 失败 rc={rc}: {link} -> {target}")


class _VaultEnv:
    """自建 vault 根（Inbox/Reports/Notes）+ 根外目录 + junction 登记与拆除。"""

    def __init__(self, base: Path, tag: str):
        self.root = base / tag
        self.root.mkdir(parents=True, exist_ok=True)
        self.vault = self.root / "vault"
        self.outside = self.root / "outside"
        for d in ("Inbox", "Reports", "Notes"):
            (self.vault / d).mkdir(parents=True)
        self.outside.mkdir(parents=True, exist_ok=True)
        self._junctions: list[Path] = []

    def junction(self, link: Path, target: Path) -> Path:
        self._junctions.append(link)
        _mk_junction(link, target)
        return link

    def teardown(self) -> None:
        for j in self._junctions:
            try:
                os.rmdir(j)
            except OSError:
                pass
        shutil.rmtree(self.root, ignore_errors=True)


@pytest.fixture(scope="module")
def swarm_base() -> Path:
    """R3：禁用 tmp_path，自建 .swarm_tmp_bound（module 级一次，teardown 清空）。"""
    BASE.mkdir(parents=True, exist_ok=True)
    yield BASE
    shutil.rmtree(BASE, ignore_errors=True)


def _cfg(root: Path) -> Config:
    """自建目录版 Config（不触碰 tmp_path，不复用 tests/conftest.make_fake_config）。"""
    proj = root / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    return Config(
        project_root=proj,
        base_url="https://fake/v1",
        api_key="sk",
        model_id="m",
        tavily_key="tvly",
        vault_path=root / "vault",
        memory_dir=root / "memory",
        checkpoint_db=root / "cp.sqlite",
        schedules_dir=root / "schedules",
        skills=(),
        mcps={},
        permissions={},
        hooks={},
        agents={},
        rag_ollama_base_url="http://localhost:11434",
        rag_embed_model="embed",
        execution_max_steps=200,
        tui={},
    )


def _view(name: str, path: str) -> ToolCallView:
    return ToolCallView(name=name, id="swarm-bound", args={"file_path": path})


def _blocked(msg: str | None) -> str:
    """断言 block() 结果为非 None 拦截消息，返回消息便于后续内容断言。"""
    assert msg is not None, "预期拦截（fail-closed），实际放行"
    assert "Permission denied" in msg, f"拦截消息缺少 Permission denied 标记: {msg!r}"
    return msg


class _FakePopen:
    """模拟 subprocess.Popen（execute 读 pid/poll/communicate/returncode）。"""

    _pid_counter = 5000

    def __init__(self, command, *args, **kwargs):
        type(self)._pid_counter += 1
        self._command = command
        self.pid = type(self)._pid_counter
        self.returncode = 0

    def poll(self):
        return 0

    def communicate(self, timeout=None):
        return f"ran: {self._command!r}\n", ""


def _fake_popen(seen: list) -> None:
    """（工厂）返回记录调用并把 Popen 指向 _FakePopen 的替身。"""

    def fake_popen(command, *args, **kwargs):
        seen.append(command)
        return _FakePopen(command)

    return fake_popen


# ================================================================
# 1–6  vault_guard（#179 虚拟路由按链接真实落点重判）
# ================================================================


def test_vault_link_landing_inside_root_allowed(swarm_base):
    """1) 链接落点根内：/vault/Inbox/alias -> vault/Inbox/realtarget（同根）。

    真实写落点顶层仍是 Inbox 可写区 → 按落点放行（不误伤根内别名）。
    """
    env = _VaultEnv(swarm_base, "t01")
    try:
        target = env.vault / "Inbox" / "realtarget"
        target.mkdir()
        try:
            env.junction(env.vault / "Inbox" / "alias", target)
        except _JunctionError as e:
            pytest.skip(f"junction 构造失败: {e}")
        mw = VaultWriteGuardMiddleware(vault_path=str(env.vault))
        assert mw.block(_view("write_file", "/vault/Inbox/alias/secret.md")) is None
    finally:
        env.teardown()


def test_vault_link_escape_outside_root_fail_closed(swarm_base):
    """2) 链接落点根外：/vault/Inbox/esc -> 根外目录 → 逃出根 fail-closed 拦截。

    读类工具（read_file）不在写门内，不受影响。
    """
    env = _VaultEnv(swarm_base, "t02")
    try:
        try:
            env.junction(env.vault / "Inbox" / "esc", env.outside)
        except _JunctionError as e:
            pytest.skip(f"junction 构造失败: {e}")
        mw = VaultWriteGuardMiddleware(vault_path=str(env.vault))
        msg = _blocked(mw.block(_view("write_file", "/vault/Inbox/esc/secret.md")))
        assert "/vault/Inbox/esc/secret.md" in msg, f"拦截消息应指认原路径: {msg!r}"
        # 只读工具不门控
        assert mw.block(_view("read_file", "/vault/Inbox/esc/secret.md")) is None
    finally:
        env.teardown()


def test_vault_junction_chain_nested(swarm_base):
    """3) junction 套 junction：vault/Inbox/a -> 根外 mid，mid/b -> vault/Reports，

    mid/b2 -> vault/Notes。多重链接链逐级跟随后按真实落点判：
    - a/b 落 Reports（可写）→ 放行；
    - a/b2 落 Notes（只读）→ 拦截；
    - a/c.md 落根外 mid → fail-closed。
    """
    env = _VaultEnv(swarm_base, "t03")
    try:
        mid = env.root / "mid"
        mid.mkdir()
        try:
            env.junction(env.vault / "Inbox" / "a", mid)
            env.junction(mid / "b", env.vault / "Reports")
            env.junction(mid / "b2", env.vault / "Notes")
        except _JunctionError as e:
            pytest.skip(f"junction 构造失败: {e}")
        mw = VaultWriteGuardMiddleware(vault_path=str(env.vault))
        assert mw.block(_view("write_file", "/vault/Inbox/a/b/x.md")) is None
        _blocked(mw.block(_view("edit_file", "/vault/Inbox/a/b2/x.md")))
        _blocked(mw.block(_view("write_file", "/vault/Inbox/a/c.md")))
    finally:
        env.teardown()


def test_vault_writable_top_zone_boundaries(swarm_base):
    """4) 顶层可写区边界（值-1/值/值+1）：区内 Inbox/Reports 放行，

    区外恰好一格（InboxX / Notes）拦截；读工具与 vault 外相对路径不误伤；
    ci 文件系统上 inbox（小写）与可写区互认（#179 折叠判据）。
    """
    env = _VaultEnv(swarm_base, "t04")
    try:
        mw = VaultWriteGuardMiddleware(vault_path=str(env.vault))
        # 区内（值）
        assert mw.block(_view("write_file", "/vault/Inbox/a.md")) is None
        assert mw.block(_view("edit_file", "/vault/Reports/b.md")) is None
        # 区外恰好一格（值+1：多一个字符 / 换到只读区）
        _blocked(mw.block(_view("write_file", "/vault/InboxX/a.md")))
        _blocked(mw.block(_view("delete", "/vault/Notes/c.md")))
        # 只读区读取不误伤；vault 外相对路径放行（既有判定保留）
        assert mw.block(_view("read_file", "/vault/Notes/d.md")) is None
        assert mw.block(_view("write_file", "notes/rel.md")) is None
        # ci 折叠边界（Windows NTFS）：小写 inbox 与可写区互认
        if _CASE_INSENSITIVE_FS:
            assert mw.block(_view("write_file", "/vault/inbox/e.md")) is None
        else:
            _blocked(mw.block(_view("write_file", "/vault/inbox/e.md")))
    finally:
        env.teardown()


def test_vault_dotdot_segments_normalized(swarm_base):
    """5) .. 段归一：虚拟尾段拼真实根后 realpath 归一并重判根内含性 + 顶层可写区。"""
    env = _VaultEnv(swarm_base, "t05")
    try:
        mw = VaultWriteGuardMiddleware(vault_path=str(env.vault))
        # .. 逃到只读区 → 拦截
        _blocked(mw.block(_view("write_file", "/vault/Inbox/../Notes/x.md")))
        # .. 归一后仍在可写区 → 放行
        assert mw.block(_view("write_file", "/vault/Inbox/../Inbox/x.md")) is None
        assert (
            mw.block(_view("write_file", "/vault/Reports/sub/../../Reports/y.md"))
            is None
        )
    finally:
        env.teardown()


def test_vault_real_absolute_paths_regression(swarm_base):
    """6) 真实绝对路径既有判定不被 #179 新逻辑误伤（回归）。

    vault 内真实绝对路径按落点映射回 /vault/... 同判；vault 外真实路径原样放行。
    """
    env = _VaultEnv(swarm_base, "t06")
    try:
        mw = VaultWriteGuardMiddleware(vault_path=str(env.vault))
        in_abs = str(env.vault / "Inbox" / "real.md")
        notes_abs = str(env.vault / "Notes" / "n.md")
        out_abs = str(env.outside / "o.md")
        assert mw.block(_view("write_file", in_abs)) is None
        _blocked(mw.block(_view("write_file", notes_abs)))
        assert mw.block(_view("write_file", out_abs)) is None
    finally:
        env.teardown()


# ================================================================
# 7–10  scheduler save_path 复检（#242）
# ================================================================


def test_save_path_junction_escape_root_rejected(swarm_base):
    """7) save_path 目标为指向根外目录的 junction → 解析后复检拒（#242 越界分支）。"""
    env = _VaultEnv(swarm_base, "t07")
    try:
        try:
            env.junction(env.vault / "Inbox" / "esc", env.outside)
        except _JunctionError as e:
            pytest.skip(f"junction 构造失败: {e}")
        cfg = _cfg(env.root)
        with pytest.raises(ScheduleConfigError, match="已逃逸真实根"):
            resolve_save_path(cfg, "vault:Inbox/esc/")
        assert list(env.outside.iterdir()) == [], "复检失败路径不得在根外留下任何目录"
    finally:
        env.teardown()


def test_save_path_junction_inside_root_writable_allowed(swarm_base):
    """8) save_path 指向根内可写区 junction → 允许（不误伤根内别名）。"""
    env = _VaultEnv(swarm_base, "t08")
    try:
        target = env.vault / "Reports" / "target"
        target.mkdir()
        try:
            env.junction(env.vault / "Inbox" / "link", target)
        except _JunctionError as e:
            pytest.skip(f"junction 构造失败: {e}")
        cfg = _cfg(env.root)
        resolved = resolve_save_path(cfg, "vault:Inbox/link")
        assert resolved == target.resolve(), f"应解析到真实落点: {resolved}"
        assert resolved.is_dir()
    finally:
        env.teardown()


def test_save_path_missing_tail_and_junction_parent_toctou(swarm_base):
    """9) 先建后判 TOCTOU 面（按实现语义断言）：

    (a) 尾段不存在 → resolve 词法追加、父链复检 → 放行且路径确实不存在；
    (b) 父目录 junction 指向根外 + 新尾段 sub/ → 「父链接 + 新建子目录」
        逃逸被同一复检捕获（resolve 只跟随已存在父链，尾段词法追加）。
    """
    env = _VaultEnv(swarm_base, "t09")
    try:
        cfg = _cfg(env.root)
        # (a) 不存在的尾段：放行（不预创建）
        p = resolve_save_path(cfg, "vault:Inbox/newdir/")
        assert not p.exists(), "复检不得预创建目录"
        # (b) 父 junction 逃逸
        try:
            env.junction(env.vault / "Inbox" / "esc2", env.outside)
        except _JunctionError as e:
            pytest.skip(f"junction 构造失败: {e}")
        with pytest.raises(ScheduleConfigError, match="已逃逸真实根"):
            resolve_save_path(cfg, "vault:Inbox/esc2/sub/")
        assert not (env.outside / "sub").exists(), "复检拒绝路径不得创建根外目录"
    finally:
        env.teardown()


def test_save_path_scheduled_task_zone_bypass_blocked(swarm_base):
    """10) #242 原始场景：定时任务借 vault 内 junction 绕过可写区（Inbox 串到 Notes）。

    字符串级（顶层 Inbox）通过、解析后顶层实际段 Notes 不在可写区 → 拒；
    对照：字符串级 vault:Notes/ 直接拒（可写区校验），vault:Reports/ 放行。
    """
    env = _VaultEnv(swarm_base, "t10")
    try:
        try:
            env.junction(env.vault / "Inbox" / "sneaky", env.vault / "Notes")
        except _JunctionError as e:
            pytest.skip(f"junction 构造失败: {e}")
        cfg = _cfg(env.root)
        with pytest.raises(ScheduleConfigError, match="顶层实际段不在 vault 可写区"):
            resolve_save_path(cfg, "vault:Inbox/sneaky")
        # 对照：字符串级只读区直接拒（无链接也拦）
        with pytest.raises(ScheduleConfigError, match="不在 vault 可写区"):
            validate_schedule_save_path("vault:Notes/")
        # 对照：可写区正常路径放行
        assert (
            resolve_save_path(cfg, "vault:Reports/")
            == (cfg.vault_path / "Reports").resolve()
        )
    finally:
        env.teardown()


# ================================================================
# 11–16  shell_backend L1 多行拦截 + 虚拟前缀守卫
# ================================================================


def test_shell_windows_multiline_lf_blocked(monkeypatch):
    """11) Windows 单 \\n 多行 → 执行前拦截 exit 1 + 可行动指引，Popen 根本没跑。"""
    import src.shell_backend as sb

    b = InheritedEnvShellBackend(root_dir=".", virtual_mode=False)
    monkeypatch.setattr(sb, "_IS_WINDOWS", True)
    seen: list = []
    monkeypatch.setattr(sb.subprocess, "Popen", _fake_popen(seen))
    res = b.execute("dir\necho hi")
    assert res.exit_code == 1
    assert "多行" in res.output, f"应有多行拦截指引: {res.output!r}"
    assert "write_file" in res.output, "指引应指路 write_file 落盘"
    assert not seen, "多行命令必须执行前拦截，subprocess.Popen 不应被调用"


def test_shell_windows_multiline_crlf_blocked(monkeypatch):
    """12) \\r\\n 多行（Windows 常见换行）→ 同样拦截。"""
    import src.shell_backend as sb

    b = InheritedEnvShellBackend(root_dir=".", virtual_mode=False)
    monkeypatch.setattr(sb, "_IS_WINDOWS", True)
    seen: list = []
    monkeypatch.setattr(sb.subprocess, "Popen", _fake_popen(seen))
    res = b.execute("dir\r\necho hi")
    assert res.exit_code == 1
    assert "多行" in res.output
    assert not seen


def test_shell_trailing_lone_newline_boundary(monkeypatch):
    """13) 边界（值-1/值）：无换行单行放行；尾随孤立 \\n 按实现判定——

    守卫只认内嵌换行，`"dir\\n"` 仍判多行拦截（cmd 尾随换行无害，
    但守卫不可区分、宁可 fail-safe；本用例按实现锁定该边界语义）。
    """
    import src.shell_backend as sb

    b = InheritedEnvShellBackend(root_dir=".", virtual_mode=False)
    monkeypatch.setattr(sb, "_IS_WINDOWS", True)
    seen: list = []
    monkeypatch.setattr(sb.subprocess, "Popen", _fake_popen(seen))
    # 值-1：单行无换行 → 放行
    ok = b.execute("dir")
    assert ok.exit_code == 0
    assert seen == ["dir"]
    # 值：尾随单个 \\n → 按实现仍拦截
    blocked = b.execute("dir\n")
    assert blocked.exit_code == 1, f"尾随 \\n 按实现应拦截: {blocked.output!r}"
    assert "多行" in blocked.output
    assert seen == ["dir"], "尾随换行命令也不应触达 Popen"


def test_shell_single_line_and_and_not_hurt(monkeypatch):
    """14) `&&` 链接单行多命令 → 放行不误伤（指引本身推荐姿势）。"""
    import src.shell_backend as sb

    b = InheritedEnvShellBackend(root_dir=".", virtual_mode=False)
    monkeypatch.setattr(sb, "_IS_WINDOWS", True)
    seen: list = []
    monkeypatch.setattr(sb.subprocess, "Popen", _fake_popen(seen))
    res = b.execute("dir && echo ok")
    assert res.exit_code == 0
    assert seen == ["dir && echo ok"]


def test_shell_posix_multiline_passthrough(monkeypatch):
    """15) POSIX shell 多行命令原样放行（L1 守卫仅 Windows）。"""
    import src.shell_backend as sb

    b = InheritedEnvShellBackend(root_dir=".", virtual_mode=False)
    monkeypatch.setattr(sb, "_IS_WINDOWS", False)
    monkeypatch.setattr(sb, "_IS_POSIX", True)
    seen: list = []
    monkeypatch.setattr(sb.subprocess, "Popen", _fake_popen(seen))
    res = b.execute("echo a\necho b")
    assert res.exit_code == 0
    assert seen == ["echo a\necho b"], "POSIX 多行必须原样透传给 shell"


def test_shell_virtual_prefix_guard(monkeypatch):
    """16) 虚拟前缀 /workspace/ 在 execute 中 → 执行前拦截并指路；

    URL 路径段（https://…/workspace/）不误伤；守卫先于多行守卫（顺序面）。
    """
    import src.shell_backend as sb

    b = InheritedEnvShellBackend(
        root_dir=".",
        virtual_mode=False,
        virtual_prefixes=("/workspace/",),
        prefix_map={"/workspace/": "D:\\proj"},
    )
    monkeypatch.setattr(sb, "_IS_WINDOWS", True)
    seen: list = []
    monkeypatch.setattr(sb.subprocess, "Popen", _fake_popen(seen))

    # 值：shell 里的虚拟前缀 → 拦截 + 指路（含 prefix_map 真实目录提示）
    res = b.execute("cat /workspace/notes.md")
    assert res.exit_code == 1
    assert "虚拟前缀" in res.output
    assert "D:\\proj" in res.output, "应给出前缀对应真实目录"
    assert not seen

    # 值-1：URL 路径段不是虚拟前缀 → 放行不误伤
    ok = b.execute("curl https://example.com/workspace/x")
    assert ok.exit_code == 0
    assert seen == ["curl https://example.com/workspace/x"]

    # 守卫顺序：虚拟前缀守卫先于多行守卫
    res2 = b.execute("/workspace/x\nls")
    assert res2.exit_code == 1
    assert "虚拟前缀" in res2.output
    assert "多行" not in res2.output, "守卫顺序：虚拟前缀先触发，不得报多行"


# ================================================================
# 17–18  permissions.extract_command_prefix（两级 shell 包装 + 边界回落）
# ================================================================


def test_prefix_two_level_nesting():
    """17) 两级嵌套 shell 包装：只剥一级，二级保留（不递归剥离）。"""
    # 值：powershell -Command "git status" → 剥到内层命令 git
    assert extract_command_prefix('powershell -Command "git status"') == "git"
    # 外层 cmd /c + 内层 powershell -Command → 仅剥一级，返回内层首 token
    assert (
        extract_command_prefix('cmd /c "powershell -Command git status"')
        == "powershell"
    )
    # wsl -e + 嵌套 powershell → 同样不双剥
    assert (
        extract_command_prefix("wsl -e powershell -Command git status") == "powershell"
    )
    # 单破折号 -c 变体（powershell|pwsh 的 -Command/-c 都算）
    assert extract_command_prefix("powershell -c 'git status'") == "git"
    # bash -x（非 -c 标志）不识别为包装 → 首 token 原样
    assert extract_command_prefix("bash -x ls") == "bash"


def test_prefix_wrapper_forms_and_fallbacks():
    """18) 各包装形态 + 回落语义（#255 文档修正边界）+ 只读启发式表。"""
    # 值：各包装形态剥到内层命令
    assert extract_command_prefix('bash -c "git status"') == "git"
    assert extract_command_prefix("sh -c 'echo hi'") == "echo"
    assert extract_command_prefix("pwsh -c 'git status'") == "git"
    assert extract_command_prefix("cmd /c dir") == "dir"
    assert extract_command_prefix("wsl -e whoami") == "whoami"
    # 边界（值-1）：空 / 全空白 → "*"（整工具回落）
    assert extract_command_prefix("") == "*"
    assert extract_command_prefix("   ") == "*"
    # 边界：bash -c 无内容 → "*"
    assert extract_command_prefix("bash -c") == "*"
    # 边界：shlex 引号错配 → 空格切分回落，首 token 保留引号字符（保守）
    assert extract_command_prefix('"git status') == '"git'
    # PowerShell cmdlet 首 token 小写化
    assert extract_command_prefix("Get-ChildItem D:\\") == "get-childitem"
    # 只读启发式表：前 1–2 token、大小写不敏感
    assert heuristic_safe("git status") is True
    assert heuristic_safe("GIT STATUS") is True
    assert heuristic_safe("dir") is True
    assert heuristic_safe("git push") is False, "写操作不得命中只读启发式"
    assert heuristic_safe("") is False
    # 表成员回归：只含只读命令
    assert "git status" in HEURISTIC_SAFE_COMMANDS
    assert "git push" not in HEURISTIC_SAFE_COMMANDS


# ================================================================
# 19  permissions.approve_prefix（字符串规则升格 + fnmatch 最后匹配胜出）
# ================================================================


def _perm_state(tools: dict) -> dict:
    return {
        "default": "ask",
        "tools": tools,
        "hooks": [],
        "thread_id": "t",
        "project_root": None,
    }


def test_approve_prefix_promotion_and_fnmatch_boundaries():
    """19) 字符串规则升格 {"*": 原值} 后追加前缀键；fnmatch 最后匹配胜出边界。"""
    # 值：字符串规则升格 + 前缀键追加（插入序 "*" 在前）
    st = _perm_state({"execute": "ask"})
    approve_prefix(st, "git")
    assert st["tools"]["execute"] == {"*": "ask", "git *": "allow"}
    assert list(st["tools"]["execute"]) == ["*", "git *"], "升格先、前缀键后"
    # fnmatch 最后匹配胜出边界："git *" 命中带参命令；#362 起尾随空格模式
    # 也命中裸命令（"git" 前缀 + 结尾），相似前缀（npm）仍不命中
    r = {"*": "ask", "git *": "allow"}
    assert resolve_tool_action(r, "git status") == "allow"
    assert resolve_tool_action(r, "git push origin main") == "allow"
    assert resolve_tool_action(r, "git") == "allow", "#362: 裸 git 命中 'git *'（尾随空格模式特例）"
    assert resolve_tool_action(r, "npm i") == "ask"
    # dict 规则原位追加（不重升格）
    st2 = _perm_state({"execute": {"*": "deny", "git *": "allow"}})
    approve_prefix(st2, "npm")
    assert st2["tools"]["execute"] == {"*": "deny", "git *": "allow", "npm *": "allow"}
    # 非法字符串规则升格回落 "ask"（保守、不崩）
    st3 = _perm_state({"execute": "bogus"})
    approve_prefix(st3, "git")
    assert st3["tools"]["execute"] == {"*": "ask", "git *": "allow"}
    # 边界（值-1/值）：空 prefix → 字符串规则整工具 allow
    st4 = _perm_state({"execute": "ask"})
    approve_prefix(st4, "")
    assert st4["tools"]["execute"] == "allow"
    # 边界（值+1）："*" prefix + dict 规则 → "*" 键置 allow（非整工具升格）
    st5 = _perm_state({"execute": {"*": "ask", "git *": "allow"}})
    approve_prefix(st5, "*")
    assert st5["tools"]["execute"] == {"*": "allow", "git *": "allow"}


# ================================================================
# 20  skill_discovery.fuzzy_filter_skills（四档 + tie-breaker + 空 query/limit 边界）
# ================================================================


def _skill(name: str) -> SkillMeta:
    return SkillMeta(
        name=name,
        description="",
        virtual_path=f"/skills/{name}",
        layer="user",
    )


def _names(items: list[SkillMeta]) -> list[str]:
    return [m.name for m in items]


def test_fuzzy_four_tiers_and_tiebreak_boundaries():
    """20) 四档 精确>前缀>子串>子序列 + 子序列档 tie-breaker + 空 query/limit 边界。"""

    def sk(*names: str) -> list[SkillMeta]:
        return [_skill(n) for n in names]

    # 四档档序：精确 > 前缀 > 子串 > 子序列（不跨档混排）
    assert _names(
        fuzzy_filter_skills(sk("alpha", "alphabet", "my-alpha", "m-a-l-p-h-a"), "alpha")
    ) == [
        "alpha",
        "alphabet",
        "my-alpha",
        "m-a-l-p-h-a",
    ]
    # 子序列档 tie-breaker 1：命中块更少（更连续）者优先
    assert _names(fuzzy_filter_skills(sk("axbxc", "axbc"), "abc")) == ["axbc", "axbxc"]
    # tie-breaker 2：同块数 → 短名优先
    assert _names(fuzzy_filter_skills(sk("axxb", "axb"), "ab")) == ["axb", "axxb"]
    # tie-breaker 3：同块数同长度 → 名称序
    assert _names(fuzzy_filter_skills(sk("axc", "a-c"), "ac")) == ["a-c", "axc"]
    # 子序列可跳 '-' / 任意字母，大小写不敏感
    assert _names(fuzzy_filter_skills(sk("book-meeting-room", "zz"), "bkmtg")) == [
        "book-meeting-room",
    ]
    assert _names(fuzzy_filter_skills(sk("book-meeting-room", "zz"), "BOOKMTG")) == [
        "book-meeting-room",
    ]
    # 空 query：前 limit 条（值-1/值/值+1）；按实现锁定「输入序」（docstring 声称
    # 名称序——故意乱序输入区分二者，见缺陷报告）
    unsorted = sk("zz", "aa", "mm", "bb", "cc")
    assert _names(fuzzy_filter_skills(unsorted, "")) == [
        "zz",
        "aa",
        "mm",
        "bb",
        "cc",
    ], (
        "空 query 按输入序取前 limit（实现）；docstring 称「名称序」——文档/实现不一致已记录"
    )
    # 25 条名称序输入（s00..s24）的 limit 边界
    s_names = [f"s{i:02d}" for i in range(25)]
    scat = [_skill(n) for n in s_names]
    assert _names(fuzzy_filter_skills(scat, "")) == s_names[:20], "默认 limit=20"
    assert _names(fuzzy_filter_skills(scat, "", limit=19)) == s_names[:19]
    assert _names(fuzzy_filter_skills(scat, "", limit=21)) == s_names[:21], (
        "值+1：截断到 21"
    )
    # 非空 query（前缀档全中）同边界
    assert _names(fuzzy_filter_skills(scat, "s", limit=19)) == s_names[:19]
    assert _names(fuzzy_filter_skills(scat, "s", limit=20)) == s_names[:20]
    assert _names(fuzzy_filter_skills(scat, "s", limit=21)) == s_names[:21]
    # 无匹配 = []
    assert _names(fuzzy_filter_skills(scat, "zz")) == []
