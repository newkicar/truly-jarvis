"""#142 GUI「插件」菜单数据层：discovered_plugin_rows 纯函数测试。

Seam: src.plugins.discovered_plugin_rows / PluginMenuRow（三层发现全量列表：
含坏 manifest ⚠ 行、shadow 行、config path 覆盖行；enabled 终态 = config 段
disabled_plugin_names 判定，config > manifest 合并语义）。
纪律：禁用 tmp_path / mkdtemp（WinError 5 中毒史）；复用 test_plugins 的
_Sandbox 三层隔离目录（.scratch/plugins-test-tmp/<uuid12>，用后即清）。
"""
from types import SimpleNamespace

import pytest

from src.plugins import PluginMenuRow, discovered_plugin_rows
from tests.test_plugins import _Sandbox


@pytest.fixture()
def sb():
    box = _Sandbox()
    yield box
    box.cleanup()


def _cfg(sb, plugins=None):
    return SimpleNamespace(project_root=sb.project_root, plugins=plugins or {})


def _rows(sb, plugins=None):
    return discovered_plugin_rows(
        _cfg(sb, plugins),
        user_home=sb.user_home,
        agents_home=sb.shared_home,
    )


class TestRowsEmpty:
    def test_no_plugins_empty_tuple(self, sb):
        assert _rows(sb) == ()

    def test_missing_config_attr_safe(self, sb):
        """config 无 plugins 属性（鸭子类型老 Config）→ 不崩，列表照常。"""
        cfg = SimpleNamespace(project_root=sb.project_root)
        sb.write_manifest("user", "alpha", {"name": "alpha"})
        rows = discovered_plugin_rows(cfg, user_home=sb.user_home, agents_home=sb.shared_home)
        assert [(r.name, r.layer) for r in rows] == [("alpha", "user")]


class TestRowsThreeLayer:
    def test_three_layers_listed_sorted_by_layer_then_name(self, sb):
        sb.write_manifest("shared", "beta", {"name": "beta"})
        sb.write_manifest("shared", "alpha", {"name": "alpha"})
        sb.write_manifest("project", "pplug", {"name": "pplug"})
        sb.write_manifest("user", "uplug", {"name": "uplug"})
        rows = _rows(sb)
        assert [(r.name, r.layer) for r in rows] == [
            ("alpha", "shared"),
            ("beta", "shared"),
            ("pplug", "project"),
            ("uplug", "user"),
        ]

    def test_payload_counts(self, sb):
        pdir = sb.plugin_dir("user", "rich")
        # skills 条目目录不存在会被 _parse_skills_section 剔除 → 建两个真目录
        (pdir / "skills" / "a").mkdir(parents=True)
        (pdir / "skills" / "b").mkdir()
        sb.write_manifest(
            "user",
            "rich",
            {
                "name": "rich",
                "mcps": {"servers": {"s1": {"type": "local"}, "s2": {"type": "remote"}}},
                "agents": {"researcher-x": {"description": "d"}},
                "skills": ["skills/a", "skills/b"],
            },
        )
        rows = _rows(sb)
        assert len(rows) == 1
        r = rows[0]
        assert (r.n_mcp, r.n_agents, r.n_skills) == (2, 1, 2)


class TestRowsEnabledState:
    def test_config_disabled_marks_row_enabled_false(self, sb):
        sb.write_manifest("shared", "alpha", {"name": "alpha"})
        sb.write_manifest("user", "beta", {"name": "beta"})
        rows = _rows(sb, plugins={"alpha": {"enabled": False}})
        by_name = {r.name: r for r in rows}
        assert by_name["alpha"].enabled is False
        assert by_name["beta"].enabled is True

    def test_config_entry_unknown_keys_do_not_break_enabled(self, sb):
        sb.write_manifest("user", "alpha", {"name": "alpha"})
        rows = _rows(sb, plugins={"alpha": {"enabled": True, "custom": "keep-me"}})
        assert rows[0].enabled is True

    def test_explicit_true_is_enabled(self, sb):
        sb.write_manifest("user", "alpha", {"name": "alpha"})
        rows = _rows(sb, plugins={"alpha": {"enabled": True}})
        assert rows[0].enabled is True


