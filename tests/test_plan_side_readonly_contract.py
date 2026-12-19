"""#178 审计：Plan/Side 只读契约——验证现有硬沙箱及工具路径的强制约束（不新造沙箱）。

临时目录 + 无害 fixture 实证（os.makedirs 自建、测试后 rmtree 清理；本机 pytest 基
temp 目录 WinError 5 中毒纪律，禁用 tmp_path/mktemp）：

1. plan 门（PlanModeMiddleware）：写工具 write_file/edit_file/delete 执行前硬拦
   （handler 不执行、fixture 磁盘态不变）；读/搜工具 read_file/ls/grep/glob/execute
   放行（handler 执行、fixture 落盘）——「只读命令正常 / 写入被阻止」在强制边界实证。
2. D1 回归（本审计修复项）：task（子代理派发）在主线 plan 线程被 plan 门硬拦——
   knowledge_keeper 持 /vault/Inbox/ 写权限且子代理自身无 plan 门（写洞）；act 放行；
   side 线程的 task 仍由 SideTaskGuardMiddleware 专属文案拦截，plan 门不 shadow。
3. side 守卫（SideTaskGuardMiddleware，既有实现零改动）：side 内 task+execute 硬拦，
   读/搜放行；close 即解除。
4. 真实宿主 HardSandbox 能力矩阵诚实性：fs_enforced=True 仅在 Linux Landlock ABI≥1
   （abi_version∈{1,2,3,4}）成立；Windows/非 Linux/旧内核降级路径 fs_enforced=False
   且必附降级 note（不宣称强制只读 FS——越界写只有 P4a 软承诺 + Job 收容）。
5. D2 边界钉（#254 已解决）：MCP 工具名按 server 前缀动态注册
   （如 git_commit），经 permissions.register_dynamic_tools（main.py 装配点）
   注册进共享权限 state；plan/side 门对注册名硬拦（第三方自报
   readOnlyHint annotations 不受信任，未知/误标能力一律拦），未注册名行为
   不变（实际写面由 permissions deny 规则 + server 行为兜底）。
"""
import os
import shutil
import uuid

import pytest

from src import hard_sandbox as hs
from src.permissions import SIDE_PARENTS_KEY, SIDE_THREADS_KEY, SideTaskGuardMiddleware
from src.plan_mode import PLAN_TOOLS, PlanModeMiddleware, set_mode
from src.tool_call import ToolCallView

_BASE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     ".scratch", "_audit_tmp178")


@pytest.fixture()
def case_dir():
    """os.makedirs 自建 fixture 目录（.scratch/_audit_tmp178/<uuid>/），teardown rmtree。"""
    d = os.path.join(_BASE, uuid.uuid4().hex[:10])
    os.makedirs(d, exist_ok=True)
    yield d
    shutil.rmtree(d, ignore_errors=True)


def _req(tool_call):
    from types import SimpleNamespace
    return SimpleNamespace(tool_call=tool_call or {})


def _write_handler(path):
    """handler 实证落盘：写一个无害 fixture 文件；被拦则文件不存在。"""
    def handler(request):
        with open(path, "w", encoding="utf-8") as f:
            f.write("fixture")
        return "ok"
    return handler


# ---- 1. plan 门：写入被阻止 / 只读正常（handler 级实证）----


def test_plan_blocks_write_tools_handler_not_run(case_dir):
    """plan 模式写工具拦截时 handler 根本不执行——fixture 磁盘态不变。"""
    state = {"thread_id": "t-main"}
    set_mode(state, "plan")
    mw = PlanModeMiddleware(state)
    for tool in ("write_file", "edit_file", "delete"):
        marker = os.path.join(case_dir, f"{tool}.marker")
        res = mw.wrap_tool_call(_req({"name": tool, "id": "c1"}), _write_handler(marker))
        assert getattr(res, "status", "") == "error", tool
        assert "Plan" in str(res.content)
        assert not os.path.exists(marker), tool


