"""#377 worktree 隔离层测试（create/list/remove + 子代理绑定 + 隔离规则 + HITL force 确认）。

覆盖 issue #377 验收口径：
- AC① create 验证目录+分支+最新基线；幂等（重复 create 返回现有信息不重建）
- AC② 绑定子代理：worktree 内文件编辑放行 / 项目根文件写拒绝 / execute 默认根在 worktree
- AC③ 同 worktree 第二次绑定拒绝（占用冲突可行动错误）；不同 worktree 互不影响
- AC④ remove：干净 → OK；脏 → 拒绝且目录保留；force（人工确认拒绝）→ 不删
- AC⑤ 非 git 项目 → 可行动错误不炸
- 纯路径规则（file_path_rule / workdir_rule / 指令文件白名单）单测直断

测试纪律（AGENTS.md）：自建目录（tmp_path 基 temp WinError-5 中毒史）；
git 子进程真实执行（临时仓库）；线程同步用 Event（#364 后台路径）。
"""

import os
import shutil
import subprocess
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

import src.worktrees as wt
from src.worktrees import (
    OccupancyRegistry,
    WorktreeBinding,
    WorktreeError,
    WorktreeIsolationMiddleware,
    WorktreeManager,
    WorktreeManifest,
    binding_scope,
    current_binding,
    file_path_rule,
    is_instruction_file,
    path_in_worktree,
    resolve_scoped,
    workdir_rule,
)

_TIMEOUT = 10.0
_SEQ = 0


def _base() -> Path:
    """自建目录纪律（#364 同款）：不依赖 tmp_path。"""
    global _SEQ
    _SEQ += 1
    base = Path(os.environ.get("TEMP", "/tmp")) / f"jarvis_wt377_{os.getpid()}_{_SEQ}_{uuid.uuid4().hex[:6]}"
    os.makedirs(base)
    return base


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
    ).stdout.strip()


def _mk_repo(name: str = "repo") -> tuple[Path, Path]:
    """建临时 git 仓库（main 分支 + 初始提交）；返回 (repo, base)。"""
    base = _base()
    repo = base / name
    os.makedirs(repo)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo, base


def _mk_manager(name: str = "repo") -> tuple[WorktreeManager, Path, Path]:
    repo, base = _mk_repo(name)
    mgr = WorktreeManager(repo, manifest=WorktreeManifest(project_root=repo))
    return mgr, repo, base


# ---------------------------------------------------------------------------
# 纯路径规则（无 I/O）
# ---------------------------------------------------------------------------

#: 平台原生合成路径根（os.name 分支：Windows 盘符 / POSIX 根）。纯规则测试不触
#: I/O，但合成绝对路径必须在**本平台的** ``Path.is_absolute()`` 语义下为绝对——
#: 硬编码 Windows 盘符在 Linux 被判为相对路径 → 拼进 worktree，「worktree 外」
#: 断言全部失效（ubuntu CI 6 红，#377 验证反馈）。
_ROOT = "D:/" if os.name == "nt" else "/"


def _p(*parts: str) -> str:
    """平台原生绝对路径：_p('wt') → Windows 'D:/wt' / Linux '/wt'。"""
    return _ROOT + "/".join(parts)


def test_path_in_worktree_boundaries():
    assert path_in_worktree(_p("r"), _p("r")) is True
    assert path_in_worktree(_p("r"), _p("r", "sub", "file.py")) is True
    assert path_in_worktree(_p("r"), _p("r-other", "x")) is False  # 前缀相似不算
    assert path_in_worktree(_p("r"), _p("other")) is False
    # Windows 分隔符归一（_norm 统一 /）：反斜杠形态与正斜杠等价
    assert path_in_worktree(_p("r").replace("/", "\\"), _p("r", "sub")) is True


def test_resolve_scoped_relative_and_absolute():
    # 相对路径以 worktree 为基准拼接
    assert resolve_scoped(_p("wt"), "a/b.py").replace("\\", "/") == _p("wt", "a", "b.py")
    # 绝对路径（平台原生形态）→ 归一后原样
    got = resolve_scoped(_p("wt"), _p("elsewhere", "x.py")).replace("\\", "/")
    assert got == _p("elsewhere", "x.py")


def test_file_path_rule_worktree_inside_write_ok():
    assert file_path_rule(_p("wt"), _p("proj"), "src/a.py", write=True) is None
    assert file_path_rule(_p("wt"), _p("proj"), _p("wt", "deep", "x.md"), write=True) is None
    assert file_path_rule(_p("wt"), _p("proj"), _p("wt"), write=False) is None


def test_file_path_rule_outside_write_denied():
    r = file_path_rule(_p("wt"), _p("proj"), _p("proj", "secret.md"), write=True)
    assert r is not None and "拒绝" in r
    # 相对路径解析到 worktree 内 → 放行（resolve_scoped 语义：相对=worktree 基准）
    assert file_path_rule(_p("wt"), _p("proj"), "src/a.py", write=True) is None
    # 绝对路径在 worktree 外 → 拒绝
    r2 = file_path_rule(_p("wt"), _p("proj"), _p("elsewhere", "x.txt"), write=True)
    assert r2 is not None and "拒绝" in r2


