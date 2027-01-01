# Agent 队列状态表（第五批：#397 + #398，2027-01-01 开工）

> 状态：⬜ 未开工 / 🔵 进行中 / 🟡 待验证 / 🟢 已交付（PR 合并 + Issue 关闭）/ 🔴 阻塞

## 队列总览

| Worktree | 泳道 | Issue | 依赖（前置，已合入） | 状态 |
|---|---|---|---|---|
| `wt-397-gc-leak`（分支 `fix/issue-397`） | A：测试卫生 | #397 checkpoint GC daemon 线程跨测试泄漏 → 本机全量原生崩溃（#143/#253 族复发） | 无（#143/#253 已关闭合入） | 🟢 **已交付**——[PR #409](https://github.com/newkicar/truly-jarvis/pull/409) squash 合并 `1425aca`（2027-01-01T10:42Z），Issue #397 经 `Fixes` 自动关闭，worktree/分支已清理，合并后 main 复验全绿 |
| `wt-398-gitignore`（分支 `fix/issue-398`） | B：gitignore 覆盖判定 | #398 ensure_gitignore 不识别更宽规则包含 → 冗余追加弄脏树 + 反选冲突 | 无（#216 已关闭合入） | 🟢 **已交付**——[PR #408](https://github.com/newkicar/truly-jarvis/pull/408) squash 合并 `99b273d`（2027-01-01T11:15Z），Issue #398 经 `Fixes` 自动关闭，worktree/分支已清理，合并后 main 复验全绿 |

## 并行度与冲突分析

- 开放 Issue 仅 #397/#398 两个，互不依赖、文件面零交集 → **并行度 2**（2 worktree / 2 泳道 / 2 PR）。
- #397 文件面：`src/checkpoint_gc.py`、`tests/test_checkpoint_gc.py`、`tests/test_issue_253_lifecycle.py`、可能触及 checkpoint fixture 所在测试文件。
- #398 文件面：`src/project_paths.py`、`tests/test_project_paths_gitignore.py`、`tests/test_project_init_gitignore.py`。
- 两者均不触装配面（agent.py/streaming.py/commands.py/gui/runtime.py），无需 `check_surface.py`；若开发中发现触及装配面则必跑。
- 主仓库现存未提交 `M .gitignore` = #398 特性运行时自动追加的工件（issue 正文已核实）→ **#398 合并后**在主仓库还原该工件并复验 `ensure_gitignore` 零追加（不在开工前动，保留为问题证据）。

## 验收标准（AC 摘要，完整版以 Issue 正文为准；开工前已具备，满足「无 AC 不开工」）

### #397（泳道 A）
1. **根因修复**：checkpoint 相关测试 fixture teardown 统一清理（`stop_gc()`/清 `_REGISTRY`），每测试后无残留 `jarvis-checkpoint-gc-*` 线程。
2. **自动检查（复发升级要求，必做）**：新增线程泄漏断言测试——错误示例（故意漏 `stop_gc`）红、正确示例（teardown 清理）绿、不误伤；登记 `docs/RULES.md`（同类错误第二次出现的纪律）。
3. `python -m pytest tests/test_checkpoint_gc.py -q` 全绿；`tests/test_issue_253_lifecycle.py` 单文件跑全绿。
4. `python scripts/check.py --fast` 全绿；全量套件不新增失败（预存已知失败族除外）。
5. 证据要求：线程泄漏断言的红→绿输出、checkpoint 相关套件输出、check.py 输出、PR 内附。

### #398（泳道 B）
1. **覆盖判定识别包含**：已含 `.jarvis/` 的 `.gitignore` 上运行 `ensure_gitignore` 零追加（对本仓库实证 `git status` 干净）；优先用 `git check-ignore` 或前缀包含逻辑，避免手写 gitignore 语义。
2. **不产生 shadow 反选的裸 `memory/`**（或覆盖判定使其不追加）。
3. **回归测试（必做）**：错误示例拦住（含 `.jarvis/` 仍追加 = 红）+ 正确示例不误伤（缺规则时正常补齐、用户规则不动）。
4. `python -m pytest tests/test_project_paths_gitignore.py tests/test_project_init_gitignore.py -q` 全绿；`python scripts/check.py --fast` 全绿。
5. 证据要求：对本仓库实跑零追加的 `git status` 输出、回归测试红→绿输出、check.py 输出、PR 内附。

## 执行顺序与 PR 策略

