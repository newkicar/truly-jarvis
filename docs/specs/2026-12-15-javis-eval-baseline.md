# JARVIS Agent 任务评估基线（Issue #188）

日期：2026-12-15 · 状态：已实现（src/evals/ + tests/test_evals.py）

## 1. 目标与范围

提供可重复、零密钥、零网络的 agent 任务评估基线：

- 任务覆盖：代码修改、只读研究、权限拒绝、取消、工具失败恢复、并发隔离（六类任务）；
- 指标：成功率、耗时、token、模型调用、工具调用、人工干预（HITL 决策数）；
- CI 安全：评估工件中无真实密钥（哨兵凭据 + 密钥扫描 fail-closed）。

评估 harness 不接入主 agent 运行路径：src/evals 仅被 tests 与 __main__ 引用，
对启动、TUI、CLI、定时任务零副作用。

## 2. 零密钥零网络设计

- 哨兵 .env：fixture 写 BASE_URL=https://eval.invalid/v1、API_KEY/TAVILY_KEY=sk-eval-not-a-real-key、
  MODEL_ID=scripted-eval 进工作区 .env；load_config 同值 env_overrides。模型层接线
  只指向脚本模型，全流程零 HTTP。
- LLM 判定层关闭：fixture jarvis.json 以 PROXY_OFF（proxy.review.enabled=False,
  file_tools=False）为底——#176 /proxy 代批路径永远不碰真实模型。
- hermetic 全局：JARVIS_HOME 指向 out_root 下空 home（全局 jarvis.json / memory
  跳过）；AGENTS_HOME 指向**不存在**的目录（共享 skill 层「仅目录存在时挂载」
  故被跳过）——用户真实全局配置永不进入评估。
- Checkpoint：InMemorySaver（无 sqlite、无磁盘状态）。
- 脚本模型：ScriptedEvalModel（BaseChatModel 子类），行为由 resolver(messages,
  step) 完全决定；step = 最近一条 HumanMessage 之后带 tool_calls 的 AIMessage
  条数（0 起）；超界步骤钳制到最后一档（HITL resume / checkpoint 重放可回放）；
  每条 AIMessage 携带固定 usage_metadata（input 100 + output 20 = 120 token/次），
  报告数字可精确复现；_stream 只产出单个 ChatGenerationChunk（message 为
  AIMessageChunk）满足 v2 协议桥——chunks_to_events 会静默丢弃非 AIMessageChunk。

## 3. 任务矩阵

| id | 验收重点 | 预期 interventions | 预期 llm_calls |
| --- | --- | --- | --- |
| code_edit | 写 hello.py 并读回 + write_file 走一次 HITL 放行 | 1 | 3 |
| read_only_research | 读 fixture 哨兵答案；全程无写/执行工具、零干预 | 0 | 2 |
| permission_denial | 危险 execute 被 HITL 拒绝；拒绝文案入历史、无副作用文件 | 1 | 2 |
| cancel | 审批后立即取消：termination=user-cancel、放行命令不执行（标记文件未落地） | 1 | 1 |
| tool_failure_recovery | execute exit 3 失败后换命令恢复并落盘；韧性守卫（doom-loop/停滞）不误触发 | 3 | 4 |
| concurrency_isolation | 两会话并行各写自己工作区哨兵文件；互不串扰且双 complete | 2（每会话 1） | 6（每会话 3） |

所有 user_input 以 ANSWER: ... 哨兵行收尾——真实模型模式（--real）可复用
同一任务族（自由发挥但仍须给出哨兵应答行），报告口径一致。

## 4. 指标口径

- interventions = 本会话发出的 HITL 决策数（人工干预代理指标；自动放行也计数，
  保证 scripted 与 real 模式可比）；
- tokens / llm_calls 取自 TurnOutcome.last_usage（delta_tokens / llm_calls）；
  scripted 恒 120 token/次；
- 并发任务的 TaskRecord 为两会话求和；termination_source 全 complete 为 None，
  否则 mixed；extra.sessions 保留分会话指标；
- 标准任务 termination_source 取值 step-cap / interrupt-pending / user-cancel / None。

## 5. 报告与密钥扫描

- 产物：evals-report.json（schema jarvis-eval-report/1：generated_at / aggregate /
  records）+ evals-report.md（aggregate 表 + 每任务块，失败检查展开原因）；
- scan_for_secrets(out_dir)：遍历文本文件（跳过二进制后缀），正则 sk- 加 8 位以上
  字符；白名单 = 哨兵值 + REJECTED_API_KEYS + 哨兵前缀（sk-eval/sk-test/sk-fake）；
  命中白名单外 token 即泄漏，__main__ 退出码 3（fail-closed）。

## 6. 真实模型模式（--real）

- 凭据只取进程环境（BASE_URL / API_KEY / MODEL_ID，可用 --model-id 覆盖）；
- 评估 fixture 从不写这三个键进进程环境（哨兵 .env 只是文件，load_config 消费）
  → CI 无凭据 → RealModelRejected（退出码 2），恒 fail-closed；
- 拒绝规则：空凭据 / sk-eval、sk-test、sk-fake 前缀 / eval.invalid URL；
- ChatOpenAI 仅在构造（temperature=0、max_retries=3、timeout=120），构造期不发请求。

## 7. 运行方式

    python -m src.evals [--out DIR] [--task ID ...] [--real] [--model-id M]

- 默认 out = evals-out/；每任务输出 runs/<task_id>/（工作区 + 运行痕迹）；
- 退出码：0 全绿无泄漏；1 有任务失败；2 真实模型凭据被拒；3 密钥泄漏；
- 单测：python -m pytest tests/test_evals.py -q（运行产物走自建目录
  tests/_evals_runs/，不用 tmp_path——本机 pytest basetemp WinError 5 中毒红线）。

## 8. 红线（CI 安全）

- 真密钥不进仓库 / CI 工件：.env、jarvis.json 全为 fixture；密钥扫描是最后防线；
- 评估 harness 对主路径零副作用（仅 tests 与 __main__ 引用）；
- 新测试纪律：不用 tmp_path / tempfile，产物一律写自建目录并加 .gitignore。
