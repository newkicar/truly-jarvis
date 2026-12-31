"""端到端 HITL 审批流程测试。

用 fake 模型触发 execute tool call，验证：
1. interrupt 被触发（stream.interrupted）
2. cli_approval.cli_handle_interrupts 能收集决策（#302 D1：原 main.py 死代码审批闭包
   与两个 live 内联闭包归一）
3. Command(resume) 续跑成功
"""
import warnings
from dataclasses import replace

warnings.filterwarnings("ignore")

from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402

from src.agent import build_agent  # noqa: E402
from tests.conftest import make_fake_config  # noqa: E402


class ToolCallingFake(BaseChatModel):
    """第一次返回 execute tool call（触发审批），之后返回普通回复。"""

    calls: int = 0

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls += 1
        if self.calls == 1:
            return ChatResult(
                generations=[
                    ChatGeneration(
                        message=AIMessage(
                            content="",
                            tool_calls=[
                                {
                                    "name": "execute",
                                    "args": {"command": "echo hello"},
                                    "id": "call-1",
                                    "type": "tool_call",
                                }
                            ],
                        )
                    )
                ]
            )
        return ChatResult(
            generations=[ChatGeneration(message=AIMessage(content="完成"))]
        )

    @property
    def _llm_type(self) -> str:
        return "tool-calling-fake"




def _fake_config(tmp_path):
    return replace(make_fake_config(tmp_path), permissions={"execute": "ask"})


def test_hitl_interrupt_triggers_and_resumes(tmp_path, monkeypatch):
    """执行审批中断 → 批准 → 续跑完成。"""
    import src.cli_approval as cli_approval

    cfg = _fake_config(tmp_path)
    model = ToolCallingFake()
    agent = build_agent(cfg, model=model)

    # 模拟审批输入：第一次 approve
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    # #199: 模拟交互终端——非交互 stdin（CI/pytest）下守卫会安全拒绝，输入模拟不生效
    # #302 D1: 审批簇已外移 src.cli_approval（stub 拦截面同步切换）
    monkeypatch.setattr(cli_approval, "is_noninteractive_stdin", lambda: False)

    config = {"configurable": {"thread_id": "hitl-test"}, "recursion_limit": 40}
    stream = agent.stream_events(
        {"messages": [{"role": "user", "content": "运行命令"}]},
        version="v3",
        config=config,
    )
    for _kind, _item in stream.interleave("messages", "tool_calls", "subagents"):
        pass

    assert stream.interrupted, "应触发审批中断"
    assert stream.interrupts, "应有中断信息"

    # 提取中断，走 CLI 审批处理（模拟输入 y）
    resume = cli_approval.cli_handle_interrupts(stream.interrupts, permission_state=None)
    assert resume is not None
    assert resume["decisions"][0]["type"] == "approve"

    # 用决策续跑
    from langgraph.types import Command

    stream2 = agent.stream_events(
        Command(resume=resume),
        version="v3",
        config=config,
    )
    texts = []
    for kind, item in stream2.interleave("messages", "tool_calls", "subagents"):
        if kind == "messages":
            texts.extend(item.text)
    assert "完成" in "".join(texts) or not stream2.interrupted


def test_hitl_reject_returns_rejection(tmp_path, monkeypatch):
    """拒绝审批 → 决策带 reject 消息。"""
    import src.cli_approval as cli_approval

    cfg = _fake_config(tmp_path)
    model = ToolCallingFake()
    agent = build_agent(cfg, model=model)
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")

    config = {"configurable": {"thread_id": "hitl-reject"}, "recursion_limit": 40}
    stream = agent.stream_events(
        {"messages": [{"role": "user", "content": "运行命令"}]},
        version="v3",
        config=config,
    )
    for _kind, _item in stream.interleave("messages", "tool_calls", "subagents"):
        pass

    assert stream.interrupted
    resume = cli_approval.cli_handle_interrupts(stream.interrupts, permission_state=None)
    assert resume["decisions"][0]["type"] == "reject"
    assert "拒绝" in resume["decisions"][0]["message"]


