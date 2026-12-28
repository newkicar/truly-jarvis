# -*- coding: utf-8 -*-
"""#265 字体缩放内核单测：clamp / gui.json 持久化 / QSS 出口缩放 / scaled_px / mono_font。

纪律：offscreen Qt；.scratch/ 下 os.makedirs 自建目录 + monkeypatch theme.gui_home
（勿用 tmp_path/tempfile，WinError 5 中毒史；永不触真实 %APPDATA%\\Jarvis\\gui.json）。
"""
import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from src.gui import md_render, theme

ALL_THEMES = theme.THEMES


def _probe_home(tag: str, monkeypatch) -> Path:
    """自建 probe 目录（os.makedirs，禁 tmp_path）并把 theme.gui_home 指过去。"""
    d = Path(".scratch") / "font_scale_probe" / tag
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
    # 复位全局缩放态（_applied_scale 模块级；不泄漏进其他 GUI 测试文件）
    theme.apply_theme(app, "dark", 1.0)


# ---- 1. 钳位纯函数 -------------------------------------------------------------
def test_clamp_scale_boundaries():
    assert theme.clamp_scale(0.8) == 0.8
    assert theme.clamp_scale(2.0) == 2.0
    assert theme.clamp_scale(1.0) == 1.0
    assert theme.clamp_scale(1.37) == pytest.approx(1.37)  # 区间内原样
    assert theme.clamp_scale(0.5) == 0.8   # 下越界钳到下界
    assert theme.clamp_scale(0.0) == 0.8
    assert theme.clamp_scale(2.5) == 2.0   # 上越界钳到上界
    assert theme.clamp_scale(99.0) == 2.0


def test_clamp_scale_invalid_falls_back_to_default():
    assert theme.clamp_scale(None) == 1.0
    assert theme.clamp_scale("abc") == 1.0
    assert theme.clamp_scale(object()) == 1.0
    assert theme.clamp_scale(float("nan")) == 1.0
    assert theme.clamp_scale(float("inf")) == 2.0  # inf 钳到上界（数值语义）


# ---- 2. gui.json 持久化 --------------------------------------------------------
def test_load_font_scale_missing_file_defaults_to_one_real(monkeypatch):
    home = _probe_home("missing", monkeypatch)
    assert not (home / "gui.json").exists()
    assert theme.load_font_scale() == 1.0


def test_load_font_scale_legacy_file_without_key(monkeypatch):
    """旧文件（只有 theme 键、无 font_scale）→ 缺省 1.0（#265 兼容契约）。"""
    home = _probe_home("legacy", monkeypatch)
    (home / "gui.json").write_text('{"theme": "nord"}', encoding="utf-8")
    assert theme.load_font_scale() == 1.0
    assert theme.load_theme() == "nord"  # 旧键不受影响


def test_load_font_scale_corrupt_file_falls_back(monkeypatch):
    home = _probe_home("corrupt", monkeypatch)
    (home / "gui.json").write_text("{not json", encoding="utf-8")
    assert theme.load_font_scale() == 1.0
    (home / "gui.json").write_text("[1, 2]", encoding="utf-8")  # 非 dict
    assert theme.load_font_scale() == 1.0
    (home / "gui.json").write_text('{"font_scale": "abc"}', encoding="utf-8")
    assert theme.load_font_scale() == 1.0


def test_font_scale_roundtrip_and_clamp_on_save(monkeypatch):
    home = _probe_home("roundtrip", monkeypatch)
    theme.save_font_scale(1.2)
    assert theme.load_font_scale() == pytest.approx(1.2)
    # 落盘的是钳位后的值（越界入参 → 边界）
    theme.save_font_scale(3.0)
    assert theme.load_font_scale() == 2.0
    data = json.loads((home / "gui.json").read_text(encoding="utf-8"))
    assert data["font_scale"] == 2.0
    theme.save_font_scale(0.1)
    assert theme.load_font_scale() == 0.8


