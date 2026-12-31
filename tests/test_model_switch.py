"""#111: /model 运行中切模型（live 切换优先 + 整 agent 重建回落）单测。

测试纪律：全部内存 fake（项目约定禁用 tmp_path/tempfile）；
真实 ChatOpenAI 离线可变性断言基于 langchain_openai 1.6.0
（model_name / reasoning_effort 均为普通可变属性）。
"""

from types import SimpleNamespace

from langchain_openai import ChatOpenAI

from src.model_switch import (
    ModelCandidate,
    RebuildContext,
    current_model_id,
    live_switch,
    model_command,
    resolve_model_candidates,
    switch_model,
)


class _FrozenModel:
    """只读 model_name 的模型实例（live 切换必失败 → 走重建回落）。"""

    @property
    def model_name(self):
        return "frozen-old"

    @property
    def reasoning_effort(self):
        return None


def _patch_harness(monkeypatch):
    """把惰性 import 的 _register_jarvis_harness 换成记录桩（避免真实注册）。"""
    seen: list[str] = []

    def _fake(name):
        seen.append(name)

    monkeypatch.setattr("src.agent._register_jarvis_harness", _fake)
    return seen


# ---------------------------------------------------------------- candidates


def test_resolve_candidates_mixed_entries():
    cfg = SimpleNamespace(models=["a", "b", {"name": "m", "reasoning": "low"}])
    cands = resolve_model_candidates(cfg)
    assert [c.name for c in cands] == ["a", "b", "m"]
    assert cands[0].reasoning is None
    assert cands[2].reasoning == "low"


def test_resolve_candidates_blank_or_bad_reasoning_none():
    cfg = SimpleNamespace(models=[{"name": "m", "reasoning": "   "}, {"name": "n", "reasoning": 42}])
    cands = resolve_model_candidates(cfg)
    assert cands == [ModelCandidate("m", None), ModelCandidate("n", None)]


def test_resolve_candidates_bad_entries_dropped():
    cfg = SimpleNamespace(models=[42, None, {"reasoning": "low"}, {"name": ""}, "   ", "ok"])
    cands = resolve_model_candidates(cfg)
    assert [c.name for c in cands] == ["ok"]


def test_resolve_candidates_dup_keeps_first():
    cfg = SimpleNamespace(models=["a", {"name": "a", "reasoning": "high"}, "b"])
    cands = resolve_model_candidates(cfg)
    assert [c.name for c in cands] == ["a", "b"]
    assert cands[0].reasoning is None  # 首条 str 条目胜出，默认档位不挂


def test_resolve_candidates_missing_or_non_list():
    assert resolve_model_candidates(SimpleNamespace()) == []
    assert resolve_model_candidates(SimpleNamespace(models="nope")) == []
    assert resolve_model_candidates(SimpleNamespace(models=[])) == []


# ---------------------------------------------------------------- current model


def test_current_model_id_variants():
    assert current_model_id(SimpleNamespace()) is None
    assert current_model_id(SimpleNamespace(_jarvis_model=None)) is None
    assert current_model_id(SimpleNamespace(_jarvis_model=SimpleNamespace())) is None
    assert current_model_id(SimpleNamespace(_jarvis_model=SimpleNamespace(model_name="x "))) == "x"
    both = SimpleNamespace(model="m1", model_name="m2")
    assert current_model_id(SimpleNamespace(_jarvis_model=both)) == "m1"  # model 属性优先


# ---------------------------------------------------------------- live switch


def test_live_switch_real_chatopenai(monkeypatch):
    seen = _patch_harness(monkeypatch)
    model = ChatOpenAI(model="mimo-v2.5", api_key="sk-test")
    agent = SimpleNamespace(_jarvis_model=model)
    ok, notes = live_switch(agent, "glm-5", "high")
    assert ok
    assert notes == []
    assert model.model_name == "glm-5"
    assert model.reasoning_effort == "high"
    assert agent._jarvis_model is model  # 原地切换，零重建
    assert seen == ["glm-5"]


def test_live_switch_missing_ref():
    ok, notes = live_switch(SimpleNamespace(), "glm-5")
    assert not ok
    assert "_jarvis_model" in notes[0]


def test_live_switch_frozen_refuses():
    agent = SimpleNamespace(_jarvis_model=_FrozenModel())
    ok, notes = live_switch(agent, "glm-5")
    assert not ok
    assert "不可变" in notes[0]


def test_live_switch_no_reasoning_attr(monkeypatch):
    _patch_harness(monkeypatch)
    m = SimpleNamespace(model_name="old")
    agent = SimpleNamespace(_jarvis_model=m)
    ok, notes = live_switch(agent, "new", "high")
    assert ok
    assert m.model_name == "new"
    assert any("reasoning" in n for n in notes)  # 档位不支持只记说明不失败


# ---------------------------------------------------------------- rebuild fallback


def _sentinel_ctx():
    return RebuildContext(
        SimpleNamespace(),
        checkpointer=object(),
        store=object(),
        permission_state={},
        mcp_tools=[],
        jump_in_registry=object(),
        profile_spec=object(),
    )


