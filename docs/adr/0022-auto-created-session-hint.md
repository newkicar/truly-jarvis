# ADR-0022: 切项目自动建会话的认知提示（auto-created-session-hint）

**状态:** 已接受（2026-12-02）

## 背景

Issue #78（umbrella #76 第 2 条「误判任务污染新项目」）。

`MainWindow._do_switch_project` 的切换目标解析为三路回落：`focus_tid`（点击指定
会话行）→ `workspace.pick_start(root)`（该项目既有会话）→ `pres.new_session_id()`
（自动新建）。落到第三路时，用户进入的是一个**刚被切换动作创建**的会话，但界面上
与「打开既有会话」无任何差别——用户容易误读为「上一个项目跑的任务在这个项目里
建了对话」（现象 M3）。

根因已由 probe2 证伪「跨项目数据库写入」：每个项目独立的 checkpoint DB
（`<root>/.jarvis/checkpoints/checkpoints.sqlite` 分文件），在 B 侧冷打开 A 的
thread_id 返回 None 且不在 B 的 DB 里建行。因此 #78 属**纯认知误导**，
修的是「显示」，不修写侧。

## 决策

在 `_do_switch_project` 的自动建会话点加认知提示（src/gui/main_window.py，单处）：

1. 三路回落改为显式分支：`focus_tid` 非 None → 用它；否则 `pick_start(root)`
   非 None → 用它；否则 `pres.new_session_id()` 并置 `auto_created = True`。
   目标解析结果与原先一行式 `focus_tid or pick_start or new_session_id()` 等价。
2. 提示写入时机：`self._switch_to(target)` + `self.refresh_tree()` **之后**
   ——`_switch_to` 会覆写 main 状态槽（会话标签），先写会被冲掉；
   `refresh_tree` 不触碰 main 槽，不冲突。
3. 提示面 = 状态栏**常驻层** `self._slot_set_persistent("main", ...)`，文案
   `已为「{project_name}」创建新会话（该项目无既有会话，切换时自动新建）`；
   无 modal、不中断操作——与 ADR-0020 的失败提示同层同槽，视觉一致。

不动项：

- `WorkspaceController.switch_project` / `StaticWorkspace` 的返回契约不变；
- 「项目无既有会话 → 自动新建并进入」的既有语义不变（只补可见性）；
- `focus_tid` 显式指定与 `pick_start` 命中既有会话两条路径**不提示**
  （用户意图已明确，不是新建）；
- last-active 写回不在本票范围（#79 / ADR-0021 负责写边界 gate）。

## 基准

- **probe1 S2 实证**（.scratch/gui-repro-crossgoal/probe1_ui_flow.py +
  observations.txt）：`pick_start_B=None` → `B_created='session-…'` →
  `last_active_B` 落自动新建会话——M3 认知误导的观测面；写边界自增强环
  （M4）已由 #79/ADR-0021 处理。
- **probe2_db_isolation.py 证伪**（worktree 副本 .scratch/issue-78-work/ 复跑通过）：
  A/B 双 DB 分文件；B 侧 `get_state(a1) -> None`；B 的 DB thread 列表保持空
  →「任务污染新项目」不成立，写侧无需防御，本票只修显示侧。
- **ADR-0020**（失败可见提示）确立了本功能族的提示面：状态栏常驻层、
  非 modal、成功/失败各自占槽。本 ADR 复用同一槽位与写法。
- **deepagents / langchain**：N/A——纯 PySide6 壳层显示改动，不触
  create_deep_agent / checkpointer / 会话语义。
- **GitHub 调研**（AGENTS.md 强制要求 1）：「自动新建时向用户明说」属通用
  交互惯例（显式告知优于静默行为），无桌面壳先例可对标引用；本机网络
  抖动 → 显式跳过深度检索。

## 测试

- `tests/test_gui_session_hint.py`（3 条，真实 `MainWindow._do_switch_project`
  + 双项目 fake workspace + 真实 `GuiPresenter`）：
  ① 目标项目无会话 → 提示出现且活动会话为自动新建的 `session-…`；
  ② 目标项目有既有会话 → 无提示，状态槽 = 既有会话标签；
  ③ 显式 focus_tid → 无提示。
- probe2 复跑：`=== DB isolation confirmed ===`（验收标准 2）。

## 残余风险

- 提示文案取 `project_name(root)`（注册表 name，回落目录名）；自动新建路径
  要求切换成功（目录存在），目录名回落基本不会出现，出现时也只是文案降级。
- 常驻层提示非 modal，可能瞥漏（与 ADR-0020 同权衡：提示但不强制确认）。
- 提示只覆盖 `_do_switch_project` 入口；若未来其他入口（命令层 /new、
  新建会话按钮）也产生「无既有会话项目的新会话」，需重新评估是否同面提示。
