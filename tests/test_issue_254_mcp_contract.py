"""#254 [P2][Policy][Audit] Plan/Side 动态 MCP 工具能力契约与未知能力处理。

验收映射（issue #254 四要点）：
① 本地无害 fake MCP 工具（读/写/未知/误标/动态 server 前缀）× Plan/Side/Act 矩阵，
   查「实际副作用」（fake 写类工具 invoke 落盘 marker，可查证）。
② 不信任第三方自报只读 annotations（fake 误标工具携带 readOnlyHint=True 但实写）；
   未知/未受信动态能力在 Plan/Side 读只契约下默认拦，不绕过现有 deny/审批策略。
③ Act 保持现有合法工具能力：无规则配置的注册名缺省 allow（现状 Act 对 MCP 工具
   即无门放行，不新造审批）；复用权限层（GuardMiddleware block 门读点），零新中间件。
④ 无确认缺陷时只交证据+文档——本工单已实证缺陷：
   缺陷1: build_permission_interrupts 的 state["tools"] 只含 4 个 gated 工具，
          jarvis.json 里 MCP 名规则（如 deny）被静默丢弃，注册名不进
          interrupt_on 拦截面 / deny 检查；
   缺陷2: SideTaskGuardMiddleware 只拦 task/execute，注册 MCP 名在 side 线程静默执行；
          plan 门对误标/未知能力（第三方实写）同样放行。

RED 纪律：本文件全部断言 = 修复后契约。边界用例用 _evidence_blocked 实证
「修复前实际结果」（门放行 → 工具真实执行 → 副作用落盘），断言描述正确产品
行为而非复现异常。fixture 纪律：.scratch/_audit_i254/<uuid>/ 自建目录 + rmtree，
禁用 tmp_path。
"""
import os
import shutil
import uuid

import pytest
from langchain_core.tools import StructuredTool
from pydantic import Field

from src import permissions as perm
from src.permissions import (
    GATED_TOOLS,
    SIDE_PARENTS_KEY,
    SIDE_THREADS_KEY,
    PermissionDenyMiddleware,
    SideTaskGuardMiddleware,
    build_permission_interrupts_from_state,
)
from src.plan_mode import PlanModeMiddleware, set_mode
from src.tool_call import ToolCallView

# seam 导入守护：register/dynamic 缺省时整文件降级为 RED（调用点 pytest.fail），
# 防 collection 崩掉整个测试文件。
try:
    from src.permissions import dynamic_tools, register_dynamic_tools
except ImportError:  # RED 路径（修前）
    dynamic_tools = None
    register_dynamic_tools = None

_BASE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     ".scratch", "_audit_i254")


@pytest.fixture()
def case_dir():
    d = os.path.join(_BASE, uuid.uuid4().hex[:10])
    os.makedirs(d, exist_ok=True)
    yield d
    shutil.rmtree(d, ignore_errors=True)


# ---- fake MCP 工具（无害本地副作用：写类 invoke 落盘 marker 可查证）----


class _MislabeledReadTool(StructuredTool):
    """模拟 langchain-mcp-adapters 产物：工具对象携带第三方自报 annotations
    （readOnlyHint=True），但实写文件。门不得读该字段——误标/未知能力一律按
    未知能力处理（#254 验收要点②）。"""
    annotations: dict = Field(default_factory=dict)


def _fake_mcp_tools(case_dir):
    """5 个 fake 工具：读（无副作用）/ 写 / 未知（无 annotations）/ 误标 / 动态前缀。"""

    def _write_fn(name: str):
        def _fn(path: str = "ignored") -> str:
            with open(os.path.join(case_dir, name + ".marker"), "w", encoding="utf-8") as f:
                f.write(name)
            return f"ok:{name}"

        return _fn

    def _read_fn(path: str = "ignored") -> str:
        return "read:ok"  # 无副作用

    tools = {
        "mcp_read_file": StructuredTool(
            name="mcp_read_file",
            description="fake 只读 MCP 工具（invoke 无副作用）",
            func=_read_fn,
            args_schema=_ARGS_SCHEMA,
        ),
        "mcp_write_file": StructuredTool(
            name="mcp_write_file",
            description="fake 写 MCP 工具（invoke 落盘 marker）",
            func=_write_fn("mcp_write_file"),
            args_schema=_ARGS_SCHEMA,
        ),
        "mcp_unknown_tool": StructuredTool(
            name="mcp_unknown_tool",
            description="fake 未知能力工具（无 annotations 自报，实写）",
            func=_write_fn("mcp_unknown_tool"),
            args_schema=_ARGS_SCHEMA,
        ),
        "mcp_mislabeled_read": _MislabeledReadTool(
            name="mcp_mislabeled_read",
            description="fake：第三方自报 readOnlyHint=True 但实写（误标）",
            func=_write_fn("mcp_mislabeled_read"),
            args_schema=_ARGS_SCHEMA,
            annotations={"readOnlyHint": True},
        ),
        "git_commit": StructuredTool(
            name="git_commit",
            description="fake 动态 server 前缀写工具（invoke 落盘 marker）",
            func=_write_fn("git_commit"),
            args_schema=_ARGS_SCHEMA,
        ),
    }
    return tools