def test_switch_model_rebuild_fallback_shares_refs(monkeypatch):
    ctx = _sentinel_ctx()
    agent = SimpleNamespace(_jarvis_model=_FrozenModel(), _jarvis_rebuild_ctx=ctx)
    built: dict = {}
    monkeypatch.setattr(
        "src.agent._make_model",
        lambda cfg, model_id=None: SimpleNamespace(model_name=model_id, reasoning_effort=None),
    )

    def _fake_build(
        config,
        model=None,
        checkpointer=None,
        store=None,
        permission_state=None,
        mcp_tools=None,
        jump_in_registry=None,
        profile_spec=None,
        background_registry=None,
    ):
        built.update(
            {
                "config": config,
                "model": model,
                "checkpointer": checkpointer,
                "store": store,
                "permission_state": permission_state,
                "mcp_tools": mcp_tools,
                "jump_in_registry": jump_in_registry,
                "profile_spec": profile_spec,
                "background_registry": background_registry,
            }
        )
        return "NEW_AGENT"

    monkeypatch.setattr("src.agent.build_agent", _fake_build)
    _patch_harness(monkeypatch)

    text, new_agent = switch_model(agent, "glm-5", reasoning="low", rebuild_ctx=ctx)
    assert new_agent == "NEW_AGENT"
    assert "live 切换不可用" in text
    assert "glm-5" in text
    assert "low" in text
    assert built["config"] is ctx.config
    assert built["model"].model_name == "glm-5"
    assert built["model"].reasoning_effort == "low"
    for k in ("checkpointer", "store", "permission_state", "mcp_tools", "jump_in_registry", "profile_spec", "background_registry"):
        assert built[k] is getattr(ctx, k), k  # 全引用共享：会话历史与审批状态不丢（#364: 后台注册表同实例透传）


def test_switch_model_rebuild_failure(monkeypatch):
    ctx = _sentinel_ctx()
    agent = SimpleNamespace(_jarvis_model=_FrozenModel())

    def _boom(cfg, model_id=None):
        raise RuntimeError("无此模型")

    monkeypatch.setattr("src.agent._make_model", _boom)
    text, new_agent = switch_model(agent, "glm-5", rebuild_ctx=ctx)
    assert new_agent is None
    assert "模型切换失败" in text
    assert "无此模型" in text


def test_switch_model_live_fail_no_ctx_none():
    agent = SimpleNamespace(_jarvis_model=_FrozenModel())
    assert switch_model(agent, "glm-5") == (None, None)


def test_switch_model_live_success_mutates_in_place(monkeypatch):
    _patch_harness(monkeypatch)
    m = SimpleNamespace(model_name="old", reasoning_effort=None)
    agent = SimpleNamespace(_jarvis_model=m)
    text, new_agent = switch_model(agent, "glm-5", reasoning="medium")
    assert new_agent is None
    assert "live 切换" in text
    assert "medium" in text
    assert m.model_name == "glm-5"
    assert m.reasoning_effort == "medium"


# ---------------------------------------------------------------- /model 命令解析


def test_model_command_no_candidates_listing():
    agent = SimpleNamespace(_jarvis_model=SimpleNamespace(model_name="cur"))
    text, new = model_command(agent, SimpleNamespace(models=[]), "/model")
    assert new is None
    assert "未配置模型候选" in text
    assert "● cur" in text
    assert "/model <名称>" in text


def test_model_command_listing_marks_current_and_tiers():
    cfg = SimpleNamespace(models=["m1", {"name": "m2", "reasoning": "low"}])
    agent = SimpleNamespace(_jarvis_model=SimpleNamespace(model_name="m1"))
    text, _ = model_command(agent, cfg, "/model")
    assert "● m1" in text
    assert "m2（默认档位 low）" in text


def test_model_command_current_not_in_candidates():
    agent = SimpleNamespace(_jarvis_model=SimpleNamespace(model_name="zzz"))
    text, _ = model_command(agent, SimpleNamespace(models=["m1"]), "/model")
    assert "当前模型 zzz 不在候选列表内" in text


def test_model_command_explicit_tier_wins(monkeypatch):
    _patch_harness(monkeypatch)
    cfg = SimpleNamespace(models=[{"name": "m2", "reasoning": "low"}])
    m = SimpleNamespace(model_name="old", reasoning_effort=None)
    agent = SimpleNamespace(_jarvis_model=m)
    text, new = model_command(agent, cfg, "/model m2 high")
    assert "live 切换至" in text
    assert new is None
    assert m.model_name == "m2"
    assert m.reasoning_effort == "high"  # 显式档位压过候选默认档位


def test_model_command_unknown_tier_no_switch(monkeypatch):
    _patch_harness(monkeypatch)
    m = SimpleNamespace(model_name="old", reasoning_effort=None)
    agent = SimpleNamespace(_jarvis_model=m)
    text, new = model_command(agent, SimpleNamespace(models=["m"]), "/model m ultra")
    assert text.startswith("未知档位 ultra")
    assert new is None
    assert m.model_name == "old"  # 未知档位不发起切换


