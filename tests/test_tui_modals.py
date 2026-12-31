"""Modal 布局规约 + PrefixModal 测试（工单 01/02/04）。

规约（tui.py 各 Modal 共同遵守）：
- 内容容器 width:80%; height:auto; max-height:70%
- 可滚动 body overflow-y:auto
- 按钮行固定在模态底部（ModalScreen 尾部 yield → 短屏也永远可见）
"""

import pytest
from textual.app import App, ComposeResult
from textual.widgets import Button, Input, Label, OptionList, Static

from src.commands import ToolInvocation
from src.tui import (
    CopyPickerModal,
    EditParamsModal,
    GoalChangeModal,
    ModalTextArea,
    PatternModal,
    PermissionModal,
    PrefixModal,
    ReportModal,
    modal_edit_result,
)


class _HostApp:
    """最小 host：CopyPickerModal 需要 _copy_to_clipboard。"""

    def __init__(self) -> None:
        self.copied: list[str] = []

    def _copy_to_clipboard(self, text: str, note: str = "") -> None:
        self.copied.append(text)


class _ModalHost(App):
    """测试宿主：把 ModalScreen push 进来做短屏渲染。"""

    def compose(self) -> ComposeResult:
        yield Static("host")


def _inv(name: str = "execute", path: str = "git log", args: dict | None = None):
    return ToolInvocation(name=name, path=path, args=args or {})


def _start(size=(80, 24)):
    host = _ModalHost()
    return host


def test_modal_edit_result_pure() -> None:
    assert modal_edit_result({"a": 1, "b": "x"}, {"a": "  ", "b": "y"}) == {"a": 1, "b": "y"}
    assert modal_edit_result({}, {}) == {}


def test_modal_edit_result_multiline_preserved() -> None:
    """tui-ux10：多行值原样保留（尾换行不 strip）。"""
    assert modal_edit_result({"command": "old"}, {"command": "ls\npwd\n"}) == {"command": "ls\npwd\n"}


def test_modal_edit_result_all_whitespace_falls_back() -> None:
    """全空白（含多行空白）→ 回落原值。"""
    assert modal_edit_result({"command": "git log"}, {"command": "  \n "}) == {"command": "git log"}


def test_modal_edit_result_missing_key_falls_back() -> None:
    """values 缺 key → 回落原值。"""
    assert modal_edit_result({"command": "git log"}, {}) == {"command": "git log"}


def test_modal_edit_result_short_value_untouched() -> None:
    """非空白值：原样使用（不做 strip）。"""
    assert modal_edit_result({"command": "git status"}, {"command": "npm ci"}) == {"command": "npm ci"}


@pytest.mark.asyncio
async def _mount_and_check(modal, checker, size=(80, 24)) -> None:
    host = _start()
    cm = host.run_test(size=size)
    pilot = await cm.__aenter__()
    try:
        host.push_screen(modal)
        await pilot.pause()
        await checker(host, pilot)
    finally:
        host.exit()
        await pilot.pause()
        await cm.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_permission_modal_buttons_visible_at_24_rows() -> None:
    async def check(host, pilot) -> None:
        for bid in ("btn_approve", "btn_always", "btn_reject", "btn_edit"):
            btn = host.screen.query_one(f"#{bid}", Button)
            assert btn.visible, f"{bid} 被遮住了（24 行短屏）"

    await _mount_and_check(PermissionModal(_inv()), check)


@pytest.mark.asyncio
async def test_permission_modal_long_preview_keeps_buttons() -> None:
    """preview 内容超过 12 行 → 截断滚动，按钮行仍在 24 行屏内可见。"""
    long_cmd = (
        "powershell -Command Get-ChildItem -Recurse D:\\ | Select-Object "
        "FullName, Length, LastWriteTime | Sort-Object | Format-Table -AutoSize | Out-String -Width 300"
    )

    async def check(host, pilot) -> None:
        for bid in ("btn_approve", "btn_always", "btn_reject", "btn_edit"):
            btn = host.screen.query_one(f"#{bid}", Button)
            assert btn.visible, f"{bid} 被长 preview 推出屏幕"

    await _mount_and_check(PermissionModal(_inv("execute", long_cmd, {"command": long_cmd})), check)


