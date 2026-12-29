# TUI/GUI 共享语义视觉规范与 token 映射（Issue #321）

- 日期：2026-12-29
- 分支：`feature/issue-321`（基线 1563c5e = origin/main）
- 交付性质：规格文档 + 机器可读角色清单，**零代码改动**；实现归 #319（TUI）/ #320（GUI），验证归 #322
- 上游：#318（父 issue：角色表草案 + 总体目标）；下游：#319 / #320 / #322
- 伴随文件：`docs/specs/semantic_roles.json`（#322 自动化断言直接消费，格式见 §8）

## 0. 契约速览（TL;DR）

1. **11 个语义角色** + 前景/表面层级（§3）：agent / user / tool / success / warning / error / info / path / code / muted，外加 foreground、surface 层级。
2. **TUI 映射**（§4）：只允许 Rich **标准命名色 + 属性**（ANSI-16 + `grey<N>` 斜坡），禁裸 truecolor hex（仓库实证坑，见 §4.1）。
3. **GUI 映射**（§5）：复用现有 token（positive/negative/warning/accent/muted/ok/…），**新增 4 个 token**：`agent` / `user` / `tool` / `path`，7 主题 × 4 = 28 个建议值已给全（#320 无需自创色板）。
4. **颜色永不作为唯一信号**（§6）：每个状态色必须与符号/文字/徽标成对出现。
5. **对比度红线**（§7）：正文与状态文字 ≥4.5:1，符号/组件 ≥3:1；light 主题语义色一律取深一档。
6. 决策日志（§9）记录了 4 处对 #318 倾向的偏离与压缩主题妥协，供编排者复核。

## 1. 目标与非目标

**目标**：TUI 与 GUI 对同一状态传达同一语义；重要执行信息（工具调用、参数、输出、状态）可一眼扫读；次级元数据保持视觉 subordinate；7 个 GUI 主题与 TUI 全主题（Textual 20 内置）下语义稳定。

**非目标**（scope guard，继承 #318）：不 redesign 架构；不引入跨平台样式框架（Rich Theme / theme.py TOKENS 两套现有体系各自保留，本规范是其上的**共享语义层**）；不加动画；不做 per-widget 任意配色。

### 1.1 现状审计（实读，2026-12-29 @ 1563c5e）

**TUI**（`tui_format.py` 394 行 + `tui.py`/`tui_log.py` 消费面 grep）：
- Markdown 主题已成型（#305：`JARVIS_MARKDOWN_THEME`，h1/h2=magenta 族、h3–h6=cyan、链接 cyan+下划线、行内代码黄族 chip，`on_mount` 单点 push）。
- **根因确认**：`format_tool_call`/`tool_detail_block` 把「状态符号 + 工具名 + 参数预览 + 输出」整行裹 `dim`（L165/L195–210）——工具身份、参数、成败全部压平，即 #319 要拆的「工具头整体偏暗」。
- 身份色已有且正确：user=`bold cyan`、agent=`bold blue`（L77/L82）；徽章 YOLO=`bold red`、SIDE=`bold yellow`（tui.py L1610/L1626）；todo `○◐●`+strike、reasoning `💭` dim italic、spinner `⋯` 均成型。
- 缺口：success/error 无独立色（✓✗ 埋在 dim 里）；路径无角色；系统通知一律 dim（info/muted 未分层）。

**GUI**（`theme.py` 556 行 + 消费面 grep）：
- 7 主题 × 22 token 齐整（表面栈/文本层级/状态四色/身份表面/主按钮），QSS 全 objectName 选择器、零散落 hex 的纪律已在。
- 语义四候选 `accent/positive/negative/warning` 均在且消费正确（审批卡头/徽章/队列提示=warning，card-done=positive，card-deny=negative，diff +/−=positive/negative）。
- 缺口：① 身份三角色（agent/user/tool）无 token——工具行现用 `ok`（绿），成功与身份混同；② `main_window._MCP_STATUS_COLORS` 硬编码 hex 字典（L65）；③ `[Plan]/[Act]` 徽章共用 `ok` 绿（L1296），与 TUI（Plan=yellow/Act=blue）不一致；④ `ok` 与拟新增 `tool` 在 catppuccin 同值冲突（D4）。

