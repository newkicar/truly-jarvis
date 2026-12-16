"""工单 05 — WorkspaceController（注册表 + 切项目 + 打开/新建，用假 runtime factory，不碰真模型）。"""
from __future__ import annotations

import shutil
import uuid
from types import SimpleNamespace

from src.gui.events import UiBridge
from src.gui.project_registry import ProjectRegistry
from src.gui.workspace_controller import WorkspaceController
from tests.gui_fakes import TEST_ROOT


def _home() -> "tuple":
    d = TEST_ROOT / f"wctrl-{uuid.uuid4().hex[:10]}"
    d.mkdir(parents=True)
    return d, lambda: shutil.rmtree(d, ignore_errors=True)


class FakeSchedGate:
    """假调度器门：记录 shutdown 调用（真值 = SchedulerGate.shutdown 停调度器）。"""

    def __init__(self):
        self.shutdown_calls = 0

    def shutdown(self):
        self.shutdown_calls += 1


class FakeRT:
    def __init__(self, root):
        self.config = SimpleNamespace(project_root=root)
        self.closed = False
        self.gate = FakeSchedGate()

    def close(self):
        self.closed = True


def _ctrl(d, root):
    reg = ProjectRegistry(d / "projects.json")
    rt = FakeRT(root)
    made: list = []

    def factory(r):
        f = FakeRT(r)
        made.append(f)
        return f

    reg.add(root, now=1.0)
    ctrl = WorkspaceController(reg, factory, UiBridge())
    return reg, ctrl, made, rt


def test_switch_builds_repoints_and_closes_old():
    d, clean = _home()
    try:
        a, b = d / "a", d / "b"
        a.mkdir()
        b.mkdir()
        reg, ctrl, made, _ = _ctrl(d, a)
        p1 = ctrl.switch_project(a)
        assert ctrl.presenter is p1 and ctrl.active_root() == a.resolve()
        assert reg.active() == str(a.resolve())
        p2 = ctrl.switch_project(b)
        assert ctrl.presenter is p2 and ctrl.active_root() == b.resolve()
        assert len(made) == 2 and made[0].closed is True  # 旧的被关
        assert made[1].closed is False
    finally:
        clean()


def test_open_dir_resolves_inits_registers():
    d, clean = _home()
    try:
        bare = d / "bare"
        bare.mkdir()
        reg, ctrl, _made, _ = _ctrl(d, d / "a")
        (d / "a").mkdir()
        root = ctrl.open_dir(bare)
        assert (bare / "jarvis.json").is_file()  # 缺配置 → 骨架
        assert reg.get(root) is not None
        assert reg.active() == str(root)
    finally:
        clean()


def test_new_dir_creates_scaffolds_registers():
    d, clean = _home()
    try:
        reg, ctrl, _m, _ = _ctrl(d, d / "a")
        (d / "a").mkdir()
        root = ctrl.new_dir("工程X", d)
        assert root == (d / "工程X").resolve()
        assert (root / "jarvis.json").is_file()
        assert reg.get(root)["name"] == "工程X"
    finally:
        clean()


def test_sessions_for_inactive_reads_readonly():
    d, clean = _home()
    try:
        a = d / "a"
        a.mkdir()
        reg, ctrl, _m, _ = _ctrl(d, a)
        b = d / "b"
        b.mkdir()
        reg.add(b, now=2.0)
        got = ctrl.sessions_for(b)  # b 非活动 → 只读（无 checkpoint 库 → 空）
        assert got == []
    finally:
        clean()


def test_project_node_ops_delegate_to_registry():
    d, clean = _home()
    try:
        a = d / "a"
        a.mkdir()
        reg, ctrl, _m, _ = _ctrl(d, a)
        assert ctrl.project_name(a) == "a"
        ctrl.rename_project(a, "甲")
        assert ctrl.project_name(a) == "甲"
        assert ctrl.project_pinned(a) is False
        ctrl.set_project_pinned(a, True)
        assert ctrl.project_pinned(a) is True
        ctrl.remove_project(a)
        assert reg.entries() == []
        assert a.exists()  # 只删登记，不删项目
    finally:
        clean()


