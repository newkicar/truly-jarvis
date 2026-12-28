# -*- coding: utf-8 -*-
"""#266 字体缩放交互层行为级测试（offscreen）：视图菜单 + 快捷键 + 状态栏通知 + 历史重排。

覆盖（issue #266 测试规格）：
- 放大触发后：app stylesheet 含缩放后字号 + font_scale 落盘 + 既有消息重排不丢内容；
- Ctrl+0 复位 1.0（QSS 与现状一致）；
- 钳位边界（2.0 / 0.8）不崩且 notify 正确（边界通知一次）；
- 快捷键不劫持输入框文字（与输入框键位无冲突）；
- 重启（新 MainWindow 同 gui_home）缩放保持；切主题不抹 font_scale（合并写 UI 路径）。

纪律：offscreen Qt；.scratch/ 下 os.makedirs 自建目录 + monkeypatch theme.gui_home
（勿用 tmp_path/tempfile，WinError 5 中毒史；永不触真实 %APPDATA%\\Jarvis\\gui.json）；
测试后复位全局缩放态（_applied_scale 模块级，不泄漏进其他 GUI 测试文件）。
"""
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QShortcut
from PySide6.QtWidgets import QApplication

from src.gui import theme
from src.gui.events import UiBridge
from src.gui.main_window import MainWindow
from src.gui.replay import Record, ToolRecord
from src.gui.runtime import GuiPresenter
from tests.test_gui_presenter import _fake_runtime

RECORDS = [
    Record(kind="user", text="这个人叫什么"),
    Record(kind="ai", text="这个人叫 Alice"),
    Record(
        kind="tool",
        tool=ToolRecord(name="ls", args_text="dir", error=False, output="ok"),
    ),
]


def _probe_home(tag: str, monkeypatch) -> Path:
    """自建 probe 目录（os.makedirs，禁 tmp_path）并把 theme.gui_home 指过去。"""
    d = Path(".scratch") / "font_zoom_probe" / tag
    if d.exists():
        for f in d.iterdir():
            f.unlink()
    os.makedirs(d, exist_ok=True)
    monkeypatch.setattr(theme, "gui_home", lambda: d)
    return d


@pytest.fixture()
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app
    # 复位全局缩放态 + 主题（模块级状态；不泄漏进其他测试文件）
    theme.apply_theme(app, "dark", 1.0)


def _win(qapp, monkeypatch, tag: str):
    """MainWindow + fake runtime + gui_home 指向自建目录（font_scale 落盘不外泄）。"""
    home = _probe_home(tag, monkeypatch)
    rt = _fake_runtime()
    bridge = UiBridge()
    p = GuiPresenter(rt, bridge)
    win = MainWindow(p, bridge)
    return win, p, rt, home


def _pane_texts(pane) -> str:
    """pane 内容文本聚合（用户/AI 气泡 + 工具行摘要；断言用）。"""
    from src.gui.pane import ToolLineWidget

    out = []
    for i in range(pane._vbox.count()):
        w = pane._vbox.itemAt(i).widget()
        if w is None:
            continue
        if isinstance(w, ToolLineWidget):
            out.append(w._summary.text())
        elif hasattr(w, "text"):
            out.append(w.text())
    return "\n".join(out)


def _sc(win, seq: str) -> QShortcut:
    """按 key 串找 QShortcut（test_gui_esc Ctrl+N 先例）。"""
    hits = [x for x in win.findChildren(QShortcut) if x.key().toString() == seq]
    assert len(hits) == 1, f"QShortcut {seq} 应恰好 1 个，实际 {len(hits)}"
    return hits[0]


# ---- 1. 放大：QSS 缩放 + 落盘 + 内容不丢 + 状态栏通知 ---------------------------
def test_zoom_in_scales_persists_and_preserves_content(qapp, monkeypatch):
    win, p, rt, home = _win(qapp, monkeypatch, "zoom-in")
    try:
        monkeypatch.setattr(win, "_merged_display_records", lambda tid: RECORDS)
        win._switch_to("t-zoom")
        pane = win.panes["t-zoom"]
        before = _pane_texts(pane)
        assert "这个人叫 Alice" in before and "这个人叫什么" in before
        assert "font-size: 12px" in qapp.styleSheet()  # 未缩放基线

        win._on_zoom_in()  # 1.0 → 1.1

        # ① app stylesheet 含缩放后字号：14px×1.1=15.4→15、16px×1.1=17.6→18
        #    （15/18 为模板原不存在的值；11px×1.1=12.1→12 → 原 11px/16px 消失）
        qss = qapp.styleSheet()
        assert "font-size: 15px" in qss
        assert "font-size: 18px" in qss
        assert "font-size: 11px" not in qss
        assert "font-size: 16px" not in qss
        assert theme.current_scale() == pytest.approx(1.1)
        # ② font_scale 落盘（gui_home 已指 probe 目录）
        assert theme.load_font_scale() == pytest.approx(1.1)
        # ③ 既有消息重排不丢内容（rebuild_from_records 幂等重放）
        after = _pane_texts(pane)
        assert "这个人叫 Alice" in after
        assert "这个人叫什么" in after
        assert "ls" in after  # 工具行仍在
        # ④ 状态栏百分比通知
        assert win.status_label.text() == "字体 110%"
    finally:
        win.close()


