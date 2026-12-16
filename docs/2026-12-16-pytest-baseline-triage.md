# Issue #206：pytest 基线 147 errors / 9 failed 逐项取证报告（2026-12-16）

分支：`w1a/issue-206-pytest-triage`（自 main `f33d00e` 切出）· 机器：Windows · Python `D:\python_env` 3.14.7

## 1. 结论（先行）

- **全部 217 errors 与全部 9 failed 的根因是同一件事：沙箱/受限环境下的 Temp 目录 WinError 5（Access is denied）**。不是产品代码缺陷。
- 在干净环境（独立可写 `--basetemp` + 独立 `JARVIS_HOME`，非沙箱进程）以**同一 commit `f33d00e`** 重跑，结果 **3272 passed / 0 failed / 0 errors / 2 skipped，pytest 进程退出码 0**（§3 Run B）。
- 平台条件 skip 2 条（symlink 主机限制、POSIX-only）+ 沙箱 CI-only skip 1 条（test_mcps 真实 stdio server，干净环境已跑通），均非缺陷。
- 「预存失败 test_config×3」「test_rag 原生崩溃 / exit 139」在干净 Run B 中**未复现**（test_config 15 用例、test_rag 全部通过；解释器正常退出 rc=0）。二者是本机 tmp 中毒 + PySide6 解释器退出期析构的**环境依赖症状**（AGENTS.md 已记载 CI 的 exit 139 容错），与产品逻辑无关。
- **未新发现任何真实 bug；无需另立最小工单**（#206 验收「新缺陷另立最小工单」：无新缺陷）。
- 本 PR 为纯取证文档 + 复现命令，**未删除/宽泛 skip 任何测试、未吞退出码**（验收第 4 条）。

## 2. 基线数字差异说明

工单引用的 2026-12-16 饱和报告为 **2880 项**（2721 passed / 147 errors / 9 failed / 3 skipped，teardown WinError 5 吞掉最终摘要）。本次取证跑在当前 main `f33d00e` 上套件为 **3274 项**（报告之后套件继续增长、main 前进）。数字不逐一对应，但失败**模式**一致（WinError 5 家族），且 147→217 的差量可用「报告快照时套件更小 + teardown 吞摘要导致 error 计数不完整」解释。逐项取证以本次 3274 项完整跑为准。

## 3. 两次取证运行（可复现命令）

### Run A — 沙箱受限环境（复现工单症状，217E/9F）

```
python -m pytest tests -q --basetemp=C:\\Users\\uida0712\\AppData\\Local\\Temp\\g1-206\\ptmp -p no:cacheprovider --junitxml=...\\g1-206\\junit-full.xml
```

结果：**3045 passed / 217 errors / 9 failed / 3 skipped**。

**217 errors 单一根因（逐项归类=环境）**：全部为 `pytest_runtest_setup` 阶段 `tmp_path` 夹具在受限 Temp 目录上 `PermissionError: [WinError 5] Access is denied`。沙箱进程对 Temp 子目录按会话打 DACL：Run A 会话创建的 `g1-206\ptmp` 之后连 `os.listdir` 都拒绝（跨会话复证），而直接建在 Temp 下的兄弟目录（`g1-206-probe`）正常 → 确诊为**按会话 DACL**，非目录本身中毒。

按测试文件分布（junit-full.xml 逐项统计，合计 217）：

| 文件 | errors | 文件 | errors |
|---|---|---|---|
| test_scheduler | 24 | test_inbox_snapshots | 4 |
| test_agent | 21 | test_project_init | 4 |
| test_shell_backend | 18 | test_save_path_v2 | 4 |
| test_config | 15 | test_tui_format | 4 |
| test_at_reference | 13 | test_vault_guard | 3 |
| test_commands | 11 | test_hitl | 3 |
| test_wiki | 9 | test_permissions_prefix | 3 |
| test_marketplace（failure 非 error） | — | test_resilience（failure 非 error） | — |
| test_project_paths / test_workspace_route / test_skill_paths | 各 8 | test_rag | 7 |
| test_path_completion / test_permission_hooks / test_profiles_discovery | 各 6 | test_clipboard_image / test_skill_discovery / test_time_travel / test_tui | 各 5 |
| test_tui_completion | 7 | test_sched_templates | 2 |
| test_config_agents / test_permissions / test_replay_latency | 各 1 | | |

