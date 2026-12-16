"""project_init 测试。"""

from pathlib import Path

from src.project_init import init_project, suggest_init_if_missing


def test_init_project_creates_layout(tmp_path: Path):

    created, skipped, messages, _errors = init_project(tmp_path, vault_path="D:/vault")

    assert (tmp_path / "jarvis.json").is_file()

    assert (tmp_path / ".env").is_file()

    assert not (tmp_path / "memory").exists()  # javis-global-memory: memory/ is not created in the project dir (it is global ~/.jarvis/memory/)

    assert (tmp_path / "vault" / "Inbox").is_dir()

    assert (tmp_path / "run-javis.cmd").is_file()

    data = (tmp_path / "jarvis.json").read_text(encoding="utf-8")

    assert "D:/vault" in data

    assert "copy_on_select" in data

    assert "memory_dir" not in data

    assert created

    assert any("API" in m for m in messages)





def test_init_project_skips_existing_javis_json(tmp_path: Path):

    (tmp_path / "jarvis.json").write_text("{}", encoding="utf-8")

    created, skipped, _, _ = init_project(tmp_path)

    assert str(tmp_path / "jarvis.json") in skipped

    assert (tmp_path / "jarvis.json").read_text(encoding="utf-8") == "{}"





def test_init_project_force_overwrites_javis_json(tmp_path: Path):

    (tmp_path / "jarvis.json").write_text("{}", encoding="utf-8")

    init_project(tmp_path, force=True)

    text = (tmp_path / "jarvis.json").read_text(encoding="utf-8")

    assert '"knowledge_base"' in text

    assert '"obsidian_vault"' not in text





def test_suggest_init_if_missing(tmp_path: Path, monkeypatch):

    empty = tmp_path / "empty"

    empty.mkdir()

    monkeypatch.chdir(empty)

    hint = suggest_init_if_missing()

    assert hint is not None

    assert "--init" in hint



    (empty / "jarvis.json").write_text("{}", encoding="utf-8")

    assert suggest_init_if_missing() is None





def test_init_project_instructions_creates_agents_md():

    """确定性扫描生成 AGENTS.md（自建目录，不用 tmp_path）。"""

    import os
    import tempfile

    from src.project_init import init_project_instructions



    base = os.path.join(tempfile.gettempdir(), "jarvis_init_test_a")

    os.makedirs(base, exist_ok=True)

    with open(os.path.join(base, "app.py"), "w", encoding="utf-8") as f:

        f.write("print('hi')\n")

    with open(os.path.join(base, "pyproject.toml"), "w", encoding="utf-8") as f:

        f.write("[project]\nname = 'demo'\n")

    try:

        msg = init_project_instructions(Path(base))

        target = Path(base, "AGENTS.md")

        assert target.is_file()

        content = target.read_text(encoding="utf-8")

        assert "Python" in content

        assert "生成" in content

        assert "pyproject.toml" in content

        assert "生成" in msg

        assert "已存在" not in msg

    finally:

        import shutil

        shutil.rmtree(base, ignore_errors=True)





def test_init_project_instructions_does_not_overwrite():

    """已存在 AGENTS.md 时不覆盖，只返回提示。"""

    import os
    import tempfile
    import time

    from src.project_init import init_project_instructions



    base = os.path.join(tempfile.gettempdir(), "jarvis_init_test_b")

    os.makedirs(base, exist_ok=True)

    sentinel = Path(base, "AGENTS.md")

    sentinel.write_text("# 原有指令内容", encoding="utf-8")

    orig = sentinel.read_text(encoding="utf-8")

    mtime_before = sentinel.stat().st_mtime

    time.sleep(0.05)

    try:

        msg = init_project_instructions(Path(base))

        assert sentinel.read_text(encoding="utf-8") == orig

        assert sentinel.stat().st_mtime == mtime_before

        assert "已存在" in msg

        assert "未覆盖" in msg

    finally:

        import shutil

        shutil.rmtree(base, ignore_errors=True)





def test_scan_project_counts_langs_and_manifests():

    import os
    import tempfile

    from src.project_init import scan_project



    base = os.path.join(tempfile.gettempdir(), "jarvis_scan_test")

    os.makedirs(os.path.join(base, "pkg"), exist_ok=True)

    with open(os.path.join(base, "a.py"), "w", encoding="utf-8") as f:

        f.write("x = 1\n")

    with open(os.path.join(base, "pkg", "b.py"), "w", encoding="utf-8") as f:

        f.write("y = 2\n")

    with open(os.path.join(base, "pyproject.toml"), "w", encoding="utf-8") as f:

        f.write("")

    try:

        scan = scan_project(Path(base))

        lang_map = dict(scan["langs"])

        assert lang_map.get("Python") == 2

        assert "pyproject.toml" in scan["manifests"]

        assert isinstance(scan["tree"], list)

    finally:

        import shutil

        shutil.rmtree(base, ignore_errors=True)





