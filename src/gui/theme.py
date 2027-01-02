"""明暗主题 + 持久化（工单 10；用户全局 %APPDATA%\\Jarvis\\gui.json）。

taste-skill（app-screens.md）驱动的 token 化 QSS 层：
- 暗 = true-black-flat（亮度分层抬升，色彩只落数据；导航靠标签亮度，主按钮=反相药丸），
  按 JARVIS 冷调（监视器近黑底）+ 天空蓝 HUD 面改色（accent 只在数据/激活态出现）；
- 明 = framed-sheet（着色 L 框 + 白卡片），共享同一天空蓝色系（明侧取更深一档保对比）。
- 所有组件（对话气泡/工具行/审批卡片/输入/徽章/占位/补全弹层）用 objectName 选择器
  收敛到本层，杜绝散落的内联 hex；切主题 = 换整表 QSS，零重建，全量跟随。
"""
from __future__ import annotations

import json
import re
import weakref
from pathlib import Path
from string import Template

from PySide6.QtGui import QFont

THEMES = ("dark", "light", "tokyo-night", "nord", "gruvbox", "dracula", "catppuccin")
DEFAULT = "dark"

# ---------------------------------------------------------------- 字体缩放（#265 内核）
# 钳位区间 [0.8, 2.0]（VS Code 式缩放；#266 交互层只经 clamp_scale 入口改值）。
SCALE_MIN = 0.8
SCALE_MAX = 2.0
DEFAULT_SCALE = 1.0

# QSS 模板里的字号声明（`font-size: NNpx`）；出口正则乘系数用，_QSS 模板零改动。
_FONT_SIZE_RE = re.compile(r"font-size: (\d+)px")

