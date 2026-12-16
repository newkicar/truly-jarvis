# JARVIS × Deep Agents 原生复用与代码减法证据矩阵（Issue #187）

- 日期：2026-12-16
- 分支：`w1a/issue-187-spec`（基线 f33d00e = main）
- 交付性质：研究型文档（阅读/核对记录），零代码改动、零测试改动
- 范围声明：仅对比 **固定版本 deepagents 0.7.6** 的公共接口；**候选上游版本（0.7.7+）行为全部未核对**，文中一律标注「未证实」，不作为已确认缺陷或已确认能力

## 1. 背景与阅读边界

### 1.1 固定版本与对比基线

- 主库 `deepagents` 固定 0.7.6（项目权威记录：AGENTS.md「关键技术决策」；site-packages 位于 `D:\python_env\Lib\site-packages\deepagents`）。
- 项目既定原则（AGENTS.md）：**复用 deepagents 原生工具**（ls/read_file/write_file/edit_file/glob/grep/execute/task），不重造轮子；主代理 + 子代理经原生 `task`/SubAgent 机制。
- 本轮阅读边界（用户指示「够用即止，停读开写」）：
  - 已实读：`docs/specs/` 两篇既有文档的标题结构；`src/` 全目录文件清单（名称+字节数）；`src/agent.py`（`build_agent` L392 签名、主代理 middleware 堆 L484–741、`create_jarvis` L796 headless 入口与 docstring）；`src/streaming.py`（`consume_stream_events` L431 与 `stream.interleave("messages","tool_calls","subagents")` 事件消费）；`src/jarvis_runtime.py`（L0–60：`create_jarvis(profile_id=…)` 包装、`handle.invoke/stream/resume/close` 契约、engine="deepagents"）。
  - **未执行**（被停读指令中断，列为未证实项 U1）：deepagents 0.7.6 site-packages 的 middleware 类全清单核对（`rg -n "class .*Middleware|def create_deep_agent" D:\python_env\Lib\site-packages\deepagents`）。
  - 前代理已确认 deepagents 0.7.6 原生事实（site-packages 批量读过，见任务简报）；本矩阵中引用该事实的行标注「前代理核对记录」。

### 1.2 自定义模块清单（以 `src/` 实读文件清单为准，按功能分组）

| 分组 | 模块（字节数） | 与 deepagents 原生重叠度初判 |
|---|---|---|
| 代理装配 | `agent.py`(45.8K) | 高（原生 create_deep_agent + middleware 堆装配层） |
| headless 入口 | `jarvis_runtime.py`(13.3K)、`create_jarvis`(agent.py L796，ADR-0012) | 无重叠（嵌入器契约层） |
| 流式/HITL 消费 | `streaming.py`(48.2K)、`tool_call.py`(1.4K) | 无重叠（原生 stream_events v3 的消费者） |
| 子代理 | `subagents.py`(8.4K)、`config_agents.py`(3.6K)、`subagent_hitl.py`(17.5K) | 中（原生 SubAgent 机制的 spec 映射层） |
| 技能 | `jarvis_skills.py`(2.8K)、`skill_discovery.py`(7.1K)、`skill_paths.py`(5.8K)、`profile_skills.py`(13.6K) | 中（原生 SkillsMiddleware 的多根/过滤扩展） |
| MCP | `mcps.py`(10.8K) | 无重叠（langchain-mcp-adapters，框架外） |
| 韧性 | `resilience.py`(43.3K)、`context_compaction.py`(6.5K)、`sanitize_history.py`(11.0K)、`system_context_enforcer.py`(7.9K)、`system_head.py`(2.5K) | 低（自定义行为，原生无等价；原生缺失未证实） |
| 执行/Shell | `shell_backend.py`(16.0K)、`exec_tiers.py`(13.4K)、`hard_sandbox.py`(26.0K)、`soft_sandbox.py`(11.4K)、`file_guard.py`(4.0K)、`media_guard.py`(4.1K) | 中（原生 LocalShellBackend 的 Windows 行为加固） |
| 权限/HITL 规则 | `permissions.py`(57.0K)、`permission_hooks.py`(6.1K)、`plan_mode.py`(6.4K) | 中（原生 HumanInTheLoopMiddleware 契约上的规则引擎） |
| 写边界/快照 | `vault_guard.py`(4.3K)、`inbox_snapshots.py`(6.0K)、`inbox_snapshot_middleware.py`(2.9K) | 无重叠 |
| 检查点 | `checkpoint_router.py`(33.1K)、`checkpoint_gc.py`(10.7K) | 低（原生 checkpointer 之上的路由/高水位 GC） |
| 界面/杂项 | `tui*.py`、`commands.py`(132.6K)、`scheduler.py`、`goals.py`、`plugins.py`、`proxy_*.py`、`marketplace.py` 等 | 超出 #187 减法范围（交互层，与 deepagents 无重叠） |

