"""src/merge_queue.py — 合并队列（#379，harness 第三批 4/4）。

对标 Bors-ng / Mergify / GitHub 原生 merge queue 的队列语义，落地到本仓库
工作流（verify 结论绑定 head SHA + CI 全绿 + 人工确认档位）：

- 入队：``merge_queue_enqueue``（可声明 ``depends_on``：谁必须先合）；
- 查看：``merge_queue_list``；
- 按序执行：``merge_queue_run`` —— 每个 PR 走完整序列：
  verify 结论核对（绑定当前 head SHA，head 变旧结论作废）→ rebase 到最新 main
  （冲突退回并暂停该 PR）→ CI 全绿 → 合并（配置方法，缺省 squash+删分支）→
  验证 main → 下一个；失败暂停队列记录原因并通知，``skip_independent``
  配置决定跳过该 PR 继续（缺省 False = 暂停全部）。

安全红线（issue #379 正文）：
- ``merge_queue.auto`` 缺省 **False**：每次实际合并前弹卡人工确认（HITL
  interrupt，worktrees force 确认同款 payload 契约）；
- ``auto: true`` 仅限 verify PASS + CI 全绿 + 无冲突才走到合并；
- 档位只能用户显式写 jarvis.json 开启，工具面**不暴露** auto/merge_method
  参数（模型开不了）。

不做（边界）：不绕过 CI/verify/冲突检查合并；不实现 GitHub API 客户端
（gh CLI subprocess list 参数化）；不存 token；合并后 worktree/分支清理走
#377 ``src/worktrees.py`` 并经确认，队列自有暂存 worktree（.jarvis/queue-
worktrees/pr-<n>）除外。
"""
from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import threading
from dataclasses import asdict, dataclass
from typing import Callable

from src.pr_status import (
    GhError,
    _sha_matches,
    fetch_pr_status,
    format_pr_status,
    verify_conclusion_for,
)

# 条目状态词
QUEUED = "queued"
MERGED = "merged"
FAILED = "failed"

# 合法合并方法（gh pr merge --<method>）
MERGE_METHODS = ("squash", "rebase", "merge")

DEFAULT_VERIFY_MAIN_CMD = "python scripts/check.py --fast"


class MergeQueueError(RuntimeError):
    """队列操作错误（依赖成环/未知依赖/重复入队等）——消息必须可行动。"""


# ---------------------------------------------------------------------------
# 存储（原子写，goals.py 同款纪律）
# ---------------------------------------------------------------------------


def default_store_path(project_root) -> str:
    """队列存储缺省落点：{project_root}/.jarvis/merge-queue.json（项目级）。"""
    return os.path.join(str(project_root), ".jarvis", "merge-queue.json")


@dataclass
class QueueEntry:
    """队列条目（持久化到 merge-queue.json）。

    stage/stage_sha 记录已完成步骤与其绑定的 head SHA——HITL 暂停后 resume
    重跑时按 stage 跳过已完成步骤（避免重复 rebase/等待）。
    """

    pr: int
    status: str = QUEUED  # queued | merged | failed
    depends_on: tuple[int, ...] = ()
    note: str = ""
    head_sha: str = ""
    stage: str = ""
    stage_sha: str = ""
    last_error: str = ""


class MergeQueueStore:
    """队列存储：JSON 文件，原子写（同目录 tmp + replace），损坏容错。"""

    def __init__(self, path: str | os.PathLike):
        self.path = str(path)

    def load(self) -> list[QueueEntry]:
        if not os.path.exists(self.path):
            return []
        try:
            with open(self.path, encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            logging.warning("merge-queue.json 读取失败（按空队列处理）：%s", exc)
            return []
        entries_raw = raw.get("entries") if isinstance(raw, dict) else raw
        if not isinstance(entries_raw, list):
            logging.warning("merge-queue.json 结构异常（按空队列处理）")
            return []
        entries: list[QueueEntry] = []
        for item in entries_raw:
            if not isinstance(item, dict):
                continue
            try:
                entries.append(
                    QueueEntry(
                        pr=int(item.get("pr", 0)),
                        status=str(item.get("status") or QUEUED),
                        depends_on=tuple(int(d) for d in (item.get("depends_on") or [])),
                        note=str(item.get("note") or ""),
                        head_sha=str(item.get("head_sha") or ""),
                        stage=str(item.get("stage") or ""),
                        stage_sha=str(item.get("stage_sha") or ""),
                        last_error=str(item.get("last_error") or ""),
                    )
                )
            except (TypeError, ValueError):
                continue  # 单条损坏跳过，不毁整队列
        return entries

    def save(self, entries: list[QueueEntry]) -> None:
        payload = {
            "version": 1,
            "entries": [{**asdict(e), "depends_on": list(e.depends_on)} for e in entries],
        }
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)


