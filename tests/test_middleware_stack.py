"""#298 / ADR-0027：中间件栈注册 module 单测。

覆盖验收标准：每角色顺序（规范序重排表）/ 状态性（单例 vs fresh）/
缺键跳过（条件 inclusion）/ 角色成员冻结（多余 prepared 键不越界）/
未知角色 fail-closed。

纪律：纯内存 stub，无 tmp_path / tempfile.mkdtemp（宿主中毒史）。
"""
import pytest

import src.middleware_stack as ms
from src.middleware_stack import build_middleware_stack


class _Sentinel:
    """prepared 槽的哨兵实例（registry 只摆放不检查类型，identity 即断言依据）。"""

    def __init__(self, label):
        self.label = label

    def __repr__(self):  # pragma: no cover - 调试辅助
        return f"<sentinel:{self.label}>"


def _sentinels(*labels):
    return {label: _Sentinel(label) for label in labels}


# 规范序中 registry 现造槽的类型名（非 prepared 槽按类型断言）
_T_BOUNDARY = "ToolErrorBoundaryMiddleware"
_T_WORKDIR = "ExecuteWorkdirMiddleware"
_T_SANITIZE = "SanitizeHistoryMiddleware"
_T_TRUNCATION = "TruncationGuardMiddleware"
_T_STAGNATION = "StagnationGuardMiddleware"
_T_NOPROG = "NoProgressGuardMiddleware"
_T_TODO = "TodoListMiddleware"
_T_SYSTEM_HEAD = "SystemHeadMiddleware"
_T_WORKTREE = "WorktreeIsolationMiddleware"


class CodeInterpreterMiddleware:
    """CodeInterpreter 槽假桩（类型名 = 规范槽断言键；构造签名对齐真类）。"""

    def __init__(self, subagents=False):
        self.subagents = subagents


def _names(stack):
    """栈元素 → 断言键：哨兵取 label，真实实例取类型名。"""
    return [m.label if isinstance(m, _Sentinel) else type(m).__name__ for m in stack]


@pytest.fixture(autouse=True)
def _no_code_interpreter(monkeypatch):
    """CodeInterpreter 槽可选依赖：单测默认按「便携版剥离」路径 determinism。"""
    monkeypatch.setattr(ms, "_CodeInterpreterMiddleware", None)


# ---------------------------------------------------------------------------
# 每角色顺序（issue #298 四角色重排表逐位钉死）
# ---------------------------------------------------------------------------


def test_main_role_full_canonical_order(monkeypatch):
    """main = 全 27 槽规范序本身（CodeInterpreter 依赖在场时）。"""
    monkeypatch.setattr(ms, "_CodeInterpreterMiddleware", CodeInterpreterMiddleware)
    prepared = _sentinels(
        "result_guard", "deny", "plan_mode", "side_task_guard",
        "deprecated_guard", "system_context_enforcer", "vault_guard",
        "media_guard", "workspace_file_guard", "compaction", "step_budget",
        "doom_loop", "edit_feedback", "jarvis_skills", "inbox_snapshot",
        "message_queue_jump_in", "nested_instructions",
    )
    stack = build_middleware_stack("main", prepared)
    assert _names(stack) == [
        _T_BOUNDARY,
        _T_WORKDIR,
        _T_WORKTREE,  # #377：worktree 隔离（execute_workdir 之内层——默认根后行生效）
        "result_guard",
        _T_SANITIZE,
        "CodeInterpreterMiddleware",  # 假桩类型名（monkeypatch 注入）
        _T_TODO,
        "deny",
        "plan_mode",
        "side_task_guard",
        "deprecated_guard",
        "system_context_enforcer",
        "vault_guard",
        "media_guard",
        "workspace_file_guard",
        "compaction",
        "step_budget",
        _T_STAGNATION,
        _T_NOPROG,
        "doom_loop",
        "edit_feedback",  # #357：编辑反馈（truncation 之外——反馈行不被截断）
        _T_TRUNCATION,
        "jarvis_skills",
        "inbox_snapshot",
        "message_queue_jump_in",
        "nested_instructions",  # #359：嵌套指令按需注入（SystemHead 外一层）
        _T_SYSTEM_HEAD,
    ]
    assert len(stack) == 27


