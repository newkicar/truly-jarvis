"""Issue #188：真实模型模式（--real）的 fail-closed 哨兵拒绝。

零密钥 harness（scripted）绝不触网；仅在用户本地显式 --real 时，才从进程环境
读凭据构造真实模型（ChatOpenAI 仅构造不发请求）。哨兵凭据（sk-eval/sk-test/
sk-fake 前缀、空值、eval.invalid URL）在建模前即被拒绝，CI（进程环境无真凭据）
因此恒 fail-closed。
"""

from __future__ import annotations

import os
from typing import Any

from src.evals.fixtures import (
    REJECTED_API_KEY_PREFIXES,
    REJECTED_API_KEYS,
    REJECTED_BASE_URLS,
)


class RealModelRejected(RuntimeError):
    """真实模型凭据被拒绝（fail-closed）：哨兵 / 空值 / 无效 URL。"""


def _rejected_reason(base_url: str, api_key: str, model_id: str) -> str | None:
    """返回拒绝理由；None 表示凭据形似合法。"""
    if not base_url or not api_key or not model_id:
        return "empty credentials"
    if api_key in REJECTED_API_KEYS or api_key.startswith(REJECTED_API_KEY_PREFIXES):
        return "sentinel api key"
    if base_url in REJECTED_BASE_URLS or "eval.invalid" in base_url:
        return "sentinel base url"
    return None


def build_real_model(
    base_url: str,
    api_key: str,
    model_id: str,
    *,
    temperature: float = 0.0,
    max_retries: int = 3,
    timeout: float = 120.0,
) -> Any:
    """构造真实模型；哨兵凭据抛 RealModelRejected（不建 ChatOpenAI、不发请求）。"""
    reason = _rejected_reason(base_url, api_key, model_id)
    if reason is not None:
        raise RealModelRejected(f"{reason}: base_url={base_url!r} model_id={model_id!r}")
    from langchain_openai import ChatOpenAI
    from pydantic import SecretStr

    return ChatOpenAI(
        base_url=base_url,
        api_key=SecretStr(api_key),
        model=model_id,
        temperature=temperature,
        max_retries=max_retries,
        timeout=timeout,
    )


def real_model_from_env() -> Any:
    """从进程环境读 BASE_URL / API_KEY / MODEL_ID 构造真实模型。

    评估 fixture 的哨兵 .env 只是文件（load_config 消费），从不写进程环境
    变量 → CI 的进程环境无凭据 → 抛 RealModelRejected（fail-closed）。
    """
    return build_real_model(
        os.environ.get("BASE_URL", ""),
        os.environ.get("API_KEY", ""),
        os.environ.get("MODEL_ID", ""),
    )
