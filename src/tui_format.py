"""TUI 消息/审批格式化（Rich markup + Markdown，CLI+TUI 共用纯函数）。"""
from __future__ import annotations

from pathlib import Path

from rich.markdown import Markdown
from rich.markup import escape
from rich.theme import Theme

from src.commands import ToolInvocation

TOOL_PREVIEW_MAX_LINES = 10
PERMISSION_DIFF_MAX_LINES = 30
DEFAULT_TUI_THEME = "textual-dark"
LEGACY_BAD_THEMES = frozenset({"ansi-light"})

# #305: TUI Markdown 语义配色主题（push 单点 = JarvisApp.on_mount，见 tui.py；不得 per-write push/pop）。
# 硬约束（tui-ux14 先例）：命名色 only——禁裸 truecolor hex（部分终端画空）、禁 rich
# color-markup 字符串注入（Textual 8.2.8 MarkupError）；Theme 值经 rich Style.parse 解析，命名色安全。
# 键表 = rich Markdown 经 console.get_style 消费的 markdown.* 语义键（rich/markdown.py 源码穷举）；
# paragraph/item 留默认（整段/整项上色过重）；code_block 走 code_theme=monokai pygments（已彩色）。
# D2 结论（行内代码，选候选 a）：rich 行内代码语义键是 markdown.code（markdown-it tag=code，
# 非 code_inline——issue 键清单穷举时漏此键，DeepWiki 键表 + 社区先例佐证）；覆盖 rich 默认
# "bold cyan on black" → 亮黄 on grey15 底色 chip，与青族标题/链接形成「代码=黄族」可辨识分层。
# 候选 a 优势：render_markdown 签名与全部消费点零改动（主题在渲染期经 app.console 解析，
# ai_stream_renderable 的裸 Markdown 同享）；候选 b（inline_code_lexer pygments）需改所有构造点
# 且 python lexer 套任意行内代码观感差，弃用。
# 链接键注意（rich 15.0.0 源码实证）：hyperlinks=True（默认）时链接标签的实际生效键是
# markdown.link_url（+ link meta），markdown.link 仅 hyperlinks=False 回落路径用（标签渲染成
# 「label (url)」文本）——两键同取 cyan+下划线，保证验收「链接 cyan+下划线」在默认路径成立。
#
# #337 内容层级增强（#334 方向决策）：用户真机反馈「仅能看出来标题级别的文本变色了」——
# 强化非标题元素可感知性。全部走 markdown.* 语义键（零渲染对象层改动、消费点零改动）；
# 命名色+属性 only（§4.1-1），零新增色相（仅既有结构青族/品红族内部重组）。
# 机制前提（rich 15.0.0 源码实证）：Theme(inherit=True) 以 DEFAULT_STYLES 为底座、按键覆盖——
# 未覆盖键回落 rich 内置默认（bullet=bold 无色 / number=cyan 无 bold / table.border=cyan /
# table.header=cyan+bold=False）；rich 内置默认本身即「标题属性梯度 + 列表标记着色」范式，
# 本增强与之一脉相承（先例：opencode TUI markdownListItem/markdownListEnumeration 独立 token、
# issue #15141 标题分级修复、PR #64009 表格边框主题化）。
JARVIS_MARKDOWN_THEME = Theme(
    {
        "markdown.h1": "bold bright_magenta",
        "markdown.h2": "bold magenta",
        # #337：h3–h6 字重梯度层级——终端无法变字号，以 bold→常规→dim 作层级通道
        # （rich 内置默认同思路：h3 bold→h4 italic→h5 常规→h6 dim；CJK 假斜体观感差，
        # 不取 italic 中档）：h3 bold cyan → h4 cyan → h5 dim cyan → h6 dim。
        "markdown.h3": "bold cyan",
        "markdown.h4": "cyan",
        "markdown.h5": "dim cyan",
        "markdown.h6": "dim",
        "markdown.link": "bold cyan underline",
        "markdown.link_url": "bold cyan underline",
        "markdown.block_quote": "dim italic",
        "markdown.hr": "dim",
        "markdown.kbd": "bold green",
        "markdown.code": "bold bright_yellow on grey15",
        # #337：列表标记 = 结构青族 + bold 双通道。现状（继承 rich 默认）：bullet=bold
        # 无色、number=cyan 无 bold——单通道感知弱；统一后「•」/「1.」字重+色相双有，
        # 与 h3/链接同读作「结构青族」（标记字形+位置与链接下划线结构性区分）。
        "markdown.item.bullet": "bold cyan",
        "markdown.item.number": "bold cyan",
        # #337：表头 bold cyan——#305 D3 的「bold」实际剥掉了 rich 默认 cyan（默认
        # bold=False），弱于 rich 默认；恢复 cyan 与边框同族（markdown.table.border
        # rich 默认即 cyan，此处显式声明防上游默认漂移）。表头底色 = 用户敏感项，
        # 不实施（待拍板项见 PR）。
        "markdown.table.header": "bold cyan",
        "markdown.table.border": "cyan",
    }
)


