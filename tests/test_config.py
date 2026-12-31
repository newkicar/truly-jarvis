"""配置层测试。

Seam: src.config 的公开接口 load_config / 各解析函数。
只测外部行为（输入 → 输出 dataclass），不测内部实现。
"""
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

import pytest

from src.config import (
    PROXY_REVIEW_DEFAULTS,
    PROXY_TIERS_DEFAULTS,
    Config,
    ConfigError,
    load_config,
    parse_env_file,
    parse_env_text,
    resolve_model_small,
    resolve_proxy_review,
    resolve_proxy_tiers,
    save_auto_compaction,
)


def _isolated_jarvis_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """JARVIS_HOME 指向空目录，隔离本机真实 ~/.jarvis 全局配置（测试机器可移槽；gui15 段 _isolated_home 同款纪律）。"""
    home = tmp_path / "jarvis_home"
    home.mkdir()
    monkeypatch.setenv("JARVIS_HOME", str(home))
    return home


def test_parse_env_colon_separated(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text("base_url:https://example.com\napi_key:sk-123\n", encoding="utf-8")
    result = parse_env_file(env_file)
    assert result["BASE_URL"] == "https://example.com"
    assert result["API_KEY"] == "sk-123"


def test_parse_env_equals_separated(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text("BASE_URL=https://example.com\nAPI_KEY=sk-123\n", encoding="utf-8")
    result = parse_env_file(env_file)
    assert result["BASE_URL"] == "https://example.com"
    assert result["API_KEY"] == "sk-123"


def test_parse_env_key_case_insensitive(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text("model_id:deepseek-v4-flash\n", encoding="utf-8")
    result = parse_env_file(env_file)
    assert result["MODEL_ID"] == "deepseek-v4-flash"


def test_parse_env_ignores_comments_and_blank_lines():
    text = "# comment line\n\nbase_url:https://example.com\n"
    result = parse_env_text(text)
    assert result["BASE_URL"] == "https://example.com"
    assert "#" not in [k for k in result]


def test_parse_env_value_with_colons_kept_intact():
    text = "base_url:https://example.com:8080/v1\n"
    result = parse_env_text(text)
    assert result["BASE_URL"] == "https://example.com:8080/v1"


def test_load_config_builds_dataclass(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "base_url:https://opencode.ai/zen/go/v1\n"
        "api_key:sk-test\n"
        "model_id:deepseek-v4-flash\n"
        "tavily_key:tvly-test\n",
        encoding="utf-8",
    )
    json_file = tmp_path / "jarvis.json"
    json_file.write_text(
        json.dumps(
            {
                "model": {
                    "base_url_env": "BASE_URL",
                    "api_key_env": "API_KEY",
                    "model_id_env": "MODEL_ID",
                },
                "obsidian_vault": str(tmp_path / "vault"),
                "memory_dir": "memory",
                "skills": ["skills/"],
                "mcps": {"servers": {}},
                "schedules": [],
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config(env_file=env_file, json_file=json_file)
    assert isinstance(cfg, Config)
    assert cfg.project_root == tmp_path.resolve()
    assert cfg.base_url == "https://opencode.ai/zen/go/v1"
    assert cfg.api_key == "sk-test"
    assert cfg.model_id == "deepseek-v4-flash"
    assert cfg.tavily_key == "tvly-test"


def test_load_config_absolutizes_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolated_jarvis_home(tmp_path, monkeypatch)
    env_file = tmp_path / ".env"
    env_file.write_text("base_url:https://x.com\napi_key:k\nmodel_id:m\ntavily_key:t\n", encoding="utf-8")
    json_file = tmp_path / "jarvis.json"
    vault_rel = tmp_path / "vault"
    json_file.write_text(
        json.dumps(
            {
                "model": {"base_url_env": "BASE_URL", "api_key_env": "API_KEY", "model_id_env": "MODEL_ID"},
                "obsidian_vault": str(vault_rel),
                "memory_dir": "memory",
                "skills": [],
                "mcps": {"servers": {}},
                "schedules": [],
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config(env_file=env_file, json_file=json_file)
    assert Path(cfg.vault_path).is_absolute()


def test_load_config_missing_required_key_raises(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text("base_url:https://x.com\n", encoding="utf-8")
    json_file = tmp_path / "jarvis.json"
    json_file.write_text(
        json.dumps(
            {
                "model": {"base_url_env": "BASE_URL", "api_key_env": "API_KEY", "model_id_env": "MODEL_ID"},
                "obsidian_vault": str(tmp_path / "vault"),
                "memory_dir": "memory",
                "skills": [],
                "mcps": {"servers": {}},
                "schedules": [],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(KeyError):
        load_config(env_file=env_file, json_file=json_file)


def test_load_config_parses_mcps_dict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """mcps 应按 OpenCode 风格 dict（{"servers": {...}}）解析，而非旧 list。"""
    _isolated_jarvis_home(tmp_path, monkeypatch)
    env_file = tmp_path / ".env"
    env_file.write_text("base_url:https://x.com\napi_key:k\nmodel_id:m\ntavily_key:t\n", encoding="utf-8")
    json_file = tmp_path / "jarvis.json"
    json_file.write_text(
        json.dumps(
            {
                "model": {"base_url_env": "BASE_URL", "api_key_env": "API_KEY", "model_id_env": "MODEL_ID"},
                "obsidian_vault": str(tmp_path / "vault"),
                "memory_dir": "memory",
                "skills": [],
                "mcps": {
                    "servers": {
                        "git": {"type": "local", "command": ["uvx", "mcp-server-git"], "enabled": True},
                        "playwright": {"type": "local", "command": ["npx", "@playwright/mcp"], "enabled": False},
                        "api": {"type": "remote", "url": "http://localhost:8000/mcp"},
                    }
                },
                "schedules": [],
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config(env_file=env_file, json_file=json_file)
    servers = cfg.mcps["servers"]
    assert isinstance(servers, dict)
    assert set(servers.keys()) == {"git", "playwright", "api"}
    assert servers["git"]["command"] == ["uvx", "mcp-server-git"]
    assert servers["api"]["url"] == "http://localhost:8000/mcp"


def test_load_config_mcps_inherits_global_defaults(tmp_path: Path):
    """项目未配置 mcps 键时，从全局 ~/.jarvis/jarvis.json 继承默认值。"""
    env_file = tmp_path / ".env"
    env_file.write_text("base_url:https://x.com\napi_key:k\nmodel_id:m\ntavily_key:t\n", encoding="utf-8")
    json_file = tmp_path / "jarvis.json"
    json_file.write_text(
        json.dumps(
            {
                "model": {"base_url_env": "BASE_URL", "api_key_env": "API_KEY", "model_id_env": "MODEL_ID"},
                "obsidian_vault": str(tmp_path / "vault"),
                "memory_dir": "memory",
                "skills": [],
                "schedules": [],
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config(env_file=env_file, json_file=json_file)
    # 全局 ~/.jarvis/jarvis.json 提供 mcps 默认值，项目未覆盖时继承
    assert "servers" in cfg.mcps


def test_load_config_rag_from_json(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text("base_url:https://x.com\napi_key:k\nmodel_id:m\ntavily_key:t\n", encoding="utf-8")
    json_file = tmp_path / "jarvis.json"
    json_file.write_text(
        json.dumps(
            {
                "model": {"base_url_env": "BASE_URL", "api_key_env": "API_KEY", "model_id_env": "MODEL_ID"},
                "obsidian_vault": str(tmp_path / "vault"),
                "memory_dir": "memory",
                "rag": {
                    "ollama_base_url": "http://ollama:11434",
                    "embed_model": "custom-embed",
                },
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config(env_file=env_file, json_file=json_file)
    assert cfg.rag_ollama_base_url == "http://ollama:11434"
    assert cfg.rag_embed_model == "custom-embed"


def test_load_config_tui_from_json(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text("base_url:https://x.com\napi_key:k\nmodel_id:m\ntavily_key:t\n", encoding="utf-8")
    json_file = tmp_path / "jarvis.json"
    json_file.write_text(
        json.dumps(
            {
                "model": {"base_url_env": "BASE_URL", "api_key_env": "API_KEY", "model_id_env": "MODEL_ID"},
                "obsidian_vault": str(tmp_path / "vault"),
                "tui": {"copy_on_select": True},
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config(env_file=env_file, json_file=json_file)
    assert cfg.tui.get("copy_on_select") is True


def _write_min_env(tmp_path: Path) -> Path:
    env_file = tmp_path / ".env"
    env_file.write_text("base_url:https://x.com\napi_key:k\nmodel_id:m\ntavily_key:t\n", encoding="utf-8")
    return env_file


def _write_json(tmp_path: Path, data: dict) -> Path:
    json_file = tmp_path / "jarvis.json"
    base = {"model": {"base_url_env": "BASE_URL", "api_key_env": "API_KEY", "model_id_env": "MODEL_ID"}}
    base.update(data)
    json_file.write_text(json.dumps(base), encoding="utf-8")
    return json_file


def test_load_config_knowledge_base_preferred_over_legacy(tmp_path: Path):
    """knowledge_base 优先于旧键 obsidian_vault。"""
    env_file = _write_min_env(tmp_path)
    json_file = _write_json(
        tmp_path,
        {
            "obsidian_vault": str(tmp_path / "old-vault"),
            "knowledge_base": str(tmp_path / "new-kb"),
        },
    )
    cfg = load_config(env_file=env_file, json_file=json_file)
    assert cfg.vault_path == (tmp_path / "new-kb").resolve()


def test_load_config_knowledge_base_falls_back_to_obsidian_vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """未写 knowledge_base 时回退 obsidian_vault（兼容家里电脑旧配置）。"""
    _isolated_jarvis_home(tmp_path, monkeypatch)
    env_file = _write_min_env(tmp_path)
    json_file = _write_json(tmp_path, {"obsidian_vault": str(tmp_path / "vault")})
    cfg = load_config(env_file=env_file, json_file=json_file)
    assert cfg.vault_path == (tmp_path / "vault").resolve()


@pytest.mark.parametrize("raw", ["", None])
def test_load_config_empty_knowledge_base_disables_vault(tmp_path: Path, raw):
    """knowledge_base 留空/为 null → vault_path=None（无 /vault/）。"""
    env_file = _write_min_env(tmp_path)
    json_file = _write_json(
        tmp_path,
        {"obsidian_vault": str(tmp_path / "vault"), "knowledge_base": raw},
    )
    cfg = load_config(env_file=env_file, json_file=json_file)
    assert cfg.vault_path is None


def test_load_config_no_kb_keys_vault_optional(tmp_path: Path):
    """两个键都没写也不报错：知识库可选（公司电脑场景）。"""
    env_file = _write_min_env(tmp_path)
    json_file = _write_json(tmp_path, {})
    cfg = load_config(env_file=env_file, json_file=json_file)
    assert cfg.vault_path is None


# ---------------------------------------------------------------------------
# gui15 G1/G2: jarvis.json 项目>全局回落语义 + auto_compaction
# 自建临时目录纪律：本机 pytest tmp_path 基目录被 WinError 5 污染，故不用 tmp_path
# ---------------------------------------------------------------------------


_SEQ = 0


def _fresh_dir() -> Path:
    global _SEQ
    _SEQ += 1
    name = "jarvis_cfg_g1_" + str(os.getpid()) + "_" + str(int(time.time() * 1000)) + "_" + str(_SEQ)
    base = Path(tempfile.gettempdir()) / name
    base.mkdir(parents=True, exist_ok=True)
    return base


def _isolated_home(base: Path):
    """把 JARVIS_HOME 指向自建目录，隔离真实全局配置；返回旧值。"""
    old = os.environ.get("JARVIS_HOME")
    os.environ["JARVIS_HOME"] = str(base / "jh")
    return old


def _restore_home(old):
    if old is None:
        os.environ.pop("JARVIS_HOME", None)
    else:
        os.environ["JARVIS_HOME"] = old


def test_load_config_missing_project_json_falls_back_global():
    """项目 jarvis.json 缺失 → 回落全局+内置默认，不崩（gui15 G1 条目9）。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env_file = _write_min_env(base)
        json_file = base / "jarvis.json"  # 故意不创建
        cfg = load_config(env_file=env_file, json_file=json_file)
        assert isinstance(cfg, Config)
        assert cfg.auto_compaction == 0
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_corrupt_project_json_raises_configerror():
    """项目 jarvis.json 损坏 → ConfigError 且带可操作修复指引（gui15 G1 条目9）。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env_file = _write_min_env(base)
        json_file = _write_json(base, {})
        json_file.write_text("{ this is not valid json", encoding="utf-8")
        with pytest.raises(ConfigError) as exc_info:
            load_config(env_file=env_file, json_file=json_file)
        msg = str(exc_info.value)
        assert "解决" in msg
        assert str(json_file) in msg
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_non_dict_project_json_raises_configerror():
    """项目 jarvis.json 顶层非对象(dict) → ConfigError（gui15 G1 条目9）。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env_file = _write_min_env(base)
        json_file = _write_json(base, {})
        json_file.write_text("[1, 2, 3]", encoding="utf-8")
        with pytest.raises(ConfigError):
            load_config(env_file=env_file, json_file=json_file)
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_auto_compaction_from_json():
    """auto_compaction 正整数 → 启用（gui15 G2 条目8）。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env_file = _write_min_env(base)
        json_file = _write_json(base, {"auto_compaction": 4000})
        cfg = load_config(env_file=env_file, json_file=json_file)
        assert cfg.auto_compaction == 4000
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_auto_compaction_invalid_falls_back_zero():
    """auto_compaction 非整数/负数 → 0（不启用）（gui15 G2 条目8）。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env_file = _write_min_env(base)
        json_file = _write_json(base, {"auto_compaction": "nonsense"})
        cfg = load_config(env_file=env_file, json_file=json_file)
        assert cfg.auto_compaction == 0
        json_file = _write_json(base, {"auto_compaction": -8})
        cfg = load_config(env_file=env_file, json_file=json_file)
        assert cfg.auto_compaction == 0
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_project_overrides_global_auto_compaction():
    """项目级 > 全局级：项目未配继承全局，配置了项目胜出（gui15 G1 条目9）。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        (base / "jh").mkdir(parents=True, exist_ok=True)
        (base / "jh" / "jarvis.json").write_text(json.dumps({"auto_compaction": 999}), encoding="utf-8")
        env_file = _write_min_env(base)
        json_file = _write_json(base, {})
        cfg = load_config(env_file=env_file, json_file=json_file)
        assert cfg.auto_compaction == 999
        json_file = _write_json(base, {"auto_compaction": 4000})
        cfg = load_config(env_file=env_file, json_file=json_file)
        assert cfg.auto_compaction == 4000
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_save_auto_compaction_always_writes_global():
    """即使项目级 jarvis.json 存在，也写全局 JARVIS_HOME/jarvis.json（auto_compaction 全局语义，gui15 G3 写回）"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        project_root = base / "proj"
        project_root.mkdir()
        jf = _write_json(project_root, {"checkpoint_db": "x.sqlite"})
        written = save_auto_compaction(4000)
        expected = base / "jh" / "jarvis.json"
        assert written == expected
        data = json.loads(expected.read_text(encoding="utf-8"))
        assert data["auto_compaction"] == 4000
        # 项目文件未被改动（不再做项目级写入）：_write_json 注入了 model 段，
        # 故只校验「未写入 auto_compaction 且原键保留」，不做全等。
        proj = json.loads(jf.read_text(encoding="utf-8"))
        assert "auto_compaction" not in proj
        assert proj["checkpoint_db"] == "x.sqlite"
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_save_auto_compaction_negative_clamps_zero():
    """负值钳 0，写全局级（与 load_config 解析规则一致，gui15 G3 auto_compaction 写回）"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        written = save_auto_compaction(-7)
        expected = base / "jh" / "jarvis.json"
        assert written == expected
        assert json.loads(expected.read_text(encoding="utf-8"))["auto_compaction"] == 0
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_save_auto_compaction_corrupt_global_file_no_crash():
    """损坏的全局文件不崩：仅写 auto_compaction（gui15 G3 auto_compaction 写回）"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        expected = base / "jh" / "jarvis.json"
        expected.parent.mkdir(parents=True, exist_ok=True)
        expected.write_text("{ broken", encoding="utf-8")
        written = save_auto_compaction(3000)
        assert written == expected
        assert json.loads(expected.read_text(encoding="utf-8")) == {"auto_compaction": 3000}
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)
# ---------------------------------------------------------------------------
# dotdir: context_limit 加载路径默认值与钳制
# （裸 Config() 的 dataclass 默认是 0；load_config 缺键时取 131072，两者语义不同）
# ---------------------------------------------------------------------------


def test_load_config_context_limit_missing_key_defaults_131072():
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.context_limit == 131072
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_context_limit_explicit_zero():
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {"context_limit": 0})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.context_limit == 0
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_context_limit_explicit_value_kept():
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {"context_limit": 131072})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.context_limit == 131072
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_context_limit_non_integer_clamps_zero(caplog):
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {"context_limit": "x"})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.context_limit == 0
        assert "context_limit 非整数" in caplog.text
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_context_limit_negative_clamps_zero():
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {"context_limit": -5})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.context_limit == 0
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


# ---------------------------------------------------------------------------
# #344: model.temperature / model.reasoning_effort 解析（缺省 / 显式 / 坏值回落）
# （context_limit 三态已由上方 dotdir 段覆盖：缺省 131072 / 显式 / 非整数回落 0）
# ---------------------------------------------------------------------------


def test_load_config_temperature_missing_key_defaults_none():
    """#344: 未配置 temperature → None（不传该参数；不再写死 0——行为变更）。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.temperature is None
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_temperature_explicit_values_kept():
    """#344: 显式 float 保留（0.6）；int 归一 float（0 → 0.0 = 恢复旧写法）；数字字符串宽容。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {"model": {"temperature": 0.6}})
        assert load_config(env_file=env, json_file=jf).temperature == 0.6
        jf = _write_json(base, {"model": {"temperature": 0}})
        cfg0 = load_config(env_file=env, json_file=jf)
        assert cfg0.temperature == 0.0  # 恢复旧行为（写死 0）的配置写法
        jf = _write_json(base, {"model": {"temperature": "1.2"}})
        assert load_config(env_file=env, json_file=jf).temperature == 1.2
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_temperature_bad_value_falls_back_none_with_warning(caplog):
    """#344: 坏值（非数值 / 布尔陷阱）→ 回落 None（不传）+ warning，不阻断启动。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {"model": {"temperature": "abc"}})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.temperature is None
        assert "model.temperature" in caplog.text
        jf = _write_json(base, {"model": {"temperature": True}})
        cfg_b = load_config(env_file=env, json_file=jf)
        assert cfg_b.temperature is None  # bool 显式排除（isinstance(True, int) 陷阱）
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_reasoning_effort_missing_key_defaults_high():
    """#344: 未配置 reasoning_effort → high（干活场景默认最高档，不设低）。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.reasoning_effort == "high"
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


@pytest.mark.parametrize("raw,expected", [("low", "low"), ("medium", "medium"), ("high", "high"), (" HIGH ", "high")])
def test_load_config_reasoning_effort_valid_values(raw, expected):
    """#344: 合法值域 low|medium|high 原样保留；大小写/空白归一。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {"model": {"reasoning_effort": raw}})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.reasoning_effort == expected
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_reasoning_effort_bad_value_falls_back_high_with_warning(caplog):
    """#344: 非法值（值域外 / 非字符串）→ 回落 high + warning。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {"model": {"reasoning_effort": "ultra"}})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.reasoning_effort == "high"
        assert "model.reasoning_effort" in caplog.text
        jf = _write_json(base, {"model": {"reasoning_effort": 42}})
        assert load_config(env_file=env, json_file=jf).reasoning_effort == "high"
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)



def test_load_config_proxy_review_missing_section_defaults():
    """#18: 无 proxy 段 → 全默认深拷贝（不别名 PROXY_REVIEW_DEFAULTS）。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.proxy_review == PROXY_REVIEW_DEFAULTS
        assert cfg.proxy_review is not PROXY_REVIEW_DEFAULTS
        assert cfg.proxy_review["breaker"] is not PROXY_REVIEW_DEFAULTS["breaker"]
        # #121 P3: enabled / script_aware 缺省均 True（proxy 总开关关闭时零行为不变量另测）
        assert cfg.proxy_review["enabled"] is True
        assert cfg.proxy_review["script_aware"] is True
        assert cfg.proxy_review["audit_log"] == "~/.jarvis/logs/proxy-review.jsonl"
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_proxy_review_partial_override_breaker_merge():
    """#18: 部分覆盖 → 缺键补默认；breaker 双侧 dict 做 dict 级合并。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(
            base,
            {
                "proxy": {
                    "review": {
                        "enabled": True,
                        "model": "reviewer-x",
                        "breaker": {"deny_streak": 5},
                        "audit_log": "custom.jsonl",
                    }
                }
            },
        )
        cfg = load_config(env_file=env, json_file=jf)
        pr = cfg.proxy_review
        assert pr["enabled"] is True
        assert pr["model"] == "reviewer-x"
        assert pr["audit_log"] == "custom.jsonl"
        assert pr["timeout_s"] == 30
        assert pr["retries"] == 3
        assert pr["reasoning_blind"] is True
        assert pr["policy_extra"] == ""
        assert pr["breaker"] == {"deny_streak": 5, "deny_in_window": 10, "window": 50}
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


@pytest.mark.parametrize("proxy_value", ["not a dict", {"review": "garbage"}])
def test_load_config_proxy_review_non_dict_defaults(proxy_value):
    """#18: proxy / proxy.review 非 dict → 全默认且不别名。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {"proxy": proxy_value})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.proxy_review == PROXY_REVIEW_DEFAULTS
        assert cfg.proxy_review is not PROXY_REVIEW_DEFAULTS
        assert cfg.proxy_review["breaker"] is not PROXY_REVIEW_DEFAULTS["breaker"]
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_resolve_proxy_review_pure_semantics():
    """#18: 纯函数语义——非 dict 入参全默认、未知键保留、可变性隔离、入参不被修改。"""
    for raw in (None, "junk", 42, ["x"]):
        got = resolve_proxy_review(raw)
        assert got == PROXY_REVIEW_DEFAULTS
        assert got is not PROXY_REVIEW_DEFAULTS
        assert got["breaker"] is not PROXY_REVIEW_DEFAULTS["breaker"]
    unknown = resolve_proxy_review({"zzz": 1, "enabled": True})
    assert unknown["zzz"] == 1
    assert unknown["enabled"] is True
    assert unknown["audit_log"] == "~/.jarvis/logs/proxy-review.jsonl"
    got = resolve_proxy_review(None)
    got["enabled"] = True
    got["breaker"]["deny_streak"] = 99
    # #121 P3: 缺省 enabled=True / script_aware=True；copy 隔离不变
    assert PROXY_REVIEW_DEFAULTS["enabled"] is True
    assert PROXY_REVIEW_DEFAULTS["script_aware"] is True
    assert PROXY_REVIEW_DEFAULTS["breaker"]["deny_streak"] == 3
    # #244: 文件工具裁决层缺省翻转
    assert PROXY_REVIEW_DEFAULTS["file_tools"] is True
    raw = {"enabled": True}
    resolve_proxy_review(raw)
    assert raw == {"enabled": True}


def test_resolve_proxy_review_context_aware_default_and_override():
    """#22: context_aware 键缺省 False、可覆盖、非 dict 入参仍 False。"""
    assert resolve_proxy_review({})["context_aware"] is False
    assert resolve_proxy_review({"context_aware": True})["context_aware"] is True
    assert resolve_proxy_review("junk")["context_aware"] is False
    assert PROXY_REVIEW_DEFAULTS["context_aware"] is False

def test_resolve_proxy_tiers_pure_semantics():
    """#121 P2: non-dict raw -> full defaults copy; input never mutated."""
    for raw in (None, "junk", 42, ["x"]):
        got = resolve_proxy_tiers(raw)
        assert got == PROXY_TIERS_DEFAULTS
        assert got is not PROXY_TIERS_DEFAULTS
    got = resolve_proxy_tiers({"T3": "deny"})
    assert got == {"T1": "review", "T2": "review", "T3": "deny", "T4": "deny"}
    assert resolve_proxy_tiers({"T1": 5})["T1"] == "review"
    assert resolve_proxy_tiers({"X1": "allow"})["X1"] == "allow"
    got = resolve_proxy_tiers(None)
    got["T4"] = "allow"
    assert PROXY_TIERS_DEFAULTS["T4"] == "deny"
    raw = {"T1": "allow"}
    resolve_proxy_tiers(raw)
    assert raw == {"T1": "allow"}


def test_load_config_proxy_tiers():
    """#121 P2: jarvis.json proxy.tiers -> cfg.proxy_tiers, partial merge."""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {"proxy": {"tiers": {"T3": "deny"}}})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.proxy_tiers == {
            "T1": "review",
            "T2": "review",
            "T3": "deny",
            "T4": "deny",
        }
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_proxy_tiers_missing_defaults():
    """#121 P2: no proxy section -> defaults, not the module-level dict."""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.proxy_tiers == PROXY_TIERS_DEFAULTS
        assert cfg.proxy_tiers is not PROXY_TIERS_DEFAULTS
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_execution_auto_compact_defaults():
    """#32: 无 execution 段 → auto_compact_on_overflow=True / auto_compact_max_attempts=1。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.execution_auto_compact_on_overflow is True
        assert cfg.execution_auto_compact_max_attempts == 1
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_execution_auto_compact_explicit_values():
    """#32: 显式 false / 3 生效。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(
            base,
            {"execution": {"auto_compact_on_overflow": False, "auto_compact_max_attempts": 3}},
        )
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.execution_auto_compact_on_overflow is False
        assert cfg.execution_auto_compact_max_attempts == 3
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_execution_auto_compact_clamp_and_fallback(caplog):
    """#32: 越界 clamp（100→10、-5→0）；非整/非布尔回落默认并告警。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(
            base,
            {"execution": {"auto_compact_on_overflow": "yes", "auto_compact_max_attempts": 100}},
        )
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.execution_auto_compact_on_overflow is True
        assert cfg.execution_auto_compact_max_attempts == 10

        jf = _write_json(
            base,
            {"execution": {"auto_compact_on_overflow": 1, "auto_compact_max_attempts": "abc"}},
        )
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.execution_auto_compact_on_overflow is True
        assert cfg.execution_auto_compact_max_attempts == 1

        jf = _write_json(base, {"execution": {"auto_compact_max_attempts": -5}})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.execution_auto_compact_max_attempts == 0
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_pricing_missing_key_defaults_empty():
    """#109: 无 pricing 段 → cfg.pricing == {}（成本行不显示）。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.pricing == {}
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_pricing_passthrough_dict():
    """#109: pricing dict 原样透传（per-model 或 flat 均保留）。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {"pricing": {"mimo": {"input": 1.0, "output": 4.0}, "input": 2.0, "output": 8.0}})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.pricing == {"mimo": {"input": 1.0, "output": 4.0}, "input": 2.0, "output": 8.0}
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_pricing_non_dict_defaults_empty():
    """#109: pricing 非 dict → 归一 {}（不崩）。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {"pricing": "oops"})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.pricing == {}
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


# ---------------------------------------------------------------- #160: mcp_enabled 解析
def test_load_config_mcp_enabled_true():
    """#160: mcp_enabled=true 显式配置 → cfg.mcp_enabled is True。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {"mcp_enabled": True})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.mcp_enabled is True
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_mcp_enabled_false():
    """#160: mcp_enabled=false → GUI 双击 exe 不注入 MCP 工具（配置驱动关闭）。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {"mcp_enabled": False})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.mcp_enabled is False
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_mcp_enabled_missing_defaults_true():
    """#160: 键缺省 → True（配了 servers 即生效；GLOBAL_DEFAULTS 同款缺省）。"""
    from src.config import GLOBAL_DEFAULTS

    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        assert GLOBAL_DEFAULTS["mcp_enabled"] is True
        env = _write_min_env(base)
        jf = _write_json(base, {})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.mcp_enabled is True
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


def test_load_config_mcp_enabled_non_bool_falls_back_true():
    """#160: 非布尔值（字符串）→ fail-soft 回落 True，不崩。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {"mcp_enabled": "yes"})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.mcp_enabled is True
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)


# ---------------------------------------------------------------------------
# #363: model.small 杂务小模型解析（resolve_model_small 纯函数 + load_config 接线）
# ---------------------------------------------------------------------------


def test_resolve_model_small_unset_returns_empty():
    """#363 AC④: 未配置（None）→ {}（缺省合法，杂务照走主模型）。"""
    assert resolve_model_small(None) == {}


def test_resolve_model_small_non_dict_warns_empty(caplog):
    """#363: 非 dict（如裸字符串）→ warning + {}（坏值不阻断启动）。"""
    import logging

    with caplog.at_level(logging.WARNING):
        assert resolve_model_small("small-x") == {}
    assert any("model.small" in r.getMessage() for r in caplog.records)


def test_resolve_model_small_full_object():
    """#363: 完整对象 → 三键齐；model_id strip、reasoning_effort 大小写归一。"""
    out = resolve_model_small({"model_id": " s ", "temperature": 0.3, "reasoning_effort": "MEDIUM"})
    assert out == {"model_id": "s", "temperature": 0.3, "reasoning_effort": "medium"}


def test_resolve_model_small_defaults_temperature_none_effort_low():
    """#363: 只给 model_id → temperature None（不传该参数）、reasoning_effort 缺省 low。"""
    out = resolve_model_small({"model_id": "s"})
    assert out == {"model_id": "s", "temperature": None, "reasoning_effort": "low"}


def test_resolve_model_small_temperature_bad_values():
    """#363: temperature 同 #344 语义——bool 排除、非数值 → None；int 归一 float；数字字符串宽容。"""
    assert resolve_model_small({"model_id": "s", "temperature": True})["temperature"] is None
    assert resolve_model_small({"model_id": "s", "temperature": "abc"})["temperature"] is None
    assert resolve_model_small({"model_id": "s", "temperature": 1})["temperature"] == 1.0
    assert resolve_model_small({"model_id": "s", "temperature": "0.7"})["temperature"] == 0.7


def test_resolve_model_small_bad_effort_falls_back_low(caplog):
    """#363: reasoning_effort 非法（值域外/非字符串）→ 回落 low + warning。"""
    import logging

    with caplog.at_level(logging.WARNING):
        assert resolve_model_small({"model_id": "s", "reasoning_effort": "ultra"})["reasoning_effort"] == "low"
        assert resolve_model_small({"model_id": "s", "reasoning_effort": 123})["reasoning_effort"] == "low"
    assert sum(1 for r in caplog.records if "reasoning_effort" in r.getMessage()) >= 2


def test_resolve_model_small_missing_or_empty_model_id(caplog):
    """#363: model_id 缺失/空白 → warning + {}（杂务走主模型）。"""
    import logging

    with caplog.at_level(logging.WARNING):
        assert resolve_model_small({}) == {}
        assert resolve_model_small({"model_id": "   "}) == {}
    assert sum(1 for r in caplog.records if "model_id" in r.getMessage()) >= 2


def test_load_config_model_small_wiring():
    """#363: jarvis.json model.small → cfg.model_small；未配置 → {}（AC④）。"""
    base = _fresh_dir()
    old = _isolated_home(base)
    try:
        env = _write_min_env(base)
        jf = _write_json(base, {"model": {"small": {"model_id": "s", "temperature": 0.2}}})
        cfg = load_config(env_file=env, json_file=jf)
        assert cfg.model_small["model_id"] == "s"
        assert cfg.model_small["temperature"] == 0.2
        assert cfg.model_small["reasoning_effort"] == "low"  # 缺省 low
        jf2 = _write_json(base, {})
        cfg2 = load_config(env_file=env, json_file=jf2)
        assert cfg2.model_small == {}  # 未配置 = 空 dict（旧行为）
    finally:
        _restore_home(old)
        shutil.rmtree(base, ignore_errors=True)