def test_researcher_role_order():
    """researcher 重排表：boundary, execute_workdir, worktree_isolation, result_guard,
    sanitize, deny, media, stagnation, noprog, truncation（sanitize 升位、deny 归规范位）。"""
    prepared = _sentinels("result_guard", "deny", "media_guard")
    stack = build_middleware_stack("researcher", prepared)
    assert _names(stack) == [
        _T_BOUNDARY,
        _T_WORKDIR,
        _T_WORKTREE,
        "result_guard",
        _T_SANITIZE,
        "deny",
        "media_guard",
        _T_STAGNATION,
        _T_NOPROG,
        _T_TRUNCATION,
    ]


def test_knowledge_keeper_role_order():
    """knowledge_keeper 重排表：boundary, execute_workdir, worktree_isolation,
    result_guard, sanitize, deny, vault_guard, media, truncation, inbox_snapshot（移近末）。"""
    prepared = _sentinels("result_guard", "deny", "vault_guard", "media_guard", "inbox_snapshot")
    stack = build_middleware_stack("knowledge_keeper", prepared)
    assert _names(stack) == [
        _T_BOUNDARY,
        _T_WORKDIR,
        _T_WORKTREE,
        "result_guard",
        _T_SANITIZE,
        "deny",
        "vault_guard",
        "media_guard",
        _T_TRUNCATION,
        "inbox_snapshot",
    ]


def test_config_agent_role_order():
    """config_agent 重排表（_guarded 坍缩后单角色）：boundary, execute_workdir,
    worktree_isolation, result_guard, sanitize, deny, media, truncation
    （sanitize/deny 对调、guards 归位）。"""
    prepared = _sentinels("result_guard", "deny", "media_guard")
    stack = build_middleware_stack("config_agent", prepared)
    assert _names(stack) == [
        _T_BOUNDARY,
        _T_WORKDIR,
        _T_WORKTREE,
        "result_guard",
        _T_SANITIZE,
        "deny",
        "media_guard",
        _T_TRUNCATION,
    ]


# ---------------------------------------------------------------------------
# 状态性：无状态单例 vs 有状态/无参 fresh
# ---------------------------------------------------------------------------


def test_stateless_middlewares_are_process_singletons():
    """同一进程内两次 build 取到同一 boundary/execute_workdir/worktree/sanitize/truncation 实例。"""
    a = build_middleware_stack("researcher", {})
    b = build_middleware_stack("researcher", {})
    assert a[0] is b[0]  # boundary 单例
    assert a[1] is b[1]  # execute_workdir 单例（#348）
    assert a[2] is b[2]  # worktree_isolation 单例（#377）
    assert a[3] is b[3]  # sanitize 单例
    assert a[-1] is b[-1]  # truncation 单例
    # 跨角色同一单例（状态性单源，不再 per-module 各造各的）
    c = build_middleware_stack("config_agent", {})
    assert c[0] is a[0]
    assert c[-1] is a[-1]


def test_stateful_and_argless_slots_are_fresh_per_build():
    """有状态类（stagnation/noprog）与无参 fresh（todo/system_head）每代理新实例。"""
    prepared_a = _sentinels("doom_loop", "step_budget")
    prepared_b = _sentinels("doom_loop", "step_budget")
    a = build_middleware_stack("main", prepared_a)
    b = build_middleware_stack("main", prepared_b)

    def _by_type(stack, type_name):
        return [m for m in stack if type(m).__name__ == type_name]

    for type_name in (_T_STAGNATION, _T_NOPROG, _T_TODO, _T_SYSTEM_HEAD):
        inst_a = _by_type(a, type_name)
        inst_b = _by_type(b, type_name)
        assert inst_a and inst_b, type_name
        assert inst_a[0] is not inst_b[0], f"{type_name} 应每代理 fresh"
    # prepared 槽按注入实例原样摆放（DoomLoop/StepBudget 由调用方 fresh 构造）：
    # 栈内实例 = 注入实例本身（identity），两次 build 互不共享
    assert a[_names(a).index("doom_loop")] is prepared_a["doom_loop"]
    assert b[_names(b).index("doom_loop")] is prepared_b["doom_loop"]
    assert a[_names(a).index("step_budget")] is prepared_a["step_budget"]


# ---------------------------------------------------------------------------
# 条件 inclusion：缺键 / None 值 = 该槽跳过
# ---------------------------------------------------------------------------


