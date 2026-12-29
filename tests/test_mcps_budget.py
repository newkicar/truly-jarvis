"""#277 工具 schema token 预算守卫（固化诊断脚本 diagnose.py 的估算逻辑）。

钉住验收口径：
① 估算函数——token 计数器（tiktoken 可选、回落 chars/3.5）/ schema 序列化 / 前缀归属；
② 阈值边界——total ≤ threshold 静默、total > threshold 警告（确定性 counter 精确钉边界）；
③ 警告文案——含 server 名（点名最大消耗者）+ 禁用建议（enabled: false）+ 对齐提示；
④ 预算内静默——低于预算 / 不传 context_limit（/doctor、smoke_test 路径）零输出；
⑤ #299 合并入口 load_mcp_tools_with_budget——内部确实调用 load+guard、None 等价
纯 load、**stub 拦截性**（monkeypatch load_mcp_tools 后返回 stub 结果，钉死裸名
调用约束）、返回契约 = tools 列表本身。

fake 工具无 args_schema → convert_to_openai_tool 抛错 → 走回落序列化路径（确定性、
不依赖网络/子进程）。集成测试经 monkeypatch client 工厂验证 load_mcp_tools +
guard_mcp_tool_budget 端到端：超限把警告写 stderr、工具仍照常返回（只警告不阻断）；
并钉 load_mcp_tools 单参签名契约（既有测试固定签名 stub，加关键字参即破坏）。
"""
from __future__ import annotations

import inspect
import json

import pytest

from src import mcps


class _FakeBudgetTool:
    """预算测试用 fake 工具：无 args/args_schema → 走 _tool_schema_blob 回落路径。"""

    def __init__(self, name: str, description: str = "") -> None:
        self.name = name
        self.description = description


def _budget_client_factory(specs: dict):
    """fake MultiServerMCPClient 工厂：specs = {server: {"tools": [(name, desc), ...]}}。

    普通对象工具（无 func/coroutine）→ _with_sync_bridge 原样透传（同 test_mcps_parallel_load）。
    """

    class _FakeMCPClient:
        def __init__(self, servers: dict, **kwargs) -> None:
            self._name = next(iter(servers))

        async def get_tools(self, server_name: str | None = None) -> list:
            assert server_name == self._name
            spec = specs.get(self._name, {})
            return [
                _FakeBudgetTool(name, desc) for name, desc in spec.get("tools", [])
            ]

    return _FakeMCPClient


def _remote(name: str) -> dict:
    return {"type": "remote", "url": f"http://{name}.local"}


# ---- ① 估算函数 ----


def test_token_counter_returns_positive_callable():
    """计数器对非空串返回正整数；label 标注估算口径（tiktoken 或 chars/3.5）。"""
    counter, label = mcps._make_token_counter()
    assert label in ("tiktoken/cl100k_base", "chars/3.5 估算")
    assert counter("hello world") > 0
    assert counter("中文工具描述") > 0


def test_token_counter_deterministic(monkeypatch):
    """monkeypatch 成确定性 counter 后，估算可精确预测（边界测试用）。"""
    monkeypatch.setattr(
        mcps, "_make_token_counter", lambda: (lambda s: len(s), "test/fixed")
    )
    counter, label = mcps._make_token_counter()
    assert label == "test/fixed"
    assert counter("abcde") == 5


def test_tool_schema_blob_fallback_for_fake_tool():
    """fake 工具（convert 失败）→ 回落 JSON 含 name/description，可解析。"""
    blob = mcps._tool_schema_blob(_FakeBudgetTool("rea_tool", "描述内容"))
    parsed = json.loads(blob)
    assert parsed["name"] == "rea_tool"
    assert parsed["description"] == "描述内容"


def test_tool_schema_blob_real_tool_uses_convert_path():
    """真实 LangChain 工具 → convert_to_openai_tool wire 路径不炸、blob 非空 JSON。"""
    pydantic = pytest.importorskip("pydantic")
    st = pytest.importorskip("langchain_core.tools")

    class Args(pydantic.BaseModel):
        query: str

    def fn(query: str) -> str:
        return query

    tool = st.StructuredTool.from_function(
        fn, name="real_tool", description="真实工具描述", args_schema=Args
    )
    blob = mcps._tool_schema_blob(tool)
    assert blob  # 非空
    json.loads(blob)  # 合法 JSON