def test_file_path_rule_outside_read_only_instruction_files():
    w, proj = _p("wt"), _p("proj")
    # 项目根直接子文件白名单 → 只读放行
    assert file_path_rule(w, proj, _p("proj", "AGENTS.md"), write=False) is None
    assert file_path_rule(w, proj, _p("proj", "CLAUDE.md"), write=False) is None
    assert file_path_rule(w, proj, _p("proj", "CONTEXT.md"), write=False) is None
    # 非白名单 → 读也拒绝
    r = file_path_rule(w, proj, _p("proj", "notes.txt"), write=False)
    assert r is not None
    # 指令文件对绑定子代理只读：写一律拒绝（无豁免）
    r2 = file_path_rule(w, proj, _p("proj", "AGENTS.md"), write=True)
    assert r2 is not None and "只读" in r2


def test_instruction_file_whitelist_is_narrow():
    # 白名单仅三个名字——不泛化到 jarvis.json / .env / 任意文件
    assert is_instruction_file(_p("wt"), _p("proj"), _p("proj", "jarvis.json")) is False
    assert is_instruction_file(_p("wt"), _p("proj"), _p("proj", ".env")) is False
    # 更深层同名文件不算（仅项目根直接子文件）
    assert is_instruction_file(_p("wt"), _p("proj"), _p("proj", "sub", "AGENTS.md")) is False
    # worktree 内同名文件不算指令文件（属 worktree 内普通文件）
    assert is_instruction_file(_p("wt"), _p("proj"), _p("wt", "AGENTS.md")) is False


def test_file_path_rule_virtual_prefix_denied():
    r = file_path_rule(_p("wt"), _p("proj"), "/workspace/x.py", write=True)
    assert r is not None and "虚拟前缀" in r


def test_workdir_rule():
    assert workdir_rule(_p("wt"), None) == (None, None)
    assert workdir_rule(_p("wt"), "") == (None, None)
    resolved, deny = workdir_rule(_p("wt"), "sub")
    assert deny is None and resolved == _p("wt", "sub")
    resolved2, deny2 = workdir_rule(_p("wt"), _p("wt", "deep"))
    assert deny2 is None and resolved2 == _p("wt", "deep")
    _, deny3 = workdir_rule(_p("wt"), _p("elsewhere"))
    assert deny3 is not None and "worktree 内" in deny3
    _, deny4 = workdir_rule(_p("wt"), "/workspace/")
    assert deny4 is not None and "虚拟前缀" in deny4


# ---------------------------------------------------------------------------
# `..` 路径穿越回归（#377 验证反馈：三形态绕过 + 项目根文件篡改 → 修复后必须拒绝；
# 每条「错误示例拦住 + 正确示例不误伤」两面）
# ---------------------------------------------------------------------------


def test_collapse_dots_lexical():
    """_collapse_dots 词法折叠单测（纯字符串语义，两平台一致）。"""
    assert wt._collapse_dots("D:/wt/issue-1/../../x") == "D:/x"
    assert wt._collapse_dots("/a/../../x") == "/x"  # 绝对路径根 .. no-op
    assert wt._collapse_dots("D:/wt/./sub/../x") == "D:/wt/x"
    assert wt._collapse_dots("D:/WT/Foo.py") == "D:/WT/Foo.py"  # 大小写保留
    assert wt._collapse_dots("../../x") == "../../x"  # 相对前导 .. 保留
    assert wt._collapse_dots("D:/wt/sub/../x") == "D:/wt/x"  # 内在折叠
    assert wt._collapse_dots("//srv/share/a/../b") == "//srv/share/b"  # UNC 根保留


def test_resolve_scoped_collapses_dotdot():
    """resolve_scoped 产物不得残留 ..（#377 穿越修复核心）。"""
    got = resolve_scoped(_p("wt"), "../../x.txt").replace("\\", "/")
    assert got == _p("x.txt")
    got2 = resolve_scoped(_p("wt"), _p("wt") + "/../../x.txt").replace("\\", "/")
    assert got2 == _p("x.txt")
    # worktree 内的 .. 折叠后仍在内（不误伤）
    got3 = resolve_scoped(_p("wt"), "sub/../x.py").replace("\\", "/")
    assert got3 == _p("wt", "x.py")


def test_path_in_worktree_dotdot_not_fooled():
    """纯前缀比较曾被 {wt}/../../x 欺骗 → 归一后必须判外。"""
    assert path_in_worktree(_p("wt"), _p("wt") + "/../../x") is False
    # worktree 内 .. 折叠后仍在内（不误伤）
    assert path_in_worktree(_p("wt"), _p("wt", "sub", "..", "x.py")) is True


