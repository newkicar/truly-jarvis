"""工单 04 — HITL 审批卡片：四按钮/编辑表单/放弃 + 与 resume 契约同构。"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QPushButton

from src.gui.cards import ApprovalCard
from tests.gui_fakes import ScriptedMockModel, cleanup_home, new_home
from tests.test_gui_presenter import wait_until


def _inv(name="execute", args=None, path=None):
    from src import commands

    return commands.ToolInvocation(name=name, args=args or {"command": "echo hi"}, path=path)


def _card(inv, out, **kw):
    from src.gui.cards import ApprovalCard

    return ApprovalCard(inv, "echo hi", lambda r: out.append(r), lambda: out.append(None), **kw)


# ---- widget 级（不碰 agent）
def test_approve_emits_decision(qtbot):
    out: list = []
    card = _card(_inv(), out)
    qtbot.addWidget(card)
    card.btn_approve.click()
    assert out == [{"decision": "approve"}]
    assert card._locked


def test_reject_then_locked(qtbot):
    out: list = []
    card = _card(_inv(), out)
    qtbot.addWidget(card)
    card.btn_reject.click()
    assert out == [{"decision": "reject"}]
    # 决策后按钮锁死，再点无效
    card.btn_approve.click()
    assert out == [{"decision": "reject"}]


def test_abandon_returns_none(qtbot):
    out: list = []
    card = _card(_inv(), out)
    qtbot.addWidget(card)
    card.btn_giveup.click()
    assert out == [None]


def test_edit_params_blank_keeps_original(qtbot):
    inv = _inv("write_file", {"file_path": "a.txt", "content": "old\n"})
    out: list = []
    card = _card(inv, out)
    qtbot.addWidget(card)
    card._open_editor()
    ok_btn = card._editor_box.findChild(QPushButton)
    assert ok_btn is not None
    ok_btn.click()
    assert out and out[0]["decision"] == "edit"
    assert out[0]["edited"]["file_path"] == "a.txt"  # 留空保留原值
    assert out[0]["edited"]["content"] == "old\n"


# ---- #362 模式学习：卡片「始终允许」档 ----

def test_always_approve_pattern_editor_non_execute(qtbot):
    """#362: 文件工具不再直接整工具放行——模式行（目录通配建议）+ 确认。"""
    inv = _inv("write_file", {"file_path": "/tmp/demo/a.txt", "content": "x"})
    out: list = []
    card = ApprovalCard(
        inv, "x", lambda r: out.append(r), lambda: out.append(None),
        pattern_hint="/tmp/demo/**",
    )
    qtbot.addWidget(card)
    card.btn_always.click()
    assert out == []  # 只展开模式行，未确认
    assert card._prefix_edit.text() == "/tmp/demo/**"
    # 确认按钮
    for b in card.findChildren(QPushButton):
        if "确认" in b.text():
            b.click()
            break
    assert out == [{"decision": "always_approve", "pattern": "/tmp/demo/**"}]


def test_always_approve_pattern_editor_execute(qtbot):

    inv = _inv("execute", {"command": "git status"})
    out: list = []
    card = ApprovalCard(
        inv, "git status", lambda r: out.append(r), lambda: out.append(None),
        pattern_hint="git status *",
    )
    qtbot.addWidget(card)
    card.btn_always.click()
    assert card._prefix_edit.text() == "git status *"  # 默认 = 系统建议模式
    # 编辑为更窄模式（git 单 token 前缀，仍覆盖 "git status"）→ 确认
    card._prefix_edit.setText("git *")
    for b in card.findChildren(QPushButton):
        if "确认" in b.text():
            b.click()
            break
    assert out and out[0]["decision"] == "always_approve"
    assert out[0]["pattern"] == "git *"


