"""#407 目标历史 + 长 objective 编辑——存储 / 命令展示 / @文件 / GUI 编辑对话框。

AC①：完成清除后历史可查且 complete 字段齐全；超 20 条只留最近 20。
AC②：GUI 编辑框保存 → objective 更新 + 目标变更注入 kick（等价集成测试）。
AC③：@文件 create/edit 成功；超限/缺失 → 明确提示、目标不变（不静默截断）。
纪律：自建目录（tests/_goal_harness.goal_tmp），禁 tmp_path/tempfile.mkdtemp；
GUI offscreen + wait_until 有界等待（不 sleep 盲等）。
"""
from __future__ import annotations

import json
import os
import shutil
import uuid
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from src import commands, goals
from tests._goal_harness import goal_tmp
from tests.test_goal_immediate import _gui_hermetic, _gui_win
from tests.test_gui_presenter import wait_until

# ---------- fixtures ----------


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def goal_store(monkeypatch):
    """goals.json 全局存储隔离（test_goal_immediate 同构）：仓库根自建目录 + JARVIS_HOME。"""
    base = str(Path(__file__).resolve().parents[1] / ".scratch" / "goal-history-edit-tmp" / str(uuid.uuid4()))
    os.makedirs(base, exist_ok=True)
    target = Path(base) / "goals.json"
    monkeypatch.setattr(goals, "goals_path", lambda: target)
    monkeypatch.setenv("JARVIS_HOME", str(base))
    try:
        yield Path(base)
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _p(d: Path) -> Path:
    return d / "goals.json"


# ---------- AC① 存储层：历史条目与生命周期 ----------


def test_history_complete_then_clear_keeps_full_entry():
    """AC①：complete（带审计）→ clear 后历史可查，complete 字段齐全且不双记。"""
    with goal_tmp("hist-complete") as d:
        p = _p(d)
        goals.goal_set(path=p, thread_id="t1", objective="修好 CI", max_turns=5)
        goals.goal_note_turn(path=p, thread_id="t1")
        goals.goal_note_tokens(path=p, thread_id="t1", delta=1200)
        goals.goal_complete(
            path=p, thread_id="t1", audit_evidence="pytest 全绿",
            audit_conclusion="PASS", audit_details="逐条核对通过",
        )
        goals.goal_clear(path=p, thread_id="t1")
        hist = goals.goal_history(p, "t1")
        assert len(hist) == 1, "终态迁移已记录，clear 经 goal_id 去重不得双记"
        e = hist[0]
        assert e["objective"] == "修好 CI"
        assert e["status"] == "complete" and e["ended_by"] == "complete"
        assert e["turns_used"] == 1 and e["max_turns"] == 5
        assert e["tokens_used"] == 1200
        assert e["audit_evidence"] == "pytest 全绿"
        assert e["audit_conclusion"] == "PASS"
        assert e["started_at"] and e["ended_at"]
        # 墓碑 + sibling 历史键共存；load_goals 只收 dict 值 → 历史键对其透明
        raw = json.loads(p.read_text(encoding="utf-8"))
        assert raw["t1"] == 1 and "history:t1" in raw
        assert "history:t1" not in goals.load_goals(p)


def test_history_budget_limited_entry():
    """终态迁移 budget_limited 同样入历史（ended_by=budget_limited）。"""
    with goal_tmp("hist-budget") as d:
        p = _p(d)
        goals.goal_set(path=p, thread_id="t-b", objective="跑分", token_budget=100)
        goals.goal_mark_budget_exhausted(path=p, thread_id="t-b", kind="tokens")
        hist = goals.goal_history(p, "t-b")
        assert len(hist) == 1
        assert hist[0]["status"] == "budget_limited"
        assert hist[0]["ended_by"] == "budget_limited"


def test_history_clear_active_records_status():
    """在途清除 → 条目 status=active、ended_by=clear（历史覆盖任意状态清除）。"""
    with goal_tmp("hist-clear-active") as d:
        p = _p(d)
        goals.goal_set(path=p, thread_id="t-c", objective="B")
        goals.goal_clear(path=p, thread_id="t-c")
        hist = goals.goal_history(p, "t-c")
        assert len(hist) == 1
        assert hist[0]["status"] == "active" and hist[0]["ended_by"] == "clear"


