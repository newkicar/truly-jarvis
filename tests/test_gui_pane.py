"""工单 03 — 对话区渲染层：粘底状态机 + 悬浮 pill + 四键 + 合批渲染（offscreen）。"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from src.gui.pane import ChatPane  # noqa: E402


def test_stick_follows_when_at_bottom(qtbot):
    p = ChatPane("t1")
    qtbot.addWidget(p)
    p.append_user("hello")
    p.snap_to_bottom()
    assert p.stick is True
    assert not p._back_btn.isVisible()


def _pane_with_overflow(qtbot, qapp, lines: int = 40):
    """offscreen 不传播尺寸 → 直接给滚动条设 range 制造「溢出态」，测粘底状态机。"""
    p = ChatPane("t1")
    qtbot.addWidget(p)
    p.show()
    for i in range(lines):
        p.append_user(f"line {i}")
    p.verticalScrollBar().setRange(0, 1000)  # 制造可滚动区间（不依赖真实布局）
    return p


def test_scroll_up_stops_follow_and_shows_pill(qtbot, qapp):
    p = _pane_with_overflow(qtbot, qapp)
    p.snap_to_bottom()
    sb = p.verticalScrollBar()
    sb.setValue(0)  # 上翻到顶
    p._on_scroll(0)
    assert p.stick is False
    assert p._back_btn.isVisible()  # 悬浮 pill 出现


def test_back_to_bottom_restores_stick_and_hides_pill(qtbot, qapp):
    p = _pane_with_overflow(qtbot, qapp)
    p.snap_to_bottom()
    p.verticalScrollBar().setValue(0)
    p._on_scroll(0)
    assert p._back_btn.isVisible()
    p._back_btn.click()
    assert p.stick is True
    assert not p._back_btn.isVisible()
    assert p.verticalScrollBar().value() == p.verticalScrollBar().maximum()


def test_four_keys(qtbot, qapp):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QKeyEvent

    p = _pane_with_overflow(qtbot, qapp)
    sb = p.verticalScrollBar()
    p.snap_to_bottom()

    def press(key):
        ev = QKeyEvent(QKeyEvent.Type.KeyPress, key, Qt.NoModifier)
        p.keyPressEvent(ev)

    press(Qt.Key_Home)
    assert sb.value() == 0 and p.stick is False
    press(Qt.Key_End)
    assert sb.value() == sb.maximum() and p.stick is True
    press(Qt.Key_PageUp)
    assert p.stick is False
    press(Qt.Key_PageDown)
    assert sb.value() == sb.maximum()
    p.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key_End, Qt.NoModifier))
    assert p.stick is True


def test_batch_render_accumulates_until_flush(qtbot):
    p = ChatPane("t1")
    qtbot.addWidget(p)
    p.render_strategy = "batch"
    p.ai_delta("## 标题\n")
    p.ai_delta("正文部分")
    # 合批：未 flush 前 label 内容为空（等待 150ms 定时器）
    assert p._ai_label.text() == ""
    p.flush_dirty()
    assert "标题" in p._ai_label.text() and "正文部分" in p._ai_label.text()
    assert not p._dirty


def test_instant_render_strategy(qtbot):
    p = ChatPane("t1")
    qtbot.addWidget(p)
    p.render_strategy = "instant"
    p.ai_delta("即时")
    assert "即时" in p._ai_label.text()
    p.ai_end("即时")
    assert p._ai_label is None


def test_ai_end_fallback_when_no_stream(qtbot):
    p = ChatPane("t1")
    qtbot.addWidget(p)
    p.ai_end("无流兜底消息")
    # 无 _ai_label 时走 append_fallback（新增块）
    assert p._ai_label is None


# ---- 工单 06：工具行「＋ 详情」+ 思考块
def test_tool_line_collapsed_default_then_expands(qtbot, qapp):
    from src.gui.pane import ToolLineWidget

    w = ToolLineWidget("execute", "{'command': 'git status'}", False, "ok out")
    qtbot.addWidget(w)
    w.show()
    qapp.processEvents()
    assert w.btn_toggle.text() == "＋ 详情"
    assert w._detail.isHidden()
    w.btn_toggle.click()
    qapp.processEvents()
    assert w.btn_toggle.text() == "－ 收起"
    assert not w._detail.isHidden()
    assert "git status" in w._detail.text()


def test_tool_line_error_marked(qtbot):
    from src.gui.pane import ToolLineWidget

    w = ToolLineWidget("execute", "{'command': 'x'}", True, "boom")
    qtbot.addWidget(w)
    assert "✗" in w._summary.text()


def test_thinking_box_accumulates_and_toggles(qtbot):
    from src.gui.pane import ThinkingBox

    box = ThinkingBox()
    qtbot.addWidget(box)
    box.add_delta("思考")
    box.add_delta("中…")
    # #395: 默认折叠——增量只进缓冲，body 不渲染；按钮带进行中状态
    assert box._buf == "思考中…"
    assert box._body.isHidden()
    assert box.btn_toggle.text() == "思考中… ∨"
    box.toggle()
    assert not box._body.isHidden()  # 展开
    assert "思考中…" in box._body.text()  # 展开一次性渲染全文
    box.toggle()
    assert box._body.isHidden()  # 再点折叠收起
    assert box.btn_toggle.text() == "思考中… ∨"


def test_thinking_box_streaming_append_while_expanded(qtbot):
    """#395 AC：展开后流式增量继续追加显示（折叠态只进缓冲）。"""
    from src.gui.pane import ThinkingBox

    box = ThinkingBox()
    qtbot.addWidget(box)
    box.add_delta("第一段")  # 折叠态：只进缓冲不渲染
    box.toggle()  # 展开 → 一次性渲染全文
    assert "第一段" in box._body.text()
    box.add_delta("第二段")  # 展开态流式追加
    assert "第二段" in box._body.text()  # 增量继续追加
    assert "第一段" in box._body.text()  # 全文仍在


