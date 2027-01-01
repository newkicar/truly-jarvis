"""项目根与安装目录解析（OpenCode 式：运行目录即 workspace）。"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

JARVIS_JSON = "jarvis.json"
# 0.1.x 遗留布局：checkpoints/ 直接放项目根；下版本起统一进 .jarvis/（迁移见 migrate_project_dotdir）
CHECKPOINTS_DIR = ".jarvis/checkpoints"


def resolve_checkpoint_db(project_root: Path, db_name: str = "checkpoints.sqlite") -> Path:
    """解析 checkpoint 数据库路径（固定到 checkpoints/ 子目录，不可配置）。"""
    path = project_root / CHECKPOINTS_DIR / db_name
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


# #216: 不得被 git 跟踪的 JARVIS 运行时产物（单一真源）。
# ensure_gitignore 幂等补进项目 .gitignore；time_travel.tracked_runtime_files
# 负责「已被跟踪」兜底。不忽略整个 .jarvis/（.jarvis/skills 可能要版本化）；
# 规则按默认运行时布局（checkpoint_db 固定 .jarvis/checkpoints/checkpoints.sqlite
# 不可配置；memory_dir 缺省 .jarvis/memory；legacy 项目级 memory/ 走一次性迁移）。
JARVIS_GITIGNORE_RULES: tuple[str, ...] = (
    ".env",
    ".jarvis/checkpoints/",
    ".jarvis/memory/",
    "memory/",
)
JARVIS_GITIGNORE_MARKER = "# JARVIS 运行时排除（由 JARVIS 自动补充，勿删）"


def _norm_gitignore_rule(rule: str) -> str:
    """规则等价归一：去尾 /（git 语义：无尾 / 的 pattern 同样匹配目录）。"""
    return rule.strip().rstrip("/")


def runtime_ignore_rules(root: Path) -> tuple[str, ...]:
    """#216: 本项目运行时排除规则 = 基础规则 + 自定义 memory_dir（落在项目根内时）。

    memory_dir 直读 jarvis.json（与 config.py L493 同哨兵语义，不 import config
    避免反向依赖）："memory"/""/None = 缺省 .jarvis/memory（基础规则已含，不加）；
    相对 → 以项目根解析；绝对 → 原样（expandvars）；仅当解析后落在项目根内才
    追加规则（根外 = 全局目录，无需忽略）；缺文件 / 解析失败 → 仅基础规则。
    """
    rules = list(JARVIS_GITIGNORE_RULES)
    try:
        data = json.loads((root / JARVIS_JSON).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return tuple(rules)
    raw = data.get("memory_dir", "memory") if isinstance(data, dict) else "memory"
    if raw in ("memory", "", None):
        return tuple(rules)
    try:
        candidate = Path(os.path.expandvars(str(raw)))
        if not candidate.is_absolute():
            candidate = root / candidate
        rel = candidate.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return tuple(rules)
    if rel.parts:
        extra = rel.as_posix().rstrip("/") + "/"
        base_norm = {_norm_gitignore_rule(r) for r in JARVIS_GITIGNORE_RULES}
        if _norm_gitignore_rule(extra) not in base_norm:
            rules.append(extra)
    return tuple(rules)


def _git_ignored_targets(root: Path, targets: list[str]) -> set[str] | None:
    """#398: git check-ignore 实证哪些目标路径 git 本就会忽略（完整 gitignore 语义）.

    --no-index 批量经 --stdin 查询（不查 index、不要求路径存在；读工作树
    .gitignore，未提交/未跟踪也生效）。返回 None = git 不可用 / 非 git 仓库 /
    执行失败（调用方回落前缀包含）；返回 set = 被判忽略的 targets 子集
    （rc=1「全部未忽略」是有效回答 → 空集；rc=128 等 = fatal → None）。
    防御性解析：stdout 按 isinstance bytes 解码（测试 mock 可能返回 str stdout，
    CI 实证 test_time_travel_git_error 的 _FakeGit 全局替换 subprocess.run）；
    意外 SubprocessError（mock 触发 raise 等）同样 → None 降级。
    """
    if not targets:
        return set()
    try:
        proc = subprocess.run(
            ["git", "check-ignore", "--no-index", "--stdin"],
            input="\n".join(targets).encode("utf-8"),
            cwd=str(root),
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode == 1:
        return set()
    if proc.returncode != 0:
        return None
    raw = proc.stdout
    text = (
        raw.decode("utf-8", "replace")
        if isinstance(raw, (bytes, bytearray))
        else str(raw or "")
    )
    return {line for line in text.splitlines() if line}


def _shadows_negation(rule: str, existing_lines: list[str]) -> bool:
    """#398: 追加目录规则 `rule` 是否会吞掉已有反选规则（git：父目录被排除 → 反选失效）.

    字符串级尽力判定（不解析通配/锚定等完整 gitignore 语义）：对每条反选行（! 前缀）
    取「反选指向的目录」——去 !、去前导 **/；含 / 取最后一段 / 前的部分，无 / 视为
    任意层级可匹配该名——等于 rule 目录或是其子目录即判 shadow（保守不追加）。
    仅目录规则（尾 /）可能吞反选；文件规则（如 .env）不适用。
    """
    if not rule.endswith("/"):
        return False
    rule_dir = _norm_gitignore_rule(rule)
    for line in existing_lines:
        s = line.strip()
        if not s.startswith("!"):
            continue
        p = s[1:].strip()
        if p.startswith("**/"):
            p = p[3:]
        if not p:
            continue
        d = p.rsplit("/", 1)[0] if "/" in p else p
        if d == rule_dir or d.startswith(rule_dir + "/"):
            return True
    return False


def _covered_by_prefix(rule_norm: str, have: set[str]) -> bool:
    """#398 兜底（git 不可用时）：精确相等或已有规则是规则目录的父级前缀.

    如 `.jarvis` 覆盖 `.jarvis/checkpoints`。不解析通配/negation/锚定（手写
    gitignore 语义易漏，见 #398），只覆盖「目录规则包含」这一最常见情形；
    判不准时宁多追加（冗余规则无害，漏规则才留运行时产物可被跟踪的洞）。
    """
    for e in have:
        if e == rule_norm or rule_norm.startswith(e + "/"):
            return True
    return False


def _select_added_rules(
    root: Path, rules: tuple[str, ...], existing: list[str], have: set[str]
) -> list[str]:
    """#398: 筛出本次应追加的规则（精确去重 → negation shadow 防护 → 覆盖判定）.

    覆盖判定：git 实证（_git_ignored_targets 非 None）优先；None（git 不可用 /
    非 git 仓库）回落目录前缀包含。会吞已有反选规则的目录规则一律不追加（AC2）。
    """
    pending = [
        (r, _norm_gitignore_rule(r))
        for r in rules
        if _norm_gitignore_rule(r) not in have
    ]
    if not pending:
        return []
    ignored = _git_ignored_targets(root, [rn for _, rn in pending])
    added: list[str] = []
    for r, rn in pending:
        if _shadows_negation(r, existing):
            continue
        covered = rn in ignored if ignored is not None else _covered_by_prefix(rn, have)
        if not covered:
            added.append(r)
    return added


def ensure_gitignore(root: Path, rules: tuple[str, ...] | None = None) -> list[str]:
    """#216/#398: 幂等补充 JARVIS 运行时排除规则到项目 .gitignore。

    绝不覆盖用户已有规则；重跑零写入。返回本次追加的规则行（空 = 已全部就位）。
    已被 git 跟踪的运行时产物补 ignore 不生效（须 git rm --cached），由
    time_travel 的 tracked 预检拦截并给出手动处置指引。
    rules 缺省 = runtime_ignore_rules(root)（基础 + 自定义 memory_dir）。

    #398: 覆盖判定识别包含——规则已被现有规则语义覆盖（如 `.jarvis/` 覆盖
    `.jarvis/checkpoints/`）不重复追加；会吞掉已有反选规则（! 前缀）的目录
    规则也不追加（筛选逻辑见 _select_added_rules）。
    """
    if rules is None:
        rules = runtime_ignore_rules(root)
    gitignore = root / ".gitignore"
    existing = (
        gitignore.read_text(encoding="utf-8").splitlines() if gitignore.is_file() else []
    )
    have = {
        _norm_gitignore_rule(line)
        for line in existing
        if line.strip() and not line.lstrip().startswith("#")
    }
    added = _select_added_rules(root, rules, existing, have)
    if not added:
        return []
    if gitignore.is_file():
        base = gitignore.read_text(encoding="utf-8")
        prefix = base if base.endswith("\n") or not base else base + "\n"
    else:
        prefix = ""
    blk: list[str] = []
    if JARVIS_GITIGNORE_MARKER not in "\n".join(existing):
        blk.append(JARVIS_GITIGNORE_MARKER)
    blk.extend(added)
    gitignore.write_text(prefix + "\n".join(blk) + "\n", encoding="utf-8")
    return added


ENV_PROJECT_ROOT = "JARVIS_PROJECT_ROOT"
ENV_JARVIS_HOME = "JARVIS_HOME"
ENV_AGENTS_HOME = "AGENTS_HOME"
DEFAULT_USER_HOME = ".jarvis"


def install_root() -> Path:
    """JARVIS 引擎安装目录（含 src/、内置 skills/）。"""
    # Frozen Nuitka onedir: the exe directory is the install root (skills/ ships
    # next to the exe, flat layout, see packaging/build_gui.ps1); the build-time
    # __file__ points at the source tree on the build machine and must not be used.
    if getattr(sys, "frozen", False):
        return Path(sys.argv[0]).resolve().parent
    return Path(__file__).resolve().parent.parent


def _migrate_user_home() -> Path:
    """~/.javis/ → ~/.jarvis/ 自动迁移（旧版用户无感升级）。"""
    old_home = Path.home() / ".javis"
    new_home = Path.home() / DEFAULT_USER_HOME
    if old_home.is_dir() and not new_home.is_dir():
        old_home.rename(new_home)
    return new_home


def discover_project_root(start: Path | None = None) -> Path:
    """从 start（默认 cwd）向上查找 jarvis.json；找不到则返回 start/cwd。

    环境变量 JARVIS_PROJECT_ROOT 可强制指定。
    """
    override = os.environ.get(ENV_PROJECT_ROOT, "").strip()
    if override:
        return Path(override).expanduser().resolve()

    current = (start or Path.cwd()).resolve()
    for directory in (current, *current.parents):
        if (directory / JARVIS_JSON).is_file():
            return directory
    return current


_runtime_project_root: Path | None = None


def set_runtime_project_root(root: Path) -> None:
    """启动时由 load_config / main 设置当前会话项目根。"""
    global _runtime_project_root
    _runtime_project_root = Path(root).resolve()


def get_project_root() -> Path:
    """当前会话项目根；未设置时 discover。"""
    if _runtime_project_root is not None:
        return _runtime_project_root
    return discover_project_root()


def resolve_jarvis_json(project_root: Path | None = None) -> Path:
    root = (project_root or discover_project_root()).resolve()
    candidate = root / JARVIS_JSON
    if candidate.is_file():
        return candidate
    # 仅当未显式指定 project_root 时 fallback（即 cwd 发现模式）
    if project_root is None:
        install_candidate = install_root() / JARVIS_JSON
        if install_candidate.is_file():
            return install_candidate
    return candidate


def resolve_env_file(project_root: Path | None = None) -> Path:
    """解析 .env：项目根优先，否则安装目录。"""
    root = (project_root or discover_project_root()).resolve()
    for candidate in (root / ".env", install_root() / ".env"):
        if candidate.is_file():
            return candidate
    return root / ".env"


def user_home() -> Path:
    """用户全局目录（默认 ~/.jarvis，可用 JARVIS_HOME 覆盖）。"""
    override = os.environ.get(ENV_JARVIS_HOME, "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return _migrate_user_home()


def agents_home() -> Path:
    """共享 agent 用户目录（默认 ~/.agents，AGENTS_HOME 可覆盖；对齐 codex 个人 skill 根）。

    只读语义：本函数仅解析路径，绝不 mkdir / 迁移 / seeding（ensure_user_home 不触碰）。
    """
    override = os.environ.get(ENV_AGENTS_HOME, "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / ".agents"


def ensure_user_home() -> Path:
    """确保用户全局目录存在（全局 jarvis.json 默认配置）。"""
    import json as _json

    from src.config import GLOBAL_DEFAULTS

    home = user_home()
    home.mkdir(parents=True, exist_ok=True)
    (home / "skills").mkdir(parents=True, exist_ok=True)

    global_cfg = home / JARVIS_JSON
    if not global_cfg.is_file():
        global_cfg.write_text(
            _json.dumps(GLOBAL_DEFAULTS, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    from src.skill_paths import seed_builtin_skills
    seed_builtin_skills()

    return home


def resolve_user_jarvis_json() -> Path:
    """用户全局 jarvis.json 路径（~/.jarvis/jarvis.json）。"""
    return user_home() / JARVIS_JSON


INSTRUCTIONS_FILENAME = "AGENTS.md"
# 旧版本 /init 生成的指令文件名；加载器作为回落（AGENTS.md 缺失/为空时读取），/init 不自动生成
LEGACY_INSTRUCTIONS_FILENAME = "JARVIS.md"

# #345 第三步：指令文件单文件体积护栏（jarvis.json instructions.max_kb 可覆盖）。
# 超限截断注入 + 显式标记 + 启动告警；AGENTS.md 文件本身不改（内容由用户维护）。
INSTRUCTIONS_DEFAULT_MAX_KB = 32

logger = logging.getLogger(__name__)


def _read_instructions_raw(base_dir: Path) -> tuple[Path, str] | None:
    """一级指令文件发现（AGENTS.md 优先、legacy JARVIS.md 回落）→ (路径, 正文)；无 → None。"""
    for name in (INSTRUCTIONS_FILENAME, LEGACY_INSTRUCTIONS_FILENAME):
        f = base_dir / name
        if f.is_file():
            text = f.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                return f, text
    return None


def apply_instructions_cap(
    f: Path,
    text: str,
    max_kb: int = INSTRUCTIONS_DEFAULT_MAX_KB,
    *,
    warn: bool = True,
) -> str:
    """#345 第三步：单文件体积护栏。超过 max_kb → UTF-8 边界截断 + 显式标记；未超原样返回。

    标记写明三要素：已截断、原文件路径、read_file 读全文方式；
    截断时发启动告警（logging.warning）；计量场景传 warn=False 防重复告警。
    """
    max_bytes = max(1, int(max_kb)) * 1024
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    truncated = encoded[:max_bytes].decode("utf-8", errors="ignore")
    if warn:
        logger.warning(
            "指令文件超过体积护栏，注入已截断: %s（原 %d 字节 > 上限 %dKB）；"
            "建议拆分内容或调整 jarvis.json 的 instructions.max_kb",
            f,
            len(encoded),
            max_kb,
        )
    return (
        truncated
        + f"\n\n[⚠ 截断提示：以上内容来自 {f}（原 {len(encoded)} 字节），"
        + f"超过 {max_kb}KB 护栏已截断。读全文请用 read_file: {f}"
        + "（确需全文参与上下文可调大 jarvis.json 的 instructions.max_kb）]"
    )


def instructions_injected_chars(base_dir: Path, max_kb: int = INSTRUCTIONS_DEFAULT_MAX_KB) -> int:
    """该级指令文件实际注入的正文字符数（含截断标记）；无文件 → 0。计量用（#345 第一步共用）。"""
    found = _read_instructions_raw(base_dir)
    if found is None:
        return 0
    f, text = found
    return len(apply_instructions_cap(f, text, max_kb, warn=False))