def test_history_cap_keeps_latest_20():
    """AC①：超 20 条只留最近 20（旧→新序，截尾留最新）。"""
    with goal_tmp("hist-cap") as d:
        p = _p(d)
        for i in range(25):
            goals.goal_set(path=p, thread_id="t2", objective=f"obj{i}")
            goals.goal_complete(path=p, thread_id="t2", audit_evidence="e")
            goals.goal_clear(path=p, thread_id="t2")
        hist = goals.goal_history(p, "t2")
        assert len(hist) == 20
        assert hist[0]["goal_id"] == 6 and hist[-1]["goal_id"] == 25
        assert [h["goal_id"] for h in hist] == list(range(6, 26))


def test_history_legacy_file_and_corrupt_entries():
    """旧 goals.json 无历史键 → 空历史；损坏列表元素容错丢弃。"""
    with goal_tmp("hist-legacy") as d:
        legacy = _p(d)
        legacy.write_text(
            json.dumps({"t9": {"thread_id": "t9", "goal_id": 1, "objective": "old",
                               "status": "active", "turns_used": 0, "max_turns": 5}}),
            encoding="utf-8",
        )
        assert goals.goal_history(legacy, "t9") == []
        assert goals.goal_status(legacy, "t9").objective == "old"
        # 损坏历史键（非 list / 混入非 dict 元素）→ 容错
        legacy.write_text(
            json.dumps({"history:t9": "junk", "t8": 2}), encoding="utf-8"
        )
        assert goals.goal_history(legacy, "t9") == []
        legacy.write_text(
            json.dumps({"history:t9": ["junk", 42, {"goal_id": 1, "objective": "ok"}]}),
            encoding="utf-8",
        )
        hist = goals.goal_history(legacy, "t9")
        assert len(hist) == 1 and hist[0]["objective"] == "ok"


# ---------- 命令层：/goal history 展示 ----------


def test_history_empty_guidance():
    with goal_tmp("hist-empty") as d:
        text = commands.goal_command_text("t-none", "/goal history", _p(d))
        assert "暂无目标历史" in text and "20" in text


def test_history_list_and_detail():
    with goal_tmp("hist-list") as d:
        p = _p(d)
        long_obj = "这是一个特别长的目标描述" * 8  # >60 字符 → 摘要截断
        goals.goal_set(path=p, thread_id="t-h", objective=long_obj, max_turns=5)
        goals.goal_note_turn(path=p, thread_id="t-h")
        goals.goal_complete(path=p, thread_id="t-h", audit_evidence="全绿", audit_conclusion="PASS")
        goals.goal_clear(path=p, thread_id="t-h")
        listing = commands.goal_command_text("t-h", "/goal history", p)
        assert "#1" in listing and "[已完成]" in listing and "…" in listing
        assert "旧→新" in listing
        detail = commands.goal_command_text("t-h", "/goal history 1", p)
        assert long_obj in detail, "详情须含 objective 全文（不截断）"
        assert "审计证据：全绿" in detail and "审计结论：PASS" in detail
        assert "开始" in detail and "结束" in detail and "goal_id 1" in detail


def test_history_bad_index_and_overlong_args():
    with goal_tmp("hist-bad") as d:
        p = _p(d)
        goals.goal_set(path=p, thread_id="t-x", objective="o")
        goals.goal_complete(path=p, thread_id="t-x", audit_evidence="e")
        assert "越界" in commands.goal_command_text("t-x", "/goal history 0", p)
        assert "越界" in commands.goal_command_text("t-x", "/goal history 99", p)
        assert "非法序号" in commands.goal_command_text("t-x", "/goal history abc", p)
        assert commands.goal_command_text("t-x", "/goal history 1 2", p) == commands._GOAL_USAGE


def test_history_never_kicks():
    """历史查询只读：永不产续跑 kick（含存在 active 目标时）。"""
    with goal_tmp("hist-kick") as d:
        p = _p(d)
        assert commands.goal_kick_prompt("t-k", "/goal history", p) is None
        goals.goal_set(path=p, thread_id="t-k", objective="o")
        assert commands.goal_kick_prompt("t-k", "/goal history", p) is None


# ---------- AC③ @文件 objective 读入 ----------


def _write(d: Path, name: str, content: str) -> Path:
    f = d / name
    f.write_text(content, encoding="utf-8")
    return f


def test_file_create_success_strips_content():
    with goal_tmp("file-create") as d:
        p = _p(d)
        f = _write(d, "goal.txt", "  修好 CI 并补测试\n第二行  ")
        text = commands.goal_command_text("t-f", f"/goal @{f}", p)
        assert text.startswith("目标已创建")
        assert goals.goal_status(path=p, thread_id="t-f").objective == "修好 CI 并补测试\n第二行"


