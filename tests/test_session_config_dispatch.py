"""#427: 命令层裸 load_config() 会话绑定回归——GUI 多项目下读错项目配置。

背景：命令层原先裸 load_config()（cwd 发现式）→ GUI 多项目并存时读到错误项目的
jarvis.json/.env，且 load_config 末尾 set_runtime_project_root 把进程全局根踩成
cwd 发现目录（与 #426 修掉的根指错同源，本票修「配置读取面」）。

修复：config.load_config 增关键字 sync_runtime=False（纯读，不写回进程全局根；
ensure_user_home 不受影响）；命令层经 _session_config(permission_state) seam——
permission_state["project_root"] 在（三前端 runtime 构造时写入、每轮同步）→
会话绑定读；缺省 → 裸 load_config() 旧路径逐字节不变（CLI/TUI 单项目零变化）。
对标 opencode InstanceState context / codex TurnContext.cwd：配置是会话绑定属性，
不是进程可变全局。

测试纪律（AGENTS.md）：自建目录（tmp_path 基 temp WinError-5 中毒史）；无 sleep。
"""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import commands

_BASE = Path(__file__).resolve().parent.parent / ".scratch" / "session-config-tmp"

_ENV_TEXT = "BASE_URL=https://example.com/v1\nAPI_KEY=sk-test\nMODEL_ID={model}\nTAVILY_KEY=tvly-test\n"


def _mk_project(root: Path, model: str, turns: int, limit: int) -> None:
    """自建项目：独立 .env（MODEL_ID 区分）+ jarvis.json（goals/schedules/vault/limit 区分）。"""
    os.makedirs(root, exist_ok=True)
    (root / ".env").write_text(_ENV_TEXT.format(model=model), encoding="utf-8")
    (root / "jarvis.json").write_text(
        json.dumps(
            {
                "goals": {"max_turns": turns},
                "schedules_dir": "schedules",
                "knowledge_base": str(root / "vault"),
                "context_limit": limit,
            }
        ),
        encoding="utf-8",
    )


@pytest.fixture()
def projects(monkeypatch):
    """(项目 A, 项目 B) 双自建目录 + 隔离 JARVIS_HOME（goals.json/全局默认不串真实用户）。

    区分字段：.env MODEL_ID=model-a/model-b；jarvis.json goals.max_turns=7/9、
    context_limit=100000/200000、knowledge_base=<root>/vault、schedules_dir=schedules
    （相对各自根解析）。每用例独立 uuid 子目录，跨用例零串扰。
    """
    run = _BASE / uuid.uuid4().hex[:10]
    os.makedirs(run, exist_ok=True)
    monkeypatch.setenv("JARVIS_HOME", str(run / "jh"))
    a, b = run / "proj_a", run / "proj_b"
    _mk_project(a, "model-a", 7, 100000)
    _mk_project(b, "model-b", 9, 200000)
    return a, b


# ---------------------------------------------------------------- load_config seam（AC1/AC3）


def test_load_config_sync_runtime_false_keeps_global_root(projects):
    """sync_runtime=False 纯读不写回全局根；缺省 True 旧写回行为逐字节保留。"""
    from src import config as cfgmod
    from src import project_paths

    a, b = projects
    project_paths.set_runtime_project_root(b)
    cfg = cfgmod.load_config(project_root=a, sync_runtime=False)
    assert cfg.project_root == a
    assert project_paths.get_project_root() == b  # 纯读：全局根不被踩偏
    cfgmod.load_config(project_root=a)  # 缺省 sync=True：旧写回行为不变
    assert project_paths.get_project_root() == a


def test_load_config_sync_runtime_false_still_ensures_user_home(projects):
    """ensure_user_home 不受 sync_runtime 影响（全局目录，非项目态）。"""
    from src import config as cfgmod

    a, _b = projects
    jh = Path(os.environ["JARVIS_HOME"])
    assert not jh.exists()
    cfgmod.load_config(project_root=a, sync_runtime=False)
    assert jh.is_dir()


# ---------------------------------------------------------------- _session_config seam（AC2）