def test_remove_project_releases_runtime_and_reuses_open_one():
    """移除活动项目 = 解除占用：取消进行中回合 + 清队列 + 关 runtime（停调度器/释放连接）+
    删注册表项；项目文件不碰。活动重指向 = 优先复用未关 runtime（零重建）。"""
    d, clean = _home()
    try:
        a, b = d / "a", d / "b"
        a.mkdir()
        b.mkdir()
        (a / "jarvis.json").write_text("{}", encoding="utf-8")
        (b / "jarvis.json").write_text("{}", encoding="utf-8")
        reg, ctrl, made, _ = _ctrl(d, a)
        reg.add(b, now=2.0)

        pa = ctrl.switch_project(a)
        assert pa.gate.try_start("ta", "x") == "started"      # a 后台在跑（ADR-0010 busy 保留）
        pb = ctrl.switch_project(b)                            # b 活动；a busy 不被 close_idle 关
        assert len(made) == 2 and made[0].closed is False
        assert pb.gate.try_start("tb", "y") == "started"      # b 在跑
        assert pb.gate.try_start("tb", "q1") == "queued"      # 排队消息 ×2
        assert pb.gate.try_start("tb", "q2") == "queued"

        got = ctrl.remove_project(b)

        # ① 注册表：b 删、a 留
        assert reg.get(b) is None and reg.get(a) is not None
        # ② 项目文件一律不碰
        assert (b / "jarvis.json").is_file()
        # ③ b 的回合被取消（drain）+ 排队消息全清
        assert pb.gate.is_cancelled("tb") is True
        assert pb.gate.queued_count("tb") == 0
        assert pb.gate.queued_texts("tb") == []
        # ④ b 的 runtime 已关（调度器 shutdown + 连接释放），presenter 摘除
        eb = ctrl._manager.runtimes.get(b)
        assert eb.runtime.closed is True and eb.presenter is None
        assert eb.runtime.gate.shutdown_calls == 1
        # ⑤ 活动重指向 = a（未关 runtime 复用，工厂不再被调）
        assert got == a.resolve()
        assert ctrl.presenter is None and ctrl.active_root() is None  # UI 切换前
        pa2 = ctrl.switch_project(got)      # UI 的 _do_switch_project 走完整切换
        assert len(made) == 2               # 零重建
        assert ctrl.presenter is pa and ctrl.active_root() == a.resolve()
        # a 的后台回合不受 b 的移除影响
        assert pa2.gate.is_running("ta") is True and pa2.gate.is_cancelled("ta") is False
    finally:
        clean()


def test_remove_active_project_without_next_returns_none():
    """移除活动项目且无其他项目 → None（UI 落空态）；runtime 资源全量释放。"""
    d, clean = _home()
    try:
        a = d / "a"
        a.mkdir()
        (a / "jarvis.json").write_text("{}", encoding="utf-8")
        reg, ctrl, _m, _ = _ctrl(d, a)
        pa = ctrl.switch_project(a)
        assert pa.gate.try_start("ta", "x") == "started"

        assert ctrl.remove_project(a) is None
        # 空态：presenter / 活动根 / runtime 活动指针 全清
        assert ctrl.presenter is None
        assert ctrl.active_root() is None
        assert ctrl._manager.runtimes.active_key() is None
        # 资源释放：runtime 关、调度器停、回合取消
        ea = ctrl._manager.runtimes.get(a)
        assert ea.runtime.closed is True and ea.presenter is None
        assert ea.runtime.gate.shutdown_calls == 1
        assert pa.gate.is_cancelled("ta") is True
        # 项目文件不碰
        assert (a / "jarvis.json").is_file()
    finally:
        clean()


