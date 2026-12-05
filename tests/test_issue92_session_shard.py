"""#92 [Session state] yolo/plan sharded by thread: side threads do not inherit mainline approval state.

Root cause (#89 family): plan mode was a global single value permission_state["mode"], and the approval
state of parallel sessions (side/sched) and the mainline cross-contaminated each other; yolo/proxy/goals/side
were all originally at thread level, and plan was the last shard that had not been migrated.

Acceptance (PR checklist for the Issue):
① When mainline yolo is on, opening a side thread → side yolo off, mainline yolo stays on and the badge does not lose effect;
② Side threads turning yolo on/off do not affect the mainline;
③ Regression: /yolo four-state wording is green here; approval popup (test_permissions/test_tui) and
   Plan/Act switching (test_plan_mode suite) are covered by existing suites.

Test discipline: pure in-memory state tests, no disk; when a directory is needed, build your own with os.makedirs
(tmp_path / tempfile.mkdtemp forbidden).
"""
import contextlib

import pytest

from src.permissions import yolo_active, yolo_off, yolo_on
from src.plan_mode import (
    THREAD_MODES_KEY,
    PlanModeMiddleware,
    current_mode,
    effective_mode,
    set_mode,
    thread_mode,
)
from src.tool_call import ToolCallView


@contextlib.contextmanager
def _tl_tid(tid):
    """Temporarily set the thread-local tid inside the test thread, restore the original value on exit (paired discipline)."""
    from src import jump_in_queue as jq

    prev = jq.get_current_thread_id()
    jq.set_current_thread_id(tid)
    try:
        yield
    finally:
        jq.set_current_thread_id(prev)


# ---- ① plan thread sharding read/write semantics ----


def test_thread_mode_shard_write_read():
    state = {}
    set_mode(state, "plan", "t1")
    assert thread_mode(state, "t1") == "plan"
    # Other threads without a shard fall back to global (default act)
    assert thread_mode(state, "t2") == "act"
    # The global key is never modified — mainline / legacy call sites are zero-regression
    assert current_mode(state) == "act"
    assert "mode" not in state
    assert state[THREAD_MODES_KEY] == {"t1": "plan"}


def test_thread_mode_invalid_mode_raises():
    state = {}
    with pytest.raises(ValueError):
        set_mode(state, "bogus")
    with pytest.raises(ValueError):
        set_mode(state, "bogus", "t1")


def test_thread_mode_fallback_legacy_global():
    """Legacy global writes (2-arg set_mode) still valid: when the shard is missing, the global value is effective."""
    state = {}
    set_mode(state, "plan")
    assert thread_mode(state, "any-tid") == "plan"
    # Shard hits take precedence over the global
    set_mode(state, "act", "any-tid")
    assert thread_mode(state, "any-tid") == "act"
    assert current_mode(state) == "plan"


# ---- ① plan gate: thread-level isolation ----


def test_plan_gate_thread_isolation():
    """When the mainline thread is plan, write tools are blocked; the same gate does not intercept other threads (the gate reads the current turn's actual tid)."""
    state = {"thread_modes": {"t-main": "plan"}}
    mw = PlanModeMiddleware(state)

    with _tl_tid("t-main"):
        msg = mw.block(ToolCallView(name="write_file", id="c1"))
        assert msg is not None and "Plan" in msg
    with _tl_tid("t-other"):
        assert mw.block(ToolCallView(name="write_file", id="c2")) is None
    # Mainline mode is unaffected by the other thread’s gate reads
    assert thread_mode(state, "t-main") == "plan"


# ---- ① Acceptance 1: initial state when opening a side thread ----


def test_open_side_initial_state():
    from src.commands import open_side
    from tests.test_side import _msgs, _SideAgent

    state = {}
    yolo_on(state, "t-main")
    set_mode(state, "plan", "t-main")
    text, new_tid = open_side(_SideAgent(_msgs()), "t-main", state)
    assert text is not None and new_tid is not None
    # ① Side thread yolo off, mainline yolo stays on (badge is judged per thread, does not lose effect)
    assert yolo_active(state, new_tid) is False
    assert yolo_active(state, "t-main") is True
    # ① Side thread plan shard initial plan (#120), does not inherit mainline; mainline plan unchanged
    assert thread_mode(state, new_tid) == "plan"
    # #120: side thread defaults to proxy (proxy approval) proxy on (thread-keyed, mainline proxy unaffected)
    from src.permissions import proxy_active
    assert proxy_active(state, new_tid) is True
    assert proxy_active(state, "t-main") is False
    assert thread_mode(state, "t-main") == "plan"
    # side member is forced read-only: effective_mode first judges side membership, independent of plan shard
    assert effective_mode(state, new_tid) == "plan"


# ---- ② Acceptance 2: yolo side isolation ----


def test_yolo_side_isolation():
    from src.commands import open_side
    from tests.test_side import _msgs, _SideAgent

    state = {}
    yolo_on(state, "t-main")
    _, new_tid = open_side(_SideAgent(_msgs()), "t-main", state)
    # Side thread yolo on does not affect mainline
    yolo_on(state, new_tid)
    assert yolo_active(state, "t-main") is True
    # Mainline yolo off does not affect side thread
    yolo_off(state, "t-main")
    assert yolo_active(state, new_tid) is True
    assert yolo_active(state, "t-main") is False


# ---- ③ Acceptance 3: /yolo four-state wording regression ----


def test_yolo_command_text_four_states():
    """③ 验收三回归：/yolo 四态文案（功能实现在 src/commands.py，文案中文字符逐字锁住）。"""
    from src.commands import yolo_command_text

    tid = "t-main"
    state = {}
    # on 首次（proxy 未开：无“动态”属性尾注）
    first = yolo_command_text(state, tid, "/yolo on")
    assert first == "YOLO 已开启：本会话所有动作免审批（vault 写保护与步数/harness 拦截仍生效，/yolo off 关闭）"
    # on 重复（幂等短态）
    again = yolo_command_text(state, tid, "/yolo on")
    assert again == "YOLO 已开启（本会话免审批；vault 写保护、步数预算与 harness 拦截仍生效）"
    # off（从 on → 回恢原规则短态）
    off1 = yolo_command_text(state, tid, "/yolo off")
    assert off1 == "YOLO 已关闭：恢复本会话原 permissions 规则"
    # off 重复（幂等）
    off2 = yolo_command_text(state, tid, "/yolo off")
    assert off2 == "YOLO 已关闭（本会话）"
    # 裸查询（off）
    assert yolo_command_text(state, tid, "/yolo") == "YOLO 状态：本会话已关闭"
    # 裸查询（on）
    yolo_command_text(state, tid, "/yolo on")
    assert yolo_command_text(state, tid, "/yolo") == "YOLO 状态：本会话已开启"
    # 非法参数
    assert yolo_command_text(state, tid, "/yolo foo") == "用法: /yolo on | /yolo off"
    # permission_state 为 None：报错不崩
    assert yolo_command_text(None, tid, "/yolo") == "YOLO 开关不可用（权限层未初始化）"
