# #337 审计清单：AI 回复 Markdown 内容元素 现状 → 决策 → 理由

## 审计方法

1. **rich 15.0.0 源码穷举**：`rich/markdown.py` 渲染路径（Heading/CodeBlock/BlockQuote/HorizontalRule/TableElement/ListItem/Link）+ `rich/default_styles.py` 键表 + `rich/theme.py` ThemeStack 解析链。
2. **机制关键发现**（本审计的前提，源码+实测双证）：`Theme(inherit=True)` 以 `DEFAULT_STYLES` 为底座、**按键覆盖**——未被 `JARVIS_MARKDOWN_THEME` 覆盖的键回落 rich 内置默认。rich 内置默认实测值：`item.bullet`=bold 无色、`item.number`=cyan 无 bold、`table.border`=cyan、`table.header`=cyan+bold=False、h1–h6=属性梯度（bold+underline → magenta+underline → magenta+bold → magenta+italic → italic → dim）。**#305 的 `"markdown.table.header": "bold"` 实际剥掉了 rich 默认的 cyan 色相**（比 rich 默认更弱）。
3. **单元级实测**：`Console(theme=JARVIS_MARKDOWN_THEME, color_system="truecolor")` 渲染代表性样例 → segment 样式转储（`segments-before.txt` / `segments-after.txt`，before=origin/main 基线主题经 `git show` 提取）。
4. **compositor strips 级**：最小 App + 单点 push（`tests/test_tui_markdown_theme.py` 同款链路）→ `render_strips` segment 断言（新增 `tests/test_tui_content_hierarchy.py::test_new_keys_reach_compositor_strips`）。
5. **offscreen SVG 截图**：Textual pilot + `export_screenshot()`，flexoki（用户当前主题）+ tokyo-night × before/after（`screenshots/`，元素映射 `screenshots/element-color-map.md`）。

## 逐元素审计与决策

| 元素 | rich 键 | before（实测） | after | 决策 | 理由 |
|---|---|---|---|---|---|
| h1 标题 | `markdown.h1` | bold bright_magenta | 不变 | **保留** | 用户确认标题可见（#334 反馈原文）；#305 现状冻结 |
| h2 标题 | `markdown.h2` | bold magenta | 不变 | **保留** | 同上 |
| h3 标题 | `markdown.h3` | bold cyan | 不变 | **保留** | 青族层级锚点（最强档） |
| h4 标题 | `markdown.h4` | bold cyan（与 h3 完全同档，无区分） | cyan | **实现** | 字重梯度第 1 档；终端无法变字号，bold→常规是层级通道 |
| h5 标题 | `markdown.h5` | bold cyan（同上） | dim cyan | **实现** | 梯度第 2 档；与 rich 内置默认「逐级减弱」思路同构（h4 italic→h5 常规→h6 dim） |
| h6 标题 | `markdown.h6` | bold cyan（同上） | dim | **实现** | 梯度末端；rich 内置默认 h6 即 dim |
| 无序列表符号 | `markdown.item.bullet` | bold 无色（继承 rich 默认）——用户「看不太出来」的主诉对象之一 | bold cyan | **实现** | 单通道（仅字重）→ 双通道（字重+色相）；结构青族成员，与 h3/链接同族、靠字形+位置结构性区分 |
| 有序列表编号 | `markdown.item.number` | cyan 无 bold（继承 rich 默认） | bold cyan | **实现** | 与 bullet 统一「结构青族」；rich 默认已有色相，补 bold 对齐双通道 |
| 加粗强调 | `markdown.strong`（rich 默认 bold） | bold | 不变 | **保留（无可改键位）** | 内容强调非结构色；rich 无 per-instance 主题键；bold 字重本身可感知 |
| 斜体强调 | `markdown.em`（rich 默认 italic） | italic | 不变 | **保留** | 同上；CJK 假斜体感知弱，不叠加色相 |
| 行内代码 | `markdown.code` | bold bright_yellow on grey15 chip | 不变 | **保留** | #305 D2 已钉死验收；黄族 chip 与青族标题/链接天然分层 |
| 代码块 | `markdown.code_block` | monokai pygments 全彩 + padding 面板 | 不变 | **否决** | 实测该键不影响可见输出（`CodeBlock.__rich_console__` 直接 yield `Syntax`，pygments 独立渲染）；与行内代码 chip 已是最大区分度（全彩面板 vs 单色 chip） |
| 表格表头 | `markdown.table.header` | bold 无色（#305 D3 剥掉了 rich 默认 cyan） | bold cyan | **实现** | 恢复 rich 默认 cyan 并补 bold（强于 rich 默认）；与既有 cyan 边框同族成「表格结构身份」 |
| 表格边框 | `markdown.table.border` | cyan（rich 默认，隐式继承） | cyan（显式声明） | **实现（显式化）** | 行为零变化；显式声明防上游默认漂移（先例：opencode #63869 硬编码色事故） |
| 表格正文单元格 | —（无键） | 默认前景 | 不变 | **保留** | 实测零串染（segment style=None）；**底色=用户敏感项，不实施**（见待拍板段） |
| 引用 | `markdown.block_quote` | dim italic + ▌ 结构条（rich 15 同键施于条与文本） | 不变 | **保留** | 已双通道（▌ 结构条 + dim italic 文本）；▌ 条独立上色需渲染对象层改 BlockQuote（违反最小增强原则，不值） |
| 分隔线 | `markdown.hr` | dim | 不变 | **保留** | chrome 元素有意弱化为背景；rich 默认即 dim |
| kbd | `markdown.kbd` | bold green | 不变 | **保留** | #305 现状 |
| 段落/项容器 | `markdown.paragraph` / `markdown.item` | 默认（Style()） | 不变 | **保留** | #305 决策：整段/整项上色过重 |
| 角色色（user/agent/tool ▌/标题/工具名） | — | 冻结 | 不变 | **红线不动** | 本 issue 范围红线 |