def test_file_path_rule_dotdot_traversal_denied():
    """三形态穿越（验证报告 e2e 实证绕过）→ 全部拒绝；正确形态不误伤。"""
    w, proj = _p("wt", "issue-1"), _p("proj")
    # 形态1：相对 .. 越界（write_file('../../x.txt')）
    r1 = file_path_rule(w, proj, "../../escaped.txt", write=True)
    assert r1 is not None and "拒绝" in r1
    # 形态2：绝对路径内嵌 ..（write_file('{wt}/../../x.txt')）
    r2 = file_path_rule(w, proj, w + "/../../escaped.txt", write=True)
    assert r2 is not None and "拒绝" in r2
    # 形态3：edit_file('{wt}/../../<项目根>/README.md') → 项目根文件篡改被拒
    r3 = file_path_rule(w, proj, w + "/../../proj/README.md", write=True)
    assert r3 is not None and "拒绝" in r3
    # 读形态同样拒绝（README 非白名单）
    r4 = file_path_rule(w, proj, w + "/../../proj/README.md", write=False)
    assert r4 is not None
    # 指令文件经 .. 抵达项目根 → 只读放行 / 写拒绝（白名单语义不变）
    r5 = file_path_rule(w, proj, w + "/../../proj/AGENTS.md", write=False)
    assert r5 is None
    r6 = file_path_rule(w, proj, w + "/../../proj/AGENTS.md", write=True)
    assert r6 is not None and "只读" in r6
    # 正确示例不误伤：worktree 内相对/绝对/含 .. 但折叠后在内
    assert file_path_rule(w, proj, "src/a.py", write=True) is None
    assert file_path_rule(w, proj, w + "/deep/x.md", write=True) is None
    assert file_path_rule(w, proj, "sub/../x.py", write=True) is None
    assert file_path_rule(w, proj, "./x.py", write=True) is None
    assert file_path_rule(w, proj, w + "/sub/../y.md", write=True) is None


def test_workdir_rule_dotdot_denied():
    """execute workdir 同源修复：.. 越界拒绝；折叠后在内放行。"""
    w = _p("wt")
    resolved, deny = workdir_rule(w, "../../elsewhere")
    assert deny is not None and resolved is None
    resolved2, deny2 = workdir_rule(w, w + "/../../elsewhere")
    assert deny2 is not None and resolved2 is None
    # 不误伤：worktree 内相对 / 折叠后等于 worktree 根
    resolved3, deny3 = workdir_rule(w, "sub")
    assert deny3 is None and resolved3 == w + "/sub"
    resolved4, deny4 = workdir_rule(w, "sub/..")
    assert deny4 is None and resolved4 == w


# ---------------------------------------------------------------------------
# 占用注册表 + 绑定 ContextVar
# ---------------------------------------------------------------------------


def test_occupancy_bind_release_conflict():
    reg = OccupancyRegistry()
    key = _p("wt", "issue-1")
    reg.bind(key, "task-a")
    assert reg.owner_of(key) == "task-a"
    with pytest.raises(wt.WorktreeConflict):
        reg.bind(key, "task-b")  # 不同占用者 → 冲突
    reg.bind(key, "task-a")  # 同占用者幂等
    reg.release(key)
    assert reg.owner_of(key) is None


def test_binding_contextvar_scope():
    assert current_binding() is None
    b = WorktreeBinding(worktree=_p("wt"), project_root=_p("proj"), owner="o")
    with binding_scope(b):
        assert current_binding() is b
    assert current_binding() is None


# ---------------------------------------------------------------------------
# AC① create：目录 + 分支 + 最新基线；幂等
# ---------------------------------------------------------------------------


def test_create_verifies_dir_branch_base_and_idempotent():
    mgr, repo, base = _mk_manager()
    out = mgr.create(377)
    assert "worktree 已创建" in out
    rec = mgr.manifest.get(377)
    assert rec is not None
    wt_dir = Path(rec.path)
    assert wt_dir.is_dir()
    assert _git(wt_dir, "rev-parse", "--abbrev-ref", "HEAD") == "fix/issue-377"
    # 基线 = 仓库 HEAD（最新）
    assert _git(wt_dir, "rev-parse", "HEAD") == _git(repo, "rev-parse", "HEAD")
    # worktree 落在 <repo>-wt/（repo 同级）
    assert wt_dir.parent == repo.parent / f"{repo.name}-wt"
    # 幂等：重复 create 返回现有信息不重建
    out2 = mgr.create(377)
    assert "已存在（幂等返回，不重建）" in out2
    assert Path(rec.path).is_dir()  # 原目录未动