# ---------------------------------------------------------------------------
# 纯函数：入队校验 / 依赖序
# ---------------------------------------------------------------------------


def _entry_by_pr(entries: list[QueueEntry], pr: int) -> QueueEntry | None:
    for e in entries:
        if e.pr == pr:
            return e
    return None


def _would_cycle(entries: list[QueueEntry], pr: int, depends_on: list[int]) -> bool:
    """从 pr 沿依赖链 DFS，回到 pr 即成环。"""
    graph = {e.pr: list(e.depends_on) for e in entries if e.pr != pr}
    graph[pr] = list(depends_on)
    stack = list(depends_on)
    seen: set[int] = set()
    while stack:
        cur = stack.pop()
        if cur == pr:
            return True
        if cur in seen:
            continue
        seen.add(cur)
        stack.extend(graph.get(cur, ()))
    return False


def _validate_enqueue_deps(entries: list[QueueEntry], pr: int, deps: tuple[int, ...]) -> None:
    """入队依赖校验：自依赖 / 未知依赖 → MergeQueueError（可行动文案）。"""
    if pr in deps:
        raise MergeQueueError(f"PR #{pr} 不能依赖自己")
    for d in deps:
        if _entry_by_pr(entries, d) is None:
            raise MergeQueueError(
                f"依赖的 PR #{d} 不在队列中：请先把 #{d} 入队（或去掉该依赖）"
            )


def _cycle_error(pr: int) -> MergeQueueError:
    return MergeQueueError(f"依赖成环：PR #{pr} 的依赖链回到自身，请调整 depends_on")


def enqueue(
    entries: list[QueueEntry],
    pr: int,
    depends_on: list[int] | tuple[int, ...] = (),
    note: str = "",
    head_sha: str = "",
) -> list[QueueEntry]:
    """入队校验 + 返回新列表（不改原列表）。

    校验（全部 MergeQueueError 可行动文案）：
    - 依赖自己 / 依赖不在队列的 PR / 与既有依赖成环；
    - 重复入队（已 queued / 已 merged）；
    - failed 条目允许重入队（重置 stage/last_error，从头走序列）。
    """
    try:
        pr_int = int(pr)
    except (TypeError, ValueError):
        raise MergeQueueError(f"PR 编号必须是整数，收到：{pr!r}") from None
    if pr_int <= 0:
        raise MergeQueueError(f"PR 编号必须是正整数，收到：{pr!r}")
    deps = tuple(int(d) for d in (depends_on or ()))
    _validate_enqueue_deps(entries, pr_int, deps)
    existing = _entry_by_pr(entries, pr_int)
    if existing is not None:
        if existing.status == QUEUED:
            raise MergeQueueError(f"PR #{pr_int} 已在队列（排队中），请勿重复入队")
        if existing.status == MERGED:
            raise MergeQueueError(f"PR #{pr_int} 已合并，无需再入队")
        # failed → 重入队：重置进度字段
        existing.status = QUEUED
        existing.depends_on = deps
        existing.note = note or existing.note
        existing.head_sha = head_sha or existing.head_sha
        existing.stage = ""
        existing.stage_sha = ""
        existing.last_error = ""
        if _would_cycle(entries, pr_int, list(deps)):
            existing.status = FAILED
            raise _cycle_error(pr_int)
        return entries
    if _would_cycle(entries, pr_int, list(deps)):
        raise _cycle_error(pr_int)
    return [*entries, QueueEntry(pr=pr_int, status=QUEUED, depends_on=deps, note=note, head_sha=head_sha)]


