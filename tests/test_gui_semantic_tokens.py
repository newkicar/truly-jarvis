# -*- coding: utf-8 -*-
"""#320 语义 token 落位单测：token 完整性契约（semantic_roles.json）+ 徽章拆色 +
工具行拆色 + MCP 状态色 token 化 + D4 ok 收敛护栏。

纪律：offscreen Qt；.scratch/ 自建目录（勿用 tmp_path/tempfile，WinError 5 中毒）。
"""
import json
import os
import re
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from src.gui import theme
from src.gui.events import UiBridge
from src.gui.main_window import MainWindow
from src.gui.pane import ChatPane, ToolLineWidget, _detail_html
from src.gui.runtime import GuiPresenter
from src.mcps import ProbeResult
from tests.gui_fakes import cleanup_home, new_home
from tests.test_gui_presenter import _fake_runtime

REPO_ROOT = Path(__file__).resolve().parents[1]
ROLES_JSON = REPO_ROOT / "docs" / "specs" / "semantic_roles.json"

ALL_THEMES = theme.THEMES


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app
    # 复位全局主题态（模块级；不泄漏进其他测试文件）
    theme.apply_theme(app, "dark", 1.0)


def _probe_home(tag: str, monkeypatch) -> Path:
    """自建 probe 目录（os.makedirs，禁 tmp_path）并把 theme.gui_home 指过去——
    持久化主题确定性（无 gui.json → 缺省 dark），不读真实 %APPDATA%。"""
    d = REPO_ROOT / ".scratch" / "semantic-tokens-tmp" / tag
    os.makedirs(d, exist_ok=True)
    for f in d.iterdir():  # 幂等：清上次运行残留（gui.json 等）
        f.unlink()
    monkeypatch.setattr(theme, "gui_home", lambda: d)
    return d


def _win(qapp, monkeypatch, tag: str):
    _probe_home(tag, monkeypatch)
    home = new_home()
    rt = _fake_runtime()
    bridge = UiBridge()
    p = GuiPresenter(rt, bridge)
    win = MainWindow(p, bridge)
    return win, p, rt, home


# ---------------------------------------------------------------- 1. token 完整性契约
def test_semantic_roles_json_covers_7_themes():
    data = json.loads(ROLES_JSON.read_text(encoding="utf-8"))
    assert set(data["gui_tokens_new"]) == {"agent", "user", "tool", "path"}
    for tok_name in data["gui_tokens_new"]:
        assert set(data["gui_token_values"][tok_name]) == set(ALL_THEMES)


@pytest.mark.parametrize("name", ALL_THEMES)
def test_new_tokens_match_spec_values_verbatim(name):
    """§5.2 28 值逐字契约：TOKENS 值必须与 semantic_roles.json gui_token_values 全等。

    #322 修订：3 处已登记偏离（TOKEN_DEVIATIONS，对比度红线实测要求 theme.py 调整；
    JSON 为 #321 契约快照保持原值）——见 test_semantic_validation.py 登记簿与
    docs/specs/2026-12-29-semantic-visual-validation.md。登记双向核验在该文件。
    """
    from tests.test_semantic_validation import TOKEN_DEVIATIONS

    data = json.loads(ROLES_JSON.read_text(encoding="utf-8"))
    t = theme.tokens(name)
    for tok_name, per_theme in data["gui_token_values"].items():
        expected = per_theme[name]
        deviation = TOKEN_DEVIATIONS.get((name, tok_name))
        if deviation is not None:
            assert expected == deviation[0], f"{name}.{tok_name} JSON 旧值与登记不符"
            assert t[tok_name] == deviation[1], f"{name}.{tok_name} 实现值与登记不符"
            continue
        assert t[tok_name] == expected, f"{name}.{tok_name}"


@pytest.mark.parametrize("name", ALL_THEMES)
def test_stylesheet_substitutes_new_tokens(name):
    """QSS 出口零残留占位（新 token 进表后模板替换契约不回归）。"""
    qss = theme.stylesheet(name)
    assert "$" not in qss
    # 工具行缺省色已从 $ok 迁到 $tool（D4：ok 不承载工具行身份）
    assert "QLabel#tool-line { color: " + theme.tokens(name)["tool"] in qss


