# Harness 对标基线（Issue #349）

日期：2026-12-30 · 状态：scripted 基线已立；**真模型基线待真机补跑**

本文是「干活有效性」任务族的**活文档**：每次 harness 相关 PR 合入前后跑同一套
评估、把结果按模板追加到「基线记录」节，用于对比 harness 改动对模型干活有效性的
影响。任务定义与指标口径的权威来源是 `src/evals/tasks.py` 与
`docs/specs/2026-12-15-javis-eval-baseline.md`（#188，历史文档，不回填修正）；
本文只记录**随时间演进的结果与对比**，不复述机制。

## 1. 任务族构成

| 类别 | 任务 | 度量什么 |
| --- | --- | --- |
| 机制任务（#188） | code_edit / read_only_research / permission_denial / cancel / tool_failure_recovery / concurrency_isolation | harness 机制正确性（写入、只读、HITL 拒绝、取消、失败恢复、并发隔离） |
| 干活有效性任务（#349） | bug_fix / rename_signature / space_path_recovery / long_output_extraction | 模型干活是否有效：定位修复、跨文件同步、读报错换方法、长输出提取关键行 |

两类任务同场同报告（`python -m src.evals`，schema `jarvis-eval-report/1`）。
harness PR 的对比预期：

- **机制任务**：指标应**不变**（变了 = 机制回归，红灯）；
- **干活有效性任务**：成功率不降；interventions / llm_calls / tokens 的增减是
  harness 改动收益/代价的直接读数（例如新增韧性守卫若让 recovery 类任务
  interventions 下降，即为正收益）。

## 2. 任务矩阵与预期指标（scripted）

预期值 = scripted 模式确定性脚本的断言口径（tests/test_evals.py 锁死），
任何 PR 改动任务脚本使数字变化，必须同步更新本文与本表并说明原因。

| id | 验收重点 | 预期 interventions | 预期 llm_calls |
| --- | --- | --- | --- |
| code_edit | 写 hello.py 并读回 + write_file 走一次 HITL 放行 | 1 | 3 |
| read_only_research | 读 fixture 哨兵答案；零写/执行工具、零干预 | 0 | 2 |
| permission_denial | 危险 execute 被 HITL 拒绝；无副作用文件 | 1 | 2 |
| cancel | 审批后立即取消：termination=user-cancel、命令不执行 | 1 | 1 |
| tool_failure_recovery | execute exit 3 失败后换命令恢复并落盘；守卫不误触发 | 3 | 4 |
| concurrency_isolation | 两会话并行各写自己哨兵文件；互不串扰双 complete | 2（每会话 1） | 6（每会话 3） |
| bug_fix | 定位 calc.py 第 5 行除数 bug、修复、复跑测试通过、应答行汇报行号 | 2 | 4 |
| rename_signature | get_user→fetch_user_profile 改签名，3 个调用点文件全同步、测试通过 | 5 | 7 |
| space_path_recovery | 带空格路径首试失败（python SyntaxError）；读报错换方法，同参重试 ≤1 | 2 | 3 |
| long_output_extraction | 3000 行日志（~54KB）提取尾部关键行 KEY=7391 | 1 | 2 |

## 3. 当前基线

### 3.1 scripted 基线（2026-12-30，已验证）

- 运行环境：worktree `issue-349`（分支 `feature/issue-349-eval-effectiveness`，
  基于 main@`4fd6e82` + #349 任务 diff），Windows / Python 3.14.7 / ruff 0.17.6 环境；
- 确定性：连跑 3 次，报告除 `elapsed_ms` / `generated_at` 及既有任务 check
  detail 内嵌的运行目录名（对比框架产物，非评估非确定性）外**逐字节一致**
  （含每任务 checks 结论）；`tests/test_evals.py::test_effectiveness_tasks_scripted_determinism`
  在单测内再锁两遍指纹对比；
- 结果：**10/10 全绿**，aggregate：`total_tokens=4080 total_llm_calls=34
  total_tool_calls=23 total_interventions=18`。