def test_always_approve_pattern_edit_rejected_when_not_covering(qtbot):
    """#362: 编辑值不覆盖本次调用（不同命令）→ 拒绝提交，回落建议值。"""
    inv = _inv("execute", {"command": "git status"})
    out: list = []
    card = ApprovalCard(
        inv, "git status", lambda r: out.append(r), lambda: out.append(None),
        pattern_hint="git status *",
    )
    qtbot.addWidget(card)
    card.btn_always.click()
    card._prefix_edit.setText("git log *")  # 不覆盖 "git status" → 拒
    for b in card.findChildren(QPushButton):
        if "确认" in b.text():
            b.click()
            break
    assert out == []
    assert card._prefix_edit.text() == "git status *"  # 回落建议值


def test_pattern_edit_wider_prefix_allowed(qtbot):
    """#362 语义定案：前缀更短 = 覆盖更宽（git * 覆盖 git status）→ 放行；
    「改宽到整工具」由通配开头红线拦截，「整工具放行」保留在 /permissions 手动做。"""
    inv = _inv("execute", {"command": "git status"})
    out: list = []
    card = ApprovalCard(
        inv, "git status", lambda r: out.append(r), lambda: out.append(None),
        pattern_hint="git status *",
    )
    qtbot.addWidget(card)
    card.btn_always.click()
    card._prefix_edit.setText("git *")  # 更短前缀 = 覆盖更宽 → 放行
    for b in card.findChildren(QPushButton):
        if "确认" in b.text():
            b.click()
            break
    assert out == [{"decision": "always_approve", "pattern": "git *"}]


def test_always_approve_wildcard_full_still_prefix_path(qtbot):
    """#362: 输入「全」= 旧整工具逃生门（prefix "*" 语义保留）。"""
    inv = _inv("execute", {"command": "git status"})
    out: list = []
    card = ApprovalCard(
        inv, "git status", lambda r: out.append(r), lambda: out.append(None),
        pattern_hint="git status *",
    )
    qtbot.addWidget(card)
    card.btn_always.click()
    card._prefix_edit.setText("全")
    for b in card.findChildren(QPushButton):
        if "确认" in b.text():
            b.click()
            break
    assert out == [{"decision": "always_approve", "prefix": "*"}]


def test_always_approve_hidden_when_no_pattern_hint(qtbot):
    """#362: 无模式建议（危险前缀/项目外路径）→ 按钮禁用（4 按钮行仍在）；
    防御性点击禁用按钮 = 无操作（不弹决策——无档可点）。"""
    inv = _inv("execute", {"command": "git push origin main"})
    out: list = []
    card = ApprovalCard(inv, "git push", lambda r: out.append(r), lambda: out.append(None))
    qtbot.addWidget(card)
    assert card.btn_always.isEnabled() is False
    card.btn_always.click()
    assert out == []


def test_pattern_editor_default_matches_suggestion(qtbot):
    inv = _inv("execute", {"command": "whoami"})
    out: list = []
    card = ApprovalCard(
        inv, "whoami", lambda r: out.append(r), lambda: out.append(None),
        pattern_hint="whoami *",
    )
    qtbot.addWidget(card)
    card.btn_always.click()
    assert card._prefix_edit.text() == "whoami *"


# ---- #362 payload 兼容（card_widget_from_payload 各长度形态）----

def test_payload_8_tuple_injects_pattern_hint(qtbot):
    """#362: 8-tuple（CardAsk 新载荷）尾位 = 模式建议，直接注入。"""
    from src.gui.cards import card_widget_from_payload

    inv = _inv("execute", {"command": "git status"})
    card = card_widget_from_payload(
        (inv, "git status", "cid", lambda r: None, lambda: None, None, None, "git status *")
    )
    assert card._pattern_hint == "git status *"
    assert card.btn_always.isEnabled()


def test_payload_5_tuple_suggests_none(qtbot):
    """#362: 5-tuple 旧载荷无 runtime → 现算建议 fail-safe（危险命令 → 禁用）。"""
    from src.gui.cards import card_widget_from_payload

    inv = _inv("execute", {"command": "git push origin main"})
    card = card_widget_from_payload(
        (inv, "git push", "cid", lambda r: None, lambda: None)
    )
    assert card._pattern_hint is None
    assert not card.btn_always.isEnabled()


