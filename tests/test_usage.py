"""#109 /usage: src/usage.py（上下文占用 + 会话 token/成本统计）单元测试。

纪律：
- 纯内存，无 IO；
- autouse fixture 清空全局存储，保证用例独立；
- 不使用 tmp_path / tempfile.mkdtemp（本机 pytest 基 temp 目录中毒，见 AGENTS.md）。
"""

from types import SimpleNamespace

import pytest

from src import usage


@pytest.fixture(autouse=True)
def _clean_usage():
    usage.clear()
    yield
    usage.clear()


def _um(inp, out, cache_read=None, cached_tokens=None):
    """构造 langchain 1.x 形态的 usage_metadata dict。

    - cached_tokens 写入 input_token_details["cached_tokens"]（优先于 cache_read）；
    - cache_read 为顶层字段，可为 int / str / dict。
    """
    um = {"input_tokens": inp, "output_tokens": out}
    if cache_read is not None:
        um["cache_read"] = cache_read
    if cached_tokens is not None:
        um["input_token_details"] = {"cached_tokens": cached_tokens}
    return um


# ---------- record ----------

def test_record_accumulates_per_model():
    usage.record("t1", "a", _um(100, 20, cached_tokens=10))
    usage.record("t1", "a", _um(100, 20, cached_tokens=10))
    snap = usage.snapshot("t1")
    assert snap["models"]["a"] == {"input": 200, "output": 40, "cached": 20, "calls": 2}
    assert snap["last_input"] == 100


def test_record_skips_when_all_zero():
    usage.record("t1", "a", _um(0, 0))
    assert usage.snapshot("t1") == {}


def test_record_ignores_non_dict_usage():
    usage.record("t1", "a", None)
    usage.record("t1", "a", [1, 2])
    assert usage.snapshot("t1") == {}


def test_record_thread_isolation():
    usage.record("t1", "a", _um(1, 1))
    usage.record("t2", "b", _um(2, 2))
    assert set(usage.snapshot("t1")["models"]) == {"a"}
    assert set(usage.snapshot("t2")["models"]) == {"b"}


def test_record_unlabeled_falls_back_bucket():
    usage.record("t1", None, _um(1, 1))
    usage.record("t1", "", _um(1, 1))
    usage.record("t1", 123, _um(1, 1))
    snap = usage.snapshot("t1")
    assert snap["models"][usage.UNLABELED]["calls"] == 3
    assert list(snap["models"]) == [usage.UNLABELED]


def test_record_last_input_latest_wins():
    usage.record("t1", "a", _um(500, 10))
    usage.record("t1", "a", _um(0, 30))
    snap = usage.snapshot("t1")
    assert snap["last_input"] == 0
    assert snap["models"]["a"]["input"] == 500
    assert snap["models"]["a"]["output"] == 40
    assert snap["models"]["a"]["calls"] == 2


def test_record_cache_read_int_str_dict():
    usage.record("t1", "a", _um(10, 1, cache_read=5))
    usage.record("t1", "a", _um(10, 1, cache_read="7"))
    usage.record("t1", "a", _um(10, 1, cache_read={"provider": "x", "tokens": 9}))
    assert usage.snapshot("t1")["models"]["a"]["cached"] == 21


def test_record_dirty_values_coerced():
    usage.record("t1", "a", {"input_tokens": "12.0", "output_tokens": "3"})
    snap = usage.snapshot("t1")
    assert snap["models"]["a"]["input"] == 12
    assert snap["models"]["a"]["output"] == 3
    usage.record("t1", "b", {"input_tokens": 5, "output_tokens": 1, "input_token_details": "oops"})
    assert usage.snapshot("t1")["models"]["b"]["cached"] == 0


# ---------- snapshot / reset / clear ----------