def test_pane_thinking_delta_creates_box_once(qtbot):
    p = ChatPane("t1")
    qtbot.addWidget(p)
    p.thinking_delta("a")
    p.thinking_delta("b")
    assert p._thinking_box is not None
    assert p._thinking_box._buf == "ab"  # #395: 默认折叠，增量只进缓冲
    # 工具事件收掉当前块，下一次思考起新块
    p.append_tool("execute", "{}", False, "ok")
    assert p._thinking_box is None
    p.thinking_delta("c")
    box = p._thinking_box
    assert box is not None and box._buf == "c"
    box.toggle()  # #395: 展开后渲染全文
    assert "c" in box._body.text()


def test_thinking_box_marked_done_on_block_boundary(qtbot):
    """#395: 块边界（工具调用 / 消息结束）→ 按钮切已完成态「思考 ∨」。"""
    p = ChatPane("t1")
    qtbot.addWidget(p)
    p.thinking_delta("在想")
    box = p._thinking_box
    assert box.btn_toggle.text() == "思考中… ∨"  # 进行中
    p.append_tool("execute", "{}", False, "ok")  # 块边界
    assert box._done is True
    assert box.btn_toggle.text() == "思考 ∨"  # 已完成

    p2 = ChatPane("t2")
    qtbot.addWidget(p2)
    p2.thinking_delta("又想")
    box2 = p2._thinking_box
    p2.ai_end("回答")  # 消息结束也是块边界
    assert box2._done is True
    assert box2.btn_toggle.text() == "思考 ∨"


def test_append_thinking_replay_collapsed(qtbot):
    """#395: 历史回放思考块默认折叠、已完成态；空思考不出空块。"""
    from src.gui.pane import ThinkingBox

    p = ChatPane("t1")
    qtbot.addWidget(p)
    p.append_thinking("过去的思考")
    boxes = p.findChildren(ThinkingBox)
    assert len(boxes) == 1
    box = boxes[0]
    assert box._buf == "过去的思考"
    assert box._done is True
    assert box._body.isHidden()  # 默认折叠
    assert box.btn_toggle.text() == "思考 ∨"

    p2 = ChatPane("t2")
    qtbot.addWidget(p2)
    p2.append_thinking("   ")  # 空白思考
    assert p2.findChildren(ThinkingBox) == []  # AC: 无思考不出现空块