def test_tool_budget_ratio_default_and_fallback():
    """缺省 0.5；覆盖生效；非数字/≤0/>1 回落缺省（fail-safe 宁松勿紧）。"""
    assert mcps._tool_budget_ratio({}) == 0.5
    assert mcps._tool_budget_ratio({"mcp_tool_budget_ratio": 0.8}) == 0.8
    assert mcps._tool_budget_ratio({"mcp_tool_budget_ratio": "0.3"}) == 0.3
    assert mcps._tool_budget_ratio({"mcp_tool_budget_ratio": "abc"}) == 0.5
    assert mcps._tool_budget_ratio({"mcp_tool_budget_ratio": 0}) == 0.5
    assert mcps._tool_budget_ratio({"mcp_tool_budget_ratio": -1}) == 0.5
    assert mcps._tool_budget_ratio({"mcp_tool_budget_ratio": 1.5}) == 0.5


def test_attribute_server_tokens_longest_prefix_wins():
    """前缀归属：最长 server 名优先（rea 胜 re）；未归属计入 '?'。"""
    tool_tokens = [("rea_tool_a", 100), ("firecrawl_x", 50), ("other", 5)]
    by_server = mcps._attribute_server_tokens(tool_tokens, ["rea", "firecrawl", "re"])
    assert by_server["rea"] == 100
    assert by_server["firecrawl"] == 50
    assert by_server["re"] == 0  # rea_tool_a 匹配更长前缀 rea，不被 re 误吞
    assert by_server["?"] == 5


# ---- ② 阈值边界（确定性 counter 精确钉）----


def test_threshold_boundary_within_vs_over(monkeypatch):
    """total ≤ threshold 静默；total > threshold 警告（边界精确）。"""
    monkeypatch.setattr(
        mcps, "_make_token_counter", lambda: (lambda s: len(s), "test/fixed")
    )
    tool = _FakeBudgetTool("rea_x", "d")
    total = len(mcps._tool_schema_blob(tool))  # 单工具 → total = blob 长度
    # threshold == total（context_limit × 0.5 == total）→ 预算内（≤）→ 静默
    assert mcps._build_budget_warning([tool], ["rea"], {}, total * 2) is None
    # threshold == total - 1 → 超限 → 警告
    assert mcps._build_budget_warning([tool], ["rea"], {}, total * 2 - 1) is not None


# ---- ③ 警告文案 ----


def test_overbudget_warning_names_biggest_consumer_and_advice(monkeypatch):
    """rea 场景代理：rea 工具远多于 firecrawl → 警告点名 rea 为最大消耗者 + 禁用建议。"""
    monkeypatch.setattr(
        mcps, "_make_token_counter", lambda: (lambda s: len(s), "test/fixed")
    )
    rea_tools = [_FakeBudgetTool(f"rea_{i}", "x" * 500) for i in range(5)]
    fc_tools = [_FakeBudgetTool("firecrawl_0", "small")]
    w = mcps._build_budget_warning(
        rea_tools + fc_tools, ["rea", "firecrawl"], {}, context_limit=100
    )
    assert w is not None
    assert "预算超限" in w
    # 点名最大消耗者 rea（建议行明确指向它）
    assert "最大消耗者 'rea'" in w
    assert '"enabled": false' in w  # 可操作禁用建议
    assert "mcps.servers.rea" in w  # 建议给出配置路径
    # context_limit 对齐提示
    assert "context_limit" in w and "262144" in w
    # rea 行排在 firecrawl 前（降序，最大消耗者居首）
    assert w.index("rea") < w.index("firecrawl")


def test_warning_contains_total_and_threshold(monkeypatch):
    """警告含总开销与阈值构成（context_limit × ratio）。"""
    monkeypatch.setattr(
        mcps, "_make_token_counter", lambda: (lambda s: len(s), "test/fixed")
    )
    tool = _FakeBudgetTool("rea_x", "y" * 100)
    total = len(mcps._tool_schema_blob(tool))
    w = mcps._build_budget_warning([tool], ["rea"], {}, context_limit=10)
    assert w is not None
    assert f"{total:,}" in w  # 总开销
    assert "5" in w  # 阈值 = 10 × 0.5 = 5


