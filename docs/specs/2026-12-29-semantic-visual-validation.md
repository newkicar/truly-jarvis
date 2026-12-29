# 语义视觉跨主题验证报告（#322）

日期：2026-12-29 ｜ 规范：`docs/specs/2026-12-29-semantic-visual-system.md`（#321）
契约：`docs/specs/semantic_roles.json`（#321 快照，当时**值不改**；#333 起契约面 3 值已同步实现，见 §4）｜ 断言：`tests/test_semantic_validation.py`（173 测）
截图（不入库）：`.scratch/issue-322-shots/semantic-states-{dark,light,dracula}.png`

## 1. 状态清单 × 验证方法

| 状态 | TUI 锚点 | GUI 锚点 | 验证方法 |
|---|---|---|---|
| 用户消息 | `user_message_markup`（▌你 cyan） | `bub-user` 气泡（user_bg 底 + text） | markup 断言 + no_color 自足 + 截图 |
| 代理消息 | `ai_message_header_markup`（▌JARVIS blue + [Act]/[Plan]） | `mode_badge`（[Act]=agent / [Plan]=warning） | 既有 span 测 + 徽章测 + 截图 |
| 工具调用行 | `format_tool_call`（✓green / 名 bright_cyan / args 默认） | `tool-line`（✓positive / 名 tool） | #319 span 测 + **7 主题重着色测** + 截图 |
| 工具详情/输出 | `tool_detail_block` 分层 | `_detail_html`（text/muted 分级） | 既有分层测 + 截图（折叠态） |
| 运行中 | spinner `⋯`（**yellow，本次修订**） | `badge-running`（warning） | spinner 回归测 + `_BADGE_STATES` 断言 |
| 成功 | ✓ green | ✓/● positive | span 测 + MCP 行测 + 7 主题 |
| 警告/审批 | [Plan] yellow / ⚠ | [Plan]/[PROXY] warning | 徽章测 + §4.1-1 语法扫描 |
| 错误 | ✗ red | ✗ negative | span 测 + 截图 |
| todo 四态 | ○ ◐ ●(+strike) ✗ | todo 面板（state.todos） | no_color 降级测 + 既有格式测 |
| 路径 | `path_markup` magenta | `perm_path` magenta | 既有测 + §4.2 受控提取点约束 |
| 代码 | `bold bright_yellow on grey15` chip | deep 底 + 等宽（D5 不加色相） | JSON tui_style 语法测 + 既有 markdown 主题测 |
| muted | dim（chrome 专用，范围收窄） | muted/faint token | 对比度地板测（≥3:1）+ 分层测 |

## 2. 对比度结果（WCAG，纯 stdlib 计算；红线：文字 ≥4.5、组件 ≥3.0）

on ground 对比度（括注 = 表面栈最小值；全部 7 主题 × 全表面矩阵由测试逐对断言）：

