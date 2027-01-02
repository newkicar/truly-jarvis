"""Textual TUI 界面（对标 opencode 终端界面）。"""
import asyncio
import sys
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from time import monotonic
from typing import Callable, ClassVar

from rich.markup import escape
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult, ScreenStackError
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Footer,
    Header,
    Input,
    Label,
    OptionList,
    RichLog,
    Static,
    TextArea,
)
from textual.widgets.option_list import Option
from textual.worker import Worker

from src import (
    commands,
    goals,
    ime_shim,
    question_tool,
    resilience,
    shell_backend,
    slash_policy,
    tui_format,
)
from src.clipboard_image import (
    build_multimodal_content,
    image_fallback_text,
    looks_like_image_path,
    try_copy_clipboard_image,
)
from src.esc_phase import EscPhaseMachine
from src.jump_in_queue import JumpInRegistry
from src.skill_discovery import discover_skill_catalog
from src.tui_completion import (
    OverlayState,
    apply_suggestion_on_line,
    line_projection,
    resolve_overlay_state,
)
from src.tui_format import (
    DEFAULT_TUI_THEME,
    JARVIS_MARKDOWN_THEME,
    LEGACY_BAD_THEMES,
    ai_message_header_markup,
    ai_stream_renderable,
    format_todos_panel,
    format_tool_call,
    path_markup,
    permission_preview,
    reasoning_block_markup,
    render_markdown,
    system_message_markup,
    tool_detail_block,
    tool_detail_worth_expanding,
    user_message_markup,
)
from src.tui_log import CopyableRichLog
from src.tui_punct import ime_hint_line, is_conhost_like
from src.tui_turn import TurnPresenter
from src.turn_gate import TurnGate

# Esc 取消/撤回与 Ctrl+C 退出缓冲窗口（秒）：窗口内第二次按下才生效（工单 07；tui-ux15 三段化）。
ESC_UNDO_WINDOW = 1.5
QUIT_CONFIRM_WINDOW = 1.5

# #356: question 桥等待裁决上限（秒）——超时 → 非交互回落（fail-safe 不挂死）。
QUESTION_ASK_TIMEOUT_SECONDS = 600.0

# ---------------------------------------------------------------------------
# tui-ux22 01：pane 寻址纯 helper（双 pane 布局打底，用户不可见）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PaneLayout:
    """tui-ux22 01：pane 寻址结果（纯数据，零 UI 依赖，可 import 测试）。

    - mainline_tid：当前上下文的主线 tid（active 是 side 会话时仍报告其归属主线；
      parent 缺失时防御性保留自身——只报告不纠正，同步在 app 层做）；
    - side_tid：当前上下文下的 side 会话（None = 无 side；active 为主线时按
      side 登记查找挂在该主线下的唯一 side——内核语义「每条主线至多一个」）；
    - side_parent：side_tid 归属的主线 tid（无 side 为 None）；
    - on_side：active tid 本身是否就是 side 会话；
    - focus：焦点 pane（"main"/"side"）；side_tid 为 None 时强制 "main"；
      focus 传 None 时按 on_side 派生（active 是 side 会话 → "side"）。
    """

    mainline_tid: str
    side_tid: str | None
    side_parent: str | None
    on_side: bool
    focus: str

    def pane_of(self, tid: object) -> str:
        """tid→pane 归属：side_tid 本身归右 pane，其余一律归主 pane。"""
        if self.side_tid is not None and str(tid or "") == self.side_tid:
            return "side"
        return "main"


def resolve_panes(
    permission_state: dict | None, active_tid: str, focus: str | None = None
) -> PaneLayout:
    """tui-ux22 01：pane 寻址纯 helper（四态矩阵）。

    只读 `permissions.side_active` / `side_parent` 与 side 登记
    （SIDE_THREADS_KEY / SIDE_PARENTS_KEY），对 state 零副作用：
    1. 无 side → side_tid=None，focus 强制 "main"；
    2. 有 side + 焦点左 → focus="main"，side_tid 报告主线下的 side；
    3. 有 side + 焦点右 → focus="side"（focus=None 且 active 是 side 时派生）；
    4. active 与 side 登记不一致（孤儿 side / 缺键旧引用）→ 只报告，不纠正。
    """
    from src.permissions import (
        SIDE_PARENTS_KEY,
        SIDE_THREADS_KEY,
        side_active,
        side_parent,
    )

    state = permission_state if isinstance(permission_state, dict) else {}
    active = str(active_tid or "")
    on_side = side_active(state, active)
    side_tid: str | None
    if on_side:
        side_tid = active
        mainline = side_parent(state, active) or active  # parent 缺失防御：保留自身
    else:
        mainline = active
        side_tid = None
        threads = state.get(SIDE_THREADS_KEY)
        parents = state.get(SIDE_PARENTS_KEY)
        if mainline and isinstance(threads, set) and isinstance(parents, dict):
            cands = sorted(
                s for s in threads if isinstance(s, str) and parents.get(s) == mainline
            )
            if cands:
                side_tid = cands[0]
    sp = side_parent(state, side_tid) if side_tid else None
    if focus is None:
        focus = "side" if on_side else "main"
    elif side_tid is None or focus not in ("main", "side"):
        focus = "main"
    return PaneLayout(
        mainline_tid=mainline,
        side_tid=side_tid,
        side_parent=sp,
        on_side=on_side,
        focus=focus,
    )




def read_os_clipboard() -> str:
    """读 OS 剪贴板文本。

    终端协议不提供读通道（Textual 的 app.clipboard 只含 app 内复制的内容），
    Windows 走 PowerShell Get-Clipboard（UTF-8 输出防 GBK 乱码）；
    macOS/Linux 尽力而为。失败返回空串，不抛异常。
    """
    import subprocess

    if sys.platform == "win32":
        try:
            result = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard -Raw",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3,
                creationflags=subprocess.CREATE_NO_WINDOW,  # type: ignore[attr-defined]
            )
            return (result.stdout or "").rstrip("\r\n")
        except Exception:  # noqa: BLE001
            return ""
    for cmd in (["pbpaste"], ["wl-paste", "--no-newline"], ["xclip", "-selection", "clipboard", "-o"]):
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
            if result.returncode == 0 and result.stdout:
                return result.stdout.rstrip("\r\n")
        except Exception:  # noqa: BLE001
            continue
    return ""


class JarvisSubmitted(Message):
    """tui-ux13：主输入框提交消息（裸 Enter，多行）。text = 框内全文。

    source = 提交框 id（主线 "input" / 侧框 "side_input"），side-bugfixes 01 按来源路由。
    """

    def __init__(self, text: str, source: str = "input") -> None:
        self.text = text
        self.source = source
        super().__init__()


class JarvisTextChanged(Message):
    """tui-ux13：主输入框内容变化（补全面板刷新）；widget = 触发变化的 TextArea。"""

    def __init__(self, widget) -> None:
        self.widget = widget
        super().__init__()


class PasteTextArea(TextArea):
    """支持系统剪贴板粘贴的 TextArea（tui-ux13：旧粘贴链路整体上提为基类）。

    三个粘贴入口各自的病因与对策：
    - ctrl+v：Textual 原生 action_paste 只读 app.clipboard（仅 app 内复制内容），
      外部复制永远粘不进 → worker 读 OS 剪贴板，空则回落 app.clipboard；
    - ctrl+shift+v：终端若把它当普通按键透传，Textual 无此绑定 → 显式补绑定；
    - 右键/中键：Textual 鼠标捕获使终端级右键粘贴失效 → 绑定鼠标键触发粘贴
      （button 2/3，不碰左键选区）。
    写回走 _replace_via_keyboard + move_cursor（尊重选区；全量多行粘贴，
    旧首行裁剪语义废弃——tui-ux13 语义变化点 ①）。
    """

    BINDINGS = [
        Binding("ctrl+shift+v", "paste", "粘贴", show=False),
    ]

    def action_paste(self) -> None:
        self.run_worker(self._read_clipboard_worker, thread=True, exclusive=True)

    def _insert_image_placeholder(self, image_path: str) -> None:
        """登记图片附件并把 [Image #N] 占位符粘进输入框（worker 线程调用）。"""
        idx = self.app.call_from_thread(self.app._register_image_attachment, image_path)
        if idx is not None:
            self.app.call_from_thread(self._apply_paste, f"[Image #{idx}]")
            self.app.call_from_thread(self.app.notify, f"已插入 [Image #{idx}]")

    def _read_clipboard_worker(self) -> None:
        # 优先级：OS 文本 → OS 图片 → app 剪贴板（app 内复制内容）。
        # OS 图片必须先于 app 回落：图片独占剪贴板时 Get-Clipboard -Raw 恒空，
        # 旧顺序「先回落 app.clipboard」会让上轮对话文字永久挡住图片通道
        # （「复制图片后粘贴仍是旧文字」根因 B，claude-code #42440 同款）。
        text = read_os_clipboard()
        if text:
            image_path = looks_like_image_path(text)
            if image_path:
                self._insert_image_placeholder(image_path)
                return
            self.app.call_from_thread(self._apply_paste, text)
            return
        image = try_copy_clipboard_image()
        if image:
            self._insert_image_placeholder(image)
            return
        fallback = self.app.clipboard or ""
        if fallback:
            self.app.call_from_thread(self._apply_paste, fallback)

    def _apply_paste(self, text: str) -> None:
        if not text or not self.is_mounted:
            return
        result = self._replace_via_keyboard(text, *self.selection)
        if result:
            self.move_cursor(result.end_location)
            self.post_message(JarvisTextChanged(self))

    async def _on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button in (2, 3):
            event.stop()
            event.prevent_default()
            self.action_paste()
            return
        await super()._on_mouse_down(event)

    async def on_event(self, event: events.Event) -> None:
        """Key 事件走 on_event → 绑定链 → 私有 _on_key（Textual 8.x 实证）。

        在 on_event 层对「产生文本变化的键」补 post JarvisTextChanged：仅
        「可见字符」（ord>=32 且非 127）与 backspace/delete 视为文本变化。
        注意：escape（\x1b）等控制键 character 非空但不改文本，若 post 会重触发
        _refresh_suggestions、把用户刚用 escape 关闭的补全面板重新弹出（tui-ux13 回归）。
        绑定链消费的键（shift+enter/alt+enter/ctrl+j 换行）由 action_newline 自行 post，不重复。
        """
        if isinstance(event, events.Key):
            await super().on_event(event)
            char = event.character
            if (
                (char and ord(char) >= 32 and ord(char) != 127)
                or event.key in ("backspace", "delete")
            ):
                self.post_message(JarvisTextChanged(self))
            return
        await super().on_event(event)


class JarvisTextArea(PasteTextArea):
    """tui-ux13 主输入框：框内多行（shift+enter/alt+enter/ctrl+j 插 \\n）、裸 Enter 提交、
    Tab（补全不活跃时）切换 Plan/Act。模态内子类（ModalTextArea）不继承提交拦截。"""

    BINDINGS = [
        *PasteTextArea.BINDINGS,
        # #08 Plan/Act：输入框聚焦时 Tab 切换模式（widget 级绑定先于 Screen 的
        # focus_next；补全活跃时由 app.on_key 先行拦截，仍为接受建议）。
        Binding("tab", "app.toggle_mode", "Plan/Act", show=False),
        Binding("shift+tab", "app.toggle_mode_reverse", "Plan/Act 反向", show=False),
        # tui-ux13：Shift+Enter 框内换行；Ctrl+J 为常绑退路
        #（ConPTY 对 shift 修饰键透传不保证，ctrl+j 退路在案）。
        Binding("shift+enter", "newline", "换行", show=False),
        # Alt+Enter：另一常见换行习惯。终端层限制：git bash(mintty)/conhost
        # 将 Alt+Enter 拦截为终端级全屏切换快捷键（事件被终端吃掉、应用层
        # 无法覆盖）；Windows Terminal 等透传 alt 的终端有效；ctrl+j 常绑
        # 退路始终可用（真实终端交付需用户实测）。
        Binding("alt+enter", "newline", "换行(alt 习惯)", show=False),
        Binding("ctrl+j", "newline", "换行(退路)", show=False),
    ]

    def action_newline(self) -> None:
        result = self._replace_via_keyboard("\n", *self.selection)
        if result:
            self.move_cursor(result.end_location)
            self.post_message(JarvisTextChanged(self))

    async def on_event(self, event: events.Event) -> None:
        # Textual 8.x：Key.key 为合成串（"enter" / "shift+enter" / "alt+enter" / "ctrl+j"），
        # 8.2.8 无 Key.modifiers 属性——裸 Enter 即 key == "enter"（修饰版 key 名不同）。
        if isinstance(event, events.Key) and event.key == "enter":
            # 裸 Enter 提交（shift/alt 版 key 名不同，不在此拦截，放行给绑定链）
            event.stop()
            event.prevent_default()
            self.post_message(JarvisSubmitted(self.text, source=self.id or "input"))
            return
        await super().on_event(event)


