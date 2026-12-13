"""#142 GUI「插件」菜单：三层发现列表 + 启用态切换写回 jarvis.json（offscreen，自建目录纪律）。

Seam: src.gui.main_window MainWindow「插件」菜单（_build_plugin_menu/_populate_plugin_menu/
_on_plugin_toggle/_on_plugin_rescan/_refresh_plugin_config + 切项目钩子）+
src.plugins.discovered_plugin_rows（数据层单测在 test_plugin_menu_rows）。
纪律：禁用 tmp_path / tempfile.mkdtemp（WinError 5 中毒史）；目录统一建在
<repo>/.scratch/gui-test-tmp/（gui_fakes.TEST_ROOT，gitignore 覆盖）；
JARVIS_HOME / AGENTS_HOME 经环境变量沙箱化，不触碰真实 home。
"""
import json
import os
import shutil
import uuid
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from src.gui.events import UiBridge
from src.gui.main_window import MainWindow
from src.gui.runtime import GuiPresenter
from tests.gui_fakes import TEST_ROOT
from tests.test_gui_presenter import _fake_runtime

_MANIFEST = Path(".jarvis-plugin") / "plugin.json"


def _menu(win, title):
    for act in win.menuBar().actions():
        m = act.menu()
        if m and m.title() == title:
            return m
    return None


def _menu_actions(m):
    return [a for a in m.actions() if not a.isSeparator()]


def _make_plugin(parent, name, *, mcps=0, agents=0, skills=0, raw=None):
    """parent/name 建插件目录 + 有效 manifest（raw 指定原文 = 坏 manifest 用例）。"""
    d = parent / name
    d.mkdir(parents=True, exist_ok=True)
    if raw is None:
        payload = {"name": name}
        if mcps:
            payload["mcps"] = {"servers": {f"s{i}": {"type": "local", "command": ["echo"]} for i in range(mcps)}}
        if agents:
            payload["agents"] = {f"a{i}": {"description": "d"} for i in range(agents)}
        if skills:
            for i in range(skills):
                (d / "skills" / f"k{i}").mkdir(parents=True)
            payload["skills"] = [f"skills/k{i}" for i in range(skills)]
        raw = json.dumps(payload)
    (d / _MANIFEST.parent).mkdir(parents=True, exist_ok=True)
    (d / _MANIFEST).write_text(raw, encoding="utf-8")
    return d


def _plug_base():
    """独立沙箱 home：AGENTS_HOME(shared 层 plugins/) + JARVIS_HOME(user 层 plugins/)。"""
    base = TEST_ROOT / f"plugmenu-{uuid.uuid4().hex[:10]}"
    (base / "agents" / "plugins").mkdir(parents=True)
    (base / "jarvis" / "plugins").mkdir(parents=True)
    return base


def _win(qapp, monkeypatch, base, rt=None):
    monkeypatch.setenv("AGENTS_HOME", str(base / "agents"))
    monkeypatch.setenv("JARVIS_HOME", str(base / "jarvis"))
    rt = rt or _fake_runtime()
    p = GuiPresenter(rt, UiBridge())
    monkeypatch.setattr(p, "session_ids", lambda: [])
    win = MainWindow(p, p.bridge)
    win.show()
    qapp.processEvents()
    return rt, p, win


def _cleanup(*dirs):
    for d in dirs:
        shutil.rmtree(d, ignore_errors=True)


def test_plugin_menu_present_empty_state(qapp, monkeypatch):
    """AC1：「插件」菜单 GUI 可见；无插件 = 禁用提示行 + 常驻「重新扫描」。"""
    base = _plug_base()
    rt, p, win = _win(qapp, monkeypatch, base)
    try:
        m = _menu(win, "插件")
        assert m is not None
        texts = [a.text() for a in _menu_actions(m)]
        assert "尚未发现插件" in texts
        assert any("重新扫描" in t for t in texts)
        hint = next(a for a in m.actions() if a.text() == "尚未发现插件")
        assert not hint.isEnabled()
    finally:
        _cleanup(rt._home, base)