def test_snapshot_is_deep_copy():
    usage.record("t1", "a", _um(1, 1))
    snap1 = usage.snapshot("t1")
    snap1["models"]["a"]["input"] = 999
    snap1["last_input"] = 999
    assert usage.snapshot("t1")["models"]["a"]["input"] == 1
    assert usage.snapshot("t1")["last_input"] == 1


def test_reset_removes_thread_only():
    usage.record("t1", "a", _um(1, 1))
    usage.record("t2", "b", _um(1, 1))
    usage.reset("t1")
    assert usage.snapshot("t1") == {}
    assert usage.snapshot("t2")["models"]["b"]["calls"] == 1


def test_clear_removes_all_threads():
    usage.record("t1", "a", _um(1, 1))
    usage.record("t2", "b", _um(1, 1))
    usage.clear()
    assert usage.snapshot("t1") == {}
    assert usage.snapshot("t2") == {}


# ---------- occupancy_pct ----------

def test_occupancy_pct_requires_positive_limit():
    usage.record("t1", "a", _um(512, 10))
    assert usage.occupancy_pct("t1", 0) is None
    assert usage.occupancy_pct("t1", "bogus") is None


def test_occupancy_pct_unknown_thread_is_none():
    assert usage.occupancy_pct("never", 1000) is None


def test_occupancy_pct_value():
    usage.record("t1", "a", _um(512, 10))
    assert usage.occupancy_pct("t1", 131072) == 512 * 100.0 / 131072


# ---------- render_usage ----------

def test_render_empty_snapshot_exact_no_data():
    assert usage.render_usage({}) == usage.NO_DATA_TEXT
    assert usage.render_usage({"models": {}, "last_input": 0}) == usage.NO_DATA_TEXT
    assert usage.NO_DATA_TEXT == "无数据（模型未返回 usage_metadata）。"


def test_render_single_model_exact_lines():
    snap = {"models": {"mimo-v2.5": {"input": 1000, "output": 200, "cached": 100, "calls": 7}}, "last_input": 512}
    text = usage.render_usage(snap, context_limit=131072, model_id="mimo-v2.5", pricing={"input": 2.0, "output": 8.0})
    assert text.splitlines() == [
        "上下文占用: 512/131072 (0.4%)",
        "会话累计: 输入 1000 tokens（含缓存 100）· 输出 200 tokens · LLM 调用 7 次",
        "当前模型: mimo-v2.5",
        "  - mimo-v2.5: 输入 1000（缓存 100） / 输出 200（7 次调用）",
        "预计成本（pricing）: $0.0036",
    ]


def test_render_two_models_flat_pricing():
    snap = {
        "models": {
            "a": {"input": 1000, "output": 200, "cached": 100, "calls": 2},
            "b": {"input": 300, "output": 50, "cached": 0, "calls": 3},
        },
        "last_input": 300,
    }
    text = usage.render_usage(snap, context_limit=0, pricing={"input": 2.0, "output": 8.0})
    lines = text.splitlines()
    assert lines[0] == "会话累计: 输入 1300 tokens（含缓存 100）· 输出 250 tokens · LLM 调用 5 次"
    assert lines[1] == "  - a: 输入 1000（缓存 100） / 输出 200（2 次调用）"
    assert lines[2] == "  - b: 输入 300（缓存 0） / 输出 50（3 次调用）"
    assert lines[3] == "预计成本（pricing）: $0.0046"
    assert len(lines) == 4


def test_render_two_models_per_model_pricing_wins_over_flat():
    snap = {
        "models": {
            "a": {"input": 1000, "output": 200, "cached": 100, "calls": 2},
            "b": {"input": 300, "output": 50, "cached": 0, "calls": 3},
        },
        "last_input": 300,
    }
    pricing = {"a": {"input": 10, "output": 20}, "input": 2.0, "output": 8.0}
    text = usage.render_usage(snap, pricing=pricing)
    assert text.splitlines()[-1] == "预计成本（pricing）: $0.0150"


# ---------- usage_text ----------