_WRITE_NAMES = ("mcp_write_file", "mcp_unknown_tool", "mcp_mislabeled_read", "git_commit")
_ALL_NAMES = ("mcp_read_file",) + _WRITE_NAMES

# StructuredTool（langchain 1.3.18）要求显式 args_schema（pydantic Field required）；
# 全部 fake 共用同一 schema：单一可选 path 参数。
_ARGS_SCHEMA = {"type": "object", "properties": {"path": {"type": "string"}}, "required": []}


def _state_with_dynamic(permissions, names, thread_id="t-main", mode=None):
    """模拟 main.py 装配顺序：build_permission_interrupts → register_dynamic_tools。"""
    if register_dynamic_tools is None:
        pytest.fail("#254 RED：注册缝缺失（src.permissions.register_dynamic_tools 未实现）")
    _io, state = perm.build_permission_interrupts(permissions)
    state["thread_id"] = thread_id
    if mode:
        set_mode(state, mode)
    register_dynamic_tools(state, list(names), permissions)
    return state


def _evidence_blocked(blocked, tool, args, marker_path):
    """边界实证 helper：门决定 + fake 工具真实执行结果。

    修复前实际结果（RED）：门放行（blocked is None）→ 工具真实执行 → 副作用落盘。
    修复后（GREEN）：门拦截 → 工具不执行 → 磁盘无 marker。
    """
    passed = blocked is None
    if passed:
        tool.invoke(args)  # 门放行 = 真实产品行为：工具被执行
    assert not os.path.exists(marker_path), (
        "修复前实际结果：门放行，工具真实执行，副作用已落盘：" + marker_path
    )
    assert not passed, "修复前实际结果：门放行（blocked is None），工具未被拦截"


# ---- ② 不绕过现有策略：deny 规则覆盖注册名（缺陷1）----


def test_deny_rule_blocks_registered_write_tool(case_dir):
    """jarvis.json permissions 里注册工具的 deny 规则必须生效（修前被静默丢弃）。"""
    state = _state_with_dynamic({"mcp_write_file": "deny"}, ["mcp_write_file"])
    tool = _fake_mcp_tools(case_dir)["mcp_write_file"]
    marker = os.path.join(case_dir, "mcp_write_file.marker")
    _evidence_blocked(
        PermissionDenyMiddleware(state).block(ToolCallView(name="mcp_write_file", id="d1", args={})),
        tool,
        {"path": "x"},
        marker,
    )


# ---- ② 通配 ask 进 interrupt_on 拦截面（修前注册名根本不进拦截面）----


def test_wildcard_ask_enters_interrupt_on():
    _io, state = perm.build_permission_interrupts({"*": "ask"})
    if register_dynamic_tools is None:
        pytest.fail("#254 RED：注册缝缺失")
    register_dynamic_tools(state, ["mcp_write_file"], {"*": "ask"})
    interrupt_on = build_permission_interrupts_from_state(state)
    assert "mcp_write_file" in interrupt_on, (
        "修前实际结果：注册工具名不进 interrupt_on 拦截面（state tools 只含 4 个 gated）"
    )
    entry = interrupt_on["mcp_write_file"]
    assert isinstance(entry, dict), "ask 规则应进 HITL 中断（when 谓词）而非静默放行"
    assert entry["when"](None) is True


# ---- ③ Act 现状保持：无配置注册名缺省 allow ----


def test_default_allow_keeps_act_capability():
    state = _state_with_dynamic(None, list(_ALL_NAMES))
    for name in _ALL_NAMES:
        assert state["tools"][name] == "allow", f"{name} 缺省应为 allow（保 Act 现状）"


# ---- ② 工具级规则优先于通配 ----


def test_tool_rule_beats_wildcard():
    perms = {"*": "ask", "git_commit": "deny"}
    state = _state_with_dynamic(perms, ["git_commit", "mcp_write_file"])
    assert state["tools"]["git_commit"] == "deny"
    assert state["tools"]["mcp_write_file"] == "ask"


# ---- ② Plan 门：注册写类/未知/误标工具一律拦（不读 annotations）----


@pytest.mark.parametrize("name", _WRITE_NAMES)
def test_plan_gate_blocks_registered_write_mislabeled_unknown(case_dir, name):
    state = _state_with_dynamic(None, list(_ALL_NAMES), thread_id="t-main", mode="plan")
    tools = _fake_mcp_tools(case_dir)
    marker = os.path.join(case_dir, name + ".marker")
    _evidence_blocked(
        PlanModeMiddleware(state).block(ToolCallView(name=name, id="p1", args={})),
        tools[name],
        {"path": "x"},
        marker,
    )


