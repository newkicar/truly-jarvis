"""每 thread 独立消息栈聊天面板（QScrollArea + 粘底跟随状态机）。

切会话 = 换栈不重建 runtime（每个 thread 一个 ChatPane 实例常驻 QStackedWidget）。
工单 03 过稿形状：
- 粘底状态机（stick）：贴底=跟随，上翻=停跟随；悬浮「↓」小圆钮（贴聊天区右下角、
  不占布局行）上翻显/到底隐，点击=跳底恢复跟随（tui-ux16r2 平移）。
- 流式 Markdown 合批重渲（150ms，owner 的 QTimer 驱动 flush_dirty）；逐 token 即时
  策略开关 render_strategy="instant"。
- PgUp/PgDn/Home/End 四键 + 点击聚焦（工单 03/06 联动 stick）。
"""
from __future__ import annotations

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from src.gui import md_render, theme

RENDER_BATCH_MS = 150
_DETAIL_OUTPUT_CAP = 8000
_BUBBLE_H = 96  # 用户气泡内缩略图边长

class CapLabel(QLabel):
    """wordwrap QLabel：附加最小宽度钳制。

    默认 QLabel.minimumSizeHint() 的宽度 = 最长不可断行（长 markdown 行 / 长 token
    可达数千 px），经 inner 布局 → QScrollArea → 窗口后端传播，让窗口被内容突然
    撑宽（非最大化模式下用户实测）。钳制后文字在窗口宽度内换行，窗口宽度不再
    随内容；上限不影响实际可拉伸宽度（sizePolicy 不变）。
    （Qt 先例：LabelWordWrapWide —— wordwrap 标签入布局必须重写 minimumSizeHint。）"""

    def minimumSizeHint(self):  # noqa: N802
        base = super().minimumSizeHint()
        return QSize(min(base.width(), 48), base.height())


class ReflowLabel(CapLabel):
    """宽度自适应换行 QLabel（gui-ux21）：resize 时按实测宽度重算断行字数 + 80ms 防抖。

    - 内容路径：source 闭包（every -> 文本/HTML）+ render() 按当前 _every 重算；
      构造函数不设初始文本（合批 flush 前为空、详情展开前为空，test_gui_pane 契约）。
    - resize → timer 防抖 80ms → rewrap_now()：wrap_every(font, width()) 重算字数，
      变化才重渲；width()<=0（offscreen/未布局）沿用 48/80 传统初值，首次真实 resize 自校正。
    """

    def __init__(self, source, initial_every: int = 80, parent=None) -> None:
        super().__init__("", parent)
        self._source = source  # Callable[[int], str]：every -> 文本/HTML
        self._every = initial_every
        self._has_content = False
        self._rewrap_timer = QTimer(self)
        self._rewrap_timer.setSingleShot(True)
        self._rewrap_timer.setInterval(80)
        self._rewrap_timer.timeout.connect(self._rewrap_debounced)

    def render(self) -> None:
        """内容更新路径（流式/finalize/toggle 展开）：按当前 _every 重算文本。"""
        self._has_content = True
        self.setText(self._source(self._every))

    def rebind(self, source) -> None:
        """换绑 source 闭包（ai_end 切最终文本；label 对象仍在布局中存活）。"""
        self._source = source

    def rewrap_now(self) -> None:
        """无防抖立即重算（测试入口）。"""
        if self.width() <= 0:
            return  # offscreen/未布局：沿用初值，首次真实 resize 自校正
        new_every = md_render.wrap_every(self.font(), self.width())
        if new_every != self._every:
            self._every = new_every
            if self._has_content:
                self.setText(self._source(new_every))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._has_content:
            self._rewrap_timer.start()

    def _rewrap_debounced(self) -> None:
        self.rewrap_now()


