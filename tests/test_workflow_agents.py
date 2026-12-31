"""#376 工作流角色子代理（dev/verify/merge）——spec 形态 / 工具清单 / 权限层拦截 / 结论格式 / 角色模型 / 保留名。

AC 映射（issue #376）：
- AC1 task 派发三角色 + 工具清单断言（verify 无 write/edit、merge 无文件写工具）
  → test_workflow_specs_* / test_filesystem_middleware_whitelist_* /
    test_build_agent_registers_workflow_roles_*；
- AC2 verify 尝试 edit_file 被权限层拒绝（脚本化，非模型自觉）
  → test_workflow_guard_denies_write_tools / test_readonly_role_write_call_rejected_end_to_end；
- AC3 verify 输出含三态结论 + head SHA（脚本化 mock 格式断言）
  → test_verify_conclusion_* / test_verify_prompt_requires_* / test_verify_pipeline_output_*；
- AC4 agents.verify.model 配置即使用（mock 断言调用目标），未配置继承主模型
  → test_role_model_used_when_configured / test_role_model_construction_failure_*；
- 保留名 / 角色配置面 / task 描述 → test_reserved_names_* / test_role_config_* /
    test_task_description_documents_workflow_roles。

纪律：tests/.tmp_workflow_agents/<uuid8> 自建目录（os.makedirs，禁用 tmp_path/mkdtemp），
每个用例 teardown rmtree。
"""
from __future__ import annotations

import dataclasses
import logging
import os
import shutil
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.language_models.chat_models import (
    BaseChatModel,
    ChatGeneration,
    ChatResult,
)
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver

from src.workflow_agents import (
    DEV_DESCRIPTION,
    DEV_PROMPT,
    MERGE_DESCRIPTION,
    MERGE_PROMPT,
    VERIFY_CONCLUSION_RE,
    VERIFY_CONCLUSIONS,
    VERIFY_DESCRIPTION,
    VERIFY_PROMPT,
    WORKFLOW_READONLY_DENIED_TOOLS,
    WORKFLOW_READONLY_FS_TOOLS,
    WORKFLOW_ROLES,
    WorkflowWriteGuard,
    apply_prompt_extra,
    build_merge,
    build_verify,
    build_workflow_specs,
    role_config,
)

TMP_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".tmp_workflow_agents")


def _scratch() -> str:
    """每用例自建目录（本机 pytest 基 temp 目录中毒 → 禁用 tmp_path/mkdtemp）。"""
    d = os.path.join(TMP_ROOT, uuid.uuid4().hex[:8])
    os.makedirs(d, exist_ok=True)
    return d


class _ScriptedModel(BaseChatModel):
    """第一轮发指定工具调用（tool_name 空则不发）；其后返回 final 回复。"""

    tool_name: str = ""
    tool_args: dict = {}
    final: str = "done"
    calls: int = 0

    def bind_tools(self, tools, **kw):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kw):
        self.calls += 1
        if self.calls == 1 and self.tool_name:
            m = AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": self.tool_name,
                        "args": self.tool_args,
                        "id": "tc-376",
                        "type": "tool_call",
                    }
                ],
            )
        else:
            m = AIMessage(content=self.final)
        return ChatResult(generations=[ChatGeneration(message=m)])

    @property
    def _llm_type(self):
        return "scripted-376"


class _Req:
    """GuardMiddleware.wrap_tool_call 直驱请求（test_coding_mode._Req 同款）。"""

    def __init__(self, name: str, args: dict):
        self.tool_call = {"name": name, "args": args, "id": "tc-376"}


def _backend_for(root: str):
    from deepagents.backends import FilesystemBackend

    return FilesystemBackend(root_dir=root, virtual_mode=False)


# ---------------------------------------------------------------------------
# AC1：spec 形态 + 工具清单（verify/merge 只读，dev 全量文件工具）
# ---------------------------------------------------------------------------


