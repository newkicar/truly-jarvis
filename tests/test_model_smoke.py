"""Issue #256: 真模型冒烟（opt-in，默认 CI 不可见）。

门控语义（与 tests/conftest.py 尾部 collect_ignore_glob 门配对）：
- 默认本地全量 / CI 默认 job：JARVIS_MODEL_SMOKE 未设 → 本文件不进收集，
  零端点依赖、零凭据暴露面。
- dispatch-only 的 .github/workflows/model-smoke.yml：secrets
  SMOKE_BASE_URL/SMOKE_API_KEY/SMOKE_MODEL_ID → BASE_URL/API_KEY/MODEL_ID
  env + JARVIS_MODEL_SMOKE=1 → 本文件可见并执行。
- 文件可见但 env 缺项 → pytest.skip（opt-in 语义：可见性≠必须可跑，
  缺凭据是配置缺口不是测试失败）。

复用 langchain_openai.ChatOpenAI（与 src/resilience.py 同族客户端），
零新增依赖、零新机制。断言刻意保守：模型输出非确定，只验证网关
round-trip 与 tool-calling 协议形状，不断言具体文案。
"""
import os

from langchain_core.tools import tool
from langchain_openai import ChatOpenAI


def _model() -> ChatOpenAI:
    base = os.environ.get("BASE_URL")
    key = os.environ.get("API_KEY")
    mid = os.environ.get("MODEL_ID")
    missing = [n for n, v in (("BASE_URL", base), ("API_KEY", key), ("MODEL_ID", mid)) if not v]
    if missing:
        import pytest
        pytest.skip("real-model smoke requires env %s (only set by model-smoke dispatch)" % ",".join(missing))
    return ChatOpenAI(base_url=base, api_key=key, model=mid, timeout=60)


def test_chat_round_trip():
    """OpenAI 兼容端点对话 round-trip：网关可达 + 消息协议形状正确。"""
    resp = _model().invoke("回复两个字：OK")
    text = resp.content if isinstance(resp.content, str) else str(resp.content)
    assert text.strip(), "empty response content"


@tool
def get_weather(city: str) -> str:
    """Get the current weather of a city.

    Args:
        city: city name
    """
    return "sunny, 18C"


def test_tool_calling():
    """tool-calling 协议：模型对「查天气」应产出 get_weather 调用（形状断言）。"""
    chat = _model().bind_tools([get_weather])
    resp = chat.invoke("北京现在天气怎么样？")
    names = [tc.get("name") for tc in (resp.tool_calls or [])]
    assert "get_weather" in names, "no get_weather tool call in %r" % names
