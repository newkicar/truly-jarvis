"""Eval 夹具：隔离的 JARVIS_HOME / AGENTS_HOME + 哨兵 .env，保证 hermetic。

设计（docs/specs/2026-12-15-javis-eval-baseline.md）：
- 'set_eval_env(home, agents_dir)' 直接改写进程环境变量（JARVIS_HOME / AGENTS_HOME）。
  'user_home()' / 'agents_home()' 每次调用都重读环境变量（无缓存），
  因此任务构建 agent 前设置即可全程生效；调用方负责在 finally 里还原。
- fixture 工作区写入哨兵 '.env'（sk-eval 前缀）：'load_config' 的
  'resolve_env_file(root)' 命中后不再回落安装目录 .env（CI 里安装目录本无 .env）。
- AGENTS_HOME 指向不存在的目录 → 共享 skill 层按「仅目录存在时挂载」被跳过。
- fixture 'jarvis.json' 以 'PROXY_OFF' 为底：LLM 判定层（/proxy 代批）恒关闭，
  零密钥 harness 永远不该触发 LLM 判定路径。
"""

from __future__ import annotations

import copy
import os
from pathlib import Path

# 哨兵凭据：评估报告 / CI 工件里只应出现这些值；出现真密钥即泄漏。
SENTINEL_ENV: dict[str, str] = {
    "BASE_URL": "https://eval.invalid/v1",
    "API_KEY": "sk-eval-not-a-real-key",
    "MODEL_ID": "scripted-eval",
    "TAVILY_KEY": "sk-eval-not-a-real-key",
}

# LLM 判定层（#176 /proxy 代批）缺省 enabled=True；评估 fixture 一律关闭，
# 保证零密钥 harness 的裁决路径永远不碰真实模型。
PROXY_OFF: dict[str, object] = {
    "proxy": {"review": {"enabled": False, "file_tools": False}}
}

# 真实模型模式必须拒绝的凭据（fail-closed：哨兵/空值不许当真密钥打 API）。
REJECTED_API_KEY_PREFIXES: tuple[str, ...] = ("sk-eval", "sk-test", "sk-fake")
REJECTED_API_KEYS: frozenset[str] = frozenset({"", "sk-test", "sk-fake", "sk-eval-not-a-real-key"})
REJECTED_BASE_URLS: frozenset[str] = frozenset({"https://eval.invalid/v1", ""})


def set_eval_env(home: Path, agents_dir: Path) -> dict[str, str]:
    """设置 JARVIS_HOME / AGENTS_HOME，返回原值供调用方还原。"""
    prev = {k: os.environ.get(k, "") for k in ("JARVIS_HOME", "AGENTS_HOME")}
    os.environ["JARVIS_HOME"] = str(home)
    os.environ["AGENTS_HOME"] = str(agents_dir)
    return prev


def restore_eval_env(prev: dict[str, str]) -> None:
    for key, value in prev.items():
        if value:
            os.environ[key] = value
        else:
            os.environ.pop(key, None)


def write_fixture_env(ws: Path) -> Path:
    """写入哨兵 .env 并返回路径。必需键全部来自该文件，零网络零真实密钥。"""
    env_file = ws / ".env"
    lines = [f"{k}={v}" for k, v in SENTINEL_ENV.items()]
    env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return env_file


def write_fixture_jarvis_json(ws: Path, *, permissions: dict[str, str] | None = None) -> Path:
    """写入最小 jarvis.json；以 PROXY_OFF 为底，permissions 非 None 时才写该段。"""
    import json

    data: dict[str, object] = copy.deepcopy(PROXY_OFF)
    if permissions is not None:
        data["permissions"] = permissions
    json_file = ws / "jarvis.json"
    json_file.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return json_file
