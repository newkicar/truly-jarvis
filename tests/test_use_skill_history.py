# #203 回归：/use skill 消息层单次注入 + /history input 边界语义 + 帮助文案。
#
# 证据结论（_scratch/repro203 复刻）：一次 /use 在会话状态中恰好 1 条 [skill:]
# HumanMessage、模型恰好 1 轮收到该输入；两次 /use = 2 条记录。OBS 的「双份
# [skill:] 行」是展示层假象（TUI 原始行 echo + 状态行 + /history 标签滞后一轮），
# 非消息层重复注入。本文件锁定消息层契约；/history 标签语义回归在 test_commands.py。
#
# 纪律：os.makedirs 自建目录（本机 pytest tmp_path 基 temp 中毒 WinError 5），
# 禁用 tmp_path / tempfile.mkdtemp。
from __future__ import annotations

import os
import shutil

os.environ["LANGCHAIN_TRACING_V2"] = "false"
os.environ.pop("LANGCHAIN_API_KEY", None)

from pathlib import Path

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import Field

from src import commands
from src.agent import build_agent
from src.config import Config
from src.slash_completion import SLASH_COMMANDS

# #225 CI ubuntu 修复：GitHub ubuntu runner 无 TEMP/TMP 环境变量（只有 TMPDIR），
# 旧回落 "." 使 project_root 为相对路径 → discover_skill_layers 中
# fs_path.relative_to(root) 抛 ValueError → 项目 skill 层被静默跳过 →
# /use 报「未找到 skill」（Windows 因 TEMP 存在而通过）。统一 abspath。
_TEMP_BASE = os.path.abspath(
    os.path.join(
        os.environ.get("TMPDIR") or os.environ.get("TEMP") or os.environ.get("TMP") or ".",
        "jarvis-203-test",
    )
)


def _make_base() -> str:
    base = _TEMP_BASE
    shutil.rmtree(base, ignore_errors=True)
    skill_dir = os.path.join(base, "skills", "my-skill")
    os.makedirs(skill_dir)
    with open(os.path.join(skill_dir, "SKILL.md"), "w", encoding="utf-8") as f:
        f.write("---\nname: my-skill\ndescription: test skill\n---\nstepA; stepB.\n")
    return base


def _cfg(base: str) -> Config:
    return Config(
        project_root=Path(base),
        base_url="https://fake/v1",
        api_key="sk",
        model_id="m",
        tavily_key="tvly",
        vault_path=Path(base) / "vault",
        memory_dir=Path(base) / "memory",
        checkpoint_db=Path(base) / "cp.sqlite",
        schedules_dir=Path(base) / "schedules",
        skills=(Path(base) / "skills",),
        mcps={},
        permissions={},
        hooks={},
        agents={},
        rag_ollama_base_url="http://localhost:11434",
        rag_embed_model="quentinz/bge-small-zh-v1.5",
        execution_max_steps=8,
        tui={"copy_on_select": True},
    )


class CountingFake(BaseChatModel):
    calls: int = 0
    per_call_humans: list = Field(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        self.calls += 1
        self.per_call_humans.append(
            sum(1 for m in messages if isinstance(m, HumanMessage))
        )
        return ChatResult(
            generations=[ChatGeneration(message=AIMessage(content="OK done"))]
        )

    @property
    def _llm_type(self) -> str:
        return "counting-fake"


def _skill_human_msgs(st) -> list:
    return [
        m
        for m in (st.values or {}).get("messages", [])
        if isinstance(m, HumanMessage) and "[skill:" in str(m.content)
    ]


def test_use_skill_single_injection_message_layer():
    """一次 /use = 状态恰 1 条 [skill:] 人类消息 + 模型恰 1 轮收到该输入。"""
    cfg = _cfg(_make_base())
    model = CountingFake()
    agent = build_agent(cfg, model=model, checkpointer=InMemorySaver())
    tid = "use-skill-203"

    msg, err = commands.expand_use_command(cfg, "/use my-skill taskX")
    assert err is None, err
    agent.invoke(
        {"messages": [HumanMessage(content=msg, id="u1")]},
        config={"configurable": {"thread_id": tid}},
    )
    st = agent.get_state(config={"configurable": {"thread_id": tid}})
    assert len(_skill_human_msgs(st)) == 1, "一次 /use 只许 1 条 [skill:] 人类消息"
    assert model.calls == 1, "一次 /use 只触发 1 轮模型调用"
    assert model.per_call_humans == [1], "本轮输入恰好一次传给模型"

    # 第二次 /use 同 skill：消息层记录 2 条（不去重、不双倍注入）
    msg2, err2 = commands.expand_use_command(cfg, "/use my-skill taskY")
    assert err2 is None, err2
    agent.invoke(
        {"messages": [HumanMessage(content=msg2, id="u2")]},
        config={"configurable": {"thread_id": tid}},
    )
    st2 = agent.get_state(config={"configurable": {"thread_id": tid}})
    assert len(_skill_human_msgs(st2)) == 2, "两次 /use = 2 条记录，无双倍注入"


def test_history_help_documents_input_boundary_semantics():
    """/history 帮助明确「input 边界=提问瞬间」语义（#203 验收第 3 条）。"""
    assert "提问瞬间" in commands.CLI_HELP
    assert "提问瞬间" in commands.TUI_HELP
    slash = next(c for c in SLASH_COMMANDS if c.name == "/history")
    assert "提问瞬间" in slash.summary


def test_use_skill_then_fork_replay_undo_regression():
    """/use 轮之后的 /history 展示与 undo 撤回回归（消息层视角）。"""
    cfg = _cfg(_make_base())
    model = CountingFake()
    agent = build_agent(cfg, model=model, checkpointer=InMemorySaver())
    tid = "use-skill-reg"

    msg, err = commands.expand_use_command(cfg, "/use my-skill task")
    assert err is None, err
    agent.invoke(
        {"messages": [HumanMessage(content=msg, id="u1")]},
        config={"configurable": {"thread_id": tid}},
    )
    assert commands.boundary_checkpoints(agent, tid), "/use 轮结束必有 input 边界"
    text = commands.list_history(agent, tid)
    assert "/replay" in text and "/fork" in text
    assert "user: " in text, "input 边界标签应非空（末边界回落自身 values）"

    undo_out = commands.undo(agent, tid)
    assert undo_out.startswith("已撤回"), undo_out
    st = agent.get_state(config={"configurable": {"thread_id": tid}})
    assert not _skill_human_msgs(st), "undo 后 [skill:] 消息应被撤回"