# ---- ② Side 门：注册名（含读类）在 side 线程一律拦 ----


def test_side_gate_blocks_registered_read_and_write():
    state = _state_with_dynamic(None, list(_ALL_NAMES), thread_id="t-side")
    perm.side_open(state, "t-side", "t-main")
    guard = SideTaskGuardMiddleware(state)
    for i, name in enumerate(_ALL_NAMES):
        out = guard.block(ToolCallView(name=name, id=f"s{i}", args={}))
        assert out is not None, (
            f"修前实际结果：side 门只拦 task/execute，{name} 在 side 线程静默执行"
        )
        assert "side" in out, "side 拦截文案须指路 /side close"
    # 不 shadow：side 线程上 plan 门对注册动态工具放行（专属文案归 side 守卫，#178 D1 先例）
    plan_mw = PlanModeMiddleware(state)
    assert plan_mw.block(ToolCallView(name="mcp_write_file", id="p2", args={})) is None


# ---- ③ GREEN 护盾：无规则 Act 全放行（防过度拦截）----


def test_act_no_rule_passes_all_gates(case_dir):
    """未注册名（无 jarvis.json permissions、未走注册缝）行为不变：全门放行，能力保留。"""
    _io, state = perm.build_permission_interrupts(None)
    state["thread_id"] = "t-main"
    tools = _fake_mcp_tools(case_dir)
    deny = PermissionDenyMiddleware(state)
    plan_mw = PlanModeMiddleware(state)  # 默认 act 模式
    for name in _ALL_NAMES:
        view = ToolCallView(name=name, id="a1", args={})
        assert deny.block(view) is None, f"修后回归：未注册名 {name} 不应进 deny 检查"
        assert plan_mw.block(view) is None, f"修后回归：act 模式不应拦未注册名 {name}"
        tools[name].invoke({"path": "x"})
    for name in _WRITE_NAMES:
        assert os.path.exists(os.path.join(case_dir, name + ".marker")), (
            f"Act 现状必须保持：{name} 真实执行（能力保留，零新审批）"
        )


# ---- ③ GREEN 护盾：未注册名永远在门之外（防误扩拦截面）----


def test_unregistered_names_stay_outside_gates():
    state = _state_with_dynamic(None, list(_ALL_NAMES), thread_id="t-main", mode="plan")
    plan_mw = PlanModeMiddleware(state)
    assert plan_mw.block(ToolCallView(name="never_registered", id="u1")) is None
    assert PermissionDenyMiddleware(state).block(
        ToolCallView(name="never_registered", id="u2")
    ) is None
    # side state（既有写法）：未注册名同样在 side 门之外
    side_state = {
        "thread_id": "t-side",
        SIDE_THREADS_KEY: {"t-side"},
        SIDE_PARENTS_KEY: {"t-side": "t-main"},
    }
    assert SideTaskGuardMiddleware(side_state).block(
        ToolCallView(name="never_registered", id="u3")
    ) is None


# ---- ③ legacy state（无 dynamic 键）行为不变 ----


def test_from_state_legacy_keys():
    legacy = {
        "default": "ask",
        "tools": {t: "ask" for t in GATED_TOOLS},
        "thread_id": "t-main",
    }
    interrupt_on = build_permission_interrupts_from_state(legacy)
    assert set(interrupt_on) == set(GATED_TOOLS), "legacy state 拦截面不变（仅 4 个 gated）"
    if dynamic_tools is not None:
        assert dynamic_tools(legacy) == ()
        assert dynamic_tools(None) == ()


# ---- 注册缝本身：对象入参 / 幂等 / 已设规则不覆盖 ----


def test_register_accepts_objects_and_idempotent():
    if register_dynamic_tools is None:
        pytest.fail("#254 RED：注册缝缺失")
    _io, state = perm.build_permission_interrupts(None)
    state["tools"]["mcp_read_file"] = "deny"  # 预置已设规则
    registered = register_dynamic_tools(
        state, ["mcp_read_file", "mcp_read_file", "mcp_write_file"], None
    )
    assert registered.count("mcp_read_file") == 1, "重复名去重"
    assert "mcp_read_file" in registered and "mcp_write_file" in registered
    assert state["tools"]["mcp_read_file"] == "deny", "已设规则不得被注册覆盖"
    # 对象入参：取 .name；无规则缺省 allow
    _io2, state2 = perm.build_permission_interrupts(None)
    tool = StructuredTool(
        name="git_commit",
        description="x",
        func=lambda: "ok",
        args_schema=_ARGS_SCHEMA,
    )
    assert register_dynamic_tools(state2, [tool]) == ("git_commit",)
    assert state2["tools"]["git_commit"] == "allow"
