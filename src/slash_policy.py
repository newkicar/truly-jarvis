"""斜杠命令路由分类表（#301 D2）——「运行中提交某命令走哪条路」的单源。

纯数据 + 纯函数，零前端依赖（不 import textual / PySide6 / commands）。

三消费方（#301 施工图）：
- TUI 回合门排队集（src/tui.py _handle_user_message）：``tui == "gate"`` 入门排队，
  其余立即分发（原 tui.py 内联六命令集合已删）；
- GUI 无锁即时路径（src/gui/main_window.py _execute_slash，Issue #70）：
  ``classify(first).gui_immediate``（原 IMMEDIATE_SLASH frozenset 改为表派生导出）；
- GUI 运行中拒绝（ADR-0014 /compact）与 side 槽白名单（#120）：
  ``gui == "reject_running"`` / ``side == "allow"``。

有意分叉（编码不改）vs 已统一 vs 疑似漂移：
- 有意：/compact GUI 运行中拒绝 = ADR-0014；side 白名单 = #120；
  只读/内存开关 8 条即时 = Issue #70（GUI tid 收敛主线等前端细节不入表）；
  /goal GUI 即时 = #410（状态类子命令立即执行；create/edit/resume 的 kick
  分流——运行中 jump_in 注入 / 空闲 start_turn——留前端 _execute_slash）。
- 已统一（#316，#300 方案 A 拍板）：/replay /undo /use /compact /dream /model 六命令
  「回合中排队、回合结束后执行」（TUI 独立回合队列重投 / GUI lock_wait 观察对齐）。
- 疑似漂移（#300 决策范围外，另票跟进）：/approve-for-me（TUI 立即分发 vs GUI 锁等待；
  且不在 SLASH_COMMANDS 补全表——顺带记录）。

明确不入表的维度（留前端，表只管「路由」一维）：GUI 对话框特判（/help 对话框、
/doctor 自检对话框）、/goal 后置处理（status/kick）、/side close 参数级判定、
TUI /exit /copy 特判、GUI mode 族 tid 收敛主线（main_window.py Issue #8）。
"""
from __future__ import annotations

from dataclasses import dataclass

# ---- 路由取值（三维度）----
TUI_GATE = "gate"  # TUI 回合门排队（收尾期入 FIFO，门释放后重投）
TUI_IMMEDIATE = "immediate"  # 不入 TUI 回合门，立即分发（未知命令在分发层照旧报「未知命令」）
GUI_IMMEDIATE = "immediate"  # GUI 无锁即时路径（Issue #70）
GUI_LOCK_WAIT = "lock_wait"  # GUI per-tid 回合锁等待（Issue #71「已排队」chip）
GUI_REJECT_RUNNING = "reject_running"  # GUI 运行中直接拒绝（ADR-0014）
SIDE_ALLOW = "allow"  # side 槽白名单放行（#120）；None = 拒绝+指引（#120 默认）

# 默认 side 拒绝指引（#120 文案归前端渲染，此处只留默认常量）
SIDE_DEFAULT_REJECT_NOTE = "该命令在侧边会话不可用…先 /side close 回主线"

@dataclass(frozen=True)
class SlashPolicy:
    """单命令的三前端路由判定 + 理由注记。"""

    tui: str  # "gate" | "immediate"
    gui: str  # "immediate" | "lock_wait" | "reject_running"
    side: str | None  # "allow" | None（None = 拒绝+指引，#120 默认）
    note: str  # 理由/ADR 引用；已统一行标「已统一（#300 方案 A）」、疑似漂移行标「疑似漂移」（#316）

    @property
    def gui_immediate(self) -> bool:
        """= gui == "immediate"，即 Issue #70 无锁即时路径成员判定。"""
        return self.gui == GUI_IMMEDIATE


# 未知命令兜底：TUI 不入门立即分发（旧内联集行为）；GUI 走取锁路径（旧
# IMMEDIATE_SLASH 外行为）；side 拒绝（#120 白名单外默认）。
UNKNOWN_DEFAULT = SlashPolicy(
    tui=TUI_IMMEDIATE,
    gui=GUI_LOCK_WAIT,
    side=None,
    note="未知命令兜底：分发层照旧报「未知命令」（路由值仅兜底）",
)

