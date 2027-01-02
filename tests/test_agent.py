"""主代理组装测试。

Seam: src.agent.build_agent（输入 config → 输出可调用的 deep agent）。
用自定义 fake 模型（支持 bind_tools）模拟模型，不触网、不碰真 vault，
验证组装成功且 invoke 能返回消息。
"""
import dataclasses
import json
import logging
import os
import shutil
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from src import goals as g
from src import jump_in_queue as jq
from src.agent import (
    JARVIS_HARNESS_SUFFIX,
    _goal_execute_failure_watch,
    _goal_no_progress_watch,
    build_agent,
    build_main_prompt,
)
from src.permissions import (
    PROXY_REVIEW_KEY,
    PROXY_REVIEW_MODEL_KEY,
    _action_for_args,
    build_permission_interrupts,
    proxy_on,
)
from src.proxy_reviewer import PROXY_REVIEW_FALLBACK_MODEL_KEY
from src.skill_paths import USER_SKILLS_VPATH
from src.subagents import build_knowledge_keeper
from tests.conftest import make_fake_config


class ToolCapableFake(BaseChatModel):
    """支持 bind_tools 的假模型，始终返回固定回复。"""

    reply: str = "我是 JAVIS，你好！"
    bind_tools_calls: int = 0

    def bind_tools(self, tools, **kwargs):
        self.bind_tools_calls += 1
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return ChatResult(
            generations=[ChatGeneration(message=AIMessage(content=self.reply))]
        )

    @property
    def _llm_type(self) -> str:
        return "tool-capable-fake"


