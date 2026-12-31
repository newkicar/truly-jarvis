"""#194: 自动压缩层去重回归——主代理栈恒为单层 SummarizationMiddleware。

背景（#191 事故放大面）：JARVIS 曾无条件注入 KeepFirstCompactionMiddleware，
上游子类名回落（"KeepFirstCompactionMiddleware"）与主代理 base 栈原生层名
（"SummarizationMiddleware"）不匹配 → deepagents _apply_custom_middleware
append 而非替换 → 双层自动压缩并存。

修复契约（本文件钉住）：
1) KeepFirstCompactionMiddleware.name == "SummarizationMiddleware"（同名即原地替换）；
2) 默认配置（keep_first=0 且 auto_compaction=0）→ 不注入钉头版，
   复用 deepagents 原生层为唯一压缩层（净代码减法）；
3) 非默认配置 → 恰注入 1 个钉头层，merge 后原地替换原生层，
   终栈中名为 "SummarizationMiddleware" 的层恰好 1 个。

全内存 fake + create_deep_agent 捕获桩，不触网；工作目录自建（os.makedirs）并清理，
不用 tmp_path / tempfile.mkdtemp（pytest 基 temp 目录 WinError 5 中毒纪律）。
"""

import dataclasses
import os
import shutil
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from deepagents.graph import _apply_custom_middleware
from deepagents.middleware.summarization import create_summarization_middleware
from langchain_openai import ChatOpenAI

from src.agent import build_agent
from src.context_compaction import (
    KeepFirstCompactionMiddleware,
    build_compaction_middleware,
)
from tests.conftest import make_fake_config, stub_subagent_capture

# 钉住上游 merge 机制（#194 修复语义直接依赖它：同名 → 原地替换）。
# 上游若重构该私有函数，此 import 失败 = 机制契约已变，须人工重审。


def _fake_model():
    return ChatOpenAI(base_url="https://fake/v1", api_key="sk", model="m")


class _FakeBackend:
    def download_files(self, *a, **k):
        return []

    def write(self, *a, **k):
        return SimpleNamespace(error=None)

    def edit(self, *a, **k):
        return SimpleNamespace(error=None)

    async def adownload_files(self, *a, **k):
        return []

    async def awrite(self, *a, **k):
        return SimpleNamespace(error=None)

    async def aedit(self, *a, **k):
        return SimpleNamespace(error=None)


class _Named:
    """带固定 .name 的桩中间件，模拟 base 栈其它层。"""

    def __init__(self, name):
        self.name = name


@pytest.fixture()
def workdir():
    """自建工作目录（pid + uuid 唯一命名，用完即删；不走 pytest 基 temp）。"""
    base = os.path.join(tempfile.gettempdir(), f"jarvis194-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    os.makedirs(base, exist_ok=False)
    yield Path(base)
    shutil.rmtree(base, ignore_errors=True)


def _patched_build_agent(monkeypatch, config):
    """跑真实 build_agent 装配，仅把 create_deep_agent 换成捕获桩（#364: 同时经 stub_subagent_capture 捕获缝）。"""
    captured = {}

    def _stub(**kwargs):
        captured["middleware"] = list(kwargs.get("middleware") or [])
        return SimpleNamespace()

    monkeypatch.setattr("src.agent.create_deep_agent", _stub)
    stub_subagent_capture(monkeypatch)
    build_agent(config)
    return captured["middleware"]


# ---- 契约 1：name 同名（原地替换机制的前提）
def test_name_matches_native_layer():
    keep = build_compaction_middleware(_fake_model(), _FakeBackend(), keep_first=1)
    native = create_summarization_middleware(_fake_model(), _FakeBackend())
    assert keep.name == "SummarizationMiddleware"
    assert native.name == "SummarizationMiddleware"
    assert keep.name == native.name


# ---- 契约 3（机制层）：钉头层 merge 进 base 栈 = 替换而非追加
def test_merge_replaces_native_in_place():
    model = _fake_model()
    base = [_Named("FilesystemMiddleware"), create_summarization_middleware(model, _FakeBackend())]
    keep = build_compaction_middleware(model, _FakeBackend(), keep_first=1)
    merged = _apply_custom_middleware(base, [keep], core_names={m.name for m in base})
    named = [m for m in merged if m.name == "SummarizationMiddleware"]
    assert len(named) == 1
    assert named[0] is keep
    assert len(merged) == len(base)  # 层数不变 = 原地替换


# ---- 契约 2：默认配置不注入钉头层（原生层为唯一压缩层）
def test_default_config_injects_no_keep_first(monkeypatch, workdir):
    monkeypatch.setenv("JARVIS_HOME", os.path.join(str(workdir), "jh"))
    cfg = make_fake_config(workdir)
    assert cfg.keep_first_messages == 0 and cfg.auto_compaction == 0
    mws = _patched_build_agent(monkeypatch, cfg)
    assert not any(isinstance(m, KeepFirstCompactionMiddleware) for m in mws)


# ---- 契约 3：keep_first>0 恰好注入 1 个钉头层（替换语义）
def test_keep_first_injects_single_replacement(monkeypatch, workdir):
    monkeypatch.setenv("JARVIS_HOME", os.path.join(str(workdir), "jh"))
    cfg = dataclasses.replace(make_fake_config(workdir), keep_first_messages=1)
    mws = _patched_build_agent(monkeypatch, cfg)
    keeps = [m for m in mws if isinstance(m, KeepFirstCompactionMiddleware)]
    assert len(keeps) == 1
    assert keeps[0].name == "SummarizationMiddleware"
    assert keeps[0].keep_first == 1


# ---- 契约 3：auto_compaction>0 同路径
def test_auto_compaction_injects_single_replacement(monkeypatch, workdir):
    monkeypatch.setenv("JARVIS_HOME", os.path.join(str(workdir), "jh"))
    cfg = dataclasses.replace(make_fake_config(workdir), auto_compaction=50000)
    mws = _patched_build_agent(monkeypatch, cfg)
    keeps = [m for m in mws if isinstance(m, KeepFirstCompactionMiddleware)]
    assert len(keeps) == 1
    assert keeps[0].name == "SummarizationMiddleware"