# ---- 2. 快捷键：存在性 + 接线（Ctrl+= / Ctrl+Shift+= / Ctrl+- / Ctrl+0）---------
def test_zoom_shortcuts_exist_and_wired(qapp, monkeypatch):
    win, p, rt, home = _win(qapp, monkeypatch, "shortcuts")
    try:
        _sc(win, "Ctrl+=")
        _sc(win, "Ctrl+Shift+=")
        _sc(win, "Ctrl+-")
        _sc(win, "Ctrl+0")
        assert theme.current_scale() == 1.0  # 新 home → 缺省 1.0
        _sc(win, "Ctrl+=").activated.emit()
        assert theme.current_scale() == pytest.approx(1.1)
        _sc(win, "Ctrl+Shift+=").activated.emit()  # 变体同义
        assert theme.current_scale() == pytest.approx(1.2)
        _sc(win, "Ctrl+-").activated.emit()
        assert theme.current_scale() == pytest.approx(1.1)
        _sc(win, "Ctrl+0").activated.emit()
        assert theme.current_scale() == 1.0
    finally:
        win.close()


def test_zoom_reset_shortcut_restores_baseline_qss(qapp, monkeypatch):
    """Ctrl+0 复位 1.0：QSS 与现状（未缩放）一致。"""
    win, p, rt, home = _win(qapp, monkeypatch, "reset")
    try:
        win._on_zoom_in()
        win._on_zoom_in()  # 1.2
        assert "font-size: 19px" in qapp.styleSheet()  # 16×1.2=19.2→19
        _sc(win, "Ctrl+0").activated.emit()
        assert theme.current_scale() == 1.0
        assert qapp.styleSheet() == theme.stylesheet(theme.applied_theme(), 1.0)
        assert "font-size: 12px" in qapp.styleSheet()
        assert "font-size: 19px" not in qapp.styleSheet()
        assert theme.load_font_scale() == 1.0
        assert win.status_label.text() == "字体 100%"
    finally:
        win.close()


# ---- 3. 钳位边界：不崩 + notify 正确（一次）------------------------------------
def test_zoom_clamp_boundaries_notify_once(qapp, monkeypatch):
    win, p, rt, home = _win(qapp, monkeypatch, "edge")
    try:
        win._switch_to("t-edge")
        # 上界 2.0：继续放大不崩、值不变、边界通知
        win._apply_font_scale(2.0)
        assert theme.current_scale() == 2.0
        assert win.status_label.text() == "字体 200%"
        win._on_zoom_in()
        assert theme.current_scale() == 2.0
        assert "最大" in win.status_label.text()
        assert "200%" in win.status_label.text()
        txt = win.status_label.text()
        win._on_zoom_in()  # 再按：同文案不重复写（通知一次）
        assert win.status_label.text() == txt
        # 下界 0.8：继续缩小不崩、值不变、边界通知
        win._apply_font_scale(0.8)
        assert theme.current_scale() == 0.8
        assert win.status_label.text() == "字体 80%"
        win._on_zoom_out()
        assert theme.current_scale() == 0.8
        assert "最小" in win.status_label.text()
        assert "80%" in win.status_label.text()
        assert theme.load_font_scale() == 0.8
    finally:
        win.close()


