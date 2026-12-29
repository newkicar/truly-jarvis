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


def test_cli_handle_interrupts_always_approve_updates_state_and_json(monkeypatch, tmp_path):
    """CLI a + 「全」：execute 整工具放行 → permission_state 更新并写 jarvis.json（工单 03 兜底路径）。"""
    from src import cli_approval

    interrupts = [_fake_interrupt("execute", {"command": "git status"})]
    state = {"default": "ask", "tools": {"execute": "ask", "write_file": "ask"}}
    written = {}

    import src.commands as cmds
    import src.permissions as perms

    def fake_dump(permissions, json_path):
        written["permissions"] = permissions
        written["path"] = json_path

    def fake_apply(st, tool, action, value="*"):
        st["tools"][tool] = action

    monkeypatch.setattr(cmds, "project_root", lambda: tmp_path)
    monkeypatch.setattr(perms, "dump_permissions_json", fake_dump)
    monkeypatch.setattr(perms, "apply_permission_override", fake_apply)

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
    assert state["tools"]["execute"] == "allow"
    assert written["permissions"] == {"execute": "allow"}
    # 工单 03 主路径：带具体前缀 → dict 规则写回
    state2 = {"default": "ask", "tools": {"execute": "ask"}}
    written2: dict = {}
    perms.dump_permissions_json = lambda p_, path_: written2.update(p=p_) or None
    cmds.always_approve(state2, "execute", args={"command": "git status"}, prefix="git")
    assert state2["tools"]["execute"] == {"*": "ask", "git *": "allow"}
    assert written2["p"]["execute"] == {"*": "ask", "git *": "allow"}
    assert written["path"] == tmp_path / "jarvis.json"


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
