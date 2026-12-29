# -*- coding: utf-8 -*-
"""#314 字体缩放启动期时序回归测试（offscreen 行为级）。

根因（issue 探针实证）：旧顺序 `_build_ui()` → `apply_theme(...)`——widget 先构造、
主题后应用；app font 桥接（setFont + setStyleSheet 重放触发 re-polish）只对**已 polish**
的 widget 派发 FontChange，启动期刚构造的 widget 收不到事件 → QSS 无显式字号、回落
app font 的元素（输入框/气泡/树列表/菜单）停在 100%，需再按一次缩放键才跟随。
修复（方案 A）：`MainWindow.__init__` 把 `apply_theme` 挪到 `_build_ui` **之前**，
widget 构造期即解析到缩放后 app font + 持久化主题 token。

覆盖（issue #314 验收对照）：
- 验收 1（冷启动首屏 120%）：gui.json 置 font_scale=1.2 → MainWindow 冷启动后
  输入框字体/固定高度、气泡、树列表首屏即 120%，QSS 通道（显式字号元素/菜单 QSS 面）同步缩放；
- 验收 4（探针对照行行为级）：「先 apply_theme(1.2) 再构造」→ 构造期字体/高度直接正确
  （修复后的生产顺序；旧「先构造再 apply」顺序的 FontChange 缺口由本文件冷启动集成断言兜住）；
- `_base_fonts` 首捕时机前移后仍捕获纯净 app font，幂等不叠乘契约不变；
- 验收 3（font_scale 缺省/1.0 零回归，#265 契约）：QSS 逐字节原样 + app font 等值 + 输入框高度基线；
- 验收 2（Ctrl+=/-/0 行为不变）由既有 tests/test_gui_font_zoom.py 全套承担，本文件不重复。

通道分工说明（theme.py QSS 模板实证）：`#input-edit` / `#bub-user` / `#bub-ai` /
`QTreeWidget#session-list` / `QMenuBar` / `QMenu` 均**无**显式 font-size 声明 →
全部走 app font 桥接通道（本 bug 的影响面）；标题/徽标/按钮等显式 px 元素走 QSS 出口
正则通道（冷启动断言里以 styleSheet 内容代表）。菜单与树/气泡同通道（QSS 无字号声明），
菜单 widget 未 show 时 font() 解析不稳定，故以同通道代表 widget（树/气泡）+ QSS 内容断言覆盖。

纪律：offscreen Qt；.scratch/ 下 os.makedirs 自建目录 + monkeypatch theme.gui_home
（勿用 tmp_path/tempfile，WinError 5 中毒史；永不触真实 %APPDATA%\\Jarvis\\gui.json）；
测试后复位全局缩放态（_applied_scale 模块级，不泄漏进其他 GUI 测试文件）。
"""
import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QLabel

from src.gui import theme
from src.gui.events import UiBridge
from src.gui.input_bar import InputBar, compute_input_height
from src.gui.main_window import MainWindow
from src.gui.replay import Record
from src.gui.runtime import GuiPresenter
from tests.test_gui_presenter import _fake_runtime

RECORDS = [Record(kind="user", text="这个人叫什么")]


def _probe_home(tag: str, monkeypatch) -> Path:
    """自建 probe 目录（os.makedirs，禁 tmp_path）并把 theme.gui_home 指过去。"""
    d = Path(".scratch") / "font_scale_startup_probe" / tag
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


def _normalized_base(qapp) -> float:
    """归一到 1.0 后捕获纯净 base 字号（跨文件会话安全：前序测试可能遗留缩放态）。"""
    theme.apply_theme(qapp, "dark", 1.0)
    return qapp.font().pointSizeF()


def _write_gui_json(home: Path, **kv) -> None:
    (home / "gui.json").write_text(json.dumps(kv), encoding="utf-8")


def _bub_user_font(pane) -> float:
    """pane 内用户气泡（bub-user，QSS 无字号声明 → app font 通道）的字号。"""
    hits = [w for w in pane.findChildren(QLabel) if w.objectName() == "bub-user"]
    assert len(hits) == 1, f"bub-user 应恰好 1 个，实际 {len(hits)}"
    return hits[0].font().pointSizeF()