def _truncate_with_note(text: str, max_lines: int) -> tuple[str, str | None]:
    """truncate_lines 内核（#319）：返回（保留正文, 截断注|None）。

    工具行语义分层需要把截断注单独归 dim（muted），而正文保持默认前景；
    truncate_lines 的纯文本消费点（permission_preview 等 markup=False 通道）
    继续拿拼接好的整串，行为不变。
    """
    if not text:
        return "", None
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text, None
    note = f"…（共 {len(lines)} 行，已截断）"
    return "\n".join(lines[:max_lines]), note


def truncate_lines(text: str, max_lines: int = TOOL_PREVIEW_MAX_LINES) -> str:
    """截断为多行预览（≤ max_lines）。"""
    body, note = _truncate_with_note(text, max_lines)
    return f"{body}\n{note}" if note else body


def render_markdown(text: str) -> Markdown:
    """Rich Markdown 渲染对象（供 RichLog.write 使用）。"""
    return Markdown(text or "")


def system_message_markup(text: str, *, info: bool = False) -> str:
    """系统/启动提示（#319/D2 分层）。

    info=True → 状态通知行（goal 续跑标签、「正在执行/撤回…」、操作结果横幅）：
    **bold 默认前景、无色相**（D2：ANSI-16 色相预算已让给 agent/user/tool，
    info 不独立上色）；缺省 → 纯回显/提示（启动引导、命令回显）：muted dim。
    """
    return f"[bold]{text}[/bold]" if info else f"[dim]{text}[/dim]"


def path_markup(path: str) -> str:
    """path 角色（#319/§4.2）：magenta 路径提取点。

    只用于**已知受控的提取点**（审批 Modal 路径标签等结构化字段，§10#319④）；
    禁止对 escape 后的自由文本正则上色。先 escape 再包裹（崩溃.txt 硬约束）。
    """
    return f"[magenta]{escape(path)}[/magenta]"


def user_message_markup(text: str) -> str:
    """用户消息：左侧 cyan 竖线 + 标题「你」（RichLog markup，不用 Panel）。"""
    body = text.replace("\n", "\n  ")
    return f"[bold cyan]▌[/bold cyan] [bold]你[/bold]\n  {body}\n"


def ai_message_header_markup(mode: str | None = None) -> str:
    """AI 消息标题行；mode 传入时追加 [Act]/[Plan] 标注。"""
    base = "[bold blue]▌[/bold blue] [bold]JARVIS[/bold]"
    if mode == "plan":
        return f"{base} [yellow][Plan][/yellow]"
    if mode == "act":
        return f"{base} [blue][Act][/blue]"
    return base


def ai_typing_markup() -> str:
    return "[dim italic]▌ JARVIS 正在思考…[/dim italic]"


SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
BLOCK_SPINNER_FRAMES = ("■", "⬝")
SPINNER_TEXT = "思考中..."