def test_workflow_specs_order_and_shapes():
    """build_workflow_specs 注册顺序 = dev/verify/merge；显式空白名单（#287）。"""
    specs = build_workflow_specs(None)
    assert [s["name"] for s in specs] == ["dev", "verify", "merge"]
    dev, verify, merge = specs
    for s in specs:
        assert s["tools"] == []  # #287：收口主代理工具继承
        assert s["description"]
        assert s["system_prompt"]
    # dev 可写：无 fs_tools 限制（FilesystemMiddleware 默认全量供给）
    assert "fs_tools" not in dev
    assert not any(isinstance(m, WorkflowWriteGuard) for m in dev["middleware"])
    # verify/merge 只读：fs_tools 白名单无写类工具 + WorkflowWriteGuard 殿后
    for s in (verify, merge):
        assert s["fs_tools"] == list(WORKFLOW_READONLY_FS_TOOLS)
        assert not set(WORKFLOW_READONLY_DENIED_TOOLS) & set(s["fs_tools"])
        assert isinstance(s["middleware"][-1], WorkflowWriteGuard)


def test_filesystem_middleware_whitelist_omits_write_tools():
    """fs_tools 白名单 → FilesystemMiddleware 工具清单级强制（deepagents 语义：
    清单外工具实例根本不创建）；缺省（无 tools 键）= 全量供给（dev/既有子代理不变）。"""
    d = _scratch()
    try:
        backend = _backend_for(d)
        from deepagents.middleware.filesystem import FilesystemMiddleware

        mw = FilesystemMiddleware(
            backend=backend, _permissions=None, tools=list(WORKFLOW_READONLY_FS_TOOLS)
        )
        names = {t.name for t in mw.tools}
        assert not {"write_file", "edit_file", "delete"} & names
        assert {"ls", "read_file", "glob", "grep", "execute"} <= names
        full = FilesystemMiddleware(backend=backend, _permissions=None)
        assert {"write_file", "edit_file", "delete"} <= {t.name for t in full.tools}
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _spy_build_agent(monkeypatch, model_calls):
    """build_agent 装配 spy（test_question_tool 同款缝）：捕获传给
    wrap_subagents_with_hitl 的 raw specs；_make_model 替换为记录器。"""
    import src.agent as agent_mod
    from tests.conftest import stub_subagent_capture

    captured: dict = {}

    def spy_wrap(**kwargs):
        captured["specs"] = kwargs.get("specs")
        return []

    def spy_create(**kwargs):
        captured["create"] = kwargs
        return SimpleNamespace()

    def fake_make_model(config, model_id=None):
        model_calls.append(model_id)
        return SimpleNamespace(kind="model-376", model_id=model_id)

    monkeypatch.setattr(agent_mod, "wrap_subagents_with_hitl", spy_wrap)
    monkeypatch.setattr(agent_mod, "create_deep_agent", spy_create)
    monkeypatch.setattr(agent_mod, "_make_model", fake_make_model)
    stub_subagent_capture(monkeypatch)
    return captured


def _fake_cfg(root: str, **overrides):
    from tests.conftest import make_fake_config

    cfg = make_fake_config(Path(root))
    return dataclasses.replace(cfg, **overrides) if overrides else cfg