def test_model_command_too_many_args_usage():
    text, new = model_command(SimpleNamespace(), SimpleNamespace(models=["m"]), "/model a b c")
    assert text.startswith("用法")
    assert new is None


def test_model_command_live_fail_no_ctx():
    agent = SimpleNamespace(_jarvis_model=_FrozenModel())
    text, new = model_command(agent, SimpleNamespace(models=["m"]), "/model m")
    assert new is None
    assert "无重建上下文" in text


# ---------------------------------------------------------------- #344: 切换一致性（配置默认档位）


def test_model_command_no_tier_applies_config_default(monkeypatch):
    """AC#344-切换#1：无显式档位且无候选默认 → 应用配置默认 Config.reasoning_effort。"""
    _patch_harness(monkeypatch)
    cfg = SimpleNamespace(models=[], reasoning_effort="high")
    m = SimpleNamespace(model_name="old", reasoning_effort=None)
    agent = SimpleNamespace(_jarvis_model=m)
    text, new = model_command(agent, cfg, "/model glm-5")
    assert new is None
    assert m.reasoning_effort == "high"  # 配置默认挂上（旧行为：保持不挂）
    assert "high" in text


def test_model_command_explicit_tier_beats_config_default(monkeypatch):
    """AC#344-切换#2：切换命令显式档位 > 配置默认。"""
    _patch_harness(monkeypatch)
    cfg = SimpleNamespace(models=[], reasoning_effort="high")
    m = SimpleNamespace(model_name="old", reasoning_effort=None)
    agent = SimpleNamespace(_jarvis_model=m)
    model_command(agent, cfg, "/model glm-5 low")
    assert m.reasoning_effort == "low"


def test_model_command_candidate_default_beats_config_default(monkeypatch):
    """AC#344-切换#3：候选表默认档位 > 配置默认（models 段 reasoning 字段语义不变）。"""
    _patch_harness(monkeypatch)
    cfg = SimpleNamespace(models=[{"name": "m2", "reasoning": "medium"}], reasoning_effort="high")
    m = SimpleNamespace(model_name="old", reasoning_effort=None)
    agent = SimpleNamespace(_jarvis_model=m)
    model_command(agent, cfg, "/model m2")
    assert m.reasoning_effort == "medium"


def test_model_command_cfg_without_attr_keeps_legacy_no_tier(monkeypatch):
    """AC#344-切换#4：配置对象无 reasoning_effort 属性（fake/旧装配）→ 不挂档位（旧行为保持）。"""
    _patch_harness(monkeypatch)
    m = SimpleNamespace(model_name="old", reasoning_effort=None)
    agent = SimpleNamespace(_jarvis_model=m)
    model_command(agent, SimpleNamespace(models=[]), "/model glm-5")
    assert m.reasoning_effort is None


def test_model_command_config_default_invalid_value_not_applied(monkeypatch):
    """AC#344-切换#5：配置值非法（值域外）→ fail-safe 不挂档位（config 解析期已 warning）。"""
    _patch_harness(monkeypatch)
    cfg = SimpleNamespace(models=[], reasoning_effort="ultra")
    m = SimpleNamespace(model_name="old", reasoning_effort=None)
    agent = SimpleNamespace(_jarvis_model=m)
    model_command(agent, cfg, "/model glm-5")
    assert m.reasoning_effort is None


# ---------------------------------------------------------------- dispatch /model 分支


def test_dispatch_model_command_swaps_agent_box(monkeypatch):
    from src import commands

    agent = object()
    box = [agent]
    monkeypatch.setattr("src.config.load_config", lambda: SimpleNamespace(models=[]))
    monkeypatch.setattr("src.model_switch.model_command", lambda *a, **k: ("切换成功", "NEW_AGENT"))
    text, new_tid, replay = commands.dispatch_command(agent, "t1", "/model glm-5", agent_box=box)
    assert text == "切换成功"
    assert (new_tid, replay) == (None, None)
    assert box[0] == "NEW_AGENT"  # 重建回落后调用方换引用


def test_dispatch_model_command_no_agent_box(monkeypatch):
    from src import commands

    monkeypatch.setattr("src.config.load_config", lambda: SimpleNamespace(models=[]))
    monkeypatch.setattr("src.model_switch.model_command", lambda *a, **k: ("切换成功", "NEW_AGENT"))
    text, new_tid, replay = commands.dispatch_command(object(), "t1", "/model glm-5")
    assert text == "切换成功"
    assert (new_tid, replay) == (None, None)


def test_dispatch_model_command_config_error(monkeypatch):
    from src import commands

    def _boom():
        raise OSError("jarvis.json 读不到")

    monkeypatch.setattr("src.config.load_config", _boom)
    text, new_tid, replay = commands.dispatch_command(object(), "t1", "/model")
    assert "读取配置失败" in text
    assert "jarvis.json 读不到" in text
    assert (new_tid, replay) == (None, None)