# ---------------------------------------------------------------- token 表
# 键即 QSS 模板里的 $占位。色值来自 taste-skill library/app.json 两风格
# （true-black-flat / framed-sheet），按 JARVIS 面（冷底 + 天空蓝）微调；
# 两主题共享同一 accent 色系（暗侧亮、明侧深）保证「一个产品一张脸」。
#
# #320 语义角色 token（规范 docs/specs/2026-12-29-semantic-visual-system.md §5.2，
# 值逐字取表勿改；机器可读契约 docs/specs/semantic_roles.json gui_token_values）：
# - agent=代理身份（≠accent：语义独立，Primer fg.link/fg.accent 先例；6/7 主题同值属巧合）
# - user=用户身份 / tool=工具调用身份 / path=路径与文件
# - ok 收敛为遗留别名（D4）：工具成功符号一律用 positive，ok 不得新增消费点。
#
# #322 对比度验证修订（WCAG 红线：状态/身份文字 ≥4.5:1、muted/faint ≥3:1，规范 §7；
# 计算与依据见 docs/specs/2026-12-29-semantic-visual-validation.md）：
# - dracula.tool #6272a4→#f1fa8c（规范备选；主选仅 3.03:1 且与 faint 同值冲突）
# - gruvbox.agent #458588→#7fb4b7（同色相提亮；原 3.88:1，D3 bright_* 代偿先例）
# - nord.path #b48ead→#c19cb9（同色相提亮；原 4.41:1 擦边）
# - tokyo-night.faint #565f89→#636c94（同色相提亮；原 2.76:1 < 3.0 红线）
# - gruvbox.negative #cc241c→#fb4934（官方 bright_red；原 3.00:1）
# 以上偏离 semantic_roles.json（#321 契约快照保持原值不改）的逐项理由记录在验证报告。
TOKENS: dict[str, dict] = {
    "dark": {
        "ground": "#0c0d0f",      # 冷近黑（监视器/代理温度）
        "surface": "#15171a",     # 卡片/白片（亮度步进）
        "raised": "#202329",      # 嵌套面板/审批卡
        "deep": "#0a0b0c",        # 预览/原值框（比底再深一档）
        "active": "#1b1e24",      # 导航选中/悬停（亮度步）
        "border": "#2a2d33",
        "rule": "#1c1f24",
        "control": "#3a3f47",
        "text": "#e8e8e8",        # 柔和（长会话）；测试契约子串
        "muted": "#b4b4b4",
        "faint": "#8a8f98",
        "accent": "#4cb3f0",      # 天空蓝 HUD（JARVIS 面；只落数据/激活）
        "positive": "#4fc386",
        "negative": "#e5566f",
        "warning": "#e5a93b",
        "ok": "#6fbf8f",         # 遗留别名（D4 收敛）：成功符号用 positive
        "agent": "#4cb3f0",      # 代理身份（§5.2）
        "user": "#56c1d3",       # 用户身份
        "tool": "#45c2ae",       # 工具调用身份
        "path": "#a78bfa",       # 路径/文件
        "user_bg": "#16232e",    # 冷蓝步进（「你」气泡）
        "ai_bg": "#15171a",       # （= surface，「代理」气泡）
        "primary_bg": "#e8e8e8",  # 反相主按钮（move）
        "primary_ink": "#0c0d0f",
        "primary_hover": "#d5d5d5",
        "neg_soft": "#2c1a20",
        "radius": "8",
        "radius_ctrl": "6",
    },
    "light": {
        "ground": "#f6f8f9",      # 着色冷调 L 框（framed-sheet chrome）
        "surface": "#ffffff",     # 白片/卡片
        "raised": "#f4f6f8",
        "deep": "#eef1f4",
        "active": "#e7ebee",
        "border": "#e3e6ea",
        "rule": "#eef0f3",
        "control": "#c9ccd1",
        "text": "#1a1a1a",        # 测试契约子串
        "muted": "#5d5f60",
        "faint": "#6b6b6b",
        "accent": "#2f6f9f",      # 天空蓝（明侧深一档保 3:1 白底对比）
        "positive": "#1e7b4f",
        "negative": "#c4242a",
        "warning": "#92400e",
        "ok": "#2e7d5b",
        "agent": "#2f6f9f",      # 深一档保对比（§7 light 规则）
        "user": "#0e7490",
        "tool": "#0f766e",
        "path": "#6f42c1",
        "user_bg": "#e8f0f6",
        "ai_bg": "#ffffff",
        "primary_bg": "#1a1a1a",  # 近黑主按钮（move 的明侧）
        "primary_ink": "#ffffff",
        "primary_hover": "#333333",
        "neg_soft": "#fdecee",
        "radius": "8",
        "radius_ctrl": "6",
    },

    "tokyo-night": {
        "ground": "#1a1b26",
        "surface": "#24283b",
        "raised": "#292e42",
        "deep": "#16161e",
        "active": "#2a2f46",
        "border": "#3b4261",
        "rule": "#2c3046",
        "control": "#414868",
        "text": "#c0caf5",
        "muted": "#a9b1d6",
        "faint": "#636c94",      # #322：同色相提亮（原 #565f89 对 ground 2.76:1 <3.0 红线→3.34:1）
        "accent": "#7aa2f7",
        "positive": "#9ece6c",
        "negative": "#f7768e",
        "warning": "#e0af68",
        "ok": "#4fd6be",
        "agent": "#7aa2f7",      # 原生 palette：blue / cyan / teal / magenta
        "user": "#7dcfff",
        "tool": "#73daca",
        "path": "#bb9af7",
        "user_bg": "#28345e",
        "ai_bg": "#24283b",
        "primary_bg": "#c0caf5",
        "primary_ink": "#1a1b26",
        "primary_hover": "#a9b1d6",
        "neg_soft": "#3a2540",
        "radius": "8",
        "radius_ctrl": "6",
    },
    "nord": {
        "ground": "#2e3440",
        "surface": "#3b4252",
        "raised": "#434c5e",
        "deep": "#22262e",
        "active": "#3f4756",
        "border": "#4c566a",
        "rule": "#3a4150",
        "control": "#5b6579",
        "text": "#d8dee9",
        "muted": "#a4b1c0",
        "faint": "#7b8899",
        "accent": "#7dcfff",
        "positive": "#a7d78a",
        "negative": "#bf616a",
        "warning": "#d8a657",
        "ok": "#87c7c1",
        "agent": "#81a1c1",      # 原生 frost 族（D3：亮度阶梯，身份靠结构）
        "user": "#88c0d0",
        "tool": "#8fbcbb",
        "path": "#c19cb9",       # #322：同色相提亮（原 #b48ead 对 ground 4.41:1 擦边→5.19:1；JSON 偏离见验证报告）
        "user_bg": "#353f52",
        "ai_bg": "#3b4252",
        "primary_bg": "#d8dee9",
        "primary_ink": "#2e3440",
        "primary_hover": "#bcbebf",
        "neg_soft": "#3d2f33",
        "radius": "8",
        "radius_ctrl": "6",
    },
    "gruvbox": {
        "ground": "#1d2021",
        "surface": "#282828",
        "raised": "#32302f",
        "deep": "#131415",
        "active": "#2f3232",
        "border": "#3c3836",
        "rule": "#323030",
        "control": "#504945",
        "text": "#ebdbb4",
        "muted": "#d5c4a5",
        "faint": "#7c6f64",
        "accent": "#458588",
        "positive": "#98971a",
        "negative": "#fb4934",   # #322：官方 bright_red（原 #cc241c 对 ground 仅 3.00:1→4.77:1）
        "warning": "#d79921",
        "ok": "#8ec07c",
        "agent": "#7fb4b7",      # #322：同色相提亮（原 #458588 对 ground 3.88:1→7.12:1；D3 bright_* 代偿先例；与 accent 分叉，JSON 偏离见验证报告）
        "user": "#83a598",
        "tool": "#8ec07c",
        "path": "#d3869b",
        "user_bg": "#243134",
        "ai_bg": "#282828",
        "primary_bg": "#ebdbb4",
        "primary_ink": "#1d2021",
        "primary_hover": "#d5c4a5",
        "neg_soft": "#3a2020",
        "radius": "8",
        "radius_ctrl": "6",
    },
    "dracula": {
        "ground": "#282a36",
        "surface": "#343743",
        "raised": "#44475a",
        "deep": "#21222c",
        "active": "#40435a",
        "border": "#4a4d66",
        "rule": "#3a3c4e",
        "control": "#565a75",
        "text": "#f8f8f2",
        "muted": "#a6abd0",
        "faint": "#6272a4",
        "accent": "#bd93f9",
        "positive": "#50fa7b",
        "negative": "#ff5555",
        "warning": "#ffb86c",
        "ok": "#8be9fd",
        "agent": "#bd93f9",      # 原 palette 无蓝/teal（D3）：紫=身份槽、cyan=user
        "user": "#8be9fd",
        "tool": "#f1fa8c",       # #322 裁决：取规范备选（主选 #6272a4 对 ground 仅 3.03:1 且与 faint 同值；JSON 偏离见验证报告）
        "path": "#ff79c6",
        "user_bg": "#363a54",
        "ai_bg": "#343743",
        "primary_bg": "#f8f8f2",
        "primary_ink": "#282a36",
        "primary_hover": "#d6d6c8",
        "neg_soft": "#3f2630",
        "radius": "8",
        "radius_ctrl": "6",
    },
    "catppuccin": {
        "ground": "#1e1e2e",
        "surface": "#313244",
        "raised": "#45475a",
        "deep": "#181825",
        "active": "#3b3b4f",
        "border": "#585b70",
        "rule": "#2c2c3d",
        "control": "#6c6f8a",
        "text": "#cdd6f4",
        "muted": "#a6adc8",
        "faint": "#6c7086",
        "accent": "#89b4fa",
        "positive": "#a6e3a1",
        "negative": "#f38ba8",
        "warning": "#fab387",
        "ok": "#94e2d5",
        "agent": "#89b4fa",      # 原生 Mocha：blue / sky / teal / mauve
        "user": "#89dceb",
        "tool": "#94e2d5",       # D4 陷阱：与 ok 同值——成功符号必须用 positive
        "path": "#cba6f7",
        "user_bg": "#2a2b45",
        "ai_bg": "#313244",
        "primary_bg": "#cdd6f4",
        "primary_ink": "#1e1e2e",
        "primary_hover": "#b9c2ec",
        "neg_soft": "#3a2733",
        "radius": "8",
        "radius_ctrl": "6",
    },
}