def test_payload_7_tuple_requester_no_hint(qtbot):
    """#362: 7-tuple 旧载荷尾位 requester 不误读为模式建议；子代理卡 →
    建议 None 但按钮可点（旧前缀/整工具流，不学模式）。"""
    from src.gui.cards import card_widget_from_payload

    inv = _inv("execute", {"command": "rm -rf x"})
    card = card_widget_from_payload(
        (inv, "rm", "cid", lambda r: None, lambda: None, None, {"name": "sub"})
    )
    assert card._pattern_hint is None
    assert card.btn_always.isEnabled(), "子代理卡恒可点（#362 合规边界：旧语义保留）"


def test_payload_7_tuple_file_suggests_none_without_root(qtbot):
    """#362: 文件工具旧载荷（无 runtime → 无 project_root）→ 建议 None。"""
    from src.gui.cards import card_widget_from_payload

    inv = _inv("write_file", {"file_path": "/tmp/demo/a.txt"})
    card = card_widget_from_payload(
        (inv, "w", "cid", lambda r: None, lambda: None)
    )
    assert card._pattern_hint is None
    assert not card.btn_always.isEnabled()


# ---- #362 合规边界：子代理审批（requester）不学模式，保留旧「永久放行」语义

def _sub_inv(name, args):
    from src import commands

    return commands.ToolInvocation(
        name=name,
        path=str(args.get("command", args.get("file_path", ""))),
        args=args,
        requester={"subagent_name": "researcher", "task_desc": "查一下状态"},
    )


def test_subagent_card_always_enabled_legacy_execute(qtbot):
    """#362: 子代理 execute 卡 → 「始终允许」可点（不因无建议禁用），
    点击走旧前缀编辑流（默认 extract_command_prefix），确认 → prefix 决策。"""
    inv = _sub_inv("execute", {"command": "git status"})
    out: list = []
    card = ApprovalCard(inv, "git status", lambda r: out.append(r), lambda: out.append(None))
    qtbot.addWidget(card)
    assert card._pattern_hint is None
    assert card.btn_always.isEnabled(), "子代理卡恒可点（旧语义保留）"
    card.btn_always.click()
    assert card._prefix_edit.text() == "git"  # 旧前缀默认值
    for b in card.findChildren(QPushButton):
        if "确认永久放行" in b.text():
            b.click()
            break
    assert out == [{"decision": "always_approve", "prefix": "git"}]


def test_subagent_card_file_whole_tool(qtbot):
    """#362: 子代理文件工具卡 → 点击「始终允许」= 旧整工具放行（无模式流）。"""
    inv = _sub_inv("write_file", {"file_path": "a/b.txt"})
    out: list = []
    card = ApprovalCard(inv, "a/b.txt", lambda r: out.append(r), lambda: out.append(None))
    qtbot.addWidget(card)
    assert card.btn_always.isEnabled()
    card.btn_always.click()
    assert out == [{"decision": "always_approve"}]


def test_payload_7_tuple_subagent_legacy_enabled(qtbot):
    """#362: 7-tuple 旧载荷带 requester → 建议 None 但按钮可点（旧语义流）。"""
    from src.gui.cards import card_widget_from_payload

    inv = _sub_inv("execute", {"command": "git status"})
    card = card_widget_from_payload(
        (inv, "git status", "cid", lambda r: None, lambda: None, None,
         {"subagent_name": "researcher", "task_desc": "t"})
    )
    assert card._pattern_hint is None
    assert card.btn_always.isEnabled()


