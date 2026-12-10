# 插件系统前置调研（D8，#131）

工单：javis-plugin 系列 00/09　阶段：P0　日期：2026-12-10

结论先行：
- D1（manifest = 插件根下 `.jarvis-plugin/plugin.json`）与 codex `.codex-plugin/plugin.json`、
  Claude Code `.claude-plugin/plugin.json` 同一约定家族（点目录 + manifest），风险低。
- D2（三层插件根 shared < project < user，高层 shadow 低层 + warning）沿用本项目 skill 三层
  发现（`src/skill_paths.py`）已验证的模式，与 codex「共享 `~/.agents/plugins` + 用户目录」
  一致；opencode 仅两层（global + project），本方案是其超集。
- D3（thin-adapter：P0 零新增 middleware / 工具 / prompt，载荷只并入既有三个 loader）经
  docs-langchain 确认 deepagents 最新 API 契约后**成立**：插件三类载荷（mcps / agents / skills）
  全部落到 `create_deep_agent` 既有参数（tools / subagents / skills），无需新机制。
- D6 安全地板与三个先例的 fail-soft 策略同向：单插件坏不影响其他插件与主流程。

## 一、开源先例（≥3）

### 1. codex `.codex-plugin`（openai/codex，Rust core-plugins）
- **manifest 形状**：插件根下 `.codex-plugin/plugin.json`（legacy）或根级 `plugin.json`
  （portable）；codex 同时兼容 `.claude-plugin/plugin.json` 作为 fallback 与 overlay
  （`core-plugins/src/manifest.rs` 的 `ALTERNATE_PLUGIN_MANIFEST_RELATIVE_PATH` 实证）。
  字段 camelCase：`name`（必填）/`version`/`description`/`keywords`/`skills`/`mcpServers`/
  `apps`/`hooks`/`interface`/`extensions`；路径必须以 `./` 开头且不得越出插件根。
- **发现根**：marketplace 安装后落在 `$CODEX_HOME/plugins/cache/<marketplace>/<plugin>/<version>/`
  版本化缓存目录；共享层 `~/.agents/plugins`（与 skills 共享 `~/.agents` 树，正是本项目
  `~/.agents/skills` 的同一约定）。
- **MCP 载荷**：插件根可内附 `.mcp.json`（`{"mcpServers":{...}}`，OpenCode 风格），安装时
  随插件拷入缓存（`store_tests.rs` 实证 `write_file(plugin_root.join(".mcp.json"), ...)`）。
- **fail-soft**：`validate_plugin.py` 样例脚本逐条收集错误（缺 manifest / 非法 JSON / 占位符）
  而不中断；单插件校验失败不影响其他插件加载。marketplace = 目录内 `marketplace.json`
  索引（entries：`{name, plugins:[{name, source{source: local|url|git-subdir|npm}, policy,
  category}]}`），安装为**纯文件拷贝**进版本化缓存（`install_remote_plugin_bundle` 解压
  tar.gz → 缓存目录，无代码执行）。
- **与 D1/D2 异同**：同＝点目录 manifest、共享 `~/.agents` 树、纯数据载荷、单插件隔离、
  marketplace 纯文件安装（D7 P2 直接对标）；异＝codex 字段 camelCase、版本化缓存目录
  而非 shadow 覆盖、marketplace 支持 git/npm/URL 多源。

### 2. opencode extension / plugin（sst/opencode）
- **机制**：JS/TS 插件文件（`.opencode/plugins/`（项目）或 `~/.config/opencode/plugins/`
  （全局），或 npm 包）；加载序 global → project 配置 → 全局目录 → 项目目录；插件导出
  `fn(ctx)` 钩子对象（command / file / message / permission / session / tool.execute.* /
  tui.* 事件），`tool()` helper（Zod + execute）定义自定义工具。
- **fail-soft**：坏插件文件记录日志后跳过，不阻断启动；同名工具插件可覆盖内置（本方案
  相反：保留名不可覆盖，见 D6）。
- **与 D1/D2 异同**：同＝global < project 发现、即插即拔、工具事件钩子；异＝opencode 插件
  是**可执行代码**（本方案 D1 manifest 纯数据无代码执行，安全面小一个量级）、无
  marketplace（npm 分发）、两层发现（本方案三层含只读共享层）。

### 3. MCP 生态的打包分发
- **客户端配置**：各客户端的 `mcpServers` JSON 目录是事实标准（Claude Desktop
  `claude_desktop_config.json`、codex `.mcp.json`、opencode `opencode.json`、本项目
  `jarvis.json` `mcps.servers` 段同构）：stdio `{command, args, env}` 或 remote
  `{url, headers}`。
