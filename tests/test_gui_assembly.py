"""工单 01 — GUI 运行时装配（build_runtime / 检查点持久化 / permission_state 共享）。

用 fake home（jarvis.json + .env）+ ScriptedMockModel，不触网、不碰真实模型。
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from tests.gui_fakes import ScriptedMockModel, cleanup_home, new_home


def _build(home, model=None, **kw):
    from src.gui.runtime import build_runtime_for_config

    return build_runtime_for_config(home, model=model, **kw)


@pytest.fixture(autouse=True)
def _stub_mcp_load(monkeypatch):
    """#160: 保持装配测试 hermetic——stub load_mcp_tools 返回 []，
    避免真实 MCP server 子进程 / 全局 ~/.jarvis/jarvis.json 的 servers 泄漏进 count 断言。
    需要「是否被调用」语义的组合测试在测试体内再 monkeypatch 覆盖为 recorder。"""
    import src.mcps as _m

    def _fake(cfg):
        return []

    monkeypatch.setattr(_m, "load_mcp_tools", _fake)
    yield


def test_build_runtime_persists_checkpoints():
    home = new_home()
    try:
        rt = _build(home, model=ScriptedMockModel())
        assert rt.agent is not None
        assert rt.config.checkpoint_db.parent.exists()
        assert rt.permission_state is not None
        assert rt.mcp_tool_count == 0
        # scheduler 默认关（遗留 d）
        assert rt.gate.enabled is False
        assert rt.gate.jobs() == []
        rt.close()
        assert rt.config.checkpoint_db.parent.exists()  # 关连接不删文件
    finally:
        cleanup_home(home)


def test_runtime_closes_connection_cleanly():
    home = new_home()
    try:
        rt = _build(home, model=ScriptedMockModel())
        rt.close()
        # 再次 close 幂等（saver_ctx 已清）
        rt.close()
    finally:
        cleanup_home(home)


def test_scheduler_gate_on_demand():
    home = new_home()
    try:
        rt = _build(home, model=ScriptedMockModel(), enable_scheduled=True)
        assert rt.gate.enabled is True
        rt.close()
    finally:
        cleanup_home(home)


def test_default_ask_rejects_without_card():
    from src.gui.events import UiBridge
    from src.gui.runtime import GuiPresenter

    home = new_home()
    try:
        rt = _build(home, model=ScriptedMockModel())
        p = GuiPresenter(rt, UiBridge())
        inv = type("I", (), {"name": "execute", "args": {"command": "x"}, "path": None})()
        assert p._default_ask(inv, "t1") == {"decision": "reject"}
    finally:
        cleanup_home(home)


# ---------------------------------------------------------------- #160: build_runtime MCP 注入组合
class _McpLoadRecorder:
    """记录 load_mcp_tools 调用；返回可配置工具列表（默认 []，不注入真实 BaseTool）。"""

    def __init__(self, tools: list | None = None):
        self.tools = tools if tools is not None else []
        self.calls: list = []

    def __call__(self, mcps_config: dict):
        self.calls.append(mcps_config)
        return self.tools


def _set_mcp_enabled(home, value: bool):
    import json

    p = home / "jarvis.json"
    data = json.loads(p.read_text(encoding="utf-8"))
    data["mcp_enabled"] = value
    p.write_text(json.dumps(data), encoding="utf-8")


def test_build_runtime_default_injects_mcp(monkeypatch):
    """#160: 无 --mcp flag + mcp_enabled 键缺省 → 注入（默认 True，load_mcp_tools 被调用）。"""
    rec = _McpLoadRecorder()
    monkeypatch.setattr("src.mcps.load_mcp_tools", rec)
    home = new_home()
    try:
        rt = _build(home, model=ScriptedMockModel())  # enable_mcp 缺省 None
        assert rt.config.mcp_enabled is True
        assert rt.mcp_injected is True
        assert rec.calls, "注入时应调用 load_mcp_tools"
        assert rt.mcp_tool_count == 0
        rt.close()
    finally:
        cleanup_home(home)


def test_build_runtime_mcp_disabled_not_injected(monkeypatch):
    """#160: 无 flag + mcp_enabled=false → 不注入（load_mcp_tools 不被调用，0 工具）。"""
    rec = _McpLoadRecorder()
    monkeypatch.setattr("src.mcps.load_mcp_tools", rec)
    home = new_home()
    _set_mcp_enabled(home, False)
    try:
        rt = _build(home, model=ScriptedMockModel())
        assert rt.config.mcp_enabled is False
        assert rt.mcp_injected is False
        assert not rec.calls, "mcp_enabled=false 时不应调用 load_mcp_tools"
        assert rt.mcp_tool_count == 0
        rt.close()
    finally:
        cleanup_home(home)


def test_build_runtime_flag_wins_over_config_off(monkeypatch):
    """#160: 显式 --mcp（enable_mcp=True）+ mcp_enabled=false → flag 胜出，仍注入。"""
    rec = _McpLoadRecorder()
    monkeypatch.setattr("src.mcps.load_mcp_tools", rec)
    home = new_home()
    _set_mcp_enabled(home, False)
    try:
        rt = _build(home, model=ScriptedMockModel(), enable_mcp=True)
        assert rt.config.mcp_enabled is False
        assert rt.mcp_injected is True
        assert rec.calls, "flag 强制注入时应调用 load_mcp_tools"
        rt.close()
    finally:
        cleanup_home(home)


def test_build_runtime_injected_but_zero_tools_no_error():
    """#160: 键缺省（默认 True）+ 无启用 servers → 注入但 0 工具，启动不报错。
    （autouse 已 stub load_mcp_tools→[]：验证「注入开关打开但工具数为 0」时装配不崩。）"""
    home = new_home()
    try:
        rt = _build(home, model=ScriptedMockModel())
        assert rt.mcp_injected is True
        assert rt.mcp_tool_count == 0
        rt.close()
    finally:
        cleanup_home(home)