def test_file_create_missing_prompts_and_goal_unchanged():
    with goal_tmp("file-missing") as d:
        p = _p(d)
        text = commands.goal_command_text("t-f", f"/goal @{d / 'nope.txt'}", p)
        assert "文件不存在" in text and "目标未变更" in text
        assert goals.goal_status(path=p, thread_id="t-f") is None


def test_file_create_over_limit_no_silent_truncation():
    with goal_tmp("file-limit") as d:
        p = _p(d)
        f = _write(d, "big.txt", "x" * 4001)
        text = commands.goal_command_text("t-f", f"/goal @{f}", p)
        assert "4000" in text and "不静默截断" in text and "目标未变更" in text
        assert goals.goal_status(path=p, thread_id="t-f") is None, "超限不得写盘"
        # 恰 4000 → 合法上界
        f2 = _write(d, "edge.txt", "y" * 4000)
        assert commands.goal_command_text("t-f", f"/goal @{f2}", p).startswith("目标已创建")


def test_file_create_empty_content_prompts():
    with goal_tmp("file-empty") as d:
        p = _p(d)
        f = _write(d, "blank.txt", "   \n  ")
        text = commands.goal_command_text("t-f", f"/goal @{f}", p)
        assert "文件内容为空" in text and "目标未变更" in text
        assert goals.goal_status(path=p, thread_id="t-f") is None


def test_file_edit_success_and_kick():
    """/goal edit @文件 → 原地变更 + [目标变更] kick（与 /goal edit <文本> 同构）。"""
    with goal_tmp("file-edit") as d:
        p = _p(d)
        goals.goal_set(path=p, thread_id="t-e", objective="旧目标", max_turns=5)
        f = _write(d, "new.txt", "新目标文本")
        text = commands.goal_command_text("t-e", f"/goal edit @{f}", p)
        assert text.startswith("目标已变更")
        assert goals.goal_status(path=p, thread_id="t-e").objective == "新目标文本"
        kick = commands.goal_kick_prompt("t-e", f"/goal edit @{f}", p)
        assert kick is not None and "[目标变更]" in kick


def test_file_edit_missing_leaves_goal_unchanged_and_no_kick():
    with goal_tmp("file-edit-miss") as d:
        p = _p(d)
        goals.goal_set(path=p, thread_id="t-e", objective="旧目标", max_turns=5)
        text = commands.goal_command_text("t-e", f"/goal edit @{d / 'gone.txt'}", p)
        assert "文件不存在" in text and "目标未变更" in text
        assert goals.goal_status(path=p, thread_id="t-e").objective == "旧目标"
        assert commands.goal_kick_prompt("t-e", f"/goal edit @{d / 'gone.txt'}", p) is None


def test_file_path_policy_blocks_traversal_and_home():
    with goal_tmp("file-policy") as d:
        p = _p(d)
        # validate_path 语义（#10 trusted-local）：.. traversal 与 ~/ 前缀拦截；
        # /-前缀与盘符路径放行（-/前缀落项目根解析，盘符原样）
        for bad in ("@../secret.txt", "@/../x.txt", "@~/x.txt"):
            text = commands.goal_command_text("t-pp", f"/goal {bad}", p)
            assert "不合法" in text, bad
        assert goals.goal_status(path=p, thread_id="t-pp") is None


def test_file_relative_path_resolves_against_project_root(monkeypatch):
    """非盘符相对路径 → 项目根解析（/dir/file 约定同源）。"""
    with goal_tmp("file-rel") as d:
        p = _p(d)
        (d / "notes").mkdir(exist_ok=True)
        _write(d, "notes/goal.txt", "相对路径目标")
        monkeypatch.setattr(commands, "project_root", lambda: d)
        text = commands.goal_command_text("t-r", "/goal @notes/goal.txt", p)
        assert text.startswith("目标已创建")
        assert goals.goal_status(path=p, thread_id="t-r").objective == "相对路径目标"


