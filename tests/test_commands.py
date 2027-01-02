from contextlib import contextmanager

"""commands.py 命令分发与会话管理测试。

Seam: commands.boundary_checkpoints / resolve_checkpoint_id / list_history /
list_sessions / dispatch_command。用 fake agent 模拟 get_state_history 返回的
checkpoint，不触网、不碰真 checkpoints.sqlite。
"""

from src import commands  # noqa: E402


def _make_fake_cp(conn):
    """为 FakeConn 创建带 cursor() 的 FakeCp（消除重复定义）。"""
    class _FakeCp:
        pass
    cp = _FakeCp()
    cp.conn = conn

    @contextmanager
    def _cursor(transaction=True):
        yield conn

    cp.cursor = _cursor
    return cp


class FakeState:
    """模拟 get_state_history 返回的 checkpoint 对象。"""

    def __init__(self, cid, source, step, messages=None, next_=()):
        self.config = {"configurable": {"checkpoint_id": cid}}
        self.metadata = {"source": source, "step": step}
        self.values = {"messages": messages or []}
        self.next = next_


def _human(text):
    return type("H", (), {"type": "human", "content": text})()


def _ai(text):
    return type("A", (), {"type": "ai", "content": text})()


class FakeAgent:
    def __init__(self, states):
        self._states = states  # 从旧到新

    def get_state_history(self, config=None):
        return iter(reversed(self._states))  # 模拟：真实 API 从新到旧


def test_boundary_checkpoints_filters_loop_and_reverses():
    states = [
        FakeState("cid-0000000-aaaa", "input", -1, [_human("第一个问题")]),
        FakeState("cid-0000000-bbbb", "loop", 0),
        FakeState("cid-0000000-cccc", "loop", 1),
        FakeState("cid-0000000-dddd", "input", 2, [_human("第二个问题")]),
        FakeState("cid-0000000-eeee", "fork", 3),
    ]
    agent = FakeAgent(states)
    out = commands.boundary_checkpoints(agent, "t")
    sources = [s.metadata["source"] for s in out]
    assert sources == ["input", "input", "fork"]  # loop 被过滤，顺序从旧到新
    assert out[0].config["configurable"]["checkpoint_id"] == "cid-0000000-aaaa"


def test_list_history_shows_boundaries_with_labels():
    # #203 回归：input 边界写于该轮用户消息生效之前（langgraph 语义），标签取自
    # 时间上「更晚」的 checkpoint values，故人类消息放在 input 边界之后的 loop 态。
    states = [
        FakeState("cid-0000000-aaaa", "input", -1, []),
        FakeState("cid-0000000-bbbb", "loop", 0, [_human("调研国产大模型最新动态")]),
        FakeState("cid-0000000-cccc", "fork", 1),
    ]
    agent = FakeAgent(states)
    text = commands.list_history(agent, "t")
    assert "user: 调研国产大模型" in text
    assert "分叉点" in text
    assert "1." in text
    assert "/replay" in text
    assert "loop" not in text


def test_list_history_labels_no_lag_across_input_boundaries():
    # #203 OBS1：逐轮标签不滞后——每个 input 边界标签对应当轮消息（更晚状态的 values）。
    states = [
        FakeState("cid-0000000-aaaa", "input", -1, []),
        FakeState("cid-0000000-bbbb", "loop", 0, [_human("第一轮问题")]),
        FakeState("cid-0000000-cccc", "input", 1, [_human("第一轮问题"), _human("第二轮问题")]),
        FakeState("cid-0000000-dddd", "loop", 2, [_human("第一轮问题"), _human("第二轮问题"), _ai("好的")]),
    ]
    agent = FakeAgent(states)
    text = commands.list_history(agent, "t")
    lines = text.splitlines()
    # checkpoint_short_id = 前 13 位（"cid-0000000-x"）
    b1 = next(line for line in lines if "cid-0000000-a" in line)
    b2 = next(line for line in lines if "cid-0000000-c" in line)
    assert "user: 第一轮问题" in b1
    assert "user: 第二轮问题" in b2


def test_list_history_last_boundary_falls_back_to_own_values():
    # 末边界 = 最新 checkpoint（末轮未完成）时无更新态可取，回落自身 values。
    states = [
        FakeState("cid-0000000-aaaa", "input", -1, []),
        FakeState("cid-0000000-bbbb", "loop", 0, [_human("第一个问题")]),
        FakeState("cid-0000000-cccc", "input", 1, [_human("第一个问题"), _human("第二个问题")]),
    ]
    agent = FakeAgent(states)
    text = commands.list_history(agent, "t")
    # 边界 cccc（最新）标签回落自身 values → 第二个问题；边界 aaaa 取更晚的 bbbb
    assert "user: 第二个问题" in text
    assert "user: 第一个问题" in text
    assert "提问瞬间" in text


def test_resolve_checkpoint_id_by_history_index():
    states = [
        FakeState("cid-0000000-aaaa", "input", -1, [_human("第一个问题")]),
        FakeState("cid-0000000-bbbb", "loop", 0),
        FakeState("cid-0000000-cccc", "input", 1, [_human("第二个问题")]),
    ]
    agent = FakeAgent(states)
    assert commands.resolve_checkpoint_id(agent, "t", "1") == "cid-0000000-aaaa"
    assert commands.resolve_checkpoint_id(agent, "t", "2") == "cid-0000000-cccc"
    assert commands.resolve_checkpoint_id(agent, "t", "9") is None


def test_dispatch_replay_by_index():
    states = [
        FakeState("cid-0000000-aaaa", "input", -1, [_human("q")]),
        FakeState("cid-0000000-bbbb", "input", 0, [_human("q2")]),
    ]
    agent = FakeAgent(states)
    text, new_thread, replay_cid = commands.dispatch_command(agent, "t", "/replay 1")
    assert text is None
    assert replay_cid == "cid-0000000-aaaa"
    assert new_thread is None


def test_list_history_empty():
    text = commands.list_history(FakeAgent([]), "t")
    assert "暂无历史" in text


def test_resolve_checkpoint_id_supports_short_prefix():
    full = "1f19870f-3fe3-6ce3-8037-b3c3667fa67b"
    states = [
        FakeState(full, "input", -1, [_human("q")]),
        FakeState("1f19870f-aaaa-6ce3-8037-b3c3667fa67b", "input", 0, [_human("q2")]),
    ]
    agent = FakeAgent(states)
    assert commands.resolve_checkpoint_id(agent, "t", full) == full
    assert commands.resolve_checkpoint_id(agent, "t", "1f19870f-3fe3") == full  # 短 id 前缀
    assert commands.resolve_checkpoint_id(agent, "t", "1f19870f") is None  # 歧义


def test_list_sessions_filters_sched_threads():
    class FakeConn:
        def execute(self, sql):
            return self

        def fetchall(self):
            # SQL 已含 WHERE NOT LIKE 'sched-%'，实际只返回非 sched 线程
            return [("default",), ("session-abc",)]

    class FakeCp:
        conn = FakeConn()

        @contextmanager
        def cursor(self, transaction=True):
            yield self.conn

    class FakeAgent2:
        checkpointer = FakeCp()

    text = commands.list_sessions(FakeAgent2())
    assert "default" in text
    assert "session-abc" in text
    assert "1." in text
    assert "/copy-session" in text
    assert "sched-tech-daily" not in text
    assert "/delete-session" in text


def test_resolve_session_target_by_index():
    class FakeConn:
        def execute(self, sql):
            return self

        def fetchall(self):
            return [("default",), ("session-abc",), ("session-xyz",)]

    class FakeCp:
        conn = FakeConn()

        @contextmanager
        def cursor(self, transaction=True):
            yield self.conn

    class FakeAgent:
        checkpointer = FakeCp()

    assert commands.resolve_session_target(FakeAgent(), "2") == "session-abc"
    assert commands.resolve_session_target(FakeAgent(), "9") is None


def test_dispatch_copy_session_command():
    text, new_thread, replay = commands.dispatch_command(object(), "session-1", "/copy-session")
    assert "已复制会话 ID: session-1" in text
    assert new_thread is None


def test_resolve_thread_id_prefix():
    class FakeConn:
        def execute(self, sql):
            return self

        def fetchall(self):
            return [("default",), ("session-abc123",), ("session-xyz",)]

    class FakeCp:
        conn = FakeConn()

        @contextmanager
        def cursor(self, transaction=True):
            yield self.conn

    class FakeAgent:
        checkpointer = FakeCp()

    assert commands.resolve_thread_id(FakeAgent(), "session-abc123") == "session-abc123"
    assert commands.resolve_thread_id(FakeAgent(), "session-abc") == "session-abc123"
    assert commands.resolve_thread_id(FakeAgent(), "session-") is None  # 歧义


def test_delete_session_removes_thread(monkeypatch, tmp_path):
    deleted: list[str] = []

    class FakeConn:
        def execute(self, sql):
            return self

        def fetchall(self):
            return [("session-old",), ("default",)]

    class FakeCp:
        conn = FakeConn()

        @contextmanager
        def cursor(self, transaction=True):
            yield self.conn

        def delete_thread(self, thread_id):
            deleted.append(thread_id)

    class FakeAgent:
        checkpointer = FakeCp()

    monkeypatch.setattr(commands, "project_root", lambda: tmp_path)

    import src.inbox_snapshots as inbox_snapshots
    import src.time_travel as tt

    monkeypatch.setattr(inbox_snapshots, "delete_writes_for_thread", lambda root, tid: 2)
    monkeypatch.setattr(tt, "delete_snapshots_for_thread", lambda root, tid: 1)

    text, new_thread = commands.delete_session(FakeAgent(), "session-old", "default")
    assert deleted == ["session-old"]
    assert "已删除会话 session-old" in text
    assert new_thread is None


def test_delete_session_current_switches_thread(monkeypatch, tmp_path):
    deleted: list[str] = []

    class FakeConn:
        def execute(self, sql):
            return self

        def fetchall(self):
            return [("session-old",)]

    class FakeCp:
        conn = FakeConn()

        @contextmanager
        def cursor(self, transaction=True):
            yield self.conn

        def delete_thread(self, thread_id):
            deleted.append(thread_id)

    class FakeAgent:
        checkpointer = FakeCp()

    monkeypatch.setattr(commands, "project_root", lambda: tmp_path)
    monkeypatch.setattr(
        "src.inbox_snapshots.delete_writes_for_thread", lambda root, tid: 0
    )
    monkeypatch.setattr(
        "src.time_travel.delete_snapshots_for_thread", lambda root, tid: 0
    )

    text, new_thread = commands.delete_session(FakeAgent(), "session-old", "session-old")
    assert deleted == ["session-old"]
    assert new_thread and new_thread.startswith("session-")
    assert "已删除当前会话" in text


def test_delete_session_rejects_sched():
    class FakeCp:
        def delete_thread(self, thread_id):
            raise AssertionError("should not delete")

    class FakeAgent:
        checkpointer = FakeCp()

    text, new_thread = commands.delete_session(
        FakeAgent(), "sched-tech-daily", "default"
    )
    assert "不能删除" in text
    assert new_thread is None


def test_dispatch_delete_session_command(monkeypatch, tmp_path):
    monkeypatch.setattr(
        commands,
        "delete_session",
        lambda agent, target, current, root=None: (f"deleted {target}", None),
    )

    text, new_thread, replay = commands.dispatch_command(
        object(), "default", "/delete-session session-abc"
    )
    assert text == "deleted session-abc"
    assert new_thread is None
    assert replay is None

    text2, new_thread2, _ = commands.dispatch_command(object(), "default", "/delete-session")
    assert text2 == "deleted default"


def test_session_thread_ids_filters_sched_threads():
    """sched-* 线程被 SQL WHERE 过滤，不返回。"""
    class FakeConn:
        def execute(self, sql):
            return self

        def fetchall(self):
            # SQL 已含 WHERE NOT LIKE 'sched-%'，实际只返回非 sched 线程
            return [("default",), ("session-abc",)]

    class FakeCp:
        conn = FakeConn()

        @contextmanager
        def cursor(self, transaction=True):
            yield self.conn

    class FakeAgent2:
        checkpointer = FakeCp()

    threads = commands.session_thread_ids(FakeAgent2())
    assert threads == ["default", "session-abc"]


def test_list_snapshots_formats_oldest_first(monkeypatch):
    import src.time_travel as tt

    # #361: 行形态 4→5 元组（第 5 元素 marker；''=手动快照）
    monkeypatch.setattr(
        tt,
        "list_snapshots",
        lambda root: [
            ("cid-0000000-aaaa", "default", "abcdef1234567890", "2026-08-15 06:43:59", ""),
            ("cid-0000000-bbbb", "default", "1122334455667788", "2026-08-16 10:15:00", ""),
        ],
    )
    text = commands.list_snapshots()
    assert "文件快照" in text
    assert "2026-08-15" in text
    assert "abcdef12" in text  # 短 commit (前10)
    assert "cid-0000000-a" in text  # 短 cid
    assert "cid-0000000-a" in text.split("\n")[1]  # 第一条是旧的
    assert "cid-0000000-b" in text.split("\n")[2]  # 第二条是新的
    assert "/rollback" in text


class FakeDispatchAgent:
    def __init__(self):
        self.checkpointer = None

    def get_state_history(self, config=None):
        return iter([])


def test_dispatch_unknown_command():
    text, new_thread, replay_cid = commands.dispatch_command(FakeDispatchAgent(), "t", "/bogus")
    assert "未知命令" in text
    assert new_thread is None
    assert replay_cid is None


def test_dispatch_history_command():
    text, new_thread, replay_cid = commands.dispatch_command(FakeDispatchAgent(), "t", "/history")
    assert "暂无历史" in text
    assert new_thread is None
    assert replay_cid is None