def test_remove_inactive_project_keeps_active_and_returns_it():
    """移除非活动项目：活动项目不受影响，返回当前活动根（UI 切换早退无操作）。"""
    d, clean = _home()
    try:
        a, b = d / "a", d / "b"
        a.mkdir()
        b.mkdir()
        (b / "jarvis.json").write_text("{}", encoding="utf-8")
        reg, ctrl, _m, _ = _ctrl(d, a)      # a 只登记（无 runtime、无 jarvis.json = 陈旧项）
        reg.add(b, now=2.0)
        ctrl.switch_project(b)              # b 活动

        got = ctrl.remove_project(a)
        assert got == ctrl.active_root()    # 活动不变
        assert reg.get(a) is None and reg.get(b) is not None
        eb = ctrl._manager.runtimes.get(b)
        assert eb.runtime.closed is False    # 活动 runtime 未受影响
    finally:
        clean()


def test_static_workspace_remove_project_noop_returns_root():
    """StaticWorkspace（单项目无注册表）：移除 = no-op，返回当前根（契约与多项目版一致）。"""
    from types import SimpleNamespace

    from src.gui.workspace_controller import StaticWorkspace

    d, clean = _home()
    try:
        r = d / "solo"
        r.mkdir()
        pres = SimpleNamespace(
            runtime=SimpleNamespace(config=SimpleNamespace(project_root=str(r))),
            gate=SimpleNamespace(running_threads=lambda: []),
        )
        ws = StaticWorkspace(pres, UiBridge())
        assert ws.remove_project(r) == r
    finally:
        clean()


# ---------------------------------------------------------------- YOLO 台账（app 级跨项目重建不丢）


class FakeRTYolo(FakeRT):
    """带真 runtime permission_state 形状的假 runtime（YOLO 台账测试）。"""

    def __init__(self, root):
        super().__init__(root)
        self.permission_state = {"yolo_threads": set()}


def _ctrl_yolo(d, root):
    reg = ProjectRegistry(d / "projects.json")
    rt = FakeRTYolo(root)
    made: list = []

    def factory(r):
        f = FakeRTYolo(r)
        made.append(f)
        return f

    reg.add(root, now=1.0)
    ctrl = WorkspaceController(reg, factory, UiBridge())
    return reg, ctrl, made, rt


def _yolo_threads(ctrl, root):
    return ctrl._manager.runtimes.get(root).runtime.permission_state["yolo_threads"]


def test_yolo_survives_project_switch_rebuild():
    d, clean = _home()
    try:
        a, b = d / "a", d / "b"
        a.mkdir()
        b.mkdir()
        reg, ctrl, made, _ = _ctrl_yolo(d, a)
        ctrl.switch_project(a)
        _yolo_threads(ctrl, a).add("t1")
        ctrl.switch_project(b)
        assert made[0].closed is True  # a 的 runtime 被关（重建路径）
        ctrl.switch_project(a)  # 重建后须恢复 YOLO 台账
        assert "t1" in _yolo_threads(ctrl, a)
        assert "t1" not in _yolo_threads(ctrl, b)
    finally:
        clean()


def test_yolo_off_is_synced_on_project_switch():
    d, clean = _home()
    try:
        a, b = d / "a", d / "b"
        a.mkdir()
        b.mkdir()
        reg, ctrl, _made, _ = _ctrl_yolo(d, a)
        ctrl.switch_project(a)
        _yolo_threads(ctrl, a).add("t1")
        ctrl.switch_project(b)
        ctrl.switch_project(a)
        assert "t1" in _yolo_threads(ctrl, a)  # on 态已恢复
        _yolo_threads(ctrl, a).discard("t1")  # 用户主动关 YOLO
        ctrl.switch_project(b)
        ctrl.switch_project(a)
        assert "t1" not in _yolo_threads(ctrl, a)  # off 态同样同步，不复活
    finally:
        clean()