def _read_instructions_level(
    base_dir: Path,
    label: str,
    max_kb: int = INSTRUCTIONS_DEFAULT_MAX_KB,
) -> str | None:
    """读一级指令文件：AGENTS.md 优先，legacy JARVIS.md 回落；该级不存在或全空返回 None。

    #345 第三步：全局 / 项目两级各自独立套用体积护栏（超限截断 + 标记）。
    """
    found = _read_instructions_raw(base_dir)
    if found is None:
        return None
    f, text = found
    text = apply_instructions_cap(f, text, max_kb)
    return f"### {label}（{f}）\n{text}"


def load_project_instructions(
    project_root: Path | None = None,
    max_kb: int = INSTRUCTIONS_DEFAULT_MAX_KB,
) -> str:
    """发现并读取项目指令文件（AGENTS.md 分层：全局 + 项目级，对齐业界约定）。

    - 全局：~/.jarvis/AGENTS.md（用户跨项目约定）
    - 项目级：{project_root}/AGENTS.md（本项目技术约定）
    - 每级 AGENTS.md 优先；旧版 legacy JARVIS.md 作回落（该级 AGENTS.md 缺失/为空时读取）
    - #345 第三步：每级单文件体积护栏 max_kb（缺省 32，Config.instructions_max_kb 传入），
      超限截断 + 显式标记（不修改文件本身）

    两级都可选；都存在则拼接（全局在前）。文件缺失返回空串。
    build_agent 启动时调用一次（会话中途编辑文件需重启生效）。
    """
    sections: list[str] = []
    global_section = _read_instructions_level(user_home(), "全局用户约定", max_kb)
    if global_section:
        sections.append(global_section)
    root = (project_root or get_project_root()).resolve()
    project_section = _read_instructions_level(root, "本项目约定", max_kb)
    if project_section:
        sections.append(project_section)
    return "\n\n".join(sections)