# ---- 4. 视图菜单：位置 + 三项 + 触发即生效 --------------------------------------
def test_view_menu_after_theme_and_triggers(qapp, monkeypatch):
    from PySide6.QtWidgets import QMenuBar

    win, p, rt, home = _win(qapp, monkeypatch, "menu")
    try:
        mb = win.menuBar()
        assert isinstance(mb, QMenuBar)
        titles = [a.text() for a in mb.actions()]
        assert "视图" in titles
        assert titles.index("视图") == titles.index("主题") + 1  # 「主题」菜单后
        view = next(a.menu() for a in mb.actions() if a.text() == "视图")
        acts = view.actions()
        zoom_in = next(a for a in acts if "放大" in a.text())
        zoom_out = next(a for a in acts if "缩小" in a.text())
        zoom_reset = next(a for a in acts if "实际大小" in a.text())
        zoom_in.trigger()
        assert theme.current_scale() == pytest.approx(1.1)
        zoom_out.trigger()
        zoom_out.trigger()
        assert theme.current_scale() == pytest.approx(0.9)
        zoom_reset.trigger()
        assert theme.current_scale() == 1.0
        assert theme.load_font_scale() == 1.0
    finally:
        win.close()


# ---- 5. 快捷键不劫持输入框文字（与输入框键位无冲突）------------------------------
def test_zoom_keys_do_not_hijack_typed_text(qapp, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QKeyEvent

    win, p, rt, home = _win(qapp, monkeypatch, "no-hijack")
    try:
        edit = win.input_bar.edit
        edit.setFocus()
        scale0 = theme.current_scale()
        # 裸 = / - / 0：InputBar eventFilter 不拦截（无键位冲突）→ 原生路径字符入框
        for key, ch in (
            (Qt.Key_Equal, "="),
            (Qt.Key_Minus, "-"),
            (Qt.Key_0, "0"),
        ):
            ev = QKeyEvent(QKeyEvent.Type.KeyPress, key, Qt.NoModifier, ch)
            assert win.input_bar.eventFilter(edit, ev) is False
            edit.keyPressEvent(ev)
        assert edit.toPlainText() == "=-0"
        assert theme.current_scale() == scale0  # 缩放未触发
    finally:
        win.close()


# ---- 6. 持久化闭环：重启保持 + 切主题不抹 font_scale ------------------------------
def test_scale_persists_across_restart(qapp, monkeypatch):
    _probe_home("restart", monkeypatch)
    rt = _fake_runtime()
    p = GuiPresenter(rt, UiBridge())
    win = MainWindow(p, p.bridge)
    try:
        win._on_zoom_in()
        assert theme.load_font_scale() == pytest.approx(1.1)
        # 模拟重启：新 MainWindow（同 gui_home）→ 缩放恢复 + QSS 重放
        rt2 = _fake_runtime()
        p2 = GuiPresenter(rt2, UiBridge())
        win2 = MainWindow(p2, p2.bridge)
        assert theme.current_scale() == pytest.approx(1.1)
        assert "font-size: 15px" in qapp.styleSheet()  # 14×1.1=15.4→15
        win2.close()
    finally:
        win.close()


def test_theme_switch_preserves_font_scale(qapp, monkeypatch):
    """切主题（save_theme 合并写 + apply_theme 不带 scale）不抹 font_scale。"""
    win, p, rt, home = _win(qapp, monkeypatch, "theme-coexist")
    try:
        win._on_zoom_in()  # 1.1
        win._on_theme("nord")
        assert theme.current_scale() == pytest.approx(1.1)
        assert theme.load_theme() == "nord"
        assert theme.load_font_scale() == pytest.approx(1.1)
        assert "font-size: 15px" in qapp.styleSheet()  # 缩放随新主题 QSS 重放
    finally:
        win.close()


# ---- 7. #268：缩放后输入条固定高度自动 refit（主 + 侧两条）------------------------
def test_zoom_refits_both_input_bars(qapp, monkeypatch):
    """_apply_font_scale 后主/侧 InputBar 固定高度随新行高重算（复位回基线）。"""
    from src.gui.input_bar import compute_input_height

    win, p, rt, home = _win(qapp, monkeypatch, "refit")
    try:
        qapp.processEvents()
        h1 = (win.input_bar.edit.maximumHeight(), win.side_input_bar.edit.maximumHeight())
        win._apply_font_scale(1.5)
        qapp.processEvents()
        for bar, base_h in zip((win.input_bar, win.side_input_bar), h1):
            h2 = bar.edit.maximumHeight()
            assert h2 > base_h
            assert h2 == compute_input_height(bar.edit.fontMetrics().height())
        win._apply_font_scale(1.0)
        qapp.processEvents()
        assert win.input_bar.edit.maximumHeight() == h1[0]
        assert win.side_input_bar.edit.maximumHeight() == h1[1]
    finally:
        win.close()