主代理 middleware 堆（agent.py L484–741 实读）：`ToolErrorBoundaryMiddleware`、`ToolResultGuardMiddleware`、`SanitizeHistoryMiddleware`、`CodeInterpreterMiddleware`（可选导入，L29 置 None 降级）、`TodoListMiddleware`（原生类挂载，L661）、`PlanModeMiddleware`、`SideTaskGuardMiddleware`、`MediaGuardMiddleware`（条件）、`WorkspaceFileGuardMiddleware`（profile 条件）、compaction（`build_compaction_middleware`）、`StepBudgetMiddleware`、`StagnationGuardMiddleware`、`NoProgressGuardMiddleware`、`DoomLoopMiddleware`、`JarvisSkillsMiddleware`、`InboxSnapshotMiddleware`、`MessageQueueJumpInMiddleware`、`SystemHeadMiddleware`、`build_permission_deny_middleware`、`DeprecatedPathMiddleware`、`SystemContextEnforcerMiddleware`、`VaultWriteGuardMiddleware`。

### 1.3 事件形状（`stream_events` v3 实读结论）

`streaming.consume_stream_events` 消费 **原生** `agent.stream_events(v3)` 的 `stream.interleave("messages", "tool_calls", "subagents")`：
- `kind == "messages"`：消息项，`iter_text_deltas` 提取字符串 delta（跳过 tool_call 块）；
- `kind == "tool_calls"`：工具调用项；
- `kind == "subagents"`：带 `.status` / `.name` 属性，`_SUBAGENT_ACTIVE` / `_SUBAGENT_DONE` 集合驱动深度计数；
- 取消 = `control.request_drain("user-cancel")`（ADR-0008 RunControl 排空语义），`GraphDrained` 上抛不进韧性重试。
- `jarvis_runtime.RuntimeHandle.stream(message)` 直接透出上述 v3 事件，`invoke` 返回 §12.2 审计 dict。

## 2. 证据矩阵

图例：结论 ∈ {保留, 简化, 替换, 删除}；「未证实」= 本轮未复现、不视为已确认事实（#187 验收要求）。候选上游列本轮一律「未证实」（未核对 0.7.7+/dev）。