def deps_satisfied(entry: QueueEntry, entries: list[QueueEntry]) -> bool:
    """依赖全部已合并才算满足（failed/queued 依赖都不放行）。"""
    merged = {e.pr for e in entries if e.status == MERGED}
    return all(d in merged for d in entry.depends_on)


def find_next(entries: list[QueueEntry]) -> QueueEntry | None:
    """按插入序取第一个「排队中且依赖已满足」的条目；无人可处理 → None。"""
    for e in entries:
        if e.status == QUEUED and deps_satisfied(e, entries):
            return e
    return None


# ---------------------------------------------------------------------------
# 队列执行器（生产：git/gh subprocess；测试注入 FakeOps）
# ---------------------------------------------------------------------------


def _popen_kwargs() -> dict:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return {"creationflags": flags} if flags else {}


class GitMergeExecutor:
    """生产执行器：rebase/合并/验证全走 git/gh subprocess（list 参数化、无 shell）。

    rebase 用队列自有暂存 worktree（.jarvis/queue-worktrees/pr-<n>）；
    #377 worktree_create 管理的 worktree 队列不自动清理（清理走 worktree_remove）。
    """

    def __init__(
        self,
        project_root,
        *,
        verify_main_cmd: str = DEFAULT_VERIFY_MAIN_CMD,
        ci_timeout: float = 3600.0,
        gh_timeout: float = 120.0,
        cmd_timeout: float = 900.0,
    ):
        self.root = str(project_root)
        self.verify_main_cmd = (verify_main_cmd or "").strip()
        self.ci_timeout = float(ci_timeout)
        self.gh_timeout = float(gh_timeout)
        self.cmd_timeout = float(cmd_timeout)

    # -- git/gh 基础 ---------------------------------------------------------

    def _git(self, args: list[str], cwd: str | None = None) -> tuple[bool, str]:
        cmd = ["git", *args]
        try:
            proc = subprocess.run(
                cmd,
                cwd=cwd or self.root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.cmd_timeout,
                **_popen_kwargs(),
            )
        except FileNotFoundError:
            return False, "git 未找到（请确认 Git 已安装并在 PATH）"
        except subprocess.TimeoutExpired:
            return False, f"git 命令超时（{self.cmd_timeout:g}s）：git {' '.join(args)}"
        out = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode != 0:
            return False, f"git {' '.join(args)} 失败（exit {proc.returncode}）：{out.strip()[-400:]}"
        return True, out.strip()

    def _has_origin(self) -> bool:
        ok, out = self._git(["remote"])
        return ok and "origin" in out.split()

    # -- 队列步骤 -------------------------------------------------------------

    def fetch_main(self) -> None:
        """fetch 最新 main（无 origin 远端静默跳过——本地仓库演练场景）。"""
        if not self._has_origin():
            return
        self._git(["fetch", "origin", "main"])

    def _queue_worktree_dir(self, pr: int) -> str:
        return os.path.join(self.root, ".jarvis", "queue-worktrees", f"pr-{pr}")

    def rebase_onto_main(self, pr: int, head_ref: str) -> tuple[bool, str]:
        """把 PR head rebase 到最新 main 并推回 PR 分支；冲突 → 退回 + 报错。"""
        if not self._has_origin():
            return False, "无 origin 远端，无法 rebase 到最新 main（队列仅支持有远端的仓库）"
        wt = self._queue_worktree_dir(pr)
        # 清掉上次残留（队列自有暂存区，可安全重建；中断留下的 rebase 先 abort）
        if os.path.exists(wt):
            self._git(["rebase", "--abort"], cwd=wt)
            self._git(["worktree", "remove", "--force", wt])
        ok, detail = self._git(["worktree", "add", "-B", f"jarvis/pr-{pr}", wt, "--detach", f"pull/{pr}/head"])
        if not ok:
            return False, f"无法检出 PR #{pr} head（git fetch pull/{pr}/head 失败）：{detail[-300:]}"
        ok, detail = self._git(["rebase", "origin/main"], cwd=wt)
        if not ok:
            self._git(["rebase", "--abort"], cwd=wt)  # 退回：工作树恢复 rebase 前状态
            return False, f"冲突: {detail[-300:]}（已退回 rebase 前状态，请手动解决冲突后重新入队）"
        if head_ref:
            ok, detail = self._git(["push", "--force-with-lease", "origin", f"HEAD:refs/heads/{head_ref}"], cwd=wt)
            if not ok:
                return False, f"rebase 成功但推回 PR 分支失败：{detail[-300:]}"
        return True, "已 rebase 到最新 main 并推回 PR 分支"

    def wait_ci(self, pr: int, timeout: float) -> tuple[bool, str]:
        """等 PR CI 出结论（CiWaitRegistry Event 等待，非 sleep 忙等）。"""
        from src.ci_wait import CiWaitRegistry, get_ci_scheduler

        registry = CiWaitRegistry(scheduler=get_ci_scheduler())
        key = f"queue:pr-{pr}"
        registry.start(key, pr=pr, timeout=timeout, tid="queue")
        watch = registry.wait(key, timeout=timeout + 10)
        try:
            registry.cancel(key)
        except Exception:  # noqa: BLE001
            pass
        if watch is None:
            return False, f"CI 等待超时（{timeout:g}s）未出结论"
        return watch.outcome == "pass", watch.message

    def merge(self, pr: int, method: str) -> tuple[bool, str]:
        """gh pr merge（配置方法 + 删分支）；失败原样回报。"""
        from src.pr_status import run_gh

        flag = f"--{method}" if method in MERGE_METHODS else "--squash"
        try:
            out = run_gh(["pr", "merge", str(pr), flag, "--delete-branch"], timeout=self.gh_timeout)
        except GhError as exc:
            return False, str(exc)
        return True, out.strip() or "已合并"

    def verify_main(self) -> tuple[bool, str]:
        """合并后验证 main（配置命令；空 = 跳过）。"""
        if not self.verify_main_cmd:
            return True, "未配置 main 验证命令，跳过"
        try:
            proc = subprocess.run(
                shlex.split(self.verify_main_cmd),
                cwd=self.root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.cmd_timeout,
                **_popen_kwargs(),
            )
        except FileNotFoundError as exc:
            return False, f"main 验证命令无法执行：{exc}"
        except subprocess.TimeoutExpired:
            return False, f"main 验证命令超时（{self.cmd_timeout:g}s）"
        tail = ((proc.stdout or "") + (proc.stderr or "")).strip()[-400:]
        if proc.returncode != 0:
            return False, f"main 验证失败（exit {proc.returncode}）：{tail}"
        return True, tail or "main 验证通过"


