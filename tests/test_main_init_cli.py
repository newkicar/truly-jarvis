"""#201: 裸 --init（无目标目录）argparse 入口回归测试。

根因（main.py L314）：`init_args or None` 把空列表变 None → run_init_cli(None)
→ argparse parse_args(None) 重读 sys.argv（pytest 下即 pytest 参数）→ 未知参数
SystemExit(2)。修复：显式传空列表，directory 回落默认 "."。
自建目录纪律（本机 tmp 中毒）：base 目录用 os.makedirs 自建，禁用 tmp_path / tempfile.mkdtemp。
"""
import os
import shutil
import tempfile
import uuid
from pathlib import Path

from src.main import main


def _new_dir(prefix: str) -> str:
    base = os.path.join(tempfile.gettempdir(), prefix + "_" + uuid.uuid4().hex[:8])
    os.makedirs(base)
    return base


def test_main_bare_init_inits_cwd_and_returns_0(monkeypatch):
    """#201 RED：裸 --init 应初始化 cwd；修复前 SystemExit(2) 而非 0。"""
    base = _new_dir("jarvis_bareinit")
    try:
        monkeypatch.chdir(base)
        assert main(["jarvis", "--init"]) == 0
        assert (Path(base) / "jarvis.json").is_file()
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_main_init_dot_and_explicit_dir(monkeypatch):
    base = _new_dir("jarvis_init_dir")
    try:
        monkeypatch.chdir(base)
        assert main(["jarvis", "--init", "."]) == 0
        assert (Path(base) / "jarvis.json").is_file()
        assert main(["jarvis", "--init", "subdir"]) == 0
        assert (Path(base) / "subdir" / "jarvis.json").is_file()
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_main_init_idempotent(monkeypatch):
    base = _new_dir("jarvis_init_idem")
    try:
        monkeypatch.chdir(base)
        assert main(["jarvis", "--init"]) == 0
        assert main(["jarvis", "--init"]) == 0
        cfg = (Path(base) / "jarvis.json").read_text(encoding="utf-8")
        assert "\"knowledge_base\"" in cfg
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_main_init_force_passthrough(monkeypatch):
    """#201+#198：--force 透传到 init；活配置先备份（#198 修复后）再覆盖。"""
    base = _new_dir("jarvis_init_force")
    try:
        monkeypatch.chdir(base)
        (Path(base) / "jarvis.json").write_text("{}", encoding="utf-8")
        assert main(["jarvis", "--init", "--force"]) == 0
        cfg = (Path(base) / "jarvis.json").read_text(encoding="utf-8")
        assert "\"knowledge_base\"" in cfg
        assert any(p.name.startswith("jarvis.json.bak-") for p in Path(base).iterdir())
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_run_init_cli_help_exit_zero():
    import pytest

    from src.project_init import run_init_cli

    with pytest.raises(SystemExit) as exc:
        run_init_cli(["--help"])
    assert exc.value.code == 0


def test_run_init_cli_invalid_arg_exit_2():
    import pytest

    from src.project_init import run_init_cli

    with pytest.raises(SystemExit) as exc:
        run_init_cli(["--bogus"])
    assert exc.value.code == 2