def test_dispatch_sessions_command():
    text, new_thread, replay_cid = commands.dispatch_command(FakeDispatchAgent(), "t", "/sessions")
    assert new_thread is None
    assert replay_cid is None


def test_dispatch_reload_without_scheduler():
    text, new_thread, replay_cid = commands.dispatch_command(FakeDispatchAgent(), "t", "/reload-schedules")
    assert "调度器未启动" in text
    assert new_thread is None
    assert replay_cid is None


def test_current_permissions_omits_defaults():
    state = {"default": "ask", "tools": {"execute": "allow", "write_file": "ask"}}
    out = commands.current_permissions(state)
    assert out == {"execute": "allow"}  # write_file==ask 省略，default 无 *


def test_current_permissions_keeps_non_default():
    state = {"default": "allow", "tools": {"execute": "deny", "write_file": "allow"}}
    out = commands.current_permissions(state)
    assert out == {"*": "allow", "execute": "deny"}


def test_always_approve_rejects_non_gated_tool():
    assert commands.always_approve({"default": "ask", "tools": {}}, "read_file") is False


def test_always_approve_persists_gated_tool(monkeypatch, tmp_path):
    state = {"default": "ask", "tools": {"execute": "ask", "write_file": "ask"}}

    class Cfg:
        pass

    import src.commands as cmds
    import src.permissions as perms

    written = {}

    def fake_dump(permissions, json_path):
        written["permissions"] = permissions
        written["path"] = json_path

    def fake_apply(state, tool, action, value="*"):
        state["tools"][tool] = action

    monkeypatch.setattr(cmds, "project_root", lambda: tmp_path)
    monkeypatch.setattr(perms, "dump_permissions_json", fake_dump)
    monkeypatch.setattr(perms, "apply_permission_override", fake_apply)

    assert commands.always_approve(state, "execute") is True
    assert state["tools"]["execute"] == "allow"
    assert written["permissions"] == {"execute": "allow"}


# --- #362 模式学习：always_approve(pattern=...) + /permissions 命令 ---

def test_always_approve_pattern_writes_pattern_key(monkeypatch):
    """#362: pattern 参数直通写规则键（validate 通过时），不改写前缀。"""
    state = {"default": "ask", "tools": {"execute": "ask"}}

    import src.commands as cmds
    import src.permissions as perms

    written = {}

    monkeypatch.setattr(cmds, "project_root", lambda: __import__("pathlib").Path("."))
    monkeypatch.setattr(perms, "dump_permissions_json", lambda p, j: written.update(p))
    monkeypatch.setattr(
        perms, "apply_permission_override",
        lambda st, tool, action, value="*": st["tools"].__setitem__(tool, action),
    )

    assert commands.always_approve(
        state, "execute", args={"command": "git status"}, pattern="git status *"
    ) is True
    assert state["tools"]["execute"] == {"*": "ask", "git status *": "allow"}
    assert written["execute"] == {"*": "ask", "git status *": "allow"}


def test_always_approve_pattern_invalid_falls_back_whole_tool(monkeypatch):
    """#362: 无效模式（不覆盖本次调用）→ 回落整工具 allow（防御性）。"""
    state = {"default": "ask", "tools": {"execute": "ask"}}

    import src.commands as cmds
    import src.permissions as perms

    monkeypatch.setattr(cmds, "project_root", lambda: __import__("pathlib").Path("."))
    monkeypatch.setattr(perms, "dump_permissions_json", lambda p, j: None)
    monkeypatch.setattr(
        perms, "apply_permission_override",
        lambda st, tool, action, value="*": st["tools"].__setitem__(tool, action),
    )

    # "git log *" 不覆盖 "git status" → 回落整工具
    assert commands.always_approve(
        state, "execute", args={"command": "git status"}, pattern="git log *"
    ) is True
    assert state["tools"]["execute"] == "allow"


def test_always_approve_pattern_deny_conflict_refuses_save(monkeypatch, caplog):
    """#362 打磨（裁定 3）：模式与既有 deny 相交 → 拒存（回落仅本次放行），日志留痕。

    复现面：deny "git status --short" + 经 "git status -s" 学 "git status *"，
    fnmatch 最后匹配胜出会翻 allow（deny 中间件与 when 同 resolver 同步翻转）——
    持久化前 deny_conflict 扫描堵死。拒存 → 规则集原样、不落盘、返回 False。
    """
    import logging

    import src.commands as cmds
    import src.permissions as perms

    state = {"default": "ask", "tools": {"execute": {"*": "ask", "git status --short": "deny"}}}
    dumped: list = []
    monkeypatch.setattr(cmds, "project_root", lambda: __import__("pathlib").Path("."))
    monkeypatch.setattr(perms, "dump_permissions_json", lambda p, j: dumped.append(p))
    with caplog.at_level(logging.INFO, logger="src.commands"):
        assert commands.always_approve(
            state, "execute", args={"command": "git status -s"}, pattern="git status *"
        ) is False
    # 仅本次放行 = 不落任何规则：deny 保留、无新模式键、无 jarvis.json 写回
    assert state["tools"]["execute"] == {"*": "ask", "git status --short": "deny"}
    assert dumped == []
    assert "deny 冲突拒存模式" in caplog.text
    assert "git status *" in caplog.text


def test_always_approve_pattern_no_deny_saves_normally(monkeypatch):
    """#362 打磨（裁定 3）对照：规则集无 deny（仅 ask/allow 键）→ 模式照常保存。"""
    import src.commands as cmds
    import src.permissions as perms

    state = {"default": "ask", "tools": {"execute": {"*": "ask", "git log --oneline": "allow"}}}
    monkeypatch.setattr(cmds, "project_root", lambda: __import__("pathlib").Path("."))
    monkeypatch.setattr(perms, "dump_permissions_json", lambda p, j: None)
    assert commands.always_approve(
        state, "execute", args={"command": "git status"}, pattern="git status *"
    ) is True
    assert state["tools"]["execute"]["git status *"] == "allow"


def test_always_approve_whole_tool_escape_skips_deny_scan(monkeypatch):
    """#362 打磨（裁定 3）：「全」整工具回落 = 显式逃生门，不走 deny 扫描
    （等价 /permissions 手动操作，与存量 approve_prefix 语义一致）。"""
    import src.commands as cmds
    import src.permissions as perms

    state = {"default": "ask", "tools": {"execute": {"*": "ask", "git status --short": "deny"}}}
    monkeypatch.setattr(cmds, "project_root", lambda: __import__("pathlib").Path("."))
    monkeypatch.setattr(perms, "dump_permissions_json", lambda p, j: None)
    monkeypatch.setattr(
        perms, "apply_permission_override",
        lambda st, tool, action, value="*": st["tools"].__setitem__(tool, action),
    )
    assert commands.always_approve(
        state, "execute", args={"command": "git status"}, prefix="*"
    ) is True
    assert state["tools"]["execute"] == "allow"  # 整工具 allow（逃生门生效）


def test_permissions_command_lists_patterns(monkeypatch):
    """#362: /permissions 无参 = 清单（工具 + 模式 + 删除用法）。"""
    state = {"default": "ask", "tools": {"execute": {"*": "ask", "git status *": "allow"}}}
    out = commands.permissions_command_text(state, "/permissions")
    assert "execute" in out
    assert "git status *" in out
    assert "/permissions del" in out


def test_permissions_command_empty_state():
    state = {"default": "ask", "tools": {}}
    out = commands.permissions_command_text(state, "/permissions")
    assert "还没有" in out


def test_permissions_command_delete_persists(monkeypatch):
    """#362: /permissions del <tool> <pattern> 删除规则键 + 写回 jarvis.json。"""
    import src.permissions as perms

    written = {}
    monkeypatch.setattr(perms, "dump_permissions_json", lambda p, j: written.update(p))
    state = {"default": "ask", "tools": {"execute": {"*": "ask", "git status *": "allow"}}}
    out = commands.permissions_command_text(state, '/permissions del execute "git status *"')
    assert "已删除" in out
    assert "git status *" not in state["tools"]["execute"]
    assert written["execute"] == {"*": "ask"}


def test_permissions_command_delete_missing(monkeypatch):
    """#362: 删除不存在的模式 → 指路清单，state 不变、不写盘。"""
    import src.permissions as perms

    monkeypatch.setattr(perms, "dump_permissions_json", lambda p, j: None)
    state = {"default": "ask", "tools": {"execute": {"*": "ask", "git *": "allow"}}}
    out = commands.permissions_command_text(state, '/permissions del execute "npm *"')
    assert "未找到" in out
    assert state["tools"]["execute"] == {"*": "ask", "git *": "allow"}


def test_permissions_command_usage_for_bad_args():
    state = {"default": "ask", "tools": {}}
    out = commands.permissions_command_text(state, "/permissions del")
    assert "用法" in out
    out2 = commands.permissions_command_text(state, "/permissions bogus")
    assert "用法" in out2


def test_permissions_command_none_state():
    assert "未初始化" in commands.permissions_command_text(None, "/permissions")


def test_cli_help_and_tui_help_share_commands():
    assert "/exit" in commands.CLI_HELP
    assert "/exit" in commands.TUI_HELP
    assert "/delete-session" in commands.CLI_HELP
    assert "Ctrl+Insert" in commands.TUI_HELP
    assert "[y]本次放行" in commands.CLI_HELP
    assert "[a]始终允许(模式)" in commands.CLI_HELP
    assert "按钮" in commands.TUI_HELP
    assert "[y]本次放行" not in commands.TUI_HELP


def test_tool_invocation_from_action_execute():
    inv = commands.ToolInvocation.from_action({"name": "execute", "args": {"command": "ls -la"}})
    assert inv.name == "execute"
    assert inv.path == "ls -la"
    assert inv.args == {"command": "ls -la"}


def test_tool_invocation_from_action_write_file():
    inv = commands.ToolInvocation.from_action({"name": "write_file", "args": {"file_path": "/tmp/x.py"}})
    assert inv.name == "write_file"
    assert inv.path == "/tmp/x.py"


def test_content_to_text_skips_tool_call_blocks():
    blocks = [
        {"type": "tool_call", "id": "c1", "name": "task", "args": {"subagent_type": "researcher"}},
        {"type": "text", "text": "正在委派"},
    ]
    assert commands.content_to_text(blocks) == "正在委派"
    assert commands.content_to_text([{"type": "tool_call", "name": "task"}]) == ""


def test_render_ignores_tool_call_only_content():
    ai = type("A", (), {"type": "ai", "content": [{"type": "tool_call", "name": "task", "args": {}}]})()
    assert commands.render([ai]) == ""


class FakeReplayAgent:
    def __init__(self, states):
        self._states = states

    def get_state_history(self, config=None):
        return iter(reversed(self._states))


def test_prepare_replay_resolves_checkpoint():
    cid = "cid-0000000-aaaa"
    agent = FakeReplayAgent([FakeState(cid, "input", -1, [_human("q")])])
    err, full_id = commands.prepare_replay(agent, "t", cid[:13])
    assert err is None
    assert full_id == cid


def test_prepare_replay_unknown_checkpoint():
    err, full_id = commands.prepare_replay(FakeReplayAgent([]), "t", "missing-id")
    assert "重跑失败" in err
    assert full_id is None


def test_dispatch_replay_command():
    cid = "cid-0000000-aaaa"
    agent = FakeReplayAgent([FakeState(cid, "input", -1, [_human("q")])])
    text, new_thread, replay_cid = commands.dispatch_command(agent, "t", f"/replay {cid[:13]}")
    assert text is None
    assert replay_cid == cid
    assert new_thread is None


def test_dispatch_replay_unknown_checkpoint():
    agent = FakeReplayAgent([])
    text, new_thread, replay_cid = commands.dispatch_command(agent, "t", "/replay missing-id")
    assert "重跑失败" in text
    assert new_thread is None
    assert replay_cid is None


def test_completed_turn_checkpoint_returns_end_of_saved_turn():
    input_cid = "cid-input-aaaaaa"
    end_cid = "cid-end-bbbbbbbb"
    next_input = "cid-input-cccccc"
    states = [
        FakeState(input_cid, "input", -1, [_human("你好")], next_=("model",)),
        FakeState(end_cid, "loop", 1, [_human("你好"), _ai("saved-hello")], next_=()),
        FakeState(
            next_input,
            "input",
            2,
            [_human("你好"), _ai("saved-hello"), _human("下一问")],
            next_=("model",),
        ),
    ]
    end = commands.completed_turn_checkpoint(FakeReplayAgent(states), "t", input_cid)
    assert end is not None
    assert end.config["configurable"]["checkpoint_id"] == end_cid
    assert commands.render(end.values["messages"]) == "saved-hello"


def test_completed_turn_checkpoint_pending_input_returns_none():
    cid = "cid-input-aaaaaa"
    agent = FakeReplayAgent([FakeState(cid, "input", -1, [_human("你好")], next_=("model",))])
    assert commands.completed_turn_checkpoint(agent, "t", cid) is None


class FakeForkAgent:
    """模拟真实 LangGraph：update_state 写入 config 里的 thread_id、原样返回（不产生新 thread）。"""

    def __init__(self, target_state):
        self._target = target_state
        self.update_calls = []

    def get_state_history(self, config=None):
        return iter([self._target])

    def update_state(self, config, values, as_node):
        self.update_calls.append((config, values, as_node))
        return {
            "configurable": {
                "thread_id": config["configurable"]["thread_id"],
                "checkpoint_id": "new-cp",
            }
        }


class FakeRollbackDispatchAgent:
    def __init__(self, states):
        self._states = states

    def get_state_history(self, config=None):
        return iter(reversed(self._states))