def test_create_feature_kind_and_base_param():
    mgr, repo, base = _mk_manager()
    # 第二个分支作为基线
    _git(repo, "checkout", "-b", "dev")
    (repo / "d.txt").write_text("d\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "dev")
    _git(repo, "checkout", "main")
    out = mgr.create(9, kind="feature", base="dev")
    assert "feature/issue-9" in out
    rec = mgr.manifest.get(9)
    assert _git(Path(rec.path), "rev-parse", "--abbrev-ref", "HEAD") == "feature/issue-9"
    assert _git(Path(rec.path), "rev-parse", "HEAD") == _git(repo, "rev-parse", "dev")


def test_create_invalid_kind_and_issue():
    mgr, repo, base = _mk_manager()
    with pytest.raises(WorktreeError) as ei:
        mgr.create(1, kind="hotfix")
    assert "fix 或 feature" in str(ei.value)
    with pytest.raises(WorktreeError):
        mgr.create(0)
    with pytest.raises(WorktreeError):
        mgr.create("abc")


def test_create_missing_base_actionable_error():
    mgr, repo, base = _mk_manager()
    with pytest.raises(WorktreeError) as ei:
        mgr.create(5, base="no-such-branch")
    assert "找不到基线" in str(ei.value)
    assert not (repo.parent / f"{repo.name}-wt" / "issue-5").exists()


# ---------------------------------------------------------------------------
# AC⑤ 非 git 项目 → 可行动错误不炸
# ---------------------------------------------------------------------------


def test_non_git_project_actionable_error():
    base = _base()
    plain = base / "plain"
    os.makedirs(plain)
    mgr = WorktreeManager(plain, manifest=WorktreeManifest(project_root=plain))
    with pytest.raises(WorktreeError) as ei:
        mgr.create(1)
    msg = str(ei.value)
    assert "不是 git 仓库" in msg
    assert "git init" in msg  # 可行动指引


# ---------------------------------------------------------------------------
# list / remove：干净 OK；脏拒绝 + 目录保留；force 确认
# ---------------------------------------------------------------------------


def test_list_only_tool_managed():
    mgr, repo, base = _mk_manager()
    mgr.create(11)
    text = mgr.list()
    assert "issue-11" in text and "干净" in text
    # 用户手动 worktree（无清单记录）不出现
    manual = repo.parent / "manual-wt"
    _git(repo, "worktree", "add", "-b", "manual", str(manual), "main")
    text2 = mgr.list()
    assert "issue-11" in text2
    assert "manual" not in text2


def test_remove_clean_ok():
    mgr, repo, base = _mk_manager()
    mgr.create(12)
    rec = mgr.manifest.get(12)
    out = mgr.remove(12)
    assert "已移除" in out
    assert not Path(rec.path).exists()
    assert mgr.manifest.get(12) is None
    assert not _git_ok_branch(repo, "fix/issue-12")


def _git_ok_branch(repo: Path, branch: str) -> bool:
    r = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
        capture_output=True,
    )
    return r.returncode == 0


def test_remove_dirty_refused_and_dir_kept():
    mgr, repo, base = _mk_manager()
    mgr.create(13)
    rec = mgr.manifest.get(13)
    (Path(rec.path) / "dirty.txt").write_text("x\n", encoding="utf-8")
    with pytest.raises(WorktreeError) as ei:
        mgr.remove(13)
    assert "拒绝移除" in str(ei.value)
    assert Path(rec.path).is_dir()  # 目录保留
    assert mgr.manifest.get(13) is not None  # 记录保留


def test_remove_force_confirm_rejected_no_delete():
    mgr, repo, base = _mk_manager()
    mgr.create(14)
    rec = mgr.manifest.get(14)
    (Path(rec.path) / "dirty.txt").write_text("x\n", encoding="utf-8")
    calls = []

    def _refuse():
        calls.append(1)
        return False

    # confirm 返回 False → 拒绝（WorktreeError），不删任何东西
    with pytest.raises(WorktreeError) as ei:
        mgr.remove(14, force=True, confirm=_refuse)
    assert "拒绝" in str(ei.value)
    assert calls == [1]  # confirm 被调用且仅一次
    assert Path(rec.path).is_dir()
    assert mgr.manifest.get(14) is not None


def test_remove_force_confirm_approved_deletes():
    mgr, repo, base = _mk_manager()
    mgr.create(15)
    rec = mgr.manifest.get(15)
    (Path(rec.path) / "dirty.txt").write_text("x\n", encoding="utf-8")
    out = mgr.remove(15, force=True, confirm=lambda: True)
    assert "已移除" in out
    assert not Path(rec.path).exists()


def test_remove_unknown_issue_actionable():
    mgr, repo, base = _mk_manager()
    with pytest.raises(WorktreeError) as ei:
        mgr.remove(999)
    assert "没有 issue-999 的记录" in str(ei.value)


def test_remove_occupied_refused():
    mgr, repo, base = _mk_manager()
    mgr.create(16)
    reg = OccupancyRegistry()
    mgr.occupancy = reg
    reg.bind(mgr.manifest.get(16).path, "task(x)")
    with pytest.raises(WorktreeError) as ei:
        mgr.remove(16)
    assert "占用" in str(ei.value)


# ---------------------------------------------------------------------------
# AC②③ 绑定：lookup / resolve_binding / 冲突 / 不同 worktree 独立
# ---------------------------------------------------------------------------


def test_lookup_and_resolve_binding():
    mgr, repo, base = _mk_manager()
    mgr.create(21)
    rec = mgr.manifest.get(21)
    # issue 号解析
    b = mgr.resolve_binding("21", "task-a")
    assert b.worktree == rec.path and b.owner == "task-a"
    # 路径解析
    b2 = mgr.resolve_binding(rec.path, "task-a")
    assert b2.worktree == rec.path
    # 二次绑定同 worktree → 冲突（可行动错误）
    with pytest.raises(wt.WorktreeConflict) as ei:
        mgr.resolve_binding("21", "task-b")
    assert "已被占用" in str(ei.value)
    # 不同 worktree 独立
    mgr.create(22)
    b3 = mgr.resolve_binding("22", "task-c")
    assert b3.worktree != rec.path


