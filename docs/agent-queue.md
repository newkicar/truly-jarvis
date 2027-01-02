# Agent 队列状态表（第九批：#435 压缩按 token 保留 + #436 goal 测试族 .env 隔离，2027-01-02 规划）

> 状态：⬜ 未开工 / 🔵 进行中 / 🟡 待验证 / 🟢 已交付（PR 合并 + Issue 关闭）/ 🔴 阻塞
> **执行模式已定案（2027-01-02，用户决定）**：**模式 A 串行流水线**——#436 → #435 依次派发（第八批先例 + 本机 pytest 不并发纪律）。两票零文件交叠、结构上可并行，但模式 B（双泳道并行）评估过未采用：测试相位重叠 → 负载 flaky 归属歧义（第八批同因定案）。

## 队列总览

| Worktree | 泳道 | Issue | 依赖 | 状态 |
|---|---|---|---|---|
| `wt-goal-env`（分支 `fix/issue-436`，已清理） | A：测试卫生 | #436 test_commands.py goal 测试族 .env 发现链未隔离——无 .env 环境（新 worktree/便携版/CI）假红 KeyError 族 | 无（独立票；基于开工时最新 main `da49b52`） | ✅ **#436 已交付关闭**（2027-01-02）——[PR #437](https://github.com/newkicar/truly-jarvis/pull/437) squash 合并 `4ef53a3`（16:08Z），Issue #436 自动关闭（COMPLETED）。dev：`goal_tmp` 扩展 .env 发现链隔离——自建目录写 4 键假值假 `.env`（RFC 2606 `.invalid` 域）+ monkeypatch `src.config.resolve_env_file` 恒返假文件 + finally 双还原；**否决候选③ `root=` 的硬证据**（`root` 仅进 `_goal_objective_from_file` 不进 `_session_config`）；红→绿 = 无 .env 环境 goal 族 23F（全 `KeyError: 缺少必需配置项`）→ 全文件 168P；有 .env 对照 168P 行为不变；两环境门禁 PASSED；AC 自查 6/6。独立验证（detached `wt-436-verify` @ `c0e1b74`，全亲自实跑 + 红绿交叉证伪 + editable install 假绿排除 + 非 vacuous 核查 + 泄漏核查）：**结论 `PASS` @ `c0e1b74`，无 NOTES**（[验证评论](https://github.com/newkicar/truly-jarvis/pull/437#issuecomment-8310674886)；基线红 23F 全 KeyError 定性、恢复绿、泄漏核查 266P/209P、与 dev 声称逐项一致）。CI 三绿（lint/ubuntu 21m34s/windows）→ 用户授权直接合并（本批取消人工确认卡点，两道硬闸保留：验证 PASS + CI 三绿）→ main 复验 `check.py --fast --tests tests/test_commands.py` **168 passed** → worktree/分支清理 + 远端引用 prune。**遗留**：`load_config` 末尾 `set_runtime_project_root` 进程全局写入（有 .env 机既有行为，本修不改变，进程级 hermetic 化如需另立票）。 |
| `wt-keep-tokens`（分支 `feat/issue-435`） | B：压缩保留量 | #435 压缩逐字保留量改为按 token 保留（对齐 opencode keep.tokens=15000），治理长任务失忆 | 无硬依赖；基于 #436 合并后 main `4ef53a3` | 🔵 **#435 dev 已派发**（2027-01-02，worktree 基于 `4ef53a3`）——AC 9 条见下；派工单含规划方读码事实（config.py L340/L864-877/L1080、context_compaction.py keep 构造两处、agent.py `_build_compaction_middleware` L1106 构造门）+ sentinel 设计关键点（现有 `compaction_keep_recent: int = 6` 有值缺省无法区分「显式配 6」与「没配」，须先 grep 全部消费点）+ docs-langchain 确认要求（AC6）+ 装配面双规则（AC5）+ 缺省行为变化声明（AC3：6 条消息 → 15000 token，影响面 = 已启用压缩未配保留量的用户）。**规划方本地源码预核**（deepagents 0.7.6 + langchain）：`ContextTokens = tuple[Literal["tokens"], int]`、`_validate_context_size` 接受 tokens 且 value>0、`_find_token_based_cutoff` 支持——Issue 声称的上游支持成立，无需上游改动 |

## 并行度与冲突分析

- **依赖图**：#435 与 #436 互不依赖、零文件交叠（规划方逐文件核对：#435 触 `src/config.py`/`src/context_compaction.py`/`src/agent.py` + 压缩测试族；#436 仅触 `tests/_goal_harness.py` + 必要 fixture）。
- **并行度**：结构上 = 2 泳道可并行。**执行模式定案 = 模式 A 串行**（用户决定 2027-01-02）：① AGENTS.md 本机纪律「两个 pytest 不并发（SqliteSaver 锁竞争 + drain 流式 flaky）」；② 第八批模式 B 评估先例（测试相位避让协调成本高）；③ #436 体量小，串行代价低。顺序 #436 → #435：小票快交付 + harness 修复合入后 #435 干净 worktree 基线无假红族（加固非硬依赖）。
- **#435 定向测试 .env 敏感性核实**（规划方读码实证，2027-01-02）：`tests/test_context_compaction.py` / `test_issue403_goal_compaction_pin.py` 等仅 import `src.context_compaction`/`src.goals`，无 `load_config`/`_goal_harness` 耦合 → #436 的假红族不波及 #435 定向测试；#435 dev 在干净 worktree 可正常跑绿。
- **#436 红复现环境核实**（规划方读码实证）：`install_root()` = `Path(__file__).resolve().parent.parent`（`src/` 上级目录，src/project_paths.py L219-226）；`resolve_env_file` 候选序 = 项目根 `.env` → 安装根 `.env`（L283-289）。worktree 内 pytest 经 rootdir sys.path 首位解析到 **worktree 自己的 src** → install_root = worktree 根（无 .env，gitignored 不入 worktree）→ 干净 worktree 即 AC1 所需「无 .env 环境」，红可复现。**陷阱警示**（RULES.md `probe-import-root-lock` 同族）：editable install 下若 `src` 被主仓 finder 供给则红绿结论无效——dev/verify 跑红绿前须先核 `src.project_paths.__file__` 落在 worktree 内（pytest 承载免疫；独立探针须经 `scripts/probe_guard.py lock_import_root`）。
- **装配面/工具面**：#435 触 `src/agent.py`（装配面清单内，`_build_compaction_middleware` L1106/L1197 调用点）→ 必跑 `check_surface.py` + 工具面冻结集测试（RULES.md `agent-assembly-surface-search`/`agent-tool-surface-frozen`）；#436 零 src → 无需。
- **开源参考（AGENTS.md 强制要求 1，规划方已登记，dev 开工复核）**：#435 = opencode `compaction.keep.tokens=15000`（Issue 正文已引）；#436 = pytest monkeypatch/hermetic 测试范式 + 本仓 #72 JARVIS_HOME 隔离先例 + #433 `monkeypatch.setattr` 全局根隔离先例（纯测试卫生，dev 在 PR 说明参考结论）。**强制要求 2（deepagents 经 docs-langchain 确认）**：#435 须确认 `SummarizationMiddleware` `keep=("tokens", n)` 当前版本语义（dev 开工必做，Issue 正文称上游已支持）；#436 N/A。
- **已知预存失败族**（不计入本批新增失败）：test_config×3、test_rag native 崩、GUI 退出期崩族（rc=139 容忍）、宿主 temp 中毒史（新测试禁 `tmp_path`/`tempfile.mkdtemp`）。
- **测试纪律**：自建目录（`os.makedirs` + uuid + finally rmtree）；并发用 `threading.Event/Barrier` 不用 sleep；C901 ≤10 不加 noqa；本机 pytest 不并发（模式 A 天然满足）；全量留 CI，本机只跑定向 + `check.py --fast`。

## 验收标准（AC 摘要，完整版以 Issue 正文为准；两票正文均已具备 AC，满足「无 AC 不开工」，以下按第八批口径补全证据/门禁条款）

### #436 goal 测试族 .env 隔离（泳道 A，`fix/issue-436`，基于 main `c6ab402`）

Issue 正文 AC 6 条全文为准，要点：

1. **无 .env 环境全绿**：干净 worktree（无仓库根 .env 与安装根 .env）`tests/test_commands.py` 全量（含 goal 族）零 setup error / 零 KeyError——实测输出为证。
2. **有 .env 环境行为不变**：主仓（有根 .env）跑 `tests/test_commands.py` 全绿，与修复前逐条一致（对照输出）。
3. **零 src 触碰**：`git diff --stat` 仅 `tests/`；不改 `src/config.py`/`src/commands.py` 任何行为。
4. **测试纪律**：不新增 `tmp_path`/`tempfile.mkdtemp`（沿用 `_goal_harness` 的 `os.makedirs` + uuid + finally rmtree 形态）；不删测试/不弱化断言；harness 隔离必须 finally 还原（monkeypatch 上下文或 fixture teardown），防跨测试/跨文件泄漏（CI 单进程全量纪律）。
5. **红→绿证据**：干净 worktree 先跑出修复前 goal 族失败清单（条数与形态），修复后全绿——两段输出附 PR。
6. **统一门禁**：`python scripts/check.py --fast --tests tests/test_commands.py` 两环境各一次全绿；全量留 CI。

### #435 压缩按 token 保留（泳道 B，`feat/issue-435`，基于 #436 合并后 main）

Issue 正文验收节 + 第八批口径补全：

1. **keep 按 token 保留生效**：`build_compaction_middleware` 构造的中间件 `keep == ("tokens", keep_tokens)`（缺省 ~15000）；证据 = 构造探针/单测断言 keep 元组形态。
2. **配置可读写 + 优先级钉测**：新增 `compaction.keep_tokens`（jarvis.json）解析进 Config（新字段）；与 `keep_recent` 兼容——**建议语义（dev 定死并钉测）**：显式 `keep_tokens` → tokens 模式；仅显式 `keep_recent` → 旧 messages 模式（兼容存量配置）；皆未配 → 新缺省 15000 tokens。形态钉测：只配 keep_tokens / 只配 keep_recent / 都不配 / 两者都配。
3. **缺省行为变化如实声明**：未配置时缺省从 6 条消息 → 15000 token（用户可见行为变化，PR 正文显著声明 + opencode 对齐依据）。
4. **既有压缩测试零回归**：test_context_compaction / test_issue360_compaction_shape / test_issue403_goal_compaction_pin / test_issue194_compaction_single_layer 全绿（断言零改动或随 keep 形态同步的最小改动，逐条说明）。
5. **装配面/工具面门禁**：触 `src/agent.py` → `python scripts/check_surface.py src/agent.py src/context_compaction.py src/config.py` 消费清单核查 + 工具面冻结集测试全绿（RULES.md 两规则）。
6. **deepagents API 确认**：开工经 docs-langchain 确认 `SummarizationMiddleware` `keep=("tokens", n)` 语义与当前版本一致（AGENTS.md 强制要求 2），结论录 PR。
7. **统一门禁**：`python scripts/check.py --fast --tests <定向>` 全绿；全量留 CI 不新增失败（预存族除外）。
8. **范围红线**：限 `src/config.py` + `src/context_compaction.py` + `src/agent.py`（仅 keep 传参处）+ `tests/`；**不触** `auto_compaction` 阈值（正交，Issue 正文明示）；不删测试/不关 lint/不降标准；禁 tmp_path；C901 ≤10。
9. **证据要求（PR 必附）**：keep 形态断言输出、配置形态钉测输出、红→绿基线、check.py/check_surface 输出、开源参考复核结论、遗留问题。

