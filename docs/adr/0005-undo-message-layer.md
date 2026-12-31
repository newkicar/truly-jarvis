# ADR-0005: /undo 消息层撤回（time travel）

**状态:** 已接受（2026-10-15）；**修订（2026-12-31，issue #361）——主路径升级为文件+会话对齐回退，见决策第 4 条**

## 背景

误发消息（如输入一半误按回车）后，TUI 只能 Esc 停止执行，但发出去的那条用户消息无法撤回；codex 支持多按 Esc 回退（backtrack 状态机），opencode 有 /undo。仓内 checkpoint 基建（get_state_history / update_state / boundary_checkpoints / finalize_turn）已齐，缺一个面向「误发消息」的回撤入口。

## 决策

1. **`/undo [N]`（CLI + TUI，默认 N=1）= 消息层撤回**：把线程头回退到「第 N 个（从新数）input checkpoint 的父 checkpoint」，即回到该用户消息发出**之前**的状态。纯消息层，**不动文件/Inbox**（文件层归 `/rollback` + `/replay`，职责不重叠）。
   - 实现原语与 `finalize_turn` 同款：`agent.update_state(thread_config(tid, parent_cid), None)`。
   - 边界：撤到会话第一条消息之前 = 外科式消息删除（head 上 RemoveMessage 最后一条 HumanMessage 及其后全部消息，`as_node="model"`，与 fork 先例一致）；允许撤成空白会话（thread_id 保留）。
   - **修订（2026-11-20）**：外科式删除写回去掉 `as_node="model"`——head 保持终态（`next=()`），否则下一轮 `finalize_turn` fork 回 undo 前终态 checkpoint、被撤消息复活进上下文；`compact` 同改（同一根因）。`fork`/`open_side` 保留 as_node（新线程，`finalize_turn` count<2 早退，安全）。
   - **修订（2026-11-20，方向 A）**：commands.undo 成功返回串在撤区段含文件写工具（write_file/edit_file/delete；execute 不计）时追加 `/snapshot`+`/rollback` 回退指引行（GUI 状态栏/TUI transcript 经现有 notify/log 透传、零 UI 改动）；语义仍纯消息层，本 ADR「否决 /undo 连带文件回退」的决策不变。
   - 撤掉的 turn 若含未决 HITL 中断，随 checkpoint 一并作废（TUI 侧先走 `_bump_hitl_generation`/`_mark_hitl_resolved` 清理舞蹈）。
2. **TUI 交互（对标 codex prime）**：空闲态（无流式 worker、无 Modal）单按 Esc 只出提示横幅「1.5s 内再按 Esc 撤回上一轮」；1.5s 内第二下 Esc = `/undo 1`；任何输入取消提示。退出仍走 ctrl+q / ctrl+c（空闲 Esc 不再退出）。
3. **transcript（对标 codex 裁剪 scrollback）**：undo 成功后 TUI 对话区整体重建（clear + 按会话状态重渲染 + 一行「已撤回 N 条消息」横幅），不留被撤回轮次的残留。
4. **修订（2026-12-31，issue #361）：主路径升级为「文件+会话对齐」一键回退**。命令名不变（`/undo`），但语义分两路：
   - **自动快照可用**（`snapshot.auto=true` 缺省 且 该线程有快照行）→ 文件（`git reset --hard` 到最近快照 commit）+ 会话（`update_state(thread_config(tid, 目标 cid), None)` 对齐到该回合初状态）一起回退；撤回前先把当前状态备份为 undo-pre 快照行，`/redo` 恢复（单层栈，新回合/手动 /snapshot 作废）。触发时机 = 每轮交互回合开始前（streaming `_auto_snapshot_turn` 钩子，绑定上一回合终态 head）；脏树产生带 `jarvis-auto` 标记的 commit，干净树只记边界行不产生新提交；非 git 项目静默跳过（/doctor 提示）；失败只告警不阻断回合；只 commit 不 push、不触 vault。
   - **否则**（配置关 / 非 git / 线程从无快照行，如老会话、sched-*、测试桩）→ 回落本 ADR 原语义：消息层外科删除，「已撤回」返回契约两路一致。
   - 被否决选项「/undo 连带文件回退」自此**部分翻案**：翻案理由 = 回合边界快照使「误伤用户手动改动」可被 /redo 恢复、且快照只 commit 不 push；保留边界 = 不做逐工具调用快照（粒度 = 每轮）、不自动 push、不删手动 /snapshot 与 /rollback。
   - 兼容影响：GUI `msg.startswith("已撤回")` 判成败契约、TUI 双 Esc / `_undo_worker`、`tests/test_undo.py` 消息层回归（无快照线程走回落路径）全部保持。

## 被否决的选项

- **codex 完整 backtrack overlay**（逐字稿预览导航、source-preserving 分支）：交互成本高；`/history` + `/replay` + `/fork` 已覆盖浏览/分叉，本期只做「撤回误发消息」的最小闭环。
- **/undo 连带文件回退**：与 /rollback 语义纠缠、误伤用户手动改动；撤回文件是明确需求时组合 `/undo` + `/rollback` 即可。
- **空闲单 Esc 直接 undo**（无 prime）：误触代价太高（一次 Esc = 撤销上一轮），prime 二次确认更稳。

## 影响

- 新增：`commands.undo`、`/undo` 进 SLASH_COMMANDS 与 TUI 分发；TUI Esc prime 状态机（JarvisApp）。
- 测试：undo 各边界（N 轮 / 撤到空白 / HITL 悬挂 / 无 input checkpoint）+ TUI 双击 Esc。
- 文档：CONTEXT.md「撤回」词条；README 命令表。