"""#429 定时任务携带属主 Config：注册时注入属主 config、执行时消费——不再执行时裸读。

背景（Issue #429，Part of #426）：GUI 多项目下 `_dream_job` / `_meta_job` 执行时裸
`load_config()`（cwd 发现）→ 进程 cwd ≠ 项目根时读错属主配置。修法 = 注册时把属主
config 注入 job args（register_dream_job / register_meta_job 本就持有 config），执行时
消费；`_meta_job` 仅 None 回落裸读（保旧行为）；cron 主路 args=[agent, config, task,
on_done] 已携带 config，零改动。同型先例：opencode commit 1dd257b（全局
Instance.directory 读 → InstanceState.context 注入读）。

确定性纪律（AGENTS.md）：不用 tmp_path/tempfile.mkdtemp——自建目录（.scratch/ 已
gitignored，fixture 清理）；「无关 cwd」= monkeypatch.chdir 到自建无关目录；
「裸读」boobytrap = monkeypatch src.config.load_config 返回「错误项目」config 并计数
（_dream_job/_meta_job 均为执行时延迟 `from src.config import load_config` → 补丁点生效）。
基线红：修复前 _dream_job 只收 agent（裸读 → wrong cfg）、_meta_job 收参忽略（裸读 →
wrong schedules_dir）；本文件行为断言在基线全红、修复后全绿。
"""
import os
import shutil
import time
from pathlib import Path

import pytest
from apscheduler.schedulers.background import BackgroundScheduler

from src import config as config_mod
from src import dream as dream_mod
from src import sched_meta, scheduler
from src.config import Config

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_root(name: str) -> Path:
    """自建项目根（schedules/ 随建，唯一名）；.scratch/ 已 gitignored。"""
    root = _REPO_ROOT / ".scratch" / f"issue-429-{os.getpid()}-{time.time_ns()}" / name
    (root / "schedules").mkdir(parents=True, exist_ok=True)
    return root


def _fake_config(root: Path, *, model_id: str) -> Config:
    """最小可用 Config（镜像 conftest.make_fake_config 字段，不依赖 tmp_path）。"""
    return Config(
        project_root=root,
        base_url="https://fake/v1",
        api_key="sk",
        model_id=model_id,
        tavily_key="tvly",
        vault_path=root / "vault",
        memory_dir=root / "memory",
        checkpoint_db=root / "cp.sqlite",
        schedules_dir=root / "schedules",
        skills=(),
        mcps={},
        permissions={},
        hooks={},
        agents={},
        rag_ollama_base_url="http://localhost:11434",
        rag_embed_model="quentinz/bge-small-zh-v1.5",
        execution_max_steps=200,
        tui={"copy_on_select": True},
    )


def _boobytrap_load_config(monkeypatch, wrong_cfg: Config) -> list:
    """裸读 boobytrap：任何 load_config() 调用计数并返回「错误项目」config。"""
    calls: list = []

    def _fake(*args, **kwargs):
        calls.append((args, kwargs))
        return wrong_cfg

    monkeypatch.setattr(config_mod, "load_config", _fake)
    return calls


def _shutdown(sched) -> None:
    """未 start 的 BackgroundScheduler shutdown 抛 SchedulerNotRunningError 等，容忍。"""
    try:
        sched.shutdown(wait=False)
    except Exception:
        pass


@pytest.fixture()
def unrelated_cwd(monkeypatch):
    """模拟「GUI 从无关目录启动」：cwd 指向自建无关目录（fixture 负责清理）。"""
    base = _REPO_ROOT / ".scratch" / f"issue-429-cwd-{os.getpid()}-{time.time_ns()}"
    target = base / "unrelated"
    target.mkdir(parents=True)
    monkeypatch.chdir(target)
    yield target
    shutil.rmtree(base, ignore_errors=True)


# ---------- AC1：dream job 携带属主 config ----------