# ---- 全链路：真实卡片 + 脚本 mock（拒绝→改道→放行）
def test_full_reject_reroute_approve_chain(qapp):
    from src.gui.events import UiBridge
    from src.gui.main_window import MainWindow
    from src.gui.runtime import build_runtime_for_config

    home = new_home()
    try:
        rt = build_runtime_for_config(home, model=ScriptedMockModel())
        bridge = UiBridge()
        from src.gui.presenter_wiring import wire_presenter

        presenter = wire_presenter(rt, bridge)  # 默认内联审批卡片
        win = MainWindow(presenter, bridge)

        finished = {"ok": False}
        bridge.turn_done.connect(lambda tid, ok: finished.__setitem__("ok", ok))

        tid = presenter.new_session_id()
        win._switch_to(tid)
        win.input_bar.edit.setPlainText("拒绝 execute，看改道")
        win._on_input_submit("拒绝 execute，看改道")

        # 阶段 1：execute 卡片 → 点「拒绝」
        card1 = _wait_card(win, tid, "execute")
        card1.btn_reject.click()

        # 阶段 2：mock 改道 write_file 卡片 → 点「放行」
        card2 = _wait_card(win, tid, "write_file")
        card2.btn_approve.click()

        assert wait_until(lambda: finished["ok"], timeout=180.0)
        qapp.processEvents()

        # 文件已写（write_file 走真实 backend）
        hello = home / "hello.txt"
        assert hello.is_file() and "jarvis gui" in hello.read_text(encoding="utf-8")
        rt.close()
    finally:
        cleanup_home(home)


def test_abandon_card_stops_turn(qapp):
    """放弃本轮：卡片「放弃」→ 回合以放弃结束（ok=False），工具未执行。"""
    from src.gui.events import UiBridge
    from src.gui.main_window import MainWindow
    from src.gui.runtime import build_runtime_for_config

    home = new_home()
    try:
        rt = build_runtime_for_config(home, model=ScriptedMockModel())
        bridge = UiBridge()
        from src.gui.presenter_wiring import wire_presenter

        presenter = wire_presenter(rt, bridge)
        win = MainWindow(presenter, bridge)
        finished = {"done": 0, "ok": None}

        def _done(tid, ok):
            finished["done"] += 1
            finished["ok"] = ok

        bridge.turn_done.connect(_done)

        tid = presenter.new_session_id()
        win._switch_to(tid)
        win.input_bar.edit.setPlainText("放弃试试")
        win._on_input_submit("放弃试试")
        card = _wait_card(win, tid, "execute")
        card.btn_giveup.click()
        assert wait_until(lambda: finished["done"] >= 1, timeout=180.0)
        assert finished["ok"] is False
        assert not (home / "hello.txt").exists()  # execute 被放弃，未执行
        rt.close()
    finally:
        cleanup_home(home)


# ---------------------------------------------------------------- #4 fix (cancel/undo dead-queueing)
# When the round is halted/rebuilt, if the worker is blocked on an approval card (CardSession.event.wait), it must
# be woken and abandoned—otherwise the gate never finishes, and all subsequent messages queue up and never get sent.
def test_card_ask_wake_parked_abandons(qapp):
    """wake_parked(tid): card-level wake—parked ask inside the worker thread is woken and abandoned (result=None)."""
    import threading

    from src.gui.cards import make_card_ask
    from src.gui.events import UiBridge

    class _Cfg:
        vault_path = ""
        project_root = ""

    class _RT:
        config = _Cfg()

    bridge = UiBridge()
    created: list = []
    bridge.create_card.connect(lambda tid, payload, cid: created.append(cid))

    ask = make_card_ask(_RT(), bridge)
    assert hasattr(ask, "wake_parked")  # card factory exposes the wake interface (default _default_ask has no such attr = no-op)

    tid = "t-park"
    holder: dict = {}

    def _run():
        holder["result"] = ask(_inv(), tid)

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    assert wait_until(lambda: len(created) == 1, timeout=10.0)  # card shown, worker blocked
    assert th.is_alive()

    assert ask.wake_parked(tid) == 1
    th.join(timeout=10.0)
    assert not th.is_alive()
    assert holder["result"] is None  # wake = abandon this round (equivalent to the "abandon" button)
    assert ask.wake_parked(tid) == 0  # idempotent: with no parked handles, 0 wakes