# ---- ④ 预算内 / 不传 context_limit 静默 ----


def test_silent_when_context_limit_missing_or_zero():
    """/doctor、smoke_test 路径：context_limit None/0 → 静默（None）。"""
    tools = [_FakeBudgetTool("rea_0", "x" * 2000)]
    assert mcps._build_budget_warning(tools, ["rea"], {}, None) is None
    assert mcps._build_budget_warning(tools, ["rea"], {}, 0) is None
    assert mcps._build_budget_warning(tools, ["rea"], {}, -5) is None


def test_silent_when_within_budget():
    """预算内（context_limit 足够大）→ 静默（None，零输出）。"""
    tools = [_FakeBudgetTool("rea_0", "small")]
    assert mcps._build_budget_warning(tools, ["rea"], {}, 10_000_000) is None


def test_silent_when_no_tools():
    """无工具可估 → 静默。"""
    assert mcps._build_budget_warning([], ["rea"], {}, 100) is None


# ---- 签名契约：load_mcp_tools 保持单参（既有测试固定签名 stub）----


def test_load_mcp_tools_signature_single_positional_arg():
    """load_mcp_tools 签名契约：仅 (mcps_config) 一个参数。

    既有测试以固定签名 stub 它（tests/test_gui_assembly.py 的 _fake(cfg) 与
    _McpLoadRecorder.__call__(mcps_config)、test_commands.py 的 lambda mcps）——
    加关键字参会破坏 stub 契约（CI 实证回归）。#277 预算守卫因此独立为
    guard_mcp_tool_budget，由消费方在加载后调用。
    """
    params = list(inspect.signature(mcps.load_mcp_tools).parameters)
    assert params == ["mcps_config"]


# ---- 集成：load_mcp_tools + guard_mcp_tool_budget 端到端 ----


def test_guard_warns_to_stderr_on_overbudget(monkeypatch, capsys):
    """load → guard 超限：警告写 stderr 并返回文案；工具仍照常返回（只警告不阻断）。"""
    specs = {"rea": {"tools": [(f"rea_{i}", "x" * 2000) for i in range(5)]}}
    monkeypatch.setattr(mcps, "MultiServerMCPClient", _budget_client_factory(specs))
    cfg = {"servers": {"rea": _remote("rea")}}
    tools = mcps.load_mcp_tools(cfg)
    warning = mcps.guard_mcp_tool_budget(tools, cfg, 100)
    assert len(tools) == 5, "超限只警告，工具仍全部返回"
    assert warning is not None and "预算超限" in warning
    err = capsys.readouterr().err
    assert "预算超限" in err
    assert "rea" in err
    assert '"enabled": false' in err


def test_guard_silent_without_context_limit(monkeypatch, capsys):
    """/doctor、smoke_test 路径：context_limit None → 守卫静默，stderr 无预算输出。"""
    specs = {"rea": {"tools": [(f"rea_{i}", "x" * 2000) for i in range(5)]}}
    monkeypatch.setattr(mcps, "MultiServerMCPClient", _budget_client_factory(specs))
    cfg = {"servers": {"rea": _remote("rea")}}
    tools = mcps.load_mcp_tools(cfg)
    assert mcps.guard_mcp_tool_budget(tools, cfg, None) is None
    err = capsys.readouterr().err
    assert "预算超限" not in err, "不传 context_limit 时守卫必须静默（零变化）"


def test_guard_silent_within_budget(monkeypatch, capsys):
    """传 context_limit 但预算内 → 返回 None，stderr 无警告。"""
    specs = {"rea": {"tools": [("rea_0", "small")]}}
    monkeypatch.setattr(mcps, "MultiServerMCPClient", _budget_client_factory(specs))
    cfg = {"servers": {"rea": _remote("rea")}}
    tools = mcps.load_mcp_tools(cfg)
    assert mcps.guard_mcp_tool_budget(tools, cfg, 10_000_000) is None
    err = capsys.readouterr().err
    assert "预算超限" not in err


