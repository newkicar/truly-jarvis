"""#227 启动 ConfigError 简明诊断回归测试。

纪律（同 test_config.py gui15 段 / test_main_init_cli.py）：本机 pytest 临时目录被
WinError 5 中毒，禁用 tmp_path / tempfile.mkdtemp → tempfile.gettempdir() 下
os.makedirs 自建 + monkeypatch 环境隔离 + finally rmtree。
"""
import os
import shutil
import tempfile
import time
from pathlib import Path

import pytest

from src import main as main_mod

_SEQ = 0

# 损坏 jarvis.json：32 字符、缺闭合 } → JSONDecodeError 第 1 行第 33 列
# ("Expecting ',' delimiter")；sk-secret-TESTXYZ 用于敏感值保护断言（不得出现在 stderr）
_CORRUPT_JSON = '{ "api_key": "sk-secret-TESTXYZ"'
_SECRET = "sk-secret-TESTXYZ"


def _fresh_base() -> Path:
    global _SEQ
    _SEQ += 1
    name = "jarvis_227_" + str(os.getpid()) + "_" + str(int(time.time() * 1000)) + "_" + str(_SEQ)
    base = Path(tempfile.gettempdir()) / name
    os.makedirs(base / "jh", exist_ok=True)
    os.makedirs(base / "proj", exist_ok=True)
    return base


def _write_min_env(proj: Path) -> Path:
    """REQUIRED_ENV_KEYS 四键齐备 → 必需键检查先放行，走到 jarvis.json 解析阶段。"""
    env = proj / ".env"
    env.write_text(
        "BASE_URL=https://x.com\nAPI_KEY=k\nMODEL_ID=m\nTAVILY_KEY=t\n",
        encoding="utf-8",
    )
    return env


def test_corrupt_jarvis_json_startup_diagnostic(capsys, monkeypatch):
    """#227：损坏项目 jarvis.json 的启动行为（五个子场景，一次隔离环境）。"""
    base = _fresh_base()
    proj = base / "proj"
    json_file = proj / "jarvis.json"
    monkeypatch.setenv("JARVIS_HOME", str(base / "jh"))
    monkeypatch.setenv("JARVIS_PROJECT_ROOT", str(proj))
    monkeypatch.delenv("JARVIS_DEBUG", raising=False)
    json_file.write_text(_CORRUPT_JSON, encoding="utf-8")
    _write_min_env(proj)
    original_bytes = json_file.read_bytes()
    try:
        # 1) 默认：rc=1 + 简明诊断块（文件/位置/原因/解决），无裸 traceback，无敏感值，文件不动
        rc = main_mod.main(["jarvis", "--cli"])
        _out, err = capsys.readouterr()
        assert rc == 1
        assert str(json_file.resolve()) in err
        assert "第 1 行" in err
        assert "第 33 列" in err
        assert "Expecting" in err
        assert "delimiter" in err
        assert "解决" in err
        assert "Traceback (most recent call last)" not in err
        assert _SECRET not in err
        assert json_file.read_bytes() == original_bytes

        # 2) --debug：追加全量 traceback（ConfigError + cause JSONDecodeError 链）
        rc = main_mod.main(["jarvis", "--cli", "--debug"])
        err = capsys.readouterr().err
        assert rc == 1
        assert "Traceback (most recent call last)" in err
        assert "ConfigError" in err
        assert "JSONDecodeError" in err

        # 3) JARVIS_DEBUG=1（无 --debug）：与 2 同款全量栈
        monkeypatch.setenv("JARVIS_DEBUG", "1")
        rc = main_mod.main(["jarvis", "--cli"])
        err = capsys.readouterr().err
        assert rc == 1
        assert "Traceback (most recent call last)" in err
        assert "JSONDecodeError" in err
        monkeypatch.delenv("JARVIS_DEBUG", raising=False)

        # 4) 顶层非对象（list）→ not-dict 诊断：顶层类型 + 「当前 list」，无 traceback
        json_file.write_text("[1, 2, 3]", encoding="utf-8")
        rc = main_mod.main(["jarvis", "--cli"])
        err = capsys.readouterr().err
        assert rc == 1
        assert "顶层" in err
        assert "当前 list" in err
        assert "Traceback (most recent call last)" not in err

        # 5) 非 ConfigError 不吞：RuntimeError 原样冒泡
        def _boom(*_a, **_kw):
            raise RuntimeError("boom")

        monkeypatch.setattr(main_mod, "load_config", _boom)
        with pytest.raises(RuntimeError, match="boom"):
            main_mod.main(["jarvis", "--cli"])
    finally:
        shutil.rmtree(base, ignore_errors=True)