1. 两泳道并行开工（不同 worktree、文件面零交集）；各自独立开发 → `check.py --fast` 绿 → push + 提 PR（`Fixes #397` / `Fixes #398`，正文含 AC 逐条勾选 + 证据 + 检查结果 + 遗留）。
2. 每 PR 由**独立验证 Agent**（与开发不同实例）实跑逐条核 AC，结论绑定 head SHA（PASS / PASS+NOTES / FAIL）；FAIL 退回开发修复后重验。
3. CI 三绿（ubuntu test / windows test-windows / lint）后进合并队列；**合并动作需人确认**（仓库约定，`docs/agent-workflow.md` §8）。
4. 合并后验证 main（check.py + 定向套件）→ 清理 worktree/分支 → 回填本表与交付报告 → 输出交付报告。
5. 纠错记 `docs/agent-mistakes.md`；同类错误第二次出现须附自动检查并登记 `docs/RULES.md`（#397 本身即复发升级案例，其自动检查为必交付项）。

## 交付记录（合并后回填）

| Issue | PR | 合并 SHA | 验证结论 | 测试结果 | 遗留 |
|---|---|---|---|---|---|
| #397 | [#409](https://github.com/newkicar/truly-jarvis/pull/409)（head `af179b3`） | **`1425aca`**（squash，2027-01-01T10:42:51Z） | **PASS @ `af179b3389…`**（独立验证 Agent 全亲自实跑：AC 5 条全过 + 自建探针独立复现泄漏形态/红绿取证 + 范围审计装配面零触碰 + 声称抽查属实；报告 issuecomment-8278457645） | 定向 20 passed（leak 4 + gc 11 + 253 lifecycle 5）；`check.py --fast` PASSED；CI 三绿（lint 13s / windows 2m48s / ubuntu 全量 16m49s）；**合并后 main 复验全绿**（`1425aca` 上 check PASSED + 20 passed） | `_REGISTRY` 上限/单线程复用（issue 可选项）未做——生产每进程仅 spawn 一次，测试侧已根治，加上限改 spawn 语义风险>收益；`handle.stop()` 不摘注册表（测试目录 uuid 唯一/生产 stop 仅退出路径，均不触发）；GUI `build_runtime_for_config` 不显式 stop GC（装配面既有设计，超范围未动）；RULES.md 验收命令引用的探针在 `.scratch/` 不入库（复现需自建，验证 Agent 已提供等价探针）；本机 github.com:443 间歇阻断（api 正常，推送靠重试/Git Data API） |
| #398 | [#408](https://github.com/newkicar/truly-jarvis/pull/408)（head `206134c`，两 commit：覆盖判定重构 + CI 防御性解析修复） | **`99b273d`**（squash，2027-01-01T11:15:49Z） | **PASS+NOTES @ `206134c25e…`**（独立验证 Agent：12/12 自建探针 + 隔离副本法红态复现 7 failed 与开发存证逐字一致 + 本仓库实况零追加 + 幂等/用户规则/通配语义全覆盖；NOTES 4 条均环境性/预存；报告 issuecomment-8279297543） | 定向 30 passed（gitignore 两文件）+ 邻接回归 39 passed；`check.py --fast` PASSED；CI 三绿（lint 11s / windows 2m47s / ubuntu 16m37s；TUI flake 同代码 rerun 2 红转绿收案）；**合并后 main 复验全绿**（`99b273d` 上 check PASSED + 50 passed 两 issue 套件合跑）；主仓库 `.gitignore` 工件已还原 + 实况 `ensure_gitignore` 零追加实证（`added: []` + porcelain 空） | Windows CRLF 文本模式写入为 #216 预存行为（本 PR 零触碰，零追加场景零写入）；`_shadows_negation` 极端 negation 组合字符串级局限（PR 遗留段已声明）；本机 github.com:443 长时间阻断窗口（fetch/push 多次重试，Git Data API 兜底） |

> **第五批收尾（2027-01-01）**：#397/#398 全链交付完毕（开发→独立验证→CI→人工确认合并→main 复验→清理），**开放 Issue 清零**；worktree/分支全清；main 终态 `99b273d` 复验全绿。本批错误台账无新增条目（#398 首轮 CI 红为 PR 内自修的正常开发迭代，已记录于 PR 正文，未达「交付后纠错」登记门槛）。

---

# Agent 队列状态表（第四批：#395，2027-01-01 开工）