def test_gui_json_both_keys_coexist(monkeypatch):
    """theme 与 font_scale 同文件互不覆盖（合并写；两种先后顺序都验）。"""
    home = _probe_home("coexist", monkeypatch)
    theme.save_font_scale(1.5)
    theme.save_theme("nord")  # 后写 theme 不得抹掉 font_scale
    assert theme.load_theme() == "nord"
    assert theme.load_font_scale() == pytest.approx(1.5)
    data = json.loads((home / "gui.json").read_text(encoding="utf-8"))
    assert data == {"font_scale": pytest.approx(1.5), "theme": "nord"}
    # 反序：先 theme 后 font_scale
    theme.save_theme("dracula")
    theme.save_font_scale(0.9)
    assert theme.load_theme() == "dracula"
    assert theme.load_font_scale() == pytest.approx(0.9)
    # 全新文件 save_theme 仍只写 theme 键（与旧行为逐字节一致）
    fresh = _probe_home("fresh-save", monkeypatch)
    theme.save_theme("light", fresh)
    assert json.loads((fresh / "gui.json").read_text(encoding="utf-8")) == {"theme": "light"}


# ---- 3. QSS 出口缩放 ------------------------------------------------------------
def test_stylesheet_scale_1_2_scaled_sizes():
    qss = theme.stylesheet("dark", 1.2)
    assert "font-size: 14px" in qss      # 12px × 1.2 = 14.4 → 14
    assert "font-size: 12px" not in qss  # 原 12px 全部被替换
    assert "font-size: 13px" in qss      # 11px × 1.2 = 13.2 → 13
    assert "font-size: 16px" in qss      # 13px × 1.2 = 15.6 → 16
    assert "font-size: 19px" in qss      # 16px × 1.2 = 19.2 → 19
    assert "$" not in qss                # 占位符替换不受缩放影响


def test_stylesheet_scale_one_byte_identical():
    """scale=1.0 零回归：与模板直替输出逐字节一致（#265 验收标准）。"""
    for name in ALL_THEMES:
        raw = theme._QSS.safe_substitute(theme.TOKENS[name])
        assert theme.stylesheet(name, 1.0) == raw, name
        assert theme.stylesheet(name) == raw, name  # 缺省参同口径


def test_stylesheet_scale_clamped_at_exit():
    assert theme.stylesheet("dark", 5.0) == theme.stylesheet("dark", 2.0)
    assert theme.stylesheet("dark", 0.1) == theme.stylesheet("dark", 0.8)


def test_apply_theme_scale_state(qapp):
    theme.apply_theme(qapp, "dark", 1.5)
    assert theme.current_scale() == pytest.approx(1.5)
    assert "font-size: 18px" in qapp.styleSheet()  # 模板 12px × 1.5 = 18px
    # scale=None（切主题路径）保持当前系数，不重置
    theme.apply_theme(qapp, "nord")
    assert theme.current_scale() == pytest.approx(1.5)
    assert theme.applied_theme() == "nord"
    # 显式 scale 覆盖
    theme.apply_theme(qapp, "nord", 1.0)
    assert theme.current_scale() == 1.0
    assert "font-size: 12px" in qapp.styleSheet()


# ---- 4. scaled_px / mono_font ---------------------------------------------------
def test_scaled_px_boundaries():
    assert theme.scaled_px(12, 1.0) == 12
    assert theme.scaled_px(12, 1.2) == 14   # 14.4 → 14
    assert theme.scaled_px(11, 1.1) == 12   # 12.1 → 12
    assert theme.scaled_px(12, 0.8) == 10   # 9.6 → 10
    assert theme.scaled_px(12, 2.0) == 24
    assert theme.scaled_px(12, 5.0) == 24   # 越界入参钳位后缩放
    assert theme.scaled_px(12, 0.0) == 10   # 同上（钳到 0.8）


def test_scaled_px_default_uses_current_scale(qapp):
    theme.apply_theme(qapp, "dark", 1.5)
    assert theme.scaled_px(12) == 18
    theme.apply_theme(qapp, "dark", 1.0)
    assert theme.scaled_px(12) == 12


def test_mono_font_point_size_follows_scale(qapp):
    theme.apply_theme(qapp, "dark", 1.0)
    assert md_render.mono_font().pointSizeF() == pytest.approx(10.0)
    theme.apply_theme(qapp, "dark", 1.5)
    assert md_render.mono_font().pointSizeF() == pytest.approx(15.0)
    theme.apply_theme(qapp, "dark", 2.0)
    assert md_render.mono_font().pointSizeF() == pytest.approx(20.0)