def test_new_session_placeholder_shown_then_hidden(qtbot):
    """空新会话显示占位引导；首条 user/AI 内容出现即从布局移除（2026-10-28 报障：
    点「+ 新会话」只见黑屏空面板，无引导；占位不留 item 空位，内容索引从 0 起）。"""
    from src.gui.pane import ChatPane

    pane = ChatPane("t-empty")
    qtbot.addWidget(pane)
    assert pane._placeholder is not None
    assert "新会话" in pane._placeholder.text()
    pane.append_user("hi")
    assert pane._placeholder is None  # 已移出布局
    assert pane._vbox.itemAt(0).widget() is not pane._placeholder


def test_rebuilt_empty_history_placeholder_stays(qtbot):
    """回放/undo 重建 0 条记录的会话：占位复原（不出现死黑屏）。"""
    from src.gui.pane import ChatPane

    pane = ChatPane("t-empty2")
    qtbot.addWidget(pane)
    pane.append_user("x")
    assert pane._placeholder is None
    pane.rebuild_from_records([])
    assert pane._placeholder is not None

# ---- 批次 3+4：↓回底 / 审批卡强制显形（布局未定型的过期 maximum 竞态 + 强制 reveal）
def _pane_real_overflow(qtbot, qapp, lines: int = 60):
    """真实布局溢出（offscreen 定尺寸）——滚动条 range 来自真实布局，非伪造。

    offscreen 布局跨事件迭代收敛（实测 2 轮），用 qtbot.wait 让真实时间过去、布局定型。
    """
    p = ChatPane("t1")
    qtbot.addWidget(p)
    p.setFixedSize(500, 300)
    p.show()
    for i in range(lines):
        p.append_user(f"line {i}")
    qtbot.wait(150)
    assert p.verticalScrollBar().maximum() > 0
    return p


def test_back_pill_real_overflow_click_reaches_bottom(qtbot, qapp):
    p = _pane_real_overflow(qtbot, qapp)
    sb = p.verticalScrollBar()
    sb.setValue(0)
    p._on_scroll(0)
    qapp.processEvents()
    assert p._back_btn.isVisible()
    p._back_btn.click()
    qtbot.wait(150)
    assert sb.value() == sb.maximum() and p.stick


def test_back_pill_click_after_content_growth_reaches_true_bottom(qtbot, qapp):
    """item 4：上翻期间内容持续变多，点 ↓ 必须落到*新的*底，而非旧位置/顶部。"""
    p = _pane_real_overflow(qtbot, qapp, lines=40)
    sb = p.verticalScrollBar()
    max_before = sb.maximum()
    assert max_before > 0
    sb.setValue(0)
    p._on_scroll(0)
    qapp.processEvents()
    for i in range(40, 120):
        p.append_user(f"line {i}")  # stick=False → 普通追加不拖回底
    p._back_btn.click()
    qtbot.wait(300)
    assert sb.maximum() > max_before
    assert sb.value() == sb.maximum() and p.stick


def test_approval_card_force_revealed_when_scrolled_up(qtbot, qapp):
    """item 3：审批卡 = 强制显形（用户翻看历史时，卡片也必须滚进视野）。"""
    from PySide6.QtWidgets import QWidget

    p = _pane_with_overflow(qtbot, qapp)
    p.snap_to_bottom()
    sb = p.verticalScrollBar()
    sb.setValue(0)
    p._on_scroll(0)
    p.append_card(QWidget())
    assert p.stick is True
    assert sb.value() == sb.maximum()
    assert not p._back_btn.isVisible()


def test_plain_content_does_not_yank_scrolled_up_user(qtbot, qapp):
    """回归护栏：普通消息不把上翻中的用户拖回底（审批卡除外）。"""
    p = _pane_with_overflow(qtbot, qapp)
    p.snap_to_bottom()
    sb = p.verticalScrollBar()
    sb.setValue(0)
    p._on_scroll(0)
    p.append_user("new msg while reading")
    assert p.stick is False and sb.value() == 0
    qtbot.wait(150)
    assert sb.value() == 0
    assert p._back_btn.isVisible()


def test_deferred_snap_respects_user_scroll_up(qtbot, qapp):
    """延迟再 snap 带 stick 护栏：窗内用户上翻 → 延迟动作不得覆盖其阅读位置。"""
    p = _pane_with_overflow(qtbot, qapp)
    p.snap_to_bottom()
    sb = p.verticalScrollBar()
    sb.setValue(0)
    p._on_scroll(0)
    qtbot.wait(150)
    assert sb.value() == 0 and p.stick is False