# ---- 1. 探针对照行行为级：先 apply 再构造 → 构造期直接正确（修复后的生产顺序）------
def test_apply_then_construct_starts_scaled(qapp):
    """apply_theme(1.2) 后构造的 InputBar：字体/固定高度首屏即 120%（探针 control 行）。

    旧顺序「先构造再 apply」的缺口：re-polish 不回头派发 FontChange 给刚构造 widget
    （探针实证 show+processEvents 也不救）；新顺序下生产路径 = 先 apply 再构造，
    构造期 fontMetrics 已是缩放后行高 → _refit 一次到位。"""
    base_pt = _normalized_base(qapp)
    base_bar = InputBar()  # app font 仍 1.0 → 基线固定高度
    base_h = base_bar.edit.maximumHeight()

    theme.apply_theme(qapp, "dark", 1.2)
    bar = InputBar()  # 构造在 apply 之后 → 首屏即正确（无需任何按键/重放）

    assert bar.edit.font().pointSizeF() == pytest.approx(base_pt * 1.2, rel=1e-3)
    h = bar.edit.maximumHeight()
    assert h == compute_input_height(bar.edit.fontMetrics().height())
    assert h > base_h  # 固定高度随新行高增长（文字不被裁切）


# ---- 2. 冷启动集成：gui.json font_scale=1.2 → MainWindow 首屏全通道 120% ------------
def test_cold_start_persisted_scale_first_screen(qapp, monkeypatch):
    """验收 1：font_scale=1.2 冷启动，输入框/气泡/树列表首屏即 120% + QSS 通道同步。

    回归锚点：修复前此场景输入框停在 100%（fixedH=64/pointSizeF=9.00 探针实证），
    需再按一次 Ctrl+= 才跟随；修复后 __init__ 先 apply 再 _build_ui，无需任何按键。"""
    home = _probe_home("cold-120", monkeypatch)
    _write_gui_json(home, font_scale=1.2)
    base_pt = _normalized_base(qapp)
    base_bar = InputBar()
    base_h = base_bar.edit.maximumHeight()

    rt = _fake_runtime()
    bridge = UiBridge()
    p = GuiPresenter(rt, bridge)
    win = MainWindow(p, bridge)
    try:
        # ① 内核态：持久化系数在构造完成时已生效（不再滞后于 widget 构造）
        assert theme.current_scale() == pytest.approx(1.2)
        assert theme.applied_theme() == "dark"
        # ② app font 通道：输入框（#input-edit，QSS 无字号声明）首屏即 120%
        edit = win.input_bar.edit
        assert edit.font().pointSizeF() == pytest.approx(base_pt * 1.2, rel=1e-3)
        # ③ 输入框固定高度 = 缩放后行高重算（_refit 构造期一次到位）
        h = edit.maximumHeight()
        assert h == compute_input_height(edit.fontMetrics().height())
        assert h > base_h
        # ④ 树列表（#session-list，QSS 无字号声明）首屏即 120%
        assert win.project_tree.font().pointSizeF() == pytest.approx(base_pt * 1.2, rel=1e-3)
        # ⑤ 侧输入条镜像同通道
        assert win.side_input_bar.edit.font().pointSizeF() == pytest.approx(base_pt * 1.2, rel=1e-3)
        # ⑥ 气泡（bub-user，QSS 无字号声明）：冷建 pane 重放记录后首屏即 120%
        monkeypatch.setattr(win, "_merged_display_records", lambda tid: RECORDS)
        win._switch_to("t-startup")
        pane = win.panes["t-startup"]
        assert _bub_user_font(pane) == pytest.approx(base_pt * 1.2, rel=1e-3)
        # ⑦ QSS 通道（显式字号元素；菜单 QSS 面无 font-size 声明、走 ④ 同 app font 通道）：
        #    12px×1.2=14.4→14 出现、原 12px/11px 消失（11×1.2=13.2→13）、16px×1.2=19.2→19 出现。
        #    注：13px×1.2=15.6→16，故 16px 仍存在（源自 13px 元素），不可断言其消失。
        qss = qapp.styleSheet()
        assert "font-size: 14px" in qss
        assert "font-size: 12px" not in qss
        assert "font-size: 11px" not in qss
        assert "font-size: 19px" in qss
    finally:
        win.close()