> 状态：⬜ 未开工 / 🔵 进行中 / 🟡 待验证 / 🟢 已交付（PR 合并 + Issue 关闭）/ 🔴 阻塞

## 队列总览

| Worktree | 泳道 | Issue | 依赖（前置，已合入） | 状态 |
|---|---|---|---|---|
| `wt-395-thinking` | A：GUI 思考展示 | #395 GUI 思考过程展示：增量接线 + 默认折叠可展开 | #343（reasoning 捕获+回传，已在 main） | 🟢 **已交付**——[PR #396](https://github.com/newkicar/truly-jarvis/pull/396) squash 合并 `c2f0991`（2027-01-01T07:29Z），Issue #395 经 `Fixes` 自动关闭（COMPLETED），worktree/分支已清理 |

## 并行度与冲突分析

- 开放 Issue 仅 #395 一个，无依赖链、无文件面冲突 → **并行度 1**（1 worktree / 1 泳道 / 1 PR）。
- 涉及文件面：`src/streaming.py`（装配面，必跑 `check_surface.py`）、`src/gui/pane.py`（ThinkingBox）、测试文件。红线：不碰 `src/model_client.py` 捕获语义、不改 TUI `on_reasoning_end` 行为。

## 验收标准（#395 AC 摘要，完整版以 Issue 正文为准）

1. GUI 集成测试：思考块出现、默认折叠、按钮带进行中状态；展开见完整思考且流式追加正常；再点折叠；回答正文不受影响。
2. 同一段思考不重复显示（投影与 additional_kwargs 双来源只显一遍，测试覆盖）。
3. 折叠态不渲染 body（增量只进缓冲），展开渲染全文（测试断言可见性与内容）。
4. 无思考的模型/轮次不出现空思考块。
5. `python scripts/check.py --fast` 全绿；全量测试不新增失败（预存已知失败族除外）；TUI 思考显示既有测试全绿。

## 执行顺序与 PR 策略

1. 分支 `feat/thinking-display-folded`（Issue 执行须知约定，优先于通用命名），基于最新 main。
2. 交付链：开发 Agent（worktree 内）→ `check.py --fast` 绿 + 装配面 `check_surface.py` → 提 PR（`Fixes #395`，含 AC 逐条勾选 + 证据 + 检查结果 + 遗留）→ **独立验证 Agent**（不同实例，实跑逐条核 AC，结论绑定 head SHA）→ CI 三绿 → 合并队列（**人工确认卡点**，仓库约定）→ 合并后验证 main → 清理 worktree/分支 → 回填本表与交付报告。
3. 纠错记 `docs/agent-mistakes.md`；同类错误第二次出现须附自动检查并登记 `docs/RULES.md`。

## 交付记录（合并后回填）

| Issue | PR | 合并 SHA | 验证结论 | 测试结果 | 遗留 |
|---|---|---|---|---|---|
| #395 | [#396](https://github.com/newkicar/truly-jarvis/pull/396)（head `ece040b`，rebase 自 `1660ccf`，range-diff `=` + SHA256 双补丁等价） | **`c2f0991`**（squash，2027-01-01T07:29:55Z） | **PASS+NOTES @ `ece040be…fee0c`**（重签发，评论 issuecomment-8275920264；完整 AC 报告 issuecomment-8275608502 @ `1660ccf`：5 AC 全过 + 自写探针 34/34 真实控件链 + 范围审计 6 项 + 声称抽查无虚报；NOTES 仅环境性事项） | 新测试 13 条 + GUI 套件 63 passed；`check.py --fast` PASSED；CI 三绿（run 53105156958 @ ece040b：lint 12s / ubuntu 16m2s / windows 2m40s）；本机全量预存崩溃点前 1799 条零失败（37% 处 `test_issue_253_lifecycle` gc.collect 0xC0000005，3/3 基线复现 + 隔离 5/5 + 78 泄漏 GC 线程四重印证预存）；**合并后 main 复验全绿**（`c2f0991` 上 check.py --fast PASSED + 核心套件 63 passed/27.4s） | checkpoint GC daemon 线程跨测试累积（预存测试卫生问题，本机全量崩溃触发面之一，建议立项）；`.gitignore` 运行时自动追加弄脏 worktree（候选：用户级 ignore / 幂等去重；本批两 worktree + 主仓库均再现）；子代理思考架构上不流经主通道（钉测保持）；会话导出不含思考块（保守语义） |

---

# Agent 队列状态表（#375 第三批：多 Agent 并行）

