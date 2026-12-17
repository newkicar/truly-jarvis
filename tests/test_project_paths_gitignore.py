"""#216: JARVIS 运行时产物 .gitignore 排除规则（#216 主交付①）.

Seams:
- project_paths.runtime_ignore_rules：基础规则 + jarvis.json memory_dir 自定义（只追加落在项目根内的目录）；
- project_paths.ensure_gitignore：幂等追加、绝不覆盖用户规则、marker 单次、归一化去重。

目录纪律（本机禁用 pytest tmp_path）：%TEMP% 下自建目录 + uuid，finally shutil.rmtree 清理.
"""
import json
import os
import shutil
import uuid
from pathlib import Path

from src import project_paths


def _dir(tag: str) -> Path:
    """%TEMP% 自建目录（不用 pytest tmp_path）."""
    base = Path(os.environ.get("TEMP") or os.environ.get("TMP") or r"C:\Windows\TEMP")
    root = base / f"jarvis-t216-gi-{tag}-{uuid.uuid4().hex[:8]}"
    root.mkdir(parents=True)
    return root


def _clean(root: Path) -> None:
    shutil.rmtree(root, ignore_errors=True)


BASE = (".env", ".jarvis/checkpoints/", ".jarvis/memory/", "memory/")


# --- runtime_ignore_rules ---


def test_rules_no_config_returns_base() -> None:
    root = _dir("noconf")
    try:
        assert project_paths.runtime_ignore_rules(root) == tuple(BASE)
    finally:
        _clean(root)


def test_rules_sentinel_values_keep_base() -> None:
    root = _dir("sentinel")
    try:
        for raw in ("memory", "", None):
            data = {} if raw is None else {"memory_dir": raw}
            (root / "jarvis.json").write_text(json.dumps(data), encoding="utf-8")
            assert project_paths.runtime_ignore_rules(root) == tuple(BASE), raw
    finally:
        _clean(root)


def test_rules_relative_memory_dir_appended() -> None:
    root = _dir("relmem")
    try:
        (root / "jarvis.json").write_text(json.dumps({"memory_dir": "data/mem"}), encoding="utf-8")
        assert project_paths.runtime_ignore_rules(root) == tuple(BASE + ("data/mem/",))
    finally:
        _clean(root)


def test_rules_absolute_in_root_appended() -> None:
    root = _dir("absin")
    try:
        mem = root / "memx"
        mem.mkdir()
        (root / "jarvis.json").write_text(json.dumps({"memory_dir": str(mem)}), encoding="utf-8")
        assert project_paths.runtime_ignore_rules(root) == tuple(BASE + ("memx/",))
    finally:
        _clean(root)


def test_rules_absolute_out_of_root_not_appended() -> None:
    root = _dir("absout")
    other = _dir("absout-other")
    try:
        (root / "jarvis.json").write_text(json.dumps({"memory_dir": str(other)}), encoding="utf-8")
        assert project_paths.runtime_ignore_rules(root) == tuple(BASE)
    finally:
        _clean(root)
        _clean(other)


def test_rules_bad_json_falls_back_to_base() -> None:
    root = _dir("badjson")
    try:
        (root / "jarvis.json").write_text("{not json", encoding="utf-8")
        assert project_paths.runtime_ignore_rules(root) == tuple(BASE)
    finally:
        _clean(root)


def test_rules_non_dict_json_falls_back_to_base() -> None:
    root = _dir("nondict")
    try:
        (root / "jarvis.json").write_text(json.dumps([1, 2]), encoding="utf-8")
        assert project_paths.runtime_ignore_rules(root) == tuple(BASE)
    finally:
        _clean(root)


def test_rules_custom_matching_base_not_duplicated() -> None:
    root = _dir("dupmem")
    try:
        (root / "jarvis.json").write_text(json.dumps({"memory_dir": "memory"}), encoding="utf-8")
        assert project_paths.runtime_ignore_rules(root) == tuple(BASE)
    finally:
        _clean(root)


# --- ensure_gitignore ---


def test_ensure_creates_file_with_marker() -> None:
    root = _dir("create")
    try:
        added = project_paths.ensure_gitignore(root)
        text = (root / ".gitignore").read_text(encoding="utf-8")
        assert set(added) == set(BASE)
        assert project_paths.JARVIS_GITIGNORE_MARKER in text
        assert text.endswith("\n")
    finally:
        _clean(root)


def test_ensure_idempotent_no_rewrite() -> None:
    root = _dir("idem")
    try:
        project_paths.ensure_gitignore(root)
        first = (root / ".gitignore").read_text(encoding="utf-8")
        added = project_paths.ensure_gitignore(root)
        assert added == []
        second = (root / ".gitignore").read_text(encoding="utf-8")
        assert second == first
        assert second.count(project_paths.JARVIS_GITIGNORE_MARKER) == 1
    finally:
        _clean(root)


def test_ensure_preserves_user_rules() -> None:
    root = _dir("user")
    try:
        (root / ".gitignore").write_text("*.log\nbuild/\n.env\n", encoding="utf-8")
        added = project_paths.ensure_gitignore(root)
        text = (root / ".gitignore").read_text(encoding="utf-8")
        assert text.startswith("*.log\nbuild/\n.env\n")
        # .env 已在用户规则里 → 不重复追加
        assert ".env" not in [r.rstrip("/") for r in added]
        assert ".jarvis/checkpoints/" in added
    finally:
        _clean(root)


def test_ensure_normalizes_trailing_slash_and_spaces() -> None:
    root = _dir("norm")
    try:
        # 用户已写 ".env "（尾空格）与 ".jarvis/checkpoints"（无尾斜杠）→ 均视同基础规则已就位
        (root / ".gitignore").write_text(".env \n.jarvis/checkpoints\nmemory\n.jarvis/memory\n", encoding="utf-8")
        assert project_paths.ensure_gitignore(root) == []
    finally:
        _clean(root)


def test_ensure_explicit_rules_argument() -> None:
    root = _dir("explicit")
    try:
        added = project_paths.ensure_gitignore(root, rules=("only/",))
        text = (root / ".gitignore").read_text(encoding="utf-8")
        assert added == ["only/"]
        assert "only" in text
        assert ".env" not in text
    finally:
        _clean(root)


def test_ensure_marker_added_once_across_calls() -> None:
    root = _dir("marker")
    try:
        project_paths.ensure_gitignore(root)
        project_paths.ensure_gitignore(root, rules=("extra/",))
        text = (root / ".gitignore").read_text(encoding="utf-8")
        assert text.count(project_paths.JARVIS_GITIGNORE_MARKER) == 1
        assert "extra" in text
    finally:
        _clean(root)


def test_ensure_appends_without_trailing_newline() -> None:
    root = _dir("newline")
    try:
        (root / ".gitignore").write_text("keep", encoding="utf-8")
        project_paths.ensure_gitignore(root)
        lines = (root / ".gitignore").read_text(encoding="utf-8").splitlines()
        assert lines[0] == "keep"
        assert lines[1] == project_paths.JARVIS_GITIGNORE_MARKER
    finally:
        _clean(root)


def test_ensure_ignores_comments_and_blank_lines() -> None:
    root = _dir("comment")
    try:
        (root / ".gitignore").write_text("# comment\n\n# .env\n  \n", encoding="utf-8")
        added = project_paths.ensure_gitignore(root)
        assert ".env" in [r.rstrip("/") for r in added]
    finally:
        _clean(root)

