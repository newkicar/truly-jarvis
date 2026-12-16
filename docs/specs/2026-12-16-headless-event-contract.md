# JARVIS Headless 事件契约：统一 turn/session/approval/event API（Issue #189）

- 日期：2026-12-16
- 分支：`w1a/issue-187-spec`（基线 f33d00e = main，含 #187 spec commit fd99820）
- 交付性质：设计 spec（对标 Codex App Server），零代码改动；实施按 §7 缺口另拆票
- 上游 ADR：`docs/adr/0012-headless-adapter-contract.md`（2026-11-03 已接受），本文档为其**事件/审批契约扩展**，不修改、不推翻该 ADR 的任何已接受决策

## 1. 背景与盘点（实读为准）

### 1.1 现有 headless 面（已存在，不重复建设）

| 面 | 位置 | 契约要点（实读） |
|---|---|---|
| 薄工厂 `create_jarvis(workspace, checkpointer=None, *, model, store, env_overrides, permission_state, mcp_tools, profile_id, task_id, project_id, session_id)` | `src/agent.py` L796（ADR-0012） | 唯一目录参数；引擎永不 `os.chdir`/cwd 探测（`tests/test_phase_a_adapter.py` 守门）；checkpointer 由调用方注入（Local Dots 传 `SqliteSaver`，thread_id=task_id）；`import src.agent` 断言 `"textual" not in sys.modules`；包入口 `from jarvis import create_jarvis`（PEP 562 懒加载） |
| 进程内运行时 `JarvisRuntime.create` / `RuntimeHandle` | `src/jarvis_runtime.py`（ticket 06） | `invoke(msg) -> dict`（§12.2 九键：runtime_id/profile_id/profile_version/task_id/session_id/status/result/artifacts/memory_candidates/usage 中 result/usage 双键 + status）；`stream(msg)` yield 原生 `stream_events(version="v3", control=RunControl())` 事件，**生成器提前 break = 取消**（GeneratorExit → audit `cancelled`）；`resume()` 仅当显式注入 checkpointer，否则 RuntimeError；`close()` 幂等；生命周期事件 `worker_started/completed/failed/cancelled` 经 `_emit`；`agent_runs` 审计行（audit 失败不破坏 run） |
| GUI 面 | `src/gui_main.py` | 仅 `_run_wizard(app)` + `main(argv)` 两函数（PySide6 向导，CI offscreen 场景）；不另造事件通道 |
| TUI/CLI 共享内核 | `src/commands.py`(132.6K) + `src/streaming.py`(48.2K) | `consume_stream_events` 消费 `stream.interleave("messages","tool_calls","subagents")`；HITL 决策经 `collect_interrupt_decisions` + resume 结构 `{"decisions": [...]}`（langchain `HumanInTheLoopMiddleware._process_decision` 契约，决策形状全工具统一 `["approve","reject","edit"]`，tui-ux11）；`RunControl.request_drain("user-cancel")` 排空语义（ADR-0008） |
| 外部 embedder | 姊妹仓 local_dots `adapters/jarvis.py`（不在本仓） | 纪律：只允许 `from jarvis import create_jarvis` + `.ainvoke(...)`，禁 import `src.*` 内部模块 |

### 1.2 现状缺口（本 spec 要补的三块）

1. **事件分类学不统一**：`stream_events(v3)` 原始事件（messages/tool_calls/subagents 三类 interleave）、`jarvis_runtime._emit` 生命周期事件（worker_*）、GUI/TUI 各自渲染层事件并存；嵌入方需直接消费 langgraph v3 原始事件，无稳定顶层分类（v3 事件结构属 langgraph 内部 API，升级即漂移面）。
2. **审批 API 无进程内结构**：现有 HITL 审批只有 TUI Modal（4 按钮 + 前缀/编辑）与 CLI 键选两条交互路径；headless embedder 若需审批，目前只能走 `permission_state` 预置 allow 规则或整线程 YOLO，缺「收到结构化审批请求 → 回传结构化决策」的进程内 API。
3. **cancel 语义只有两种**：生成器 break（stream 路径）与 RunControl drain（consume 路径）；`invoke`（同步）路径无法中途取消。统一 cancel 句柄未定义。

## 2. 最小 API（进程内优先；JSON-RPC 仅按需薄封装）