| # | 模块/能力 | 我们实现（src/ 实读） | deepagents 0.7.6 原生对应物 | 候选上游行为 | 结论 | 等价依据 | 迁移风险 | 预期净代码变化 |
|---|---|---|---|---|---|---|---|---|
| 1 | 文件工具集 + backend 路由 | `agent._make_backend`(L260) 装配原生 CompositeBackend；`tools.py`(4.2K) 仅分层搜索策略 | 原生 FilesystemBackend / CompositeBackend / LocalShellBackend + 原生 7 件工具（ls/read/write/edit/glob/grep/execute） | 未证实 | **保留**（已是原生） | 已证实：项目原则「复用原生工具不重造轮子」+ `src/` 清单无同名重复实现 | 低（无改动） | 0 |
| 2 | TodoList 挂载 | `agent.py` L661 直接挂载 `TodoListMiddleware()`（原生类） | 原生 | 未证实 | **保留**（无减法） | 已证实：挂载对象为原生类，零自定义代码 | 低 | 0 |
| 3 | 流式/HITL 消费层 | `streaming.py` + `jarvis_runtime.py` 消费原生 stream_events v3（§1.3 实读） | 原生 stream_events(v3)/interleave/RunControl drain | 未证实 | **保留**（无减法） | 已证实：本层为纯消费者，非重复实现 | 低 | 0 |
| 4 | `InheritedEnvShellBackend`（shell_backend.py，16K） | 强制继承环境 + mbcs 解码容错 + 虚拟前缀守卫 + L1 Windows 多行静默截断预拦截（exit 1 + 指引） | 原生 LocalShellBackend：0.7.6 无 Windows 多行处理（前代理核对记录 + AGENTS.md 事故根因：默认 `inherit_env=False` 致 Windows 空 PATH 事故） | 未证实：候选版本是否修 inherit_env / 多行 | **保留** | 已证实**不等价**：换原生即回归 Windows PATH/多行两大实证事故 | 高（直接替换=回归） | 0（候选版本证实等价方可删 8–12K） |
| 5 | 韧性五件套（resilience.py 43K：ToolErrorBoundary / DoomLoop / StagnationGuard / NoProgressGuard / StepBudget） | 3 次软引导 / 5 次硬熔断（wrap_tool_call 预检）/ thread×工具两级状态 / max_steps 预算替代硬编码 recursion_limit | 原生无等价（**缺失本身未证实**，U1）；langgraph `recursion_limit` 为原生但语义不同 | 未证实 | **保留** | 行为差异已证实（自定义检测器看结果指纹，非步数）；原生缺失未证实故不表述为「上游没有」 | 低 | 0 |
| 6 | `SanitizeHistoryMiddleware`（sanitize_history.py，11K） | 400 自愈：清除 invalid_tool_calls 及悬挂 tool_call_id、剥离 thinking/refusal 块非字符串 id | 无原生对应（Rust 代理网关严格 serde 系网关特有故障面） | 未证实 | **保留** | 行为差异已证实（网关 400 实证记录，AGENTS.md 2026-10-30 段） | 低 | 0 |
| 7 | `JarvisSkillsMiddleware`（jarvis_skills.py，2.8K，`SkillsMiddleware` 子类） | 按 manual-only（`disable-model-invocation`）标记过滤 metadata 后走原生模板填充 | 原生 SkillsMiddleware（单根发现） | 未证实：原生是否支持 manual-only 过滤 | **简化（条件）** | 等价仅当原生支持过滤（未证实，U2）；原生不支持则维持子类 | 低 | 条件 -2.8K（未证实） |
| 8 | 三层技能发现（skill_paths + skill_discovery + profile_skills ≈ 27K） | 共享 `~/.agents/skills`（最低只读）+ 用户全局 `~/.jarvis/skills` + 项目 `.jarvis/skills/` 三层根；fuzzy 补全四档 | 原生单根技能发现 | 未证实：候选版本是否多根 | **保留** | 差异已证实：多根 + 只读挂载语义为自定义 | 中（合并根会破坏跨项目共享语义） | 0 |
| 9 | 子代理装配（subagents.py + config_agents.py ≈ 12K） | researcher/knowledge_keeper spec + `jarvis.json` agents 段追加自定义子代理（不可覆盖内置、不开任意 tools） | 原生 SubAgent 机制 / `task` 工具 | 未证实：spec 样板冗余度（U4） | **保留**（简化候选） | 已证实：本层只做「配置→原生 spec 映射」；可删冗余量未证实 | 低 | 0–2K（未证实） |
| 10 | MCP 加载（mcps.py，10.8K） | `load_mcp_tools`（langchain-mcp-adapters>=0.3.2，server 前缀命名，失败跳过+警告） | 无原生对应（MCP 适配在框架外独立包） | 未证实 | **保留** | 无原生替代物（前代理核对记录：0.7.6 不捆绑 MCP） | 低 | 0 |
| 11 | HITL 规则引擎（permissions.py，57K） | allow/ask/deny 规则集 → 原生 `interrupt_on` 转换 + `PermissionDenyMiddleware` 预拦截 + 前缀 always-approve + 线程级 YOLO + 只读启发式表 | 原生 HumanInTheLoopMiddleware 的 interrupt/resume 契约（`_process_decision` 决策形状：approve/reject/edit） | 未证实 | **保留** | 已证实：resume 决策形状与原生 `_process_decision` 契约一致（tui-ux11 修复记录，`["approve","reject","edit"]` 全工具统一）；规则引擎本身为差异化 | 高（规则引擎是 JARVIS 权限模型核心） | 0 |
| 12 | Plan/Act 双模式（plan_mode.py，6.4K） | Plan 模式拦 write/edit/delete + system 注入规划约束（wrap 层，不入历史） | 无原生对应（opencode 风格模式，非框架概念） | 未证实 | **保留** | 行为差异已证实 | 低 | 0 |
| 13 | 沙箱/守卫族（hard_sandbox 26K + soft_sandbox 11.4K + exec_tiers 13.4K + file_guard 4K + media_guard 4.1K + vault_guard 4.3K + inbox_snapshot* 8.9K + system_context_enforcer 7.9K + system_head 2.5K） | 安全边界 = HITL permissions + vault 写保护 + shell 虚拟前缀拦截（backend 不锁路径，#10 决策） | 无原生对应 | 未证实 | **保留** | 设计决策已证实（AGENTS.md #10 路径放开条目） | 低 | 0 |
| 14 | 检查点路由/GC（checkpoint_router 33.1K + checkpoint_gc 10.7K） | thread 路由（sched-\* 自动清理）+ checkpoint 高水位阈值（#144 只报警 + GC 路径） | 原生 checkpointer（SqliteSaver 由调用方注入，headless 契约 ADR-0012） | 未证实 | **保留** | 差异已证实：原生 checkpointer 无高水位 GC（原生缺失未证实，表述保留） | 低 | 0 |

