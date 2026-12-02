"""Issue #43 — 跨项目 goal 后台事件串扰（RED 回归测试 → 修复）。

ADR-0011 后台续跑：切到项目 B 后，A 的 goal 回合仍在后台跑完，其全部桥接事件
（queued_flush / create_card / focus_input / turn_started / turn_done / notify）
落在 B 的活动 MainWindow 上。修复前这些 handler 只按 tid 路由、不做 tid→root
归属校验：B 侧误渲染（A 的 pane 在 B 的栈里冷建、A 的 goal 行写进 B 主槽状态、
A 的 notify 打 B、B 的取消钮为 A 开合），A 侧切回后目标行不重渲染（常驻层停在
通用会话行）。

测试面：双 presenter 共享一座 UiBridge（同 gui_main 装配），fake 工作区切项目
= 换 presenter（ADR-0010 后台续跑语义：切走不清理 A 的活会话）。task_done 为
按 root 定位的树标记事件（#6），不受归属校验影响——回归断言修复前后均绿。
"""
import os
import shutil
import uuid
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from src import commands, goals
from src.gui.events import UiBridge
from src.gui.main_window import MainWindow
from src.gui.notify_policy import TaskDoneEvent
from src.gui.runtime import GuiPresenter
from src.gui.runtime_registry import normalize_root_key
from tests.test_gui_presenter import _fake_runtime

BASE = Path(__file__).resolve().parent.parent / ".scratch" / "gui-cross-goal-tmp"


@pytest.fixture()
def goal_store(monkeypatch):
    """goal 存储重定向到 .scratch 隔离目录（纪律：不用 tmp_path）。"""
    base = str(BASE / uuid.uuid4().hex[:12])
    os.makedirs(base, exist_ok=True)
    target = Path(base) / "goals.json"
    monkeypatch.setattr(goals, "goals_path", lambda: target)
    yield target
    shutil.rmtree(base, ignore_errors=True)


class _FakeTwoPresWS:
    """双 presenter 工作区：root_a→pa（项目 A）、root_b→pb（项目 B）。

    语义对齐 WorkspaceController.switch_project（ADR-0010）：切换只换活动
    presenter，不取消对方活会话；sessions_for/running_sessions 按 root 隔离。
    测试可改写 _sessions/_running 模拟 A 侧后台 goal 回合。
    """

    def __init__(self, root_a, name_a, pa, root_b, name_b, pb, active):
        self._pres = {str(Path(root_a)): pa, str(Path(root_b)): pb}
        self._names = {str(Path(root_a)): name_a, str(Path(root_b)): name_b}
        self._active = str(Path(active))
        self._sessions = {
            str(Path(root_a)): [("a1", "A 主会话")],
            str(Path(root_b)): [("b1", "B 主会话")],
        }
        self._running = {str(Path(root_a)): ["a1"], str(Path(root_b)): []}
        self._last_active: dict[str, str] = {}

    @property
    def presenter(self):
        return self._pres[self._active]

    @property
    def bridge(self):
        return self._pres[self._active].bridge

    def projects(self):
        return [(Path(r), self._names[r], False) for r in self._names]

    def sessions_for(self, root):
        return list(self._sessions.get(str(Path(root)), []))

    def active_root(self):
        return Path(self._active)

    def recent(self):
        return [(Path(r), n) for r, n in self._names.items()]

    def switch_project(self, root, proceed_if_running=None):
        self._active = str(Path(root))
        return self._pres.get(self._active)

    def switch_failure_reason(self):
        """#77/ADR-0020 接口平价：本 fake 已知根恒返回 presenter，None 分支不可达（防未来改 fake 炸 MainWindow）。"""
        return None

    def pick_start(self, root):
        r = str(Path(root))
        last = self._last_active.get(r)
        if last and any(t == last for t, _n in self._sessions.get(r, [])):
            return last
        sess = self._sessions.get(r, [])
        return sess[0][0] if sess else None

    def set_last_active(self, root, tid):
        if root is not None:
            self._last_active[str(Path(root))] = tid

    def has_running(self):
        return bool(self._running.get(self._active))

    def running_sessions(self, root):
        return list(self._running.get(str(Path(root)), []))

    def new_dir(self, name, parent):
        return Path(parent) / name

    def open_dir(self, chosen):
        return Path(str(chosen))

    def project_name(self, root):
        return Path(str(root)).name

    def project_pinned(self, root):
        return False

    def set_project_pinned(self, root, on):
        pass

    def remove_project(self, root):
        pass

    def rename_project(self, root, name):
        pass

    def sync_yolo_ledger(self):
        pass