class PermissionModal(ModalScreen):
    """HITL 审批覆盖层（对标 opencode permission dialog）。

    四按钮：放行(a) / 始终允许(s) / 拒绝(d) / 编辑参数(e)；#378 并发审批队列：
    同类低风险（只读 execute）且本批 ≥2 张 eligible 卡时追加第五按钮
    「本批全部允许一次」(b)——内核只批 eligible 卡，写/删/危险命令不入批。
    队列上下文（queue_pos/queue_total/batch_n）与子代理来源标记（requester）
    由调用方注入；缺省 0/None = 旧版四按钮形态（单代理路径不变，AC4）。
    dismiss 结果: dict{"decision": "approve"|"reject"|"always_approve"|"edit"
    |"approve_batch", "message": str?, "edited": {name, args}?}；
    "cancel" 表示放弃本轮。
    """
    # tui-ux8：默认焦点落在「放行」（Screen.AUTO_FOCUS 覆盖 App 的 "*"，
    # 否则 Modal 激活时焦点落 DOM 首个可聚焦部件 #perm_box，Enter 无绑定）
    AUTO_FOCUS: ClassVar[str] = "#btn_approve"

    BINDINGS = [
        Binding("a", "choose('approve')", "放行", show=False),
        Binding("s", "always", "始终允许", show=False),
        Binding("d", "choose('reject')", "拒绝", show=False),
        Binding("e", "edit_params", "编辑参数", show=False),
        Binding("b", "choose('approve_batch')", "本批全部允许", show=False),
        Binding("escape", "choose('cancel')", "放弃", show=False),
    ]

    CSS = """
    PermissionModal {
        align: center middle;
        background: $surface;
    }
    #perm_box {
        width: 80%;
        height: auto;
        max-height: 60%;
        border: thick $primary;
        background: $panel;
        padding: 1 2;
    }
    #perm_tool {
        color: $accent;
        text-style: bold;
    }
    #perm_path {
        color: $text-muted;
    }

    #perm_note {
        color: $text-muted;
        margin-top: 1;
    }
    #perm_queue {
        color: $text-muted;
        text-style: bold;
    }
    #perm_source {
        color: $warning;
    }
    #perm_preview {
        height: auto;
        max-height: 14;
        overflow-y: auto;
        border: round $surface;
        background: $surface;
        margin: 1 0;
        padding: 0 1;
    }
    #perm_buttons {
        height: auto;
        width: 80%;
        margin-top: 1;
        align-horizontal: center;
    }
    """

    def __init__(
        self,
        inv: commands.ToolInvocation,
        *,
        vault_path: Path | None = None,
        workspace_root: Path | None = None,
        on_lost: Callable[[], None] | None = None,
        note: str | None = None,
        override: bool = False,
        proxy_mark: bool = False,
        pattern_hint: str | None = None,
        pattern_tool: str | None = None,
        queue_pos: int = 0,
        queue_total: int = 0,
        batch_n: int = 0,
    ):
        super().__init__()
        self.inv = inv
        # #52/#54: 本卡片为 /proxy 模式下 N 档回落的 [代批] 审批（标题行标注）
        self.proxy_mark = proxy_mark
        self.vault_path = vault_path
        self.workspace_root = workspace_root
        self.path_label = "Command:" if inv.name == "execute" else "Path:"
        # #20: proxy-review 回落注记（最近裁决 outcome=ask 时给弹窗的说明；None 不显示）
        self.note = note
        # #21: 一次性覆盖（模型 deny + 尚有余量：「放行」按钮改标「一次性覆盖」）
        self.override = override
        # #362: 模式学习建议（None = 不可建议：危险前缀/项目外路径 → 隐藏「始终允许」档）
        self.pattern_hint = pattern_hint
        self.pattern_tool = pattern_tool or inv.name
        # #378: 并发审批队列上下文（位置标记 k/N + 批量按钮显隐；缺省 = 旧版形态）
        self.queue_pos = queue_pos
        self.queue_total = queue_total
        self.batch_n = batch_n
        # issue-10：弹窗经异常路径销毁（Textual 丢弃 result callback）时的兜底回调
        self._on_lost = on_lost
        self._settled = False

    def dismiss(self, result: object | None = None):
        """任何正常 dismiss 先置 _settled；on_unmount 兜底凭此恰好触发一次。"""
        self._settled = True
        return super().dismiss(result)

    def on_unmount(self, event: events.Unmount) -> None:
        """issue-10：弹窗销毁兜底。

        Textual 8.2.8 中 Screen.dismiss() 同步触发 result callback，但
        App.pop_screen()/switch_screen()/Widget.remove() 等异常路径只丢弃
        回调、从不触发 → 等待方 _wait_modal_dismiss 的 done.wait() 永久挂起。
        卸载时若本次会话从未正常 dismiss（_settled=False），恰好触发一次
        on_lost（等待方以 None 认领，回合安全放弃）；正常路径 _settled 已置位，
        不二次触发。
        """
        if not self._settled and self._on_lost is not None:
            self._settled = True
            self._on_lost()

    def compose(self) -> ComposeResult:
        # 崩溃.txt 根因：工具参数/diff 是不可信文本，Label/Static 默认 markup=True
        # 会把含 [ ' = 的命令/ diff 当 Rich markup 解析（MarkupError / 静默截断）。
        with VerticalScroll(id="perm_box", can_focus=False):
            # #378: 队列位置标记（并发审批排队呈现：第 k/N 张；无队列上下文不显示）
            if self.queue_total >= 1:
                yield Label(
                    f"审批请求 {self.queue_pos}/{self.queue_total}",
                    id="perm_queue",
                    markup=False,
                )
            # #378: 来源标记——子代理审批显示请求方（名称 + 任务 + worktree 绑定）；
            # 主线审批无 requester 不显示。不可信文本一律 markup=False 纯文本通道。
            req = getattr(self.inv, "requester", None)
            if req:
                yield Label(self._source_line(req), id="perm_source", markup=False)
            yield Label(f"Tool: {self.inv.name}{' [代批]' if self.proxy_mark else ''}", id="perm_tool", markup=False)
            # #319/§4.2 path 角色：文件工具路径 = 受控提取点（结构化字段）→ magenta
            # （path_markup 内已 escape）；execute 的「Command:」是命令文本非路径，
            # 保持纯文本通道（崩溃.txt markup=False 定案不动）。
            if self.path_label == "Path:" and self.inv.path:
                yield Label(f"{self.path_label} {path_markup(self.inv.path)}", id="perm_path")
            else:
                yield Label(f"{self.path_label} {self.inv.path}", id="perm_path", markup=False)
            if self.note:
                yield Label(self.note, id="perm_note", markup=False)
            preview = permission_preview(
                self.inv,
                vault_path=self.vault_path,
                workspace_root=self.workspace_root,
            )
            yield Static(preview, id="perm_preview", markup=False)
            if self.pattern_hint:
                # #362: 模式学习建议行（无建议时「始终允许」按钮禁用，见按钮行）
                yield Label(
                    f"始终允许将保存模式: {self.pattern_hint}",
                    id="perm_pattern_hint",
                    markup=False,
                )
        with Horizontal(id="perm_buttons"):
            yield Button("一次性覆盖" if self.override else "放行", id="btn_approve", variant="success")
            # #362: 无模式建议（危险前缀/项目外路径）→ 按钮保留但禁用
            # （按钮行 4 个稳定 = 焦点/布局契约不变；「无档可点」= 不可学习）。
            # 子代理审批（requester）例外：恒可点，走旧前缀/整工具流（不学模式）。
            yield Button(
                "始终允许",
                id="btn_always",
                variant="primary",
                disabled=not self.pattern_hint and not self._is_subagent(),
            )
            yield Button("拒绝", id="btn_reject", variant="error")
            yield Button("编辑参数", id="btn_edit", variant="default")
            # #378: 批量允许按钮——仅当本卡 eligible 且本批 ≥2 张 eligible 卡时
            # 出现（第五按钮条件渲染；缺省路径按钮行 4 个不变，AC4）
            if self._batch_ok():
                yield Button(
                    f"本批全部允许 ({self.batch_n})",
                    id="btn_batch",
                    variant="warning",
                )

    def _source_line(self, req: dict) -> str:
        """#378: 子代理来源标记行（名称 + 任务描述 + worktree 绑定）。"""
        name = str(req.get("subagent_name") or "子代理")
        desc = str(req.get("task_desc") or "")
        wt = str(req.get("worktree") or "")
        line = f"来源: 子代理 {name}"
        if desc:
            line += f"（{desc}）"
        if wt:
            line += f" @ {wt}"
        return line

    def _batch_ok(self) -> bool:
        """#378: 批量按钮显隐 + b 键守卫——本卡 eligible 且本批 ≥2 张 eligible。"""
        if self.batch_n < 2:
            return False
        from src.approval_queue import is_batch_eligible

        return is_batch_eligible(self.inv)

    def _is_subagent(self) -> bool:
        """#362 合规边界：requester 非空 = 子代理审批（subagent_hitl 挂起链）。"""
        return bool(getattr(self.inv, "requester", None))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn_approve":
            self.dismiss({"decision": "approve"})
        elif event.button.id == "btn_always":
            self.action_always()
        elif event.button.id == "btn_reject":
            self.dismiss({"decision": "reject"})
        elif event.button.id == "btn_edit":
            self.action_edit_params()
        elif event.button.id == "btn_batch":
            # #378: 按钮仅在 _batch_ok() 时渲染；此处复核（防御焦点/键路径绕过）
            if self._batch_ok():
                self.dismiss({"decision": "approve_batch"})

    def action_edit_params(self) -> None:
        def got_edited(result) -> None:
            if result is not None:
                self.dismiss({"decision": "edit", "edited": result})

        self.app.push_screen(
            EditParamsModal(
                self.inv.args,
                tool_name=self.inv.name,
                path=self.inv.path,
            ),
            got_edited,
        )

    def action_choose(self, decision: str) -> None:
        if decision == "approve_batch" and not self._batch_ok():
            # #378: b 键守卫——非 eligible 卡/本批不足 2 张时提示并留在审批 Modal
            # （内核也有防御：非 eligible 的 approve_batch 按单次放行处理）
            self.app.notify("当前审批不可批量允许（仅只读 execute 且本批 ≥2 张可入批）")
            return
        self.dismiss({"decision": decision})

    def action_always(self) -> None:
        """#362 始终允许：展示模式建议（可改窄）→ 确认后 dismiss {"decision": "always_approve", "pattern"}。

        无建议（危险前缀/项目外路径/不可学习工具）→ 提示并留在审批 Modal；
        文件工具不再直接整工具放行（旧行为），与 execute 同走模式确认流。
        子代理审批（requester）→ #362 合规边界：不学模式，走旧语义
        （execute=PrefixModal 前缀可编辑 / 文件工具=整工具，#362 前行为逐字保留）。
        """
        if self._is_subagent():
            self._legacy_always()
            return
        from src.approval_patterns import validate_pattern_edit
        from src.tool_call import arg_value

        if not self.pattern_hint:
            self.app.notify("该调用无法生成放行模式（危险命令或路径越界），仅可单次放行/拒绝")
            return
        tool = self.pattern_tool
        original = (
            arg_value(self.inv.args or {}, "command", "cmd")
            if tool == "execute"
            else arg_value(self.inv.args or {}, "file_path", "path", "pattern", "command")
        )

        def got(pattern) -> None:
            if not pattern:
                return  # 取消：留在审批 Modal
            pat = pattern.strip()
            if pat == "*":
                # #362 打磨（裁定 1）：「全」= 整工具旧逃生门——决策形状镜像
                # CLI（_cli_read_pattern "全"→"*"）与 GUI（_confirm_pattern）：
                # {"decision": "always_approve", "prefix": "*"}（整工具 allow）。
                self.dismiss({"decision": "always_approve", "prefix": "*"})
                return
            if not validate_pattern_edit(tool, pat, str(original or "")):
                self.app.notify("模式必须覆盖本次调用（只能改窄，不能改宽）；已留在审批弹窗")
                return
            self.dismiss({"decision": "always_approve", "pattern": pat})

        self.app.push_screen(PatternModal(self.pattern_hint, tool), got)

    def _legacy_always(self) -> None:
        """旧「永久放行」语义（#362 前行为，子代理审批专用）：
        execute → PrefixModal（前缀可编辑）；文件工具 → 整工具放行。"""
        from src.permissions import extract_command_prefix
        from src.tool_call import command

        if self.inv.name != "execute":
            self.dismiss({"decision": "always_approve"})
            return
        default = extract_command_prefix(command(self.inv.args or {}))

        def got(prefix) -> None:
            if not prefix:
                return  # 取消：留在审批 Modal
            self.dismiss({"decision": "always_approve", "prefix": prefix})

        self.app.push_screen(PrefixModal(default), got)


class GoalChangeModal(ModalScreen):
    """#34: /goal 变更非终态在途目标的确认弹窗：保留当前目标（默认焦点，fail-safe）/ 变更目标。

    dismiss 结果: True = 变更（路由 #29 /goal edit seam 原地变更）；False = 保留（旧目标不动）。
    布局遵循 Modal 规约（tui-ux10）；默认焦点 = 保留（tui-ux8 焦点契约 + fail-safe）。
    """

    AUTO_FOCUS: ClassVar[str] = "#btn_keep"

    BINDINGS = [
        Binding("k", "choose_keep", "保留目标", show=False),
        Binding("c", "choose_change", "变更目标", show=False),
        Binding("escape", "choose_keep", "保留", show=False),
    ]

    CSS = """
    GoalChangeModal {
        align: center middle;
        background: $surface;
    }
    #goal_box {
        width: 80%;
        height: auto;
        max-height: 70%;
        overflow-y: auto;
        border: thick $accent;
        background: $panel;
        padding: 1 2;
    }
    #goal_title {
        color: $accent;
        text-style: bold;
    }
    #goal_buttons {
        height: auto;
        width: 80%;
        margin-top: 1;
        align-horizontal: center;
    }
    """

    def __init__(
        self,
        old_objective: str,
        new_objective: str,
        *,
        on_lost: Callable[[], None] | None = None,
    ):
        super().__init__()
        self.old_objective = old_objective
        self.new_objective = new_objective
        # issue-10：弹窗经异常路径销毁（Textual 丢弃 result callback）时的兜底回调
        self._on_lost = on_lost
        self._settled = False

    def dismiss(self, result: object | None = None):
        """任何正常 dismiss 先置 _settled；on_unmount 兜底凭此恰好触发一次。"""
        self._settled = True
        return super().dismiss(result)

    def on_unmount(self, event: events.Unmount) -> None:
        """issue-10：弹窗销毁兜底，on_lost 恰好触发一次（正常路径不二次触发）。"""
        if not self._settled and self._on_lost is not None:
            self._settled = True
            self._on_lost()

    def compose(self) -> ComposeResult:
        # objective 是用户输入（不可信文本）：Label markup=False 避免 [ ' = 被 Rich 解析
        with VerticalScroll(id="goal_box", can_focus=False):
            yield Label("变更在途目标？", id="goal_title", markup=False)
            yield Label(f"当前目标: {self.old_objective}", id="goal_old", markup=False)
            yield Label(f"新目标: {self.new_objective}", id="goal_new", markup=False)
            yield Label(
                "变更 = /goal edit 原地变更（状态与剩余回合保留）；保留 = 继续当前目标",
                id="goal_hint",
                markup=False,
            )
        with Horizontal(id="goal_buttons"):
            yield Button("保留当前目标", id="btn_keep", variant="primary")
            yield Button("变更目标", id="btn_change", variant="default")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn_change":
            self.action_choose_change()
        else:
            self.action_choose_keep()

    def action_choose_keep(self) -> None:
        self.dismiss(False)

    def action_choose_change(self) -> None:
        self.dismiss(True)


class PrefixModal(ModalScreen):
    """execute 永久放行前缀确认（工单 04）：预填提取出的命令前缀，可编辑。

    确认后 dismiss(prefix 字符串)；取消/Esc dismiss(None) → 调用方留在审批 Modal。
    布局遵循 Modal 规约（工单 01）。
    """

    BINDINGS = [Binding("escape", "cancel", "取消")]

    AUTO_FOCUS: ClassVar[str] = "#prefix_input"

    CSS = """
    PrefixModal {
        align: center middle;
        background: $surface;
    }
    #prefix_box {
        width: 80%;
        height: auto;
        max-height: 60%;
        border: thick $primary;
        background: $panel;
        padding: 1 2;
    }
    #prefix_title {
        color: $accent;
        text-style: bold;
    }
    #prefix_hint {
        color: $text-muted;
    }
    #prefix_input {
        width: 100%;
        height: 2;
        margin: 1 0;
    }
    #prefix_buttons {
        height: auto;
        width: 80%;
        margin-top: 1;
        align-horizontal: center;
    }
    """

    def __init__(self, default_prefix: str):
        super().__init__()
        self.default_prefix = default_prefix or "*"

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="prefix_box", can_focus=False):
            yield Label("永久放行（按命令前缀）", id="prefix_title")
            yield Label(f'将写回 jarvis.json: "{self.default_prefix} *": allow', id="prefix_hint")
            yield Input(self.default_prefix, id="prefix_input", select_on_focus=False)
        with Horizontal(id="prefix_buttons"):
            yield Button("确认", id="btn_prefix_ok", variant="primary")
            yield Button("取消", id="btn_prefix_cancel", variant="default")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn_prefix_cancel":
            self.dismiss(None)
            return
        val = self.query_one("#prefix_input", Input).value.strip()
        self.dismiss(val or None)

    def action_cancel(self) -> None:
        self.dismiss(None)


# ---------------------------------------------------------------------------
# #356: 结构化提问（question 工具）——逐题向导 modal + worker↔UI 桥载体
# ---------------------------------------------------------------------------

_QUESTION_ROW_POOL = question_tool.MAX_OPTIONS + 2  # 选项(≤5) + 「自己输入」 + 多选「确认」


@dataclass
class _QuestionSession:
    """#356: 一次提问的 worker↔UI 桥载体（题组 / 归属 thread / 裁决 / 结果）。

    worker 线程（工具调用侧）阻塞在 done.wait()；UI 线程经 modal 裁决写
    result 后 done.set()；exit（on_unmount）/Esc#2 唤醒同样走 done.set()
    （裁决=cancelled）。tid 用于 Esc#2 按线程定界唤醒（不连坐 YOLO 后台）。
    """

    questions: list
    tid: str = ""
    modal: object | None = None
    result: object | None = None
    done: threading.Event = field(default_factory=threading.Event)


class QuestionModal(ModalScreen):
    """#356: 结构化提问向导（对标 OpenCode question 工具）——逐题展示。

    行 = 选项（带 description）+「自己输入」（+ 多选「确认」行）。
    ↑↓ 移动、数字/回车 作用：单选当场作答；多选数字切换勾选后到「确认」行
    提交；「自己输入」→ 回车自由文本（原样带回）。Esc 取消整组提问。
    dismiss 结果: QuestionOutcome(cancelled=True | answers=与 questions 一一对应，
    多选以「、」连接)。布局遵循 Modal 规约（工单 01）；issue-10 on_lost 兜底
    （异常路径销毁 → 按 cancelled 认领，等待方永不挂起）。
    """

    AUTO_FOCUS: ClassVar[str] = "#q_row_0"

    BINDINGS = [
        Binding("up", "move(-1)", show=False),
        Binding("down", "move(1)", show=False),
        Binding("enter", "activate", show=False),
        Binding("escape", "cancel", show=False),
        *[Binding(str(n), f"pick({n - 1})", show=False) for n in range(1, 10)],
    ]

    CSS = """
    QuestionModal {
        align: center middle;
        background: $surface;
    }
    #q_box {
        width: 80%;
        height: auto;
        max-height: 70%;
        border: thick $primary;
        background: $panel;
        padding: 1 2;
    }
    #q_progress {
        color: $text-muted;
        height: auto;
    }
    #q_title {
        color: $accent;
        text-style: bold;
        height: auto;
        margin-bottom: 1;
    }
    .q_row {
        height: auto;
        width: 100%;
        padding: 0 1;
    }
    .q_row.-cursor {
        background: $boost;
        text-style: bold;
    }
    #q_input {
        width: 100%;
        height: auto;
        margin: 1 0;
        display: none;
    }
    #q_hint {
        color: $text-muted;
        height: auto;
        margin-top: 1;
    }
    """

    def __init__(self, questions: list, *, on_lost: Callable[[], None] | None = None):
        super().__init__()
        self.questions = questions
        self._index = 0
        self._answers: list[str] = []
        self._cursor = 0
        self._selected: set[int] = set()  # 多选已勾选选项下标
        self._free: list[str] = []  # 多选自由文本补充项（原样带回）
        self._input_active = False
        # issue-10：弹窗经异常路径销毁（Textual 丢弃 result callback）时的兜底回调
        self._on_lost = on_lost
        self._settled = False

    def dismiss(self, result: object | None = None):
        """任何正常 dismiss 先置 _settled；on_unmount 兜底凭此恰好触发一次。"""
        self._settled = True
        return super().dismiss(result)

    def on_unmount(self, event: events.Unmount) -> None:
        """issue-10：弹窗销毁兜底，on_lost 恰好触发一次（正常路径不二次触发）。"""
        if not self._settled and self._on_lost is not None:
            self._settled = True
            self._on_lost()

    def compose(self) -> ComposeResult:
        # 问题/选项/自由文本均为不可信文本：Label markup=False（崩溃.txt 纪律）
        with VerticalScroll(id="q_box", can_focus=False):
            yield Label("", id="q_progress", markup=False)
            yield Label("", id="q_title", markup=False)
            with Vertical(id="q_rows"):
                for i in range(_QUESTION_ROW_POOL):
                    row = Label("", id=f"q_row_{i}", markup=False)
                    row.can_focus = True  # 游标行=焦点行：数字/回车/方向键自 Label 冒泡至 modal 绑定
                    row.add_class("q_row")
                    yield row
            yield Input("", id="q_input", select_on_focus=False)
            yield Label("↑↓ 移动 · 数字/回车 选择 · Esc 取消整组提问", id="q_hint", markup=False)

    def on_mount(self) -> None:
        self._render_question()

    # -- 只读视图 ---------------------------------------------------------

    @property
    def _q(self) -> dict:
        return self.questions[self._index]

    @property
    def _options(self) -> list[dict]:
        return [o for o in self._q.get("options", []) if isinstance(o, dict)]

    @property
    def _multiple(self) -> bool:
        return bool(self._q.get("multiple", False))

    def _row_labels(self) -> list[str]:
        """当前题的行文本：选项(+description) → 自己输入 → (多选) 确认（已选 N 项）。"""
        rows = []
        for opt in self._options:
            label = str(opt.get("label", ""))
            desc = str(opt.get("description", "") or "")
            rows.append(f"{label} — {desc}" if desc else label)
        rows.append(question_tool.FREE_TEXT_LABEL)
        if self._multiple:
            rows.append(f"确认（已选 {len(self._selected) + len(self._free)} 项）")
        return rows

    # -- 渲染 -------------------------------------------------------------

    def _render_question(self) -> None:
        self.query_one("#q_progress", Label).update(
            f"问题 {self._index + 1}/{len(self.questions)}"
        )
        self.query_one("#q_title", Label).update(str(self._q.get("question", "")))
        self._render_rows()

    def _render_rows(self) -> None:
        rows = self._row_labels()
        for i in range(_QUESTION_ROW_POOL):
            row = self.query_one(f"#q_row_{i}", Label)
            if i < len(rows):
                row.styles.display = "block"
                tick = "[✓] " if (self._multiple and i in self._selected) else ""
                marker = "❯ " if i == self._cursor else "  "
                row.update(f"{marker}{tick}{rows[i]}")
                row.set_class(i == self._cursor, "-cursor")
            else:
                row.styles.display = "none"
                row.remove_class("-cursor")

    def _focus_cursor(self) -> None:
        self.query_one(f"#q_row_{self._cursor}", Label).focus()

    # -- 动作 -------------------------------------------------------------

    def action_move(self, delta: int) -> None:
        if self._input_active:
            return
        n = len(self._row_labels())
        self._cursor = (self._cursor + delta) % n
        self._render_rows()
        self._focus_cursor()

    def action_pick(self, n: int) -> None:
        """数字键：光标移到第 n 行并立即作用（单选=当场作答）。"""
        if self._input_active:
            return
        rows = self._row_labels()
        if 0 <= n < len(rows):
            self._cursor = n
            self._render_rows()
            self._focus_cursor()  # 焦点随游标（焦点环与 -cursor 高亮一致）
            self._activate_row(n)

    def action_activate(self) -> None:
        if self._input_active:
            return
        self._activate_row(self._cursor)

    def action_cancel(self) -> None:
        self.dismiss(question_tool.QuestionOutcome(cancelled=True))

    def _activate_row(self, i: int) -> None:
        n_opts = len(self._options)
        if i < n_opts:
            if self._multiple:
                if i in self._selected:
                    self._selected.discard(i)
                else:
                    self._selected.add(i)
                self._render_rows()
            else:
                self._answers.append(str(self._options[i].get("label", "")))
                self._advance()
        elif i == n_opts:
            self._open_input()
        else:  # 多选确认行
            self._confirm_multi()

    def _open_input(self) -> None:
        self._input_active = True
        inp = self.query_one("#q_input", Input)
        inp.styles.display = "block"
        inp.value = ""
        inp.focus()

    def _close_input(self) -> None:
        self._input_active = False
        self.query_one("#q_input", Input).styles.display = "none"

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if not self._input_active:
            return
        text = event.value
        if not text.strip():
            # 空输入：回到行选择（不产生空答案）
            self._close_input()
            self._focus_cursor()
            return
        if self._multiple:
            self._free.append(text)  # 自由文本原样带回（多选视为一项补充）
            self._close_input()
            self._render_rows()  # 「确认（已选 N 项）」计数刷新
            self._focus_cursor()
        else:
            self._close_input()
            self._answers.append(text)  # 自由文本原样带回
            self._advance()

    def _confirm_multi(self) -> None:
        if not self._selected and not self._free:
            self.notify("多选题请至少勾选一项（或自己输入）", timeout=3)
            return
        labels = [str(self._options[i].get("label", "")) for i in sorted(self._selected)]
        labels.extend(self._free)
        self._answers.append("、".join(labels))
        self._advance()

    def _advance(self) -> None:
        """一题落定：进下一题（重建行）或 dismiss 交回整组答案。"""
        self._close_input()
        if self._index + 1 < len(self.questions):
            self._index += 1
            self._cursor = 0
            self._selected = set()
            self._free = []
            self._render_question()
            self._focus_cursor()
        else:
            self.dismiss(question_tool.QuestionOutcome(answers=list(self._answers)))