def test_lookup_unknown_and_missing_dir():
    mgr, repo, base = _mk_manager()
    with pytest.raises(WorktreeError) as ei:
        mgr.lookup("777")
    assert "找不到 worktree" in str(ei.value)
    mgr.create(23)
    rec = mgr.manifest.get(23)
    shutil.rmtree(rec.path)
    with pytest.raises(WorktreeError) as ei:
        mgr.lookup("23")
    assert "目录不存在" in str(ei.value)


# ---------------------------------------------------------------------------
# 隔离中间件：无绑定 no-op / 绑定拒绝 / 相对路径重写 / execute 默认根
# ---------------------------------------------------------------------------


class _Req:
    """中间件请求假件（tool_call + args 可变 dict——重写传播语义与 HITL edit 同）。"""

    def __init__(self, name: str, args: dict, tid: str = "c1"):
        self.tool_call = {"name": name, "id": tid, "args": args}


class _Handler:
    """handler 假件：记录收到的 request 并返回哨兵。"""

    def __init__(self):
        self.seen = []

    def __call__(self, request):
        self.seen.append(request)
        return f"OK:{request.tool_call['name']}"


def _mw_binding(worktree: str | None = None, project_root: str | None = None):
    return WorktreeBinding(
        worktree=worktree or _p("wt"), project_root=project_root or _p("proj"), owner="t"
    )


def test_middleware_no_binding_noop():
    mw = WorktreeIsolationMiddleware()
    h = _Handler()
    req = _Req("write_file", {"file_path": _p("anything", "x.py")})
    assert mw.wrap_tool_call(req, h) == "OK:write_file"
    assert h.seen[0] is req  # 原样透传（args 未动）


def test_middleware_binding_denies_outside_write():
    mw = WorktreeIsolationMiddleware()
    h = _Handler()
    b = _mw_binding()
    req = _Req("write_file", {"file_path": _p("proj", "secret.md")})
    token = wt.set_binding(b)
    try:
        out = mw.wrap_tool_call(req, h)
    finally:
        wt.reset_binding(token)
    assert h.seen == []  # 未放行（error ToolMessage，不进 handler）
    assert getattr(out, "status", None) == "error"
    assert "拒绝" in out.content


def test_middleware_binding_allows_inside_and_rewrites_relative():
    mw = WorktreeIsolationMiddleware()
    h = _Handler()
    b = _mw_binding()
    req = _Req("write_file", {"file_path": "src/a.py"})
    token = wt.set_binding(b)
    try:
        out = mw.wrap_tool_call(req, h)
    finally:
        wt.reset_binding(token)
    assert out == "OK:write_file"
    # 相对路径已重写为 worktree 内绝对路径（HITL edit 同款 args 改写）
    assert req.tool_call["args"]["file_path"] == _p("wt", "src", "a.py")


def test_middleware_binding_read_instruction_file_ok():
    mw = WorktreeIsolationMiddleware()
    h = _Handler()
    b = _mw_binding()
    req = _Req("read_file", {"file_path": _p("proj", "AGENTS.md")})
    token = wt.set_binding(b)
    try:
        out = mw.wrap_tool_call(req, h)
    finally:
        wt.reset_binding(token)
    assert out == "OK:read_file"


def test_middleware_execute_default_root_is_worktree():
    from src.execute_workdir import workdir_context

    mw = WorktreeIsolationMiddleware()
    seen_wd = []

    def handler(req):
        seen_wd.append(workdir_context.get())
        return "OK"

    b = _mw_binding()
    req = _Req("execute", {"command": "pwd"})
    token = wt.set_binding(b)
    try:
        out = mw.wrap_tool_call(req, handler)
    finally:
        wt.reset_binding(token)
    assert out == "OK"
    assert seen_wd == [_p("wt")]  # 默认根 = worktree 根
    assert workdir_context.get() is None  # finally 复位


def test_middleware_execute_explicit_workdir_resolved_or_denied():
    from src.execute_workdir import workdir_context

    mw = WorktreeIsolationMiddleware()
    seen = []

    def handler(req):
        seen.append(workdir_context.get())
        return "OK"

    b = _mw_binding()
    # 显式 workdir 在 worktree 内 → 解析后路径
    req = _Req("execute", {"command": "ls", "workdir": "sub"})
    token = wt.set_binding(b)
    try:
        mw.wrap_tool_call(req, handler)
    finally:
        wt.reset_binding(token)
    assert seen == [_p("wt", "sub")]
    # 显式 workdir 在 worktree 外 → 拒绝
    h2 = _Handler()
    req2 = _Req("execute", {"command": "ls", "workdir": _p("elsewhere")})
    token2 = wt.set_binding(b)
    try:
        out2 = mw.wrap_tool_call(req2, h2)
    finally:
        wt.reset_binding(token2)
    assert h2.seen == []
    assert "拒绝" in out2.content