def test_dispatch_fork_returns_new_thread():
    cid = "cid-0000000-aaaa"
    target = FakeState(cid, "input", -1, [_human("q")], next_=("model",))
    agent = FakeForkAgent(target)
    text, new_thread, replay_cid = commands.dispatch_command(agent, "default", f"/fork {cid[:13]}")
    assert "分叉" in text
    # 显式新 tid（真实 LangGraph 的 update_state 不「产生」新 thread），且不复用主线
    assert new_thread.startswith("fork-") and new_thread != "default"
    assert agent.update_calls
    # 内核显式对新 tid 做首写（thread_config 无 checkpoint_id）
    written_cfg = agent.update_calls[-1][0]
    assert written_cfg["configurable"]["thread_id"] == new_thread
    assert "checkpoint_id" not in written_cfg["configurable"]


def test_dispatch_rollback_includes_inbox_listing(monkeypatch, tmp_path):
    cid = "cid-0000000-aaaa"
    vault = tmp_path / "vault"
    vault.mkdir()
    agent = FakeRollbackDispatchAgent([FakeState(cid, "input", -1)])

    import src.inbox_snapshots as inbox_snapshots
    import src.time_travel as tt

    monkeypatch.setattr(commands, "project_root", lambda: tmp_path)
    monkeypatch.setattr(tt, "resolve_commit", lambda root, full_id: "abc1234567")
    monkeypatch.setattr(tt, "rollback_commit", lambda root, commit: None)
    monkeypatch.setattr(
        inbox_snapshots,
        "restore_inbox_for_rollback",
        lambda root, vp, ag, tid, full_id: [
            ("/vault/Inbox/note.md", "还原"),
            ("/vault/Inbox/new.md", "删除"),
        ],
    )

    text, new_thread, replay_cid = commands.dispatch_command(
        agent, "session-1", f"/rollback {cid[:13]}", vault_path=vault
    )
    assert "已回退项目文件" in text
    assert "Inbox/Reports 还原:" in text
    assert "/vault/Inbox/note.md" in text
    assert "删除 /vault/Inbox/new.md" in text
    assert "/replay" in text
    assert new_thread is None


def test_dispatch_rollback_reports_empty_inbox(monkeypatch, tmp_path):
    cid = "cid-0000000-bbbb"
    vault = tmp_path / "vault"
    vault.mkdir()
    agent = FakeRollbackDispatchAgent([FakeState(cid, "input", -1)])

    import src.inbox_snapshots as inbox_snapshots
    import src.time_travel as tt

    monkeypatch.setattr(commands, "project_root", lambda: tmp_path)
    monkeypatch.setattr(tt, "resolve_commit", lambda root, full_id: None)
    monkeypatch.setattr(
        inbox_snapshots,
        "restore_inbox_for_rollback",
        lambda *args, **kwargs: [],
    )

    text, _, replay_cid = commands.dispatch_command(
        agent, "session-1", f"/rollback {cid[:13]}", vault_path=vault
    )
    assert "未找到 checkpoint" in text or "跳过项目文件回退" in text
    assert "Inbox/Reports：该会话无需要还原的文件" in text


def test_channel_values_stuck_detects_pregel_tasks_and_branch():
    assert not commands.channel_values_stuck(None)
    assert not commands.channel_values_stuck({"messages": []})
    assert commands.channel_values_stuck({"__pregel_tasks": [{"id": "x"}]})
    assert commands.channel_values_stuck({"branch:to:model": None})


def test_repair_stuck_thread_rolls_back_to_last_good_checkpoint():
    class FakeTuple:
        def __init__(self, channel_values):
            self.checkpoint = {"channel_values": channel_values}

    class FakeCheckpointer:
        def __init__(self):
            self.by_cid = {
                "bad": {"__pregel_tasks": [{"id": "x"}], "branch:to:model": None},
                "good": {"messages": []},
            }
            self.updated = None

        def get_tuple(self, config):
            cid = config["configurable"].get("checkpoint_id")
            if cid is None:
                return FakeTuple(self.by_cid["bad"])
            return FakeTuple(self.by_cid[cid])

        def delete_thread(self, thread_id):
            self.deleted = thread_id

    class RepairAgent:
        def __init__(self):
            self.checkpointer = FakeCheckpointer()
            self._states = [
                FakeState("good", "input", -1),
                FakeState("bad", "loop", 1),
            ]

        def get_state_history(self, config=None):
            return iter(reversed(self._states))

        def update_state(self, config, values):
            self.checkpointer.updated = config

    agent = RepairAgent()
    assert commands.repair_stuck_thread(agent, "default") is True
    assert agent.checkpointer.updated == {
        "configurable": {
            "thread_id": "default",
            "checkpoint_id": "good",
            "checkpoint_ns": "",
        }
    }


def test_turn_needs_finalize_detects_stuck_and_pending_next(monkeypatch):
    class CleanState:
        def __init__(self):
            self.next = ()

    class PendingState:
        def __init__(self):
            self.next = ("model",)

    class CleanAgent:
        checkpointer = object()

        def get_state(self, config=None):
            return CleanState()

    class PendingAgent:
        checkpointer = object()

        def get_state(self, config=None):
            return PendingState()

    monkeypatch.setattr(commands, "checkpoint_config_stuck", lambda *a, **k: False)
    assert not commands.turn_needs_finalize(CleanAgent(), "t")
    assert commands.turn_needs_finalize(PendingAgent(), "t")
    monkeypatch.setattr(commands, "checkpoint_config_stuck", lambda *a, **k: True)
    assert commands.turn_needs_finalize(CleanAgent(), "t")


def test_finalize_turn_rolls_back_pending_interrupt():
    class FakeTuple:
        def __init__(self, channel_values):
            self.checkpoint = {"channel_values": channel_values}

    class FakeCheckpointer:
        def __init__(self):
            self.by_cid = {
                "pending": {"messages": []},
                "good": {"messages": []},
            }
            self.updated = None

        def get_tuple(self, config):
            cid = config["configurable"].get("checkpoint_id")
            if cid is None:
                return FakeTuple({"messages": []})
            return FakeTuple(self.by_cid[cid])

    class PendingState:
        def __init__(self, cid, *, next=()):
            self.config = {"configurable": {"checkpoint_id": cid}}
            self.next = next

    class FinalizeAgent:
        def __init__(self):
            self.checkpointer = FakeCheckpointer()
            self._history = [
                PendingState("good", next=()),
                PendingState("pending", next=("tools",)),
            ]

        def get_state(self, config=None):
            return PendingState("pending", next=("tools",))

        def get_state_history(self, config=None):
            return iter(reversed(self._history))

        def update_state(self, config, values):
            self.checkpointer.updated = config

    agent = FinalizeAgent()
    assert commands.turn_needs_finalize(agent, "default") is True
    assert commands.finalize_turn(agent, "default") is True
    assert agent.checkpointer.updated == {
        "configurable": {
            "thread_id": "default",
            "checkpoint_id": "good",
            "checkpoint_ns": "",
        }
    }


def test_format_agent_error_mentions_delete_session():
    class BadRequestError(Exception):
        pass

    err = BadRequestError("Error code: 400 - {'model': 'muse-spark'}")
    from src import streaming

    msg = streaming.format_agent_error(err)
    assert "/delete-session" in msg
    assert "-n" in msg


class _FakeCheckpointer:
    def __init__(self, *, stuck: bool = False, cp_count: int = 0, cp_max: int = 0):
        self.stuck = stuck
        self.cp_count = cp_count
        self.cp_max = cp_max

    def get_tuple(self, config):
        if not self.stuck:
            return None
        return type("T", (), {"checkpoint": {"channel_values": {"__pregel_tasks": [{}]}}})()


class _FakeConn:
    def __init__(self, count, max_size):
        self._count = count
        self._max = max_size

    def execute(self, sql, params=()):
        return self

    def fetchone(self):
        return (self._count, self._max)


class _FakeDoctorAgent:
    def __init__(self, *, stuck=False, messages=None, cp_count=0, cp_max=0):
        self.checkpointer = _FakeCheckpointer(stuck=stuck)
        self.checkpointer.conn = _FakeConn(cp_count, cp_max)
        self._messages = messages or []

    def get_state(self, config=None):
        return type("S", (), {"values": {"messages": self._messages}})()


def test_format_doctor_report_healthy(tmp_path, monkeypatch):
    from src.config import Config

    monkeypatch.setattr(commands, "resolve_env_file", lambda root: tmp_path / ".env")
    monkeypatch.setattr(commands, "resolve_jarvis_json", lambda root: tmp_path / "jarvis.json")
    (tmp_path / ".env").write_text("BASE_URL=http://x\nAPI_KEY=secret\nMODEL_ID=m\nTAVILY_KEY=t", encoding="utf-8")
    (tmp_path / "jarvis.json").write_text('{"obsidian_vault":"v","permissions":{"*":"ask"}}', encoding="utf-8")

    cfg = Config(
        project_root=tmp_path,
        base_url="http://x",
        api_key="secret-key",
        model_id="m",
        tavily_key="t",
        vault_path=(tmp_path / "v").resolve(),
        memory_dir=tmp_path / "memory",
        checkpoint_db=tmp_path / "cp.sqlite",
        schedules_dir=tmp_path / "schedules",
        skills=(),
        mcps={"servers": {}},
        permissions={"*": "ask"},
        hooks={},
        agents={},
        rag_ollama_base_url="http://localhost:11434",
        rag_embed_model="embed",
        execution_max_steps=200,
        tui={"theme": "flexoki"},
    )
    from src.agent import _register_jarvis_harness

    _register_jarvis_harness("m")
    agent = _FakeDoctorAgent(messages=[_human("hi")], cp_count=3, cp_max=1200)
    text = commands.format_doctor_report(cfg, agent, "default", mcp_tool_count=0)
    assert "JARVIS 诊断" in text
    assert "会话状态:   正常" in text
    assert "m" in text
    assert "secr…" in text
    assert "permissions: *=ask" in text
    assert "消息条数:   1" in text
    assert "execute 已加载" in text
    assert "write_todos 已加载" in text
    assert "quick_search 已配置" in text
    assert "HarnessProfile: 已加载 (m)" in text
    assert "permission hooks: 0" in text
    assert "skills:" in text


def test_format_doctor_report_stuck(tmp_path, monkeypatch):
    from src.config import Config

    monkeypatch.setattr(commands, "resolve_env_file", lambda root: tmp_path / ".env")
    monkeypatch.setattr(commands, "resolve_jarvis_json", lambda root: tmp_path / "jarvis.json")

    cfg = Config(
        project_root=tmp_path,
        base_url="http://x",
        api_key="k",
        model_id="m",
        tavily_key="t",
        vault_path=tmp_path,
        memory_dir=tmp_path,
        checkpoint_db=tmp_path / "cp.sqlite",
        schedules_dir=tmp_path,
        skills=(),
        mcps={},
        permissions={},
        hooks={},
        agents={},
        rag_ollama_base_url="http://localhost:11434",
        rag_embed_model="embed",
        execution_max_steps=200,
        tui={},
    )
    agent = _FakeDoctorAgent(stuck=True)
    text = commands.format_doctor_report(cfg, agent, "default")
    assert "⚠ 未完成" in text
    assert "/delete-session" in text


# ---------------------------------------------------------------------------
# #344: /doctor 模型参数可观测（temperature / reasoning_effort / context_limit）
# 自建临时目录纪律：不用 tmp_path（宿主 temp 中毒史）
# ---------------------------------------------------------------------------


def _doctor_scratch(tag: str):
    import os
    import tempfile
    import time
    from pathlib import Path

    base = Path(tempfile.gettempdir()) / f"jarvis_cmd_doc_{tag}_{os.getpid()}_{int(time.time() * 1000)}"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _mk_doctor_config(base, **overrides):
    from src.config import Config

    fields = dict(
        project_root=base,
        base_url="http://x",
        api_key="k",
        model_id="m",
        tavily_key="t",
        vault_path=base / "v",
        memory_dir=base / "memory",
        checkpoint_db=base / "cp.sqlite",
        schedules_dir=base / "schedules",
        skills=(),
        mcps={},
        permissions={},
        hooks={},
        agents={},
        rag_ollama_base_url="http://localhost:11434",
        rag_embed_model="embed",
        execution_max_steps=200,
        tui={},
    )
    fields.update(overrides)
    return Config(**fields)