@pytest.mark.asyncio
async def test_edit_params_modal_many_keys_buttons_visible() -> None:
    args = {f"k{i:02d}": f"v{i}" for i in range(12)}

    async def check(host, pilot) -> None:
        for bid in ("btn_ok", "btn_cancel"):
            btn = host.screen.query_one(f"#{bid}", Button)
            assert btn.visible, f"{bid} 在多参数时不可见（24 行短屏）"

    await _mount_and_check(EditParamsModal(args), check)


@pytest.mark.asyncio
async def test_edit_params_modal_showline_and_prefill() -> None:
    """tui-ux10：每参数 = 原文只读展示行（Label）+ 多行编辑框（ModalTextArea 预填原值）；
    标题带工具名，path 行展示目标。"""

    async def check(host, pilot) -> None:
        ta = host.screen.query_one("#param_0", ModalTextArea)
        assert ta.text == "whoami", f"未预填原值：{ta.text!r}"
        show = host.screen.query_one(".param_show", Label)
        assert "command = whoami" in show.content, f"展示行缺原文：{show.content!r}"
        assert host.screen.query_one("#edit_title", Label).content == "编辑参数 · execute"
        assert host.screen.query_one("#edit_path", Label).content == "目标: git log"

    await _mount_and_check(
        EditParamsModal({"command": "whoami"}, tool_name="execute", path="git log"), check
    )


@pytest.mark.asyncio
async def test_copy_picker_visible_at_24_rows() -> None:
    async def check(host, pilot) -> None:
        assert host.screen.query_one("#copy_list", OptionList).visible

    await _mount_and_check(CopyPickerModal(_HostApp()), check)


@pytest.mark.asyncio
async def test_prefix_modal_layout_and_input() -> None:
    async def check(host, pilot) -> None:
        inp = host.screen.query_one("#prefix_input", Input)
        assert inp.value == "git"
        assert host.screen.query_one("#btn_prefix_ok", Button).visible
        assert host.screen.query_one("#btn_prefix_cancel", Button).visible
        inp.value = "npm"

    await _mount_and_check(PrefixModal("git"), check)


@pytest.mark.asyncio
async def test_pattern_modal_layout_and_input() -> None:
    """#362: PatternModal 预填建议模式 + 按钮行 + 聚焦输入框。"""
    async def check(host, pilot) -> None:
        inp = host.screen.query_one("#pattern_input", Input)
        assert inp.value == "git status *"
        assert inp.select_on_focus is False, "模式框须 select_on_focus=False（消灰选）"
        assert host.screen.query_one("#btn_pattern_ok", Button).visible
        assert host.screen.query_one("#btn_pattern_cancel", Button).visible

    await _mount_and_check(PatternModal("git status *", "execute"), check)