def _esc(s: str) -> str:
    """HTML 文本转义（#320：工具摘要拆色改内联 HTML，不可信 args/输出先 escape
    再包 markup——TUI §4.1-3 escape-first 纪律的 GUI 平移；doctor._esc 同款）。"""
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _detail_html(args_text: str, output_text: str, err: bool, depth: int, every: int = 80) -> str:
    """工具详情区（等宽 args + 完整输出；错误态染红；超长截断）。

    gui-ux21：断行字数 every 参数化（调用方按控件宽度 wrap_every 计算）；
    afa23e7 起误写的 <>br（应为 <br>，旧 regex 测试无该断言故漏网）一并修复。
    #320 语义分级（规范 §5.3）：err=负色 / 正常正文=text（重要内容不压 muted）、
    args/output 标签=muted、截断注=muted（§3 角色表）。
    #330 escape-first（安全相关：渲染注入面加固）：args/output 是不可信工具材料
    （代码片段 / HTML / diff 常含 `<`、`>`、`&`、引号），全部内容段先转义再拼
    markup——复用摘要行 `_esc`（#320 同款纪律）。`_esc` 只覆盖 `& < >` 不含引号：
    当前内容全部落文本节点（属性值只有主题 token 与字号常量），但按 issue 要求
    在本函数内补全引号转义作纵深防御——防未来重构把内容挪进属性值时引号截断属性。
    顺序钉死：soft_break（纯文本断行）→ 转义 → `\n` 换 `<br>`；反序会坏——
    先转义再断行会被硬切劈开 `&lt;` 实体，先转换再转义会把自造 `<br>` 吞成
    `&lt;br&gt;`。"""
    out = str(output_text or "")
    truncated = ""
    if len(out) > _DETAIL_OUTPUT_CAP:
        out = out[:_DETAIL_OUTPUT_CAP]
        truncated = f"…（截断，共 {len(str(output_text))} 字符）"
    tok = theme.current_tokens()
    body = tok["negative"] if err else tok["text"]
    label = tok["negative"] if err else tok["muted"]
    pad = "&nbsp;" * depth * 2
    # #330 转义链：_esc(&<>) → 引号补全（" 与 '）→ \n 换 <br>（顺序理由见 docstring）
    args_soft = (
        _esc(md_render.soft_break(str(args_text), every))
        .replace('"', "&quot;")
        .replace("'", "&#39;")
        .replace("\n", "<br>")
    )
    out_soft = (
        _esc(md_render.soft_break(out, every))
        .replace('"', "&quot;")
        .replace("'", "&#39;")
        .replace("\n", "<br>")
    )
    trunc_html = f'<span style="color:{tok["muted"]};">{_esc(truncated)}</span>' if truncated else ""
    return (
        # #265：内联字号收口 theme.scaled_px（scale=1.0 时仍为 12px，逐字节不变）
        f'<span style="font-family:Consolas,\'Courier New\',monospace; font-size:{theme.scaled_px(12)}px; color:{body};">'
        f'{pad}<span style="color:{label};"><b>args</b></span><br>{args_soft}'
        f'<br><br><span style="color:{label};"><b>output</b></span><br>{out_soft}<br>{trunc_html}</span>'
    )