> 计划与状态追踪。每行 = 一条泳道；开工前在 worktree 内补 AC 细节。
> 状态：⬜ 未开工 / 🔵 进行中 / 🟡 待验证 / 🟢 已交付（PR 合并 + Issue 关闭）/ 🔴 阻塞

## 队列总览

| Worktree | 泳道 | Issue | 依赖（前置，均已合入） | 状态 |
|---|---|---|---|---|
| ~~`wt-376-roles`~~ | A：角色 | #376 dev/verify/merge 工作流角色 | #346（explore/general 子代理）、#287（工具白名单） | 🟢 **已合并**（squash `4c139a1`，Issue #376 经 `Fixes #376` 自动关闭），CI 三绿，合并后 main 验证过（check 绿 + 23/19/53 全过），worktree/分支已清理 |
| ~~`wt-377-isolation`~~ | B：隔离→审批 | #377 worktree 隔离层 → #378 并发审批队列 | #377：#348（execute workdir）；#378：#350（两阶段提交）、#362（模式学习） | 🟢 **#377 已合并**（squash `58ed9a0`，Issue CLOSED），main 验证过（check 绿 + test_worktrees 53 过），worktree/分支已清理 → #378 待开工 |
| ~~`wt-378-approval`~~ | B：审批 | #378 并发审批队列 | #350、#362、#377（均已合入） | 🟢 **已合并**（squash `8cf86fa`，Issue #378 经 `Fixes #378` 自动关闭），CI 三绿（test 3.12 13m10s），验证 PASS+NOTES @ 0525558，合并后 main 验证过（check 绿 + 378 套件 19 + 交界 185），worktree/分支已清理 |
| ~~`wt-391-race`~~ | A2：竞态修复 | #391 capture_subagent_middleware 并发竞态 | #364（后台子代理） | 🟢 **已合并**（squash `dbebdd3`，Issue #391 经 `Fixes #391` 自动关闭），CI 三绿，验证 PASS+NOTES @ d8e86ab（10 项全过），worktree/分支已清理（含 `nul` 垃圾文件 `\\?\` 字面路径删除） |
| ~~`wt-379-queue`~~ | C：合并 | #379 合并队列 + PR/CI 状态工具 | #376 + #377 + #378 + #364（**全部已合入**，2027-01-01 开工） | 🟢 **已合并**（squash `69f4150`，Issue #379 经 `Fixes #379` 自动关闭），CI 三绿（test 3.12 20m32s），验证 PASS+NOTES @ 5a58df1aa1a…（10 项全过 + 基线定谳），合并后 main 验证过（check 绿 + 新套件 60 + 冻结 87），worktree/分支已清理 |

## 执行顺序

1. **并行启动**：泳道 A（#376）与泳道 B 第一棒（#377）同时开工——两者不同 worktree、文件面不重叠（#377 不碰 `src/subagents.py`）。
2. **泳道 B 第二棒**：#377 合并后，#378 在 `wt-377` 内基于最新 main rebase 后开工（#378 与 #377 同改审批/权限区域，串行避免冲突）。
3. **最后**：#379 依赖前三者，#376/#378 全部合并后开工，独立 worktree。
4. 每条泳道交付顺序固定：开发 → `check.py --fast` 绿 → 提 PR → 独立验证 PASS → rebase 最新 main → CI 全绿 → 合并队列（人工确认）→ 合并后验证 main → 清理 worktree → 回填本表与交付报告。

## 冲突分析与规避（计划依据）

| 冲突点 | 涉及 Issue | 规避方式 |
|---|---|---|
| `src/subagents.py` 角色注册 | #376 vs #377 | 同 worktree 串行（A 泳道内）；#377 只新增文件 `src/worktrees.py`，不碰 subagents |
| 审批/权限区域 | #378 vs #377 | 同 worktree 串行（B 泳道内）；#378 基于 #377 合入后的 main |
| 装配面冻结集 | 所有 | 改装配面必跑 `check_surface.py` + 冻结集测试（`docs/RULES.md`） |
| 全量套件互踩 | 所有 | 各 worktree 独立跑全量，不并发同一工作树；pytest 单进程纪律（AGENTS.md） |

## 验收标准（各 Issue AC 摘要，完整版以 Issue 正文为准）

