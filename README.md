> AI时代，agent最重要的任务并不是自动完成工作，而是扩展人类的心智
>> 机器出现：人类的力量变强了，需要更多的计算
>> 计算机时代：人类的计算能力变强了，需要更多的共享
>> 互联网时代：人类的信息共享能力变强了，需要更多的注意力
>> AI时代：AI的真正用途是：可以帮人类过滤无用的信息，总结有用的信息，以使得人类的注意力不再稀缺——>本项目的最重要目标
>> 自动化工作：是每个时代都会出现的副产品：机器时代自动化的机器、计算机时代自动化的软件、互联网时代自动化的系统、AI时代自动化的创作

主要编程语言：python  
主 agent 库：deepagents  
项目目标：100% 对标钢铁侠的 JARVIS——可探讨技术、可学习知识、可共创方案、可执行任务

领域术语见 [`CONTEXT.md`](CONTEXT.md)（Vault / Inbox / 沉淀 / 归档等）。

---

## 快速开始

### 环境

- Python 3.12+
- 模型：`.env` 配置 OpenAI 兼容端点
- 知识库（可选）：路径写在 `jarvis.json` 的 `knowledge_base`（如 Obsidian vault）；留空 `""` 或删除该键 = 无 `/vault/`。
- 可选：Ollama（增量 RAG embedding）、已配置的 MCP servers

### 配置

1. 克隆仓库并安装：

```bash
git clone https://github.com/newkicar/truly-jarvis.git
cd truly-jarvis
pip install -e .
```

2. 复制并填写 `.env`（支持 `KEY:VALUE` 或 `KEY=VALUE`，键名大小写不敏感）：

```dotenv
BASE_URL=https://your-model-endpoint/v1
API_KEY=sk-...
MODEL_ID=your-model-id
TAVILY_KEY=tvly-...
```

3. 启动即可——首次运行会自动在项目目录生成 `jarvis.json` + `skills/`：

```bash
jarvis          # TUI 界面（默认）
jarvis --cli    # 纯 CLI 模式
```

也可用 `python -m jarvis` 或 `python -m src.main`。

若终端提示找不到 `jarvis` 命令（`pip install -e .` 已正常执行）：可执行文件安装在 Python 环境的
`Scripts\` 目录（如 `D:\python_env\Scripts\jarvis.exe`）——新开终端（PATH 刷新）、把该 `Scripts\` 目录加入 PATH，
或直接兜底 `python -m jarvis` 运行。

**项目根**：在哪运行，哪就是 `/workspace/`。JARVIS 从 cwd 向上找 `jarvis.json` 确定项目根；也可设 `JARVIS_PROJECT_ROOT` 覆盖。

**手动初始化**（如需自定义配置）：

```bash
jarvis --init /path/to/project
```

### 运行

```bash
# 默认：Textual TUI
jarvis

# 回退纯 CLI（命令 + y/n/e/a 审批）
jarvis --cli