def test_cancel_parked_card_unsticks_queue(qapp):
    """#4 full chain: round stopped on approval card + press stop -> card woken and abandoned, gate released;
    the next message sent goes straight to started (no longer queued and unsent)."""
    from src.gui.events import UiBridge
    from src.gui.main_window import MainWindow
    from src.gui.runtime import build_runtime_for_config

    home = new_home()
    try:
        rt = build_runtime_for_config(home, model=ScriptedMockModel())
        bridge = UiBridge()
        from src.gui.presenter_wiring import wire_presenter

        presenter = wire_presenter(rt, bridge)
        win = MainWindow(presenter, bridge)
        finished = {"done": 0}
        bridge.turn_done.connect(lambda tid, ok: finished.__setitem__("done", finished["done"] + 1))

        tid = presenter.new_session_id()
        win._switch_to(tid)
        win._on_input_submit("trigger execute")
        _wait_card(win, tid, "execute")  # worker blocked on CardSession.wait

        presenter.cancel(tid)  # stop: must wake the parked card (otherwise the gate stays running forever)
        # poll the real target state: the worker pops _turns before finish_full releases the gate,
        # so a _turns.get+join+assert window is racy (flake observed in CI 49757603575)
        assert wait_until(lambda: not presenter.gate.is_running(tid), timeout=30.0), \
            "gate should be released after cancel wakes the parked card (RED: still running forever)"

        assert presenter.start_turn(tid, "next line") == "started"  # run directly, no queueing
        # second round also stops on the execute card (mock script) -> stop can still wake it (idempotency regression)
        _wait_card(win, tid, "execute")
        presenter.cancel(tid)
        assert wait_until(lambda: not presenter.gate.is_running(tid), timeout=30.0), \
            "second cancel should release the gate too (idempotency regression)"
        assert wait_until(lambda: finished["done"] >= 2, timeout=30.0)
        rt.close()
    finally:
        cleanup_home(home)

# ---------------------------------------------------------------- #41
def test_parked_card_rehydrates_after_project_switch(qapp):
    """#41 全链：审批卡停车 → 切项目销毁 pane（卡片 widget 被毁）→ 切回冷建
    pane 时卡片再水合（worker 保持后台续跑，ADR-0011），卡片可操作、回合正常收尾。"""
    from src.gui.cards import ApprovalCard
    from src.gui.events import UiBridge
    from src.gui.main_window import MainWindow
    from src.gui.runtime import build_runtime_for_config

    home = new_home()
    try:
        rt = build_runtime_for_config(home, model=ScriptedMockModel())
        bridge = UiBridge()
        from src.gui.presenter_wiring import wire_presenter

        presenter = wire_presenter(rt, bridge)
        win = MainWindow(presenter, bridge)
        finished = {"n": 0}
        bridge.turn_done.connect(lambda tid, ok: finished.__setitem__("n", finished["n"] + 1))

        tid = presenter.new_session_id()
        win._switch_to(tid)
        win._on_input_submit("触发 execute")
        _wait_card(win, tid, "execute")  # worker 阻塞在 CardSession.wait（parked）

        win._teardown_panes()  # 切项目（A→B）：销毁全部 pane 与其卡片 widget（不 wake）
        win._switch_to(tid)  # 切回（B→A）：冷建 pane

        pane = win.panes.get(tid)
        assert pane is not None
        cards = [
            w
            for i in range(pane._vbox.count())
            for w in [pane._vbox.itemAt(i).widget()]
            if isinstance(w, ApprovalCard) and not w._locked and w._inv.name == "execute"
        ]
        assert len(cards) == 1, "#41：停车审批卡冷建后未再水合（pane 无卡可操作）"
        assert pane.awaiting_card is True

        cards[0].btn_approve.click()  # 再水合的卡片可操作 → worker 解除阻塞
        th = presenter._turns.get(tid)
        if th is not None:
            th.join(timeout=60.0)
        assert wait_until(lambda: finished["n"] >= 1, timeout=60.0)
        assert not presenter.gate.is_running(tid)
        rt.close()
    finally:
        cleanup_home(home)


