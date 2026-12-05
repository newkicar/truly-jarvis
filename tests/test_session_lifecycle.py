"""#108 会话生命周期一等公民（/new /resume /archive + continue_most_recent）单测。

纪律：纯内存 fake agent / checkpointer（无磁盘、禁 tmp_path/mkdtemp）；
归档落盘内核 archive_thread 由 tests/test_checkpoint_router.py 覆盖。
"""
from __future__ import annotations

import re
import types
from pathlib import Path

from src import commands
from src.slash_completion import SLASH_COMMANDS


class _Msg:
    """first_human_text 假消息（仅 type/content 属性）。"""

    def __init__(self, type_: str, content: str) -> None:
        self.type = type_
        self.content = content


class _FakeAgent:
    def __init__(self, cp, messages_by_tid: dict | None = None) -> None:
        self.checkpointer = cp
        self._messages_by_tid = messages_by_tid or {}

    def get_state(self, config: dict):
        tid = config["configurable"]["thread_id"]
        return types.SimpleNamespace(
            values={"messages": self._messages_by_tid.get(tid, [])}
        )


class _FakeCP:
    """/resume//archive 用假 checkpointer（list_thread_ids + fork_meta + archive_thread）。"""

    def __init__(
        self,
        tids,
        *,
        ephemeral=(),
        respect_exclude: bool = True,
        archive_thread_ok: bool = True,
    ) -> None:
        self._tids = list(tids)
        self._ephemeral = set(ephemeral)
        self._respect_exclude = respect_exclude
        self._archive_ok = archive_thread_ok
        self.archived_calls: list = []

    def list_thread_ids(self, exclude_prefix: str | None = None) -> list:
        if self._respect_exclude and exclude_prefix:
            return [t for t in self._tids if not t.startswith(exclude_prefix)]
        # respect_exclude=False 模拟违约 cp：sched-* 原样返回，可触达 sched 守卫
        return list(self._tids)

    def fork_meta(self, tid: str) -> dict:
        return {"ephemeral": tid in self._ephemeral}

    def archive_thread(self, thread_id: str, dest_dir=None) -> bool:
        self.archived_calls.append(str(thread_id))
        return self._archive_ok


class _BareCP:
    """裸 checkpointer：只有 list_thread_ids（无 fork_meta / archive_thread）。"""

    def __init__(self, tids) -> None:
        self._tids = list(tids)

    def list_thread_ids(self, exclude_prefix: str | None = None) -> list:
        if exclude_prefix:
            return [t for t in self._tids if not t.startswith(exclude_prefix)]
        return list(self._tids)


def test_new_session_generates_unique_id() -> None:
    text1, nt1 = commands.new_session("ignored-arg")
    text2, nt2 = commands.new_session("ignored-arg")
    assert re.fullmatch(r"session-[0-9a-f]{8}", nt1)
    assert text1 == f"已新建会话 {nt1}（项目配置保留）"
    assert nt1 != nt2
    assert text2 == f"已新建会话 {nt2}（项目配置保留）"


def test_resume_no_arg_listing_order_and_truncation() -> None:
    long_text = "很长的用户消息超过十八个字截断测试一二三"  # 20 字 → 截 18
    cp = _FakeCP(["main-b", "main-a", "eph-1"], ephemeral={"eph-1"})
    agent = _FakeAgent(cp, {
        "main-a": [_Msg("human", long_text)],
        "eph-1": [_Msg("human", "侧线程")],
    })
    text, nt = commands.resume_session(agent, "default", None)
    expected = (
        "历史会话:\n"
        "  1. main-b\n"
        f"  2. {long_text[:18]}\n"
        "  3. 侧线程\n"
        "恢复: /resume <序号或 thread_id>"
    )
    assert text == expected
    assert nt is None


def test_resume_digit_target_resolves_ordered() -> None:
    cp = _FakeCP(["main-b", "main-a", "eph-1"], ephemeral={"eph-1"})
    agent = _FakeAgent(cp, {})
    assert commands.resume_session(agent, "default", "1") == ("已恢复会话 main-b", "main-b")
    assert commands.resume_session(agent, "default", "3") == ("已恢复会话 eph-1", "eph-1")


def test_resume_out_of_range_digit() -> None:
    cp = _FakeCP(["main-b", "main-a", "eph-1"], ephemeral={"eph-1"})
    text, nt = commands.resume_session(_FakeAgent(cp, {}), "default", "9")
    assert nt is None
    assert text == "恢复失败: 无效序号「9」（当前共 3 个会话）"


