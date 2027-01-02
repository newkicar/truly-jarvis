"""共享测试工具。

Seam: 把 Config 构造抽到一处，避免 test_agent / test_scheduler 各维护一份
`_fake_config`（加字段要改两处，shotgun 症状）。
"""
import gc
import os
from types import SimpleNamespace

import pytest

from src.config import Config


def pytest_collection_modifyitems(config, items):
    """GUI 子集进程内禁用自动 GC 周期（faulthandler 定案的 CI 崩族缓解）。

    崩族：套件中途某次自动 GC 周期触发 shiboken C 级 finalizer 析构被弃的
    Qt 包装器 → SIGSEGV / Fatal Python error: Aborted（faulthandler 帧实证：
    "Garbage-collecting" 顶帧 + 崩在 pytest teardown 机器里，无摘要行 →
    rc=139 容错救不了 → 红）。禁 GC 后循环垃圾累积到解释器退出期统一
    收集——退出期崩属已知容忍族（rc=139/134 + 全绿摘要即放行）。
    非 GUI 进程不收集到 test_gui_* 文件 → 钩子 no-op，零影响。
    判据用 nodeid basename 前缀，不依赖 item.module（收集期不导入模块）。
    """
    if any(os.path.basename(it.nodeid).startswith("test_gui_") for it in items):
        gc.disable()


def make_fake_config(tmp_path) -> Config:
    """构造指向 tmp_path 的假 Config（不触网、不碰真 vault）。"""
    return Config(
        project_root=tmp_path,
        base_url="https://fake/v1",
        api_key="sk",
        model_id="m",
        tavily_key="tvly",
        vault_path=tmp_path / "vault",
        memory_dir=tmp_path / "memory",
        checkpoint_db=tmp_path / "cp.sqlite",
        schedules_dir=tmp_path / "schedules",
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


@pytest.fixture(autouse=True)
def _clear_empty_turn_counters():
    """#25: goals._EMPTY_TURN_COUNTS 模块级内存 dict（thread×goal 作用域），测试间清空防泄漏。

    getattr 兼容实现前红灯态；延迟引入避免收集期 import src.goals。
    """
    from src import goals as _goals

    clear = getattr(_goals, "clear_empty_turns", None)
    if clear is not None:
        clear()
    # #27: execute 失败计数（thread x goal x 签名）同属模块级内存 dict，一并清空防泄漏
    clear2 = getattr(_goals, "clear_execute_failures", None)
    if clear2 is not None:
        clear2()
    # #403: 压缩后提醒旗（goals._COMPACTION_NOTED，thread_id 作用域）同款纪律，
    # 一并清空防测试间泄漏（getattr 兼容实现前红灯态）
    clear3 = getattr(_goals, "clear_compactions", None)
    if clear3 is not None:
        clear3()
    # #404: 无汇报连击 + 已汇报旗（goals._PROGRESS_STREAKS/_PROGRESS_REPORTED，
    # thread×goal 作用域）同款纪律，一并清空防测试间泄漏（getattr 兼容实现前红灯态）
    clear4 = getattr(_goals, "clear_progress_streaks", None)
    if clear4 is not None:
        clear4()


@pytest.fixture(autouse=True)
def _stop_checkpoint_gc_daemons():
    """#397: checkpoint GC daemon 线程每测试统一 teardown 清理（#143/#253 族复发）。

    spawn_gc 对每个 checkpoint 目录注册一个 daemon 线程进模块级 _REGISTRY；GUI
    装配测试（build_runtime_for_config）各用独立临时目录 → 线程跨测试累积
    （#397：本机全量数出 78 个），gc.collect() 遍历原生帧时 0xC0000005 崩溃
    （test_issue_253_lifecycle.py:345）。每测试后 stop_gc()（None = 全部目录）
    停止并摘注册表；残留断言把「偶发原生崩溃」变成「确定性红」。泄漏断言钉测：
    tests/test_checkpoint_gc_thread_leak.py；规则台账：docs/RULES.md
    `checkpoint-gc-thread-hygiene`。
    """
    yield
    from src import checkpoint_gc

    checkpoint_gc.stop_gc()
    leaked = checkpoint_gc.gc_thread_names()
    assert not leaked, f"#397: stop_gc 后仍残留 jarvis-checkpoint-gc-* 线程: {leaked}"


def stub_subagent_capture(monkeypatch) -> None:
    """#364: 桩装 create_deep_agent / 真实装配的测试用捕获缝。

    build_agent 经 capture_subagent_middleware 对生产装配响亮失败（桩不真正
    构建 SubAgentMiddleware → RuntimeError）。该响亮失败语义不软化；桩装配测试
    显式调用本缝绕过：直通工厂并返回最小假中间件（tools[0].description），满足
    build_agent 的后续装配检查。真实装配测试（test_background_subagent 等）
    勿用本缝。
    """
    from src import background_subagents

    def _passthrough(create_call):
        compiled = create_call()
        fake_tool = SimpleNamespace(name="task", description="fake upstream task tool")
        return compiled, SimpleNamespace(tools=[fake_tool])

    monkeypatch.setattr(background_subagents, "capture_subagent_middleware", _passthrough)


# Issue #256: model-smoke opt-in 门（不用 marker，避免 unknown-mark warning）。
# 默认（JARVIS_MODEL_SMOKE 未设）tests/test_model_smoke.py 对收集不可见；
# 仅 model-smoke dispatch workflow（secrets → env）置 1 后可见并执行，缺凭据则内部 pytest.skip。
if not os.environ.get("JARVIS_MODEL_SMOKE"):
    collect_ignore_glob = list(globals().get("collect_ignore_glob", [])) + ["test_model_smoke*.py"]
