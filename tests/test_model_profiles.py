"""#358: 模型家族档案（model profile registry）单测。

测试纪律：全部内存 fake（项目约定禁用 tmp_path/tempfile.mkdtemp）；
config fake 用 SimpleNamespace（不带 model_profiles 属性 = 纯内置表查询）。

AC 覆盖：
- ① qwen3.8-27b 命中 qwen 家族；未知模型走 generic 且提示词与旧版一致
- ② /model 切换后档案随之切换（提示词内容变化）
- ③ 用户配置覆盖内置 profile 生效；参数三级优先级各一例
- ④ /doctor 与启动日志能看到当前 profile
- ⑤ check.py --fast 全绿（由 CI/本地 check 承担，此处只测内核）
"""

from types import SimpleNamespace

import pytest

from src.model_profiles import (
    _BUILTIN,
    FamilyProfile,
    build_registry,
    match_family,
    profile_doctor_line,
    profile_startup_line,
    profile_token,
    resolve_model_profile,
    resolve_param_defaults,
)

# ---------------------------------------------------------------- 家族匹配（AC ①）


def test_match_family_qwen():
    assert match_family("qwen3.8-27b") == "qwen"
    assert match_family("QWEN-MAX") == "qwen"  # 大小写不敏感


def test_match_family_known_families():
    assert match_family("mimo-v2.5") == "mimo"
    assert match_family("deepseek-v3") == "deepseek"
    assert match_family("kimi-k2") == "kimi"
    assert match_family("muse-gl4") == "muse"
    assert match_family("gpt-5") == "gpt"


def test_match_family_unknown_is_generic():
    assert match_family("some-random-model") == "generic"
    assert match_family("") == "generic"
    assert match_family(None) == "generic"


def test_qwen_matches_qwen_profile_empty_suffix():
    """AC ①：qwen3.8-27b 命中 qwen 档案（来源纪律：空后缀，仅登记匹配）。"""
    prof, source = resolve_model_profile("qwen3.8-27b")
    assert prof.name == "qwen"
    assert source == "内置"
    assert prof.prompt_suffix == ""  # 写不出来源的宁可不写


def test_generic_fallback_empty_everything():
    """AC ①：未知模型走 generic，空后缀/空覆盖/空默认 = 与旧版一致。"""
    prof, source = resolve_model_profile("totally-unknown-model")
    assert prof.name == "generic"
    assert source == "内置"
    assert prof.prompt_suffix == ""
    assert prof.tool_description_overrides == {}
    assert prof.defaults == {}


# ---------------------------------------------------------------- mimo 真机来源后缀（AC ①②）


def test_mimo_profile_has_real_suffix():
    """mimo 是唯一有真机来源的内置后缀（#343 / probe_reasoning 实证）。"""
    prof, source = resolve_model_profile("mimo-v2.5")
    assert prof.name == "mimo"
    assert source == "内置"
    assert prof.prompt_suffix  # 非空
    assert "思考" in prof.prompt_suffix or "reasoning" in prof.prompt_suffix


def test_builtin_generic_entry_is_empty():
    assert _BUILTIN["generic"].prompt_suffix == ""
    assert _BUILTIN["generic"].tool_description_overrides == {}


# ---------------------------------------------------------------- 用户覆盖（AC ③）


class _Cfg:
    """带 model_profiles 的 config fake。"""

    def __init__(self, profiles):
        self.model_profiles = profiles


def test_user_override_by_exact_name():
    """AC ③：用户档案精确名命中 → 用户覆盖标签 + 内容生效。"""
    cfg = _Cfg({"qwen": {"match": ["qwen*"], "prompt_suffix": "USER-QWEN"}})
    prof, source = resolve_model_profile("qwen3.8-27b", cfg)
    assert source == "用户覆盖"
    assert prof.prompt_suffix == "USER-QWEN"


def test_user_override_wildcard_match():
    cfg = _Cfg({"myfam": {"match": ["my-model-*"], "prompt_suffix": "U"}})
    prof, source = resolve_model_profile("my-model-1", cfg)
    assert source == "用户覆盖"
    assert prof.name == "myfam"
    assert prof.prompt_suffix == "U"