## 执行顺序与 PR 策略

1. **开工（模式 A 串行，已定案）**：① 建 `wt-goal-env`（`fix/issue-436`，基于 main `da49b52`——规划文档起草时的 main 为 `c6ab402`，派工时 main 已前进至本批规划 commit `da49b52`，worktree 实际基于后者）派 #436 dev → ② #436 合并后建 `wt-keep-tokens`（`feat/issue-435`，基于合并后 main `4ef53a3`）派 #435 dev。
2. **每票交付链**：dev Agent（worktree 内；开源参考复核 → 开发 → `python scripts/check.py --fast --tests <定向>` 绿 + 装配面票加 `check_surface.py` → push + PR）→ **独立验证 Agent**（与 dev 不同实例、只读、实跑逐条核 AC，结论 `PASS / PASS+NOTES / FAIL @ <head sha>`）→ CI 三绿（ubuntu test / windows test-windows / lint）→ **合并**（squash；第九批起用户授权协调方在「验证 PASS/PASS+NOTES + CI 三绿」双硬闸满足时直接合并，不再逐票人工确认——2027-01-02 用户指示）→ main 复验（check.py + 定向套件）→ 清理 worktree/分支 → 回填本表与交付记录。
3. **PR 策略**：一票一 PR（`Fixes #436` / `Fixes #435`），正文含 AC 逐条勾选 + 验证证据 + 统一检查结果 + 遗留问题 + 缺省行为变化说明（#435）。
4. **FAIL 处理**：退回原 dev Agent 修复后重验（代码变更旧结论作废）；CI 红先分诊预存 flaky vs 本 PR 回归。
5. **错误转化**：纠错记 `docs/agent-mistakes.md`；同类第二次须附自动检查并登记 `docs/RULES.md`。
6. **收尾**：两票合并后输出第九批总交付报告。

## 交付记录（合并后回填）

| Issue | PR | 合并 SHA | 验证结论 | 测试结果 | 遗留 |
|---|---|---|---|---|---|
| _待回填_ | | | | | |

---

# Agent 队列状态表（第八批：#426 族配置读取面治理，#427/#428/#429，2027-01-02 规划）

> 状态：⬜ 未开工 / 🔵 进行中 / 🟡 待验证 / 🟢 已交付（PR 合并 + Issue 关闭）/ 🔴 阻塞
> **执行模式已定案（2027-01-02，用户决定）**：**模式 A 串行流水线**——#427 → #428 → #429 依次派发（第七批先例 + 本机 pytest 不并发纪律）；模式 B（双泳道并行）经评估未采用。

## 队列总览

| Worktree | 泳道 | Issue（泳道内顺序） | 依赖 | 状态 |
|---|---|---|---|---|
| `wt-cmd-config`（分支 `fix/issue-427` → `fix/issue-428`） | A：命令层配置读取面 | ① #427 commands.py 裸 `load_config()` 读错项目配置 → ② #428 `checkpoint_keep()`/`snapshot_auto_enabled()` 模块级缓存 | #428 硬依赖 #427 的纯读 seam（正文明示「见子票 1」）；两者同改 `src/commands.py` → 同 worktree 串行；#427 基于 main `2599e8e`，#428 基于 #427 合并后 main | 🟢 **#427 已交付，泳道 A ① 收工**——[PR #430](https://github.com/newkicar/truly-jarvis/pull/430) squash 合并 **`8c9cb23`**（2027-01-02T12:52Z，用户确认），Issue #427 经 Fixes 自动关闭；worktree/分支已清理（dev 自清 + 协调方清验证 wt）；**main 复验全绿**（`8c9cb23` check.py PASSED + 定向 234 passed）；独立验证 **PASS+NOTES @ `c1e10d8`**；交付记录见下表；泳道 A 接开 #428 → 🔵 **#428 开发中**——worktree `wt-cmd-config` 重建（分支 `fix/issue-428` 基于 main `a3b3284`，含 #427 的 `8c9cb23`），dev Agent 已派发（2027-01-02）：缓存按项目根键控 + `checkpoint_keep()`/`snapshot_auto_enabled()` 复用 #427 seam 接会话根 + 双项目行为分叉回归（A `snapshot.auto=true` 快照对齐 / B `false` 消息层回落）+ `get_project_root()` 不被踩偏钉死；范围红线 = 不回退 #427 成果、不碰 `gui/time_travel_dialog.py`/`streaming.py` 遗留裸读（另案） → 🟡 **#428 待验证**——dev 已交付：[PR #431](https://github.com/newkicar/truly-jarvis/pull/431)（head `a633bb8`，MERGEABLE）：缓存按项目根键控（A/B 互不污染 + resolve 归一 + 哨兵键隔离）+ 两助手复用 #427 seam 接会话根（记录器断言 `load_config(project_root=root, sync_runtime=False)`）+ 双项目分叉（A 快照对齐含 undo-pre 行 / B 消息层回落）+ legacy 无根路径双端绿零回归 + 异常回落永不阻断钉测 + 签名全尾随可选；门禁 check.py 25 passed / check_surface 241 passed / 定向 268 passed；红→绿基线 7F1P→修复 8P；偏离 3 项已录 PR（check_surface manifest 机械回填、stash 事故已恢复零丢失、PR 前 amend 一次）。**独立验证 Agent 已派发**（detached worktree `wt-428-verify` @ `a633bb8`，全亲自实跑 + 红绿交叉证 + editable install 假绿排除 + #427 成果零回退红线 + 偏离①-③核实）。（2027-01-02） → 🟢 **#428 已交付，泳道 A ② 收工**——[PR #431](https://github.com/newkicar/truly-jarvis/pull/431) squash 合并 **`54dfe34`**（2027-01-02T13:44Z，用户确认），Issue #428 经 Fixes 自动关闭；worktree/分支已清理（dev 自清 + 协调方清验证 wt）；**main 复验全绿**（`54dfe34` check.py PASSED + 定向 60 passed）；独立验证 **PASS+NOTES @ `a633bb8`**；交付记录见下表；**泳道 A 收工，接开 #429**（泳道 B） |
| `wt-sched-config`（分支 `fix/issue-429`） | B：调度层配置读取面 | #429 scheduler.py / sched_meta.py / gui_main.py 裸 `load_config()` | 无前置（文件面与泳道 A 零交叠；`gui/runtime.py` 已注入 `runtime.config`，实证无需改动）；基于开工时最新 main | 🔵 **#429 开发中**——worktree `wt-sched-config` 已建（分支 `fix/issue-429` 基于 main `54dfe34`，含 #427/#428 成果），dev Agent 已派发（2027-01-02）：`_dream_job`/`_meta_job` 任务携带属主 Config（注册时注入，不再执行时裸读）+ `gui_main.py` 启动裸读保持 + 边界注释 + 双项目 sched 任务读属主配置实证（不受 GUI 启动 cwd 影响）；范围红线 = `gui/runtime.py` 零改动（已注入 config 实证）、cron 主路零改动 → 🟡 **#429 待验证**——dev 已交付：[PR #432](https://github.com/newkicar/truly-jarvis/pull/432)（head `95341d0`，MERGEABLE，单提交 4 文件）：`_dream_job(agent, config)` 必收注入值（裸读删除无回落）+ `_meta_job(config=None)` 消费传入仅 None 回落 + cron 主路零改动钉测 + 双项目无关 cwd 确定性测试（boobytrap 零裸读）+ gui_main 仅注释；门禁 check.py 102 passed / check_surface 三文件均非装配面 / 红→绿基线 5F2P→修复 7P；偏离 3 项已录 PR（hermetic 测试未建占位 .env、worktree 保留待合并后清理、分支 ff 至 334d142 仅 docs）。**独立验证 Agent 已派发**（detached worktree `wt-429-verify` @ `95341d0`，全亲自实跑 + 红绿交叉证 + editable install 假绿排除 + runtime.py 零改动红线 + 语义注记核实（config 冻结时点与 cron 主路对齐）+ 偏离①-③核实）。（2027-01-02） → 🟢 **#429 已交付，第八批三子票全部合并**——[PR #432](https://github.com/newkicar/truly-jarvis/pull/432) squash 合并 **`27945a0`**（2027-01-02T14:13Z，用户确认），Issue #429 经 Fixes 自动关闭；worktree/分支已清理（dev 自清 + 协调方清验证 wt）；**main 复验全绿**（`27945a0` check.py PASSED + 定向 102 passed）；独立验证 **PASS+NOTES @ `95341d0`**（[报告](https://github.com/newkicar/truly-jarvis/pull/432#issuecomment-8308460979)：AC 6/6 独立实证不采信声称 + 独立探针（probe_guard 锁根双属主同一性 + 零裸读 + `_meta_job(None)` 回落旧行为）+ boobytrap 反证非 vacuous + 红绿复证（head 7P / 基线 src 5F2P 与声称一致 / 恢复 7P）+ 门禁复跑 RC=0（102 passed）+ `gui/runtime.py`/`config.py`/`commands.py` diff 均 0 行（#427/#428 零回退）+ 语义注记核实属实且对齐（cron 主路同为注册时冻结，`reload_schedules` 重注入）+ **与开发方声称零不一致**）。CI：lint ✅ / test-windows ✅ / test (3.12) 跑批中（后台监听）→ 绿后请人确认合并。**NOTES 要点**：①GUI Qt 端到端缺口（遗留②，runtime.py 注入面实证存在且零改动，不阻断）；②dream/meta config 冻结注册时点语义已如实录 PR 遗留①。 |
| （不建 worktree，无代码工作） | 母票收口 | #426 母 issue：根读取面已修复合入（`3fe5b9c` + `2599e8e`）；收尾 = 三子票全关后按母票验收口径审计并关闭 | 依赖 #427/#428/#429 全部合并 | 🟢 **#426 已关闭**（2027-01-02T15:14Z）——四层修复全链达成母票口径：#427（命令层 `8c9cb23`）→ #428（缓存助手 `54dfe34`）→ #429（调度层 `27945a0`）→ **#433（收口：GUI 侧 + streaming 自动路径 `dd823cd`）**；收口复审（基线 `dd823cd`）：审计预判的 5 处 GUI 残留全部清零，剩余残留 = 口径内合法清单逐点一致（单项目入口 4 / 设计性回落 4 / 单项目上下文 3——TUI 豁免前提经独立核实）；母票口径「GUI 多项目下任何命令/配置读取不再依赖 cwd/进程全局」达成声明 + 遗留（TUI 多项目化同族透传 / permission_state 并发覆写已知项）随关闭评论发布（issuecomment-8309909266）；前史：三子票合并后首轮审计发现 GUI 残留 5 处 → 用户定案立 #433 跟踪、#426 暂不关（issuecomment-8308827635）→ #433 合并后本轮复审关闭 |
| `wt-gui-stream-config`（分支 `fix/issue-433`） | C：GUI 侧调用方透传（#426 族后续） | #433 streaming 自动快照钩子 / GUI 自动压缩 / undo·fork 调用方会话绑定透传 | 依赖 #427/#428 的 seam 与签名（均已合并）；`src/streaming.py` 为装配面模块 → 必跑 check_surface.py；基于开工时最新 main | → 🟢 **#433 已交付，#426 族四票全链收口**——[PR #434](https://github.com/newkicar/truly-jarvis/pull/434) squash 合并 **`dd823cd`**（2027-01-02T15:11:09Z，用户确认），Issue #433 经 Fixes 自动关闭；worktree/分支已清理（dev 自清 + 协调方清验证 wt，`git worktree list`/`git branch -a` 仅剩 main）；**main 复验全绿**（`dd823cd` check.py PASSED + 定向 129 passed）；独立验证 **PASS+NOTES @ `1a2e338`**（AC 7/7 独立实证 + 双 git 仓库探针 commit 进 B/A 零污染/keep 修剪实证 + 16 处调用点对账无漏网 + 红绿交叉复证 head 9P/基线 8F1P + **证伪有效**（恒全局根变体即污染）+ 探针 17/17 + 偏离核实三条全属实 + 与 dev 声称零不一致；issuecomment-8309682959）；CI 三绿（run 53312707590：lint 11s / windows 2m45s / ubuntu 22m54s） | ①PR body AC2 汇总计数措辞松散（10+1+1 vs 11 行，处置表本体准确，观察项）；②TUI 3 处豁免依赖单项目前提（未来多项目化需同族透传，已录遗留）；③共享 `permission_state["thread_id"]` 并发覆写边界（与 tui-ux12/goal 已知项同源，fail-safe）；④`check_pr.py` 证据目录对纯后端票不适用（#427/#428/#432 先例） |

