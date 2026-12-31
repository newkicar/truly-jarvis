"""#391 capture_subagent_middleware 并发 patch/restore 竞态——确定性回归测试。

根因（issue #391，CI test_evals 间歇红签名）：``capture_subagent_middleware``
（#364 产物）用类级 monkeypatch ``SubAgentMiddleware.__init__`` 捕获中间件实例，
无锁。并发 ``build_agent`` 双线程交错：A patch → B patch（叠在 A_cap 上）→
A 构造 + finally 还原 ``__init__=real``（把 B_cap 覆盖掉）→ B 构造走 real init →
B 的 captured 为空 → ``RuntimeError: 未捕获 SubAgentMiddleware 实例``（后构建线程必炸）。

修复（#391）：全局锁把整个 patch → create_call → restore 窗口包成临界区，
patch 不再叠加、restore 不再互相覆盖。

编排（全部 threading.Event，禁 sleep 盲等；复刻 issue 所附复现脚本的交错模式）：
- 主线程等 A 进窗口（a_in）后才启动 B——两个世界下 A 都先行；
- **修复前**：B 在 A 窗口内 patch（叠在 A_cap 上）→ A 构造（经 B_cap→A_cap 链捕获）
  → A finally 还原 real（覆盖 B_cap）→ B 构造走 real → captured 空 → RuntimeError（红灯）；
- **修复后**：B 被锁挡在窗外直至 A 窗口关闭 → B patch 落在干净 real 上 →
  双线程各自捕获正确 + 类属性完整还原（绿灯）。

create_a 等 B 进窗口的有界超时（``_GRACE``）是两个世界的兜底：修复后 B 只能等 A
释放锁才能进窗，b_in 永不会来——超时后 A 自行构造。修复前 B 毫秒级进窗（线程启动 +
缓存 import + patch），余量百万倍级；这不是盲等竞态出现的 sleep。

测试纪律（AGENTS.md）：纯内存（patch 模块属性 + dummy 类，无 tmp_path/磁盘）；
同步一律 threading.Event；join/wait 全有界。
"""

import threading

import deepagents.middleware.subagents as sam_mod

from src.background_subagents import capture_subagent_middleware

_TIMEOUT = 10.0  # 有界等待上限（test_background_subagent 同纪律：超时 = 失败，不盲等）
_GRACE = 3.0  # create_a 等 B 叠 patch 的兜底窗口（修复后 B 被锁挡在窗外，见模块 docstring）


class _DummySAM:
    """替身：模拟 SubAgentMiddleware 的可实例化形态（与 deepagents 真实构造解耦）。"""

    def __init__(self, *args, **kwargs):
        pass


def test_concurrent_capture_window_serialized(monkeypatch) -> None:
    """并发双线程捕获窗口互不覆盖：B 不得复现 CI 失败签名，且捕获/还原语义不变。"""
    monkeypatch.setattr(sam_mod, "SubAgentMiddleware", _DummySAM)
    dummy_init = _DummySAM.__init__

    a_in = threading.Event()  # A 已进 create 窗口（patch 已生效）
    b_in = threading.Event()  # B 已进 create 窗口（修复前 = 叠在 A_cap 上）
    a_out = threading.Event()  # A 的捕获窗口已完整关闭（finally 还原完成）
    results: dict[str, tuple] = {}
    instances: dict[str, object] = {}

    def create_a():
        a_in.set()
        b_in.wait(_GRACE)  # 修复前：等 B 叠上；修复后：超时兜底自行构造
        inst = _DummySAM()
        instances["A"] = inst
        return "A_OK"

    def create_b():
        b_in.set()
        # 等 A 窗口完整关闭：修复前 A 的还原已把 __init__ 打回 real（B 构造将无人捕获）；
        # 修复后 A 正常收尾（B 的 patch 落在干净 real 上，B 构造捕获正确）。
        a_out.wait(_TIMEOUT)
        inst = _DummySAM()
        instances["B"] = inst
        return "B_OK"

    def run(tag: str, create) -> None:
        try:
            compiled, mw = capture_subagent_middleware(create)
            results[tag] = ("ok", compiled, mw)
        except RuntimeError as exc:
            results[tag] = ("RuntimeError", str(exc))
        finally:
            if tag == "A":
                a_out.set()  # A 失败也放行 B（防挂起）

    ta = threading.Thread(target=run, args=("A", create_a), name="cap391-a")
    tb = threading.Thread(target=run, args=("B", create_b), name="cap391-b")
    ta.start()
    assert a_in.wait(_TIMEOUT), "A 未进入捕获窗口"
    tb.start()
    ta.join(_TIMEOUT * 3)
    tb.join(_TIMEOUT * 3)
    assert not ta.is_alive() and not tb.is_alive(), "线程未在有界时间内结束"

    # ① 核心断言：B 不得炸 CI 签名（修复前红灯在此：B = RuntimeError）
    b = results.get("B")
    assert b is not None, "B 线程未产生结果"
    assert b[0] == "ok", f"B 线程捕获失败（竞态未修复）：{b}"
    a = results.get("A")
    assert a is not None and a[0] == "ok", f"A 线程捕获失败：{a}"

    # ② 捕获语义不变：各线程捕获到自己构造的实例（线程局部过滤仍生效）
    assert results["A"][2] is instances["A"]
    assert results["B"][2] is instances["B"]

    # ③ 无 wrapper 泄漏：窗口关闭后 __init__ 完整还原（全局临界区不变量；
    #    条件还原式修法会在此泄漏他人 wrapper 而红灯）
    assert sam_mod.SubAgentMiddleware.__init__ is dummy_init