def _fake_interrupt(tool="execute", args=None):
    return type(
        "Interrupt",
        (),
        {"value": {"action_requests": [{"name": tool, "args": args or {"command": "ls"}}]}},
    )()


def test_cli_handle_interrupts_edit_returns_edited_action(monkeypatch):
    """CLI e：编辑参数 → resume 带 edited_action。"""
    from src import cli_approval

    interrupts = [_fake_interrupt("execute", {"command": "rm -rf /"})]
    inputs = iter(["e", "echo safe"])
    real_cli = cli_approval.cli_prompt_action

    def inject_input_cli(inv, **kwargs):
        return real_cli(
            inv,
            permission_state=kwargs.get("permission_state"),
            input_fn=lambda _: next(inputs),
        )

    monkeypatch.setattr(cli_approval, "cli_prompt_action", inject_input_cli)
    resume = cli_approval.cli_handle_interrupts(
        interrupts, permission_state={"default": "ask", "tools": {}}
    )
    assert resume is not None
    decision = resume["decisions"][0]
    assert decision["type"] == "edit"
    assert decision["edited_action"]["name"] == "execute"
    assert decision["edited_action"]["args"]["command"] == "echo safe"


def test_cli_handle_interrupts_always_approve_defers_state_and_json(monkeypatch, tmp_path):
    """CLI a + 「全」：#350 两阶段提交——收集期只记意图（不改 state、不写
    jarvis.json），意图入 resume 载荷 always_approve_intents 键；持久化由
    _apply_deferred_approvals 在 resume 被成功消费后完成（旧「点击即改」是
    #350 when 谓词漂移根因）。工单 03 持久化内核本身不变（直调断言保留）。"""
    from src import cli_approval

    interrupts = [_fake_interrupt("execute", {"command": "git status"})]
    state = {"default": "ask", "tools": {"execute": "ask", "write_file": "ask"}}
    written = {}

    import src.commands as cmds
    import src.permissions as perms

    def fake_dump(permissions, json_path):
        written["permissions"] = permissions
        written["path"] = json_path

    monkeypatch.setattr(cmds, "project_root", lambda: tmp_path)
    monkeypatch.setattr(perms, "dump_permissions_json", fake_dump)

    real_cli = cli_approval.cli_prompt_action
    _seq = iter(["a", "全"])  # 第一次=选 a；第二次=前缀「全」=整工具放行（工单 03 兜底）

    def inject_input_cli(inv, **kwargs):
        return real_cli(
            inv,
            permission_state=kwargs.get("permission_state"),
            input_fn=lambda _: next(_seq),  # 序列见上方 _seq（第一次 a，第二次 全）
            on_always_approve=kwargs.get("on_always_approve"),
        )

    monkeypatch.setattr(cli_approval, "cli_prompt_action", inject_input_cli)
    resume = cli_approval.cli_handle_interrupts(interrupts, permission_state=state)
    assert resume is not None
    assert resume["decisions"][0]["type"] == "approve"
    # 阶段一：收集期不改共享状态、不写 jarvis.json（#350 修复核心不变量）
    assert state["tools"]["execute"] == "ask"
    assert written == {}
    # 意图入载荷（「全」→ prefix "*"，整工具放行的持久化语义由内核保留）
    assert resume["always_approve_intents"] == [
        {"tool": "execute", "args": {"command": "git status"}, "prefix": "*", "pattern": None}
    ]
    # 工单 03 主路径（持久化内核直调，#350 不改内核）：带具体前缀 → dict 规则写回
    state2 = {"default": "ask", "tools": {"execute": "ask"}}
    written2: dict = {}
    perms.dump_permissions_json = lambda p_, path_: written2.update(p=p_) or None
    cmds.always_approve(state2, "execute", args={"command": "git status"}, prefix="git")
    assert state2["tools"]["execute"] == {"*": "ask", "git *": "allow"}
    assert written2["p"]["execute"] == {"*": "ask", "git *": "allow"}


