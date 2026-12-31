"""tests/test_merge_queue.py — #379 AC③④⑤：合并队列（依赖排序/verify-SHA 绑定/档位红线）。

全 mock：gh 状态获取（fetch_status 注入）、git/gh 执行器（FakeOps 注入）、
HITL 确认（confirmer 注入）——绝不真调 gh / 真操作 git 仓库。
目录纪律：.scratch/merge-queue-test-tmp/<uuid> + os.makedirs；禁 tmp_path/tempfile。
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import uuid

import pytest

from src import merge_queue as mq
from src.ci_wait import CiWaitRegistry
from src.merge_queue import (
    MergeQueueError,
    MergeQueueRunner,
    MergeQueueStore,
    QueueEntry,
    build_merge_queue_tools,
    deps_satisfied,
    enqueue,
    find_next,
)
from src.pr_status import GhError, parse_pr_view

_ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRATCH = os.path.join(_ROOT_DIR, ".scratch", "merge-queue-test-tmp")


@pytest.fixture()
def scratch_dir():
    base = os.path.join(_SCRATCH, uuid.uuid4().hex[:12])
    os.makedirs(base, exist_ok=True)
    yield base
    shutil.rmtree(base, ignore_errors=True)


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


def mk_status(pr: int, *, head_sha: str | None = None, verify: tuple[str, str] | None = ("PASS", None)):
    """构造 PrStatus：verify=None 无结论；("PASS", sha|None) 结论绑定 sha（None=本 head）。"""
    head = head_sha or (f"{pr:04d}" + "a" * 36)
    comments = []
    if verify is not None:
        result, sha = verify
        comments.append({"body": f"独立验证\n结论：{result} @ {sha or head}"})
    raw = {
        "number": pr,
        "title": f"PR {pr}",
        "url": f"https://github.com/o/r/pull/{pr}",
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "main",
        "headRefOid": head,
        "headRefName": f"feature/issue-{pr}",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "statusCheckRollup": [{"__typename": "CheckRun", "name": "ci", "conclusion": "SUCCESS"}],
        "comments": comments,
        "closingIssuesReferences": [],
    }
    return parse_pr_view(raw)


class FakeOps:
    """执行器替身：按脚本返回 (ok, detail)，记录调用顺序。"""

    def __init__(self, *, rebase=None, wait_ci=None, merge=None, verify_main=(True, "ok")):
        self.calls: list[tuple] = []
        self._rebase = rebase or {}
        self._wait_ci = wait_ci or {}
        self._merge = merge or {}
        self._verify_main = verify_main

    def fetch_main(self):
        self.calls.append(("fetch_main", None))

    def rebase_onto_main(self, pr, head_ref):
        self.calls.append(("rebase", pr))
        return self._rebase.get(pr, (True, "rebased onto main"))

    def wait_ci(self, pr, timeout):
        self.calls.append(("ci", pr))
        return self._wait_ci.get(pr, (True, "CI 全绿"))

    def merge(self, pr, method):
        self.calls.append(("merge", pr, method))
        return self._merge.get(pr, (True, "merged"))

    def verify_main(self):
        self.calls.append(("verify_main", None))
        return self._verify_main


class FakeJumpIn:
    def __init__(self):
        self.pushed: list[tuple[str, str]] = []

    def push(self, tid: str, msg: str) -> int:
        self.pushed.append((tid, msg))
        return len(self.pushed)


class StatusMap:
    """fetch_status 替身：pr → PrStatus；缺失 → GhError（模拟 PR 不存在）。

    用 ``self._m[pr]`` 查找（触发 dict.__missing__），配合 AutoStatuses 的
    缺省生成；真正缺失（非 dict 子类）才抛 GhError。
    """

    def __init__(self, mapping: dict):
        self._m = mapping

    def __call__(self, pr: int):
        try:
            return self._m[pr]
        except KeyError:
            raise GhError(f"could not find PR for {pr}") from None


class AutoStatuses(dict):
    """状态映射：未登记 PR 自动生成缺省状态（verify PASS @ 本 head）。

    测试只需覆盖关心的 PR（mismatch/FAIL/无结论），其余走缺省全绿。
    """

    def __missing__(self, pr: int):
        st = mk_status(pr)
        self[pr] = st
        return st


def make_runner(store, ops, statuses, *, confirmer=None, auto=False, skip=False, notifier=None, **kw):
    return MergeQueueRunner(
        store,
        ops=ops,
        confirmer=confirmer,
        notifier=notifier,
        fetch_status=StatusMap(statuses),
        auto=auto,
        merge_method=kw.pop("merge_method", "squash"),
        skip_independent=skip,
        ci_timeout=kw.pop("ci_timeout", 60),
        **kw,
    )


def seed(store, *prs_and_deps):
    entries = store.load()
    for pr, deps in prs_and_deps:
        entries = enqueue(entries, pr, depends_on=deps, note="", head_sha=mk_status(pr).head_sha)
    store.save(entries)
    return entries


# ---------------------------------------------------------------------------
# 队列存储（原子写 / 损坏容错）
# ---------------------------------------------------------------------------


def test_store_roundtrip_and_atomic(scratch_dir):
    path = os.path.join(scratch_dir, "merge-queue.json")
    store = MergeQueueStore(path)
    entries = seed(store, (1, ()), (2, (1,)))
    assert store.load()[1].depends_on == (1,)
    assert not os.path.exists(path + ".tmp")  # 原子写无 tmp 残留
    # 重载一致
    again = MergeQueueStore(path).load()
    assert [e.pr for e in again] == [e.pr for e in entries]
    assert again[1].depends_on == (1,)


def test_store_corrupt_file_falls_back_empty(scratch_dir):
    path = os.path.join(scratch_dir, "merge-queue.json")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("{not json!!")
    store = MergeQueueStore(path)
    assert store.load() == []  # 不崩 → 空队列


# ---------------------------------------------------------------------------
# 入队校验（依赖/环/重复）
# ---------------------------------------------------------------------------


def test_enqueue_cycle_rejected():
    # 1 曾失败可重入队：若重入队时依赖 2、而 2 依赖 1 → 成环，必须拒绝
    entries = [QueueEntry(pr=1, status="failed"), QueueEntry(pr=2, status="queued", depends_on=(1,))]
    with pytest.raises(MergeQueueError) as ei:
        enqueue(entries, 1, depends_on=[2])
    assert "环" in str(ei.value) or "依赖" in str(ei.value)


def test_enqueue_self_dependency_rejected():
    with pytest.raises(MergeQueueError):
        enqueue([], 5, depends_on=[5])


def test_enqueue_unknown_dependency_rejected():
    with pytest.raises(MergeQueueError) as ei:
        enqueue([], 5, depends_on=[99])
    assert "99" in str(ei.value)


def test_enqueue_duplicate_queued_rejected():
    entries = enqueue([], 5)
    with pytest.raises(MergeQueueError) as ei:
        enqueue(entries, 5)
    assert "已在队列" in str(ei.value)


def test_enqueue_merged_pr_rejected_and_failed_reset_allowed():
    entries = [QueueEntry(pr=1, status="merged")]
    with pytest.raises(MergeQueueError):
        enqueue(entries, 1)
    entries = [QueueEntry(pr=2, status="failed", stage="ci_green", stage_sha="x", last_error="boom")]
    again = enqueue(entries, 2, note="重试")
    entry = again[0]
    assert entry.status == "queued" and entry.stage == "" and entry.last_error == ""


def test_find_next_and_deps_satisfied():
    a = QueueEntry(pr=1, status="merged")
    b = QueueEntry(pr=2, depends_on=(1,), status="queued")
    c = QueueEntry(pr=3, depends_on=(2,), status="queued")
    entries = [c, b, a]  # 乱序
    assert deps_satisfied(b, entries)
    assert not deps_satisfied(c, entries)
    assert find_next(entries).pr == 2  # B 先于 C（依赖序优先于插入序）
    a.status = "failed"
    assert find_next(entries) is None  # 依赖失败 → 无人可处理


# ---------------------------------------------------------------------------
# AC③：两 PR 有依赖按序合并；第二个在第一个合并后 rebase 并重等 CI
# ---------------------------------------------------------------------------


def test_dependency_order_second_rebases_after_first_merged():
    with _store_ctx() as (store, ops, statuses, notifier):
        seed(store, (1, ()), (2, (1,)))  # A(#1) 先入队，B(#2 dep #1) 后入队
        runner = make_runner(store, ops, statuses, auto=True, notifier=notifier)
        report = runner.run(tid="thr-1")
        # A(#1) 全序列先完成，B(#2) 才开始
        calls = ops.calls
        assert calls.index(("merge", 1, "squash")) < calls.index(("rebase", 2))
        assert calls.index(("ci", 1)) < calls.index(("rebase", 2))
        # B 在 A 合并后 rebase 且重等 CI（不是复用 A 的 CI 结论）
        assert ("rebase", 2) in ops.calls and ("ci", 2) in ops.calls
        entries = {e.pr: e for e in store.load()}
        assert entries[1].status == "merged" and entries[2].status == "merged"
        assert "已合并" in report


def test_dependency_order_insertion_order_independent():
    """find_next 纯函数层：插入序颠倒（依赖者在前）仍按依赖序处理。"""
    entries = [QueueEntry(pr=2, depends_on=(1,), status="queued"), QueueEntry(pr=1, status="queued")]
    assert find_next(entries).pr == 1  # 依赖者 B 不可先处理
    entries[1].status = "merged"  # A（entries[1]）已合入
    assert find_next(entries).pr == 2  # B 变得可处理




def test_runner_uses_configured_merge_method():
    with _store_ctx() as (store, ops, statuses, _n):
        seed(store, (7, ()))
        runner = make_runner(store, ops, statuses, auto=True, merge_method="rebase")
        runner.run(tid="t")
        assert ("merge", 7, "rebase") in ops.calls



# ---------------------------------------------------------------------------
# AC④：verify 结论与 head SHA 不匹配拒绝合并 + auto=false 合并前必弹卡
# ---------------------------------------------------------------------------


def test_verify_sha_mismatch_refuses_merge():
    with _store_ctx() as (store, ops, statuses, notifier):
        stale = "0" * 40
        statuses[11] = mk_status(11, verify=("PASS", stale))  # 结论绑定旧 sha
        seed(store, (11, ()))
        runner = make_runner(store, ops, statuses)
        report = runner.run(tid="t")
        entry = store.load()[0]
        assert entry.status == "failed"
        assert ("merge", 11, "squash") not in ops.calls  # 绝未合并
        assert "作废" in entry.last_error or "不匹配" in entry.last_error
        assert "11" in report


def test_verify_fail_conclusion_refuses():
    with _store_ctx() as (store, ops, statuses, _n):
        statuses[12] = mk_status(12, verify=("FAIL", None))
        seed(store, (12, ()))
        runner = make_runner(store, ops, statuses)
        runner.run(tid="t")
        assert store.load()[0].status == "failed"
        assert ("merge", 12, "squash") not in ops.calls


def test_verify_missing_refuses_with_actionable_reason():
    with _store_ctx() as (store, ops, statuses, _n):
        statuses[13] = mk_status(13, verify=None)
        seed(store, (13, ()))
        runner = make_runner(store, ops, statuses)
        runner.run(tid="t")
        entry = store.load()[0]
        assert entry.status == "failed"
        assert "verify" in entry.last_error.lower() or "验证" in entry.last_error



def test_auto_false_confirms_before_merge():
    calls: list[tuple] = []

    class OpsRecording(FakeOps):
        def merge(self, pr, method):
            calls.append(("merge", pr))
            return super().merge(pr, method)

    with _store_ctx() as (store, _ops, statuses, _n):
        ops = OpsRecording()
        seed(store, (14, ()))
        head = statuses[14].head_sha

        def confirmer(pr, method, head_sha, summary):
            calls.append(("confirm", pr, method, head_sha))
            return True

        runner = make_runner(store, ops, statuses, confirmer=confirmer, auto=False)
        runner.run(tid="t")
        assert calls[0][0] == "confirm" and calls[0][1] == 14
        assert calls[0][3] == head  # 绑定当前 head SHA
        assert ("merge", 14) in calls[1:]


def test_auto_false_user_reject_blocks_merge():
    with _store_ctx() as (store, ops, statuses, notifier):
        seed(store, (15, ()))
        runner = make_runner(store, ops, statuses, confirmer=lambda *a: False, auto=False, notifier=notifier)
        runner.run(tid="t")
        entry = store.load()[0]
        assert entry.status == "failed" and "拒绝" in entry.last_error
        assert ("merge", 15, "squash") not in ops.calls
        assert notifier.pushed  # 失败有通知


def test_auto_true_no_confirm_when_greens():
    with _store_ctx() as (store, ops, statuses, _n):
        seed(store, (16, ()))

        def boom(*a):
            raise AssertionError("auto=True 且前置全绿时不应弹卡")

        runner = make_runner(store, ops, statuses, confirmer=boom, auto=True)
        runner.run(tid="t")
        assert store.load()[0].status == "merged"
        assert ("merge", 16, "squash") in ops.calls


def test_auto_false_without_confirmer_fails_safe():
    with _store_ctx() as (store, ops, statuses, _n):
        seed(store, (17, ()))
        runner = make_runner(store, ops, statuses, confirmer=None, auto=False)
        runner.run(tid="t")
        assert store.load()[0].status == "failed"  # 无审批通道 → fail-safe 拒绝
        assert ("merge", 17, "squash") not in ops.calls


# ---------------------------------------------------------------------------
# AC⑤：合并后 main 验证失败 → 队列暂停通知不继续（skip_independent 亦不豁免）
# ---------------------------------------------------------------------------


def test_main_verify_failure_pauses_queue_unconditionally():
    with _store_ctx() as (store, ops, statuses, notifier):
        seed(store, (18, ()), (19, ()))
        ops._verify_main = (False, "3 tests failed")
        runner = make_runner(store, ops, statuses, auto=True, skip=True, notifier=notifier)
        runner.run(tid="t")

        entries = {e.pr: e for e in store.load()}
        assert entries[18].status == "merged"  # 本 PR 已合入
        assert entries[19].status == "queued"  # 后续 PR 不再处理（即使 skip_independent）
        assert any("验证" in msg or "暂停" in msg for _t, msg in notifier.pushed)


def test_rebase_conflict_pauses_that_pr_and_queue():
    with _store_ctx() as (store, ops, statuses, notifier):
        seed(store, (20, ()), (21, ()))
        ops._rebase = {20: (False, "冲突: src/agent.py（退回并暂停）")}
        runner = make_runner(store, ops, statuses, notifier=notifier)
        runner.run(tid="t")
        entries = {e.pr: e for e in store.load()}
        assert entries[20].status == "failed" and "冲突" in entries[20].last_error
        assert entries[21].status == "queued"  # 缺省暂停全部
        assert ("merge", 20, "squash") not in ops.calls
        assert notifier.pushed


def test_skip_independent_continues_past_failure():
    with _store_ctx() as (store, ops, statuses, _n):
        seed(store, (22, ()), (23, ()))
        ops._wait_ci = {22: (False, "CI 未全绿: lint 失败")}
        runner = make_runner(store, ops, statuses, auto=True, skip=True)
        runner.run(tid="t")

        entries = {e.pr: e for e in store.load()}
        assert entries[22].status == "failed"
        assert entries[23].status == "merged"  # 独立 PR 不被拖累


def test_skip_independent_false_pauses_all():
    with _store_ctx() as (store, ops, statuses, _n):
        seed(store, (24, ()), (25, ()))
        ops._wait_ci = {24: (False, "CI 未全绿")}
        runner = make_runner(store, ops, statuses, skip=False)
        runner.run(tid="t")
        entries = {e.pr: e for e in store.load()}
        assert entries[24].status == "failed"
        assert entries[25].status == "queued"


def test_dependent_of_failed_pr_stays_queued():
    with _store_ctx() as (store, ops, statuses, _n):
        seed(store, (26, ()), (27, (26,)))
        ops._rebase = {26: (False, "冲突")}
        runner = make_runner(store, ops, statuses, skip=True)
        runner.run(tid="t")
        entries = {e.pr: e for e in store.load()}
        assert entries[26].status == "failed"
        assert entries[27].status == "queued"  # 依赖未满足 → 不合并
        assert ("merge", 27, "squash") not in ops.calls


# ---------------------------------------------------------------------------
# HITL 确认器（interrupt payload 形状；worktrees 同款契约）
# ---------------------------------------------------------------------------


def test_merge_confirmer_yolo_auto_approves():
    from src.jump_in_queue import set_current_thread_id
    from src.merge_queue import _make_merge_confirmer

    set_current_thread_id("thr-y")
    try:
        state = {"thread_id": "thr-y", "yolo_threads": {"thr-y"}}
        confirm = _make_merge_confirmer(state)
        assert confirm(1, "squash", "abc", "summary") is True  # 不触 interrupt
    finally:
        set_current_thread_id(None)


def test_merge_confirmer_interrupt_payload_and_decisions(monkeypatch):
    from src.jump_in_queue import set_current_thread_id
    from src.merge_queue import _make_merge_confirmer

    captured: list[dict] = []

    def fake_interrupt(payload):
        captured.append(payload)
        return {"decisions": [{"type": "approve"}]}

    monkeypatch.setattr(mq, "_merge_interrupt", fake_interrupt)
    set_current_thread_id("thr-i")
    try:
        state = {"thread_id": "thr-i", "doom_hitl": True}
        confirm = _make_merge_confirmer(state)
        assert confirm(9, "squash", "deadbeef", "即将合并") is True
        payload = captured[0]
        req = payload["action_requests"][0]
        assert req["args"]["pr"] == 9
        assert req["args"]["merge_method"] == "squash"
        assert req["args"]["head_sha"] == "deadbeef"
        assert payload["review_configs"] == []
    finally:
        set_current_thread_id(None)


def test_merge_confirmer_reject_and_no_channel():
    from src.jump_in_queue import set_current_thread_id
    from src.merge_queue import _make_merge_confirmer

    set_current_thread_id("thr-r")
    try:
        # 无 HITL 通道 → fail-safe 拒绝
        state = {"thread_id": "thr-r"}
        assert _make_merge_confirmer(state)(1, "squash", "a", "n") is False
        # sched- 线程 → 拒绝
        set_current_thread_id("sched-1")
        state2 = {"thread_id": "sched-1", "doom_hitl": True}
        assert _make_merge_confirmer(state2)(1, "squash", "a", "n") is False
    finally:
        set_current_thread_id(None)


# ---------------------------------------------------------------------------
# 单飞（并发守卫）
# ---------------------------------------------------------------------------


def test_run_single_flight(scratch_dir):
    path = os.path.join(scratch_dir, "mq.json")
    store = MergeQueueStore(path)
    seed(store, (30, ()))
    gate = threading.Event()
    entered = threading.Event()

    class BlockingOps(FakeOps):
        def wait_ci(self, pr, timeout):
            entered.set()
            gate.wait(timeout=10)
            return super().wait_ci(pr, timeout)

    statuses = {30: mk_status(30)}
    runner = make_runner(store, BlockingOps(), statuses, auto=True)

    results: list[str] = []
    worker = threading.Thread(target=lambda: results.append(runner.run(tid="t")))
    worker.start()
    assert entered.wait(timeout=5)
    second = runner.run(tid="t")  # 第一次仍在跑 → 拒绝重入
    assert "正在执行" in second or "already" in second.lower()
    gate.set()
    worker.join(timeout=10)
    assert not worker.is_alive()
    assert store.load()[0].status == "merged"


# ---------------------------------------------------------------------------
# 工具面（×5）：名称/参数契约 + auto 档位不可由模型开启
# ---------------------------------------------------------------------------


def _built_tools(scratch_dir, **kw):
    store_path = os.path.join(scratch_dir, "tools-mq.json")
    return build_merge_queue_tools(
        {"thread_id": "thr-tool"},
        scratch_dir,
        store_path=store_path,
        fetch_status=kw.pop("fetch_status", lambda pr: mk_status(pr)),
        **kw,
    )


def test_tool_names_and_no_auto_switch(scratch_dir):
    tools = _built_tools(scratch_dir)
    names = {t.name for t in tools}
    assert names == {"pr_status", "ci_wait", "merge_queue_enqueue", "merge_queue_list", "merge_queue_run"}
    for t in tools:
        assert "auto" not in (t.args or {}), f"{t.name} 不得暴露 auto 档位参数"
        assert "merge_method" not in (t.args or {}), f"{t.name} 不得暴露合并方法参数（配置面专属）"


def test_enqueue_list_run_tool_roundtrip(scratch_dir):
    tools = {t.name: t for t in _built_tools(scratch_dir)}
    out = tools["merge_queue_enqueue"].invoke({"pr": 31, "note": "first"})
    assert "31" in out
    again = tools["merge_queue_enqueue"].invoke({"pr": 31})
    assert "已在队列" in again  # 重复入队 → 可行动错误文本（不抛）
    listing = tools["merge_queue_list"].invoke({})
    assert "31" in listing and ("queued" in listing.lower() or "排队" in listing)



def test_pr_status_tool_error_text_not_raise(scratch_dir):
    def boom(pr):
        raise GhError("gh CLI 未找到")

    tools = {t.name: t for t in _built_tools(scratch_dir, fetch_status=boom)}
    out = tools["pr_status"].invoke({"pr": 1})
    assert "gh" in out.lower()  # 可行动错误进文本


def test_ci_wait_tool_notifies_via_jump_in(scratch_dir):
    jump = FakeJumpIn()
    reg = CiWaitRegistry(
        scheduler=None,
        checker=lambda pr: ("pending", "进行中"),
        notifier=lambda tid, msg: jump.push(tid, msg),
        base_interval=30.0,
        max_interval=120.0,
    )
    tools = {t.name: t for t in _built_tools(scratch_dir, ci_registry=reg)}
    out = tools["ci_wait"].invoke({"pr": 32, "timeout": 600})
    assert "32" in out and ("登记" in out or "轮询" in out or "wait" in out.lower())
    # 手动驱动一次 tick → 通知进 jump_in 通道
    reg.tick("thr-tool:pr-32")
    assert jump.pushed == []  # pending 不通知
    reg2 = CiWaitRegistry(
        scheduler=None,
        checker=lambda pr: ("green", "全部通过"),
        notifier=lambda tid, msg: jump.push(tid, msg),
    )
    tools2 = {t.name: t for t in _built_tools(scratch_dir, ci_registry=reg2)}
    tools2["ci_wait"].invoke({"pr": 33})
    assert jump.pushed and "33" in jump.pushed[0][1]  # start 即查即绿 → 立刻通知


# ---------------------------------------------------------------------------
# config 解析（jarvis.json merge_queue 段）
# ---------------------------------------------------------------------------


def _write_cfg(scratch_dir, merge_queue_section):
    env_file = os.path.join(scratch_dir, ".env")
    with open(env_file, "w", encoding="utf-8") as fh:
        fh.write("base_url:https://fake/v1\napi_key:sk\nmodel_id:m\ntavily_key:t\n")
    data = {
        "model": {"base_url_env": "BASE_URL", "api_key_env": "API_KEY", "model_id_env": "MODEL_ID"},
        "skills": [],
        "mcps": {"servers": {}},
        "schedules": [],
    }
    if merge_queue_section is not None:
        data["merge_queue"] = merge_queue_section
    json_file = os.path.join(scratch_dir, "jarvis.json")
    with open(json_file, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    return env_file, json_file


def test_config_merge_queue_section_parses(scratch_dir):
    from src.config import load_config

    env_file, json_file = _write_cfg(
        scratch_dir,
        {
            "auto": True,
            "merge_method": "rebase",
            "skip_independent": True,
            "verify_main_cmd": "",
            "poll_interval": 10,
            "poll_max_interval": 45,
            "ci_timeout": 600,
        },
    )
    cfg = load_config(env_file=env_file, json_file=json_file)
    assert cfg.mq_auto is True
    assert cfg.mq_merge_method == "rebase"
    assert cfg.mq_skip_independent is True
    assert cfg.mq_verify_main_cmd == ""
    assert cfg.mq_poll_interval == 10.0
    assert cfg.mq_poll_max_interval == 45.0
    assert cfg.mq_ci_timeout == 600.0


def test_config_merge_queue_defaults_and_bad_values(scratch_dir):
    from src.config import load_config

    # 缺省：auto=False（红线：档位必须用户显式开启）
    env_file, json_file = _write_cfg(scratch_dir, None)
    cfg = load_config(env_file=env_file, json_file=json_file)
    assert cfg.mq_auto is False
    assert cfg.mq_merge_method == "squash"
    assert cfg.mq_skip_independent is False
    assert cfg.mq_verify_main_cmd == "python scripts/check.py --fast"
    assert cfg.mq_poll_interval == 30.0
    assert cfg.mq_poll_max_interval == 120.0
    assert cfg.mq_ci_timeout == 3600.0

    # 坏值回落：非法 method / 非数字 interval → 缺省，不崩
    bad_dir = os.path.join(scratch_dir, "bad")
    os.makedirs(bad_dir, exist_ok=True)
    env_file3, json_file3 = _write_cfg(
        bad_dir, {"merge_method": "squosh", "poll_interval": "abc", "auto": "yes-please"}
    )
    cfg3 = load_config(env_file=env_file3, json_file=json_file3)
    assert cfg3.mq_merge_method == "squash"  # 非法 → 回落
    assert cfg3.mq_poll_interval == 30.0  # 非数字 → 回落
    assert cfg3.mq_auto is True  # 显式写了真值语义内容 → bool 容错开启

    # 非 dict 段 → 全缺省不崩
    bad_dir2 = os.path.join(scratch_dir, "bad2")
    os.makedirs(bad_dir2, exist_ok=True)
    env_file4, json_file4 = _write_cfg(bad_dir2, 5)
    cfg4 = load_config(env_file=env_file4, json_file=json_file4)
    assert cfg4.mq_auto is False and cfg4.mq_merge_method == "squash"



# ---------------------------------------------------------------------------
# 上下文管理器：runner 测试公用装配
# ---------------------------------------------------------------------------


class _StoreCtx:
    def __enter__(self):
        base = os.path.join(_SCRATCH, uuid.uuid4().hex[:12])
        os.makedirs(base, exist_ok=True)
        self._base = base
        self.store = MergeQueueStore(os.path.join(base, "merge-queue.json"))
        self.ops = FakeOps()
        self.notifier = FakeNotifier()
        statuses: dict = AutoStatuses()
        self._statuses = statuses
        return self.store, self.ops, statuses, self.notifier

    def __exit__(self, *exc):
        shutil.rmtree(self._base, ignore_errors=True)


class FakeNotifier:
    def __init__(self):
        self.pushed: list[tuple[str, str]] = []

    def __call__(self, tid: str, msg: str) -> None:
        self.pushed.append((tid, msg))


def _store_ctx() -> _StoreCtx:
    return _StoreCtx()