def test_init_project_instructions_legacy_jarvis_md_blocks():

    """检测到 legacy JARVIS.md 时不自动生成 AGENTS.md，只提示手动改名（自建目录，不用 tmp_path）。"""

    import os
    import tempfile

    from src.project_init import init_project_instructions



    base = os.path.join(tempfile.gettempdir(), "jarvis_init_test_c")

    os.makedirs(base, exist_ok=True)

    legacy = Path(base, "JARVIS.md")

    legacy.write_text("# 旧版项目指令", encoding="utf-8")

    try:

        msg = init_project_instructions(Path(base))

        assert "JARVIS.md" in msg

        assert not Path(base, "AGENTS.md").exists()

        assert legacy.read_text(encoding="utf-8") == "# 旧版项目指令"

    finally:

        import shutil

        shutil.rmtree(base, ignore_errors=True)





def test_init_project_creates_dotdir_skills_layout():

    """ADR-0016: init 直接创建 .jarvis/skills/，项目根不再产生顶层 skills/（自建目录，不用 tmp_path）。"""

    import json
    import os
    import shutil
    import tempfile
    import uuid



    base = os.path.join(tempfile.gettempdir(), "jarvis_init_dotdir_" + uuid.uuid4().hex[:8])

    os.makedirs(base)

    try:

        created, _skipped, _messages, _errors = init_project(Path(base), engine_root=Path(base))

        resolved_dot = Path(base).resolve() / ".jarvis" / "skills"

        assert resolved_dot.is_dir()

        assert any(str(resolved_dot) in c for c in created), f"created={created}"

        assert not (Path(base) / "skills").exists(), "顶层 skills/ 不再创建"

        data = json.loads((Path(base) / "jarvis.json").read_text(encoding="utf-8"))

        assert data["skills"] == [".jarvis/skills/"]

    finally:

        shutil.rmtree(base, ignore_errors=True)







def test_jarvis_json_template_has_proxy_review_defaults():

    """#20/#121 P3: 模板 proxy.review 默认块——enabled=True（默认开裁决）、model 空串、timeout_s 30、retries 3。"""

    from src.project_init import JARVIS_JSON_TEMPLATE



    assert JARVIS_JSON_TEMPLATE["proxy"]["review"] == {

        "enabled": True,

        "model": "",

        "timeout_s": 30,

        "retries": 3,

    }


def _tree_lines(report: str, header: str) -> list[str]:
    """取 report 中 header 之后、下一 section 头/空行之前的树行。"""
    lines = report.splitlines()
    out: list[str] = []
    for i, line in enumerate(lines):
        if line == header:
            out = lines[i + 1:]
            break
    else:
        return []
    res: list[str] = []
    for line in out:
        if not line.strip() or line.endswith("：") or line.startswith("已生成") or line.startswith("已备份") or line.startswith("错误"):
            break
        res.append(line)
    return res


def test_init_report_renders_nested_tree_no_flat_duplicates():
    """#205: init 报告的创建/跳过区是嵌套目录树——Inbox/Reports 缩进于 vault/ 之下，
    父子目录不再连排重复；重跑幂等且不覆盖用户文档（自建目录，不用 tmp_path）。"""
    import os
    import shutil
    import tempfile
    import uuid

    from src.project_init import format_init_report, init_project

    base = os.path.join(tempfile.gettempdir(), "jarvis_report_tree_" + uuid.uuid4().hex[:8])
    os.makedirs(base)
    root = Path(base)
    try:
        created, skipped, messages, _ = init_project(root, engine_root=root)
        report = format_init_report(root, created, skipped, messages)
        tree = _tree_lines(report, "已创建结构：")
        # 无重复行（旧版父子目录各排一行）
        assert len(tree) == len(set(tree)), f"重复行：{[line for line in tree if tree.count(line) > 1]}"
        # 无旧式「  + <绝对路径>」条目
        assert not any(line.lstrip().startswith(("+ ", "· ")) for line in tree)
        assert not any(str(root) in line for line in tree), "树应为相对路径"
        # 目录标记 + Inbox/Reports 层级清晰（缩进于 vault/ 下，不连排在根级）
        assert "vault/" in tree
        assert "schedules/" in tree
        assert ".jarvis/" in tree and "  skills/" in tree, "隐式父目录 .jarvis/ 必须随 .jarvis/skills 一起渲染"
        assert "  Inbox/" in tree and "  Reports/" in tree
        assert "Inbox/" not in tree and "Reports/" not in tree
        # 目录树与实际创建目录一致
        assert (root / "vault" / "Inbox").is_dir() and (root / "vault" / "Reports").is_dir()
        # 幂等重跑：跳过区同样是树，不连排重复；且用户文档不被覆盖
        user_doc = root / "vault" / "README.md"
        user_doc.write_text("# 用户自定义知识库", encoding="utf-8")
        created2, skipped2, messages2, _ = init_project(root, engine_root=root)
        report2 = format_init_report(root, created2, skipped2, messages2)
        tree2 = _tree_lines(report2, "已跳过（已存在）：")
        assert len(tree2) == len(set(tree2)), f"重复行：{[line for line in tree2 if tree2.count(line) > 1]}"
        assert "vault/" in tree2 and "  Inbox/" in tree2 and "  Reports/" in tree2
        assert user_doc.read_text(encoding="utf-8") == "# 用户自定义知识库"
    finally:
        shutil.rmtree(base, ignore_errors=True)