def spinner_line(frame_index: int, *, animations: bool = True, style: str = "braille") -> str:
    """spinner 一行的 markup：帧轮播；animations=False 降级静态 ⋯。

    #322：warning 不是合法 rich 样式名（渲染期被静默丢弃 → spinner 恒无彩），
    契约 warning 角色 = yellow（semantic_roles.json roles[warning].tui_style）。
    """
    if not animations:
        return f"[yellow]⋯[/yellow] {SPINNER_TEXT}"
    frames = BLOCK_SPINNER_FRAMES if style == "blocks" else SPINNER_FRAMES
    frame = frames[frame_index % len(frames)]
    return f"[yellow]{frame}[/yellow] {SPINNER_TEXT}"


def ai_stream_renderable(body: str):
    """流式 AI 回答：标题 + 增量 Markdown（供 Static/RichLog 渲染）。"""
    from rich.console import Group
    from rich.text import Text

    header = Text.from_markup(ai_message_header_markup())
    content = body if body else "…"
    return Group(header, Markdown(content))


class AiStreamThrottler:
    """节流 Rich 重绘，避免每个 token 触发全量 Markdown 排版。"""

    def __init__(self, interval: float = 0.12):
        self.interval = interval
        self.buffer = ""
        self._last_refresh = 0.0

    def reset(self) -> None:
        self.buffer = ""
        self._last_refresh = 0.0

    def append(self, delta: str) -> None:
        self.buffer += delta

    def due(self) -> bool:
        import time

        if not self.buffer:
            return False
        now = time.monotonic()
        return now - self._last_refresh >= self.interval

    def mark_refreshed(self) -> None:
        import time

        self._last_refresh = time.monotonic()


def format_tool_call(
    name: str,
    args: str,
    *,
    error: bool = False,
    output: str | None = None,
    indent: int = 0,
    detail: bool = False,
) -> str:
    """格式化工具调用行 + 可选结果预览（Rich markup 字符串）。

    detail=True 时末尾追加一行「＋ 详情（点击展开/收起）」标记行
    （TUI CopyableRichLog 点击该行展开完整参数/输出，对标 codex/opencode）。

    #319 语义分层（spec 2026-12-29-semantic-visual-system §4.2/§10③）：
    状态符号（✓green/✗red，§6 符号+色成对）→ 工具名（bright_cyan）→
    args/output（默认前景）→ 截断注/标记行（dim）；旧「整行 dim」废除
    （#319 根因：muted 不得覆盖重要内容）。签名与返回形态不变。
    """
    prefix = "  " * indent
    # 参数/输出是用户不可信文本：先 escape，避免 [ ' = 序列被 Rich markup
    # 解析（崩溃.txt：Label/Static/RichLog 把 pandas 式命令渲染炸掉）。
    tag = "[red]✗[/red]" if error else "[green]✓[/green]"
    header = f"{prefix}{tag} [bright_cyan]{escape(name)}[/bright_cyan]({escape(args[:80])})"
    result = header
    if output:
        body, note = _truncate_with_note(str(output).replace("\r\n", "\n"), TOOL_PREVIEW_MAX_LINES)
        indented = "\n".join(f"{prefix}  {escape(line)}" for line in body.splitlines())
        result = f"{header}\n{indented}"
        if note:
            # #319：截断注归 dim（muted），正文默认前景
            result = f"{result}\n{prefix}  [dim]{note}[/dim]"
    if detail:
        result = f"{result}\n{prefix}[dim italic]＋ 详情（点击展开/收起）[/dim italic]"
    return result


TOOL_DETAIL_ARG_CAP = 500
TOOL_DETAIL_OUT_CAP_LINES = 200
REASONING_DISPLAY_CAP_LINES = 30


