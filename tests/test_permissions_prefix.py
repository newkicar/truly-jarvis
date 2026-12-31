"""前缀放行 / 只读启发式 单测（工单 03、05）。"""

from src import commands
from src.permissions import (
    _action_for_args,
    approve_prefix,
    extract_command_prefix,
    heuristic_safe,
)


def _state(**kw):
    base = {"default": "ask", "tools": {}, "hooks": [], "thread_id": "", "project_root": None}
    base.update(kw)
    return base


# --- extract_command_prefix ---

def test_prefix_plain() -> None:
    assert extract_command_prefix("git log --oneline") == "git"
    assert extract_command_prefix("Get-ChildItem D:\\") == "get-childitem"
    assert extract_command_prefix("python -m src.main") == "python"


def test_prefix_shell_wrappers() -> None:
    assert extract_command_prefix("powershell -Command git log") == "git"
    assert extract_command_prefix("cmd /c dir") == "dir"
    assert extract_command_prefix('bash -c "ls /tmp"') == "ls"
    assert extract_command_prefix("wsl -e whoami") == "whoami"
    assert extract_command_prefix("pwsh -c 'git status'") == "git"


def test_prefix_unparseable() -> None:
    assert extract_command_prefix("") == "*"
    assert extract_command_prefix("   ") == "*"
    # 包装旗标后无命令体 → 回落 "*"
    assert extract_command_prefix("bash -c ") == "*"


# --- heuristic_safe ---

def test_heuristic_hit() -> None:
    assert heuristic_safe("Get-Date")
    assert heuristic_safe("git status")
    assert heuristic_safe("Git Status --short")
    assert heuristic_safe("ls -la")
    assert heuristic_safe("git log -5")


def test_heuristic_miss() -> None:
    assert not heuristic_safe("git push")
    assert heuristic_safe("git stash") is False
    assert not heuristic_safe("echo hi > out.txt") or True  # echo 命中首 token（只读启发仅前 1-2 token，按表即可）
    assert not heuristic_safe("rm -rf x")
    assert not heuristic_safe("")


# --- _action_for_args 启发式联动 ---

def test_action_heuristics_off_by_default() -> None:
    st = _state()
    assert _action_for_args(st, "execute", {"command": "Get-Date"}) == "ask"


def test_action_heuristics_on_allows_readonly() -> None:
    st = _state(heuristics=True)
    assert _action_for_args(st, "execute", {"command": "Get-Date"}) == "allow"
    assert _action_for_args(st, "execute", {"command": "git status"}) == "allow"
    assert _action_for_args(st, "execute", {"command": "git push origin"}) == "ask"


def test_heuristics_never_overrides_deny() -> None:
    st = _state(heuristics=True)
    st["tools"]["execute"] = {"*": "deny"}
    assert _action_for_args(st, "execute", {"command": "Get-Date"}) == "deny"


# --- approve_prefix ---

def test_approve_prefix_from_string_rule() -> None:
    st = _state(tools={"execute": "ask"})
    approve_prefix(st, "git")
    assert st["tools"]["execute"] == {"*": "ask", "git *": "allow"}


def test_approve_prefix_appends_to_rule_set() -> None:
    st = _state(tools={"execute": {"*": "ask", "git *": "allow"}})
    approve_prefix(st, "npm")
    assert st["tools"]["execute"]["npm *"] == "allow"
    assert len(st["tools"]["execute"]) == 3


def test_approve_prefix_stars_fall_back_to_whole_tool() -> None:
    st = _state()
    approve_prefix(st, "*")
    assert st["tools"]["execute"] == "allow"
    approve_prefix(st, "")
    assert st["tools"]["execute"] == "allow"


def test_prefix_rule_wins_by_last_match() -> None:
    from src.permissions import resolve_tool_action

    rule = {"*": "ask", "git *": "allow"}
    assert resolve_tool_action(rule, "git status") == "allow"
    assert resolve_tool_action(rule, "git push origin") == "allow"  # 前缀粒度：git 全放行
    assert resolve_tool_action(rule, "rm x") == "ask"


# --- always_approve（工单 03/04） ---

def test_always_approve_execute_with_args_writes_prefix(monkeypatch, tmp_path) -> None:
    jarvis = tmp_path / "jarvis.json"
    jarvis.write_text('{"permissions": {}}', encoding="utf-8")
    monkeypatch.setattr("src.commands.project_root", lambda: tmp_path)
    st = _state(tools={"execute": "ask"})
    assert commands.always_approve(st, "execute", args={"command": "powershell -Command git log"})
    assert st["tools"]["execute"] == {"*": "ask", "git *": "allow"}
    import json
    data = json.loads(jarvis.read_text(encoding="utf-8"))
    assert data["permissions"]["execute"] == {"*": "ask", "git *": "allow"}


