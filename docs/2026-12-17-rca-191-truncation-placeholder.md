# RCA：deepagents 压缩截断占位符重提交覆盖长文件（#191 母票 / #192 取证票 / #193 护栏票）

- 日期：2026-12-17
- 母票：#191（长文件被 43 字节占位符静默覆盖）；双票映射：**#192** = 确定性复现 + 参数流转取证（本文档）；**#193** = 最终工具执行边界最小护栏（`src/truncation_guard.py` + 接线 + 测试 `tests/test_truncation_guard.py`）
- 本 PR 不改生产代码事故面：RCA 部分零生产改动；护栏部分是 #193 的最小修复

## 1. 事故数字归因（43 字节边界）

上游 deepagents `SummarizationMiddleware`（本仓已装版本 `middleware/summarization.py`）压缩旧
工具调用时的截断规则（上游 L610/L615/L935 核实）：

- 触发：`truncate_args_settings` 到达 trigger 后，旧消息里的工具调用长参数被截断；
- 规则：`truncated_args[key] = value[:20] + self._truncation_text`（L935）；
- 默认 marker：`_truncation_text = "...(argument truncated)"`（L610，23 字符，无前置空格）；
  上游 doc 示例还出现过 `"truncation_text": "...(truncated)"`（14 字符）形态，护栏双 marker 覆盖。

因此 43 字节 = 20 字符原文前缀 + 23 字符 marker。本事故样例前缀为
`# -*- coding: utf-8 `（20 字符、含末位空格，全 ASCII），
故 **UTF-8 字节数 == 字符数 == 43**（UTF-8 字节与字符分开记录：全 ASCII 场景两者相等，
非 ASCII 原文场景两者会不同——护栏只按字符长度 ≤24 容忍前缀，与字节数解耦）。
43 字节占位符随后作为"原文"被模型在压缩后轮次重提交给 `write_file`，
7168 字节长文件被静默覆盖（覆盖后文件恰为 43 字节，与事故观察值吻合）。

## 2. 机制链（确定性复现，tests/test_truncation_guard.py A 组）

复现纪律：Fake Model（`ResendFakeModel`）+ 临时磁盘 backend（`_FakeDiskBackend`，
`tests/.tmp_truncation_guard/<uuid8>` os.makedirs 自建目录并 teardown rmtree，禁用 tmp_path/mkdtemp）。

| 用例 | 阶段 | 内容 | 字符长 | UTF-8 字节 | SHA256 | 结果 |
|---|---|---|---|---|---|---|
| A3 | 基线：原始长内容完整写入 | `LONG_CONTENT`（7168） | 7168 | 7168 | 现算 `LONG_SHA` | 正常 |
| A2 | 压缩后仍返回完整参数 | `LONG_CONTENT`（7168） | 7168 | 7168 | = `LONG_SHA` | 正常（对照，无损坏） |
| A1 | 压缩后模型重发占位符 | `PLACEHOLDER`（43） | 43 | 43 | 现算 `PH_SHA` | **损坏**：7168→43 字节静默覆盖 |

`PLACEHOLDER = LONG_CONTENT[:20] + "...(argument truncated)"`（= 事故数字 43）。
A1 证明：占位符重提交路径**无任何现有护栏拦截**，backend 直接返回成功串
（`written 43 chars`），既有文件被静默覆盖——即 #192 的"最小失败测试"（#193 红测），
本 PR 实现护栏后 A1 组测试通过"无护栏裸 backend 损坏 / 有护栏拦截"双形态钉死机制。

参数流转证据关联（A4）：按 `thread_id` / `checkpoint_id` / `tool_call_id` 三键关联
"原始写入 → 压缩后占位符重发 → 恢复后完整重发"三段，逐段记录长度 + SHA256。
**注意：A4 的 thread_id/checkpoint_id/tool_call_id 是合成关联键（非真实事故会话）**，
用于钉死参数流转形态，不构成对原事故的溯源。

## 3. 归因限制（照 #192 票写死）

- **原事故数据不可得**：原 checkpoint、原文件内容、原 SHA 不可考，上表 SHA 全部由
  本 PR 测试常量现算（`hashlib.sha256`），不抄旧值；