# ---------------------------------------------------------------------------
# 队列 runner（按序执行 + 失败处置 + 单飞）
# ---------------------------------------------------------------------------


class MergeQueueRunner:
    """按依赖序执行队列。fetch_status/ops/confirmer/notifier 全注入（可测）。"""

    def __init__(
        self,
        store: MergeQueueStore,
        *,
        ops,
        confirmer: Callable[[int, str, str, str], bool] | None = None,
        notifier: Callable[[str, str], None] | None = None,
        fetch_status: Callable[[int], object] | None = None,
        auto: bool = False,
        merge_method: str = "squash",
        skip_independent: bool = False,
        ci_timeout: float = 3600.0,
    ):
        self._store = store
        self._ops = ops
        self._confirmer = confirmer
        self._notifier = notifier
        self._fetch_status = fetch_status or fetch_pr_status
        self._auto = bool(auto)
        self._merge_method = merge_method if merge_method in MERGE_METHODS else "squash"
        self._skip = bool(skip_independent)
        self._ci_timeout = float(ci_timeout)
        self._lock = threading.Lock()

    # -- 公共面 ---------------------------------------------------------------

    def run(self, tid: str) -> str:
        """驱动队列到空/暂停；单飞（重入直接拒绝）。"""
        if not self._lock.acquire(blocking=False):
            return "合并队列正在执行中，请勿重入（等当前 run 结束或 /undo 查看进度）"
        try:
            return self._run(tid)
        finally:
            self._lock.release()

    # -- 内部 -----------------------------------------------------------------

    def _notify(self, tid: str, msg: str) -> None:
        if self._notifier is None:
            return
        try:
            self._notifier(tid, msg)
        except Exception:  # noqa: BLE001 — 通知失败不毁队列状态
            logging.warning("merge_queue 通知失败（tid=%s）", tid, exc_info=True)

    def _run(self, tid: str) -> str:
        entries = self._store.load()
        lines: list[str] = []
        while True:
            entry = find_next(entries)
            if entry is None:
                break
            outcome = self._process(entries, entry, tid, lines)
            if outcome == "pause":
                break
            if outcome == "failed" and not self._skip:
                self._notify(
                    tid,
                    f"[合并队列] 队列已暂停：PR #{entry.pr} 失败后不再处理后续条目"
                    "（skip_independent=false；修复后重新 merge_queue_run，"
                    "或在 jarvis.json merge_queue.skip_independent=true 允许跳过独立 PR）",
                )
                break
        if not lines:
            lines.append("队列为空或没有可处理的条目（依赖未满足/全部已处置）")
        return "\n".join(lines)

    def _verify_gate(self, st) -> tuple[tuple[str, str] | None, str | None]:
        """verify 结论核对（绑定当前 head SHA；head 变 → 旧结论作废）。

        返回 (conclusion, error)：error 非 None = 拒绝（conclusion 恒 None）。
        """
        conclusion = verify_conclusion_for(st)
        if conclusion is None:
            return None, (
                "缺少独立验证结论（格式：结论：<PASS|PASS+NOTES|FAIL> @ <head SHA>）；"
                "请先走 verify 流程再入队合并"
            )
        result, sha = conclusion
        if result == "FAIL":
            return None, f"独立验证结论为 FAIL @ {sha}，拒绝合并"
        if not _sha_matches(sha, st.head_sha):
            return None, (
                f"verify 结论 {result} @ {sha} 与当前 head {st.head_sha} 不匹配，"
                "结论作废（head 已变化）；请对新 head 重新 verify"
            )
        return conclusion, None

    def _confirm_gate(self, pr: int, st, conclusion: tuple[str, str]) -> str | None:
        """合并前确认（auto=False 缺省弹卡）：None = 放行；否则拒绝原因。"""
        if self._auto:
            return None
        if self._confirmer is None:
            return (
                "无审批通道（非交互会话），fail-safe 拒绝合并；"
                "请在交互会话运行，或由用户显式在 jarvis.json 配置 merge_queue.auto=true"
            )
        result, sha = conclusion
        summary = (
            f"即将合并 PR #{pr}（{self._merge_method}）到 {st.base_ref or 'main'}；"
            f"head {st.head_sha}；CI 全绿；verify {result} @ {sha}"
        )
        try:
            approved = bool(self._confirmer(pr, self._merge_method, st.head_sha, summary))
        except Exception as exc:  # noqa: BLE001 — 确认器异常 = 未获批准
            return f"合并确认失败（{type(exc).__name__}: {exc}），未合并"
        if not approved:
            return "用户拒绝合并（未做任何变更）"
        return None

    def _process(self, entries: list[QueueEntry], entry: QueueEntry, tid: str, lines: list[str]) -> str:
        """处理单条目：返回 "merged" | "failed" | "pause"（main 验证失败）。"""
        pr = entry.pr

        def fail(reason: str) -> str:
            entry.status = FAILED
            entry.last_error = reason
            self._store.save(entries)
            lines.append(f"PR #{pr} 处理失败：{reason}")
            self._notify(tid, f"[合并队列] PR #{pr} 处理失败：{reason}")
            return "failed"

        try:
            st = self._fetch_status(pr)
        except Exception as exc:  # noqa: BLE001 — GhError 等一律落 failed 可行动文案
            return fail(f"获取 PR 状态失败：{exc}")

        # ① verify 结论核对（绑定当前 head SHA）
        conclusion, error = self._verify_gate(st)
        if error is not None:
            return fail(error)

        # ② rebase 到最新 main（冲突 → 退回并失败；缺省暂停队列）
        self._ops.fetch_main()
        ok, detail = self._ops.rebase_onto_main(pr, st.head_ref)
        if not ok:
            return fail(f"rebase 到最新 main 失败（{detail}）")
        entry.stage = "rebased"
        entry.stage_sha = st.head_sha
        self._store.save(entries)

        # ③ CI 全绿
        ok, detail = self._ops.wait_ci(pr, self._ci_timeout)
        if not ok:
            return fail(f"CI 未全绿（{detail}）")
        entry.stage = "ci_green"
        entry.stage_sha = st.head_sha
        self._store.save(entries)

        # ④ 合并前确认（auto=False 缺省弹卡；无确认通道 fail-safe 拒绝）
        error = self._confirm_gate(pr, st, conclusion)
        if error is not None:
            return fail(error)

        # ⑤ 合并
        ok, detail = self._ops.merge(pr, self._merge_method)
        if not ok:
            return fail(f"合并失败（{detail}）")
        entry.status = MERGED
        entry.stage = "merged"
        entry.last_error = ""
        self._store.save(entries)
        lines.append(f"已合并 PR #{pr}（{self._merge_method}）")

        # ⑥ 验证 main（失败 → 无条件暂停队列，不继续）
        ok, detail = self._ops.verify_main()
        if not ok:
            self._notify(
                tid,
                f"[合并队列] PR #{pr} 已合入，但 main 验证失败：{detail}——"
                "队列已暂停，不再继续合并；请排查 main（修复后重新 merge_queue_run）",
            )
            return "pause"
        return "merged"