def _switched_to_b(qapp, monkeypatch):
    """装配双项目窗口：A（a1，goal 进行中）→ 切到 B（b1）。返回 (win, ws, root_a)。"""
    rt_a, rt_b = _fake_runtime(), _fake_runtime()
    bridge = UiBridge()
    pa = GuiPresenter(rt_a, bridge)
    pb = GuiPresenter(rt_b, bridge)
    monkeypatch.setattr(pa, "session_ids", lambda: ["a1"])
    monkeypatch.setattr(pb, "session_ids", lambda: ["b1"])
    home_a = rt_a.config.project_root
    home_b = rt_b.config.project_root
    ws = _FakeTwoPresWS(home_a, "A", pa, home_b, "B", pb, active=home_a)
    win = MainWindow(pa, bridge, workspace=ws)
    win.show()
    qapp.processEvents()
    win._do_switch_project(home_b)
    qapp.processEvents()
    return win, ws, home_a


def test_foreign_tid_events_do_not_touch_active_view(qapp, monkeypatch, goal_store):
    """B 活动时：A 的桥接事件不得在 B 的视图里冷建 pane / 写状态 / 抢焦点 / 开取消钮。"""
    win, _ws, _root_a = _switched_to_b(qapp, monkeypatch)
    bridge = win.bridge
    goals.goal_set(thread_id="a1", objective="修好 CI", max_turns=5)

    assert win.active_tid == "b1"
    stack_count = win.stack.count()

    # ① 排队消息重投入：外部 tid 不得在 B 的栈里冷建 A 的 pane
    bridge.queued_flush.emit("a1", "排队文本", None)
    assert "a1" not in win.panes
    assert win.stack.count() == stack_count

    # ② HITL 卡片：外部 tid 不得冷建（修复前 card_widget_from_payload 直接炸）
    bridge.create_card.emit("a1", object(), "c1")
    assert "a1" not in win.panes
    assert win.stack.count() == stack_count

    # ③ 回合开跑：外部 tid 不得替 B 主槽开取消钮
    bridge.turn_started.emit("a1")
    assert win.input_bar.btn_cancel.isEnabled() is False

    # ④ 回合结束：外部 tid 的 goal 行不得写进 B 主槽常驻层
    bridge.turn_done.emit("a1", True)
    assert "a1" not in win.panes
    goal_line = commands.goal_text("a1")
    assert goal_line not in win._slot_persistent.get("main", "")
    assert win._slot_oneshot.get("main", "") == ""
    assert goal_line not in win._slot_status("main").text()

    # ⑤ 一次性通知：外部 tid 的 notify 不得打 B 主槽
    bridge.notify.emit("回合完成（0.5s）", "a1")
    assert win._slot_oneshot.get("main", "") == ""
    assert "回合完成（0.5s）" not in win._slot_status("main").text()
    assert "a1" not in win.panes


def test_focus_input_foreign_tid_does_not_steal_active_focus(qapp, monkeypatch, goal_store):
    """focus_input（外部 tid）：修复前按 tid 槽位路由（a1 = A 侧会话 → side 槽）抢走当前视图侧栏输入焦点；
    修复后外部事件直接丢弃，键盘焦点不动、不冷建 pane。"""
    win, _ws, _root_a = _switched_to_b(qapp, monkeypatch)
    monkeypatch.setattr(win.presenter, "is_side", lambda t: t == "a1")
    main_edit = win._slot_input_widgets("main")[0].edit
    main_edit.setFocus()
    qapp.processEvents()
    assert qapp.focusWidget() is main_edit
    win.bridge.focus_input.emit("a1")
    qapp.processEvents()
    # 修复后：焦点不动（修复前 a1 路由到 side 槽，side 输入框抢走焦点）
    assert qapp.focusWidget() is main_edit
    assert "a1" not in win.panes


def test_task_done_tree_markers_regardless_of_active_project(qapp, monkeypatch, goal_store):
    """回归（修复前后均绿）：task_done 按 root 定位树标记，不受活动项目影响。"""
    win, _ws, root_a = _switched_to_b(qapp, monkeypatch)
    rn = normalize_root_key(root_a)
    assert rn not in win._proj_done
    win.bridge.task_done.emit(TaskDoneEvent(kind="chat", root=str(root_a), thread_id="a1", ok=True))
    assert win._sess_done[(rn, "a1")] == "ok"
    assert win._proj_done[rn] == "ok"


def test_switch_back_rerenders_goal_line(qapp, monkeypatch, goal_store):
    """切回 A 后，常驻层重渲染 goal 目标行（后台回合结束于切走期间，不能停在通用会话行）。"""
    win, _ws, _root_a = _switched_to_b(qapp, monkeypatch)
    goals.goal_set(thread_id="a1", objective="修好 CI", max_turns=5)
    win._do_switch_project(_root_a)
    assert win.active_tid == "a1"
    assert win._slot_persistent.get("main") == commands.goal_text("a1")