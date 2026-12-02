# ADR-0023: 陈旧活跃会话不渲染置顶幽灵行，点击兜底提示（stale-active-session-no-ghost-row）

**状态:** 已接受（2026-12-02）

## 背景

Issue #80（umbrella #76 第 4 条，工单 .scratch/gui-repro-crossgoal/issues/04-ghost-row.md，blocked-by #77）。

活跃会话（active_tid）不在会话列表时，_active_session_rows 旧逻辑会无条件把它置顶
（if active_tid not in ordered: ordered = [active_tid] + ordered），树渲染出一条"幽灵行"。
陈旧成因：新会话未落库（new_session_id() 只生成 tid，而 session_ids() =
commands.session_thread_ids 只枚举已落 checkpointer 的线程，首轮 checkpoint 落库前
不在列表）、会话已删、跨项目切换残留。

点幽灵行进入 switch_project 早退路径（目标项目目录缺失 → registry.remove + 返回 None，
见 #77/ADR-0020），残留会话行随早退被剪掉，用户**静默**停留在当前项目（现象 M2）。
probe1 S1–S5 实证：S1 项目 A 的 last_active="a1" 已陈旧（不在 running 列表）；
S3 A 目录已删；S4 switch_project(A)=None + 剪枝（A_in_registry=False），active_root
仍在 B；S5 注册表 last-active 未被污染改写。幽灵行是 M2 的持续放大面——工单验收标准
"活跃会话不在列表时不渲染占位置顶行，点击时兜底处理"正针对此。

## 决策

两层修：渲染层不渲染幽灵行，点击层兜底提示。全部改动在 src/gui/main_window.py
（PySide6 壳层），controller / registry / commands 语义与契约零改动：

1. **渲染层**（_active_session_rows）：active_tid 不在 session_ids() 时不再置顶——
   陈旧活跃会话不渲染为树叶子。权衡：刚创建未落库的新会话（首轮 checkpoint 落库前）
   也暂不在树中显示，落库后随 refresh_tree 自动出现；活跃会话在标题/状态栏仍显示，
   信息损失有限。
2. **兜底判据**（MainWindow._tid_known(tid, pres=None)）：
   tid in (pres or self.presenter).session_ids()——"会话是否仍在"的单点判据，
   基于 checkpointer DB 枚举。跨项目切换成功路径显式传 pres（切换后旧 presenter
   已关，须用目标项目 presenter）；DB 已关（runtime.closed）时 session_ids() 返回
   [] → 一律视为未知、保守不切换。
3. **点击/切换路径 guard**（not _tid_known → 状态栏常驻层提示
   _slot_set_persistent("main", …)，无 modal、不中断操作）：
   - _on_tree_item_clicked 同项目分支：known → _switch_to(tid)（不变）；unknown →
     提示「会话 {tid} 已不在会话列表（可能已删除或属于其他项目），已跳过切换」
     （防御 refresh_tree 前树里还残留陈旧行的窗口）。
   - _do_switch_project 同 root 子分支（不需切项目）：stale focus → 提示
     「会话 {focus_tid} 已不在会话列表（可能已删除），已跳过切换」+ 早退——
     不执行 switch_project、不写 last-active。
   - _do_switch_project 成功路径：focus_tid 仅当仍属**目标项目** presenter 的
     会话列表（_tid_known(focus, pres)）才信任；stale → 提示「会话 {focus} 已不在
     会话列表（可能已删除），已打开新会话」+ focus = None → 回落 pick_start(root)
     （last-active 自校验存活，见 #79/ADR-0021）或 pres.new_session_id()（新会话
     按定义免校验）。
4. **陈旧 tid 不落 last-active**：guard 拦截后 tid 不达 _switch_to → 不达其
   set_last_active 调用点，"越点越钉"放大效应（umbrella #76 第 3 条）在本层被
   源头挡掉；早退路径若有 last-active 写则由 ADR-0021 gate 兜住——两层互补。

决策：同项目内的陈旧点击用**提示**而非自动开新会话（用户未表达移动意图，自动新建
过重）；仅跨项目成功路径（用户已明确移到目标项目）才回落"打开新会话"。

## 基准

- **probe1 M2/M3/M4 + S1–S5**（.scratch/gui-repro-crossgoal/probe1_ui_flow.py、
  observations.txt）：M2 = 置顶幽灵行点击 → 早退静默停留；S1–S5 = 陈旧 last-active
  跨项目删除、切换早退 + 剪枝、注册表写不被污染的完整实证链。
- **#77/ADR-0020（剪枝提示）、#79/ADR-0021（last-active 写 gate）已落地**：本 ADR
  在其上加第三层——渲染不渲染、点击层提示、陈旧 tid 不落盘；controller / registry
  契约零改动。
- **VS Code 系**（沿用 0015/0020/0021 基准）：recent/会话列表不渲染已删条目；点陈旧
  条目给提示而非静默 no-op；无框架层先例可引，对标桌面壳惯例。
- **deepagents / langchain**：N/A——纯 PySide6 壳 + checkpointer 枚举，不触
  create_deep_agent / checkpointer 写语义 / 会话语义。
- **GitHub 调研**（AGENTS.md 强制要求 1）：国内网络不稳 GitHub 不可达（用户确认），
  显式跳过深度检索，对标桌面壳惯例，同 0020/0021 写法。

## 残余风险

- 新会话未落库前树中暂缺（仅标题/状态栏显示）——可接受，首轮 checkpoint 落库后
  自动出现；成功路径的 new_session_id 回落免校验，新会话流程不受影响。
- DB 已关（app 收尾/切项目窗口期）时 session_ids() = [] → 点击层 guard 全判未知，
  点击只提示不切换——保守行为，窗口期可接受。
- 提示文案不区分陈旧成因（未落库/已删/残留）——checkpointer 枚举只能知"不在"，可接受。
- 渲染层不渲染 + 点击层 guard + ADR-0021 gate 为三道防线，缺任何一道 M2 都会部分
  复活，三者需同时保留（测试 tests/test_gui_ghost_row.py 7 条覆盖：幽灵行消失 /
  同项目陈旧点击提示 / 跨项目陈旧 focus 回落 / live 点击与 live focus 正对照）。