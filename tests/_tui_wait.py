"""tests/_tui_wait.py — #420：TUI 异步 pilot 有界等待共享 helper。

范式参考：lilbee tests/_async_wait.py 的 wait_until(pilot, predicate, timeout)——
泵消息循环至谓词成立或预算耗尽，返回谓词终值；调用方随后跑真实断言
（helper 只等待、不断言）。

背景（#420）：CI 高负载下单次 pilot.pause()（Textual wait_for_idle 墙钟预算
最大 1s）可超过测试注入的固定小超时（如审批超时 0.2s），观察点落后于产品
超时动作 → 间歇红。有界等待循环 + 事件捕获观察消除该「固定小超时 vs 断言
观察点」竞态。

禁盲 sleep：循环内 interval sleep 是有界循环的泵送节奏（与 test_tui.py /
test_tui_log.py 既有有界等待循环同族），谓词每轮重估、预算有限、不盲等。
"""
from __future__ import annotations

import asyncio
import time


async def wait_until(pilot, predicate, timeout: float = 10.0, interval: float = 0.05) -> bool:
    """泵送 pilot 消息至 predicate() 为真或超时预算耗尽；返回谓词终值。

    - 先查谓词：快机即时成立、零等待；
    - 每轮 await pilot.pause()（泵送屏幕/消息队列，让被测任务推进）+ interval
      （让出 CPU 给 worker 线程）；
    - 预算耗尽后最后一次求值谓词并返回——无隐藏二次语义，断言归调用方。
    """
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        await pilot.pause()
        await asyncio.sleep(interval)


def screen_diag(app) -> str:
    """#420 AC③：screen 栈/当前屏幕类型诊断串（附断言失败消息便于红灯定位）。

    诊断自身绝不抛异常（否则吞掉真实断言错误）。
    """
    try:
        stack = list(getattr(app, "screen_stack", None) or [])
        names = ", ".join(type(screen).__name__ for screen in stack) or "<empty>"
        return f"screen_stack=[{names}] current={type(app.screen).__name__}"
    except Exception:  # 诊断降级：宁可缺信息不可掩盖原始断言
        return "<screen_diag 不可用>"
