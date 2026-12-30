"""#345 第三步：AGENTS.md 体积护栏测试（src/project_paths.py + config 解析）。

AC 指定用例：
- 40KB fake 文件 → 截断 + 标记（截断说明/原路径/read_file 全文）；
- ≤32KB 文件 → 原样不动；
- 配置改动生效（instructions.max_kb 调大 → 40KB 不再截断）；
- 全局 + 项目两级各自独立封顶。

自建目录纪律：不用 tmp_path（宿主 temp 中毒史），目录放 .scratch/ 下、测试后清理。
"""
from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_SCRATCH = _ROOT / ".scratch" / "issue345-test-tmp"

# ≈40KB 中文为主内容（UTF-8 多字节，顺带验证截断边界安全；每句 15 字 ×3 字节）
_BIG_TEXT = "# 大文件\n" + ("规则条目：保持简洁并定期复盘。" * 900)
_SMALL_TEXT = "# 小文件\n- 条目一\n- 条目二\n"


def _make_dir() -> Path:
    d = _SCRATCH / f"ic-{uuid.uuid4().hex[:12]}"
    d.mkdir(parents=True)
    return d


@pytest.fixture()
def workdir():
    _SCRATCH.mkdir(parents=True, exist_ok=True)
    d = _make_dir()
    yield d
    shutil.rmtree(d, ignore_errors=True)


def _assert_truncated(text: str, f: Path, cap_kb: int = 32) -> None:
    assert "截断" in text, "标记须写明已截断"
    assert str(f) in text or f.as_posix() in text, "标记须含原文件路径"
    assert "read_file" in text, "标记须指引 read_file 读全文"
    body = text.split("[⚠ 截断提示", 1)[0]
    # 护栏只封文件正文；段头「### 标签（路径）」不计入（留 256 字节容差）
    assert len(body.encode("utf-8")) <= cap_kb * 1024 + 256


def test_40kb_file_truncated_with_marker(workdir):
    from src.project_paths import load_project_instructions

    root = workdir / "proj"
    root.mkdir()
    agents = root / "AGENTS.md"
    agents.write_text(_BIG_TEXT, encoding="utf-8")
    assert agents.stat().st_size > 32 * 1024  # 前置条件：确实超护栏

    out = load_project_instructions(root)
    _assert_truncated(out, agents)
    # 文件本身不被修改（护栏只截注入，不动内容）
    assert agents.read_text(encoding="utf-8") == _BIG_TEXT


def test_small_file_untouched(workdir):
    from src.project_paths import load_project_instructions

    root = workdir / "proj"
    root.mkdir()
    (root / "AGENTS.md").write_text(_SMALL_TEXT, encoding="utf-8")

    out = load_project_instructions(root)
    assert _SMALL_TEXT.strip() in out
    assert "截断" not in out


def test_config_max_kb_raises_cap(workdir):
    """配置改动生效：max_kb=64 → 40KB 文件原样注入。"""
    from src.project_paths import load_project_instructions

    root = workdir / "proj"
    root.mkdir()
    (root / "AGENTS.md").write_text(_BIG_TEXT, encoding="utf-8")

    out = load_project_instructions(root, max_kb=64)
    assert "截断" not in out
    assert _BIG_TEXT.strip() in out


def test_two_levels_capped_independently(workdir, monkeypatch):
    """全局 + 项目两级各自独立封顶（各含自己的截断标记与路径）。"""
    from src.project_paths import load_project_instructions

    home = workdir / "jh"
    home.mkdir()
    (home / "AGENTS.md").write_text(_BIG_TEXT, encoding="utf-8")
    root = workdir / "proj"
    root.mkdir()
    (root / "AGENTS.md").write_text(_BIG_TEXT, encoding="utf-8")
    monkeypatch.setenv("JARVIS_HOME", str(home))

    out = load_project_instructions(root)
    assert out.count("[⚠ 截断提示") == 2, "两级各截断一次"
    assert str(home / "AGENTS.md") in out
    assert str(root / "AGENTS.md") in out


def test_cap_warns_on_truncation(workdir, caplog):
    """截断时发启动告警（logging.warning）。"""
    import logging

    from src.project_paths import load_project_instructions

    root = workdir / "proj"
    root.mkdir()
    (root / "AGENTS.md").write_text(_BIG_TEXT, encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="src.project_paths"):
        load_project_instructions(root)
    assert any("体积护栏" in r.message for r in caplog.records)


def test_config_instructions_max_kb_parsing(workdir):
    """jarvis.json instructions.max_kb → Config.instructions_max_kb；非法回落 32。"""
    from src.config import load_config

    env_overrides = {"BASE_URL": "https://fake/v1", "API_KEY": "sk", "MODEL_ID": "m", "TAVILY_KEY": "tvly"}
    cfg_path = workdir / "jarvis.json"

    def _load():
        return load_config(
            env_file=workdir / "absent.env", json_file=cfg_path, project_root=workdir, env_overrides=env_overrides
        )

    cfg_path.write_text(json.dumps({"instructions": {"max_kb": 64}}), encoding="utf-8")
    assert _load().instructions_max_kb == 64

    cfg_path.write_text(json.dumps({"instructions": {"max_kb": "abc"}}), encoding="utf-8")
    assert _load().instructions_max_kb == 32

    cfg_path.write_text(json.dumps({"instructions": {"max_kb": 0}}), encoding="utf-8")
    assert _load().instructions_max_kb == 32

    cfg_path.unlink()
    assert _load().instructions_max_kb == 32  # 缺省