def test_remove_project_clears_yolo_ledger():
    d, clean = _home()
    try:
        a, b = d / "a", d / "b"
        a.mkdir()
        b.mkdir()
        reg, ctrl, _made, _ = _ctrl_yolo(d, a)
        ctrl.switch_project(a)
        _yolo_threads(ctrl, a).add("t1")
        ctrl.remove_project(a)  # 显式放弃项目 → 台账清除
        reg.add(a, now=3.0)
        ctrl.switch_project(a)
        assert "t1" not in _yolo_threads(ctrl, a)  # YOLO 不复活
    finally:
        clean()


def test_static_workspace_sync_yolo_ledger_noop():
    from pathlib import Path as P
    from types import SimpleNamespace

    from src.gui.workspace_controller import StaticWorkspace

    fake_rt = SimpleNamespace(config=SimpleNamespace(project_root=P("x")))
    sw = StaticWorkspace(SimpleNamespace(runtime=fake_rt), object())
    assert sw.sync_yolo_ledger() is None


# ---------------------------------------------------------------- 陈旧根（ADR-0015）

def test_switch_project_removed_dir_prunes_and_stays():
    """目标目录已不存在（关闭期间被用户删除）→ 剪注册表条目、**绝不**重建文件夹、停留（None）。"""
    d, clean = _home()
    try:
        a, b = d / "a", d / "b"
        a.mkdir()
        b.mkdir()
        (a / "jarvis.json").write_text("{}", encoding="utf-8")
        (b / "jarvis.json").write_text("{}", encoding="utf-8")
        reg, ctrl, _made, _ = _ctrl(d, a)
        reg.add(b, now=2.0)
        assert ctrl.switch_project(b) is not None
        assert ctrl.active_root() == b.resolve()
        shutil.rmtree(a)  # 用户关闭期间删了项目目录 a
        pres = ctrl.switch_project(a)
        assert pres is None  # 拒绝切换
        assert not a.exists()  # 绝不重建被删的文件夹
        assert reg.get(a) is None  # 陈旧条目被剪
        assert reg.get(b) is not None
        assert ctrl.active_root() == b.resolve()  # 停留当前活动
    finally:
        clean()


def test_switch_project_missing_json_in_existing_dir_rebuilds_skeleton():
    """P3 保留语义守护：目录在但 jarvis.json 被删 → 用户发起 → 重建骨架后再切（菜单语义）。"""
    d, clean = _home()
    try:
        a, b = d / "a", d / "b"
        a.mkdir()
        b.mkdir()
        (a / "jarvis.json").write_text("{}", encoding="utf-8")
        (b / "jarvis.json").write_text("{}", encoding="utf-8")
        reg, ctrl, _made, _ = _ctrl(d, a)
        reg.add(b, now=2.0)
        (b / "jarvis.json").unlink()
        pres = ctrl.switch_project(b)
        assert pres is not None
        assert (b / "jarvis.json").is_file()  # 骨架已重建
        assert (b / "schedules").is_dir()
        assert ctrl.active_root() == b.resolve()
        assert reg.get(b) is not None
    finally:
        clean()

# ---------------------------------------------------------------- 切项目失败原因（#77 / ADR-0020）


def test_switch_failure_reason_success_clears():
    """成功切项目 → switch_failure_reason() 为 None（失败后再次成功即清零，不残留）。"""
    d, clean = _home()
    try:
        a, b = d / "a", d / "b"
        a.mkdir()
        b.mkdir()
        (a / "jarvis.json").write_text("{}", encoding="utf-8")
        (b / "jarvis.json").write_text("{}", encoding="utf-8")
        reg, ctrl, _made, _ = _ctrl(d, a)
        reg.add(b, now=2.0)
        assert ctrl.switch_project(b) is not None
        assert ctrl.switch_failure_reason() is None
        shutil.rmtree(a)  # 制造一次失败（P4 剪枝路径）
        assert ctrl.switch_project(a) is None
        assert ctrl.switch_failure_reason() is not None
        assert ctrl.switch_project(b) is not None
        assert ctrl.switch_failure_reason() is None  # 成功清零
    finally:
        clean()