def test_dream_job_registered_args_carry_owner_config():
    """结构断言：register_dream_job 注册的 job args 携带属主 config。

    基线红：修复前 add_job(args=[agent])，job.args 无 config。
    """
    cfg = _fake_config(_make_root("proj-a"), model_id="model-A")
    agent = object()
    sched = BackgroundScheduler()
    try:
        assert "dream" in scheduler.register_dream_job(sched, agent, cfg)
        job = sched.get_job("javis-dream")
        assert job is not None
        assert any(a is cfg for a in job.args), f"dream job 应携带属主 config，实际 args={job.args!r}"
    finally:
        _shutdown(sched)


def test_dream_job_consumes_injected_config_without_bare_load(monkeypatch, unrelated_cwd):
    """行为断言（基线红）：dream 任务消费注入的属主 config，无关 cwd 下不裸读。

    基线：_dream_job(agent) 执行时裸 load_config() → boobytrap 返回 wrong cfg →
    run_dream 收到 wrong（且 calls 非空）→ 双断言红。修复后：args=[agent, cfg]，
    零裸读、run_dream 收到属主 cfg。
    """
    cfg = _fake_config(_make_root("proj-a"), model_id="model-A")
    wrong = _fake_config(_make_root("proj-wrong"), model_id="model-WRONG")
    calls = _boobytrap_load_config(monkeypatch, wrong)
    captured: dict = {}

    def _fake_run_dream(agent, config, **kwargs):
        captured["cfg"] = config
        return "ok"

    monkeypatch.setattr(dream_mod, "run_dream", _fake_run_dream)
    agent = object()
    sched = BackgroundScheduler()
    try:
        scheduler.register_dream_job(sched, agent, cfg)
        job = sched.get_job("javis-dream")
        job.func(*job.args)  # APScheduler 调用形态
    finally:
        _shutdown(sched)
    assert calls == [], "dream 任务执行时不得裸读 load_config"
    assert captured.get("cfg") is cfg, "dream 任务必须消费注册时注入的属主 config"


# ---------- AC1：meta job 消费传入 config + None 回落兼容 ----------


def test_meta_job_consumes_injected_config_without_bare_load(monkeypatch, unrelated_cwd):
    """行为断言（基线红）：_meta_job 消费传入 config（现状忽略之仍裸读）。

    基线：_meta_job(_config=None) 忽略实参 → 裸 load_config() → wrong →
    run_meta_planning 收到 wrong schedules_dir → 双断言红。修复后消费传入值。
    """
    cfg = _fake_config(_make_root("proj-a"), model_id="model-A")
    wrong = _fake_config(_make_root("proj-wrong"), model_id="model-WRONG")
    calls = _boobytrap_load_config(monkeypatch, wrong)
    captured: dict = {}

    def _fake_plan(schedules_dir):
        captured["dir"] = Path(schedules_dir)
        return "meta ok"

    monkeypatch.setattr(sched_meta, "run_meta_planning", _fake_plan)
    sched_meta._meta_job(cfg)  # 位置传参：基线 _config / 修复后 config 签名均兼容
    assert calls == [], "_meta_job 收到 config 时不得裸读 load_config"
    assert captured.get("dir") == cfg.schedules_dir


def test_meta_job_none_falls_back_to_bare_load(monkeypatch):
    """兼容性护栏（基线绿）：_meta_job() 无参回落裸读——保旧行为（#429 AC 显式）。"""
    cfg = _fake_config(_make_root("proj-a"), model_id="model-A")
    calls = _boobytrap_load_config(monkeypatch, cfg)  # 裸读返回该 cfg
    captured: dict = {}

    def _fake_plan(schedules_dir):
        captured["dir"] = Path(schedules_dir)
        return "meta ok"

    monkeypatch.setattr(sched_meta, "run_meta_planning", _fake_plan)
    sched_meta._meta_job()
    assert len(calls) == 1, "无参回落应裸读 load_config 恰一次（旧行为）"
    assert captured.get("dir") == cfg.schedules_dir


# ---------- AC1：cron 主路零改动回归 ----------