# ---- 3. _base_fonts 首捕前移契约：纯净 base + 幂等不叠乘 -----------------------------
def test_base_font_capture_pure_and_no_compounding(qapp, monkeypatch):
    """apply_theme 前移后 _base_fonts 首捕仍是纯净 app font；重复 apply 不叠乘。

    apply_theme 是 app.setFont 唯一调用点（grep 实证）→ 首捕时机前移到 widget 构造前
    不改变「捕获纯净 base」语义；1.2 冷启动后任意次重放（切主题 scale=None / 显式 1.2）
    都保持 base×1.2，不出现 1.44× 叠乘。"""
    home = _probe_home("no-compound", monkeypatch)
    _write_gui_json(home, font_scale=1.2)
    base_pt = _normalized_base(qapp)

    rt = _fake_runtime()
    bridge = UiBridge()
    p = GuiPresenter(rt, bridge)
    win = MainWindow(p, bridge)
    try:
        assert qapp.font().pointSizeF() == pytest.approx(base_pt * 1.2, rel=1e-3)
        # 切主题路径（scale=None）：保持当前系数，app font 不叠乘不重置
        theme.apply_theme(qapp, "nord")
        assert qapp.font().pointSizeF() == pytest.approx(base_pt * 1.2, rel=1e-3)
        # 显式同系数重放：仍 1.2×（非 1.44×）
        theme.apply_theme(qapp, "dark", 1.2)
        assert qapp.font().pointSizeF() == pytest.approx(base_pt * 1.2, rel=1e-3)
        # 复位 1.0 → 回纯净 base（等值短路零副作用，#265 契约）
        theme.apply_theme(qapp, "dark", 1.0)
        assert qapp.font().pointSizeF() == pytest.approx(base_pt, rel=1e-3)
    finally:
        win.close()


# ---- 4. 验收 3：font_scale 缺省/1.0 零回归（#265 契约）--------------------------------
def test_cold_start_default_scale_zero_regression(qapp, monkeypatch):
    """gui.json 无 font_scale 键（老用户文件）冷启动：QSS 逐字节原样 + app font 等值
    + 输入框高度基线 + 树/气泡 100%（缺省用户零回归，缩放内核零触发）。"""
    home = _probe_home("cold-default", monkeypatch)
    _write_gui_json(home, theme="dark")  # 旧格式文件：只有 theme 键
    base_pt = _normalized_base(qapp)
    base_bar = InputBar()
    base_h = base_bar.edit.maximumHeight()

    rt = _fake_runtime()
    bridge = UiBridge()
    p = GuiPresenter(rt, bridge)
    win = MainWindow(p, bridge)
    try:
        assert theme.current_scale() == 1.0
        # app font 等值短路：1.0 → setFont(base) 零副作用
        assert qapp.font().pointSizeF() == pytest.approx(base_pt, rel=1e-3)
        # QSS 逐字节原样（scale=1.0 出口正则不触发）
        assert qapp.styleSheet() == theme.stylesheet(theme.applied_theme(), 1.0)
        assert "font-size: 12px" in qapp.styleSheet()  # 模板原值未被缩放
        # 输入框/树/侧条停在基线（缺省用户观感不变）
        assert win.input_bar.edit.maximumHeight() == base_h
        assert win.project_tree.font().pointSizeF() == pytest.approx(base_pt, rel=1e-3)
        assert win.side_input_bar.edit.font().pointSizeF() == pytest.approx(base_pt, rel=1e-3)
        # 气泡 100%
        monkeypatch.setattr(win, "_merged_display_records", lambda tid: RECORDS)
        win._switch_to("t-default")
        assert _bub_user_font(win.panes["t-default"]) == pytest.approx(base_pt, rel=1e-3)
    finally:
        win.close()
