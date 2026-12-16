"""#198 P0: --force 覆盖活配置（jarvis.json / .env.example）前须时间戳备份，备份失败不覆盖。

自建目录纪律（本机 tmp 中毒）：base 目录用 os.makedirs 自建于系统 tempdir，禁用 tmp_path / tempfile.mkdtemp。
"""
import json
import os
import shutil
import tempfile
import uuid
from pathlib import Path

from src.project_init import init_project, run_init_cli


def _new_dir(prefix: str) -> str:
    """系统 tempdir 下自建一个唯一 base 目录（调用方负责 rmtree）。"""
    base = os.path.join(tempfile.gettempdir(), prefix + "_" + uuid.uuid4().hex[:8])
    os.makedirs(base)
    return base


def test_force_backs_up_live_config_and_reports():
    """force=True 时 jarvis.json/.env.example 先备份再覆盖；.env 永不覆盖；备份保留活配置内容。"""
    base = _new_dir("jarvis_force_bak")
    try:
        root = Path(base)
        (root / "jarvis.json").write_text(
            json.dumps({"knowledge_base": "C:/my-vault", "permissions": {"execute": "allow"}}),
            encoding="utf-8",
        )
        (root / ".env.example").write_text("API_KEY=old-secret\n", encoding="utf-8")
        (root / ".env").write_text("API_KEY=user-key\n", encoding="utf-8")

        created, _skipped, messages, errors = init_project(root, force=True, engine_root=root)

        assert errors == []
        bak_cfg = [p for p in root.iterdir() if p.name.startswith("jarvis.json.bak-")]
        bak_envex = [p for p in root.iterdir() if p.name.startswith(".env.example.bak-")]
        assert len(bak_cfg) == 1, f"bak_cfg={[p.name for p in root.iterdir()]}"
        assert len(bak_envex) == 1, f"bak_envex={[p.name for p in root.iterdir()]}"
        # 备份保留活配置原文
        assert "C:/my-vault" in bak_cfg[0].read_text(encoding="utf-8")
        assert bak_envex[0].read_text(encoding="utf-8") == "API_KEY=old-secret\n"
        # 活文件已被模板覆盖
        new_cfg = (root / "jarvis.json").read_text(encoding="utf-8")
        assert "\"knowledge_base\"" in new_cfg and "C:/my-vault" not in new_cfg
        # .env 永不覆盖
        assert (root / ".env").read_text(encoding="utf-8") == "API_KEY=user-key\n"
        # 备份文件不记入 created；有备份说明
        assert not any(".bak-" in c for c in created)
        assert any("备份" in m for m in messages)
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_force_backup_failure_keeps_live_config_and_exits_1(monkeypatch):
    """备份失败（OSError）时不覆盖活配置；init_project 返回非空 errors；run_init_cli 退出码 1。"""
    def _raise(*_a, **_k):
        raise OSError("disk full (simulated)")

    monkeypatch.setattr("shutil.copy2", _raise)

    base = _new_dir("jarvis_force_bakfail")
    try:
        root = Path(base)
        original_cfg = json.dumps({"knowledge_base": "C:/my-vault", "permissions": {"execute": "allow"}})
        (root / "jarvis.json").write_text(original_cfg, encoding="utf-8")
        (root / ".env.example").write_text("API_KEY=old\n", encoding="utf-8")

        _created, _skipped, _messages, errors = init_project(root, force=True, engine_root=root)
        assert errors, "备份失败时 errors 必须非空"
        assert any("备份失败" in e for e in errors), f"errors={errors}"
        # 活配置未被覆盖
        assert (root / "jarvis.json").read_text(encoding="utf-8") == original_cfg
        assert (root / ".env.example").read_text(encoding="utf-8") == "API_KEY=old\n"
        # 未产生备份文件
        assert not any(".bak-" in p.name for p in root.iterdir())

        rc = run_init_cli([base, "--force"])
        assert rc == 1
    finally:
        shutil.rmtree(base, ignore_errors=True)