**9 failed 逐项（归类=环境，WinError-5 级联）**：

| 用例 | 直接症状 | 根因 |
|---|---|---|
| test_marketplace::TestInstallLocal::test_local_ok 等 **8 条**（TestInstallLocal×2、TestInstallUrl×4、TestInstallGit×1、TestCommandLayer×1） | `InstallResult(ok=False)` /「local 源拷贝失败」断言失败 | 测试自建 `Temp\jarvis-mkt-*` / `Temp\tmpz*`（mkdtemp）被沙箱 DACL 拒绝，拷贝失败级联到断言 |
| test_resilience::test_tool_boundary_hilt_resume_no_crash | 建 `Temp\tmpszmo9s1a\blocker` WinError 5 | 同上，tmp 不可写级联 |

Run A 的 3 skipped：test_file_guard（「symlink creation not permitted on this host」，主机平台限制）、test_soft_sandbox（「single-slash flagging is POSIX-only」，代码内 `skipif(_NT)` 平台条件）、test_mcps::TestSyncBridge（「真实 stdio MCP server spawn 失败（沙箱环境），e2e 由 CI 执行」，文档化 CI-only）。

### Run B — 干净隔离环境（同 commit `f33d00e`，非沙箱进程）

```
python -m pytest tests -q --basetemp=C:\\Users\\uida0712\\AppData\\Local\\Temp\\g1-206b\\ptmp -p no:cacheprovider --junitxml=...\\g1-206b\\junit.xml
（env: JARVIS_HOME=g1-206b\\jarvis-home, PYTEST_DISABLE_CACHE=1；完整日志 g1-206b\\run.log）
```

结果（junit.xml 解析 + pytest 摘要双确认）：**3274 项 = 3272 passed / 0 failed / 0 errors / 2 skipped，耗时 928s，pytest 进程退出码 0**。

2 skipped（Run B）：test_file_guard、test_soft_sandbox（平台条件，同 Run A；test_mcps 那条在干净环境正常跑通，故 Run B 只剩 2 条）。

### 环境噪音（非测试失败，留痕）

- Run B 进程退出后 stderr 打印 LangSmith 遥测 429（`api.smith.langchain.com/runs/multipart` 租户月度 trace 限额）——测试摘要先于其打印，**不影响 pytest 退出码 0**。
- Run A 日志含代理拒绝（127.0.0.1:9）噪音，同为遥测层，非测试失败。

## 4. CI 交叉对照（同 commit 及后继 main）

- main `f33d00e`：CI run 49739490233 **success**。
- main `9c4bd41`（#214 合入后）：CI run 49832520252 **success**。
- 即：ubuntu CI 上无 WinError 5 家族失败，进一步排除产品缺陷。

## 5. 逐项分类总账

| 归类 | 数量 | 说明 |
|---|---|---|
| 环境（tmp_path WinError 5） | 217 | 单一根因，Run B 全消 |
| 环境（mkdtemp/自建 Temp 目录 WinError 5 级联） | 9 | 单一根因，Run B 全消 |
| 平台条件 skip | 2 | 主机/OS 限制，非缺陷 |
| 沙箱 CI-only skip | 1 | 干净环境已跑通 |
| 预存嫌疑（test_config×3 / test_rag exit 139） | 0 复现 | 干净 Run B 未复现；属本机 tmp 中毒 + PySide6 退出期析构的环境依赖症状（AGENTS.md 有记载），CI 绿 |
| **真实 bug** | **0** | 未发现产品回归 |

## 6. 建议（不越界 #184）

1. 全量 pytest 取证一律走「独立可写 `--basetemp` + 独立 `JARVIS_HOME` + 非沙箱进程」姿势（本工单验收第 1 条）；沙箱内只跑小目标子集。
2. 新测试继续遵守 AGENTS.md 纪律：禁用 `tmp_path`/`tempfile.mkdtemp`，`os.makedirs` 自建目录。
3. 若未来 CI 在 ubuntu 复现 exit 139（PySide6 teardown），由 #184 CI 治理轨跟进；本次无新增证据，不动 CI。