| 角色 | dark | light | tokyo | nord | gruvbox | dracula | catppuccin |
|---|---|---|---|---|---|---|---|
| text | 15.87 | 16.34 | 10.59 | 9.25 | 11.96 | 13.36 | 11.34 |
| positive | 8.78 | 4.93 | 9.36 | 7.57 | 5.29 | 10.38 | 11.03 |
| negative | 5.46 | 5.43 | 6.46 | **3.05**※ | 4.77 | 4.53 | 7.08 |
| warning | 9.32 | 6.66 | 8.55 | 5.66 | 6.61 | 8.36 | 9.27 |
| agent | 8.35 | 5.06 | 6.79 | 4.64 | 7.12 | 5.90 | 7.79 |
| user | 9.23 | 5.03 | 9.96 | 6.24 | 6.09 | 10.29 | 10.54 |
| tool | 8.87 | 5.14 | 10.26 | 5.99 | 7.79 | **12.74** | 11.01 |
| path | 7.14 | 6.11 | 7.39 | 5.19 | 5.98 | 5.97 | 8.07 |
| muted / faint | 9.38/5.98 | 6.03/5.00 | 8.10/**3.34** | 5.73/3.46 | 9.58/3.37 | 6.35/**3.03** | 7.37/3.36 |

※ nord.negative = 登记例外（§4 裁决 e）。新 token 次级表面（surface/raised/user_bg）最小值
= nord.agent on raised 3.21 ≥ 3.0；text 全表面最小 = catppuccin raised 6.31 ≥ 4.5。
light 主题 4 新 token 深档全部 ≥5.03（§7 深档规律成立）。

## 3. 裁决记录

- **(a) dracula tool = 备选 `#f1fa8c`**（theme.py 已改；JSON 当时不改，**#333 已同步**，见 §4）。主选 `#6272a4` 对 ground
  仅 3.03:1（<4.5 文字红线）**且与 faint 同值**（身份冲突，互比 4.21:1）；备选对全表面通过
  （ground 12.74 / raised 8.19），与 warning `#ffb86c` Δhue 33.9°、ΔLum 0.323、互比 1.52 可区分；
  与 text 互比 1.05 但饱和度 0.44 vs 0.02（色相区分非亮度区分；工具名为短标签）。同值冲突消除。
- **(b) D1（user cyan vs tool bright_cyan）程序化取证**：cyan→ANSI-36、bright_cyan→ANSI-96
  （type-1 标准色，零降级差异；测试锁死）；结构锚（▌你 vs ✓/✗ name(args)）在 no_color 通道仍自足。
  **真机肉眼区分度留人工验收**（备选 B 在手：工具名=bold 默认前景）。gruvbox agent/user 互比 1.17
  记录为 D3 压缩主题既定妥协（身份靠结构）。
- **(c) diff 头路径 magenta（#319 遗留）= 记为后续**。`permission_preview` 经 `Static(markup=False)`
  通道（崩溃.txt 定案）渲染；给 diff 头路径上色需拆 header/body 或改渲染通道，非 trivial+safe；
  且 `Path:` 标签已 magenta（结构化字段），边际价值低。建议另开 issue。
- **(d) spinner `[warning]` → `[yellow]`（本次修订，规范例外声明作废记录）**。规范 §4.1-2 称
  `[warning]` 为「spinner_line 例外（Textual 通道）」；实测推翻：rich 15.0.0 `Style.parse('warning')`
  失败，Textual 8.2.8 在活跃 app 内同样 `ColorParseError`，两通道渲染期均**静默丢弃**（spinner 恒无彩）。
  改 `[yellow]`（§4.2 契约 warning=yellow；§4.1-1 合法成分；ANSI-33 实测产出）。规范文本不改（#321 文档），
  以本报告与测试 docstring 记录。
- **(e) nord.negative 登记例外（ground 3.05 ≥ 3.0 组件线）**：`#bf616a` 为 nord 官方唯一红
  （aurora red），提亮须自创色板外色值（违背「规范不自创色板」）；✗ 符号 + [YOLO] 文字自足。
  观察项：[YOLO] 徽章底 = raised，nord negative on raised 2.11 < 3.0——词面「YOLO」自足，色板约束记录。
- **(f) gruvbox negative → 官方 bright_red `#fb4934`**（3.00→4.77，色板内）；
  **tokyo-night faint → `#636c94`**（2.76→3.34，同色相提亮）；**gruvbox agent → `#7fb4b7`**、
  **nord path → `#c19cb9`**（同色相提亮，Δhue 0.5°/1.9°）。

## 4. JSON-vs-实现偏离登记（**已修订闭环，#333**）

历史记录（#322 当时）：登记簿唯一出处 = `tests/test_semantic_validation.py::TOKEN_DEVIATIONS`（双向核验：未登记偏离即红、
登记 stale 即红）；`test_gui_semantic_tokens.py::test_new_tokens_match_spec_values_verbatim` 同受该簿约束。
共 3 项：dracula.tool、gruvbox.agent、nord.path（理由见 §3(a)/(b) 与登记簿字符串）。
faint/negative 修订（§3(f)）不在 `gui_token_values` 4 token 内，不构成 JSON 偏离。

**#333 闭环**（契约「实现即真相」）：上述 3 值已直接同步进 `semantic_roles.json` `gui_token_values`——
dracula.tool `#6272a4`→`#f1fa8c`、gruvbox.agent `#458588`→`#7fb4b7`、nord.path `#b48ead`→`#c19cb9`
（JSON changelog 键有注记）；规范 §5.2 表同步。`TOKEN_DEVIATIONS` 登记簿**清空**（名字保留，
供 `test_gui_semantic_tokens.py` 兼容导入；空簿下其 verbatim 契约自动回归全等断言），
契约断言回归 roles[*] 逐字一致零偏离。JSON ↔ theme.py 7 主题双向核对零偏离（证据见
`.scratch/evidence-issue-333/`，不入库）。

## 5. 回归与测试

- 修订面：`src/gui/theme.py` 5 值 + `src/tui_format.py` spinner 样式（§3）。
- 新增 `tests/test_semantic_validation.py` **173 测**（JSON 契约 6 / 对比度矩阵 154 / GUI 7 主题重着色 7 /
  TUI 语法与降级 6）；既有 `test_new_tokens_match_spec_values_verbatim` 改为受登记簿约束。
- 目标套件 4 文件 **257 passed**（173 + 既有 84）；`ruff check .` 全过；`scripts/lint_gate.py` OK（基线 9 项 C901 无新增）。
- 已知环境项：PySide6 退出期 native abort（全绿摘要后 rc≠0）——基线套件同样复现，属既定容忍族，记录不追。

## 6. 截图结论（offscreen，不入库）

`.scratch/issue-322-shots/`：dark（青绿工具名/绿✓/红✗/蓝徽章）、light（深档青绿/绿/红于浅底，徽章深底）、
dracula（**修订后黄工具名**与红✗行、橙[Plan]徽章清晰可分）。offscreen 无 CJK 字体 → 汉字呈方框，
属字体限制非语义色问题；颜色/结构/徽章均已核验。

## 7. 遗留人工验收项

1. 真机终端 D1 区分度（cyan vs bright_cyan；备选 B 在手）。
2. 真机 ConPTY spinner yellow（修订后）与 [Plan]/[YOLO] 徽章色。
3. gruvbox agent/user 邻近（互比 1.17）真机肉眼复核（D3 妥协）。
4. nord [YOLO] 徽章 on raised（negative 2.11）真机复核（词面自足）。
5. diff 头路径上色 → 另开 issue（§3(c)）。
6. 非本 issue 范围（PR #326 遗留）：doctor.py hex 字典未迁移；`_detail_html` args/output 未 HTML escape。