# ---------------------------------------------------------------------------
# HITL 合并确认（worktrees force 确认同款 payload 契约）
# ---------------------------------------------------------------------------


def _merge_interrupt(payload: dict):
    """合并确认的唯一 interrupt 入口（测试 monkeypatch seam，同 worktrees._force_interrupt）。"""
    from langgraph.types import interrupt

    return interrupt(payload)


def _parse_merge_decision(decision) -> bool:
    """解析 resume 值 {"decisions": [{...}]} → True=批准。

    只认 approve；edit/reject/一切无法识别形态 → False（fail-safe：不合）。
    """
    if not isinstance(decision, dict):
        return False
    decisions = decision.get("decisions")
    if not isinstance(decisions, list) or not decisions:
        return False
    first = decisions[0]
    if not isinstance(first, dict):
        return False
    return first.get("type") == "approve"


def _make_merge_confirmer(permission_state: dict | None) -> Callable[[int, str, str, str], bool]:
    """构造合并确认回调：YOLO 自动批准；有 HITL 通道 → interrupt 弹卡；无通道 → 拒绝。"""

    def confirm(pr: int, merge_method: str, head_sha: str, summary: str) -> bool:
        from src.permissions import current_turn_tid, doom_hitl_enabled, yolo_active

        state = permission_state if isinstance(permission_state, dict) else {}
        tid = current_turn_tid(state)
        if yolo_active(state, tid):
            return True
        if not doom_hitl_enabled(state) or str(tid).startswith("sched-"):
            return False  # 无审批通道（headless/定时任务）→ fail-safe 拒绝
        decision = _merge_interrupt(
            {
                "action_requests": [
                    {
                        "name": "merge_queue_run",
                        "args": {
                            "pr": pr,
                            "merge_method": merge_method,
                            "head_sha": head_sha,
                            "summary": summary,
                        },
                        "id": "",
                        "note": summary,
                    }
                ],
                "review_configs": [],
            }
        )
        return _parse_merge_decision(decision)

    return confirm


