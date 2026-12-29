# -*- coding: utf-8 -*-
"""#332 项目树 ●/✗ 任务完成标记语义染色单测。

覆盖面（验证策略 = 逻辑为主，见 tree_delegate.py 模块 docstring）：
  1. 纯函数：mark_span / validate_mark / mark_color / mark_x（色映射、定位、省略守卫、
     role 滞后防御）；
  2. 接线：refresh_tree 三处拼接点（项目尾 / 活动叶前缀后 / 非活动叶首字符）写 MARK_ROLE，
     span 与真实文本字形一致（validate_mark 全 True）；无标记不写 role；
  3. 绘制机制：delegate 覆盖绘制产生语义色像素（offscreen 豆腐容忍——只断「该行带出现
     positive/negative 色像素」，不断精确 x 坐标）、切主题跟随、坏 span 防御不崩不染。

已知环境限制（诚实记录）：offscreen 平台 QFontDatabase 为空（零字体），文本一律渲染成
等宽豆腐块——像素级原点对齐无法在此环境验证（.scratch/evidence-issue-332/diag_*.py 实证），
真机视觉 QA 留人工；本文件断言语义色机制与数据接线，不对齐真实字形。

纪律：offscreen Qt；自建目录（gui_fakes 纪律，勿用 tmp_path/tempfile，WinError 5 中毒）。
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path  # noqa: E402

import pytest  # noqa: E402
from PySide6.QtCore import QRect, Qt  # noqa: E402
from PySide6.QtGui import QFont, QFontMetrics, QPixmap  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QTreeWidget,
    QTreeWidgetItem,
)

from src.gui import theme  # noqa: E402
from src.gui.events import UiBridge  # noqa: E402
from src.gui.main_window import _PROJ_ROLE, _TID_ROLE, MainWindow  # noqa: E402
from src.gui.runtime import GuiPresenter  # noqa: E402
from src.gui.runtime_registry import normalize_root_key  # noqa: E402
from src.gui.tree_delegate import (  # noqa: E402
    MARK_ROLE,
    TreeMarkDelegate,
    mark_color,
    mark_span,
    mark_x,
    validate_mark,
)
from tests.test_gui_presenter import _fake_runtime  # noqa: E402
from tests.test_gui_project_tree import FakeWorkspace  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app
    # 复位全局主题态（模块级；不泄漏进其他测试文件）
    theme.apply_theme(app, "dark", 1.0)


# ---------------------------------------------------------------- 1. 纯函数


def test_mark_span_shapes():
    """三处拼接点的 span 计算：字形下标 → (start, end, status)；无标记/未知 status → None。"""
    assert mark_span("Proj ●", "ok", 5) == (5, 6, "ok")     # 项目项：尾字符
    assert mark_span("✗ sess", "fail", 0) == (0, 1, "fail")  # 非活动叶：首字符
    assert mark_span("▸ ● s", "ok", 2) == (2, 3, "ok")      # 活动叶：前缀 "▸ " 后
    assert mark_span("▸ ✗ s", "fail", 2) == (2, 3, "fail")
    assert mark_span("   ● s", "ok", 3) == (3, 4, "ok")     # 活动叶（非当前）：前缀 "   " 后
    assert mark_span("Proj", "", 4) is None                  # 无标记
    assert mark_span("Proj ●", "weird", 5) is None           # 未知 status


@pytest.mark.parametrize(
    "text,mark,expected",
    [
        ("Proj ●", (5, 6, "ok"), True),        # 正常
        ("✗ sess", (0, 1, "fail"), True),      # 正常（非活动叶形态）
        ("Proj ✗", (5, 6, "ok"), False),       # status 与字形不符（●/✗ 互换错位）
        ("Proj ●", (4, 5, "ok"), False),       # span 指到空格（role 滞后/错位）
        ("Proj", (4, 5, "ok"), False),         # 越界
        ("Proj ●", (5, 99, "ok"), False),      # end 越界
        ("Proj ●", (6, 5, "ok"), False),       # start >= end
        ("Proj ●", None, False),               # 无 role
        ("Proj ●", "abc", False),              # 形状异常（字符串可解包但类型校验拦下）
        ("Proj ●", (5, 6), False),             # 元组长度不足
        ("Proj ●", (5, 6, "weird"), False),    # 未知 status
        ("Proj ●", (True, 6, "ok"), False),    # bool 冒充 int
    ],
)
def test_validate_mark(text, mark, expected):
    assert validate_mark(text, mark) is expected


def test_mark_color_mapping():
    """status → token 键映射（§5.3/§6：ok=positive、fail=negative）；未知/缺 token → None。"""
    tokens = {"positive": "#111111", "negative": "#222222"}
    assert mark_color("ok", tokens) == "#111111"
    assert mark_color("fail", tokens) == "#222222"
    assert mark_color("weird", tokens) is None
    assert mark_color("ok", {}) is None


def test_mark_color_follows_theme(qapp):
    """mark_color 是纯函数：传入不同主题 tokens 即得不同色（delegate paint 时取
    current_tokens() ⇒ 切主题跟随的机制基础）。"""
    dark = theme.tokens("dark")
    tokyo = theme.tokens("tokyo-night")
    assert dark["positive"] != tokyo["positive"]
    assert mark_color("ok", dark) == dark["positive"]
    assert mark_color("ok", tokyo) == tokyo["positive"]
    assert mark_color("fail", dark) == dark["negative"]


def test_mark_x_origin_and_ellipsis_guard():
    """x = 文本原点 + 前缀 advance；越过文本右缘（省略场景）→ None。

    offscreen 零字体 ⇒ 全字等宽 advance，但公式本身与字体无关（生产真实度量同源）。
    """
    fm = QFontMetrics(QFont())
    adv = fm.horizontalAdvance("ab")
    rect = QRect(20, 0, 300, 22)
    assert mark_x(rect, fm, "ab●x", 2) == 20 + adv        # 前缀 "ab" 后
    assert mark_x(rect, fm, "●x", 0) == 20                # 首字符（非活动叶形态）
    narrow = QRect(20, 0, adv + 2, 22)                    # 右缘只够前 1 字 → mark 被省略
    assert mark_x(narrow, fm, "abcdef ●", 7) is None


# ---------------------------------------------------------------- 2. 接线（refresh_tree → MARK_ROLE）


def _mk(qapp, monkeypatch):
    """同 test_gui_project_tree._mk：假 workspace + live/只读会话混合。"""
    rt = _fake_runtime()
    p = GuiPresenter(rt, UiBridge())
    home = str(rt.config.project_root)
    a, b = f"{home}/A", f"{home}/B"
    ws = FakeWorkspace(
        p,
        projects=[(a, "A", False), (b, "B", True)],
        sessions_by_root={str(Path(a)): [], str(Path(b)): [("sB1", "B会话")]},
        active=a,
    )
    monkeypatch.setattr(p, "session_ids", lambda: ["sA1", "sA2"])
    win = MainWindow(p, p.bridge, workspace=ws)
    win.show()
    qapp.processEvents()
    return rt, p, ws, win


def _items_with_mark(win):
    """{(层级, 标识): item}：项目按 root、叶子按 tid。"""
    out = {}
    tree = win.project_tree
    for i in range(tree.topLevelItemCount()):
        pitem = tree.topLevelItem(i)
        out[("proj", pitem.data(0, _PROJ_ROLE))] = pitem
        for j in range(pitem.childCount()):
            leaf = pitem.child(j)
            out[("leaf", leaf.data(0, _TID_ROLE))] = leaf
    return out


def test_refresh_tree_sets_mark_role(qapp, monkeypatch):
    """三处拼接点写 MARK_ROLE：span 与真实文本字形一致（validate_mark 全 True），
    且字形下标符合各自拼接结构（项目尾 / 活动叶前缀后 / 非活动叶首字符）。"""
    rt, _p, ws, win = _mk(qapp, monkeypatch)
    home = str(rt.config.project_root)
    a, b = normalize_root_key(f"{home}/A"), normalize_root_key(f"{home}/B")
    win._proj_done[a] = "ok"
    win._sess_done[(a, "sA1")] = "fail"
    win._sess_done[(b, "sB1")] = "ok"
    win.refresh_tree()

    items = _items_with_mark(win)
    # 项目项 A：尾字符 ●
    pitem_a = items[("proj", str(Path(f"{home}/A")))]
    assert pitem_a.text(0).endswith(" ●")
    span_a = pitem_a.data(0, MARK_ROLE)
    assert span_a == (len(pitem_a.text(0)) - 1, len(pitem_a.text(0)), "ok")
    assert validate_mark(pitem_a.text(0), span_a)
    # 活动叶 sA1：✗ 在前缀（"▸ " 2 字符 / "   " 3 空格）之后
    leaf_a1 = items[("leaf", "sA1")]
    text = leaf_a1.text(0)
    assert "✗" in text
    span = leaf_a1.data(0, MARK_ROLE)
    assert span is not None
    assert validate_mark(text, span)
    prefix = 2 if text.startswith("▸ ") else 3
    assert span == (prefix, prefix + 1, "fail")
    # 非活动叶 sB1：首字符 ●
    leaf_b1 = items[("leaf", "sB1")]
    assert leaf_b1.text(0).startswith("● ")
    span_b = leaf_b1.data(0, MARK_ROLE)
    assert span_b == (0, 1, "ok")
    assert validate_mark(leaf_b1.text(0), span_b)
    # 无标记项不写 role（sA2 / 项目 B 无项目级 mark）
    assert items[("leaf", "sA2")].data(0, MARK_ROLE) is None
    assert items[("proj", str(Path(f"{home}/B")))].data(0, MARK_ROLE) is None


def test_refresh_tree_no_marks_no_role(qapp, monkeypatch):
    """初始状态（无 _proj_done/_sess_done）：所有项 MARK_ROLE 均为 None。"""
    _rt, _p, _ws, win = _mk(qapp, monkeypatch)
    for (_kind, _key), item in _items_with_mark(win).items():
        assert item.data(0, MARK_ROLE) is None


def test_mark_role_distinct_from_existing_roles():
    """MARK_ROLE 顺延 +102，不与 _PROJ_ROLE(+100)/_TID_ROLE(+101) 冲突。"""
    assert MARK_ROLE != _PROJ_ROLE and MARK_ROLE != _TID_ROLE
    assert MARK_ROLE == Qt.ItemDataRole.UserRole + 102


# ---------------------------------------------------------------- 3. 绘制机制（offscreen 豆腐容忍）


def _hex_rgb(h):
    return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))


def _count_color(img, rgb, top, bottom, tol=60):
    """行带内与 rgb 接近（曼哈顿距离 ≤ tol）的像素数。"""
    hits = 0
    for y in range(max(0, top), min(img.height(), bottom)):
        for x in range(img.width()):
            c = img.pixelColor(x, y)
            if abs(c.red() - rgb[0]) + abs(c.green() - rgb[1]) + abs(c.blue() - rgb[2]) <= tol:
                hits += 1
    return hits


def _paint_tree(qapp, theme_name, rows):
    """独立树控件 + TreeMarkDelegate 渲染一行一带；返回 (img, [(row_top, row_bottom)])。

    rows: [(text, mark|None)]；mark=(start, end, status)。
    """
    theme.apply_theme(qapp, theme_name, 1.0)
    tree = QTreeWidget()
    tree.setObjectName("session-list")
    tree.setRootIsDecorated(False)
    tree.setUniformRowHeights(True)
    tree.resize(300, 30 * len(rows))
    tree.setItemDelegate(TreeMarkDelegate())
    bands = []
    for i, (text, mark) in enumerate(rows):
        it = QTreeWidgetItem([text])
        if mark is not None:
            it.setData(0, MARK_ROLE, mark)
        tree.addTopLevelItem(it)
        bands.append((i * 30, (i + 1) * 30))
    tree.show()
    qapp.processEvents()
    pm = QPixmap(300, 30 * len(rows))
    tree.render(pm)
    img = pm.toImage()
    tree.close()
    return img, bands


def test_paint_ok_mark_positive_pixels(qapp):
    """●+ok → 行带内出现 dark 主题 positive 色像素（覆盖绘制生效）。"""
    pos = _hex_rgb(theme.tokens("dark")["positive"])
    img, bands = _paint_tree(qapp, "dark", [("Proj ●", (5, 6, "ok"))])
    top, bottom = bands[0]
    assert _count_color(img, pos, top, bottom) > 0


def test_paint_fail_mark_negative_pixels(qapp):
    """✗+fail → 行带内出现 dark 主题 negative 色像素。"""
    neg = _hex_rgb(theme.tokens("dark")["negative"])
    img, bands = _paint_tree(qapp, "dark", [("   ✗ sess", (3, 4, "fail"))])
    top, bottom = bands[0]
    assert _count_color(img, neg, top, bottom) > 0


def test_paint_follows_theme_switch(qapp):
    """切主题 → 重绘 → 语义色换成新主题的 positive（paint 时读 current_tokens）。"""
    dark_pos = _hex_rgb(theme.tokens("dark")["positive"])
    tokyo_pos = _hex_rgb(theme.tokens("tokyo-night")["positive"])
    assert dark_pos != tokyo_pos
    img, bands = _paint_tree(qapp, "dark", [("Proj ●", (5, 6, "ok"))])
    top, bottom = bands[0]
    assert _count_color(img, dark_pos, top, bottom) > 0
    # 同数据切 tokyo-night 重绘：新色出现、旧色消失（两主题 positive 相距 > tol）
    img2, _ = _paint_tree(qapp, "tokyo-night", [("Proj ●", (5, 6, "ok"))])
    assert _count_color(img2, tokyo_pos, top, bottom) > 0
    assert _count_color(img2, dark_pos, top, bottom) == 0


def test_paint_no_mark_no_semantic_pixels(qapp):
    """无 MARK_ROLE 的项：行带内不出现 positive/negative 像素（基础渲染零污染）。"""
    dark = theme.tokens("dark")
    pos, neg = _hex_rgb(dark["positive"]), _hex_rgb(dark["negative"])
    img, bands = _paint_tree(qapp, "dark", [("PlainProj", None), ("   sess2", None)])
    for top, bottom in bands:
        assert _count_color(img, pos, top, bottom) == 0
        assert _count_color(img, neg, top, bottom) == 0


def test_paint_invalid_span_defensive(qapp):
    """role 指向非字形字符（滞后/错位）：防御跳过——不崩、不染色。"""
    dark = theme.tokens("dark")
    pos = _hex_rgb(dark["positive"])
    # span 指到 "Proj X" 的空格（X 位置）但 status=ok 期望 ● → validate 拦下
    img, bands = _paint_tree(qapp, "dark", [("Proj X", (5, 6, "ok"))])
    top, bottom = bands[0]
    assert _count_color(img, pos, top, bottom) == 0


def test_paint_selected_row_still_paints(qapp, monkeypatch):
    """选中态行：base 渲染（QSS 选中背景/字色）保留 + 语义色仍覆盖（不互斥）。"""
    dark = theme.tokens("dark")
    pos = _hex_rgb(dark["positive"])
    theme.apply_theme(qapp, "dark", 1.0)
    tree = QTreeWidget()
    tree.setObjectName("session-list")
    tree.setUniformRowHeights(True)
    tree.resize(300, 30)
    tree.setItemDelegate(TreeMarkDelegate())
    it = QTreeWidgetItem(["Proj ●"])
    it.setData(0, MARK_ROLE, (5, 6, "ok"))
    tree.addTopLevelItem(it)
    tree.setCurrentItem(it)  # 选中 → State_Selected 走 QSS 选中分支
    tree.show()
    qapp.processEvents()
    pm = QPixmap(300, 30)
    tree.render(pm)
    img = pm.toImage()
    assert _count_color(img, pos, 0, 30) > 0
    tree.close()
