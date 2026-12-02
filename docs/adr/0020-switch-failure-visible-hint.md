# ADR-0020: 切项目失败可见提示（switch-failure-visible-hint）

**状态:** 已接受（2026-12-02）

## 背景

Issue #77 现象 M2：点旧会话行切项目时，项目根发现返回空 → 项目注册表条目被剪 + 早退；
残留会话行在早退路径上被剪掉，用户**静默**停留在当前项目，界面上看不出「为什么没切过去」。
ADR-0015 决策 4 定下的处置是「switch_project 返回 None → refresh_tree()，被剪的陈旧项目
从左树消失」——剪枝与拒绝切换均**无可见提示面**，目录已删、权限失败与内部错误对用户不可区分。

## 决策

修订 ADR-0015 决策 4：剪枝/拒切由「静默」改为「状态栏常驻层可见提示」。
剪枝语义、绝不重建语义、None 返回契约均不变：

1. **controller 层失败原因捕获**（src/gui/workspace_controller.py WorkspaceController）：
   实例级 `_switch_failure`（只记最近一次，无历史/无队列）：
   - 目录不存在分支：`registry.remove` **前**取 `project_name(root)`
     （注册表条目 name，回落目录名；remove 后即失），写入
     `项目「{name}」的目录不存在，已从列表移除：{d}`；
   - OSError 分支（读取/权限）：捕获 exc，写入 `无法打开项目（读取/权限失败）：{d}（{exc}）`；
   - defensive「switch_to 无 entry」分支：写入 `无法打开项目（内部错误）：{Path(str(root))}`；
   - **成功切换立即清零**（None）——上一条失败原因不跨成功残留。
   三条 None 早退路径的返回契约不变。
2. **读接口** `switch_failure_reason() -> str | None`：WorkspaceController 返回最近一次
   失败原因；StaticWorkspace 恒 None（单项目无切失败；接口平价，UI 统一读法）。
3. **UI 状态栏常驻层**（src/gui/main_window.py `_do_switch_project` None 分支）：
   `refresh_tree()` 后读 `switch_failure_reason()`，非 None → `_slot_set_persistent("main", reason)`
   ——状态栏**常驻层**（不随下一条消息消失），**无 modal、不中断操作**；
   reason 为 None（无已知失败原因）时状态栏不动。

## 基准

- **VS Code Recent**（沿用 0015）：点不存在的 folder → 移除条目，以通知面提示而非
  阻塞 modal——本 ADR 只补「可见提示面」，剪枝语义不变。
- **deepagents / langchain MCP**：N/A——纯 PySide6 shell 层改动，不触
  create_deep_agent / checkpointer / 会话语义，无 deepagents API 面。
- **GitHub 调研**（AGENTS.md 强制要求 1）：注册表剪枝 + 状态栏通知属桌面壳惯例
  （VS Code / JetBrains 同款「recent 消失即移除 + 失败通知」），无框架层先例可引；
  本机网络不可达 → 显式跳过深度检索，对标基准取 VS Code 语义。

## 残余风险

- 只记最近一次失败原因（无 per-root 历史、无通知队列）：快速连点显示最后一次。可接受。
- 状态栏常驻层非 modal，用户可能瞥漏；权衡 = 从「静默」升级为「提示但不强制确认」，
  未来要更强通知面只需在 `switch_failure_reason()` 契约上升级 UI，controller 层不动。
- #79（last-active 写回，blocked-by #77）保持独立工单，本 ADR 不扩大其范围。
- 0015 既有残余风险（网络盘 `is_dir()` 误判等）不变。