def test_three_layers_listed_with_payloads(qapp, monkeypatch):
    """AC2：shared / user / project 三层全列出，层名中文化 + 启用态 + 载荷计数。"""
    base = _plug_base()
    _make_plugin(base / "agents" / "plugins", "alpha", mcps=1, skills=1)
    _make_plugin(base / "jarvis" / "plugins", "beta", agents=1)
    rt, p, win = _win(qapp, monkeypatch, base)
    try:
        _make_plugin(Path(rt.config.project_root) / ".jarvis" / "plugins", "gamma", mcps=1, agents=1, skills=1)
        m = _menu(win, "插件")
        m.aboutToShow.emit()  # #141 回归：无参信号触发重填不崩
        texts = [a.text() for a in _menu_actions(m)]
        assert any(t.startswith("alpha（共享层") for t in texts)
        assert any(t.startswith("beta（用户全局层") for t in texts)
        assert any(t.startswith("gamma（项目层") for t in texts)
        gamma = next(a for a in _menu_actions(m) if a.text().startswith("gamma"))
        assert "启用" in gamma.text()
        assert "mcp 1 / 子代理 1 / 技能 1" in gamma.text()
        assert gamma.isCheckable() and gamma.isChecked()
        # AC5 生效语义提示：mcp/子代理=重启、skills=热加载
        assert "重启生效" in gamma.toolTip()
        assert "热加载即时生效" in gamma.toolTip()
    finally:
        _cleanup(rt._home, base)


def test_about_to_show_refills_after_new_plugin(qapp, monkeypatch):
    """AC1 重填语义：开窗后新落盘的插件目录，菜单重新展开即出现（非启动快照）。"""
    base = _plug_base()
    rt, p, win = _win(qapp, monkeypatch, base)
    try:
        m = _menu(win, "插件")
        assert "尚未发现插件" in [a.text() for a in _menu_actions(m)]
        _make_plugin(base / "jarvis" / "plugins", "delta")
        m.aboutToShow.emit()
        assert any("delta" in a.text() for a in _menu_actions(m))
    finally:
        _cleanup(rt._home, base)


def test_toggle_writes_back_and_refreshes(qapp, monkeypatch):
    """AC4：点击切换 = 写回 jarvis.json plugins.<n>.enabled（#135 语义：未知键保留）
    + 内存 Config 刷新 + 行勾选态翻转 + 状态栏提示。"""
    base = _plug_base()
    rt = _fake_runtime()
    home = Path(str(rt.config.project_root))
    _make_plugin(home / ".jarvis" / "plugins", "beta", agents=1)
    jarvis = home / "jarvis.json"
    jarvis.write_text(
        json.dumps({"permissions": {"execute": {"*": "ask"}}, "model_id": "keep-me"}),
        encoding="utf-8",
    )
    _, p, win = _win(qapp, monkeypatch, base, rt)
    try:
        m = _menu(win, "插件")
        beta = next(a for a in _menu_actions(m) if a.text().startswith("beta"))
        assert beta.isChecked()
        beta.trigger()  # 模拟用户点击 -> 停用
        data = json.loads(jarvis.read_text(encoding="utf-8"))
        assert data["plugins"]["beta"]["enabled"] is False
        assert data["permissions"] == {"execute": {"*": "ask"}}  # 顶层未知键保留
        assert data["model_id"] == "keep-me"
        m.aboutToShow.emit()  # 重填后行状态随 config 翻转
        beta2 = next(a for a in _menu_actions(m) if a.text().startswith("beta"))
        assert not beta2.isChecked()
        assert "已停用" in win.status_label.text()
        assert "beta" in win.status_label.text()
        beta2.trigger()  # 再点 -> 重新启用
        data2 = json.loads(jarvis.read_text(encoding="utf-8"))
        assert data2["plugins"]["beta"]["enabled"] is True
        assert "已启用" in win.status_label.text()
    finally:
        _cleanup(rt._home, base)


