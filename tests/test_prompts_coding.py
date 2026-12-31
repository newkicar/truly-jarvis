"""#346 编码模式提示词文本守护：字节预算 + 禁词 + 结构要点。

纪律：纯内存（禁用 tmp_path/mkdtemp）；禁词 = vault / quick_search /
knowledge_keeper（AC 硬约束，编码模式无这些概念）。
"""
from types import SimpleNamespace

from src.prompts_coding import (
    CODING_HARNESS_SUFFIX,
    CODING_SYSTEM_PROMPT,
    CODING_TOOL_DESCRIPTION_OVERRIDES,
    build_coding_environment_block,
    build_coding_tooling_block,
)

FORBIDDEN = ("vault", "quick_search", "knowledge_keeper")
BYTE_BUDGET = 2048  # AC：≤2KB（issue 目标 ~1.5KB，OpenCode 短提示词纪律）


def _cfg_stub():
    """最小 config 桩（环境块只读 mcps/project_root/memory_dir；不触盘）。"""
    return SimpleNamespace(
        mcps={},
        project_root="P:/proj",
        memory_dir="P:/proj/.jarvis/memory",
    )


def test_coding_prompt_within_2kb():
    assert len(CODING_SYSTEM_PROMPT.encode("utf-8")) <= BYTE_BUDGET


def test_forbidden_strings_absent_from_coding_texts():
    texts = {
        "CODING_SYSTEM_PROMPT": CODING_SYSTEM_PROMPT,
        "CODING_HARNESS_SUFFIX": CODING_HARNESS_SUFFIX,
        "env_block": build_coding_environment_block(_cfg_stub()),
        "tooling_block": build_coding_tooling_block(_cfg_stub()),
    }
    for label, text in texts.items():
        low = text.lower()
        for word in FORBIDDEN:
            assert word not in low, f"{label} 含禁词 {word}"


def test_coding_prompt_covers_required_points():
    """issue 任务 2 的必需结构要点（并行/先读后改/唯一匹配/最小改动/验证/单行）。"""
    p = CODING_SYSTEM_PROMPT
    assert "并行" in p
    assert "先读后改" in p
    assert "唯一匹配" in p
    assert "最小改动" in p
    assert "验证" in p
    assert "单行" in p
    # 不写身份闲聊与收尾话术类条目
    assert "你是谁" not in p
    assert "不擅自扩大范围" not in p


def test_coding_harness_suffix_keeps_coding_items_only():
    """issue 任务 5：suffix 只保留编码直接相关四条；删日常问答条目。"""
    h = CODING_HARNESS_SUFFIX
    assert "路径约定" in h
    assert "多行禁令" in h
    assert "报错原文" in h
    assert "验证证据" in h
    # 面向日常问答/搜索的条目已删
    for removed in ("搜索停滞", "认识论纪律", "唯一停下条件", "无进展铁律", "muse"):
        assert removed not in h


def test_coding_tool_description_overrides():
    """task 描述指向 explore/general；quick_search 键有意缺席（不劝模型用不存在的工具）。"""
    task = CODING_TOOL_DESCRIPTION_OVERRIDES["task"]
    assert "explore" in task
    assert "general" in task
    assert "researcher" not in task
    assert "knowledge_keeper" not in task
    assert "quick_search" not in CODING_TOOL_DESCRIPTION_OVERRIDES
    # execute 保留 cmd 单行约束、去掉 eval 话术（coding 无 eval）
    ex = CODING_TOOL_DESCRIPTION_OVERRIDES["execute"]
    assert "single-line" in ex
    assert "CodeInterpreter" not in ex


def test_env_block_lists_coding_subagents_and_no_vault_line():
    """#363: 子代理/MCP 行拆入工具块；环境块只余平台/项目根/记忆。"""
    tooling = build_coding_tooling_block(_cfg_stub())
    assert "explore" in tooling
    assert "general" in tooling
    assert "researcher" not in tooling
    # MCP 计数行在工具块（0 台时不带 MCP× 字样）
    assert "MCP×" not in tooling
    cfg2 = _cfg_stub()
    cfg2.mcps = {"servers": {"git": {}}}
    assert "MCP×1" in build_coding_tooling_block(cfg2)
    block = build_coding_environment_block(_cfg_stub())
    assert "知识库" not in block
    assert "explore" not in block