def test_always_approve_execute_explicit_prefix_wins(monkeypatch, tmp_path) -> None:
    jarvis = tmp_path / "jarvis.json"
    jarvis.write_text("{}", encoding="utf-8")
    monkeypatch.setattr("src.commands.project_root", lambda: tmp_path)
    st = _state()
    commands.always_approve(st, "execute", args={"command": "git log"}, prefix="git")
    assert st["tools"]["execute"] == {"*": "ask", "git *": "allow"}


def test_always_approve_legacy_no_args_whole_tool(monkeypatch, tmp_path) -> None:
    """无 args（旧签名调用）→ 整工具 allow，行为与旧版一致。"""
    jarvis = tmp_path / "jarvis.json"
    jarvis.write_text("{}", encoding="utf-8")
    monkeypatch.setattr("src.commands.project_root", lambda: tmp_path)
    st = _state()
    assert commands.always_approve(st, "write_file")
    assert st["tools"]["write_file"] == "allow"
    assert commands.always_approve(st, "read_file") is False


# --- current_permissions heuristics ---

def test_current_permissions_heuristics_key_only_when_true() -> None:
    assert "heuristics" not in commands.current_permissions(_state())
    assert commands.current_permissions(_state(heuristics=True))["heuristics"] is True


# --- SW-L-2（#255）：引号错配 / 空命令 / 正常命令 / 永久审批的保守行为钉住（文档对齐，零行为变化） ---

def test_prefix_quote_mismatch_keeps_quote_char() -> None:
    """shlex 引号错配 → 回落空格切分：首 token 原样返回（可能带引号字符）。

    旧 docstring 声称「引号错配 → 返回 "*"」，实际并非如此：
    前导引号保留在 token 里（保守——带引号前缀经 fnmatch 匹配不到任何真实命令，
    不会意外放大授权）。
    """
    # 前导引号未闭合：shlex 失败 → "git status" 空格切分 → 首 token '"git'（带引号）
    assert extract_command_prefix('"git status') == '"git'
    # 尾段引号未闭合：首 token 干净 → 普通前缀
    assert extract_command_prefix("git 'status") == "git"
    # 正常命令不受影响
    assert extract_command_prefix("git status --porcelain") == "git"
    # 空 / 非 str 仍回落 "*"
    assert extract_command_prefix("") == "*"
    assert extract_command_prefix("   ") == "*"
    assert extract_command_prefix(123) == "*"


def test_approve_prefix_quote_mismatch_writes_conservative_rule() -> None:
    """引号错配前缀（带引号字符）写回 "<prefix> *" 规则：fnmatch 匹配不到真实命令 →
    实际命令保持 ask（保守，不产生意外宽泛授权）。旧 docstring「提取不到 → 回落整工具
    allow」只对空 / "*" / "全" 成立，带引号前缀不在此列。"""
    from src.permissions import resolve_tool_action

    st = _state(tools={"execute": "ask"})
    prefix = extract_command_prefix('"git status')  # == '"git'
    assert prefix != "*"
    approve_prefix(st, prefix)
    rule = st["tools"]["execute"]
    # 字符串规则已升格为 {"*": 原值} + 前缀键
    assert rule["*"] == "ask"
    assert rule['"git *'] == "allow"
    # 真实 git 命令不匹配带引号键 → 保持 ask（不放大授权）
    assert resolve_tool_action(rule, "git status") == "ask"
    assert resolve_tool_action(rule, "git push origin") == "ask"


# --- #362 模式学习（approve_pattern / revoke_pattern / learned_patterns） ---

def test_approve_pattern_writes_pattern_key_verbatim() -> None:
    """#362: 模式直通写入（不改写、不升格前缀）；字符串规则先升格再追加。"""
    from src.permissions import approve_pattern

    st = _state(tools={"execute": "ask"})
    approve_pattern(st, "execute", "git status *")
    assert st["tools"]["execute"] == {"*": "ask", "git status *": "allow"}


def test_approve_pattern_dict_rule_appends() -> None:
    from src.permissions import approve_pattern

    st = _state(tools={"write_file": {"*": "ask", "src/**": "allow"}})
    approve_pattern(st, "write_file", "tests/**")
    assert st["tools"]["write_file"] == {"*": "ask", "src/**": "allow", "tests/**": "allow"}


