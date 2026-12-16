"""C901 复杂度增量门禁（issue #183）。

原则（「提示词是建议，代码才是边界」）：存量复杂度债务锁定在
lint-baseline/c901-baseline.txt 中可逐次清偿；「新增」违规必须被门禁拦截，
不允许靠新增 noqa / 调低阈值绕过（门禁只认基线 diff）。

用法（仓库根执行）：
  python scripts/lint_gate.py            # 检查：0=无新增违规；1=有新增违规；2=门禁无法运行（fail-closed）
  python scripts/lint_gate.py --update   # 以当前违规重写基线（随清偿债务的代码改动一起提交 diff）

阈值源仍是 ruff.toml [lint.mccabe] max-complexity；CLI --select C901 覆盖
配置的 select/ignore 只扫复杂度（ruff 0.17.6 实证：C901 出现在扫描结果）。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

BASELINE_REL = os.path.join("lint-baseline", "c901-baseline.txt")
_KEY_RE = re.compile(r"^[\w\-./]+::\w+$")
_MSG_RE = re.compile(r"^`(\w+)` is too complex \((\d+) > (\d+)\)$")
_HEADER = (
    "# C901 基线（存量复杂度债务；键 = 文件::函数，行号漂移无关）\n"
    "# 重新生成：python scripts/lint_gate.py --update（随清偿债务的代码改动一起提交）\n"
)


class GateError(Exception):
    """门禁无法正常运行 → fail-closed（exit 2）。"""


def repo_root() -> Path:
    """scripts/ 的上一级（worktree 无关）。"""
    return Path(__file__).resolve().parent.parent


def resolve_ruff() -> list[str]:
    """PATH 上的 ruff 优先，否则当前解释器内的 ruff 模块（CI 经 pip 安装）。"""
    if shutil.which("ruff"):
        return ["ruff"]
    return [sys.executable, "-m", "ruff"]


def parse_message(message: str) -> tuple[str, int] | None:
    """解析 C901 诊断消息 -> (函数名, 复杂度)；不可解析返回 None。"""
    match = _MSG_RE.match(message.strip())
    if match is None:
        return None
    return match.group(1), int(match.group(2))


def load_baseline(path: Path) -> set[str]:
    """解析基线键（行格式 `path::func # C=n`；# 起为注释）。缺文件/键非法 -> GateError。"""
    if not path.is_file():
        raise GateError(f"基线缺失: {path}")
    keys: set[str] = set()
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if not _KEY_RE.match(line):
            raise GateError(f"基线键非法: {line!r}")
        keys.add(line)
    return keys


def write_baseline(path: Path, scan: dict[str, int]) -> None:
    """以当前违规重写基线（键排序，复杂度尾注）。"""
    lines = [_HEADER]
    lines.extend(f"{key}  # C={scan[key]}\n" for key in sorted(scan))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(lines), encoding="utf-8")


def diff(current: set[str], baseline: set[str]) -> tuple[set[str], set[str]]:
    """返回 (新增, 已清偿)：新增 = 当前有而基线无（拦截）；已清偿 = 基线有而当前无。"""
    return current - baseline, baseline - current


def run_scan(root: Path) -> dict[str, int]:
    """跑 ruff C901 扫描，返回 {键: 复杂度}；ruff 报错/结果不可解析 -> GateError。"""
    cmd = resolve_ruff() + [
        "check",
        "--select",
        "C901",
        "--output-format",
        "json",
        "--no-cache",
        "--no-fix",
        ".",
    ]
    proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True)
    if proc.returncode not in (0, 1):
        raise GateError(f"ruff exit={proc.returncode}: {proc.stderr.strip()[:500]}")
    data = json.loads(proc.stdout or "[]")
    if isinstance(data, dict):  # 旧版 ruff 的 {"results": [...]} 形状兼容
        data = data.get("results", [])
    scan: dict[str, int] = {}
    for item in data:
        if item.get("code") != "C901":
            continue
        parsed = parse_message(str(item.get("message", "")))
        if parsed is None:
            raise GateError(f"C901 诊断消息不可解析: {item.get('message')!r}")
        rel = os.path.relpath(str(item["filename"]), str(root))
        key = f"{rel.replace(os.sep, '/')}::{parsed[0]}"
        scan[key] = parsed[1]
    return scan


def check(root: Path, baseline_rel: str = BASELINE_REL) -> int:
    """检查模式：基线缺失/ruff 失败 -> 2；有新增违规 -> 1；无新增 -> 0。"""
    try:
        baseline = load_baseline(root / baseline_rel)
        scan = run_scan(root)
    except GateError as exc:
        print(f"[lint-gate] 失败（fail-closed）: {exc}")
        return 2
    new, gone = diff(set(scan), baseline)
    if new:
        print(f"[lint-gate] 失败：相对基线新增 {len(new)} 处 C901 违规：")
        for key in sorted(new):
            print(f"  + {key}  (C={scan[key]})")
        print("[lint-gate] 请修复；显式接受后运行 --update 并提交基线 diff")
        return 1
    if gone:
        print(f"[lint-gate] 已清偿 {len(gone)} 项基线条目: " + ", ".join(sorted(gone)))
        print("[lint-gate] 请运行 python scripts/lint_gate.py --update 收缩基线并提交")
    else:
        print(f"[lint-gate] OK：基线 {len(scan)} 项 C901，无新增违规")
    return 0


def update(root: Path, baseline_rel: str = BASELINE_REL) -> int:
    """--update：以当前违规重写基线。"""
    try:
        scan = run_scan(root)
        write_baseline(root / baseline_rel, scan)
    except GateError as exc:
        print(f"[lint-gate] 失败（fail-closed）: {exc}")
        return 2
    print(f"[lint-gate] 基线已更新：{len(scan)} 项 -> {root / baseline_rel}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if "--update" in args:
        return update(repo_root())
    return check(repo_root())


if __name__ == "__main__":
    sys.exit(main())