# ---------------------------------------------------------------- QSS 模板
# 用 string.Template（$占位）避免 CSS 花括号转义。组件 = objectName 选择器。
_QSS = Template(r"""
QWidget {
    color: $text;
    background-color: $ground;
    font-family: "Segoe UI", "Inter", system-ui, sans-serif;
}
QMainWindow { background-color: $ground; }

/* ---- 文本：默认透明底（气泡/卡片各自 objectName 覆盖背景）---- */
QLabel { background: transparent; }
QLabel#title-sessions { color: $text; font-size: 14px; font-weight: bold; }
QPlainTextEdit#status-bar { color: $muted; font-size: 12px; padding: 2px; background: transparent; border: none; }
QLabel#badge-mode { color: $muted; font-size: 13px; font-weight: bold; background-color: $raised; border: 1px solid $border; border-radius: 9px; padding: 2px 10px; }
QLabel#badge-running { color: $warning; font-size: 12px; font-weight: bold; }
QWidget#queue-strip { background-color: $control; border: 1px solid $border; border-radius: 6px; padding: 2px; }
QLabel#queue-chip { color: $text; font-size: 12px; }
QLabel#queue-hint { color: $warning; font-size: 11px; }
QPushButton#btn-ghost { color: $muted; background-color: transparent; border: 1px solid $border; border-radius: 4px; padding: 1px 8px; font-size: 11px; }
QPushButton#btn-ghost:hover { background-color: $active; }
QLabel#hint-note { color: $faint; font-size: 11px; }
QLabel#report-label { color: $text; font-size: 12px; }

/* ---- 对话气泡 ---- */
QLabel#bub-user { background-color: $user_bg; color: $text; border-radius: 8px; padding: 6px; }
QLabel#bub-ai { background-color: $ai_bg; color: $text; border-radius: 8px; padding: 6px; }
QLabel#line-sub { color: $warning; font-size: 12px; }
/* #320：工具行缺省色 = tool 身份 token（原 ok 遗留，D4 收敛）；
   摘要行内部拆色（✓/✗/名/args/输出）走内联 token HTML（md_render #304 同法）。 */
QLabel#tool-line { color: $tool; font-size: 12px; }
QLabel#tool-line[err="true"] { color: $negative; }
QLabel#tool-detail { color: $muted; font-size: 12px; }
QLabel#thinking-body { color: $faint; font-size: 11px; }
QLabel#pane-placeholder { color: $faint; font-size: 13px; }
QFrame#thinking-box { background: transparent; }

/* ---- 会话导航（亮度分层，选中=亮度步 + 标签变亮）---- */
QListWidget { background-color: $ground; border: none; outline: 0; }
QListWidget::item { color: $muted; padding: 5px 8px; border-radius: 8px; margin: 1px 4px; }
QListWidget::item:hover { background-color: $active; color: $text; }
QListWidget::item:selected { background-color: $active; color: $text; font-weight: 500; }

/* 项目→会话树（工单 04）：与导航同一套表面语言 */
QTreeWidget { background-color: $ground; border: none; outline: 0; }
QTreeWidget::item { color: $muted; padding: 4px 6px; border-radius: 6px; margin: 1px 3px; }
QTreeWidget::item:hover { background-color: $active; color: $text; }
QTreeWidget::item:selected { background-color: $active; color: $text; font-weight: 500; }
QTreeWidget#session-list::item { color: $text; }

/* ---- 补全弹层（浮层：白片 + 1px 边）---- */
QListWidget#completion-popup {
    background-color: $surface; border: 1px solid $border; border-radius: $radius_ctrl px;
}
QListWidget#completion-popup::item { color: $text; padding: 4px 8px; border-radius: $radius_ctrl px; }
QListWidget#completion-popup::item:selected { background-color: $active; color: $text; }

/* ---- 按钮：缺省=幽灵；#btn-primary=反相（move）；#btn-danger=负色描边 ---- */
QPushButton {
    color: $text; background-color: transparent; border: 1px solid $control;
    border-radius: $radius_ctrl px; padding: 4px 12px; font-size: 13px;
}
QPushButton:hover { background-color: $active; }
QPushButton:disabled { color: $faint; background-color: transparent; }
QPushButton#btn-primary {
    color: $primary_ink; background-color: $primary_bg; border: none; font-weight: bold;
}
QPushButton#btn-primary:hover { background-color: $primary_hover; }
QPushButton#btn-primary:disabled { background-color: $control; color: $faint; }
QPushButton#btn-danger { color: $negative; border: 1px solid $negative; }
QPushButton#btn-danger:hover { background-color: $neg_soft; }
QPushButton#btn-danger:disabled { color: $faint; border: 1px solid $rule; background-color: transparent; }
QPushButton#back-pill {
    color: $ground; background-color: $accent; border: none; border-radius: 17px;
    font-size: 16px; font-weight: bold;
}
QPushButton#up-pill {
    color: $ground; background-color: $accent; border: none; border-radius: 17px;
    font-size: 16px; font-weight: bold;
}

QPushButton#side-pill {
    color: $warning; background-color: transparent; border: 1px solid $warning;
    border-radius: 11px; font-size: 11px; font-weight: bold; padding: 1px 10px;
}
QPushButton#side-pill:hover { background-color: $active; }

QPushButton#tool-toggle, QPushButton#thinking-toggle {
    color: $accent; background-color: transparent; border: 1px solid $control;
    border-radius: $radius_ctrl px; font-size: 11px; padding: 1px 6px;
}
QPushButton#tool-toggle:hover, QPushButton#thinking-toggle:hover { background-color: $active; }

/* ---- 输入 / 编辑器 / 预览 ---- */
QLineEdit, QPlainTextEdit {
    color: $text; background-color: $surface; border: 1px solid $control;
    border-radius: $radius_ctrl px; padding: 4px;
}
QPlainTextEdit#card-preview, QPlainTextEdit#card-orig {
    background-color: $deep; color: $muted; border: 1px solid $rule;
}

/* ---- 审批卡片（工单 04）---- */
QFrame#approval-card {
    background-color: $raised; border: 1px solid $border; border-radius: 8px;
}
QLabel#card-head { color: $warning; font-size: 14px; font-weight: bold; }
QLabel#card-label { color: $muted; }
QLabel#card-note { color: $faint; font-size: 11px; }
QLabel#card-key { color: $faint; font-size: 12px; }
QLabel#card-done { color: $positive; font-weight: bold; }
QLabel#card-deny { color: $negative; font-weight: bold; }

/* Q5: approval card buttons compact so all 5 fit in one row */
QFrame#approval-card QPushButton { padding: 2px 6px; font-size: 12px; }

/* ---- #400 目标卡片 + 续跑提示行 ---- */
QFrame#goal-card {
    background-color: $raised; border: 1px solid $border; border-radius: 8px;
}
QLabel#goal-status { color: $warning; font-size: 12px; font-weight: bold; }
QLabel#goal-objective { color: $text; font-size: 12px; }
QLabel#goal-progress { color: $muted; font-size: 11px; }
QLabel#goal-note { color: $faint; font-size: 11px; }
QLabel#goal-hint { color: $faint; font-size: 11px; }
QFrame#goal-card QPushButton {
    color: $muted; background-color: transparent; border: 1px solid $border;
    border-radius: 4px; padding: 1px 8px; font-size: 11px;
}
QFrame#goal-card QPushButton:hover { background-color: $active; }
QFrame#goal-card QPushButton#goal-clear { color: $negative; border: 1px solid $negative; }
QFrame#goal-card QPushButton#goal-clear:hover { background-color: $neg_soft; }
QLineEdit#goal-edit-input {
    background-color: $ground; color: $text; border: 1px solid $border;
    border-radius: 4px; padding: 2px 6px; font-size: 12px;
}

/* ---- 图片附件条 ---- */
QLabel#image-thumb { border: 1px solid $control; border-radius: 6px; background: $surface; }
QPushButton#img-remove { color: $faint; background: transparent; border: none; font-size: 11px; }

/* ---- 滚动区 / 菜单栏 / 状态栏 ---- */
QScrollArea { background-color: $ground; border: none; }
QMenuBar { background-color: $ground; color: $text; }
QMenuBar::item { background: transparent; padding: 4px 8px; }
QMenuBar::item:selected { background-color: $active; }
QStatusBar { background-color: $ground; color: $muted; }

/* ---- 弹窗 / 提示 ---- */
QDialog { background-color: $ground; }
QMessageBox { background-color: $surface; }
QMenu { background-color: $surface; color: $text; border: 1px solid $border; }
QMenu::item { padding: 4px 20px; }
QMenu::item:selected { background-color: $active; color: $text; }
QMenu::separator { height: 1px; background-color: $rule; margin: 3px 8px; }
QToolTip {
    background-color: $raised; color: $text; border: 1px solid $border;
    padding: 4px; font-size: 12px;
}

/* ---- 滚动条（两向，圆 thumb）---- */
QScrollBar:vertical { background: $ground; width: 12px; margin: 0; }
QScrollBar::handle:vertical { background: $control; min-height: 24px; border-radius: 6px; margin: 2px; }
QScrollBar::handle:vertical:hover { background: $muted; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: $ground; }
QScrollBar::up-arrow:vertical, QScrollBar::down-arrow:vertical { background: $control; width: 10px; height: 10px; }
QScrollBar:horizontal { background: $ground; height: 12px; margin: 0; }
QScrollBar::handle:horizontal { background: $control; min-width: 24px; border-radius: 6px; margin: 2px; }
QScrollBar::handle:horizontal:hover { background: $muted; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background: $ground; }

/* 兼容遗留选择器（无 widget 再设 #hint，保留无害） */
QLabel#hint { color: $muted; }
/* ---- 审批卡片左右对比 diff（codex 式 side-by-side）---- */
QFrame#diff-view { background: transparent; }
QLabel#diff-head { color: $faint; font-size: 11px; }
QPlainTextEdit#diff-pane { background-color: $deep; color: $text; border: 1px solid $rule; }
""")


