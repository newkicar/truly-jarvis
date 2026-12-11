# ADR-0026: checkpoint 保留策略 GC + 子代理线程清理（checkpoint-retention-gc）

**状态:** 已接受（2026-12-11）

## 背景

故障链（Issue #143）：P0 输入护栏堵住「单轮无限步」之后，存量膨胀仍无封顶——
305MB 单快照 × 2246 步 → `checkpoints` 快照 188GB（实测值，含 SQLite 存储放大），
另 +49GB `writes` + 28GB session WAL。两个放大面：

1. **checkpointer 无保留策略**：LangGraph 模型下每步落一个全量 checkpoint，
   `RoutingCheckpointer` 按线程各占一个 `.db`（ADR-0024），文件只增不删；
2. **子代理线程永不清理**：子代理经 `RoutingCheckpointer` 写独立 `.db`
   （`src/checkpoint_router.py`），task 结束后线程行数据与独占 `.db` 原样保留，
   大负载只是从主库搬家到子库，膨胀依旧。

目标：给 checkpoint 存储装保留策略封顶，热状态（checkpoint）有界；
冷档案（`conversation_history` JSONL + media 目录）另行长期保存，二者分离。

## 决策

改动在 `src/checkpoint_gc.py`（新）、`src/checkpoint_router.py`（`purge_thread`）、
`src/subagent_hitl.py`（M5 清理挂点）、`src/config.py`（`execution.checkpoint_keep`）、
`src/commands.py` + `src/slash_completion.py`（文案）、`src/main.py` / `src/gui/runtime.py`
（启动挂点）。

### ① `gc_thread`：按 (thread_id, checkpoint_ns) 分链，保留最近 N，成对删

`gc_thread(db, thread_id, keep)` 保留该线程每条 ns 链最近 `keep` 个
checkpoint（`rowid DESC`），删除更旧者及其对应 `writes`——**先删 writes 后删
checkpoints，500 条/块单事务成对删除**，防孤儿 writes。缺文件/缺表/异常 → 0
不抛（GC 永不向调用方冒泡）；`PRAGMA wal_checkpoint(TRUNCATE)` 尽力折叠 WAL。
`gc_all(dir)` 遍历顶层 `*.db` 逐库修剪（`archived/` 子目录不参与），逐文件
容错，返回 `{"files", "threads", "removed_checkpoints", "errors"}` 报告。

### ② 三触发点 + `execution.checkpoint_keep`（默认 50）

- **触发点 1（启动）**：`main.py` / `gui/runtime.py` 各一行
  `checkpoint_gc.spawn_gc(checkpoint_db.parent, keep)`；`spawn_gc` 幂等（目录键控
  注册表 + `keep_box` 热更新 + daemon 线程，重复调用只更新 keep）；
- **触发点 2（空闲 30min）**：daemon 自驱动，`commands.finalize_turn` 体首挂
  `note_activity()` 重置空闲计时，双门控（距活动 ≥ idle 且距上次跑 ≥ idle）；
- **触发点 3（P0 高水位）**：`on_high_watermark(dir, keep)` 一行入口（#144-D
  接缝，P0 报警处自动调 `gc_all`；本工单只交付入口，接线属后续单点改动）；
- 配置 `execution.checkpoint_keep` 默认 50，clamp 1..10000，非整数回落 50。

代价（明示）：`/undo` / `/replay` / `/fork` / `/rollback` / `/history` 限定最近
50 个边界点；`commands.py` 帮助行与无效序号提示、`slash_completion.py` /history
行文案同步（「GC 仅保留最近 50 个边界点」），避免用户误判为 bug。

### ③ M5：子代理线程清理（双条件 + 独占 `.db` 四文件删）

删除条件写死两条：**task 正常返回 且 子状态无 pending interrupt**（
`subagent_hitl._cleanup_sub_thread`，fail-safe：`get_state` 异常不删、残留
pending 不删）。悬挂 HITL 审批期间不删——重启后审批卡片依赖子线程
checkpoint 再水化（承 ADR-0024）。删除动作 = `RoutingCheckpointer.purge_thread`：
先 `delete_thread`（删两表行 + `.meta.json` 侧车），再 `scan_checkpoint_file`
复查——文件仍含其他 tid 行（共享/遗留）→ 保留文件返回 False（零误删）；
已空 → 摘 `_file_map`/`_file_owners` 登记 + unlink 四文件
（`.db` / `-wal` / `-shm` / `.meta.json`，缺者容忍）→ True。未知 tid → False
零写；全程异常仅 warning。无 `purge_thread` 能力的 checkpointer 回落
`delete_thread`（行级删除，不删文件）。先例：`scheduler.py` 的 `sched-*`
线程 `delete_thread` 清理。

### ④ 热/冷分离

checkpoint = **有界热态**（GC 封顶 50 边界点）；`conversation_history` JSONL
+ media 目录 = **冷档案**，不入 GC。`RoutingCheckpointer.archive_thread`
移入 `archived/` 的线程不被 `gc_all` 的顶层 `*.db` 枚举，天然豁免。

## 参照

- **codex** append-only JSONL、**opencode v2** 事件式存储：「不按步全量快照」
  是业界方向。jarvis 保留 LangGraph checkpointer 存储模型——`/undo` `/fork`
  `/replay` `/rollback` 与会话回退（checkpointer + thread_id + checkpoint_id）
  依赖该模型——只改输入护栏与保留策略，不迁移存储模型。
- 先例：`src/scheduler.py` `sched-*` 线程用毕 `delete_thread` 清理（避免污染
  `/sessions` 历史）；本 ADR 将其推广为「子代理线程同理」的通用纪律。
- `spawn_gc` 幂等 + daemon：目录键控注册表保证同进程多入口（CLI + GUI）
  共享一个 GC 线程；`keep_box` 热更新支持「always approve」式运行中改配置。

## 后果

- `/undo` 等四命令 + `/history` 的可见深度封顶 50（可配）；更早的边界点
  被 GC 清理后，提示语明示「已被 GC 清理」而非静默报错；
- 子代理每轮 task 结束多一次 `purge_thread`（行删 + 文件删，微秒级）；
  悬挂 HITL 场景零额外成本（不删）；
- `checkpoints` / `writes` / WAL 体积被封顶在 ~50 边界点 × 快照大小量级；
  305MB × 2246 步的 188GB 故障链不再复现。
