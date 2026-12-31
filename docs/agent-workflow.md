# 多 Agent 并行开发与交付工作流（本仓库落地版）

> 本文档是维护者《多 Agent 并行开发与交付工作流》在 `newkicar/truly-jarvis` 的落地：
> 阶段、角色、检查命令、台账位置全部映射到本仓库真实设施。
> 原则：**提示词是建议，检查才是边界**；成果可验证、可追溯、可恢复。

## 0. 角色与职责分离

| 角色 | 职责 | 硬约束（架构保证，不靠提示词） |
|---|---|---|
| 规划 Agent（主会话） | 读 Issue → 排依赖 → 建 worktree/分支 → 派活 | 不写业务代码 |
| 开发 Agent（dev） | 只在分配的 worktree 内改代码，跑 `python scripts/check.py --fast`，提 PR | 禁止跨 worktree 访问文件；禁止删测试/关 lint 过检查 |
| 验证 Agent（verify） | 独立于开发 Agent，实跑程序逐条核 AC，结论 PASS / PASS+NOTES / FAIL | 只读；write/edit/delete 被权限层 deny；不改代码 |
| 合并 Agent（merge） | 管理合并队列：rebase 要求、CI 核对、按序合并、合并后验证 main | 不得合并自己写的 PR；合并动作默认需人确认 |

> 仓库内对应实现：`src/subagents.py` 的 researcher/knowledge_keeper/explore/general（#346）；
> dev/verify/merge 三角色已由 #376 落地（`src/workflow_agents.py`，assistant 模式子代理面；
> verify/merge 只读 = fs_tools 工具清单 + WorkflowWriteGuard 权限层双保险，不靠提示词）。

## 1. 任务规划（第 1 步，开工前必做）

1. `gh issue list --state open` 拉取全部待处理 Issue，逐个 `gh issue view <n> --comments` 读范围、AC、依赖。
2. 依赖判定三来源：Issue 正文的「执行须知」依赖声明；GitHub 原生依赖（`gh api .../issues/<n>/dependencies`）；`Blocked by:` 兜底行。
3. **同一依赖链合并到同一 worktree 按序处理；无依赖的 Issue 各开一个 worktree 并行。**
4. 每个 Issue 开工前在 worktree 内写验收标准（可观察通过条件 + 验证方法 + 需提交证据）。**没有验收标准的 Issue 不开工**（先补齐再开工）。
5. 输出计划表（见 `docs/agent-queue.md`）：Worktree → Issue → AC → 执行顺序 → PR 策略。

## 2. Worktree 与分支

- Worktree 一律建在 `<repo>-wt/`（与仓库同级，如 `D:/Python Project/truly-jarvis-wt/`），不污染仓库树。
- 分支命名：`fix/issue-<n>`（修复）或 `feat/issue-<n>`（功能），与 Issue 正文「执行须知」的分支名不一致时**以正文为准**。
- 建分支基于最新 main：`git fetch origin && git checkout -b <branch> origin/main`。
- 禁止跨 worktree 读改对方文件；代码交换只经 Git（commit → push → PR）。
- 清理：Issue 合并、main 验证通过后，`git worktree remove <dir>` + `git branch -D <branch>`；未完成的保留。

## 3. 统一检查入口（交付门禁）

```
python scripts/check.py --fast          # 开发交付门禁：ruff + C901 复杂度闸 + 表面提醒 + 定向测试
python scripts/check.py --full          # 全量：含 pytest 全量套件
python scripts/check.py --fast --tests tests/test_x.py tests/test_y.py
python scripts/check_surface.py <改动文件>   # 装配面/工具面变更 → 消费测试检索（docs/RULES.md）
python scripts/check_pr.py              # PR 前附加核查
```

- **检查失败 = 自己修根因**；禁止删测试、关 lint、降标准过检查。
- 改装配面模块（src/agent.py、src/streaming.py、src/commands.py、src/gui/runtime.py、src/mode_switch.py、src/model_switch.py）或工具面时，必须跑 `check_surface.py` 输出消费测试清单（`docs/RULES.md` `agent-assembly-surface-search` / `agent-tool-surface-frozen`）。
- 测试纪律（AGENTS.md）：新测试禁 `tmp_path`/`tempfile.mkdtemp`（宿主 temp 中毒史），用 `os.makedirs` 自建目录；并发测试用 `threading.Event/Barrier` 不用 sleep；C901 上限 10，拆函数不加 noqa。

## 4. 独立验证

- 验证 Agent 与开发 Agent 必须是不同实例/会话，**不得验收自己写的代码**。
- 验证必须**实际运行**：跑测试、跑程序、按 AC 逐条核对，提交证据（测试输出、截图、trace、状态记录）。
- 结论三选一：`PASS` / `PASS+NOTES` / `FAIL`。FAIL 必须给出可复现失败证据，退回开发 Agent 修复后重验。
- verify 结论绑定 head SHA：`<结论> @ <sha>`，代码变了旧结论作废（合并队列强制）。
- 涉及安全、隐私、数据删除、权限、资金的问题：升级给人确认，不由 Agent 自行决定。

## 5. PR 提交与合并

- 每个已处理 Issue 必须被 PR 覆盖：`Fixes #<n>`（Issue 随合并自动关闭）或 `Refs #<n>`（关联不自动关，合并后手动确认）。
- PR 描述必须含：验收标准逐条勾选、验证证据、统一检查结果、遗留问题。
- PR 必须全部必要 CI 检查绿才可进入合并队列（`.github/workflows/ci.yml`：ubuntu test / windows test-windows / lint）。
- 合并前：开发 Agent 将 PR rebase 至最新 main、解决冲突、重过 CI。
- 合并 Agent 不得合并自己写的 PR；合并后验证 main，失败暂停后续合并并记台账。
- 无依赖且满足条件的 PR 不被单个阻塞 PR 拖累。

## 6. 错误转化与台账

- 每次纠错记 `docs/agent-mistakes.md`：表现、根因、次数。
- 同类错误**第二次**出现：不能只修代码，必须同时提交自动检查（架构/类型 > lint 规则 > 测试 > 文档），并登记 `docs/RULES.md`。
- 新检查必须用错误示例证明能拦住、正确示例证明不误伤。
- lint 报错信息写明：为什么错、正确写法是什么。

## 7. 交付报告

每个 Issue 合并后输出：Issue → PR 链接 → 完成状态 → 测试结果 → 验证证据 → 遗留问题。
汇总记 `docs/agent-queue.md`（队列状态表）与 `docs/agent-mistakes.md`。

## 8. 本批（#375 第三批）队列快照

- 并行度：**2 个 worktree、3 条泳道**（详见 `docs/agent-queue.md`）。
- 冲突点已合并处理：#376/#377 同改 `src/subagents.py` → 同 worktree 串行；#378 与 #377 同改权限/审批区 → 同 worktree 串行。
- 所有前置依赖（#346/#348/#350/#362/#364）已合入 main，可立即开工。
- 人工卡点：合并动作默认需人确认；自动化档位（`merge_queue.auto` 等）必须显式配置开启，默认关。