## 并行度与冲突分析

- **依赖图**：#427 → #428（seam 依赖 + 同文件 `commands.py`）；#429 独立（`scheduler.py`/`sched_meta.py`/`gui_main.py`，与泳道 A 零文件交叠）；#426 = 母票跟踪（子票全关即收口）。
- **并行度**：结构上 = 2 泳道（A 串行两票 ∥ B 一票）。**执行模式已定案 = 模式 A（用户决定 2027-01-02）**：
  - **模式 A（已采用）串行流水线**：#427 → #428 → #429 依次派发。理由：① AGENTS.md 本机纪律「两个 pytest 不并发（SqliteSaver 锁竞争 + drain 流式 flaky）」+ 第七批三泳道先后串行的先例；② #429 体量最小，并行收益有限；③ 串行免 rebase 协调与 flaky 归属歧义。
  - **模式 B 字面双泳道并行（评估过，未采用）**：WT-B #429 与 WT-A 链并行。代价：两 dev 的测试相位可能重叠 → 负载 flaky 归属歧义风险（本批测试面为 commands/config/scheduler，非 TUI pilot 时序族，风险低于第七批但非零）；需测试相位互相避让协调。
- **热点文件核对**（规划方读码实证，2027-01-02，基线 main `2599e8e`）：
  - `src/commands.py` 裸 `load_config()` 实测 15 处：L51/L66（`checkpoint_keep`/`snapshot_auto_enabled`，**#428 范围**，#427 只建 seam 不动这两处）、L1935（`_compact_token_budget`）、L3467、L3708/L3716/L3725（/skills、/plugins、/doctor dispatch 分支）、L3773（/rollback `vault_path` 回落）、L3783/L3865（`reload_schedules` 的 config 实参）、L3814/L3843、L3859（/schedule 模板安装 `schedules_dir`）、L3878（/dream）、L3885/L3969。逐点归属以 dev 开工映射为准。
  - `src/config.py`：`load_config` 已支持 `project_root` 参数（L540-556），**缺的是纯读 seam**——末尾 L1109 `set_runtime_project_root(cfg.project_root)` 副作用在会话绑定路径须中和（issue 方向：`sync_runtime: bool` 参数或拆纯读函数；dev 定案）。#427/#428 共用此 seam。
  - `src/scheduler.py`：裸读仅 L1677 `_dream_job`（任务执行时重读，`register_dream_job` 持 config 却只传 `agent`）；cron 主路 `args=[agent, config, task, on_done]` 已携带 config（L1663）零改动。`src/sched_meta.py`：L445 `_meta_job(_config=None)` **收了参数却忽略**仍裸读——修复 = 消费传入 config，None 才回落。`src/gui_main.py`：L87/L113 启动裸读**保持 + 边界注释**（进程未切项目前 cwd 即唯一信息源，issue 正文明示）；L155 向导路径已传 `project_root`。
  - `src/gui/runtime.py`：L208/L223 已注入 `runtime.config`、L238 reload 已传 `self._runtime.config` → **#429 无需改动装配面**（实证，避免范围扩张）。
- **跨票交互登记**：#427 改 `reload_schedules` 调用点的 config 实参（commands.py L3783/L3865），#429 不改 `reload_schedules` 签名（config 本就是参数）→ 无签名耦合，两票可安全分泳道。
- **装配面/工具面**：#427/#428 触 `src/commands.py`（装配面清单内）→ 必跑 `python scripts/check_surface.py`（docs/RULES.md）；#429 触 scheduler.py/sched_meta.py（不在装配面清单）→ 无需，若开发中触及则补跑。`src/config.py` 不在装配面清单但为全仓核心读取面 → 改动须定向测试 + CI 全量兜底。
- **开源参考（AGENTS.md 强制要求 1，规划方 2027-01-02 完成，dev 开工复核）**：① opencode PR #9365 / issue #9366——`Session.directory.get()` 会话绑定目录、缺省回落 `Instance.directory`（= 本仓 `_session_root()` 回落 `get_project_root()` 同款模型，「回落面仅限单项目入口」即其兼容策略）；② opencode issue #6697——会话切换不恢复目录上下文致「Config loading may load wrong project config」，与本 bug 族同型，其影响面清单（系统提示/文件工具/shell/LSP/快照/配置）可作本批审计参照；③ opencode commit `1dd257b`——小服务从 `Instance.directory` 全局读改 `InstanceState.context` 注入读（= #429 任务携带属主 Config 的方向）；④ codex PR #9731——resume/fork 优先 `TurnContext.cwd` 回落 `SessionMeta.cwd`、Config 重建而非原地改（= 配置随会话走、不踩进程可变量）。**强制要求 2（deepagents 经 docs-langchain 确认）N/A**：三票均为配置读取管道治理，不触 deepagents API 面（dev 开工时若发现触及须补确认）。
- **已知预存失败族**（不计入本批新增失败）：test_config×3、test_rag native 崩、GUI 退出期崩族（rc=139 容忍）、宿主 temp 中毒史（新测试禁 `tmp_path`/`tempfile.mkdtemp`）。
- **测试纪律**：新测试自建目录（`os.makedirs`）；并发用 `threading.Event/Barrier`；C901 ≤10 不加 noqa（`load_config` 既有 `# noqa: C901` 为预存，不动）；本机 pytest 不并发（模式 A 天然满足）；全量留 CI，本机只跑定向 + `check.py --fast`。

## 验收标准（AC 摘要，完整版以 Issue 正文为准；三子票正文均已具备 AC，满足「无 AC 不开工」，以下按第七批口径补全证据/门禁条款）

### #427 命令层配置读取（泳道 A ①，`fix/issue-427`，基于 main `2599e8e`）

1. **seam 落地（config.py）**：`load_config` 提供不踩进程全局根的纯读路径（`sync_runtime: bool = True` 参数或拆纯读函数，dev 定案并在 PR 说明）；缺省行为逐字节不变（现全部调用方零感知）；`set_runtime_project_root` 仅在显式同步时触发。
2. **会话绑定配置（commands.py）**：15 处裸读逐点处置（改 `load_config(project_root=_session_root(...))` 或统一 `_session_config(permission_state)` seam 透传 GUI runtime 已持有 Config）；GUI 双项目下 B 会话执行 /skills、/plugins、/doctor、/reload-schedules、/schedule、/dream、/usage、/rollback vault 回落、`_compact_token_budget` 读 **B** 的 `jarvis.json`/`.env`/vault（双目录自建回归测试断言配置值来源）。
3. **全局根不被踩偏**：命令层配置读取路径调用后 `get_project_root()` 不变（回归断言；与 #426 已合入的根透传叠加成立）。
4. **CLI/TUI 零回归**：单项目行为逐字节不变——`tests/test_session_root_dispatch.py`（8 条）+ 命令相关既有套件全绿；`load_config` 既有调用方（main.py/gui_main.py 等）语义不变。
5. **零范围扩张**：限 `src/commands.py` + `src/config.py` + `tests/`；**不动** `checkpoint_keep`/`snapshot_auto_enabled`（#428 范围，本票只建 seam）；不删测试/不关 lint/不降标准；禁 `tmp_path`；C901 不加新 noqa。
6. **统一门禁**：`python scripts/check.py --fast --tests tests/test_session_root_dispatch.py <新增测试>` 全绿；`python scripts/check_surface.py src/commands.py src/config.py` 跑并附消费测试清单核查结果；全量不新增失败（预存族除外）。
7. **证据要求（PR 必附）**：15 处逐点处置表（改/保持回落 + 理由）、seam 方案说明、双项目回归红→绿输出、`get_project_root()` 断言输出、check.py/check_surface 输出、开源参考复核结论、遗留问题。

### #428 缓存助手收口（泳道 A ②，`fix/issue-428`，基于 #427 合并后 main）

1. **缓存键控**：`_CHECKPOINT_KEEP_CACHE` 改进程全局单值 → 按项目根键控（`dict[Path, int]` 或等价），A/B 两项目值互不污染（先读 A 后读 B 各得己值的回归测试）。
2. **会话根 + 纯读 seam**：`checkpoint_keep()`/`snapshot_auto_enabled()` 接会话根（复用 #427 seam，签名兼容设计在 PR 说明），调用点（`_rollback_resolve` 文案、`undo()` 主路径判定、`/doctor` 快照行等）透传 `_session_root`。
3. **全局根不被踩偏**：快照/undo 路径调用后 `get_project_root()` 不变（回归断言——母 issue 事故链最隐蔽踩偏源的直接钉死）。
4. **双项目行为分叉**：A `snapshot.auto=true` / B `false` 时，B 会话 `/undo` 走消息层回落、A 走快照对齐（确定性行为测试或探针，不靠概率）。
5. **单项目零回归**：CLI/TUI 缺省路径行为不变（回落语义：无会话根时与旧版逐字节一致）；既有 undo/snapshot/doctor 套件全绿。
6. **范围与纪律**：限 `src/commands.py` + `tests/`（seam 若需微调 config.py 须 PR 说明理由）；触装配面必跑 check_surface.py；不删测试/不弱化断言/不关 lint；禁 `tmp_path`；C901 ≤10。
7. **统一门禁**：`python scripts/check.py --fast --tests tests/test_session_root_dispatch.py tests/test_undo.py <新增测试>` 全绿；全量不新增失败（预存族除外）。
8. **证据要求（PR 必附）**：缓存键控前后行为对比、双项目分叉探针输出、全局根断言输出、调用点清单、check.py 输出、遗留问题。

### #429 调度层配置读取（泳道 B，`fix/issue-429`，基于开工时最新 main）

