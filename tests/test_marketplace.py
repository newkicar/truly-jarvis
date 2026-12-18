"""#137 marketplace 测试：索引解析 / 网络审批门 / 三源安装（local / url / git）+ 命令层。

Seam: src.marketplace.{load_marketplace_index, resolve_marketplace_entry,
network_install_decision, install_marketplace_entry}（fetcher / git_runner 注入，
纯内存归档，不触网不跑 git）+ src.commands.{plugins_install_report,
plugins_list_report marketplace 段, plugins_command install 分支}。
纪律：禁用 tmp_path/mkdtemp 夹具；自建 .scratch/marketplace-test-tmp/<uuid12>
用后即清（gitignore 覆盖）；JARVIS_HOME/AGENTS_HOME 经 monkeypatch 隔离进沙盒，
不碰真实用户主目录。
"""
from __future__ import annotations

import io
import json
import os
import shutil
import tarfile
import uuid
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from src.commands import plugins_command, plugins_install_report, plugins_list_report
from src.marketplace import (
    MarketplaceEntry,
    install_marketplace_entry,
    load_marketplace_index,
    network_install_decision,
    resolve_marketplace_entry,
)

_SCRATCH_BASE = Path(os.getcwd()) / ".scratch" / "marketplace-test-tmp"


@dataclass(frozen=True)
class _Cfg:
    """最小 duck config：plugins_install_report 经 getattr 读 cfg.permissions（缺省 {} = 默认审批门）。"""

    project_root: Path
    mcps: dict = field(default_factory=dict)
    agents: dict = field(default_factory=dict)
    skills: tuple = ()
    plugins: dict = field(default_factory=dict)
    permissions: dict = field(default_factory=dict)


def _entry(name: str, source: dict) -> MarketplaceEntry:
    return MarketplaceEntry(
        name=name, source_type=source.get("type"), source=source,
        raw={"name": name, "source": source},
    )


def _manifest_bytes(name: str) -> bytes:
    return json.dumps({"name": name}).encode("utf-8")


def _make_targz(top_dir: str = "alpha", manifest: str = "alpha") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for d in (top_dir, f"{top_dir}/.jarvis-plugin"):
            ti = tarfile.TarInfo(name=d)
            ti.type = tarfile.DIRTYPE
            ti.mode = 0o755
            tf.addfile(ti)
        for member, payload in (
            (f"{top_dir}/.jarvis-plugin/plugin.json", _manifest_bytes(manifest)),
            (f"{top_dir}/hello.txt", b"hello"),
        ):
            ti = tarfile.TarInfo(name=member)
            ti.size = len(payload)
            tf.addfile(ti, io.BytesIO(payload))
    return buf.getvalue()


def _make_zip(payloads: dict[str, bytes]) -> bytes:
    # CPython writestr 条目：3.12 external_attr=0、3.14 默认 0o600<<16（仅权限位）——
    # 高 16 位均无 S_IF* 文件类型位 → 验证 _zip_is_reg 的「无类型位按常规文件」分支
    # （若按「高 16 位非 0 即 S_ISREG」启发式，此类 zip 将永远装不了）。
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in payloads.items():
            zf.writestr(name, data)
    return buf.getvalue()


class _Sandbox:
    """自建三层隔离目录（同 test_plugins_command 纪律）。"""

    def __init__(self) -> None:
        self.base = _SCRATCH_BASE / uuid.uuid4().hex[:12]
        os.makedirs(self.base)
        self.shared_home = self.base / "shared_home"
        self.user_home = self.base / "user_home"
        self.project_root = self.base / "project_root"
        os.makedirs(self.shared_home / "plugins")
        os.makedirs(self.user_home / "plugins")
        os.makedirs(self.project_root / ".jarvis" / "plugins")
        self.root = self.project_root.resolve()

    @property
    def plugins_dir(self) -> Path:
        return self.root / ".jarvis" / "plugins"

    @property
    def index_path(self) -> Path:
        return self.plugins_dir / "marketplace.json"

    def write_index(self, plugins: list[dict]) -> None:
        self.index_path.write_text(
            json.dumps({"plugins": plugins}, ensure_ascii=False), encoding="utf-8")

    def write_local_source(self, name: str, manifest_name: str | None = None) -> str:
        d = self.root / "src" / name
        os.makedirs(d / ".jarvis-plugin", exist_ok=True)
        (d / ".jarvis-plugin" / "plugin.json").write_text(
            json.dumps({"name": manifest_name if manifest_name is not None else name}),
            encoding="utf-8")
        (d / "hello.txt").write_text("hi", encoding="utf-8")
        return f"src/{name}"

    def cleanup(self) -> None:
        shutil.rmtree(self.base, ignore_errors=True)


