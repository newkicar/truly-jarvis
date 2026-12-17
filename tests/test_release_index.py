"""release 索引纯函数（src/release_index.py）单测（工单 #210）。

覆盖：语义化版本降序（双位数 0.1.10 vs 0.1.9、v 前缀）、非 .md 忽略、
H1/首非空行 summary 规则、空目录/目录不存在等边界。

纪律（AGENTS.md）：禁用 tmp_path / tempfile.mkdtemp（本机 WinError 5
中毒）；夹具 = tempfile.gettempdir() + uuid 后缀自建目录
（os.makedirs 语义：Path.mkdir）+ shutil.rmtree 清理。
"""

import shutil
import tempfile
import uuid
from pathlib import Path

import pytest

from src.release_index import _parse_version_key, build_release_index


@pytest.fixture()
def releases_dir() -> Path:
    d = Path(tempfile.gettempdir()) / ("ri-test-" + uuid.uuid4().hex[:8])
    d.mkdir(parents=True)
    yield d
    shutil.rmtree(d, ignore_errors=True)


def _write(d: Path, name: str, content: str | bytes) -> None:
    p = d / name
    if isinstance(content, str):
        p.write_text(content, encoding="utf-8")
    else:
        p.write_bytes(content)


def test_multi_version_descending_order(releases_dir: Path) -> None:
    """双位数版本数值序：0.1.10 > 0.1.9 > 0.1.2 > 0.1.1（非字符串序）。"""
    for v in ("0.1.1", "0.1.2", "0.1.9", "0.1.10", "0.2.0"):
        _write(releases_dir, f"{v}.md", f"# {v}\nbody {v}\n")
    entries = build_release_index(str(releases_dir))
    assert [e["version"] for e in entries] == ["0.2.0", "0.1.10", "0.1.9", "0.1.2", "0.1.1"]


def test_v_prefix_descending_order(releases_dir: Path) -> None:
    """v 前缀容忍 + 降序：v0.1.10 > v0.1.9 > v0.1.2。"""
    for v in ("v0.1.2", "v0.1.9", "v0.1.10"):
        _write(releases_dir, f"{v}.md", f"# {v}\n")
    entries = build_release_index(releases_dir)
    assert [e["version"] for e in entries] == ["v0.1.10", "v0.1.9", "v0.1.2"]


def test_same_version_key_tiebreak_string_ascending(releases_dir: Path) -> None:
    """同键（1.2 vs v1.2 版本键同为 (1,2)）→ 版本字符串码点升序兜底。"""
    _write(releases_dir, "1.2.md", "# 1.2\n")
    _write(releases_dir, "v1.2.md", "# v1.2\n")
    entries = build_release_index(releases_dir)
    assert [e["version"] for e in entries] == ["1.2", "v1.2"]


def test_non_md_files_ignored(releases_dir: Path) -> None:
    """非 .md 文件忽略；同名目录（非常规文件）忽略。"""
    _write(releases_dir, "v0.1.0.md", "# v0.1.0\n")
    _write(releases_dir, "notes.txt", "readme\n")
    _write(releases_dir, "v0.5.0.log", "# v0.5.0\n")
    (releases_dir / "v0.9.9.md").mkdir()
    entries = build_release_index(releases_dir)
    assert [e["version"] for e in entries] == ["v0.1.0"]


def test_h1_text_exact_extraction(releases_dir: Path) -> None:
    """H1 文本精确提取（含中文括号、日期段）。"""
    _write(releases_dir, "v0.1.10.md", "# v0.1.10（2026-11-26）新特性与修复\n正文段落\n")
    entries = build_release_index(releases_dir)
    assert entries == [{"version": "v0.1.10", "summary": "v0.1.10（2026-11-26）新特性与修复"}]


def test_h1_indented_and_hash_in_text(releases_dir: Path) -> None:
    """H1 前导空白容忍；# 后文本保留（首个 H1 定值，不取后续行）。"""
    _write(releases_dir, "v0.1.0.md", "  # indented heading\n# a # b\n")
    assert build_release_index(releases_dir)[0]["summary"] == "indented heading"
    _write(releases_dir, "v0.1.0.md", "# a # b\n")
    assert build_release_index(releases_dir)[0]["summary"] == "a # b"


def test_h1_empty_text_no_fallback(releases_dir: Path) -> None:
    """空文本 H1（裸 #）→ ""，不回退到后续非空行。"""
    _write(releases_dir, "v0.1.0.md", "#\n正文行\n")
    assert build_release_index(releases_dir)[0]["summary"] == ""


def test_no_h1_falls_back_to_first_nonempty_line(releases_dir: Path) -> None:
    """无 H1（含文件开头空行）→ 首个非空行。"""
    _write(releases_dir, "v0.1.0.md", "\n\n第一段\n第二段\n")
    assert build_release_index(releases_dir)[0]["summary"] == "第一段"


def test_no_h1_deep_heading_line_is_fallback(releases_dir: Path) -> None:
    """## 及更深不是 H1 → 兜底取首非空行（即该 ## 行原文）。"""
    _write(releases_dir, "v0.1.0.md", "## 小节\n正文\n")
    assert build_release_index(releases_dir)[0]["summary"] == "## 小节"


def test_empty_and_blank_files_summary_empty(releases_dir: Path) -> None:
    """空文件 / 全空白文件 → summary ""。"""
    _write(releases_dir, "v0.1.0.md", "")
    _write(releases_dir, "v0.1.1.md", "   \n\t\n\n")
    entries = build_release_index(releases_dir)
    assert {e["version"]: e["summary"] for e in entries} == {"v0.1.0": "", "v0.1.1": ""}


def test_bad_bytes_do_not_crash(releases_dir: Path) -> None:
    """坏字节按 UTF-8 + errors=replace 读取，不得崩溃。"""
    (releases_dir / "bad.md").write_bytes(b"# ok-title\n\xff\xfe body\n")
    entries = build_release_index(releases_dir)
    assert entries[0]["version"] == "bad"
    assert entries[0]["summary"] == "ok-title"


def test_unparseable_files_sink_to_bottom(releases_dir: Path) -> None:
    """不可解析（去前缀后无版本段）沉底；非数字段记 0 的可解析键最低位。"""
    _write(releases_dir, "v0.1.0.md", "# v0.1.0\n")
    _write(releases_dir, "notes.md", "notes\n")
    _write(releases_dir, "v.md", "v only\n")
    entries = build_release_index(releases_dir)
    assert [e["version"] for e in entries] == ["v0.1.0", "notes", "v"]


def test_empty_dir_returns_empty(releases_dir: Path) -> None:
    assert build_release_index(releases_dir) == []


def test_missing_dir_returns_empty(releases_dir: Path) -> None:
    """目录不存在 → []；路径是文件（非目录）→ []。"""
    assert build_release_index(releases_dir / "no-such-subdir") == []
    f = releases_dir / "a.md"
    f.write_text("# x\n", encoding="utf-8")
    assert build_release_index(f) == []


def test_parse_version_key_units() -> None:
    assert _parse_version_key("v0.1.10") == (0, 1, 10)
    assert _parse_version_key("V0.1.9") == (0, 1, 9)
    assert _parse_version_key("0.2.0") == (0, 2, 0)
    assert _parse_version_key("abc") == (0,)
    assert _parse_version_key("v") is None
    assert _parse_version_key("") is None
