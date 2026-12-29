"""#199: 非交互 stdin（管道任务）撞 HITL 审批 —— 统一安全拒绝，无裸 EOFError。

覆盖：
- A 主读点 EOF（无管道文本）→ 安全拒绝，无裸异常
- B 管道文本（"/exit"）绝不被误当审批决策
- D "a" always-approve 前缀读 EOF → 拒绝且前缀不持久化
- E "e" 编辑参数读 EOF → 编辑中止、拒绝（原参数不执行）
- F 非交互守卫：不消费任何输入 + 进程级一次性提示（reset 测试钩子）
- G 交互 input_fn 回归（y/n/q 语义不变）
- H collect 层：EOF 拒绝归一化（不悬挂、非 abandon-None）
- I 端到端：build_agent → interrupt → cli_approval.cli_handle_interrupts 安全拒绝 →
  Command(resume) 续跑完成，全程无裸异常（goal 不误 blocked）

纪律：e2e 自建目录（禁 tmp_path/mktemp，基 temp 目录 WinError 5 已中毒）；不触网。
"""
import os
import shutil
import warnings
from dataclasses import replace
from pathlib import Path

os.environ["LANGCHAIN_TRACING_V2"] = "false"
os.environ.pop("LANGCHAIN_API_KEY", None)
warnings.filterwarnings("ignore")

from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402

from src import (  # noqa: E402
    cli_approval,  # noqa: E402  #302 D1: 审批簇外移后的「问人」UI
    commands,  # noqa: E402
    streaming,  # noqa: E402  决策组装（collect_interrupt_decisions）仍在 streaming
)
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


class EOFInput:
    """按序吐出给定行；耗尽后抛 EOFError（模拟管道结束/输入耗尽）。"""

    def __init__(self, lines=()):
        self._it = iter(list(lines))
        self.prompts: list[str] = []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        try:
            return next(self._it)
        except StopIteration:
            raise EOFError


def _fake_interrupt(tool="execute", args=None):
    return type(
        "Interrupt",
        (),
        {"value": {"action_requests": [{"name": tool, "args": args or {"command": "ls"}}]}},
    )()


def _inv(args=None):
    return commands.ToolInvocation(
        name="execute", path="echo hi", args=args or {"command": "echo hi"}
    )


def test_a_eof_main_read_rejects_without_exception():
    """A: 主选择读点 stdin 直接 EOF —— 安全拒绝，无裸 EOFError。"""
    result = cli_approval.cli_prompt_action(_inv(), permission_state=None, input_fn=EOFInput())
    assert result == {"decision": "reject"}


def test_b_pipe_text_never_consumed_as_decision():
    """B: 管道文本 "/exit" 绝不被误当审批决策 —— 无效输入重读，EOF 后拒绝。"""
    result = cli_approval.cli_prompt_action(
        _inv(), permission_state=None, input_fn=EOFInput(["/exit"])
    )
    assert result == {"decision": "reject"}  # 非 None（abandon）、非 approve


def test_d_always_approve_prefix_read_eof():
    """D: "a" 后前缀读 EOF —— 拒绝，前缀不持久化（tools 规则零改动）。"""
    state = {"tools": {}}
    inp = EOFInput(["a"])
    result = cli_approval.cli_prompt_action(
        _inv(), permission_state=state, input_fn=inp
    )
    assert result == {"decision": "reject"}
    assert state["tools"] == {}


def test_e_edit_args_read_eof_aborts():
    """E: "e" 后参数读 EOF —— 编辑中止、安全拒绝（原参数不执行、编辑丢弃）。"""
    result = cli_approval.cli_prompt_action(
        commands.ToolInvocation(name="execute", path="rm -rf /", args={"command": "rm -rf /"}),
        permission_state=None,
        input_fn=EOFInput(["e"]),
    )
    assert result == {"decision": "reject"}


