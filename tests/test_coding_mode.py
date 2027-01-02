"""#346 编码模式验收测试（AC1–AC4）。

纪律：
- 自建目录 tests/.tmp_coding_mode/<name>/<uuid8>（禁 tmp_path/mkdtemp——宿主
  base temp WinError-5 中毒史，AGENTS.md 测试纪律）；
- 快照锁 = 静态常量哈希（MAIN_SYSTEM_PROMPT / JARVIS_HARNESS_SUFFIX /
  TOOL_DESCRIPTION_OVERRIDES）+ 装配面名单（工具名 / 子代理名）——不做
  全文哈希：环境块含 sys.platform，跨平台（CI ubuntu vs 本机 win32）必漂移；
- explore 写拒绝 = 权限层断言（ExploreWriteGuard.wrap_tool_call 直驱，
  不靠提示词自觉）；
- C901 ≤ 10、无 noqa；纯内存 + 自建目录。
"""
import hashlib
import json
import os
import shutil
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from src import agent as agent_mod
from src.agent import (
    JARVIS_HARNESS_SUFFIX,
    MAIN_SYSTEM_PROMPT,
    TOOL_DESCRIPTION_OVERRIDES,
    _build_main_tools,
    _build_middleware_stack,
    _build_system_prompt,
)
from src.config import Config, load_config
from src.subagents import (
    EXPLORE_DENIED_TOOLS,
    ExploreWriteGuard,
    build_explore,
    build_general,
)

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))

# ---- AC1 快照锁常量（#346 开工基线 4a4a49a；助手模式提示词/纪律/描述逐字冻结。
# 有意修改助手模式时须同步更新本组哈希并在 PR 说明——锁测试的职责所在）----
# #348：execute 描述增 workdir/timeout/落盘三句 + harness 路径约定句同步（两哈希）；
# 第三件再增 read_file/edit_file/grep/glob 四键（OVERRIDES 哈希二次更新）；
# #355：edit_file/grep 描述改写为容差匹配 + 正则语义（OVERRIDES 哈希三次更新；
# prompt/suffix 未动，两哈希不变）
# #356：主代理工具清单增 question（助手/编码两模式注入，issue 要求）——
# 仅 _ASSISTANT_MAIN_TOOLS 快照更新；提示词/纪律/描述三哈希不受影响。
# #376：task 描述增 dev/verify/merge 工作流角色指引（何时用哪个角色 + 派活
# prompt 必含验收标准与 worktree 路径）——OVERRIDES 哈希四次更新；
# #379：主代理工具清单增合并队列 ×5（pr_status/ci_wait/merge_queue_enqueue/
# merge_queue_list/merge_queue_run，助手/编码两模式注入）——仅
# _ASSISTANT_MAIN_TOOLS 快照 + coding 内联清单更新；提示词/纪律/描述三哈希不变。
# #404：主代理工具清单 goal×4 → ×5（增 report_progress，助手模式注入/编码模式裁剪）——
# 仅 _ASSISTANT_MAIN_TOOLS 快照更新；提示词/纪律/描述三哈希不变（#356 先例）。
# prompt/suffix 未动，两哈希不变。
_ASSISTANT_PROMPT_SHA = "bb7c12490cf22258a86e8094eef3d45f3c12464eec485fc5d990941946e85421"
_ASSISTANT_SUFFIX_SHA = "1a38132b332eccfe2722283b2a2ba82701287250183a65392a40185930d5476d"
_ASSISTANT_OVERRIDES_SHA = "d18adea1a84d605ea818e11be3ceb892705a8f92bcb87a57e737c72ebd6b1c35"
_ASSISTANT_MAIN_TOOLS = [
    "ci_wait",
    "complete_goal",
    "create_goal",
    "get_goal",
    "merge_queue_enqueue",
    "merge_queue_list",
    "merge_queue_run",
    "pr_status",
    "question",
    "quick_search",
    "report_progress",
    "update_goal",
    "worktree_create",
    "worktree_list",
    "worktree_remove",
]
_GOAL_TOOLS = {"create_goal", "complete_goal", "get_goal", "update_goal", "report_progress"}
_FORBIDDEN = ("vault", "quick_search", "knowledge_keeper")