# ---------------------------------------------------------------------------
# 工具构建器（主代理模型面 ×5；_ToolContext 承载逻辑，工具体单行委托——
# C901 门禁下嵌套工具体的分支会计入外层函数复杂度，故拆 context 模式）
# ---------------------------------------------------------------------------


def _guard(fn: Callable, *args, label: str) -> str:
    """工具层异常统一转可行动错误文本（不炸图；worktrees._tool_guard 同款）。"""
    try:
        return fn(*args)
    except (MergeQueueError, GhError) as exc:
        return str(exc)
    except Exception as exc:  # noqa: BLE001
        return f"{label} 失败：{type(exc).__name__}: {exc}"


class _ToolContext:
    """工具面共享状态（store/fetch/jump_in/config 档位）+ 五个工具体实现。

    异常直接上抛由 :func:`_guard` 收口；MergeQueueError/GhError 原样作文本。
    """

    def __init__(
        self,
        state: dict,
        root: str,
        store: MergeQueueStore,
        fetch: Callable[[int], object],
        jump_in,
        *,
        auto: bool,
        merge_method: str,
        skip_independent: bool,
        ci_timeout: float,
        verify_main_cmd: str,
        poll_interval: float,
        poll_max_interval: float,
        ci_registry,
    ):
        self._state = state
        self._root = root
        self._store = store
        self._fetch = fetch
        self._jump_in = jump_in
        self._auto = auto
        self._merge_method = merge_method
        self._skip = skip_independent
        self._ci_timeout = ci_timeout
        self._verify_main_cmd = verify_main_cmd
        self._poll_interval = poll_interval
        self._poll_max_interval = poll_max_interval
        self._ci_registry = ci_registry

    # -- 内部装配 -------------------------------------------------------------

    def _tid(self) -> str:
        from src.permissions import current_turn_tid

        return str(current_turn_tid(self._state) or "tool")

    def _registry(self):
        if self._ci_registry is not None:
            return self._ci_registry
        from src.ci_wait import CiWaitRegistry, get_ci_scheduler

        def _notify(tid: str, msg: str) -> None:
            # 生产通知通道 = jump_in（主代理下轮模型调用前注入）；未注入则静默
            if self._jump_in is not None:
                self._jump_in.push(tid, msg)

        return CiWaitRegistry(
            scheduler=get_ci_scheduler(),
            notifier=_notify,
            base_interval=self._poll_interval,
            max_interval=self._poll_max_interval,
        )

    def _runner(self) -> MergeQueueRunner:
        ops = GitMergeExecutor(
            self._root,
            verify_main_cmd=self._verify_main_cmd,
            ci_timeout=self._ci_timeout,
        )
        return MergeQueueRunner(
            self._store,
            ops=ops,
            confirmer=_make_merge_confirmer(self._state),
            fetch_status=self._fetch,
            auto=self._auto,
            merge_method=self._merge_method,
            skip_independent=self._skip,
            ci_timeout=self._ci_timeout,
        )

    # -- 工具体 ---------------------------------------------------------------

    def pr_status(self, pr: int) -> str:
        return format_pr_status(self._fetch(pr))

    def ci_wait(self, pr: int, timeout: float) -> str:
        registry = self._registry()
        tid = self._tid()
        watch = registry.start(f"{tid}:pr-{pr}", pr=pr, timeout=float(timeout), tid=tid)
        if watch.done:
            return f"PR #{pr} CI 已有结论：{watch.message}"
        return (
            f"已登记 PR #{pr} 的 CI 轮询（超时 {float(timeout):g}s；间隔 "
            f"{self._poll_interval:.0f}s 起步退避至 {self._poll_max_interval:.0f}s 封顶）；"
            "出结论（全绿/失败/超时）会自动通知本会话"
        )

    def enqueue(self, pr: int, depends_on, note: str) -> str:
        entries = self._store.load()
        head_sha = ""
        try:
            head_sha = str(getattr(self._fetch(pr), "head_sha", "") or "")
        except Exception:  # noqa: BLE001 — head 仅作提示，取不到不阻塞入队
            pass
        entries = enqueue(entries, pr, depends_on=depends_on or [], note=note, head_sha=head_sha)
        self._store.save(entries)
        deps_text = f"，依赖 {list(depends_on or [])}" if depends_on else ""
        return f"PR #{pr} 已入合并队列{deps_text}（当前队列 {len(entries)} 条；用 merge_queue_run 按序执行）"

    def listing(self) -> str:
        entries = self._store.load()
        if not entries:
            return "合并队列为空（用 merge_queue_enqueue 入队）"
        lines = [f"合并队列（{len(entries)} 条）："]
        for e in entries:
            deps = f" 依赖={list(e.depends_on)}" if e.depends_on else ""
            err = f" 错误={e.last_error}" if e.last_error else ""
            stage = f" 阶段={e.stage}" if e.stage else ""
            lines.append(f"- PR #{e.pr} [{e.status}]{deps}{stage}{err}")
        return "\n".join(lines)

    def run(self) -> str:
        return self._runner().run(tid=self._tid())


