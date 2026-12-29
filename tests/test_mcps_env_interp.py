"""#276 MCP ${ENV} 插值 .env 回落测试。

Seam: src.mcps 插值链（_dotenv_fallback / _interpolate_env / _interpolate_config /
_enabled_servers）。.env 路径经 monkeypatch src.mcps.resolve_env_file 注入
.scratch 自建目录（假端点 http://127.0.0.1:9，不可路由；不触真实用户配置）。

纪律：临时文件一律 os.makedirs/Path.mkdir 自建（宿主 temp WinError-5 中毒史，
禁 tmp_path/tempfile.mkdtemp）；键名用 JARVIS_INTERP_* 前缀防与真实环境冲突。
"""
import logging
import os
import uuid
from pathlib import Path

import pytest

from src import mcps as mcps_mod
from src.mcps import (
    _dotenv_fallback,
    _enabled_servers,
    _interpolate_config,
    _interpolate_env,
)

SCRATCH_ROOT = Path(__file__).resolve().parent.parent / ".scratch" / "mcps-env-interp"


def _make_env_file(content: str) -> Path:
    """在 .scratch 下自建一次性假 .env（唯一文件名，跨测试互不干扰）。"""
    SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
    env_path = SCRATCH_ROOT / f"env-{uuid.uuid4().hex[:12]}"
    env_path.write_text(content, encoding="utf-8")
    return env_path


