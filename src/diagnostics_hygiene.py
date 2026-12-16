"""启动诊断卫生（#204：W1 BetaWarning 精化 + V2 LangSmith 报告日志限流）。

W1（BetaWarning 精确抑制）
    上游 @beta 装饰器（langchain_core._api.beta）会在调用点发
    LangChainBetaWarning。启动路径上已实证无害的三类见
    _SUPPRESSED_BETA_MESSAGES：
    - langchain_quickjs.middleware.CodeInterpreterMiddleware 实例化
      （src/agent.py 主代理中间件装配）；
    - langgraph Pregel v3 流式协议（_pregel_stream_v3/_apregel_stream_v3
      及 GraphRunStream 族）。
    本模块按「精确消息 + 精确 category」装 warnings.filterwarnings
    ignore 规则——不做全局 warning/异常隐藏：upstream 新增的其他
    beta/deprecation 警告照常可见。

OBS6/V2（LangSmith 报告日志限流）
    外部报告器（langsmith client，如 trace 配额耗尽时）会把大段失败
    详情（traceback + 成百 trace id）打进 langsmith.client logger 的
    WARNING 级日志：B3 日志实证单轮 7 条、每条约 100 个 trace id，
    淹没 CLI。本模块给该 logger 挂 LangSmithLogLimitsFilter：
    超长消息截断（保留头部 + 总长尾注，不外泄 trace id 全列表）
    + 同前缀消息窗口内限流（首条必显、后续聚合计数、每 50 次提醒一次）。
    这是日志呈现卫生，不吞真实错误：每个不同消息的首次出现始终
    可见（截断形式）。既有关闭开关（langchain 原生语义，本仓库不改
    模型调用）：进程环境变量 LANGCHAIN_TRACING_V2=false，或不设
    LANGCHAIN_API_KEY/LANGSMITH_API_KEY 即不启用外部 reporter。

调用时机：install_beta_warning_filters 与 install_langsmith_log_limits
    均在 src.agent.build_agent 入口调用（幂等）——覆盖 CLI / TUI / GUI /
    定时任务与模型重建全部路径。用户可见日志 = 各入口的 print/notify；
    低层诊断 = logging.debug；外部 reporter 日志 = 本模块限流后的
    langsmith logger 输出。
"""

from __future__ import annotations

import logging
import re
import threading
import time
import warnings

try:
    from langchain_core._api.beta_decorator import LangChainBetaWarning
except Exception:  # pragma: no cover - 上游版本变动回落
    LangChainBetaWarning = None  # type: ignore[assignment, misc]

_SUPPRESSED_BETA_MESSAGES: tuple[str, ...] = (
    "The class `CodeInterpreterMiddleware` is in beta. It is actively "
    "being worked on, so the API may change.",
    "The v3 streaming protocol on Pregel is experimental.",
    "The class `GraphRunStream` is in beta. It is actively being worked "
    "on, so the API may change.",
    "The class `AsyncGraphRunStream` is in beta. It is actively being "
    "worked on, so the API may change.",
)

_beta_lock = threading.Lock()
_beta_installed = False


def install_beta_warning_filters() -> int:
    """安装「精确消息 + 精确 category」的 BetaWarning ignore 规则（幂等）。

    返回新装规则数（0 = 已安装或 LangChainBetaWarning 不可用）。
    只压 _SUPPRESSED_BETA_MESSAGES 表内条目，未收录警告照常可见。
    """
    global _beta_installed
    if LangChainBetaWarning is None:
        return 0
    with _beta_lock:
        if _beta_installed:
            return 0
        for msg in _SUPPRESSED_BETA_MESSAGES:
            warnings.filterwarnings(
                "ignore",
                message=re.escape(msg),
                category=LangChainBetaWarning,
            )
        _beta_installed = True
        return len(_SUPPRESSED_BETA_MESSAGES)


class LangSmithLogLimitsFilter(logging.Filter):
    """langsmith.client logger 的呈现卫生过滤器（截断 + 窗口限流）。

    - 超长消息：保留头部 MAX_CHARS 字符并追加总长尾注（不外泄全列表）；
    - 同前缀（前 _PREFIX_LEN 字符）在 WINDOW_S 秒窗口内：首条必显，
      后续聚合为抑制计数，每 REMINDER_EVERY 次提醒一次；
    - 每个不同消息的首次出现始终可见（可截断），不吞真实错误。

    filter() 只改写 record.msg / record.args（绝不碰 record.message），
    挂载点在 langsmith.client logger 对象自身。
    """

    MAX_CHARS = 500
    WINDOW_S = 30.0
    REMINDER_EVERY = 50
    _PREFIX_LEN = 80
    _THROTTLE_NOTE = "（LangSmith reporter 日志限流：同一消息已抑制 {} 条，首次出现已展示）"
    _REMINDER_NOTE = "（LangSmith reporter 日志限流：同一消息已出现 {} 次，此后每 50 次提醒一次）"

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._seen: dict[str, dict] = {}

    def reset(self) -> None:
        """清空限流计数（测试或需要重新展示时调用）。"""
        self._seen = {}

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # args 缺失等畸形记录：原样放行
            return True
        with self._lock:
            prefix = msg[: self._PREFIX_LEN]
            now = time.monotonic()
            entry = self._seen.get(prefix)
            if entry is not None and now - float(entry["last"]) <= self.WINDOW_S:
                n = int(entry["count"]) + 1
                entry["count"] = n
                entry["last"] = now
                if n % self.REMINDER_EVERY == 0:
                    record.msg = self._REMINDER_NOTE.format(n - 1)
                else:
                    record.msg = self._THROTTLE_NOTE.format(n)
                record.args = None
            else:
                self._seen[prefix] = {"count": 0, "last": now}
                if len(msg) > self.MAX_CHARS:
                    record.msg = msg[: self.MAX_CHARS] + f"…（截断，共 {len(msg)} 字符）"
                    record.args = None
        return True


def install_langsmith_log_limits() -> bool:
    """给 langsmith.client logger 挂 LangSmithLogLimitsFilter（幂等）。

    langsmith 未安装返回 False（此时本就不会有外部 reporter 日志）。
    """
    try:
        import langsmith.client  # noqa: F401
    except Exception:
        return False
    logger = logging.getLogger("langsmith.client")
    if any(isinstance(f, LangSmithLogLimitsFilter) for f in logger.filters):
        return True
    logger.addFilter(LangSmithLogLimitsFilter())
    return True