## 3. 结论

### 3.1 可拆实施票清单（仅已证实等价项）

1. **确认项 C1（无需拆票）**：行 1/2/3 —— 文件工具、TodoList、stream_events v3 消费层**已是原生复用**，零自定义重复实现，减法空间为 0。建议仅将「已核实无重叠」记入 #187 收尾，**不开实施票**。
2. **可拆实施票：0 件。** 本轮所有「简化/替换」候选（行 4、7、9）的等价性均依赖未证实事实（候选上游行为 U3 / 原生过滤能力 U2 / spec 样板量 U4），按 #187 验收「只对已证实等价项提票」原则，**暂不拆任何实施票**。
3. 唯一在固定版本内可拆的低风险票（如中枢决定推进）：行 7 —— 若 U2 验证「原生 SkillsMiddleware 已支持 manual-only 过滤」，则 `jarvis_skills.py` 子类可降为纯 metadata 过滤注入（预期 -1~2.8K）；U2 未验证前不开票。

### 3.2 未证实项清单（不当已确认缺陷/能力）

| 编号 | 未证实内容 | 推荐复验动作（命令级） |
|---|---|---|
| U1 | 0.7.6 原生 middleware 全清单与职责（本轮停读中断） | `rg -n "class .*Middleware\|def create_deep_agent" D:\python_env\Lib\site-packages\deepagents` |
| U2 | 原生 `SkillsMiddleware` 是否支持 manual-only / disable-model-invocation 过滤 | 同 U1 定位后读 `SkillsMiddleware` 元数据契约 |
| U3 | 候选上游（0.7.7+/dev）：`inherit_env` 默认值、Windows 多行 shell 处理、doom-loop/stagnation 原生检测 | 升级 dev 依赖到隔离 venv 后复跑 L1/L2 行为探针（`tests/test_shell_backend`、`tests/test_resilience`） |
| U4 | subagent spec 样板冗余量（可删行数） | 对比 `subagents.py` spec 与原生 SubAgent 默认值逐字段 |
| U5 | 候选上游 CompositeBackend/技能发现是否多根 | U3 同一隔离 venv 内跑 `skill_paths` 契约测试 |

### 3.3 研究性结论（供中枢分票参考）

JARVIS 的自定义层与 0.7.6 原生面的重叠集中在「装配/映射/加固」三类，**核心韧性、权限、写边界、沙箱均无原生等价物**（原生缺失本身未证实，U1）；可减法的净收益集中在 shell_backend（8–12K）与 jarvis_skills（<=2.8K），且全部依赖候选上游验证。#187 建议拆两张后续票：① U1+U2 固定版本补证（半日）；② U3 候选上游隔离 venv 行为对照（1 日）。

## 4. 实施约束回显

- **不扩大范围**：本文档仅研究矩阵，零 src/ 改动、零测试改动；交互层（TUI/CLI/调度）超出 #187 范围不评。
- **不改变无关功能**：未触碰任何可执行路径；未 push、未开 PR。
- **独立交付**：单文件单 commit（`docs(specs): deepagents subtraction evidence matrix (#187)`）。
- **测试命令及结果记录**（文档型交付 = 阅读/核对记录）：
  - 命令 1：`git branch --show-current; git log --oneline -1; git status --short` → `w1a/issue-187-spec` @ f33d00e，工作区 clean；
  - 命令 2：`docs/specs/` 既有结构扫描（Select-String 标题行）→ 两篇既有文档标题/编号惯例确认（# 主标题 + 编号 ## 小节 + 标题尾注 Issue 号）；
  - 命令 3：`Get-ChildItem src -File` 全清单 → §1.2 模块分组依据；
  - 命令 4：`agent.py` L770–860 + middleware 堆 L484–741 实读 → §1.2 尾段 + 矩阵行 1/2/11；
  - 命令 5：`streaming.py` L430–470 + `jarvis_runtime.py` L0–60 实读 → §1.3 + 矩阵行 3；
  - 未执行（停读边界）：U1 的 site-packages 清单核对（原计划第 4 步），列入 §3.2。