- **不以 marker 出现时间 / proxy 日志零命中冒充因果**：本 RCA 的因果链只建立在
  上游截断规则（L935）+ A1/A2/A3 确定性对照之上；
- **不假设 85% 压缩阈值必然达到**：触发条件（`truncate_args_settings` trigger 命中）
  是事故必要条件之一，但未逐条核实原会话 token 水位，机制复现 ≠ 历史事故复现；
- **不上传原文/凭据/私人会话**：本文档只含合成常量与上游源码行号。

## 4. 实际 middleware 栈核实（#192 要求：主/子代理来源核实）

接线位置语义 = **列表越靠前越外层**；护栏必须是最终工具执行边界（最内层之一，
且在熔断器之后，避免被 DoomLoop 等上游熔断器抢先吞掉拦截语义）：

| 栈 | 文件 | 护栏位置 |
|---|---|---|
| 主代理 | `src/agent.py` L713-715 | DoomLoopMiddleware 之后 `middleware.append(TruncationGuardMiddleware())` |
| researcher 子代理 | `src/subagents.py` L23/L85 | `mw` 列表 `_SANITIZE` 之后（Stagnation/NoProgress/DoomLoop 等效熔断之后） |
| knowledge_keeper 子代理 | `src/subagents.py` L149 | `middlewares.append(_TRUNCATION_GUARD)`（`_SANITIZE` 之后） |
| 配置自定义子代理 | `src/config_agents.py` L24/L35/L56 | `_base_middleware` / `_guarded_middleware` 均殿后 append |

`SanitizeHistoryMiddleware` 在子代理同栈存在（400 自愈地板不受本 PR 影响，
`tests/test_plugin_security.py` L281 `any(...)` 断言钉住）。
**YOLO 不绕过**：`yolo_on/off/active`（`src/permissions.py` 纯状态函数）的短路发生在
permissions 层（审批/deny 判定），与本护栏在 middleware 链中独立运行，无共享开关
（`tests/test_truncation_guard.py` D 组验证 YOLO 开/关均不绕过）。

## 5. 修复映射（#193）

- `src/truncation_guard.py`：`TruncationGuardMiddleware(GuardMiddleware)`（复用 `src/guard.py`
  的 GuardMiddleware 模式，不复制文件工具）+ `_is_truncated_placeholder`：
  marker 双形态**末尾锚定** + 前缀 ≤24 字符（容忍上游 `value[:20]` 的少量漂移）。
- 拦截面：`write_file`（含 alias `write`）的 `content`；`edit_file`（含 alias `edit`）的
  `old_string` / `new_string`。
- 拒绝发生在**写入前**（GuardMiddleware 执行边界 pre-check），返回 error ToolMessage
  （`[truncation-guard]` 前缀），不冒充成功、不产生新文件、不改既有文件长度/SHA
  （E 组验证）；恢复指引 4 条（读当前磁盘现状 / 从压缩前 checkpoint 或源文件取完整原文 /
  拿到完整内容再写 / **合法含同串的显式确认机制**：marker 是末尾锚定形态判定，
  合法长文本内含该串但非"前缀 ≤24 + marker 结尾"形态则放行；确为有意短内容时追加
  任意字符或重建全文后重提即可确认——字符串匹配只作本特定事故护栏，不声称普遍验证模型意图）。
- 正常内容全部可写：长文本 / 短文本 / Unicode / 多行 / 合法含同字符串（B 组放行族）。
- 覆盖主/子代理、sync/async（wrap + awrap）、HITL 编辑参数后的最终入参（C/F/G 组）。

## 6. 测试与门禁

- `tests/test_truncation_guard.py`：21 用例（A×4 / B×10 / C×1 / D×1 / E×1 / F×1 / G×3）。
- 目标套件：`test_truncation_guard` + `test_plugin_security` + `test_config_agents` +
  `test_subagents` 全绿（存量 `test_config_agents::test_build_agent_appends_config_subagents`
  的 tmp_path WinError 5 setup error 属本机噪声族，非本 PR 引入）。
- 预存失败声明（不计入本 PR 责）：test_config×3、test_rag native 崩溃（exit 139）、
  本机 pytest base temp WinError 5 setup。
