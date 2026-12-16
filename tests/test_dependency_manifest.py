"""#185 依赖清单不变量：可复现安装 + headless/桌面/Office/RAG 按需安装。

验收标准（#185）的可执行断言形式（拒绝口头结论）：
- A  base ∩ {GUI, Office, RAG} == ∅（headless 安装不拉重依赖）
- B  base 核心依赖齐全（deepagents/langchain 系/textual/…）
- C  extras 完整且组合：gui / office / rag / desktop（desktop == GUI ∪ Office；rag == {chromadb}）
- C2 base 与各 extra 零重叠（单一来源不交叉）
- D  关键版本严格 pin 不变量（deepagents/langmem/langgraph-checkpoint-sqlite；来源唯一 = pyproject）
- E  requirements.txt ⊇ base ∪ 全部 extras（CI/开发超集，与依赖来源一致）
- F  PySide6 import 仅限 src/gui_main.py + src/gui/**（headless 导入隔离）
- F2 TUI 入口 src/main.py 无顶层 GUI 耦合（src.gui 共享纯逻辑模块只许函数体内惰性 import）
- G  packaging/build_gui.ps1 安装 .[desktop] extra（打包 ↔ 依赖来源一致）

运行：python -m pytest tests/test_dependency_manifest.py -q
纯静态读文件；无 tmp_path、无网络、不安装任何东西。
"""

from __future__ import annotations

from pathlib import Path

import re
import tomllib

ROOT = Path(__file__).resolve().parents[1]

# 各层 PEP 503 归一化包名集合
GUI = {"pyside6-essentials", "keyring"}
OFFICE = {
    "openpyxl",
    "pandas",
    "python-docx",
    "python-pptx",
    "pypdf",
    "pdfplumber",
    "reportlab",
}
RAG = {"chromadb"}
HEAVY = GUI | OFFICE | RAG
BASE_CORE = {
    "deepagents",
    "langchain",
    "langchain-core",
    "langchain-openai",
    "langgraph-checkpoint-sqlite",
    "langchain-quickjs",
    "langchain-mcp-adapters",
    "langmem",
    "textual",
    "tavily-python",
    "httpx",
    "apscheduler",
    "pyyaml",
}


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _pkg_names(requirements: list[str]) -> set[str]:
    """从 PEP 508 需求串提取 PEP 503 归一化包名（剥 extras/版本区间/URL）。"""
    names: set[str] = set()
    for req in requirements:
        m = re.match(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)", req)
        if m:
            names.add(_normalize(m.group(1)))
    return names


def _pyproject() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _base_names() -> set[str]:
    return _pkg_names(_pyproject()["project"]["dependencies"])


def _extras() -> dict[str, list[str]]:
    return _pyproject()["project"].get("optional-dependencies", {})


def _extra_names(extra: str) -> set[str]:
    return _pkg_names(_extras().get(extra, []))


class TestHeadlessBase:
    """A/B：base 为最小 headless 集，核心依赖齐全。"""

    def test_base_disjoint_from_gui_office_rag(self):
        overlap = _base_names() & HEAVY
        assert overlap == set(), f"base 仍含重依赖（应移入 extras）: {sorted(overlap)}"

    def test_base_core_present(self):
        missing = BASE_CORE - _base_names()
        assert missing == set(), f"base 核心缺失: {sorted(missing)}"


class TestExtras:
    """C/C2：extras 完整、组合正确、与 base 零重叠。"""

    def test_gui_office_rag_desktop(self):
        assert _extra_names("gui") == GUI, "gui extra 应恰为 PySide6-Essentials + keyring"
        assert _extra_names("office") == OFFICE, "office extra 应恰为 7 个 Office 库"
        assert _extra_names("rag") == RAG, "rag extra 应恰为 chromadb"
        assert _extra_names("desktop") == GUI | OFFICE, "desktop extra 应等于 GUI ∪ Office"

    def test_base_and_extras_no_overlap(self):
        base = _base_names()
        for extra in ("gui", "office", "rag", "desktop"):
            overlap = base & _extra_names(extra)
            assert overlap == set(), f"base 与 {extra} extra 重叠: {sorted(overlap)}"


class TestPinning:
    """D：版本单一来源 = pyproject，关键包严格 pin 不变量。"""

    def test_strict_pins_present(self):
        text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        for pin in (
            "deepagents==0.7.6",
            "langmem==0.0.30",
            "langgraph-checkpoint-sqlite==3.1.1",
        ):
            assert pin in text, f"严格 pin 缺失（版本来源须锁定）: {pin}"


class TestEntryPoints:
    """打包一致性：jarvis / jarvis-gui 入口点保留（headless 安装后 GUI 入口仍声明、惰性导入）。"""

    def test_scripts_intact(self):
        scripts = _pyproject()["project"].get("scripts", {})
        assert "jarvis" in scripts and "jarvis-gui" in scripts, "入口点 jarvis / jarvis-gui 缺失"


class TestCiSuperset:
    """E：requirements.txt（CI/开发超集）⊇ base ∪ 全部 extras。"""

    def test_requirements_superset(self):
        required = _base_names() | HEAVY
        text = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        names: set[str] = set()
        for line in text.splitlines():
            line = line.split("#", 1)[0].strip()
            m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)", line)
            if m:
                names.add(_normalize(m.group(1)))
        missing = required - names
        assert missing == set(), f"requirements.txt 缺失（超集须镜像 base ∪ extras）: {sorted(missing)}"


class TestImportIsolation:
    """F/F2：headless（TUI）路径零 GUI 顶层耦合。"""

    _PYSIDE = re.compile(r"^\s*(import PySide6|from PySide6)", re.M)

    def test_pyside6_confined_to_gui_modules(self):
        offenders: list[str] = []
        for py in sorted((ROOT / "src").rglob("*.py")):
            rel = py.relative_to(ROOT).as_posix()
            if rel == "src/gui_main.py" or rel.startswith("src/gui/"):
                continue
            if self._PYSIDE.search(py.read_text(encoding="utf-8")):
                offenders.append(rel)
        assert offenders == [], f"PySide6 import 越出 GUI 模块（headless 隔离被破坏）: {offenders}"

    def test_tui_entry_no_top_level_gui_coupling(self):
        # headless 不变量：src/main.py 顶层（列 0）不得 import PySide6 / gui_main / src.gui.*；
        # src.gui 下的共享纯逻辑模块（如 notify_policy）只允许函数体内惰性 import。
        text = (ROOT / "src" / "main.py").read_text(encoding="utf-8")
        for line in text.splitlines():
            if line.startswith("import PySide6") or line.startswith("from PySide6"):
                raise AssertionError(f"main.py 顶层 PySide6 import: {line}")
            if re.match(r"^(import|from)\s+.*gui_main", line):
                raise AssertionError(f"main.py 顶层 gui_main import: {line}")
            if line.startswith("from src.gui.") or line.startswith("import src.gui"):
                raise AssertionError(f"main.py 顶层 src.gui import（应惰性到函数体内）: {line}")


class TestPackagingAligned:
    """G：GUI 打包脚本安装 .[desktop] extra（GUI + Office 随包，与依赖来源一致）。"""

    def test_build_gui_installs_desktop_extra(self):
        text = (ROOT / "packaging" / "build_gui.ps1").read_text(encoding="utf-8")
        assert re.search(r'pip install -e "\.\[desktop\]"', text), (
            'build_gui.ps1 应安装 .[desktop] extra（pip install -e ".[desktop]"）'
        )
