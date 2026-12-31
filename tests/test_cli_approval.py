"""#302 D1: cli_handle_interrupts 统一入口契约测试（src/cli_approval.py）。

覆盖（对齐原 main.py 死代码审批闭包的测试语义，组装层 streaming.collect_interrupt_decisions 不动）：
- 五决策组装契约：approve / reject / edit / always_approve / abandon(None)；
- cli_prompt_action 调用参数逐字保持（permission_state / on_always_approve /
  vault_path / workspace_root / review_note 自动注记与显式 note 透传）；
- 非交互 stdin 安全拒绝路径（#199：不消费任何输入、不放行、不悬挂）。

纪律：全部 fake 纯内存（无 tmp_path / tempfile）；always_approve 持久化面
monkeypatch 记录（不写真实 jarvis.json）；不触网、无子进程。
"""
import src.cli_approval as cli_approval
from src import streaming


def _fake_interrupt(tool="execute", args=None):
    return type(
        "Interrupt",
        (),
        {"value": {"action_requests": [{"name": tool, "args": args or {"command": "ls"}}]}},
    )()


def _stub_prompt(monkeypatch, decision, record=None):
    """stub cli_approval.cli_prompt_action（模块内裸名解析 → monkeypatch 生效）。"""

    def _stub(inv, **kwargs):
        if record is not None:
            record.append((inv, kwargs))
        return decision

    monkeypatch.setattr(cli_approval, "cli_prompt_action", _stub)


# ---------------------------------------------------------------- 五决策组装契约


def test_cli_handle_interrupts_approve_contract(monkeypatch):
    """approve → {"decisions": [{"type": "approve"}]}。"""
    _stub_prompt(monkeypatch, {"decision": "approve"})
    resume = cli_approval.cli_handle_interrupts(
        [_fake_interrupt()], permission_state={"default": "ask"}
    )
    assert resume == {"decisions": [{"type": "approve"}]}


def test_cli_handle_interrupts_reject_contract(monkeypatch):
    """reject → 决策带标准拒绝消息（REJECT_MESSAGE，组装层不变）。"""
    _stub_prompt(monkeypatch, {"decision": "reject"})
    resume = cli_approval.cli_handle_interrupts(
        [_fake_interrupt()], permission_state={"default": "ask"}
    )
    assert resume == {
        "decisions": [{"type": "reject", "message": streaming.REJECT_MESSAGE}]
    }


def test_cli_handle_interrupts_edit_contract(monkeypatch):
    """edit → resume 带 edited_action（name + 编辑后 args）。"""
    _stub_prompt(monkeypatch, {"decision": "edit", "edited": {"command": "echo safe"}})
    resume = cli_approval.cli_handle_interrupts(
        [_fake_interrupt("execute", {"command": "rm -rf /"})],
        permission_state={"default": "ask"},
    )
    assert resume == {
        "decisions": [
            {
                "type": "edit",
                "edited_action": {"name": "execute", "args": {"command": "echo safe"}},
            }
        ]
    }


def test_cli_handle_interrupts_always_approve_contract(monkeypatch):
    """#350 两阶段提交：always_approve → 收集期不持久化（不调
    commands.always_approve、不改 state），意图入 resume 载荷
    always_approve_intents 键（上线前剥离，resume 被成功消费后由
    _apply_deferred_approvals 落盘）。"""
    _stub_prompt(monkeypatch, {"decision": "always_approve"})
    state = {"default": "ask", "tools": {"execute": "ask"}}
    recorded: list = []
    monkeypatch.setattr(
        "src.commands.always_approve",
        lambda st, tool, **kw: recorded.append((st, tool)) or True,
    )
    resume = cli_approval.cli_handle_interrupts([_fake_interrupt()], permission_state=state)
    assert resume["decisions"] == [{"type": "approve"}]
    assert not recorded, "收集期不得立即调 commands.always_approve（#350 when 漂移根因）"
    assert state["tools"]["execute"] == "ask"  # 收集期不改共享状态
    intents = resume["always_approve_intents"]
    assert len(intents) == 1
    assert intents[0]["tool"] == "execute"


def test_cli_handle_interrupts_abandon_returns_none(monkeypatch):
    """abandon（q / None）→ 主线放弃本轮 = 整体 None（不悬挂、非空 decisions）。"""
    _stub_prompt(monkeypatch, None)
    resume = cli_approval.cli_handle_interrupts(
        [_fake_interrupt()], permission_state=None
    )
    assert resume is None


# ---------------------------------------------------------------- 调用参数逐字保持


def test_cli_handle_interrupts_forwards_prompt_kwargs(monkeypatch):
    """cli_prompt_action 收参逐字保持：permission_state / on_always_approve /
    vault_path / workspace_root 原样转发；无 proxy-review 记录时 review_note=None。"""
    record: list = []
    _stub_prompt(monkeypatch, {"decision": "approve"}, record=record)
    state = {"default": "ask"}

    def on_aa(name: str) -> None:
        pass

    resume = cli_approval.cli_handle_interrupts(
        [_fake_interrupt()],
        permission_state=state,
        thread_id="t-cli",
        on_always_approve=on_aa,
        vault_path="/v",
        workspace_root="/w",
    )
    assert resume is not None
    inv, kwargs = record[0]
    assert inv.name == "execute"
    assert kwargs["permission_state"] is state
    assert kwargs["on_always_approve"] is on_aa
    assert kwargs["vault_path"] == "/v"
    assert kwargs["workspace_root"] == "/w"
    assert kwargs["review_note"] is None  # state 无 proxy-review 记录 → 自动注记 None


def test_cli_handle_interrupts_explicit_note_passthrough(monkeypatch):
    """显式 note（str）→ 原样透传 review_note，跳过 proxy_review_note 自动计算。"""
    record: list = []
    _stub_prompt(monkeypatch, {"decision": "approve"}, record=record)
    cli_approval.cli_handle_interrupts(
        [_fake_interrupt()], permission_state=None, note="固定注记"
    )
    assert record[0][1]["review_note"] == "固定注记"


# ---------------------------------------------------------------- 非交互 stdin 安全拒绝


def test_cli_handle_interrupts_noninteractive_safe_reject(monkeypatch, capsys):
    """非交互 stdin（#199）：真实 cli_prompt_action 守卫安全拒绝——
    不消费任何输入（builtins.input sentinel 不触发）、决策 reject、提示行可见。"""
    cli_approval.reset_noninteractive_hint()
    try:

        def sentinel(_prompt):
            raise AssertionError("noninteractive guard must not consume input")

        monkeypatch.setattr("builtins.input", sentinel)
        monkeypatch.setattr(cli_approval, "is_noninteractive_stdin", lambda: True)
        resume = cli_approval.cli_handle_interrupts(
            [_fake_interrupt()], permission_state=None
        )
        assert resume == {
            "decisions": [{"type": "reject", "message": streaming.REJECT_MESSAGE}]
        }
        out = capsys.readouterr().out
        assert "安全拒绝" in out
    finally:
        cli_approval.reset_noninteractive_hint()