## 2. 参考实践（真实检索）

| 参考 | 取用点 |
|---|---|
| [opencode TUI 主题体系](https://opencode.ai/docs/cli/theme)（[源码 theme.tsx](https://github.com/sst/opencode/blob/bbd1c071/packages/opencode/src/cli/cmd/tui/context/theme.tsx)） | 语义 token 分组（text/background/border/diff/syntax/markdown）+ 状态色 error/warning/success/info；system 主题从终端 ANSI-16 派生——**终端主题以命名色为底座**与本规范 §4 同构 |
| [GitHub Primer color usage](https://primer.style/product/getting-started/foundations/color-usage/)（[DESIGN_TOKENS_SPEC.md](https://github.com/primer/primitives/blob/main/contributor-docs/agents/token-authoring.md)） | 语义键表 danger/success/attention/severe/accent/neutral；`fg.muted` 规则「timestamps/metadata，**do NOT use for primary content**」（§3 muted 禁用的直接依据）；**ANSI 色仅用于终端/CLI 上下文**，GUI 一律语义 token；装饰色（display）与语义色分离 |
| [Material Design 3 color roles](https://m3.material.io/styles/color/roles) | 角色化 token + `on-*` 配对保证可达对比度（≥3:1）；container 色只作填充不作文字——「色只落数据/状态，大面积表面不上语义色」的配对纪律 |
| [VS Code semantic highlighting](https://code.visualstudio.com/api/language-extensions/semantic-highlight-guide) | 语义层叠加在语法层之上：code 角色独立色板、不占用语义务感 |
| [charmbracelet/crush themes.go](https://github.com/charmbracelet/crush/blob/main/internal/ui/styles/themes.go)（[lipgloss#643](https://github.com/charmbracelet/lipgloss/issues/643)） | 同为 AI coding agent TUI 的语义样式体系：fgBase/fgSubtle 层级 + error/warning/info/success/busy/attention + **plan/yolo 专属角色** + ANSI-16 重映射——本规范的角色集与其高度对齐（agent≈primary、info/success/warning/error 同名、[YOLO]/[Plan] 徽章有直接先例） |

仓库内部先例（同等权威）：`src/tui_format.py` #305 注释（命名色 only 硬约束）、tui-ux14 `4a365c4`/`8fc7523`（truecolor hex 空框事故）、`src/gui/theme.py` 头注（「色彩只落数据；导航靠标签亮度」）。

## 3. 角色定义表

「何时禁用」是防装饰性过度用色的硬规则；违反即 review 打回。

| ID | 角色 | 语义 | 何时用 | 何时禁用 | 色相倾向（#318） |
|---|---|---|---|---|---|
| `agent` | 代理身份 | JARVIS/代理的身份与激活态 | 代理消息头、身份条、`[Act]` 模式徽章 | 禁用于普通强调/链接/按钮（身份色一旦装饰化即失效） | 蓝 |
| `user` | 用户身份 | 用户创作的消息 | 用户消息头/身份条、`[你]` 前缀 | 禁用于用户内容正文（正文=foreground）；禁用于系统消息 | 青 |
| `tool` | 工具调用 | 工具名与调用行为身份 | 工具名、调用行标识 | 禁用于工具输出正文；禁用于非调用 UI（补全弹层等） | 青绿（teal） |
| `success` | 成功 | 完成、通过、正向结果 | `✓`、任务完成、审批放行回执、diff `+`、树 ● | 禁用于「正常运行中」（那是 warning/busy 族） | 绿 |
| `warning` | 警告/审批 | 需留意、待审批、活跃但需克制 | 审批卡头、`⚠`、`[Plan]`、`[SIDE]`、spinner `⋯` | 禁用于普通次级文本（那是 muted）；禁用于已完成的失败 | 琥珀 |
| `error` | 错误 | 失败、阻断、异常、危险态 | `✗`、错误详情、拒绝回执、`[YOLO]`（危险态徽章）、树 ✗ | 禁用于「用户取消」（取消=muted 系统行，非错误） | 红 |
| `info` | 中性系统信息 | 状态变化通知、 orient 信息（非请求动作） | 系统状态通知、goal 续跑/收尾标签 | 禁用于命令回显/进度行（那是 muted）；禁用于需行动的警告 | 蓝青（本仓落地见 D2：不独立上色） |
| `path` | 路径/文件 | 文件路径与资源引用 | 工具参数中的路径、审批目标路径、diff 头 | 禁用于仅「像文件名」的普通字符串；禁与 code 混用于同一 token | 紫 |
| `code` | 代码/结构化数据 | 代码、参数、字面量 | 行内代码 chip、代码块、参数值、等宽数据 | 禁用于路径（path 独立）；GUI 不叠加色相（D5，结构差异化） | 独立语法色板 |
| `muted` | 次级元数据 | 时间戳、截断注、低优先细节 | 提示、截断注、reasoning 块、命令回显、折叠标记行 | **禁用于重要内容**（#319 根因：工具行整体 dim 即此违规）；禁用于状态 | 中性灰 |
| `foreground` | 正文（层级） | 主内容与工具输出正文 | 消息正文、工具输出、参数预览主体 | — | 前景默认 |
| `surface` | 表面（层级） | 背景层级：底/卡片/嵌套/深框/激活 | 容器分层 | 禁在大面积表面铺语义色（色彩只落数据，theme.py 头注先例） | 中性表面栈 |

## 4. TUI 映射（Rich，终端安全）

### 4.1 硬约束（仓库实证，不可协商）

1. **只允许标准命名色 + 属性**：ANSI-16 标准名（`red/green/yellow/blue/magenta/cyan/white` + `bright_*` 变体）、`grey0..grey100` 256 色斜坡（`grey15` 已在用）、`default`；属性 `bold/dim/italic/strike/underline`。**禁裸 truecolor hex**——`[color(#ff5555)]` 在部分终端画空（`4a365c4`/`8fc7523` 事故）；本次规范撰写时经 `rich.color.Color.parse` 实测：`bright_cyan/magenta/grey15/steel_blue` 合法，`teal/turquoise/sky_blue` **不存在**（勿写入规范外幻想名）。
2. **CLI 共用纯函数禁 Textual 主题样式名**：`[warning]`/`[error]` 等只在 Textual console 可解析（实测裸 `rich.style.Style.parse('warning')` 失败）；`tui_format.py` 纯函数输出的 markup 必须只含 §4.1-1 成分。既有例外仅 `spinner_line`（Textual 通道，保持不动）。
3. **先 escape 再包裹**（崩溃.txt 先例）：用户不可信文本（参数/输出/diff）一律 `escape()` 后再加 markup；角色色只施加在**已知受控的提取点**（工具名、状态符号、截断注），不对 escape 后的自由文本做正则上色。
4. 降级行为：命名标准色在 16 色终端原样渲染；`grey<N>` 在低色深终端由 Rich 就近映射——两者均无需额外处理。语义靠符号承载（§6），色深终端不丢信息。

### 4.2 角色 → TUI 样式契约

| 角色 | 契约样式 | 消费点（现状 → 目标） |
|---|---|---|
| `agent` | `blue`（身份条 `▌` + bold 标签） | `ai_message_header_markup`：现状即蓝，**保留**；`[Act]` 徽章同族 |
| `user` | `cyan`（身份条 + bold「你」） | `user_message_markup`：现状即青，**保留** |
| `tool` | `bright_cyan`（工具名） | `format_tool_call`/`tool_detail_block`：现状整行 `dim`（#319 根因）→ 工具名升 `bright_cyan`；与 user 的 `cyan` 靠结构区分（`▌你` vs `✓/✗ name(args)`），见 D1 |
| `success` | `green`（`✓` 符号） | 工具成功符号从 dim 中提出，独立 `green` |
| `warning` | `yellow`（`⚠`/`⋯`/`[Plan]`） | spinner `[warning]` 保持；`[Plan]` 现状 yellow 保留；审批相关提示用 yellow |
| `error` | `red`（`✗` 符号，可 `bold red`） | 工具失败符号从 dim 中提出独立 `red`；YOLO 徽章 `bold red` 保留（D6） |
| `info` | `bold` 默认前景（**无色相**，D2） | 系统状态通知行（goal 标签等）从 dim 升 bold 默认色；纯回显仍 `dim`（muted） |
| `path` | `magenta` | 工具参数/审批预览/ diff 头中的路径提取点 |
| `code` | `bold bright_yellow on grey15`（chip）+ 代码块 monokai | `JARVIS_MARKDOWN_THEME` `markdown.code` 与 `code_theme` **保留不动** |
| `muted` | `dim`（chrome 可加 `italic`） | reasoning 块、截断注、`＋ 详情/－ 收起`、命令回显；**范围收窄**：不再覆盖工具名/符号/输出正文 |
| `foreground` | 默认 | 消息正文、工具输出正文、参数预览主体（从 dim 提出） |
| `surface` | 终端默认底 | 不主动上色；Textual 主题（20 内置）只影响 chrome |

Markdown 主题键（`markdown.h1..h6/link/link_url/code/table.header` 等）维持 #305 现状：标题 magenta/cyan 族、链接 cyan+下划线、代码黄族 chip——它们属于「文档结构色」，不纳入本角色表（避免与 agent/user 身份色抢语义）。

### 4.3 与 tui_format.py 架构的衔接点

- 单点注入不变：`JARVIS_MARKDOWN_THEME` 在 `JarvisApp.on_mount` push 一次（#305 纪律，禁 per-write push/pop）。
- `format_tool_call` / `tool_detail_block` / `format_todos_panel` / `reasoning_block_markup` 是 #319 的主改动面：拆分 dim（符号/名/正文/注各归其位），签名与返回形态（markup 字符串）不变。
- `tui.py` / `tui_turn.py` 消费点零结构改动；徽章（YOLO/SIDE/模式）沿用 Text 内嵌命名色模式（`markup=False` 容器 + Text style，tui-ux14 定案）。
- Textual CSS 通道（widget chrome、`$` 变量）与内容 markup 通道分工：chrome 归 Textual 主题，内容语义归本表。

## 5. GUI 映射（theme.py token）

### 5.1 token 复用与新增

**复用（已存在，语义对齐确认）**：`positive`=success、`negative`=error、`warning`=warning/审批、`ok`=工具执行成功（过渡，见 D4）、`neg_soft`=错误族表面、`muted`/`faint`=muted、`text`=foreground、`ground/surface/raised/deep/active/border/rule/control`=surface 栈、`user_bg/ai_bg`=身份表面、`accent`=链接/导航（**不等于** agent，见下）。

**新增 4 个**（命名与现有风格一致：短小写单词）：`agent`、`user`、`tool`、`path`。

> 为何 `agent` 不复用 `accent`：accent 语义随主题漂移（gruvbox `#458588` 偏 teal、dracula `#bd93f9` 偏紫、nord `#7dcfff` 偏浅蓝），而 agent 必须恒读作「JARVIS 身份」。Primer 先例：`fg.link` 与 `fg.accent` 亦为独立 token，值可巧合但语义分离。7 主题中 6 个 agent 值与 accent 相同属正常巧合。

### 5.2 七主题新增 token 建议值（#320 直接取用）

| theme | `agent` | `user` | `tool` | `path` | 依据 |
|---|---|---|---|---|---|
| dark | `#4cb3f0` | `#56c1d3` | `#45c2ae` | `#a78bfa` | 冷调天空蓝系派生（与 accent/user_bg 同族）；tool 为补位 teal |
| light | `#2f6f9f` | `#0e7490` | `#0f766e` | `#6f42c1` | **深一档保对比**（同 accent 明侧规则，§7） |
| tokyo-night | `#7aa2f7` | `#7dcfff` | `#73daca` | `#bb9af7` | 原生 palette：blue / cyan / teal / magenta |
| nord | `#81a1c1` | `#88c0d0` | `#8fbcbb` | `#c19cb9` | 原生 frost 族；三色为亮度阶梯，身份靠结构（D3）；path 同色相提亮（#322 实测原 `#b48ead` 对 ground 4.41:1 擦边→5.19:1，#333 同步） |
| gruvbox | `#7fb4b7` | `#83a598` | `#8ec07c` | `#d3869b` | 暖调无青成员：bright_blue 代 user、bright_aqua 代 tool（D3）；agent 同色相提亮（#322 实测原 `#458588` 对 ground 3.88:1→7.12:1，#333 同步；与 accent `#458588` 分叉，§5.1 语义分离） |
| dracula | `#bd93f9` | `#8be9fd` | `#f1fa8c` | `#ff79c6` | 原 palette 无蓝/teal：紫=身份槽、cyan=user；tool 取备选（D3；#322 实测主选 `#6272a4` 对 ground 仅 3.03:1 且与 faint 同值，#333 同步） |
| catppuccin | `#89b4fa` | `#89dceb` | `#94e2d5` | `#cba6f7` | 原生 Mocha：blue / sky / teal / mauve |

> #333 修订：nord.path / gruvbox.agent / dracula.tool 三值已同步 #322 对比度修订（计算与理由见 `docs/specs/2026-12-29-semantic-visual-validation.md` §3/§4）。本表、`semantic_roles.json` `gui_token_values`、`src/gui/theme.py` `TOKENS` 三方一致，契约断言为逐字一致零偏离。

`info` 不设新 token（D2）：GUI 映射 = `muted` 族（状态栏/系统通知现状即 `$muted`）。

### 5.3 消费点衔接（grep 审计结论）

| 文件 | 现状 | #320 动作 |
|---|---|---|
| `theme.py` TOKENS + `_QSS` | 22 token × 7 主题 | 每主题加 4 键；新消费点一律 objectName 选择器，**零内联 hex** |
| `pane.py` `ToolLineWidget` | `#tool-line` 整行 `$ok`（err→`$negative`） | 拆分：工具名=`tool`、`✓`=`positive`（ok 遗留，D4）、`✗`=`negative`；args/output 从 muted 提为 `text`/muted 分级 |
| `pane.py` `_detail_html` | err→`negative` 否则 `muted` | 对齐：err=`negative`、正常输出=`text`（重要内容不压 muted）、`args/output` 标签=muted |
| `md_render.py`（#304 注入） | 标题/链接=`accent`、代码=`deep` 底+等宽、表格=`raised` | **保留**；code 角色=结构差异化不加色相（D5） |
| `cards.py` 审批卡 | `card-head=$warning`、`card-done=$positive`、`card-deny=$negative` | 已对齐，零改 |
| `diff_view.py` | `-`=`negative`、`+`=`positive`、省略=`faint` | 已对齐，零改 |
| `main_window.py` `_MCP_STATUS_COLORS` | **硬编码 hex 字典**（`#2ea043/#d1242f/#8b949e`） | 迁移到 token（success/error/muted），删字典 |
| `main_window.py` 徽章内联 HTML（L1295–1350） | `[Plan]/[Act]` 均用 `ok` 绿（与 TUI 不一致）、`[YOLO]=$negative` | 角色化：`[Act]`=`agent`、`[Plan]`=`warning`、`[YOLO]`=`negative`（D6）、goal 徽章=`positive` |
| `status_view.py` | `$muted` | 回显保持 muted；状态通知如需区分仍 muted 族（D2） |
| 项目树 ●/✗ 标记 | 文本符号 | 符号保留（§6），色取 success/error token |

## 6. 非颜色线索（符号契约）

**硬规则：任何状态色必须与符号或文字成对出现；颜色不得作为唯一信号。** 色盲/单色终端/低色深下语义不丢。

| 状态 | 符号 | 文字/徽标 | 备注 |
|---|---|---|---|
| 成功 | `✓` | 成功/完成/已放行 | 工具行、任务完成、审批回执 |
| 失败 | `✗` | 失败/错误 | 工具错误、拒绝 |
| 待审批/警示 | `⚠` | 待审批 / `[Plan]` / `[SIDE]` | 审批卡头、模式与侧会话徽章 |
| 危险态 | （徽章即符号） | `[YOLO]` | 文字徽章 + error 族色 |
| 活跃/进行中 | `⋯` / braille spinner | 思考中... / `●` running 徽章 | spinner 帧非状态色，仅 busy 提示 |
| 任务 pending / 进行中 / 完成 | `○` / `◐` / `●`(+`strike`) | — | `format_todos_panel` 现状保留 |
| 代理身份 | `▌` | `JARVIS` / `[Act]` | TUI 身份条 |
| 用户身份 | `▌` | `你` / `[你]`（GUI 前缀） | TUI 身份条 / GUI 气泡前缀 |
| reasoning | `💭` | 思考 | muted 斜体 |
| 详情展开/收起 | `＋ 详情` / `＋ 收起` | — | muted italic chrome |

## 7. 对比度与可读性

| 对象 | 目标（WCAG AA 口径） |
|---|---|
| 正文（`text` on `surface/ground`） | **≥4.5:1** |
| 状态语义色作文字（success/warning/error/info 族、工具名、路径） | **≥4.5:1**（它们承载语义且常为小字号） |
| 符号/徽标/图标等 UI 组件（`✓✗⚠●`、徽章底） | **≥3:1** |
| `muted`/`faint`（次级元数据，不承载唯一语义） | ≥3:1 即可（Primer：muted 仍须对背景达对比，但允许低于正文档） |

- **light 主题取深一档**：仓库先例（dark accent `#4cb3f0` → light `#2f6f9f`）。§5.2 light 行 4 值均为深档，新增 token 在 light 下若实测 <4.5:1 由 #320 在同色相内加深，**不得换色相**。
- 暗色主题语义色取亮档（现状 token 已满足此规律，新增值同规）。
- #322 自动化断言：新增 token × 7 主题 × 所在表面（`surface`/`raised`/`user_bg`）计算对比度；红线 = 状态文字 <4.5:1、组件 <3:1 即红。
- 长会话可读性优先 `muted` 不过度压暗：重要内容禁入 muted（§3）是比数值更强的护栏。

## 8. 机器可读角色清单

伴随文件 `docs/specs/semantic_roles.json`：`version` + `themes` + `gui_tokens_new` + `gui_token_values`（4 新 token × 7 主题 hex）+ `roles`（每角色 `id/meaning/tui_style/gui_tokens/symbols`）。稳定性承诺：**只增键不改键、不改 id**；#322 断言口径——每个 role 的 `gui_tokens` 必须存在于全部 7 个 `TOKENS[theme]`；`tui_style` 非空且只含 §4.1-1 成分；`gui_token_values` 覆盖 7 主题。

## 9. 决策日志（偏离与妥协，供编排者复核）

- **D1 tool=TUI `bright_cyan`**：ANSI-16 无 teal；`bright_cyan` 为 type-1 标准色零降级风险（实测）。与 user `cyan` 的区分靠结构（`▌你` vs `✓/✗ name(args)`）+ 亮度差。#322 真机实测区分度不足时的备选 B：工具名=bold 默认前景，身份完全由状态符号色承载。
- **D2 info 不独立上色**（偏离 #318「蓝青」倾向）：TUI=bold 默认前景、GUI=muted 族。理由：① ANSI-16 色相预算已被 agent(蓝)/user(青)/tool(青绿) 占满蓝青邻域；② gruvbox/nord/dracula 缺青族成员，独立 token 需自创色值（违背「规范不自创色板」初衷）；③ Primer 先例把 neutral information 归入 accent/neutral 族而非独立状态色。角色保留于清单（gui_tokens=`["muted"]`），若编排者坚持独立色相，留待 #322 实测后增补。
- **D3 压缩主题**：nord（frost 三色为亮度阶梯 `#81a1c1→#88c0d0→#8fbcbb`）、gruvbox（无青，bright_blue/bright_aqua 代偿）、dracula（无蓝/teal，紫=身份槽、tool=`#6272a4` 妥协，备选 `#f1fa8c` 需与 warning `#ffb86c` 实测区分）——语义稳定、色相压缩，全部交 #322 实测把关。（#322 实测结果：dracula tool 主选不达标取备选 `#f1fa8c`、gruvbox agent 与 nord path 同色相提亮，三值已于 #333 同步 §5.2 表与 `semantic_roles.json`，见验证报告 §4。）
- **D4 `ok` 语义收敛**：现有 `ok`（工具成功）与新增 `tool` 在 catppuccin（同值 `#94e2d5`）/tokyo（近值）冲突。#320 后工具成功符号用 `positive`，`ok` 仅遗留别名、**不得新增消费点**。
- **D5 GUI code 不加色相**：保持 `deep` 底 + 等宽的结构差异化（#304 现状）；色相预算已让给 10 个语义角色。TUI code 保留黄族 chip + monokai。
- **D6 徽章归属**：`[YOLO]`=error 族（危险态，TUI `bold red` 现状保留）、`[SIDE]`=warning 族（TUI `bold yellow` 现状保留）、`[Act]`=agent 族、`[Plan]`=warning 族——GUI 侧 `[Plan]/[Act]` 现共用绿色，#320 按此拆分对齐 TUI。

## 10. 实现注意事项（下游）

**#319（TUI）**：① 只改 `tui_format.py` 纯函数与 `tui.py` 徽章/标签，签名与返回形态不变；② 保留 escape-first（崩溃.txt）与命名色 only（#305/tui-ux14）两条硬约束；③ `format_tool_call`/`tool_detail_block` 做 dim 拆分：符号（✓green/✗red）→ 工具名（bright_cyan）→ args/output（默认前景）→ 截断注/标记行（dim），**禁止整行再 dim**；④ 路径上色只作用于已知受控提取点，不对 escape 后自由文本正则匹配；⑤ 回归锚点：`tests/test_tui_format.py` 系 + 手动冒烟 normal/success/warning/failure 四态。

**#320（GUI）**：① `theme.py` 7 主题 × 4 新键按 §5.2 取值，QSS 消费一律 objectName 选择器；② 迁移 `_MCP_STATUS_COLORS` 硬编码 hex 与徽章内联 HTML 到 token（D6 归属）；③ tool-line 拆分（名=`tool`、✓=`positive`、✗=`negative`、输出=`text`）；④ cards/diff/md_render 已对齐零改，勿动；⑤ 回归锚点：token 完整性（7 主题 × 全键）+ 暗/明/替代主题三档目检。

**#322（验证）**：① 消费 `docs/specs/semantic_roles.json` 写 token 完整性 + 对比度断言（§7 红线、§8 口径）；② 实测清单：TUI user-vs-tool 区分度（D1）、三压缩主题（D3）、light 深档（§7）、单色/低色深终端符号自足性（§6）；③ 语义一致性走查：同一状态在 TUI/GUI 的符号+文字+色三件套是否同义。