def test_middleware_binding_denies_dotdot_escape():
    """#377 穿越回归（中间件层，验证报告三形态）：→ error ToolMessage，
    handler 不调用（文件不落地）；正确相对路径放行且重写为折叠后绝对路径。"""
    mw = WorktreeIsolationMiddleware()
    w = _p("wt", "issue-1")
    b = _mw_binding(worktree=w, project_root=_p("proj"))

    def _call(name: str, path: str):
        h = _Handler()
        req = _Req(name, {"file_path": path})
        token = wt.set_binding(b)
        try:
            return mw.wrap_tool_call(req, h), h, req
        finally:
            wt.reset_binding(token)

    # 形态1：相对 .. 越界（write_file('../../x.txt')）
    out1, h1, _ = _call("write_file", "../../escaped.txt")
    assert h1.seen == [] and getattr(out1, "status", None) == "error"
    assert "拒绝" in out1.content
    # 形态2：绝对路径内嵌 ..（write_file('{wt}/../../x.txt')）
    out2, h2, _ = _call("write_file", w + "/../../escaped.txt")
    assert h2.seen == [] and getattr(out2, "status", None) == "error"
    # 形态3：edit_file 项目根 README（经 ..）——AC② 明示应拒绝的操作
    out3, h3, _ = _call("edit_file", w + "/../../proj/README.md")
    assert h3.seen == [] and getattr(out3, "status", None) == "error"
    # 正确示例不误伤：worktree 内相对路径（含 .. 但折叠后在内）放行 + 重写
    out4, h4, req4 = _call("write_file", "sub/../x.py")
    assert out4 == "OK:write_file" and len(h4.seen) == 1
    assert req4.tool_call["args"]["file_path"] == _p("wt", "issue-1", "x.py")


def test_middleware_execute_dotdot_workdir_denied():
    """#377 穿越回归：execute 显式 workdir 经 .. 越界 → 拒绝（handler 不调用）。"""
    from src.execute_workdir import workdir_context

    mw = WorktreeIsolationMiddleware()
    seen = []

    def handler(req):
        seen.append(workdir_context.get())
        return "OK"

    b = _mw_binding()
    req = _Req("execute", {"command": "ls", "workdir": "../../elsewhere"})
    token = wt.set_binding(b)
    try:
        out = mw.wrap_tool_call(req, handler)
    finally:
        wt.reset_binding(token)
    assert seen == []  # 未放行
    assert "拒绝" in out.content


def test_middleware_other_tools_pass_through():
    mw = WorktreeIsolationMiddleware()
    h = _Handler()
    b = _mw_binding()
    req = _Req("task", {"description": "x"})
    token = wt.set_binding(b)
    try:
        out = mw.wrap_tool_call(req, h)
    finally:
        wt.reset_binding(token)
    assert out == "OK:task" and h.seen[0] is req


# ---------------------------------------------------------------------------
# force 移除 HITL 确认（doom 同款 payload；YOLO 自动批准；无通道拒绝）
# ---------------------------------------------------------------------------


def _force_state(**kw):
    state = {"doom_hitl": True, "thread_id": "t1", "yolo_threads": set()}
    state.update(kw)
    return state


def test_force_confirm_yolo_auto_approves(monkeypatch):
    called = []
    monkeypatch.setattr(wt, "_force_interrupt", lambda p: called.append(p) or None)
    mgr, repo, base = _mk_manager()
    mgr.create(31)
    (Path(mgr.manifest.get(31).path) / "d.txt").write_text("x\n", encoding="utf-8")
    confirm = wt._make_force_confirmer(_force_state(yolo_threads={"t1"}), mgr, 31)
    assert confirm() is True
    assert called == []  # YOLO 不弹 interrupt


def test_force_confirm_no_channel_refuses(monkeypatch):
    called = []
    monkeypatch.setattr(wt, "_force_interrupt", lambda p: called.append(p) or None)
    mgr, repo, base = _mk_manager()
    mgr.create(32)
    (Path(mgr.manifest.get(32).path) / "d.txt").write_text("x\n", encoding="utf-8")
    # 无 doom HITL 通道（headless）→ fail-safe 拒绝
    confirm = wt._make_force_confirmer({"thread_id": "t1"}, mgr, 32)
    assert confirm() is False
    assert called == []
    # sched-* 线程 → 拒绝
    confirm2 = wt._make_force_confirmer(_force_state(thread_id="sched-x"), mgr, 32)
    assert confirm2() is False


def test_force_confirm_interrupt_approve_and_reject(monkeypatch):
    """interrupt 通道：approve → True；reject → False（fail-safe 不删）。"""
    payloads = []
    decision = {"type": "approve"}

    def fake_interrupt(payload):
        payloads.append(payload)
        return {"decisions": [dict(decision)]}

    monkeypatch.setattr(wt, "_force_interrupt", fake_interrupt)
    mgr, repo, base = _mk_manager()
    mgr.create(33)
    (Path(mgr.manifest.get(33).path) / "d.txt").write_text("x\n", encoding="utf-8")
    confirm = wt._make_force_confirmer(_force_state(), mgr, 33)
    # approve → True
    decision["type"] = "approve"
    assert confirm() is True
    assert payloads and payloads[0]["action_requests"][0]["name"] == "worktree_remove"
    # reject → False（fail-safe）
    decision["type"] = "reject"
    assert confirm() is False


