"""工单 05 — 会话注册表 + AI 命名（纯逻辑 + offscreen 后台命名）。"""
import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from src.gui.session_registry import (
    SessionRegistry,
    clean_name_reply,
    generate_session_name,
    registry_path,
    session_naming_prompt,
)


def _tmp_dir():
    import uuid

    from tests.gui_fakes import TEST_ROOT

    d = TEST_ROOT / f"reg-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True)
    return str(d)


def test_registry_path():
    from pathlib import Path

    assert registry_path(Path("/p")) == Path("/p/.jarvis/sessions.json")


def test_registry_roundtrip():
    from pathlib import Path

    d = _tmp_dir()
    r = SessionRegistry(Path(d) / "sessions.json")
    assert r.get("t1") is None
    r.rename("t1", "修复登录 401", ai_generated=True)
    assert r.get("t1") == {"title": "修复登录 401", "ai_generated": True}
    raw = json.loads((Path(d) / "sessions.json").read_text(encoding="utf-8"))
    assert raw["t1"]["ai_generated"] is True
    r.rename("t2", "手改", ai_generated=False)
    assert r.get("t2")["ai_generated"] is False
    r.delete("t1")
    assert r.get("t1") is None and r.get("t2") is not None


def test_registry_corrupt_falls_back_empty():
    from pathlib import Path

    p = Path(_tmp_dir()) / "sessions.json"
    p.write_text("{broken", encoding="utf-8")
    r = SessionRegistry(p)
    assert r.load() == {}
    assert r.get("x") is None


def test_label_priority_short_name_over_summary():
    class _Agent:
        def __init__(self, fallback):
            self._fb = fallback

    # label(agent, tid)：注册表短名优先，无则 commands.session_label（用 fake agent 触发）

    from pathlib import Path

    # 回归断言（Issue #59）：用例前取基线，用例后只断言无“新增”——存量泄漏（旧版本跑出）不是本用例责任
    _unused_before = (Path.cwd() / "unused").exists()

    # Issue #59：占位相对路径 Path("unused") 会在 pytest 工作目录（仓库根）真实落盘
    # 未跟踪文件；统一走 _tmp_dir() 自建目录纪律（.scratch/gui-test-tmp，已 gitignore）
    r = SessionRegistry(Path(_tmp_dir()) / "sessions.json")
    r.rename("t9", "短名")

    class Agent:
        pass

    # monkeypatch commands.session_label 避免真查检查点
    import src.commands as commands

    orig = commands.session_label
    commands.session_label = lambda agent, tid: "回落摘要"
    try:
        assert r.label(Agent(), "t9") == "短名"
        assert r.label(Agent(), "tNo") == "回落摘要"
    finally:
        commands.session_label = orig

    # 回归断言（Issue #59）：用例跑完不得在仓库根（cwd）新增未跟踪的 unused 文件（与用例前基线比对）
    assert (Path.cwd() / "unused").exists() == _unused_before


def test_clean_name_reply():
    assert clean_name_reply("  修复登录 401  ") == "修复登录 401"
    assert clean_name_reply("「查数据库」\n第二行") == "查数据库"
    assert clean_name_reply("") is None
    assert clean_name_reply("   ") is None
    assert len(clean_name_reply("x" * 50)) <= 16


def test_generate_session_name_uses_model():
    class FakeModel:
        def invoke(self, prompt):
            assert "不超过 12 字的会话短名" in prompt
            return types.SimpleNamespace(content="  排查登录  ")

    import types  # noqa: F401

    name = generate_session_name(FakeModel(), "帮我看下登录为什么失败")
    assert name == "排查登录"


def test_generate_session_name_none_model_or_error():
    assert generate_session_name(None, "x") is None

    class Boom:
        def invoke(self, p):
            raise RuntimeError("llm down")

    assert generate_session_name(Boom(), "x") is None


def test_naming_prompt_truncates_long_input():
    p = session_naming_prompt("字" * 2000)
    assert "字" * 2000 not in p  # 截断到 600
    assert len(p) < 800


# ---- presenter 后台命名（offscreen + fake 模型，不碰真实 LLM）
def test_presenter_maybe_names_first_turn(qapp, monkeypatch):
    from types import SimpleNamespace

    from src.gui.events import UiBridge
    from src.gui.runtime import GuiPresenter
    from tests.gui_fakes import cleanup_home, new_home
    from tests.test_gui_presenter import _fake_runtime, wait_until

    home = new_home()
    try:
        rt = _fake_runtime()
        # 注入 fake 模型（agent._jarvis_model）
        rt.agent = SimpleNamespace(
            _jarvis_model=SimpleNamespace(
                invoke=lambda p: SimpleNamespace(content="  登录排查  ")
            )
        )
        # first_human_text 走真 commands（会查检查点）→ monkeypatch 掉
        import src.gui.runtime as grt

        monkeypatch.setattr(
            grt.commands, "first_human_text", lambda agent, tid, limit=18: "帮我看下登录"
        )
        p = GuiPresenter(rt, UiBridge())
        refreshed = {"n": 0}
        p.bridge.refresh_sessions.connect(lambda: refreshed.__setitem__("n", refreshed["n"] + 1))
        p._maybe_name("t1", True)
        assert wait_until(lambda: refreshed["n"] >= 1, timeout=10.0)
        entry = p.session_registry.get("t1")
        assert entry is not None and entry["title"] == "登录排查" and entry["ai_generated"] is True
        # 已有短名 → 不重复命名
        p._maybe_name("t1", True)
        assert wait_until(lambda: refreshed["n"] >= 1)
    finally:
        cleanup_home(home)