@pytest.mark.asyncio
async def test_permission_modal_s_opens_pattern_modal_for_execute() -> None:
    """#362: execute 按 s → PatternModal（模式确认）；Esc 取消回审批；
    文件工具无 pattern_hint → 按 s 提示不可学习、不弹二级 Modal。"""
    host = _start()
    cm = host.run_test(size=(80, 24))
    pilot = await cm.__aenter__()
    try:
        host.push_screen(
            PermissionModal(
                _inv("execute", "git log --oneline", {"command": "git log --oneline"}),
                pattern_hint="git log *",
            )
        )
        await pilot.pause()
        await pilot.press("s")
        await pilot.pause()
        assert isinstance(host.screen, PatternModal), "execute 应按 s 弹 PatternModal"
        inp = host.screen.query_one("#pattern_input", Input)
        assert pilot.app.focused is inp, f"PatternModal 打开应聚焦 #pattern_input（got {pilot.app.focused!r}）"
        # 取消（Esc）→ 回到审批 Modal
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(host.screen, PermissionModal)

        host.screen.dismiss()
        await pilot.pause()
        # 文件工具无建议（危险/越界同路径）→ s 不弹二级 Modal、留在审批
        host.push_screen(PermissionModal(_inv("write_file", "/tmp/x.py", {"file_path": "/tmp/x.py"})))
        await pilot.pause()
        await pilot.press("s")
        await pilot.pause()
        assert isinstance(host.screen, PermissionModal), "无模式建议时文件工具 s 不应弹二级 Modal"
    finally:
        host.exit()
        await pilot.pause()
        await cm.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_pattern_modal_quan_dismisses_star_sentinel() -> None:
    """#362 打磨（裁定 1）：PatternModal 输入「全」→ dismiss("*") 哨兵
    （镜像 CLI _cli_read_pattern / GUI _confirm_pattern 语义）；提示行须宣传「全」。"""
    results: list = []
    host = _start()
    cm = host.run_test(size=(80, 24))
    pilot = await cm.__aenter__()
    try:
        host.push_screen(PatternModal("git status *", "execute"), results.append)
        await pilot.pause()
        hint = host.screen.query_one("#pattern_hint", Label).content
        assert "全" in hint, f"提示行须宣传「全」整工具逃生门：{hint!r}"
        host.screen.query_one("#pattern_input", Input).value = "全"
        host.screen.query_one("#btn_pattern_ok", Button).press()
        await pilot.pause()
        assert results == ["*"], "「全」应 dismiss \"*\" 哨兵"
    finally:
        host.exit()
        await pilot.pause()
        await cm.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_permission_modal_quan_whole_tool_decision_shape() -> None:
    """#362 打磨（裁定 1）：审批卡 s → PatternModal 输入「全」→ 确认 →
    决策形状 == {"decision": "always_approve", "prefix": "*"}（与 CLI/GUI 逐字一致）。"""
    captured: list = []
    host = _start()
    cm = host.run_test(size=(80, 24))
    pilot = await cm.__aenter__()
    try:
        host.push_screen(
            PermissionModal(
                _inv("execute", "git log --oneline", {"command": "git log --oneline"}),
                pattern_hint="git log *",
            ),
            captured.append,
        )
        await pilot.pause()
        await pilot.press("s")
        await pilot.pause()
        assert isinstance(host.screen, PatternModal)
        host.screen.query_one("#pattern_input", Input).value = "全"
        host.screen.query_one("#btn_pattern_ok", Button).press()
        await pilot.pause()
        await pilot.pause()
        assert captured == [{"decision": "always_approve", "prefix": "*"}], (
            "「全」决策形状须镜像 CLI（_cli_pattern_decision "*"→prefix）与 GUI（_confirm_pattern）"
        )
    finally:
        host.exit()
        await pilot.pause()
        await cm.__aexit__(None, None, None)


def test_quan_decision_persists_whole_tool_allow(monkeypatch) -> None:
    """#362 打磨（裁定 1）端到端：「全」决策形状 → commands.always_approve 持久化
    内核 → 整工具 allow 落 state + dump 载荷（与 CLI/GUI「全」同一存储形状）。"""
    from pathlib import Path

    import src.commands as cmds
    import src.permissions as perms

    state = {"default": "ask", "tools": {"execute": {"*": "ask"}}}
    dumped: list = []
    monkeypatch.setattr(cmds, "project_root", lambda: Path("."))
    monkeypatch.setattr(perms, "dump_permissions_json", lambda p, j: dumped.append(p))
    monkeypatch.setattr(
        perms, "apply_permission_override",
        lambda st, tool, action, value="*": st["tools"].__setitem__(tool, action),
    )
    # TUI「全」决策形状（与 CLI/GUI 同）走持久化内核 → 整工具 allow
    decision = {"decision": "always_approve", "prefix": "*"}
    assert cmds.always_approve(
        state, "execute", args={"command": "git status"}, prefix=decision["prefix"]
    ) is True
    assert state["tools"]["execute"] == "allow"
    assert dumped and dumped[0]["execute"] == "allow"


@pytest.mark.asyncio
async def test_subagent_modal_always_keeps_legacy_semantics() -> None:
    """#362 合规边界：子代理审批（requester）不学模式——「始终允许」恒可点，
    execute → 旧 PrefixModal 前缀流；文件工具 → 旧整工具放行（决策形状 #362 前逐字）。"""
    sub = {"subagent_name": "researcher", "task_desc": "查状态"}
    host = _start()
    cm = host.run_test(size=(80, 24))
    pilot = await cm.__aenter__()
    try:
        # execute 子代理卡：按钮可点 + s → PrefixModal（默认前缀 git）
        inv_exec = ToolInvocation(
            name="execute", path="git status", args={"command": "git status"}, requester=sub
        )
        host.push_screen(PermissionModal(inv_exec))  # pattern_hint=None（CardAsk 侧不生成）
        await pilot.pause()
        btn = host.screen.query_one("#btn_always", Button)
        assert not btn.disabled, "子代理卡「始终允许」恒可点（旧语义保留）"
        await pilot.press("s")
        await pilot.pause()
        assert isinstance(host.screen, PrefixModal), "子代理 execute 应弹旧 PrefixModal"
        assert host.screen.query_one("#prefix_input", Input).value == "git"
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(host.screen, PermissionModal)

        # 文件工具子代理卡：s → 直接整工具放行（无二级 Modal、无模式流）
        captured: list = []
        inv_file = ToolInvocation(
            name="write_file", path="/tmp/x.py", args={"file_path": "/tmp/x.py"}, requester=sub
        )
        host.push_screen(PermissionModal(inv_file), captured.append)
        await pilot.pause()
        await pilot.press("s")
        await pilot.pause()
        assert captured == [{"decision": "always_approve"}], "子代理文件工具 = 旧整工具放行"
    finally:
        host.exit()
        await pilot.pause()
        await cm.__aexit__(None, None, None)