@pytest.fixture()
def sb(monkeypatch: pytest.MonkeyPatch) -> _Sandbox:
    box = _Sandbox()
    monkeypatch.setenv("JARVIS_HOME", str(box.user_home))
    monkeypatch.setenv("AGENTS_HOME", str(box.shared_home))
    yield box
    box.cleanup()


class TestIndex:
    """marketplace.json 解析：缺失是正常态；坏条目 fail-soft 隔离；重名首胜；源字段校验。"""

    def test_missing_index_is_empty_no_warnings(self, sb):
        assert load_marketplace_index(sb.root) == ((), ())

    def test_corrupt_json_warns(self, sb):
        sb.index_path.write_text("{{oops", encoding="utf-8")
        entries, warnings = load_marketplace_index(sb.root)
        assert entries == ()
        assert len(warnings) == 1
        assert "损坏" in warnings[0] and "JSONDecodeError" in warnings[0]

    def test_top_level_must_be_object(self, sb):
        sb.index_path.write_text(json.dumps([1, 2]), encoding="utf-8")
        entries, warnings = load_marketplace_index(sb.root)
        assert entries == ()
        assert "顶层须为对象" in warnings[0]

    def test_plugins_must_be_list(self, sb):
        sb.index_path.write_text(json.dumps({"plugins": "x"}), encoding="utf-8")
        entries, warnings = load_marketplace_index(sb.root)
        assert entries == ()
        assert "plugins 须为列表" in warnings[0]

    def test_three_source_types_load(self, sb):
        sb.write_index([
            {"name": "alpha", "source": {"type": "local", "path": "src/alpha"}},
            {"name": "beta", "source": {"type": "url", "url": "https://ex.com/beta.zip"}},
            {"name": "gamma", "source": {"type": "git", "url": "https://ex.com/g/r.git"}},
        ])
        entries, warnings = load_marketplace_index(sb.root)
        assert [e.name for e in entries] == ["alpha", "beta", "gamma"]
        assert [e.source_type for e in entries] == ["local", "url", "git"]
        assert warnings == ()

    def test_bad_entries_isolated_good_survives(self, sb):
        sb.write_index([
            42,
            {"source": {"type": "local", "path": "src/x"}},
            {"name": "bad name!", "source": {"type": "local", "path": "src/x"}},
            {"name": "nosrc", "source": 5},
            {"name": "ok", "source": {"type": "local", "path": "src/ok"}},
        ])
        entries, warnings = load_marketplace_index(sb.root)
        assert [e.name for e in entries] == ["ok"]
        assert len(warnings) == 4

    def test_duplicate_names_first_wins(self, sb):
        sb.write_index([
            {"name": "dup", "source": {"type": "local", "path": "src/one"}},
            {"name": "dup", "source": {"type": "local", "path": "src/two"}},
        ])
        entries, warnings = load_marketplace_index(sb.root)
        assert len(entries) == 1
        assert entries[0].source["path"] == "src/one"
        assert any("重名" in w for w in warnings)

    def test_url_scheme_must_be_http_or_https(self, sb):
        sb.write_index([{"name": "filey", "source": {"type": "url", "url": "file:///x/a.tar.gz"}}])
        entries, warnings = load_marketplace_index(sb.root)
        assert entries == ()
        assert "仅支持 http/https" in warnings[0]

    def test_url_must_be_archive_suffix(self, sb):
        sb.write_index([{"name": "plain", "source": {"type": "url", "url": "https://ex.com/x.txt"}}])
        entries, warnings = load_marketplace_index(sb.root)
        assert entries == ()
        assert "归档后缀" in warnings[0]

    def test_resolve_hit_and_miss(self):
        entries = (
            _entry("a", {"type": "local", "path": "src/a"}),
            _entry("b", {"type": "local", "path": "src/b"}),
        )
        assert resolve_marketplace_entry(entries, "a").name == "a"
        assert resolve_marketplace_entry(entries, "b").name == "b"
        assert resolve_marketplace_entry(entries, "c") is None