def test_bad_manifest_failsoft_listing(qapp, monkeypatch):
    """AC3：坏 manifest 目录 -> 禁用行（不崩），同层正常插件不受牵连。"""
    base = _plug_base()
    rt = _fake_runtime()
    home = Path(str(rt.config.project_root))
    _make_plugin(home / ".jarvis" / "plugins", "broken", raw="{不是合法 JSON")
    _make_plugin(home / ".jarvis" / "plugins", "good")
    _, p, win = _win(qapp, monkeypatch, base, rt)
    try:
        m = _menu(win, "插件")
        bad = next(a for a in _menu_actions(m) if "broken" in a.text())  # bad-row label prefixed with warn sign
        assert not bad.isEnabled()
        assert not bad.isCheckable()
        assert bad.toolTip()  # warning 携带 manifest 异常原因
        good = next(a for a in _menu_actions(m) if a.text().startswith("good"))
        assert good.isCheckable() and good.isChecked()
    finally:
        _cleanup(rt._home, base)


def test_rescan_picks_up_external_config_edit(qapp, monkeypatch):
    """AC1/AC4 组合：外部（手动）编辑 jarvis.json 后「重新扫描」刷新启用态 + 计数提示。"""
    base = _plug_base()
    rt = _fake_runtime()
    home = Path(str(rt.config.project_root))
    _make_plugin(base / "jarvis" / "plugins", "ext")
    jarvis = home / "jarvis.json"
    jarvis.write_text(json.dumps({"plugins": {"ext": {"enabled": False}}}), encoding="utf-8")
    rt.config.plugins = {"ext": {"enabled": False}}  # 模拟内存 Config 已载禁用态
    _, p, win = _win(qapp, monkeypatch, base, rt)
    try:
        m = _menu(win, "插件")
        ext = next(a for a in _menu_actions(m) if a.text().startswith("ext"))
        assert not ext.isChecked()  # 项目 jarvis.json 禁用态（config > manifest）
        jarvis.write_text(json.dumps({}), encoding="utf-8")  # 模拟外部编辑
        rescan = next(a for a in _menu_actions(m) if a.text().endswith("重新扫描"))
        rescan.trigger()
        ext2 = next(a for a in _menu_actions(m) if a.text().startswith("ext"))
        assert ext2.isChecked()  # 刷新后回到 manifest 默认启用
        assert "插件已重新扫描" in win.status_label.text()
    finally:
        _cleanup(rt._home, base)


class _MultiPresenterWS:
    """双项目 fake workspace：switch_project 按 root 返回对应 presenter（#142 切项目钩子用例）。"""

    def __init__(self, presenters, active_root):
        self._presenters = {Path(str(r)): p for r, p in presenters}
        self._active = Path(str(active_root))

    def projects(self):
        # real controller: projects() = list[tuple[Path, str, bool]] (3-tuples)
        return [(r, Path(str(r)).name, False) for r in self._presenters]

    def sessions_for(self, root):
        return []

    def active_root(self):
        return self._active

    def recent(self):
        # real controller: recent() = [(r, n) for (r, n, _p) in projects()]
        return [(r, n) for (r, n, _pinned) in self.projects()]
    def switch_project(self, root, proceed_if_running=None):
        root = Path(str(root))
        self._active = root
        return self._presenters[root]

    def switch_failure_reason(self):
        return None

    def pick_start(self, root):
        return None

    def set_last_active(self, root, tid):
        pass

    def has_running(self):
        return False

    def running_sessions(self, root):
        return []

    def project_name(self, root):
        return Path(str(root)).name