class _Case:
    """每用例自建目录（本机 pytest 基 temp 中毒 → 禁 tmp_path/mkdtemp）。"""

    def __init__(self, name: str) -> None:
        self.dir = os.path.join(_TESTS_DIR, ".tmp_coding_mode", name, uuid.uuid4().hex[:8])
        os.makedirs(self.dir, exist_ok=True)
        self.root = Path(self.dir)

    def cfg(self, mode: str = "assistant", **overrides) -> Config:
        return Config(
            project_root=self.root,
            base_url="https://fake/v1",
            api_key="sk",
            model_id="m-346",
            tavily_key="tvly",
            vault_path=None,
            memory_dir=self.root / "memory",
            checkpoint_db=self.root / "cp.sqlite",
            schedules_dir=self.root / "schedules",
            skills=(),
            mcps={},
            permissions={},
            hooks={},
            agents={},
            rag_ollama_base_url="http://localhost:11434",
            rag_embed_model="b",
            execution_max_steps=200,
            tui={},
            mode=mode,
            **overrides,
        )

    def teardown(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# AC1：assistant 模式快照锁（提示词 / 纪律 / 工具描述 / 工具集 / 子代理）
# ---------------------------------------------------------------------------


def test_assistant_prompt_snapshot_lock():
    assert _sha(MAIN_SYSTEM_PROMPT) == _ASSISTANT_PROMPT_SHA


def test_assistant_harness_suffix_snapshot_lock():
    assert _sha(JARVIS_HARNESS_SUFFIX) == _ASSISTANT_SUFFIX_SHA


def test_assistant_tool_descriptions_snapshot_lock():
    digest = _sha(json.dumps(TOOL_DESCRIPTION_OVERRIDES, ensure_ascii=False, sort_keys=True))
    assert digest == _ASSISTANT_OVERRIDES_SHA


def test_assistant_main_tools_snapshot():
    case = _Case("assistant_tools")
    try:
        names = sorted(t.name for t in _build_main_tools(case.cfg(), [], {}, None, "assistant"))
        assert names == _ASSISTANT_MAIN_TOOLS
    finally:
        case.teardown()


def test_assistant_subagents_snapshot():
    case = _Case("assistant_subagents")
    try:
        guards = agent_mod._build_guard_middlewares(case.cfg())
        first, second, extra = agent_mod._build_subagent_specs(case.cfg(), guards, None, "assistant")
        assert [first["name"], second["name"]] == ["researcher", "knowledge_keeper"]
        assert extra == []
    finally:
        case.teardown()


def test_assistant_system_prompt_contains_main_prompt_verbatim():
    """装配面守恒：_build_system_prompt(assistant) 逐字包含 MAIN_SYSTEM_PROMPT。

    #363: 稳定性排序后主提示词位于全文之首（日期段移到最末）。
    """
    case = _Case("assistant_prompt")
    try:
        prompt = _build_system_prompt(case.cfg(), None, "", "assistant")
        assert prompt.startswith("你是 JARVIS")
        assert MAIN_SYSTEM_PROMPT in prompt
        assert prompt.index("## 当前会话") > prompt.index(MAIN_SYSTEM_PROMPT)
    finally:
        case.teardown()


# ---------------------------------------------------------------------------
# AC2：coding 模式——提示词预算/禁词、工具裁剪、子代理面
# ---------------------------------------------------------------------------


def test_coding_system_prompt_within_2kb_no_forbidden():
    case = _Case("coding_prompt")
    try:
        prompt = _build_system_prompt(case.cfg("coding"), None, "", "coding")
        assert len(prompt.encode("utf-8")) <= 2048
        low = prompt.lower()
        for word in _FORBIDDEN:
            assert word not in low, f"coding 系统提示词含禁词 {word}"
    finally:
        case.teardown()


def test_coding_main_tools_trimmed_mcp_kept():
    """coding：quick_search/goal×5 不注入；MCP 保留（用户自配可能编码相关）；
    question 两模式都注入（#356 issue 要求）。"""
    from langchain_core.tools import StructuredTool
    from pydantic import BaseModel

    case = _Case("coding_tools")
    try:

        class _Args(BaseModel):
            query: str

        mcp = [
            StructuredTool(
                name="git_status", description="git status", args_schema=_Args,
                func=lambda query: "ok",
            )
        ]
        names = sorted(t.name for t in _build_main_tools(case.cfg("coding"), mcp, {}, None, "coding"))
        # #379: 合并队列 ×5 两模式都注入（coding 模式也在）
        assert names == ["ci_wait", "git_status", "merge_queue_enqueue", "merge_queue_list", "merge_queue_run", "pr_status", "question", "worktree_create", "worktree_list", "worktree_remove"]
        # 助手模式对照：同一 MCP 注入位，quick_search/goal 仍在
        assistant_names = sorted(
            t.name for t in _build_main_tools(case.cfg(), mcp, {}, None, "assistant")
        )
        assert "quick_search" in assistant_names
        assert _GOAL_TOOLS <= set(assistant_names)
        assert "git_status" in assistant_names
        assert "question" in assistant_names
    finally:
        case.teardown()


def test_coding_middleware_excludes_code_interpreter():
    """coding：eval（CodeInterpreterMiddleware）槽剔除；助手模式照常挂载。"""
    case = _Case("coding_mw")
    try:
        cfg = case.cfg("coding")
        model = agent_mod._make_model(cfg)
        guards = agent_mod._build_guard_middlewares(cfg)
        stack_c = _build_middleware_stack(cfg, model, None, guards, None, {}, None, [], None, "coding")
        assert not any(type(m).__name__ == "CodeInterpreterMiddleware" for m in stack_c)
        stack_a = _build_middleware_stack(cfg, model, None, guards, None, {}, None, [], None, "assistant")
        assert any(type(m).__name__ == "CodeInterpreterMiddleware" for m in stack_a)
        # 剔除只影响 code_interpreter 槽：其余规范槽相对序不变（coding = 助手栈减一槽）
        assert [type(m).__name__ for m in stack_c] == [
            n for n in (type(m).__name__ for m in stack_a) if n != "CodeInterpreterMiddleware"
        ]
    finally:
        case.teardown()


def test_coding_subagents_explore_general_only():
    case = _Case("coding_subagents")
    try:
        guards = agent_mod._build_guard_middlewares(case.cfg())
        first, second, extra = agent_mod._build_subagent_specs(
            case.cfg("coding"), guards, None, "coding"
        )
        assert [first["name"], second["name"]] == ["explore", "general"]
        assert extra == []
        # 两模式不混装：coding spec 无 researcher/knowledge_keeper 痕迹
        assert "researcher" not in json.dumps([first["description"], second["description"]], ensure_ascii=False)
    finally:
        case.teardown()


def test_build_agent_coding_spy_assembly(monkeypatch):
    """coding 全装配（spy 捕获 create_deep_agent 入参）：工具裁剪 + 子代理面 + GP 抑制。"""
    case = _Case("coding_build")
    captured: dict = {}
    try:
        from src.agent import create_deep_agent

        def spy(**kwargs):
            captured.update(kwargs)
            return create_deep_agent(**kwargs)

        monkeypatch.setattr(agent_mod, "create_deep_agent", spy)
        monkeypatch.setenv("JARVIS_HOME", str(case.root / "jh"))
        agent_mod.build_agent(case.cfg("coding"))
        tool_names = {t.name for t in captured.get("tools", [])}
        assert "quick_search" not in tool_names
        assert not (_GOAL_TOOLS & tool_names)
        sub_names = [s["name"] for s in captured.get("subagents", [])]
        assert sub_names == ["explore", "general"]  # 无 general-purpose（双层抑制）
        assert "coding" in captured.get("system_prompt", "") or "编码模式" in captured["system_prompt"]
    finally:
        case.teardown()


def test_build_agent_assistant_spy_gp_unchanged(monkeypatch):
    """助手模式全装配对照：GP + researcher + knowledge_keeper 照旧（AC1 装配面）。

    #376：子代理面追加 dev/verify/merge 工作流角色（assistant 模式注册；
    coding 面仍冻结 explore/general，见 test_build_agent_coding_spy_assembly）。
    """
    case = _Case("assistant_build")
    captured: dict = {}
    try:
        from src.agent import create_deep_agent

        def spy(**kwargs):
            captured.update(kwargs)
            return create_deep_agent(**kwargs)

        monkeypatch.setattr(agent_mod, "create_deep_agent", spy)
        monkeypatch.setenv("JARVIS_HOME", str(case.root / "jh"))
        agent_mod.build_agent(case.cfg("assistant"))
        tool_names = {t.name for t in captured.get("tools", [])}
        assert "quick_search" in tool_names
        assert _GOAL_TOOLS <= tool_names
        sub_names = [s["name"] for s in captured.get("subagents", [])]
        # #376：researcher/knowledge_keeper/GP 原样保留，末尾追加工作流三角色
        assert sub_names == [
            "general-purpose",
            "researcher",
            "knowledge_keeper",
            "dev",
            "verify",
            "merge",
        ]
    finally:
        case.teardown()


# ---------------------------------------------------------------------------
# AC3：/mode 切换（mode_switch 内核 + dispatch 换引用 + config 解析）
# ---------------------------------------------------------------------------


def test_mode_switch_kernel_query_switch_idempotent_invalid():
    from src import mode_switch

    ctx = SimpleNamespace(config=SimpleNamespace(mode="assistant"))
    agent = SimpleNamespace(_jarvis_rebuild_ctx=ctx)
    text, new = mode_switch.mode_command(agent, "/mode")
    assert "assistant" in text and new is None
    text, new = mode_switch.mode_command(agent, "/mode assistant", rebuild_ctx=ctx)
    assert "无需切换" in text and new is None
    text, new = mode_switch.mode_command(agent, "/mode bogus")
    assert "未知模式" in text and new is None
    text, new = mode_switch.mode_command(agent, "/mode coding assistant")
    assert "用法" in text and new is None
    # 无 _jarvis_rebuild_ctx（测试/第三方装配 agent）→ 回落 assistant 且拒绝切换
    bare = SimpleNamespace(_jarvis_rebuild_ctx=None)
    assert mode_switch.current_mode(bare) == "assistant"
    text, new = mode_switch.mode_command(bare, "/mode coding", rebuild_ctx=None)
    assert "无重建上下文" in text and new is None


def test_switch_mode_rebuild_replaces_config_shares_refs(monkeypatch):
    """重建切换：dataclasses.replace 换 mode，checkpointer/permission_state/模型按引用带过。"""
    from src import mode_switch

    case = _Case("switch_rebuild")
    captured: dict = {}
    sentinel = object()
    try:

        def _fake_build(cfg, **kwargs):
            captured["cfg"] = cfg
            captured.update(kwargs)
            return sentinel

        monkeypatch.setattr("src.agent.build_agent", _fake_build)
        cfg = case.cfg("assistant")
        state = {"yolo_threads": set()}
        ctx = SimpleNamespace(
            config=cfg,
            checkpointer="CKPT",
            store="STORE",
            permission_state=state,
            mcp_tools=None,
            jump_in_registry=None,
            profile_spec=None,
            background_registry=None,  # #364: RebuildContext 新字段（fake 与生产 dataclass 对齐）
        )
        agent = SimpleNamespace(_jarvis_model="MODEL", _jarvis_rebuild_ctx=ctx)
        text, new = mode_switch.switch_mode(agent, "coding", rebuild_ctx=ctx)
        assert new is sentinel
        assert "编码模式" in text
        assert captured["cfg"].mode == "coding"
        # 原 config 不被原地改动（replace 语义）
        assert cfg.mode == "assistant"
        assert captured["checkpointer"] == "CKPT"
        assert captured["store"] == "STORE"
        assert captured["permission_state"] is state  # 共享引用（审批状态不丢）
        assert captured["model"] == "MODEL"  # 模型实例复用（/model live 档位随带）
        assert captured["background_registry"] is None  # #364: 注册表按引用透传
        assert (
            mode_switch.current_mode(
                SimpleNamespace(_jarvis_rebuild_ctx=SimpleNamespace(config=captured["cfg"]))
            )
            == "coding"
        )
    finally:
        case.teardown()


def test_dispatch_mode_command_swaps_agent_box(monkeypatch):
    from src import commands

    case = _Case("dispatch_mode")
    captured: dict = {}
    try:
        sentinel = object()

        def _fake_build(cfg, **kwargs):
            captured["cfg"] = cfg
            return sentinel

        monkeypatch.setattr("src.agent.build_agent", _fake_build)
        ctx = SimpleNamespace(
            config=case.cfg("assistant"),
            checkpointer=None,
            store=None,
            permission_state={},
            mcp_tools=None,
            jump_in_registry=None,
            profile_spec=None,
            background_registry=None,  # #364: RebuildContext 新字段（fake 与生产 dataclass 对齐）
        )
        agent = SimpleNamespace(_jarvis_model=None, _jarvis_rebuild_ctx=ctx)
        box = [agent]
        text, new_tid, replay = commands.dispatch_command(
            agent, "t1", "/mode coding", None, agent_box=box
        )
        assert "编码模式" in text
        assert (new_tid, replay) == (None, None)
        assert box[0] is sentinel  # 重建后调用方换引用
        assert captured["cfg"].mode == "coding"
    finally:
        case.teardown()


def test_dispatch_mode_command_no_agent_box(monkeypatch):
    """无 agent_box（GUI 旧路径等）：切换文案照常返回，引用不换（不炸）。"""
    from src import commands

    case = _Case("dispatch_mode_nobox")
    try:
        monkeypatch.setattr(
            "src.agent.build_agent", lambda cfg, **kw: SimpleNamespace(mode=cfg.mode)
        )
        ctx = SimpleNamespace(
            config=case.cfg("assistant"),
            checkpointer=None,
            store=None,
            permission_state={},
            mcp_tools=None,
            jump_in_registry=None,
            profile_spec=None,
            background_registry=None,  # #364: RebuildContext 新字段（fake 与生产 dataclass 对齐）
        )
        agent = SimpleNamespace(_jarvis_model=None, _jarvis_rebuild_ctx=ctx)
        text, new_tid, replay = commands.dispatch_command(agent, "t1", "/mode coding", None)
        assert "编码模式" in text
        assert (new_tid, replay) == (None, None)
    finally:
        case.teardown()


def test_config_mode_parse_valid_invalid_default(monkeypatch):
    """jarvis.json 顶层 mode：coding 生效 / 非法告警回落 / 缺省 assistant。"""
    case = _Case("config_mode")
    try:
        # 全局 ~/.jarvis/jarvis.json 合并隔离（真实全局配置若含 mode 键会污染断言）
        monkeypatch.setenv("JARVIS_HOME", str(case.root / "jh"))
        env_overrides = {
            "BASE_URL": "https://fake/v1",
            "API_KEY": "sk",
            "MODEL_ID": "m",
            "TAVILY_KEY": "tvly",
        }
        json_path = case.root / "jarvis.json"
        json_path.write_text(json.dumps({"mode": "coding"}), encoding="utf-8")
        cfg = load_config(
            env_file=case.root / ".env",
            json_file=json_path,
            env_overrides=env_overrides,
        )
        assert cfg.mode == "coding"
        json_path.write_text(json.dumps({"mode": "bogus"}), encoding="utf-8")
        cfg2 = load_config(
            env_file=case.root / ".env",
            json_file=json_path,
            env_overrides=env_overrides,
        )
        assert cfg2.mode == "assistant"  # 非法回落，不炸启动
        json_path.write_text(json.dumps({}), encoding="utf-8")
        cfg3 = load_config(
            env_file=case.root / ".env",
            json_file=json_path,
            env_overrides=env_overrides,
        )
        assert cfg3.mode == "assistant"  # 缺省
        # dataclasses.replace 与 /mode 重建路径同形（Config 是 dataclass）
        assert replace(cfg3, mode="coding").mode == "coding"
    finally:
        case.teardown()


# ---------------------------------------------------------------------------
# AC4：explore 写操作被拒（权限层断言，不靠提示词自觉）
# ---------------------------------------------------------------------------


class _Req:
    def __init__(self, name: str, args: dict):
        self.tool_call = {"name": name, "args": args, "id": "tc-346"}


def test_explore_guard_denies_write_tools():
    """write_file/edit_file/delete/execute 全拦（error ToolMessage）；只读放行。"""
    from langchain_core.messages import ToolMessage

    guard = ExploreWriteGuard()
    for tool in sorted(EXPLORE_DENIED_TOOLS):
        req = _Req(tool, {})
        out = guard.wrap_tool_call(req, handler=lambda r: "SHOULD_NOT_RUN")
        assert isinstance(out, ToolMessage), tool
        assert out.status == "error"
        assert "只读" in out.content
        assert tool in out.content
    # 只读工具放行到 handler
    for tool in ("read_file", "grep", "glob", "ls"):
        req = _Req(tool, {})
        out = guard.wrap_tool_call(req, handler=lambda r: "OK")
        assert out == "OK", tool


def test_explore_spec_wires_guard_and_whitelist():
    """explore spec：guard 在 middleware 栈内 + 显式空 tools 白名单（#287）。"""
    spec = build_explore()
    assert spec["name"] == "explore"
    assert spec["tools"] == []
    assert any(isinstance(m, ExploreWriteGuard) for m in spec["middleware"])
    general = build_general()
    assert general["name"] == "general"
    assert general["tools"] == []
    assert not any(isinstance(m, ExploreWriteGuard) for m in general["middleware"])