def tool_detail_block(
    name: str,
    args: str,
    *,
    error: bool = False,
    output: str | None = None,
    indent: int = 0,
    arg_cap: int = TOOL_DETAIL_ARG_CAP,
    out_cap_lines: int = TOOL_DETAIL_OUT_CAP_LINES,
) -> str:
    """展开态工具调用详情块：完整参数（超 cap 截断）+ 完整输出（超行数截断）
    + 末尾「＋ 收起（点击收起）」标记行。供 CopyableRichLog 点击展开时重写。

    #319 语义分层同 format_tool_call：符号（✓green/✗red）→ 工具名
    （bright_cyan）→ 参数/输出正文（默认前景）→ 截断注/标记行（dim）。
    """
    prefix = "  " * indent
    tag = "[red]✗[/red]" if error else "[green]✓[/green]"
    lines = [f"{prefix}{tag} [bright_cyan]{escape(name)}[/bright_cyan]"]
    full_args = args or ""
    if len(full_args) > arg_cap:
        shown = full_args[:arg_cap]
        lines.append(
            f"{prefix}  参数: {escape(shown)}[dim]…（截断，共 {len(full_args)} 字符）[/dim]"
        )
    else:
        lines.append(f"{prefix}  参数: {escape(full_args)}")
    if output:
        out_text = str(output).replace("\r\n", "\n")
        body, note = _truncate_with_note(out_text, max_lines=out_cap_lines)
        indented = "\n".join(f"{prefix}  {escape(line)}" for line in body.splitlines())
        lines.append(f"{prefix}  输出:")
        lines.append(indented if indented else f"{prefix}  [dim]（空）[/dim]")
        if note:
            # #319：截断注归 dim（muted），正文默认前景
            lines.append(f"{prefix}  [dim]{note}[/dim]")
    lines.append(f"{prefix}[dim italic]＋ 收起（点击收起）[/dim italic]")
    return "\n".join(lines)


def reasoning_block_markup(text: str, *, cap: int = REASONING_DISPLAY_CAP_LINES) -> str:
    """Agent 思考（reasoning）内容块：💭 标题 + 两空格缩进淡色斜体正文。

    总是展开（无折叠）；超 cap 行截断并标注总行数。全部文本先 escape。
    """
    header = "[dim italic]💭 思考[/dim italic]"
    body_lines = (text or "").splitlines()
    if not body_lines:
        return header
    if len(body_lines) > cap:
        kept = body_lines[:cap]
        suffix = f"\n  [dim italic]…（共 {len(body_lines)} 行，已截断）[/dim italic]"
    else:
        kept = body_lines
        suffix = ""
    body = "\n".join(f"  [dim italic]{escape(line)}[/dim italic]" for line in kept)
    return f"{header}\n{body}{suffix}"


def tool_detail_worth_expanding(
    name: str,
    args: str,
    *,
    error: bool = False,
    output: str | None = None,
) -> bool:
    """判断一次工具调用是否值得显示「＋ 详情（点击展开/收起）」标记行。

    失败调用 / 有非空输出 / 参数较长（>80 字符，预览态截断会丢信息）→ 值得展开；
    否则折叠为普通单行调用（避免满屏标记噪音，对标 codex/opencode 的克制展示）。
    """
    if error:
        return True
    if output and str(output).strip():
        return True
    return len(args or "") > 80


def resolve_virtual_path(path: str, *, vault_path: Path | None, workspace_root: Path) -> Path | None:
    """把 /vault/ /workspace/ 虚拟路径解析为本地 Path。"""
    norm = path.replace("\\", "/")
    if norm.startswith("/vault/"):
        if vault_path is None:
            return None
        return vault_path / norm[len("/vault/") :].lstrip("/")
    if norm.startswith("/workspace/"):
        return workspace_root / norm[len("/workspace/") :].lstrip("/")
    if norm.startswith("/memories/"):
        return None
    p = Path(path)
    return p if p.is_absolute() and p.exists() else None


def read_local_file_text(local: Path | None) -> str | None:
    if local is None or not local.is_file():
        return None
    try:
        return local.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def proposed_file_content(inv: ToolInvocation, before: str | None) -> str:
    """根据工具参数推断写入/编辑后的文件内容。"""
    args = inv.args or {}
    if inv.name == "write_file":
        return str(args.get("content") or args.get("text") or "")
    if inv.name == "edit_file":
        old = str(args.get("old_string") or args.get("old_text") or "")
        new = str(args.get("new_string") or args.get("new_text") or args.get("replacement") or "")
        base = before if before is not None else ""
        if old and old in base:
            return base.replace(old, new, 1)
        if args.get("content") or args.get("text"):
            return str(args.get("content") or args.get("text"))
        return base
    if inv.name == "delete":
        return ""
    return ""


