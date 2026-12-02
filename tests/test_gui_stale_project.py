"""陈旧项目启动落空态回归（gui_main 的 jarvis.json 被删/目录已移场景）。

契约（ADR-0015）：
- 启动路径：先 prune_missing() 剪掉「目录已不存在」的条目（绝不重建被删文件夹），
  再 pick_launch() 跳过 stale 条目（目录在但 jarvis.json 缺，不删不重建）；
- 手动切项目（controller.switch_project）：目录缺 → 剪枝 + 不重建 + 停留（None）；
  目录在但 jarvis.json 缺 → 用户发起 → 重建骨架后再切（菜单语义）；
- MainWindow(presenter=None) 空态：构造/刷新/提交/新会话按钮均不崩，输入区禁用；
- switch_project 返回 None（剪枝/拒绝切换）→ _do_switch_project 刷新项目树（陈旧条目消失）。
- 切项目失败不再静默（#77/ADR-0020）：controller switch_failure_reason() 非 None → 状态栏常驻层写出失败原因（None = 不写提示）。

纪律：offscreen；不用 tmp_path（pytest-of-uida0712 基目录 WinError 5 中毒），
目录自建在 .scratch/gui-test-tmp/<uuid>/ 并 finally rmtree。
陈旧判例须 >=5 层深链：仓库根有 jarvis.json，浅测试目录向上 4 级会误判有效。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import shutil
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.gui.events import UiBridge
from src.gui.main_window import MainWindow
from src.gui.project_registry import ProjectRegistry
from src.gui.runtime import GuiPresenter
from src.gui.workspace import jarvis_project_root_of
from src.gui.workspace_controller import WorkspaceController
from tests.gui_fakes import TEST_ROOT


def _stale_dir(base: Path, name: str) -> Path:
    """>=5 层深链目录（base/a/b/c/d/name）：自身与上 4 级内均无 jarvis.json。"""
    d = base / "a" / "b" / "c" / "d" / name
    d.mkdir(parents=True)
    return d


@pytest.fixture()
def base():
    b = TEST_ROOT / f"stale-{uuid.uuid4().hex[:8]}"
    b.mkdir(parents=True)
    try:
        yield b
    finally:
        shutil.rmtree(b, ignore_errors=True)


# ---- 1. jarvis_project_root_of：有效性判定（仅目录本身，不再向上查找）


def test_root_of_missing_dir_is_none():
    assert jarvis_project_root_of(TEST_ROOT / "no-such-dir-xyz") is None


def test_root_of_dir_with_jarvis_json(base: Path):
    p = base / "proj"
    p.mkdir()
    (p / "jarvis.json").write_text("{}", encoding="utf-8")
    assert jarvis_project_root_of(p) == p


def test_root_of_no_longer_finds_ancestor_jarvis_json(base: Path):
    # jarvis.json 在 3 级祖先 → 不再回落祖先（判定只看目录本身；子文件夹不是有效项目）
    (base / "jarvis.json").write_text("{}", encoding="utf-8")
    z = base / "x" / "y" / "z"
    z.mkdir(parents=True)
    assert jarvis_project_root_of(z) is None


def test_root_of_stale_deep_chain_is_none(base: Path):
    stale = _stale_dir(base, "stale")
    assert jarvis_project_root_of(stale) is None


# ---- 2. pick_launch：陈旧条目跳过（不删条目、不重建文件），全无效 → None


def test_pick_launch_skips_stale_returns_healthy(base: Path):
    stale = _stale_dir(base, "stale")
    healthy = base / "healthy"
    healthy.mkdir()
    (healthy / "jarvis.json").write_text("{}", encoding="utf-8")
    reg = ProjectRegistry(base / "projects.json")
    reg.add(healthy, now=1.0)
    reg.add(stale, now=5.0)  # 更「最近」→ ordered() 排前，须被跳过
    entry = reg.pick_launch()
    assert entry is not None
    assert Path(str(entry["path"])).resolve() == healthy.resolve()
    # 不自动重建文件
    assert not (stale / "jarvis.json").exists()
    # 不删除陈旧条目
    paths = [Path(str(e["path"])) for e in reg.entries()]
    assert stale.resolve() in paths


def test_pick_launch_all_invalid_returns_none(base: Path):
    stale = _stale_dir(base, "s1")
    missing = base / "gone"  # 目录已移（不存在）
    reg = ProjectRegistry(base / "projects.json")
    reg.add(missing, now=9.0)
    reg.add(stale, now=1.0)
    assert reg.pick_launch() is None
    # 两条目都保留（跳过语义，非清理语义）
    paths = [Path(str(e["path"])) for e in reg.entries()]
    assert stale.resolve() in paths and missing.resolve() in paths


# ---- 3. MainWindow(None, ...) 空态：不崩 + 输入区禁用 + 操作有提示


class _EmptyFakeWS:
    """空工作区 fake（presenter=None 场景）：接口面与 _FakeMultiWS 对齐。"""

    def __init__(self, bridge, switch_failure=None):
        self.presenter = None
        self.bridge = bridge
        self._switch_failure = switch_failure

    def projects(self):
        return []

    def sessions_for(self, root):
        return []

    def active_root(self):
        return None

    def recent(self):
        return []

    def switch_project(self, root, proceed_if_running=None):
        return None

    def switch_failure_reason(self):
        """#77/ADR-0020 接口平价：fake 可配置失败原因（None = 不提示）。"""
        return self._switch_failure

    def pick_start(self, root):
        return None

    def set_last_active(self, root, tid):
        pass

    def has_running(self):
        return False

    def new_dir(self, name, parent):
        return Path(parent) / name

    def open_dir(self, chosen):
        return Path(str(chosen))

    def project_name(self, root):
        return Path(str(root)).name

    def rename_project(self, root, name):
        pass

    def project_pinned(self, root):
        return False

    def set_project_pinned(self, root, on):
        pass

    def remove_project(self, root):
        pass


