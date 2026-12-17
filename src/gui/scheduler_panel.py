"""定时任务面板（工单 10 + 工单 04 + 工单 05）：

- 工单 10：schedules/*.json 增删 = 加删文件；启用开关写回 enabled；
  热重载 = gate.reload（kernel reload_schedules）；未启用 scheduler 时面板只读提示。
- 工单 04：任务编辑器全闭环——增 / 删 / 改 / enable，编辑器覆盖全部字段
  （含 D4：autonomy / full_autonomy / goal / goal_max_turns / catch_up / at），
  保存走 validate_task_data（坏 cron / 坏 save_path / 坏 JSON 拦截，明确报错）；#218：save_path 为输出目录（产物 <task_id>-<stamp>.md 写目录下）
  + atomic_write_task（临时文件 → rename，旧版留 .bak，中途异常无半截文件，可恢复）；
  写入后自动热重载（gate.reload 既有通道）+ 面板任务列表自动刷新。
- 工单 05：行历史列（读 runs.jsonl 最近 3 条：时间/状态/AI 判定，三态可区分，
  全量明细进 tooltip）+「立即运行」按钮（scheduler.run_task_now 不经 cron，
  与 cron tick 同一执行 kernel 与审计；on_done → refresh_scheduler 信号 → 历史列自动刷新）。
- 工单 08（#157）：autonomy 列（strict/proxy/proxy+review；断路器降级标红 + 人工恢复入口）
  + proxy 判定摘要列（最近 N 判定链 + reasoning 摘要，数据源 runs.jsonl；全量明细进 tooltip）。
"""
from __future__ import annotations

import json
from pathlib import Path

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from src import goals as _goals
from src import sched_autonomy as _sched_autonomy
from src import sched_goals as _sched_goals
from src import sched_meta as _sched_meta
from src import scheduler as _sched
from src.proxy_decide import AUTONOMY_CHOICES
from src.scheduler import set_task_enabled  # noqa: F401  (tests/test_gui_ticket10 从本模块导入)  # 工单 04: 实现下沉 src/scheduler

_DEFAULT_CRON = "0 8 * * *"
_DEFAULT_SAVE_PATH = "vault:Inbox/"
# #218: save_path 是输出目录（产物 <task_id>-<stamp>.md 写目录下），非文件路径
_DEFAULT_GOAL_MAX_TURNS = 200  # 与 goals.DEFAULT_GOAL_MAX_TURNS 对齐


def load_task_rows(schedules_dir) -> list[dict]:
    """读全部任务文件（含 disabled，面板可看可切；*.example 跳过；坏 JSON 记坏行）。"""
    rows: list[dict] = []
    d = Path(schedules_dir)
    if not d.exists():
        return rows
    for path in sorted(d.glob("*.json")):
        if ".example." in path.name:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            rows.append(
                {
                    "file": path.name,
                    "id": str(data.get("id") or ""),
                    "name": str(data.get("id", path.stem)),
                    "cron": str(data.get("cron", "")),
                    "enabled": bool(data.get("enabled", True)),
                    "save_path": str(data.get("save_path", "")),
                    "autonomy": str(data.get("autonomy", "proxy")),
                    "goal": bool(str(data.get("goal") or "").strip()),
                    "path": path,
                    "bad": False,
                }
            )
        except (json.JSONDecodeError, OSError):
            rows.append(
                {"file": path.name, "id": "", "name": path.stem, "cron": "", "enabled": False,
                 "save_path": "", "autonomy": "proxy", "goal": False, "path": path, "bad": True}
            )
    return rows