# ---- ⑤ #299 合并入口 load_mcp_tools_with_budget ----


def test_with_budget_calls_load_then_guard(monkeypatch):
    """合并入口内部确实调用 load + guard，且参数原样传递（load 收配置、
    guard 收 load 结果 + 配置 + context_limit）。"""
    calls: list = []

    def _fake_load(cfg):
        calls.append(("load", cfg))
        return ["t1"]

    def _fake_guard(tools, cfg, limit):
        calls.append(("guard", tools, cfg, limit))
        return None

    monkeypatch.setattr(mcps, "load_mcp_tools", _fake_load)
    monkeypatch.setattr(mcps, "guard_mcp_tool_budget", _fake_guard)
    cfg = {"servers": {}}
    result = mcps.load_mcp_tools_with_budget(cfg, 12345)
    assert calls == [("load", cfg), ("guard", ["t1"], cfg, 12345)]
    assert result == ["t1"]


def test_with_budget_none_limit_equivalent_to_pure_load(monkeypatch):
    """context_limit=None → guard 收到 None（其自身契约静默），等价纯 load。"""
    seen: list = []

    def _fake_guard(tools, cfg, limit):
        seen.append((tools, limit))
        return None

    monkeypatch.setattr(mcps, "load_mcp_tools", lambda cfg: ["t"])
    monkeypatch.setattr(mcps, "guard_mcp_tool_budget", _fake_guard)
    cfg = {"servers": {}}
    assert mcps.load_mcp_tools_with_budget(cfg, None) == ["t"]
    assert seen == [(["t"], None)], "guard 必须收到 None（无需入口特判）"


def test_with_budget_stub_interceptability(monkeypatch):
    """兼容命门（#299）：monkeypatch load_mcp_tools 后合并入口返回 stub 结果。

    钉死裸名调用约束——若实现改为直调私有实现（绕开模块 globals 解析），
    stub 拦截面失效、本测试红（tests/test_gui_assembly.py / test_commands.py
    的既有固定签名 stub 同受此约束保护）。
    """
    sentinel = ["stubbed-tool"]
    monkeypatch.setattr(mcps, "load_mcp_tools", lambda cfg: sentinel)
    monkeypatch.setattr(mcps, "guard_mcp_tool_budget", lambda *a, **k: None)
    assert mcps.load_mcp_tools_with_budget({"servers": {}}, 100) is sentinel


def test_with_budget_returns_tools_list(monkeypatch):
    """返回契约与 load_mcp_tools 完全相同：tools 列表本身（消费方替换零成本）。"""
    monkeypatch.setattr(mcps, "load_mcp_tools", lambda cfg: ["a", "b"])
    monkeypatch.setattr(mcps, "guard_mcp_tool_budget", lambda *a, **k: None)
    assert mcps.load_mcp_tools_with_budget({}, None) == ["a", "b"]


def test_with_budget_end_to_end_warns_and_returns_tools(monkeypatch, capsys):
    """端到端：超限 → 警告写 stderr，工具仍照常返回（只警告不阻断语义由入口承接）。"""
    specs = {"rea": {"tools": [(f"rea_{i}", "x" * 2000) for i in range(5)]}}
    monkeypatch.setattr(mcps, "MultiServerMCPClient", _budget_client_factory(specs))
    cfg = {"servers": {"rea": _remote("rea")}}
    tools = mcps.load_mcp_tools_with_budget(cfg, 100)
    assert len(tools) == 5, "超限只警告，工具仍全部返回"
    err = capsys.readouterr().err
    assert "预算超限" in err
    assert "rea" in err


def test_with_budget_end_to_end_none_limit_silent(monkeypatch, capsys):
    """端到端：context_limit=None → stderr 静默，等价纯 load（无预算输出）。"""
    specs = {"rea": {"tools": [(f"rea_{i}", "x" * 2000) for i in range(5)]}}
    monkeypatch.setattr(mcps, "MultiServerMCPClient", _budget_client_factory(specs))
    cfg = {"servers": {"rea": _remote("rea")}}
    tools = mcps.load_mcp_tools_with_budget(cfg, None)
    assert len(tools) == 5
    assert "预算超限" not in capsys.readouterr().err