def gui_home() -> Path:
    import os

    env = os.environ.get("JARVIS_GUI_HOME")
    if env:
        return Path(env)
    appdata = os.environ.get("APPDATA") or os.path.expanduser("~")
    return Path(appdata) / "Jarvis"


def theme_path(home: Path | None = None) -> Path:
    return (home or gui_home()) / "gui.json"


def _read_gui_json(p: Path) -> dict:
    """读 gui.json（缺失/损坏/非 dict → {}）。

    save_theme / save_font_scale 共用：两键同文件互不覆盖（#265 起 font_scale
    与 theme 共存一文件，整写会互相抹掉对方的键）。"""
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def clamp_scale(value) -> float:
    """字体缩放系数钳位纯函数：clamp 到 [SCALE_MIN, SCALE_MAX]。

    非数值（None/str/bool 之外的非法类型、NaN）回落 DEFAULT_SCALE；
    数值越界钳到边界（0.5 → 0.8；2.5 → 2.0）。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return DEFAULT_SCALE
    if v != v:  # NaN
        return DEFAULT_SCALE
    return max(SCALE_MIN, min(SCALE_MAX, v))


def _scaled_px(n: int, scale: float) -> int:
    """n × scale 四舍五入取整（half-up；QSS 出口 / scaled_px / 内联字号统一口径）。"""
    return int(n * scale + 0.5)


def load_font_scale(home: Path | None = None) -> float:
    """读持久化字体缩放系数；旧文件无 font_scale 键 / 文件缺失 / 损坏 → 1.0。"""
    p = theme_path(home)
    if not p.exists():
        return DEFAULT_SCALE
    return clamp_scale(_read_gui_json(p).get("font_scale", DEFAULT_SCALE))


def save_font_scale(scale: float, home: Path | None = None) -> Path:
    """字体缩放系数落盘（与 theme 同文件 gui.json；钳位后写，合并保留其他键）。"""
    p = theme_path(home)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = _read_gui_json(p)
    data["font_scale"] = clamp_scale(scale)
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return p


def load_theme(home: Path | None = None) -> str:
    p = theme_path(home)
    if not p.exists():
        return DEFAULT
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        v = str(data.get("theme", DEFAULT))
        return v if v in THEMES else DEFAULT
    except (json.JSONDecodeError, OSError):
        return DEFAULT


def save_theme(theme: str, home: Path | None = None) -> Path:
    if theme not in THEMES:
        raise ValueError(f"unknown theme: {theme!r}")
    p = theme_path(home)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = _read_gui_json(p)  # 合并写：保留 font_scale 等共存键（#265）
    data["theme"] = theme
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return p


def tokens(name: str) -> dict:
    """某主题的命名 token（组件构造期读色用；缺省回落 dark）。"""
    return TOKENS[name if name in TOKENS else DEFAULT]


def stylesheet(theme: str, scale: float = DEFAULT_SCALE) -> str:
    """主题 QSS；scale != 1.0 时出口正则乘系数（`font-size: NNpx` → 缩放取整）。

    scale=1.0（缺省）逐字节返回模板原样输出——零回归保证（#265 验收）。
    _QSS 模板本身零改动；scale 经 clamp_scale 钳位。"""
    t = TOKENS[theme if theme in TOKENS else DEFAULT]
    css = _QSS.safe_substitute(t)
    s = clamp_scale(scale)
    if s == 1.0:
        return css
    return _FONT_SIZE_RE.sub(
        lambda m: f"font-size: {_scaled_px(int(m.group(1)), s)}px", css
    )


def scaled_px(n: int, scale: float | None = None) -> int:
    """内联字号（px）缩放收口：n × scale 取整；scale=None → 当前已应用系数。

    调用点：pane._detail_html（工具详情 12px）/ main_window 徽标内联字号。"""
    s = _applied_scale if scale is None else clamp_scale(scale)
    return _scaled_px(n, s)


_applied: str = DEFAULT
_applied_scale: float = DEFAULT_SCALE

# app 级字体缩放（#268）：base 字体按 app 实例缓存（WeakKeyDictionary，首apply 捕获）——
# 幂等不叠乘；scale=1.0 → setFont(base) 等值短路零副作用（#265 零回归契约）。
_base_fonts: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _apply_app_font(app) -> None:
    """app font = base × 当前系数（在 setStyleSheet 之前调用）。

    QSS 规则未声明 font-size 的元素（输入框/对话气泡/树列表/菜单）回落 app font——
    此桥让缩放内核覆盖到它们。qtbase 语义：setFont 单独只更新顶层 widget
    （ApplicationFontChange 通用 widget 不处理），随后的 setStyleSheet 重放触发全局
    re-polish，子 widget 按 app font 重新解析字体（offscreen 探针实证）。
    QSS 显式 font-size 元素仍取 QSS 缩放值（style engine 优先级压过继承），分工不变。"""
    base = _base_fonts.get(app)
    if base is None:
        base = QFont(app.font())
        _base_fonts[app] = base
    f = QFont(base)
    if base.pixelSize() > 0:  # pixel-font 平台（部分 Linux 配置）按 px 缩放
        f.setPixelSize(_scaled_px(base.pixelSize(), _applied_scale))
    else:
        f.setPointSizeF(base.pointSizeF() * _applied_scale)
    app.setFont(f)


def apply_theme(app, theme: str, scale: float | None = None) -> None:
    """整表重放 QSS（零重建）。scale=None 保持当前系数（切主题不重置缩放）。

    #268：setStyleSheet 前先收口 app font = base × 系数——重放触发全局 re-polish，
    QSS 无显式字号元素随 app font 缩放（输入框/气泡/树列表/菜单一次全覆盖）。"""
    global _applied, _applied_scale
    _applied = theme if theme in THEMES else DEFAULT
    if scale is not None:
        _applied_scale = clamp_scale(scale)
    _apply_app_font(app)
    app.setStyleSheet(stylesheet(_applied, _applied_scale))


def applied_theme() -> str:
    """最近一次 apply_theme 的主题（组件构造期取色源）。"""
    return _applied


def current_scale() -> float:
    """最近一次 apply_theme 的字体缩放系数（内联字号 / mono_font 构造期取数源）。"""
    return _applied_scale


def current_tokens() -> dict:
    return tokens(_applied)


def toggle_theme(home: Path | None = None) -> str:
    """循环切到下一个主题（THEMES 顺序，catppuccin 之后回到 dark）并持久化。"""
    cur = load_theme(home)
    idx = THEMES.index(cur) if cur in THEMES else 0
    nxt = THEMES[(idx + 1) % len(THEMES)]
    save_theme(nxt, home)
    return nxt
