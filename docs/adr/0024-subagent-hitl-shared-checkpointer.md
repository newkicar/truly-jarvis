# ADR-0024: 子代理 HITL 审批三件套——共享 checkpointer 子线程挂账（subagent-hitl-shared-checkpointer）

**状态:** 已接受（2026-12-05）

## 背景

Issue #98（母 Issue，三件套 ①②③）。deepagents 的 `create_sub_agent` 不给子代理图
传 `checkpointer`：挂在子代理上的 HITL（`interrupt_on`）一旦 interrupt，审批值无处
落点——主线恢复时审批永远悬空。叠加两个放大面：

1. `ToolErrorBoundaryMiddleware`（resilience）会把子图抛出的 `GraphInterrupt`
   静默转成 error ToolMessage，主流根本看不到子代理挂起（#98 ① 前提修复）；
2. 用户放弃（Esc/关闭）时主流 `return None` 不恢复，子图审批悬挂后模型再也不能
   被调用（#98 ①c）。

目标：子代理审批与主代理审批同语义——可挂起、可恢复、可放弃，工具恰好执行一次。

## 决策

改动在 `src/subagent_hitl.py`（新）、`src/agent.py`、`src/resilience.py`、
`src/permissions.py`、`src/streaming.py`、`src/gui/cards.py`、`src/proxy_reviewer.py`。

### ① GraphInterrupt 穿透 + 双账本

- **①a** `ToolErrorBoundaryMiddleware.wrap/awrap_tool_call` 增
  `except GraphInterrupt: raise`——HITL 挂起不是工具错误，必须穿透工具边界
  直达主图挂点（否则主流永远收不到中断事件）。
- **①b** `permissions.py` 四纯函数 `subagent_pending_set/clear/active/entry`
  + state 键 `SUBAGENT_PENDING_KEY = "subagent_pending"`（模板默认 `{}`）。
  条目 `{"subagent_name", "task_desc", "payload", "ts"}`，纯内存不落盘，
  是 GUI 卡片再水合（rehydration）的唯一数据来源（#41 惯例对齐）。

### ② 共享 checkpointer 子代理包装（`SubAgentHitlWrapper` + `wrap_subagents_with_hitl`）

1. **独立线程 id `{main_tid}:sub:{subagent_name}`**。顶层图会忽略 cfg 里的
   `checkpoint_ns` 统一落到 ns=""——同 tid + ns="" 的两个图（主图与子图）互撞
   checkpoint（M2 探针实证：唯一可用的设计就是独立 tid；ns 方案不可行）。
2. **共享同一 checkpointer 实例**。`RoutingCheckpointer` 按 tid 路由各自
   `.db` 文件，子线程天然独立存储，主线程既有 db 与 `/sessions` 枚举行为不变。
3. **base3 栈复刻**：`_build_inner` 复刻 create_deep_agent raw-spec 路径的
   base3（FilesystemMiddleware + 摘要 + PatchToolCalls），随后原样保留 spec
   自带 middleware（researcher/knowledge_keeper 的错误边界、停滞守卫、sanitize），
   **HITL 殿后**（与 `create_sub_agent` 的 middleware 顺序一致，保证 HITL
   after_model 的决策计数校验拿到完整悬挂集）。
   已知偏差（记录在模块 docstring）：不含 profile extra / prompt caching /
   excluded-middleware 过滤——三处均非 HITL 正确性所需，随 deepagents 升级
   需同步复查。
4. **双账本**：实例 `ledger`（main tid → pending 条目，断点恢复用；每个 spec
   一个包装实例、按 main tid 键控互不干扰）+ `subagent_pending` 登记
   （①b，再水合用）。
5. **恢复语义**：主线恢复重放时 `interrupt(entry["payload"])` 取回决策，
   `inner.invoke(Command(resume=decisions))` 子图断点恢复——工具恰好执行一次、
   不重跑；子代理中途再次挂起则 `_park` 重挂（循环支持多审批点）。
   **fresh invoke 先探子线程残留 pending**（`get_state` 快照），有则直接重挂
   不新启 → main 重启后审批再浮现。
6. **放弃/拒绝归一化（count-match 契约）**：子图 HITL after_model 校验
   「决策数 == 悬挂 tool call 数」，空决策列表直接 ValueError 炸穿主流（实证）。
   故 falsy / 空列表在 wrapper 内归一化为按 `payload["action_requests"]` 长度
   的全量 reject（文案「用户放弃本轮（子代理任务未执行）」）；reject 后返回
   标记消息 `[子代理 {name} 任务被用户拒绝/放弃]…`，模型不再被调用。
7. **GP 压制**：传入无名为 `general-purpose` 的 spec 时补一个 GP 包装条目
   （主模型 + 主工具 + 默认 GP 提示词）——自动 GP 编译时不带 checkpointer，
   即本 bug 的默认面；压制后 GP 同样自带 HITL 挂起能力。
