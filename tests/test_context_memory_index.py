"""#345 第二步：memory 索引注入模式测试。

- index 模式（缺省）：build_agent 不向 create_deep_agent 传 memory=（None），
  索引文本（文件名+首行摘要+大小）拼进 system prompt，尾部恰一行读取指引；
  正文（非首行内容）不进 system prompt。
- full 模式（逃生门）：memory= 全文清单原样恢复旧行为，system prompt 无索引段。
- dream/knowledge.md 必须出现在索引中。
- config.memory.inject 解析：index 缺省 / full 可配 / 非法值回落 index。

自建目录纪律：不用 tmp_path（宿主 temp 中毒史），目录放 .scratch/ 下、测试后清理。
"""
from __future__ import annotations

import dataclasses
import json
import shutil
import uuid
from pathlib import Path

import pytest

from src.config import Config
from tests.test_agent import ToolCapableFake

_ROOT = Path(__file__).resolve().parent.parent
_SCRATCH = _ROOT / ".scratch" / "issue345-test-tmp"


def _make_dir() -> Path:
    d = _SCRATCH / f"mi-{uuid.uuid4().hex[:12]}"
    d.mkdir(parents=True)
    return d


@pytest.fixture()
def workdir():
    _SCRATCH.mkdir(parents=True, exist_ok=True)
    d = _make_dir()
    yield d
    shutil.rmtree(d, ignore_errors=True)


def _cfg(root: Path, **overrides) -> Config:
    return dataclasses.replace(
        Config(
            project_root=root,
            base_url="https://fake/v1",
            api_key="sk",
            model_id="m",
            tavily_key="tvly",
            vault_path=None,
            memory_dir=root / "memory",
            checkpoint_db=root / "cp.sqlite",
            schedules_dir=root / "schedules",
            skills=(),
            mcps={},
            permissions={},
            hooks={},
            agents={},
            rag_ollama_base_url="http://localhost:11434",
            rag_embed_model="embed",
            execution_max_steps=200,
            tui={},
        ),
        **overrides,
    )


def _make_three_files(root: Path) -> Config:
    """fake 3 文件记忆目录（AC 指定）：a.md / b.md / c.md + dream/knowledge.md。"""
    cfg = _cfg(root)
    cfg.memory_dir.mkdir(parents=True, exist_ok=True)
    (cfg.memory_dir / "a.md").write_text("# Alpha 标题\na 正文独有内容\n", encoding="utf-8")
    (cfg.memory_dir / "b.md").write_text("# Beta 标题\nb 正文独有内容\n", encoding="utf-8")
    (cfg.memory_dir / "c.md").write_text("# Gamma 标题\nc 正文独有内容\n", encoding="utf-8")
    dream = cfg.memory_dir / "dream"
    dream.mkdir()
    (dream / "knowledge.md").write_text("# 梦境知识\n梦境条目独有内容\n", encoding="utf-8")
    return cfg


# ---------------------------------------------------------------------------
# build_memory_index_text 纯函数
# ---------------------------------------------------------------------------


def test_index_text_lists_files_and_one_guide_line(workdir):
    from src.agent import _collect_memory_files, build_memory_index_text

    cfg = _make_three_files(workdir)
    files = _collect_memory_files(cfg, None)
    assert len(files) == 4  # a/b/c + dream/knowledge.md

    text = build_memory_index_text(cfg, files)
    lines = [ln for ln in text.splitlines() if ln.startswith("- ")]
    assert len(lines) == 4
    joined = "\n".join(lines)
    assert "/memories/a.md" in joined and "Alpha 标题" in joined
    assert "/memories/b.md" in joined and "Beta 标题" in joined
    assert "/memories/c.md" in joined and "Gamma 标题" in joined

    guide_lines = [ln for ln in text.splitlines() if "read_file" in ln]
    assert len(guide_lines) == 1, f"尾部读取指引应恰 1 行: {guide_lines}"
    assert "/memories/" in guide_lines[0]

    # 空清单 → 空串（不注入该段）
    assert build_memory_index_text(cfg, []) == ""


def test_index_text_uses_absolute_path_for_outside_files(workdir):
    from src.agent import build_memory_index_text

    cfg = _make_three_files(workdir)
    outside = workdir / "outside"
    outside.mkdir()
    f = outside / "notes.md"
    f.write_text("# 外部笔记\n内容\n", encoding="utf-8")
    text = build_memory_index_text(cfg, [str(f)])
    assert f.as_posix() in text
    assert "外部笔记" in text