def test_build_agent_registers_workflow_roles_assistant(monkeypatch):
    """AC1：assistant 模式 task 子代理面 = researcher + knowledge_keeper +
    dev/verify/merge（内置三角色不被 config_subagents 挤掉，顺序殿后）。"""
    import src.agent as agent_mod

    d = _scratch()
    monkeypatch.setenv("JARVIS_HOME", os.path.join(d, "jh"))
    captured = _spy_build_agent(monkeypatch, [])
    try:
        from src.permissions import build_permission_interrupts
        from tests.test_agent import ToolCapableFake

        _, state = build_permission_interrupts(None, project_root=Path(d))
        agent_mod.build_agent(
            _fake_cfg(d), model=ToolCapableFake(reply="ok"), permission_state=state
        )
        names = [s["name"] for s in captured["specs"]]
        assert names == ["researcher", "knowledge_keeper", "dev", "verify", "merge"]
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_build_agent_coding_mode_no_workflow_roles(monkeypatch):
    """#346 不混装硬约束：coding 子代理面冻结 explore/general，无工作流角色。"""
    import src.agent as agent_mod

    d = _scratch()
    monkeypatch.setenv("JARVIS_HOME", os.path.join(d, "jh"))
    captured = _spy_build_agent(monkeypatch, [])
    try:
        from src.permissions import build_permission_interrupts
        from tests.test_agent import ToolCapableFake

        _, state = build_permission_interrupts(None, project_root=Path(d))
        agent_mod.build_agent(
            _fake_cfg(d, mode="coding"),
            model=ToolCapableFake(reply="ok"),
            permission_state=state,
        )
        names = [s["name"] for s in captured["specs"]]
        assert names == ["explore", "general"]
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------------------
# AC2：verify/merge 写类调用被权限层拒绝（脚本化断言，非模型自觉）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["verify", "merge"])
def test_workflow_guard_denies_write_tools(role):
    """WorkflowWriteGuard 直驱：写类全拦（error ToolMessage，handler 不执行）；
    只读 + execute 放行（verify 实跑测试 / merge 跑 git 查询是本职）。"""
    guard = WorkflowWriteGuard(role, "hint-376")
    for tool in sorted(WORKFLOW_READONLY_DENIED_TOOLS):
        out = guard.wrap_tool_call(_Req(tool, {}), handler=lambda r: "SHOULD_NOT_RUN")
        assert isinstance(out, ToolMessage), tool
        assert out.status == "error"
        assert "不允许修改代码" in out.content
        assert "hint-376" in out.content
    for tool in ("ls", "read_file", "glob", "grep", "execute"):
        assert guard.wrap_tool_call(_Req(tool, {}), handler=lambda r: "ok") == "ok"


@pytest.mark.parametrize(
    "role,tool",
    [("verify", "edit_file"), ("verify", "write_file"), ("merge", "write_file")],
)
def test_readonly_role_write_call_rejected_end_to_end(role, tool):
    """AC2 端到端：脚本化模型在编译子代理图里发写类工具调用 → 权限层拦截
    （error ToolMessage），目标文件不被创建；模型收到拒绝后正常收尾。"""
    from src.subagent_hitl import _build_inner

    d = _scratch()
    ws = os.path.join(d, "ws")
    os.makedirs(ws, exist_ok=True)
    try:
        spec = build_verify() if role == "verify" else build_merge()
        model = _ScriptedModel(
            tool_name=tool,
            tool_args={
                "file_path": "x.py",
                "old_string": "a",
                "new_string": "b",
                "content": "x",
            },
            final="结论：PASS @ abc1234def",
        )
        inner = _build_inner(
            spec=spec,
            model=model,
            default_tools=[],
            interrupt_on=None,
            checkpointer=InMemorySaver(),
            backend=_backend_for(ws),
        )
        res = inner.invoke(
            {"messages": [{"role": "user", "content": "改一下 x.py"}]},
            config={"configurable": {"thread_id": f"t-{role}-{tool}"}},
        )
        msgs = res.get("messages", [])
        errs = [m for m in msgs if isinstance(m, ToolMessage) and m.status == "error"]
        assert errs, f"未见拒绝 ToolMessage：{[getattr(m, 'content', m) for m in msgs]}"
        assert "权限层禁止" in errs[0].content
        assert tool in errs[0].content
        assert not os.path.exists(os.path.join(ws, "x.py"))
        # 拒绝后模型仍收尾（流程不炸）
        assert any(
            isinstance(m, AIMessage) and "PASS @ abc1234def" in str(m.content)
            for m in msgs
        )
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------------------
# AC3：verify 结论三选一 + head SHA（脚本化 mock 格式断言）
# ---------------------------------------------------------------------------


def test_verify_conclusion_regex_three_way():
    """结论行解析：PASS/PASS+NOTES/FAIL 三态 + 7–40 位 hex SHA；非法形态不匹配。"""
    sha40 = "a" * 40
    cases = [
        ("结论：PASS @ abc1234def", ("PASS", "abc1234def")),
        (f"结论：PASS+NOTES @ {sha40}", ("PASS+NOTES", sha40)),
        ("FAIL @ 1234567", ("FAIL", "1234567")),
    ]
    for text, expected in cases:
        m = VERIFY_CONCLUSION_RE.search(text)
        assert m is not None, text
        assert m.groups() == expected
    # PASS+NOTES 不得被截读成 PASS（最长分支优先）
    assert VERIFY_CONCLUSION_RE.search("PASS+NOTES @ abc1234").group(1) == "PASS+NOTES"
    assert VERIFY_CONCLUSION_RE.search("结论：MAYBE @ abc1234") is None
    assert VERIFY_CONCLUSION_RE.search("PASS 没有 sha") is None
    assert VERIFY_CONCLUSION_RE.search("PASS @ xyz") is None  # 非 hex / 太短


