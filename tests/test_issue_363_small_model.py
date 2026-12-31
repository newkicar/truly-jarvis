"""Issue #363 commit 2：model.small 杂务小模型接线测试。

覆盖：
- agent._make_small_model：未配置 → None / 配置 → 小模型客户端 / 构造失败 → None；
- _attach_runtime_metadata 注入 _jarvis_small_model（旧调用形态兼容）；
- _build_compaction_middleware / _build_middleware_stack 透传 summary_model；
- /doctor 小模型行：配置时显示、未配置零差异（AC④）；
- /compact：小模型优先、失败回落主模型、未配置旧行为（AC③④）。

config 解析（resolve_model_small）见 test_config.py #363 段；压缩中间件注入/回落
见 test_context_compaction.py #363 段；命名见 test_gui_session_registry.py；
梦境见 test_dream.py。

纪律：自建目录（os.makedirs + uuid 唯一命名，用完即删），禁用 tmp_path/mkdtemp；
全内存 fake，无网络、无真实 LLM。
"""

import dataclasses
import os
import shutil
import tempfile
import uuid
from pathlib import Path

import pytest

from src.agent import (
    _attach_runtime_metadata,
    _build_compaction_middleware,
    _build_guard_middlewares,
    _build_middleware_stack,
    _make_small_model,
)
from tests.conftest import make_fake_config
from tests.test_context_compaction import _FakeBackend, _FakeModel


