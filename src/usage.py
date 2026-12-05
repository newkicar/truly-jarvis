"""#109 /usage：上下文占用 + 会话 token/成本统计（纯 stdlib，内存聚合）。

数据来源 = 流式层 AIMessage 的 usage_metadata（langchain 1.x 标准字段），
由 streaming 层代码聚合（`record`），**不**回扫 checkpoint 历史。
按 thread_id × 模型标签 分组；成本行仅在 jarvis.json 配置 `pricing` 时显示。
"""

from __future__ import annotations

import copy
import threading

__all__ = [
    "NO_DATA_TEXT",
    "UNLABELED",
    "clear",
    "occupancy_pct",
    "record",
    "render_usage",
    "reset",
    "snapshot",
    "usage_text",
]

#: 模型标签缺失（None/空串/非 str/纯空白）时归入的桶名。
UNLABELED = "（未标注）"
#: 会话无任何 usage_metadata 时 /usage 的确定回落文案（验收 ⑥）。
NO_DATA_TEXT = "无数据（模型未返回 usage_metadata）。"

_STORE: dict[str, dict] = {}
_LOCK = threading.Lock()


def _as_int(value, default: int = 0) -> int:
    """容错 int 化：bool→default；int 原样；float 截断；str 先 int() 再 int(float())；失败 default。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        try:
            return int(text)
        except ValueError:
            try:
                return int(float(text))
            except ValueError:
                return default
    return default


def _as_float(value, default: float = 0.0) -> float:
    """容错 float 化（pricing 值）；bool/失败一律 default。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return default
    return default


def _normalize_label(label) -> str:
    if isinstance(label, str) and label.strip():
        return label
    return UNLABELED


def _cached_tokens(um: dict) -> int:
    """缓存读入 token：优先 input_token_details["cached_tokens"]（details 是 dict 时），
    否则顶层 cache_read（int/str 直接取值；dict 取 ["tokens"]）；都没有 = 0。"""
    details = um.get("input_token_details")
    if isinstance(details, dict):
        return _as_int(details.get("cached_tokens"))
    cr = um.get("cache_read")
    if isinstance(cr, dict):
        return _as_int(cr.get("tokens"))
    if cr is not None:
        return _as_int(cr)
    return 0


def record(thread_id: str, label, um) -> None:
    """记一条流式 usage_metadata。

    - um 非 dict → 忽略；
    - input/output 全 ≤0 → 整条跳过（不 bump calls、不动 last_input）；
    - 否则并入 thread × 标签桶，`last_input` 取最新值（可为 0）。
    """
    if not isinstance(um, dict):
        return
    inp = _as_int(um.get("input_tokens"))
    out = _as_int(um.get("output_tokens"))
    if inp <= 0 and out <= 0:
        return
    with _LOCK:
        entry = _STORE.setdefault(thread_id, {"models": {}, "last_input": 0})
        bucket = entry["models"].setdefault(
            _normalize_label(label), {"input": 0, "output": 0, "cached": 0, "calls": 0}
        )
        bucket["input"] += inp
        bucket["output"] += out
        bucket["cached"] += _cached_tokens(um)
        bucket["calls"] += 1
        entry["last_input"] = inp


def snapshot(thread_id: str) -> dict:
    """深拷贝该线程的聚合结果；无数据 = 空 dict。"""
    with _LOCK:
        entry = _STORE.get(thread_id)
        if not entry:
            return {}
        return copy.deepcopy(entry)


def reset(thread_id: str) -> None:
    """删除单个线程的聚合（delete-session 清理路径）。"""
    with _LOCK:
        _STORE.pop(thread_id, None)


def clear() -> None:
    """清空全部线程（测试 / 进程重启语义）。"""
    with _LOCK:
        _STORE.clear()


def occupancy_pct(thread_id: str, context_limit) -> "float | None":
    """最新一轮 prompt input tokens ÷ context_limit 的百分比。

    limit 容错转 int，≤0 或线程无 last_input（或 ≤0）时返回 None。
    """
    limit = _as_int(context_limit)
    if limit <= 0:
        return None
    last = snapshot(thread_id).get("last_input", 0)
    if last <= 0:
        return None
    return last * 100.0 / limit


def _pricing_total(models: dict, pricing: dict) -> float:
    """按每 1M token 计价求和：per-model 条目（{标签: {"input":..,"output":..}}）优先，
    未命中的模型回落 flat pricing["input"]/pricing["output"]。缓存读入不折扣（全价 input）。"""
    flat_in = _as_float(pricing.get("input"))
    flat_out = _as_float(pricing.get("output"))
    total = 0.0
    for label, bucket in models.items():
        per_model = pricing.get(label)
        if isinstance(per_model, dict):
            pin = _as_float(per_model.get("input"))
            pout = _as_float(per_model.get("output"))
        else:
            pin, pout = flat_in, flat_out
        total += bucket["input"] / 1e6 * pin + bucket["output"] / 1e6 * pout
    return total


def render_usage(snap: dict, context_limit=0, model_id=None, pricing=None) -> str:
    """渲染 /usage 文本（纯函数，输入 = snapshot 深拷贝，可安全并发调用）。

    行序：① 上下文占用（limit>0 且有 last_input）② 会话累计 ③ 当前模型（model_id 真值时）
    ④ 按模型分组（插入序）⑤ 成本（pricing 真值时）。无数据 = NO_DATA_TEXT。
    """
    models = snap.get("models") or {}
    if not models:
        return NO_DATA_TEXT
    last = snap.get("last_input", 0)
    limit = _as_int(context_limit)
    lines: list[str] = []
    if limit > 0 and last > 0:
        lines.append(f"上下文占用: {last}/{limit} ({last * 100.0 / limit:.1f}%)")
    tot_in = sum(b["input"] for b in models.values())
    tot_out = sum(b["output"] for b in models.values())
    tot_cached = sum(b["cached"] for b in models.values())
    n_calls = sum(b["calls"] for b in models.values())
    lines.append(f"会话累计: 输入 {tot_in} tokens（含缓存 {tot_cached}）· 输出 {tot_out} tokens · LLM 调用 {n_calls} 次")
    if model_id:
        lines.append(f"当前模型: {model_id}")
    for label, b in models.items():
        lines.append(f"  - {label}: 输入 {b['input']}（缓存 {b['cached']}） / 输出 {b['output']}（{b['calls']} 次调用）")
    if pricing:
        lines.append(f"预计成本（pricing）: ${_pricing_total(models, pricing):.4f}")
    return "\n".join(lines)


def usage_text(thread_id: str, config=None) -> str:
    """/usage 命令入口：config 可为 None（getattr-safe）；缺 pricing → 无成本行。"""
    context_limit = _as_int(getattr(config, "context_limit", 0))
    model_id = getattr(config, "model_id", None)
    pricing = getattr(config, "pricing", None)
    return render_usage(
        snapshot(thread_id),
        context_limit=context_limit,
        model_id=model_id,
        pricing=pricing,
    )
