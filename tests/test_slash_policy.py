"""#301 D2 — slash_policy 契约测试：补全表全覆盖 + 有意分叉抽查 + 默认路由 + 防漂移。

核心契约：SLASH_COMMANDS 每条 .name ∪ {"/approve-for-me"} 必须在 POLICY 有显式行
（缺行即红；实施时自验：故意删一行 POLICY 确认红后恢复）。纯内存，无前端依赖。
"""
from src import slash_policy
from src.slash_completion import SLASH_COMMANDS

# 转录基线（冻结）：TUI 旧内联 gate 六命令集 / GUI 旧 IMMEDIATE_SLASH 八命令集
# （Issue #70）——#300 统一前集合不得漂移。/redo 为 #361 有意扩员（撤销族与 /undo
# 同路由），显式加入冻结集（test_tui_gate_set_frozen 消费）。
_TUI_GATE_LEGACY = {"/replay", "/undo", "/redo", "/use", "/compact", "/dream", "/model", "/mode"}
_GUI_IMMEDIATE_LEGACY = {
    "/skills", "/history", "/snapshots", "/sessions", "/diff",
    "/yolo", "/proxy", "/usage",
}


def test_every_completion_command_has_explicit_policy_row():
    """契约：SLASH_COMMANDS 每条 .name ∪ {/approve-for-me} 必须在 POLICY 有显式行。"""
    expected = {c.name for c in SLASH_COMMANDS} | {"/approve-for-me"}
    missing = sorted(expected - set(slash_policy.POLICY))
    assert not missing, f"POLICY 缺显式行（新增命令须定路由策略）: {missing}"
    extra = sorted(set(slash_policy.POLICY) - expected)
    assert not extra, f"POLICY 出现补全表外命令（须显式决策）: {extra}"


def test_policy_table_covers_exactly_43_rows():
    """行数契约：42 条补全命令 + /approve-for-me = 43 行（防漏行/重复决策；#361 +/redo，#362 +/permissions，#377 +/worktree）。"""
    assert len(slash_policy.POLICY) == 43


def test_deliberate_fork_rows_encoded():
    """有意分叉抽查：/compact GUI 运行中拒绝 = ADR-0014；side 白名单 = #120。"""
    compact = slash_policy.POLICY["/compact"]
    assert "ADR-0014" in compact.note
    assert compact.gui == slash_policy.GUI_REJECT_RUNNING
    assert compact.tui == slash_policy.TUI_GATE
    # #120 白名单：/use /help /doctor 在 side 槽放行
    for cmd in ("/use", "/help", "/doctor"):
        assert slash_policy.POLICY[cmd].side == slash_policy.SIDE_ALLOW, cmd


def test_unified_six_gated_commands_316():
    """#316（#300 方案 A 拍板）：六 gated 命令已统一——note 标「已统一（#300 方案 A）」
    且解除「疑似漂移」（回合中排队、回合结束后执行）。"""
    for cmd in ("/replay", "/undo", "/use", "/compact", "/dream", "/model"):
        note = slash_policy.POLICY[cmd].note
        assert "已统一（#300 方案 A）" in note, cmd
        assert "疑似漂移" not in note, cmd


def test_approve_for_me_stays_flagged_drift():
    """/approve-for-me 不在 #300 决策范围（决策摘要第 5 条只覆盖六命令）——保留
    「疑似漂移」标注（#316 改写措辞、去冻结串，另票跟进）。"""
    assert "疑似漂移" in slash_policy.POLICY["/approve-for-me"].note


def test_unknown_command_returns_defaults():
    p = slash_policy.classify("/不存在的命令")
    assert p.tui == slash_policy.TUI_IMMEDIATE
    assert p.gui == slash_policy.GUI_LOCK_WAIT
    assert p.side is None
    assert slash_policy.classify("/undo") is not p  # 已知命令不走兜底


def test_gui_immediate_property_and_issue70_set_frozen():
    """gui_immediate 成员判定 = Issue #70 八命令集 + #362 /permissions + #410 /goal（防漂移冻结）。"""
    immediate = {n for n, p in slash_policy.POLICY.items() if p.gui_immediate}
    assert immediate == _GUI_IMMEDIATE_LEGACY | {"/permissions", "/goal"}
    assert slash_policy.POLICY["/skills"].gui_immediate is True
    assert slash_policy.POLICY["/undo"].gui_immediate is False
    assert slash_policy.POLICY["/goal"].gui_immediate is True  # #410 即时化
    assert "/approve-for-me" not in immediate  # 锁敏感，不入即时表（#70 口径）


def test_tui_gate_set_frozen():
    """tui == gate 的行集合 = TUI 旧内联六命令集 + /mode（#346）+ /redo（#361 有意扩员；防漂移冻结）。"""
    gate = {n for n, p in slash_policy.POLICY.items() if p.tui == slash_policy.TUI_GATE}
    assert gate == _TUI_GATE_LEGACY


def test_side_allow_set_is_issue120_whitelist():
    """side == allow 的行集合 = #120 白名单（/use /help /doctor；/side close 参数级例外留前端）。"""
    allow = {n for n, p in slash_policy.POLICY.items() if p.side == slash_policy.SIDE_ALLOW}
    assert allow == {"/use", "/help", "/doctor"}