1. **任务携带属主 Config**：`_dream_job` 改由 `register_dream_job` 注入属主 config（不再执行时裸读重读）；`_meta_job` 消费已传入的 `_config` 参数（现状忽略之仍裸读——修复），仅 None 时回落裸读保旧行为；cron 主路 `args=[agent, config, task, on_done]` 已携带 config，**零改动**（测试证无回归）。
2. **双项目实证**：两项目各挂一条 sched 任务（不同 `schedules_dir`/模型名），各自读属主项目配置（测试断言）；GUI 从无关目录启动 + 多项目 → sched 任务行为不受启动 cwd 影响（monkeypatch cwd/发现路径的确定性测试，不靠概率）。
3. **gui_main 边界注释**：启动裸读（L87/L113）保持，加注释说明边界（进程未切项目前 cwd 即唯一信息源）；不改行为。
4. **零范围扩张**：限 `src/scheduler.py` + `src/sched_meta.py` + `src/gui_main.py`（注释）+ `tests/`；`gui/runtime.py` 已注入 config 实证**无需改动**（若开发中发现须改 → 停并升级协调方，装配面变更须重评）；不删测试/不关 lint/不降标准；禁 `tmp_path`。
5. **统一门禁**：`python scripts/check.py --fast --tests tests/test_scheduler.py tests/test_sched_pending.py tests/test_sched_reliability.py tests/test_sched_autonomy.py <新增测试>` 全绿；全量不新增失败（预存族除外）。
6. **证据要求（PR 必附）**：裸读点处置表（scheduler L1677 / sched_meta L445 / gui_main L87+L113+L155）、双项目测试输出、cwd 无关性探针输出、check.py 输出、遗留问题。

### #426 母票收口（三子票全关后执行，无独立开发）

1. **母票验收口径审计**：全仓 grep 裸 `load_config()` 残留面逐点列出并说明归属——合法残留仅限：单项目入口（CLI `main.py` 启动、`gui_main.py` 启动/向导、安装兜底）与旧测试回落面；其余读取面均会话绑定（#427/#428/#429 覆盖）。
2. **关闭动作**：审计通过 + 三子票 Issue 均关闭 → 关闭 #426（评论附审计表 + 三子票链接）+ 输出本族总交付报告。

## 执行顺序与 PR 策略

1. **开工（模式 A 串行，已定案）**：① 建 `wt-cmd-config`（`fix/issue-427`，基于 main `2599e8e`）派 #427 dev → ② #427 合并后同 worktree 切 `fix/issue-428` 派 #428 dev → ③ 建 `wt-sched-config`（`fix/issue-429`，基于当时最新 main）派 #429 dev。（模式 B 未采用：不并行派发。）
2. **每票交付链**：dev Agent（worktree 内；开源参考复核 → 开发 → `python scripts/check.py --fast --tests <定向>` 绿 + 装配面票加 `check_surface.py` → push + PR）→ **独立验证 Agent**（与 dev 不同实例、只读、实跑逐条核 AC，结论 `PASS / PASS+NOTES / FAIL @ <head sha>`）→ CI 三绿（ubuntu test / windows test-windows / lint）→ **人工确认合并**（仓库约定，squash）→ main 复验（check.py + 定向套件）→ 清理 worktree/分支 → 回填本表与交付记录。
3. **PR 策略**：一票一 PR（`Fixes #427` / `Fixes #428` / `Fixes #429`），正文含 AC 逐条勾选 + 验证证据 + 统一检查结果 + 遗留问题 + 默认行为变化说明；#426 不发 PR（跟踪票，收尾评论关闭）。
4. **FAIL 处理**：退回原 dev Agent 修复后重验（代码变更旧结论作废）；CI 红先分诊预存 flaky vs 本 PR 回归。
5. **错误转化**：纠错记 `docs/agent-mistakes.md`；同类第二次须附自动检查并登记 `docs/RULES.md`。
6. **收尾**：三子票合并 + #426 审计关闭后输出第八批总交付报告。

## 交付记录（合并后回填）

| Issue | PR | 合并 SHA | 验证结论 | 测试结果 | 遗留 |
|---|---|---|---|---|---|
| #427 | [#430](https://github.com/newkicar/truly-jarvis/pull/430)（head `c1e10d8`） | **`8c9cb23`**（squash，2027-01-02T12:52:42Z，用户确认） | **PASS+NOTES @ `c1e10d8`**（独立验证 Agent detached worktree `wt-427-verify` 全亲自实跑：AC 7/7 独立实证不采信声称（seam 探针缺省踩根/False 不踩 + 16 点逐行对账 + 双项目独立复现 B 读 B 写 B A 零污染 + `get_project_root()` 不变探针 + 纪律审计零越界）+ editable install 假绿排除首查过 + **红绿交叉复证**（head 14 绿 / 回退基线 src 12F2P 真红 / 恢复 14 绿；与 dev「13F」差 1 条实证系 .env 环境差异非虚报）+ 偏差①-④核实属实；报告 issuecomment-8306876242） | 回归 234 passed（session_root_dispatch + session_config_dispatch + commands + streaming）；check.py PASSED；CI 三绿（run 53296777250：lint 21s / windows 2m12s / ubuntu 26m21s）；**合并后 main 复验全绿**（`8c9cb23` check PASSED + 定向 234 passed） | ①`test_commands.py` 23 条 goal 测试依赖根 `.env`（预存测试卫生债，缺 .env 基线与 head 同败——建议另立 Issue）；②GUI 自动压缩 `gui/time_travel_dialog.py` L137 / streaming `streaming.py` L1593 未传 permission_state → 回落裸读（超本票范围，装配面冻结模块未触碰，#426 族后续）；③`/templates` 热重载分支覆盖缺口（观察项）；④L51/L66 `checkpoint_keep`/`snapshot_auto_enabled` 缓存裸读 → **#428**（泳道 A ② 接续） |
| #428 | [#431](https://github.com/newkicar/truly-jarvis/pull/431)（head `a633bb8`） | **`54dfe34`**（squash，2027-01-02T13:44:30Z，用户确认） | **PASS+NOTES @ `a633bb8`**（独立验证 Agent detached worktree `wt-428-verify` 全亲自实跑：AC 8/8 独立实证不采信声称 + **证伪通过**（键控改回单值后 B 读到 A 的值，非 vacuous）+ 红绿交叉复证（head 8P / 基线 src 7F1P 与声称一致 / 恢复 8P）+ 门禁数字全对齐（check_surface 241 / 定向 48 / check.py 25）+ #427 零回退实证（diff 不触 config.py，`_session_config`/`_session_root` 逐字未动）+ 偏离①-③核实属实（manifest 机械 1 行 / stash 条目未消费零污染 / amend 无评审影响）；报告 issuecomment-8307800514） | 定向 60 passed（session_root_dispatch + session_config_dispatch + issue_428_scoped_keep_cache + undo + issue_361）；check.py PASSED；CI 三绿（run 53302303578：lint 10s / windows 2m18s / ubuntu 21m17s）；**合并后 main 复验全绿**（`54dfe34` check PASSED + 定向 60 passed） | ①自检表红态列形态混排（整文件基线跑时进程级缓存毒化 test 5/6 红态形态，单跑复现一致；恰是原 bug 跨读污染又一实证，观察项）；②有根缓存进程内永久（与旧语义一致非回归）；③范围外 6 处调用方走 root=None 回落：`streaming.py` L1302/L1318、`gui/main_window.py:555`、`gui/runtime.py:917`、`tui.py:2843/3067`（签名已备好，透传为后续增强；#426 母票收口审计核对归属） |
| #429 | [#432](https://github.com/newkicar/truly-jarvis/pull/432)（head `95341d0`） | **`27945a0`**（squash，2027-01-02T14:13:35Z，用户确认） | **PASS+NOTES @ `95341d0`**（独立验证 Agent detached worktree `wt-429-verify` 全亲自实跑：AC 6/6 独立实证不采信声称 + 独立探针（probe_guard 锁根双属主同一性 + 零裸读 + `_meta_job(None)` 回落旧行为）+ boobytrap 反证非 vacuous + 红绿交叉复证（head 7P / 基线 src 5F2P 与声称一致 / 恢复 7P）+ 门禁复跑 RC=0（102 passed）+ `gui/runtime.py`/`config.py`/`commands.py` diff 均 0 行（#427/#428 零回退）+ 语义注记核实属实且对齐（cron 主路同为注册时冻结，`reload_schedules` 重注入）+ **与开发方声称零不一致**；报告 issuecomment-8308460979） | 定向 102 passed（scheduler + sched_pending + sched_reliability + sched_autonomy + issue_429_sched_owner_config）；check.py PASSED；CI 三绿（run 53306608018：lint 19s / windows 2m29s / ubuntu 19m36s）；**合并后 main 复验全绿**（`27945a0` check PASSED + 定向 102 passed） | ①dream/meta config 冻结注册时点（与 cron 主路既有语义对齐；运行中改配置需 `/reload-schedules` 或重启，已如实录 PR）；②GUI Qt 端到端「无关目录启动 + 多项目 sched」未做专门测试（重 Qt 依赖，内核层已同构实证）；③`check_pr.py` 证据目录对纯后端票不适用（#427/#428 先例） |

### 第八批遗留项处置（2027-01-02，用户定案）