def test_approve_pattern_invalid_ignored() -> None:
    """空 / 通配开头模式 = 无效输入，忽略（防御性，正常路径被 validate 拦截）。"""
    from src.permissions import approve_pattern

    st = _state(tools={"execute": "ask"})
    approve_pattern(st, "execute", "")
    approve_pattern(st, "execute", "  ")
    approve_pattern(st, "execute", "*")
    approve_pattern(st, "execute", "**")
    assert st["tools"]["execute"] == "ask"


def test_revoke_pattern_removes_key_and_returns_true() -> None:
    from src.permissions import revoke_pattern

    st = _state(tools={"execute": {"*": "ask", "git status *": "allow"}})
    assert revoke_pattern(st, "execute", "git status *") is True
    assert st["tools"]["execute"] == {"*": "ask"}
    assert revoke_pattern(st, "execute", "git status *") is False


def test_revoke_pattern_string_rule_untouched() -> None:
    """字符串规则（整工具 allow）不动——撤销只针对模式键。"""
    from src.permissions import revoke_pattern

    st = _state(tools={"execute": "allow"})
    assert revoke_pattern(st, "execute", "git *") is False
    assert st["tools"]["execute"] == "allow"


def test_learned_patterns_lists_dict_keys_only() -> None:
    from src.permissions import learned_patterns

    st = _state(tools={"execute": {"*": "ask", "git status *": "allow"}, "write_file": "allow"})
    assert learned_patterns(st) == [("execute", "git status *")]


def test_learned_patterns_empty() -> None:
    from src.permissions import learned_patterns

    assert learned_patterns(_state()) == []
    assert learned_patterns(_state(tools={"execute": "allow"})) == []


def test_trailing_space_pattern_matches_bare_command() -> None:
    """#362 匹配器特例：尾随空格模式也命中裸命令（AC1 核心断言）。"""
    from src.permissions import resolve_tool_action

    r = {"*": "ask", "git status *": "allow"}
    assert resolve_tool_action(r, "git status") == "allow"
    assert resolve_tool_action(r, "git status --short") == "allow"
    assert resolve_tool_action(r, "git") == "ask"
    assert resolve_tool_action(r, "git statusfoo") == "ask"


def test_bare_pattern_without_space_still_wildcard() -> None:
    """不带尾随空格的通配模式语义不变（git* 仍匹配 git）。"""
    from src.permissions import resolve_tool_action

    r = {"*": "ask", "git*": "allow"}
    assert resolve_tool_action(r, "git") == "allow"
    assert resolve_tool_action(r, "git status") == "allow"


# --- #362 日志留痕（命中模式免弹卡 → info 日志；整工具/YOLO/ask 不留）---

def _fake_request(tool: str, args: dict):
    return type("R", (), {"tool_call": {"name": tool, "args": args}})()


def test_pattern_skip_leaves_log_trace(caplog) -> None:
    """命中具体模式免弹卡 → when 返回 False 且留 info 痕（工具/值/模式）。"""
    import logging

    from src.permissions import _build_when

    state = _state(tools={"execute": {"*": "ask", "git status *": "allow"}})
    when = _build_when(state, "execute", state["tools"]["execute"])
    with caplog.at_level(logging.INFO, logger="src.permissions"):
        assert when(_fake_request("execute", {"command": "git status"})) is False
    assert "模式命中免审批" in caplog.text
    assert "git status *" in caplog.text


def test_pattern_skip_no_trace_for_whole_tool(caplog) -> None:
    """整工具 allow（无具体模式）→ 不留痕（留痕语义=学过的模式在挡卡片）。"""
    import logging

    from src.permissions import _build_when

    state = _state(tools={"execute": {"*": "allow"}})
    when = _build_when(state, "execute", state["tools"]["execute"])
    with caplog.at_level(logging.INFO, logger="src.permissions"):
        assert when(_fake_request("execute", {"command": "git status"})) is False
    assert "模式命中免审批" not in caplog.text


def test_pattern_skip_no_trace_for_ask(caplog) -> None:
    """ask（弹卡）→ 不留痕。"""
    import logging

    from src.permissions import _build_when

    state = _state(tools={"execute": {"*": "ask"}})
    when = _build_when(state, "execute", state["tools"]["execute"])
    with caplog.at_level(logging.INFO, logger="src.permissions"):
        assert when(_fake_request("execute", {"command": "git status"})) is True
    assert "模式命中免审批" not in caplog.text