# ---- 最小宽度钳制（非最大化窗口被长内容撑宽的修复；Qt LabelWordWrapWide 先例）


def test_cap_label_clamps_minimum_width(qtbot):
    from src.gui.pane import CapLabel

    lab = CapLabel("A" * 5000 + "\n" + "B" * 5000)
    lab.setWordWrap(True)
    qtbot.addWidget(lab)
    assert lab.minimumSizeHint().width() <= 48
    assert lab.sizeHint().height() > 0


def test_pane_min_width_does_not_follow_content(qtbot):
    p = ChatPane("t1")
    qtbot.addWidget(p)
    p.append_fallback("x" * 5000)  # 超长单行内容
    p.append_subagent("researcher", "running" * 300)
    p.ai_delta("y" * 5000)
    p.flush_dirty()
    assert p.minimumSizeHint().width() <= 300
    assert p._ai_label.minimumSizeHint().width() <= 48


def test_image_row_wraps_in_horizontal_scroller(qtbot):
    from PySide6.QtWidgets import QScrollArea

    p = ChatPane("t1")
    qtbot.addWidget(p)
    w = p._image_row(["missing-thumbnail.png"] * 8)
    assert isinstance(w, QScrollArea)
    assert w.widgetResizable

def test_rebuild_from_records_is_idempotent(qtbot):
    """gui-ux16：重建幂等（先清后追加）——反复 rebuild 历史不叠加（旧「越撤回越长」根因）；
    流式瞬态（AI 标签/思考块）随重建复位，后续 ai_delta/thinking_delta 从零重建；
    重建为空 → 占位复原（与 test_rebuilt_empty_history_placeholder_stays 语义一致）。"""
    from src.gui.pane import ChatPane
    from src.gui.replay import Record, ToolRecord

    pane = ChatPane("t-idem")
    qtbot.addWidget(pane)
    recs = [
        Record(kind="user", text="这个人叫什么"),
        Record(kind="ai", text="这个人叫 Alice"),
        Record(kind="tool", tool=ToolRecord(name="ls", args_text="dir", error=False, output="ok")),
        Record(kind="user", text="他叫什么"),
    ]
    pane.rebuild_from_records(recs)
    n0 = pane._vbox.count()
    assert n0 == 5  # 4 条内容 + 末位 spacer
    # 反复重建（模拟连续 undo/切会话）→ 行数恒定，不再叠加
    pane.rebuild_from_records(recs)
    assert pane._vbox.count() == n0
    pane.rebuild_from_records(recs)
    assert pane._vbox.count() == n0
    # 重建后流式瞬态已复位：ai_delta/thinking_delta 从零重建
    assert pane._ai_label is None
    assert pane._thinking_box is None
    pane.ai_delta("新流")
    assert pane._ai_label is not None
    pane.thinking_delta("在想")
    assert pane._thinking_box is not None
    # 重建为空 → 占位复原（placeholder + spacer）
    pane.rebuild_from_records([])
    assert pane._vbox.count() == 2
    assert pane._placeholder is not None


# ------------------------------------------------------------------
# P3 regression：_clear_content 必须对孤立内容部件排程 deleteLater
# ------------------------------------------------------------------

def _make_card(i: int = 0):
    from types import SimpleNamespace

    from src.gui.cards import ApprovalCard

    inv = SimpleNamespace(name="execute", path=None, args={"command": f"cmd{i}"})
    return ApprovalCard(inv, "preview", lambda r: None, lambda: None)


def test_rebuild_delete_laters_orphaned_content(qtbot, qapp):
    """P3：_clear_content 孤立的部件须排程 deleteLater。

    无此修复时，ApprovalCard（持 live QTimer + 信号槽）成顶层 C++ 对象滞留，
    下一次自动 GC 周期 shiboken 包装器触发 C 级 finalizer 析构未删的 C++ 对象
    → 运行中 SIGSEGV（undo / 双 Esc 后发新消息闪退；rebuild_from_records 触发链）。
    判定 API：shiboken6.isValid（6.12 无 isDestroyed）；deleteLater 须事件循环
    空转才执行 → 用 qtbot.wait 驱动。"""
    import shiboken6

    p = ChatPane("t1")
    qtbot.addWidget(p)
    card = _make_card()
    p.append_card(card)
    assert card.parent() is not None
    p.rebuild_from_records([])
    assert card.parent() is None
    assert shiboken6.isValid(card)  # 尚未删除（等事件循环）
    qtbot.wait(200)  # 空转事件循环 → deleteLater 触发
    assert not shiboken6.isValid(card)  # C++ 对象已由事件循环删除，而非留给 GC 销毁