def test_presenter_maybe_name_skips_abandoned_and_named(qapp):
    from src.gui.events import UiBridge
    from src.gui.runtime import GuiPresenter
    from tests.gui_fakes import cleanup_home, new_home
    from tests.test_gui_presenter import _fake_runtime

    home = new_home()
    try:
        rt = _fake_runtime()
        p = GuiPresenter(rt, UiBridge())
        p.session_registry.rename("t1", "已命名")
        before = p.session_registry.get("t1")
        p._maybe_name("t1", True)  # 已有短名 → 不动
        assert p.session_registry.get("t1") == before
        p._maybe_name("t2", False)  # 放弃回合 → 不命名
        assert p.session_registry.get("t2") is None
    finally:
        cleanup_home(home)


# ---------------------------------------------------------------- 置顶/归档标记（会话名称栏规格）
def test_registry_pin_and_archive_flags_persist():
    from pathlib import Path

    d = _tmp_dir()
    r = SessionRegistry(Path(d) / "sessions.json")
    r.rename("t1", "标题", ai_generated=False)
    assert r.is_pinned("t1") is False and r.is_archived("t1") is False
    r.set_pinned("t1", True)
    r.set_archived("t1", True)
    raw = json.loads((Path(d) / "sessions.json").read_text(encoding="utf-8"))
    assert raw["t1"]["pinned"] is True and raw["t1"]["archived"] is True
    assert raw["t1"]["title"] == "标题"  # rename 已保留的字段不被标记操作破坏
    r2 = SessionRegistry(Path(d) / "sessions.json")  # 重读仍带标记
    assert r2.is_pinned("t1") and r2.is_archived("t1")


def test_registry_flags_backward_compatible():
    """旧版 sessions.json（无 pinned/archived 键）→ 缺省 False，不崩。"""
    from pathlib import Path

    d = _tmp_dir()
    f = Path(d) / "sessions.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"old1": {"title": "旧", "ai_generated": False}}), encoding="utf-8")
    r = SessionRegistry(f)
    assert r.is_pinned("old1") is False and r.is_archived("old1") is False
    r.set_pinned("old1", True)
    assert json.loads(f.read_text(encoding="utf-8"))["old1"]["title"] == "旧"


def test_registry_rename_keeps_flags():
    from pathlib import Path

    d = _tmp_dir()
    r = SessionRegistry(Path(d) / "sessions.json")
    r.rename("t1", "旧名", ai_generated=False)
    r.set_pinned("t1", True)
    r.rename("t1", "新名")
    e = r.get("t1")
    assert e["title"] == "新名" and e["pinned"] is True  # 改名不掉置顶


# ---- #363: 杂务小模型命名（small_model 优先、失败回落主模型） ----


def test_generate_session_name_small_model_preferred():
    import types

    calls = []

    class Small:
        def invoke(self, prompt):
            calls.append("small")
            return types.SimpleNamespace(content="  排查登录  ")

    class Main:
        def invoke(self, prompt):
            calls.append("main")
            return types.SimpleNamespace(content="主模型名")

    name = generate_session_name(Main(), "帮我看下登录为什么失败", small_model=Small())
    assert name == "排查登录"
    assert calls == ["small"]  # 主模型零调用（mock 断言）


def test_generate_session_name_small_failure_falls_back_to_main():
    import types

    class Boom:
        def invoke(self, p):
            raise RuntimeError("small down")

    class Main:
        def invoke(self, prompt):
            return types.SimpleNamespace(content="主模型名")

    assert generate_session_name(Main(), "x", small_model=Boom()) == "主模型名"


def test_generate_session_name_both_fail_returns_none():
    class Boom:
        def invoke(self, p):
            raise RuntimeError("down")

    assert generate_session_name(Boom(), "x", small_model=Boom()) is None


def test_generate_session_name_empty_small_reply_no_main_retry():
    """#363: 空回复 ≠ 调用失败——不额外打扰主模型（旧语义保留：静默回落摘要名）。"""
    import types

    calls = []

    class Empty:
        def invoke(self, prompt):
            calls.append("small")
            return types.SimpleNamespace(content="   ")

    class Main:
        def invoke(self, prompt):
            calls.append("main")
            return types.SimpleNamespace(content="主模型名")

    assert generate_session_name(Main(), "x", small_model=Empty()) is None
    assert calls == ["small"]