# ---- 5. app 级字体缩放（#268：QSS 无显式字号元素跟随 app font）-------------------
def test_app_font_scales_idempotent_and_resets(qapp):
    """apply_theme 收口 app font = base × scale：幂等不叠乘、可复位 base。

    base 按 app 实例首次 apply 缓存（WeakKeyDictionary）；scale=1.0 → app font ==
    base（setFont 等值短路，零副作用 = 零回归契约）。"""
    theme.apply_theme(qapp, "dark", 1.0)
    base_pt = qapp.font().pointSizeF()
    theme.apply_theme(qapp, "dark", 1.5)
    assert qapp.font().pointSizeF() == pytest.approx(base_pt * 1.5)
    # 幂等：重复 1.5 不叠乘（仍 1.5×，非 2.25×）
    theme.apply_theme(qapp, "dark", 1.5)
    theme.apply_theme(qapp, "dark", 1.5)
    assert qapp.font().pointSizeF() == pytest.approx(base_pt * 1.5)
    # 切主题（scale=None）保持当前系数：app font 不重置
    theme.apply_theme(qapp, "nord")
    assert qapp.font().pointSizeF() == pytest.approx(base_pt * 1.5)
    # 复位 1.0 → 回 base
    theme.apply_theme(qapp, "dark", 1.0)
    assert qapp.font().pointSizeF() == pytest.approx(base_pt)


def test_child_widgets_follow_app_font(qapp):
    """QSS 无显式 font-size 的元素（输入框/气泡/树列表）缩放后跟随 app font。

    生产时序：先应用基线 QSS（启动 polish）→ setFont + QSS 重放触发全局 re-polish，
    子 widget 按 app font 解析字体（qtbase：setFont 单独只达顶层 widget，子树不动）。"""
    from PySide6.QtWidgets import (
        QLabel,
        QListWidget,
        QPlainTextEdit,
        QTreeWidget,
        QVBoxLayout,
        QWidget,
    )

    theme.apply_theme(qapp, "dark", 1.0)
    base_pt = qapp.font().pointSizeF()
    host = QWidget()
    lay = QVBoxLayout(host)
    widgets = [QPlainTextEdit(), QLabel("bubble"), QTreeWidget(), QListWidget()]
    for w in widgets:
        lay.addWidget(w)
    host.show()
    qapp.processEvents()
    try:
        theme.apply_theme(qapp, "dark", 1.5)
        qapp.processEvents()
        for w in widgets:
            assert w.font().pointSizeF() == pytest.approx(base_pt * 1.5)
    finally:
        host.close()


def test_qss_explicit_font_size_wins_over_app_font(qapp):
    """QSS 显式 font-size 元素取 QSS 缩放值，不被 app font 二次缩放（分工不变）。"""
    from PySide6.QtWidgets import QPushButton, QVBoxLayout, QWidget

    theme.apply_theme(qapp, "dark", 1.0)
    host = QWidget()
    lay = QVBoxLayout(host)
    btn = QPushButton("发送")
    btn.setObjectName("btn-primary")
    lay.addWidget(btn)
    host.show()
    qapp.processEvents()
    try:
        theme.apply_theme(qapp, "dark", 1.5)
        qapp.processEvents()
        # btn-primary 模板 13px × 1.5 = 19.5 → 20（QSS 优先；app font 13.5pt 不参与）
        assert btn.font().pixelSize() == 20
    finally:
        host.close()


def test_input_bar_height_refits_on_scale(qapp):
    """InputBar 固定高度（5 行 × 行高）缩放后自动 refit，文字不被裁切。"""
    from PySide6.QtWidgets import QVBoxLayout, QWidget

    from src.gui.input_bar import InputBar, compute_input_height

    theme.apply_theme(qapp, "dark", 1.0)
    host = QWidget()
    lay = QVBoxLayout(host)
    bar = InputBar()
    lay.addWidget(bar)
    host.show()
    qapp.processEvents()
    h1 = bar.edit.maximumHeight()
    assert h1 == compute_input_height(bar.edit.fontMetrics().height())
    theme.apply_theme(qapp, "dark", 1.5)
    qapp.processEvents()
    h2 = bar.edit.maximumHeight()
    assert h2 > h1
    assert h2 == compute_input_height(bar.edit.fontMetrics().height())
    host.close()
