"""#141 GUI：「MCP 工具」菜单动态重填 + 逐 server 连通性探测（五态展示 · TTL 缓存 · 跨项目丢弃）。

内核 = src/mcps.py::probe_mcp_servers（纯函数、零 Qt 依赖）；本层只断言 GUI 菜单族：
aboutToShow 重填入口、五态行映射、「↻ 重新探测」唯一启用行、TTL 新鲜不重探、
缓存即时失效与跨项目结果丢弃、mcp_injected 接线。
探测全部 monkeypatch 为 fake 结果（零 I/O），只保留「后台线程 + 信号」链路。
"""
import os
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QMenu

from src.gui.events import UiBridge
from src.gui.main_window import _MCP_PROBE_TTL, MainWindow
from src.gui.runtime import GuiPresenter
from src.mcps import ProbeResult
from tests.gui_fakes import cleanup_home
from tests.test_gui_presenter import _fake_runtime, wait_until

# 四个 server 覆盖全状态（fake 结果）：git=ok / docs=disabled / slow=timeout / broken=error
MCPS = {
    "servers": {
        "git": {"type": "local", "command": ["uvx", "mcp-server-git"]},
        "docs": {"type": "remote", "url": "http://docs.local", "enabled": False},
        "slow": {"type": "remote", "url": "http://slow.local"},
        "broken": {"type": "remote", "url": "http://broken.local"},
    }
}


def fake_probe_results() -> dict:
    """假探测结果（五态：ok/disabled/timeout/error），零 I/O。"""
    return {
        "git": ProbeResult("ok", ["git_get_file", "git_list"], ""),
        "docs": ProbeResult("disabled", [], ""),
        "slow": ProbeResult("timeout", [], "探测超时（5s）"),
        "broken": ProbeResult("error", [], "连接被拒\n细节第二行"),
    }


def make_window(qapp, monkeypatch, mcp_cfg=MCPS, injected=True, counting=None):
    """构造 MainWindow + presenter，monkeypatch 探测内核为 fake 结果；返回 (win, rt)。

    counting：可选 {"n":0} dict，统计 fake 探测调用次数（重探断言用）。
    """
    rt = _fake_runtime()
    p = GuiPresenter(rt, UiBridge())
    rt.config.mcps = mcp_cfg
    rt.mcp_injected = injected

    def probe_fn(cfg, timeout=5.0, client_factory=None):
        if counting is not None:
            counting["n"] += 1
        return fake_probe_results()

    monkeypatch.setattr("src.mcps.probe_mcp_servers", probe_fn)
    win = MainWindow(p, p.bridge)
    menu = QMenu()
    win._build_mcp_menu(menu)  # 把 _mcp_menu 指到该菜单，便于测试 emit/断言
    return win, rt


# ---------------------------------------------------------------- 五态行
def test_empty_state_row(qapp, monkeypatch):
    """presenter=None（空态）→ 单一禁用行「尚未关联项目」。"""
    win, rt = make_window(qapp, monkeypatch)
    home = rt._home
    try:
        assert wait_until(lambda: win._mcp_probe_cache is not None, timeout=10.0)
        pres = win.presenter
        win.presenter = None
        m = QMenu()
        win._populate_mcp_menu(m)
        texts = [a.text() for a in m.actions() if a.text()]
        assert texts == ["（尚未关联项目，MCP 未加载）"]
        assert not m.actions()[0].isEnabled()
        win.presenter = pres
    finally:
        cleanup_home(home)


