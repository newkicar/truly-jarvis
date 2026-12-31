"""#181: build_agent 重构——运行时元数据契约 + 主代理中间件栈形状回归。

覆盖：
- _jarvis_* 属性名契约（消费者：streaming.force_handoff / finalize_turn stat /
  /model 重建回落 / scheduler autonomy）；
- RebuildContext 共享引用语义（外部 permission_state 分支）；
- 主代理中间件栈顺序与形状（事件适配/审批/收尾装配纪律）。

纪律：禁用 tmp_path / tempfile.mkdtemp（本机 pytest tmp 目录 WinError 5 中毒）；
用 os.makedirs 自建临时目录，fixture teardown 删除。
"""

import os
import shutil
import tempfile
import time
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore

from src.agent import build_agent
from src.permissions import build_permission_interrupts
from tests.conftest import make_fake_config
from tests.test_agent import ToolCapableFake

_I181_SEQ = 0


def _i181_base() -> str:
    """自建临时目录（非 pytest tmp_path）：base + jh/ vault/ memory/ 子目录。"""
    global _I181_SEQ
    _I181_SEQ += 1
    name = f"jarvis_i181_{os.getpid()}_{int(time.time() * 1000)}_{_I181_SEQ}"
    base = os.path.join(tempfile.gettempdir(), name)
    os.makedirs(base, exist_ok=True)
    for sub in ("jh", "vault", "memory"):
        os.makedirs(os.path.join(base, sub), exist_ok=True)
    return base


@pytest.fixture
def i181_agent(monkeypatch):
    base = _i181_base()
    try:
        monkeypatch.setenv("JARVIS_HOME", os.path.join(base, "jh"))
        cfg = make_fake_config(Path(base))
        _, state = build_permission_interrupts(cfg.permissions)
        agent = build_agent(cfg, model=ToolCapableFake(reply="ok"), permission_state=state)
        yield agent, cfg, state
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_runtime_metadata_contract(i181_agent):
    """_jarvis_* 属性名是兼容契约；重构后须原样保持且取值正确。"""
    agent, cfg, state = i181_agent
    assert agent._jarvis_model is not None
    assert agent._jarvis_checkpoint_warn_gb == cfg.execution_checkpoint_warn_gb
    assert agent._jarvis_profile_snapshot is None
    assert isinstance(agent._jarvis_middlewares, list)
    ctx = agent._jarvis_rebuild_ctx
    assert ctx.permission_state is state
    assert ctx.mcp_tools is None
    assert ctx.profile_spec is None
    assert isinstance(ctx.checkpointer, InMemorySaver)
    assert isinstance(ctx.store, InMemoryStore)
    assert agent.permission_state is state


def test_middleware_stack_shape(i181_agent):
    """主代理中间件栈形状：外层→内层顺序 + 必在/必不在（#181 形状测试）。"""
    agent, _, _ = i181_agent
    names = [type(m).__name__ for m in agent._jarvis_middlewares]
    assert names[0] == "ToolErrorBoundaryMiddleware"
    assert names[1] == "ExecuteWorkdirMiddleware"  # #348：workdir 透传槽（boundary 仍最外）
    assert names[2] == "WorktreeIsolationMiddleware"  # #377：worktree 隔离（execute_workdir 内层）
    assert names[3] == "ToolResultGuardMiddleware"
    assert names[-1] == "SystemHeadMiddleware"
    # 停滞→无进展→doom-loop→截断 四级守卫链，相对顺序固定（内层收尾次序）。
    order = [
        "StagnationGuardMiddleware",
        "NoProgressGuardMiddleware",
        "DoomLoopMiddleware",
        "TruncationGuardMiddleware",
    ]
    positions = [names.index(n) for n in order]
    assert positions == sorted(positions), f"停滞/拦截链顺序破坏: {names}"
    for present in (
        "PlanModeMiddleware",
        "SideTaskGuardMiddleware",
        "VaultWriteGuardMiddleware",
        "InboxSnapshotMiddleware",
        "MediaGuardMiddleware",
        "StepBudgetMiddleware",
        "JarvisSkillsMiddleware",
        "DeprecatedPathMiddleware",
        "SystemContextEnforcerMiddleware",
        "SanitizeHistoryMiddleware",
        "TodoListMiddleware",
        "PermissionDenyMiddleware",
    ):
        assert present in names, f"主代理中间件栈缺失 {present}: {names}"
    # fixture 未传 jump_in_registry → 不应挂 MessageQueueJumpInMiddleware
    assert "MessageQueueJumpInMiddleware" not in names


def test_shared_state_references(i181_agent):
    """外部 permission_state 引用共享：agent / RebuildContext 持同一 dict。"""
    agent, _, state = i181_agent
    assert agent.permission_state is state
    assert agent._jarvis_rebuild_ctx.permission_state is state