class ToolLineWidget(QFrame):
    """工具调用行：一行摘要 +「＋ 详情」展开钮（codex「+ Show details」对标）。

    详情区 = 完整 args + 完整输出（等宽；错误态染红），默认折叠。
    """

    def __init__(self, name, args_text: str, err: bool, output: str, depth: int = 0) -> None:
        super().__init__()
        # gui-ux21：存 raw 材料，摘要/详情按控件实测宽度自适应断行（_summary_text / 详情闭包）
        self._name = name
        self._args_text = str(args_text)
        self._err = err
        self._output = str(output or "")
        self._depth = depth

        self._expanded = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self._summary = ReflowLabel(self._summary_text, 48)
        self._summary.render()
        self._summary.setFont(md_render.mono_font())
        self._summary.setWordWrap(True)
        self._summary.setObjectName("tool-line")
        self._summary.setProperty("err", "true" if err else "false")
        # #320：摘要行拆色（✓/✗=positive/negative、名=tool、args/输出=text 族）
        # → 内联 token HTML（md_render #304 同法；QSS #tool-line 色为缺省兜底）
        self._summary.setTextFormat(Qt.TextFormat.RichText)
        self._summary.setTextInteractionFlags(Qt.TextInteractionFlags.TextSelectableByMouse)
        self.btn_toggle = QPushButton("＋ 详情")
        self.btn_toggle.setFixedWidth(76)
        self.btn_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_toggle.setObjectName("tool-toggle")
        self.btn_toggle.clicked.connect(self.toggle)
        row.addWidget(self._summary, stretch=1)
        row.addWidget(self.btn_toggle)
        lay.addLayout(row)

        self._detail = ReflowLabel(
            lambda e: _detail_html(self._args_text, self._output, self._err, self._depth, e), 80
        )
        self._detail.setObjectName("tool-detail")
        self._detail.setTextFormat(Qt.TextFormat.RichText)
        self._detail.setTextInteractionFlags(Qt.TextInteractionFlags.TextSelectableByMouse)
        self._detail.setWordWrap(True)
        self._detail.setVisible(False)
        lay.addWidget(self._detail)

    def _summary_text(self, every: int) -> str:
        """gui-ux21：摘要行按断行字数 every 重算（raw 材料 → 纯函数，初始 48 传统初值）。

        #320 语义拆色（规范 §5.3 / D4 / D6）：状态符号 ✓=positive、✗=negative（ok 不再
        承载成功语义）；工具名=tool 身份 token；args/输出预览=text 正文族（重要内容
        不压 muted）；「→」连接符=muted chrome。不可信 args/输出先 escape 再包裹
        （escape-first），色值调用时经 theme.current_tokens() 读取（切主题重渲跟随）。"""
        tok = theme.current_tokens()
        mark = "✗" if self._err else "✓"
        mark_color = tok["negative"] if self._err else tok["positive"]
        out_preview = self._output
        if len(out_preview) > 160:
            out_preview = out_preview[:160] + "…"
        args_soft = md_render.soft_break(self._args_text[:120], every)
        out_soft = md_render.soft_break(out_preview, every)
        indent = "&nbsp;" * (self._depth * 2)
        html = (
            f'{indent}<span style="color:{mark_color};font-weight:bold;">{_esc(mark)}</span> '
            f'<span style="color:{tok["tool"]};font-weight:bold;">{_esc(self._name)}</span>'
            f'(<span style="color:{tok["text"]};">{_esc(args_soft)}</span>)'
        )
        if out_soft:
            html += (
                f'  <span style="color:{tok["muted"]};">→</span> '
                f'<span style="color:{tok["text"]};">{_esc(out_soft)}</span>'
            )
        # Qt 富文本不认裸 \n：soft_break 的换行统一转 <br>
        return html.replace("\n", "<br>")

    def rerender(self) -> None:
        """#320：主题切换轻量重渲（ChatPane.rerender_markdown 调用）——摘要/已展开
        详情的内联 token HTML 按新色板重取色（ReflowLabel source 闭包重跑，幂等）。"""
        self._summary.render()
        if self._expanded:
            self._detail.render()

    def toggle(self) -> None:
        self._expanded = not self._expanded
        self._detail.setVisible(self._expanded)
        if self._expanded:
            self._detail.render()
        self.btn_toggle.setText("－ 收起" if self._expanded else "＋ 详情")