class TestNetworkGate:
    """permissions.marketplace 审批门（纯函数）：不配置即审批；deny 地板；规则集最后匹配胜。"""

    URL = "https://ex.com/beta.tar.gz"

    def test_default_ask_when_no_key_or_bad_shape(self):
        assert network_install_decision({}, self.URL) == "ask"
        assert network_install_decision(None, self.URL) == "ask"

    def test_allow_string_rule(self):
        assert network_install_decision({"marketplace": "allow"}, self.URL) == "allow"

    def test_deny_is_floor(self):
        assert network_install_decision({"marketplace": "deny"}, self.URL) == "deny"

    def test_rule_set_last_match_wins(self):
        perms = {"marketplace": {"*": "ask", "https://ex.com/*": "allow"}}
        assert network_install_decision(perms, "https://ex.com/a.tar.gz") == "allow"
        assert network_install_decision(perms, "https://other.com/a.tar.gz") == "ask"


class TestInstallLocal:
    """local 源：免审批门；copytree + manifest 校验 + 原子落盘。"""

    def test_local_ok(self, sb):
        sb.write_local_source("alpha")
        r = install_marketplace_entry(sb.root, _entry("alpha", {"type": "local", "path": "src/alpha"}))
        assert r.ok and r.reason == "ok"
        assert r.manifest_name == "alpha"
        assert r.manifest_warning == ""
        assert (r.destination / ".jarvis-plugin" / "plugin.json").is_file()
        assert (r.destination / "hello.txt").is_file()

    def test_local_manifest_name_mismatch_warns(self, sb):
        sb.write_local_source("alpha", manifest_name="other")
        r = install_marketplace_entry(sb.root, _entry("alpha", {"type": "local", "path": "src/alpha"}))
        assert r.ok
        assert r.manifest_name == "other"
        assert "不一致" in r.manifest_warning

    def test_local_destination_exists_refused(self, sb):
        sb.write_local_source("alpha")
        os.makedirs(sb.plugins_dir / "alpha")
        r = install_marketplace_entry(sb.root, _entry("alpha", {"type": "local", "path": "src/alpha"}))
        assert not r.ok and r.reason == "destination-exists"
        assert "已存在" in r.message

    def test_local_source_missing(self, sb):
        r = install_marketplace_entry(sb.root, _entry("nope", {"type": "local", "path": "src/nope"}))
        assert not r.ok and r.reason == "source-missing"

    def test_local_self_copy_refused(self, sb):
        r = install_marketplace_entry(sb.root, _entry("alpha", {"type": "local", "path": ".jarvis"}))
        assert not r.ok and r.reason == "self-copy"
        assert not (sb.plugins_dir / "alpha").exists()