def _buttons_within(host, ids: tuple[str, ...], screen_h: int) -> None:
    """断言按钮 region 完整落在 screen_h 行屏内。

    不能用 ``btn.visible``——Textual 的 visible 只查 style.visible 标志，
    不查 region 是否越出屏幕（短屏下被裁的按钮 visible 仍为 True）。
    """
    for bid in ids:
        btn = host.screen.query_one(f"#{bid}", Button)
        r = btn.region
        assert r.y >= 0 and r.y + r.height <= screen_h, f"{bid} region={r} 超出 {screen_h} 行屏"


def _long_exec_inv() -> ToolInvocation:
    """31 行 execute 命令：审批窗口内容远超 12 行短屏。"""
    cmd = "\n".join(f"echo line-{i:02d}" for i in range(31))
    return ToolInvocation(name="execute", path=cmd, args={"command": cmd})


@pytest.mark.asyncio
async def test_permission_modal_short_screen_12_buttons_on_screen() -> None:
    """12 行屏 + 31 行命令：四按钮必须完整可见（按钮行固定位置，不随内容下移出屏）。"""

    async def check(host, pilot) -> None:
        _buttons_within(host, ("btn_approve", "btn_always", "btn_reject", "btn_edit"), 12)

    await _mount_and_check(PermissionModal(_long_exec_inv()), check, size=(80, 12))


@pytest.mark.asyncio
async def test_permission_modal_preview_scrollable_on_short_screen() -> None:
    """内容容器可滚动：#perm_box 是 VerticalScroll；长 preview 自身 max_scroll_y > 0。"""
    from textual.containers import VerticalScroll

    async def check(host, pilot) -> None:
        box = host.screen.query_one("#perm_box")
        assert isinstance(box, VerticalScroll), "#perm_box 应为 VerticalScroll（内容超出时可滚动）"
        preview = host.screen.query_one("#perm_preview")
        assert preview.max_scroll_y > 0, "长内容下 preview 应可内部滚动（max_scroll_y>0）"

    await _mount_and_check(PermissionModal(_long_exec_inv()), check, size=(80, 12))


@pytest.mark.asyncio
async def test_edit_params_modal_short_screen_12_buttons_on_screen() -> None:
    """12 行屏 + 12 参数：确认/取消按钮必须完整可见。"""
    args = {f"k{i:02d}": f"v{i}" for i in range(12)}

    async def check(host, pilot) -> None:
        _buttons_within(host, ("btn_ok", "btn_cancel"), 12)

    await _mount_and_check(EditParamsModal(args), check, size=(80, 12))



UNSAFE_CMD = "python -c \"" + "cells=[" + "str(c) + '=' + str(ws.max_column)" + " for c in ws.columns]\""


@pytest.mark.asyncio
async def test_permission_modal_markup_safe_with_unsafe_args() -> None:
    """崩溃红灯（崩溃.txt）：execute 命令文本含 [ ' = 字符时，PermissionModal 的
    Label/Static 把工具参数当 Rich markup 解析 → MarkupError 崩掉 TUI 布局。
    修复后：参数/diff 按纯文本渲染，modal 正常出且原文保留。"""

    inv = _inv("execute", UNSAFE_CMD, {"command": UNSAFE_CMD})

    async def check(host, pilot) -> None:
        # Textual 8.2.8：Label 无 .renderable；render() 返回已 markup 处理的 Content
        lbl = host.screen.query_one("#perm_path")
        assert "max_column" in str(lbl.render()).strip(), (
            f"label 丢失原文: {lbl.render()!r}"
        )

    await _mount_and_check(PermissionModal(inv), check)