def test_switch_project_missing_dir_reason_captures_name_pre_prune():
    """P4+#77：目标目录缺失 → None + 失败原因（项目名在剪枝前捕获，剪掉条目后仍可展示）。"""
    d, clean = _home()
    try:
        a, b = d / "a", d / "b"
        a.mkdir()
        b.mkdir()
        (a / "jarvis.json").write_text("{}", encoding="utf-8")
        (b / "jarvis.json").write_text("{}", encoding="utf-8")
        reg, ctrl, _made, _ = _ctrl(d, a)
        reg.add(b, now=2.0)
        assert ctrl.switch_project(b) is not None
        reg.rename(a, "projA")  # 注册表名（剪掉条目后靠提前捕获）
        shutil.rmtree(a)
        assert ctrl.switch_project(a) is None
        reason = ctrl.switch_failure_reason()
        assert reason is not None
        assert "projA" in reason  # 名字在 registry.remove 之前捕获
        assert "目录不存在" in reason
        assert str(a) in reason
        assert ctrl.active_root() == b.resolve()  # 停留当前活动项目
        assert ctrl.switch_project(b) is not None
        assert ctrl.switch_failure_reason() is None  # 成功清零
    finally:
        clean()


def test_switch_project_init_oserror_reason_keeps_current(monkeypatch):
    """OSError 分支（模拟网络盘不可达）→ None + 原因；不重建骨架、停留当前项目；再切换成功清零。"""
    import src.gui.workspace_controller as wc

    def _boom(_root):
        raise OSError("模拟：网络盘不可达")

    monkeypatch.setattr(wc, "init_project", _boom)
    d, clean = _home()
    try:
        a, b, c = d / "a", d / "b", d / "c"
        for r in (a, b, c):
            r.mkdir()
            (r / "jarvis.json").write_text("{}", encoding="utf-8")
        reg, ctrl, _made, _ = _ctrl(d, a)
        reg.add(b, now=2.0)
        reg.add(c, now=3.0)
        assert ctrl.switch_project(b) is not None  # 先成功到 b（初始 _current_root 为 None）
        (a / "jarvis.json").unlink()  # 目录在、json 不在 → 走 init_project 路径
        assert ctrl.switch_project(a) is None
        reason = ctrl.switch_failure_reason()
        assert reason is not None
        assert "无法打开项目" in reason
        assert "模拟：网络盘不可达" in reason
        assert not (a / "jarvis.json").exists()  # 骨架未重建
        assert ctrl.active_root() == b.resolve()  # 停留在 b
        assert ctrl.switch_project(c) is not None
        assert ctrl.switch_failure_reason() is None  # 成功清零
    finally:
        clean()


def test_static_workspace_switch_failure_reason_none():
    """StaticWorkspace 与 WorkspaceController 接口一致：单项目恒 None（无切换、无失败）。"""
    from types import SimpleNamespace

    from src.gui.workspace_controller import StaticWorkspace

    fake_rt = SimpleNamespace(config=SimpleNamespace(project_root="x"))
    sw = StaticWorkspace(SimpleNamespace(runtime=fake_rt), object())
    assert sw.switch_failure_reason() is None


# ---------------------------------------------------------------- last-active write gating (#79 / ADR-0021)


def _last_active_file(reg_dir):
    return reg_dir / "projects.json"


def test_set_last_active_persists_after_success():
    """#79 回归护栏：切换成功后 set_last_active 照常落盘（既有行为不变）。"""
    d, clean = _home()
    try:
        a, b = d / "a", d / "b"
        a.mkdir()
        b.mkdir()
        (a / "jarvis.json").write_text("{}", encoding="utf-8")
        (b / "jarvis.json").write_text("{}", encoding="utf-8")
        reg, ctrl, _made, _ = _ctrl(d, a)
        reg.add(b, now=2.0)
        assert ctrl.switch_project(b) is not None
        ctrl.set_last_active(b, "t1")
        assert reg.last_active_thread(b) == "t1"
        assert "t1" in _last_active_file(d).read_text(encoding="utf-8")
    finally:
        clean()