def test_session_config_binds_root_and_disables_sync(monkeypatch):
    """seam 形状：state 有 project_root → (project_root=…, sync_runtime=False)；缺省 → 裸调用。"""
    import src.config as cfgmod

    calls: list[tuple] = []

    def _fake(*args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace()

    monkeypatch.setattr(cfgmod, "load_config", _fake)
    root = Path.cwd() / "proj-x"
    commands._session_config({"project_root": root})
    assert calls[-1] == ((), {"project_root": root, "sync_runtime": False})
    commands._session_config(None)
    assert calls[-1] == ((), {})
    commands._session_config({})
    assert calls[-1] == ((), {})


# ---------------------------------------------------------------- 双项目端到端（AC2）


def test_dispatch_sched_pending_reads_state_project(projects):
    """/sched-pending：B 会话列 B 的 schedules 记录；A 会话不 cross-read。"""
    from src import sched_autonomy

    a, b = projects
    sched_autonomy.write_pending_record(
        b / "schedules", "task-b1", "thread-b1", "vault:Inbox/", "proxy", names="execute"
    )
    text_b, _t, _c = commands.dispatch_command(
        None, "t1", "/sched-pending", permission_state={"project_root": b}
    )
    assert "task-b1" in text_b
    text_a, _t, _c = commands.dispatch_command(
        None, "t1", "/sched-pending", permission_state={"project_root": a}
    )
    assert "无待处置" in text_a


def test_dispatch_goal_create_reads_state_project(projects):
    """/goal 新建：max_turns 取会话根 jarvis.json goals.max_turns（B=9 / A=7，非全局默认 200）。"""
    a, b = projects
    text_b, _t, _c = commands.dispatch_command(
        None, "t-b", "/goal 完成 B 项目目标", permission_state={"project_root": b}
    )
    assert "最多 9 回合" in text_b
    text_a, _t, _c = commands.dispatch_command(
        None, "t-a", "/goal 完成 A 项目目标", permission_state={"project_root": a}
    )
    assert "最多 7 回合" in text_a
    goals = Path(os.environ["JARVIS_HOME"]) / "goals.json"
    data = json.loads(goals.read_text(encoding="utf-8"))
    assert data["t-b"]["max_turns"] == 9
    assert data["t-a"]["max_turns"] == 7


def test_dispatch_model_reads_state_project_env(projects, monkeypatch):
    """/model：cfg 来自会话根 .env（MODEL_ID=model-b），非进程 cwd 的 .env。"""
    _a, b = projects
    captured: dict = {}

    def _fake_model(agent, cfg, command, **kwargs):
        captured["cfg"] = cfg
        return "切换成功", None

    monkeypatch.setattr("src.model_switch.model_command", _fake_model)
    text, _t, _c = commands.dispatch_command(
        object(), "t1", "/model glm-5", permission_state={"project_root": b}
    )
    assert text == "切换成功"
    assert captured["cfg"].model_id == "model-b"
    assert captured["cfg"].project_root == b


def test_dispatch_rollback_vault_fallback_reads_state_project(projects, monkeypatch):
    """/rollback vault_path 缺省 → 回落会话根 jarvis.json knowledge_base（B 的 vault）。"""
    _a, b = projects
    captured: dict = {}

    def _fake_rollback(agent, tid, cid, vp, root):
        captured["vp"] = vp
        return "已回退", None

    monkeypatch.setattr(commands, "rollback", _fake_rollback)
    commands.dispatch_command(
        None, "t1", "/rollback abc1234", permission_state={"project_root": b}
    )
    assert captured["vp"] == (b / "vault").resolve()


def test_dispatch_templates_install_writes_state_project(projects):
    """/templates <name>：安装到会话根 schedules_dir（B），不碰 A。"""
    a, b = projects
    text, _t, _c = commands.dispatch_command(
        None, "t1", "/templates morning-report", permission_state={"project_root": b}
    )
    assert "已安装" in text
    assert (b / "schedules" / "morning-report.json").is_file()
    assert not (a / "schedules").exists()


def test_dispatch_schedule_confirm_writes_state_project(projects):
    """/schedule-confirm：落盘到会话根 schedules_dir（B），不碰 A。"""
    from src import sched_templates, schedule_nl

    a, b = projects
    schedule_nl.store_pending("t1", dict(sched_templates.get_template("daily-review")))
    text, _t, _c = commands.dispatch_command(
        None, "t1", "/schedule-confirm", permission_state={"project_root": b}
    )
    assert "已保存" in text
    assert (b / "schedules" / "daily-review.json").is_file()
    assert not (a / "schedules").exists()


# ---------------------------------------------------------------- 预算与透传（AC2）


def test_compact_token_budget_reads_state_project(projects):
    """_compact_token_budget(会话 state) → B/A 各读自己的 context_limit；无 state 回落旧裸读路径。"""
    a, b = projects
    assert commands._compact_token_budget({"project_root": b}) == 180000  # 200000 × 0.9
    assert commands._compact_token_budget({"project_root": a}) == 90000  # 100000 × 0.9
    assert commands._compact_token_budget() == 117964  # 回落：131072 × 0.9（cwd 无 jarvis.json）


def test_dispatch_compact_passes_permission_state(monkeypatch):
    """dispatch /compact → compact(..., permission_state=…) 透传（预算读会话根）。"""
    seen: dict = {}

    def _fake_compact(agent, tid, guide=None, *, permission_state=None):
        seen["state"] = permission_state
        return "ok"

    monkeypatch.setattr(commands, "compact", _fake_compact)
    state = {"project_root": Path("X:/p")}
    commands.dispatch_command(None, "t1", "/compact", permission_state=state)
    assert seen["state"] is state


# ---------------------------------------------------------------- 读取方 cfg 捕获（AC2 覆盖面）


def test_dispatch_config_readers_all_receive_state_project(projects, monkeypatch):
    """/skills /plugins /doctor /dream /usage /reload-schedules 全部经 seam 收到会话根 Config。"""
    _a, b = projects
    seen: dict[str, object] = {}

    def _cap(name, idx):
        """各消费函数签名不同（cfg 位置参索引不同）→ 按 idx 取 cfg 位。"""

        def _record(*args, **kwargs):
            seen[name] = args[idx]
            return ""

        return _record

    monkeypatch.setattr(commands, "skills_report", _cap("skills", 0))
    monkeypatch.setattr(commands, "plugins_command", _cap("plugins", 0))
    monkeypatch.setattr(commands, "format_doctor_report", _cap("doctor", 0))
    monkeypatch.setattr("src.dream.run_dream", _cap("dream", 1))  # run_dream(agent, cfg)
    monkeypatch.setattr("src.usage.usage_text", _cap("usage", 1))  # usage_text(tid, cfg)
    monkeypatch.setattr("src.scheduler.reload_schedules", _cap("reload", 2))  # (sched, agent, cfg)
    state = {"project_root": b}
    commands.dispatch_command(None, "t1", "/skills", permission_state=state)
    commands.dispatch_command(None, "t1", "/plugins", permission_state=state)
    commands.dispatch_command(None, "t1", "/doctor", permission_state=state)
    commands.dispatch_command(None, "t1", "/dream", permission_state=state)
    commands.dispatch_command(None, "t1", "/usage", permission_state=state)
    commands.dispatch_command(None, "t1", "/reload-schedules", sched=object(), permission_state=state)
    assert seen, "没有捕获到任何配置读取点"
    for name, cfg in seen.items():
        assert cfg.model_id == "model-b", f"{name} 未读会话根 .env"
        assert cfg.project_root == b, f"{name} 未读会话根 jarvis.json"


# ---------------------------------------------------------------- 回落路径与全局根保护（AC3/AC4）


def test_dispatch_commands_do_not_stomp_runtime_root(projects, monkeypatch):
    """AC3：命令层配置读取后 get_project_root() 不变（会话读不再写回全局）。"""
    from src import project_paths

    a, b = projects
    project_paths.set_runtime_project_root(b)
    monkeypatch.setattr(
        "src.model_switch.model_command", lambda agent, cfg, command, **kw: ("ok", None)
    )
    commands.dispatch_command(
        object(), "t1", "/model x", permission_state={"project_root": a}
    )
    assert project_paths.get_project_root() == b


def test_dispatch_without_state_keeps_bare_load_config(projects, monkeypatch):
    """AC4 回落：permission_state 缺省 → 裸 load_config()（无参无 kwargs，旧路径逐字节不变）。"""
    import src.config as cfgmod

    calls: list[tuple] = []

    def _fake(*args, **kwargs):
        calls.append((args, kwargs))
        raise RuntimeError("record-only")

    monkeypatch.setattr(cfgmod, "load_config", _fake)
    text, _t, _c = commands.dispatch_command(None, "t1", "/skills")
    assert "读取配置失败" in text
    assert calls == [((), {})]