class ThinkingBox(QFrame):
    """思考块（工单 06 / #395）：小字淡色、回答上方、**默认折叠**可展开再折叠。

    #395（维护者定版）：默认折叠。折叠态增量只进缓冲不渲染（省性能），展开时
    一次性渲染全文、后续流式增量继续追加。按钮文案带状态：流式中「思考中… ∨/∧」、
    完成后「思考 ∨/∧」（``mark_done`` 由块边界触发：工具调用 / 消息结束 / 新用户消息）。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("thinking-box")
        self._buf = ""
        self._expanded = False  # #395: 默认折叠
        self._done = False  # #395: 进行中 → 已完成
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 4, 6, 4)
        header = QHBoxLayout()
        self.btn_toggle = QPushButton()
        self.btn_toggle.setFixedWidth(96)  # #395: 容纳「思考中… ∨」
        self.btn_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_toggle.setObjectName("thinking-toggle")
        self._refresh_toggle_text()
        self.btn_toggle.clicked.connect(self.toggle)
        header.addStretch(1)
        header.addWidget(self.btn_toggle)
        lay.addLayout(header)
        self._body = ReflowLabel(lambda e: md_render.soft_break(self._buf, e), 80)
        self._body.setObjectName("thinking-body")
        self._body.setWordWrap(True)
        self._body.setTextInteractionFlags(Qt.TextInteractionFlags.TextSelectableByMouse)
        self._body.setVisible(False)  # #395: 默认折叠（body 不可见）
        lay.addWidget(self._body)

    def _refresh_toggle_text(self) -> None:
        """#395: 按钮文案 = 状态（进行中/完成）+ 方向箭头（展开/折叠）。"""
        arrow = "∧" if self._expanded else "∨"
        label = "思考" if self._done else "思考中…"
        self.btn_toggle.setText(f"{label} {arrow}")

    def add_delta(self, t: str) -> None:
        self._buf += t
        if self._expanded:
            self._body.render()  # #395: 折叠态只进缓冲不渲染；展开态增量继续追加

    def mark_done(self) -> None:
        """#395: 思考结束（块边界）→ 按钮切已完成态（幂等）。"""
        if not self._done:
            self._done = True
            self._refresh_toggle_text()

    def set_text(self, text: str) -> None:
        """#395: 历史回放入口——直接写入全文（已完成态、默认折叠）。"""
        self._buf = text or ""
        self._done = True
        self._refresh_toggle_text()
        if self._expanded:
            self._body.render()

    def toggle(self) -> None:
        self._expanded = not self._expanded
        self._body.setVisible(self._expanded)
        if self._expanded:
            self._body.render()  # #395: 展开一次性渲染全文
        self._refresh_toggle_text()