def test_about_to_show_refills_after_config_change(qapp, monkeypatch):
    """aboutToShow = 唯一重填入口：config 变更 + 失效后菜单即时重渲、旧结果作废。

    子菜单集合从 menu.actions()（action 维度）取：QMenu.clear() 对子 QMenu 是
    deleteLater，findChildren(QMenu) 会临时看到未回收的旧子菜单；action 维度无此问题。
    """
    win, rt = make_window(qapp, monkeypatch)
    home = rt._home
    try:
        menu = win._mcp_menu
        subs = [a.menu() for a in menu.actions() if a.menu()]
        assert len(subs) == 4  # 初始 populate 的 4 个 server 子菜单
        rt.config.mcps = {
            "servers": {
                "git": {"type": "local", "command": ["uvx", "mcp-server-git"]},
                "slow": {"type": "remote", "url": "http://slow.local"},
                "broken": {"type": "remote", "url": "http://broken.local"},
            }
        }
        win._invalidate_mcp_probe_cache()
        menu.aboutToShow.emit()
        titles = [a.menu().title() for a in menu.actions() if a.menu()]
        assert titles == ["○ git（探测中…）", "○ slow（探测中…）", "○ broken（探测中…）"]
        # 缓存失效且新探测未回 → 全 pending；docs 不再出现
        rt.config.mcps = {}
        win._invalidate_mcp_probe_cache()
        menu.aboutToShow.emit()
        texts = [a.text() for a in menu.actions() if a.text()]
        assert any("未配置" in t for t in texts)
        # 无 server 时子菜单清零（action 维度；deleteLater 不影响 action）
        assert [a.menu() for a in menu.actions() if a.menu()] == []
    finally:
        cleanup_home(home)


def test_not_injected_overlay_config_disabled(qapp, monkeypatch):
    """#160：mcp_enabled=false（配置关闭态）→ 顶层「配置关闭（mcp_enabled=false）」提示行
    + 逐 server「未加载进 agent」；提示行禁用。"""
    win, rt = make_window(qapp, monkeypatch, injected=False)
    home = rt._home
    try:
        rt.config.mcp_enabled = False
        m = QMenu()
        win._populate_mcp_menu(m)
        top = [a for a in m.actions() if a.text() and a.menu() is None]
        hint = [a for a in top if "配置关闭（mcp_enabled=false）" in a.text()]
        assert hint and not hint[0].isEnabled()
        subs = m.findChildren(QMenu)
        assert len(subs) == 4
        for s in subs:
            assert "（已停用）" in s.title() or "未加载进 agent" in s.title()
    finally:
        cleanup_home(home)


def test_not_injected_generic_hint_when_mcp_enabled_not_false(qapp, monkeypatch):
    """#160：未注入但 mcp_enabled 非 false（其他原因）→ 通用「MCP 未启用」提示行。"""
    win, rt = make_window(qapp, monkeypatch, injected=False)
    home = rt._home
    try:
        m = QMenu()
        win._populate_mcp_menu(m)
        top = [a for a in m.actions() if a.text() and a.menu() is None]
        hint = [a for a in top if "MCP 未启用" in a.text()]
        assert hint and not hint[0].isEnabled()
    finally:
        cleanup_home(home)


def test_injected_no_disabled_hint(qapp, monkeypatch):
    """#160：已注入（flag/配置开启）→ 无「配置关闭 / MCP 未启用」提示行。"""
    win, rt = make_window(qapp, monkeypatch, injected=True)
    home = rt._home
    try:
        m = QMenu()
        win._populate_mcp_menu(m)
        texts = [a.text() for a in m.actions() if a.text() and a.menu() is None]
        assert not any(("配置关闭" in t) or ("MCP 未启用" in t) for t in texts)
    finally:
        cleanup_home(home)