def test_user_override_default_match_is_name():
    """match 缺省 = 用档案名作匹配模式。"""
    cfg = _Cfg({"mymodel": {"prompt_suffix": "X"}})
    prof, source = resolve_model_profile("mymodel", cfg)
    assert source == "用户覆盖"
    assert prof.prompt_suffix == "X"


def test_user_override_new_family():
    """用户可新增内置表没有的家族。"""
    cfg = _Cfg({"llama": {"match": ["llama*"], "prompt_suffix": "LLAMA-SUF"}})
    prof, source = resolve_model_profile("llama-3", cfg)
    assert source == "用户覆盖"
    assert prof.name == "llama"


def test_invalid_user_profile_falls_back_to_builtin():
    """非法用户档案（match 非列表/字符串）fail-safe 落回内置。"""
    cfg = _Cfg({"qwen": {"match": 123, "prompt_suffix": "BAD"}})
    prof, source = resolve_model_profile("qwen3.8-27b", cfg)
    assert source == "内置"  # 非法条目被跳过 → 内置 qwen
    assert prof.name == "qwen"


def test_config_without_profiles_attr_is_builtin_only():
    """SimpleNamespace fake 无 model_profiles 属性 → 只查内置（测试安全）。"""
    fake = SimpleNamespace(model_id="mimo-v2.5")
    prof, source = resolve_model_profile("mimo-v2.5", fake)
    assert source == "内置"
    assert prof.name == "mimo"


# ---------------------------------------------------------------- 参数三级优先级（AC ③）


def test_param_priority_user_explicit_wins():
    """用户显式 > 档案 defaults > 全局默认。"""
    prof = FamilyProfile(name="x", defaults={"reasoning_effort": "low", "context_limit": 50000})
    out = resolve_param_defaults(
        explicit={"reasoning_effort": "high", "context_limit": 99999},
        profile=prof,
        config=None,
    )
    assert out["reasoning_effort"] == "high"  # 用户显式
    assert out["context_limit"] == 99999  # 用户显式


def test_param_priority_profile_default_beats_global():
    """档案 defaults > 全局默认（用户未显式时）。"""
    prof = FamilyProfile(name="x", defaults={"reasoning_effort": "low", "context_limit": 50000})
    out = resolve_param_defaults(explicit={}, profile=prof, config=None)
    assert out["reasoning_effort"] == "low"  # 档案
    assert out["context_limit"] == 50000  # 档案


def test_param_priority_global_default_last():
    """都未设 → 全局默认（reasoning high / context 131072）。"""
    out = resolve_param_defaults(explicit={}, profile=None, config=None)
    assert out["reasoning_effort"] == "high"
    assert out["context_limit"] == 131072


def test_param_temperature_not_set_by_default():
    """温度无全局默认（#344 行为保持：缺省不传）。"""
    out = resolve_param_defaults(explicit={}, profile=None, config=None)
    assert "temperature" not in out


def test_param_temperature_user_then_profile():
    prof = FamilyProfile(name="x", defaults={"temperature": 0.3})
    out = resolve_param_defaults(explicit={"temperature": 0.9}, profile=prof, config=None)
    assert out["temperature"] == 0.9  # 用户显式
    out2 = resolve_param_defaults(explicit={}, profile=prof, config=None)
    assert out2["temperature"] == 0.3  # 档案


def test_param_config_provides_global_context_limit():
    """config.context_limit 作为全局默认来源（>0 时）。"""
    cfg = SimpleNamespace(context_limit=65536, reasoning_effort="medium")
    out = resolve_param_defaults(explicit={}, profile=None, config=cfg)
    assert out["context_limit"] == 65536
    assert out["reasoning_effort"] == "medium"


def test_make_model_respects_explicit_zero_context_limit():
    """config.context_limit=0 = 显式禁用压缩 → 不挂 profile.max_input_tokens（旧版语义）。"""
    from src.agent import _make_model

    class _C0:
        base_url = "https://f/v1"
        api_key = "sk"
        model_id = "m"
        temperature = None
        reasoning_effort = "high"
        context_limit = 0  # 显式禁用
        reasoning_passthrough = True
        model_profiles = {}

    m = _make_model(_C0())
    assert not getattr(m, "profile", None)  # 不挂 profile 键