- **test-hygiene 债已立票 [#436](https://github.com/newkicar/truly-jarvis/issues/436)**（`ready-for-agent`）：test_commands.py goal 测试族 ~23 条无根回落裸 `load_config()` → 无 .env 环境（新 worktree/便携版/CI）假红 KeyError 族；修法方向 = harness 级 `.env` 发现链隔离（`_goal_harness.py` 补 JARVIS_HOME 隔离的最后一块，#72 先例）；AC 6 条（无 .env 全绿 / 有 .env 行为不变 / 零 src 触碰 / 测试纪律 / 红绿证据 / 双环境门禁）。
- TUI 3 处单项目豁免（#433 PR 遗留已录）/ permission_state 并发覆写边界（AGENTS.md 已知项）——不立票，待触发面出现（TUI 多项目化）再处理。

---

# Agent 队列状态表（第七批：#420/#422/#424 测试 flaky 治理与守卫收口，2027-01-02 开工）

> ## 🏁 批次收官（2027-01-02）：3/3 全部合并（#420→`5fa4697` / #422→`62b2726` / #424→`c604622`），#420/#422/#424 均已关闭，worktree/分支清理完毕，main 复验全绿。本批由验证期间连环立项驱动（#420 验证发现 #422 → #422 验证发现 #424），三泳道串行收口。

> 状态：⬜ 未开工 / 🔵 进行中 / 🟡 待验证 / 🟢 已交付（PR 合并 + Issue 关闭）/ 🔴 阻塞

## 队列总览

| Worktree | 泳道 | Issue（泳道内顺序） | 依赖 | 状态 |
|---|---|---|---|---|
| `wt-420-flaky`（分支 `fix/issue-420`） | A：测试卫生 | #420 flaky：test_wait_modal_dismiss_timeout_auto_rejects CI 间歇红 | 无（唯一开放 Issue；#399 已关闭，无依赖链） | 🟢 **#420 已交付，泳道 A 收工**——[PR #421](https://github.com/newkicar/truly-jarvis/pull/421) squash 合并 **`5fa4697`**（2027-01-02T06:19Z，用户确认合并），Issue #420 经 Fixes 自动关闭（COMPLETED）；worktree/本地分支已清理、远端分支随合并自动删除；**main 复验全绿**（`5fa4697` 上 check.py --fast PASSED + 定向 85 passed，#422 flaky 未发作）；交付记录见下表 |
| `wt-422-esc-flaky`（分支 `fix/issue-422`） | B：测试卫生/守卫收口 | #422 flaky：test_idle_double_esc_does_not_kill_active 本机间歇红（WorkerFailed: NoMatches #session_sidebar，undo worker 屏幕销毁后查询未守卫） | 无（#420 验证期间发现、基线对照证预存；基于 #421 合并后 main，与已合入内容零交叠） | 🟢 **#422 已交付，泳道 B 收工**——[PR #423](https://github.com/newkicar/truly-jarvis/pull/423) squash 合并 **`62b2726`**（2027-01-02T07:25Z，用户确认合并），Issue #422 经 Fixes 自动关闭（COMPLETED）；worktree/本地分支已清理、远端分支随合并自动删除；**main 复验全绿**（`62b2726` 上 check.py --fast PASSED + 定向 70 passed）；交付记录见下表 |
| `wt-424-tuiturn-guard`（分支 `fix/issue-424`） | C：守卫收口（主动加固） | #424 tui_turn.py TurnPresenter 日志捕获 `call_from_thread(query_one("#messages"))` 无守卫（#422 同族遗留，拆屏窗口理论可达，**无实际发作记录**） | 无（#422 验证期间核实立项；基于 #423 合并后 main，与已合入内容零交叠） | 🟢 **#424 已交付，泳道 C 收工**——[PR #425](https://github.com/newkicar/truly-jarvis/pull/425) squash 合并 **`c604622`**（2027-01-02T08:01Z，用户确认合并），Issue #424 经 Fixes 自动关闭（COMPLETED）；worktree/本地分支已清理、远端分支随合并自动删除；**main 复验全绿**（`c604622` 上 check.py --fast PASSED + 定向 84 passed）；交付记录见下表 |

## 并行度与冲突分析

- **并行度**：批开时并行度 1（唯一开放 Issue #420，2027-01-02 triage：needs-triage → `bug` + `ready-for-agent`）→ 1 worktree / 1 泳道 / 1 PR；批中 #420 验证期间发现预存 #422，经用户决定追加泳道 B（泳道 A 交付后开工）；#422 验证期间核实同族遗留 #424，经用户决定追加泳道 C（泳道 B 交付后开工）。三泳道**先后串行**（非同时并行——本机 pytest 不并发纪律），各基于前一泳道合并后 main 建分支、零交叠无需 rebase。
- #420 文件面：`tests/test_tui.py`（主用例 + `test_esc_three_fast_primes_undo_survives_gate_release`）、`tests/test_goal_immediate.py`（`test_tui_goal_edit_mid_turn_kick_queued_once`）、共享等待 helper（tests/ 新模块，已交付 `tests/_tui_wait.py`）。**不触装配面/工具面** → 无需 `check_surface.py`；若开发中发现须触 `src/`（生产时序真实缺陷），按 AC⑤ 停止并升级人工确认。
- **开源参考（AGENTS.md 强制要求 1，2027-01-02 完成）**：① Textualize/textual#1606 / #3484——上游确认 pilot pause 竞态族，有界等待为正解方向；② huggingface/tau#410——同型失败（单次 `pilot.pause()` 后断言 screen 状态、高负载间歇红），建议修复 = 有界 pause 循环至谓词成立；③ lilbee `tests/_async_wait.py`——共享 `wait_until(pilot, predicate, max_pauses/timeout)` helper 范式（对应 Issue 建议方向 3「共享等待 helper 收口一处」）；④ Textual PR #6142——禁任意 sleep、确定性等待。**强制要求 2（deepagents 语法经 docs-langchain 确认）N/A**：纯测试修复，不触 deepagents API 面。
- 根因快照（规划方读码确认）：`_wait_modal_dismiss`（src/tui.py L3474）先 `push_screen` 后 `asyncio.wait_for(done.wait(), timeout=approval_timeout_seconds)`；测试注入 0.2s 超时，CI 高负载下单次 `pilot.pause()` 耗时可能超过 0.2s → 超时自动拒绝已 pop modal → `isinstance(app.screen, PermissionModal)` 断言见已弹屏幕栈 → 「审批弹窗未打开」。
- 本机测试纪律（AGENTS.md）：pytest 不并发——单 worktree 串行天然满足；稳定性循环 = 主用例单进程串行重复；全量不本机跑（留 CI），本机只跑定向测试 + `check.py --fast`。
- 已知预存失败族（不计入本批新增失败）：test_config×3、test_rag native 崩、GUI 退出期崩族（rc=139 容忍）。

## 验收标准（AC 摘要，完整版以 Issue 正文为准；三 Issue 均已补 AC，满足「无 AC 不开工」）

### #420（已交付，AC 判定见交付记录）

1. **竞态消除（主用例）**：不再依赖「0.2s 超时 vs 单次 pilot.pause() 断言」时序竞态（modal push 确定性捕获，或有界等待 + 足够容差并说明余量依据）；#378 AC3 语义保持（超时 → 自动拒绝 `{"decision": "reject"}` +「审批超时」通知），超时机制本身仍是将被对象。
2. **稳定性证据**：主用例本机连续 ≥30 次全绿（附循环命令与摘要）+ `tests/test_tui.py` 整文件绿；最终裁决以 CI ubuntu 全量为准。
3. **失败诊断**：断言失败时附 screen 栈/当前屏幕类型诊断。
4. **同族评估（PR 声明决定）**：`test_esc_three_fast_primes_undo_survives_gate_release` 与 `test_tui_goal_edit_mid_turn_kick_queued_once` 是否以共享 helper 统一改造（改造 → helper ≥2 处复用 + 两用例全绿不误伤；不改造 → 写明理由）。
5. **零范围扩张**：限 `tests/`（含 helper 模块）；不触 `src/`（生产缺陷 → 停止升级）；不删测试、不关 lint、不降标准；禁 `tmp_path`/`tempfile.mkdtemp`（`os.makedirs` 自建）；禁盲 sleep。
6. **统一门禁**：`python scripts/check.py --fast --tests tests/test_tui.py tests/test_goal_immediate.py` 全绿；全量不新增失败（预存族除外）。
7. **证据要求（PR 必附）**：修复前后差异说明、稳定性循环输出、check.py 输出、同族评估决定、遗留问题。

### #422（泳道 B，2027-01-02 补 8 条）

1. **复现证据先行（修复前）**：循环跑该用例 ≥20 次记录复现率与完整 traceback（traceback 精确指向未守卫行）；未复现如实报告调整策略，不得编造。
2. **根因修复**：实证确认的根因路径补 NoMatches 守卫（tui-ux7 同款 `try/except NoMatches`；Textual 8.x 中 `NoMatches` 在 `textual.css.query` 非 `textual.errors`）；根因与假设不符时以实证为准。
3. **同族排查**：全面排查 src/tui.py 后台/异步写路径未守卫 query 点一并修复；不修的点 PR 遗留段如实列出，不得静默。
4. **修复后稳定性**：该用例 ≥30 次连续全绿 + `tests/test_tui.py` 整文件绿；CI ubuntu 最终裁决。
5. **测试侧加固（可选）**：时序观察点用 `tests/_tui_wait.py::wait_until`（#420 引入）收口、禁盲 sleep；无需改则 PR 说明。
6. **范围与纪律**：限 src/tui.py + tests/test_tui.py + 必要 helper；触装配面必跑 check_surface.py；不删测试/不弱化断言/不关 lint；禁 tmp_path；C901 ≤10 不加 noqa。
7. **统一门禁**：`python scripts/check.py --fast --tests tests/test_tui.py` 全绿；全量不新增失败（预存族除外）。
8. **证据要求（PR 必附）**：修复前后复现率对比、循环输出摘要、check.py 输出、同族排查清单（已修/遗留分列）、遗留问题、默认行为变化说明。

### #424（泳道 C，2027-01-02 补 7 条；主动加固项，证据口径特殊）

> 性质：**主动加固、非灭火**——无该路径实际 flaky 发作记录，主证据 = 确定性探针，不要求概率循环、不得编造复现率。

1. **可达性确认（读码先行）**：确认 `tui_turn.py` `TurnPresenter.__init__` 的 `call_from_thread(query_one("#messages"))` 无守卫 + `_stream_agent` 在 worker 线程内（拆屏窗口可达）；**不可达则如实报告重评 wontfix，不硬修**。
2. **修复安全（防 None 传播）**：日志捕获补守卫；`self.log` 下游 6+ 处使用（L73/L136/L173/L241/L290），naive「except→None」会变 AttributeError——须端到端安全（使用点 None 守卫/no-op 兜底/提前返回）；只吞 NoMatches、余异常照抛；正常路径零行为变化（参照 #423 五处守卫范式，导入源 `textual.css.query`）。
3. **确定性探针（主证据）**：构造无 `#messages` 屏状态，实证修复前抛/修复后不抛 + 下游不 AttributeError；落 `.scratch/` 或固化为 `tests/test_tui_turn.py` 确定性用例（不用 tmp_path、不 flaky）。
4. **NOTES-2 决定须声明**：`action_copy_picker.after_close`（约 L3661-3662）同形未守卫（UI 线程推屏、预存理论窗口）——建议一并修（同款 3 行守卫）；不修则写理由，不静默。
5. **回归与门禁**：`tests/test_tui_turn.py` + `tests/test_tui.py` 整文件绿；`check.py --fast --tests tests/test_tui_turn.py tests/test_tui.py` 全绿；全量不新增失败（预存族除外）。
6. **范围与纪律**：限 `src/tui_turn.py`（+ `src/tui.py` 若修 NOTES-2）+ `tests/`；触装配面必跑 check_surface.py；不删测试/不弱化断言/不关 lint；禁 tmp_path；C901 ≤10 不加 noqa。
7. **证据要求（PR 必附）**：可达性分析、确定性探针输出（前抛/后不抛）、NOTES-2 决定、check.py 输出、回归结果、默认行为变化说明。

## 执行顺序与 PR 策略

1. **开工**：`wt-420-flaky`（`fix/issue-420`，基于最新 main `bb69ef4`）。
2. **交付链**：开发 Agent（worktree 内）→ `check.py --fast --tests tests/test_tui.py tests/test_goal_immediate.py` 绿 + 稳定性循环 ≥30 → push + PR（`Fixes #420`，正文含 AC 逐条勾选 + 证据 + 检查结果 + 遗留）→ **独立验证 Agent**（与 dev 不同实例、只读、实跑逐条核 AC，结论绑定 head SHA：PASS / PASS+NOTES / FAIL）→ CI 三绿（ubuntu test / windows test-windows / lint）。
3. **合并**：**合并动作默认需人确认**（仓库约定，docs/agent-workflow.md §0/§5）；确认后 squash 合并 → 验证 main（check.py + 定向套件）→ 清理 worktree/分支 → 回填本表与交付报告。
4. **FAIL 处理**：退回开发 Agent 修复后重验（代码变更旧结论作废）。
5. **错误转化**：纠错记 `docs/agent-mistakes.md`；同类错误第二次出现须附自动检查并登记 `docs/RULES.md`。
6. **泳道 B（#422，批中用户决定追加）**：泳道 A 交付后即开工——worktree `wt-422-esc-flaky`（`fix/issue-422`，基于合并后 main `4defb1c`）；文件面 src/tui.py + tests/test_tui.py 与 #421 已合入内容零交叠（基于合并后 main，无需 rebase）；交付链同泳道 A（dev → check → PR → 独立验证 → CI 三绿 → 人工确认合并）。
7. **泳道 C（#424，批中用户决定追加）**：泳道 B 交付后即开工——worktree `wt-424-tuiturn-guard`（`fix/issue-424`，基于合并后 main `1f5421c`）；文件面 src/tui_turn.py（+ src/tui.py 若修 NOTES-2）+ tests/ 与已合入内容零交叠（基于合并后 main，无需 rebase）；**证据口径特殊**（主动加固、无概率 flaky → 确定性探针为主证据，dev 先做可达性确认，不可达则重评 wontfix）；交付链同泳道 A/B（dev → check → PR → 独立验证 → CI 三绿 → 人工确认合并）。

## 交付记录（合并后回填）

| Issue | PR | 合并 SHA | 验证结论 | 测试结果 | 遗留 |
|---|---|---|---|---|---|
| #420 | [#421](https://github.com/newkicar/truly-jarvis/pull/421)（head `01db06f`） | **`5fa4697`**（squash，2027-01-02T06:19:15Z，用户确认） | **PASS+NOTES @ `01db06f`**（独立验证 Agent  detached worktree 全亲自实跑：AC 7 条全过 + **竞态探针实证旧红新绿**（注入 0.5s 延迟 > 0.2s 超时场景）+ 独立 30/30 循环 + 同族 10/10×2 + 免疫性质复核「无可被负载翻转的窗口」；报告 issuecomment-8299460119） | 稳定性 30/30；定向 85 passed；check.py PASSED；CI 三绿（run 53246465100 @ head）；**合并后 main 复验全绿**（`5fa4697` check PASSED + 85 passed） | 预存 flaky `test_idle_double_esc_does_not_kill_active`（基线同发作证范围外）立项 **#422** 已派泳道 B；`wait_until` 不吞谓词异常（观察项，标准行为无风险）；同文件其余 pilot 时序用例无此竞态形态（600s 缺省超时）未动，后续发作可复用 `tests/_tui_wait.py` helper |
| #422 | [#423](https://github.com/newkicar/truly-jarvis/pull/423)（head `30bae57`） | **`62b2726`**（squash，2027-01-02T07:25:24Z，用户确认） | **PASS+NOTES @ `30bae57`**（独立验证 Agent detached worktree 全亲自实跑：AC 8 条全过 + **flake 双向证据**——head 30/30 绿 vs 基线 `4defb1c` 8/20 红（40%，签名分布 5×`#messages` + 3×`#session_sidebar`，traceback 归属实证两形态同源于 `_apply_undo_result`）+ 确定性探针基线炸/head 不炸 + 假绿排除（tests/ 零改动 + 基线同一测试仍发作）+ 守卫只吞 NoMatches/契约不变/正常路径零行为变化 + 21 处 call_from_thread 守卫面闭合复核；报告 issuecomment-8301565107） | 稳定性 head 30/30 + 基线 8/20 红；整文件 70 passed；check.py PASSED；CI 三绿（run 53261980799 @ head）；**合并后 main 复验全绿**（`62b2726` check PASSED + 70 passed） | 同族遗留 `tui_turn.py` L57-59（真未守卫、异步可达、无实际发作记录，主动加固）立项 **#424** 已派泳道 C；`action_copy_picker.after_close` 理论窗口（UI 线程推屏、预存）并入 #424 关联观察段 |
| #424 | [#425](https://github.com/newkicar/truly-jarvis/pull/425)（head `b9f7916`） | **`c604622`**（squash，2027-01-02T08:01:28Z，用户确认） | **PASS+NOTES @ `b9f7916`**（独立验证 Agent detached worktree 全亲自实跑：AC 7/7 全过 + **None 传播逐点核实**（grep 全部 10 处 `self.log` 引用、4 守卫点全覆盖 base 版 5 解引用点零遗漏、实读 `app._finalize_ai_stream` 内核非 None-safe 且零改动证 presenter 侧收口必要、ValueError/RuntimeError/KeyError 照抛）+ **假绿排除**（head tests + base src 交叉实验：`missing_messages` 条 base-src FAIL/head PASS）+ 独立探针 7/7 PASS（含真实 Textual App 端到端、实证真实抛出异常与 `tui_turn.NoMatches` 同类对象对账闭环；避开 editable install 陷阱实测 `__file__`）；报告 issuecomment-8301951561） | 回归 84 passed；check.py PASSED；CI 三绿（run 53266693049 @ head，GUI 子集 ~29min 波动）；**合并后 main 复验全绿**（`c604622` check PASSED + 84 passed） | 无阻塞遗留；已知边界（与 PR 声明一致）：拆屏期被丢弃的上屏内容不可恢复（屏已拆语义上无处可显）；`check_surface.py` 无参模式扫未提交改动、干净 checkout 恒 vacuous pass（工具语义备注，权威范围审计以提交 diff 为准） |

---

# Agent 队列状态表（第六批：#399 /goal 优化图 9 子任务，2027-01-01 开工）

> ## 🏁 批次收官（2027-01-02）：9/9 全部合并，#399 已关闭
> 合并链：#413→#412→#411→#415→#414→#417→#416→#418→#419（main 终态 `7d79949`，check PASSED + goal 全族 19 文件 850 passed）。#399 整图验收完成（总结评论见 issue）。3 个 worktree 与全部 feat/goal-* 分支（本地+远端）已清理。遗留清单与过程资产记录见 #399 关闭评论；flaky tracking issue 已开（[Issue #420](https://github.com/newkicar/truly-jarvis/issues/420)，needs-triage）。

> 状态：⬜ 未开工 / 🔵 进行中 / 🟡 待验证 / 🟢 已交付（PR 合并 + Issue 关闭）/ 🔴 阻塞

## 队列总览

| Worktree | 泳道 | Issue（泳道内顺序） | 依赖 | 状态 |
|---|---|---|---|---|
| `wt-goal-cmd-gui`（A：命令面→GUI 链） | A | ① #401 预算可调 → ② #410 即时生效 → ③ #400 GUI 目标卡片 | 前置 #376/#364 已合入 main；#410 的 budget/timeout 路由软依赖 #401 先行；#400 硬依赖 #410（main_window 后置处理同区域，正文明示「建议本 issue 先行」） | 🟡 **#401 待合并（CI 尾项）**——[PR #413](https://github.com/newkicar/truly-jarvis/pull/413)（head `f73c9ca`）**增量重验 PASS+NOTES**（range-diff patch-id 全等零漂移 + 合并套件 450 passed + 集成探针 27/27：时间耗尽与压缩旗两机制正交不互吞 + check PASSED；叠加原全量验证 PASS+NOTES @ `9aa5e2c`，AC 5 条已覆盖）；🟢 **#401 已交付** / 🔵 #410 开发中——#401 [PR #413](https://github.com/newkicar/truly-jarvis/pull/413) squash 合并 `0b6c97a`（2027-01-02T00:34Z），Issue #401 经 Fixes 自动关闭，main 复验全绿（check PASSED + 集成套件 450 passed）；#410 已提 [PR #415](https://github.com/newkicar/truly-jarvis/pull/415)（head `ae3a0dd`，基于 `0b6c97a`）：slash_policy GUI lock→immediate（对齐 TUI）+ GUI/TUI kick 分流 + goals.py 并发护栏（`_GOALS_WRITE_LOCK`/`_guarded_mutate` 收口 14 mutator + 冲突重试）+ goal_set C901 拆函数（16→≤10 未用 noqa）；定向全绿 + check PASSED + commands.py 零触碰；**#412 已合并（`003fd15`）后已 rebase 至终态 main**：head `c0e3327`（单提交）——唯一冲突块 goals.py `goal_complete`（护栏式+审计块内嵌，写入顺序忠实 #402）；#402 两个审计 mutator 收口进 `_guarded_mutate`（16 mutator 全过唯一写入口）并修复收口暴露的 `UnboundLocalError` 真 bug（details 归一外提）；定向 319+230+310+108 全绿 + check PASSED（基线 9 零新增）；🔵 **完整验证 PASS+NOTES** @ `c0e3327`（AC 6 条全达成 + 独立探针 15/15 + 套件 783 passed + 16 mutator 收口无绕过 + 范围审计干净；NOTES：commit message 计数 14 实为 16 文案不准 / TUI kick 窄竞态观察不阻断 / CI flaky）；CI 重跑绿（16m42s pass）；🟢 **squash 合并 `74a4d2d`**（2027-01-02T01:45Z），Issue #410 经 Fixes 自动关闭，main 复验全绿（check PASSED + 11 文件集成套件 533 passed）；🔵 #400 GUI 目标卡片 dev Agent 已派发（worktree 切 `feat/goal-gui-card`——Issue 推荐名，基于 `74a4d2d`；已知 #414/#416 未合并，进度显示以 goal_text 为数据源不依赖 Goal.progress）；🟢 **#400 已交付**——[PR #417](https://github.com/newkicar/truly-jarvis/pull/417)（head `4785677`）：新模块 goal_card.py（GoalCard 嵌双槽 pane 栈上方，进度读 goal_status 同源；按钮唯一出口 on_action→_execute_slash 命令面零新写路径；终态仅 clear；objective 80 字折叠）+ 续跑提示行单点 goal_hint（签名去重就地 rebind + pane 销毁守卫）；定向 12+75+63+31 全绿 + check PASSED；🟢 **完整验证 PASS** @ `4785677`（三票验证中唯一裸 PASS：AC 5 条全实证 + 探针 24/24 + 539 passed + diff 纯新增 755/0 对 #410 零回退 + 零新状态写路径/零新模型权限 + check PASSED 新增 noqa 3 处甄别合规；**合并前瞻**：可独立合并无需 rebase——与 #414 同触 runtime.py 但 hunk 相距 ~80 行双向无冲突，#416 不触 src/gui/）；lint/test-windows 绿、ubuntu 27m44s 三绿 → 🟢 **用户确认现已合并 `79ebfbc`**（2027-01-02T02:36Z），Issue #400 经 Fixes 自动关闭，**泳道 A 收工**；main 复验全绿（check PASSED + 12 文件集成套件 582 passed） |
| `wt-goal-core`（B：goal 内核链） | B | ① #402 完成审计独立化 → ② #405 子代理记账与等待 → ③ #406 无进展检测加强 | #402 依赖 #376 verify 角色（已合入）；#405 依赖 #364 后台子代理（已合入），记账口径软依赖 #402 审计数据结构 | 🟢 **#402 已合并**——[PR #412](https://github.com/newkicar/truly-jarvis/pull/412)（head `40a50a2`）**增量重验 PASS+NOTES**（range-diff 补丁逐字等价零漂移 + 合并套件 445 passed + 集成探针 26/26 + check PASSED；叠加原全量验证 PASS+NOTES @ `3ea65a6`，AC 5 条+硬约束 6 项已覆盖）；**已确认先 #413 后 #412 并执行**（#413 合并 `0b6c97a`）；#412 rebase 至含 #401 的 main 遇 **5 文件 9 处冲突**（commands.py×5 / goals.py / slash_completion.py / test_commands / test_goals，均为 #401/#402 双方新增同区域交错型），已 abort 恢复干净 `40a50a2`；🔵 **#412 rebase+拆分已交付**——原 #402 dev Agent 解 9 处冲突（机械保留双方新增，逐 hunk 记录存档）+ 协调方批准 C901 拆分（to_dict C14→4 / get_goal C11→8，独立 commit），head `de693f0`（两提交：`8711ceb`+`de693f0`），合并套件 518 + surface 231 + check PASSED；**独立轻量重验 PASS+NOTES** @ `de693f0`（9 处冲突解决全过审 + 独立探针 53/53 互斥边界实证 + 拆分前后逐字节等价 + 范围审计干净）；CI 三绿（ubuntu 预存 flaky 第 3 次发作→重跑 15m51s pass，run 53225065630）；🟢 **squash 合并 `003fd15`**（2027-01-02T01:10Z），Issue #402 经 Fixes 自动关闭；#405 已提 [PR #416](https://github.com/newkicar/truly-jarvis/pull/416)（head `3120786`，基于 `003fd15`）：usage_delta 单一出处 + 尾部增量口径（防 resume 重复计账）+ Goal 主/子构成桶（仅 >0 写键零漂移）+ 后台/审计记账 fail-open + bg_inflight 等待明示 + 构成展示；定向 801+25+70+389 全绿 + check PASSED；🔵 **完整验证 PASS+NOTES** @ `3120786`（AC 4 条无虚报 + 探针 8/8 + 本地 937 passed + fail-open 三线实证 + 零漂移逐字节；**红线澄清**：workflow_agents.py 实际零 diff——dev 简报文件归属有误，`_run_completion_audit` 在 goal_tools.py、runner 在 goal_audit.py，#402 约束完好；NOTES①：预存并发写竞态扩面——`_atomic_write` 固定 tmp+无锁，基线 003fd15 同复现（47 错），**#415 护栏（_GOALS_WRITE_LOCK）合并后即修复**，届时再评估是否仍需跟进票；NOTES②：同步 task 用量经主流水线计入、构成落 main 桶，PR 已披露）；CI lint/windows 绿、ubuntu 19m1s 绿（旧基线 `3120786`）；🔵 **#415 合并后收口 rebase 已交付**——head `c034959`（基于 `74a4d2d`）：冲突仅 goals.py 两块（`goal_note_tokens` 护栏化——构成桶折进 `_mutate` 与钳顶同锁单次落盘、source 校验外提、d==0 no-op 保持；`after_turn` 记账改 `_bookkeep` #410 口径）；**竞态扩面消除**（异步记账写全经 `_GOALS_WRITE_LOCK` 串行，闭环 #405 验证 NOTES①）+ fail-open 三线保持；40+518+346 全绿 + check PASSED（test_tui 两例定性负载 flaky，纯 main 基线 70/70 实证）；🟢 **轻量重验 PASS+NOTES** @ `c034959`（收口 6 项全过 + **竞态闭环实证**：8 线程×30 次主路×子代理同打同一 goal 0 错、tokens 精确守恒、`_atomic_write` max_concurrent=1、NOTES① 正式闭环 + fail-open 三线重打全过 + 零漂移逐字节 + 探针 24/24 + 集成 518 passed；NOTES：test_goal_immediate TUI pilot 时序族负载 flaky 1 次建议入已知清单，#410 侧文件非本 PR 回归）；只差 ubuntu CI（lint/windows 绿）→ 绿即按预授权合并；#406 排队 → **CI 三绿（run 53232817637）后 #414 先合（02:17Z），#416 转 CONFLICTING（与 #404 同触 goals.py 区域）——跟进 rebase 已交付**——head `3a8230e`（基于含 #404 的最新 main tip）：goals.py 5 冲突块全「同位追加双方保留」（Goal 四字段/streak×账目/nudge×bg_wait 双函数/continuation 双追加块/after_turn ctx 双键），不变量与 #404 零改动保持；1037 passed 五批全绿 + check PASSED；🟢 **轻量重验 PASS+NOTES** @ `3a8230e`（首轮曾误判 FAIL——`origin/main...HEAD` 全量 diff 把两轮已接受的 5 处 BLE001 noqa 误计新增，协调方裁定 + 原验证实例复核改判，误判已登记 agent-mistakes `3dc2941`；实质核查全过：5 共存块无吞并 + #404 零改动逐字 + 探针 28 项含混合并发账目守恒 + 541 passed + check PASSED）；lint/test-windows 绿、ubuntu 16m37s 三绿 → 🟢 **用户预授权 A 序合并 `05616f3`**（2027-01-02T02:44Z），Issue #405 经 Fixes 自动关闭；main 复验全绿（check PASSED + 14 文件集成套件 652 passed）；🔵 **#406 开发已派发**（泳道 B 最后一票，worktree 切 `feat/goal-no-progress` 基于 `05616f3`；守卫层计数同源复用 + 跨平台纪律新增为门禁；不依赖未合并的 #418）；🟢 **#406 已交付**——[PR #419](https://github.com/newkicar/truly-jarvis/pull/419)（head `4056cf1`，12 文件 +731/−17）：DoomLoop `on_call` seam（指纹/签名同源复用零注册表改动）+ 两类检测器（同签名重复 4 / 零变更轮 8，缺省开可 0 禁用）+ nudge→paused 两段式 + paused 尾注渲染 + 三前端透传；新测试 30 + 608 passed + surface 全绿 + check PASSED；🟢 **完整验证 PASS+NOTES** @ `4056cf1`（探针 54/54 + 648 passed + check PASSED；两段式/同源复用（resilience 纯增量 26/0）/#66 优先/护栏后清计数/禁用配置三层有效/注册表冻结面零改动全实证；NOTES：①检测 1 连击跨 cancel 轮保留建议 PR 补限定句 ②Plan 模式无检测 2 豁免建议二期 ③CI 待出）；**#418 合并后仍 MERGEABLE（函数级零重叠预判兑现，无需 rebase）**；lint/test-windows 绿、ubuntu 跑批中 → 绿后确认合并（最后一票） |
| `wt-goal-independent`（C：独立件链） | C | ① #403 压缩钉住目标 → ② #404 进度汇报 → ③ #407 目标历史+长 objective 编辑 | #403 无前置；#404 的 GUI 接线软依赖 #400（正文明示：卡片未合入先只做 status 显示，合并后补接线）；#407 复活路径引用 #401（P3 殿后自然满足） | 🟢 **#403 已交付** / 🔵 #404 开发中——#403 [PR #411](https://github.com/newkicar/truly-jarvis/pull/411) squash 合并 `7adfe61`（2027-01-01T23:48Z），Issue #403 经 Fixes 自动关闭，main 复验全绿（check PASSED + 定向 65 passed）；#404 已提 [PR #414](https://github.com/newkicar/truly-jarvis/pull/414)（head `4318c7e`，基于 `7adfe61`——早于 #401 合并）：report_progress 工具（goal 工具 ×4→×5）+ progress/progress_prev 字段 + 无汇报索取（progress_every_turns 缺省 10）+ /goal status 尾注；定向 543 + 全量分块 ~4744 零新增失败；**#412 已合并（`003fd15`）后已 rebase 至终态 main**：head `7d5ba68`（基于 `b41538d`）——5 冲突文件全「双方同位追加型」；唯一语义裁定 = 进度尾注置尾注链最末（忠实 main 既有顺序）；after_turn 三方记账正交共存；四方集成套件 555 + 定向 261+147+159 全绿 + check PASSED + check_surface exit 0；🟢 **完整验证 PASS+NOTES** @ `7d5ba68`（AC 4 条全过 + 探针 58/58 + 938 passed + time_seg 无残留损伤 + 无进度渲染与 main 逐字节一致 + CI 三绿 + 范围审计干净；NOTES：test_goal_tools ⑰–㉒ 编号重复纯注释建议顺延 / GUI 卡片进度待 #400 接线属合规例外）；🔵 **#415 合并后收口 rebase 已交付**——head `544bc78`（基于 `74a4d2d`）：仅 goals.py 两冲突块（goal_resume 保留 #410 护栏式 + `clear_progress_streaks` 插入护栏后清空块，遵循「写盘失败不清计数」新语义）；`goal_note_progress` 护栏化（归一外提/TerminalGoalError 透传/out[-1] 捕获/内存旗护栏成功后）；不变量核验 `_atomic_write` 仅护栏内 1 处；集成+护栏 570 + 定向 287+64+86+182 全绿 + check PASSED；**轻量重验 PASS+NOTES** @ `544bc78`（收口 12 项全过含写盘失败时序实证 + 探针 62/62 八轮并发零丢失 + 757 passed + #410 护栏零改动）+ CI 三绿（run 53232817637）→ 🟢 **已合并 `30c2724`**（2027-01-02T02:17Z），Issue #404 经 Fixes 自动关闭，main 复验全绿（check PASSED + 11 文件集成套件 570 passed）；🔵 **#407 开发已派发**（worktree 切 `feat/goal-history-edit` 基于 `30c2724`；新写路径须收口 `_guarded_mutate`；不依赖未合并的 #416/#417）；🟢 **#407 已交付**——[PR #418](https://github.com/newkicar/truly-jarvis/pull/418)（head `842524a`）：历史存储 sibling 键 `history:<tid>`（cap 20 三终点经护栏原子追加+goal_id 去重）+ `/goal history [n]` 只读 + `/goal @文件`/`edit @文件`（≤4000 字符 + path_policy 门 + fail-closed）+ GUI goal_dialog 编辑框走命令面同链；新测试 21 条 + 17 套件 432 passed + check PASSED；偏差声明：history/@ 进 reserved 语义（极端输入行为变化）；🔵 **完整验证已派发**（红线：护栏化/@文件安全门/零新模型权限/状态机零改动 + 合并前瞻含 #417/#416 交叠评估）+ CI 首跑：lint/windows 绿、**ubuntu 红**——4 条 test_file_* 真跨平台 bug（绝对路径被剥前导 `/` 拼项目根 → 前缀重复；Windows 盘符形态掩盖，#377 夹具平台族同型）+ 1 预存 flaky；🔴 **完整验证 FAIL** @ `842524a`（与 CI 红同根因独立确认：`_goal_objective_from_file` 只认盘符绝对路径、POSIX 路径被 `lstrip("/")` 压碎双段拼接，AC③/④ 未达成；其余 AC 全过 + 红线全清 + 本机 695 passed + 探针 53 项；**合并前瞻**：vs #400 面 merge-tree 干净，vs #416（现已合并）goals.py 冲突需机械 rebase）；🔵 **原 dev 修复 + rebase 已交付**——head `97cea37`（两提交 feat+fix，基于含 #416/#400 的 main `7f3dc9a`）：产品洞最小面修复（`_goal_file_is_absolute` 盘符 or `Path.is_absolute()` + `_goal_resolve_candidate` 绝对原样/相对不变，Windows 零漂移；不复用 shell_backend  seam 理由成立）+ 新回归条钉死 posix 分支 + 唯一冲突 goals.py 字段块机械共存 + 回归 22+434+25+232 全绿 + check PASSED + Linux 形态探针 9/9；🟢 **增量轻量重验 PASS+NOTES** @ `97cea37`（FAIL 项闭环：新探针 20/20 POSIX 模拟 + 旧 53 项复跑全过 + Windows 零漂移实证 + rebase range-diff 干净 + #416/#417 面共存 grep 实证 + 439+232 passed + check PASSED + noqa 增量基线零新增；协调方核实 PR 官方 diff 仅 6 文件**无禁改文件**——验证方 NOTES② 队列行说法系误读）；lint/test-windows 绿、ubuntu 21m3s 三绿 → 🟢 **用户确认现已合并 `a80e9b1`**（2027-01-02T03:14Z），Issue #407 经 Fixes 自动关闭，**泳道 C 收工**；main 复验全绿（check PASSED + 14 文件集成套件 629 passed）；#419 若因此转 CONFLICTING 则派 dev 机械 rebase（预期 goals.py/commands.py 双方新增共存）→ 实测仍 MERGEABLE 无需 rebase |预存环境观察（dev 实证、与本 PR 无关，记入后续 triage）：test_semantic_validation.py 本机原生 SIGSEGV（rich×Qt offscreen，基线 stash 同崩）；GUI 分块 exit=123 测试全过（GUI 退出崩族新形态） |

## 并行度与冲突分析

- **并行度 3**（3 worktree / 3 泳道；9 个 issue → 9 个 PR 分三波）。关键路径 = 泳道 A（3 个 P1 串行）。
- 基线：main `6c40d71`（= origin/main，API 核实；Issue 正文基线 `dd8a4bf` 为其祖先）。
- **热点文件与串行理由**（Issue 正文明示「不要并行改同一文件」的约束全部落入同泳道串行）：
  - `src/gui/main_window.py`：#400/#404（GUI 接线）/#407（编辑框）/#410（后置处理）四者同文件 → #410→#400 同泳道 A 串行；#404 GUI 接线延后至 #400 合并后补；#407 殿后。
  - `src/goals.py`：#401/#402/#404/#405/#406/#407 六者触及，但各改不同功能区（预算/审计/进度/记账/检测/历史）→ 跨泳道并行可行，冲突在 rebase 时解决；同泳道内天然串行。
  - `src/commands.py`（/goal 命令面）：#401/#402/#404/#407/#410 → 泳道 A 内 #401→#410 串行；B/C 的改动区不同（人工确认路径 / status 显示 / history 与 @file 语法）。
  - `src/goal_tools.py`：#401（get_goal 显示）/#402（complete_goal 两段式）/#404（新工具 report_progress）→ A/B/C 交叉，rebase 解决。
- **跨泳道交互登记**：#402 审计期间「用户新消息不丢、目标状态不串」与 #410 即时分发存在交互面——B 泳道按 main 现状开发，#410 合并后 B/C 泳道后续 issue rebase 时适配（合并协调方在合并 #410 后通知 rebase 重验）。
- **第六批收尾合并次序（用户确认 2027-01-02，A 序自动推进）**：#415 → #414 → #416。#415 CI 重跑绿即合并（修复预存 `_atomic_write` 写竞态、护栏先落地早受益）；随后 #414/#416 并行派原 dev Agent 收口 rebase（`goal_note_progress` / 记账写路径收进 `_guarded_mutate`，机械操作）→ 独立实例轻量重验 + CI 三绿 → 合并，**中途不再逐次询问（用户预授权）**；任何 FAIL / CI 红 / 非机械冲突立即停下重新确认。#415 合并后泳道 A 即开 #400（硬依赖解除）。
- **装配面/工具面**：#402（goal_tools/workflow_agents）、#404（新工具注入）、#405（background_subagents/续跑判定）、#410（slash_policy/commands 接缝）触及装配面或工具面 → 必跑 `python scripts/check_surface.py <改动文件>`（docs/RULES.md）。
- **本机测试纪律**（AGENTS.md）：pytest 不并发——泳道内串行天然满足；跨泳道并行期只跑定向测试（`--fast` 口径），全量留给 CI；新测试禁 tmp_path/tempfile.mkdtemp，并发用 threading.Event/Barrier。
- **环境风险**：本机 github.com:443 git 协议间歇阻断（上一批实证，api.github.com 正常）——fetch/push 失败靠重试，极端情况 Git Data API 兜底；已知预存失败族（test_config×3、test_rag native 崩）不计入本批新增失败。

## 验收标准（AC 摘要，完整版以 Issue 正文为准；9 个 issue 均已具备 AC，满足「无 AC 不开工」）

### 泳道 A

**#401 预算可调（feat/goal-budget-adjust）**
1. `--budget 500k` 创建后 `goal_status.token_budget=500000`；`budget off` 后不限；非法值回用法提示且目标不变。
2. budget_limited 后调高预算（或 off）复活 active 并能续跑一轮；已用 turns/tokens 保留（状态迁移测试断言）。
3. `--timeout 2h` / `timeout 2h|off`：耗尽触发收尾交接轮 + budget_limited 终态，状态行区分时间/token 耗尽；paused 期间不计时。
4. goal_text 与 get_goal 同步显示预算/剩余/时间；模型侧无新权限；旧 goals.json 兼容（缺字段=不限）。
5. `python scripts/check.py --fast` 全绿；全量不新增失败。

**#410 /goal 运行中即时生效（feat/goal-immediate）**
1. 回合运行中（模拟长工具调用）提交 `/goal pause`：状态行当场变已暂停；当前回合收尾后不自动续跑（集成测试断言状态迁移时序）。
2. 运行中 `/goal <新目标>` 与 `/goal edit`：状态当场写入并刷新 UI；模型下一步输入含目标变更通知（jump_in 通道）；回合后续跑链按新目标继续且只续一轮不重复。
3. 运行中 `/goal status` 立即返回不排队；slash_policy 表更新写明理由 + 契约测试同步。
4. 空闲提交 create/resume 行为与旧版一致（既有 goal 测试全绿）。
5. 命令写与 after_turn 记账并发撞车不静默覆盖（乐观版本 + 重试一次；Event/Barrier 并发测试）。
6. `python scripts/check.py --fast` 全绿；全量不新增失败。

**#400 GUI 目标卡片（feat/goal-gui-card）**
1. GUI 集成测试：设目标后卡片出现，进度数字（回合/token/耗时）与 goal_status 一致；pause 后状态变已暂停且不再续跑；resume 恢复；clear 后卡片消失。
2. 续跑提示行出现且不刷屏（连续 3 轮续跑至多 1 行，或按实现说明断言）。
3. 无目标不显示卡片；终态只显示 clear/新建入口；侧会话显示主线目标（#119 口径）。
4. 不改 goals.py 状态机与存储；卡片按钮走既有 /goal 命令面。
5. `python scripts/check.py --fast` 全绿；全量不新增失败。

### 泳道 B

**#402 完成审计独立化（feat/goal-complete-audit）**
1. 模拟未达成目标调 complete_goal → verify FAIL → 目标仍 active、未达条目作为续跑输入喂回主代理（scripted verify/mock 断言状态迁移）。
2. 达成目标 → verify PASS/PASS+NOTES 后落 complete，记录含证据 + verify 结论。
3. 审计超时/异常 → 保持 active 并通知用户，不自动放行不判死；/goal 命令面人工确认路径可用（记录为人工确认）。
4. `goals.complete_audit` 开关关时旧行为回归测试全绿；PR 描述标明默认行为变化。
5. 审计期间用户新消息不丢、目标状态不串；`python scripts/check.py --fast` 全绿。

**#405 子代理记账与等待（feat/goal-subagent-accounting）**
1. 子代理消耗后目标 tokens_used 增加对应量（mock usage 断言）；跨会话不串账。
2. 有在途后台子代理且目标 active 时续跑不重复派活（prompt 含等待明示或延迟断言）；子代理失败结果喂回主代理不静默丢。
3. 子代理用量触发预算耗尽时走收尾轮口径；记账失败 fail-open + 日志。
4. get_goal/status 有数据时区分主/子代理构成。
5. `python scripts/check.py --fast` 全绿；并发测试 Event/Barrier。

**#406 无进展检测加强（feat/goal-no-progress）**
1. 同工具+同参数+同结果哈希连续重复达阈值（默认 4，`goals.no_progress_repeat`）：先 nudge 一轮、再触发 paused，原因可见（状态迁移测试断言）。
2. 连续 M 轮（默认 8）token 显著消耗但零文件变更触发暂停；有文件变更即清零不误伤。
3. 触发进 paused（非 blocked），/goal resume 清计数重启；正常干活场景既有测试不回归。
4. 阈值单一配置源；检测只看结构化信号；与守卫层计数同源复用不打架。
5. `python scripts/check.py --fast` 全绿。

### 泳道 C

**#403 压缩钉住目标（feat/goal-compaction-pin）**
1. 有 active/paused/blocked 目标时触发压缩：摘要含 harness 注入的固定 Goal 段，objective 与原文逐字一致（测试断言）；模型 Objective 段与 goal 不一致时以固定段为准（模板说明写明）。
2. 无目标时摘要形态与现在完全一致（既有压缩测试全绿，零变化）。
3. 压缩后首轮续跑输入含已完成条目提醒（来自进度汇报/审计记录，若有）。
4. 不改 #360 摘要模板七段与校验；Goal 段不进 goals.json 之外的新存储。
5. `python scripts/check.py --fast` 全绿。

**#404 进度汇报（feat/goal-progress-report）**
1. 新工具 `report_progress(done, doing, blocked)`：字段落盘（最新+上一份，带时间戳），/goal status 与 GUI 卡片显示三段进度与汇报时间（测试断言）。
2. active 目标连续 N 轮（`goals.progress_every_turns`，默认 10）无汇报 → 续跑输入含汇报要求；汇报后计数清零。
3. 无目标时调用返回友好文本不抛；不做审批/门禁。
4. GUI 接线：卡片未合入（#400）时先只做 status 显示，卡片合并后补接线（PR 描述说明）。
5. `python scripts/check.py --fast` 全绿。

**#407 目标历史 + 长 objective 编辑（feat/goal-history-edit）**
1. 终态/clear/替换时旧记录入历史（每会话最近 20 条：objective/终态/turns/tokens/耗时/审计证据/起止时间）；`/goal history` 摘要、`/goal history <n>` 详情；历史只读不可复活。
2. GUI edit 弹多行编辑框（预填当前 objective），保存走既有 edit 逻辑与目标变更注入（等价集成测试）。
3. `/goal @<文件>` 与 `/goal edit @<文件>`：UTF-8 读取、上限 4000 字符，超限/文件不存在回明确提示不截断静默、目标不变；路径遵守既有 path_policy。
4. 旧 goals.json 兼容（无历史字段视为空）；历史不进模型上下文。
5. `python scripts/check.py --fast` 全绿。

## 执行顺序与 PR 策略

1. **开工**：三泳道并行，各 worktree 基于最新 main 建首个分支（A=`feat/goal-budget-adjust`、B=`feat/goal-complete-audit`、C=`feat/goal-compaction-pin`）。分支名一律按 Issue 正文「执行须知」（工作流 §2：与通用命名不一致时以正文为准）。
2. **泳道内串行**：A `#401→#410→#400`；B `#402→#405→#406`；C `#403→#404→#407`。下一个 issue 等上一个 PR 合并后再开工（同 worktree 复用）；#404 的 GUI 接线在 #400 合并后补 commit。
3. **每 issue 交付链**：开发 Agent（worktree 内）→ `python scripts/check.py --fast` 绿 → push + PR（`Fixes #<n>`，正文含 AC 逐条勾选 + 验证证据 + 检查结果 + 遗留问题 + 默认行为变化说明）→ **独立验证 Agent**（与开发不同实例，只读）实跑逐条核 AC，结论 `PASS / PASS+NOTES / FAIL @ <head sha>` → CI 三绿（ubuntu test / windows test-windows / lint）进合并队列。
4. **合并**：合并协调方只管队列与顺序判断，**合并动作默认需人确认**（仓库约定）。泳道内按依赖序合并；跨泳道无依赖 PR 互不阻塞。#410 合并后通知 B/C 泳道 rebase 重验（交互面登记项）。
5. **合并后**：验证 main（check.py + 定向套件）→ 清理该 issue 分支 → 回填本表与交付记录 → 泳道开下一个 issue。
6. **收尾**：9 个子任务全合并后做 **#399 整图验收**（GUI 设带 token 预算长目标：卡片可见进度、可暂停/恢复/改预算；压缩后模型仍知 objective 与已完成条目；完成经 verify 核对才落 complete；预算耗尽可调高复活），通过后关闭 #399 并输出总交付报告。
7. **错误转化**：纠错记 `docs/agent-mistakes.md`；同类第二次须附自动检查并登记 `docs/RULES.md`。

## 交付记录（合并后回填）

| Issue | PR | 合并 SHA | 验证结论 | 测试结果 | 遗留 |
|---|---|---|---|---|---|
| — | — | — | — | — | — |

---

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