def test_five_state_rows_and_only_refresh_enabled(qapp, monkeypatch):
    """五态映射 + 状态点图标 + error tooltip；唯一启用行 = 「↻ 重新探测」。"""
    win, rt = make_window(qapp, monkeypatch)
    home = rt._home
    try:
        assert wait_until(lambda: win._mcp_probe_cache is not None, timeout=10.0)
        win._mcp_probe_ts = time.monotonic()  # 新鲜缓存 → populate 不触发新探测
        m = QMenu()
        win._populate_mcp_menu(m)
        subs = m.findChildren(QMenu)
        assert [s.title() for s in subs] == [
            "● git（可用 · 2 工具）",
            "⊘ docs（已停用）",
            "✗ slow（超时 5s）",
            "✗ broken（不可用：连接被拒）",
        ]
        git_rows = [a.text() for a in subs[0].actions() if a.text()]
        assert git_rows == ["✓ git_get_file", "✓ git_list"]
        assert all(not a.isEnabled() for a in subs[0].actions() if a.text())
        assert "细节第二行" in subs[3].toolTip()
        assert not subs[0].icon().isNull()
        enabled = [
            a.text() for a in m.actions() if a.text() and a.isEnabled() and a.menu() is None
        ]
        assert enabled == ["↻ 重新探测"]
    finally:
        cleanup_home(home)


# ---------------------------------------------------------------- 探测控制
def test_refresh_trigger_forces_probe(qapp, monkeypatch):
    """「↻ 重新探测」触发与 force=True 均绕过 TTL 起新探测。"""
    counting = {"n": 0}
    win, rt = make_window(qapp, monkeypatch, counting=counting)
    home = rt._home
    try:
        assert wait_until(lambda: win._mcp_probe_cache is not None, timeout=10.0)
        base = counting["n"]
        win._start_mcp_probe(force=True)
        assert wait_until(lambda: counting["n"] == base + 1, timeout=10.0)
        assert wait_until(lambda: not win._mcp_probe_inflight_roots, timeout=10.0)
        refresh = next(a for a in win._mcp_menu.actions() if a.text() == "↻ 重新探测")
        refresh.trigger()
        assert wait_until(lambda: counting["n"] == base + 2, timeout=10.0)
    finally:
        cleanup_home(home)


def test_fresh_cache_no_reprobe(qapp, monkeypatch):
    """新鲜缓存（<TTL）force=False 不起探测；越过 TTL 才起新探测。"""
    counting = {"n": 0}
    win, rt = make_window(qapp, monkeypatch, counting=counting)
    home = rt._home
    try:
        assert wait_until(lambda: win._mcp_probe_cache is not None, timeout=10.0)
        base = counting["n"]
        win._mcp_probe_ts = time.monotonic()
        win._start_mcp_probe(force=False)
        time.sleep(0.05)
        assert counting["n"] == base  # TTL 内不重探
        win._mcp_probe_ts -= _MCP_PROBE_TTL + 1.0
        win._start_mcp_probe(force=False)
        assert wait_until(lambda: counting["n"] == base + 1, timeout=10.0)
    finally:
        cleanup_home(home)


def test_invalidate_cache_and_cross_project_drop(qapp, monkeypatch):
    """invalidate 清缓存与 ts；错 root（跨项目）结果静默丢弃、不写缓存。"""
    win, rt = make_window(qapp, monkeypatch)
    home = rt._home
    try:
        assert wait_until(lambda: win._mcp_probe_cache is not None, timeout=10.0)
        win._invalidate_mcp_probe_cache()
        assert win._mcp_probe_cache is None and win._mcp_probe_ts == 0.0
        win._on_mcp_probe_done(fake_probe_results(), Path("C:/not-current-root"))
        assert win._mcp_probe_cache is None
        assert not win._mcp_probe_inflight_roots
        win._on_mcp_probe_done(fake_probe_results(), win._mcp_current_root())
        assert "git" in win._mcp_probe_cache
    finally:
        cleanup_home(home)


# ---------------------------------------------------------------- 接线断言
def test_runtime_mcp_injected_wiring():
    """GuiRuntime.mcp_injected 默认 False；build_runtime 传 mcp_injected=enable_mcp。"""
    from src.gui import runtime as rt_mod

    assert rt_mod.GuiRuntime.__dataclass_fields__["mcp_injected"].default is False
    src = Path(rt_mod.__file__).read_text(encoding="utf-8")
    assert "mcp_injected=enable_mcp" in src