def test_file_posix_absolute_resolved_as_is(monkeypatch):
    """#418 CI 修复回归：POSIX 绝对路径原样解析，不得剥前导 / 拼项目根（前缀重复）。

    根因（run 53236770534，ubuntu 红）：旧实现只认盘符为绝对路径，Linux 上
    /home/runner/... 落入相对分支 → project_root() / path.lstrip("/") 产生
    /home/.../home/... 双前缀。Windows 本地 Path.is_absolute() 对 / 前缀恒 False
    （夹具平台硬编码盲区，#377 同族）——此处换入 posix 语义 seam 在任意平台钉死
    Linux 解析分支；原生绝对路径形态由本文件其余 @文件 测试覆盖（D:\\ / /home/...）。
    """
    posix_abs = "/home/runner/work/proj/.scratch/goal-cmd-test-tmp/file-limit-x/big.txt"
    monkeypatch.setattr(commands, "_goal_file_is_absolute", lambda t: t.startswith("/"))
    with goal_tmp("file-posix-abs") as d:
        monkeypatch.setattr(commands, "project_root", lambda: d)
        # 解析层：候选 = 原样 posix 绝对路径（不拼根、不双前缀）
        cand = commands._goal_resolve_candidate(posix_abs, posix_abs)
        assert str(cand).replace("\\", "/") == posix_abs
        # 旧公式对照（bug 形态实证）：project_root / path.lstrip("/") 必产生
        # 「项目根前缀 + 去斜杠 POSIX 残留」的错位路径（CI 双前缀同型）
        d_flat = str(d).replace("\\", "/")
        legacy = str((d / posix_abs.lstrip("/")).__fspath__()).replace("\\", "/")
        assert legacy.startswith(d_flat) and "/home/runner/" in legacy[len(d_flat):]
        # 端到端：读文件层拿到的候选也是原样路径（_goal_read_file_text 替身捕获）
        captured: list = []

        def _fake_read(candidate):
            captured.append(str(candidate).replace("\\", "/"))
            return "posix 目标", None

        monkeypatch.setattr(commands, "_goal_read_file_text", _fake_read)
        obj, err = commands._goal_objective_from_file("@" + posix_abs)
        assert err is None and obj == "posix 目标"
        assert captured == [posix_abs], "候选路径不得被剥前导 / 或拼项目根"
        # 相对路径语义不变：仍落项目根
        cand2 = commands._goal_resolve_candidate("notes/goal.txt", "/notes/goal.txt")
        assert str(cand2) == str(d / "notes" / "goal.txt")


def test_bare_at_prompts_for_path():
    with goal_tmp("file-bare") as d:
        text = commands.goal_command_text("t-b", "/goal @", _p(d))
        assert "文件路径" in text


# ---------- AC② GUI 编辑对话框 ----------


def test_goal_edit_dialog_prefill_and_empty_block(qapp):
    """对话框预填当前 objective；空保存被红字拦截（框不关），有效保存 accept。"""
    from src.gui.goal_dialog import GoalEditDialog

    dlg = GoalEditDialog("旧目标")
    assert dlg.objective() == "旧目标"
    dlg.edit.setPlainText("   ")
    dlg._on_save()
    assert dlg.result() != GoalEditDialog.Accepted, "空 objective 不得关闭对话框"
    assert "不能为空" in dlg._err_label.text()
    dlg.edit.setPlainText("  新目标  ")
    dlg._on_save()
    assert dlg.result() == GoalEditDialog.Accepted
    assert dlg.objective() == "新目标"


def test_gui_goal_edit_dialog_saves_and_kicks_idle(qapp, monkeypatch, goal_store):
    """AC②：菜单入口 → 编辑框保存 → objective 更新 + 目标变更注入（空闲 start_turn）。"""
    from src.gui.goal_dialog import GoalEditDialog

    win, p, rt = _gui_win(qapp)
    _gui_hermetic(monkeypatch, rt)
    goals.goal_set(thread_id="t-1", objective="旧目标", max_turns=5)
    started: list = []
    monkeypatch.setattr(p, "start_turn", lambda tid, kick, **kw: started.append((tid, kick)))

    def _auto_accept(self):
        self.edit.setPlainText("对话框新目标")
        return GoalEditDialog.Accepted

    monkeypatch.setattr(GoalEditDialog, "exec", _auto_accept)
    win._on_goal_edit()
    assert wait_until(
        lambda: (goals.goal_status(thread_id="t-1") or SimpleNamespace(objective="")).objective == "对话框新目标",
        5.0,
    ), "保存后 objective 应经 /goal edit 同层落盘"
    assert wait_until(lambda: started, 5.0), "应触发目标变更注入 kick"
    tid, kick = started[0]
    assert tid == "t-1" and "[目标变更]" in kick and "对话框新目标" in kick


def test_gui_goal_edit_dialog_no_goal_points_to_create(qapp, monkeypatch, goal_store):
    """无目标 → 不开对话框，状态行指路新建。"""
    win, p, rt = _gui_win(qapp)
    _gui_hermetic(monkeypatch, rt)
    win._on_goal_edit()
    assert "无目标" in win._slot_persistent.get("main", "")
