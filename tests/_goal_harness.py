"""Goal 命令测试共享 harness：自建临时目录纪律（禁 tmp_path / tempfile.mkdtemp，
本机 pytest 基 temp 目录 WinError5 中毒先例）。

tests/ 下 goal 相关测试统一 `from tests._goal_harness import goal_tmp`。
"""
import os
import shutil
import uuid
from contextlib import contextmanager
from pathlib import Path

_GOAL_TEST_BASE = Path(__file__).resolve().parent.parent / ".scratch" / "goal-cmd-test-tmp"


@contextmanager
def goal_tmp(name: str):
    """os.makedirs 自建唯一目录（uuid8 后缀防并发撞名），用完 rmtree。"""
    d = _GOAL_TEST_BASE / f"{name}-{uuid.uuid4().hex[:8]}"
    os.makedirs(d, exist_ok=True)
    # #72: JARVIS_HOME 隔离——load_config 读不到本机真实 ~/.jarvis/jarvis.json
    # （本机 goals.max_turns: 0 会泄漏出 1/∞ 污染断言）；d 无 jarvis.json → 回落默认 200。
    # finally 按 prev 还原（prev 为 None 时 pop，否则写回），避免跨测试/跨会话泄漏。
    prev = os.environ.get("JARVIS_HOME")
    os.environ["JARVIS_HOME"] = str(d)
    try:
        yield d
    finally:
        if prev is None:
            os.environ.pop("JARVIS_HOME", None)
        else:
            os.environ["JARVIS_HOME"] = prev
        shutil.rmtree(d, ignore_errors=True)