def test_plan_allows_read_tools_run(case_dir):
    """plan 模式只读命令正常：读/搜/execute handler 全部执行、fixture 落盘。"""
    state = {"thread_id": "t-main"}
    set_mode(state, "plan")
    mw = PlanModeMiddleware(state)
    for tool in ("read_file", "ls", "grep", "glob", "execute"):
        marker = os.path.join(case_dir, f"{tool}.marker")
        res = mw.wrap_tool_call(_req({"name": tool, "id": f"c-{tool}"}), _write_handler(marker))
        assert res == "ok", tool
        assert os.path.exists(marker), tool


def test_act_vs_plan_write_diff(case_dir):
    """act 与 plan 行为差异记录：同一 write_file 调用，act 放行落盘 / plan 拦截不落盘。"""
    state = {"thread_id": "t-main"}
    mw = PlanModeMiddleware(state)
    marker_act = os.path.join(case_dir, "act.marker")
    set_mode(state, "act")
    assert mw.wrap_tool_call(_req({"name": "write_file", "id": "c1"}), _write_handler(marker_act)) == "ok"
    assert os.path.exists(marker_act)
    marker_plan = os.path.join(case_dir, "plan.marker")
    set_mode(state, "plan")
    res = mw.wrap_tool_call(_req({"name": "write_file", "id": "c2"}), _write_handler(marker_plan))
    assert getattr(res, "status", "") == "error"
    assert not os.path.exists(marker_plan)


# ---- 2. D1 回归：task 子代理写洞（plan 非 side 硬拦 / act 放行 / side 归 side 守卫）----


def test_plan_blocks_task_main_thread():
    """D1：主线 plan 线程 task 被硬拦（knowledge_keeper 写 /vault/Inbox/ 写洞关闭）。"""
    state = {"thread_id": "t-main"}
    set_mode(state, "plan")
    mw = PlanModeMiddleware(state)
    res = mw.wrap_tool_call(_req({"name": "task", "id": "c1"}), lambda r: "should-not-run")
    assert getattr(res, "status", "") == "error"
    text = str(res.content)
    assert "只读" in text and "knowledge_keeper" in text


def test_act_allows_task(case_dir):
    """act 模式 task 正常派发（handler 执行，fixture 落盘）。"""
    state = {"thread_id": "t-main"}
    set_mode(state, "act")
    mw = PlanModeMiddleware(state)
    marker = os.path.join(case_dir, "task.marker")
    assert mw.wrap_tool_call(_req({"name": "task", "id": "c1"}), _write_handler(marker)) == "ok"
    assert os.path.exists(marker)


def test_side_task_owned_by_side_guard_not_plan_gate():
    """side 线程：task 由 SideTaskGuardMiddleware 专属文案拦截；plan 门对其 task 放行
    （side_active 短路 D1 分支），两个守卫合起来契约仍成立——plan 门不 shadow side UX。"""
    state = {
        "thread_id": "t-side",
        "mode": "act",
        SIDE_THREADS_KEY: {"t-side"},
        SIDE_PARENTS_KEY: {"t-side": "t-main"},
    }
    guard = SideTaskGuardMiddleware(state)
    out = guard.block(ToolCallView(name="task", id="c1"))
    assert out is not None and "sub-agents" in out and "/side close" in out
    # side 线程 effective_mode 恒 plan（side 成员驱动）；plan 门对 task 放行归 side 守卫
    mw = PlanModeMiddleware(state)
    assert mw.block(ToolCallView(name="task", id="c2")) is None
    # side 线程写工具仍被 plan 门拦（既有行为，零回归）
    assert mw.block(ToolCallView(name="write_file", id="c3")) is not None


# ---- 3. side 守卫：既有实现零改动实证（写入被阻止 / 只读正常）----


