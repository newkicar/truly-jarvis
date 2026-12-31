"""HITL 内联审批卡片（工单 04）：codex 式卡片 + 表单 + diff 三件套。

- 卡片出现在聊天流（pane.append_card），不遮挡历史；非模态。
- 四按钮：放行（主按钮、卡片打开即默认焦点）/ 永久放行（execute 前缀可编辑）/
  拒绝 / 编辑参数（卡片内展开表单：原值只读展示行 + 编辑框，留空=保留原值，
  「看得见改」平移 TUI EditParamsModal 语义）+「放弃本轮」显式标注（放弃≠取消任务）。
- worker 侧：make_card_ask 的 CardSession threading.Event 阻塞等决策，
  结果 dict 与 TUI/CLI 同构（{"decision": ...}），resume 契约零内核改。
"""
from __future__ import annotations

import threading
import uuid
from typing import Any, Callable

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from src.gui import md_render


class CardSession:
    """worker 侧阻塞句柄：event 置位后 result = 决策 dict 或 None（放弃本轮）。"""

    __slots__ = ("event", "result")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: dict | None = None


def _clip(v: Any, n: int) -> str:
    s = str(v)
    return s if len(s) <= n else s[:n] + "…"


_soft_break = md_render.soft_break  # 单点实现收敛到 md_render（语义一致）；test_gui_cards 经此别名导入