8. 包装器**子类化 `Runnable`**（task 工具链上 `_compile_spec` 会对其
   `with_config(...)`，裸 `__call__` 对象在该处炸掉）。
9. `checkpointer` 为 None 时 `wrap_subagents_with_hitl` 整体透传原始 spec
   （保留现状行为，不引入回归）。

### ①c 主流放弃 = 拒绝（`streaming.py`）

`collect_interrupt_decisions` 读 payload 的 `requester`（子代理名 + 任务描述，
由 ② 的 `_park` 注入）与 `action_requests` 数。用户放弃（`result is None`）：

- **有 requester（子代理轮）**：`_abandon_reject` 按剩余 action 数逐条生成
  `{"type": "reject", "message": "用户放弃本轮"}` 并继续外层 interrupt 循环
  返回 `{"decisions": [...]}`——放弃 = 拒绝语义，与子层 count-match 对齐，
  无悬挂 approve；`"approval_rejected"` 事件照发。
- **无 requester（主代理轮）**：`return None` 旧语义逐字保留（回归不变）。
- 未知决策分支同守卫（requester 存在 → 归一化 reject；否则 → `return None`）。

`ToolInvocation` 增可选 `requester` 字段（`from_action` 透传），主代理路径
零影响。

### ③ proxy 裁决 prompt 请求方注入 + 卡片展示

- `proxy_reviewer.py`：`proxy_review_upgrade` 取 `subagent_pending_entry`
  得 requester，`_build_review_prompt` 追加「### 请求方（调用来源）」段
  （子代理名 + task_desc 前 200 字）；`_probe_stage2` 同路透传。
  **`_fingerprint` 不含 requester**——缓存键稳定性不变（同工具+参数+目标
  命中同缓存，请求方只是裁决上下文）；fail-closed 语义不变。
- `gui/cards.py`：`ApprovalCard` 有 requester 时插入展示行
  「请求方: {子代理名}（子代理）· {任务描述}」（各截 40/48 字软折行）；
  卡片 payload 升 7-tuple 尾位携带 requester，**5/6-tuple 向后兼容**
  （`len(payload) > 6` 判位，旧测试构造不受影响）。

## 基准

- **M2 探针**（scratch98/）：顶层图忽略 `checkpoint_ns`、同 tid+ns="" 双图
  互撞的实证——独立 tid 是唯一可用隔离面；fresh invoke `get_state` 再浮现
  探针同批实证。
- **langchain `HumanInTheLoopMiddleware` after_model count-match 校验**
  （langchain 1.3.18 实证：空决策列表 → ValueError 炸穿主流）——归一化
  契约的直接来源。
- **deepagents 0.7.6 上游**：`create_sub_agent` / `create_deep_agent` 均不
  给子代理图接 checkpointer；子代理 HITL 挂起为上游无先例面（AGENTS.md
  强制要求 1 的调研结论：无现成先例，本 ADR 即仓内首个先例）。
- **opencode / codex**：无「子代理 + 共享审批账本」同构面（opencode 无
  subagent 层；codex 的 subagent 审批不跨进程挂起），对标点仅「审批可
  挂起/恢复、工具恰好执行一次」语义本身。
- **ADR-0014 / ADR-0017（proxy 审批与 YOLO 互斥）**：③ 的缓存键稳定性与
  fail-closed 直接延续 0014 契约；yolo 线程级短路（0017）对子线程不级联，
  方向 fail-safe（子代理轮仍审批），记录为已知边界。
- **#41 GUI 再水合惯例**：`subagent_pending` 双账本对齐「重启后由
  checkpoint + 账本重建审批卡」的既有模式。

## 残余风险

- **删除不级联**：`delete_thread(main)` 不清理 `{main}:sub:*` 子线程
  （RoutingCheckpointer 按 tid 独立 `.db`，残留无害但累积）；`/sessions`
  枚举应过滤 `:sub:` 线程。均为已知缺口，不在本 ADR 范围内（后续 issue）。
- **崩溃窗口**：双账本纯内存，主图 park 后进程崩溃则 ledger 丢失；再浮现
  依赖下次 task 工具调用 fresh invoke 的 `get_state` 探针，**app 启动不会
  自动恢复悬挂子代理审批**（用户需重新发起该子代理任务才浮现）。
- **base3 复刻漂移**：三处偏差（profile extra / prompt caching /
  excluded-middleware）随 deepagents 版本升级可能失配，升级时需同步
  `_build_inner` 与上游 `create_sub_agent` 的 base3 构造。
- **GP 提示词版本敏感**：压制自动 GP 继承 `deepagents.subagents` 的
  常量（GENERAL_PURPOSE_SUBAGENT），上游改动直接传导。
- **并发边界**：同一 main tid 并发两路子代理任务时 ledger 单槽位
  （main tid 键控）后挂起覆盖先挂起——与主图 HITL 单挂点同假设，
  当前 UI 回合串行化门下不可达。