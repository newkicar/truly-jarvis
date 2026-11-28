# ADR-0019: 非终态 /goal 变更确认弹窗（goal change confirm modal）

**状态:** 已接受（2026-11-28）

## 背景

#29 起 `/goal edit <objective>` 可原地变更在途目标（版本+1、状态与剩余回合保留）。
#33 定了在途（active/paused）目标收到 `/goal <new objective>` 的基线：
**拒绝 + 指路 /goal edit**（一会话一目标）——但「在途 create 被拒仍 kick 旧 active
目标」是已知边界（旧目标续跑链继续跑被拒绝的旧目标），且 CLI/TUI 无「要不要变更」
的确认面。

Issue #34：非终态目标下 `/goal <新 objective>` 弹出变更确认——确认 → 复用 #29
`/goal edit` 同 seam 原地变更；取消 → 保留旧目标（#33 拒绝基线文案）。
#27（blocked 状态）已在 main：确认门槛必须走**动态** `TERMINAL_STATUSES`，
未来新终态/非终态零返工。

## 决策

1. **确认面抽象**（src/commands.py `GoalChangeConfirm`）：
   - 前端注入回调 `ask(old, new) -> bool`；异常 → False（fail-safe=保留）。
   - 缓存键 `(thread_id, new_objective.strip())`：同一确认面对同一新目标只问一次（幂等）。
   - `confirmed(thread_id, new)` 只读方法：code-review 定案删除（无生产调用方，见下补记）。
   - 回归修复补记：`confirmed` 无生产调用方——kick 层实际按 dispatch 文案前缀判别
     （决策 3）；该方法已按 code-review 定案删除（2026-11-29），未来确认面新增写后状态时可再提供。
2. **命令层路由**（`goal_command_text`）：`GoalExistsError`（非终态已有目标）→
   - 无确认面（GUI 等未注入回调路径）：#33 基线——拒绝 + 指路 `/goal edit`；
   - 有确认面：先**同 objective 短路**（不弹窗、不写盘、幂等），再 `ask` 确认
     → 走 `_goal_edit_run`（#29 同 seam，确认变更后不字符串重解析）；
     取消 → #33 拒绝文案（保留旧目标）。
3. **kick 层双路径 + dispatch 文案判别**（`goal_kick_prompt(..., goal_confirm=None, dispatch_text=None)`）：
   - `goal_confirm` 在 → 门槛 = 非终态（动态 `TERMINAL_STATUSES`）+ 预算未耗尽：
     - resume（SP-a）：严格 `GOAL_ACTIVE`（与 `goal_resume` 接受集对齐）——paused 经
       dispatch 写成 active 仍命中；blocked/终态 resume 被 dispatch 拒绝，不注入续跑轮；
     - create：dispatch 后目标落盘态无法区分「新建」与「确认变更」→ 命令面（TUI
       `_run_command_worker` / CLI 循环）把 dispatch 文案作为 `dispatch_text` 传入，前缀判别：
       `目标已创建：`/`已关闭旧目标（…）并新建：`（#33 终态重建）→ 续跑 kick；
       `目标已变更：` → `[目标变更]` kick；`目标已存在：` 同 objective → 幂等重入续跑 kick，
       异 objective（在途取消）→ fail-closed None；其余前缀（含「命令失败:」）→ None。
   - `dispatch_text=None`（直调面，如 GUI `goal_kick_prompt(tid, raw)`；契约不变）→ 回落状态判定：
     goal_confirm 在且目标 objective == 新 objective → `[目标变更]` kick，异 → None；
     `goal_confirm=None` → 严格 GOAL_ACTIVE 门槛 + 异 objective 不 kick 旧目标
     （行为与取消路径一致；#33 基线的「在途拒绝仍 kick 旧 active」边界一并消除）。

4. **TUI**（src/tui.py `GoalChangeModal`）：两按钮「保留当前目标（k/Esc）/
   变更目标（c）」；**默认焦点 = 保留**（`AUTO_FOCUS`，tui-ux8 焦点契约 +
   fail-safe：单次 Enter/Esc 都 = 保留）；objective 是用户输入不可信文本，
   Label 全部 `markup=False`（崩溃.txt 同款防御）；布局走 tui-ux10 Modal 规约
   （80%/70%/overflow-y:auto，按钮行模态底部）；issue-10 `on_lost` exactly-once
   兜底（异常销毁按 False=保留认领）。worker 线程侧 `_goal_change_ask` 经
   `call_from_thread` 推 modal + `threading.Event` 等待（超时 120s → 保留）；
   `/goal` 分派在 `_run_command_worker` 注入 `GoalChangeConfirm(ask=...)`
   （非 /goal 命令 = None 零开销）。
5. **CLI**（src/main.py `_cli_goal_ask`）：控制台 input 询问（回车=保留、
   y=变更；EOF/中断 → 保留 fail-safe），经同一 `GoalChangeConfirm` 注入。
   GUI（src/gui/main_window.py）不传确认面 → 保持 fail-closed #33 基线。

## 后果

- 非终态在途目标：TUI/CLI 确认变更走 #29 seam（状态与剩余回合保留）；
  取消/无确认面/回调崩溃/等待超时 → 一律保留旧目标 + 指路文案，绝不静默
  变更或误 kick 旧目标（fail-safe 单一方向）。
- `goals.py` 的 `goal_set` 拒绝条件由静态状态枚举改为动态
  `status not in TERMINAL_STATUSES`：#27 blocked（及未来新非终态）零返工
  自动纳入确认路径（blocked 态测试行覆盖）。
- GUI headless 路径语义不变（无确认面 = 拒绝基线），#34 不触 GUI 代码。
- 回归修复（test_tui_goal::test_real_app_goal_create_kicks_continuation_turn 红灯）：
  「无目标 /goal create」与「确认变更」的 dispatch 后落盘态相同（active + objective=新值），
  原 kick 层按状态判定误产 `[目标变更]` kick（测试 pin `[目标续跑]`）。修复 = 命令面传
  dispatch 文案、前缀判别 kick 种类；resume 面严格 `GOAL_ACTIVE`（SP-a）。
- S2 收敛：/goal 族识别抽为 `commands.is_goal_command`（TUI/CLI 共用，防两处漂移）。