- **分发方式**：npm 包（`npx @org/mcp-server`）、Docker 镜像（docker/mcp-registry）、
  uvx（Python）、托管 remote endpoint（streamable HTTP/SSE）；目录型注册表：Anthropic MCP
  Registry（registry.modelcontextprotocol.io，本地 stdio server 目录）与 docker/mcp-registry
  （镜像 + remote endpoint 目录）。
- **fail-soft**：客户端按 server 条目隔离（单个 server 连不上不影响其余）——本项目
  `src/mcps.py` 已实现同策略（单 server 失败 skip + 警告）。
- **与 D1/D2 异同**：同＝`mcps.servers` 段即本方案 manifest 的 mcps 载荷形状（#132
  `merged_plugin_payloads` 直接并入）；异＝MCP 无「插件」聚合概念（一个 server 即一个
  分发单元），本方案 manifest 把 mcps + agents + skills 三类载荷聚合成一个可寻址单元。

### 4.（补充）Claude Code `.claude-plugin`
- `marketplace.json` 目录 + `.claude-plugin/plugin.json` manifest，被 codex 直接兼容
  （上节 fallback 路径），说明点目录 manifest 是跨生态收敛约定。

## 二、deepagents 最新 API 契约确认（docs-langchain）

仓库钉 `deepagents==0.7.6`；PyPI 最新 **0.7.48**（0.7.26+ 起才有
SummarizationMiddleware `summarizer=`，0.7+ 起 FilesystemMiddleware `tools` allowlist）。
经 docs-langchain 确认与插件设计相关的契约（0.7.6 已具备，最新版保持）：

| API | 契约 | 插件系统用途 |
| --- | --- | --- |
| `create_deep_agent(model, tools=, subagents=, skills=, middleware=, backend=, interrupt_on=...)` | 既有参数全保留；`interrupt_on` 为顶层参数 | #133 接线：插件 MCP 工具走 `tools=`；插件子代理走 `subagents=`；插件 skills 走 `skills=`；HITL `interrupt_on` 不动 |
| subagent 形状 | dict `{name, description, system_prompt, tools, skills, middleware}`；general-purpose 子代理**自动继承**主代理 skills；自定义子代理**不继承**（需显式传 `skills`），skills 双向隔离 | 插件 agents 追加为自定义子代理 dict；skill 继承语义不改变 |
| `SkillsMiddleware(backend=, sources=[...], system_prompt=...)` | `sources` 为路径列表；`system_prompt` 可定制/置 None | 仓库 `JarvisSkillsMiddleware`（子类，flagged 过滤）0.7.6 有效；最新版契约不变 |
| `SubAgentMiddleware` / `createSubAgentMiddleware`（standalone） | 可用于非 deep 代理 | 不需要（本方案只用 `subagents=` 参数） |
| HITL `interrupt_on` | 与 permissions.py 既有 `allowed_decisions` 契约（approve/reject/edit 全工具统一） | 插件不得触碰（D6） |

**D3 thin-adapter 结论**：三类插件载荷全部并入 `create_deep_agent` 既有参数，P0 零新增
middleware / 工具 / prompt 的假设**成立**。插件功能与 deepagents 版本解耦——0.7.6 升级
到 0.7.48 期间上述契约无破坏性变更（均为纯新增能力）。

## 三、D1–D8 决策快照（供 01–08 工单引用；正式成文见 #138 ADR-0025 / spec.md）

- **D1** manifest：插件根下 `.jarvis-plugin/plugin.json`；`name` 必填且匹配
  `[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*`；可选段 `mcps`（同 `jarvis.json mcps.servers` 形状，
  止步 local-stdio / remote(streamable_http)）、`agents`（数组，形状同 `jarvis.json agents`
  段，追加语义）、`skills`（目录列表，并入三层发现）；未知键 warn + ignore。
- **D2** 三层插件根（低→高）：shared `~/.agents/plugins/`（只读挂载）< project
  `{root}/.jarvis/plugins/` < user `~/.jarvis/plugins/`；同名高层 shadow 低层 + 启动 warning。
- **D3** thin-adapter：P0 零新增 middleware / 工具 / prompt；三个纯数据函数
  `discover_plugin_roots` / `load_plugin_manifests` / `merged_plugin_payloads`；fail-soft
  （缺/坏 manifest 跳过 + warning，同 `mcps.py`）。
- **D4** `jarvis.json` 顶层 `plugins` 段：per-plugin `enabled` / `path` 覆盖；优先级
  config > manifest；unknown key 保留不 fail。
- **D5** TUI `/plugins` 命令（list / validate / on off）：on/off 写回 `jarvis.json`
  `plugins.enabled`；UI 明示「重启生效」；登记 `SLASH_COMMANDS`，CLI+TUI 共用。