def test_missing_keys_skip_slots():
    """prepared 缺键 = 条件槽跳过；剩余槽序不乱。"""
    stack = build_middleware_stack("main", {})
    names = _names(stack)
    # 必在：singleton + fresh 槽（无参，registry 现造）
    assert names[0] == _T_BOUNDARY
    assert _T_WORKDIR in names
    assert _T_SANITIZE in names
    assert _T_TODO in names
    assert _T_SYSTEM_HEAD == names[-1]
    # 必不在：全部 prepared 条件槽
    for absent in (
        "result_guard", "deny", "plan_mode", "side_task_guard",
        "deprecated_guard", "system_context_enforcer", "vault_guard",
        "media_guard", "workspace_file_guard", "compaction", "step_budget",
        "doom_loop", "edit_feedback", "jarvis_skills", "inbox_snapshot",
        "message_queue_jump_in", "nested_instructions", "CodeInterpreterMiddleware",
    ):
        assert absent not in names, absent


def test_none_value_skips_slot_like_missing_key():
    """guards dict 的 None 值（media_guard/inbox_snapshot 未配置）= 缺键同语义。"""
    prepared = _sentinels("deny", "vault_guard")
    prepared["media_guard"] = None
    prepared["inbox_snapshot"] = None
    stack = build_middleware_stack("knowledge_keeper", prepared)
    assert _names(stack) == [
        _T_BOUNDARY,
        _T_WORKDIR,
        _T_WORKTREE,
        _T_SANITIZE,
        "deny",
        "vault_guard",
        _T_TRUNCATION,
    ]


def test_optional_import_absent_skips_code_interpreter(monkeypatch):
    """langchain_quickjs 缺失（_CodeInterpreterMiddleware=None）→ main 栈无该槽。"""
    monkeypatch.setattr(ms, "_CodeInterpreterMiddleware", None)
    stack = build_middleware_stack("main", {})
    assert "CodeInterpreterMiddleware" not in _names(stack)


def test_optional_import_present_lands_at_canonical_slot(monkeypatch):
    """依赖在场 → CodeInterpreter 落规范槽 4（sanitize 之后、TodoList 之前）。"""
    monkeypatch.setattr(ms, "_CodeInterpreterMiddleware", CodeInterpreterMiddleware)
    stack = build_middleware_stack("main", {})
    names = _names(stack)
    assert names.index("CodeInterpreterMiddleware") == names.index(_T_SANITIZE) + 1
    assert names[names.index("CodeInterpreterMiddleware") + 1] == _T_TODO


# ---------------------------------------------------------------------------
# 成员冻结 + fail-closed
# ---------------------------------------------------------------------------


def test_extra_prepared_keys_do_not_leak_across_roles():
    """成员 per-role 不增删：给 researcher 注入 main-only 键不越界进栈。"""
    prepared = _sentinels("deny", "doom_loop", "jarvis_skills", "system_head_proxy")
    stack = build_middleware_stack("researcher", prepared)
    names = _names(stack)
    assert "doom_loop" not in names  # researcher 仍无 DoomLoop（成员冻结）
    assert "jarvis_skills" not in names
    assert "system_head_proxy" not in names
    assert _T_SYSTEM_HEAD not in names  # 子代理仍无 SystemHead（成员冻结）


def test_unknown_role_raises():
    with pytest.raises(ValueError):
        build_middleware_stack("bogus_role", {})


def test_registry_slot_count_and_role_coverage():
    """规范序 27 槽；每角色成员集 = 重排表（防手滑增删成员）。"""
    assert len(ms._SLOTS) == 27
    keys = [s.key for s in ms._SLOTS]
    assert len(set(keys)) == 27  # 键唯一（prepared 查找无歧义）
    expected = {
        "main": set(keys),
        "researcher": {"boundary", "execute_workdir", "worktree_isolation", "result_guard", "sanitize", "deny",
                        "media_guard", "stagnation", "no_progress", "truncation"},
        "knowledge_keeper": {"boundary", "execute_workdir", "worktree_isolation", "result_guard", "sanitize", "deny",
                              "vault_guard", "media_guard", "truncation", "inbox_snapshot"},
        "config_agent": {"boundary", "execute_workdir", "worktree_isolation", "result_guard", "sanitize", "deny",
                          "media_guard", "truncation"},
    }
    for role, members in expected.items():
        actual = {s.key for s in ms._SLOTS if role in s.roles}
        assert actual == members, role
