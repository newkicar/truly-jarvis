# ADR-0021: 写 last-active 受切换成功 gate（last-active-gated-by-switch-success）

**状态:** 已接受（2026-12-02）

## 背景

Issue #79（umbrella #76 第 3 条「越点越钉」自增强环，blocked-by #77）。

`WorkspaceController.set_last_active` 无条件写注册表 `set_last_active_thread`。#77/ADR-0020
已让「切项目失败/早退」可见（状态栏常驻提示、剪枝可辨识），但写边界未动：最近一次
`switch_project` 早退（目录缺失→剪枝停留当前项目 = 现象 M2；OSError 拒切）之后，
UI 侧仍可能按「当前活动」把 last-active 簿记写回注册表，越点越把持久化状态钉在
非用户意图上；下次启动 `pick_start` 又按钉死的 last-active 开旧会话，形成自增强环。

#77/ADR-0020 解决「失败可见」；本 ADR 解决「失败不落盘」（持久化写边界）。

## 决策

gate 加在 `WorkspaceController.set_last_active`（src/gui/workspace_controller.py，单 seam，
复用 ADR-0020 的 `_switch_failure` 实例状态，不新增状态）：

1. `root is None` → return（既有）。
2. `self._switch_failure is not None` → return——最近一次切换未完成（失败/早退），
   跳过 last-active 写，注册表文件不碰。
3. 其余 → `registry.set_last_active_thread(Path(str(root)), tid)`（既有成功路径不变）。

语义 = sticky-until-next-success：`_switch_failure` 只在 `switch_project` 三条早退路径
设置，成功切换即清零（ADR-0020 行 `self._switch_failure = None if e is not None else ...`）。
下次成功切换后 last-active 写自动重新放行，不永久粘滞。

不动项：

- `registry.set_last_active_thread`（注册表层）API 契约不变，不加状态；gate 只在
  controller API 契约层（probe1 建模的正是这一层）。
- `StaticWorkspace.set_last_active` 是 no-op（单项目无切失败），不动。
- 生产调用点 `main_window._switch_to`（L1122 唯一调用）不改：#77 修复后早退路径
  已不走 `_switch_to`，gate 放 controller 层，未来新增调用点天然继承。

## 基准

- **probe1 S4/S5 实证**（.scratch/gui-repro-crossgoal/probe1_ui_flow.py）：S4 早退
  `switch_project(A)=None` + 剪枝（`A_in_registry=False`）；S5 修复后断言——剪枝写完成
  之后 `reg_path.read_bytes()` 前后逐字节不变（被抑制的写不落盘）+ `last_active_thread(b)`
  旧值原样保留 + `active()` 不变；跑法 worktree 根目录 `python .scratch/.../probe1_ui_flow.py`
  → `=== REPRO OK ===`。
- **#77 / ADR-0020**：失败原因捕获与可见提示已落地；本 ADR 消费其 `_switch_failure`，
  三早退路径返回契约（None + 剪枝 + 置原因）逐字不变。
- **ADR-0015** 剪枝语义（剪枝前取名、绝不重建）不变——剪枝自身 `registry.remove`
  照写注册表文件（合法重写：删条目 + active 清空），gate 只抑制 last-active 字段。
- **deepagents / langchain**：N/A——纯 PySide6 壳层 + 注册簿记，不触
  create_deep_agent / checkpointer / 会话语义。
- **GitHub 调研**（AGENTS.md 强制要求 1）：「打开失败不写最近打开簿记」是桌面壳
  惯例（VS Code / 资源管理器 recent 列表只在成功时更新），无框架层先例可引；
  本机网络抖动 → 显式跳过深度检索，对标取 VS Code 语义。

## 残余风险

- sticky 副作用：失败切换后，停留项目的会话簿记（last-active）延迟到下次成功切换
  才刷新。可接受——好过钉死到失败侧；对 `pick_start` 的影响仅为「最近活跃会话」
  提示短暂过期。
- gate 命中时 `set_last_active` 静默跳过（无 log、无提示）——与 ADR-0020 的
  「失败提示走状态栏、不落在写侧」分工一致；写侧保持静默。
- `StaticWorkspace` 无 `_switch_failure` 语义（恒无失败），gate 天然 no-op；
  若未来引入单项目版 controller，需重新评估平价。