class TestRowsBadManifest:
    def test_bad_json_row_failsoft_isolated(self, sb):
        sb.write_manifest("user", "broken", text="{坏 JSON")
        sb.write_manifest("user", "good", {"name": "good"})
        rows = _rows(sb)
        by_name = {r.name: r for r in rows}
        assert by_name["broken"].bad is True
        assert by_name["broken"].enabled is False
        assert (by_name["broken"].n_mcp, by_name["broken"].n_agents, by_name["broken"].n_skills) == (0, 0, 0)
        assert by_name["broken"].warning
        assert "good" in by_name and by_name["good"].bad is False

    def test_missing_manifest_dir_bad_row(self, sb):
        sb.plugin_dir("user", "empty-dir")
        rows = _rows(sb)
        assert len(rows) == 1
        r = rows[0]
        assert (r.name, r.layer, r.bad) == ("empty-dir", "user", True)
        assert r.warning

    def test_invalid_name_bad_row(self, sb):
        sb.write_manifest("shared", "x", {"name": "bad name"})
        rows = _rows(sb)
        assert [r.name for r in rows] == ["x"]
        assert rows[0].bad is True
        assert rows[0].warning


class TestRowsShadowing:
    def test_shadowed_row_marked_and_kept_in_listing(self, sb):
        sb.write_manifest("shared", "same", {"name": "same"})
        sb.write_manifest("user", "same", {"name": "same", "agents": {"a": {"description": "d"}}})
        rows = _rows(sb)
        assert [r.layer for r in rows if r.name == "same"] == ["shared", "user"]
        by_layer = {r.layer: r for r in rows}
        assert by_layer["shared"].shadowed is True
        assert by_layer["shared"].n_agents == 0  # 被 shadow 层无载荷
        assert by_layer["user"].shadowed is False
        assert by_layer["user"].n_agents == 1
        assert by_layer["shared"].warning


class TestRowsConfigLayer:
    def test_config_path_override_row(self, sb):
        ext = sb.base / "ext-plugin"
        (ext / ".jarvis-plugin").mkdir(parents=True)
        (ext / ".jarvis-plugin" / "plugin.json").write_text(
            '{"name": "ext-plug", "mcps": {"servers": {"e1": {"type": "local"}}}}',
            encoding="utf-8",
        )
        rows = _rows(sb, plugins={"ext-plug": {"path": str(ext)}})
        by_name = {r.name: r for r in rows}
        r = by_name["ext-plug"]
        assert r.layer == "config"
        assert r.enabled is True
        assert r.n_mcp == 1

    def test_config_relative_path_resolves_against_project_root(self, sb):
        rel = sb.project_root / "external" / "plug"
        (rel / ".jarvis-plugin").mkdir(parents=True)
        (rel / ".jarvis-plugin" / "plugin.json").write_text('{"name": "rel-plug"}', encoding="utf-8")
        rows = _rows(sb, plugins={"rel-plug": {"path": "external/plug"}})
        assert [(r.name, r.layer) for r in rows] == [("rel-plug", "config")]

    def test_config_disabled_entry_row_listed_disabled(self, sb):
        """disabled 的 config path 条目：manifest 不进合并，但行仍列出（可再启用），enabled=False。"""
        ext = sb.base / "ext2"
        (ext / ".jarvis-plugin").mkdir(parents=True)
        (ext / ".jarvis-plugin" / "plugin.json").write_text(
            '{"name": "ext2", "agents": {"a": {"description": "d"}}}', encoding="utf-8"
        )
        rows = _rows(sb, plugins={"ext2": {"enabled": False, "path": str(ext)}})
        by_name = {r.name: r for r in rows}
        r = by_name["ext2"]
        assert (r.layer, r.enabled, r.bad, r.shadowed) == ("config", False, False, False)
        assert r.n_agents == 1  # manifest 声明的载荷计数照常显示（未参与合并）

    def test_config_disabled_entry_does_not_shadow(self, sb):
        """disabled config 条目不参与 shadow 判定（与运行时 filter_disabled 语义一致）。"""
        sb.write_manifest("user", "same", {"name": "same", "agents": {"a": {"description": "d"}}})
        ext = sb.base / "ext3"
        (ext / ".jarvis-plugin").mkdir(parents=True)
        (ext / ".jarvis-plugin" / "plugin.json").write_text('{"name": "same"}', encoding="utf-8")
        rows = _rows(sb, plugins={"same": {"enabled": False, "path": str(ext)}})
        by_layer = {r.layer: r for r in rows}
        assert by_layer["user"].shadowed is False
        assert by_layer["user"].n_agents == 1

    def test_bad_config_path_entry_no_crash(self, sb):
        rows = _rows(sb, plugins={"ghost": {"path": "does-not-exist"}})
        assert all(r.name != "ghost" for r in rows)


class TestRowDataclass:
    def test_defaults(self):
        row = PluginMenuRow(name="x", layer="user", enabled=True)
        assert row.bad is False
        assert row.shadowed is False
        assert row.warning is None
        assert (row.n_mcp, row.n_agents, row.n_skills) == (0, 0, 0)