class TestInstallUrl:
    """url 源：归档下载 + 安全解压；审批门全路径（ask/deny/allow/--approve）。"""

    def _fetch(self, payload: bytes) -> Callable[[str], bytes]:
        def fetch(url: str) -> bytes:
            return payload
        return fetch

    def test_url_tar_gz_ok_with_allow_rule(self, sb):
        payload = _make_targz(top_dir="beta", manifest="beta")
        r = install_marketplace_entry(
            sb.root, _entry("beta", {"type": "url", "url": "https://ex.com/beta.tar.gz"}),
            permissions={"marketplace": "allow"}, fetcher=self._fetch(payload))
        assert r.ok and r.reason == "ok"
        assert r.manifest_name == "beta"
        assert (r.destination / "hello.txt").is_file()

    def test_url_zip_ok(self, sb):
        payload = _make_zip({
            "gamma/.jarvis-plugin/plugin.json": _manifest_bytes("gamma"),
            "gamma/hello.txt": b"hi",
        })
        r = install_marketplace_entry(
            sb.root, _entry("gamma", {"type": "url", "url": "https://ex.com/gamma.zip"}),
            permissions={"marketplace": "allow"}, fetcher=self._fetch(payload))
        assert r.ok
        assert (r.destination / "hello.txt").is_file()

    def test_url_without_approve_requires_approval(self, sb):
        payload = _make_targz(top_dir="delta", manifest="delta")
        r = install_marketplace_entry(
            sb.root, _entry("delta", {"type": "url", "url": "https://ex.com/delta.tar.gz"}),
            fetcher=self._fetch(payload))
        assert not r.ok and r.reason == "approval-required"
        assert "--approve" in r.message
        assert not (sb.plugins_dir / "delta").exists()

    def test_url_deny_floor_even_with_approve(self, sb):
        payload = _make_targz(top_dir="beta", manifest="beta")
        r = install_marketplace_entry(
            sb.root, _entry("beta", {"type": "url", "url": "https://ex.com/beta.tar.gz"}),
            approve=True, permissions={"marketplace": "deny"}, fetcher=self._fetch(payload))
        assert not r.ok and r.reason == "denied"
        assert not (sb.plugins_dir / "beta").exists()

    def test_url_approve_flag_bypasses_ask(self, sb):
        payload = _make_targz(top_dir="beta", manifest="beta")
        r = install_marketplace_entry(
            sb.root, _entry("beta", {"type": "url", "url": "https://ex.com/beta.tar.gz"}),
            approve=True, fetcher=self._fetch(payload))
        assert r.ok

    def test_url_fetch_failed(self, sb):
        def boom(url: str) -> bytes:
            raise OSError("network down")
        r = install_marketplace_entry(
            sb.root, _entry("beta", {"type": "url", "url": "https://ex.com/beta.tar.gz"}),
            permissions={"marketplace": "allow"}, fetcher=boom)
        assert not r.ok and r.reason == "fetch-failed"
        assert "OSError" in r.message and "network down" in r.message

    def test_url_zip_slip_rejected(self, sb):
        payload = _make_zip({
            "alpha/.jarvis-plugin/plugin.json": _manifest_bytes("alpha"),
            "../evil.txt": b"evil",
        })
        r = install_marketplace_entry(
            sb.root, _entry("alpha", {"type": "url", "url": "https://ex.com/alpha.zip"}),
            permissions={"marketplace": "allow"}, fetcher=self._fetch(payload))
        assert not r.ok and r.reason == "extract-failed"
        assert "不安全路径" in r.message
        assert not (sb.plugins_dir / "alpha").exists()


    def test_unwritable_temp_fails_clean_no_partial_install(self, sb, monkeypatch):
        """SW-L-5（#255）：系统 Temp 不可写（mkdtemp 抛 PermissionError）→
        明确可操作错误，无半安装，异常不外泄。"""
        import tempfile

        def _raise(prefix: str = "", **_kw):
            raise PermissionError(13, "Permission denied", prefix or "<temp>")

        monkeypatch.setattr(tempfile, "mkdtemp", _raise)
        payload = _make_targz(top_dir="epsilon", manifest="epsilon")
        r = install_marketplace_entry(
            sb.root, _entry("epsilon", {"type": "url", "url": "https://ex.com/epsilon.tar.gz"}),
            permissions={"marketplace": "allow"}, fetcher=self._fetch(payload))
        assert not r.ok
        assert r.reason == "staging-unavailable"
        assert "temp" in r.message.lower()
        assert "PermissionError" in r.message
        assert not (sb.plugins_dir / "epsilon").exists()

    def test_url_manifest_missing_aborts(self, sb):
        payload = _make_zip({"alpha/hello.txt": b"hi"})
        r = install_marketplace_entry(
            sb.root, _entry("alpha", {"type": "url", "url": "https://ex.com/alpha.zip"}),
            permissions={"marketplace": "allow"}, fetcher=self._fetch(payload))
        assert not r.ok and r.reason == "manifest-missing"
        assert "安装中止" in r.message
        assert not (sb.plugins_dir / "alpha").exists()