@pytest.fixture
def interp_env(monkeypatch):
    """注入假 .env 路径并清掉相关键的进程环境（回落/优先两态的干净起点）。"""
    env_path = _make_env_file(
        "JARVIS_INTERP_URL=http://127.0.0.1:9/from-file\n"
        "JARVIS_INTERP_TOKEN=tok-from-file\n"
    )
    monkeypatch.setattr(mcps_mod, "resolve_env_file", lambda root=None: env_path)
    for key in ("JARVIS_INTERP_URL", "JARVIS_INTERP_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    return env_path


class TestDotenvFallback:
    """_dotenv_fallback：.env → 回落映射的读取契约。"""

    def test_parses_env_file(self, interp_env):
        assert _dotenv_fallback() == {
            "JARVIS_INTERP_URL": "http://127.0.0.1:9/from-file",
            "JARVIS_INTERP_TOKEN": "tok-from-file",
        }

    def test_missing_file_returns_empty(self, monkeypatch):
        monkeypatch.setattr(
            mcps_mod,
            "resolve_env_file",
            lambda root=None: SCRATCH_ROOT / "no-such-file.env",
        )
        assert _dotenv_fallback() == {}

    def test_parse_failure_returns_empty_silently(self, monkeypatch, caplog):
        def _boom(_path):
            raise OSError("simulated read failure")

        monkeypatch.setattr(mcps_mod, "parse_env_file", _boom)
        with caplog.at_level(logging.WARNING):
            assert _dotenv_fallback() == {}
        assert caplog.records == []  # 静默回落，不告警不崩


class TestEnvInterpolation:
    """插值链：os.environ 优先、.env 回落、缺键字面量+警告、不污染 os.environ。"""

    def test_dotenv_value_used_when_not_in_environ(self, interp_env):
        # 回落映射显式传入（_enabled_servers 的构建方式）；os.environ 无该键 → 用 .env 值
        out = _interpolate_config(
            {"url": "${JARVIS_INTERP_URL}/mcp"}, _dotenv_fallback()
        )
        assert out == {"url": "http://127.0.0.1:9/from-file/mcp"}

    def test_os_environ_wins_over_dotenv(self, interp_env, monkeypatch):
        monkeypatch.setenv("JARVIS_INTERP_URL", "http://127.0.0.1:9/from-process")
        # 两源同时在场（.env=from-file / 进程=from-process）→ 进程环境胜出
        out = _interpolate_config(
            {"url": "${JARVIS_INTERP_URL}/mcp"}, _dotenv_fallback()
        )
        assert out == {"url": "http://127.0.0.1:9/from-process/mcp"}

    def test_plain_values_untouched(self, interp_env):
        raw = {
            "url": "http://127.0.0.1:9/plain",
            "headers": {"Authorization": "Bearer literal"},
            "note": "普通文本与 $NOT_ENV 形状均不匹配 ${WORD} 语法",
        }
        out = _interpolate_config(raw)
        assert out == raw

    def test_missing_key_kept_literal_and_warns(self, interp_env, caplog):
        missing = "JARVIS_INTERP_DEFINITELY_MISSING_X9"
        with caplog.at_level(logging.WARNING):
            out = _interpolate_config(
                {"url": f"${{{missing}}}/mcp"}, _dotenv_fallback()
            )
        assert out == {"url": f"${{{missing}}}/mcp"}
        messages = [rec.getMessage() for rec in caplog.records]
        assert any(missing in m for m in messages), f"缺键应告警，实际: {messages}"

    def test_direct_interpolate_env_fallback_param(self, interp_env):
        # 显式回落映射参数（不经 .env 文件）同样生效；None = 旧行为仅 os.environ
        assert _interpolate_env("${JARVIS_INTERP_URL}", {"JARVIS_INTERP_URL": "v"}) == "v"
        assert _interpolate_env("${JARVIS_INTERP_TOKEN}") == "${JARVIS_INTERP_TOKEN}"

    def test_does_not_pollute_os_environ(self, interp_env):
        before = set(os.environ)
        _enabled_servers(
            {
                "servers": {
                    "sok": {
                        "type": "remote",
                        "url": "${JARVIS_INTERP_URL}/mcp",
                        "headers": {"Authorization": "Bearer ${JARVIS_INTERP_TOKEN}"},
                    }
                }
            }
        )
        assert set(os.environ) == before
        assert "JARVIS_INTERP_URL" not in os.environ
        assert "JARVIS_INTERP_TOKEN" not in os.environ


class TestEnabledServersWiring:
    """_enabled_servers 接线：sok 场景复刻（#276 验收口径的单元级等价）。"""

    def test_sok_style_url_interpolated_from_dotenv(self, interp_env):
        servers = _enabled_servers(
            {
                "servers": {
                    "sok": {
                        "type": "remote",
                        "url": "${JARVIS_INTERP_URL}/mcp",
                        "enabled": True,
                    }
                }
            }
        )
        assert servers["sok"]["url"] == "http://127.0.0.1:9/from-file/mcp"

    def test_env_and_headers_values_interpolated(self, interp_env):
        servers = _enabled_servers(
            {
                "servers": {
                    "demo": {
                        "type": "local",
                        "command": ["python", "server.py"],
                        "env": {"API_TOKEN": "${JARVIS_INTERP_TOKEN}"},
                        "headers": {"X-Token": "${JARVIS_INTERP_TOKEN}"},
                    }
                }
            }
        )
        assert servers["demo"]["env"] == {"API_TOKEN": "tok-from-file"}
        assert servers["demo"]["headers"] == {"X-Token": "tok-from-file"}


class TestListInterpolation:
    """#285：list 元素内 ${ENV} 插值（此前 list 原样透传、缺键无告警）。"""

    def test_list_elements_interpolated(self, interp_env, monkeypatch):
        # OpenCode 风格 command list：元素内 ${ENV} 必须被替换
        monkeypatch.setenv("JARVIS_INTERP_PKG", "pkg-from-process")
        out = _interpolate_config(
            {"command": ["uvx", "--with", "${JARVIS_INTERP_PKG}", "mcp-server"]},
            _dotenv_fallback(),
        )
        assert out == {
            "command": ["uvx", "--with", "pkg-from-process", "mcp-server"]
        }

    def test_nested_dict_list_interpolated(self, interp_env):
        # 嵌套 dict 内的 list 同样递归（.env 回落值生效）
        out = _interpolate_config(
            {"outer": {"command": ["run", "${JARVIS_INTERP_URL}"]}},
            _dotenv_fallback(),
        )
        assert out == {"outer": {"command": ["run", "http://127.0.0.1:9/from-file"]}}

    def test_missing_key_in_list_kept_literal_and_warns(self, interp_env, caplog):
        # 缺键告警与 dict 路径一致（#285：不再静默）
        missing = "JARVIS_INTERP_DEFINITELY_MISSING_X9"
        with caplog.at_level(logging.WARNING):
            out = _interpolate_config(
                {"command": [f"${{{missing}}}", "x"]}, _dotenv_fallback()
            )
        assert out == {"command": [f"${{{missing}}}", "x"]}
        messages = [rec.getMessage() for rec in caplog.records]
        assert any(missing in m for m in messages), f"list 内缺键应告警，实际: {messages}"

    def test_non_string_list_elements_untouched(self, interp_env):
        # 非字符串元素（数字/布尔/null）原样保留，不被 str() 化
        raw = {"args": [1, 2.5, True, None]}
        assert _interpolate_config(raw) == raw

    def test_command_list_interpolated_via_enabled_servers(self, interp_env):
        # 接线层：_enabled_servers 输出的 command list 已插值（#278 缓存键随之感知环境变化）
        servers = _enabled_servers(
            {
                "servers": {
                    "demo": {
                        "type": "local",
                        "command": [
                            "uvx",
                            "--with",
                            "${JARVIS_INTERP_TOKEN}",
                            "mcp-server",
                        ],
                    }
                }
            }
        )
        assert servers["demo"]["command"] == [
            "uvx",
            "--with",
            "tok-from-file",
            "mcp-server",
        ]
