# Agent 错误台账

同类错误第一次出现时记录；第二次出现时，不能只修代码，必须同时提交自动检查
（架构或类型优先，其次 Lint 规则，再次测试），并用错误示例证明能拦住、
用正确示例证明不误伤。规则登记到 `docs/RULES.md`。

| 日期 | 错误类别 | 表现 | 根因 | 次数 | 转化成的检查 | 验收命令 |
|---|---|---|---|---|---|---|
|  |  |  |  | 1 | 待转化 |  |
| 2026-12-30 | 新代码路径处理 | #349 eval CLI 首跑（`python -m src.evals --out evals-out`，相对 out_root）bug_fix/rename_signature 的 tests_pass 检查失败：`can't open file '<项目根>\evals-out\runs\<task>\ws\evals-out\runs\<task>\ws\test_calc.py'`（路径二次拼接）；pytest 用绝对路径掩盖，CLI 首跑即暴露 | `_run_fixture_test`（src/evals/tasks.py，#349 新代码）把相对脚本路径连同 `cwd=ws` 传 subprocess——`ctx.ws` 跟随 out_root 为相对路径时，python 在 cwd 下对相对路径二次解析（ws/<相对路径>）而找不到文件；相对 ws 必须先 `Path(ws).resolve()` 再拼脚本路径 | 1 | `test_run_fixture_test_relative_ws` 回归测试（tests/test_evals.py，以相对 ws 直调 `_run_fixture_test` 复现原形状，修复前红/修复后绿） | `python -m pytest tests/test_evals.py::test_run_fixture_test_relative_ws -q` |
| 2026-12-30 | 依赖版本漂移（#343 开发自纠） | tests/test_model_client.py 从 `langchain_core.messages` 导入 `add_messages` → ImportError，测试红灯 | langchain-core 1.x 起 `add_messages` 迁至 `langgraph.graph.message`；凭旧版记忆写导入未先验证当前安装版本 | 1 | 测试本身即检查（导入期 fail-fast，错误示例=旧导入路径直接 ImportError；正确示例=`from langgraph.graph.message import add_messages`） | `python -m pytest tests/test_model_client.py -q` |
| 2026-12-30 | Windows shell 卫生（#343 开发自纠） | 工作区出现未跟踪垃圾文件 `nul`（git status `?? nul`） | 在 bash（git-bash/MSYS）里写了 cmd 风格 `2>nul` 重定向，MSYS 把它当普通文件路径创建 | 1 | 待转化（bash 下重定向一律用 `2>/dev/null`；`nul` 仅 cmd.exe 语义） | `git status --short`（不应出现 `?? nul`） |
| 2026-12-30 | API 误用（keyword-only 签名） | 探针脚本 `build_main_prompt(cfg)` 位置传参 → `TypeError: build_main_prompt() takes 0 positional arguments but 1 was given` | 调用前未核对函数签名：该函数参数为 keyword-only（`*, config=`），误按位置传参 | 1 | 待转化 | `python D:/Python Project/jarvis-delivery/probes/issue345_probe.py <root>`（探针跑通出数） |
| 2026-12-30 | 测试夹具形状不达标 | 自建 `_FakeModel` 普通类传入 `build_agent`，deepagents `resolve_model`→`init_chat_model` 抛 `AttributeError: '_FakeModel' object has no attribute 'count'` | 未复用仓库既有 `ToolCapableFake(BaseChatModel)` 而自建 fake，缺 BaseChatModel 接口形状 | 1 | 待转化 | `python -m pytest tests/test_context_memory_index.py -q` |
| 2026-12-30 | 断言口径算错 | `test_instructions_cap.py` `_assert_truncated` 断言正文 ≤32KB → `AssertionError: 32896 <= 32768` | 断言口径算错：护栏只封文件正文，断言把 `### 标签（路径）」段头（约 128 字节）也计入且未留容差 | 1 | 待转化 | `python -m pytest tests/test_instructions_cap.py -q` |
| 2026-12-30 | 平台路径分隔符硬编码 | #345 新代码 4 处 `entry.replace("/", "\\")` 硬编码 Windows 分隔符（src/agent.py ×2 + src/context_budget.py ×2）——Linux 上 memory 索引条目（posix 绝对路径）被转成含反斜杠的相对路径：读取失败（「读取失败」）+ 索引文本反斜杠污染，PR #366 Linux CI `test (3.12)` 4 断言失败（4 failed / 3474 passed） | Windows 开发机偏差：本地门禁与独立验证均仅在 Windows 跑（pathlib 在 Windows 对分隔符宽容、转换恰好可行），Linux 由 CI 首拦；分隔符归一本应交给 pathlib 原生语义（Windows 原生认 `/`、Linux 原生即 `/`），不应手写转换 | 1 | Linux CI 既有用例已拦（4 条失败用例即回归）；另补跨平台 spy 断言 `test_entry_reaches_path_unconverted_on_any_platform`（spy Path 构造入参、条目须原样到达——重新引入转换在任何平台含 Windows 开发机即红，已实证红→绿） | `python -m pytest tests/test_context_memory_index.py tests/test_context_budget.py -q` |