- **#376**：task 可派 dev/verify/merge；verify 无 write/edit（权限层拒）、merge 无文件写；verify 输出含结论三选一 + head SHA；`agents.<role>.model` 可配、缺省继承；researcher/knowledge_keeper 不回退；`check.py --fast` 绿。
- **#377**：worktree_create/list/remove 三工具；绑定后子代理文件工具+execute 默认根切到 worktree、越界被拒；同 worktree 双绑冲突拒绝；remove 脏 worktree 拒绝；非 git 项目可行动错误；`check.py --fast` 绿。
- **#378**：并发两子代理审批按序呈现、来源标记正确、互不影响（Event/Barrier 测试）；批量允许仅限同类低风险；超时按拒绝返回并通知；单代理行为与旧版一致；`check.py --fast` 绿。
- **#379**：pr_status/ci_wait/merge_queue 三工具；依赖顺序合并 + rebase 重验；verify 结论与 head SHA 不匹配拒合；`auto=false` 弹卡人确认；合并后 main 验证失败暂停队列；`check.py --fast` 绿。

## 交付记录（合并后回填）

| Issue | PR | 合并 SHA | 验证结论 | 测试结果 | 遗留 |
|---|---|---|---|---|---|
| #376 | [#390](https://github.com/newkicar/truly-jarvis/pull/390) | **`4c139a1`**（squash，2026-12-31T14:25Z） | 四轮验证：PASS+NOTES @ fb9bb22 → PASS @ 5f0f3e6 → **PASS @ 6056d98**（终版，证据 issuecomment-8256545208）；期间第四轮虚假前提指令被验证 Agent 拒执行（见异常事件登记） | 终版：check 绿 + workflow_agents 23 + coding_mode 19 + worktrees 53 + 冻结 51 + 冒烟 41/41；CI 三绿（test 3.12 16m59s）；合并后 main 复验全绿 | subagent_hitl/config_agents 无 SURFACE_MANIFEST 条目（预存缺口，建议回填）；全量期 .gitignore 泄漏归属未定位（PR 遗留项） |
| #377 | [#389](https://github.com/newkicar/truly-jarvis/pull/389)（head `e28468e`，修复自 22f2153） | **`58ed9a0`**（squash，2026-12-31） | FAIL @ 22f2153 → 修复 → **PASS+NOTES @ e28468e**（复验 9 项全过；报告 pull/389#issuecomment-8255371549） | test_worktrees 53 过；冻结 44 过；CI 三 job 全绿；合并后 main 复验 check 绿 + 53 过 | NOTES：生产 validate_path 盘符路径跳 `..` 复检为 #10 已知边界（防线在 worktree 层）；未来新增包含性判定须按 `path-compare-normalize` 规则收口 |
| #378 | [#393](https://github.com/newkicar/truly-jarvis/pull/393) | **`8cf86fa`**（squash，2026-12-31T17:22Z） | **PASS+NOTES @ 0525558**（9 项全过 + 8 安全审读点，报告 pull/393#issuecomment-8260659736 / CI 更新 8260830057） | #378 套件 19 + 交界回归 185 + #350 drift 11 + check 绿；排除集补跑 4757 过/0 失败（deselect 3 预存崩点，逐条单跑绿实证 + 排除理由分层如实）；CI 三绿（test 3.12 13m10s）；**合并后 main 复验全绿**（check + 19 + 185） | GUI 批量按钮（内核已支持）、同名并发冲突（ADR-0024）、CLI 无超时（input() 限制）、GUI 超时卡片无视觉标记（均已写 PR） |
| #379 | [#394](https://github.com/newkicar/truly-jarvis/pull/394) | **`69f4150`**（squash，2026-12-31T20:13Z） | **PASS+NOTES @ 5a58df1aa1a977158b5a797ce682746ac83c4531**（10 项全过 + 基线定谳，报告 pull/394#issuecomment-8264391558） | 新套件 60（14+13+33）+ 冻结 145 + check_surface 13 消费 + check 绿；全量四路证据（崩前 HEAD 3096/基线 3024 零失败 + 基线同点同签名定谳 + 开发完整跑唯一失败证预存 + CI 三绿 20m32s）；**合并后 main 复验全绿**（check + 60 + 87） | 遗留（已写 PR）：3+1 预存崩点（GC/shiboken 族，**建议单独立项追踪**）、1 预存 flaky（基线 11 轮 3 现）、127 退出码（预存退出期族）、`stop_ci_scheduler` 零调用点 |
| #391 | [#392](https://github.com/newkicar/truly-jarvis/pull/392) | **`dbebdd3`**（squash，2026-12-31T16:43Z） | **PASS+NOTES @ d8e86ab**（10 项全过，报告 pull/392#issuecomment-8259929189） | 红→绿实证（还原修复 1 failed CI 签名逐字 / 修复 1 passed）；冻结 52 + evals 16 + check 绿；CI 三绿（test 3.12 16m53s）；**合并后 main 复验全绿**（check PASSED + 391 套件 1 passed + 冻结 52 passed） | 全量本机不可完成（#253/#256 native 崩族预存，对照实验证与本 diff 无因果）；锁持有期=create_call 全程（卡死连带等待，优于修复前静默污染）；工作树残留 `nul` 垃圾文件已 `\\?\` 删除 |