def test_switch_project_refreshes_plugin_menu(qapp, monkeypatch):
    """AC1 切项目：_do_switch_project 钩子重读目标项目 jarvis.json plugins 段 + 重填菜单。"""
    base = _plug_base()
    _make_plugin(base / "jarvis" / "plugins", "alpha", agents=1)
    rt_a, rt_b = _fake_runtime(), _fake_runtime()
    home_a, home_b = Path(str(rt_a.config.project_root)), Path(str(rt_b.config.project_root))
    (home_a / "jarvis.json").write_text(
        json.dumps({"plugins": {"alpha": {"enabled": False}}}), encoding="utf-8"
    )
    rt_a.config.plugins = {"alpha": {"enabled": False}}
    rt_b.config.plugins = {}
    p_a, p_b = GuiPresenter(rt_a, UiBridge()), GuiPresenter(rt_b, UiBridge())
    monkeypatch.setattr(p_a, "session_ids", lambda: [])
    monkeypatch.setattr(p_b, "session_ids", lambda: [])
    ws = _MultiPresenterWS([(home_a, p_a), (home_b, p_b)], active_root=home_a)
    monkeypatch.setenv("AGENTS_HOME", str(base / "agents"))
    monkeypatch.setenv("JARVIS_HOME", str(base / "jarvis"))
    win = MainWindow(p_a, p_a.bridge, workspace=ws)
    win.show()
    qapp.processEvents()
    try:
        m = _menu(win, "插件")
        alpha_a = next(a for a in _menu_actions(m) if a.text().startswith("alpha"))
        assert not alpha_a.isChecked()  # A 项目 jarvis.json 禁用
        # 桩掉切换的重尾（pane 拆卸 / 树重建 / 焦点切换），#142 钩子本体保留真跑
        monkeypatch.setattr(win, "_teardown_panes", lambda: None)
        monkeypatch.setattr(win, "_update_title", lambda: None)
        monkeypatch.setattr(win, "_switch_to", lambda tid: None)
        monkeypatch.setattr(win, "refresh_tree", lambda: None)
        win._do_switch_project(home_b)
        qapp.processEvents()
        assert win.presenter is p_b
        alpha_b = next(a for a in _menu_actions(_menu(win, "插件")) if a.text().startswith("alpha"))
        assert alpha_b.isChecked()  # B 无 plugins 段 -> manifest 默认启用
        assert "plugins" not in json.loads((home_b / "jarvis.json").read_text(encoding="utf-8"))
    finally:
        _cleanup(rt_a._home, rt_b._home, base)

def _real_rt_cfg(home, plugins):
    """#165 回归：真实 frozen Config（SimpleNamespace 桩捕获不了 FrozenInstanceError，须用真类型）。"""
    from src.config import Config

    return Config(
        project_root=home,
        base_url="https://fake.example/v1",
        api_key="sk-fake",
        model_id="fake-model",
        tavily_key="tvly-fake",
        vault_path=None,
        memory_dir=home / ".jarvis" / "memory",
        checkpoint_db=home / ".jarvis" / "checkpoints" / "checkpoints.sqlite",
        schedules_dir=home / "schedules",
        skills=(),
        mcps={},
        permissions={"execute": {"*": "ask"}},
        hooks={},
        agents={},
        rag_ollama_base_url="http://localhost:11434",
        rag_embed_model="bge-small-zh-v1.5",
        execution_max_steps=200,
        tui={},
        plugins=plugins,
    )


def test_switch_project_real_frozen_config_no_crash(qapp, monkeypatch):
    """#165：真实 frozen Config 切项目不炸（切换路径不再内存写回；runtime 工厂产物直接可用）。"""
    base = _plug_base()
    _make_plugin(base / "jarvis" / "plugins", "alpha", agents=1)
    rt_a, rt_b = _fake_runtime(), _fake_runtime()
    home_a, home_b = Path(str(rt_a.config.project_root)), Path(str(rt_b.config.project_root))
    (home_a / "jarvis.json").write_text(
        json.dumps({"plugins": {"alpha": {"enabled": False}}}), encoding="utf-8"
    )
    rt_a.config = _real_rt_cfg(home_a, {"alpha": {"enabled": False}})
    rt_b.config = _real_rt_cfg(home_b, {})
    p_a, p_b = GuiPresenter(rt_a, UiBridge()), GuiPresenter(rt_b, UiBridge())
    monkeypatch.setattr(p_a, "session_ids", lambda: [])
    monkeypatch.setattr(p_b, "session_ids", lambda: [])
    ws = _MultiPresenterWS([(home_a, p_a), (home_b, p_b)], active_root=home_a)
    monkeypatch.setenv("AGENTS_HOME", str(base / "agents"))
    monkeypatch.setenv("JARVIS_HOME", str(base / "jarvis"))
    win = MainWindow(p_a, p_a.bridge, workspace=ws)
    win.show()
    qapp.processEvents()
    try:
        m = _menu(win, "插件")
        alpha_a = next(a for a in _menu_actions(m) if a.text().startswith("alpha"))
        assert not alpha_a.isChecked()  # A 项目 jarvis.json 禁用
        # 桩掉切换的重尾（pane 拆卸 / 树重建 / 焦点切换），#142 钩子本体保留真跑
        monkeypatch.setattr(win, "_teardown_panes", lambda: None)
        monkeypatch.setattr(win, "_update_title", lambda: None)
        monkeypatch.setattr(win, "_switch_to", lambda tid: None)
        monkeypatch.setattr(win, "refresh_tree", lambda: None)
        win._do_switch_project(home_b)  # 修复前 #165：此处 _refresh_plugin_config 写 frozen Config 抛 FrozenInstanceError
        qapp.processEvents()
        assert win.presenter is p_b
        alpha_b = next(a for a in _menu_actions(_menu(win, "插件")) if a.text().startswith("alpha"))
        assert alpha_b.isChecked()  # B 无 plugins 段 -> manifest 默认启用
        assert "plugins" not in json.loads((home_b / "jarvis.json").read_text(encoding="utf-8"))
    finally:
        _cleanup(rt_a._home, rt_b._home, base)