def test_force_interrupt_payload_shape(monkeypatch):
    captured = []
    monkeypatch.setattr(
        wt, "_force_interrupt", lambda p: captured.append(p) or {"decisions": [{"type": "approve"}]}
    )
    mgr, repo, base = _mk_manager()
    mgr.create(34)
    (Path(mgr.manifest.get(34).path) / "d.txt").write_text("x\n", encoding="utf-8")
    confirm = wt._make_force_confirmer(_force_state(), mgr, 34)
    assert confirm() is True
    payload = captured[0]
    assert payload["review_configs"] == []
    req = payload["action_requests"][0]
    assert req["name"] == "worktree_remove"
    assert req["args"] == {"issue": 34, "force": True}
    assert "worktree_remove" in str(req) or "强制移除" in req["note"]


def test_force_parse_decision_shapes():
    assert wt._parse_force_decision({"decisions": [{"type": "approve"}]}) is True
    assert wt._parse_force_decision({"decisions": [{"type": "reject"}]}) is False
    assert wt._parse_force_decision({"decisions": [{"type": "edit"}]}) is False
    assert wt._parse_force_decision({"decisions": []}) is False
    assert wt._parse_force_decision(None) is False
    assert wt._parse_force_decision("junk") is False


# ---------------------------------------------------------------------------
# 斜杠命令内核
# ---------------------------------------------------------------------------


def test_slash_command_text_list_and_usage():
    mgr, repo, base = _mk_manager()
    assert "没有工具管理的 worktree" in wt.worktree_command_text("/worktree", manager=mgr)
    assert "用法" in wt.worktree_command_text("/worktree bogus", manager=mgr)
    assert "用法" in wt.worktree_command_text("/worktree create", manager=mgr)


def test_slash_command_text_create_remove_roundtrip():
    mgr, repo, base = _mk_manager()
    out = wt.worktree_command_text("/worktree create 41", manager=mgr)
    assert "已创建" in out
    out2 = wt.worktree_command_text("/worktree remove 41", manager=mgr)
    assert "已移除" in out2


def test_slash_command_text_force_flag_parsed():
    mgr, repo, base = _mk_manager()
    mgr.create(42)
    rec = mgr.manifest.get(42)
    (Path(rec.path) / "d.txt").write_text("x\n", encoding="utf-8")
    # --force 即人工确认（archive_session --yes 先例）：直接执行
    out = wt.worktree_command_text("/worktree remove 42 --force", manager=mgr)
    assert "已移除" in out
    assert not Path(rec.path).exists()


# ---------------------------------------------------------------------------
# 后台任务路径的 worktree 绑定（#364 registry 集成）
# ---------------------------------------------------------------------------


def test_bg_task_binds_and_releases_occupancy():
    from src.background_subagents import BackgroundTaskRegistry, _submit_and_ack

    mgr, repo, base = _mk_manager()
    mgr.create(51)
    rec = mgr.manifest.get(51)
    reg = OccupancyRegistry()

    seen_bindings = []
    done = threading.Event()

    def inner(inp, cfg):
        seen_bindings.append(wt.current_binding())
        return {"messages": []}

    class _J:
        def push(self, tid, msg):
            done.set()
            return 1

    registry = BackgroundTaskRegistry(
        max_background=1,
        wrappers={"researcher": SimpleNamespace(inner=SimpleNamespace(invoke=inner))},
        jump_in_registry=_J(),
        permission_state={"thread_id": "m"},
        worktree_occupancy=reg,
    )
    # 经 _submit_and_ack（task 工具后台路径入口）：worktree 参数 → lookup → submit
    # → 占用登记（task 工具层语义；注册表本身不绑定）
    rt = SimpleNamespace(config={"configurable": {"thread_id": "m"}})
    out = _submit_and_ack(
        registry, {"thread_id": "m"}, "x", "researcher", None, rt,
        worktree=rec.path, wt_manager=mgr,
    )
    assert "bg-1" in out and "worktree" in out
    t = registry.get("bg-1")
    # 占用登记发生在 submit 锁内（thread.start 之前）——竞态窗口内任务可能已
    # 完成并释放（快任务），故仅断言「登记过或已释放」两种合法终态之一；
    # 确定性断言放在绑定可见性（invoke 期间）与最终释放上。
    if t.status in ("submitted", "running", "awaiting_approval"):
        assert reg.owner_of(rec.path) is not None  # 存活任务必已登记
    assert done.wait(_TIMEOUT)
    t._thread.join(_TIMEOUT)
    assert reg.owner_of(rec.path) is None  # _finalize 必释放（无泄漏）
    # 子代理 invoke 期间绑定存在
    assert seen_bindings and seen_bindings[0] is not None
    assert seen_bindings[0].worktree == rec.path