class PatternModal(ModalScreen):
    """#362 始终允许的模式确认：预填系统生成的建议模式，可编辑（只能改窄）。

    确认后 dismiss(模式字符串)；输入「全」dismiss("*") 哨兵（#362 打磨裁定 1，
    整工具旧逃生门，调用方映射 prefix="*" 决策）；取消/Esc dismiss(None) →
    调用方留在审批 Modal。取代旧 PrefixModal 的「前缀」编辑面（旧类保留兼容
    既有调用/测试，PermissionModal 不再使用）。布局遵循 Modal 规约（工单 01）。
    """

    BINDINGS = [Binding("escape", "cancel", "取消")]

    AUTO_FOCUS: ClassVar[str] = "#pattern_input"

    CSS = """
    PatternModal {
        align: center middle;
        background: $surface;
    }
    #pattern_box {
        width: 80%;
        height: auto;
        max-height: 60%;
        border: thick $primary;
        background: $panel;
        padding: 1 2;
    }
    #pattern_title {
        color: $accent;
        text-style: bold;
    }
    #pattern_hint {
        color: $text-muted;
    }
    #pattern_input {
        width: 100%;
        height: 2;
        margin: 1 0;
    }
    #pattern_buttons {
        height: auto;
        width: 80%;
        margin-top: 1;
        align-horizontal: center;
    }
    """

    def __init__(self, suggested: str, tool: str = ""):
        super().__init__()
        self.suggested = (suggested or "").strip()
        self.tool = tool

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="pattern_box", can_focus=False):
            yield Label("始终允许（模式学习）", id="pattern_title")
            yield Label(
                f"将写回 jarvis.json: \"{self.suggested}\": allow"
                "（可改窄，不可改宽；输入「全」= 整工具）",
                id="pattern_hint",
                markup=False,
            )
            yield Input(self.suggested, id="pattern_input", select_on_focus=False)
        with Horizontal(id="pattern_buttons"):
            yield Button("确认", id="btn_pattern_ok", variant="primary")
            yield Button("取消", id="btn_pattern_cancel", variant="default")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn_pattern_cancel":
            self.dismiss(None)
            return
        val = self.query_one("#pattern_input", Input).value.strip()
        if val == "全":
            # #362 打磨（裁定 1）：「全」= 整工具旧逃生门（镜像 CLI/GUI 语义，
            # dismiss "*" 哨兵；调用方 PermissionModal 映射 prefix="*" 决策形状）
            self.dismiss("*")
            return
        self.dismiss(val or None)

    def action_cancel(self) -> None:
        self.dismiss(None)


def modal_edit_result(args: dict, values: dict) -> dict:
    """纯函数：把编辑框当前值折成「确认」结果。

    tui-ux10：全空白（含多行空白）→ 回落原值；非空白 → 原样使用
    （不 strip，保留多行尾换行）。旧「.strip() or 原值」是其子集。
    """
    out: dict = {}
    for k in args:
        text = str(values.get(k, ""))
        out[k] = text if text.strip() else args[k]
    return out


def _param_display(v, limit: int = 500) -> str:
    """参数原文的只读展示：超长截断 + 尾注（「看得见改」的展示行）。"""
    s = str(v)
    if len(s) > limit:
        return s[:limit] + f"…（截断，共 {len(s)} 字符）"
    return s


class ModalTextArea(PasteTextArea):
    """模态内多行参数编辑框（tui-ux10）：结构消解 Input 的灰选态。

    Input select_on_focus=True 默认聚焦即全文选中（灰选区）+ 首键整值
    替换（用户「点就变灰、打字不显示」症状的统一根因）；TextArea 无
    select_on_focus——点击聚焦 = 光标就位、无选区（F7 显式全选）；
    原生 Enter 插 \n（多行通道）。theme 参数省略（8.2.8 仅 5 个内置
    主题，"text" 会抛 ThemeDoesNotExist）。

    tui-ux10 工单 02：OS 剪贴板粘贴通道——Textual 原生 action_paste 只读
    app.clipboard（app 内复制内容）；终端协议下外部复制的文本永远粘不进
    （同主输入框病灶）。覆盖 action_paste：worker 线程先读 OS 剪贴板
    （3s 超时不冻 UI），空则回落 app.clipboard；写回走与原生粘贴同路
    _replace_via_keyboard + move_cursor（尊重选区、读只读态自守）。
    """

    def action_paste(self) -> None:
        self.run_worker(self._paste_from_os, thread=True, exclusive=True)

    def _paste_from_os(self) -> None:
        # 与主输入框同序：OS 文本 → OS 图片 → app 剪贴板。
        # 图片独占剪贴板时不回落 app 剪贴板（旧对话文字粘进参数编辑框
        # 比空值更具误导性），只提示图片无法进入参数框。
        text = read_os_clipboard()
        if text:
            self.app.call_from_thread(self._apply_paste, text)
            return
        if try_copy_clipboard_image():
            self.app.call_from_thread(
                self.app.notify, "剪贴板中是图片，无法粘贴到参数编辑框"
            )
            return
        fallback = self.app.clipboard or ""
        if fallback:
            self.app.call_from_thread(self._apply_paste, fallback)

class EditParamsModal(ModalScreen):
    """编辑工具参数（从权限审批进入）：逐 key 两行——原文只读展示（Label）+
    多行编辑框（ModalTextArea）；空白留空回落原值。

    布局遵循 Modal 规约（工单 01）：内容容器 80%/max 60% + 按钮行固定模态
    底部（modal_screen 尾部 → 永远可见）。tui-ux10：灰选态结构消解
    （TextArea 无 select_on_focus，点击聚焦 = 光标就位）；多行值可编辑
    （原生 Enter 插 \n）；id 索引化 `#param_{idx}`（key 含 `.`/`-` 做 CSS
    id 即坏选择器）。
    """

    BINDINGS = [
        Binding("escape", "cancel", "取消"),
        # ctrl+shift+enter 屏级退路（工单 02）：焦点编辑框插换行（原生
        # enter 为主通道，ConPTY shift 透传不保证）
        Binding("ctrl+shift+enter", "newline", "换行(退路)", show=False),
    ]

    CSS = """
    EditParamsModal {
        align: center middle;
        background: $surface;
    }
    #edit_box {
        width: 80%;
        height: auto;
        max-height: 60%;
        border: thick $primary;
        background: $panel;
        padding: 1 2;
    }
    #edit_title {
        color: $accent;
        text-style: bold;
    }
    #edit_path {
        color: $text-muted;
    }
    #edit_box > .param_show {
        margin: 1 0 0 0;
    }
    #edit_box > .param_edit {
        height: 5;
        margin: 0 0 1 0;
    }
    #edit_buttons {
        height: auto;
        width: 80%;
        margin-top: 1;
        align-horizontal: center;
    }
    """

    def __init__(self, args: dict, *, tool_name: str | None = None, path: str | None = None):
        super().__init__()
        self.args = dict(args or {})
        self.tool_name = tool_name
        self.path = path
        # 索引化 id：key 不做 CSS id（key 可能含 `.`/`-` 等坏选择器字符）
        self._key_idx = {k: i for i, k in enumerate(self.args)}
        # tui-ux8 同族病灶：显式默认聚焦首个编辑框；空 args 回落 #btn_ok。
        self.AUTO_FOCUS = "#param_0" if self.args else "#btn_ok"

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="edit_box", can_focus=False):
            if self.tool_name:
                yield Label(f"编辑参数 · {self.tool_name}", id="edit_title", markup=False)
            else:
                yield Label("编辑参数（留空使用原值）", id="edit_title")
            if self.path:
                yield Label(f"目标: {self.path}", id="edit_path", markup=False)
            for k, v in self.args.items():
                # 看得见改：Label 行展示原文（超长截断 + 尾注）
                yield Label(f"{k} = {_param_display(v)}", classes="param_show", markup=False)
                yield ModalTextArea(
                    str(v),
                    placeholder=k,
                    id=f"param_{self._key_idx[k]}",
                    classes="param_edit",
                )
        with Horizontal(id="edit_buttons"):
            yield Button("确认", id="btn_ok", variant="primary")
            yield Button("取消", id="btn_cancel", variant="default")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn_cancel":
            self.dismiss(None)
            return
        values = {
            k: self.query_one(f"#param_{self._key_idx[k]}", ModalTextArea).text
            for k in self.args
        }
        self.dismiss(modal_edit_result(self.args, values))

    def action_cancel(self) -> None:
        self.dismiss(None)


    def action_newline(self) -> None:
        """ctrl+shift+enter 屏级退路（工单 02）：焦点编辑框插入 \n。

        TextArea 原生 enter 是多行主通道；ConPTY shift 修饰键透传不保证
        （与主输入框 Ctrl+J 退路键同款理由）。"""
        focused = self.app.focused
        if isinstance(focused, ModalTextArea):
            focused.insert("\n")


class CopyPickerModal(ModalScreen):
    """复制内容选择器（#01）：最近 AI 回复 / 最近代码块 / 整段会话。

    Enter 确认复制（走 app 的级联剪贴板写入），Esc 关闭。
    """

    BINDINGS = [
        Binding("escape", "cancel", "取消"),
    ]

    DEFAULT_CSS = """
    CopyPickerModal {
        align: center middle;
        background: $surface;
    }

    #copy_picker {
        width: 52;
        height: auto;
        border: thick $primary;
        background: $panel;
        padding: 1 2;
    }

    #copy_picker_title {
        color: $accent;
        text-style: bold;
    }

    #copy_list {
        height: 6;
        border: round $surface;
        background: $surface;
    }
    """

    def __init__(self, app: "JarvisApp") -> None:
        super().__init__()
        self._app = app

    def compose(self) -> ComposeResult:
        with Static(id="copy_picker"):
            yield Label("复制到剪贴板（↑↓ 选择，Enter 确认）", id="copy_picker_title")
            yield OptionList(id="copy_list")

    def on_mount(self) -> None:
        listing = self.query_one("#copy_list", OptionList)
        listing.add_options(
            [
                Option("最近 AI 回复", id="ai"),
                Option("最近代码块", id="code"),
                Option("整段会话", id="session"),
            ]
        )
        listing.highlighted = 0
        listing.focus()

    def action_cancel(self) -> None:
        """Esc 关闭（Textual 8.x 已移除 Screen.cancel 内置动作，需自行定义）。"""
        self.dismiss()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        text = self._pick_text(str(event.option.id))
        self.dismiss()
        if text.strip():
            self._app._copy_to_clipboard(text, "已复制到剪贴板")
        else:
            self._app.notify("没有可复制的内容", timeout=2)

    def _pick_text(self, kind: str) -> str:
        agent = self._app.agent
        if agent is None:
            return ""
        thread_id = self._app.thread_id
        if kind == "ai":
            return commands.last_ai_text(agent, thread_id, limit=100000)
        if kind == "code":
            return commands.last_code_block(
                commands.last_ai_text(agent, thread_id, limit=100000)
            )
        if kind == "session":
            return commands.render_session_text(agent, thread_id)
        return ""


class ReportModal(ModalScreen):
    """tui-ux21: /doctor 长诊断报告可滚动模态。

    根因：报告整份写进 #messages（CopyableRichLog）时，贴底逻辑把报告上半截
    顶出视区，滚动条 1 格宽近不可见 + ConPTY 滚轮透传不稳 → 用户「看不见剩余
    信息」；新消息一来报告沉入 scrollback，感知「消失」。改独立 ModalScreen
    可滚动视区后：报告完整可见（滚条 + PgUp/PgDn 键盘滚动）、新消息不影响、
    关闭后日志区只剩一行「正在执行 /doctor…」。

    布局遵循 Modal 布局规约（tui-ux5⑤）：内容容器 80%/auto/max 70% + body
    可滚动 + 按钮行贴模态底。报告正文为不可信文本（skill 名/路径等），
    Static(markup=False) 纯文本渲染。
    """

    BINDINGS = [
        Binding("escape", "close", "关闭"),
        Binding("pageup", "scroll_page_up", "上页", show=False),
        Binding("pagedown", "scroll_page_down", "下页", show=False),
    ]
    # tui-ux8 同族：默认焦点落在关闭按钮 → 单次 Enter 即关（免 Tab）
    AUTO_FOCUS: ClassVar[str] = "#btn_report_close"

    CSS = """
    ReportModal {
        align: center middle;
        background: $surface;
    }
    #report_box {
        width: 80%;
        height: auto;
        max-height: 70%;
        border: thick $primary;
        background: $panel;
        padding: 1 2;
    }
    #report_title {
        color: $accent;
        text-style: bold;
    }
    #report_content {
        width: 100%;
    }
    #report_buttons {
        height: auto;
        width: 80%;
        margin-top: 1;
        align-horizontal: center;
    }
    """

    def __init__(self, report: str, *, title: str = "诊断报告") -> None:
        super().__init__()
        self.report = report
        self.title = title

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="report_box", can_focus=False):
            yield Label(self.title, id="report_title", markup=False)
            yield Static(self.report, id="report_content", markup=False)
        with Horizontal(id="report_buttons"):
            yield Button("关闭 (Esc)", id="btn_report_close", variant="primary")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn_report_close":
            self.dismiss()

    def action_close(self) -> None:
        self.dismiss()

    def action_scroll_page_up(self) -> None:
        self.query_one("#report_box", VerticalScroll).scroll_page_up()

    def action_scroll_page_down(self) -> None:
        self.query_one("#report_box", VerticalScroll).scroll_page_down()


class PathCompletionOverlay(OptionList):
    """@ / 触发的建议列表（overlay，不抢输入焦点）。"""

    DEFAULT_CSS = """
    PathCompletionOverlay {
        layer: overlay;
        display: none;
        dock: bottom;
        width: 1fr;
        height: auto;
        max-height: 12;
        margin: 0 2 4 2;
        border: round $primary;
        background: $panel;
    }

    PathCompletionOverlay.-visible {
        display: block;
    }
    """

    def show_suggestions(self, items: list[tuple[str, str]]) -> None:
        """items: (label, hint)"""
        self.clear_options()
        if not items:
            self.remove_class("-visible")
            return
        for label, hint in items:
            text = f"{label}  [dim]{hint}[/dim]" if hint else label
            self.add_option(Option(text, id=label))
        self.highlighted = 0
        self.add_class("-visible")

    def hide(self) -> None:
        self.remove_class("-visible")
        self.clear_options()

    @property
    def visible_suggestions(self) -> bool:
        return self.has_class("-visible") and self.option_count > 0

    def selected_insert(self) -> str | None:
        if not self.visible_suggestions:
            return None
        option = self.get_option_at_index(self.highlighted)
        if option is None:
            return None
        return str(option.id) if option.id else str(option.prompt)


