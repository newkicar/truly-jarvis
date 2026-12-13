"""定时任务空闲门控（#149 工单 06）：交互回合忙碌跟踪 + 轮询门。

原理「提示词是建议，代码才是边界」：cron tick 不抢占进行中的交互回合。

- BusyTracker：thread-safe 计数器，begin_turn/end_turn 按 thread_id（可嵌套，
  未知 tid 的 end_turn 不崩）；interactive_busy() = 任一 tid 计数 > 0。
- src/streaming.py 的 run_agent_turn 薄封装在进/出时调 begin_turn/end_turn
  （交互回合唯一入口；定时任务 kernel 直调 agent.invoke 不走这里——
  定时回合互不阻塞、互不标忙）。
- idle_gate_wait 轮询 is_busy 直至空闲或超时放弃；is_busy 抛异常 =
  fail-open 当空闲（门只防抢占，不杀任务）。

测试用 _reset_default() 复位模块级默认实例（防测试间泄漏）。
"""
import threading


class BusyTracker:
    """线程 × 回合计数的忙碌跟踪器（嵌套回合累计计数）。"""

    def __init__(self) -> None:
        self._counts: dict[str, int] = {}
        self._lock = threading.Lock()

    def begin_turn(self, thread_id: str) -> None:
        with self._lock:
            self._counts[thread_id] = self._counts.get(thread_id, 0) + 1

    def end_turn(self, thread_id: str) -> None:
        """减一；计数归零时移除 tid。未知 tid 不崩（幂等 no-op）。"""
        with self._lock:
            n = self._counts.get(thread_id, 0)
            if n <= 1:
                self._counts.pop(thread_id, None)
            else:
                self._counts[thread_id] = n - 1

    def interactive_busy(self) -> bool:
        with self._lock:
            return any(c > 0 for c in self._counts.values())


_DEFAULT = BusyTracker()


def begin_turn(thread_id: str) -> None:
    """默认 tracker 标记交互回合开始。"""
    _DEFAULT.begin_turn(thread_id)


def end_turn(thread_id: str) -> None:
    """默认 tracker 标记交互回合结束。"""
    _DEFAULT.end_turn(thread_id)


def interactive_busy() -> bool:
    """默认 tracker 是否有任一交互线程忙碌。"""
    return _DEFAULT.interactive_busy()


def _reset_default() -> None:
    """测试用：把模块级默认 tracker 换回全新实例。"""
    global _DEFAULT
    _DEFAULT = BusyTracker()