def test_entry_reaches_path_unconverted_on_any_platform(workdir, monkeypatch):
    """#366 跨平台回归：memory 条目必须原样到达 Path，不得做分隔符转换。

    spy agent.Path 构造入参：若重新引入 replace("/", "\\\\")，任何平台
    （含 Windows 开发机）都会看到反斜杠化入参——Linux 上 posix 绝对路径
    变成含反斜杠的相对路径 → 索引读取失败 + 反斜杠污染（PR #366 退回
    根因）；正确实现原样透传条目。覆盖 agent 索引管线 + context_budget
    展示名两条消费路径（共用同一 helper）。
    """
    import src.agent as agent_mod
    import src.context_budget as cb_mod

    cfg = _make_three_files(workdir)
    files = agent_mod._collect_memory_files(cfg, None)

    seen: list = []
    orig_path = agent_mod.Path

    def spy(*args, **kwargs):
        if args:
            seen.append(args[0])
        return orig_path(*args, **kwargs)

    monkeypatch.setattr(agent_mod, "Path", spy)
    agent_mod.build_memory_index_text(cfg, files)
    cb_mod._memory_display_name(cfg, files[0])

    for entry in files:
        assert entry in seen, f"条目未原样到达 Path（疑似分隔符转换污染）: {entry}"


# ---------------------------------------------------------------------------
# build_agent 集成（spy create_deep_agent）
# ---------------------------------------------------------------------------


def _spy_build(cfg, monkeypatch):
    import src.agent as agent_mod
    from src.agent import create_deep_agent

    captured: dict = {}

    def spy(**kwargs):
        captured.update(kwargs)
        return create_deep_agent(**kwargs)

    monkeypatch.setattr(agent_mod, "create_deep_agent", spy)
    agent_mod.build_agent(cfg, model=ToolCapableFake(reply="ok"))
    return captured


def test_index_mode_default_disables_memory_and_injects_index(workdir, monkeypatch):
    """缺省 index：memory=None，system prompt 含索引（4 文件、含 dream），正文不常驻。"""
    cfg = _make_three_files(workdir)
    captured = _spy_build(cfg, monkeypatch)

    assert captured.get("memory") is None
    prompt = captured.get("system_prompt", "")
    assert "长期记忆索引" in prompt
    assert "/memories/a.md" in prompt
    assert "/memories/b.md" in prompt
    assert "/memories/c.md" in prompt
    assert "dream/knowledge.md" in prompt, "dream 知识文件必须在索引中"
    assert "梦境条目独有内容" not in prompt, "正文不应常驻 system prompt"
    assert "a 正文独有内容" not in prompt
    index_section = prompt.split("## 长期记忆索引", 1)[1]
    guide = [ln for ln in index_section.splitlines() if "read_file" in ln]
    assert len(guide) == 1


def test_full_mode_restores_memory_full_injection(workdir, monkeypatch):
    """full 逃生门：memory= 全文清单恢复，system prompt 无索引段。"""
    cfg = _make_three_files(workdir)
    cfg = dataclasses.replace(cfg, memory_inject="full")
    captured = _spy_build(cfg, monkeypatch)

    memory = captured.get("memory")
    assert isinstance(memory, list) and len(memory) == 4
    assert any(str(p).replace("\\", "/").endswith("dream/knowledge.md") for p in memory)
    prompt = captured.get("system_prompt", "")
    assert "长期记忆索引" not in prompt


def test_full_mode_config_parsed_from_json(workdir, monkeypatch):
    """jarvis.json memory.inject=full → Config.memory_inject == full；非法值回落 index。"""
    monkeypatch.setenv("JARVIS_HOME", str(workdir / "jh"))
    env_overrides = {"BASE_URL": "https://fake/v1", "API_KEY": "sk", "MODEL_ID": "m", "TAVILY_KEY": "tvly"}
    cfg_path = workdir / "jarvis.json"
    cfg_path.write_text(
        json.dumps({"memory": {"inject": "full"}}),
        encoding="utf-8",
    )

    from src.config import load_config

    cfg = load_config(env_file=workdir / "absent.env", json_file=cfg_path, project_root=workdir, env_overrides=env_overrides)
    assert cfg.memory_inject == "full"

    cfg_path.write_text(json.dumps({"memory": {"inject": "bogus"}}), encoding="utf-8")
    assert load_config(env_file=workdir / "absent.env", json_file=cfg_path, project_root=workdir, env_overrides=env_overrides).memory_inject == "index"

    cfg_path.unlink()
    assert load_config(env_file=workdir / "absent.env", json_file=cfg_path, project_root=workdir, env_overrides=env_overrides).memory_inject == "index"  # 缺省 index