class ApprovalCard(QFrame):
    """codex 式内联审批卡片。on_decision(result)/on_abandon() 由 owner 注入。"""

    def __init__(
        self,
        inv: Any,
        preview: str,
        on_decision: Callable[[dict], None],
        on_abandon: Callable[[], None],
        parent=None,
        *,
        diff: tuple[str, str] | None = None,
        requester: dict | None = None,
        pattern_hint: str | None = None,
    ) -> None:
        super().__init__(parent)
        # #362 合规边界：子代理判定以 inv.requester 为准（参数缺省时从 inv 派生，
        # 直接构造卡片/旧载荷路径行为一致）——requester 非空 = 子代理审批，
        # 不学模式，「始终允许」走旧前缀/整工具流（_legacy_always）。
        requester = requester or getattr(inv, "requester", None)
        self._on_decision = on_decision
        self._on_abandon = on_abandon
        self._locked = False
        self._inv = inv
        self._editor_shown = False
        self._card_id = uuid.uuid4().hex[:8]
        # #362: 模式学习建议（None = 不可建议 → 隐藏「始终允许」按钮）
        self._pattern_hint = pattern_hint
        # gui-ux21：宽度自适应重排状态（resize 80ms 防抖，wrap_every 重算断行字数）
        self._path_label: QLabel | None = None
        self._preview_edit: QPlainTextEdit | None = None
        self._raw_path = ""
        self._raw_preview = ""
        self._orig_boxes: list[tuple[QPlainTextEdit, str]] = []
        self._rewrap_width = 0
        self._rewrap_timer = QTimer(self)
        self._rewrap_timer.setSingleShot(True)
        self._rewrap_timer.setInterval(80)
        self._rewrap_timer.timeout.connect(self._rewrap)

        self.setObjectName("approval-card")
        # 卡片宽度随面板收缩（内容用 _soft_break 断行，不再顶出窗口）；配色全走 theme QSS
        self.setMinimumWidth(0)
        # #362 合规边界：子代理审批（requester 非空）不学模式，「始终允许」保留
        # 旧语义（execute=前缀编辑 / 文件工具=整工具），按钮不因无建议而禁用
        self._requester = requester
        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 8)

        head = QLabel(f"<b>需要审批 · {inv.name}</b>")
        head.setObjectName("card-head")
        head.setTextFormat(Qt.TextFormat.RichText)
        outer.addWidget(head)

        if requester:
            # ①c: 子代理请求方行（卡片显示请求来源，不只是工具名）；主线请求无此行
            # #378: 追加 worktree 绑定标记（@ 路径；无绑定不显示）
            rn = str(requester.get("subagent_name") or "子代理")
            rd = str(requester.get("task_desc") or "")
            rw = str(requester.get("worktree") or "")
            rlab = QLabel(
                "请求方: {}（子代理）{}{}".format(
                    _soft_break(rn[:40], 48),
                    (" · " + _soft_break(rd[:40], 48)) if rd else "",
                    (" @ " + _soft_break(rw[:60], 60)) if rw else "",
                )
            )
            rlab.setObjectName("card-label")
            rlab.setTextFormat(Qt.TextFormat.RichText)
            rlab.setWordWrap(True)
            rlab.setMinimumWidth(0)
            outer.addWidget(rlab)

        note = getattr(inv, "note", None)
        if note:
            #347: 守卫询问注记（doom「已同参连发 N 次」）；不可信文本走纯文本通道
            nlab = QLabel(str(note))
            nlab.setObjectName("card-label")
            nlab.setTextFormat(Qt.TextFormat.PlainText)
            nlab.setWordWrap(True)
            nlab.setMinimumWidth(0)
            outer.addWidget(nlab)

        if getattr(inv, "path", None):
            # gui-ux21：存 raw 路径，按卡片宽度自适应断行（_rewrap 重排）
            self._raw_path = str(inv.path)
            p = QLabel(f"目标: {_soft_break(self._raw_path, 48)}")
            p.setObjectName("card-label")
            p.setWordWrap(True)
            p.setMinimumWidth(0)
            outer.addWidget(p)
            self._path_label = p

        if diff is not None:
            # 左右对比 diff（write/edit/delete 文件工具）优先：并排对照，文本预览让位
            from src.gui import diff_view

            outer.addWidget(diff_view.SideBySideDiff(diff[0], diff[1]))
        elif preview:
            # 固定高只读编辑框：最小宽塌缩（QLabel 即使断行仍被最长行顶宽），
            # 长 diff 内部滚动；mono 字体 + 可选鼠标选中
            # gui-ux21：存 raw 预览，按卡片宽度自适应断行（_rewrap 重排）
            self._raw_preview = preview
            pv = QPlainTextEdit(_soft_break(self._raw_preview, 48))
            pv.setObjectName("card-preview")
            pv.setReadOnly(True)
            pv.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
            pv.setFont(md_render.mono_font())
            pv.setFixedHeight(120)
            outer.addWidget(pv)
            self._preview_edit = pv

        note = QLabel("「放弃本轮」= 放弃本轮（工具不会执行；不是取消整个任务）")
        note.setObjectName("card-note")
        outer.addWidget(note)

        # Q5: single-row 5 buttons (compact QSS + min-width 0 + trailing stretch)
        # #362: 无模式建议（危险命令/项目外路径）→ 隐藏「始终允许」档（4 按钮行）
        self.btn_approve = QPushButton("放行")
        self.btn_always = QPushButton("始终允许")
        self.btn_reject = QPushButton("拒绝")
        self.btn_edit = QPushButton("编辑参数")
        self.btn_giveup = QPushButton("放弃本轮")
        self.btn_approve.setObjectName("btn-primary")
        self.btn_reject.setObjectName("btn-danger")
        self.btn_giveup.setObjectName("btn-danger")
        self.btn_always.setObjectName("btn-ghost")
        self.btn_edit.setObjectName("btn-ghost")
        if pattern_hint is None and not requester:
            # 无建议档（危险命令/项目外路径）且非子代理 → 禁用；
            # 子代理卡（requester）恒可点（走旧前缀/整工具流，见 _on_always_clicked）
            self.btn_always.setEnabled(False)
        btns1 = QHBoxLayout()
        for b in (self.btn_approve, self.btn_always, self.btn_reject, self.btn_edit, self.btn_giveup):
            b.setMinimumWidth(0)
            btns1.addWidget(b)
        btns1.addStretch(1)
        outer.addLayout(btns1)
        self._btn_row = btns1
        outer.addWidget(self._editor_slot())
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.btn_approve.setFocus()  # 卡片打开即默认焦点（单次 Enter 完成审批）

        self.btn_approve.clicked.connect(lambda: self._decide({"decision": "approve"}))
        self.btn_always.clicked.connect(self._on_always_clicked)
        self.btn_reject.clicked.connect(lambda: self._decide({"decision": "reject"}))
        self.btn_giveup.clicked.connect(self._abandon)
        self.btn_edit.clicked.connect(self._open_editor)
        self.btn_edit.setEnabled(inv.name in ("execute", "write_file", "edit_file"))

    # ---- 始终允许（#362 模式学习：确认系统建议模式，可改窄；「全」= 整工具旧逃生门）
    def _on_always_clicked(self) -> None:
        if self._requester:
            # #362 合规边界：子代理审批不学模式，保留旧「永久放行」语义
            self._legacy_always()
            return
        if not self._pattern_hint:
            # 无建议档（危险命令/项目外路径）：按钮已禁用，防御性无操作
            # （不弹任何决策——「禁用」即「无档可点」，不回落整工具放行）
            return
        row = QHBoxLayout()
        lab = QLabel(f"模式（默认 {self._pattern_hint}）:")
        lab.setObjectName("card-label")
        self._prefix_edit = QLineEdit(self._pattern_hint)
        self._prefix_edit.setObjectName("card-input")
        self._prefix_edit.setFixedWidth(240)
        self._prefix_edit.setFont(md_render.mono_font())
        ok = QPushButton("确认始终允许")
        ok.setObjectName("btn-primary")
        ok.clicked.connect(self._confirm_pattern)
        row.addWidget(lab)
        row.addWidget(self._prefix_edit)
        row.addWidget(ok)
        host = QFrame()
        host.setLayout(row)
        self.layout().insertWidget(self.layout().count() - 1, host)
        host.show()

    def _legacy_always(self) -> None:
        """旧「永久放行」语义（#362 前行为，子代理审批专用）：
        execute → 前缀编辑行（默认 extract_command_prefix）；文件工具 → 整工具放行。"""
        inv = self._inv
        if inv.name == "execute":
            from src.permissions import extract_command_prefix

            cmd = str((inv.args or {}).get("command", ""))
            default_prefix = extract_command_prefix(cmd)
            row = QHBoxLayout()
            lab = QLabel(f"前缀（默认 {default_prefix}）:")
            lab.setObjectName("card-label")
            self._prefix_edit = QLineEdit(default_prefix)
            self._prefix_edit.setObjectName("card-input")
            self._prefix_edit.setFixedWidth(240)
            self._prefix_edit.setFont(md_render.mono_font())
            ok = QPushButton("确认永久放行")
            ok.setObjectName("btn-primary")
            ok.clicked.connect(
                lambda: self._decide(
                    {"decision": "always_approve", "prefix": self._prefix_edit.text().strip() or default_prefix}
                )
            )
            row.addWidget(lab)
            row.addWidget(self._prefix_edit)
            row.addWidget(ok)
            host = QFrame()
            host.setLayout(row)
            self.layout().insertWidget(self.layout().count() - 1, host)
            host.show()
        else:
            self._decide({"decision": "always_approve"})

    def _confirm_pattern(self) -> None:
        from src.approval_patterns import validate_pattern_edit
        from src.tool_call import arg_value

        inv = self._inv
        val = (self._prefix_edit.text() or "").strip()
        if not val:
            return
        if val == "全":
            self._decide({"decision": "always_approve", "prefix": "*"})
            return
        original = (
            arg_value(inv.args or {}, "command", "cmd")
            if inv.name == "execute"
            else arg_value(inv.args or {}, "file_path", "path", "pattern", "command")
        )
        if not validate_pattern_edit(inv.name, val, str(original or "")):
            self._prefix_edit.setText(self._pattern_hint or "")
            return
        self._decide({"decision": "always_approve", "pattern": val})

    # ---- 编辑参数表单（留空=保留原值；execute 单行 / write·edit 多行）
    def _editor_slot(self) -> QFrame:
        slot = QFrame()
        slot.setVisible(False)
        self._editor_box = slot
        return slot

    def _open_editor(self) -> None:
        if self._editor_shown or self._locked:
            return
        self._editor_shown = True
        inv = self._inv
        args = dict(inv.args or {})
        box = self._editor_box
        bl = QVBoxLayout(box)
        bl.setContentsMargins(0, 4, 0, 4)
        label = QLabel("编辑参数（留空 = 保留原值）:")
        label.setObjectName("card-label")
        bl.addWidget(label)
        single_line = inv.name == "execute"
        editors: list[tuple[str, "QLineEdit | QPlainTextEdit"]] = []
        for k, v in args.items():
            kl = QLabel(f"<b>{k}</b>（原值）")
            kl.setObjectName("card-key")
            kl.setTextFormat(Qt.TextFormat.RichText)
            bl.addWidget(kl)
            raw = _clip(v, 400)
            orig = QPlainTextEdit(_soft_break(raw, 48))
            orig.setObjectName("card-orig")
            orig.setReadOnly(True)
            orig.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
            orig.setFont(md_render.mono_font())
            orig.setFixedHeight(60)
            bl.addWidget(orig)
            self._orig_boxes.append((orig, raw))
            if single_line:
                ed: QLineEdit | QPlainTextEdit = QLineEdit(str(v or ""))
            else:
                ed = QPlainTextEdit(str(v or ""))
                ed.setFixedHeight(90)
            ed.setObjectName("card-input")
            ed.setFont(md_render.mono_font())
            bl.addWidget(ed)
            editors.append((k, ed))
        ok = QPushButton("确认编辑后放行")
        ok.setObjectName("btn-primary")
        bl.addWidget(ok)

        def _confirm() -> None:
            edited = dict(args)
            for k, e in editors:
                nv = e.text() if isinstance(e, QLineEdit) else e.toPlainText()
                if nv:  # 留空 = 保留原值（不 strip，保多行）
                    edited[k] = nv
            self._decide({"decision": "edit", "edited": edited})

        ok.clicked.connect(_confirm)
        box.show()

    # ---- gui-ux21：宽度自适应重排（resize 80ms 防抖；offscreen/未布局 width=0 沿用 48 初值）
    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._rewrap_timer.start()

    def _rewrap(self) -> None:
        w = self.width()
        if w <= 0 or w == self._rewrap_width:
            return
        self._rewrap_width = w
        every_mono = md_render.wrap_every(md_render.mono_font(), w)
        if self._path_label is not None:
            self._path_label.setText(
                f"目标: {_soft_break(self._raw_path, md_render.wrap_every(self._path_label.font(), w))}"
            )
        if self._preview_edit is not None:
            self._preview_edit.setPlainText(_soft_break(self._raw_preview, every_mono))
        if self._orig_boxes:
            for box, raw in self._orig_boxes:
                box.setPlainText(_soft_break(raw, every_mono))

    # ---- 决策 / 放弃
    def _decide(self, result: dict) -> None:
        if self._locked:
            return
        self._locked = True
        self._lock_buttons()
        text = {
            "approve": "已放行",
            "always_approve": "已永久放行（写入 jarvis.json）",
            "reject": "已拒绝",
            "edit": "已编辑参数并放行",
        }.get(str(result.get("decision")), "?")
        head = QLabel(f"<b>✓ {text}</b>")
        head.setObjectName("card-done")
        head.setTextFormat(Qt.TextFormat.RichText)
        self.layout().addWidget(head)
        self._on_decision(result)

    def _abandon(self) -> None:
        if self._locked:
            return
        self._locked = True
        self._lock_buttons()
        head = QLabel("<b>已放弃本轮（工具未执行）</b>")
        head.setObjectName("card-deny")
        head.setTextFormat(Qt.TextFormat.RichText)
        self.layout().addWidget(head)
        self._on_abandon()

    def _lock_buttons(self) -> None:
        for b in (self.btn_approve, self.btn_always, self.btn_reject, self.btn_edit, self.btn_giveup):
            b.setEnabled(False)


