# Python 规则执行者台账

| 规则 ID | 约束与执行者 | 验收方式 |
|---|---|---|
| `py-ruff-project-config` | 项目本地检查器运行固定版本 Ruff，并加载项目 Ruff 配置。 | `python .engineering-kit/python-style`。 |
| `py-import-order` | 检查器强制启用 Ruff `I`，约束导入分组与排序。 | 在 Python 文件中打乱 import 顺序，运行检查器应失败。 |
| `py-function-complexity` | 检查器强制启用 Ruff `C90`，函数圈复杂度上限为 10。 | 构造复杂度超过 10 的函数，运行检查器应报告 `C901`。 |
| `shell-redirect-msys` | bash（git-bash/MSYS）环境的 stderr 重定向一律用 `2>/dev/null`；`2>nul` 仅 cmd.exe 语义，在 bash 下会创建名为 nul 的文件。执行者 = 各 Agent 自查 + PR 附加核查的 `git status --short` 无 `?? nul` 项 | 在 bash 下运行含 `2>nul` 的命令后 `git status --short` 应出现 `?? nul`（证明该写法有害），改用 `2>/dev/null` 后不出现 |
| `agent-tool-surface-frozen` | 改动主代理工具装配面（`src/agent.py` 的 `_build_main_tools`/`build_agent` 工具注入/`_apply_profile_tool_filter`/file_tools 与 MCP、goal、question 等工具拼接处）时，必须运行「工具面冻结集」测试；改动 write_file/edit_file 的输出串或副作用（如格式化/内容改写）时还须检索「断言磁盘内容/文件内容」的测试（已知受影响面：tests/test_evals.py 磁盘精确等值断言，#357 ruff format 改写单引号致红；检索入口示例：grep -rn "read_text" tests/ 后人工核对 ==/expected 断言行）；执行者 = 开发/验证 Agent 自查 + PR 附加核查 | `python -m pytest tests/test_agent.py tests/test_coding_mode.py tests/test_agent_profile_runtime.py tests/test_question_tool.py tests/test_file_tools.py -q`（全绿） |
| `agent-assembly-surface-search` | 改动装配面模块（`src/agent.py` / `src/streaming.py` / `src/commands.py` / `src/gui/runtime.py` / `src/mode_switch.py` / `src/model_switch.py`）时，必须运行 `python scripts/check_surface.py <改动文件>` 输出消费测试清单（内置 manifest，种子含 #364 遗漏的 5 个消费者；`--run` 直接 pytest 执行；无参扫描 git diff HEAD 未提交改动）；manifest 可能漂移时用 grep 兜底检索新消费者（模式见 scripts/check_surface.py 模块 docstring）并回填 manifest。检查工具自身也在检索面内：改 `scripts/check.py` / `scripts/check_surface.py` / `scripts/lint_gate.py` 等 → 必跑其钉测 `tests/test_check_script.py` / `tests/test_lint_gate.py`（其他 scripts/ 工具先 `ls tests/` + grep 检索钉测，发现后回填 SURFACE_MANIFEST——#364 第三轮教训：check.py 步骤契约测试漏检）。与 `agent-tool-surface-frozen` 分工：彼规则覆盖工具清单冻结集，本规则覆盖六个装配面模块（GUI presenter / 重建上下文 / 流式内核 / 命令内核）的全量消费测试面。执行者 = 开发/验证 Agent 自查 + PR 附加核查 | `python scripts/check_surface.py src/agent.py src/gui/runtime.py src/mode_switch.py src/model_switch.py`（输出消费清单）；`python scripts/check_surface.py scripts/check.py` 应输出 `tests/test_check_script.py` |

项目 Ruff 配置仍控制其他规则；`select` 和 `ignore` 不会关闭上述 kit 门槛。确需例外时，在具体导入或函数上使用 `# noqa: I001` 或 `# noqa: C901`，说明原因并在 [决策日志](DECISION_LOG.tsv) 记录。

架构边界取决于项目的真实模块和层次，安装器不会猜测目录或框架。项目确认边界后，为每条约束增加独立 ID、执行者和可复现的验收命令；可用 Import Linter 或明确的 Ruff 导入规则实现。重复错误的历史事例和例外写入 [决策日志](DECISION_LOG.tsv)。