def test_mainwindow_empty_state_no_crash(qapp):
    bridge = UiBridge()
    ws = _EmptyFakeWS(bridge)
    win = MainWindow(None, bridge, workspace=ws)
    win.show()
    qapp.processEvents()
    assert win.presenter is None
    assert win.input_bar.edit.isEnabled() is False
    assert win.input_bar.btn_send.isEnabled() is False
    # 空态操作不崩
    win.refresh_tree()
    win._submit()
    assert "还没有关联项目" in win.status_label.text()
    win._on_new_session_clicked()
    assert "还没有关联项目" in win.status_label.text()
    win.close()


# ---- 4. 真 controller：手动切陈旧根 → 重建骨架后再切（菜单语义）


def test_switch_project_stale_root_rebuilds_and_switches(qapp):
    d = TEST_ROOT / f"stalectrl-{uuid.uuid4().hex[:8]}"
    stale = d / "a" / "b" / "c" / "dd" / "ee"
    stale.mkdir(parents=True)
    try:

        class FR:
            def __init__(self, root):
                self.config = SimpleNamespace(
                    project_root=root, mcps={}, model_label="fake", vault_path=None
                )
                self.agent = None
                self.permission_state = {}
                self.mcp_tool_count = 0
                self.closed = False

            def close(self):
                self.closed = True

        reg = ProjectRegistry(d / "projects.json")
        bridge = UiBridge()
        ctrl = WorkspaceController(reg, lambda r: FR(r), bridge)
        pres = ctrl.switch_project(stale)
        assert isinstance(pres, GuiPresenter)
        # 骨架已重建（jarvis.json + schedules/）
        assert (stale / "jarvis.json").is_file()
        assert (stale / "schedules").is_dir()
        assert ctrl._manager.active_root == stale.resolve()
        ctrl.shutdown()
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---- 5. 启动路径：prune_missing 剪「目录已不存在」→ pick_launch 落 healthy（ADR-0015）


def test_startup_prune_then_pick_launch(base: Path):
    gone = base / "gone"  # 目录不存在（关闭期间被用户删除）
    stale = _stale_dir(base, "stale")
    healthy = base / "healthy"
    healthy.mkdir()
    (healthy / "jarvis.json").write_text("{}", encoding="utf-8")
    reg = ProjectRegistry(base / "projects.json")
    reg.add(gone, now=9.0)  # 最「最近」→ ordered() 排前，须被剪
    reg.add(stale, now=5.0)
    reg.add(healthy, now=1.0)
    removed = reg.prune_missing()
    assert removed == [str(gone.resolve())]
    assert not (gone / "jarvis.json").exists()  # 绝不重建被删文件夹
    assert reg.get(gone) is None
    assert reg.get(stale) is not None  # stale 保留（pick_launch 跳过域，prune 不碰）
    entry = reg.pick_launch()
    assert entry is not None
    assert Path(str(entry["path"])).resolve() == healthy.resolve()


# ---- 6. _do_switch_project：switch_project 返回 None → 刷新项目树（P4，ADR-0015）


def test_do_switch_project_none_calls_refresh_tree(qapp):
    bridge = UiBridge()
    ws = _EmptyFakeWS(bridge)  # switch_project 恒 None（模拟剪枝后拒绝切换）
    win = MainWindow(None, bridge, workspace=ws)
    win.show()
    calls = []
    real_refresh = win.refresh_tree

    def _spy(*a, **k):
        calls.append(1)
        return real_refresh(*a, **k)

    win.refresh_tree = _spy
    win._do_switch_project(TEST_ROOT / "no-such-project-xyz")
    assert len(calls) == 1  # 旧代码静默 return（0 次）→ 红
    win.close()


# ---- 7. _do_switch_project：None 分支 + controller 失败原因 → 状态栏常驻提示（#77/ADR-0020）


def test_do_switch_project_none_shows_failure_hint(qapp):
    """None 分支且失败原因非 None → 状态栏常驻层写出原因（#77 不再静默）。"""
    bridge = UiBridge()
    reason = "项目「projA」的目录不存在，已从列表移除：D:/gone/projA"
    ws = _EmptyFakeWS(bridge, switch_failure=reason)
    win = MainWindow(None, bridge, workspace=ws)
    win.show()
    win._do_switch_project(TEST_ROOT / "no-such-project-xyz")
    assert reason in win.status_label.text()
    win.close()


def test_do_switch_project_none_no_reason_keeps_status(qapp):
    """None 分支且无失败原因（fake 接口平价）→ 不写失败提示。"""
    bridge = UiBridge()
    ws = _EmptyFakeWS(bridge)  # switch_failure=None 默认
    win = MainWindow(None, bridge, workspace=ws)
    win.show()
    win._do_switch_project(TEST_ROOT / "no-such-project-xyz")
    assert "已从列表移除" not in win.status_label.text()
    win.close()
