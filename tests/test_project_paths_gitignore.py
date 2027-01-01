"""#216: JARVIS 运行时产物 .gitignore 排除规则（#216 主交付①）.

Seams:
- project_paths.runtime_ignore_rules：基础规则 + jarvis.json memory_dir 自定义（只追加落在项目根内的目录）；
- project_paths.ensure_gitignore：幂等追加、绝不覆盖用户规则、marker 单次、归一化去重。

目录纪律（本机禁用 pytest tmp_path）：系统 tempdir（tempfile.gettempdir()）下自建目录 + uuid，finally shutil.rmtree 清理.

#398 增补：覆盖判定识别更宽规则包含——
- git 实证路径（_git_dir：tempdir 自建 + git init，check-ignore --no-index 读工作树 .gitignore，无需提交）；
- 兜底路径（非 git 目录：精确匹配 + 目录前缀包含 + negation shadow 防护）.
"""
import json
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

from src import project_paths


def _dir(tag: str) -> Path:
    """系统 tempdir 自建目录（不用 pytest tmp_path；跨平台真实绝对路径）."""
    base = Path(tempfile.gettempdir())
    root = base / f"jarvis-t216-gi-{tag}-{uuid.uuid4().hex[:8]}"
    root.mkdir(parents=True)
    return root


def _git_dir(tag: str) -> Path:
    """系统 tempdir 自建目录 + git init（#398：check-ignore 实证路径；目录纪律同 _dir）."""
    root = _dir(tag)
    subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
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


# --- #398: 覆盖判定识别包含（更宽规则 containment + negation shadow 防护） ---

# 仿本仓库已提交 .gitignore 的关键行：.jarvis/ 语义覆盖 .jarvis/checkpoints/ 与
# .jarvis/memory/；memory/*.md + 反选不得被追加块末尾的裸 memory/ shadow（AC2）.
REPO_LIKE = ".env\n.jarvis/\nmemory/*.md\n!memory/README.md\n!memory/*.example.md\n"


def test_ensure_wider_rule_git_repo_no_append() -> None:
    """#398 AC1 错误示例（git 实证路径）：已含 .jarvis/ → 零追加、文件字节不动."""
    root = _git_dir("wider-git")
    try:
        (root / ".gitignore").write_text(REPO_LIKE, encoding="utf-8")
        before = (root / ".gitignore").read_text(encoding="utf-8")
        added = project_paths.ensure_gitignore(root)
        assert added == []
        assert (root / ".gitignore").read_text(encoding="utf-8") == before
    finally:
        _clean(root)


def test_ensure_wider_rule_fallback_no_append() -> None:
    """#398 AC1 错误示例（兜底路径）：非 git 目录，前缀包含 + negation 防护 → 零追加."""
    root = _dir("wider-fallback")
    try:
        (root / ".gitignore").write_text(REPO_LIKE, encoding="utf-8")
        before = (root / ".gitignore").read_text(encoding="utf-8")
        added = project_paths.ensure_gitignore(root)
        assert added == []
        assert (root / ".gitignore").read_text(encoding="utf-8") == before
    finally:
        _clean(root)


def test_ensure_bare_memory_not_appended_over_negations() -> None:
    """#398 AC2：有 !memory/README.md 反选 → 不追加裸 memory/（追加即令反选失效）.

    真正缺的规则（.env、.jarvis/* 两条）仍正常补齐，用户规则一字不动.
    """
    root = _git_dir("shadow")
    try:
        (root / ".gitignore").write_text(
            "memory/*.md\n!memory/README.md\n", encoding="utf-8"
        )
        added = project_paths.ensure_gitignore(root)
        assert "memory/" not in added
        assert ".env" in added
        assert ".jarvis/checkpoints/" in added
        assert ".jarvis/memory/" in added
        text = (root / ".gitignore").read_text(encoding="utf-8")
        assert text.startswith("memory/*.md\n!memory/README.md\n")
    finally:
        _clean(root)


def test_ensure_missing_rules_still_appended_user_rules_untouched() -> None:
    """#398 AC3 正确示例：缺 .jarvis/ 的 .gitignore 仍正常补齐、用户规则一字不动、不误伤."""
    root = _git_dir("missing")
    try:
        (root / ".gitignore").write_text("*.log\nbuild/\n", encoding="utf-8")
        added = project_paths.ensure_gitignore(root)
        assert set(added) == set(BASE)
        text = (root / ".gitignore").read_text(encoding="utf-8")
        assert text.startswith("*.log\nbuild/\n")
        assert project_paths.JARVIS_GITIGNORE_MARKER in text
    finally:
        _clean(root)


def test_ensure_wildcard_covered_git_repo_no_append() -> None:
    """#398：`*` 全忽略 → 零追加；通配只有 git 实证能判覆盖（前缀包含会漏判冗余追加）."""
    root = _git_dir("wildcard")
    try:
        (root / ".gitignore").write_text("*\n", encoding="utf-8")
        added = project_paths.ensure_gitignore(root)
        assert added == []
    finally:
        _clean(root)


def test_ensure_doublestar_partial_cover_git_repo() -> None:
    """#398：.jarvis/** 只覆盖两条 .jarvis 子规则；.env 与 memory/ 真缺仍追加."""
    root = _git_dir("doublestar")
    try:
        (root / ".gitignore").write_text(".jarvis/**\n", encoding="utf-8")
        added = project_paths.ensure_gitignore(root)
        assert added == [".env", "memory/"]
    finally:
        _clean(root)


def test_ensure_custom_memory_dir_still_appended_when_jarvis_covered() -> None:
    """#398：.jarvis/ 覆盖基础子规则，但自定义 memory_dir（data/mem/）真缺仍追加."""
    root = _git_dir("customdir")
    try:
        (root / ".gitignore").write_text(".jarvis/\n", encoding="utf-8")
        (root / "jarvis.json").write_text(
            json.dumps({"memory_dir": "data/mem"}), encoding="utf-8"
        )
        added = project_paths.ensure_gitignore(root)
        assert added == [".env", "memory/", "data/mem/"]
    finally:
        _clean(root)


def test_ensure_git_repo_no_gitignore_creates_file() -> None:
    """#398：git 仓库无 .gitignore → 全量追加并建文件（check-ignore 路径不破坏创建语义）."""
    root = _git_dir("create-git")
    try:
        added = project_paths.ensure_gitignore(root)
        assert set(added) == set(BASE)
        text = (root / ".gitignore").read_text(encoding="utf-8")
        assert project_paths.JARVIS_GITIGNORE_MARKER in text
    finally:
        _clean(root)


def test_ensure_git_repo_idempotent_zero_write() -> None:
    """#216 幂等契约 × #398：含 .jarvis/ 的 .gitignore 连跑两次 → 均零追加、字节不动."""
    root = _git_dir("idem-git")
    try:
        (root / ".gitignore").write_text(REPO_LIKE, encoding="utf-8")
        before = (root / ".gitignore").read_bytes()
        assert project_paths.ensure_gitignore(root) == []
        assert project_paths.ensure_gitignore(root) == []
        assert (root / ".gitignore").read_bytes() == before
    finally:
        _clean(root)