- **D6** 安全地板：manifest 纯数据无代码执行；只可追加三类载荷不可删/覆盖内置
  （保留名 researcher / knowledge_keeper / general-purpose 不可被插件 agents 覆盖，
  不可开放任意 tools 列表）；不绕过 HITL 默认 ask / VaultWriteGuard / sandbox tiers /
  YOLO 线程级 / InheritedEnvShellBackend 虚拟前缀守卫 / doom-loop + no-progress 熔断；
  坏插件 fail-soft 隔离。
- **D7** P2：marketplace（`{project_root}/.jarvis/plugins/marketplace.json` 索引 + 纯文件
  install + URL 安装人工 HITL 审批）；skills 热加载（复用 tui-ux9 `_skills_catalog`
  逐键重扫，仅 skills 免重启，MCP / agents 保持重启生效）；ADR-0025 成文。
- **D8** 本调研。

## 四、对实现工单的约束（#132–#139）

1. #132 三纯函数签名与数据形状按上表 D1/D2/D3；集成锚：`src/mcps.py::load_mcp_tools`、
   `src/config_agents.py::build_config_subagents`、`src/skill_paths.py`。
2. #133 三 loader 接线；三插件目录全空 ⇒ 全量零 diff（不装插件行为与现状完全一致）。
3. #134 健壮性测试套件 + D6 逐条核对（测试可引用本文件第三节）。
4. #135 `jarvis.json` `plugins` 段进 `src/config.py`（`Config` 新增字段，`_deep_merge`
   语义不变）。
5. #137 marketplace install 只做纯文件操作（对标 codex `install_remote_plugin_bundle`
   的缓存拷贝语义；URL 源人工审批后才拉取，无代码执行）。
6. 测试纪律：新测试 `os.makedirs` 自建目录，禁用 `tmp_path` / `tempfile.mkdtemp`。


## 五、D6 安全地板逐条核对（#134，tests/test_plugin_security.py 一一对应）

| D6 地板项 | 核对测试 |
| --- | --- |
| manifest 纯数据、无代码执行 | `TestSecurityFloor.test_no_exec_eval_import_primitives`（AST 扫描无 exec/eval/__import__）、`test_plugin_core_import_closure_is_inert`（import 闭包 = {src.config_agents, src.project_paths} ∪ stdlib，不触碰 permissions/vault/shell/resilience 地板模块）、`test_hostile_manifest_stays_inert_data`（敌意 manifest 合并后全载荷叶子无可调用对象） |
| 只可追加三类载荷，不可删/覆盖内置 | `TestSecurityFloor.test_payload_has_only_three_appendable_kinds`（PluginPayloads 字段恰为 mcps/agents/skills/warnings）+ `TestAppendOnlySemantics`（config 同名胜出 + warning；跨层只追加）+ `TestAgentBuilderFloor.test_reserved_names_double_floor`（保留名 researcher/knowledge_keeper/general-purpose 在合并层与构建层双重剔除） |
| 不绕过 HITL 默认 ask | `TestAgentBuilderFloor.test_arbitrary_tools_key_dropped`（deny middleware 随源注入，插件 agents 走与 jarvis.json 相同管道）、`test_permissions_go_through_same_hitl_pipeline`（permissions 段走 build_permission_interrupts，无审批旁路） |
| VaultWriteGuard / sandbox tiers / YOLO 线程级 / InheritedEnvShellBackend 虚拟前缀守卫 / doom-loop + no-progress 熔断 | 插件载荷仅经 mcps/agents/skills 三个既有扩展点流入；`src/plugins.py` 的 import 闭包不触碰任何地板模块（`test_plugin_core_import_closure_is_inert`）；agent 构建路径 `build_config_subagents` 统一包裹 ToolErrorBoundary/Deny/Sanitize 中间件（`test_error_boundary_and_sanitize_middleware_injected`），熔断与守卫对插件 agent 同等生效 |
| 插件 agent 不可开任意 tools | `TestAgentBuilderFloor.test_arbitrary_tools_key_dropped`（spec 的 tools 键被丢弃，输出 spec 仅 description/system_prompt/middleware[/interrupt_on]） |
| MCP 止步 local-stdio / remote(streamable_http) | `TestMcpTransportFloor`（unknown type 解析层 ValueError；load_mcp_tools fail-soft 跳过不 spawn）+ tests/test_mcps.py::TestParseServerConfig（local→stdio、remote→streamable_http 映射） |
| 坏插件 fail-soft 隔离 | `TestFailSoftIsolation`（manifest 级 5 例整插件跳过 + warning；section 级 3 例剔段留插件 + warning；skills 缺失目录剔除；零插件零载荷） |
| shadow / 未知键 warning | `TestShadowAndUnknownKey`（高层 shadow 低层 + warning；未知键 warn + 保留 raw、不入载荷） |
