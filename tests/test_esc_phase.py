"""#301 D1 — EscPhaseMachine 转移真值表契约测试（纯内存，无前端依赖）。

覆盖：真值表 5 行 × 窗口内/外、窗口边界（恰等于 window / 差一点）、reset、
arm 注入（过期窗口 / TUI 门占用拒绝撤回后重 prime）、双实例独立（主/侧槽）。
不用 tmp_path/tempfile（宿主中毒史）；无 textual/PySide6 依赖。
"""
from src.esc_phase import (
    CANCEL,
    PRIME_CANCEL,
    PRIME_UNDO,
    UNDO,
    EscPhaseMachine,
)

W = 1.5
T0 = 1000.0  # 任意单调时钟基准（远离 0，避免 arm(…, 0.0) 语义混淆）


def _machine() -> EscPhaseMachine:
    return EscPhaseMachine(W)


# ---------------------------------------------------------------------------
# 真值表 5 行 × running 且非 draining
# ---------------------------------------------------------------------------


def test_row_idle_running_primes_cancel():
    m = _machine()
    assert m.press(T0, running=True) == PRIME_CANCEL
    assert m.phase == EscPhaseMachine.CANCEL_PRIMED
    assert m.primed_at == T0


def test_row_cancel_primed_in_window_running_cancels_and_cascades_to_undo_prime():
    m = _machine()
    m.press(T0, running=True)  # Esc#1 prime 取消
    assert m.press(T0 + 0.5, running=True) == CANCEL  # Esc#2 窗口内
    assert m.phase == EscPhaseMachine.UNDO_PRIMED  # 取消完成即 prime 撤回（级联）
    assert m.primed_at == T0 + 0.5


def test_row_cancel_primed_expired_running_reprimes_cancel():
    m = _machine()
    m.press(T0, running=True)
    assert m.press(T0 + W + 0.1, running=True) == PRIME_CANCEL  # 过期：重 prime
    assert m.phase == EscPhaseMachine.CANCEL_PRIMED
    assert m.primed_at == T0 + W + 0.1


def test_row_undo_primed_in_window_running_reprimes_cancel():
    """取消武装覆盖撤回 prime（对齐 GUI 旧行为：running 分支先 disarm undo）。"""
    m = _machine()
    m.arm(EscPhaseMachine.UNDO_PRIMED, T0)
    assert m.press(T0 + 0.5, running=True) == PRIME_CANCEL
    assert m.phase == EscPhaseMachine.CANCEL_PRIMED


def test_row_undo_primed_expired_running_reprimes_cancel():
    m = _machine()
    m.arm(EscPhaseMachine.UNDO_PRIMED, T0)
    assert m.press(T0 + W + 0.1, running=True) == PRIME_CANCEL
    assert m.phase == EscPhaseMachine.CANCEL_PRIMED


# ---------------------------------------------------------------------------
# 真值表 5 行 × 空闲或 draining
# ---------------------------------------------------------------------------


def test_row_idle_idle_primes_undo():
    m = _machine()
    assert m.press(T0, running=False) == PRIME_UNDO
    assert m.phase == EscPhaseMachine.UNDO_PRIMED
    assert m.primed_at == T0


def test_row_cancel_primed_in_window_idle_undoes():
    m = _machine()
    m.press(T0, running=False)  # prime 撤回
    # 直接构造 CANCEL_PRIMED 相位验证该行的空闲转移（prime 取消后回合已结束的场景）
    m.arm(EscPhaseMachine.CANCEL_PRIMED, T0)
    assert m.press(T0 + 0.5, running=False) == UNDO
    assert m.phase == EscPhaseMachine.IDLE
    assert m.primed_at == 0.0


def test_row_cancel_primed_expired_idle_primes_undo():
    m = _machine()
    m.arm(EscPhaseMachine.CANCEL_PRIMED, T0)
    assert m.press(T0 + W + 0.1, running=False) == PRIME_UNDO
    assert m.phase == EscPhaseMachine.UNDO_PRIMED
    assert m.primed_at == T0 + W + 0.1


def test_row_undo_primed_in_window_idle_undoes():
    m = _machine()
    m.arm(EscPhaseMachine.UNDO_PRIMED, T0)
    assert m.press(T0 + 0.5, running=False) == UNDO
    assert m.phase == EscPhaseMachine.IDLE