@pytest.mark.asyncio
async def test_permission_modal_path_label_magenta_for_file_tools() -> None:
    """#319/§4.2 path 角色：文件工具路径 = 受控提取点 → magenta；
    路径含不可信字符时 escape-first（渲染为字面文本、原文不丢、不炸 markup）。"""
    from src.tui_format import path_markup

    unsafe_path = "/vault/a[bold].md"
    inv = _inv("write_file", unsafe_path, {"file_path": unsafe_path, "content": "x"})
    # 契约锚：compose 消费的就是 path_markup（escape + magenta 包裹）
    assert path_markup(unsafe_path).startswith("[magenta]")

    async def check(host, pilot) -> None:
        lbl = host.screen.query_one("#perm_path")
        content = lbl.render()
        plain = content.plain
        assert unsafe_path in plain, f"label 丢失原文: {plain!r}"
        spans = [(plain[s.start : s.end], str(s.style)) for s in content.spans]
        assert any("magenta" in style for _, style in spans), f"无 magenta 路径角色: {spans!r}"

    await _mount_and_check(PermissionModal(inv), check)


@pytest.mark.asyncio
async def test_permission_modal_command_label_stays_plain_for_execute() -> None:
    """#319：execute 的「Command:」是命令文本非路径 → 不上路径角色色
    （纯文本通道，崩溃.txt markup=False 定案不动）。"""
    inv = _inv("execute", "git [bold] log", {"command": "git [bold] log"})

    async def check(host, pilot) -> None:
        lbl = host.screen.query_one("#perm_path")
        content = lbl.render()
        assert "git [bold] log" in content.plain
        assert not any("magenta" in str(s.style) for s in content.spans)

    await _mount_and_check(PermissionModal(inv), check)

# ----------------------------------------------------------------------
# tui-ux21: /doctor ReportModal
# ----------------------------------------------------------------------


def _long_doctor_report() -> str:
    "100-line doctor report."
    return chr(10).join(f"line-{i:03d}" for i in range(100))


@pytest.mark.asyncio
async def test_report_modal_long_report_scrolls() -> None:
    "Long report -> #report_box scrolls (max_scroll_y > 0)."
    "Root cause: full report in #messages bottom log gets pushed out of view;"
    "independent scrollable modal keeps the whole report visible."

    async def check(host, pilot) -> None:
        from textual.containers import VerticalScroll

        box = host.screen.query_one("#report_box", VerticalScroll)
        assert box.max_scroll_y > 0, str(box.max_scroll_y)

    await _mount_and_check(ReportModal(_long_doctor_report()), check)


@pytest.mark.asyncio
async def test_report_modal_buttons_visible_at_12_rows() -> None:
    "Short 80x12 screen: close-button row stays fully on screen."

    async def check(host, pilot) -> None:
        _buttons_within(host, ("btn_report_close",), 12)

    await _mount_and_check(ReportModal(_long_doctor_report()), check, size=(80, 12))


@pytest.mark.asyncio
async def test_report_modal_focus_on_close_button() -> None:
    "Modal opens with focus on the close button (single Enter closes)."

    async def check(host, pilot) -> None:
        btn = host.screen.query_one("#btn_report_close", Button)
        assert pilot.app.focused is btn

    await _mount_and_check(ReportModal("short report"), check)


@pytest.mark.asyncio
async def test_report_modal_markup_safe_with_unsafe_report() -> None:
    "Report body is untrusted text; Static(markup=False) keeps it verbatim."

    async def check(host, pilot) -> None:
        st = host.screen.query_one("#report_content")
        assert "max_column" in str(st.render())

    await _mount_and_check(ReportModal(UNSAFE_CMD + chr(10) + _long_doctor_report()), check)


# ---------------------------------------------------------------------------
# issue-10：审批弹窗异常销毁兜底（Textual 丢弃 result callback）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_permission_modal_on_lost_fires_when_destroyed_without_dismiss() -> None:
    """issue-10 红灯测试：异常销毁（pop 只丢弃 result callback 从不触发）时，
    on_unmount 兜底恰好触发一次 on_lost。

    Textual 8.2.8：Screen.dismiss() 同步触发回调，但 App.pop_screen() 经
    _pop_result_callback() 只丢弃回调不触发 → 等待方 _wait_modal_dismiss
    的 done.wait() 永久挂起。on_unmount 是异常销毁路径上仍会收到的事件。
    """
    fired: list[object] = []
    host = _ModalHost()
    async with host.run_test() as pilot:
        host.push_screen(PermissionModal(_inv(), on_lost=lambda: fired.append(None)))
        await pilot.pause()
        assert isinstance(host.screen, PermissionModal)
        host.pop_screen()
        await pilot.pause()
        await pilot.pause()
    assert fired == [None]