class SessionSidebar(OptionList):
    """可折叠会话列表侧边栏。聚焦后 Y 复制 ID、D 删除（由 JarvisApp 处理）。"""

    can_focus = True

    DEFAULT_CSS = """
    SessionSidebar {
        width: 22;
        min-width: 18;
        max-width: 28;
        height: 1fr;
        border-right: solid $primary;
        background: $surface;
        padding: 0 1;
        scrollbar-size-vertical: 1;
    }

    SessionSidebar.-collapsed {
        display: none;
        width: 0;
        min-width: 0;
        max-width: 0;
        padding: 0;
        border: none;
    }
    """

    def refresh_sessions(self, agent, current: str, permission_state: dict | None = None) -> None:
        from src.permissions import side_active

        threads = commands.session_thread_ids(agent)
        if current and current not in threads:
            threads = [current, *threads]
        self.clear_options()
        for thread_id in threads:
            label_text = commands.session_label(agent, thread_id)
            prefix = "◇ " if (permission_state and side_active(permission_state, thread_id)) else ""
            label = f"{prefix}▸ {label_text}" if thread_id == current else f"{prefix}{label_text}"
            self.add_option(Option(label, id=thread_id))
        if threads:
            try:
                self.highlighted = threads.index(current)
            except ValueError:
                self.highlighted = 0


class MessageQueueRow(Static):
    """tui-ux14 #04: 插队消息缓存行（左键点击 = 移出缓存区并回填输入框编辑）。"""

    def __init__(self, idx: int, full: str, **kwargs) -> None:
        snippet = full if len(full) <= 40 else full[:40] + "…"
        super().__init__(Text(snippet, style="dim"), **kwargs)
        self._msg_idx = idx
        self._msg_full = full
        self.tooltip = full

    def update_row(self, idx: int, full: str) -> None:
        """tui-ux14 #04 follow-up: update row content in place (zombie-row fix: row mounts once; content change only rewrites text/tooltip, no remount)."""
        self._msg_idx = idx
        self._msg_full = full
        self.tooltip = full
        snippet = full if len(full) <= 40 else full[:40] + "…"
        self.update(Text(snippet, style="dim"))

    def on_click(self, event: events.Click) -> None:
        """tui-ux14 #04: 左键点击行 = 移出缓存区并回填输入框编辑（Textual 规范 on_click 处理器）。

        勿写同步 on_event：会遮掉 MessagePump.on_event（协程），Compose 等通用事件
        走 wait self.on_event(msg) -> wait None 崩（Textual 8.2.8 message_pump L599 实证）。
        """
        app = self.app
        if isinstance(app, JarvisApp):
            app._message_row_retracted(self._msg_idx, self._msg_full)