def test_cron_main_path_args_unchanged():
    """零改动回归（基线绿）：cron 主路 args=[agent, config, task, on_done] 已携带 config。"""
    cfg = _fake_config(_make_root("proj-a"), model_id="model-A")
    agent = object()
    task = {"id": "t1", "task": "do x", "cron": "0 8 * * *"}

    def on_done(*args, **kwargs):
        pass

    sched = BackgroundScheduler()
    try:
        scheduler.register_jobs(sched, agent, cfg, on_done=on_done, tasks=[task])
        job = sched.get_job("javis-t1")
        assert job is not None
        assert len(job.args) == 4
        assert job.args[0] is agent
        assert job.args[1] is cfg
        assert job.args[2] == task
        assert job.args[3] is on_done
    finally:
        _shutdown(sched)


# ---------- AC2：双项目 + 无关 cwd 实证 ----------


def test_dual_project_schedulers_read_own_configs_from_unrelated_cwd(monkeypatch, unrelated_cwd):
    """双项目实证（AC2，基线红）：两项目调度器的 dream/meta 任务各自消费属主 config。

    模拟 GUI 多项目 runtime 注入路径（src/gui/runtime.py L208/L223
    make_scheduler(runtime.agent, runtime.config)、L238 reload_schedules(...,
    self._runtime.config)——runtime.py 已注入属主 config，本票零改动）。
    cwd 已 chdir 到无关目录：基线下两任务裸读 → 全部收到 wrong → 红；
    修复后各消费属主 cfg、零裸读 → 绿（行为不受启动 cwd 影响）。
    """
    cfg_a = _fake_config(_make_root("proj-a"), model_id="model-A")
    cfg_b = _fake_config(_make_root("proj-b"), model_id="model-B")
    wrong = _fake_config(_make_root("proj-wrong"), model_id="model-WRONG")
    calls = _boobytrap_load_config(monkeypatch, wrong)
    captured_dream: dict = {}
    captured_meta: dict = {}

    def _fake_run_dream(agent, config, **kwargs):
        captured_dream[agent] = config
        return "ok"

    def _fake_plan(schedules_dir):
        captured_meta[str(schedules_dir)] = True
        return "meta ok"

    monkeypatch.setattr(dream_mod, "run_dream", _fake_run_dream)
    monkeypatch.setattr(sched_meta, "run_meta_planning", _fake_plan)
    agent_a, agent_b = object(), object()
    sched_a = BackgroundScheduler()
    sched_b = BackgroundScheduler()
    try:
        # 各项目 runtime 注入各自 config（与 gui/runtime.py 装配同构）
        scheduler.register_dream_job(sched_a, agent_a, cfg_a)
        sched_meta.register_meta_job(sched_a, cfg_a)
        scheduler.register_dream_job(sched_b, agent_b, cfg_b)
        sched_meta.register_meta_job(sched_b, cfg_b)
        for sched in (sched_a, sched_b):
            for job in sched.get_jobs():
                job.func(*job.args)
    finally:
        _shutdown(sched_a)
        _shutdown(sched_b)
    assert calls == [], "任何调度任务都不得裸读 load_config"
    assert captured_dream.get(agent_a) is cfg_a
    assert captured_dream.get(agent_b) is cfg_b
    assert captured_meta.get(str(cfg_a.schedules_dir)) is True
    assert captured_meta.get(str(cfg_b.schedules_dir)) is True


def test_make_scheduler_wires_owner_config_into_dream_and_meta():
    """结构断言（基线红）：make_scheduler 把属主 config 接入 dream 与 meta 两 job。

    基线红点：dream job args=[agent] 无 config；meta job 已传（register_meta_job
    本就注入，缺陷在 _meta_job 忽略——行为断言见上）。
    """
    cfg = _fake_config(_make_root("proj-a"), model_id="model-A")
    sched = scheduler.make_scheduler(object(), cfg)
    try:
        dream_job = sched.get_job("javis-dream")
        meta_job = sched.get_job(sched_meta.META_JOB_ID)
        assert dream_job is not None
        assert any(a is cfg for a in dream_job.args), "dream job 应携带属主 config"
        assert meta_job is not None
        assert any(a is cfg for a in meta_job.args), "meta job 应携带属主 config"
    finally:
        _shutdown(sched)