def _file_diff(inv, runtime):
    """write_file/edit_file/delete → (原值, 新值)，供审批卡片左右对比；其他工具或取不到文件 → None（回落文本预览）。"""
    if inv.name not in ("write_file", "edit_file", "delete"):
        return None
    try:
        from src.tui_format import (
            proposed_file_content,
            read_local_file_text,
            resolve_virtual_path,
        )

        cfg = runtime.config
        fp = inv.path or str((inv.args or {}).get("file_path") or (inv.args or {}).get("path") or "")
        if not (fp and cfg.vault_path and cfg.project_root):
            return None
        local = resolve_virtual_path(
            fp, vault_path=cfg.vault_path, workspace_root=cfg.project_root
        )
        before = read_local_file_text(local)
        after = proposed_file_content(inv, before)
        if before is None and after == "":
            return None
        return before or "", after
    except Exception:
        return None


# ---------------------------------------------------------------- owner 侧装配


class CardAsk:
    """presenter ask_action 实现（有状态）：worker 阻塞 CardSession 等决策；
    另按线程登记停车中的 ask —— 回合被停止/pane 被重建时，wake_parked(tid)
    唤醒阻塞的 ask（放弃，result=None），避免停掉的回合永远卡在
    CardSession.wait、gate 永不 finish、后续消息全部排队不发出（#4）。"""

    def __init__(self, runtime: Any, bridge: Any) -> None:
        self._runtime = runtime
        self._bridge = bridge
        self._cards: dict[str, CardSession] = {}
        self._parked: dict[str, list[tuple[CardSession, Callable[[], None], Any]]] = {}
        self._park_lock = threading.Lock()

    def __call__(self, inv: Any, tid: str) -> dict | None:
        from src.tui_format import permission_preview

        preview = permission_preview(
            inv,
            vault_path=self._runtime.config.vault_path,
            workspace_root=self._runtime.config.project_root,
        )
        cs = CardSession()
        card_id = uuid.uuid4().hex
        self._cards[card_id] = cs
        self._bridge.notify.emit(f"等待审批 {inv.name}…", tid)

        # #378: first-settled-wins 守卫——超时自动拒绝后，旧卡片的迟到点击被忽略
        # （worker 已消费结果；无守卫时 cs.result 会被陈旧决策覆写，且
        # on_decision 与 wake_parked 的既有竞态窗口一并消除）
        settled = {"done": False}

        def on_decision(result: dict) -> None:
            if settled["done"]:
                return
            settled["done"] = True
            cs.result = result
            self._bridge.focus_input.emit(tid)
            cs.event.set()

        def on_abandon() -> None:
            if settled["done"]:
                return
            settled["done"] = True
            cs.result = None
            self._bridge.focus_input.emit(tid)
            cs.event.set()

        diff = _file_diff(inv, self._runtime)
        # ①c 7-tuple：尾位 = 子代理请求方（再水合随 payload 重建）；6-tuple 旧消费方兼容
        # #362 8-tuple：再追加模式建议位（card_widget_from_payload 直读；旧消费方按长度兼容）
        # #362 合规边界：子代理审批（requester 非空）不生成模式建议——卡片走旧
        # 前缀/整工具流（ApprovalCard._legacy_always），模式学习仅限主代理审批。
        from src.approval_patterns import suggest_pattern

        pattern_hint = (
            None
            if getattr(inv, "requester", None)
            else suggest_pattern(inv.name, inv.args, project_root=self._runtime.config.project_root)
        )
        payload = (
            inv, preview, card_id, on_decision, on_abandon, diff,
            getattr(inv, "requester", None), pattern_hint,
        )
        with self._park_lock:
            self._parked.setdefault(tid, []).append((cs, on_abandon, payload))
        # #378 AC3: 审批超时（permissions.approval_timeout_seconds，缺省 600s、
        # ≤0 禁用；permission_state 已由 build_permission_interrupts 注入解析值）
        # ——超时自动拒绝 + 通知（主代理收到 reject 标记、子代理任务以失败
        # 结果回主会话；通知面向用户）。
        from src.approval_queue import approval_timeout_seconds

        timeout_s = approval_timeout_seconds(
            getattr(self._runtime, "permission_state", None)
        )
        try:
            self._bridge.create_card.emit(tid, payload, card_id)
            expired = False
            if timeout_s > 0:
                expired = not cs.event.wait(timeout=timeout_s)
            else:
                cs.event.wait()
            if expired:
                settled["done"] = True
                cs.result = {"decision": "reject"}
                try:
                    self._bridge.notify.emit(
                        f"审批超时（{timeout_s:.0f}s），已自动拒绝：{inv.name}", tid
                    )
                except Exception:  # noqa: BLE001 — 通知失败不影响拒绝决策
                    pass
        finally:
            with self._park_lock:
                entries = self._parked.get(tid)
                if entries:
                    try:
                        entries.remove((cs, on_abandon, payload))
                    except ValueError:  # 已被 wake_parked 整表弹出
                        pass
            self._cards.pop(card_id, None)
        return cs.result

    def wake_parked(self, tid: str) -> int:
        """唤醒线程上所有停车中的 ask：逐个走 on_abandon（放弃 =「放弃本轮」
        按钮的结果，worker 侧 resume 收到 None 即放弃本轮），返回唤醒条数。
        线程无停车/已唤醒过 = 0（幂等，可重复调用）。"""
        with self._park_lock:
            entries = self._parked.pop(tid, [])
        for _cs, _on_abandon, _payload in entries:
            _on_abandon()
        return len(entries)

    def parked_payloads(self, tid: str) -> list:
        """#41：本 thread 停车中的审批卡 payload 只读快照（卡片再水合用）。

        停车期间 payload 随 _parked 条目保留（ADR-0011 后台续跑：worker 阻塞在
        CardSession.wait，pane 可任意销毁重建）；_ensure_pane 冷建 pane 时据此
        把卡片重新挂回，审批不停摆。"""
        with self._park_lock:
            return [pl for _cs, _ab, pl in self._parked.get(tid, [])]