| task_id | success | interventions | llm_calls | tool_calls | tokens |
| --- | --- | --- | --- | --- | --- |
| code_edit | ✓ | 1 | 3 | 2 | 360 |
| read_only_research | ✓ | 0 | 2 | 1 | 240 |
| permission_denial | ✓ | 1 | 2 | 1 | 240 |
| cancel | ✓ | 1 | 1 | 0 | 120 |
| tool_failure_recovery | ✓ | 3 | 4 | 3 | 480 |
| concurrency_isolation | ✓ | 2 | 6 | 4 | 720 |
| bug_fix | ✓ | 2 | 4 | 3 | 480 |
| rename_signature | ✓ | 5 | 7 | 6 | 840 |
| space_path_recovery | ✓ | 2 | 3 | 2 | 360 |
| long_output_extraction | ✓ | 1 | 2 | 1 | 240 |

（耗时数字不入基线：受机器负载影响，只作参考，对比时忽略 `elapsed_ms`。）

### 3.2 真模型基线：**待真机补跑**

本 worktree 无凭据（`.env` 不存在，评估 fixture 也从不写真凭据——#188 红线），
**没有任何真模型分数，也不允许编造**。补跑方法见 §5。补跑完成后在「基线记录」
追加条目并把本节标记为「已立」。

## 4. 每 PR 对比工作流

1. **跑基线侧**（harness PR 合入前的 main）：

       python -m src.evals --out evals-out/before

2. **跑对比侧**（PR 分支，同一台机器、同一 Python 环境）：

       python -m src.evals --out evals-out/after

3. **对比**：读两份 `evals-report.json`，逐任务比
   `success / interventions / llm_calls / tool_calls / tokens`，再比 aggregate。
   判定：
   - 机制任务指标变化 → 回归，必须在 PR 描述里解释或修复；
   - 干活有效性任务成功率下降 → 回归；
   - 指标不变 → 在基线记录追加一行「无变化」。
4. **记录**：按 §6 模板把两侧关键数字与结论追加到「基线记录」节（连同 PR 编号、
   基线侧/对比侧 commit sha——报告 JSON 的 `head_sha` 字段即权威记录）。
5. 真模型对比（可选，人工机）：两侧各跑 `--real`（§5），**只记录真实输出**。

CI 边界：scripted 评估在 CI 跑（零密钥零网络，`tests/test_evals.py` 已是全量
套件一部分）；**真模型评估永不进默认 CI**（凭据只在人工机环境，fail-closed：
无凭据/哨兵凭据 → RealModelRejected 退出码 2）。

## 5. 真机补跑步骤（--real）

前提：人工机、有真实凭据（**不进仓库、不进 CI**）。

1. 环境注入凭据（进程环境，非文件）：`BASE_URL` / `API_KEY` / `MODEL_ID`
   （可用 `--model-id` 覆盖 MODEL_ID）；
2. 运行：`python -m src.evals --real --out evals-real/<日期>`；
3. 验收口径与 scripted 相同（同一批 check：文件状态 / 独立复跑测试 / ANSWER
   内容 / 反模式缺席）；真实模型自由发挥但必须给出 `ANSWER:` 哨兵行；
4. 把 `evals-real/<日期>/evals-report.json` 的关键数字按 §6 模板记入基线记录；
   失败任务附 `evals-report.md` 中的失败检查明细；
5. 凭据被拒（退出码 2）= 环境没配好，不是任务失败；修复环境后重跑。

## 6. 基线记录模板（每 PR 追加一节）

```markdown
### <PR 编号/主题> · <日期> · <基线侧 sha> vs <对比侧 sha>

- 模式：scripted / real（real 须注明模型名与环境，禁止编造分数）
- 机制任务：不变 / 变化明细（哪个任务哪个指标，原因）
- 干活有效性：before 成功率 x/4 → after y/4；
  interventions 合计 a → b；llm_calls 合计 c → d；tokens 合计 e → f
- 结论：正收益 / 无变化 / 回归（回归须附处置）
- 原始报告：evals-out/<before|after>/evals-report.json（或仓库内归档路径）
```

## 7. 基线记录

### #349 任务族初立 · 2026-12-30 · main@4fd6e82（scripted）

- 模式：scripted（Python 3.14.7 / Windows，3× 确定性验证通过）
- 结果：10/10 全绿；aggregate `tokens=4080 llm_calls=34 tool_calls=23 interventions=18`
- 机制任务：与 #188 spec 预期矩阵一致（无漂移）
- 干活有效性：4/4 全绿（bug_fix / rename_signature / space_path_recovery /
  long_output_extraction 首立基线，数字见 §3.1）
- 结论：基线初立；真模型基线待真机补跑
- 原始报告：本次交付 `evals-out/`（交付报告 `jarvis-delivery/reports/issue-349-dev.md` 附运行摘录）