def test_resume_ambiguous_prefix_and_miss() -> None:
    cp = _FakeCP(["s-a", "s-b", "main-x"])
    agent = _FakeAgent(cp, {})
    text, nt = commands.resume_session(agent, "default", "s-")
    assert nt is None
    assert text == "恢复失败: thread_id「s-」歧义，匹配: s-a, s-b"
    text2, nt2 = commands.resume_session(agent, "default", "nope")
    assert nt2 is None
    assert text2 == "恢复失败: 找不到会话「nope」"


def test_resume_current_thread_noop() -> None:
    cp = _FakeCP(["main-a", "main-b"])
    text, nt = commands.resume_session(_FakeAgent(cp, {}), "main-a", "main-a")
    assert (text, nt) == ("已在会话 main-a（/resume 无需重复）", None)


def test_resume_empty_listing() -> None:
    text, nt = commands.resume_session(_FakeAgent(_FakeCP([])), "default", None)
    assert text == "（暂无历史会话）\n恢复: /resume <序号或 thread_id>"
    assert nt is None


def test_archive_no_arg_listing() -> None:
    text, nt = commands.archive_session(_FakeAgent(_FakeCP(["main-a"])), "default", None)
    assert text == "历史会话:\n  1. main-a\n归档: /archive <序号或 thread_id> [--yes]"
    assert nt is None


def test_archive_invalid_digit() -> None:
    text, nt = commands.archive_session(_FakeAgent(_FakeCP(["main-a"])), "default", "9")
    assert text == "归档失败: 无效序号「9」（当前共 1 个会话）"
    assert nt is None


def test_archive_scheduled_guard_zero_write() -> None:
    cp = _FakeCP(["sched-1", "main-x"], respect_exclude=False)
    text, nt = commands.archive_session(_FakeAgent(cp), "default", "1")
    assert text == "不能归档定时任务会话 sched-1"
    assert nt is None
    assert cp.archived_calls == []


def test_archive_unsupported_checkpointer() -> None:
    text, nt = commands.archive_session(_FakeAgent(_BareCP(["main-a"])), "default", "main-a")
    assert text == "当前 checkpointer 不支持归档（缺 archive_thread），无法归档 main-a"
    assert nt is None


def test_archive_preview_without_confirm() -> None:
    cp = _FakeCP(["main-a"])
    text, nt = commands.archive_session(_FakeAgent(cp), "default", "main-a")
    assert text == "将归档会话 main-a（确认后执行：/archive main-a --yes）"
    assert nt is None
    assert cp.archived_calls == []  # 零写预览


def test_archive_shared_db_refused() -> None:
    cp = _FakeCP(["main-a"], archive_thread_ok=False)
    text, nt = commands.archive_session(_FakeAgent(cp), "default", "main-a", confirm=True)
    assert text == "会话 main-a 与其他会话共享 .db 文件，未归档"
    assert nt is None
    assert cp.archived_calls == ["main-a"]


def test_archive_non_current_thread() -> None:
    cp = _FakeCP(["main-a", "main-b"])
    text, nt = commands.archive_session(_FakeAgent(cp), "main-b", "main-a", confirm=True)
    assert text == "已归档会话 main-a（archived/ 内不再被扫描，可手动移回文件恢复）"
    assert nt is None
    assert cp.archived_calls == ["main-a"]


def test_archive_current_thread_switches_and_cleans(monkeypatch) -> None:
    cp = _FakeCP(["main-a"])
    agent = _FakeAgent(cp)
    root = Path(".t/fake_root")
    inbox_calls: list = []
    snap_calls: list = []

    def _fake_del_writes(r, tid):
        inbox_calls.append((r, tid))
        return 2

    def _fake_del_snaps(r, tid):
        snap_calls.append((r, tid))
        return 3

    import src.inbox_snapshots
    import src.time_travel

    monkeypatch.setattr(commands, "project_root", lambda: root)
    monkeypatch.setattr(src.inbox_snapshots, "delete_writes_for_thread", _fake_del_writes)
    monkeypatch.setattr(src.time_travel, "delete_snapshots_for_thread", _fake_del_snaps)

    text, nt = commands.archive_session(agent, "main-a", "main-a", confirm=True)
    assert re.fullmatch(r"session-[0-9a-f]{8}", nt)
    assert text == (
        f"已归档会话 main-a，并切换到新会话 {nt}"
        "（一并清理: Inbox 快照 2 条, 文件快照映射 3 条）"
    )
    assert inbox_calls == [(root, "main-a")]
    assert snap_calls == [(root, "main-a")]
    assert cp.archived_calls == ["main-a"]