def make_card_ask(runtime, bridge) -> Callable[[Any, str], dict | None]:
    """presenter 的 ask_action 工厂：返回 CardAsk 可调用对象
    （旧签名不变，presenter_wiring / card_widget_from_payload 零改动；
    状态从闭包挪到实例，暴露 wake_parked 供停止/重建路径唤醒停车）。"""
    return CardAsk(runtime, bridge)
def _suggest_for_payload(payload) -> str | None:
    """#362: 由 payload 的 inv 现算模式建议（再水合/旧载荷路径）。

    5–7-tuple 旧载荷不携带 runtime（尾位是 requester 等语义位，不能错位取），
    project_root=None → fail-safe 不生成建议；7-tuple 且 requester 非空
    （子代理审批）→ #362 合规边界直接 None（卡片走旧前缀/整工具流）。
    8-tuple（CardAsk 注入 pattern_hint 位）不走本函数。
    """
    from src.approval_patterns import suggest_pattern

    try:
        if len(payload) > 6 and payload[6]:
            return None  # 子代理审批：不学模式
        inv = payload[0]
        return suggest_pattern(inv.name, inv.args)
    except Exception:
        return None


def card_widget_from_payload(payload) -> ApprovalCard:
    """UiBridge.create_card 载荷 → ApprovalCard（主线程构造入 pane）。

    ①c: 支持 7-tuple（尾位 = 子代理 requester）；6/5-tuple 向后兼容（requester=None）。
    #362: 8-tuple（尾位 = 模式建议，CardAsk 注入）；5–7-tuple 旧载荷现算建议，
    不可生成 → None（禁用「始终允许」档）。"""
    inv, preview, _card_id, on_decision, on_abandon = payload[:5]
    diff = payload[5] if payload[5:] else None
    requester = payload[6] if len(payload) > 6 else None
    pattern_hint = payload[7] if len(payload) > 7 else _suggest_for_payload(payload)
    return ApprovalCard(
        inv, preview, on_decision, on_abandon, diff=diff, requester=requester,
        pattern_hint=pattern_hint,
    )
