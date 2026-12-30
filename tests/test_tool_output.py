"""#348 工具输出落盘模块测试（src/tool_output.py）：命名 / 清理 / 失败降级。

目录全部自建（本机 pytest 基 temp 中毒史 → 禁 tmp_path/tempfile.mkdtemp）。
"""
import os
import shutil
import time
import uuid

from src.tool_output import TOOL_OUTPUT_KEEP, dump_tool_output, tool_output_dir

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))


class _Case:
    """每用例自建目录，用完即删。"""

    def __init__(self, name: str) -> None:
        self.dir = os.path.join(_TESTS_DIR, ".tmp_tool_output", name, uuid.uuid4().hex[:8])
        os.makedirs(self.dir, exist_ok=True)

    def teardown(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)


def test_tool_output_dir_location():
    p = tool_output_dir("Z:/some/root")
    assert p.name == "tool-output"
    assert p.parent.name == ".jarvis"


def test_dump_writes_file_with_timestamp_name():
    c = _Case("dump")
    try:
        d = os.path.join(c.dir, "out")
        p = dump_tool_output(d, "execute", "hello\nworld\n")
        assert p is not None
        assert p.exists()
        assert p.read_text(encoding="utf-8") == "hello\nworld\n"
        # 命名约定：<YYYYmmdd-HHMMSS-微秒>-<工具名>.log
        assert p.name.endswith("-execute.log")
        assert len(p.stem.rsplit("-", 1)[0].split("-")) == 3
    finally:
        c.teardown()


def test_tool_name_sanitized_no_separators():
    c = _Case("sanitize")
    try:
        d = os.path.join(c.dir, "out")
        p = dump_tool_output(d, "../evil/../read file", "x")
        assert p is not None
        # 路径分隔符被替换（无遍历面）；文件名留在目标目录内
        assert "/" not in p.name and "\\" not in p.name
        assert str(p.parent) == d
    finally:
        c.teardown()


def test_prune_keeps_latest_50():
    c = _Case("prune")
    try:
        d = os.path.join(c.dir, "out")
        os.makedirs(d)
        base = time.time() - 1000
        for i in range(60):
            p = os.path.join(d, f"old-{i:03d}.log")
            with open(p, "w", encoding="utf-8") as f:
                f.write("x")
            os.utime(p, (base + i, base + i))  # 错峰 mtime，排序确定性
        new = dump_tool_output(d, "execute", "y")
        assert new is not None
        logs = os.listdir(d)
        assert len(logs) == TOOL_OUTPUT_KEEP  # 保留最近 50 个（按 mtime）
        assert new.name in logs  # 新落盘必在
        assert not os.path.exists(os.path.join(d, "old-000.log"))  # 最旧已删
        assert os.path.exists(os.path.join(d, "old-059.log"))  # 较新保留
    finally:
        c.teardown()


def test_dump_failure_returns_none():
    c = _Case("fail")
    try:
        # 目标路径是已存在文件 → mkdir 抛 OSError 族 → 返回 None 不上抛
        blocker = os.path.join(c.dir, "blocker")
        with open(blocker, "w", encoding="utf-8") as f:
            f.write("x")
        assert dump_tool_output(blocker, "execute", "y") is None
    finally:
        c.teardown()