# ----------------------------------------------------------------------
# #20: CLI proxy-review 呈现（⚡ 放行标记 / 回落注记）
# ----------------------------------------------------------------------


def test_cli_tool_line_proxy_review_marker() -> None:
    """state 带 allow 裁决记录 → ⚡ 放行行；state=None 或工具不符 → 无 ⚡。"""
    import contextlib
    import io

    import src.main as main
    from src.permissions import PROXY_REVIEW_LAST_KEY

    state = {
        PROXY_REVIEW_LAST_KEY: {
            "tool": "execute",
            "outcome": "allow",
            "rationale": "低危只读",
            "thread_id": "t1",
        }
    }
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        main._cli_tool_line("execute", "curl http://x", False, None, 0, state=state, tid="t1")
    assert "⚡ proxy-review 放行 低危只读" in out.getvalue()

    out2 = io.StringIO()
    with contextlib.redirect_stdout(out2):
        main._cli_tool_line("execute", "curl http://x", False, None, 0, state=None, tid="t1")
    assert "⚡" not in out2.getvalue()

    out3 = io.StringIO()
    with contextlib.redirect_stdout(out3):
        main._cli_tool_line("write_file", "x", False, None, 0, state=state, tid="t1")
    assert "⚡" not in out3.getvalue()


def test_cli_prompt_action_review_note() -> None:
    """review_note 非空 → 审批首屏打印 [proxy-review] 注记；空则不打印。"""
    import contextlib
    import io

    from src import cli_approval
    from src.commands import ToolInvocation

    inv = ToolInvocation(name="execute", path="rm x", args={"command": "rm x"})
    perms = {"default": "ask", "tools": {"execute": "ask"}}
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        res = cli_approval.cli_prompt_action(
            inv,
            permission_state=perms,
            input_fn=lambda _: "y",
            review_note="裁决回落人工审批：高风险写操作",
        )
    assert res == {"decision": "approve"}
    assert "[proxy-review] 裁决回落人工审批：高风险写操作" in out.getvalue()

    out2 = io.StringIO()
    with contextlib.redirect_stdout(out2):
        res2 = cli_approval.cli_prompt_action(
            inv, permission_state=perms, input_fn=lambda _: "y"
        )
    assert res2 == {"decision": "approve"}
    assert "[proxy-review]" not in out2.getvalue()


# ---------------------------------------------------------------- #347 doom 守卫 HITL 询问端到端


class DoomFake(BaseChatModel):
    """前 5 轮返回同一 execute tool call（同参失败连击武装 doom），第 6 轮起收工。"""

    calls: int = 0

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls += 1
        if self.calls <= 5:
            return ChatResult(
                generations=[
                    ChatGeneration(
                        message=AIMessage(
                            content="",
                            tool_calls=[
                                {
                                    "name": "execute",
                                    "args": {"command": _DOOM_CMD},
                                    "id": f"doom-{self.calls}",
                                    "type": "tool_call",
                                }
                            ],
                        )
                    )
                ]
            )
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="done"))])

    @property
    def _llm_type(self) -> str:
        return "doom-fake"


# 跨平台必败命令（exit 1）：deepagents execute 报 "[Command failed with exit code 1]"
_DOOM_CMD = 'python -c "import sys; sys.exit(1)"'


def _doom_workdir():
    """自建 scratch 目录（测试纪律：新测试禁用 tmp_path）。"""
    import os
    import uuid
    from pathlib import Path

    d = Path(os.getcwd()) / ".scratch" / "issue347-e2e" / uuid.uuid4().hex[:10]
    os.makedirs(d, exist_ok=True)
    return d