class ChatPane(QScrollArea):
    """单个会话的消息面板。owner 负责流事件 → append_* 的映射。"""

    def __init__(self, tid: str, parent=None) -> None:
        super().__init__(parent)
        self.tid = tid
        self.stick = True
        self.running = False
        # gui15 徽标：pane 瞬态——等待审批卡 / 停止标记（main_window._refresh_running_badge 消费）
        self.awaiting_card = False
        self.stopped = False
        self.render_strategy = "batch"
        self._ai_label: ReflowLabel | None = None
        self._ai_buf = ""
        self._dirty = False
        self._thinking_box: ThinkingBox | None = None
        self._back_btn: QPushButton | None = None
        self._up_btn: QPushButton | None = None
        self._snap_timer: QTimer | None = None

        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)  # 点击聚焦（四键前提）
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        inner = QWidget()
        self._vbox = QVBoxLayout(inner)
        self._vbox.setContentsMargins(10, 10, 10, 10)
        self._vbox.setSpacing(6)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._vbox.addWidget(spacer, stretch=1)
        self.setWidget(inner)

        # 悬浮「↓」pill：viewport 子部件（滚动不带走），贴右下角、不占布局行
        self._back_btn = QPushButton("↓")
        self._back_btn.setObjectName("back-pill")
        self._back_btn.setFixedSize(34, 34)
        self._back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._back_btn.setText("↓")
        self._back_btn.setToolTip("回到底部")
        self._back_btn.clicked.connect(self.snap_to_bottom)
        self._back_btn.setParent(self.viewport())
        self._back_btn.setVisible(False)
        # #36 悬浮「↑」pill：兄弟于 ↓，贴其正上方，常驻显示（不跟下箭头两态显隐）
        self._up_btn = QPushButton("↑")
        self._up_btn.setObjectName("up-pill")
        self._up_btn.setFixedSize(34, 34)
        self._up_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._up_btn.setToolTip("回到上方用户消息")
        self._up_btn.clicked.connect(self.jump_up)
        self._up_btn.setParent(self.viewport())
        self._up_btn.setVisible(True)
        self._reposition_pill()

        self.verticalScrollBar().valueChanged.connect(self._on_scroll)

        # 空会话占位（首条内容出现即从布局移除；rebuild 为空时复原）
        self._placeholder: CapLabel | None = None
        self._add_placeholder()

    def minimumSizeHint(self):  # noqa: N802
        """面板最小宽度固定上限：内容随窗口换行，窗口宽度不随内容（补充 CapLabel 钳制）。"""
        return QSize(200, 120)

    def _make_placeholder(self) -> "CapLabel":
        ph = CapLabel(
            "新会话\n在下方输入框里输入消息开始对话（Enter 发送，Shift+Enter / Alt+Enter 换行）"
        )
        ph.setObjectName("pane-placeholder")
        ph.setAlignment(Qt.AlignmentFlag.AlignCenter)
        ph.setContentsMargins(0, 80, 0, 0)
        return ph

    def _add_placeholder(self) -> None:
        self._placeholder = self._make_placeholder()
        self._insert(self._placeholder)

    # ---- 块追加
    def _insert(self, w: QWidget) -> None:
        # 插到 spacer 之前（保持 spacer 永远在底部 stretch）
        self._vbox.insertWidget(self._vbox.count() - 1, w)

    def _hide_placeholder(self) -> None:
        """首条内容出现：占位**移出布局**（不留 item 0 空位干扰索引），置 None。"""
        ph = self._placeholder
        if ph is not None:
            self._vbox.removeWidget(ph)
            ph.setParent(None)
            ph.deleteLater()  # P3: detach 后排程删除，防孤立包装器 GC 时 shiboken C finalizer 析构未删 C++ 对象 → SIGSEGV
            self._placeholder = None

    def _clear_content(self) -> None:
        """重建前置（gui-ux16）：丢弃全部内容部件，只留底部 spacer（spacer 恒为末位）。

        流式瞬态（AI 标签/缓冲/思考块）一并复位——后续 ai_delta/thinking_delta 会重建；
        审批卡随布局移除（停在 CardSession.wait 的 worker 已由 _rebuild_pane 的
        wake_parked 先行唤醒放弃）。running/awaiting_card/stopped 徽标态不在此重置
        （main_window._refresh_running_badge 单一管理）。"""
        self._ai_label = None
        self._ai_buf = ""
        self._dirty = False
        self._thinking_box = None
        self._placeholder = None
        while self._vbox.count() > 1:
            item = self._vbox.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)  # 出布局必须脱离父部件，否则 Qt 继续持有绘制
                w.deleteLater()  # P3: 排程删除（事件循环内 C++ 层析构），后续 GC 包装器安全

    def append_user(self, text: str, image_paths: list[str] | None = None) -> None:
        self._close_thinking()
        self._hide_placeholder()
        label = ReflowLabel(lambda e: md_render.soft_break(f"[你] {text}", e), 80)
        label.setObjectName("bub-user")
        label.setTextInteractionFlags(Qt.TextInteractionFlags.TextSelectableByMouse)
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.render()
        self._insert(label)
        if image_paths:
            self._insert(self._image_row(image_paths))
        self._follow()

    def _image_row(self, paths: list[str]) -> QWidget:
        """用户气泡内缩略图行（≈96px 高，可点放大——ImagePreview）。

        多张时整行宽度不再撑宽 pane：外包无边框横向 QScrollArea（只出横向提手）。"""
        from src.gui.image_widgets import ImagePreview, _thumb_pixmap

        host = QWidget()
        row = QHBoxLayout(host)
        row.setContentsMargins(2, 0, 2, 0)
        row.setSpacing(6)

        def _zoom(pp: str) -> None:
            prev = ImagePreview(pp)
            host._preview = prev  # noqa: SLF001 — 持引用：WA_DeleteOnClose 顶层窗，防包装器被 GC
            prev.show()

        for p in paths:
            lab = QLabel()
            lab.setPixmap(_thumb_pixmap(p, _BUBBLE_H))
            lab.setFixedSize(_BUBBLE_H, _BUBBLE_H)
            lab.setCursor(Qt.CursorShape.PointingHandCursor)
            lab.setToolTip("点击放大")
            path = p
            lab.mousePressEvent = lambda _e, pp=path: _zoom(pp)  # noqa: SLF001 — 点击放大（居中预览窗，host 持引用）
            row.addWidget(lab)
        row.addStretch(1)
        scroller = QScrollArea()
        scroller.setFrameShape(QFrame.Shape.NoFrame)
        scroller.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroller.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroller.setWidgetResizable(True)
        scroller.setWidget(host)
        scroller.setFixedHeight(_BUBBLE_H + 4)
        return scroller

    def append_fallback(self, text: str) -> None:
        if not text:
            return
        self._close_thinking()
        self._hide_placeholder()
        label = ReflowLabel(lambda e: md_render.md_to_qt_html(text, e), 80)
        label.setObjectName("bub-ai")
        label.setTextFormat(Qt.TextFormat.RichText)
        label.setTextInteractionFlags(Qt.TextInteractionFlags.TextSelectableByMouse)
        label.setWordWrap(True)
        label.render()
        self._insert(label)
        self._follow()

    def append_tool(self, name, args, err, output, depth=0) -> None:
        """工具行 = 一行摘要 +「＋ 详情」展开钮（默认折叠，工单 06）。"""
        self._close_thinking()
        self._hide_placeholder()
        w = ToolLineWidget(str(name), str(args), bool(err), str(output or ""), depth)
        self._insert(w)
        self._follow()

    def append_subagent(self, name, status, depth=0) -> None:
        self._hide_placeholder()
        label = ReflowLabel(lambda e: md_render.soft_break(f"{'  ' * depth}[{name}] {status}", e), 80)
        label.setObjectName("line-sub")
        label.setTextInteractionFlags(Qt.TextInteractionFlags.TextSelectableByMouse)
        label.setWordWrap(True)
        label.render()
        self._insert(label)
        self._follow()

    def append_goal_hint(self, text: str) -> "ReflowLabel":
        """#400: goal 续跑安静提示行（小字淡色；去重/就地更新由 main_window 负责）。

        返回 label 句柄——同一目标连续续跑走 update_goal_hint 就地改文案，
        不再追加新行（AC：连续 3 轮续跑至多 1 行）。"""
        self._hide_placeholder()
        label = ReflowLabel(lambda e: md_render.soft_break(text, e), 80)
        label.setObjectName("goal-hint")
        label.setTextInteractionFlags(Qt.TextInteractionFlags.TextSelectableByMouse)
        label.setWordWrap(True)
        label.render()
        self._insert(label)
        self._follow()
        return label

    def update_goal_hint(self, label: "ReflowLabel", text: str) -> None:
        """#400: 提示行就地更新（rebind source + 重渲；不新增行、不刷屏）。"""
        label.rebind(lambda e: md_render.soft_break(text, e))
        label.render()

    # ---- 思考块（工单 06；小字淡色，回答上方，默认展开可折叠）
    def thinking_delta(self, delta: str) -> None:
        if self._thinking_box is None:
            self._thinking_box = ThinkingBox()
            self._insert(self._thinking_box)
        self._thinking_box.add_delta(delta)
        self._follow()

    def _close_thinking(self) -> None:
        # 块保留在 pane（可折叠），后续思考再起新块
        if self._thinking_box is not None:
            self._thinking_box.mark_done()  # #395: 按钮切已完成态
        self._thinking_box = None

    def append_thinking(self, text: str) -> None:
        """#395: 历史回放思考块（默认折叠、已完成态；不占流式活块引用）。"""
        if not (text or "").strip():
            return  # AC：无思考不出现空块
        box = ThinkingBox()
        box.set_text(text)
        self._insert(box)

    # ---- 流式 AI 消息（合批 / 即时双策略）
    def ai_delta(self, delta: str) -> None:
        self._ai_buf += delta
        if self._ai_label is None:
            # gui-ux21：流式 AI 标签宽度自适应（构造不设初始文本 = 合批契约；
            # resize 防抖 80ms 按 wrap_every 重算断行字数，内容路径 render() 重渲）
            self._ai_label = ReflowLabel(lambda e: md_render.md_to_qt_html(self._ai_buf, e), 80)
            self._ai_label.setObjectName("bub-ai")
            self._ai_label.setTextFormat(Qt.TextFormat.RichText)
            self._ai_label.setTextInteractionFlags(Qt.TextInteractionFlags.TextSelectableByMouse)
            self._ai_label.setWordWrap(True)
            self._hide_placeholder()
            self._insert(self._ai_label)
        if self.render_strategy == "instant":
            self._ai_label.render()
            self._dirty = False
            self._follow()
        else:
            self._dirty = True  # 150ms 合批由 owner 的 QTimer 驱动 flush_dirty

    def flush_dirty(self) -> None:
        """合批渲染：owner 的 RENDER_BATCH_MS 定时器调用。"""
        if self._dirty and self._ai_label is not None:
            self._ai_label.render()
            self._dirty = False
            self._follow()

    def ai_end(self, text: str) -> None:
        self._close_thinking()
        if self._ai_label is not None:
            # gui-ux21：最终文本换绑 source（label 仍在布局中存活，宽度变化仍可重排）
            final_text = self._ai_buf or text
            label = self._ai_label
            label.rebind(lambda e: md_render.md_to_qt_html(final_text, e))
            label.render()
            self._ai_label = None
            self._ai_buf = ""
            self._dirty = False
        elif text:
            self.append_fallback(text)
        self._follow()

    def append_card(self, card: QWidget) -> None:
        self._hide_placeholder()
        self._insert(card)
        self.snap_to_bottom()  # 审批卡强制显形（单生产调用点）

    def rebuild_from_records(self, records: list) -> None:
        """工单 06：从检查点记录重建（user/AI 文本 + 工具行，工具行默认折叠）。

        幂等（gui-ux16）：先清后追加——不先清则每次 undo/重建把（变短的）全量历史
        再叠加一遍，对话框「越撤回越长」。"""
        self._clear_content()
        for r in records:
            if r.kind == "user":
                self.append_user(r.text)
            elif r.kind == "thinking":  # #395: 回放思考块（默认折叠）
                self.append_thinking(r.text)
            elif r.kind == "ai":
                self.append_fallback(r.text)
            elif r.kind == "tool" and r.tool is not None:
                t = r.tool
                self.append_tool(t.name, t.args_text, t.error, t.output, t.depth)
        if not records and self._placeholder is None:
            self._add_placeholder()  # 重建为空（undo 撤到空白）→ 复原占位
        self.stick = True
        self.snap_to_bottom()

    def rerender_markdown(self) -> None:
        """#304：主题切换轻量重渲——遍历布局内 ReflowLabel 重跑 source 闭包
        （md_to_qt_html 按当前 token 重取色，内联样式 HTML 跟随新色板）。

        明确不复用 rebuild_from_records：重建会销毁停车审批卡（_clear_content
        全清）并清空流式缓冲（_ai_buf），主题切换是纯换色场景，轻量重渲零副作用。
        用户气泡/子代理行同为 ReflowLabel，重渲幂等无害；占位/思考块不受影响。
        #320：ToolLineWidget（QFrame，摘要/详情内联 token HTML）补 rerender()
        分支——原只扫直接 ReflowLabel 子件，工具行会停留旧色板。"""
        for i in range(self._vbox.count() - 1):  # 末位 spacer 恒排除
            w = self._vbox.itemAt(i).widget()
            if w is None:
                continue
            if isinstance(w, ToolLineWidget):
                w.rerender()
            elif isinstance(w, ReflowLabel):
                w.render()

    # ---- 粘底状态机
    def _at_bottom(self, tol: int = 4) -> bool:
        sb = self.verticalScrollBar()
        return sb.value() >= sb.maximum() - tol

    def _follow(self) -> None:
        if self.stick:
            self.snap_to_bottom()

    def snap_to_bottom(self) -> None:
        sb = self.verticalScrollBar()
        sb.setValue(sb.maximum())
        self.stick = True
        self._set_pill(False)
        # 刚追加内容 → 布局未定型 → maximum 可能还是旧值（↓回底/审批卡竞态）：
        # 50ms 后再吸附一次；若仍在增长则续 arm；用户上翻（stick=False）立即终止。
        self._resnap_soon()

    def jump_up(self) -> bool:
        """#36：跳到视口顶线严格上方（y()+h <= value）最近一条用户气泡，顶线对齐视口顶线。
        点击时遍历当前布局部件求值（不缓存）→ 重建/重折无旧引用；无目标 no-op 返回 False。
        落点后走 repo 模式 _on_scroll（stick=False → ↓ 出现），与四键滚动一致。"""
        sb = self.verticalScrollBar()
        top = sb.value()
        target: QWidget | None = None
        for i in range(self._vbox.count() - 1):  # 末位 spacer 恒排除
            w = self._vbox.itemAt(i).widget()
            if w is not None and w.objectName() == "bub-user" and w.y() + w.height() <= top:
                target = w  # 布局自上而下：越靠后越接近视口顶
        if target is None:
            return False
        sb.setValue(target.y())
        self._on_scroll(sb.value())
        return True

    def _resnap_soon(self) -> None:
        if self._snap_timer is None:
            self._snap_timer = QTimer(self)
            self._snap_timer.setSingleShot(True)
            self._snap_timer.setInterval(50)
            self._snap_timer.timeout.connect(self._deferred_snap)
        if not self._snap_timer.isActive():
            self._snap_timer.start()

    def _deferred_snap(self) -> None:
        sb = self.verticalScrollBar()
        if not self.stick:
            return  # 用户上翻 → 绝不覆盖其阅读位置
        if sb.maximum() > sb.value():
            sb.setValue(sb.maximum())
            self._resnap_soon()  # 布局仍在收敛 → 续 arm 至真正底部

    def _on_scroll(self, _v: int) -> None:
        bottom = self._at_bottom()
        self.stick = bottom
        self._set_pill(not bottom)

    def _set_pill(self, visible: bool) -> None:
        if self._back_btn is not None:
            self._back_btn.setVisible(visible)

    def _reposition_pill(self) -> None:
        if self._back_btn is None:
            return
        vp = self.viewport()
        self._back_btn.move(vp.width() - 44, vp.height() - 44)
        if self._up_btn is not None:
            self._up_btn.move(vp.width() - 44, vp.height() - 44 - 34)  # #36 贴 ↓ 正上方

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._reposition_pill()

    # ---- 四键滚动 + 点击聚焦（工单 03）
    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        sb = self.verticalScrollBar()
        page = max(1, self.viewport().height())
        if event.key() == Qt.Key_PageUp:
            sb.setValue(sb.value() - page)
            self._on_scroll(sb.value())
            return
        if event.key() == Qt.Key_PageDown:
            sb.setValue(sb.value() + page)
            self._on_scroll(sb.value())
            return
        if event.key() == Qt.Key_Home:
            sb.setValue(0)
            self._on_scroll(0)
            return
        if event.key() == Qt.Key_End:
            self.snap_to_bottom()
            return
        super().keyPressEvent(event)