def test_row_undo_primed_expired_idle_reprimes_undo():
    m = _machine()
    m.arm(EscPhaseMachine.UNDO_PRIMED, T0)
    assert m.press(T0 + W + 0.1, running=False) == PRIME_UNDO  # 过期：重 prime
    assert m.phase == EscPhaseMachine.UNDO_PRIMED
    assert m.primed_at == T0 + W + 0.1
    assert m.press(T0 + W + 0.6, running=False) == UNDO  # 重 prime 后窗口内即撤回


def test_draining_falls_into_idle_column():
    """draining（取消收尾中）与空闲同列：UNDO_PRIMED 窗口内直接撤回，不再武装取消。"""
    m = _machine()
    m.arm(EscPhaseMachine.UNDO_PRIMED, T0)
    assert m.press(T0 + 0.5, running=True, draining=True) == UNDO
    assert m.phase == EscPhaseMachine.IDLE


# ---------------------------------------------------------------------------
# 窗口边界：恰等于 window = 过期；差一点 = 窗口内
# ---------------------------------------------------------------------------


def test_window_boundary_exactly_window_is_expired():
    m = _machine()
    m.arm(EscPhaseMachine.UNDO_PRIMED, T0)
    assert m.press(T0 + W, running=False) == PRIME_UNDO  # now - at == window → 不在窗口内


def test_window_boundary_just_under_window_is_inside():
    m = _machine()
    m.arm(EscPhaseMachine.UNDO_PRIMED, T0)
    assert m.press(T0 + W - 1e-9, running=False) == UNDO
    m2 = _machine()
    m2.arm(EscPhaseMachine.CANCEL_PRIMED, T0)
    assert m2.press(T0 + W - 1e-9, running=True) == CANCEL


# ---------------------------------------------------------------------------
# reset / arm
# ---------------------------------------------------------------------------


def test_reset_returns_to_idle():
    m = _machine()
    m.press(T0, running=True)
    m.press(T0 + 0.1, running=True)  # → UNDO_PRIMED
    assert m.phase == EscPhaseMachine.UNDO_PRIMED
    m.reset()
    assert m.phase == EscPhaseMachine.IDLE
    assert m.primed_at == 0.0
    assert m.press(T0 + 1.0, running=False) == PRIME_UNDO  # 复位后重新走空闲 prime


def test_arm_injects_expired_window():
    """arm 注入过期窗口（测试/前端注入用）：press 判定为过期，不撤回。"""
    m = _machine()
    m.arm(EscPhaseMachine.UNDO_PRIMED, T0 - 10.0)
    assert m.press(T0, running=False) == PRIME_UNDO  # 过期 → 重 prime 而非撤回


def test_arm_undo_prime_then_press_undoes():
    """TUI 门占用拒绝撤回后回填撤回相位 → 下次窗口内 press 即撤回。"""
    m = _machine()
    # press 返回 undo 时相位置 IDLE；撤回被门占用拒绝 → 回填撤回 prime
    assert m.press(T0, running=False) == PRIME_UNDO
    m.arm(EscPhaseMachine.UNDO_PRIMED, T0 + 0.2)
    assert m.press(T0 + 0.4, running=False) == UNDO
    assert m.phase == EscPhaseMachine.IDLE



# ---------------------------------------------------------------------------
# 双实例独立（模拟主/侧槽）
# ---------------------------------------------------------------------------


def test_two_instances_are_independent():
    main_m = _machine()
    side_m = _machine()
    assert main_m.press(T0, running=True) == PRIME_CANCEL
    assert side_m.phase == EscPhaseMachine.IDLE  # 侧槽不受主槽 prime 影响
    assert side_m.press(T0 + 0.1, running=False) == PRIME_UNDO
    assert main_m.press(T0 + 0.2, running=True) == CANCEL  # 主槽仍走自己的取消段
    assert main_m.phase == EscPhaseMachine.UNDO_PRIMED
    assert side_m.phase == EscPhaseMachine.UNDO_PRIMED
    main_m.reset()
    assert main_m.phase == EscPhaseMachine.IDLE
    assert side_m.phase == EscPhaseMachine.UNDO_PRIMED  # reset 只作用本实例