def test_verify_prompt_requires_three_way_and_sha():
    """提示词红线（docs/agent-workflow.md §4）：三态结论 + 绑定 head SHA + 严格输出格式。"""
    for c in VERIFY_CONCLUSIONS:
        assert c in VERIFY_PROMPT
    assert "head SHA" in VERIFY_PROMPT
    assert "结论：" in VERIFY_PROMPT
    assert "PASS/PASS+NOTES/FAIL" in VERIFY_DESCRIPTION
    assert "head SHA" in VERIFY_DESCRIPTION


@pytest.mark.parametrize("conclusion", VERIFY_CONCLUSIONS)
def test_verify_pipeline_output_matches_conclusion_format(conclusion):
    """AC3 端到端：脚本化模型输出经编译子代理管线后，最终消息仍可被
    VERIFY_CONCLUSION_RE 解析出（结论, SHA）——#379 合并队列核对的同款口径。"""
    from src.subagent_hitl import _build_inner

    d = _scratch()
    try:
        sha = "b" * 40
        final = f"结论：{conclusion} @ {sha}\n## 逐条核查\n- AC1：核实 —— 证据：pytest 全绿"
        inner = _build_inner(
            spec=build_verify(),
            model=_ScriptedModel(final=final),
            default_tools=[],
            interrupt_on=None,
            checkpointer=InMemorySaver(),
            backend=_backend_for(d),
        )
        res = inner.invoke(
            {"messages": [{"role": "user", "content": "核查 AC"}]},
            config={"configurable": {"thread_id": "t-conclusion"}},
        )
        texts = [
            str(m.content)
            for m in res.get("messages", [])
            if isinstance(m, AIMessage) and m.content
        ]
        assert texts, "管线未产出最终回复"
        m = VERIFY_CONCLUSION_RE.search(texts[-1])
        assert m is not None, texts[-1]
        assert m.groups() == (conclusion, sha)
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------------------
# AC4：agents.<role>.model 配置即使用；未配置/构造失败继承主模型
# ---------------------------------------------------------------------------


def test_role_model_used_when_configured(monkeypatch):
    """AC4：agents.verify.model 设置 → verify spec 持该专用模型（_make_model
    以该 model_id 被调用）；未配置角色与既有子代理无 model 键（继承主模型）。"""
    import src.agent as agent_mod

    d = _scratch()
    monkeypatch.setenv("JARVIS_HOME", os.path.join(d, "jh"))
    model_calls: list = []
    captured = _spy_build_agent(monkeypatch, model_calls)
    try:
        from src.permissions import build_permission_interrupts
        from tests.test_agent import ToolCapableFake

        _, state = build_permission_interrupts(None, project_root=Path(d))
        cfg = _fake_cfg(d, agents={"verify": {"model": "role-model-376"}})
        agent_mod.build_agent(
            cfg, model=ToolCapableFake(reply="ok"), permission_state=state
        )
        specs = {s["name"]: s for s in captured["specs"]}
        assert model_calls == ["role-model-376"]  # 仅角色模型走 _make_model
        assert specs["verify"]["model"].model_id == "role-model-376"
        # 未配置角色 / 既有子代理：无 model 键 = 继承主模型（spec 语义）
        for name in ("dev", "merge", "researcher", "knowledge_keeper"):
            assert "model" not in specs[name], name
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_role_model_construction_failure_falls_back(caplog):
    """#292 回落范式：角色专用模型构造抛异常 → 告警 + 无 model 键（继承主模型），
    不炸装配。"""
    def boom(model_id):
        raise ValueError("gateway unreachable")

    with caplog.at_level(logging.WARNING, logger="src.workflow_agents"):
        specs = build_workflow_specs(
            {"dev": {"model": "bad-model"}}, model_factory=boom
        )
    assert all(s.get("model") is None for s in specs)
    assert any("构造失败" in r.getMessage() for r in caplog.records)


