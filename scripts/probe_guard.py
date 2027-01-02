#!/usr/bin/env python3
r"""独立探针脚本的导入根锁定（错误台账：2026-12-31 #357 首发 / 2027-01-02 #424 第二次，「复现通道遮蔽——editable install 遮蔽工作树 src」族）。

本仓库是可编辑安装（jarvis → 主仓库）。独立脚本（.scratch/probe.py 等）
以 `python probe.py` 运行时 sys.path[0] = 脚本目录，PathFinder 未命中 `src`
→ editable install finder 供给**主仓库**的 src，而非当前工作树——探针结论
无效（#357 假阴性复现通道、#424 dev 探针首跑误报均属此类）。pytest 免疫
（rootdir 自动插入 sys.path 首位）。

纪律（RULES.md `probe-import-root-lock`）：pytest 之外 import `src.*` 的
独立探针脚本，第一动作必须锁定导入根并断言：

    import sys
    from pathlib import Path
    ROOT = Path(__file__).resolve().parent.parent   # 探针在 .scratch/ 下
    sys.path.insert(0, str(ROOT / "scripts"))
    from probe_guard import lock_import_root
    lock_import_root(ROOT)                           # 之后才许 import src.*
    import src.tui_turn  # noqa: E402  （解析必命中本工作树）

lock_import_root 把 root 插到 sys.path[0] 并断言 `src` 包解析自 root；
src 已在锁定前被错误解析（sys.modules 缓存）时抛 ProbeImportRootError——
此时须重启进程、把锁定调用挪到任何 src 导入之前。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


class ProbeImportRootError(RuntimeError):
    """`src` 包解析位置不在期望根内（editable install 遮蔽 / 未锁工作树）。"""


def _src_origin() -> Path | None:
    """返回 src 包实际解析到的 __init__.py 路径（命名空间包退回首目录）。"""
    spec = importlib.util.find_spec("src")
    if spec is None:
        return None
    if spec.origin:
        return Path(spec.origin)
    locations = list(spec.submodule_search_locations or [])
    return Path(locations[0]) if locations else None


def assert_import_root(root: str | Path) -> Path:
    """断言 `src` 包解析自 root，返回实际 __init__.py 路径；否则抛错。

    错误示例（#357/#424 实证形态）：editable install 把 src 供给主仓库，
    探针在工作树里跑出「修复前也全绿/全红」的无效结论。本函数在解析位置
    ≠ root 时抛 ProbeImportRootError 并附实际路径，当场拆穿遮蔽。
    """
    root = Path(root).resolve()
    actual = _src_origin()
    if actual is None:
        raise ProbeImportRootError(
            f"找不到 src 包（期望 {root / 'src'}）——确认 root 指向仓库根且已插入 sys.path"
        )
    actual = actual.resolve()
    expected = (root / "src" / "__init__.py").resolve()
    if actual != expected:
        raise ProbeImportRootError(
            f"src 包解析位置不在期望根内（editable install 遮蔽工作树？）：\n"
            f"  实际: {actual}\n"
            f"  期望: {expected}\n"
            f"处置：lock_import_root({root}) 须在**任何** src 导入之前调用；"
            "若 src 已在 sys.modules 中被错误解析，须重启探针进程。"
        )
    return actual


def lock_import_root(root: str | Path) -> Path:
    """把 root 插到 sys.path[0]（幂等）并断言 src 解析自 root。"""
    root = Path(root).resolve()
    root_str = str(root)
    sys.path[:] = [p for p in sys.path if p != root_str]
    sys.path.insert(0, root_str)
    return assert_import_root(root)