def test_doctor_report_model_params_from_config():
    """AC#344-可观测#1：无 live 模型实例 → 报告配置生效值（三键齐全）。"""
    import shutil

    base = _doctor_scratch("cfg")
    try:
        cfg = _mk_doctor_config(base, temperature=0.6, reasoning_effort="low", context_limit=65536)
        text = commands.format_doctor_report(cfg, _FakeDoctorAgent(), "default")
        assert "模型参数:" in text
        assert "temperature=0.6" in text
        assert "reasoning_effort=low" in text
        assert "context_limit=65536" in text
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_doctor_report_temperature_unset_and_ctx_zero_labels():
    """AC#344-可观测#2：temperature 未设 → 「未设置（网关默认）」；context_limit=0 → 未启用压缩。"""
    import shutil

    base = _doctor_scratch("labels")
    try:
        cfg = _mk_doctor_config(base, temperature=None, reasoning_effort="high", context_limit=0)
        text = commands.format_doctor_report(cfg, _FakeDoctorAgent(), "default")
        assert "temperature=未设置（网关默认）" in text
        assert "reasoning_effort=high" in text
        assert "context_limit=0（未启用压缩）" in text
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_doctor_report_model_params_prefer_live_model():
    """AC#344-可观测#3：挂 live 模型实例 → 读实例真值（反映 /model 切换后的档位）。"""
    import shutil
    from types import SimpleNamespace

    base = _doctor_scratch("live")
    try:
        cfg = _mk_doctor_config(base, temperature=0.6, reasoning_effort="high", context_limit=131072)
        agent = _FakeDoctorAgent()
        agent._jarvis_model = SimpleNamespace(temperature=0.2, reasoning_effort="medium")
        text = commands.format_doctor_report(cfg, agent, "default")
        assert "temperature=0.2" in text
        assert "reasoning_effort=medium" in text
        assert "temperature=0.6" not in text  # live 值压过配置值
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_doctor_report_healed_effort_labeled():
    """AC#344-可观测#4：400 自愈后 live reasoning_effort=None → 标注「配置 high 未生效」。"""
    import shutil
    from types import SimpleNamespace

    base = _doctor_scratch("healed")
    try:
        cfg = _mk_doctor_config(base, reasoning_effort="high")
        agent = _FakeDoctorAgent()
        agent._jarvis_model = SimpleNamespace(temperature=None, reasoning_effort=None)
        text = commands.format_doctor_report(cfg, agent, "default")
        assert "reasoning_effort=未设置（配置 high 未生效）" in text
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_dispatch_doctor(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "src.config.load_config",
        lambda: type("C", (), {
            "project_root": tmp_path,
            "base_url": "u",
            "api_key": "k",
            "model_id": "m",
            "tavily_key": "t",
            "vault_path": tmp_path,
            "memory_dir": tmp_path,
            "checkpoint_db": tmp_path / "cp.sqlite",
            "schedules_dir": tmp_path,
            "skills": (),
            "mcps": {},
            "permissions": {},
            "agents": {},
            "rag_ollama_base_url": "http://localhost:11434",
            "rag_embed_model": "e",
            "tui": {},
        })(),
    )
    monkeypatch.setattr("src.mcps.load_mcp_tools", lambda mcps: [])
    monkeypatch.setattr(commands, "format_doctor_report", lambda *a, **k: "doctor-ok")
    text, new_thread, replay = commands.dispatch_command(_FakeDoctorAgent(), "t1", "/doctor")
    assert text == "doctor-ok"
    assert new_thread is None
    assert replay is None

class _FakeSnapshot:
    def __init__(self, values):
        self.values = values


