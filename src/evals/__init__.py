"""Issue #188: JARVIS Agent 任务评估基线（deterministic harness，零密钥零网络）。

- fixtures: hermetic JARVIS_HOME/AGENTS_HOME + 哨兵 .env
- scripted_model: ScriptedEvalModel（确定性脚本模型）
- tasks: 6 类任务（代码修改/只读研究/权限拒绝/取消/工具失败恢复/并发隔离）
- runner: 统一驱动 + 指标采集（成功率/耗时/token/人工干预）
- report: JSON + Markdown 报告
- real_model: 真实模型模式（--real，fail-closed 哨兵拒绝）
"""