def build_merge_queue_tools(
    permission_state: dict | None,
    project_root,
    *,
    store_path: str | None = None,
    fetch_status: Callable[[int], object] | None = None,
    ci_registry=None,
    jump_in=None,
    auto: bool = False,
    merge_method: str = "squash",
    skip_independent: bool = False,
    ci_timeout: float = 3600.0,
    verify_main_cmd: str = DEFAULT_VERIFY_MAIN_CMD,
    poll_interval: float = 30.0,
    poll_max_interval: float = 120.0,
) -> list:
    """构建合并队列工具 ×5（pr_status / ci_wait / merge_queue_enqueue /
    merge_queue_list / merge_queue_run）。

    注入点 = agent._build_main_tools（worktree 工具之后，过 profile allow/deny
    过滤）。工具层异常一律转可行动错误文本返回（不炸图）；**不暴露 auto /
    merge_method 参数**——档位与合并方法只能用户写 jarvis.json（红线）。
    """
    from langchain_core.tools import tool

    state = permission_state if isinstance(permission_state, dict) else {}
    root = str(project_root)
    ctx = _ToolContext(
        state,
        root,
        MergeQueueStore(store_path or default_store_path(root)),
        fetch_status or fetch_pr_status,
        jump_in,
        auto=bool(auto),
        merge_method=merge_method if merge_method in MERGE_METHODS else "squash",
        skip_independent=bool(skip_independent),
        ci_timeout=float(ci_timeout),
        verify_main_cmd=verify_main_cmd,
        poll_interval=float(poll_interval),
        poll_max_interval=float(poll_max_interval),
        ci_registry=ci_registry,
    )

    @tool
    def pr_status(pr: int) -> str:
        """查询 PR 结构化状态：head SHA / mergeable / CI 各检查结论 / verify 结论 / 关联 issue（#379）。

        合并决策的唯一输入；gh CLI 不可用/未登录会返回可行动错误。
        """
        return _guard(ctx.pr_status, pr, label="pr_status")

    @tool
    def ci_wait(pr: int, timeout: float = 3600.0) -> str:
        """登记后台 CI 轮询（立即返回不阻塞主代理）；全绿/失败/超时经会话消息通知（#379）。

        轮询间隔 30s 起步、退避翻倍至 120s 封顶（APScheduler 驱动，非忙等）。
        """
        return _guard(ctx.ci_wait, pr, timeout, label="ci_wait")

    @tool
    def merge_queue_enqueue(pr: int, depends_on: list[int] | None = None, note: str = "") -> str:
        """把 PR 加入合并队列（可声明依赖：depends_on = 必须先合并的 PR 编号列表）（#379）。

        依赖成环/依赖不在队列/重复入队 → 返回可行动错误。failed 条目可重入队。
        """
        return _guard(ctx.enqueue, pr, depends_on, note, label="merge_queue_enqueue")

    @tool
    def merge_queue_list() -> str:
        """列出合并队列：PR / 状态（queued|merged|failed）/ 依赖 / 阶段 / 最近错误（#379）。"""
        return _guard(ctx.listing, label="merge_queue_list")

    @tool
    def merge_queue_run() -> str:
        """按依赖序执行合并队列：verify 核对 → rebase 最新 main → CI 全绿 → 确认 → 合并 → 验证 main（#379）。

        auto=false（缺省）时每次实际合并前弹卡人工确认；任一环节失败即暂停并
        通知（skip_independent=true 才跳过独立 PR 继续）。不绕过任何检查。
        """
        return _guard(ctx.run, label="merge_queue_run")

    return [pr_status, ci_wait, merge_queue_enqueue, merge_queue_list, merge_queue_run]