def test_usage_text_without_config_three_lines():
    """#363: record() 路径带 recent 环形缓冲 → 会话累计后多一行缓存命中率。"""
    usage.record("tu", "m", {"input_tokens": 100, "output_tokens": 10})
    text = usage.usage_text("tu", None)
    assert text.splitlines() == [
        "会话累计: 输入 100 tokens（含缓存 0）· 输出 10 tokens · LLM 调用 1 次",
        "缓存命中率(近 1 次): 0.0%（缓存 0 / 输入 100）",
        "  - m: 输入 100（缓存 0） / 输出 10（1 次调用）",
    ]


def test_usage_text_no_data_fallback():
    assert usage.usage_text("never-used", None) == "无数据（模型未返回 usage_metadata）。"


def test_usage_text_with_config_six_lines():
    cfg = SimpleNamespace(context_limit=100000, model_id="mimo-v2.5", pricing={"input": 1.0, "output": 4.0})
    usage.record("t9", "mimo-v2.5", _um(100, 10))
    text = usage.usage_text("t9", cfg)
    assert text.splitlines() == [
        "上下文占用: 100/100000 (0.1%)",
        "会话累计: 输入 100 tokens（含缓存 0）· 输出 10 tokens · LLM 调用 1 次",
        "缓存命中率(近 1 次): 0.0%（缓存 0 / 输入 100）",
        "当前模型: mimo-v2.5",
        "  - mimo-v2.5: 输入 100（缓存 0） / 输出 10（1 次调用）",
        "预计成本（pricing）: $0.0001",
    ]


# ---------- #363: 缓存命中率（环形缓冲 + cache_hit_rate + render 行） ----------


def test_cache_hit_rate_value():
    usage.record("t1", "a", _um(100, 10, cached_tokens=25))
    usage.record("t1", "a", _um(200, 10, cached_tokens=50))
    assert usage.cache_hit_rate("t1") == 75 / 300


def test_cache_hit_rate_no_data_is_none():
    assert usage.cache_hit_rate("never") is None
    usage.record("t2", "a", _um(0, 5))  # 零输入调用不进环形缓冲
    assert usage.cache_hit_rate("t2") is None


def test_cache_hit_rate_window_caps_recent_n():
    for _ in range(25):
        usage.record("t3", "a", _um(100, 1, cached_tokens=0))
    usage.record("t3", "a", _um(100, 1, cached_tokens=100))
    # 环形缓冲只留最近 20 条：19 条零缓存 + 1 条全缓存
    assert usage.cache_hit_rate("t3") == 100 / 2000
    assert usage.cache_hit_rate("t3", n=1) == 1.0


def test_cache_hit_rate_thread_isolation():
    usage.record("t1", "a", _um(100, 1, cached_tokens=100))
    usage.record("t2", "a", _um(100, 1, cached_tokens=0))
    assert usage.cache_hit_rate("t1") == 1.0
    assert usage.cache_hit_rate("t2") == 0.0


def test_render_hit_rate_line_present_with_recent():
    snap = {
        "models": {"m": {"input": 300, "output": 20, "cached": 75, "calls": 2}},
        "last_input": 200,
        "recent": [(100, 25), (200, 50)],
    }
    lines = usage.render_usage(snap).splitlines()
    assert lines[1] == "缓存命中率(近 2 次): 25.0%（缓存 75 / 输入 300）"


def test_render_hit_rate_absent_without_recent_key():
    """手工快照（无 recent 键）渲染不变——旧快照形态兼容（精确行测试守护）。"""
    snap = {"models": {"m": {"input": 10, "output": 1, "cached": 0, "calls": 1}}, "last_input": 10}
    assert usage.render_usage(snap).splitlines() == [
        "会话累计: 输入 10 tokens（含缓存 0）· 输出 1 tokens · LLM 调用 1 次",
        "  - m: 输入 10（缓存 0） / 输出 1（1 次调用）",
    ]