@pytest.fixture
def workdir():
    """自建工作目录（pid + uuid 唯一命名，用完即删；不走 pytest 基 temp）。"""
    base = os.path.join(tempfile.gettempdir(), f"jarvis363sm-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    os.makedirs(base, exist_ok=False)
    yield Path(base)
    shutil.rmtree(base, ignore_errors=True)


# ---------------------------------------------------------------------------
# _make_small_model
# ---------------------------------------------------------------------------


def test_make_small_model_unset_returns_none(workdir):
    """#363 AC④: model.small 未配置 → Config.model_small == {} 且客户端 None。"""
    cfg = make_fake_config(workdir)
    assert cfg.model_small == {}  # dataclass 缺省
    assert _make_small_model(cfg) is None


def test_make_small_model_configured_builds_client(workdir):
    """#363: 配置 → 小模型客户端（同端点/凭据，small 段参数；不挂 profile）。"""
    cfg = dataclasses.replace(
        make_fake_config(workdir),
        model_small={"model_id": "small-x", "temperature": 0.3, "reasoning_effort": "low"},
    )
    m = _make_small_model(cfg)
    assert m is not None
    assert m.model_name == "small-x"
    assert m.temperature == 0.3
    assert m.reasoning_effort == "low"


def test_make_small_model_construction_failure_returns_none(workdir, monkeypatch):
    """#363: 构造失败 → warning + None（杂务回落主模型，不阻塞启动）。"""
    import src.agent as agent_mod

    cfg = dataclasses.replace(
        make_fake_config(workdir),
        model_small={"model_id": "small-x", "temperature": None, "reasoning_effort": "low"},
    )

    def _boom(**kwargs):
        raise RuntimeError("bad gateway config")

    monkeypatch.setattr(agent_mod, "JarvisChatOpenAI", _boom)
    assert _make_small_model(cfg) is None


# ---------------------------------------------------------------------------
# _attach_runtime_metadata：_jarvis_small_model 注入
# ---------------------------------------------------------------------------


def test_attach_runtime_metadata_small_model(workdir):
    from types import SimpleNamespace

    cfg = make_fake_config(workdir)
    compiled = SimpleNamespace()
    _attach_runtime_metadata(
        compiled, cfg, object(), None, None, {}, None, None, None, [], small_model="SENTINEL",
    )
    assert compiled._jarvis_small_model == "SENTINEL"


def test_attach_runtime_metadata_legacy_call_shape(workdir):
    """#363 AC④: 旧调用形态（不传 small_model）→ 属性 None，不崩。"""
    from types import SimpleNamespace

    cfg = make_fake_config(workdir)
    compiled = SimpleNamespace()
    _attach_runtime_metadata(compiled, cfg, object(), None, None, {}, None, None, None, [])
    assert compiled._jarvis_small_model is None


# ---------------------------------------------------------------------------
# 压缩中间件透传（agent 侧）
# ---------------------------------------------------------------------------


def test_compaction_middleware_receives_small_model(workdir):
    """#363: _build_compaction_middleware 把 small_model 传进工厂 summary_model。"""
    cfg = dataclasses.replace(make_fake_config(workdir), auto_compaction=50000)
    small = _FakeModel()
    mw = _build_compaction_middleware(_FakeModel(), _FakeBackend(), cfg, small)
    assert mw is not None
    assert mw._small_summary_model is small  # with_retry 返回自身（fake 纪律）
    # 未配置 → None（AC④ 旧行为）
    mw2 = _build_compaction_middleware(_FakeModel(), _FakeBackend(), cfg)
    assert mw2._small_summary_model is None


def test_middleware_stack_passes_small_model(workdir):
    """#363: _build_middleware_stack 的 compaction 槽收到 small_model（接线实证）。"""
    cfg = dataclasses.replace(make_fake_config(workdir), auto_compaction=50000)
    guards = _build_guard_middlewares(cfg)
    small = _FakeModel()
    stack = _build_middleware_stack(
        cfg, _FakeModel(), _FakeBackend(), guards, None, {}, None, [], None, "assistant",
        small_model=small,
    )
    compaction = [mw for mw in stack if hasattr(mw, "_small_summary_model")]
    assert len(compaction) == 1
    assert compaction[0]._small_summary_model is small
    # 缺省（不传 small_model）→ 槽内 None（AC④）
    stack2 = _build_middleware_stack(
        cfg, _FakeModel(), _FakeBackend(), guards, None, {}, None, [], None, "assistant",
    )
    compaction2 = [mw for mw in stack2 if hasattr(mw, "_small_summary_model")]
    assert len(compaction2) == 1
    assert compaction2[0]._small_summary_model is None


# ---------------------------------------------------------------------------
# /doctor 小模型行（配置时显示；未配置零差异）
# ---------------------------------------------------------------------------


def test_doctor_small_model_line_only_when_configured(workdir, monkeypatch):
    monkeypatch.setenv("JARVIS_HOME", str(workdir / "jh"))
    from src import commands
    from tests.test_commands import _FakeDoctorAgent

    agent = _FakeDoctorAgent()
    cfg = make_fake_config(workdir)
    text_off = commands.format_doctor_report(cfg, agent, "default", mcp_tool_count=0)
    assert "小模型" not in text_off  # AC④: 未配置 = 旧报告零差异

    cfg_on = dataclasses.replace(
        cfg,
        model_small={"model_id": "small-x", "temperature": None, "reasoning_effort": "low"},
    )
    text_on = commands.format_doctor_report(cfg_on, agent, "default", mcp_tool_count=0)
    assert "小模型:" in text_on
    assert "small-x" in text_on
    assert "reasoning_effort=low" in text_on


# ---------------------------------------------------------------------------
# /compact 小模型（优先 + 回落 + 未配置旧行为）
# ---------------------------------------------------------------------------


def _compact_agents():
    from src import commands
    from tests.test_commands import FakeCompactAgent, FakeCompactModel, _compact_msgs

    return commands, FakeCompactAgent, FakeCompactModel, _compact_msgs


def test_compact_small_model_failure_falls_back_to_main():
    """#363 AC③: 小模型失败 → 回落主模型，压缩照常成功。"""
    commands, FakeCompactAgent, FakeCompactModel, _compact_msgs = _compact_agents()

    class RaisingSmall:
        def __init__(self):
            self.calls = 0

        def invoke(self, msgs):
            self.calls += 1
            raise RuntimeError("small down")

    main = FakeCompactModel()
    agent = FakeCompactAgent(_compact_msgs(), model=main)
    small = RaisingSmall()
    agent._jarvis_small_model = small
    text = commands.compact(agent, "t")
    assert text.startswith("已压缩上下文：原 4 条消息")
    assert small.calls == 1
    assert len(main.prompts) == 1  # 主模型回落成功（mock 断言）
    assert len(agent.state_updates) == 1


def test_compact_small_model_preferred_over_main():
    """#363 AC③: 小模型配置且可用 → 摘要走小模型，主模型零调用。"""
    commands, FakeCompactAgent, FakeCompactModel, _compact_msgs = _compact_agents()
    from langchain_core.messages import AIMessage

    class GoodSmall:
        def __init__(self):
            self.calls = 0

        def invoke(self, msgs):
            self.calls += 1
            return AIMessage(content="小模型摘要")

    main = FakeCompactModel()
    agent = FakeCompactAgent(_compact_msgs(), model=main)
    good = GoodSmall()
    agent._jarvis_small_model = good
    text = commands.compact(agent, "t")
    assert text.startswith("已压缩上下文：原 4 条消息")
    assert good.calls == 1
    assert main.prompts == []  # 主模型零调用
    assert len(agent.state_updates) == 1


def test_compact_without_small_model_old_behavior():
    """#363 AC④: agent 无 _jarvis_small_model → 主模型照旧。"""
    commands, FakeCompactAgent, FakeCompactModel, _compact_msgs = _compact_agents()

    main = FakeCompactModel()
    agent = FakeCompactAgent(_compact_msgs(), model=main)
    assert getattr(agent, "_jarvis_small_model", None) is None
    text = commands.compact(agent, "t")
    assert text.startswith("已压缩上下文：原 4 条消息")
    assert len(main.prompts) == 1