### 2.1 事件分类学（顶层稳定，映射到原生事件）

| 事件 | 载荷键 | 来源映射 |
|---|---|---|
| `turn_started` | `{thread_id, turn_id, model}` | `stream_events` 首帧前合成 |
| `text_delta` | `{delta, turn_id}` | interleave `"messages"` → `iter_text_deltas`（streaming.py 既有） |
| `tool_call` | `{name, args, tool_call_id, status: started/completed/failed, result_summary}` | interleave `"tool_calls"` + 结果帧 |
| `subagent` | `{name, status: started/running/completed, depth}` | interleave `"subagents"`（`_SUBAGENT_ACTIVE/_DONE` 既有集合） |
| `approval_request`（§2.2 新增） | `{request_id, thread_id, tool, args, rule, prefix}` | HITL interrupt（`interrupt_on`）触发时合成 |
| `turn_completed` / `turn_cancelled` / `turn_failed` | `{status, usage, result?, error?}` | 终态帧；usage 口径 = `usage_acc`（streaming.py #24 既有） |

稳定性承诺：上表 7 类事件为**本仓顶层契约**（版本化：事件 payload 只增键不改键）；langgraph v3 原始事件降级为内部实现，嵌入方不再直接消费。原生事件不可用时（降级路径）`text_delta` 退化为整块消息帧，事件类不变。

### 2.2 审批 API（结构化 approval）

- `ApprovalChannel`（进程内回调注入 `create_jarvis`/`JarvisRuntime.create`，新可选参数，缺省 = 现行为零变化）：
  - 请求：`on_request(ApprovalRequest)` → 嵌入方返回 `ApprovalDecision(kind, tool_call_id)`，`kind ∈ {approve, reject, edit, approve_prefix}`，`edit` 携带新 args、`approve_prefix` 携带前缀（映射既有 `permissions.extract_command_prefix` + `approve_prefix` 写回语义，ADR-0006）。
  - 决策转 `{"decisions": [...]}` resume 结构复用 `collect_interrupt_decisions` 既有逻辑，不改 langchain 契约。
- 与 `permission_state` 的优先级：规则 allow/deny 与 YOLO 先于审批请求（自动放行/拒绝不发 `approval_request`）；仅 ask 且无 always-approve 命中才发请求。

### 2.3 cancel 句柄

- `RunControl`（ADR-0008 既有）为唯一取消原语：`handle.stream` 生成器 break 与 `control.request_drain("user-cancel")` 归一到同一语义（当前命令/步骤跑完即停、不进韧性重试、finalize_turn 照常）。`invoke` 同步路径提供 `invoke(msg, control=)` 透传，使同步路径也可中途取消（缺口 3 补齐，实现另拆票）。

### 2.4 示例调用（start / cancel / resume / 消费结构化事件）

```python
# 进程内（Local Dots dispatcher）
from jarvis import create_jarvis
agent = create_jarvis(workspace, checkpointer=SqliteSaver("data/checkpoints.db"),
                      task_id="task-42")          # thread_id
from src.jarvis_runtime import JarvisRuntime        # ticket 06 面
handle = JarvisRuntime.create(profile_id, workspace=workspace,
                              checkpointer=SqliteSaver("data/checkpoints.db"),
                              task_id="task-42")
for ev in handle.stream("把 X 做完"):              # §2.1 顶层事件
    if ev.type == "text_delta":  ...
    if ev.type == "approval_request":
        ev.decide(ApprovalDecision("approve"))     # 嵌入方回传
# 取消：for 循环 break（生成器协议）或持有 RunControl 显式 request_drain
result = handle.resume() if restarted else handle.invoke("继续")
```

### 2.5 JSON-RPC（按需，不预先建设）

本 spec **不要求**网络服务：JSON-RPC 仅是未来跨进程嵌入的薄封装，方法映射 = `open/close/invoke/stream/resume/cancel` + 事件多播（§2.1 七类）+ 审批回传（§2.2）。触发条件：出现「嵌入方与引擎不同进程且必须」的实证需求前不实现（对齐 issue 验收「不要求先建网络服务」）。

## 3. 与现有 embedder 的兼容（ADR-0012 显式声明）

