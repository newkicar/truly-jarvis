"""#363 AC①：缓存友好的系统提示词组装（稳定性排序 + 日粒度日期）。

验收：
- 输入不变的相邻两轮 → 组装文本逐字节一致；
- 日期行日粒度（跨天才变、无时分秒）；
- 段序 = 主提示词 → 工具与技能 → AGENTS.md → memory 索引 → 运行环境 → 当前会话。

纪律：自建目录 tests/.tmp_issue363/<name>/<uuid8>（禁 tmp_path/mkdtemp——宿主
base temp WinError-5 中毒史）；纯内存断言、不触网。
"""
import os
import re
import shutil
import uuid
from datetime import datetime
from pathlib import Path

from src.agent import MAIN_SYSTEM_PROMPT, _build_system_prompt, build_main_prompt
from src.config import Config
from src.prompts_coding import CODING_SYSTEM_PROMPT, build_coding_main_prompt

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))

#: 时分秒形态（AC① 粒度护栏：日粒度日期，提示词全文不得出现 HH:MM）
_CLOCK_RE = re.compile(r"\d{1,2}:\d{2}")


class _Case:
    """每用例自建目录（本机 pytest 基 temp 中毒 → 禁 tmp_path/mkdtemp）。"""

    def __init__(self, name: str) -> None:
        self.dir = os.path.join(_TESTS_DIR, ".tmp_issue363", name, uuid.uuid4().hex[:8])
        os.makedirs(self.dir, exist_ok=True)
        self.root = Path(self.dir)

    def cfg(self, **overrides) -> Config:
        return Config(
            project_root=self.root,
            base_url="https://fake/v1",
            api_key="sk",
            model_id="m-363",
            tavily_key="tvly",
            vault_path=None,
            memory_dir=self.root / "memory",
            checkpoint_db=self.root / "cp.sqlite",
            schedules_dir=self.root / "schedules",
            skills=(),
            mcps={},
            permissions={},
            hooks={},
            agents={},
            rag_ollama_base_url="http://localhost:11434",
            rag_embed_model="b",
            execution_max_steps=200,
            tui={},
            **overrides,
        )

    def teardown(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# AC①：逐字节一致 + 日粒度
# ---------------------------------------------------------------------------


def test_same_day_different_times_byte_identical():
    """AC①：同一天不同时刻的两轮 → 组装文本逐字节一致（日期日粒度）。"""
    a = build_main_prompt(now=datetime(2026, 8, 20, 9, 15, 0))
    b = build_main_prompt(now=datetime(2026, 8, 20, 22, 59, 59))
    assert a.encode("utf-8") == b.encode("utf-8")
    assert "今天是 2026-08-20 星期四。" in a


def test_coding_same_day_byte_identical():
    """AC①（coding 模式同构）：同日不同时刻逐字节一致。"""
    a = build_coding_main_prompt(now=datetime(2026, 8, 20, 8, 0, 0))
    b = build_coding_main_prompt(now=datetime(2026, 8, 20, 20, 0, 0))
    assert a.encode("utf-8") == b.encode("utf-8")
    assert CODING_SYSTEM_PROMPT in a


def test_date_changes_only_across_days():
    """AC①：日期行跨天才变；日期段之前的全部内容逐字节不变。"""
    a = build_main_prompt(now=datetime(2026, 8, 20, 23, 59, 0))
    b = build_main_prompt(now=datetime(2026, 8, 21, 0, 1, 0))
    assert a != b
    head_a = a.split("## 当前会话\n", 1)[0]
    head_b = b.split("## 当前会话\n", 1)[0]
    assert head_a == head_b
    assert "今天是 2026-08-20 星期四。" in a
    assert "今天是 2026-08-21 星期五。" in b


def test_no_clock_time_anywhere_in_prompts():
    """AC① 粒度：两模式全文无 HH:MM（唯一时间源 = 日粒度日期行）。"""
    for text in (
        build_main_prompt(now=datetime(2026, 8, 20, 15, 30, 0)),
        build_coding_main_prompt(now=datetime(2026, 8, 20, 15, 30, 0)),
    ):
        match = _CLOCK_RE.search(text)
        assert match is None, f"提示词含时分秒形态 {match.group(0)!r}"


# ---------------------------------------------------------------------------
# AC①：段序（前稳后变）+ 连续组装一致
# ---------------------------------------------------------------------------


def test_section_order_stable_first_volatile_last(monkeypatch):
    """AC① 段序：主提示词 → 工具与技能 → AGENTS.md → memory 索引 → 运行环境 → 当前会话。"""
    case = _Case("order")
    try:
        monkeypatch.setenv("JARVIS_HOME", str(case.root / "jh"))  # 隔离真实 ~/.jarvis
        (case.root / "AGENTS.md").write_text("项目规则：永远用 bun\n", encoding="utf-8")
        prompt = _build_system_prompt(
            case.cfg(), None, "## 长期记忆索引\n- /memories/x.md（10 字）：测试"
        )
        positions = [
            prompt.index("你是 JARVIS"),  # 主提示词首行
            prompt.index("## 工具与技能"),
            prompt.index("## 项目指令（AGENTS.md"),
            prompt.index("## 长期记忆索引"),
            prompt.index("## 运行环境"),
            prompt.index("## 当前会话"),
        ]
        assert positions == sorted(positions), positions
        # 日期段是最后一节（易变端收尾）
        tail = prompt.split("## 当前会话\n", 1)[1]
        assert tail.startswith("今天是 ")
    finally:
        case.teardown()


def test_consecutive_full_assembly_byte_identical(monkeypatch):
    """AC① 端到端：输入不变的两轮 _build_system_prompt（两模式）→ 逐字节一致。"""
    case = _Case("consecutive")
    try:
        monkeypatch.setenv("JARVIS_HOME", str(case.root / "jh"))
        (case.root / "AGENTS.md").write_text("规则一\n", encoding="utf-8")
        cfg = case.cfg()
        index_text = "## 长期记忆索引\n- /memories/notes.md（12 字）：偏好简洁"
        for mode in ("assistant", "coding"):
            a = _build_system_prompt(cfg, None, index_text, mode)
            b = _build_system_prompt(cfg, None, index_text, mode)
            assert a.encode("utf-8") == b.encode("utf-8"), mode
            assert MAIN_SYSTEM_PROMPT in a or CODING_SYSTEM_PROMPT in a
    finally:
        case.teardown()