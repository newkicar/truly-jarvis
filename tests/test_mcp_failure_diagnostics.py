# #204 OBS6 回归：MCP 单 server 失败 → 类别标签 + 排查建议 + server 隔离；
# 无配置静默；原始异常保留（分类器 inner 返回 / logging.debug）。
#
# fake client 全内存无网络/子进程；monkeypatch 风格对齐 tests/test_mcps.py。
from __future__ import annotations

import pytest

from src import mcps


class _FakeTool:
    """普通对象：无 func/coroutine → _with_sync_bridge 原样透传。"""

    def __init__(self, name: str) -> None:
        self.name = name


class _FakeMCPClient:
    """替代 MultiServerMCPClient：'bad' 恒失败，其余返回一个工具；不触网。"""

    def __init__(self, servers: dict, **kwargs) -> None:
        assert kwargs.get("tool_name_prefix") is True
        self._server = next(iter(servers))

    async def get_tools(self, server_name: str = None) -> list:
        if self._server == "bad":
            raise FileNotFoundError("[WinError 2] 系统找不到指定的文件。")
        return [_FakeTool(f"{self._server}__echo")]


@pytest.fixture()
def fake_client(monkeypatch):
    monkeypatch.setattr(mcps, "MultiServerMCPClient", _FakeMCPClient)


def test_no_config_silent(fake_client, capsys):
    # 无配置 / 全禁用 → 空列表且不打印（#204 验收第 3 条：无 MCP 不误报）
    for cfg in (
        {},
        None,
        {"servers": {}},
        {"servers": {"a": {"type": "local", "command": ["x"], "enabled": False}}},
    ):
        assert mcps.load_mcp_tools(cfg) == []
    assert capsys.readouterr().out == ""


def test_failed_server_isolated_with_advice(fake_client, capsys):
    # 单 server 失败不阻断其他 server（验收第 3 条）+ 排查建议含命令名
    servers = {
        "bad": {"type": "local", "command": ["missing-cmd"]},
        "good": {"type": "remote", "url": "http://127.0.0.1:9/never"},
    }
    tools = mcps.load_mcp_tools({"servers": servers})
    out = capsys.readouterr().out
    assert "已加载 server 'good'" in out
    assert "跳过 server 'bad'" in out
    assert "命令不存在" in out
    assert "missing-cmd" in out
    assert [t.name for t in tools] == ["good__echo"]


def test_classify_config_error_valueerror():
    exc = ValueError("未知 MCP server type: 'weird'（支持 local/remote）")
    label, advice, inner = mcps._classify_mcp_failure(
        "weird_srv", {"type": "weird"}, exc
    )
    assert label == "配置错误"
    assert "weird_srv" in advice
    assert inner is exc


def test_classify_remote_timeout():
    label, advice, inner = mcps._classify_mcp_failure(
        "r", {"type": "remote", "url": "http://x/1"}, TimeoutError("read timeout")
    )
    assert label == "超时"
    assert "http://x/1" in advice
    assert isinstance(inner, TimeoutError)


def test_classify_remote_connection_failed():
    label, advice, _inner = mcps._classify_mcp_failure(
        "r", {"type": "remote", "url": "http://y/2"}, ConnectionError("refused")
    )
    assert label == "连接失败"
    assert "http://y/2" in advice


def test_classify_local_command_missing():
    label, advice, inner = mcps._classify_mcp_failure(
        "l",
        {"type": "local", "command": ["a", "b"]},
        FileNotFoundError("[WinError 2] 系统找不到指定的文件。"),
    )
    assert label == "命令不存在"
    assert "a b" in advice
    assert isinstance(inner, FileNotFoundError)


def test_classify_local_winerror_text_only():
    # 非 FileNotFoundError 但文案含 WinError 2（cmd 报错文本）→ 同判命令不存在
    label, advice, _inner = mcps._classify_mcp_failure(
        "l",
        {"type": "local", "command": ["a"]},
        OSError("[WinError 2] 系统找不到。"),
    )
    assert label == "命令不存在"
    assert "a" in advice


def test_classify_local_generic_error():
    label, advice, inner = mcps._classify_mcp_failure(
        "l", {"type": "local", "command": ["a", "b"]}, RuntimeError("boom")
    )
    assert label == "连接失败"
    assert "RuntimeError" in advice
    assert "a b" in advice
    assert isinstance(inner, RuntimeError)


def test_unwrap_exception_group_to_innermost():
    conn = ConnectionError()
    group = ExceptionGroup("grp", [ExceptionGroup("inner", [conn])])
    inner = mcps._unwrap_exception_group(group)
    assert inner is conn
    assert group.exceptions[0].exceptions[0] is conn


def test_unwrap_plain_exception_passthrough():
    exc = ValueError("x")
    assert mcps._unwrap_exception_group(exc) is exc


def test_classify_failure_wrapped_in_exception_group():
    conn = ConnectionError("conn refused")
    group = ExceptionGroup("grp", [conn])
    label, advice, inner = mcps._classify_mcp_failure(
        "r", {"type": "remote", "url": "http://z"}, group
    )
    assert label == "连接失败"
    assert inner is conn


def test_classify_remote_missing_url_valueerror_is_config_error():
    # #288：remote 缺 url 由 _parse_server_config 解析期抛 ValueError →
    # 归「配置错误」（与未知 type 同族），不再误归类「连接失败」诱导查网络
    with pytest.raises(ValueError) as ei:
        mcps._parse_server_config({"type": "remote"})
    label, advice, inner = mcps._classify_mcp_failure(
        "myserver", {"type": "remote"}, ei.value
    )
    assert label == "配置错误"
    assert "myserver" in advice
    assert inner is ei.value


def test_remote_missing_url_skipped_as_config_error(fake_client, capsys):
    # #288 端到端：load_mcp_tools 解析期暴露 → 跳过警告为「配置错误」非「连接失败」
    tools = mcps.load_mcp_tools({"servers": {"bad": {"type": "remote"}}})
    out = capsys.readouterr().out
    assert tools == []
    assert "跳过 server 'bad'" in out
    assert "配置错误" in out
    assert "连不上" not in out