# ---------------------------------------------------------------- 2. D4 护栏：ok 零消费点
def test_no_ok_token_consumers_in_gui_src():
    """D4：ok 收敛为遗留别名——src/gui 不得再有任何 tok["ok"] / $ok 规则消费点。"""
    pat = re.compile(r"\[\s*[\"']ok[\"']\s*\]")
    offenders = []
    for f in (REPO_ROOT / "src" / "gui").glob("*.py"):
        text = f.read_text(encoding="utf-8")
        # theme.py 的 TOKENS 定义是 "ok": 键值对形态，不匹配 ["ok"] 索引形态
        if pat.search(text):
            offenders.append(f.name)
    assert not offenders, f"ok token 仍有消费点: {offenders}"


# ---------------------------------------------------------------- 3. 工具行拆色（pane）
def test_tool_line_summary_color_split_dark(qapp):
    theme.apply_theme(qapp, "dark")
    tok = theme.current_tokens()
    w = ToolLineWidget("execute", "{'command': 'git status'}", False, "ok out")
    html = w._summary.text()
    assert tok["positive"] in html          # ✓ 符号 = positive（D4：不是 ok）
    assert tok["tool"] in html              # 工具名 = tool 身份
    assert tok["text"] in html              # args/输出正文 = text 族（不压 muted）
    assert tok["muted"] in html             # 「→」连接符 = muted chrome
    assert "✓" in html and "git status" in html


def test_tool_line_summary_error_mark_negative(qapp):
    theme.apply_theme(qapp, "dark")
    tok = theme.current_tokens()
    w = ToolLineWidget("execute", "{}", True, "boom")
    html = w._summary.text()
    assert tok["negative"] in html
    assert tok["positive"] not in html      # 失败行不出现成功色
    assert "✗" in html


def test_tool_line_summary_escapes_untrusted(qapp):
    """escape-first：args/输出里的 HTML 特殊字符必须转义后再包 markup。"""
    theme.apply_theme(qapp, "dark")
    w = ToolLineWidget("execute", "<b>&</b>", False, "<img src=x>")
    html = w._summary.text()
    assert "&lt;b&gt;&amp;&lt;/b&gt;" in html
    assert "<b>" not in html
    assert "<img" not in html


def test_detail_html_semantic_grading(qapp):
    """§5.3：err=negative / 正常正文=text / args|output 标签=muted / 截断注=muted。"""
    theme.apply_theme(qapp, "dark")
    tok = theme.current_tokens()
    ok_html = _detail_html("A" * 30, "B" * 30, False, 0)
    assert f"color:{tok['text']}" in ok_html            # 正文 text（不再压 muted）
    assert ok_html.count(f"color:{tok['muted']}") == 2  # args/output 标签（未截断无截断注）
    err_html = _detail_html("A", "B", True, 0)
    assert f"color:{tok['negative']}" in err_html
    # 截断注 = muted 族（超 _DETAIL_OUTPUT_CAP 才出现，直接构造长输出）
    long_html = _detail_html("a", "x" * 8001, False, 0)
    assert "截断" in long_html
    assert long_html.count(f"color:{tok['muted']}") == 3  # 两标签 + 截断注


def test_pane_rerender_covers_tool_line(qapp):
    """#320 补洞：rerender_markdown 原只扫直接 ReflowLabel，工具行停留旧色板。"""
    theme.apply_theme(qapp, "dark")
    pane = ChatPane("t1")
    pane.append_tool("execute", "{}", False, "out")
    w = next(
        pane._vbox.itemAt(i).widget()
        for i in range(pane._vbox.count() - 1)
        if isinstance(pane._vbox.itemAt(i).widget(), ToolLineWidget)
    )
    w.toggle()  # 详情展开一并覆盖
    theme.apply_theme(qapp, "light")
    pane.rerender_markdown()
    light = theme.tokens("light")
    assert light["tool"] in w._summary.text()
    assert theme.tokens("dark")["tool"] not in w._summary.text()
    assert light["text"] in w._detail.text()