- `create_jarvis` 既有 7+5 参数与返回契约**一字不动**；§2 全部新能力为**新增可选参数/新增事件层**，缺省路径行为 = 现状（缺省零变化原则，同 ADR-0012 决策 1「不引入新装配逻辑」精神）。
- local_dots 现行 `adapters/jarvis.py`（`create_jarvis + .ainvoke`）无需任何改动即可继续工作；§12.2 invoke dict 九键不变。
- 调用方纪律（禁 import `src.*` 内部）保持：§2.1–2.3 的顶层事件与 ApprovalChannel 须随实施票落到**包公开入口层**（`jarvis` 包导出），不要求 embedder 触碰 `src.jarvis_runtime` 内部路径。
- 已知边界沿用 ADR-0012：`/memories/` 全局解析、同 workspace 多会话无互斥（dispatcher 串行化）——本 spec 不改。

## 4. 实施边界与拆票建议（review/exec 独立，按缺口另拆）

| 票 | 内容 | 依赖 |
|---|---|---|
| T1（事件层） | §2.1 顶层事件分类学 + `stream`/`invoke` 输出归一（`jarvis_runtime` 内实现，TUI/CLI 渲染层逐步切顶层事件） | 无 |
| T2（审批通道） | §2.2 ApprovalChannel（`create_jarvis` 可选参数 + 包入口导出） | T1 |
| T3（取消归一） | §2.3 `invoke(control=)` 透传 + cancel 语义文档化 | 无 |
| T4（review/exec 独立能力） | 对标 Codex App Server 的 review/exec 独立面——**本 spec 明确不覆盖**，按审计缺口另拆票 | T1/T2 |
| T5（JSON-RPC，按需） | §2.5 薄封装 | 出现跨进程实证需求 |

T1–T3 为实施票（另拆，非本 commit）；T4/T5 保持 spec-only 状态。

## 5. 红线与约束回显

- 不扩大范围：本文档 = 契约设计，零 src/ 改动；网络服务不建（§2.5 触发条件）。
- 不改变无关功能：缺省零变化原则贯穿 §2–§4；TUI/CLI 既有路径（Modal/键选）保留，顶层事件为并行新面。
- 未复现的风险不当已确认缺陷：langgraph v3 事件结构稳定性、RunControl 跨 langgraph 版本兼容，均标注为升级期需回归项，不在本文档下结论。
- 独立交付：与 #187 spec 同 PR（docs 型，两文件）；实施票 T1–T3 各自独立 PR。
- 测试命令及结果记录（文档型交付 = 阅读/核对记录）：
  - `docs/adr/0012-headless-adapter-contract.md` 全文实读 → §1.1/§3 契约要点；
  - `src/jarvis_runtime.py` L38–288 实读（class/方法 + invoke/stream/resume/close 体）→ §1.1/§2.3/§2.4；
  - `src/gui_main.py` 函数清单实读（2 函数）→ §1.1 GUI 面；
  - `src/streaming.py` interleave/usage_acc 事件面（#187 spec §1.3 已实读）→ §1.2 缺口 1 依据；
  - `rg "Local Dots|local_dots"` 全仓 → 外部 embedder 仅在 ADR 与 agent.py docstring 引用，本仓无本地实现。

## 6. 验收对照（issue #189 原文逐条）

| 验收 | 本文档位置 |
|---|---|
| ADR 明确兼容现有 embedder | §3（一字不动 + 缺省零变化 + 调用方纪律保持） |
| 示例调用可 start/cancel/resume 并消费结构化事件 | §2.4（break 取消 / resume / 顶层事件消费 / 审批回传） |
| 不要求先建网络服务 | §2.5（触发条件门禁）+ §5 红线 |
| 独立 review/exec 能力按缺口另拆票 | §4 T4（本 spec 不覆盖） |
| 先固定 HEAD、读 AGENTS.md/相关 ADR、查重建基线 | 基线 f33d00e；ADR-0012 全读；查重 = §1.1 盘点表（无重复建设项） |
| 未复现风险不当已确认 Bug；优先复用原生能力 | §1.2/§5（RunControl、iter_text_deltas、_process_decision 全部复用既有实现） |
| 不扩大范围、不改变无关功能、独立 PR、记录测试命令及结果 | §5 + 本 PR（docs 型，与 #187 同 PR） |