DOTDIR = ".jarvis"


def _merge_session_jsons(old_bytes: bytes, new_bytes: bytes) -> bytes | None:
    """两份 sessions.json 字节 → 合并后的 UTF-8 编码；不可并（非 JSON / 非 dict）返回 None。"""
    import json

    try:
        old = json.loads(old_bytes.decode("utf-8"))
        new = json.loads(new_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(old, dict) or not isinstance(new, dict):
        return None
    merged = dict(old)  # 源独有键保留
    merged.update(new)  # 冲突键目标（.jarvis/ 侧）胜
    return json.dumps(merged, ensure_ascii=False, indent=2).encode("utf-8")


def migrate_project_dotdir(config) -> list[str]:  # noqa: C901
    """一次性把遗留的项目级状态文件迁移进 {project_root}/.jarvis/（幂等，绝不覆盖异构目标）。

    - 遗留 checkpoints/（整目录或逐文件）→ .jarvis/checkpoints/
    - 遗留 sessions.json → .jarvis/sessions.json（相同→删源；两边 dict→union 合并后删源；否则留源 warn）
    - 遗留 skills/（整目录 move）→ .jarvis/skills/（同名冲突 .jarvis/ 侧优先，源侧同名内容删除，无备份）；
      jarvis.json 的 skills 条目以 "skills" 开头者改写为 .jarvis/skills 前缀；项目根 == 安装根（开发模式）跳过
    返回人类可读 note 列表（调用方打印、不阻塞）；全新项目无遗留 → []。
    源与目标同名文件字节相同 = 视为已迁移（保留源，下版本清理）。
    """
    root = Path(config.project_root).resolve()
    notes: list[str] = []

    # ---- checkpoints/ 目录 ----
    old_cp = root / "checkpoints"
    new_cp = root / DOTDIR / "checkpoints"
    if old_cp.is_dir():
        if not new_cp.exists():
            new_cp.parent.mkdir(parents=True, exist_ok=True)
            old_cp.rename(new_cp)
            notes.append(f"checkpoints/ 已迁移 → {new_cp.relative_to(root)}")
        else:
            for f in sorted(old_cp.iterdir()):
                dst = new_cp / f.name
                if not f.is_file():
                    continue
                if dst.exists():
                    if dst.read_bytes() == f.read_bytes():
                        continue  # 相同 = 已迁移，跳过（保留源）
                    notes.append(f"checkpoints/{f.name} 两边内容不同，目标未动，请人工合并（源保留）")
                else:
                    f.rename(dst)
                    notes.append(f"checkpoints/{f.name} 已迁移 → {new_cp.relative_to(root)}/{f.name}")
            try:
                old_cp.rmdir()  # 源清空才删；有残留（同字节跳过/冲突保留）则留下
            except OSError:
                pass

    # ---- sessions.json ----
    old_sj = root / "sessions.json"
    new_sj = root / DOTDIR / "sessions.json"
    if old_sj.is_file():
        if not new_sj.exists():
            new_sj.parent.mkdir(parents=True, exist_ok=True)
            old_sj.rename(new_sj)
            notes.append(f"sessions.json 已迁移 → {new_sj.relative_to(root)}")
        else:
            old_bytes = old_sj.read_bytes()
            new_bytes = new_sj.read_bytes()
            if old_bytes == new_bytes:
                old_sj.unlink()
                notes.append("sessions.json 与 .jarvis/ 副本相同，源已删除")
            else:
                merged = _merge_session_jsons(old_bytes, new_bytes)
                if merged is not None:
                    new_sj.write_bytes(merged)
                    old_sj.unlink()
                    notes.append("sessions.json 已并入 .jarvis/（冲突键以 .jarvis/ 为准，源已删除）")
                else:
                    notes.append("sessions.json 两边不可自动合并，目标未动，请人工处理（源保留）")

    # ---- skills/ → .jarvis/skills/（ADR-0016：整目录 move；同名冲突 .jarvis/ 侧优先，源侧同名内容删除，无备份）----
    if root != install_root().resolve():
        import json
        import shutil

        old_sk = root / "skills"
        new_sk = root / DOTDIR / "skills"
        if old_sk.is_dir():
            if new_sk.is_file():
                notes.append(".jarvis/skills 是文件而非目录，请人工处理（源 skills/ 保留）")
            elif not new_sk.exists():
                new_sk.parent.mkdir(parents=True, exist_ok=True)
                old_sk.rename(new_sk)
                notes.append(f"skills/ 已迁移 → {new_sk.relative_to(root)}（整目录 move）")
            else:
                for entry in sorted(old_sk.iterdir()):
                    dst = new_sk / entry.name
                    if dst.exists() or dst.is_symlink():
                        # 目标优先：源侧同名内容永久删除（用户约定，无备份）
                        if entry.is_dir() and not entry.is_symlink():
                            shutil.rmtree(entry)
                        else:
                            entry.unlink()
                        notes.append(f".jarvis/skills/{entry.name} 已存在，目标优先，旧 skills/{entry.name} 已移除")
                    else:
                        entry.rename(dst)
                try:
                    old_sk.rmdir()  # 源清空才删；有残留（rename 失败）则保留
                except OSError:
                    pass

        # jarvis.json skills 条目改写（与目录 move 相互独立：JSON 缺失/损坏不影响目录 move）
        json_path = root / JARVIS_JSON
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            skills_list = data.get("skills")
            if isinstance(skills_list, list):
                changed = 0
                rewritten = []
                for item in skills_list:
                    if not isinstance(item, str):
                        rewritten.append(item)
                        continue
                    norm = item.strip().strip("/").casefold()
                    if norm == "skills":
                        rewritten.append(".jarvis/skills")
                        changed += 1
                    elif norm.startswith("skills/"):
                        suffix = item.strip().strip("/")[len("skills/"):]
                        rewritten.append(f".jarvis/skills/{suffix}")
                        changed += 1
                    else:
                        rewritten.append(item)
                if changed:
                    data["skills"] = rewritten
                    json_path.write_text(
                        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                    )
                    notes.append(f"jarvis.json skills 条目已改写 → .jarvis/skills（{changed} 条）")

    return notes