def test_archive_current_thread_zero_cleanup(monkeypatch) -> None:
    cp = _FakeCP(["main-a"])
    import src.inbox_snapshots
    import src.time_travel

    monkeypatch.setattr(commands, "project_root", lambda: Path(".t/fake_root"))
    monkeypatch.setattr(src.inbox_snapshots, "delete_writes_for_thread", lambda r, t: 0)
    monkeypatch.setattr(src.time_travel, "delete_snapshots_for_thread", lambda r, t: 0)

    text, nt = commands.archive_session(_FakeAgent(cp), "main-a", "main-a", confirm=True)
    assert re.fullmatch(r"session-[0-9a-f]{8}", nt)
    assert text == f"已归档会话 main-a，并切换到新会话 {nt}"


def test_continue_most_recent_mainline_only() -> None:
    agent = _FakeAgent(_FakeCP(["newer", "older", "eph-1"], ephemeral={"eph-1"}))
    assert commands.continue_most_recent(agent) == "newer"


def test_continue_most_recent_ephemeral_only_none() -> None:
    agent = _FakeAgent(_FakeCP(["eph-1"], ephemeral={"eph-1"}))
    assert commands.continue_most_recent(agent) is None


def test_continue_most_recent_empty_none() -> None:
    assert commands.continue_most_recent(_FakeAgent(_FakeCP([]))) is None


def test_dispatch_resume() -> None:
    cp = _FakeCP(["main-b"])
    agent = _FakeAgent(cp)
    text, nt, rc = commands.dispatch_command(agent, "default", "/resume")
    assert "历史会话:" in text and "恢复: /resume <序号或 thread_id>" in text
    assert (nt, rc) == (None, None)
    assert commands.dispatch_command(agent, "default", "/resume 1") == (
        "已恢复会话 main-b", "main-b", None,
    )
    assert commands.dispatch_command(agent, "default", "/resume 1 extra") == (
        "用法: /resume [序号或 thread_id]", None, None,
    )


def test_dispatch_archive() -> None:
    cp = _FakeCP(["main-a", "main-b"])
    agent = _FakeAgent(cp)
    text, nt, rc = commands.dispatch_command(agent, "default", "/archive")
    assert "历史会话:" in text and "归档: /archive <序号或 thread_id> [--yes]" in text
    assert (nt, rc) == (None, None)
    assert cp.archived_calls == []

    assert commands.dispatch_command(agent, "default", "/archive main-a") == (
        "将归档会话 main-a（确认后执行：/archive main-a --yes）", None, None,
    )
    assert cp.archived_calls == []

    assert commands.dispatch_command(agent, "default", "/archive main-a --yes") == (
        "已归档会话 main-a（archived/ 内不再被扫描，可手动移回文件恢复）", None, None,
    )
    assert commands.dispatch_command(agent, "default", "/archive main-a -y") == (
        "已归档会话 main-a（archived/ 内不再被扫描，可手动移回文件恢复）", None, None,
    )
    assert cp.archived_calls == ["main-a", "main-a"]

    assert commands.dispatch_command(agent, "default", "/archive main-a main-b") == (
        "用法: /archive [序号或 thread_id] [--yes]", None, None,
    )


def test_dispatch_new() -> None:
    cp = _FakeCP([])
    agent = _FakeAgent(cp)
    text, nt, rc = commands.dispatch_command(agent, "default", "/new")
    assert re.fullmatch(r"session-[0-9a-f]{8}", nt)
    assert "已新建会话" in text and rc is None
    assert commands.dispatch_command(agent, "default", "/new x") == ("用法: /new", None, None)


def test_help_contains_session_lifecycle_lines() -> None:
    expected = [
        "  /new  新建会话（当前 UI 清屏，项目配置保留）",
        "  /resume [序号或 thread_id]  恢复历史会话（无参列出；短 id 前缀唯一匹配）",
        "  /archive [序号或 thread_id] [--yes]  归档会话（默认需确认）",
    ]
    for help_text in (commands.CLI_HELP, commands.TUI_HELP, commands.GUI_HELP):
        for line in expected:
            assert line in help_text


def test_slash_completion_session_lifecycle_entries() -> None:
    by_name = {c.name: c for c in SLASH_COMMANDS}
    assert by_name["/new"].usage == "/new"
    assert by_name["/resume"].usage == "/resume [序号或 thread_id]"
    assert by_name["/archive"].usage == "/archive [序号或 thread_id] [--yes]"