@pytest.mark.asyncio
async def test_permission_modal_on_lost_not_fired_on_normal_dismiss() -> None:
    """issue-10：正常 dismiss 先置 _settled → 卸载时 on_unmount 兜底不二次触发（exactly-once）。"""
    fired: list[object] = []
    host = _ModalHost()
    async with host.run_test() as pilot:
        host.push_screen(PermissionModal(_inv(), on_lost=lambda: fired.append(None)))
        await pilot.pause()
        assert isinstance(host.screen, PermissionModal)
        host.screen.dismiss({"decision": "approve"})
        await pilot.pause()
        await pilot.pause()
    assert fired == []

# ----------------------------------------------------------------------
# #20: proxy-review 裁决备注（TUI modal note）
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_permission_modal_renders_proxy_review_note() -> None:
    """#20：note 非空 → 渲染 #perm_note Label，content 为原文（markup=False）。"""

    note = "⚡ proxy-review 放行 低危只读"

    async def check(host, pilot) -> None:
        lbl = host.screen.query_one("#perm_note", Label)
        assert lbl.content == note, f"label content 不符：{lbl.content!r}"
        assert note in str(lbl.render()), f"渲染丢失原文：{lbl.render()!r}"

    await _mount_and_check(PermissionModal(_inv(), note=note), check)


@pytest.mark.asyncio
async def test_permission_modal_no_note_label_without_note() -> None:
    """#20：无 note（或空串）→ 不生成 #perm_note。"""

    async def check(host, pilot) -> None:
        assert list(host.screen.query("#perm_note")) == [], "不应生成 note Label"

    await _mount_and_check(PermissionModal(_inv()), check)


@pytest.mark.asyncio
async def test_permission_modal_note_markup_safe() -> None:
    """#20：note 含 [ ] 等 Rich markup 字符时按纯文本渲染，不炸布局不丢字。"""

    note = "⚡ [proxy-review] 放行: curl [1] http://example.com"

    async def check(host, pilot) -> None:
        lbl = host.screen.query_one("#perm_note", Label)
        rendered = str(lbl.render())
        assert "[proxy-review]" in rendered, f"markup 字符丢失：{rendered!r}"
        assert "curl [1]" in rendered, f"原文被吞：{rendered!r}"

    await _mount_and_check(PermissionModal(_inv(), note=note), check)


# ----------------------------------------------------------------------
# #21: 一次性覆盖（override=True → #btn_approve 改标「一次性覆盖」）
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_permission_modal_override_relabels_approve_button() -> None:
    """#21：override=True → #btn_approve 文案改「一次性覆盖」；a 键 dismiss 契约不变。"""

    async def check(host, pilot) -> None:
        btn = host.screen.query_one("#btn_approve", Button)
        assert "一次性覆盖" in str(btn.label), f"override 未改标：{btn.label!r}"
        await pilot.press("a")
        await pilot.pause()
        assert not isinstance(host.screen, PermissionModal), "a 键后 modal 应已 dismiss"

    await _mount_and_check(PermissionModal(_inv(), override=True), check)


@pytest.mark.asyncio
async def test_permission_modal_default_label_stays_approve() -> None:
    """#21：默认（无 override）→ #btn_approve 文案保持「放行」。"""

    async def check(host, pilot) -> None:
        btn = host.screen.query_one("#btn_approve", Button)
        assert str(btn.label) == "放行", f"默认文案不应变：{btn.label!r}"

    await _mount_and_check(PermissionModal(_inv()), check)


# ---------------------------------------------------------------------------
# #34: 非终态 /goal 变更确认弹窗（GoalChangeModal）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_goal_change_modal_default_focus_keep() -> None:
    """#34 验收：默认焦点 = 保留当前目标（AUTO_FOCUS 契约 + fail-safe，对标 tui-ux8）。"""

    async def check(host, pilot) -> None:
        assert pilot.app.focused is host.screen.query_one("#btn_keep", Button)

    await _mount_and_check(GoalChangeModal("旧目标", "新目标"), check)