## 先例检索结论（AGENTS.md 强制要求）

1. **rich 官方文档「Customizing Defaults」**：`Theme` 继承 `DEFAULT_STYLES`、同名键直接替换——本方案全部在官方支持机制内，无 hack。
2. **rich 内置默认即范式**：h1–h6 属性梯度、bullet=bold、number=cyan、table.border/header=cyan——本增强与上游设计意图一脉相承，非发明；#337 实质是「把 #305 覆盖时意外削弱的 rich 默认补回来 + 按用户反馈加强」。
3. **opencode TUI**（`packages/tui/src/theme/system.ts`）：`markdownHeading`/`markdownLink`/`markdownCode`/`markdownListItem`/`markdownListEnumeration` 均为独立主题 token——列表标记着色的业界常态。
4. **opencode issue #15141**（已关闭）：「H1–H6 headings have no visual hierarchy」为真实用户 bug，修复方向=逐级差异化（Glamour 默认 h1 底色/h6 去 bold 梯度）——支持 h3–h6 梯度方案。
5. **opencode issue #63869 + PR #64009**：表格网格线硬编码 `#888888` 不随主题=bug，修复=接入主题 token——支持 `table.border` 显式声明。
6. **opencode issue #61221 / PR #66459 + Realmagnum 桌面主题插件**：TUI 的 per-element 着色（bullets/编号/标题各用色）被当作参照行为，桌面端在追 TUI parity——「列表标记着色」是用户期待方向。
7. **渲染对象层（Markdown 子类 render 覆写 / #331 Text.append 通道）**：本次**未启用**——markdown.* 键覆盖全部增强点，改动面=纯主题数据（`JARVIS_MARKDOWN_THEME` 字典），`render_markdown` 签名与全部消费点零改动。

## 否决 / 待拍板清单

| 项 | 结论 | 理由 |
|---|---|---|
| **表格表头底色** | **待拍板（建议维持不实施）** | 用户已表态「只是观察不用动」；评估：bold cyan 表头 + cyan 边框已形成完整表格结构身份，底色边际收益低；且规范 §3 surface 行「禁在大面积表面铺语义色」有冲突风险。若用户拍板要加，实现路径=独立 PR（`markdown.table.header` 加 `on greyXX` 或渲染对象层 Table 样式） |
| h4 用 italic 中间档（rich 内置做法） | 否决 | CJK 假斜体（合成 oblique）在 Windows Terminal 观感差，本用户中文为主 |
| 引用 ▌ 条独立上色 | 否决 | 需渲染对象层改 `BlockQuote.__rich_console__`（rich 15 单键同施条与文本）；现有 ▌ 条 + dim italic 双通道已可感知，收益不抵风险 |
| 加粗文本上色（`markdown.strong`） | 否决 | 内容强调非结构色；色相预算已被结构青族/品红族/黄族 chip 占用，再上色稀释层级信号 |
| 代码块 `markdown.code_block` 键 | 否决 | 实测无效键（Syntax 独立渲染）；monokai 全彩面板与行内 chip 已是最大区分 |
| h1/h2 再调整 | 否决 | 用户确认可见；冻结 |

## 已知环境项（非阻塞，记录）

- kit 检查器（`.engineering-kit/python-style`）报 9 项预存 C901 基线债务（全在 `src/gui/`，本期范围外）；`scripts/lint_gate.py` 对照基线判定**无新增违规**（exit 0）。本分支两文件纯 `ruff check` 全绿。
- offscreen SVG 导出的 ANSI-16 标准色经固定基色板映射（flexoki/tokyo-night 的 cyan/magenta 等 hex 相同，仅默认前景/dim 混合随主题变）；真实终端按用户终端调色板渲染命名色。元素级样式类证据（哪个元素获得哪个 bold/色相类）在两主题下均有效。