def _agent_with_thread(thread_id, messages):
    class FakeAgent:
        def get_state(self, config):
            assert config == {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
            return _FakeSnapshot({"messages": messages})

    return FakeAgent()


class _Msg:
    def __init__(self, type_, content):
        self.type = type_
        self.content = content


def test_first_human_text_extracts_first_human():
    agent = _agent_with_thread(
        "t1",
        [_Msg("ai", "回复"), _Msg("human", "第一个问题"), _Msg("human", "第二个问题")],
    )
    assert commands.first_human_text(agent, "t1") == "第一个问题"


def test_first_human_text_truncates_and_flattens_newlines():
    long = "这是一个超过十八个字符的很长很长的中文问题内容继续继续"
    agent = _agent_with_thread("t1", [_Msg("human", f"  {long}\n第二行  ")])
    result = commands.first_human_text(agent, "t1")
    assert "\n" not in result
    assert len(result) <= 18
    assert result.startswith("这是")


def test_first_human_text_empty_falls_back_to_empty():
    agent = _agent_with_thread("t1", [_Msg("ai", "只有 ai 消息")])
    assert commands.first_human_text(agent, "t1") == ""


def test_first_human_text_state_error_returns_empty():
    class BoomAgent:
        def get_state(self, config):
            raise RuntimeError("boom")

    assert commands.first_human_text(BoomAgent(), "t1") == ""


def test_session_label_prefers_summary_falls_back_to_id():
    agent = _agent_with_thread("t1", [_Msg("human", "帮我写个 fizzbuzz 测试")])
    empty_agent = _agent_with_thread("t2", [])
    assert commands.session_label(agent, "t1") == "帮我写个 fizzbuzz 测试"[:18]
    assert commands.session_label(empty_agent, "t2") == "t2"


def test_list_sessions_shows_summary():
    class FakeConn:
        def execute(self, sql):
            return self

        def fetchall(self):
            return [("with-msg",), ("empty-thread",)]

    _cp_conn = FakeConn()

    def _cp_cursor(transaction=True):
        from contextlib import contextmanager
        @contextmanager
        def _inner(transaction=True):
            yield _cp_conn
        return _inner()

    class FakeAgent3:
        checkpointer = type("Cp", (), {"conn": _cp_conn, "cursor": _cp_cursor})()

        def get_state(self, config):
            tid = config["configurable"]["thread_id"]
            msgs = [] if tid == "empty-thread" else [_Msg("human", "帮我写个 fizzbuzz")]
            return _FakeSnapshot({"messages": msgs})

    text = commands.list_sessions(FakeAgent3())
    assert "帮我写个 fizzbuzz" in text
    assert "empty-thread" in text


def test_thread_config_literal_single_source():
    """⑥: checkpoint 配置字面量的唯一出处。"""
    assert commands.thread_config("t1") == {"configurable": {"thread_id": "t1", "checkpoint_ns": ""}}
    assert commands.thread_config("t1", "c9") == {
        "configurable": {"thread_id": "t1", "checkpoint_ns": "", "checkpoint_id": "c9"}
    }


def test_thread_history_text_extracts_all_messages():
    """#13: thread_history_text 返回全部消息（用户+AI）带角色标注。"""
    class _M:
        def __init__(self, type_, content):
            self.type = type_
            self.content = content

    class _Snap:
        def __init__(self, msgs):
            self.values = {"messages": msgs}

    agent = type("A", (), {
        "get_state_history": lambda self, config: iter([
            _Snap([_M("human", "你好"), _M("ai", "第一次回复"),
                   _M("human", "继续"), _M("ai", "第二次回复")]),
        ]),
    })()
    pairs = commands.thread_history_text(agent, "t1")
    assert pairs == [
        ("user", "你好"), ("ai", "第一次回复"),
        ("user", "继续"), ("ai", "第二次回复"),
    ]


def test_thread_history_text_empty():
    class _Snap:
        values = {"messages": []}
    agent = type("A", (), {
        "get_state_history": lambda self, config: iter([_Snap()]),
    })()
    assert commands.thread_history_text(agent, "t1") == []


def test_thread_history_text_max_messages():
    class _M:
        def __init__(self, t, c): self.type, self.content = t, c
    class _Snap:
        def __init__(self, msgs): self.values = {"messages": msgs}

    msgs = [_M("human", f"q{i}") if i % 2 == 0 else _M("ai", f"a{i}") for i in range(10)]
    agent = type("A", (), {
        "get_state_history": lambda self, config: iter([_Snap(msgs)]),
    })()
    pairs = commands.thread_history_text(agent, "t1", max_messages=4)
    assert len(pairs) == 4
    assert pairs[0] == ("user", "q6")


def test_thread_history_text_handles_list_content():
    """deepagents 消息 content 为 list[dict]（多模态块）。"""
    class _Snap:
        def __init__(self, msgs): self.values = {"messages": msgs}
    class _M:
        def __init__(self, t, c): self.type, self.content = t, c

    agent = type("A", (), {
        "get_state_history": lambda self, config: iter([
            _Snap([_M("ai", [{"type": "text", "text": "块格式回复"}])]),
        ]),
    })()
    pairs = commands.thread_history_text(agent, "t1")
    assert pairs == [("ai", "块格式回复")]


def test_thread_history_text_state_error():
    agent = type("A", (), {"get_state_history": lambda self, config: (_ for _ in ()).throw(RuntimeError("boom"))})()
    assert commands.thread_history_text(agent, "t1") == []


def test_last_ai_text_compat():
    """向后兼容：last_ai_text 取最后一条 AI 回复。"""
    class _M:
        def __init__(self, t, c): self.type, self.content = t, c
    class _Snap:
        def __init__(self, msgs): self.values = {"messages": msgs}

    agent = type("A", (), {
        "get_state_history": lambda self, config: iter([
            _Snap([_M("human", "q"), _M("ai", "最后回复")]),
        ]),
    })()
    assert commands.last_ai_text(agent, "t1") == "最后回复"


def _cfg_manual(tmp_path):
    """#09: 含 manual-only skill 的最小 Config（字段对齐 test_skill_discovery._cfg）。"""
    from src.config import Config

    sk = tmp_path / "skills" / "manual-skill"
    sk.mkdir(parents=True)
    (sk / "SKILL.md").write_text(
        "---\n"
        "name: manual-skill\n"
        "description: 手动专用 skill。\n"
        "disable-model-invocation: true\n"
        "---\n\n"
        "# M\n"
        "步骤一：做点事\n",
        encoding="utf-8",
    )
    return Config(
        project_root=tmp_path,
        base_url="http://x",
        api_key="k",
        model_id="m",
        tavily_key="t",
        vault_path=tmp_path / "vault",
        memory_dir=tmp_path / "memory",
        checkpoint_db=tmp_path / "cp.sqlite",
        schedules_dir=tmp_path / "schedules",
        skills=(tmp_path / "skills",),
        mcps={},
        permissions={},
        hooks={},
        agents={},
        rag_ollama_base_url="http://localhost:11434",
        rag_embed_model="embed",
        execution_max_steps=200,
        tui={},
    )


def test_dispatch_skills_lists_manual_tag(tmp_path, monkeypatch):
    import src.config as config_mod

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jh"))
    cfg = _cfg_manual(tmp_path)
    monkeypatch.setattr(config_mod, "load_config", lambda: cfg)
    text, new_thread, replay = commands.dispatch_command(FakeAgent([]), "t", "/skills")
    assert new_thread is None and replay is None
    assert "manual-skill [manual]" in text
    assert "/use" in text


def test_expand_use_command_missing_skill_and_usage(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jh"))
    cfg = _cfg_manual(tmp_path)
    msg, err = commands.expand_use_command(cfg, "/use")
    assert msg is None and "用法" in err
    msg, err = commands.expand_use_command(cfg, "/use no-such-skill")
    assert msg is None and "未找到" in err
    msg, err = commands.expand_use_command(cfg, "/use manual-skill 请执行")
    assert err is None
    assert msg.startswith("[skill:manual-skill]")
    assert "步骤一：做点事" in msg
    assert "任务：请执行" in msg


# ---------------------------------------------------------------------------
# YOLO 模式（tui-ux12）：/yolo on | off 开关（线程级、仅本会话、幂等文案）
# ---------------------------------------------------------------------------

def test_dispatch_yolo_query_on_off_full_cycle():
    from src.permissions import build_permission_interrupts, yolo_active

    _io, state = build_permission_interrupts({})
    agent = FakeDispatchAgent()

    text, nt, rc = commands.dispatch_command(agent, "ty", "/yolo", permission_state=state)
    assert text == "YOLO 状态：本会话已关闭"
    assert nt is None and rc is None
    assert not yolo_active(state, "ty")  # 裸查询不改状态

    text, _, _ = commands.dispatch_command(agent, "ty", "/yolo on", permission_state=state)
    assert text == "YOLO 已开启：本会话所有动作免审批（vault 写保护与步数/harness 拦截仍生效，/yolo off 关闭）"
    assert yolo_active(state, "ty")

    # 幂等：重复 on 回「已开启」短文案
    text, _, _ = commands.dispatch_command(agent, "ty", "/yolo on", permission_state=state)
    assert text == "YOLO 已开启（本会话免审批；vault 写保护、步数预算与 harness 拦截仍生效）"
    assert yolo_active(state, "ty")

    text, _, _ = commands.dispatch_command(agent, "ty", "/yolo off", permission_state=state)
    assert text == "YOLO 已关闭：恢复本会话原 permissions 规则"
    assert not yolo_active(state, "ty")

    # 幂等：重复 off 回「已关闭」短文案
    text, _, _ = commands.dispatch_command(agent, "ty", "/yolo off", permission_state=state)
    assert text == "YOLO 已关闭（本会话）"


def test_dispatch_yolo_bad_arg():
    from src.permissions import build_permission_interrupts

    _io, state = build_permission_interrupts({})
    text, nt, rc = commands.dispatch_command(FakeDispatchAgent(), "ty", "/yolo x", permission_state=state)
    assert text == "用法: /yolo on | /yolo off"
    assert nt is None and rc is None


def test_dispatch_yolo_without_permission_state_does_not_crash():
    text, nt, rc = commands.dispatch_command(FakeDispatchAgent(), "ty", "/yolo on")
    assert "不可用" in text
    assert nt is None and rc is None


def test_dispatch_yolo_on_auto_offs_proxy_text():
    """Issue #9 互斥：/yolo on 自动关已开的替我审批，回复注明「随之关闭」。"""
    from src.permissions import build_permission_interrupts, proxy_active, yolo_active

    _io, state = build_permission_interrupts({})
    text, _, _ = commands.dispatch_command(FakeDispatchAgent(), "tm", "/proxy on", permission_state=state)
    assert proxy_active(state, "tm")
    text, nt, rc = commands.dispatch_command(FakeDispatchAgent(), "tm", "/yolo on", permission_state=state)
    assert "YOLO 已开启：本会话所有动作免审批" in text
    assert "替我审批已随之关闭" in text  # 互斥标注
    assert nt is None and rc is None
    assert yolo_active(state, "tm")
    assert not proxy_active(state, "tm")


def test_help_includes_yolo():
    assert "/yolo" in commands.CLI_HELP
    assert "/yolo" in commands.TUI_HELP
    assert "YOLO" in commands.CLI_HELP


# ---------------------------------------------------------------------------
# tui-ux13: build_submission 多行提交载荷（尾空白裁 + / 命令多行门禁）
# ---------------------------------------------------------------------------

def test_build_submission_single_line_unchanged():
    assert commands.build_submission("hello ") == ("hello", None)


def test_build_submission_strips_trailing_whitespace_and_newlines():
    assert commands.build_submission("第一行\na\n\n") == ("第一行\na", None)


def test_build_submission_empty_returns_none():
    assert commands.build_submission("") == (None, None)
    assert commands.build_submission("   \n  ") == (None, None)


def test_build_submission_slash_multiline_rejected():
    assert commands.build_submission("/history\nx") == (None, "/ 命令请放一行")
    assert commands.build_submission("  /history\nx") == (None, "/ 命令请放一行")


def test_build_submission_slash_single_line_allowed():
    assert commands.build_submission("/history") == ("/history", None)


def test_build_submission_virtual_prefix_multiline_allowed():
    vpm = ("/workspace/", "/vault/")
    assert commands.build_submission("/workspace/ls\n--detail", vpm) == ("/workspace/ls\n--detail", None)


# --- /compact ----------------------------------------------------------------

class FakeCompactModel:
    def __init__(self, content="这是摘要内容", fail=False):
        self.content = content
        self.fail = fail
        self.prompts = []

    def invoke(self, msgs):
        self.prompts.append([m.content for m in msgs])
        if self.fail:
            raise RuntimeError("boom")
        from langchain_core.messages import AIMessage

        return AIMessage(content=self.content)


class FakeCompactAgent:
    def __init__(self, messages, model=None):
        self.messages = messages
        self.model = model
        self._jarvis_model = model
        self.checkpointer = None
        self.state_updates = []

    def get_state(self, cfg, *a, **k):
        return type("Head", (), {"values": {"messages": self.messages}})()

    def update_state(self, cfg, values, as_node=None, **k):
        self.state_updates.append((cfg, values, as_node))
        return None


def _compact_msgs():
    from langchain_core.messages import AIMessage, HumanMessage

    return [
        HumanMessage(content="问题一"),
        AIMessage(content="回答一"),
        HumanMessage(content="问题二"),
        AIMessage(content="回答二"),
    ]


def test_compact_no_model():
    agent = FakeCompactAgent(_compact_msgs(), model=None)
    assert commands.compact(agent, "t") == "无法压缩上下文：模型不可用"
    assert agent.state_updates == []


def test_compact_too_few_messages():
    agent = FakeCompactAgent(_compact_msgs()[:3], model=FakeCompactModel())
    text = commands.compact(agent, "t")
    assert text.startswith("消息太少（3 条")
    assert agent.state_updates == []


def test_compact_success_rewrites_history():
    from langchain_core.messages import SystemMessage

    agent = FakeCompactAgent(_compact_msgs(), model=FakeCompactModel())
    text = commands.compact(agent, "t")
    assert text.startswith("已压缩上下文：原 4 条消息")
    assert len(agent.model.prompts[0]) == 2  # gui15: System+Human 成对请求（单 SystemMessage 致网关 400 的回归）
    assert len(agent.state_updates) == 1
    cfg, values, as_node = agent.state_updates[0]
    assert as_node is None  # head 保持终态 next=()（带 as_node 会在下一轮 finalize_turn fork 回去、旧历史复活）
    assert len(values["messages"]) == 2
    from langgraph.graph.message import REMOVE_ALL_MESSAGES

    assert values["messages"][0].id == REMOVE_ALL_MESSAGES
    assert isinstance(values["messages"][1], SystemMessage)
    assert values["messages"][1].content == "[上下文压缩]\n这是摘要内容"


def test_compact_guide_appended_to_prompt():
    agent = FakeCompactAgent(_compact_msgs(), model=FakeCompactModel())
    commands.compact(agent, "t", guide="保留关键命令")
    # gui15: System+Human 成对请求；用户提示随 HumanMessage 下发
    role, human = agent.model.prompts[0]
    assert len(agent.model.prompts[0]) == 2
    assert "会话压缩器" in role
    assert "用户提示" in human
    assert "保留关键命令" in human
    assert "对话历史" in human


def test_compact_empty_summary_falls_back():
    agent = FakeCompactAgent(_compact_msgs(), model=FakeCompactModel(content=""))
    text = commands.compact(agent, "t")
    # gui15: 模型摘要为空 → 本地简摘兜底，历史照常重写（仅消息层）
    assert text.startswith("已压缩上下文：原 4 条消息")
    assert "模型未产出摘要" in text
    assert len(agent.state_updates) == 1
    _, values, _ = agent.state_updates[0]
    from langchain_core.messages import SystemMessage

    assert isinstance(values["messages"][1], SystemMessage)
    assert "（本地简摘，模型未产出摘要）" in values["messages"][1].content
    # 简摘行形如「用户： 问题一」（label 后跟空格），只断言关键片段
    assert "用户：" in values["messages"][1].content
    assert "问题一" in values["messages"][1].content


def test_compact_exception_keeps_history():
    agent = FakeCompactAgent(_compact_msgs(), model=FakeCompactModel(fail=True))
    text = commands.compact(agent, "t")
    assert "RuntimeError" in text and "boom" in text
    # gui15: 失败时返回解决指引（三步），不再裸吐异常
    assert "解决指引" in text
    assert "/delete-session" in text
    assert agent.state_updates == []


def test_dispatch_compact_no_model():
    agent = FakeCompactAgent(_compact_msgs(), model=None)
    out = commands.dispatch_command(agent, "t", "/compact")
    assert out == ("无法压缩上下文：模型不可用", None, None)


def test_dispatch_compact_with_guide():
    agent = FakeCompactAgent(_compact_msgs(), model=FakeCompactModel())
    out = commands.dispatch_command(agent, "t", "/compact 保留重要结论")
    text, new_thread, replay_cid = out
    assert text.startswith("已压缩")
    assert new_thread is None and replay_cid is None
    # gui15: guide 随 HumanMessage（第二条）下发
    assert any("保留重要结论" in p[1] for p in agent.model.prompts)



# ---------------------------------------------------------------- #goal 03
from tests._goal_harness import goal_tmp as _goal_tmp  # noqa: E402


def test_goal_set_no_record_creates():
    with _goal_tmp("set") as d:
        p = d / "goals.json"
        out = commands.goal_command_text("t1", "/goal 修好登录 bug", p)
        assert out.startswith("目标已创建：'修好登录 bug'")
        assert "0/200" in commands.goal_text("t1", p)


def test_goal_set_existing_active_reports_exists():
    with _goal_tmp("exists") as d:
        p = d / "goals.json"
        commands.goal_command_text("t1", "/goal A", p)
        out = commands.goal_command_text("t1", "/goal B", p)
        assert "目标已存在" in out and "进行中" in out and "/goal clear" in out
        assert "/goal edit 变更目标" in out


def test_goal_pause_four_states():
    from src import goals as g
    with _goal_tmp("pause") as d:
        p = d / "goals.json"
        assert "本会话无目标，无需暂停" in commands.goal_command_text("t1", "/goal pause", p)
        commands.goal_command_text("t1", "/goal A", p)
        assert "目标已暂停：'A'" in commands.goal_command_text("t1", "/goal pause", p)
        assert "已暂停" in commands.goal_command_text("t1", "/goal pause", p)  # 幂等：重复 pause
        g.goal_resume(path=p, thread_id="t1")
        g.goal_mark_budget_exhausted(path=p, thread_id="t1")
        assert "目标已终态（回合预算耗尽）" in commands.goal_command_text("t1", "/goal pause", p)


def test_goal_resume_four_states():
    import json

    from src import goals as g
    with _goal_tmp("resume") as d:
        p = d / "goals.json"
        assert "本会话无目标，无需恢复" in commands.goal_command_text("t1", "/goal resume", p)
        commands.goal_command_text("t1", "/goal A", p)
        # diagnosing-bugs 修复：active+预算未尽 → 链重启手枍文案（不再静默"无需 resume"）
        assert "重新开跑目标「A」" in commands.goal_command_text("t1", "/goal resume", p)
        # active+预算耗尽（turns_used>=max，终态 mark 未做）→ 仍存储层文案
        rec = json.loads(p.read_text(encoding="utf-8"))
        rec["t1"]["turns_used"] = rec["t1"]["max_turns"]
        p.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
        assert "goal 已 active，无需 resume" in commands.goal_command_text("t1", "/goal resume", p)
        g.goal_pause(path=p, thread_id="t1")
        assert "目标已恢复：'A'" in commands.goal_command_text("t1", "/goal resume", p)
        g.goal_complete(path=p, thread_id="t1", audit_evidence="e")
        assert "目标已终态（已完成）" in commands.goal_command_text("t1", "/goal resume", p)


def test_goal_clear_states():
    from src import goals as g
    with _goal_tmp("clear") as d:
        p = d / "goals.json"
        assert "本会话无目标，无需清除" in commands.goal_command_text("t1", "/goal clear", p)
        commands.goal_command_text("t1", "/goal A", p)
        assert "目标已清除（进行中）：'A'" in commands.goal_command_text("t1", "/goal clear", p)
        assert "本会话无目标" in commands.goal_text("t1", p)
        # 终态也可 clear
        commands.goal_command_text("t2", "/goal B", p)
        g.goal_complete(path=p, thread_id="t2", audit_evidence="e")
        assert "目标已清除（已完成）：'B'" in commands.goal_command_text("t2", "/goal clear", p)


def test_goal_status_and_goal_text_render():
    from src import goals as g
    with _goal_tmp("status") as d:
        p = d / "goals.json"
        assert "本会话无目标（/goal <objective> 创建）" in commands.goal_text("t1", p)
        assert "本会话无目标" in commands.goal_command_text("t1", "/goal", p)  # 裸 /goal = 查询
        commands.goal_command_text("t1", "/goal  写测试并跑绿  ", p)
        assert commands.goal_text("t1", p) == "目标 [进行中] 0/200：写测试并跑绿"
        g.goal_note_turn(path=p, thread_id="t1")
        assert "1/200" in commands.goal_text("t1", p)
        g.goal_pause(path=p, thread_id="t1")
        assert "目标 [已暂停] 1/200" in commands.goal_text("t1", p)
        g.goal_complete(path=p, thread_id="t1", audit_evidence="pytest 53 全绿")
        t = commands.goal_text("t1", p)
        assert "目标 [已完成]" in t and "证据: pytest 53 全绿" in t


def test_goal_text_shows_latest_progress():
    """#404 AC1: report_progress 后 /goal status 行尾附最新进度（稳定单行格式带时间戳）；
    无进度 → 无尾注（既有渲染逐字节不变）。GUI 目标卡片接线待 #400 合入（本 PR 只动 /goal status）。
    记录经 goal_set 直写（不走 goal_command_text 创建分支——该分支 load_config 依赖 .env，
    与本测试无关；test_goal_text_unlimited_max_turns_zero 同款姿势）。"""
    from src import goals as g
    with _goal_tmp("progress-text") as d:
        p = d / "goals.json"
        g.goal_set(path=p, thread_id="t1", objective="实现 X", max_turns=8)
        before = commands.goal_text("t1", p)
        assert "进度" not in before  # 无进度不渲染尾注
        g.goal_note_progress(path=p, thread_id="t1", done="完成 A", doing="在做 B", blocked="卡点 C")
        t = commands.goal_text("t1", p)
        assert "｜进度: " in t
        assert "done: 完成 A" in t and "doing: 在做 B" in t and "blocked: 卡点 C" in t
        assert t.startswith(before)  # 进度是尾注，目标行首段不变


def test_goal_subcommand_keyword_case_insensitive():
    with _goal_tmp("case") as d:
        p = d / "goals.json"
        commands.goal_command_text("t1", "/goal A", p)
        assert "目标 [进行中]" in commands.goal_command_text("t1", "/goal STATUS", p)
        assert "目标 [进行中]" in commands.goal_command_text("t1", "/goal status", p)


def test_goal_set_persists_across_reloads():
    """跨重启持久：goals.json 落盘，两次独立调用（模拟重启）看到同一记录。"""
    with _goal_tmp("persist") as d:
        p = d / "goals.json"
        commands.goal_command_text("t1", "/goal A", p)
        out2 = commands.goal_command_text("t1", "/goal B", p)
        assert "目标已存在" in out2
        assert p.is_file()


def test_goal_text_unlimited_max_turns_zero():
    """#23: max_turns=0 不限档 → goal_text 分母渲染 ∞。"""
    from src import goals as g

    with _goal_tmp("unlim-text") as d:
        p = d / "goals.json"
        g.goal_set(path=p, thread_id="t1", objective="o", max_turns=0)
        assert "0/∞" in commands.goal_text("t1", p)


def test_goal_create_wires_token_budget_from_config(monkeypatch):
    """#24: create wires jarvis.json goals.token_budget into the goal record and create text."""
    import src.config as config_mod
    from src import goals as g

    with _goal_tmp("token-budget-create") as d:
        p = d / "goals.json"
        monkeypatch.setattr(
            config_mod,
            "load_config",
            lambda: type("C", (), {"goals_max_turns": 50, "goals_token_budget": 1000000})(),
        )
        out = commands.goal_command_text("t1", "/goal wire token budget", p)
        goal = g.goal_status(path=p, thread_id="t1")
        assert goal is not None and goal.token_budget == 1000000
        assert "1000000" in out


def test_goal_create_without_token_budget_keeps_none(monkeypatch):
    """#24: config without goals.token_budget -> record stays None, no budget wording."""
    import src.config as config_mod
    from src import goals as g

    with _goal_tmp("token-budget-none") as d:
        p = d / "goals.json"
        monkeypatch.setattr(
            config_mod,
            "load_config",
            lambda: type("C", (), {"goals_max_turns": 50, "goals_token_budget": None})(),
        )
        out = commands.goal_command_text("t1", "/goal plain goal", p)
        goal = g.goal_status(path=p, thread_id="t1")
        assert goal.token_budget is None
        assert "额度" not in out


def test_goal_text_renders_token_budget_segment():
    """#24: goal_text renders 'tokens N/M' when token_budget set (0 -> infinity), absent when None."""
    from src import goals as g

    with _goal_tmp("token-budget-text") as d:
        p = d / "goals.json"
        g.goal_set(path=p, thread_id="t1", objective="o", token_budget=5000000)
        assert "tokens 0/5000000" in commands.goal_text("t1", p)
        g.goal_set(path=p, thread_id="t2", objective="o", token_budget=0)
        assert "tokens 0/∞" in commands.goal_text("t2", p)
        g.goal_set(path=p, thread_id="t3", objective="o")
        assert "tokens " not in commands.goal_text("t3", p)


def test_goal_text_pending_approval_note():
    """#47: active + pending_approval → 状态行带「待审批」注记（不指路 /goal resume，与「已停」尾注互斥）。"""
    from src import goals as g

    with _goal_tmp("pend") as d:
        p = d / "goals.json"
        g.goal_set(path=p, thread_id="t1", objective="o")
        g.goal_note_pending_approval(path=p, thread_id="t1")
        line = commands.goal_text("t1", p)
        assert "待审批：该轮以审批未决收尾，该线程下条消息自动续跑" in line
        assert "已停" not in line
        assert "/goal resume" not in line


def test_goal_text_cancel_stop_reason():
    """#47: cancel 断链痕 CANCEL_STOP_REASON → 「已停」尾注带用户取消文案 + /goal resume 重启手柄。"""
    from src import goals as g

    with _goal_tmp("cancel-reason") as d:
        p = d / "goals.json"
        g.goal_set(path=p, thread_id="t1", objective="o")
        g.goal_note_stop_reason(path=p, thread_id="t1", reason=g.CANCEL_STOP_REASON)
        line = commands.goal_text("t1", p)
        assert g.CANCEL_STOP_REASON in line
        assert "（/goal resume 重启）" in line


def test_goal_text_paused_stop_reason():
    """#406: paused 态带 stop_reason（harness 自动暂停）→ 状态行「已停」尾注写明触发原因；
    手动 pause（无 stop_reason）→ 尾注不渲染（既有行为不变）。"""
    from src import goals as g

    with _goal_tmp("paused-reason") as d:
        p = d / "goals.json"
        g.goal_set(path=p, thread_id="t1", objective="o")
        g.goal_pause(path=p, thread_id="t1")  # 手动暂停无原因
        assert "已停" not in commands.goal_text("t1", p)
        g.goal_set(path=p, thread_id="t2", objective="o2")
        g.goal_pause(
            path=p, thread_id="t2", stop_reason=g.no_progress_stop_reason("repeat", 5)
        )
        line = commands.goal_text("t2", p)
        assert "目标 [已暂停]" in line
        assert g.no_progress_stop_reason("repeat", 5) in line
        assert "（/goal resume 重启）" in line


def test_goal_dispatch_hook(monkeypatch):
    import src.goals as g_mod

    with _goal_tmp("dispatch") as d:
        monkeypatch.setattr(g_mod, "user_home", lambda: d)
        class FakeDispatchAgent:  # /goal 钩子不读 agent，占位即可
            pass

        agent = FakeDispatchAgent()
        text, new_thread, replay_cid = commands.dispatch_command(agent, "t1", "/goal 修 bug")
        assert text.startswith("目标已创建") and new_thread is None and replay_cid is None
        text2, _, _ = commands.dispatch_command(agent, "t1", "/goal status")
        assert "目标 [进行中] 0/200：修 bug" in text2


# ---------------------------------------------------------------- goal edit (#29)


def test_goal_edit_success_replaces_objective():
    import json

    with _goal_tmp("edit") as d:
        p = d / "goals.json"
        commands.goal_command_text("t1", "/goal A", p)
        out = commands.goal_command_text("t1", "/goal edit B", p)
        assert "目标已变更" in out and "'B'" in out and "版本 2" in out
        rec = json.loads(p.read_text(encoding="utf-8"))
        assert rec["t1"]["objective"] == "B" and rec["t1"]["goal_id"] == 2


def test_goal_edit_bare_shows_usage_keeps_objective():
    import json

    with _goal_tmp("edit-bare") as d:
        p = d / "goals.json"
        commands.goal_command_text("t1", "/goal A", p)
        out = commands.goal_command_text("t1", "/goal edit", p)
        assert "用法:" in out
        rec = json.loads(p.read_text(encoding="utf-8"))
        assert rec["t1"]["objective"] == "A"


def test_goal_edit_no_goal_reports_none():
    with _goal_tmp("edit-none") as d:
        p = d / "goals.json"
        out = commands.goal_command_text("t9", "/goal edit B", p)
        assert "本会话无目标" in out and "无需变更" in out


def test_goal_edit_terminal_rejected():
    from src import goals as g

    with _goal_tmp("edit-terminal") as d:
        p = d / "goals.json"
        commands.goal_command_text("t1", "/goal A", p)
        g.goal_complete(path=p, thread_id="t1", audit_evidence="done")
        out = commands.goal_command_text("t1", "/goal edit B", p)
        assert "目标已终态" in out and "不可变更" in out


def test_goal_edit_paused_keeps_paused():
    import json

    from src import goals as g

    with _goal_tmp("edit-paused") as d:
        p = d / "goals.json"
        commands.goal_command_text("t1", "/goal A", p)
        g.goal_pause(path=p, thread_id="t1")
        out = commands.goal_command_text("t1", "/goal edit B", p)
        assert "目标已变更" in out and "已暂停" in out
        rec = json.loads(p.read_text(encoding="utf-8"))
        assert rec["t1"]["status"] == "paused"


def test_goal_kick_prompt_edit_active():
    with _goal_tmp("kick-edit") as d:
        p = d / "goals.json"
        commands.goal_command_text("t1", "/goal A", p)
        commands.goal_command_text("t1", "/goal edit B", p)  # dispatch 先写盘
        out = commands.goal_kick_prompt("t1", "/goal edit B", p)
        assert out is not None
        assert out.startswith("[目标变更] ") and "B" in out


def test_goal_kick_prompt_edit_paused():
    from src import goals as g

    with _goal_tmp("kick-edit-paused") as d:
        p = d / "goals.json"
        commands.goal_command_text("t1", "/goal A", p)
        g.goal_pause(path=p, thread_id="t1")
        commands.goal_command_text("t1", "/goal edit B", p)
        assert commands.goal_kick_prompt("t1", "/goal edit B", p) is not None


def test_goal_kick_prompt_edit_terminal_none():
    from src import goals as g

    with _goal_tmp("kick-edit-terminal") as d:
        p = d / "goals.json"
        commands.goal_command_text("t1", "/goal A", p)
        g.goal_complete(path=p, thread_id="t1", audit_evidence="done")
        commands.goal_command_text("t1", "/goal edit B", p)
        assert commands.goal_kick_prompt("t1", "/goal edit B", p) is None


def test_goal_kick_prompt_edit_no_goal_none():
    with _goal_tmp("kick-edit-none") as d:
        p = d / "goals.json"
        assert commands.goal_kick_prompt("t9", "/goal edit B", p) is None


def test_goal_kick_prompt_edit_bare_none():
    with _goal_tmp("kick-edit-bare") as d:
        p = d / "goals.json"
        commands.goal_command_text("t1", "/goal A", p)
        assert commands.goal_kick_prompt("t1", "/goal edit", p) is None


def test_goal_listed_in_help_and_slash_completion():
    assert "/goal <objective>|status|pause|resume|clear|edit|budget <额度|off>|timeout <时长|off>|confirm" in commands.CLI_HELP
    assert "/goal <objective>|status|pause|resume|clear|edit|budget <额度|off>|timeout <时长|off>|confirm" in commands.TUI_HELP
    from src.slash_completion import SLASH_COMMANDS
    names = [c.name for c in SLASH_COMMANDS]
    assert "/goal" in names


# ---------------------------------------------------------------- goal 预算可调 (#401)


def _fake_cfg(monkeypatch, token_budget=None):
    """#401: create 路径 load_config 替身（只暴露既有两键，不读新 cfg 属性）。"""
    import src.config as config_mod

    monkeypatch.setattr(
        config_mod,
        "load_config",
        lambda: type("C", (), {"goals_max_turns": 50, "goals_token_budget": token_budget})(),
    )


def _patch_time_exhausted(p, tid, seconds):
    """#401: 冻结 active 段并灌入已用秒数（确定性时间耗尽，无 sleep）。"""
    import json

    raw = json.loads(p.read_text(encoding="utf-8"))
    raw[tid]["active_seconds"] = seconds
    raw[tid].pop("active_since", None)
    p.write_text(json.dumps(raw), encoding="utf-8")


def test_goal_create_budget_flag_ac1(monkeypatch):
    """#401 AC①: /goal --budget 500k <obj> → token_budget=500000，objective 正确剥离 flag。"""
    from src import goals as g

    with _goal_tmp("401-create-flag") as d:
        p = d / "goals.json"
        _fake_cfg(monkeypatch)
        out = commands.goal_command_text("t1", "/goal --budget 500k 完成 X", p)
        goal = g.goal_status(path=p, thread_id="t1")
        assert goal.token_budget == 500000
        assert goal.objective == "完成 X"
        assert "目标已创建" in out and "500000" in out


def test_goal_create_timeout_flag(monkeypatch):
    """#401: /goal --timeout 2h <obj> → time_budget=7200，创建文案带时间额度。"""
    from src import goals as g

    with _goal_tmp("401-create-timeout") as d:
        p = d / "goals.json"
        _fake_cfg(monkeypatch)
        out = commands.goal_command_text("t1", "/goal --timeout 2h 完成 Y", p)
        goal = g.goal_status(path=p, thread_id="t1")
        assert goal.time_budget == 7200
        assert goal.objective == "完成 Y"
        assert "时间 2h" in out


def test_goal_create_both_flags(monkeypatch):
    """#401: --budget 与 --timeout 可组合（顺序不限）。"""
    from src import goals as g

    with _goal_tmp("401-create-both") as d:
        p = d / "goals.json"
        _fake_cfg(monkeypatch)
        commands.goal_command_text("t1", "/goal --budget 1.5m --timeout 30m obj", p)
        goal = g.goal_status(path=p, thread_id="t1")
        assert goal.token_budget == 1500000
        assert goal.time_budget == 1800
        g.goal_clear(path=p, thread_id="t1")
        commands.goal_command_text("t1", "/goal --timeout 1d --budget off obj2", p)
        goal2 = g.goal_status(path=p, thread_id="t1")
        assert goal2.time_budget == 86400
        assert goal2.token_budget == 0  # off=不限


def test_goal_create_flag_overrides_config(monkeypatch):
    """#401: --budget flag 优先于 jarvis.json goals.token_budget（off=0 亦覆盖）。"""
    from src import goals as g

    with _goal_tmp("401-flag-over-cfg") as d:
        p = d / "goals.json"
        _fake_cfg(monkeypatch, token_budget=1000000)
        commands.goal_command_text("t1", "/goal --budget off obj", p)
        assert g.goal_status(path=p, thread_id="t1").token_budget == 0


def test_goal_create_invalid_flag_no_write(monkeypatch):
    """#401 AC①: 非法 flag 值 / 缺值 / 缺 objective → 用法提示且目标不变（不写盘）。"""
    with _goal_tmp("401-invalid-flag") as d:
        p = d / "goals.json"
        _fake_cfg(monkeypatch)
        assert commands.goal_command_text("t1", "/goal --budget junk obj", p) == commands._GOAL_USAGE
        assert not p.exists()
        assert commands.goal_command_text("t1", "/goal --timeout obj", p) == commands._GOAL_USAGE  # 值非法
        assert not p.exists()
        assert commands.goal_command_text("t1", "/goal --budget", p) == commands._GOAL_USAGE  # 缺值
        assert not p.exists()
        assert commands.goal_command_text("t1", "/goal --budget 500k", p) == commands._GOAL_USAGE  # 缺 objective
        assert not p.exists()


def test_goal_budget_adjust_off_ac1(monkeypatch):
    """#401 AC①: budget off 后不限（token_budget=0）。"""
    from src import goals as g

    with _goal_tmp("401-adjust-off") as d:
        p = d / "goals.json"
        _fake_cfg(monkeypatch)
        commands.goal_command_text("t1", "/goal --budget 500k obj", p)
        out = commands.goal_command_text("t1", "/goal budget off", p)
        assert "预算已调整" in out and "不限" in out
        assert g.goal_status(path=p, thread_id="t1").token_budget == 0


def test_goal_budget_adjust_invalid_keeps_goal(monkeypatch):
    """#401 AC①: 非法调整值 → 用法提示，目标不变（goal_id/预算/状态逐字不动）。"""
    from src import goals as g

    with _goal_tmp("401-adjust-invalid") as d:
        p = d / "goals.json"
        _fake_cfg(monkeypatch)
        commands.goal_command_text("t1", "/goal --budget 500k obj", p)
        before = g.goal_status(path=p, thread_id="t1")
        out = commands.goal_command_text("t1", "/goal budget junk", p)
        assert "非法" in out and "用法" in out
        after = g.goal_status(path=p, thread_id="t1")
        assert after.goal_id == before.goal_id
        assert after.token_budget == before.token_budget == 500000
        assert after.status == before.status


def test_goal_budget_bare_and_arity_usage():
    """#401: 裸 /goal budget、/goal timeout（缺值）与多参歧义 → 用法提示。"""
    with _goal_tmp("401-arity") as d:
        p = d / "goals.json"
        assert commands.goal_command_text("t1", "/goal budget", p) == commands._GOAL_USAGE
        assert commands.goal_command_text("t1", "/goal timeout", p) == commands._GOAL_USAGE
        assert commands.goal_command_text("t1", "/goal budget 500k extra", p) == commands._GOAL_USAGE


def test_goal_budget_adjust_no_goal():
    """#401: 无目标调整 → 指路新建（不崩）。"""
    with _goal_tmp("401-no-goal") as d:
        p = d / "goals.json"
        assert "本会话无目标" in commands.goal_command_text("t1", "/goal budget 500k", p)
        assert "本会话无目标" in commands.goal_command_text("t1", "/goal timeout 2h", p)


def test_goal_budget_adjust_complete_text():
    """#401: complete 终态预算不可调（存储层文案透传）。"""
    from src import goals as g

    with _goal_tmp("401-complete") as d:
        p = d / "goals.json"
        g.goal_set(path=p, thread_id="t1", objective="o")
        g.goal_complete(path=p, thread_id="t1", audit_evidence="ev")
        assert "预算不可调" in commands.goal_command_text("t1", "/goal budget off", p)


def test_goal_budget_revive_command_ac2(monkeypatch):
    """#401 AC②: budget_limited 后调高预算复活 active + 已用保留 + kick 续跑一轮。"""
    from src import goals as g

    with _goal_tmp("401-revive") as d:
        p = d / "goals.json"
        _fake_cfg(monkeypatch)
        commands.goal_command_text("t1", "/goal --budget 100 obj", p)
        g.goal_note_tokens(path=p, thread_id="t1", delta=100)
        g.goal_note_turn(path=p, thread_id="t1")
        g.goal_mark_budget_exhausted(path=p, thread_id="t1")
        out = commands.goal_command_text("t1", "/goal budget 500k", p)
        assert "目标已复活" in out
        goal = g.goal_status(path=p, thread_id="t1")
        assert goal.status == g.GOAL_ACTIVE
        assert goal.tokens_used == 100  # 已用保留
        assert goal.turns_used == 1
        assert goal.budget_exhausted_kind is None
        kick = commands.goal_kick_prompt("t1", "/goal budget 500k", p)
        assert kick is not None and kick.startswith("[目标续跑")  # 能续跑一轮


def test_goal_budget_adjust_still_terminal_no_kick(monkeypatch):
    """#401: 调低到仍 ≤ 已用 → 保持终态说明，kick=None。"""
    from src import goals as g

    with _goal_tmp("401-still-terminal") as d:
        p = d / "goals.json"
        _fake_cfg(monkeypatch)
        commands.goal_command_text("t1", "/goal --budget 100 obj", p)
        g.goal_note_tokens(path=p, thread_id="t1", delta=100)
        g.goal_mark_budget_exhausted(path=p, thread_id="t1")
        out = commands.goal_command_text("t1", "/goal budget 50", p)
        assert "仍处终态" in out
        assert g.goal_status(path=p, thread_id="t1").status == g.GOAL_BUDGET_LIMITED
        assert commands.goal_kick_prompt("t1", "/goal budget 50", p) is None


def test_goal_timeout_adjust_revive_and_kick(monkeypatch):
    """#401: 时间耗尽终态 + timeout off → 复活 + kick 续跑。"""
    from src import goals as g

    with _goal_tmp("401-timeout-revive") as d:
        p = d / "goals.json"
        _fake_cfg(monkeypatch)
        commands.goal_command_text("t1", "/goal --timeout 1h obj", p)
        _patch_time_exhausted(p, "t1", 3600)
        g.goal_mark_budget_exhausted(path=p, thread_id="t1")
        assert g.goal_status(path=p, thread_id="t1").budget_exhausted_kind == "time"
        out = commands.goal_command_text("t1", "/goal timeout off", p)
        assert "目标已复活" in out
        goal = g.goal_status(path=p, thread_id="t1")
        assert goal.status == g.GOAL_ACTIVE and goal.time_budget == 0
        kick = commands.goal_kick_prompt("t1", "/goal timeout off", p)
        assert kick is not None and kick.startswith("[目标续跑")


def test_goal_timeout_adjust_still_exhausted(monkeypatch):
    """#401: 时间预算调低到仍 ≤ 已用 → 保持终态，kick=None。"""
    from src import goals as g

    with _goal_tmp("401-timeout-still") as d:
        p = d / "goals.json"
        _fake_cfg(monkeypatch)
        commands.goal_command_text("t1", "/goal --timeout 2h obj", p)
        _patch_time_exhausted(p, "t1", 3600)
        g.goal_mark_budget_exhausted(path=p, thread_id="t1")
        out = commands.goal_command_text("t1", "/goal timeout 30m", p)
        assert "仍处终态" in out
        assert commands.goal_kick_prompt("t1", "/goal timeout 30m", p) is None


def test_goal_kick_budget_state_based_direct():
    """#401: 直调面（无 dispatch_text，GUI 等）按状态重算：active 有预算→续跑；终态/无目标→None。"""
    from src import goals as g

    with _goal_tmp("401-kick-direct") as d:
        p = d / "goals.json"
        assert commands.goal_kick_prompt("t1", "/goal budget 500k", p) is None  # 无目标
        g.goal_set(path=p, thread_id="t1", objective="o", token_budget=500000)
        kick = commands.goal_kick_prompt("t1", "/goal budget 500k", p)
        assert kick is not None and kick.startswith("[目标续跑")
        g.goal_complete(path=p, thread_id="t1", audit_evidence="ev")
        assert commands.goal_kick_prompt("t1", "/goal budget 500k", p) is None  # complete 终态


def test_goal_kick_budget_dispatch_gate():
    """#401: dispatch_text 在 → 仅成功前缀（目标已复活/预算已调整）才 kick；非法值不重开一轮。"""
    from src import goals as g

    with _goal_tmp("401-kick-gate") as d:
        p = d / "goals.json"
        g.goal_set(path=p, thread_id="t1", objective="o", token_budget=500000)
        kick = commands.goal_kick_prompt("t1", "/goal budget 600k", p, dispatch_text="预算已调整：token 额度 600000（/goal status 查看）")
        assert kick is not None
        assert commands.goal_kick_prompt("t1", "/goal budget junk", p, dispatch_text="非法 budget 值 'junk'；用法: ...") is None


def test_goal_text_time_segment_and_kinds_ac3():
    """#401 AC③: 状态行时间额度段 + token/时间耗尽标签区分；无时间预算不显时间段。"""
    from src import goals as g

    with _goal_tmp("401-text") as d:
        p = d / "goals.json"
        g.goal_set(path=p, thread_id="t1", objective="o", time_budget=7200)
        assert "时间 0s/2h" in commands.goal_text("t1", p)
        g.goal_set(path=p, thread_id="t2", objective="o", token_budget=100)
        g.goal_note_tokens(path=p, thread_id="t2", delta=100)
        g.goal_mark_budget_exhausted(path=p, thread_id="t2")
        assert "[token 预算耗尽]" in commands.goal_text("t2", p)
        g.goal_set(path=p, thread_id="t3", objective="o", time_budget=60)
        _patch_time_exhausted(p, "t3", 60)
        g.goal_mark_budget_exhausted(path=p, thread_id="t3")
        assert "[时间预算耗尽]" in commands.goal_text("t3", p)
        g.goal_set(path=p, thread_id="t4", objective="o")
        assert "时间 " not in commands.goal_text("t4", p)


def test_goal_timeout_off_creates_unlimited(monkeypatch):
    """#401: --timeout off 创建 → time_budget=0 不限。"""
    from src import goals as g

    with _goal_tmp("401-timeout-off") as d:
        p = d / "goals.json"
        _fake_cfg(monkeypatch)
        out = commands.goal_command_text("t1", "/goal --timeout off obj", p)
        assert g.goal_status(path=p, thread_id="t1").time_budget == 0
        assert "时间 不限" in out


# --- /goal confirm 人工确认 + 审计状态行（#402）------------------------------

def test_goal_confirm_no_goal():
    with _goal_tmp("confirm-none") as d:
        p = d / "goals.json"
        assert "本会话无目标，无需确认" in commands.goal_command_text("t1", "/goal confirm", p)


def test_goal_confirm_completes_and_records_manual():
    """人工确认 → complete + audit_conclusion=人工确认（不经 verify 的人类 override）。"""
    from src import goals as g

    with _goal_tmp("confirm-ok") as d:
        p = d / "goals.json"
        commands.goal_command_text("t1", "/goal 修完三处 bug", p)
        g.goal_request_audit(path=p, thread_id="t1", audit_evidence="自报全修完")
        g.goal_record_audit_result(path=p, thread_id="t1", conclusion="ERROR", details="verify 链炸了")
        out = commands.goal_command_text("t1", "/goal confirm", p)
        assert "目标已人工确认完成（#1）" in out
        assert "人工确认" in out and "自动续跑链关闭" in out
        rec = g.goal_status(path=p, thread_id="t1")
        assert rec.status == g.GOAL_COMPLETE
        assert rec.audit_conclusion == "人工确认"  # 记录为人工确认（覆盖 ERROR）
        assert rec.audit_evidence.startswith("人工确认（/goal confirm）")


def test_goal_confirm_with_note():
    """可选备注 → audit_details 落盘。"""
    from src import goals as g

    with _goal_tmp("confirm-note") as d:
        p = d / "goals.json"
        commands.goal_command_text("t1", "/goal A", p)
        out = commands.goal_command_text("t1", "/goal confirm 冒烟通过，人工担保", p)
        assert "目标已人工确认完成" in out
        rec = g.goal_status(path=p, thread_id="t1")
        assert rec.audit_details == "冒烟通过，人工担保"
        assert "冒烟通过，人工担保" in rec.audit_evidence


def test_goal_confirm_terminal_rejected():
    from src import goals as g

    with _goal_tmp("confirm-terminal") as d:
        p = d / "goals.json"
        commands.goal_command_text("t1", "/goal A", p)
        g.goal_complete(path=p, thread_id="t1", audit_evidence="e")
        out = commands.goal_command_text("t1", "/goal confirm", p)
        assert "目标已终态（已完成）" in out


def test_goal_confirm_is_not_objective():
    """confirm 关键字不被视作 objective（与 edit 同款裸第二 token 语义）。"""
    with _goal_tmp("confirm-kw") as d:
        p = d / "goals.json"
        commands.goal_command_text("t1", "/goal A", p)
        commands.goal_command_text("t1", "/goal confirm", p)
        rec_obj = commands.goal_text("t1", p)
        assert "A" in rec_obj or "已完成" in rec_obj  # 原目标被确认完成，而非新建 "confirm" 目标


def test_goal_kick_prompt_confirm_none():
    """#402: 手动确认完成 = 终态，无续跑 kick（确认面/直调两面）。"""
    with _goal_tmp("kick-confirm") as d:
        p = d / "goals.json"
        commands.goal_command_text("t1", "/goal A", p)
        from src.commands import GoalChangeConfirm

        assert commands.goal_kick_prompt("t1", "/goal confirm", p) is None
        assert commands.goal_kick_prompt("t1", "/goal confirm", p, goal_confirm=GoalChangeConfirm()) is None


def test_goal_text_audit_segments():
    """/goal status 审计尾注：待审计 / FAIL / ERROR / complete+结论。"""
    from src import goals as g

    with _goal_tmp("status-audit") as d:
        p = d / "goals.json"
        commands.goal_command_text("t1", "/goal A", p)
        assert "待审计" not in commands.goal_text("t1", p)
        g.goal_request_audit(path=p, thread_id="t1", audit_evidence="e")
        assert "待审计" in commands.goal_text("t1", p)
        g.goal_record_audit_result(path=p, thread_id="t1", conclusion="FAIL", details="未达 x")
        line = commands.goal_text("t1", p)
        assert "审计未通过" in line and "待审计" not in line
        g.goal_record_audit_result(path=p, thread_id="t1", conclusion="ERROR", details="炸了")
        line = commands.goal_text("t1", p)
        assert "审计异常" in line and "/goal confirm" in line
        g.goal_complete(path=p, thread_id="t1", audit_evidence="e", audit_conclusion="PASS")
        assert "审计结论：PASS" in commands.goal_text("t1", p)


# --- /proxy 替我审批（ADR-0014）-------------------------------------------

def test_dispatch_proxy_full_cycle():
    from src.permissions import build_permission_interrupts, proxy_active

    _io, state = build_permission_interrupts({})
    agent = FakeDispatchAgent()

    # 裸查询（原关）
    text, nt, rc = commands.dispatch_command(agent, "tp", "/proxy", permission_state=state)
    assert text == "替我审批状态：本会话已关闭"
    assert nt is None and rc is None
    assert not proxy_active(state, "tp")

    # on 首开
    text, _, _ = commands.dispatch_command(agent, "tp", "/proxy on", permission_state=state)
    assert text == "替我审批已开启：只读/安全命令 ⚡ 静默放行、危险命令 ⛔ 自动拦截、中性命令 [代批] 弹窗审批；文件工具审查=关（仍按原权限规则审批）（仅当前会话，重启即关）"
    assert proxy_active(state, "tp")

    # on 重复（幂等）
    text, _, _ = commands.dispatch_command(agent, "tp", "/proxy on", permission_state=state)
    assert text == "替我审批已开启（只读/安全 ⚡ 静默放行、危险 ⛔ 自动拦截、中性 [代批] 审批；/proxy off 关闭）"
    assert proxy_active(state, "tp")

    # off 原开
    text, _, _ = commands.dispatch_command(agent, "tp", "/proxy off", permission_state=state)
    assert text == "替我审批已关闭：恢复本会话原 permissions 规则"
    assert not proxy_active(state, "tp")

    # off 重复（幂等）
    text, _, _ = commands.dispatch_command(agent, "tp", "/proxy off", permission_state=state)
    assert text == "替我审批已关闭（本会话）"
    assert not proxy_active(state, "tp")


def test_dispatch_proxy_on_auto_offs_yolo_text():
    """Issue #9 互斥：/proxy on 自动关已开的 YOLO，回复注明「随之关闭」。"""
    from src.permissions import build_permission_interrupts, proxy_active, yolo_active

    _io, state = build_permission_interrupts({})
    text, _, _ = commands.dispatch_command(FakeDispatchAgent(), "tm", "/yolo on", permission_state=state)
    assert yolo_active(state, "tm")
    text, nt, rc = commands.dispatch_command(FakeDispatchAgent(), "tm", "/proxy on", permission_state=state)
    assert "替我审批已开启" in text
    assert "YOLO 已随之关闭" in text  # 互斥标注
    assert nt is None and rc is None
    assert proxy_active(state, "tm")
    assert not yolo_active(state, "tm")


def test_dispatch_proxy_bad_arg():
    from src.permissions import build_permission_interrupts

    _io, state = build_permission_interrupts({})
    text, nt, rc = commands.dispatch_command(FakeDispatchAgent(), "tp", "/proxy x", permission_state=state)
    assert text == "用法: /proxy on | /proxy off"
    assert nt is None and rc is None


def test_dispatch_proxy_without_permission_state_does_not_crash():
    text, nt, rc = commands.dispatch_command(FakeDispatchAgent(), "tp", "/proxy on")
    assert "不可用" in text
    assert nt is None and rc is None


def test_proxy_on_shows_file_review_line_on_and_off():
    """#244: /proxy 文案文件工具审查态——无裁决层配置=关（原权限规则）；
    有配置（file_tools 缺省开）=开并逐工具列受信区。"""
    from src.config import resolve_proxy_review
    from src.permissions import build_permission_interrupts

    # 关：build_permission_interrupts({}) 的 PROXY_REVIEW_KEY={} → 审查=关文案
    _io, state_off = build_permission_interrupts({})
    text_off, _, _ = commands.dispatch_command(FakeDispatchAgent(), "tf", "/proxy on", permission_state=state_off)
    assert "文件工具审查=关（仍按原权限规则审批）" in text_off

    # 开：resolve_proxy_review（#244 缺省 file_tools=True）+ 受信区按工具覆盖
    cfg = resolve_proxy_review(
        {"file_trusted_roots": {"write_file": ["project_root"], "delete": ["%TEMP%"]}}
    )
    assert cfg["file_tools"] is True
    _io2, state_on = build_permission_interrupts({}, proxy_review=cfg)
    text, _, _ = commands.dispatch_command(FakeDispatchAgent(), "tg", "/proxy on", permission_state=state_on)
    assert "文件工具审查=开" in text
    assert "受信区 write_file: project_root" in text
    assert "delete: %TEMP%" in text
    text2, _, _ = commands.dispatch_command(FakeDispatchAgent(), "tg", "/proxy", permission_state=state_on)
    assert text2.startswith("替我审批状态：本会话已开启｜文件工具审查=开")


def test_help_includes_proxy():
    assert "/proxy" in commands.CLI_HELP
    assert "/proxy" in commands.TUI_HELP


def test_approve_for_me_removed():
    # 2026-11-26: /approve-for-me removed per user request; /proxy is the only command.
    from src.permissions import PROXY_THREADS_KEY, build_permission_interrupts

    _io, state = build_permission_interrupts({})
    probe, nt, rc = commands.dispatch_command(FakeDispatchAgent(), "tp", "/zz-no-such", permission_state=state)
    assert nt is None and rc is None
    text, nt, rc = commands.dispatch_command(FakeDispatchAgent(), "tp", "/approve-for-me", permission_state=state)
    assert text == probe.replace("/zz-no-such", "/approve-for-me")
    assert nt is None and rc is None
    assert "/proxy" in commands.CLI_HELP and "/proxy" in commands.TUI_HELP
    assert "/approve-for-me" not in commands.CLI_HELP
    assert "/approve-for-me" not in commands.TUI_HELP
    _, _, _ = commands.dispatch_command(FakeDispatchAgent(), "tp", "/proxy on", permission_state=state)
    assert "tp" in state.get(PROXY_THREADS_KEY, set())
def test_compact_prompt_includes_unfinished_tasks_section():
    """ADR-0014 ⑤：压缩 prompt 必须含「未完成任务」节，压缩后立即续跑。"""
    model = FakeCompactModel()
    agent = FakeCompactAgent(_compact_msgs(), model=model)
    commands.compact(agent, "t")
    role = model.prompts[0][0]
    assert "未完成任务" in role
    assert "摘要之后代理将立即继续执行未完成任务" in role


def test_help_includes_usage():
    assert "/usage" in commands.CLI_HELP
    assert "/usage" in commands.TUI_HELP


def test_delete_session_resets_usage(monkeypatch):
    """#109: /delete-session 一并清理该线程的 usage 聚合（无 tmp_path）。"""
    from pathlib import Path

    import src.inbox_snapshots as inbox_snapshots
    import src.time_travel as tt
    import src.usage as usage

    deleted: list[str] = []

    class FakeConn:
        def execute(self, sql):
            return self

        def fetchall(self):
            return [("session-old",), ("default",)]

    class FakeCp:
        conn = FakeConn()

        @contextmanager
        def cursor(self, transaction=True):
            yield self.conn

        def delete_thread(self, thread_id):
            deleted.append(thread_id)

    class FakeAgent:
        checkpointer = FakeCp()

    monkeypatch.setattr(commands, "project_root", lambda: Path("unused"))
    monkeypatch.setattr(inbox_snapshots, "delete_writes_for_thread", lambda root, tid: 0)
    monkeypatch.setattr(tt, "delete_snapshots_for_thread", lambda root, tid: 0)

    usage.clear()
    usage.record("session-old", "m", {"input_tokens": 5, "output_tokens": 2})
    assert usage.snapshot("session-old")

    text, new_thread = commands.delete_session(FakeAgent(), "session-old", "default")
    assert deleted == ["session-old"]
    assert "已删除会话 session-old" in text
    assert new_thread is None
    assert usage.snapshot("session-old") == {}


def test_dispatch_usage_no_data_fallback():
    """#109: /usage 无数据 → 固定回落文案（验收 ⑥），零错误。"""
    import src.usage as usage

    usage.clear()
    text, nt, rc = commands.dispatch_command(FakeDispatchAgent(), "tu", "/usage")
    assert text == usage.NO_DATA_TEXT
    assert nt is None and rc is None

#
# ---- #169: compact token 预算防护（compact prompt 自身超限时不再裸 400）----


def _huge_compact_msgs(n: int = 200, size: int = 200):
    """构造超大历史：user/JARVIS/tool 循环，工具结果占大头（#169 接缝）。"""
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    msgs = []
    for i in range(n):
        msgs.append(HumanMessage(content=f"用户问题 {i} " + "a" * size))
        msgs.append(AIMessage(content=f"JARVIS 回答 {i} " + "b" * size))
        if i % 4 == 0:
            msgs.append(
                ToolMessage(
                    content=f"工具结果 {i} " + "c" * size,
                    name="execute",
                    tool_call_id=f"tc-{i}",
                )
            )
    return msgs


def test_compact_token_budget_from_context_limit(monkeypatch):
    """#169: 预算 = context_limit × 0.9；0/未知/读配异常 → 回落 131072。"""
    import src.config as cfgmod

    class _Cfg:
        def __init__(self, limit):
            self.context_limit = limit

    monkeypatch.setattr(cfgmod, "load_config", lambda: _Cfg(200000))
    assert commands._compact_token_budget() == 180000  # 200000 × 0.9
    monkeypatch.setattr(cfgmod, "load_config", lambda: _Cfg(0))
    assert commands._compact_token_budget() == 117964  # 0 = 未知 → 131072 × 0.9

    def _boom():
        raise KeyError("MODEL_ID")

    monkeypatch.setattr(cfgmod, "load_config", _boom)
    assert commands._compact_token_budget() == 117964  # 异常回落，永不阻断 compact


def test_compact_helpers_select_and_lines():
    """#169: 二次裁剪助手——工具结果优先丢；trunc>0 截断带标记；trunc=0 留角色骨架。"""
    from langchain_core.messages import HumanMessage, ToolMessage

    msgs = _huge_compact_msgs()  # 450 条：400 user/JARVIS + 50 工具结果
    full = commands._select_compact_messages(msgs, 200, drop_tools=False)
    assert len(full) == 200
    no_tool = commands._select_compact_messages(msgs, 200, drop_tools=True)
    assert len(no_tool) == 200
    assert not any(isinstance(m, ToolMessage) for m in no_tool)
    # 文本截断：>600 打标记（标记含原文长度），0 = 骨架（仅角色标签）
    one = [HumanMessage(content="x" * 700)]
    lines = commands._compact_build_lines(one, str, 600)
    assert lines == ["[用户] " + "x" * 600 + "…（截断，原文 700 字符）"]
    skeleton = commands._compact_build_lines(one, str, 0)
    assert skeleton == ["[用户] …"]


def test_compact_prompt_over_budget_trims_secondarily(monkeypatch):
    """#169: 超大历史 → compact prompt 超预算 → 二次裁剪（丢工具结果/减条数/降截断）后成功。

    fake model 对超预算 prompt 抛 400：裁剪成功后 prompt ≤ 预算，400 永不发生。
    """
    from langchain_core.messages.utils import count_tokens_approximately

    class _BudgetBusterModel(FakeCompactModel):
        def invoke(self, msgs):
            est = count_tokens_approximately(msgs, chars_per_token=2.0)
            if est > self.budget:
                raise RuntimeError(
                    "Error code: 400 - This model maximum context length is 131072 tokens. "
                    "However, your prompt contains at least 131073 input tokens."
                )
            self.prompts.append([m.content for m in msgs])
            from langchain_core.messages import AIMessage

            return AIMessage(content=self.content)

    model = _BudgetBusterModel(content="这是摘要内容")
    model.budget = 4000  # 与 compact 同一估算口径
    agent = FakeCompactAgent(_huge_compact_msgs(), model=model)
    monkeypatch.setattr(commands, "_compact_token_budget", lambda permission_state=None: 4000)
    text = commands.compact(agent, "t")
    assert text.startswith("已压缩上下文")
    role, human = model.prompts[-1]
    assert count_tokens_approximately([role, human], chars_per_token=2.0) <= 4000
    assert "已丢弃工具结果" in human  # 二次裁剪①：工具结果优先丢
    assert "[工具:" not in human


def test_compact_prompt_unfittable_explicit_failure(monkeypatch):
    """#169: 裁剪到骨架仍超预算 → 跳过模型调用，返回明确失败文案（含 /delete-session），不裸抛 400。"""
    model = FakeCompactModel()
    agent = FakeCompactAgent(_huge_compact_msgs(), model=model)
    monkeypatch.setattr(commands, "_compact_token_budget", lambda permission_state=None: 1)
    text = commands.compact(agent, "t")
    assert model.prompts == []  # 预算耗尽前不调模型
    assert text.startswith("上下文压缩失败（历史未改动）")
    assert "预算" in text
    assert "/delete-session" in text
    assert "maximum context length" not in text  # 不再裸吐 400 异常原文
    assert agent.state_updates == []  # 历史未改动


# 
# ---- #171 G2: compact 前缀契约护栏（写回路径 vs 未写回路径，纯内存零 IO）----


def test_compact_contract_writeback_paths():
    """#171 G2: 唯一成功判据 startswith("已压缩上下文")——写回的两种路径
    （正常摘要 / 空摘要本地简摘兜底）都必须满足前缀 + 恰好一次 update_state，
    且整表重写首条为带 REMOVE_ALL_MESSAGES 的 RemoveMessage。"""
    from langgraph.graph.message import REMOVE_ALL_MESSAGES

    agent = FakeCompactAgent(_compact_msgs(), model=FakeCompactModel(content="这是摘要内容"))
    text = commands.compact(agent, "t171a")
    assert text.startswith("已压缩上下文")
    assert len(agent.state_updates) == 1
    _cfg, values, as_node = agent.state_updates[0]
    assert values["messages"][0].id == REMOVE_ALL_MESSAGES
    assert as_node is None  # head 终态，不复活（#169 同约定）


def test_compact_contract_empty_summary_local_brief():
    """#171 G2: 模型摘要为空 → 本地简摘兜底，仍是写回路径（前缀 + 一次 update）。"""
    agent = FakeCompactAgent(_compact_msgs(), model=FakeCompactModel(content=""))
    text = commands.compact(agent, "t171b")
    assert text.startswith("已压缩上下文")
    assert "本地简摘" in text
    assert len(agent.state_updates) == 1


def test_compact_contract_non_writeback_paths(monkeypatch):
    """#171 G2: 四条未写回路径都不带「已压缩上下文」前缀且 update_state 零次：
    ① 模型不可用；② 消息太少；③ 模型调用异常；④ 预算未达成（跳过模型）。"""
    # ① 模型不可用
    agent = FakeCompactAgent(_compact_msgs(), model=None)
    text = commands.compact(agent, "t171c")
    assert not text.startswith("已压缩上下文")
    assert "模型不可用" in text
    assert agent.state_updates == []
    # ② 消息太少
    agent = FakeCompactAgent(_compact_msgs()[:3], model=FakeCompactModel())
    text = commands.compact(agent, "t171d")
    assert text.startswith("消息太少")
    assert agent.state_updates == []
    # ③ 模型调用异常
    agent = FakeCompactAgent(_compact_msgs(), model=FakeCompactModel(fail=True))
    text = commands.compact(agent, "t171e")
    assert text.startswith("上下文压缩失败（历史未改动）")
    assert "RuntimeError" in text
    assert agent.state_updates == []
    # ④ 预算未达成：不调模型，返回含 /delete-session 的失败文案
    model = FakeCompactModel()
    agent = FakeCompactAgent(_huge_compact_msgs(), model=model)
    monkeypatch.setattr(commands, "_compact_token_budget", lambda permission_state=None: 1)
    text = commands.compact(agent, "t171f")
    assert model.prompts == []  # 预算耗尽前不调模型
    assert text.startswith("上下文压缩失败（历史未改动）")
    assert "/delete-session" in text
    assert agent.state_updates == []