def test_f_guard_no_input_consumed_hint_once(monkeypatch, capsys):
    """F: 非交互守卫（input_fn=None + 非 tty）不消费任何输入；提示进程级一次性。"""
    cli_approval.reset_noninteractive_hint()
    calls: list[str] = []

    def sentinel(_prompt):
        calls.append(_prompt)
        raise AssertionError("sentinel input must not be called")

    monkeypatch.setattr("builtins.input", sentinel)
    monkeypatch.setattr(cli_approval, "is_noninteractive_stdin", lambda: True)
    inv = _inv()

    r1 = cli_approval.cli_prompt_action(inv, permission_state=None)
    out1 = capsys.readouterr().out
    assert r1 == {"decision": "reject"}
    assert "需交互审批请在终端运行" in out1 and "/yolo on" in out1  # 进程级一次性提示行

    r2 = cli_approval.cli_prompt_action(inv, permission_state=None)
    out2 = capsys.readouterr().out
    assert r2 == {"decision": "reject"}
    assert "/yolo on" not in out2  # 一次性提示不再刷屏（逐次安全拒绝行仍会出现）

    cli_approval.reset_noninteractive_hint()
    r3 = cli_approval.cli_prompt_action(inv, permission_state=None)
    out3 = capsys.readouterr().out
    assert r3 == {"decision": "reject"}
    assert "/yolo on" in out3  # reset 后提示重现
    assert calls == []


def test_g_interactive_input_fn_regression():
    """G: 交互 input_fn 注入路径（TUI/测试）y/n/q 语义不变。"""
    inv = commands.ToolInvocation(
        name="write_file", path="f.txt", args={"file_path": "f.txt", "content": "x"}
    )
    assert cli_approval.cli_prompt_action(
        inv, permission_state=None, input_fn=lambda _p: "y"
    ) == {"decision": "approve"}
    assert cli_approval.cli_prompt_action(
        inv, permission_state=None, input_fn=lambda _p: "n"
    ) == {"decision": "reject"}
    assert cli_approval.cli_prompt_action(
        inv, permission_state=None, input_fn=lambda _p: "q"
    ) is None


def test_h_collect_layer_eof_normalized_reject():
    """H: collect 层 EOF 拒绝归一化 —— 决策 reject（带标准消息），不悬挂、非 abandon-None。"""
    resume = streaming.collect_interrupt_decisions(
        [_fake_interrupt("execute", {"command": "rm -rf /"})],
        lambda inv: cli_approval.cli_prompt_action(
            inv, permission_state=None, input_fn=EOFInput()
        ),
        permission_state=None,
    )
    assert resume == {"decisions": [{"type": "reject", "message": streaming.REJECT_MESSAGE}]}


def _self_dir() -> Path:
    """e2e 自建目录（禁 tmp_path/mktemp）：TEMP 下独立子目录，测后清理。"""
    base = os.environ.get("TEMP") or os.environ.get("TMP") or "C:\\Windows\\TEMP"
    p = Path(base) / "jarvis-t199-e2e"
    p.mkdir(parents=True, exist_ok=True)
    for sub in ("vault", "memory", "schedules"):
        (p / sub).mkdir(exist_ok=True)
    return p


def test_i_e2e_noninteractive_reject_resumes(monkeypatch):
    """I: 端到端 —— interrupt → cli_approval.cli_handle_interrupts 安全拒绝 → 续跑完成，
    全程无裸异常（裸 EOFError 曾进 _stream_turn fatal 分支把 goal 误记 blocked）。"""
    from langgraph.types import Command

    root = _self_dir()
    try:
        cfg = replace(make_fake_config(root), permissions={"execute": "ask"})
        model = ToolCallingFake()
        agent = build_agent(cfg, model=model)

        calls: list[str] = []

        def sentinel(_prompt):
            calls.append(_prompt)
            raise AssertionError("noninteractive guard must not consume input")

        monkeypatch.setattr("builtins.input", sentinel)
        monkeypatch.setattr(cli_approval, "is_noninteractive_stdin", lambda: True)
        cli_approval.reset_noninteractive_hint()

        config = {"configurable": {"thread_id": "199-eof"}, "recursion_limit": 40}
        stream = agent.stream_events(
            {"messages": [{"role": "user", "content": "运行命令"}]},
            version="v3",
            config=config,
        )
        for _kind, _item in stream.interleave("messages", "tool_calls", "subagents"):
            pass
        assert stream.interrupted, "应触发审批中断"
        assert stream.interrupts, "应有中断信息"

        resume = cli_approval.cli_handle_interrupts(
            stream.interrupts, permission_state=None, thread_id="199-eof"
        )
        assert resume is not None
        assert resume["decisions"][0]["type"] == "reject"
        assert calls == []  # 终端输入/管道文本从未被消费

        stream2 = agent.stream_events(
            Command(resume=resume), version="v3", config=config
        )
        texts: list[str] = []
        for kind, item in stream2.interleave("messages", "tool_calls", "subagents"):
            if kind == "messages":
                texts.extend(item.text)
        assert "完成" in "".join(texts) or not stream2.interrupted
    finally:
        shutil.rmtree(root, ignore_errors=True)