# ---------------------------------------------------------------- 辅助
def _wait_card(win, tid, name, timeout=120.0):
    import time

    from PySide6.QtWidgets import QApplication

    from src.gui.cards import ApprovalCard

    app = QApplication.instance()
    deadline = time.monotonic() + timeout
    pane = win.panes[tid]
    while time.monotonic() < deadline:
        app.processEvents()
        for i in range(pane._vbox.count()):
            w = pane._vbox.itemAt(i).widget()
            if isinstance(w, ApprovalCard) and not w._locked and w._inv.name == name:
                return w
        time.sleep(0.02)
    raise AssertionError(f"未等到 {name} 卡片")


# ---------------------------------------------------------------- 卡片宽度（2026-10-28 报障）
def test_card_min_width_does_not_blow_up(qtbot):
    """审批卡片最小宽不得被长内容顶爆（旧版 600 字符 preview → 7843px 最小宽，
    把会话面板/主窗口撑出屏幕）。长 preview/长 path/长原值 后卡片最小宽
    仍由按钮行主导（< 400px）。"""
    from src.gui.cards import ApprovalCard

    out: list = []
    inv = _inv("execute", {"command": " ".join(["powershell -NoProfile -Command " + "x" * 60] * 8)})
    card = ApprovalCard(inv, "y" * 600, lambda r: out.append(r), lambda: out.append(None))
    qtbot.addWidget(card)
    assert card.minimumSizeHint().width() < 400

    inv2 = _inv("write_file", {"file_path": "a.txt", "content": "z" * 500}, path="D:" + "/deep/path" * 30)
    card2 = ApprovalCard(inv2, "w" * 600, lambda r: out.append(r), lambda: out.append(None))
    qtbot.addWidget(card2)
    assert card2.minimumSizeHint().width() < 400


def test_card_fits_narrow_pane(qtbot):
    """窄面板（600px）内卡片宽度收在面板内，不溢出（面板不再被卡片撑宽）。"""
    from src.gui.pane import ChatPane

    pane = ChatPane("t-narrow")
    qtbot.addWidget(pane)
    pane.append_card(_card(_inv("execute", {"command": "k" * 600}), []))
    pane.resize(600, 400)
    pane.show()
    assert pane.widget().width() <= 600


def test_soft_break_splits_long_tokens():
    from src.gui.cards import _soft_break

    assert _soft_break("a" * 100, 30).count("\n") == 3
    assert _soft_break("短", 30) == "短"
    assert _soft_break("行1\n" + "b" * 70, 30) == "行1\n" + "b" * 30 + "\n" + "b" * 30 + "\n" + "b" * 10


# ---- Q5: 5 buttons on one row (compact QSS, no two-row split) ----
def test_buttons_single_row(qtbot):
    out: list = []
    card = _card(_inv(), out, pattern_hint="whoami *")
    qtbot.addWidget(card)
    row = card._btn_row
    widgets = [row.itemAt(i).widget() for i in range(row.count())]
    btns = [w for w in widgets if w is not None]
    assert len(btns) == 5
    assert [b.text() for b in btns] == ["放行", "始终允许", "拒绝", "编辑参数", "放弃本轮"]
    # one trailing stretch item (row no longer split in two)
    assert row.count() == 6


def test_buttons_fit_single_row_360(qtbot):
    from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
    out: list = []
    card = _card(_inv(), out, pattern_hint="whoami *")
    host = QWidget()
    host.setLayout(QVBoxLayout())
    host.layout().addWidget(card)
    host.setFixedWidth(360)
    host.show()
    qtbot.addWidget(host)
    QApplication.processEvents()
    for b in (card.btn_approve, card.btn_always, card.btn_reject, card.btn_edit, card.btn_giveup):
        assert b.isVisible()
        assert b.width() > 0
