"""#216: 项目初始化 .gitignore 运行时排除规则（#216 主交付①·init 入口）.

Seams:
- project_init.init_project：新建项目即带幂等 .gitignore（绝不覆盖用户规则）；
- project_init.auto_init_project：仅 jarvis.json 缺失分支补 ensure_gitignore（首建项目自动带规则）.

目录纪律（本机禁用 pytest tmp_path）：%TEMP% 自建目录 + uuid + finally rmtree.
"""
import json
import os
import shutil
import uuid
from pathlib import Path

from src import project_init, project_paths


def _dir(tag: str) -> Path:
    base = Path(os.environ.get("TEMP") or os.environ.get("TMP") or r"C:\Windows\TEMP")
    root = base / f"jarvis-t216-init-{tag}-{uuid.uuid4().hex[:8]}"
    root.mkdir(parents=True)
    return root


def _clean(root: Path) -> None:
    shutil.rmtree(root, ignore_errors=True)


def test_init_creates_gitignore_with_marker() -> None:
    root = _dir("init")
    try:
        created, skipped, messages, errors = project_init.init_project(root, engine_root=root)
        assert errors == []
        assert str(root / ".gitignore") in [str(p) for p in created]
        text = (root / ".gitignore").read_text(encoding="utf-8")
        assert project_paths.JARVIS_GITIGNORE_MARKER in text
        assert ".jarvis/checkpoints" in text
        assert ".env" in text
        assert any("已补充 JARVIS 运行时排除规则" in m for m in messages)
    finally:
        _clean(root)


def test_init_idempotent_second_run() -> None:
    root = _dir("init2")
    try:
        project_init.init_project(root, engine_root=root)
        first = (root / ".gitignore").read_text(encoding="utf-8")
        created2, skipped2, messages2, errors2 = project_init.init_project(root, engine_root=root)
        assert errors2 == []
        assert str(root / ".gitignore") not in [str(p) for p in created2]
        second = (root / ".gitignore").read_text(encoding="utf-8")
        assert second == first
        assert second.count(project_paths.JARVIS_GITIGNORE_MARKER) == 1
    finally:
        _clean(root)


def test_init_preserves_user_gitignore() -> None:
    root = _dir("initsave")
    try:
        (root / ".gitignore").write_text("# 用户手工维护\n*.log\n", encoding="utf-8")
        created, skipped, messages, errors = project_init.init_project(root, engine_root=root)
        assert errors == []
        text = (root / ".gitignore").read_text(encoding="utf-8")
        assert text.startswith("# 用户手工维护\n*.log\n")
        assert ".jarvis/checkpoints/" in text
        assert str(root / ".gitignore") not in [str(p) for p in created]
    finally:
        _clean(root)


def test_auto_init_missing_jarvis_json_creates_gitignore(monkeypatch) -> None:
    root = _dir("auto")
    try:
        monkeypatch.setattr("src.project_paths.ensure_user_home", lambda: None)
        assert not (root / "jarvis.json").exists()
        project_init.auto_init_project(root)
        assert (root / "jarvis.json").is_file()
        text = (root / ".gitignore").read_text(encoding="utf-8")
        assert project_paths.JARVIS_GITIGNORE_MARKER in text
        assert ".jarvis/checkpoints/" in text
        # 二跑幂等：marker 仍只出现一次
        project_init.auto_init_project(root)
        assert (root / ".gitignore").read_text(encoding="utf-8").count(project_paths.JARVIS_GITIGNORE_MARKER) == 1
    finally:
        _clean(root)


def test_auto_init_existing_jarvis_json_skips(monkeypatch) -> None:
    root = _dir("autoskip")
    try:
        monkeypatch.setattr("src.project_paths.ensure_user_home", lambda: None)
        (root / "jarvis.json").write_text(json.dumps({"name": "x"}), encoding="utf-8")
        before = (root / "jarvis.json").read_text(encoding="utf-8")
        project_init.auto_init_project(root)
        assert not (root / ".gitignore").exists()
        assert (root / "jarvis.json").read_text(encoding="utf-8") == before
    finally:
        _clean(root)

