# -*- coding: utf-8 -*-
"""#329 doctor 状态色语义 token 迁移单测：状态→角色映射契约 + 调用时取色
（切主题重构建跟随）+ 对话框重渲时机（重开取新色板，打开期间不实时跟随=记录的限制）
+ 零硬编码 hex 防回潮护栏。

纪律：offscreen Qt；勿用 tmp_path/tempfile（WinError 5 中毒史）。
"""
import os
import re
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QLabel

from src.gui import doctor, theme

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCTOR_SRC = REPO_ROOT / "src" / "gui" / "doctor.py"

# 迁移前的全部硬编码 hex（_STATUS_COLOR 三色 + 默认灰 + 提示行灰），防回潮断言用
_LEGACY_HEXES = ("#2ecc71", "#f39c12", "#e74c3c", "#999999", "#8892a0")


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app
    # 复位全局主题态（模块级；不泄漏进其他测试文件）
    theme.apply_theme(app, "dark", 1.0)


def _rows() -> list[doctor.DoctorRow]:
    """四态覆盖：ok（带 hint）/ warn / fail / 未知状态（→muted 回落）。"""
    return [
        doctor.DoctorRow("LLM", "端点/凭据", doctor.STATUS_OK, "base · model", "key 已存"),
        doctor.DoctorRow("可选依赖", "Ollama", doctor.STATUS_WARN, "不可达", "起 ollama serve"),
        doctor.DoctorRow("检查点", "checkpoints.sqlite", doctor.STATUS_FAIL, "目录缺失", ""),
        doctor.DoctorRow("其他", "未知状态行", "probing", "探测中", "稍后"),
    ]


# ---------------------------------------------------------------- 1. 状态→角色映射契约
def test_status_token_mapping():
    """#326 MCP 行状态迁移先例对齐：ok→positive · warn→warning · fail→negative ·
    未知（含未来「进行中」「禁用」态）→muted。纯函数零 Qt 依赖。"""
    assert doctor._status_token(doctor.STATUS_OK) == "positive"
    assert doctor._status_token(doctor.STATUS_WARN) == "warning"
    assert doctor._status_token(doctor.STATUS_FAIL) == "negative"
    assert doctor._status_token("probing") == "muted"  # 进行中/探测中
    assert doctor._status_token("disabled") == "muted"  # 禁用
    assert doctor._status_token("") == "muted"  # 未知


# ---------------------------------------------------------------- 2. markup 调用时取色
def test_markup_uses_current_tokens(qapp):
    theme.apply_theme(qapp, "dark")
    tok = theme.tokens("dark")
    html = doctor.doctor_report_markup(_rows())
    # 状态点 = 语义 token（color: 前缀写全——迁移顺手修原 style="{hex}" 非法 CSS）
    assert f"color:{tok['positive']}" in html  # ok
    assert f"color:{tok['warning']}" in html  # warn
    assert f"color:{tok['negative']}" in html  # fail
    assert f"color:{tok['muted']}" in html  # 未知状态回落
    assert tok["faint"] in html  # 提示行 = faint（QSS #hint-note 同族）
    # 结构回归（工单 12 既有契约不破坏）
    assert "<b>LLM</b>" in html and "key 已存" in html
    for hexv in _LEGACY_HEXES:
        assert hexv not in html


def test_markup_escapes_untrusted(qapp):
    """escape-first 纪律不回归（token 化不得绕过转义）。"""
    theme.apply_theme(qapp, "dark")
    rows = [doctor.DoctorRow("<b>", "<i>item</i>", doctor.STATUS_OK, "<img src=x>", "&h")]
    html = doctor.doctor_report_markup(rows)
    assert "&lt;b&gt;" in html and "&lt;i&gt;item&lt;/i&gt;" in html
    assert "<img" not in html and "&amp;h" in html


# ---------------------------------------------------------------- 3. 切主题颜色跟随
def test_markup_follows_theme_switch(qapp):
    """色值调用时读取（无模块级冻结）：切主题后重构建 markup 即取新色板。"""
    rows = _rows()
    theme.apply_theme(qapp, "dark")
    dark_html = doctor.doctor_report_markup(rows)
    theme.apply_theme(qapp, "light")
    light_html = doctor.doctor_report_markup(rows)
    dark, light = theme.tokens("dark"), theme.tokens("light")
    assert f"color:{dark['positive']}" in dark_html
    assert f"color:{light['positive']}" in light_html
    assert f"color:{dark['positive']}" not in light_html  # 旧色板零残留
    assert dark["positive"] != light["positive"]
    theme.apply_theme(qapp, "dark")  # 复原，防跨文件泄漏


@pytest.mark.parametrize("name", theme.THEMES)
def test_markup_tokens_resolve_in_every_theme(qapp, name):
    """7 主题全量：ok/warn/fail/未知 四态 token 在各主题色板下均注入（无 KeyError）。"""
    theme.apply_theme(qapp, name)
    tok = theme.tokens(name)
    html = doctor.doctor_report_markup(_rows())
    for token_name in ("positive", "warning", "negative", "muted"):
        assert f"color:{tok[token_name]}" in html


# ---------------------------------------------------------------- 4. 对话框重渲时机
def test_dialog_rerender_timing(qapp):
    """#329 记录的重渲时机限制（AC 允许路径）：对话框是临时窗口，markup 构造期
    一次取色——打开期间切主题不实时跟随；关闭后重开即取新色板。
    实时跟随需 main_window._on_theme 广播（范围红线禁改，遗留问题）。"""
    rows = _rows()
    theme.apply_theme(qapp, "dark")
    dlg = doctor.make_doctor_dialog(rows, None)
    try:
        label = dlg.findChild(QLabel, "report-label")
        assert label is not None
        dark_html = label.text()
        dark = theme.tokens("dark")
        assert f"color:{dark['positive']}" in dark_html
        # 限制本体：打开期间切主题 → 已构造 markup 停留旧色板（非实时跟随）
        theme.apply_theme(qapp, "light")
        assert label.text() == dark_html
        # 重开路径：新对话框构造期重取色 → 新色板
        dlg2 = doctor.make_doctor_dialog(rows, None)
        try:
            label2 = dlg2.findChild(QLabel, "report-label")
            light = theme.tokens("light")
            assert f"color:{light['positive']}" in label2.text()
            assert f"color:{dark['positive']}" not in label2.text()
        finally:
            dlg2.close()
    finally:
        dlg.close()
        theme.apply_theme(qapp, "dark")  # 复原，防跨文件泄漏


# ---------------------------------------------------------------- 5. 零 hex 防回潮护栏
def test_doctor_src_zero_hex():
    """AC：doctor.py 零硬编码 hex（主题定义文件 theme.py 除外）。
    只查引号内 `#hex` 形态——注释里的 issue 编号（#160/#329 等）不是色值。"""
    src = DOCTOR_SRC.read_text(encoding="utf-8")
    quoted_hex = re.compile(r"""["']#[0-9a-fA-F]{3,8}\b""")
    offenders = quoted_hex.findall(src)
    assert not offenders, f"doctor.py 仍有硬编码 hex: {offenders}"
    # 旧 hex 字典必须已删除（防回潮，对齐 test_gui_semantic_tokens 的 MCP 护栏）
    assert "_STATUS_COLOR" not in src
    for hexv in _LEGACY_HEXES:
        assert hexv not in src