def test_side_guard_blocks_execute_passes_read(case_dir):
    state = {"thread_id": "t-side", SIDE_THREADS_KEY: {"t-side"}}
    guard = SideTaskGuardMiddleware(state)
    exec_marker = os.path.join(case_dir, "exec.marker")
    res = guard.wrap_tool_call(_req({"name": "execute", "id": "c1"}), _write_handler(exec_marker))
    assert getattr(res, "status", "") == "error"
    assert "execute 被禁用" in str(res.content)
    assert not os.path.exists(exec_marker)
    read_marker = os.path.join(case_dir, "grep.marker")
    assert guard.wrap_tool_call(_req({"name": "grep", "id": "c2"}), _write_handler(read_marker)) == "ok"
    assert os.path.exists(read_marker)


def test_side_guard_released_on_mainline(case_dir):
    state = {"thread_id": "t-main", SIDE_THREADS_KEY: {"t-side"}}
    guard = SideTaskGuardMiddleware(state)
    # 非 side 会话 task/execute 均放行
    assert guard.block(ToolCallView(name="task", id="c1")) is None
    assert guard.block(ToolCallView(name="execute", id="c2")) is None


# ---- 4. 真实宿主硬沙箱能力矩阵：不宣称强制只读 ----


def test_hard_sandbox_caps_honest_degrade(case_dir):
    """fs_enforced=True 仅 Linux Landlock ABI≥1；降级路径必附 note（诚实矩阵）。

    Windows 宿主：Job Object 只收容进程树（KILL_ON_JOB_CLOSE），越界写/网络非 OS 层
    拦截——fs 保持 P4a 软承诺。本用例读真实宿主 caps，断言降级诚实性不变式。
    """
    sb = hs.HardSandbox(case_dir)
    caps = sb.caps
    assert caps["platform"] in ("windows", "posix", "other")
    if caps["fs_enforced"]:
        # 强制 FS 只可能来自 Linux Landlock ABI≥1
        assert caps["platform"] == "posix"
        assert caps.get("abi_version") in (1, 2, 3, 4)
    else:
        # 降级/未强制路径必须附诚实 note（不宣称强制只读）
        assert caps["note"]
    # 能力键齐备（契约面可被消费方稳定读取）
    for key in ("platform", "active", "fs_enforced", "network_enforced", "job_contained"):
        assert key in caps


def test_hard_sandbox_degraded_after_execute_note_once(case_dir):
    """after_execute 降级注记一次性（第 1 次带 note、第 2 次静默）——P4a 软语义记录。"""
    sb = hs.HardSandbox(case_dir)
    first = sb.after_execute("dir", None)
    second = sb.after_execute("dir", None)
    if not sb.caps.get("active"):
        assert "降级" in first and second == ""
    else:
        # 平台 active（如 Windows Job 收容）：降级注记路径不触发
        assert first == "" and second == ""


# ---- 5. D2 边界钉：注册的动态工具（MCP server 前缀）被 plan/side 门硬拦（#254）----


def test_mcp_prefixed_tools_outside_gate_sets():
    """#254 新契约：注册的动态工具（MCP server 前缀）被 plan/side 门硬拦。

    旧 D2 已知局限（MCP 写工具在名字集门之外）已由 #254 解决：动态工具名经
    permissions.register_dynamic_tools（main.py 装配点）注册进共享权限 state，
    plan/side 门读 dynamic_tools(state) 对注册名硬拦（第三方自报只读
    annotations 不受信任）；未注册名行为不变（门之外，实际写面由
    permissions deny 规则 + server 行为兜底）。
    """
    from src.permissions import register_dynamic_tools  # 惰性：RED 修前尚不存在

    state = {"thread_id": "t-main"}
    set_mode(state, "plan")
    register_dynamic_tools(state, ["git_commit"])
    assert "git_commit" not in PLAN_TOOLS
    assert PlanModeMiddleware(state).block(ToolCallView(name="git_commit", id="c3")) is not None

    side_state = {
        "thread_id": "t-side",
        SIDE_THREADS_KEY: {"t-side"},
        SIDE_PARENTS_KEY: {"t-side": "t-main"},
    }
    register_dynamic_tools(side_state, ["git_commit"])
    guard = SideTaskGuardMiddleware(side_state)
    assert guard.block(ToolCallView(name="git_commit", id="c4")) is not None