> 新发现预存缺陷：**#391** capture_subagent_middleware 并发 patch/restore 竞态（#364 族，needs-triage，含复现脚本）——阻塞 evals CI 的无关 PR，不属本批引入。**已于 2026-12-31 修复合并（#392/`dbebdd3`），Issue 关闭。**

> **`nul` 垃圾文件之谜（已解，2027-01-01）**：wt-391-race 与 verify-378 清理时各现一个名为 `nul` 的无法用标准 `del`/`rd` 删除的文件。第二例删除前取证：816 字节，内容为 **gh CLI 的 hint 文本**（短语在 gh 二进制内 grep 命中）。机制 = 某 Agent 命令在 bash 里用 cmd 习惯的 `> nul` 重定向——bash 无 NUL 设备语义，落成真实文件（捕获的是 gh stdout）；Win32 名称解析仍把 `nul` 当设备，故删除须走 `\\?\` 字面路径 API（Python `os.remove`）。**纪律：本环境 bash 重定向用 `> /dev/null`，禁用 `> nul`。** 两文件均已清除。

## 用户指令（2026-12-31）：关闭当前所有开放 issue

> **✅ 已完成（2027-01-01）**：#376/#377/#378/#379/#391 全部合并关闭（`Fixes` 关键字自动关单逐票实证），#375 map 经交付报告关闭（报告 = issuecomment-8264463631，含整图验收诚实评估：项 1 实质达成 + 两点注记、项 2 evals 基线未达成 + 处置选项）。**仓库开放 issue 清零**；worktree/分支全清；main 终态 `69f4150` 复验全绿。

- **范围**：#376/#378/#379 全流程（开发→独立验证→合并→关闭）+ #391 修复后关闭 + #375 map 最后关（4 子任务全合并 + 交付报告后）。#342/#352 旧 map 已核实子任务全 CLOSED 并补关（2026-12-31，评论见 issue）。
- **合并授权**：门禁齐备（独立验证 PASS/PASS+NOTES + CI 全绿 + MERGEABLE）即合并（squash + 删分支），事后呈报证据；安全/隐私/数据删除/权限/资金类高风险事项仍升级人确认。
- **分支命名**（新开工任务）：`fix/issue-{编号}` / `feature/issue-{编号}`；既有 `feat/*` 分支按 Issue 正文约定保留不改名。
- **收尾**：每单合并后清理 worktree + 本地/远端分支；全部完成后输出交付报告（Issue → PR → 状态 → 测试 → 证据 → 遗留）。

## 异常事件登记（2026-12-31）：虚假前提指令抵达验证 Agent

- **事件**：#376 验证 Agent 会话收到一条来源不明的「第四轮指令」，核心前提全部失实——声称 PR #390 已合并（merge commit `431605d`）、main tip `f39b478`、合并时间 16:24:36Z（观测时刻的未来）、#378/#379 已合入。**非编排会话发出**（编排会话末条指令为第三轮复验，工作目录与内容均与该指令不符）。
- **Agent 处置（正确）**：拒绝执行，GitHub API 逐项实证对账（幽灵 SHA 均 422、#390 OPEN、main tip 45d51a3），拒绝在虚假前提下关闭 Issue #376，对账报告落 PR 评论（issuecomment-8256454624）。编排会话独立复核取证全部吻合。
- **防线验证**：「提示词是建议，检查才是边界」在指令通道同样生效——验证 Agent 对任何声称既成事实的指令先对账远端实况再行动。
- **附带勘误**：该 Agent 对账报告称 PR 正文无自动关闭关键字，实证不成立（正文末段有 `Fixes #376`，合并即自动关单）。
- **遗留**：虚假指令来源未定位（疑似注入/伪造测试）；若再现，按安全事件升级用户。