def format_file_diff(
    before: str | None,
    after: str,
    *,
    path: str,
    max_lines: int = PERMISSION_DIFF_MAX_LINES,
) -> str:
    """新建文件摘要或 unified diff 预览。"""
    import difflib

    if before is None:
        header = f"新建文件: {path}\n\n"
        body = after if after else "（空文件）"
        return header + truncate_lines(body, max_lines=max_lines)

    before_lines = before.splitlines(keepends=True)
    after_lines = after.splitlines(keepends=True)
    if after and not after_lines:
        after_lines = [""]

    diff_lines = list(
        difflib.unified_diff(
            before_lines,
            after_lines,
            fromfile=f"{path} (当前)",
            tofile=f"{path} (修改后)",
            lineterm="",
        )
    )
    if not diff_lines:
        return f"文件: {path}\n（内容无变化）"
    return truncate_lines("\n".join(diff_lines), max_lines=max_lines)


def permission_preview(
    inv: ToolInvocation, *, vault_path: Path | None = None, workspace_root: Path | None = None
) -> str:
    """权限 Modal 中间区预览：execute 显示命令，write/edit 显示 diff。"""
    args = inv.args or {}
    if inv.name == "execute":
        cmd = inv.path or str(args.get("command", args.get("cmd", "")))
        # 长命令按字符截断（`python -c "..."` 可能少行但极长，终端换行后溢出 modal）
        if len(cmd) > 500:
            cmd = cmd[:497] + "..."
        return truncate_lines(cmd, max_lines=20)

    if inv.name in ("write_file", "edit_file", "delete"):
        path = inv.path or str(args.get("file_path") or args.get("path") or "")
        before: str | None = None
        if path and vault_path and workspace_root:
            local = resolve_virtual_path(path, vault_path=vault_path, workspace_root=workspace_root)
            before = read_local_file_text(local)

        if inv.name == "delete":
            if before is not None:
                header = f"将删除: {path}\n\n"
                return header + truncate_lines(before, max_lines=PERMISSION_DIFF_MAX_LINES)
            return f"将删除: {path or '（未指定路径）'}"

        after = proposed_file_content(inv, before)
        if inv.name == "write_file" and before is None:
            return format_file_diff(None, after, path=path or "（未指定路径）")
        if before is not None:
            return format_file_diff(before, after, path=path or "（未指定路径）")
        return format_file_diff(None, after, path=path or "（未指定路径）")

    lines = [f"{k}: {str(v)[:120]}" for k, v in args.items()]
    return "\n".join(lines) if lines else "（无参数）"


def format_todos_panel(todos: list[dict] | None) -> str:
    """TUI 任务列表面板（write_todos / state.todos）。

    #319/§6：○/◐/●(+strike) 承载 pending/进行中/完成（符号自足，色盲/单色
    终端不丢语义）；#319 补 failed 态 ✗（error 族 red，符号+色成对）。
    content 为模型生成文本：先 escape 再入 markup（崩溃.txt 硬约束）。
    """
    if not todos:
        return ""
    lines = ["[bold dim]Tasks[/bold dim]"]
    icons = {"pending": "○", "in_progress": "◐", "completed": "●", "failed": "✗"}
    for item in todos:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "pending")
        icon = icons.get(status, "○")
        content = escape(str(item.get("content") or "").strip())
        if not content:
            continue
        if status == "completed":
            lines.append(f"  [strike dim]{icon} {content}[/strike dim]")
        elif status == "in_progress":
            lines.append(f"  [bold]{icon} {content}[/bold]")
        elif status == "failed":
            lines.append(f"  [red]{icon} {content}[/red]")
        else:
            lines.append(f"  {icon} {content}")
    return "\n".join(lines) if len(lines) > 1 else ""


# 兼容旧引用
def user_message_panel(text: str) -> str:
    return user_message_markup(text)


def ai_message_panel(text: str) -> Markdown:
    return render_markdown(text)
