# Agent 队列状态表（#375 第三批：多 Agent 并行）

> 计划与状态追踪。每行 = 一条泳道；开工前在 worktree 内补 AC 细节。
> 状态：⬜ 未开工 / 🔵 进行中 / 🟡 待验证 / 🟢 已交付（PR 合并 + Issue 关闭）/ 🔴 阻塞

## 队列总览

| Worktree | 泳道 | Issue | 依赖（前置，均已合入） | 状态 |
|---|---|---|---|---|
| `wt-376-roles` | A：角色 | #376 dev/verify/merge 工作流角色 | #346（explore/general 子代理）、#287（工具白名单） | 🟢 验证 **PASS @ 5f0f3e6**（rebase 后重绑），CI lint/test-windows ✓、test(3.12) pending → 合并待确认 |
| `wt-377-isolation` | B：隔离→审批 | #377 worktree 隔离层 → #378 并发审批队列 | #377：#348（execute workdir）；#378：#350（两阶段提交）、#362（模式学习） | 🔵 修复完成（head `e28468e`：`..` 穿越收口 + ubuntu 夹具中立 + RULES `path-compare-normalize`）→ 复验中 |
| 无（队列管理） | C：合并 | #379 合并队列 + PR/CI 状态工具 | #376 + #377 + #378 + #364 | ⬜（最后做） |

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
| #376 | [#390](https://github.com/newkicar/truly-jarvis/pull/390)（head `5f0f3e6`，rebase 自 fb9bb22） | — | **PASS @ 5f0f3e6**（复验重绑；range-diff 证逐字节等价） | 新套件 23 过；AC 抽查 41/41；全量 4505 过/0 失败 | CI test(3.12) pending（预存 #391 竞态族）；subagent_hitl/config_agents 无 SURFACE_MANIFEST 条目 |
| #377 | [#389](https://github.com/newkicar/truly-jarvis/pull/389)（head `e28468e`，修复自 22f2153） | — | 上轮 FAIL @ 22f2153（`..` 穿越 + ubuntu CI）→ 修复完成，**复验中** | test_worktrees 53 过（Windows）/49 过（WSL Linux 实测）；冻结 51 过 | 复验确认穿越三形态全拒 + 不误伤 + 台账落地 |
| #378 | — | — | — | — | — |
| #379 | — | — | — | — | — |

> 新发现预存缺陷：**#391** capture_subagent_middleware 并发 patch/restore 竞态（#364 族，needs-triage，含复现脚本）——阻塞 evals CI 的无关 PR，不属本批引入。