def _doom_agent_and_state(monkeypatch):
    """doom E2E 装配：execute=allow（权限门不干扰）+ doom_hitl 标记（交互前端）。"""
    import src.cli_approval as cli_approval
    import src.permissions as permissions

    workdir = _doom_workdir()
    cfg = replace(make_fake_config(workdir), permissions={"execute": "allow"})
    model = DoomFake()
    # 与 main.py/GUI 同款装配：build_permission_interrupts 产出完整 state，再登记 doom 标记
    _, state = permissions.build_permission_interrupts(
        {"execute": "allow"}, hooks={}, project_root=workdir
    )
    permissions.enable_doom_hitl(state)
    agent = build_agent(cfg, model=model, permission_state=state)
    # #199/#302: 模拟交互终端 + 审批输入（与既有 HITL E2E 同 stub 面）
    monkeypatch.setattr(cli_approval, "is_noninteractive_stdin", lambda: False)
    return agent, model, state, cli_approval


def test_doom_hitl_interrupt_triggers_and_resumes_approve(monkeypatch):
    """AC 端到端：同参连发达阈值 → interrupt 上浮（action_requests + note 注记）→
    CLI 批准 → Command(resume) 续跑 → 工具真实执行、回合收工。"""
    agent, model, state, cli_approval = _doom_agent_and_state(monkeypatch)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")

    config = {"configurable": {"thread_id": "doom-approve"}, "recursion_limit": 40}
    stream = agent.stream_events(
        {"messages": [{"role": "user", "content": "反复执行同一命令"}]},
        version="v3",
        config=config,
    )
    for _kind, _item in stream.interleave("messages", "tool_calls", "subagents"):
        pass

    assert stream.interrupted, "doom 达阈值应触发询问中断"
    assert stream.interrupts, "应有中断信息"
    value = stream.interrupts[0].value
    action = value["action_requests"][0]
    assert action["name"] == "execute"
    assert action["args"] == {"command": _DOOM_CMD}
    assert "已同参连发" in action["note"], "note 携带 doom 上下文"

    resume = cli_approval.cli_handle_interrupts(stream.interrupts, permission_state=state)
    assert resume is not None
    assert resume["decisions"][0]["type"] == "approve"

    from langgraph.types import Command

    stream2 = agent.stream_events(Command(resume=resume), version="v3", config=config)
    texts = []
    for kind, item in stream2.interleave("messages", "tool_calls", "subagents"):
        if kind == "messages":
            texts.extend(item.text)
    assert not stream2.interrupted, "批准后回合应收工"
    assert "done" in "".join(texts)
    assert model.calls == 6, "5 次失败 + 批准后放行 1 次 + 收工轮"


def test_doom_hitl_reject_yields_user_stop_and_turn_completes(monkeypatch):
    """AC 端到端：拒绝 → 模型收到明确标注用户叫停的结果（非伪造工具错误），回合收工。"""
    agent, model, state, cli_approval = _doom_agent_and_state(monkeypatch)
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")

    config = {"configurable": {"thread_id": "doom-reject"}, "recursion_limit": 40}
    stream = agent.stream_events(
        {"messages": [{"role": "user", "content": "反复执行同一命令"}]},
        version="v3",
        config=config,
    )
    for _kind, _item in stream.interleave("messages", "tool_calls", "subagents"):
        pass
    assert stream.interrupted

    resume = cli_approval.cli_handle_interrupts(stream.interrupts, permission_state=state)
    assert resume["decisions"][0]["type"] == "reject"

    from langgraph.types import Command

    stream2 = agent.stream_events(Command(resume=resume), version="v3", config=config)
    texts = []
    for kind, item in stream2.interleave("messages", "tool_calls", "subagents"):
        if kind == "messages":
            texts.extend(item.text)
    assert not stream2.interrupted
    assert "done" in "".join(texts), "拒绝后回合应收工（模型看到叫停结果后收手）"

    # 最终状态含明确标注用户叫停的 ToolMessage
    snap = agent.get_state(config)
    tool_texts = [
        str(m.content) for m in snap.values.get("messages", []) if m.__class__.__name__ == "ToolMessage"
    ]
    assert any("用户叫停" in t and "不是工具故障" in t for t in tool_texts)