# ---------------------------------------------------------------- 4. 徽章拆色（D6）
def test_mode_badge_agent_plan_split(qapp, monkeypatch):
    win, p, rt, home = _win(qapp, monkeypatch, "badge-split")
    theme.apply_theme(qapp, "dark")
    tok = theme.current_tokens()
    try:
        win._switch_to("s1")
        html = win.mode_badge.text()
        assert f"color: {tok['agent']}" in html          # [Act] = agent 身份族
        assert f"color: {tok['ok']}" not in html         # 不再共用 ok 绿
        win.plan_action.setChecked(True)
        html = win.mode_badge.text()
        assert f"color: {tok['warning']}" in html        # [Plan] = warning 族
        win.yolo_action.setChecked(True)
        assert f"color: {tok['negative']}" in win.mode_badge.text()  # [YOLO] = negative
        win.proxy_action.setChecked(True)
        assert f"color: {tok['warning']}" in win.mode_badge.text()   # [PROXY] = warning 族
    finally:
        cleanup_home(home)


def test_goal_badge_positive(qapp, monkeypatch):
    """D6：goal 徽章 = positive（原 ok 遗留）。goals_path 隔离到 .scratch 自建目录
    （跑前清空 goals.json——幂等：重复运行不残留上次 active 记录）。"""
    from src import goals

    target_dir = REPO_ROOT / ".scratch" / "semantic-tokens-tmp" / "goal-badge"
    target_dir.mkdir(parents=True, exist_ok=True)
    stale = target_dir / "goals.json"
    if stale.exists():
        stale.unlink()
    monkeypatch.setattr(goals, "goals_path", lambda: target_dir / "goals.json")
    win, p, rt, home = _win(qapp, monkeypatch, "goal-badge-win")
    theme.apply_theme(qapp, "dark")
    tok = theme.current_tokens()
    try:
        goals.goal_set(thread_id="s1", objective="验证 GOAL 徽章色", max_turns=3)
        win._switch_to("s1")
        win._refresh_mode_badges()
        html = win.mode_badge.text()
        assert "[GOAL]" in html
        assert f"color: {tok['positive']}" in html
        assert f"color: {tok['ok']}" not in html
    finally:
        cleanup_home(home)


def test_running_badge_state_warning(qapp):
    """§3 角色表 busy/running=warning 族（原 ok 与 QSS #badge-running $warning 相悖）。"""
    assert MainWindow._BADGE_STATES["running"] == ("工作中…", "warning")


# ---------------------------------------------------------------- 5. MCP 状态色 token 化
def test_mcp_row_state_uses_tokens(qapp):
    theme.apply_theme(qapp, "dark")
    tok = theme.current_tokens()
    row = MainWindow._mcp_row_state
    # ok → positive（原 #2ea043 hex）
    mark, color, *_ = row({}, ProbeResult("ok", ["t1", "t2"], ""), True)
    assert (mark, color) == ("●", tok["positive"])
    # error / timeout → negative（原 #d1242f hex）
    assert row({}, ProbeResult("error", [], "boom"), True)[1] == tok["negative"]
    assert row({}, ProbeResult("timeout", [], "慢"), True)[1] == tok["negative"]
    # disabled / 探测中 → muted（原 #8b949e hex）
    assert row({"enabled": False}, None, True)[1] == tok["muted"]
    assert row({}, None, True)[1] == tok["muted"]
    # 未加载进 agent → warning（原 #d29922 hex）
    assert row({}, None, False)[1] == tok["warning"]


def test_mcp_row_state_follows_theme(qapp):
    """色值调用时读取：切主题后同一状态映射到新色板（无模块级冻结）。"""
    row = MainWindow._mcp_row_state
    theme.apply_theme(qapp, "dark")
    dark_ok = row({}, ProbeResult("ok", [], ""), True)[1]
    theme.apply_theme(qapp, "light")
    light_ok = row({}, ProbeResult("ok", [], ""), True)[1]
    assert dark_ok == theme.tokens("dark")["positive"]
    assert light_ok == theme.tokens("light")["positive"]
    assert dark_ok != light_ok
    theme.apply_theme(qapp, "dark")  # 复原，防跨文件泄漏


# ---------------------------------------------------------------- 6. 回归护栏
def test_mcp_hex_constants_removed():
    """规范 §5.3 点名的硬编码 hex 字典必须已删除（防回潮）。"""
    src = (REPO_ROOT / "src" / "gui" / "main_window.py").read_text(encoding="utf-8")
    for name in ("_MCP_STATUS_COLORS", "_MCP_NOT_INJECTED_COLOR", "_MCP_PENDING_COLOR"):
        assert name not in src
    assert "#2ea043" not in src and "#d1242f" not in src and "#8b949e" not in src
