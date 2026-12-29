"""Esc 三段阶段机（prime 取消 → 取消+prime 撤回 → 撤回）——TUI/GUI 共享纯机制内核（#301）。

纯机制模块：不依赖任何前端框架、不起定时器、不做 IO、不 notify；时间一律由调用方
传入（单调时钟读数），窗口过期为惰性判定（press 时比较时间戳），无需外部 timer 清理。

前端接线约定：
- press 返回的 action 由前端映射到副作用（notify / 取消 worker / 触发撤回）；
- 前端专属前置层（TUI 阅读态退出、GUI 补全弹层关闭、GUI 状态行文案）不进机，留在前端；
- GUI 的「drain 中」（取消已请求、worker 收尾）经 ``draining=True`` 落入撤回段；
  TUI 取消体已 pop worker，天然落入空闲段（draining 恒 False，与旧内联实现一致）。

语义（两前端一致，1.5s 窗口）：运行中 Esc#1 只提醒 → Esc#2（窗口内）真取消并转入
撤回 prime → Esc#3（窗口内）撤回上一轮；空闲态双 Esc 撤回。窗口边界取
「``now - at < window`` 为窗口内」（与 GUI 旧判定一致）。
"""
from __future__ import annotations

# press 返回值（action 名）
PRIME_CANCEL = "prime_cancel"  # Esc#1：prime 取消——前端只提醒
CANCEL = "cancel"              # Esc#2（窗口内）：真取消，相位转入撤回 prime
PRIME_UNDO = "prime_undo"      # 空闲 Esc#1：prime 撤回——前端只提醒
UNDO = "undo"                  # 空闲 Esc#2（窗口内）：撤回上一轮


class EscPhaseMachine:
    """逐槽 Esc 三段阶段机（prime 取消 → 取消+prime 撤回 → 撤回）。

    纯机制：不 notify、不起定时器、不做 IO；前端把返回的 action 映射到副作用。
    窗口过期 = 惰性判定（press 时比较时间戳），无需外部 timer。

    转移真值表（#301 D1；每槽一实例，主/侧槽互不串相位；窗口内 = ``now - at < window``）：

    - IDLE：运行中 → CANCEL_PRIMED，返 ``prime_cancel``；空闲/draining → UNDO_PRIMED，返 ``prime_undo``。
    - CANCEL_PRIMED 窗口内：运行中 → UNDO_PRIMED，返 ``cancel``；空闲/draining → IDLE，返 ``undo``。
    - CANCEL_PRIMED 过期：运行中 → CANCEL_PRIMED（重 prime），返 ``prime_cancel``；
      空闲/draining → UNDO_PRIMED，返 ``prime_undo``。
    - UNDO_PRIMED 窗口内：运行中 → CANCEL_PRIMED（**取消武装覆盖撤回 prime**，对齐
      GUI 旧行为），返 ``prime_cancel``；空闲/draining → IDLE，返 ``undo``。
    - UNDO_PRIMED 过期：运行中 → CANCEL_PRIMED，返 ``prime_cancel``；
      空闲/draining → UNDO_PRIMED（重 prime），返 ``prime_undo``。
    """

    IDLE = "idle"
    CANCEL_PRIMED = "cancel_primed"
    UNDO_PRIMED = "undo_primed"

    def __init__(self, window: float = 1.5) -> None:
        self._window = window
        self._phase = self.IDLE
        self._at = 0.0

    @property
    def phase(self) -> str:
        """当前相位（IDLE / CANCEL_PRIMED / UNDO_PRIMED）。"""
        return self._phase

    @property
    def primed_at(self) -> float:
        """当前相位的武装时间戳（调用方传入的单调时钟读数；未武装过为 0.0）。"""
        return self._at

    def press(self, now: float, *, running: bool, draining: bool = False) -> str:
        """返回 "prime_cancel" | "cancel" | "prime_undo" | "undo"，并更新内部相位。

        ``running``/``draining`` 由前端按当轮实况判定后传入（GUI：gate.is_running /
        gate.peek_cancelled；TUI：worker 活跃判定，draining 恒 False）。
        """
        in_window = now - self._at < self._window
        if running and not draining:
            # 运行中且未取消：Esc#1 prime 取消；窗口内 Esc#2 取消并立即 prime 撤回。
            # UNDO_PRIMED（取消武装覆盖撤回 prime）与过期 CANCEL_PRIMED 均重 prime。
            if self._phase == self.CANCEL_PRIMED and in_window:
                self._phase = self.UNDO_PRIMED
                self._at = now
                return CANCEL
            self._phase = self.CANCEL_PRIMED
            self._at = now
            return PRIME_CANCEL
        # 空闲或取消收尾（drain）：撤回段——撤回 prime 窗口内即撤回，否则 prime 撤回。
        if self._phase in (self.CANCEL_PRIMED, self.UNDO_PRIMED) and in_window:
            self._phase = self.IDLE
            self._at = 0.0
            return UNDO
        self._phase = self.UNDO_PRIMED
        self._at = now
        return PRIME_UNDO

    def reset(self) -> None:
        """回 IDLE（切会话/折叠侧槽/teardown 用；撤回 prime 一并清除）。"""
        self._phase = self.IDLE
        self._at = 0.0

    def arm(self, phase: str, at: float) -> None:
        """直接置相位+时间戳（测试注入过期窗口、TUI 门占用拒绝撤回后重 prime 用）。"""
        self._phase = phase
        self._at = at