def test_bg_task_second_binding_conflict():
    """同 worktree 二次绑定（task 工具层登记占用）→ 冲突可行动文本，不炸图。"""
    from src.background_subagents import BackgroundTaskRegistry, _submit_and_ack

    mgr, repo, base = _mk_manager()
    mgr.create(52)
    rec = mgr.manifest.get(52)
    reg = OccupancyRegistry()
    reg.bind(rec.path, "other-task")  # 先占用

    class _J:
        def push(self, tid, msg):
            return 1

    registry = BackgroundTaskRegistry(
        max_background=1,
        wrappers={"researcher": SimpleNamespace(inner=SimpleNamespace(invoke=lambda i, c: {"messages": []}))},
        jump_in_registry=_J(),
        permission_state={"thread_id": "m"},
        worktree_occupancy=reg,
    )
    rt = SimpleNamespace(config={"configurable": {"thread_id": "m"}})
    out = _submit_and_ack(
        registry, {"thread_id": "m"}, "x", "researcher", None, rt,
        worktree=rec.path, wt_manager=mgr,
    )
    # 冲突转可行动错误文本（不炸图）
    assert "已被占用" in out
    assert reg.owner_of(rec.path) == "other-task"  # 原占用未被破坏


def test_sync_task_binds_and_releases_occupancy():
    """同步路径（background=false 且无 resume_id）：委托期绑定可见，任务结束释放占用。

    占用生命周期随同步任务闭合（finally 释放）——否则 worktree 永久占用，
    worktree_remove 会被误拒（回归 #377 同步路径泄漏）。
    """
    from src.background_subagents import BackgroundTaskRegistry, build_task_tool

    mgr, repo, base = _mk_manager()
    mgr.create(61)
    rec = mgr.manifest.get(61)
    reg = OccupancyRegistry()
    mgr.occupancy = reg  # 注入占用表（与 task 工具共享）

    seen = []

    class _Orig:
        """上游 task 工具假件：func 委托期捕获当前绑定。"""

        description = "orig task"
        coroutine = None

        def func(self, description, subagent_type, runtime):
            seen.append(wt.current_binding())
            return "SYNC_RESULT"

    registry = BackgroundTaskRegistry(
        max_background=1, wrappers={}, permission_state={"thread_id": "m"}
    )
    tool = build_task_tool(
        registry=registry, orig_tool=_Orig(),
        permission_state={"thread_id": "m"}, worktree_manager=mgr,
    )
    out = tool.invoke({"description": "x", "subagent_type": "researcher", "worktree": "61"})
    assert out == "SYNC_RESULT"
    # 委托期间绑定可见（隔离中间件据此读 worktree 路径规则）
    assert seen and seen[0] is not None and seen[0].worktree == rec.path
    # 任务结束占用释放（无泄漏——后续 remove/二次绑定不被误拒）
    assert reg.owner_of(rec.path) is None


def test_sync_task_second_binding_after_release_ok():
    """同步任务释放后，同一 worktree 可再次绑定（占用不残留）。"""
    from src.background_subagents import BackgroundTaskRegistry, build_task_tool

    mgr, repo, base = _mk_manager()
    mgr.create(62)
    rec = mgr.manifest.get(62)
    reg = OccupancyRegistry()
    mgr.occupancy = reg

    class _Orig:
        description = "orig"
        coroutine = None

        def func(self, description, subagent_type, runtime):
            return "OK"

    registry = BackgroundTaskRegistry(
        max_background=1, wrappers={}, permission_state={"thread_id": "m"}
    )
    tool = build_task_tool(
        registry=registry, orig_tool=_Orig(),
        permission_state={"thread_id": "m"}, worktree_manager=mgr,
    )
    tool.invoke({"description": "x", "subagent_type": "researcher", "worktree": "62"})
    # 第一次任务结束 → 占用已释放 → 第二次绑定同 worktree 不冲突
    out = tool.invoke({"description": "y", "subagent_type": "researcher", "worktree": "62"})
    assert out == "OK"
    assert reg.owner_of(rec.path) is None


# ---------------------------------------------------------------------------
# 工具构建器（worktree_create/list/remove 三件；异常转文本不炸）
# ---------------------------------------------------------------------------


def test_tool_builder_returns_three_tools():
    from src.worktrees import build_worktree_tools

    tools = build_worktree_tools({}, _base())
    names = sorted(t.name for t in tools)
    assert names == ["worktree_create", "worktree_list", "worktree_remove"]


def test_tool_create_non_git_returns_text_not_raise():
    from src.worktrees import build_worktree_tools

    tools = {t.name: t for t in build_worktree_tools({}, _base())}
    out = tools["worktree_create"].invoke({"issue": 1})
    assert isinstance(out, str)
    assert "git" in out  # 可行动错误文本（非异常炸出）


def test_tool_remove_unknown_returns_text():
    from src.worktrees import build_worktree_tools

    repo, _ = _mk_repo("repo2")
    tools = {t.name: t for t in build_worktree_tools({}, repo)}
    out = tools["worktree_remove"].invoke({"issue": 99})
    assert "没有 issue-99 的记录" in out


@pytest.fixture
def cleanup_tmp():
    """测试后清理自建目录（有界，失败不报）。"""
    made = []
    yield made
    for p in made:
        shutil.rmtree(p, ignore_errors=True)