def test_toggle_real_frozen_config_swaps_object(qapp, monkeypatch):
    """#165：真实 frozen Config 下切换启用态 = 写盘 + 换对象（不 mutate 旧对象、不炸、菜单跟随翻转）。"""
    base = _plug_base()
    rt = _fake_runtime()
    home = Path(str(rt.config.project_root))
    _make_plugin(home / ".jarvis" / "plugins", "beta", agents=1)
    jarvis = home / "jarvis.json"
    jarvis.write_text(json.dumps({"plugins": {}}), encoding="utf-8")
    rt.config = _real_rt_cfg(home, {})
    _, p, win = _win(qapp, monkeypatch, base, rt)
    try:
        m = _menu(win, "插件")
        beta = next(a for a in _menu_actions(m) if a.text().startswith("beta"))
        assert beta.isChecked()
        old_cfg = rt.config
        beta.trigger()  # 模拟用户点击 -> 停用 -> save_plugin_enabled 写盘 -> 内存刷新
        assert rt.config is not old_cfg  # #165：换对象，非原地 mutate
        assert old_cfg.plugins == {}  # 旧对象未污染
        assert rt.config.plugins == {"beta": {"enabled": False}}
        m.aboutToShow.emit()
        beta2 = next(a for a in _menu_actions(m) if a.text().startswith("beta"))
        assert not beta2.isChecked()
        assert "已停用" in win.status_label.text()
        assert "beta" in win.status_label.text()
    finally:
        _cleanup(rt._home, base)


def test_rescan_real_frozen_config_refreshes(qapp, monkeypatch):
    """#165：真实 frozen Config + 外部编辑 jarvis.json +「重新扫描」-> 换对象刷新 + 计数提示。"""
    base = _plug_base()
    rt = _fake_runtime()
    home = Path(str(rt.config.project_root))
    _make_plugin(base / "jarvis" / "plugins", "ext")
    jarvis = home / "jarvis.json"
    jarvis.write_text(json.dumps({"plugins": {"ext": {"enabled": False}}}), encoding="utf-8")
    rt.config = _real_rt_cfg(home, {"ext": {"enabled": False}})
    _, p, win = _win(qapp, monkeypatch, base, rt)
    try:
        m = _menu(win, "插件")
        ext = next(a for a in _menu_actions(m) if a.text().startswith("ext"))
        assert not ext.isChecked()  # 项目 jarvis.json 禁用态（config > manifest）
        old_cfg = rt.config
        jarvis.write_text(json.dumps({}), encoding="utf-8")  # 模拟外部编辑：去掉禁用
        rescan = next(a for a in _menu_actions(m) if a.text().endswith("重新扫描"))
        rescan.trigger()
        assert rt.config is not old_cfg  # #165：换对象
        assert old_cfg.plugins == {"ext": {"enabled": False}}  # 旧对象未污染
        assert rt.config.plugins == {}
        ext2 = next(a for a in _menu_actions(m) if a.text().startswith("ext"))
        assert ext2.isChecked()  # 刷新后回到 manifest 默认启用
        assert "插件已重新扫描" in win.status_label.text()
    finally:
        _cleanup(rt._home, base)