# 已统一注记（#316，#300 方案 A 拍板：回合中排队、回合结束后执行；契约测试防漂移）
_UNIFIED_300 = "已统一（#300 方案 A）：回合中排队、回合结束后执行"

POLICY: dict[str, SlashPolicy] = {
    # ---- TUI 回合门排队组（转录自 tui.py 旧内联 gate 集；GUI 侧锁等待+chip）----
    "/replay": SlashPolicy(
        tui=TUI_GATE, gui=GUI_LOCK_WAIT, side=None,
        note=f"TUI 回合门排队；GUI 锁等待+chip——{_UNIFIED_300}",
    ),
    "/undo": SlashPolicy(
        tui=TUI_GATE, gui=GUI_LOCK_WAIT, side=None,
        note=f"TUI 回合门排队；GUI 锁等待+chip——{_UNIFIED_300}；side 有专属拒绝指引（#120）",
    ),
    "/redo": SlashPolicy(
        tui=TUI_GATE, gui=GUI_LOCK_WAIT, side=None,
        note="#361 与 /undo 同路由（TUI 回合门排队；GUI 锁等待+chip）——撤销族操作，回合中排队防交错",
    ),
    "/use": SlashPolicy(
        tui=TUI_GATE, gui=GUI_LOCK_WAIT, side=SIDE_ALLOW,
        note=f"TUI 回合门排队；GUI 锁等待+chip——{_UNIFIED_300}；side 放行 = #120 白名单",
    ),
    "/compact": SlashPolicy(
        tui=TUI_GATE, gui=GUI_REJECT_RUNNING, side=None,
        note=f"GUI 运行中拒绝 = ADR-0014 有意（压缩边界不确定）；TUI 排队——{_UNIFIED_300}",
    ),
    "/dream": SlashPolicy(
        tui=TUI_GATE, gui=GUI_LOCK_WAIT, side=None,
        note=f"TUI 回合门排队（梦境沉淀写记忆目录）；GUI 锁等待+chip——{_UNIFIED_300}",
    ),
    "/model": SlashPolicy(
        tui=TUI_GATE, gui=GUI_LOCK_WAIT, side=None,
        note=f"TUI 回合门排队（运行中切模型）；GUI 锁等待+chip——{_UNIFIED_300}",
    ),
    "/mode": SlashPolicy(
        tui=TUI_GATE, gui=GUI_LOCK_WAIT, side=None,
        note=f"TUI 回合门排队（运行中切模式，agent 重建）；GUI 锁等待+chip——{_UNIFIED_300}",
    ),
    # ---- GUI 无锁即时组（转录自 main_window.py 旧 IMMEDIATE_SLASH，Issue #70）----
    "/skills": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_IMMEDIATE, side=None,
        note="Issue #70 只读档（skill 目录扫描），两端一致",
    ),
    "/history": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_IMMEDIATE, side=None,
        note="Issue #70 只读档（checkpoint 边界点时间线），两端一致",
    ),
    "/snapshots": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_IMMEDIATE, side=None,
        note="Issue #70 只读档（git 快照清单），两端一致",
    ),
    "/sessions": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_IMMEDIATE, side=None,
        note="Issue #70 只读档（会话清单），两端一致",
    ),
    "/diff": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_IMMEDIATE, side=None,
        note="Issue #70 只读档（#110 快照基线 diff），两端一致",
    ),
    "/usage": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_IMMEDIATE, side=None,
        note="Issue #70 只读档（#109 内存 usage 聚合），两端一致",
    ),
    "/permissions": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_IMMEDIATE, side=None,
        note="#362 模式学习档：列已学模式/删除（permission_state 规则集读写 + jarvis.json 写回）；两端一致",
    ),
    "/yolo": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_IMMEDIATE, side=None,
        note="Issue #70 内存开关档（permission_state 单键写）；GUI tid 收敛主线（Issue #8）留前端",
    ),
    "/proxy": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_IMMEDIATE, side=None,
        note="Issue #70 内存开关档；GUI tid 收敛主线（Issue #8）留前端",
    ),
    # ---- 特殊：不在 SLASH_COMMANDS 补全表（#301 顺带记录；契约测试显式覆盖）----
    "/approve-for-me": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="TUI 立即分发 vs GUI 锁等待+tid 收敛主线——疑似漂移（#300 决策范围外，另票跟进）；且不在 SLASH_COMMANDS 补全表（记录）",
    ),
    # ---- 其余命令（逐条转录自现行代码：TUI 立即分发 / GUI 锁等待 / side #120 白名单）----
    "/help": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=SIDE_ALLOW,
        note="默认路由；side 放行 = #120 白名单；另有 GUI 对话框特判（前端）",
    ),
    "/doctor": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=SIDE_ALLOW,
        note="默认路由；side 放行 = #120 白名单；另有 GUI 自检对话框特判（前端）",
    ),
    "/exit": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="默认路由（TUI /exit 特判、GUI 关窗退出均前端）",
    ),
    "/plugins": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="默认路由（网络源 HITL 在分发层）",
    ),
    "/delete-session": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="默认路由（checkpoint 会话层操作）",
    ),
    "/new": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="默认路由（UI 清屏级操作）",
    ),
    "/resume": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="默认路由（checkpoint 读）",
    ),
    "/archive": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="默认路由（会话归档，默认需确认）",
    ),
    "/copy-session": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="默认路由（纯读取当前会话 ID）",
    ),
    "/copy": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="默认路由（TUI 剪贴板特判前端）",
    ),
    "/fork": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="默认路由（checkpoint 分叉，锁敏感）",
    ),
    "/snapshot": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="默认路由（git 写快照，锁敏感）",
    ),
    "/rollback": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="默认路由（git 回退+Inbox 还原，锁敏感）",
    ),
    "/reload-schedules": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="默认路由（调度热重载）",
    ),
    "/schedule": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="默认路由（自然语言建任务，预览→确认两段）",
    ),
    "/schedule-confirm": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="默认路由（/schedule 确认段）",
    ),
    "/schedule-cancel": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="默认路由（/schedule 取消段）",
    ),
    "/sched-pending": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="默认路由（待审批定时运行处置）",
    ),
    "/templates": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="默认路由（内置定时任务模板）",
    ),
    "/goal": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_IMMEDIATE, side=None,
        note="#410 即时化（对齐 TUI）：状态类子命令（status/pause/clear/budget/timeout）"
        "运行中立即执行不等回合锁，状态行/徽标当场刷新；create/edit/resume 状态即时写盘，"
        "kick 经 jump_in 通道注入（运行中 registry.push → 下次模型调用前 drain；空闲仍 "
        "start_turn 立即开跑），回合结束后由既有 after_turn 续跑链接上、不重复启动"
        "（分流细节留前端 _execute_slash，表只管路由一维）；side 专属拒绝指引（#120）",
    ),
    "/worktree": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="#377 worktree 隔离层：create/list/remove 纯本地 git+清单操作，默认路由（TUI 通用 immediate 路径零接线；GUI 走既有 lock_wait 分发）；side 禁用（side 只读语义不建工作区）",
    ),
    "/side": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="默认路由；/side close 参数级例外留前端（#120）；side 槽拒绝指引区分「已有侧边会话」（#120）",
    ),
    "/init": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="默认路由（项目 AGENTS.md 生成）",
    ),
    "/profiles": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="默认路由（Agent Profile 诊断）",
    ),
    "/proxy-log": SlashPolicy(
        tui=TUI_IMMEDIATE, gui=GUI_LOCK_WAIT, side=None,
        note="默认路由（代批查账，只读）",
    ),
}


def classify(cmd: str) -> SlashPolicy:
    """查命令路由；未知命令返回双端默认（分发层照旧报「未知命令」）。"""
    return POLICY.get(cmd) or UNKNOWN_DEFAULT