class TestInstallGit:
    """git 源：git_runner 注入（不真跑 git）；subdir/ref 校验先于执行。"""

    def test_git_ok_with_subdir_and_ref(self, sb):
        calls: list[tuple[str, str | None]] = []

        def runner(url: str, dest_dir: Path, ref: str | None) -> None:
            calls.append((url, ref))
            sub = dest_dir / "plugins" / "alpha"
            os.makedirs(sub / ".jarvis-plugin")
            (sub / ".jarvis-plugin" / "plugin.json").write_text(
                json.dumps({"name": "alpha"}), encoding="utf-8")

        entry = _entry("alpha", {"type": "git", "url": "https://example.com/o/r.git",
                                 "subdir": "plugins/alpha", "ref": "v1"})
        r = install_marketplace_entry(
            sb.root, entry, permissions={"marketplace": "allow"}, git_runner=runner)
        assert r.ok and r.reason == "ok"
        assert calls == [("https://example.com/o/r.git", "v1")]
        assert (r.destination / ".jarvis-plugin" / "plugin.json").is_file()

    def test_git_clone_failed(self, sb):
        def runner(url: str, dest_dir: Path, ref: str | None) -> None:
            raise RuntimeError("clone failed")
        entry = _entry("alpha", {"type": "git", "url": "https://example.com/o/r.git"})
        r = install_marketplace_entry(
            sb.root, entry, permissions={"marketplace": "allow"}, git_runner=runner)
        assert not r.ok and r.reason == "git-failed"
        assert "clone failed" in r.message

    def test_git_subdir_traversal_invalid_before_runner(self, sb):
        calls: list[str] = []

        def runner(url: str, dest_dir: Path, ref: str | None) -> None:
            calls.append(url)

        entry = _entry("alpha", {"type": "git", "url": "https://example.com/o/r.git",
                                 "subdir": "../x"})
        r = install_marketplace_entry(
            sb.root, entry, permissions={"marketplace": "allow"}, git_runner=runner)
        assert not r.ok and r.reason == "invalid-source"
        assert "不安全路径分量" in r.message
        assert calls == []


class TestCommandLayer:
    """/plugins install 命令层：未找到列可用、成功文案、无索引、用法行。"""

    def test_install_not_found_lists_available(self, sb):
        sb.write_local_source("a")
        sb.write_local_source("b")
        sb.write_index([
            {"name": "a", "source": {"type": "local", "path": "src/a"}},
            {"name": "b", "source": {"type": "local", "path": "src/b"}},
        ])
        cfg = _Cfg(sb.root)
        out = plugins_install_report(cfg, "zzz", False)
        assert "未找到插件 zzz" in out
        assert "a" in out and "b" in out
        assert plugins_command(cfg, ["/plugins", "install", "zzz"]) == out

    def test_install_local_success_via_command(self, sb):
        sb.write_local_source("alpha")
        sb.write_index([{"name": "alpha", "source": {"type": "local", "path": "src/alpha"}}])
        cfg = _Cfg(sb.root)
        out = plugins_command(cfg, ["/plugins", "install", "alpha"])
        assert "已安装 alpha" in out
        assert "插件已安装，重启生效" in out
        assert (sb.plugins_dir / "alpha" / ".jarvis-plugin" / "plugin.json").is_file()

    def test_install_without_index(self, sb):
        cfg = _Cfg(sb.root)
        out = plugins_install_report(cfg, "a", False)
        assert "无 marketplace 索引" in out

    def test_install_usage_lines(self, sb):
        cfg = _Cfg(sb.root)
        out1 = plugins_command(cfg, ["/plugins", "install"])
        out2 = plugins_command(cfg, ["/plugins", "install", "a", "x"])
        assert out1 == "用法: /plugins install <name> [--approve]"
        assert out2 == out1


class TestListMarketplaceSection:
    """/plugins list 尾部 marketplace 索引段（已安装/未安装状态）。"""

    def test_list_report_marketplace_section(self, sb):
        sb.write_index([
            {"name": "alpha", "source": {"type": "local", "path": "src/alpha"}},
            {"name": "beta", "source": {"type": "url", "url": "https://ex.com/beta.zip"}},
        ])
        os.makedirs(sb.plugins_dir / "alpha")
        out = plugins_list_report(_Cfg(sb.root))
        assert "marketplace 索引（2 条）:" in out
        assert "  - alpha [local] 已安装" in out
        assert "  - beta [url] 未安装" in out

    def test_list_report_no_index_no_section(self, sb):
        out = plugins_list_report(_Cfg(sb.root))
        assert "marketplace" not in out