def test_role_prompt_extra_append_not_overwrite():
    """agents.<role>.prompt_extra = append 语义：内置红线逐字保留，用户段后置。"""
    specs = build_workflow_specs({"verify": {"prompt_extra": "EXTRA-376 标记"}})
    p = specs[1]["system_prompt"]  # verify
    assert "EXTRA-376 标记" in p
    assert "只按验收标准（AC）逐条核查" in p  # 内置红线原样
    assert p.index("只按验收标准（AC）逐条核查") < p.index("EXTRA-376 标记")


def test_role_config_parsing():
    """role_config：缺配置/非 dict/空值 → 两键空串（继承 + 原样）；值 strip。"""
    empty = {"model": "", "prompt_extra": ""}
    assert role_config(None, "dev") == empty
    assert role_config("not-a-dict", "dev") == empty
    assert role_config({"dev": "not-a-dict"}, "dev") == empty
    assert role_config({"dev": {}}, "dev") == empty
    assert role_config({"dev": {"model": " m ", "prompt_extra": " e "}}, "dev") == {
        "model": "m",
        "prompt_extra": "e",
    }
    # 非角色键不串读
    assert role_config({"other": {"model": "x"}}, "dev") == empty


def test_apply_prompt_extra_semantics():
    assert apply_prompt_extra("base", None) == "base"
    assert apply_prompt_extra("base", "   ") == "base"
    out = apply_prompt_extra("红线内容", "extra")
    assert out.startswith("红线内容")  # 内置段逐字保留
    assert out.endswith("extra")
    assert "不覆盖" in out  # 用户段带语义标记


# ---------------------------------------------------------------------------
# 保留名 / task 描述 / 提示词红线锁定
# ---------------------------------------------------------------------------


def test_reserved_names_include_workflow_roles():
    """dev/verify/merge 列保留名：同名自定义子代理拒收（防遮蔽内置角色）。"""
    from src.config_agents import RESERVED_AGENT_NAMES, build_config_subagents

    assert set(WORKFLOW_ROLES) <= RESERVED_AGENT_NAMES
    specs = build_config_subagents(
        {
            "verify": {"description": "d", "system_prompt": "s"},  # 保留名 → 拒收
            "custom": {"description": "d", "system_prompt": "s"},  # 正常追加
        },
        default_deny_middleware=None,
    )
    assert [s["name"] for s in specs] == ["custom"]


def test_task_description_documents_workflow_roles():
    """task 工具描述（assistant 覆盖）：何时用哪个角色 + 派活 prompt 必含
    验收标准与 worktree 路径（issue #376 要求）。"""
    from src.agent import TOOL_DESCRIPTION_OVERRIDES

    desc = TOOL_DESCRIPTION_OVERRIDES["task"]
    for role in WORKFLOW_ROLES:
        assert role in desc, role
    assert "acceptance criteria" in desc
    assert "worktree" in desc
    # 研究/沉淀旧指引保留（不因新角色丢失）
    assert "researcher" in desc and "knowledge_keeper" in desc


def test_dev_prompt_redlines():
    """dev 红线（docs/agent-workflow.md §0/§1.4/§2/§3）：范围锁定 / worktree /
    统一检查入口 / 失败纪律。"""
    for needle in (
        "只做被分配的 issue",
        "worktree",
        "python scripts/check.py --fast",
        "验收标准",
    ):
        assert needle in DEV_PROMPT, needle
    assert "dev" in DEV_DESCRIPTION.lower() or "开发" in DEV_DESCRIPTION


def test_merge_prompt_redlines():
    """merge 红线（docs/agent-workflow.md §0/§4/§5）：四件事 / 不合并自己写的 PR /
    人确认 / SHA 不匹配不进队列。"""
    for needle in (
        "合并队列",
        "不得合并自己写的 PR",
        "人确认",
        "CI",
        "head SHA 不匹配",
    ):
        assert needle in MERGE_PROMPT, needle
    assert "文件写工具" in MERGE_DESCRIPTION or "无文件写" in MERGE_DESCRIPTION