@pytest.mark.asyncio
async def test_goal_change_modal_single_enter_keeps() -> None:
    """#34 验收：默认焦点下单次 Enter 完成审批 → dismiss(False)（保留）。"""
    results: list[object] = []
    host = _ModalHost()
    async with host.run_test(size=(80, 24)) as pilot:
        host.push_screen(GoalChangeModal("旧目标", "新目标"), lambda r: results.append(r))
        await pilot.pause()
        assert isinstance(host.screen, GoalChangeModal)
        await pilot.press("enter")
        await pilot.pause()
        await pilot.pause()
    assert results == [False]


@pytest.mark.asyncio
async def test_goal_change_modal_c_confirms_change() -> None:
    """#34 验收：c（或「变更目标」按钮）→ dismiss(True)（变更，路由 /goal edit seam）。"""
    results: list[object] = []
    host = _ModalHost()
    async with host.run_test(size=(80, 24)) as pilot:
        host.push_screen(GoalChangeModal("旧目标", "新目标"), lambda r: results.append(r))
        await pilot.pause()
        await pilot.press("c")
        await pilot.pause()
        await pilot.pause()
    assert results == [True]


@pytest.mark.asyncio
async def test_goal_change_modal_escape_keeps() -> None:
    """#34 验收：Esc = 保留（fail-safe，同默认焦点语义）→ dismiss(False)。"""
    results: list[object] = []
    host = _ModalHost()
    async with host.run_test(size=(80, 24)) as pilot:
        host.push_screen(GoalChangeModal("旧目标", "新目标"), lambda r: results.append(r))
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        await pilot.pause()
    assert results == [False]


@pytest.mark.asyncio
async def test_goal_change_modal_short_screen_12_buttons_on_screen() -> None:
    """#34 验收（tui-ux10 布局规约）：12 行短屏下双按钮完整可见。"""

    async def check(host, pilot) -> None:
        _buttons_within(host, ("btn_keep", "btn_change"), 12)

    await _mount_and_check(GoalChangeModal("旧目标", "新目标"), check, size=(80, 12))


@pytest.mark.asyncio
async def test_goal_change_modal_markup_safe_with_unsafe_objectives() -> None:
    """#34：objective 是用户输入（不可信文本，含 [ ' = 字符）：Label markup=False
    按纯文本渲染，原文完整保留（不崩布局、不静默截断）。"""
    old = UNSAFE_CMD
    new = UNSAFE_CMD + " [b]bold[/b]"

    async def check(host, pilot) -> None:
        lbl_old = host.screen.query_one("#goal_old", Label)
        lbl_new = host.screen.query_one("#goal_new", Label)
        assert str(lbl_old.render()) == f"当前目标: {old}"
        assert str(lbl_new.render()) == f"新目标: {new}"

    await _mount_and_check(GoalChangeModal(old, new), check)


@pytest.mark.asyncio
async def test_goal_change_modal_on_lost_fires_when_destroyed_without_dismiss() -> None:
    """#34 + issue-10：异常销毁（pop 丢弃 result callback）时 on_unmount 兜底
    恰好触发一次 on_lost（等待方以 False 认领 → 保留 fail-safe）。"""
    fired: list[object] = []
    host = _ModalHost()
    async with host.run_test() as pilot:
        host.push_screen(GoalChangeModal("旧目标", "新目标", on_lost=lambda: fired.append(False)))
        await pilot.pause()
        assert isinstance(host.screen, GoalChangeModal)
        host.pop_screen()
        await pilot.pause()
        await pilot.pause()
    assert fired == [False]


@pytest.mark.asyncio
async def test_goal_change_modal_on_lost_not_fired_on_normal_dismiss() -> None:
    """#34 + issue-10：正常 dismiss 先置 _settled → 卸载时兜底不二次触发（exactly-once）。"""
    fired: list[object] = []
    host = _ModalHost()
    async with host.run_test() as pilot:
        host.push_screen(GoalChangeModal("旧目标", "新目标", on_lost=lambda: fired.append(False)))
        await pilot.pause()
        assert isinstance(host.screen, GoalChangeModal)
        host.screen.dismiss(False)
        await pilot.pause()
        await pilot.pause()
    assert fired == []