# 新会话
jarvis -n
```

---

## TUI 使用

| 操作 | 快捷键 / 方式 |
|------|----------------|
| 新会话 | `Ctrl+N` |
| 折叠/展开会话侧边栏 | `Ctrl+B` |
| 切换主题（写回 jarvis.json） | `Ctrl+T` |
| 取消流式输出 | `Esc` |
| 引用 workspace / vault / memories 路径 | 输入 `@` 触发补全（**workspace 优先**；`@vault/` 进知识库）；**Tab** 接受建议，**Enter** 发送 |
| 复制对话区文本 | 鼠标拖选后松开自动复制（`jarvis.json` → `tui.copy_on_select`，默认 true）；或 Ctrl+Insert |
| 命令建议 | 输入 `/` 或 `/his` 等前缀即弹出（无需先 `/help`） |
| 退出 | `/exit` 或 `Ctrl+C` |

**HITL 审批**（写文件 / 执行命令等）：Modal 四按钮——放行(a) / 永久放行(s) / 拒绝(d) / 编辑参数(e)。写 Inbox 时会展示 unified diff 预览。

**写边界**：JARVIS 只能写 `/vault/Inbox/` 与 `/vault/Reports/`；Vault 其它路径只读。知识库为**可选**配置——未配置 `knowledge_base` 时没有 `/vault/`，代理正常工作（检索/沉淀类任务会被环境说明引导跳过）。详见 [`docs/adr/0002-inbox-only-write-and-snapshots.md`](docs/adr/0002-inbox-only-write-and-snapshots.md)。

**系统上下文**（日期 / 时间 / 城市）：启动时 system prompt 仅含**当天日期 + 星期**；问精确时间或城市时用 `execute` 读本机，不写死 `jarvis.json` 或 profile。详见 [`docs/adr/0003-system-context-on-demand.md`](docs/adr/0003-system-context-on-demand.md)。

---

## 会话命令

在 TUI 或 CLI 输入 `/` 开头命令（完整列表见 `/help`）：

| 命令 | 说明 |
|------|------|
| `/sessions` | 列出历史会话（过滤 `sched-*`） |
| `/doctor` | 诊断模型/配置/会话 checkpoint 是否健康 |
| `/history` | 当前会话边界点时间线（短 id 可用于回退） |
| `/replay <id>` | 从 checkpoint 重跑 |
| `/fork <id>` | 从 checkpoint 分叉新会话 |
| `/snapshot` | 手动记录项目文件 git 快照 |
| `/snapshots` | 列出文件快照 |
| `/rollback <id>` | 回退项目文件 + 还原该会话写过的 Inbox |
| `/reload-schedules` | 热重载 `schedules/*.json` |
| `/sched-pending [list|approve|reject|cancel <task_id>]` | 处置待审批定时运行（无参列 pending；approve=断点恢复，reject/cancel=显式终结） |
| `/profiles [id] [--validate]` | 列出三层全部身份 / 严格校验单个身份 |
| `/doctor` | 诊断模型/配置/会话 checkpoint 是否健康（含当前模型档案行） |

**模型家族档案**（#358）：内置 qwen / mimo / kimi / deepseek / gpt / muse / generic
（generic 兜底 = 行为与旧版一致）。切换模型（`/model`）自动重匹配；启动日志与
`/doctor` 显示当前档案。用户可在 `jarvis.json` 的 `model.profiles` 覆盖同名内置或
新增档案（条目 `{match, prompt_suffix, tool_description_overrides, defaults}`）；
参数优先级：用户显式 > 档案 defaults > 全局默认。已知边界：档案 `defaults` 的
reasoning_effort / context_limit 两项会被配置解析默认值遮蔽（temperature 可达），
详见 `src/model_profiles.py`「已知边界」。

---

## Agent Profile（多重身份）

内置 3 重身份（`src/profiles/builtin/<id>/` 随包分发，每个含 `agent.yaml` + `AGENTS.md`）：

| id | 角色 | 职责 | 携带技能 |
|----|------|------|------|
| `secretary` | 秘书 | 理解用户目标、安排工作、选择代理、验收结果 | vault-nav、local-facts |
| `researcher` | 研究员 | 多源检索、验证与整理信息 | web-research |
| `developer` | 开发者 | 代码开发、调试、测试与维护 | docx、xlsx、pdf |

### 三层发现（低层被高层覆盖；安全段只能收紧、不能放宽）

1. **builtin**：`src/profiles/builtin/<id>/` — 内置身份
2. **user**：`~/.jarvis/agents/<id>/`（可被 `JARVIS_HOME` 重定向）
3. **project**：`<workspace>/.jarvis/agents/<id>/` — 最高优先；只能收紧安全段（permissions / approvals / workspace_only），放宽即被拒绝或按收紧生效

### 自定义身份

- **复制改写**：把内置目录（如 `src/profiles/builtin/developer/`）整体复制到 `~/.jarvis/agents/developer/` 再改，用户层即覆盖同 id 的内置身份；同 id 的项目层再覆盖用户层。
- **定义新身份**：不必是内置 id——新建 `~/.jarvis/agents/<新id>/`（用户层）或 `<workspace>/.jarvis/agents/<新id>/`（项目层），至少放 `agent.yaml`（`schema_version: 1`）+ `AGENTS.md`（身份说明）；该身份可用的技能 / 记忆放同目录 `skills/`、`memory/`。
- **校验与诊断**：TUI / CLI 输入 `/profiles` 列出三层全部身份，`/profiles <id> --validate` 严格校验单个；命令行 `jarvis --profiles` 等效。
- **运行时选用**：headless / 上层经 `create_jarvis(profile_id="developer", ...)` 或 `jarvis_runtime.create("developer", workspace, task_id=...)` 选定身份——多 Worker 并发时记忆 / checkpoint / 工作目录各自隔离；默认 `profile_id=None`（普通 TUI / CLI）行为与升级前完全一致。

---

## 测试与冒烟

```bash
# 单元测试（假 agent，可进 CI）
pytest tests/ -q

# CLI 真模型冒烟（手动，消耗额度，不进 CI）
python -m src.smoke_test "调研大模型行业最新动态"

# TUI 真模型冒烟
python -m src.smoke_test --tui

# TUI HITL 冒烟：自动发送「写 Inbox」用例，手动点 Permission Modal 验证 resume
python -m src.smoke_test --tui-hitl
```

### 调试与排错

**CLI 非交互测试**：不要用 `echo "你好" | python -m src.main --cli`——管道关闭后 CLI 仍会卡在 `JARVIS>` 等输入，进程不会退出，还可能占用 `checkpoints.sqlite`。若必须脚本化，请在新会话里显式退出：

```bash
(echo 你好 & echo /exit) | python -m src.main -n --cli
```

更推荐：`python -m src.smoke_test "你好"`（跑一轮即退出），或 `python -m src.main -n --cli` 手动测。

**API 400（`BadRequestError` / 空 assistant 消息）** 常见原因：

| 原因 | 处理 |
|------|------|
| opencode 端点偶发 400 | 直接重试；代码会自动 repair + 重试一次 |
| `default` 等会话 checkpoint 损坏（此前任务 mid-stream 失败） | `/delete-session` 或 `python -m src.main -n --cli` 开新会话 |
| `.env` 的 `MODEL_ID` 与套餐不一致 | 核对 go 套餐可用模型名 |

**会话隔离**：调试模型/API 问题时优先 `-n` / `--new`，避免污染 `default` 线程。定时任务线程 `sched-*` 会自动清理，勿手动删。

**LangSmith 401 警告**：未配置 LangSmith API key 时会有 tracing 报错，不影响对话；本地可设 `LANGCHAIN_TRACING_V2=false` 静音。

**快速自检**：输入 `/doctor` 查看项目根、模型、HarnessProfile、permission hooks 数量与当前会话是否 stuck；取消/Esc 后若仍异常，同 thread 再发消息会自动 `finalize_turn` 清理。

### Permission hooks（审批前扩展）

在 HITL Modal 之前可配置外部命令，按工具调用返回 `allow` / `deny` / `ask`（未匹配仍走 `permissions` + Modal）。优先级：**Hooks → jarvis.json permissions → 用户审批**。

`jarvis.json` 示例：

```json
"hooks": {
  "permission": [
    {
      "match": "execute:git push*",
      "command": ["python", "hooks/permission_example.py"]
    }
  ]
}
```

Hook stdin（JSON）：`tool`、`args`、`path`（命令或文件路径）、`thread_id`、`project_root`。  
Hook stdout（JSON）：`{"decision":"allow"|"deny"|"ask","message":"..."}`。失败或超时回落 `ask`。

仓库自带示例脚本 [`hooks/permission_example.py`](hooks/permission_example.py)（`git push` → deny，`git status` → allow）。

---

## 项目结构（摘要）

```
src/
  main.py          入口（默认 TUI，--cli 回退）
  agent.py         主代理组装
  commands.py      命令/会话纯逻辑（CLI + TUI 共用）
  streaming.py     流式消费 + HITL 决策
  tui.py           Textual 界面
  vault_guard.py   Inbox 写边界
  inbox_snapshots.py  Inbox 快照与 rollback 还原
  rag.py / wiki.py / tools.py  知识检索与搜索
  agent.py           主代理组装（含 session 日期注入）
skill_paths.py     skill 三层发现（共享 ~/.agents / 用户全局 ~/.jarvis / 项目；share_agent_skills 开关）
project_paths.py   项目根 + 用户全局 ~/.jarvis
tests/             pytest
memory/            长期记忆（*.md，注入 system prompt；不含固定所在地）
schedules/         定时任务（每任务一 JSON）
skills/            内置 skill（首次运行 seed 到 ~/.jarvis/skills/，用户 skill 同放此处；共享层 ~/.agents/skills 最低只读挂载）
docs/specs/        权威设计文档
docs/adr/          架构决策记录
```

实现状态与模块清单亦见 [`AGENTS.md`](AGENTS.md)（agent 协作约定）。

---

## 文档索引

| 文档 | 内容 |
|------|------|
| [`docs/specs/2026-08-15-javis-design.md`](docs/specs/2026-08-15-javis-design.md) | 完整设计：架构、配置、分阶段验收 |
| [`CONTEXT.md`](CONTEXT.md) | 领域术语表 |
| [`docs/adr/0001-jarvis-tui.md`](docs/adr/0001-jarvis-tui.md) | TUI 选型与交互决策 |
| [`docs/adr/0002-inbox-only-write-and-snapshots.md`](docs/adr/0002-inbox-only-write-and-snapshots.md) | Inbox 写边界与快照回退 |
| [`docs/adr/0003-system-context-on-demand.md`](docs/adr/0003-system-context-on-demand.md) | 会话日期注入 + execute 读时间/位置；结果导向主提示词 |
| [`.scratch/javis-roadmap/map.md`](.scratch/javis-roadmap/map.md) | 后续路线（01–11）决策摘要 |

---

## 开发约定

1. 动手实现前，先到 GitHub 搜索优秀开源项目参考。
2. deepagents 更新很快，先通过 langchain MCP（docs-langchain）确认最新版功能与语法再实现。
3. 复用 deepagents 原生工具（`ls/read_file/write_file/.../execute/task`），不重造轮子。
4. 可变配置进 `jarvis.json` 或 `schedules/`，不写死。
