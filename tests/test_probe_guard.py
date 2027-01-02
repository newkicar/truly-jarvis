"""probe_guard 钉测（错误台账「复现通道遮蔽」族第二次 → RULES `probe-import-root-lock`）。

scripts/probe_guard.py 非包内模块，经 importlib 按文件路径装载（不依赖 sys.path）。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "probe_guard", ROOT / "scripts" / "probe_guard.py"
)
assert _spec is not None and _spec.loader is not None
probe_guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe_guard)


def test_assert_import_root_accepts_real_repo_root():
    """正确示例（不误伤）：pytest 环境下 src 解析自仓库根，断言须放行。"""
    actual = probe_guard.assert_import_root(ROOT)
    assert actual.parent == (ROOT / "src").resolve()
    assert actual.exists()


def test_assert_import_root_rejects_foreign_root():
    """错误示例（能拦遮蔽）：foreign root 下期望路径 ≠ 实际解析位置 → 抛错并附实际路径。

    模拟形态 = editable install 把 src 供给另一 checkout（#357/#424 实证：
    探针在工作树里解析到主仓库 src，结论无效）。
    """
    foreign = ROOT / ".scratch" / "probe_guard_foreign_root"
    with pytest.raises(probe_guard.ProbeImportRootError) as excinfo:
        probe_guard.assert_import_root(foreign)
    message = str(excinfo.value)
    assert str((ROOT / "src").resolve()) in message  # 附实际解析位置，当场拆穿遮蔽
    assert "editable install" in message


def test_lock_import_root_inserts_path_and_is_idempotent():
    """lock 后 root 在 sys.path[0] 且断言通过；重复调用不产生重复条目。"""
    saved = list(sys.path)
    try:
        root_str = str(ROOT.resolve())
        actual = probe_guard.lock_import_root(ROOT)
        assert sys.path[0] == root_str
        assert actual.parent == (ROOT / "src").resolve()
        probe_guard.lock_import_root(ROOT)
        assert sys.path.count(root_str) == 1
        assert sys.path[0] == root_str
    finally:
        sys.path[:] = saved