class JarvisApp(App):
    """JARVIS TUI。侧边栏 Y/Ctrl+Insert 复制会话 ID；Ctrl+Q 立即退出，Ctrl+C 需 1.5s 内按两次。"""

    ALLOW_SELECT = True

    BINDINGS = [
        Binding("ctrl+n", "new_session", "新会话"),
        Binding("ctrl+b", "toggle_sidebar", "侧边栏"),
        Binding("ctrl+t", "change_theme", "切换主题"),
        Binding("y", "copy_session_or_selection", "复制ID", show=False),
        Binding("d", "delete_highlighted_session", "删会话", show=False),
        Binding("ctrl+insert", "copy_session_or_selection", "复制", priority=True),
        Binding("ctrl+shift+c", "copy_session_or_selection", "复制", priority=True),
        Binding("ctrl+shift+y", "copy_picker", "复制内容", show=False),
        Binding("tab", "accept_suggestion", "接受建议", show=False),
        Binding("escape", "cancel", "取消", show=False),
        Binding("ctrl+q", "quit", "退出"),
        Binding("ctrl+c", "prime_quit", "退出(两次)", priority=True),
    ]

    CSS = """
    Screen {
        background: $background;
    }

    .screen--selection {
        background: $primary 40%;
        color: $text;
    }

    Header {
        background: $surface;
        border-bottom: solid $primary;
    }

    Footer {
        background: $surface;
        /* height:1 的 Footer 加 border-top 会把快捷键挤到屏幕外 */
        height: 2;
        border-top: solid $primary;
    }

    #main_row {
        height: 1fr;
        min-height: 0;
        margin: 0;
    }

    #content_column {
        height: 1fr;
        min-height: 0;
        width: 1fr;
    }

    #chat_frame {
        height: 1fr;
        margin: 0 1 0 0;
        border: round $primary;
        background: $surface;
        padding: 0 1;
    }

    #chat_stack {
        height: 100%;
    }

    #messages_box {
        height: 1fr;
        width: 100%;
    }

    #messages {
        height: 100%;
        width: 100%;
        background: transparent;
        border: none;
        padding: 0;
        scrollbar-size-vertical: 1;
        scrollbar-background: $surface;
        scrollbar-color: $primary 40%;
    }

    #ai_stream {
        height: auto;
        max-height: 50%;
        display: none;
        overflow-y: auto;
        scrollbar-size-vertical: 1;
        padding: 0 0 1 0;
        border-top: solid $primary 20%;
    }

    #ai_stream.-active {
        display: block;
    }

    #jump_hint {
        position: absolute;
        dock: bottom;
        display: none;
        width: auto;
        margin: 0;
    }

    #jump_hint.-visible {
        display: block;
    }

    #jump_up {
        position: absolute;
        dock: bottom;
        width: auto;
        margin: 0;
        margin-bottom: 3;
    }

    #editor_frame {
        height: auto;
        margin: 1 1 1 0;
        border: round $primary;
        background: $panel;
        padding: 0 1;
    }

    #todo_panel {
        height: auto;
        max-height: 8;
        display: none;
        margin: 0 1 0 0;
        padding: 0 1;
        border: round $primary 30%;
        background: $panel 40%;
        overflow-y: auto;
    }

    #todo_panel.-active {
        display: block;
    }

    #status_spinner {
        height: 1;
        display: none;
        margin: 0 1 0 2;
        color: $warning;
    }

    #status_spinner.-active {
        display: block;
    }

    #editor_frame:focus-within {
        border: round $accent;
    }

    #editor_frame {
        transition: border 160ms;
    }

    #editor_frame.-plan,
    #editor_frame.-plan:focus-within {
        border: round $success;
    }

    #prompt {
        width: auto;
        min-width: 2;
        color: $accent;
        content-align: center middle;
    }

    #prompt.-plan {
        color: $success;
    }

    #input {
        width: 1fr;
        height: auto; min-height: 1; max-height: 5; overflow-y: auto;
        border: none;
        background: transparent;
        color: $text;
        padding: 0;
    }

    #input:focus {
        border: none;
    }
    #yolo_badge {
        display: none;
        width: auto;
        height: auto;
        border: round 20% $error 80%;
        color: $error;
        text-style: bold;
        padding: 0 1;
    }
    #yolo_badge.-active {
        display: block;
    }
    #side_badge {
        display: none;
        width: auto;
        height: auto;
        border: round 20% $warning 80%;
        color: $warning;
        text-style: bold;
        padding: 0 1;
    }
    #side_badge.-active {
        display: block;
    }

    #message_queue {
        display: none;
        height: auto;
        max-height: 8;
        margin: 0 1 0 0;
        padding: 0 1;
        border: round $primary 30%;
        background: $panel 40%;
        overflow-y: auto;
    }

    #side_pane {
        display: none;
        height: 1fr;
        min-height: 0;
        width: 1fr;
    }
    #side_pane.-active {
        display: block;
    }
    #side_chat_frame {
        height: 1fr;
        margin: 0 0 0 1;
        border: round $primary;
        background: $surface;
        padding: 0 1;
    }
    #side_chat_stack {
        height: 100%;
    }
    #side_messages_box {
        height: 1fr;
        width: 100%;
    }
    #side_messages {
        height: 100%;
        width: 100%;
        background: transparent;
        border: none;
        padding: 0;
        scrollbar-size-vertical: 1;
        scrollbar-background: $surface;
        scrollbar-color: $primary 40%;
    }
    #side_ai_stream {
        height: auto;
        max-height: 50%;
        display: none;
        overflow-y: auto;
        scrollbar-size-vertical: 1;
        padding: 0 0 1 0;
        border-top: solid $primary 20%;
    }
    #side_ai_stream.-active {
        display: block;
    }
    #side_editor_frame {
        height: auto;
        margin: 1 1 1 1;
        border: round $primary;
        background: $panel;
        padding: 0 1;
        transition: border 160ms;
    }
    #side_editor_frame:focus-within {
        border: round $accent;
    }
    #side_prompt {
        width: auto;
        min-width: 2;
        color: $accent;
        content-align: center middle;
    }
    #side_input {
        width: 1fr;
        height: auto; min-height: 1; max-height: 5; overflow-y: auto;
        border: none;
        background: transparent;
        color: $text;
        padding: 0;
    }
    #side_input:focus {
        border: none;
    }
    #side_run_badge {
        display: none;
        width: auto;
        height: auto;
        border: round 20% $warning 80%;
        color: $warning;
        text-style: bold;
        padding: 0 1;
    }
    #side_run_badge.-active {
        display: block;
    }
    #side_status_spinner {
        height: 1;
        display: none;
        margin: 0 0 0 2;
        color: $warning;
    }
    #side_status_spinner.-active {
        display: block;
    }    """

    def __init__(
        self,
        config,
        agent,
        permission_state: dict,
        sched=None,
        thread_id: str = "default",
        mcp_tool_count: int = 0,
        startup_lines: list[str] | None = None,
        startup_prompt: str | None = None,
        jump_in_registry=None,
    ):
        super().__init__()
        self.config = config
        self.agent = agent
        self._agent_box = [agent]  # #111: /model 重建回落在此换引用
        self.permission_state = permission_state
        self.sched = sched
        self.thread_id = thread_id
        self._mcp_tool_count = mcp_tool_count
        self._startup_lines = startup_lines or []
        self._startup_prompt = startup_prompt
        # tui-ux14 #03: 回合 worker 按 thread 管理——YOLO 会话切走后后台续跑
        self._turn_workers: dict[str, Worker] = {}
        self._bg_turns: set[str] = set()  # tui-ux14 #03: YOLO 后台回合（门释放时静默保留队列）
        # #356: 结构化提问桥——worker 线程阻塞等 QuestionModal 裁决；
        # on_unmount（exit 全量）/Esc#2（本线程）双保险唤醒，防进程收尾挂死
        self._question_sessions: list[_QuestionSession] = []
        self._question_lock = threading.Lock()
        self._hitl_generation = 0
        self._resolved_hitl: dict[str, set[str]] = defaultdict(set)
        self._pending_hitl_keys: set[str] = set()
        self._completion_active = False
        self._overlay_state = OverlayState(kind="none", at_index=0, items=())
        self._sidebar_visible = True
        self._spinner_timer = None
        self._spinner_frame = 0
        self._image_seq = 0  # #03: 剪贴板图片附件序号（[Image #N]）
        self._image_attachments: dict[int, str] = {}  # #03: 占位符号 → 临时图片文件
        # tui-ux15: Esc 三段（prime 取消 → 取消 → 撤回）与 Ctrl+C 二次确认计时；
        # #301：Esc 三段机制收敛共享内核 src/esc_phase.py——前端只做 action → 副作用映射
        self._esc_machine = EscPhaseMachine(ESC_UNDO_WINDOW)
        self._quit_primed_at = 0.0
        self._ime_drift_notified = False  # tui-ux13 L1: IME 漂移一次性 notify 标记
        # #316（#300 方案 A）：回合门 + gated 命令 FIFO 单一事实源（GUI 同源 TurnGate）。
        # 普通消息插队仍走 _queue（registry 注入通道）——双通道各表其义。
        self._turn_gate = TurnGate()
        self._focus_pane = "main"  # tui-ux22 02/03: 焦点 pane 字段（03 切换/视觉标记逻辑）
        # tui-ux14 #04: 插队消息缓存区（单一事实源 JumpInRegistry，与主代理 before_model 注入共享）
        self._queue = jump_in_registry or JumpInRegistry()
        self._queue.on_change(self._schedule_queue_refresh)
        # #364: 后台子代理注册表接线（状态栏 notify + HITL 审批卡）。registry 重建
        # 路径按引用透传（/model、/mode 重建同一实例存活），回调只接一次；
        # _gate_command_worker 换 agent 后补接一次（防御首装无 registry 的边界）。
        self._wire_bg_registry(agent)
        self.title = "JARVIS"
        self._restore_theme()
        self._update_sub_title()

    @property
    def _queued_messages(self) -> list[tuple[str, str]]:
        """tui-ux14 #04: 只读兼容面（旧 tui-ux7 FIFO 表 [(thread_id, raw)] 形状，test_tui_turn_gate._queued 消费；须跨 thread 快照）。"""
        return self._queue.snapshot()

    def _config_path(self) -> Path:
        if self.config and getattr(self.config, "project_root", None):
            return self.config.project_root / "jarvis.json"
        return commands.project_root() / "jarvis.json"

    def _restore_theme(self) -> None:
        try:
            import json

            path = self._config_path()
            data = json.loads(path.read_text(encoding="utf-8"))
            saved = data.get("theme")
            if saved in LEGACY_BAD_THEMES or (
                sys.platform == "win32" and saved and saved.startswith("ansi")
            ):
                saved = DEFAULT_TUI_THEME
                data["theme"] = saved
                path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            if saved and saved in self.available_themes:
                self.theme = saved
            elif DEFAULT_TUI_THEME in self.available_themes:
                self.theme = DEFAULT_TUI_THEME
        except Exception:
            if DEFAULT_TUI_THEME in self.available_themes:
                self.theme = DEFAULT_TUI_THEME

    def watch_theme(self, theme_name: str) -> None:
        try:
            import json

            path = self._config_path()
            data = json.loads(path.read_text(encoding="utf-8"))
            data["theme"] = theme_name
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except Exception:
            pass

    def _append_goal_badge(self, parts: list) -> None:
        """#goal 05: 目标徽章（四态全显示；无目标则不追加）。"""
        g = goals.goal_status(thread_id=self.thread_id)
        if g is not None:
            parts.append(
                f"[GOAL] {g.turns_used}/{g.max_turns} {goals.GOAL_STATUS_CN.get(g.status, g.status)}"
            )

    def _update_sub_title(self) -> None:
        from src.plan_mode import effective_mode

        parts = [self.thread_id]
        if self._mcp_tool_count:
            parts.append(f"MCP:{self._mcp_tool_count}")
        if self.config and getattr(self.config, "project_root", None):
            parts.append(str(self.config.project_root.name))
        parts.append(effective_mode(self.permission_state, self.thread_id).capitalize())
        if self.sched is not None:
            try:
                n = len(self.sched.get_jobs())
                parts.append(f"sched:{n}")
            except Exception:
                pass
        parts.extend(self._status_badges())
        self.sub_title = "  ".join(parts)
        self._refresh_yolo_badge()
        self._refresh_side_badge()

    def _status_badges(self) -> list:
        from src import mode_switch, model_switch
        from src.permissions import proxy_active, yolo_active

        badges: list = []
        if yolo_active(self.permission_state, self.thread_id):
            badges.append("[YOLO]")
        if proxy_active(self.permission_state, self.thread_id):
            badges.append("[PROXY]")
        # #346: 编码模式徽章（/mode 重建换 agent 后经 _update_sub_title 刷新）
        if mode_switch.current_mode(self.agent) == "coding":
            badges.append("[CODING]")
        _mid = model_switch.current_model_id(self.agent)
        if _mid:
            badges.append(f"[model:{_mid}]")
        self._append_goal_badge(badges)
        layout = resolve_panes(self.permission_state, self.thread_id)
        if layout.side_tid is not None:
            badges.append("[SIDE]=" + (layout.side_parent or '?')[:8])
        badge = self._ctx_badge()
        if badge:
            badges.append(badge)
        return badges

    def _ctx_badge(self) -> str | None:
        """#109: ctx 占用徽章；仅 context_limit>0 且有数据时返回文案（查询异常静默）。"""
        if not self.config or getattr(self.config, "context_limit", 0) <= 0:
            return None
        from src import usage as _usage_mod

        try:
            pct = _usage_mod.occupancy_pct(self.thread_id, self.config.context_limit)
        except Exception:
            return None
        if pct is None:
            return None
        return f"ctx {pct:.0f}%"

    def _refresh_yolo_badge(self) -> None:
        """tui-ux14: YOLO 徽章（输入框最右），随 _update_sub_title 联动显示。"""
        try:
            badge = self.query_one("#yolo_badge", Static)
        except (NoMatches, ScreenStackError):
            return  # tui-ux7: app 收尾/拆屏后节点可能已移除；
            # tui-ux14: __init__ 期（DOM 未挂载）query_one 发 ScreenStackError，同样 no-op
        from src.permissions import yolo_active

        if yolo_active(self.permission_state, self.thread_id):
            badge.add_class("-active")
            badge.update(Text("YOLO Mode", style="bold red"))  # tui-ux14 定案：Text 内嵌命名色 bold red（widget 渲染缓存实证 bold #ff0000、compositor strips 全链路含文本；markup=False 时 Static CSS color/text-style 不作用于内容，纯文本走默认前景色灰不可见故内嵌；命名色规避真彩 hex 空框历史坑 4a365c4/8fc7523）
        else:
            badge.remove_class("-active")
            badge.update("")

    def _refresh_side_badge(self) -> None:
        """side-chat 工单02: 输入框最右 SIDE 徽章，随 _update_sub_title 联动显示（NoMatches/ScreenStackError 防御同 yolo 徽章）。"""
        try:
            badge = self.query_one("#side_badge", Static)
        except (NoMatches, ScreenStackError):
            return  # tui-ux7 先例：app 收尾/拆屏后节点可能已移除；__init__ 期（DOM 未挂载）ScreenStackError 同样 no-op
        # tui-ux22 01：pane 寻址纯 helper 路由；#50：gate 换 side_tid 判据——主 pane 恒绑
        # 主线 tid（on_side 修复后恒 False），有 side 开着即亮徽章（与 _side_pane_active 同源）
        layout = resolve_panes(self.permission_state, self.thread_id)
        if layout.side_tid is not None:
            badge.add_class("-active")
            badge.update(Text("SIDE", style="bold yellow"))  # yolo 先例 4a365c4/8fc7523：markup=False Static 的 CSS color 不作用于内容，须 Text 内嵌命名色
        else:
            badge.remove_class("-active")
            badge.update("")

    def _vault_path(self) -> Path | None:
        return getattr(self.config, "vault_path", None) if self.config else None

    def _workspace_root(self) -> Path | None:
        if not self.config:
            return None
        return getattr(self.config, "project_root", None)

    def _copy_on_select(self) -> bool:
        if not self.config:
            return False
        tui = getattr(self.config, "tui", None) or {}
        return bool(tui.get("copy_on_select", True))

    def _at_reference_style(self) -> str:
        """#04: @ 引用呈现方式（virtual/dual/real，缺省 dual）。"""
        if not self.config:
            return "dual"
        tui = getattr(self.config, "tui", None) or {}
        style = tui.get("at_reference_style", "dual")
        return style if style in ("virtual", "dual", "real") else "dual"

    def _register_image_attachment(self, path: str) -> int:
        """#03: 登记一个剪贴板/路径图片附件，返回占位符序号。"""
        self._image_seq += 1
        self._image_attachments[self._image_seq] = path
        return self._image_seq

    def _clear_image_attachments(self) -> None:
        self._image_attachments.clear()
        self._image_seq = 0

    def _image_input_mode(self) -> str:
        """#03: model.image_input 能力门（auto/on/off，未配置回落 auto）。"""
        if not self.config:
            return "auto"
        mode = getattr(self.config, "model_image_input", "auto")
        return mode if mode in ("auto", "on", "off") else "auto"

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal(id="main_row"):
            yield SessionSidebar(id="session_sidebar")
            with Vertical(id="content_column"):
                with Container(id="chat_frame"):
                    with Vertical(id="chat_stack"):
                        with Container(id="messages_box"):
                            yield CopyableRichLog(
                                id="messages",
                                min_width=1,  # tui-ux20: 原生 78 列下限是固定折行根因
                                wrap=True,
                                markup=True,
                                auto_scroll=True,
                                copy_on_select=self._copy_on_select(),
                            )
                            yield Button("Back to bottom", id="jump_hint")  # tui-ux16r2: docked bottom overlay
                            yield Button("↑", id="jump_up")  # #36 常驻上箭头
                        yield Static("", id="ai_stream")
                yield Static("", id="todo_panel")
                yield VerticalScroll(id="message_queue", can_focus=False)  # tui-ux14 #04: 插队缓存区（can_focus 走构造参数；CSS 写 can-focus: no 炸样式表）
                with Horizontal(id="editor_frame"):
                    yield Static("›", id="prompt")
                    yield JarvisTextArea(
                        placeholder="输入消息，/ 开头为命令，@ 引用路径",
                        id="input",
                        show_line_numbers=False,
                    )
                    yield Static("", id="yolo_badge", markup=False)  # tui-ux14: 内容纯文本，禁 markup 解析（防回归）
                    yield Static("", id="side_badge", markup=False)  # side-chat 工单02: 输入框 SIDE 徽章（同 yolo 的 markup 防回归）
                yield Static("", id="status_spinner")

            with Vertical(id="side_pane"):
                # tui-ux22 02: 右 pane 骨架（默认 display:none，side_active 条件渲染；内容路由 04）
                with Container(id="side_chat_frame"):
                    with Vertical(id="side_chat_stack"):
                        with Container(id="side_messages_box"):
                            yield CopyableRichLog(
                                id="side_messages",
                                min_width=1,
                                wrap=True,
                                markup=True,
                                auto_scroll=True,
                                copy_on_select=self._copy_on_select(),
                            )
                        yield Static("", id="side_ai_stream")
                with Horizontal(id="side_editor_frame"):
                    yield Static("\u203a", id="side_prompt")
                    yield JarvisTextArea(
                        placeholder="输入消息，/ 开头为命令，@ 引用路径",
                        id="side_input",
                        show_line_numbers=False,
                    )
                    yield Static("", id="side_run_badge", markup=False)  # tui-ux22 04: 运行/队列 badge 内容
                yield Static("", id="side_status_spinner")
        yield PathCompletionOverlay(id="path_completion")
        yield Footer()

    def _write_system(self, log: RichLog, text: str) -> None:
        log.write(system_message_markup(text))

    def _write_ai(self, log: RichLog, text: str) -> None:
        log.write(ai_message_header_markup())
        log.write(render_markdown(text))
        log.write("")

    def _render_history_entries(self, log, thread_id: str, max_entries: int | None = 20) -> bool:
        # tui-ux19：从 checkpointer 重建历史上屏（用户/思考/AI/工具），工具行可点击展开/收起。
        # 返回是否有上屏条目。undo 用 max_entries=None 全量重建。
        entries = commands.thread_history_entries(self.agent, thread_id, max_entries=max_entries)
        for e in entries:
            kind = e[0]
            if kind == "user":
                log.write(user_message_markup(e[1]), user_anchor=True)
            elif kind == "reasoning":
                log.write(reasoning_block_markup(e[1]))
            elif kind == "ai":
                self._write_ai(log, e[1])
            elif kind == "tool":
                _k, name, args_json, err, output, depth = e
                worth = tool_detail_worth_expanding(name, args_json, error=err, output=output)
                if worth:
                    collapsed = format_tool_call(name, args_json, error=err, output=output, indent=depth, detail=True)
                    expanded = tool_detail_block(name, args_json, error=err, output=output, indent=depth)
                    log.write_tool_entry(collapsed, expanded)
                else:
                    log.write(format_tool_call(name, args_json, error=err, output=output, indent=depth))
        return bool(entries)

    def _show_ai_stream(self) -> None:
        try:
            self.query_one("#messages", CopyableRichLog).clear_user_selection()
        except Exception:
            pass
        try:
            stream = self.query_one("#ai_stream", Static)
        except NoMatches:
            return  # tui-ux7: app 收尾/拆屏后节点已移除（worker 排空期 call_from_thread 兜底）
        stream.add_class("-active")

    def _hide_ai_stream(self) -> None:
        try:
            stream = self.query_one("#ai_stream", Static)
        except NoMatches:
            return  # tui-ux7: app 收尾/拆屏后节点已移除（worker 排空期 call_from_thread 兜底）
        stream.remove_class("-active")
        stream.update("")

    def _spinner_config(self) -> tuple[bool, str]:
        """(animations, style)；config 缺失时默认开动画、braille。"""
        tui = getattr(self.config, "tui", None) or {}
        return bool(tui.get("animations", True)), str(tui.get("spinner_style", "braille"))

    def _show_spinner(self) -> None:
        animations, style = self._spinner_config()
        if style == "none":
            return
        spinner = self.query_one("#status_spinner", Static)
        if not animations:
            spinner.update(tui_format.spinner_line(0, animations=False))
            spinner.add_class("-active")
            return
        self._spinner_frame = 0
        spinner.update(tui_format.spinner_line(0, style=style))
        spinner.add_class("-active")
        if self._spinner_timer is None:
            self._spinner_timer = self.set_interval(0.08, self._tick_spinner)

    def _tick_spinner(self) -> None:
        _, style = self._spinner_config()
        try:
            spinner = self.query_one("#status_spinner", Static)
        except Exception:
            return
        if "-active" not in spinner.classes:
            return
        self._spinner_frame += 1
        spinner.update(tui_format.spinner_line(self._spinner_frame, style=style))

    def _hide_spinner(self) -> None:
        if self._spinner_timer is not None:
            self._spinner_timer.stop()
            self._spinner_timer = None
        try:
            spinner = self.query_one("#status_spinner", Static)
        except NoMatches:
            return  # tui-ux7: app 收尾/拆屏后节点已移除（worker 排空期 call_from_thread 兜底）
        spinner.remove_class("-active")
        spinner.update("")

    def _hide_spinner_if_idle(self, exclude_tid: str | None = None) -> None:
        """tui-ux14 #03: 仅当无其他未 finished 的回合 worker 时隐藏 spinner。

        exclude_tid 排除调用回合自身（finally 执行时自身 worker 尚未 finished，
        不排除会让普通无-YOLO 场景 spinner 永远不消）。
        """
        for tid, worker in self._turn_workers.items():
            if tid != exclude_tid and not worker.is_finished:
                return
        self._hide_spinner()

    def _show_cancel_banner(self) -> None:
        """tui-ux7 #01 / tui-ux22: Esc 取消 → spinner 立即固定为「已取消」banner（收尾结束由 presenter finally 的 _hide_spinner 自动清空）。
        tui-ux22：进行中的命令已立即终止（shell_backend.kill_active），banner 文案随之更新。"""
        if self._spinner_config()[1] == "none":
            return
        if self._spinner_timer is not None:
            self._spinner_timer.stop()
            self._spinner_timer = None
        spinner = self.query_one("#status_spinner", Static)
        spinner.add_class("-active")
        spinner.update("[dim]已取消（进行中的命令已立即终止）[/dim]")

    def _release_turn_gate(self, tid: str) -> None:
        """tui-ux7 #02 / #316: 释放 tid 的回合门并重投排队队首（UI 线程；由 worker 终结经 call_from_thread 回调）。

        #316（#300 方案 A）双通道：gated 命令队列（TurnGate，重发语义）优先重投，
        其后才是普通消息缓存（registry，注入语义）队首。
        YOLO 后台回合（tid in _bg_turns）→ 静默保留两通道队列（release 只释门不弹队）；
        会话已切走（tid != 当前）→ 两通道队列作废 + 提示；否则弹出命令队首重入
        _handle_user_message（重入时门已空 → 获取门并启动下一轮，FIFO 保守）。
        """
        # tui-ux15: 门释放——只清 Esc 取消 prime（CANCEL_PRIMED），撤回 prime
        # （UNDO_PRIMED）保留不动，使「门占用期保留 prime、门开后单 Esc 即撤回」成立。
        if self._esc_machine.phase == EscPhaseMachine.CANCEL_PRIMED:
            self._esc_machine.reset()
        if tid in self._bg_turns:
            # tui-ux14 #03: YOLO 会话切走但回合仍在后台跑——队列属于该会话，静默保留
            self._bg_turns.discard(tid)
            self._turn_gate.release(tid)  # #316: 释门但保留两通道队列
            return
        if tid != self.thread_id:
            # #316: stale 分支——两通道队列（命令队列 + 插队缓存）整个作废
            self._turn_gate.release(tid)
            stale_n = self._turn_gate.clear_queue(tid) + self._queue.clear(tid)
            if stale_n:
                self.notify(f"会话 {tid} 有 {stale_n} 条排队消息因会话切换未发送", timeout=3)
            return
        # #316: 正常分支——命令队首优先重投（重发语义），其后插队缓存队首（FIFO 保守）
        item = self._turn_gate.finish_full(tid)
        if item is not None:
            self._handle_user_message(item[0])
            return
        raw = self._queue.pop_first(tid)
        if raw is not None:
            self._handle_user_message(raw)

    def _goal_kick(self, kick: str) -> None:
        """goal 修复：/goal create/resume 后自动重入一条续跑轮（经 tui-ux7 门控队列）。"""
        self._handle_user_message(kick)

    def _goal_change_ask(self, old_objective: str, new_objective: str) -> bool:
        """#34: worker 线程侧确认面：UI 侧推 GoalChangeModal 并等其裁决（超时 120s → 保留 fail-safe）。"""
        holder: dict[str, object] = {}
        event = threading.Event()

        def resolve(value: bool) -> None:
            holder["value"] = value
            event.set()

        self.call_from_thread(
            self._push_goal_confirm_modal, old_objective, new_objective, resolve
        )
        if not event.wait(timeout=120):
            return False  # 超时 → 保留（fail-safe）
        return holder.get("value") is True

    def _push_goal_confirm_modal(self, old_objective, new_objective, on_resolved) -> None:
        """UI 线程侧：推 GoalChangeModal；结果归一为 bool；on_lost（issue-10）按 False 认领。"""

        def got(result) -> None:
            on_resolved(isinstance(result, bool) and result)

        self.push_screen(
            GoalChangeModal(
                old_objective,
                new_objective,
                on_lost=partial(on_resolved, False),
            ),
            got,
        )

    # -- #356: 结构化提问桥（worker 线程阻塞等 QuestionModal 裁决） ----------

    def _ask_question(self, questions: list) -> question_tool.QuestionOutcome | None:
        """#356: worker 线程侧提问面：UI 侧推 QuestionModal 并等其裁决（on_mount 注册为 handler）。

        - sched-* 定时任务线程：无交互面 → None（工具回落非交互提示）；
        - 600s 超时 → None（fail-safe：模型按合理默认继续，永不挂死）；
        - exit（on_unmount）/Esc#2 唤醒 → cancelled 裁决（工具返回「用户取消了提问」）。
        """
        from src.jump_in_queue import get_current_thread_id

        tid = str(get_current_thread_id() or "")
        if tid.startswith("sched-"):
            return None
        session = _QuestionSession(questions=list(questions), tid=tid)
        with self._question_lock:
            self._question_sessions.append(session)
        try:
            self.call_from_thread(self._push_question_modal, session)
            if not session.done.wait(timeout=QUESTION_ASK_TIMEOUT_SECONDS):
                try:
                    self.call_from_thread(self._dismiss_question_modal, session)
                except Exception:  # noqa: BLE001 app 可能正在收尾——超时回落已生效
                    pass
                return None
            outcome = session.result
            return outcome if isinstance(outcome, question_tool.QuestionOutcome) else None
        finally:
            with self._question_lock:
                try:
                    self._question_sessions.remove(session)
                except ValueError:
                    pass

    def _push_question_modal(self, session: _QuestionSession) -> None:
        """UI 线程侧：推 QuestionModal；裁决与丢失（issue-10）均归 _question_resolve。"""
        if session.done.is_set():
            return  # 已被唤醒（Esc#2/exit）——不再弹
        modal = QuestionModal(
            session.questions,
            on_lost=partial(
                self._question_resolve, session, question_tool.QuestionOutcome(cancelled=True)
            ),
        )
        session.modal = modal
        self.push_screen(modal, partial(self._question_resolve, session))

    def _question_resolve(self, session: _QuestionSession, outcome: object) -> None:
        """裁决归一（幂等）：非 QuestionOutcome（含 None）按 cancelled 认领。"""
        if not session.done.is_set():
            session.result = (
                outcome
                if isinstance(outcome, question_tool.QuestionOutcome)
                else question_tool.QuestionOutcome(cancelled=True)
            )
            session.done.set()

    def _dismiss_question_modal(self, session: _QuestionSession) -> None:
        """超时 fail-safe：modal 仍在屏则撤掉（裁决已超时，无人认领）。"""
        modal = session.modal
        if modal is not None:
            try:
                modal.dismiss(question_tool.QuestionOutcome(cancelled=True))
            except Exception:  # noqa: BLE001 屏已弹出等
                pass

    def _wake_pending_questions(self, only_tid: str | None = None) -> None:
        """#356: 唤醒待裁决的提问等待（裁决=cancelled）。

        exit 路径（on_unmount）传 None 全量唤醒；Esc#2 传当轮 thread_id 只唤醒
        本线程会话（不连坐 YOLO 后台 / 其他会话的提问）。
        """
        with self._question_lock:
            sessions = list(self._question_sessions)
        for s in sessions:
            if only_tid is not None and s.tid != only_tid:
                continue
            if not s.done.is_set():
                s.result = question_tool.QuestionOutcome(cancelled=True)
                s.done.set()

    def _schedule_queue_refresh(self) -> None:
        """tui-ux14 #04: registry on_change 回调（worker 线程经 call_from_thread 刷 UI；UI 线程直刷——Textual 8.2.8 call_from_thread 同线程抛 RuntimeError；_thread_id 未设=app 未跑 → no-op）。"""
        try:
            same_thread = self._thread_id == threading.get_ident()
        except AttributeError:
            return
        if same_thread:
            self._refresh_message_queue()
        else:
            self.call_from_thread(self._refresh_message_queue)

    def _refresh_message_queue(self) -> None:
        """tui-ux14 #04: queue-panel in-place reconcile (rows mount once / unmount once, no remount; NoMatches fallback on app teardown)."""
        try:
            panel = self.query_one("#message_queue", VerticalScroll)
        except (NoMatches, ScreenStackError):
            return
        items = self._queue.items(self.thread_id)
        # in-place reconcile: reuse existing rows, only add missing / remove surplus (remove-all+remount churn = zombie-row root cause)
        rows = [
            c for c in panel.children
            if isinstance(c, MessageQueueRow) and not getattr(c, "_pruning", False)
        ]
        shared = min(len(rows), len(items))
        for k in range(shared):
            rows[k].update_row(k, items[k])
        if len(items) > shared:
            panel.mount(
                *[MessageQueueRow(idx, msg) for idx, msg in enumerate(items[shared:], start=shared)]
            )
        elif len(rows) > len(items):
            for row in rows[len(items):]:
                row.remove()  # Textual 8.2.8: remove is the child widget's own method (async Prune)
        if items:
            panel.add_class("-active")
        else:
            panel.remove_class("-active")

    def _message_row_retracted(self, idx: int, full: str) -> None:
        """tui-ux14 #04: 左键点击缓存行 → 移出缓存区 + 回填输入框（面板由 on_change 自动刷新，此处不手动 refresh）。"""
        removed = self._queue.pop_item(self.thread_id, idx)
        if removed is None:
            return  # 已被重投/清掉
        try:
            input_box = self.query_one("#input", JarvisTextArea)
        except NoMatches:
            return
        input_box.text = removed
        input_box.cursor_location = (removed.count("\n"), len(removed.rsplit("\n", 1)[-1]))
        input_box.focus()

    def _update_ai_stream(self, text: str) -> None:
        try:
            stream = self.query_one("#ai_stream", Static)
        except NoMatches:
            return  # tui-ux7: app 收尾/拆屏后节点已移除（worker 排空期 call_from_thread 兜底）
        stream.update(ai_stream_renderable(text))

    def _finalize_ai_stream(self, log: RichLog, text: str, mode: str | None = None) -> None:
        self._hide_ai_stream()
        if not isinstance(text, str):
            text = commands.content_to_text(text)
        log.write(ai_message_header_markup(mode=mode))
        log.write(render_markdown(text))
        log.write("")

    def _fetch_agent_todos(self) -> list[dict]:
        try:
            state = self.agent.get_state(commands.thread_config(self.thread_id))
            values = getattr(state, "values", None) or {}
            raw = values.get("todos") or []
            return [t for t in raw if isinstance(t, dict)]
        except Exception:
            return []

    def _refresh_todos_panel(self, todos: list[dict] | None = None) -> None:
        try:
            panel = self.query_one("#todo_panel", Static)
        except NoMatches:
            return  # tui-ux7: app 收尾/拆屏后节点已移除（worker 排空期 call_from_thread 兜底）
        markup = format_todos_panel(todos if todos is not None else self._fetch_agent_todos())
        if markup:
            panel.add_class("-active")
            panel.update(markup)
        else:
            panel.remove_class("-active")
            panel.update("")

    def on_mount(self) -> None:
        # #305: Markdown 语义配色主题——全仓唯一 push_theme 调用点（D1-2，不得 per-write push/pop）。
        # app.console 是缓存实例：push 一次即覆盖 #messages / #ai_stream / side pane / 历史重建 /
        # resize 重折（tui_log strip 管道用同一 console）。纯样式层：文本内容与复制缓冲零变化。
        self.console.push_theme(JARVIS_MARKDOWN_THEME)
        log = self.query_one("#messages", RichLog)
        # tui-ux16 sticky scroll: 把新消息跳转 hint 注入 log
        try:
            log.hint = self.query_one("#jump_hint", Button)
        except NoMatches:
            log.hint = None
        self._write_system(
            log, "JARVIS 就绪。@ 引用路径，/ 命令；Tab 接受建议，Enter 发送；Tab（无补全时）切换 Plan/Act。"
        )
        self._write_system(
            log,
            "会话：Ctrl+B 开侧边栏 → 点选 → Y 复制 ID / D 删除；或 /delete-session 2 按序号。"
            " 复制：对话区拖选（松开自动复制）；/copy 或 Ctrl+Shift+Y 选复制内容；Ctrl+Insert。"
            " 退出：/exit 或 Ctrl+Q（立即）；Ctrl+C 需 1.5s 内按两次。",
        )
        # #02: conhost 标点提示（tui.ime_hint auto/on/off；auto 时仅 conhost 显示）
        hint = ime_hint_line(self._ime_hint_mode(), is_conhost_like())
        if hint:
            self._write_system(log, hint)
        for line in self._startup_lines:
            self._write_system(log, line)
        self._refresh_session_sidebar()
        self._refresh_split_layout()  # tui-ux22 02: 启动恢复 state 时 side 可能已激活，同步一次 -active
        self._maybe_warn_ime_drift()
        self.query_one("#input", JarvisTextArea).focus()
        if self._startup_prompt:
            self.call_after_refresh(self._submit_startup_prompt)
        #347 守卫降噪：登记用户侧通知器（Stagnation/NoProgress 达阈值 → toast）
        resilience.register_guard_notifier(self._guard_notify)
        # #356: 注册 question handler（worker 线程阻塞等 QuestionModal 裁决；
        # on_unmount 对称注销，防跨 app 实例泄漏）
        question_tool.set_handler(self._ask_question)

    def on_unmount(self, event: events.Unmount) -> None:
        #347: 注销守卫通知器（防跨 app 实例泄漏；App 收尾路径同样触发）
        resilience.unregister_guard_notifier(self._guard_notify)
        # #356: 注销 question handler + 唤醒全部待裁决等待——worker 是 executor
        # 线程，不唤醒会被 concurrent.futures atexit join 挂死进程收尾；
        # on_unmount 是 /exit、Ctrl+Q、Ctrl+C 双击全部退出路径的唯一收口。
        # 注意绑定方法每次属性访问生成新对象——身份比较必须用 ==（is 恒 False）。
        if question_tool.get_handler() == self._ask_question:
            question_tool.clear_handler()
        self._wake_pending_questions()

    def _guard_notify(self, message: str, thread_id: str) -> None:
        """守卫用户侧提示（#347）：worker 线程直调（Textual notify 线程安全）。

        markup=False——消息含 [守卫] 方括号前缀，Rich markup 解析会炸/吞字。
        thread_id 暂不参与过滤（toast 全局可见即可；会话过滤留后续）。
        """
        self.notify(message, timeout=6, markup=False)

    # -- #364: 后台子代理前端接线 ------------------------------------------------

    def _wire_bg_registry(self, agent) -> None:
        """#364: 给后台子代理注册表挂前端回调（注册表方法从后台线程调用，须线程安全）。

        无 registry（测试 fake agent / 旧构建）静默跳过。回调为 app 绑定方法，
        重建路径 registry 同实例透传 → 幂等重接无副作用。
        """
        reg = getattr(agent, "_jarvis_bg_registry", None)
        if reg is None:
            return
        try:
            reg.set_callbacks(on_event=self._bg_task_event, on_approval=self._bg_task_approval)
        except Exception:  # noqa: BLE001 — 接线失败不阻断启动（任务仍可运行，仅无前端提示）
            pass

    def _bg_task_event(self, task, status: str) -> None:
        """#364: 后台任务生命周期事件 → 状态栏 notify（后台线程直调，同 _guard_notify 纪律）。"""
        from src.background_subagents import (
            STATUS_AWAITING,
            STATUS_CANCELLED,
            STATUS_DONE,
            STATUS_FAILED,
        )

        name = getattr(task, "subagent_name", "?")
        tid = getattr(task, "task_id", "?")
        if status == "submitted":
            msg = f"后台任务 {tid} 已启动（{name}）"
        elif status == STATUS_AWAITING:
            msg = f"后台任务 {tid}（{name}）等待审批"
        elif status == STATUS_DONE:
            msg = f"后台任务 {tid} 完成，结果将注入下一轮"
        elif status == STATUS_FAILED:
            msg = f"后台任务 {tid} 失败：{getattr(task, 'error', '') or '未知错误'}"
        elif status == STATUS_CANCELLED:
            msg = f"后台任务 {tid} 已取消"
        else:
            return
        try:
            self.notify(msg, timeout=6, markup=False)
        except Exception:  # noqa: BLE001 — app 收尾期 notify 失败不影响后台线程
            pass

    def _bg_task_approval(self, task, payload: dict) -> None:
        """#364: 后台任务 HITL 审批（后台线程调用）→ UI 线程弹卡等裁决。

        绝不静默放行：模态丢失/未知决策 → reject_approval（任务以失败结果回主会话，
        AC③）；等待期间任务被取消（删会话/退出）→ 决策作废（registry 状态机兜底）。
        """
        from src.background_subagents import STATUS_CANCELLED

        try:
            result = self.call_from_thread(self._bg_ask_decisions, task, payload)
        except Exception:  # noqa: BLE001 — app 未在运行/收尾中 → 按放弃处理
            result = None
        if getattr(task, "status", None) == STATUS_CANCELLED:
            return
        reg = getattr(self.agent, "_jarvis_bg_registry", None)
        if reg is None:
            return
        if result is None:
            reg.reject_approval(task.task_id)
        else:
            reg.resolve_approval(task.task_id, result)

    async def _bg_ask_decisions(self, task, payload: dict):
        """#364: 逐 action 弹 PermissionModal 收集决策（UI 线程协程；call_from_thread 分发）。

        决策语义与主线审批逐字一致（streaming.collect_interrupt_decisions_async 共享
        内核：hook 前置裁决 / approve / reject / always_approve 两阶段意图 / edit）。
        """
        from types import SimpleNamespace

        from src import streaming

        return await streaming.collect_interrupt_decisions_async(
            [SimpleNamespace(value=payload)],
            lambda inv: self._wait_modal_dismiss(inv, thread_id=task.main_tid),
            permission_state=self.permission_state,
            thread_id=task.main_tid,
            on_always_approve=lambda name: self.notify(
                f"已设置 {name} = allow（已写入 jarvis.json）", timeout=6, markup=False
            ),
        )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        # tui-ux16: 点击「有新消息」hint → 跳到日志底部
        if event.button.id == "jump_hint":
            try:
                self.query_one("#messages", RichLog).jump_to_end()
            except NoMatches:
                return

        # #36 常驻上箭头：跳到视口上方最近一条用户消息
        if event.button.id == "jump_up":
            try:
                self.query_one("#messages", RichLog).jump_up()
            except NoMatches:
                return

    def _submit_startup_prompt(self) -> None:
        prompt = (self._startup_prompt or "").strip()
        self._startup_prompt = None
        if prompt:
            self._handle_user_message(prompt)

    def _handle_user_message(self, raw: str, *, thread_id: str | None = None) -> None:  # noqa: C901
        tid = thread_id if thread_id is not None else self.thread_id
        text = raw.strip()
        if not text:
            return
        vpmapping = commands.virtual_path_mappings(self.config)
        # tui-ux7 #02: 回合串行化门——收尾期新消息排队而非并发启动（不清输入、不写日志，不重复）。
        # 入门类型 = 普通消息（含虚拟路径引用）+ slash_policy 表 tui=="gate" 的命令
        # （#301：原内联六命令集合删除，路由口径单源化）；其余 slash 立即分发。
        is_slash_cmd = text.startswith("/") and not commands.is_virtual_path_reference(text, vpmapping)
        turn_message = (not is_slash_cmd) or (
            slash_policy.classify(text.split()[0]).tui == slash_policy.TUI_GATE
        )
        if turn_message and self._turn_gate.is_running(tid):
            # #316（#300 方案 A）双通道：gated 命令 → 独立回合队列（TurnGate 命令
            # FIFO，重发语义——回合结束后重投执行，不进插队缓存）；普通消息 →
            # 插队缓存（registry 注入语义，before_model drain 进当前回合，零变化）。
            if is_slash_cmd:
                # 门持有判定刚过 → try_start 恒 'queued'（文本仅排队分支消费）
                self._turn_gate.try_start(tid, text)
                n = self._turn_gate.queued_count(tid)
                self.notify(
                    f"任务执行中，命令已排队（第 {n} 条），回合结束后自动执行",
                    timeout=2,
                )
            else:
                n = self._queue.push(tid, text)
                self.notify(
                    f"任务执行中，已放入消息缓存 {n} 条，当前步骤完成后自动发送；左键点击可撤回编辑",
                    timeout=2,
                )
            return
        # side-bugfixes 01: 按提交端清对应输入框（主线 #input / 侧框 #side_input）
        # #422: worker 重投路径（_release_turn_gate/_goal_kick 经 call_from_thread）
        # 可在 app 收尾/拆屏时序下到达，节点已移除 = 消息无处落，整体 no-op
        # （tui-ux7 同款守卫；正常提交路径 DOM 恒活，零影响）。
        try:
            input_widget = self.query_one("#input" if thread_id is None else "#side_input", JarvisTextArea)
            input_widget.clear()
            log = self.query_one("#messages", RichLog)
        except NoMatches:
            return
        # #goal 05: 自动续跑输入渲染为系统行（非用户消息行）；stream_input 仍为原文本，
        # 续跑 prompt 走非 slash 路径正常 spawn 下一轮（零新机制）。
        # #319/D2: 状态通知行 bold 默认前景（原 dim+内嵌 [dim] 双层压暗废除）。
        label = goals.goal_input_label(text)
        if label is not None:
            log.write(system_message_markup(f"{label}…", info=True))
        else:
            log.write(user_message_markup(text), user_anchor=True)
        # #04: 消息含虚拟前缀（/workspace/ 等）时追加 dim 锚点行，指出真实目录。
        for line in commands.path_anchor_lines(text, vpmapping):
            log.write(line)
        if text == "/exit":
            self.exit()
            return
        if text == "/help":
            log.write(commands.TUI_HELP)
            return
        if text == "/copy":
            self.action_copy_picker()
            return
        # #04: /workspace/、/vault/ 等虚拟前缀路径引用（如 @ 引用）发模型；
        # 其余 / 开头仍走命令分发（未知命令照旧报「未知命令」）。
        if text.startswith("/") and not commands.is_virtual_path_reference(text, vpmapping):
            parts = text.split()
            if parts[0] == "/replay":
                if len(parts) != 2:
                    log.write("用法: /replay <checkpoint_id>")
                    return
                err, full_id = commands.prepare_replay(self.agent, self.thread_id, parts[1])
                if err:
                    log.write(err)
                    return
                log.write(system_message_markup(f"正在重跑 checkpoint {parts[1]}…", info=True))
                self._show_spinner()
                self._turn_gate.try_start(self.thread_id, text)
                self._spawn_turn_worker(
                    partial(self._stream_agent, checkpoint_id=full_id)
                )
                return
            if parts[0] == "/undo":
                if len(parts) > 1:
                    log.write("用法: /undo（无参）；自动快照可用时文件+会话回退到上一快照（/redo 恢复）")
                    return
                log.write(system_message_markup("正在撤回上一轮…", info=True))
                self._show_spinner()
                self._turn_gate.try_start(self.thread_id, text)
                self._spawn_turn_worker(
                    partial(self._undo_worker, 1)
                )
                return
            if parts[0] == "/redo":
                # #361: /redo = 恢复上一次 /undo（文件+会话对齐回备份）。与 /undo 同门控
                # （撤销族，回合中排队防交错）；成功重建 transcript（会话已对齐回备份）。
                if len(parts) > 1:
                    log.write("用法: /redo（无参）；恢复上一次 /undo（文件+会话）")
                    return
                log.write(system_message_markup("正在恢复到撤回前…", info=True))
                self._show_spinner()
                self._turn_gate.try_start(self.thread_id, text)
                self._spawn_turn_worker(partial(self._redo_worker))
                return
            if parts[0] == "/use":
                # #09: 手动调用 manual-only skill → 完整指令作为本轮 user 消息投递
                msg, err = commands.expand_use_command(self.config, text)
                if err is not None:
                    log.write(err)
                    return
                log.write(f"使用 skill「{parts[1]}」…")
                self._show_spinner()
                self._turn_gate.try_start(self.thread_id, text)
                self._spawn_turn_worker(
                    partial(self._stream_agent, user_input=msg)
                )
                return
            if parts[0] in ("/compact", "/dream", "/model", "/mode"):
                # tui-ux15/#111/#346: /compact、/dream、/model、/mode 门控（模型调用可阻塞；完成后释放回合门）
                log.write(system_message_markup(f"正在执行 {parts[0]}…", info=True))
                self._show_spinner()
                self._turn_gate.try_start(self.thread_id, text)
                self._spawn_turn_worker(partial(self._gate_command_worker, text))
                return
            if parts[0] == "/doctor":
                # tui-ux21: /doctor 长诊断报告推可滚动 ReportModal，不写 #messages
                # （贴底逻辑会把报告上半截顶出视区，新消息一来沉入 scrollback）
                log.write(system_message_markup("正在执行 /doctor…", info=True))
                self._spawn_turn_worker(partial(self._run_doctor_worker, text))
                return
            cmd = parts[0]
            log.write(system_message_markup(f"正在执行 {cmd}…", info=True))
            self._spawn_turn_worker(partial(self._run_command_worker, text))
            return
        stream_input: str | list = text
        image_fallback: str | None = None
        if "[Image #" in text:
            # #03: 提交时展开 [Image #N] 占位符 → 多模态 content（off 时回落纯文本路径引用）。
            mode = self._image_input_mode()
            if mode == "off":
                stream_input = image_fallback_text(text, self._image_attachments)
            else:
                stream_input = build_multimodal_content(text, self._image_attachments)
                image_fallback = image_fallback_text(text, self._image_attachments)
            self._clear_image_attachments()
        self._show_spinner()
        self._turn_gate.try_start(tid, text)
        self._spawn_turn_worker(
            partial(
                self._stream_agent,
                user_input=stream_input,
                image_input=self._image_input_mode(),
                image_fallback=image_fallback,
                thread_id=tid,
            ),
            tid=tid,
        )

    def _run_command_worker(self, text: str) -> None:
        """后台线程执行可能阻塞的命令（/history、/fork 等）。"""
        goal_confirm = commands.goal_confirm_if_goal(text, self._goal_change_ask)
        is_goal_cmd = goal_confirm is not None  # helper: 非 /goal 命令返回 None
        try:
            result, new_thread, _replay_cid = commands.dispatch_command(
                self.agent, self.thread_id, text, self.sched,
                permission_state=self.permission_state,
                goal_confirm=goal_confirm,
                rich=True,
            )
        except Exception as exc:
            result, new_thread = f"命令失败: {exc}", None
        # #50: /side 族命令的主 pane 分发身份守卫——主 pane 恒绑主线 tid：
        # /side open 永不 adopt（右 pane 承载）；主线 tid 下 /side close
        # （new_thread == 当前 tid）无需 adopt；仅「从 side tid 回到主线」跳变保留 adopt。
        if new_thread and commands.is_side_command(text):
            from src.permissions import side_active

            st = self.permission_state if isinstance(self.permission_state, dict) else {}
            jumped_to_mainline = not side_active(st, new_thread) and new_thread != self.thread_id
            new_thread = new_thread if jumped_to_mainline else None
        cmd0 = text.split()[0] if text.strip() else ""
        clear_thread = bool(new_thread) and cmd0 in ("/new", "/resume", "/archive")
        render_history = bool(new_thread) and cmd0 == "/resume"
        self.call_from_thread(
            self._apply_command_result,
            result,
            new_thread,
            self._yolo_notify_text(text),
            clear_thread,
            render_history,
        )
        # #goal 05: /goal 族命令（create/status/pause/resume/clear）刷新 sub_title 目标徽章
        # （call_from_thread FIFO 保序：徽章晚于日志行；/goal 不返回 new_thread，
        # 与 _adopt_thread 自带刷新无竞态）
        if is_goal_cmd:
            self.call_from_thread(self._update_sub_title)
        # goal 修复：/goal create/resume 后自动重入一条续跑轮（经 tui-ux7 门控队列）
        # #410: kick 分流——回合运行中不经 _handle_user_message 抢门，改投插队缓存
        # （MessageQueueJumpInMiddleware 下次模型调用前 drain，模型即时感知目标变更；
        # 门释放时若未及 drain 由 _release_turn_gate pop 重投，语义同普通插队消息）；
        # 回合结束后由既有 after_turn 续跑链按新状态自然接上（不重复启动）。
        # 空闲保持 _goal_kick 立即开跑（旧行为不退化）。
        kick = commands.goal_kick_prompt(
            self.thread_id, text, goal_confirm=goal_confirm, dispatch_text=result,
            root=self.permission_state.get("project_root"),
        )
        if kick:
            if self._turn_gate.is_running(self.thread_id):
                self._queue.push(self.thread_id, kick)
            else:
                self.call_from_thread(self._goal_kick, kick)

    def _gate_command_worker(self, text: str) -> None:
        """tui-ux15/#111: /compact、/dream、/model 门控 worker（模型调用可阻塞，完成后释放回合门）。"""
        agent_box = self._agent_box
        try:
            result, new_thread, _replay_cid = commands.dispatch_command(
                self.agent, self.thread_id, text, self.sched,
                permission_state=self.permission_state,
                agent_box=agent_box,
            )
        except Exception as exc:  # noqa: BLE001
            result, new_thread = f"命令失败: {exc}", None
        # #111: /model 重建回落后让 self.agent 指向 box 内新 agent
        #（worker 线程写；UI 读发生在门释放后）
        if agent_box[0] is not self.agent:
            self.agent = agent_box[0]
            self._wire_bg_registry(self.agent)  # #364: 补接后台注册表回调（同实例幂等）
        self.call_from_thread(
            self._apply_command_result, result, new_thread, self._yolo_notify_text(text)
        )
        self.call_from_thread(self._update_sub_title)  # #111: 模型徽章刷新
        self.call_from_thread(self._release_turn_gate, self.thread_id)

    def _run_doctor_worker(self, text: str) -> None:
        """tui-ux21: /doctor worker（线程）：复用 dispatch_command 内核，完成推 ReportModal。

        只读诊断命令（无模型调用、不进回合门）；异常回落纯文本错误。
        """
        try:
            result, _new_thread, _replay_cid = commands.dispatch_command(
                self.agent, self.thread_id, text, self.sched,
                permission_state=self.permission_state,
            )
        except Exception as exc:  # noqa: BLE001
            result = f"命令失败: {exc}"
        self.call_from_thread(self._apply_doctor_report, result)

    def _apply_doctor_report(self, result: str) -> None:
        """tui-ux21: 诊断报告推可滚动 ReportModal；关闭后焦点回 #input。

        报告不写 #messages——不被贴底顶出视区（报障根因），
        也不在新消息时沉入 scrollback。
        """

        def after_close(_result) -> None:
            # #422: doctor worker 经 call_from_thread 推模态后拆屏时序下 #input 可能已移除。
            try:
                self.query_one("#input", JarvisTextArea).focus()
            except NoMatches:
                return  # app 收尾/拆屏后节点已移除（worker 排空期兜底）

        self.push_screen(ReportModal(result), after_close)

    def _yolo_notify_text(self, text: str) -> str | None:
        """tui-ux12: /yolo、/proxy on/off 执行后短 banner（幂等同文案）；裸查询/非法参数不弹。"""
        parts = text.split()
        if len(parts) < 2:
            return None
        cmd = parts[0]
        arg = parts[1].lower()
        if cmd == "/yolo":
            if arg == "on":
                return "YOLO 已开启：本会话免审批"
            if arg == "off":
                return "YOLO 已关闭：恢复原 permissions 规则"
            return None
        if cmd == "/proxy":
            if arg == "on":
                return "替我审批已开启：⚡ 静默放行 / ⛔ 自动拦截 / 中性 [代批] 审批"
            if arg == "off":
                return "替我审批已关闭：恢复原 permissions 规则"
            return None
        return None

    def _undo_worker(self, n: int) -> None:
        """后台线程跑 commands.undo（checkpoint 读写可能阻塞；工单 07）。

        撤回前先取末条用户消息全文，撤回成功后回填输入框（对标 codex/opencode）。
        """
        try:
            restored = commands.last_user_input(self.agent, self.thread_id)
        except Exception:  # noqa: BLE001
            restored = ""
        try:
            result = commands.undo(self.agent, self.thread_id, n)
        except Exception as exc:  # noqa: BLE001
            result = f"撤回失败: {exc}"
        self.call_from_thread(self._apply_undo_result, result, restored)
        self.call_from_thread(self._release_turn_gate, self.thread_id)

    def _redo_worker(self) -> None:
        """#361: 后台线程跑 commands.redo（文件+会话对齐回备份；可能阻塞）。

        不回填输入框——恢复的回合消息已随会话对齐回来，回填会重复。
        """
        try:
            result = commands.redo(self.agent, self.thread_id)
        except Exception as exc:  # noqa: BLE001
            result = f"恢复失败: {exc}"
        self.call_from_thread(self._apply_undo_result, result, "")
        self.call_from_thread(self._release_turn_gate, self.thread_id)

    def _apply_undo_result(self, result: str, restored: str = "") -> None:
        """撤回后重建对话区 transcript + 写结果横幅（工单 07）；成功时把被撤回的用户消息回填输入框。"""
        # #422: undo/redo worker 完成后经 call_from_thread 回调本函数；app 收尾/拆屏
        # （run_test.__aexit__ 的 _shutdown 异步分步拆节点）时序下 DOM 节点可能已移除
        # （tui-ux7 同族遗漏面）——查询无守卫时 NoMatches 经 future 回抛 worker 线程 →
        # WorkerFailed（test_idle_double_esc_does_not_kill_active 间歇红根因）。
        # 屏已拆 = 撤回结果无处上屏，整体 no-op。
        try:
            log = self.query_one("#messages", CopyableRichLog)
            log.clear()
            if not self._render_history_entries(log, self.thread_id, max_entries=None):
                log.write("[dim]（会话已清空）[/dim]")
            # #319/D2: 撤回结果 = 状态通知行（bold 默认前景）；result 可能含异常文本，
            # 入 markup 前 escape（崩溃.txt 硬约束）。
            log.write(system_message_markup(escape(result), info=True))
            self._refresh_session_sidebar()
            input_box = self.query_one("#input", JarvisTextArea)
            input_box.focus()
            if restored and result.startswith("已撤回"):
                input_box.text = restored
                input_box.cursor_location = (restored.count("\n"), len(restored.rsplit("\n", 1)[-1]))
        except NoMatches:
            return  # #422: app 收尾/拆屏后节点已移除（worker 排空期 call_from_thread 兜底）

    def _trigger_implicit_undo(self) -> bool:
        """双 Esc 隐式撤回：作废本线程悬挂 HITL，然后撤回 1 条（与 /undo 1 同 worker 路径）。

        返回是否实际启动撤回（False = 门占用被拒绝，调用方保留 prime 待门释放）。
        """
        # tui-ux7 #02: 收尾中撤回被拒绝（不排队——撤销操作不能隔回重放）
        if self._turn_gate.is_running(self.thread_id):
            self.notify("上一轮取消收尾中，请等待收尾结束后再撤回", timeout=2)
            return False
        self._mark_hitl_resolved(self.thread_id, set(self._pending_hitl_keys))
        self._pending_hitl_keys.clear()
        self._bump_hitl_generation()
        log = self.query_one("#messages", RichLog)
        log.write(system_message_markup("正在撤回 1 条消息…", info=True))
        self._show_spinner()
        # #316: 标门（隐式撤回直接起 worker，不经命令队列；门刚判空闲 → 恒 'started'）
        self._turn_gate.try_start(self.thread_id, "/undo")
        self._spawn_turn_worker(partial(self._undo_worker, 1))
        return True

    def _spawn_turn_worker(self, worker_func, *, tid: str | None = None) -> None:
        """tui-ux14 #03: 为当前 thread 启动回合 worker（UI 线程专用）。

        每 thread 一个回合 worker（thread_id 键控）：开新回合先 cancel + discard
        该 thread 未 finished 的旧 worker 防叠加；同时清理其他 thread 已 finished
        的 worker（YOLO 后台回合保留运行）。
        side-bugfixes 01：tid=None 回落 app 主线 tid（既有调用方零变化）。
        """
        t = tid if tid is not None else self.thread_id
        old = self._turn_workers.pop(t, None)
        if old is not None and not old.is_finished:
            old.cancel()
        self._turn_workers = {k: w for k, w in self._turn_workers.items() if not w.is_finished}
        self._turn_workers[t] = self.run_worker(worker_func, thread=True)

    def _cancel_stream_worker(self) -> None:
        worker = self._turn_workers.pop(self.thread_id, None)
        if worker is not None and not worker.is_finished:
            worker.cancel()

    def _bump_hitl_generation(self) -> None:
        """作废进行中的 HITL Modal（切会话 / Esc / turn 未完成）。"""
        self._hitl_generation += 1
        if isinstance(self.screen, PermissionModal):
            self.screen.dismiss(None)

    def _mark_hitl_resolved(self, thread_id: str, keys: set[str]) -> None:
        if keys:
            self._resolved_hitl[thread_id].update(keys)

    def _side_pane_active(self) -> bool:
        """tui-ux22 02: 右 pane 条件渲染判据（resolve_panes 单一事实源）。"""
        return resolve_panes(self.permission_state, self.thread_id).side_tid is not None

    def _refresh_split_layout(self) -> None:
        """tui-ux22 02: #side_pane 的 -active 与 side_active 同步（50/50 分屏）。"""
        try:
            pane = self.query_one("#side_pane", Vertical)
        except NoMatches:
            return
        if self._side_pane_active():
            pane.add_class("-active")
        else:
            pane.remove_class("-active")

    def _apply_command_result(
        self,
        result: str,
        new_thread: str | None,
        yolo_notify_text: str | None = None,
        clear_thread: bool = False,
        render_history: bool = False,
    ) -> None:
        # #422: 命令 worker（/compact、/dream 等）完成后经 call_from_thread 回调本函数；
        # app 收尾/拆屏时序下 DOM 节点可能已移除（tui-ux7 同族遗漏面）——查询无守卫时
        # NoMatches 回抛 worker 线程 → WorkerFailed。屏已拆 = 结果无处上屏，整体 no-op。
        try:
            log = self.query_one("#messages", RichLog)
            log.write(result)
            if new_thread:
                # 命令驱动的轻量切换（/delete-session、/fork）：不走
                # _leave_current_thread——命令层语义已定，此处仅接管新 id。
                # #108: /new//resume//archive 切换时 clear_thread 清屏；/resume 另重建历史上屏。
                self._adopt_thread(
                    new_thread,
                    f"[b]已切换到会话 {new_thread}[/b]",
                    clear=clear_thread,
                )
                if render_history:
                    self._render_history_entries(log, new_thread)
            else:
                self._refresh_session_sidebar()
            self._refresh_split_layout()
            # tui-ux22 02: side 开/关命令已改 state，焦点按 side_active 路由（03 升级为焦点 pane 路由）
            if self._side_pane_active():
                self.query_one("#side_input", JarvisTextArea).focus()
            else:
                self.query_one("#input", JarvisTextArea).focus()
            if yolo_notify_text:
                # tui-ux12: /yolo 状态变更后短 banner + 副标题 [YOLO] 标记联动
                self.notify(yolo_notify_text, timeout=3)
                self._update_sub_title()
        except NoMatches:
            return  # #422: app 收尾/拆屏后节点已移除（worker 排空期 call_from_thread 兜底）

    def _session_sidebar(self) -> SessionSidebar:
        return self.query_one("#session_sidebar", SessionSidebar)

    def _refresh_session_sidebar(self) -> None:
        # #422: 共享 helper——worker 排空期（app 收尾/拆屏）#session_sidebar 可能已移除。
        # 守卫放 helper 内而非 _session_sidebar()：后者被 action_toggle_sidebar 等
        # UI 线程路径直接依赖（必须返回节点、不得吞错），此处仅覆盖刷新场景。
        try:
            self._session_sidebar().refresh_sessions(self.agent, self.thread_id, self.permission_state)
        except NoMatches:
            return  # #422: app 收尾/拆屏后节点已移除

    def _leave_current_thread(self, old_thread: str) -> None:
        """离开当前会话前的固定 choreography（会话切换的唯一出口）。

        cancel 流式 worker → 记 HITL 已决 → 清 pending → bump 代数 → finalize。
        任何要更换 self.thread_id 的路径都必须先走这里。
        tui-ux14 #03: YOLO thread 跳过 cancel/finalize——回合并行后台续跑，
        登记 _bg_turns（门释放路径静默保留队列）。
        """
        from src.permissions import yolo_active

        if yolo_active(self.permission_state, old_thread):
            self._mark_hitl_resolved(old_thread, set(self._pending_hitl_keys))
            self._pending_hitl_keys.clear()
            self._bump_hitl_generation()
            self._bg_turns.add(old_thread)
            return
        self._cancel_stream_worker()
        self._mark_hitl_resolved(old_thread, set(self._pending_hitl_keys))
        self._pending_hitl_keys.clear()
        self._bump_hitl_generation()
        commands.finalize_turn(self.agent, old_thread)

    def _adopt_thread(self, thread_id: str, message: str, *, clear: bool = False) -> None:
        """接管新会话：换 id → 副标题 → 侧边栏 → 写入消息。clear=True 时先清空显示栏。"""
        # tui-ux15: 会话切换清零 Esc 三段 / Ctrl+C 二次确认计时
        self._esc_machine.reset()
        self._quit_primed_at = 0.0
        self.thread_id = thread_id
        self._update_sub_title()
        self._refresh_session_sidebar()
        log = self.query_one("#messages", RichLog)
        if clear:
            log.clear()
        log.write(message)

    def _switch_session(self, thread_id: str) -> None:
        if not thread_id or thread_id == self.thread_id:
            return
        old_thread = self.thread_id
        self._leave_current_thread(old_thread)
        # #13: 清空 → 切换提示 → 加载历史（与 action_new_session 顺序一致）
        log = self.query_one("#messages", RichLog)
        log.clear()
        self._adopt_thread(thread_id, f"[b]已切换到会话 {thread_id}[/b]")
        if not self._render_history_entries(log, thread_id):
            log.write("[i][dim]（暂无历史）[/dim][/i]")

        # tui-ux14 #03: 切回 YOLO 会话时，若回合门已释放则重投队首
        # （bg 回合仍在收尾则门仍持有，此处不重投，由门释放路径处理）。
        # 切回必须 discard bg 标记——否则门释放时 bg 分支会静默吞掉队列。
        self._bg_turns.discard(thread_id)
        if not self._turn_gate.is_running(thread_id):
            # #316: 切回会话重投——命令队首优先（重发语义），其后插队缓存队首
            item = self._turn_gate.finish_full(thread_id)
            if item is not None:
                self._handle_user_message(item[0])
            else:
                raw = self._queue.pop_first(thread_id)
                if raw is not None:
                    self._handle_user_message(raw)
        self._refresh_message_queue()  # tui-ux14 #04: 切会话后按新 thread 重绘缓存面板（bg 静默保留路径无 on_change 触发）
        self._refresh_split_layout()  # tui-ux22 02: 孤儿 side 切走主线自动隐藏、切回再现

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id != "session_sidebar":
            return
        thread_id = event.option.id
        if thread_id is not None:
            self._switch_session(str(thread_id))
        self.query_one("#input", JarvisTextArea).focus()

    def action_toggle_mode(self) -> None:
        self._switch_mode(1)

    def action_toggle_mode_reverse(self) -> None:
        self._switch_mode(-1)

    def _switch_mode(self, direction: int) -> None:
        """Tab 切换 Plan/Act（补全活跃时由 on_key 拦截，不会走到这里）。

        #92：按当前线程分片读/写（thread_modes），不再动全局 "mode" 键——
        并行会话（side/sched）互不影响，徽标/门判读点本就按 thread_id 分片。
        """
        from src.plan_mode import MODES, set_mode, thread_mode

        tid = str(self.thread_id or "")
        idx = MODES.index(thread_mode(self.permission_state, tid))
        next_mode = MODES[(idx + direction) % len(MODES)]
        set_mode(self.permission_state, next_mode, tid)
        self._refresh_mode_indicator()
        frame = self.query_one("#editor_frame")
        if next_mode == "plan":
            frame.add_class("-plan")
        else:
            frame.remove_class("-plan")
        self._update_sub_title()

    def _refresh_mode_indicator(self) -> None:
        """输入框左侧模式文字标记（对标 opencode prompt 的 agent 名标签）。"""
        from src.plan_mode import effective_mode

        marker = self.query_one("#prompt", Static)
        if effective_mode(self.permission_state, self.thread_id) == "plan":
            marker.update("[b] PLAN [/b]")
            marker.add_class("-plan")
        else:
            marker.update("›")
            marker.remove_class("-plan")

    def action_toggle_sidebar(self) -> None:
        sidebar = self._session_sidebar()
        self._sidebar_visible = not self._sidebar_visible
        if self._sidebar_visible:
            sidebar.remove_class("-collapsed")
        else:
            sidebar.add_class("-collapsed")

    def _memories_root(self) -> Path | None:
        if not self.config:
            return None
        return getattr(self.config, "memory_dir", None)

    def _path_completion_overlay(self) -> PathCompletionOverlay:
        return self.query_one("#path_completion", PathCompletionOverlay)

    def _skills_catalog(self):
        """tui-ux9: /use skill 补全候选——逐键重扫、不缓存（新增 skill / 插件层 skill 增改删下次按键即现，#139）；config 缺失/异常 → None（功能关闭、不崩）。"""
        if not self.config:
            return None
        try:
            return discover_skill_catalog(self.config)
        except Exception:
            return None

    def _refresh_suggestions(self) -> None:
        inp = self.query_one("#input", JarvisTextArea)
        overlay = self._path_completion_overlay()
        line, col = line_projection(inp.text, inp.cursor_location)
        state = resolve_overlay_state(
            line,
            col,
            vault_path=self._vault_path(),
            workspace_root=self._workspace_root(),
            memories_root=self._memories_root(),
            path_mapping=commands.virtual_path_mappings(self.config),
            at_reference_style=self._at_reference_style(),
            skills=self._skills_catalog(),
        )
        self._overlay_state = state
        if not state.active:
            self._completion_active = False
            overlay.hide()
            return
        display = [(item.label, item.hint) for item in state.items]
        overlay.show_suggestions(display)
        self._completion_active = overlay.visible_suggestions

    def action_accept_suggestion(self) -> None:
        if not self._completion_active:
            return
        inp = self.query_one("#input", JarvisTextArea)
        overlay = self._path_completion_overlay()
        selected = overlay.selected_insert()
        if not selected or not self._overlay_state.active:
            return
        new_text, new_cursor = apply_suggestion_on_line(
            inp.text,
            inp.cursor_location,
            self._overlay_state.at_index,
            selected,
        )
        inp.text = new_text
        inp.cursor_location = new_cursor
        inp.focus()
        self._refresh_suggestions()

    def on_jarvis_text_changed(self, event: JarvisTextChanged) -> None:
        if event.widget.id == "input":
            self._refresh_suggestions()

    def on_key(self, event: events.Key) -> None:
        if not self._completion_active:
            return
        overlay = self._path_completion_overlay()
        if event.key == "down":
            overlay.action_cursor_down()
            event.prevent_default()
            event.stop()
        elif event.key == "up":
            overlay.action_cursor_up()
            event.prevent_default()
            event.stop()
        elif event.key == "escape":
            overlay.hide()
            self._completion_active = False
            self._overlay_state = OverlayState(kind="none", at_index=0, items=())
            event.prevent_default()
            event.stop()
        elif event.key == "tab":
            self.action_accept_suggestion()
            event.prevent_default()
            event.stop()

    def on_jarvis_submitted(self, event: JarvisSubmitted) -> None:
        """tui-ux13：主输入框提交（框内多行；尾空白/尾空行由 build_submission 裁掉）。

        side-bugfixes 01：侧框提交（event.source == "side_input"）走 _submit_side_message 路由到活跃 side 会话；
        主线框行为不变。
        """
        overlay = self._path_completion_overlay()
        overlay.hide()
        self._completion_active = False
        self._overlay_state = OverlayState(kind="none", at_index=0, items=())
        vpm = commands.virtual_path_mappings(self.config)
        payload, err = commands.build_submission(event.text, tuple(vpm))
        if err:
            self.notify(err, severity="warning")
            return
        if payload is None:
            return
        if event.source == "side_input":
            self._submit_side_message(payload, vpm)
            return
        self.query_one("#input", JarvisTextArea).clear()
        self._handle_user_message(payload)

    def _submit_side_message(self, payload: str, vpm: dict[str, str]) -> None:
        """side-bugfixes 01：侧框提交——路由到活跃 side 会话；slash 命令拒收。

        侧框只收对话内容（/workspace/ 等虚拟路径引用放行）；slash 命令请回主输入框。
        side 会话 tid 实时取自 resolve_panes（无 side → 提示先 /side 开一个）。
        """
        layout = resolve_panes(self.permission_state, self.thread_id)
        side_tid = layout.side_tid
        if side_tid is None:
            self.notify("还没有侧边会话，先在主对话 /side 开一个", timeout=4)
            return
        if payload.startswith("/") and not commands.is_virtual_path_reference(payload, vpm):
            self.notify("侧边输入框仅支持对话，slash 命令请回主输入框", timeout=4)
            return
        self._handle_user_message(payload, thread_id=side_tid)

    def _maybe_warn_ime_drift(self) -> None:
        """tui-ux13 L1：低频复检 IME shim 状态；非 installed 且未提示过 → 一次性 notify。"""
        if self._ime_drift_notified or sys.platform != "win32":
            return
        if ime_shim.shim_status() == "installed":
            return
        self._ime_drift_notified = True
        self.notify(
            "输入通道漂移，中文输入可能受影响，详见 /doctor",
            timeout=5,
        )

    def _stream_agent(
        self,
        user_input: str | list | None = None,
        *,
        checkpoint_id: str | None = None,
        image_input: str | None = None,
        image_fallback: str | None = None,
        thread_id: str | None = None,
    ) -> None:
        """后台线程入口：组装 TurnPresenter 并驱动本轮（编排细节见 tui_turn.py）。

        side-bugfixes 01：thread_id=None 回落 app 主线 tid（既有调用方不变）。"""
        TurnPresenter(
            self,
            user_input,
            checkpoint_id,
            image_input=image_input,
            image_fallback=image_fallback,
            thread_id=thread_id,
        ).run()

    def _proxy_review_note(self, tool: str, thread_id: str) -> tuple[str | None, bool]:
        # #20/#21: proxy-review 注记（ask→说明；deny+尚有余量→override=True）
        from src.proxy_reviewer import proxy_review_note

        return proxy_review_note(self.permission_state, tool, thread_id)

    async def _wait_modal_dismiss(
        self,
        inv: commands.ToolInvocation,
        thread_id: str | None = None,
        *,
        queue_pos: int = 0,
        queue_total: int = 0,
        batch_n: int = 0,
    ):
        """push PermissionModal 并等待 dismiss 结果（在 UI 线程执行）。

        issue-10：exactly-once resolver——正常 dismiss 与异常销毁兜底
        （on_lost）谁先到谁认领，后到忽略。弹窗丢失时等待方以 None 认领
        （collect_interrupt_decisions 返回 None，回合安全放弃），不再永久挂起。

        #378 并发审批队列：①queue_pos/queue_total/batch_n = 队列上下文
        （位置标记 + 批量按钮显隐；缺省 0 = 旧版形态，后台审批路径不传）；
        ②审批超时（permissions.approval_timeout_seconds，缺省 600s、≤0 禁用）
        ——超时自动拒绝 + 通知（AC3：主代理收到 reject 标记、子代理任务以
        失败结果回主会话）。
        """
        gen = self._hitl_generation
        holder: dict[str, object] = {"fired": False}
        done = asyncio.Event()

        def resolve(value: object) -> None:
            if holder["fired"]:
                return
            holder["fired"] = True
            holder["value"] = value
            done.set()

        tid = thread_id if thread_id is not None else (self.thread_id or "")
        note, override = self._proxy_review_note(inv.name, tid)
        #347: 守卫询问注记（doom「已同参连发 N 次」）优先于 proxy 回落注记——
        # 它解释「为何弹问」，是用户此刻最需要的信息。
        if inv.note:
            note = inv.note
        # #52/#54: proxy 模式下 N 档回落审批卡标 [代批]
        from src.permissions import proxy_active

        proxy_mark = bool(proxy_active(self.permission_state, tid))
        self._maybe_warn_ime_drift()
        # #362: 模式学习建议（危险前缀/项目外路径 → None → 审批卡禁用「始终允许」档）。
        # 合规边界：子代理审批（requester 非空）不学模式 → None，弹窗按钮恒可点、
        # 走旧前缀/整工具流（action_always 的 requester 分支）。
        from src.approval_patterns import suggest_pattern

        pattern_hint = (
            None
            if getattr(inv, "requester", None)
            else suggest_pattern(inv.name, inv.args, project_root=self._workspace_root())
        )
        modal = PermissionModal(
            inv,
            vault_path=self._vault_path(),
            workspace_root=self._workspace_root(),
            on_lost=partial(resolve, None),
            note=note,
            override=override,
            proxy_mark=proxy_mark,
            pattern_hint=pattern_hint,
            queue_pos=queue_pos,
            queue_total=queue_total,
            batch_n=batch_n,
        )
        self.push_screen(modal, resolve)
        # #378 AC3: 超时自动拒绝（permission_state 携带 approval_timeout_seconds，
        # build_permission_interrupts 注入；≤0 = 禁用）
        from src.approval_queue import approval_timeout_seconds

        timeout_s = approval_timeout_seconds(self.permission_state)
        if timeout_s > 0:
            try:
                await asyncio.wait_for(done.wait(), timeout=timeout_s)
            except asyncio.TimeoutError:
                self._approval_timeout_reject(modal, resolve, inv, timeout_s)
                await done.wait()  # dismiss 触发 resolve → done 置位（恰好一次）
        else:
            await done.wait()
        if gen != self._hitl_generation:
            return None
        value = holder.get("value")
        return value if isinstance(value, dict) else None

    def _approval_timeout_reject(self, modal, resolve, inv, timeout_s: float) -> None:
        """#378 AC3: 审批超时 = 自动拒绝 + 通知（reject 决策经图流转：主线收到
        REJECT_MESSAGE、子代理任务以失败结果回主会话；通知面向用户）。"""
        try:
            self.notify(
                f"审批超时（{timeout_s:.0f}s），已自动拒绝：{inv.name}",
                timeout=8,
                markup=False,
            )
        except Exception:  # noqa: BLE001 — app 收尾期 notify 失败不影响拒绝决策
            pass
        try:
            modal.dismiss({"decision": "reject"})
        except Exception:  # noqa: BLE001 — 屏栈异常路径：直接认领拒绝决策
            resolve({"decision": "reject"})

    def _on_turn_incomplete(self, thread_id: str) -> None:
        self._mark_hitl_resolved(thread_id, set(self._pending_hitl_keys))
        self._pending_hitl_keys.clear()
        self._bump_hitl_generation()

    def _highlighted_session_id(self) -> str | None:
        sidebar = self._session_sidebar()
        if sidebar.option_count == 0:
            return None
        option = sidebar.get_option_at_index(sidebar.highlighted)
        if option is None or option.id is None:
            return None
        return str(option.id)

    def on_text_selected(self, event: events.TextSelected) -> None:
        """#01: 对话区鼠标拖选松开后自动复制系统剪贴板。

        Textual 8.2.8 中 TextSelected 由 Screen 在每次 MouseUp 时 post
        （bubble=True）——widget 级 handler 收不到，必须挂在 App。
        无选区（单击/选区外松开）时静默。
        """
        try:
            log = self.query_one("#messages", CopyableRichLog)
        except Exception:
            return
        if not log.copy_on_select:
            return
        ok, text = log.copy_selection_to_clipboard()
        if not text:
            return
        if ok:
            self.notify(f"已复制 {len(text)} 字符", timeout=2)
        else:
            self.notify("复制失败，请用 Ctrl+Insert", timeout=3)

    def _copy_to_clipboard(self, text: str, message: str) -> None:
        from src.tui_log import copy_text_to_system_clipboard

        ok = copy_text_to_system_clipboard(text)
        self.copy_to_clipboard(text)
        if ok:
            self.notify(message, timeout=2)
        else:
            self.notify("复制失败（CMD 下请用 Ctrl+Insert）", timeout=3)

    def _ime_hint_mode(self) -> str:
        """#02: 读 tui.ime_hint（off/on/auto），缺失或非法值回落 auto。"""
        if not self.config:
            return "auto"
        tui = getattr(self.config, "tui", None) or {}
        mode = str(tui.get("ime_hint", "auto")).strip().lower()
        return mode if mode in ("off", "on", "auto") else "auto"

    def action_copy_picker(self) -> None:
        """打开复制内容选择器（#01）；关闭后焦点回输入框。"""

        def after_close(_result) -> None:
            # #424/NOTES-2: modal 开启期 app 收尾/拆屏时序下 #input 可能已移除
            # （与 #422 doctor 版 after_close 同形守卫；UI 线程推屏，理论窗口）。
            try:
                self.query_one("#input", JarvisTextArea).focus()
            except NoMatches:
                return

        self._maybe_warn_ime_drift()
        self.push_screen(CopyPickerModal(self), after_close)

    def action_copy_session_or_selection(self) -> None:
        """复制：侧边栏高亮会话 ID > 日志区拖选 > 当前 thread_id。

        tui-ux17: 焦点在日志区且无选区时不做静默 thread 复制（避免读历史时
        误按 y 的意外副作用），改为提示。
        """
        sidebar = self._session_sidebar()
        if sidebar.has_focus:
            session_id = self._highlighted_session_id()
            if session_id:
                self._copy_to_clipboard(session_id, f"已复制: {session_id}")
                return
        log = self.query_one("#messages", CopyableRichLog)
        selected = log.selected_plain_text().strip()
        if selected:
            self._copy_to_clipboard(selected, "已复制选中文本")
            return
        if self.focused is log:
            self.notify("Ctrl+B 打开侧边栏，选中会话后按 Y", timeout=3)
            return
        if self.thread_id:
            self._copy_to_clipboard(self.thread_id, f"已复制当前会话: {self.thread_id}")
            return
        self.notify("Ctrl+B 打开侧边栏，选中会话后按 Y", timeout=3)

    def action_delete_highlighted_session(self) -> None:
        """侧边栏聚焦时删除高亮会话。"""
        sidebar = self._session_sidebar()
        if not sidebar.has_focus:
            self.notify("请先 Ctrl+B 打开侧边栏并选中会话", timeout=2)
            return
        session_id = self._highlighted_session_id()
        if not session_id:
            return
        text, new_thread = commands.delete_session(self.agent, session_id, self.thread_id)
        self._apply_command_result(text, new_thread)

    def action_copy_selection(self) -> None:
        self.action_copy_session_or_selection()

    def action_cancel(self) -> None:
        """tui-ux15 Esc 三段：运行中 Esc#1 prime 取消 → Esc#2（1.5s 内）取消 →
        Esc#3（1.5s 内）撤回 1 轮；空闲态双 Esc 撤回语义不变。

        tui-ux17: 焦点在日志区（读历史）时，首个 Esc 只退出阅读态——焦点回
        #input，不进入三段流程（防止误触发取消/撤回）。

        #301: 三段相位机制收敛共享内核 src/esc_phase.py——本方法只做
        「action → 副作用」映射与前端前置层（阅读态退出）；draining 恒 False
        （取消体已 pop worker，天然落入空闲段，与旧内联实现一致）。
        """
        log = self.query_one("#messages", CopyableRichLog)
        if self.focused is log:
            self.query_one("#input", JarvisTextArea).focus()
            return
        worker = self._turn_workers.get(self.thread_id)
        running = worker is not None and not worker.is_finished
        now = monotonic()
        action = self._esc_machine.press(now, running=running)
        if action == "prime_cancel":
            # Esc#1：prime 取消——只提醒，不取消
            self.notify(
                f"再按一次 Esc（{ESC_UNDO_WINDOW:g}s 内）取消本轮",
                timeout=ESC_UNDO_WINDOW,
            )
            return
        if action == "cancel":
            # Esc#2：既有取消体（drain 语义不变）
            log = self.query_one("#messages", CopyableRichLog)
            self._hide_ai_stream()
            self._bump_hitl_generation()
            log.write("[i][dim]（已取消）[/dim][/i]")
            self._show_cancel_banner()
            # tui-ux22：与 GUI cancel()（gui15 条目7）对齐——立即硬杀进行中的
            # execute 进程树；drain 语义仍管 LLM/graph 层（worker.cancel 不变）。
            # #180：按当前会话 thread_id 定界——只杀本 thread 的进程树，
            # 不再连坐 YOLO 后台回合 / sched-* 定时回合 / 其他会话的 execute。
            shell_backend.kill_active(owner=self.thread_id)
            worker.cancel()
            self._turn_workers.pop(self.thread_id, None)
            # #356: 本线程卡在 question 且 modal 未上屏（call_from_thread 未送达窗口）
            # → 按 cancelled 唤醒；modal 已上屏时 Esc 归 modal 处理，不达此处。
            self._wake_pending_questions(only_tid=self.thread_id)
            self.notify(
                f"已取消；再按一次 Esc（{ESC_UNDO_WINDOW:g}s 内）可撤回上一轮",
                timeout=ESC_UNDO_WINDOW,
            )
            return
        if action == "prime_undo":
            # 空闲 Esc#1（或过期重按）：prime 撤回——只提醒
            self.notify(
                f"再按一次 Esc（{ESC_UNDO_WINDOW:g}s 内）可撤回上一轮",
                timeout=ESC_UNDO_WINDOW,
            )
            return
        # undo：撤回上一轮；门占用被拒时回填撤回 prime（施工图：重 arm 撤回相位，
        # 门释放后单 Esc 即撤回）
        if not self._trigger_implicit_undo():
            self._esc_machine.arm(EscPhaseMachine.UNDO_PRIMED, now)

    def action_prime_quit(self) -> None:
        """tui-ux15 Ctrl+C 二次确认：窗口内第一次只提醒，第二次才退出（exit 与 Ctrl+Q 同一收尾路径）。"""
        now = monotonic()
        if self._quit_primed_at and now - self._quit_primed_at <= QUIT_CONFIRM_WINDOW:
            self._quit_primed_at = 0.0
            self.exit()  # Textual 8.2.8 action_quit 是 async，同调 exit 与 Ctrl+Q 同一收尾路径
            return
        self._quit_primed_at = now
        self.notify(
            f"再按一次 Ctrl+C（{QUIT_CONFIRM_WINDOW:g}s 内）退出 JARVIS；单次不退出",
            timeout=QUIT_CONFIRM_WINDOW,
        )

    def action_new_session(self) -> None:
        import uuid

        old_thread = self.thread_id
        self._leave_current_thread(old_thread)
        new_thread = f"session-{uuid.uuid4().hex[:8]}"
        # #12: 清空旧内容 + 欢迎提示
        self._adopt_thread(new_thread, f"[b]已开启新会话 {new_thread}[/b]", clear=True)
        log = self.query_one("#messages", RichLog)
        self._write_system(log, "JARVIS 就绪。@ 引用路径，/ 命令；Tab 切换 Plan/Act。")
        self._refresh_split_layout()  # tui-ux22 02: 新会话无 side → 收起右 pane