class TaskEditorDialog(QDialog):
    """任务编辑器（工单 04）：增 / 改全字段编辑，校验 + 原子写 + .bak。

    - 编辑模式：从文件 JSON 预填，未知键原样带回写（数据保真）；
    - 可选字段（requirements / goal / at）为空则丢弃键，full_autonomy / catch_up
      为 False 时丢弃键；autonomy 恒显式写出；goal_max_turns 缺省 200；
    - save() 返回 "" = 成功（调用方 accept 关框）；非空 = 错误消息
      （框保持打开，错误行显红字）——坏 cron / 坏 save_path / 同名撞车均拦截。
    """

    def __init__(
        self,
        presenter,
        data: dict | None = None,
        existing_path: Path | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._presenter = presenter
        self._existing = Path(existing_path) if existing_path else None
        self._data = dict(data) if isinstance(data, dict) else {}
        self.written_path: Path | None = None
        self.written_data: dict = {}
        self.setWindowTitle("编辑定时任务" if self._existing else "新建定时任务")
        self.resize(560, 500)

        form = QFormLayout()
        self.id_edit = QLineEdit(str(self._data.get("id", "")))
        self.id_edit.setPlaceholderText("如 daily-news（字母/数字/_.-，不能含空格）")
        self.task_edit = QPlainTextEdit()
        self.task_edit.setPlainText(str(self._data.get("task", "")))
        self.task_edit.setFixedHeight(60)
        self.cron_edit = QLineEdit(str(self._data.get("cron", _DEFAULT_CRON)))
        self.cron_edit.setPlaceholderText("5 段 cron，如 0 8 * * *")
        self.savepath_edit = QLineEdit(str(self._data.get("save_path", _DEFAULT_SAVE_PATH)))
        self.savepath_edit.setPlaceholderText(_DEFAULT_SAVE_PATH + "（输出目录；产物写目录下 <task_id>-<stamp>.md）")
        self.enabled_cb = QCheckBox("启用")
        self.enabled_cb.setChecked(bool(self._data.get("enabled", True)))
        self.req_edit = QLineEdit(str(self._data.get("requirements", "")))
        self.req_edit.setPlaceholderText("可选：执行要求")
        self.autonomy_combo = QComboBox()
        self.autonomy_combo.addItems(list(AUTONOMY_CHOICES))
        cur = str(self._data.get("autonomy", "proxy"))
        idx = self.autonomy_combo.findText(cur)
        self.autonomy_combo.setCurrentIndex(max(0, idx))
        self.fullauto_cb = QCheckBox("full autonomy（跳过地板清单，AI 主判直放行）")
        self.fullauto_cb.setChecked(bool(self._data.get("full_autonomy")))
        self.goal_edit = QLineEdit(str(self._data.get("goal", "")))
        self.goal_edit.setPlaceholderText("可选：目标描述（达成后自动续跑预算内）")
        self.turns_spin = QSpinBox()
        self.turns_spin.setRange(1, 9999)
        self.turns_spin.setToolTip("目标自动续跑最多回合（缺省 200）")
        g = self._data.get("goal_max_turns")
        self.turns_spin.setValue(g if isinstance(g, int) and not isinstance(g, bool) and 1 <= g <= 9999 else _DEFAULT_GOAL_MAX_TURNS)
        self.catchup_cb = QCheckBox("catch up（停机错过的到点任务补跑）")
        self.catchup_cb.setChecked(bool(self._data.get("catch_up")))
        self.at_edit = QLineEdit(str(self._data.get("at", "")))
        self.at_edit.setPlaceholderText("可选：一次性执行时间 ISO 8601，如 2026-12-31T08:00:00Z")
        for w in (
            self.id_edit, self.task_edit, self.cron_edit, self.savepath_edit,
            self.enabled_cb, self.req_edit, self.autonomy_combo, self.fullauto_cb,
            self.goal_edit, self.turns_spin, self.catchup_cb, self.at_edit,
        ):
            form.addRow(w)
        self._err_label = QLabel("")
        self._err_label.setWordWrap(True)
        self._err_label.setStyleSheet("color: red;")
        form.addRow(self._err_label)

        root = QVBoxLayout(self)
        root.addLayout(form)
        bar = QHBoxLayout()
        bar.addStretch(1)
        btn_save = QPushButton("保存")
        btn_save.setDefault(True)
        btn_save.clicked.connect(self._on_save)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        bar.addWidget(btn_save)
        bar.addWidget(btn_cancel)
        root.addLayout(bar)

    def build_data(self) -> dict:
        """按编辑框内容生成任务 dict（未知键保真；可选字段置空即丢键）。"""
        d = dict(self._data)
        d["id"] = self.id_edit.text().strip()
        d["task"] = self.task_edit.toPlainText().strip()
        d["cron"] = self.cron_edit.text().strip()
        d["save_path"] = self.savepath_edit.text().strip() or _DEFAULT_SAVE_PATH
        d["enabled"] = self.enabled_cb.isChecked()
        req = self.req_edit.text().strip()
        if req:
            d["requirements"] = req
        else:
            d.pop("requirements", None)
        d["autonomy"] = self.autonomy_combo.currentText()
        if self.fullauto_cb.isChecked():
            d["full_autonomy"] = True
        else:
            d.pop("full_autonomy", None)
        goal = self.goal_edit.text().strip()
        if goal:
            d["goal"] = goal
        else:
            d.pop("goal", None)
        d["goal_max_turns"] = int(self.turns_spin.value())
        if self.catchup_cb.isChecked():
            d["catch_up"] = True
        else:
            d.pop("catch_up", None)
        at = self.at_edit.text().strip()
        if at:
            d["at"] = at
        else:
            d.pop("at", None)
        return d

    def save(self) -> str:
        """校验 + 原子写（.bak）。成功返回 "" 并记录 written_path / written_data；
        失败把错误写进错误行并返回同一消息（框不关）。"""
        data = self.build_data()
        sched_dir = Path(self._presenter.runtime.config.schedules_dir)
        try:
            _sched.validate_task_data(
                data,
                schedules_dir=sched_dir,
                ignore_file=(self._existing.name if self._existing else None),
            )
            target = self._existing if self._existing else sched_dir / f"{data['id']}.json"
            _sched.atomic_write_task(target, data)
        except _sched.ScheduleConfigError as exc:
            self._err_label.setText(str(exc))
            return str(exc)
        self._err_label.clear()
        self.written_path = target
        self.written_data = data
        return ""

    def _on_save(self) -> None:
        if self.save() == "":
            self.accept()

    def result_id(self) -> str:
        return str(self.written_data.get("id", ""))


class SchedulerPanel(QDialog):
    """定时任务面板：任务清单（enable 开关 / 编辑 / 删除 / 新建，写回自动热重载 + 自动刷新）
    + 单 scheduler 门控状态。"""

    def __init__(self, presenter, parent=None) -> None:
        super().__init__(parent)
        self.presenter = presenter
        self.setWindowTitle("定时任务（schedules/ 目录，增删 = 加删文件）")
        self.resize(640, 420)
        root = QVBoxLayout(self)

        cfg = presenter.runtime.config
        self._dir = cfg.schedules_dir
        self._rows = load_task_rows(self._dir)
        self._row_widgets: list[QWidget] = []
        self._proposal_widgets: list[QWidget] = []
        self._last_dialog: TaskEditorDialog | None = None
        # 工单 05：立即运行完成 on_done（worker 线程）→ refresh_scheduler 信号
        # （queued）→ 本线程 _refresh 刷新历史列（信号无载荷，面板自读 runs.jsonl）
        self.presenter.bridge.refresh_scheduler.connect(self._refresh)

        self._rows_layout = QVBoxLayout()
        root.addLayout(self._rows_layout, stretch=1)
        self._proposals_layout = QVBoxLayout()
        root.addLayout(self._proposals_layout)
        self._refresh()

        note = QLabel(
            "门控状态: "
            + ("已启用（本进程 --scheduled）" if presenter.runtime.gate.enabled
               else "未启用（重启 app 加 --scheduled 才运行定时任务）")
        )
        note.setObjectName("hint-note")
        root.addWidget(note)

        bar = QHBoxLayout()
        btn_new = QPushButton("＋ 新建任务")
        btn_new.clicked.connect(self._new_task)
        bar.addWidget(btn_new)
        btn_template = QPushButton("安装模板")
        btn_template.clicked.connect(self._install_template)
        bar.addWidget(btn_template)
        btn_proposals = QPushButton("生成提案")
        btn_proposals.clicked.connect(self._generate_proposals)
        bar.addWidget(btn_proposals)
        bar.addStretch(1)
        self.btn_reload = QPushButton("热重载（reload-schedules）")
        self.btn_reload.clicked.connect(self._reload)
        bar.addWidget(self.btn_reload)
        root.addLayout(bar)

    def _refresh(self) -> None:
        """清空旧行部件并按最新 load_task_rows 重建（写回后列表自动刷新）；
        同时重建元规划提案区（工单 09，#158）。"""
        for w in self._row_widgets:
            w.setParent(None)
            w.deleteLater()
        self._row_widgets = []
        for w in self._proposal_widgets:
            w.setParent(None)
            w.deleteLater()
        self._proposal_widgets = []
        self._rows = load_task_rows(self._dir)
        for row in self._rows:
            w = self._build_row(row)
            self._row_widgets.append(w)
            self._rows_layout.addWidget(w)
        if not self._rows:
            label = QLabel("（暂无定时任务：点「＋ 新建任务」或在 schedules/ 目录加 JSON 文件）")
            self._row_widgets.append(label)
            self._rows_layout.addWidget(label)
        self._refresh_proposals()

    def _build_row(self, row: dict) -> QWidget:
        """两行布局：上 = 勾选 + 名称/cron + 按钮；下（工单 05）= 历史列 dim 小字（tooltip 全量）。"""
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        h = QHBoxLayout()
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(4)
        cb = QCheckBox()
        cb.setChecked(row["enabled"])
        if row.get("bad"):
            cb.setEnabled(False)
        else:
            cb.toggled.connect(lambda on, r=row: self._toggle(r, on))
        h.addWidget(cb)
        cron_txt = ""
        if row["cron"]:
            try:
                cron_txt = _sched.describe_cron(row["cron"])
            except Exception:  # noqa: BLE001
                cron_txt = row["cron"]
        label = QLabel(f"{row['name']}（{row['file']}）  {cron_txt}" + ("  [坏文件]" if row.get("bad") else ""))
        h.addWidget(label, stretch=1)
        if not row.get("bad"):
            # 工单 08（#157）：autonomy 列——断路器降级 → strict 标红 + 人工恢复入口
            downgraded = _sched_autonomy.is_downgraded(self._dir, row["id"])
            eff = _sched_autonomy.effective_autonomy(row, self._dir)
            if downgraded:
                autonomy_label = QLabel(
                    f"autonomy: {eff}（断路器降级，原 {row.get('autonomy', 'proxy')}）"
                )
                autonomy_label.setStyleSheet("color: red;")
            else:
                autonomy_label = QLabel(f"autonomy: {eff}")
            h.addWidget(autonomy_label)
            if downgraded:
                btn_restore = QPushButton("恢复 autonomy")
                btn_restore.clicked.connect(lambda _=False, r=row: self._restore_task_row(r))
                h.addWidget(btn_restore)
        if row.get("goal") and not row.get("bad"):
            try:
                st = _sched_goals.goal_state(row["name"])
            except Exception:  # 目标记录损坏不影响面板
                st = None
            if st is not None:
                label.setText(label.text() + f"  [目标: {_goals.GOAL_STATUS_CN.get(st, st)}]")
            if st == "blocked":
                btn_resume = QPushButton("续跑")
                btn_resume.clicked.connect(lambda _=False, r=row: self._resume_task_row(r))
                h.addWidget(btn_resume)
        if not row.get("bad"):
            btn_now = QPushButton("立即运行")
            btn_now.clicked.connect(lambda _=False, r=row: self._run_task_now(r))
            h.addWidget(btn_now)
        btn_edit = QPushButton("编辑")
        btn_edit.clicked.connect(lambda _=False, r=row: self._edit_task(r))
        btn_del = QPushButton("删除")
        btn_del.clicked.connect(lambda _=False, r=row: self._delete_task(r))
        h.addWidget(btn_edit)
        h.addWidget(btn_del)
        v.addLayout(h)
        if not row.get("bad"):
            # 工单 05：历史列（最近 3 条运行，三态文案；tooltip 全量 + AI 判定 + 错误）
            hist = QLabel(_sched_autonomy.format_run_history_line(self._dir, row["id"]))
            hist.setStyleSheet("color: gray;")
            hist.setToolTip(_sched_autonomy.format_run_history_tooltip(self._dir, row["id"]))
            v.addWidget(hist)
            # 工单 08（#157）：proxy 判定摘要列（数据源 runs.jsonl；全量明细进 tooltip）
            proxy_sum = QLabel(_sched_autonomy.format_proxy_summary_line(self._dir, row["id"]))
            proxy_sum.setStyleSheet("color: gray;")
            proxy_sum.setToolTip(_sched_autonomy.format_run_history_tooltip(self._dir, row["id"]))
            v.addWidget(proxy_sum)
        return w

    def _commit(self, msg: str) -> None:
        """写回公共后路：自动热重载（gate.reload 既有通道）+ 行刷新 + 通知。"""
        try:
            text = self.presenter.runtime.gate.reload()
        except Exception as exc:  # noqa: BLE001
            text = f"热重载失败: {exc}"
        self._refresh()
        self.presenter.bridge.notify.emit(msg, "")
        self.presenter.bridge.notify.emit(text, "")

    def _new_task(self) -> None:
        dlg = TaskEditorDialog(self.presenter, parent=self)
        self._last_dialog = dlg
        if dlg.exec() == QDialog.Accepted:
            self._commit(f"新建定时任务 {dlg.result_id()}（{dlg.written_path.name}）")

    def _install_template(self) -> None:
        """安装内置定时任务模板到 schedules/（工单 10）：选择模板 → 落盘 → _commit 热重载。"""
        from src import sched_templates

        names = sched_templates.list_templates()
        choice, _ok = QInputDialog.getItem(self, "安装模板", "模板:", names, 0, False)
        if not choice:
            return
        try:
            msg = sched_templates.install_template(choice, self.presenter.runtime.config.schedules_dir)
        except sched_templates.TemplateNotFound as exc:
            self.presenter.bridge.notify.emit(f"未知模板: {exc}", "")
            return
        except Exception as exc:  # noqa: BLE001
            self.presenter.bridge.notify.emit(f"模板安装失败: {exc}", "")
            return
        self._commit(f"模板已安装 {choice}：{msg}")

    def _edit_task(self, row: dict) -> None:
        try:
            data = json.loads(row["path"].read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("不是 JSON 对象")
        except (json.JSONDecodeError, OSError, ValueError) as exc:
            self.presenter.bridge.notify.emit(
                f"{row['file']} 不是合法 JSON 任务文件（{exc}），无法打开编辑；"
                "可删除后重建。",
                "",
            )
            return
        dlg = TaskEditorDialog(self.presenter, data=data, existing_path=row["path"], parent=self)
        self._last_dialog = dlg
        if dlg.exec() == QDialog.Accepted:
            self._commit(f"更新定时任务 {dlg.result_id()}（{dlg.written_path.name}）")

    def _delete_task(self, row: dict) -> None:
        try:
            bak = _sched.delete_task_file(row["path"])
        except Exception as exc:  # noqa: BLE001
            self.presenter.bridge.notify.emit(f"删除失败: {exc}", "")
            self._refresh()
            return
        self._commit(f"删除定时任务 {row['name']}（旧版存 {bak.name}，可恢复）")

    def _toggle(self, row: dict, on: bool) -> None:
        try:
            _sched.set_task_enabled(row["path"], on)
        except Exception as exc:  # noqa: BLE001
            self.presenter.bridge.notify.emit(f"写回失败: {exc}", "")
            self._refresh()
            return
        self._commit(f"定时任务 {row['name']} {'已启用' if on else '已停用'}（写回 {row['file']}）")

    def _resume_task_row(self, row: dict) -> None:
        """工单 07：blocked 目标一键续跑（确认对话框 → sched_goals.resume_goal）。"""
        box = QMessageBox(self)
        box.setWindowTitle("续跑目标")
        box.setText(
            f"确认续跑定时任务 {row['name']} 的目标？确认后目标回到 active，"
            "下个 cron tick 自动续跑（[目标续跑] 语义）。"
        )
        box.setStandardButtons(QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel)
        if box.exec() != QMessageBox.StandardButton.Ok:
            return
        try:
            err = _sched_goals.resume_goal(row["name"])
        except Exception as exc:  # 续跑失败不炸面板
            err = f"续跑失败：{exc}"
        if err:
            self.presenter.bridge.notify.emit(err, "")
            self._refresh()
        else:
            self._commit(f"定时任务 {row['name']} 目标已解除 blocked，下个 cron tick 自动续跑")

    def _generate_proposals(self) -> None:
        """工单 09（#158）：面板内跑元规划生成提案（plan 阶段零任务文件写）。"""
        try:
            text = _sched_meta.run_meta_planning(self._dir)
        except Exception as exc:  # 生成失败不炸面板
            text = f"元规划生成失败: {exc}"
        self._refresh_proposals()
        self.presenter.bridge.notify.emit(text, "")

    def _refresh_proposals(self) -> None:
        """清旧提案行部件并按 load_pending_proposals 重建（工单 09，#158）。"""
        for w in self._proposal_widgets:
            w.setParent(None)
            w.deleteLater()
        self._proposal_widgets = []
        props = _sched_meta.load_pending_proposals(self._dir)
        if not props:
            label = QLabel("（暂无元规划提案）")
            self._proposal_widgets.append(label)
            self._proposals_layout.addWidget(label)
            return
        header = QLabel(f"<b>元规划提案（{len(props)} 条）:</b>")
        self._proposal_widgets.append(header)
        self._proposals_layout.addWidget(header)
        for prop in props:
            w = self._build_proposal_row(prop)
            self._proposal_widgets.append(w)
            self._proposals_layout.addWidget(w)

    def _build_proposal_row(self, prop: dict) -> QWidget:
        """一条提案一行：kind 标签 + 任务 id + 理由截断 + [批准] [拒绝] 按钮。"""
        kind = str(prop.get("kind") or "")
        tags = {"retire": "【退役】", "tune": "【调参】", "create": "【新建】"}
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        label = QLabel(
            f"{tags.get(kind, '[' + kind + ']')} {prop.get('task_id', '?')}: "
            f"{str(prop.get('reason') or '')[:60]}"
        )
        h.addWidget(label)
        btn_approve = QPushButton("批准")
        btn_approve.clicked.connect(lambda _=False, p=prop: self._approve_proposal(p))
        h.addWidget(btn_approve)
        btn_reject = QPushButton("拒绝")
        btn_reject.clicked.connect(lambda _=False, p=prop: self._reject_proposal(p))
        h.addWidget(btn_reject)
        return w

    def _approve_proposal(self, prop: dict) -> None:
        """工单 09（#158）：批准提案 → apply_proposal（任务文件写走工单 04 原子通道）→ _commit 热重载闭环。"""
        box = QMessageBox(self)
        box.setWindowTitle("批准元规划提案")
        box.setText(
            f"确认对任务 {prop.get('task_id', '?')} 执行 {prop.get('kind', '')} 提案？\n"
            f"{str(prop.get('reason') or '')[:120]}"
        )
        box.setStandardButtons(QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel)
        if box.exec() != QMessageBox.StandardButton.Ok:
            return
        msg, changed = _sched_meta.apply_proposal(self._dir, prop)
        if not changed:
            self.presenter.bridge.notify.emit(msg, "")
            self._refresh_proposals()
            return
        self._commit(msg)
        self._refresh_proposals()

    def _reject_proposal(self, prop: dict) -> None:
        """工单 09（#158）：拒绝提案 → 仅归档（零任务文件写，留痕 .proposals/archive/）。"""
        msg, _changed = _sched_meta.reject_proposal(self._dir, prop)
        self.presenter.bridge.notify.emit(msg, "")
        self._refresh_proposals()

    def _reload(self) -> None:
        text = self.presenter.runtime.gate.reload()
        self.presenter.bridge.notify.emit(text, "")

    def _restore_task_row(self, row: dict) -> None:
        """工单 08（#157）：断路器降级任务人工确认恢复（只动 downgrades.jsonl，
        不走 gate.reload/_commit；恢复后刷新行 + notify）。"""
        box = QMessageBox(self)
        box.setWindowTitle("恢复 autonomy")
        box.setText(
            f"确认把任务 {row['id']} 恢复为原 autonomy 档（{row.get('autonomy', 'proxy')}）？"
            "确认后断路器降级态解除。"
        )
        box.setStandardButtons(QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel)
        if box.exec() != QMessageBox.StandardButton.Ok:
            return
        text = _sched_autonomy.restore_task(self._dir, row["id"])
        self._refresh()
        self.presenter.bridge.notify.emit(text, "")

    def _run_task_now(self, row: dict) -> None:
        """工单 05「立即运行」：不经 cron，scheduler.run_task_now 与 cron tick 同 kernel
        同审计；完成结算走 on_done → refresh_scheduler（历史列自动刷新）。"""
        if row.get("bad"):
            self.presenter.bridge.notify.emit(
                f"{row['file']} 不是合法任务文件，无法立即运行", ""
            )
            return
        try:
            data = json.loads(row["path"].read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("不是 JSON 对象")
        except (json.JSONDecodeError, OSError, ValueError) as exc:
            self.presenter.bridge.notify.emit(
                f"{row['file']} 不是合法 JSON 任务文件（{exc}），无法运行", ""
            )
            return
        runtime = self.presenter.runtime
        if runtime.agent is None:
            self.presenter.bridge.notify.emit("代理未就绪，无法立即运行", "")
            return
        task = {"file": row["file"], **data}
        try:
            _sched.run_task_now(runtime.agent, runtime.config, task, on_done=self._on_task_done)
        except Exception as exc:  # 启动失败不炸面板
            self.presenter.bridge.notify.emit(f"立即运行启动失败: {exc}", "")
            return
        self.presenter.bridge.notify.emit(
            f"定时任务 {row['name']} 立即运行已启动（后台执行，完成后历史列自动刷新）", ""
        )

    def _on_task_done(self, task: dict, ok: bool, detail: str, status: str = "") -> None:
        """立即运行结算（worker 线程 on_done）：通知 + refresh_scheduler 信号；
        只发信号不碰 widget（面板刷新回 UI 线程 _refresh）。"""
        tid = str(task.get("id") or "")
        if status == "pending":
            word = "等待审批（pending）"
        elif status == "skipped":
            word = "已跳过"
        else:
            word = "成功" if ok else "未成功"
        self.presenter.bridge.notify.emit(
            f"定时任务 {tid} 立即运行 {word}：{detail}", ""
        )
        self.presenter.bridge.refresh_scheduler.emit()