def test_rebuild_cards_gc_safe(qtbot, qapp):
    """P3：undo 触发的重建链路不得给 GC 留下任何可析构的孤立卡片。"""
    import gc

    import shiboken6

    p = ChatPane("t1")
    qtbot.addWidget(p)
    cards = []
    for i in range(5):
        c = _make_card(i)
        p.append_card(c)
        cards.append(c)
    p.rebuild_from_records([])
    gc.collect()
    qtbot.wait(200)
    assert all(not shiboken6.isValid(c) for c in cards)
    # 重建后面板仍可用
    p.append_user("after crash window")
    p.append_fallback("ok")


# ------------------------------------------------------------------
# #36 常驻上箭头（GUI）：↑ pill 贴 ↓ 正上方，常驻显示，一键回视口严格上方最近用户消息
# ------------------------------------------------------------------

def _user_tops(p):
    return [
        w.y()
        for i in range(p._vbox.count() - 1)  # noqa: SLF001 末位 spacer 恒排除
        if (w := p._vbox.itemAt(i).widget()) is not None  # noqa: SLF001
        and w.objectName() == "bub-user"
    ]


def test_up_pill_visible_in_both_scroll_states(qtbot, qapp):
    """#36: ↑ pill 常驻（异于 ↓ 两态）——贴底与上翻两态均可见。"""
    p = _pane_with_overflow(qtbot, qapp)
    p.snap_to_bottom()
    assert p._back_btn is not None  # noqa: SLF001
    assert not p._back_btn.isVisible()
    assert p._up_btn.isVisible()  # noqa: SLF001
    sb = p.verticalScrollBar()
    sb.setValue(0)
    p._on_scroll(0)  # noqa: SLF001
    assert p._up_btn.isVisible()  # noqa: SLF001
    assert p._back_btn.isVisible()


def test_jump_up_lands_on_nearest_user_message_strictly_above(qtbot, qapp):
    """#36: 点 ↑ → 顶线严格在视口上方（y()+h <= value）最近一条用户气泡顶线对齐视口顶线；
    顶线 == 视口顶（部分可见）的气泡跳过；落点后 ↓ 出现。"""
    p = _pane_real_overflow(qtbot, qapp, lines=40)
    sb = p.verticalScrollBar()
    tops = _user_tops(p)
    assert len(tops) > 6
    sb.setValue(tops[5])
    p._on_scroll(tops[5])  # noqa: SLF001
    assert p.jump_up() is True
    assert sb.value() == tops[4]  # 气泡 0..4 完全在上方；气泡 5 顶线==视口顶 → 跳过
    assert p._back_btn.isVisible()  # sticky 状态机自动显 ↓


def test_jump_up_no_target_is_noop(qtbot, qapp):
    """#36: 视口严格上方无用户消息 → jump_up 返回 False 且滚动位置不变。"""
    p = _pane_real_overflow(qtbot, qapp, lines=40)
    sb = p.verticalScrollBar()
    sb.setValue(0)
    p._on_scroll(0)  # noqa: SLF001
    assert p.jump_up() is False
    assert sb.value() == 0


def test_jump_up_landing_survives_rebuild(qtbot, qapp):
    """#36: 目标点击时求值（不缓存）——rebuild 换新部件后无旧坐标残留。"""
    from src.gui.replay import Record

    p = _pane_real_overflow(qtbot, qapp, lines=40)
    recs = [Record(kind="user", text=f"问{i} " + "x" * 60) for i in range(40)]
    p.rebuild_from_records(recs)
    qtbot.wait(150)
    assert p.verticalScrollBar().maximum() > 0
    sb = p.verticalScrollBar()
    tops = _user_tops(p)  # 新部件，y 重新求值
    assert len(tops) == 40
    sb.setValue(tops[5])
    p._on_scroll(tops[5])  # noqa: SLF001
    assert p.jump_up() is True
    assert sb.value() == tops[4]
