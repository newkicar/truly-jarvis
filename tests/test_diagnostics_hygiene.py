# #204 W1/V2 回归：BetaWarning 精确抑制（不全局隐藏）+ LangSmith 报告日志限流。
#
# 纪律：纯内存无 IO；warnings 过滤器副作用在测试内 finally 清理，不污染
# 全局 warnings 表；LangSmith filter 挂 langsmith.client logger（幂等去重，
# 跨测试残留无害）。
from __future__ import annotations

import builtins
import logging
import re
import warnings

import pytest

from src import diagnostics_hygiene as dh


def _record(text: str) -> logging.LogRecord:
    return logging.LogRecord(
        "langsmith.client", logging.WARNING, "f.py", 1, text, None, None
    )


def test_beta_filters_install_idempotent(monkeypatch):
    if dh.LangChainBetaWarning is None:
        pytest.skip("LangChainBetaWarning 不可用（上游版本变动）")
    monkeypatch.setattr(dh, "_beta_installed", False)
    before = len(warnings.filters)
    n1 = dh.install_beta_warning_filters()
    n2 = dh.install_beta_warning_filters()
    try:
        assert n1 == 4
        assert n2 == 0
        assert len(warnings.filters) - before == 4
        for entry in warnings.filters[:4]:
            assert entry[0] == "ignore"
            assert entry[2] is dh.LangChainBetaWarning
            # 每条 entry 的 regex 精确匹配表内某条消息（不做宽泛忽略）
            assert any(re.match(entry[1], m) for m in dh._SUPPRESSED_BETA_MESSAGES)
    finally:
        del warnings.filters[:n1]


def test_beta_filters_only_suppress_tabled_messages(monkeypatch):
    if dh.LangChainBetaWarning is None:
        pytest.skip("LangChainBetaWarning 不可用（上游版本变动）")
    monkeypatch.setattr(dh, "_beta_installed", False)
    installed = dh.install_beta_warning_filters()
    shown: list = []
    def _fake_showwarning(message, category, filename, lineno, file=None, line=None):
        shown.append(str(message))

    monkeypatch.setattr(warnings, "showwarning", _fake_showwarning)
    try:
        for msg in dh._SUPPRESSED_BETA_MESSAGES:
            warnings.warn(msg, category=dh.LangChainBetaWarning)
        warnings.warn(
            "totally unknown beta thing", category=dh.LangChainBetaWarning
        )
    finally:
        del warnings.filters[:installed]
    # 表内消息被精确 ignore，不会到达 showwarning
    for msg in dh._SUPPRESSED_BETA_MESSAGES:
        assert msg not in shown
    # 未收录的 beta 警告照常可见（不做全局隐藏，#204 验收第 1 条）
    assert "totally unknown beta thing" in shown


def test_install_langsmith_log_limits_idempotent():
    pytest.importorskip("langsmith")
    assert dh.install_langsmith_log_limits() is True
    assert dh.install_langsmith_log_limits() is True
    logger = logging.getLogger("langsmith.client")
    matching = [
        f for f in logger.filters if isinstance(f, dh.LangSmithLogLimitsFilter)
    ]
    assert len(matching) == 1


def test_install_langsmith_log_limits_langsmith_absent(monkeypatch):
    original_import = builtins.__import__

    def _fake_import(name, *args, **kwargs):
        if name in ("langsmith", "langsmith.client"):
            raise ImportError("langsmith 模拟缺失")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _fake_import)
    assert dh.install_langsmith_log_limits() is False


def test_log_filter_truncates_long_first_occurrence():
    f = dh.LangSmithLogLimitsFilter()
    rec = _record("T" * 900)
    assert f.filter(rec) is True
    assert rec.msg.startswith("T" * 500)
    assert rec.msg.endswith("…（截断，共 900 字符）")
    assert rec.args is None


def test_log_filter_throttle_counts_repeats():
    f = dh.LangSmithLogLimitsFilter()
    text = "E" * 900
    recs = [_record(text) for _ in range(3)]
    for rec in recs:
        assert f.filter(rec) is True
    assert recs[0].msg.startswith("E" * 500)
    assert "已抑制 1 条" in recs[1].msg
    assert "已抑制 2 条" in recs[2].msg


def test_log_filter_reminder_every_50():
    f = dh.LangSmithLogLimitsFilter()
    text = "X" * 100
    first = _record(text)
    f.filter(first)
    assert first.msg == text, "短消息首次原样展示（不截断）"
    rec = first
    for _ in range(49):
        rec = _record(text)
        f.filter(rec)
    assert "已抑制 49 条" in rec.msg
    rec50 = _record(text)
    f.filter(rec50)
    assert "已出现 49 次" in rec50.msg
    assert "每 50 次提醒一次" in rec50.msg


def test_log_filter_distinct_prefixes_not_throttled():
    f = dh.LangSmithLogLimitsFilter()
    r1, r2 = _record("A" * 100), _record("B" * 100)
    f.filter(r1)
    f.filter(r2)
    assert r1.msg == "A" * 100
    assert r2.msg == "B" * 100


def test_log_filter_reset_restores_first_occurrence():
    f = dh.LangSmithLogLimitsFilter()
    text = "Z" * 100
    r1 = _record(text)
    f.filter(r1)
    assert r1.msg == text
    r2 = _record(text)
    f.filter(r2)
    assert "已抑制 1 条" in r2.msg
    f.reset()
    r3 = _record(text)
    f.filter(r3)
    assert r3.msg == text, "reset 后重新按首次出现展示"