def test_set_last_active_suppressed_after_early_return():
    """#79 验收①②：早退（目录缺失→剪枝）后写 last-active 被抑制：剪枝重写只删条目，last-active 旧值原样保留。"""
    d, clean = _home()
    try:
        a, b = d / "a", d / "b"
        a.mkdir()
        b.mkdir()
        (a / "jarvis.json").write_text("{}", encoding="utf-8")
        (b / "jarvis.json").write_text("{}", encoding="utf-8")
        reg, ctrl, _made, _ = _ctrl(d, a)
        reg.add(b, now=2.0)
        assert ctrl.switch_project(b) is not None
        ctrl.set_last_active(b, "t1")  # 成功路径落盘
        shutil.rmtree(a)
        assert ctrl.switch_project(a) is None  # 早退（剪枝 + 置失败标志）
        ctrl.set_last_active(b, "t2")  # #79：被抑制
        # 剪枝（registry.remove）自身合法重写文件（删 a 条目）；#79 守护的是 last-active 值不被触碰
        after = _last_active_file(d).read_text(encoding="utf-8")
        assert '"last_active_thread": "t2"' not in after  # 被抑制的写未落盘（精确键值，裸 t2 子串会被路径误命中）
        assert '"last_active_thread": "t1"' in after  # 成功路径的旧值原样保留
        assert reg.last_active_thread(b) == "t1"  # 旧值未改
    finally:
        clean()


def test_set_last_active_rearmed_after_next_success():
    """#79 语义：失败标志随下次成功切换清零 → last-active 写重新放行（不永久粘滞）。"""
    d, clean = _home()
    try:
        a, b, c = d / "a", d / "b", d / "c"
        for r in (a, b, c):
            r.mkdir()
            (r / "jarvis.json").write_text("{}", encoding="utf-8")
        reg, ctrl, _made, _ = _ctrl(d, a)
        reg.add(b, now=2.0)
        reg.add(c, now=3.0)
        assert ctrl.switch_project(b) is not None
        ctrl.set_last_active(b, "t1")
        shutil.rmtree(a)
        assert ctrl.switch_project(a) is None  # 失败（剪枝）
        assert ctrl.switch_project(c) is not None  # 成功清零
        ctrl.set_last_active(c, "t2")
        assert reg.last_active_thread(c) == "t2"
    finally:
        clean()


def test_set_last_active_suppressed_on_init_oserror(monkeypatch):
    """#79 验收②：OSError 早退（模拟网络盘不可达）→ last-active 写同样被抑制、持久化状态不动。"""
    import src.gui.workspace_controller as wc

    def _boom(_root):
        raise OSError("模拟：网络盘不可达")

    monkeypatch.setattr(wc, "init_project", _boom)
    d, clean = _home()
    try:
        a, b = d / "a", d / "b"
        a.mkdir()
        b.mkdir()
        (a / "jarvis.json").write_text("{}", encoding="utf-8")
        (b / "jarvis.json").write_text("{}", encoding="utf-8")
        reg, ctrl, _made, _ = _ctrl(d, a)
        reg.add(b, now=2.0)
        assert ctrl.switch_project(b) is not None
        ctrl.set_last_active(b, "t1")
        before = _last_active_file(d).read_bytes()
        (a / "jarvis.json").unlink()  # 目录在、json 缺失 → 走 init_project 路径 → OSError 早退
        assert ctrl.switch_project(a) is None
        ctrl.set_last_active(b, "t2")  # #79：被抑制
        assert _last_active_file(d).read_bytes() == before
        assert reg.last_active_thread(b) == "t1"
    finally:
        clean()