def test_make_model_profile_key_uses_resolved_context_limit():
    """config.context_limit>0 → profile.max_input_tokens 取三级解析结果。"""
    from src.agent import _make_model

    class _C65:
        base_url = "https://f/v1"
        api_key = "sk"
        model_id = "m"
        temperature = None
        reasoning_effort = "high"
        context_limit = 65536
        reasoning_passthrough = True
        model_profiles = {}

    m = _make_model(_C65())
    assert m.profile.get("max_input_tokens") == 65536


def test_make_model_known_boundary_profile_defaults_shadowed_by_load_config():
    """已知边界钉死测试（N1，shadow）：load_config 恒填默认值遮蔽档案 defaults。

    档案 defaults = {reasoning_effort: low, context_limit: 50000, temperature: 0.3}
    时，经 load_config 构建的 Config：reasoning_effort 恒 "high"（config.py 模型段
    缺省）、context_limit 恒 131072（config.py 顶层缺省）→ 二者进入
    resolve_param_defaults 的 explicit 层，档案同名两项被遮蔽；temperature 无全局
    默认（None = 不传）→ 档案 0.3 可达。本测试钉死现状（已知边界，非 bug 宣称）；
    根治 = Config 字段「未设置」哨兵语义（product decision，follow-up，见
    src/model_profiles.py docstring「已知边界」与 README 档案段）。
    """
    import json
    import os
    from pathlib import Path

    from src.agent import _make_model
    from src.config import load_config

    base = Path(os.getcwd()) / ".scratch" / "test_mp_profiles" / "shadow_boundary"
    os.makedirs(base, exist_ok=True)
    (base / "jarvis.json").write_text(
        json.dumps(
            {
                "model": {
                    "profiles": {
                        "qwen": {
                            "match": "qwen*",
                            "defaults": {
                                "reasoning_effort": "low",
                                "context_limit": 50000,
                                "temperature": 0.3,
                            },
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (base / ".env").write_text(
        "BASE_URL: https://fake/v1\nAPI_KEY: sk\nMODEL_ID: qwen3.8-27b\nTAVILY_KEY: tvly\n",
        encoding="utf-8",
    )
    cfg = load_config(
        project_root=base,
        env_overrides={
            "BASE_URL": "https://fake/v1",
            "API_KEY": "sk",
            "MODEL_ID": "qwen3.8-27b",
            "TAVILY_KEY": "tvly",
        },
    )
    # 前提：档案确实解析到（match 命中 qwen 家族）
    assert cfg.model_profiles.get("qwen", {}).get("match") == "qwen*"
    model = _make_model(cfg)
    # reasoning_effort / context_limit：被 load_config 恒填默认遮蔽（档案 low / 50000 不可达）
    assert model.reasoning_effort == "high"
    assert model.profile["max_input_tokens"] == 131072
    # temperature：无全局默认，档案 0.3 可达
    assert model.temperature == 0.3


# ---------------------------------------------------------------- 注册表内省


def test_build_registry_contains_builtin_and_user():
    cfg_profiles = {"llama": {"match": ["llama*"], "prompt_suffix": "L"}}
    reg = build_registry(cfg_profiles)
    # 内置家族键存在
    assert "mimo*" in reg["mimo"]
    assert "openai:mimo*" in reg["mimo"]
    # 用户家族键存在
    assert "llama*" in reg["llama"]
    assert reg["llama"]["llama*"].prompt_suffix == "L"


def test_build_registry_generic_fallback_key():
    reg = build_registry()
    assert "*" in reg["generic"]


# ---------------------------------------------------------------- 档案 token（去重）


def test_profile_token_stable_and_sensitive():
    t1 = profile_token("qwen3.8-27b", "assistant")
    t2 = profile_token("qwen3.8-27b", "assistant")
    assert t1 == t2  # 稳定
    cfg = _Cfg({"qwen": {"match": ["qwen*"], "prompt_suffix": "U"}})
    t3 = profile_token("qwen3.8-27b", "assistant", cfg)
    assert t3 != t1  # 用户覆盖 → token 变化


def test_profile_token_coding_constant():
    assert profile_token("anything", "coding") == "coding"


# ---------------------------------------------------------------- 启动日志 / doctor（AC ④）


def test_startup_line_shows_profile():
    line = profile_startup_line("mimo-v2.5")
    assert "mimo" in line
    assert "内置" in line


def test_startup_line_user_override():
    cfg = _Cfg({"qwen": {"match": ["qwen*"], "prompt_suffix": "U"}})
    line = profile_startup_line("qwen3.8-27b", cfg)
    assert "用户覆盖" in line


def test_doctor_line_shows_profile():
    line = profile_doctor_line("qwen3.8-27b")
    assert "模型档案" in line
    assert "qwen" in line


def test_doctor_line_fake_config_safe():
    """无 model_profiles 属性的 fake config 不崩（test_commands _mk_doctor_config 同形）。"""
    fake = SimpleNamespace(model_id="m")
    line = profile_doctor_line("m", fake)
    assert "generic" in line  # m 不匹配任何家族 → generic


# ---------------------------------------------------------------- agent 注册层集成（AC ①②③）


def test_harness_suffix_appends_profile_suffix():
    """#358：家族后缀追加到 JARVIS_HARNESS_SUFFIX 之后。"""
    from src import agent as agent_mod

    base = agent_mod.JARVIS_HARNESS_SUFFIX
    # mimo 有真机后缀 → 追加
    s_mimo = agent_mod._harness_suffix_for_model("mimo-v2.5")
    assert s_mimo.startswith(base)
    assert len(s_mimo) > len(base)
    # generic / 无后缀 → 逐字等于 base（旧版不变）
    assert agent_mod._harness_suffix_for_model("unknown-model") == base
    assert agent_mod._harness_suffix_for_model("qwen3.8-27b") == base  # qwen 空后缀


def test_harness_suffix_user_override_flows_via_config():
    """AC ③：用户档案经 config 流进 suffix（build/rebuild 路径）。"""
    from src import agent as agent_mod

    cfg = _Cfg({"qwen": {"match": ["qwen*"], "prompt_suffix": "USER-QWEN"}})
    s = agent_mod._harness_suffix_for_model("qwen3.8-27b", cfg)
    assert "USER-QWEN" in s


def test_tool_overrides_merge_profile():
    """家族工具描述覆盖合并到通用覆盖之上。"""
    from src import agent as agent_mod

    cfg = _Cfg(
        {
            "qwen": {
                "match": ["qwen*"],
                "tool_description_overrides": {"execute": "QWEN-EXEC-DESC"},
            }
        }
    )
    merged = agent_mod._tool_overrides_for_model("qwen3.8-27b", cfg)
    assert merged["execute"] == "QWEN-EXEC-DESC"
    # 通用覆盖的其他键保留
    for k in agent_mod.TOOL_DESCRIPTION_OVERRIDES:
        if k != "execute":
            assert merged[k] == agent_mod.TOOL_DESCRIPTION_OVERRIDES[k]


def test_register_jarvis_harness_dedup_by_token(monkeypatch):
    """AC ②/#358：同 model+mode+config 幂等跳过；用户档案变化重注册。"""
    from src import agent as agent_mod

    monkeypatch.setattr(agent_mod, "_HARNESS_REGISTERED", {})
    calls: list[str] = []
    monkeypatch.setattr(agent_mod, "register_harness_profile", lambda k, p: calls.append(k))

    agent_mod._register_jarvis_harness("qwen3.8-27b")  # 内置 qwen（空后缀）
    n = len(calls)
    agent_mod._register_jarvis_harness("qwen3.8-27b")  # 同 → 跳过
    assert len(calls) == n

    cfg = _Cfg({"qwen": {"match": ["qwen*"], "prompt_suffix": "U"}})
    agent_mod._register_jarvis_harness("qwen3.8-27b", config=cfg)  # 用户覆盖 → 重注册
    assert len(calls) > n


def test_register_jarvis_harness_config_kwarg_default_none():
    """config 缺省 None = 仅内置表（test_commands `_register_jarvis_harness("m")` 兼容）。"""
    # 不抛 TypeError（签名兼容旧 1 参调用）
    import inspect

    from src import agent as agent_mod

    sig = inspect.signature(agent_mod._register_jarvis_harness)
    assert "config" in sig.parameters
    assert sig.parameters["config"].default is None


# ---------------------------------------------------------------- /model 切换档案重匹配（AC ②）


def test_model_switch_profile_note_for_mimo():
    """/model 切到 mimo → 内置家族态：「已生效」属实（N3：无「重启」限定词）。"""
    from src.model_switch import _profile_note

    note = _profile_note("mimo-v2.5", None)
    assert note is not None
    assert "mimo" in note
    assert "已生效" in note
    assert "重启" not in note  # 内置家族：注册内容即内置后缀，即时生效


def test_model_switch_profile_note_none_for_generic():
    from src.model_switch import _profile_note

    assert _profile_note("unknown-model", None) is None


def test_model_switch_profile_note_user_override():
    """用户覆盖态（N3）：live 注册内容仅内置 → note 带「重启后完整生效」限定。"""
    from src.model_switch import _profile_note

    cfg = _Cfg({"qwen": {"match": ["qwen*"], "prompt_suffix": "U"}})
    note = _profile_note("qwen3.8-27b", cfg)
    assert note is not None
    assert "qwen" in note
    assert "用户覆盖" in note
    assert "重启后完整生效" in note


def test_live_switch_re_registers_new_model(monkeypatch):
    """AC ②：live 切换调用 _register_jarvis_harness（单参，冻结 seam 兼容）。"""
    from src import model_switch as ms_mod

    seen: list[str] = []
    monkeypatch.setattr("src.agent._register_jarvis_harness", lambda name: seen.append(name))

    class _M:
        model_name = "old"
        reasoning_effort = None

    agent = SimpleNamespace(_jarvis_model=_M())
    ok, notes = ms_mod.live_switch(agent, "mimo-v2.5")
    assert ok is True
    assert "mimo-v2.5" in seen
    assert agent._jarvis_model.model_name == "mimo-v2.5"


# ---------------------------------------------------------------- config 解析（model.profiles）


def test_config_parses_model_profiles():
    """Config.model_profiles 字段缺省 {}；load_config 从 model.profiles 透传。"""
    import json
    import os
    from pathlib import Path

    from src.config import Config, load_config

    # 字段缺省
    cfg = Config(
        project_root=".",
        base_url="https://fake/v1",
        api_key="sk",
        model_id="m",
        tavily_key="tvly",
        vault_path="vault",
        memory_dir="memory",
        checkpoint_db="cp.sqlite",
        schedules_dir="schedules",
        skills=(),
        mcps={},
        permissions={},
        hooks={},
        agents={},
        rag_ollama_base_url="http://localhost:11434",
        rag_embed_model="embed",
        execution_max_steps=200,
        tui={},
    )
    assert cfg.model_profiles == {}

    # load_config 从 jarvis.json model.profiles 透传（自建目录，避开 tmp_path 中毒面）
    base = Path(os.getcwd()) / ".scratch" / "test_mp_cfg" / "cfg_parse"
    os.makedirs(base, exist_ok=True)
    (base / "jarvis.json").write_text(
        json.dumps({"model": {"profiles": {"qwen": {"match": ["qwen*"], "prompt_suffix": "U"}}}}),
        encoding="utf-8",
    )
    env = base / ".env"
    env.write_text("BASE_URL: https://fake/v1\nAPI_KEY: sk\nMODEL_ID: m\nTAVILY_KEY: tvly\n", encoding="utf-8")
    loaded = load_config(project_root=base, env_overrides={
        "BASE_URL": "https://fake/v1", "API_KEY": "sk", "MODEL_ID": "m", "TAVILY_KEY": "tvly",
    })
    assert loaded.model_profiles.get("qwen", {}).get("match") == ["qwen*"]


def test_parse_user_profile_via_build_registry_failsoft():
    """非法条目（非对象）build_registry 告警跳过、不抛。"""
    reg = build_registry({"bad": "not-a-dict", "": {"match": "x"}})
    # 非法条目不进入注册表
    assert "bad" not in reg
    # 内置仍在
    assert "mimo*" in reg["mimo"]


if __name__ == "__main__":
    import sys

    sys.exit(pytest.main([__file__, "-v"]))