def test_build_agent_assembles(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jh"))
    cfg = make_fake_config(tmp_path)
    agent = build_agent(cfg)
    assert agent is not None
    assert callable(getattr(agent, "invoke", None))


def test_build_main_prompt_injects_session_date():
    """会话日期写入 system prompt；问几号应直接用首行。"""
    prompt = build_main_prompt(now=datetime(2026, 8, 20, 12, 0, 0))
    assert "今天是 2026-08-20 星期四。" in prompt
    assert "可直接用本行作答" in prompt
    assert "12:00" not in prompt
    assert "目标" in prompt
    assert "工作方式" in prompt
    assert "完成标准" in prompt
    assert "停止规则" not in prompt
    assert "Skills" in prompt or "skills" in prompt
    assert "execute" in prompt
    assert "quick_search" in prompt
    assert "JARVIS" in prompt
    assert "muse-spark" not in prompt.lower() or "不要" in prompt
    assert "Harness" in JARVIS_HARNESS_SUFFIX
    assert "简单问题直接回答" not in prompt
    assert "天气" not in prompt
    assert "Reports" in prompt


def test_build_agent_uses_build_main_prompt(tmp_path, monkeypatch):
    """create_deep_agent 收到的 system_prompt 应为 build_main_prompt() 输出。"""
    import src.agent as agent_mod
    from src.agent import create_deep_agent

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jh"))
    cfg = make_fake_config(tmp_path)
    captured = {}

    def spy(**kwargs):
        captured.update(kwargs)
        return create_deep_agent(**kwargs)

    monkeypatch.setattr(agent_mod, "create_deep_agent", spy)
    model = ToolCapableFake(reply="ok")
    build_agent(cfg, model=model)

    assert captured.get("system_prompt") == build_main_prompt(config=cfg)
    assert "工作方式" in captured.get("system_prompt", "")
    tool_names = [t.name for t in captured.get("tools", [])]
    assert "quick_search" in tool_names


def test_build_agent_invoke_returns_message(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jh"))
    cfg = make_fake_config(tmp_path)
    model = ToolCapableFake(reply="我是 JARVIS，你好！")
    agent = build_agent(cfg, model=model)
    result = agent.invoke(
        {"messages": [HumanMessage(content="你好")]},
        config={"configurable": {"thread_id": "t1"}},
    )
    messages = result["messages"]
    assert isinstance(messages[-1], AIMessage)
    assert "JARVIS" in messages[-1].content


def test_build_agent_with_sqlite_checkpointer_assembles(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jh"))
    cfg = make_fake_config(tmp_path)
    from langgraph.checkpoint.sqlite import SqliteSaver

    with SqliteSaver.from_conn_string(str(tmp_path / "cp.db")) as checkpointer:
        agent = build_agent(cfg, checkpointer=checkpointer)
        assert agent is not None


def test_build_agent_injects_mcp_tools(tmp_path, monkeypatch):
    """mcp_tools 应作为 tools= 注入 create_deep_agent（仅主代理）。"""
    from langchain_core.tools import StructuredTool

    import src.agent as agent_mod
    from src.agent import create_deep_agent

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jh"))
    cfg = make_fake_config(tmp_path)
    captured = {}

    def spy(**kwargs):
        captured.update(kwargs)
        return create_deep_agent(**kwargs)

    monkeypatch.setattr(agent_mod, "create_deep_agent", spy)
    model = ToolCapableFake(reply="ok")
    from pydantic import BaseModel

    class _Args(BaseModel):
        query: str

    fake_tools = [
        StructuredTool(
            name="git_status",
            description="git status",
            args_schema=_Args,
            func=lambda query: "ok",
        )
    ]
    build_agent(cfg, model=model, mcp_tools=fake_tools)

    tool_names = [t.name for t in captured.get("tools", [])]
    # #355: file_tools（edit_file/grep 同名替换）追加在 main_tools（含 #356 question）之后，仅主代理注入
    # #364: 代理 task 工具（background/resume_id 扩展，同名替换上游注入版）殿后追加
    # #377: worktree×3（create/list/remove）在 question 之后、file_tools 之前（main_tools 内）
    # #379: 合并队列 + PR/CI 状态工具 ×5 在 worktree×3 之后、file_tools 之前（main_tools 内）
    assert tool_names == [
        "quick_search",
        "git_status",
        "create_goal",
        "complete_goal",
        "get_goal",
        "update_goal",
        "report_progress",
        "question",
        "worktree_create",
        "worktree_list",
        "worktree_remove",
        "pr_status",
        "ci_wait",
        "merge_queue_enqueue",
        "merge_queue_list",
        "merge_queue_run",
        "edit_file",
        "grep",
        "task",
    ]


def test_build_agent_no_mcp_tools_still_has_quick_search(tmp_path, monkeypatch):
    """未传 mcp_tools 时仍应注入 quick_search。"""
    import src.agent as agent_mod
    from src.agent import create_deep_agent

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jh"))
    cfg = make_fake_config(tmp_path)
    captured = {}

    def spy(**kwargs):
        captured.update(kwargs)
        return create_deep_agent(**kwargs)

    monkeypatch.setattr(agent_mod, "create_deep_agent", spy)
    model = ToolCapableFake(reply="ok")
    build_agent(cfg, model=model)

    tool_names = [t.name for t in captured.get("tools", [])]
    # #355: file_tools（edit_file/grep 同名替换）追加在 main_tools（含 #356 question）之后，仅主代理注入
    # #364: 代理 task 工具（background/resume_id 扩展，同名替换上游注入版）殿后追加
    # #377: worktree×3（create/list/remove）在 question 之后、file_tools 之前（main_tools 内）
    # #379: 合并队列 + PR/CI 状态工具 ×5 在 worktree×3 之后、file_tools 之前（main_tools 内）
    assert tool_names == [
        "quick_search",
        "create_goal",
        "complete_goal",
        "get_goal",
        "update_goal",
        "report_progress",
        "question",
        "worktree_create",
        "worktree_list",
        "worktree_remove",
        "pr_status",
        "ci_wait",
        "merge_queue_enqueue",
        "merge_queue_list",
        "merge_queue_run",
        "edit_file",
        "grep",
        "task",
    ]


def test_build_agent_registers_skill_sources(tmp_path, monkeypatch):
    """ADR-0007：skills 不再经 skills= kwarg，改由主代理挂 JarvisSkillsMiddleware（sources 含用户全局层与项目层），子代理不挂。"""
    from dataclasses import replace

    import src.agent as agent_mod
    from src.agent import create_deep_agent
    from src.jarvis_skills import JarvisSkillsMiddleware

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jh"))
    from src.project_paths import ensure_user_home

    ensure_user_home()
    project = tmp_path / "proj"
    skills_root = project / "skills"
    skills_root.mkdir(parents=True)
    cfg = replace(make_fake_config(project), skills=(skills_root,))
    captured = {}

    def spy(**kwargs):
        captured.update(kwargs)
        return create_deep_agent(**kwargs)

    monkeypatch.setattr(agent_mod, "create_deep_agent", spy)
    build_agent(cfg, model=ToolCapableFake(reply="ok"))
    assert "skills" not in captured  # 停传 skills=（ADR-0007）
    skills_mws = [m for m in captured.get("middleware", []) if isinstance(m, JarvisSkillsMiddleware)]
    assert skills_mws, "主代理应挂 JarvisSkillsMiddleware"
    assert USER_SKILLS_VPATH in skills_mws[0].sources
    assert "/workspace/skills/" in skills_mws[0].sources
    for sub in captured.get("subagents", []):
        assert not any(
            isinstance(m, JarvisSkillsMiddleware) for m in sub.get("middleware", [])
        ), f"子代理 {sub.get('name')} 不应挂 skills 中间件（ADR-0007）"


def test_build_agent_loads_memory_md_files(tmp_path, monkeypatch):
    """memory/ 下的记忆 md（除 README）应作为 memory= 注入 create_deep_agent
    （full 逃生门模式；index 缺省模式见 tests/test_context_memory_index.py）。"""
    import src.agent as agent_mod
    from src.agent import create_deep_agent

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jh"))
    cfg = dataclasses.replace(make_fake_config(tmp_path), memory_inject="full")
    (cfg.memory_dir).mkdir(parents=True, exist_ok=True)
    (cfg.memory_dir / "README.md").write_text("# 说明\n", encoding="utf-8")
    (cfg.memory_dir / "user-profile.md").write_text("# 用户资料\n- 偏好：表格\n", encoding="utf-8")

    captured = {}

    def spy(**kwargs):
        captured.update(kwargs)
        return create_deep_agent(**kwargs)

    monkeypatch.setattr(agent_mod, "create_deep_agent", spy)
    model = ToolCapableFake(reply="ok")
    build_agent(cfg, model=model)

    memory = captured.get("memory", [])
    assert any(p.endswith("user-profile.md") for p in memory)
    assert not any(p.endswith("README.md") for p in memory)


def test_build_agent_registers_researcher_and_knowledge_keeper(tmp_path, monkeypatch):
    """create_deep_agent 的 subagents 应同时含 researcher 与 knowledge_keeper。"""
    import src.agent as agent_mod
    from src.agent import create_deep_agent

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jh"))
    cfg = make_fake_config(tmp_path)
    captured = {}

    def spy(**kwargs):
        captured.update(kwargs)
        return create_deep_agent(**kwargs)

    monkeypatch.setattr(agent_mod, "create_deep_agent", spy)
    model = ToolCapableFake(reply="ok")
    build_agent(cfg, model=model)

    subagents = captured.get("subagents", [])
    names = {s.get("name") for s in subagents}
    assert {"researcher", "knowledge_keeper"} <= names


def test_build_agent_wires_deny_middleware_and_shared_state(tmp_path, monkeypatch):
    """deny middleware 应注入主代理与子代理，且与外部传入的 permission_state 共享引用。"""
    import src.agent as agent_mod
    from src.agent import create_deep_agent
    from src.permissions import (
        PermissionDenyMiddleware,
        build_permission_interrupts,
    )

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jh"))
    cfg = make_fake_config(tmp_path)
    captured = {}

    def spy(**kwargs):
        captured.update(kwargs)
        return create_deep_agent(**kwargs)

    monkeypatch.setattr(agent_mod, "create_deep_agent", spy)
    model = ToolCapableFake(reply="ok")

    _interrupt_on, permission_state = build_permission_interrupts({"execute": "deny"})
    build_agent(cfg, model=model, permission_state=permission_state)

    mws = captured.get("middleware", [])
    deny_mws = [m for m in mws if isinstance(m, PermissionDenyMiddleware)]
    assert deny_mws, "主代理应挂 PermissionDenyMiddleware"
    assert deny_mws[0].state is permission_state, "deny middleware 应共享外部 state"

    for sub in captured.get("subagents", []):
        sub_mws = sub.get("middleware", [])
        assert any(isinstance(m, PermissionDenyMiddleware) for m in sub_mws), (
            f"子代理 {sub.get('name')} 应挂 deny middleware"
        )


def test_build_knowledge_keeper_shape():
    """knowledge_keeper 子代理应含 name/description/system_prompt，且约束只写 Inbox。"""
    kk = build_knowledge_keeper()
    assert kk["name"] == "knowledge_keeper"
    assert kk["description"]
    assert "/vault/Inbox/" in kk["system_prompt"]  # type: ignore[operator]
    assert "只新增" in kk["system_prompt"]  # type: ignore[operator]


def test_make_backend_supports_execute(tmp_path, monkeypatch):
    """default backend 应为 LocalShellBackend，使 execute 进入工具 schema。"""
    from deepagents.middleware.filesystem import supports_execution

    from src.agent import _make_backend

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jh"))
    cfg = make_fake_config(tmp_path)
    backend = _make_backend(cfg)
    assert supports_execution(backend)


def test_build_agent_includes_todo_list_middleware(tmp_path, monkeypatch):
    """TodoListMiddleware 应注入主代理以启用 write_todos。"""
    from langchain.agents.middleware import TodoListMiddleware

    import src.agent as agent_mod
    from src.agent import create_deep_agent

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jh"))
    cfg = make_fake_config(tmp_path)
    captured = {}

    def spy(**kwargs):
        captured.update(kwargs)
        return create_deep_agent(**kwargs)

    monkeypatch.setattr(agent_mod, "create_deep_agent", spy)
    build_agent(cfg, model=ToolCapableFake(reply="ok"))

    mws = captured.get("middleware", [])
    assert any(isinstance(m, TodoListMiddleware) for m in mws)


def test_build_agent_registers_harness_profile(tmp_path, monkeypatch):
    """应为 model_id 注册 HarnessProfile（deepagents 标准扩展点）。"""
    from deepagents import HarnessProfile

    import src.agent as agent_mod

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jh"))
    cfg = make_fake_config(tmp_path)
    captured = {}

    def spy_all(model_id, profile):
        captured.setdefault("calls", []).append((model_id, profile))

    monkeypatch.setattr(agent_mod, "register_harness_profile", spy_all)
    agent_mod._HARNESS_REGISTERED.clear()
    build_agent(cfg, model=ToolCapableFake(reply="ok"))

    registered_keys = [k for k, _ in captured["calls"]]
    assert cfg.model_id in registered_keys
    profiles = [p for _, p in captured["calls"]]
    assert all(isinstance(p, HarnessProfile) for p in profiles)
    assert any("先工具" in (p.system_prompt_suffix or "") for p in profiles)


def test_stream_events_v3_does_not_throw_and_produces_text(tmp_path, monkeypatch):
    """票 11：stream_events(version='v3') 用 fake 模型不抛错，且能产出最终文本。"""
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jh"))
    cfg = make_fake_config(tmp_path)
    model = ToolCapableFake(reply="流式回答")
    agent = build_agent(cfg, model=model)

    stream = agent.stream_events(
        {"messages": [{"role": "user", "content": "你好"}]},
        version="v3",
        config={"configurable": {"thread_id": "stream-test"}, "recursion_limit": 40},
    )

    text_chunks = []
    for kind, item in stream.interleave("messages", "tool_calls", "subagents"):
        if kind == "messages":
            text_chunks.extend(item.text)

    assert "流式回答" in "".join(text_chunks)


def _cfg_without_vault(tmp_path):
    import dataclasses

    from tests.conftest import make_fake_config

    return dataclasses.replace(make_fake_config(tmp_path), vault_path=None)


def test_environment_block_without_vault(tmp_path):
    """知识库未配置：环境块声明没有 /vault/，引导模型跳过知识库任务。"""
    from src.agent import build_environment_block

    block = build_environment_block(_cfg_without_vault(tmp_path))
    assert "未配置" in block
    assert "/vault/" not in block.replace("没有 /vault/", "")


def test_environment_block_with_vault_shows_path(tmp_path):
    from src.agent import build_environment_block

    cfg = make_fake_config(tmp_path)
    block = build_environment_block(cfg)
    assert str(cfg.vault_path) in block


def test_build_agent_without_vault_no_vault_route(tmp_path, monkeypatch):
    """知识库未配置（公司电脑）：组装成功且 backend 无 /vault/ 路由。"""
    import src.agent as agent_mod
    from src.agent import create_deep_agent

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jh"))
    cfg = _cfg_without_vault(tmp_path)
    captured = {}

    def spy(**kwargs):
        captured.update(kwargs)
        return create_deep_agent(**kwargs)

    monkeypatch.setattr(agent_mod, "create_deep_agent", spy)
    model = ToolCapableFake(reply="ok")
    agent = build_agent(cfg, model=model)
    assert agent is not None
    routes = getattr(captured.get("backend"), "routes", {})
    assert "/vault/" not in routes
    assert "/workspace/" in routes
    assert "/memories/" in routes


def test_build_agent_registers_provider_qualified_harness_profile(tmp_path, monkeypatch):
    """HarnessProfile 必须同时注册裸 model_id 与 openai:model_id 两个键。

    deepagents 对预构建模型实例按 provider:model 查表；只注册裸键会导致
    suffix / 工具描述覆盖静默失效（2026-08-24 实测踩坑）。
    """
    import src.agent as agent_mod

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jh"))
    cfg = make_fake_config(tmp_path)
    build_agent(cfg, model=ToolCapableFake(reply="ok"))
    assert cfg.model_id in agent_mod._HARNESS_REGISTERED
    assert f"openai:{cfg.model_id}" in agent_mod._HARNESS_REGISTERED
    assert agent_mod.harness_profile_loaded(cfg.model_id)


# ---------------------------------------------------------------- 对抗性 harness suffix（0002 课 beast.txt 原则）


def test_harness_suffix_has_adversarial_clauses():
    from src.agent import JARVIS_HARNESS_SUFFIX

    # 针对本模型已观察到的弱点，逐条打击
    assert "必须真的调用工具" in JARVIS_HARNESS_SUFFIX, "光说不做条款"
    assert "报错原文里写着根因" in JARVIS_HARNESS_SUFFIX, "读报错条款"
    assert "方法类别" in JARVIS_HARNESS_SUFFIX, "换方案=换类别条款"
    #347 守卫降噪：与守卫计数绑定的条款已删除（doom 拦截走 HITL 询问、
    # Stagnation/NoProgress 改用户侧提示——机制不再写入 suffix，防回填）
    assert "harness 拦截" not in JARVIS_HARNESS_SUFFIX, "拦截机制条款已删"
    assert "搜索停滞" not in JARVIS_HARNESS_SUFFIX, "搜索停滞铁律已删"
    assert "无进展铁律" not in JARVIS_HARNESS_SUFFIX, "无进展铁律已删"
    assert "禁止" in JARVIS_HARNESS_SUFFIX and "虚拟前缀" in JARVIS_HARNESS_SUFFIX, "shell 路径条款"


def test_build_main_prompt_includes_project_instructions(tmp_path):
    from src.agent import build_main_prompt
    from tests.conftest import make_fake_config

    (tmp_path / "AGENTS.md").write_text("项目专属规则：永远用 bun\n", encoding="utf-8")
    cfg = make_fake_config(tmp_path)
    prompt = build_main_prompt(config=cfg)
    assert "项目指令（AGENTS.md" in prompt
    assert "永远用 bun" in prompt

    # 无文件时不出现该段
    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    cfg2 = make_fake_config(empty_root)
    prompt2 = build_main_prompt(config=cfg2)
    assert "项目指令" not in prompt2


def test_build_agent_injects_dream_knowledge_when_present(tmp_path, monkeypatch):
    """memory/dream/knowledge.md 存在时须显式补注入（full 模式 memory= 清单；
    index 缺省模式见 tests/test_context_memory_index.py）。"""
    import src.agent as agent_mod
    from src.agent import create_deep_agent

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jh"))
    cfg = dataclasses.replace(make_fake_config(tmp_path), memory_inject="full")
    dream_dir = cfg.memory_dir / "dream"
    dream_dir.mkdir(parents=True, exist_ok=True)
    (dream_dir / "knowledge.md").write_text("# 梦境知识库\n- 条目A\n", encoding="utf-8")

    captured = {}

    def spy(**kwargs):
        captured.update(kwargs)
        return create_deep_agent(**kwargs)

    monkeypatch.setattr(agent_mod, "create_deep_agent", spy)
    build_agent(cfg, model=ToolCapableFake(reply="ok"))

    assert any(str(p).replace("\\", "/").endswith("dream/knowledge.md") for p in captured.get("memory", []))


def test_build_agent_no_dream_injection_when_absent(tmp_path, monkeypatch):
    import src.agent as agent_mod
    from src.agent import create_deep_agent

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jh"))
    cfg = dataclasses.replace(make_fake_config(tmp_path), memory_inject="full")
    cfg.memory_dir.mkdir(parents=True, exist_ok=True)
    (cfg.memory_dir / "user-profile.md").write_text("# 用户资料\n", encoding="utf-8")

    captured = {}

    def spy(**kwargs):
        captured.update(kwargs)
        return create_deep_agent(**kwargs)

    monkeypatch.setattr(agent_mod, "create_deep_agent", spy)
    build_agent(cfg, model=ToolCapableFake(reply="ok"))

    assert not any(str(p).replace("\\", "/").endswith("dream/knowledge.md") for p in captured.get("memory", []))



_AGENT18_SEQ = 0


def _agent18_base():
    """#18 测试自建目录纪律：不依赖 tmp_path fixture（基目录 WinError 5 中毒）。"""
    global _AGENT18_SEQ
    _AGENT18_SEQ += 1
    base = Path(
        tempfile.gettempdir()
    ) / (
        f"jarvis_agent_18_{os.getpid()}_{int(time.time() * 1000)}_{_AGENT18_SEQ}"
    )
    base.mkdir(parents=True)
    (base / "jh").mkdir()
    (base / "vault").mkdir()
    (base / "memory").mkdir()
    return base


def test_agent18_default_review_reuses_main_model(monkeypatch):
    """#18 默认路径：未配 proxy_review.model → 裁决层复用主模型客户端。"""
    import src.agent as agent_mod
    from src.agent import create_deep_agent

    base = _agent18_base()
    try:
        monkeypatch.setenv("JARVIS_HOME", str(base / "jh"))
        cfg = make_fake_config(base)
        state = build_permission_interrupts(cfg.permissions)[1]
        model = ToolCapableFake(reply="ok")
        captured = {}

        def spy(**kwargs):
            captured.update(kwargs)
            return create_deep_agent(**kwargs)

        monkeypatch.setattr(agent_mod, "create_deep_agent", spy)
        build_agent(cfg, model=model, permission_state=state)
        assert state[PROXY_REVIEW_KEY] == cfg.proxy_review
        assert state[PROXY_REVIEW_MODEL_KEY] is model
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_agent18_review_model_separate_client(monkeypatch):
    """#18 独立客户端：proxy_review.model 非空 → _make_model(reviewer-x)。"""
    import src.agent as agent_mod

    base = _agent18_base()
    try:
        monkeypatch.setenv("JARVIS_HOME", str(base / "jh"))
        cfg = dataclasses.replace(make_fake_config(base), proxy_review={"enabled": True, "model": "reviewer-x"})
        state = build_permission_interrupts(cfg.permissions)[1]
        main_model = ToolCapableFake(reply="ok")
        calls = []

        class _FakeReviewModel:
            model_name = "reviewer-x"

        def fake_make_model(config, model_id=None):
            calls.append(model_id)
            return _FakeReviewModel()

        monkeypatch.setattr(agent_mod, "_make_model", fake_make_model)
        build_agent(cfg, model=main_model, permission_state=state)
        assert calls == ["reviewer-x"]
        assert state[PROXY_REVIEW_MODEL_KEY] is not main_model
        assert state[PROXY_REVIEW_MODEL_KEY].model_name == "reviewer-x"
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_agent18_make_proxy_review_model_helper(monkeypatch):
    """#18 helper 单元：model 空/缺键 → 复用传入 main_model；非空 → 走 _make_model。"""
    import src.agent as agent_mod

    class _CfgStub:
        def __init__(self, proxy_review):
            self.proxy_review = proxy_review

    main = object()
    for pr in ({}, {"model": ""}, {"model": "   "}, None):
        assert agent_mod._make_proxy_review_model(_CfgStub(pr), main_model=main) is main

    calls = []
    sentinel = object()

    def fake_make_model(config, model_id=None):
        calls.append(model_id)
        return sentinel

    monkeypatch.setattr(agent_mod, "_make_model", fake_make_model)
    assert agent_mod._make_proxy_review_model(_CfgStub({"model": "reviewer-x"}), main_model=main) is sentinel
    assert calls == ["reviewer-x"]


# ---------- #292: 裁决模型缺省回落（未配 → 主模型裁决；专用不可用 → 回落引用注入） ----------

_SAFE_VERDICT_292 = (
    '{"verdict": "safe", "reasoning": "只读操作", "confidence": "high", "risk_class": ""}'
)
# N 档命令（与 tests/test_proxy_pipeline.py 同形：无 safe/danger 规则命中、无地板、非结构）
_N_CMD_292 = "curl http://example.com"


class _ReviewCountingFake(ToolCapableFake):
    """ToolCapableFake + _generate 调用计数（e2e 验证主模型实际参与裁决）。"""

    review_calls: int = 0

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        self.review_calls += 1
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def test_agent292_e2e_unset_dedicated_main_model_adjudicates(monkeypatch):
    """#292 验收 1（端到端）：build_agent 装配 + 未配 proxy.review.model → N 档命令
    经门链路（_action_for_args）由主模型裁决 allow（非 deny 非 ask）。"""
    base = _agent18_base()
    try:
        monkeypatch.setenv("JARVIS_HOME", str(base / "jh"))
        cfg = dataclasses.replace(make_fake_config(base), proxy_review={"enabled": True})
        state = build_permission_interrupts(cfg.permissions)[1]
        model = _ReviewCountingFake(reply=_SAFE_VERDICT_292)
        build_agent(cfg, model=model, permission_state=state)
        tid = "t292e2e"
        jq.set_current_thread_id(tid)
        try:
            proxy_on(state, tid)
            # 注入层契约：裁决模型 = 主模型（未配复用），无回落引用（不自回落）
            assert state[PROXY_REVIEW_MODEL_KEY] is model
            assert state.get(PROXY_REVIEW_FALLBACK_MODEL_KEY) is None
            # 门链路端到端：N 档命令 → 主模型裁决 safe → allow（非 deny 非 ask）
            assert _action_for_args(state, "execute", {"command": _N_CMD_292}) == "allow"
            assert model.review_calls >= 1  # 主模型实际参与裁决
        finally:
            jq.set_current_thread_id(None)
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_agent292_fallback_reference_injected_when_dedicated(monkeypatch):
    """#292 验收 2（注入层）：配了专用裁决模型 → state 持主模型回落引用
    （proxy_reviewer 运行时不可用回落 seam）。"""
    import src.agent as agent_mod

    base = _agent18_base()
    try:
        monkeypatch.setenv("JARVIS_HOME", str(base / "jh"))
        cfg = dataclasses.replace(
            make_fake_config(base),
            proxy_review={"enabled": True, "model": "reviewer-x"},
        )
        state = build_permission_interrupts(cfg.permissions)[1]
        main_model = ToolCapableFake(reply="ok")
        sentinel = object()
        monkeypatch.setattr(
            agent_mod, "_make_model", lambda config, model_id=None: sentinel
        )
        build_agent(cfg, model=main_model, permission_state=state)
        assert state[PROXY_REVIEW_MODEL_KEY] is sentinel  # 专用模型为裁决模型
        assert state[PROXY_REVIEW_FALLBACK_MODEL_KEY] is main_model  # 主模型 = 回落引用
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_agent292_no_fallback_reference_when_dedicated_unset(monkeypatch):
    """#292：未配专用裁决模型 → 裁决模型 = 主模型、回落引用 None（无自回落）。"""
    base = _agent18_base()
    try:
        monkeypatch.setenv("JARVIS_HOME", str(base / "jh"))
        cfg = dataclasses.replace(make_fake_config(base), proxy_review={"enabled": True})
        state = build_permission_interrupts(cfg.permissions)[1]
        main_model = ToolCapableFake(reply="ok")
        build_agent(cfg, model=main_model, permission_state=state)
        assert state[PROXY_REVIEW_MODEL_KEY] is main_model
        assert state.get(PROXY_REVIEW_FALLBACK_MODEL_KEY) is None
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_agent292_dedicated_construction_failure_falls_back_to_main(monkeypatch, caplog):
    """#292 验收 2：专用模型构造抛异常 → 告警（指向 proxy.review.model）+ 裁决模型
    回落主模型（装配不炸、不静默全 deny）。"""
    import src.agent as agent_mod

    base = _agent18_base()
    try:
        monkeypatch.setenv("JARVIS_HOME", str(base / "jh"))
        cfg = dataclasses.replace(
            make_fake_config(base),
            proxy_review={"enabled": True, "model": "reviewer-x"},
        )
        state = build_permission_interrupts(cfg.permissions)[1]
        main_model = ToolCapableFake(reply="ok")

        def fake_make_model(config, model_id=None):
            if model_id == "reviewer-x":
                raise RuntimeError("model id not found")
            return ToolCapableFake(reply="ok")

        monkeypatch.setattr(agent_mod, "_make_model", fake_make_model)
        with caplog.at_level(logging.WARNING):
            build_agent(cfg, model=main_model, permission_state=state)
        # 裁决模型回落主模型；已是主模型 → 无需再持回落引用
        assert state[PROXY_REVIEW_MODEL_KEY] is main_model
        assert state.get(PROXY_REVIEW_FALLBACK_MODEL_KEY) is None
        # 告警可操作：点出专用模型 ID + 配置项位置
        msgs = [r.getMessage() for r in caplog.records]
        assert any("reviewer-x" in m and "proxy.review.model" in m for m in msgs)
    finally:
        shutil.rmtree(base, ignore_errors=True)


# ---------- #27: _goal_execute_failure_watch（goal 触发源 3） ----------


@pytest.fixture()
def goal_store(monkeypatch):
    """#27: goals.json 落盘点自建目录（tmp_path WinError 5 中毒纪律），monkeypatch goals_path。"""
    from src import goals as goals_mod

    base = os.path.join(os.getcwd(), ".scratch", "goal-agent-tmp", uuid.uuid4().hex[:12])
    os.makedirs(base, exist_ok=True)
    target = Path(base) / "goals.json"
    monkeypatch.setattr(goals_mod, "goals_path", lambda: target)
    yield target
    shutil.rmtree(base, ignore_errors=True)


def test_goal_execute_failure_watch_blocks_after_three_same_failures(goal_store):
    """#27: 第 3 次同名同参 execute 失败观测 → goal_block（EXEC_FAILURE_STOP_REASON），前 2 次保持 active。"""
    g.goal_set(thread_id="tx", objective="修好 CI")
    watch = _goal_execute_failure_watch()
    sig = ("execute", json.dumps({"command": "pytest -q"}, sort_keys=True))
    watch(sig, True, "tx")
    watch(sig, True, "tx")
    assert g.goal_status(thread_id="tx").status == g.GOAL_ACTIVE
    watch(sig, True, "tx")
    st = g.goal_status(thread_id="tx")
    assert st.status == g.GOAL_BLOCKED
    assert st.last_stop_reason == g.EXEC_FAILURE_STOP_REASON


def test_goal_execute_failure_watch_success_resets(goal_store):
    """#27: 成功观测清零计数——清零后需再 3 连才 blocked。"""
    g.goal_set(thread_id="tx", objective="修好 CI")
    watch = _goal_execute_failure_watch()
    sig = ("execute", json.dumps({"command": "pytest -q"}, sort_keys=True))
    watch(sig, True, "tx")
    watch(sig, True, "tx")
    watch(sig, False, "tx")
    watch(sig, True, "tx")
    assert g.goal_status(thread_id="tx").status == g.GOAL_ACTIVE
    watch(sig, True, "tx")
    watch(sig, True, "tx")
    assert g.goal_status(thread_id="tx").status == g.GOAL_BLOCKED


def test_goal_execute_failure_watch_ignores_non_execute(goal_store):
    """#27: 非 execute 工具签名一律忽略（触发源 3 只认 execute）。"""
    g.goal_set(thread_id="tx", objective="修好 CI")
    watch = _goal_execute_failure_watch()
    sig = ("grep", json.dumps({"pattern": "x"}, sort_keys=True))
    for _ in range(5):
        watch(sig, True, "tx")
    assert g.goal_status(thread_id="tx").status == g.GOAL_ACTIVE


def test_goal_execute_failure_watch_no_goal_or_paused_is_noop(goal_store):
    """#27: 无 goal / goal 非 active → 观测 no-op 不崩（计数不落盘，goal_id 换代自然失效）。"""
    watch = _goal_execute_failure_watch()
    sig = ("execute", json.dumps({"command": "pytest -q"}, sort_keys=True))
    for _ in range(5):
        watch(sig, True, "ghost")
    assert g.goal_status(thread_id="ghost") is None
    g.goal_set(thread_id="tx", objective="修好 CI")
    g.goal_pause(thread_id="tx")
    for _ in range(5):
        watch(sig, True, "tx")
    assert g.goal_status(thread_id="tx").status == g.GOAL_PAUSED


# ---------------------------------------------------------------------------
# #406：_goal_no_progress_watch（无进展观测 → goal 检测计数）
# ---------------------------------------------------------------------------


def test_goal_no_progress_watch_records_observation_and_change(goal_store):
    """#406: 观测 → 检测 1 连击 +1；write_file/execute commit 类 → 检测 2 变更旗。"""
    g.goal_set(thread_id="tx406a", objective="o")
    watch = _goal_no_progress_watch()
    sig = ("execute", json.dumps({"command": "pytest -q"}, sort_keys=True))
    watch(sig, {"command": "pytest -q"}, "fp1", "tx406a")
    watch(sig, {"command": "pytest -q"}, "fp1", "tx406a")
    assert g.no_progress_repeat_state("tx406a", 1)[0] == 2
    watch(("write_file", "{}"), {"file_path": "a.py"}, "fp2", "tx406a")
    assert g.consume_file_changes("tx406a") == 1
    # execute 的 commit/push/gh pr 类命令也记变更；普通命令不记
    watch(("execute", "{}"), {"command": "git commit -m x"}, "fp3", "tx406a")
    assert g.consume_file_changes("tx406a") == 1
    watch(("execute", "{}"), {"command": "git status"}, "fp4", "tx406a")
    assert g.consume_file_changes("tx406a") == 0


def test_goal_no_progress_watch_no_goal_or_paused_is_noop(goal_store):
    """#406: 无 goal / goal 非 active → 观测忽略不崩（计数不落盘，goal_id 换代自然失效）。"""
    watch = _goal_no_progress_watch()
    sig = ("execute", "{}")
    for _ in range(3):
        watch(sig, {"command": "x"}, "fp", "ghost406")
    assert g.no_progress_repeat_state("ghost406", 1) == (0, 0)
    g.goal_set(thread_id="tx406b", objective="o")
    g.goal_pause(thread_id="tx406b")
    for _ in range(3):
        watch(sig, {"command": "x"}, "fp", "tx406b")
    assert g.no_progress_repeat_state("tx406b", 1) == (0, 0)
    assert g.consume_file_changes("tx406b") == 0


# ---------------------------------------------------------------------------
# #348：四文件工具描述覆写（read_file/edit_file/grep/glob）
# ---------------------------------------------------------------------------


def test_file_tool_description_overrides_effective():
    """#348 AC：四个文件工具描述覆写生效（工具列表 description 含关键句）。

    走与图构建同款机制（_apply_tool_description_overrides +
    FilesystemMiddleware 工具面）：覆写 dict 落到真实工具实例。
    """
    from deepagents._tools import _apply_tool_description_overrides
    from deepagents.backends.filesystem import FilesystemBackend
    from deepagents.middleware.filesystem import FilesystemMiddleware

    from src.agent import TOOL_DESCRIPTION_OVERRIDES

    mw = FilesystemMiddleware(backend=FilesystemBackend(root_dir=".", virtual_mode=True))
    tools = _apply_tool_description_overrides(mw.tools, TOOL_DESCRIPTION_OVERRIDES)
    desc = {t.name: t.description for t in tools}
    # grep：#355 改写为正则语义（literal=true 纯文本退路；非法正则明确报错）
    assert "正则" in desc["grep"]
    assert "literal" in desc["grep"]
    # read：分页参数 + 先 grep 定位再读片段
    assert "offset" in desc["read_file"] and "limit" in desc["read_file"]
    assert "grep" in desc["read_file"]
    # edit：唯一匹配 + 失败加上下文重试
    assert "唯一匹配" in desc["edit_file"]
    assert "上下文" in desc["edit_file"]
    # glob：模式示例
    assert "**/*.py" in desc["glob"]
    # 每条 ≤3 句（只写模型决策需要的信息，不写教程）
    for name in ("read_file", "edit_file", "grep", "glob"):
        assert desc[name].count("。") <= 3, name


def test_coding_file_tool_description_overrides_aligned():
    """coding 模式键集与助手模式对齐（四文件工具在且内容一致）。"""
    from src.agent import TOOL_DESCRIPTION_OVERRIDES
    from src.prompts_coding import CODING_TOOL_DESCRIPTION_OVERRIDES

    for name in ("read_file", "edit_file", "grep", "glob"):
        assert name in CODING_TOOL_DESCRIPTION_OVERRIDES, name
        assert CODING_TOOL_DESCRIPTION_OVERRIDES[name] == TOOL_DESCRIPTION_OVERRIDES[name]
