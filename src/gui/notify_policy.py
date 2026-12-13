"""gui 任务完成通知策略（gui bgnotify，纯 stdlib 无 Qt）。

jarvis.json 的 notifications 段 → NotificationPolicy（sound/voice/email 开关 +
email_cfg）；TaskDoneEvent 是事件载荷（会话回合 / 定时任务，含后台项目）；
TaskNotifier.fire 逐通道调用 hooks，返回每通道状态字符串（绝不外抛）。
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class TaskDoneEvent:
    """任务完成事件（worker/scheduler 线程构造，经 UiBridge 信号到主线程）。"""

    kind: str = "chat"  # "chat"（会话回合）/ "scheduled"（定时任务）
    root: str = ""  # 项目根（str；归一由消费端 normalize_root_key）
    thread_id: str = ""  # 会话 tid 或 "sched-<task_id>"
    ok: bool = True
    detail: str = ""  # 结果/错误文件路径等补充信息
    status: str = ""  # 工单 10：ok/failed/pending/skipped；空=按 ok 回落旧文案（向后兼容）
    title: str = ""  # 缺省按 kind+ok 生成

    def __post_init__(self) -> None:
        if not self.title:
            self.title = self._default_title()

    def _default_title(self) -> str:
        ok_word = "完成" if self.ok else "失败"
        if self.kind == "scheduled":
            task_id = (
                self.thread_id[6:] if self.thread_id.startswith("sched-") else self.thread_id
            )
            if self.status == "pending":
                return f"定时任务 {task_id} 等待审批（pending）"
            if self.status == "skipped":
                return f"定时任务 {task_id} 已跳过"
            return f"定时任务 {task_id} {ok_word}"
        return f"会话回合{ok_word}"

@dataclass
class ApprovalEvent:
    """审批音事件（#81）：HITL 审批 UI 展示时由主线程构造；sound-only 快速路径。"""

    thread_id: str = ""


@dataclass
class NotificationPolicy:
    """notifications 段解析产物（全缺省：仅提示音开）。"""

    sound: bool = True
    voice: bool = False
    email: bool = False
    email_cfg: dict = field(default_factory=dict)
    # #81: 完成音/审批音 wav 路径（缺省 "" = 系统 MessageBeep）+ 播放次数（夹取 0-10）
    completion_sound_path: str = ""
    fallback_sound_path: str = ""
    play_count: int = 1

    @classmethod
    def from_config(cls, raw) -> "NotificationPolicy":
        """jarvis.json notifications 段（非 dict → 全缺省；email_cfg 非 dict → {}）。"""
        if not isinstance(raw, dict):
            return cls()
        email_cfg = raw.get("email_cfg", {})
        if not isinstance(email_cfg, dict):
            email_cfg = {}
        return cls(
            sound=bool(raw.get("sound", True)),
            voice=bool(raw.get("voice", False)),
            email=bool(raw.get("email", False)),
            email_cfg=email_cfg,
            completion_sound_path=str(raw.get("completionSoundPath") or ""),
            fallback_sound_path=str(raw.get("fallbackSoundPath") or ""),
            play_count=_coerce_play_count(raw.get("playCount")),
        )


def _coerce_play_count(raw) -> int:
    """playCount 缺省 1；int（非 bool）夹取 0-10；其余类型回落 1。"""
    if isinstance(raw, int) and not isinstance(raw, bool):
        return max(0, min(raw, 10))
    return 1


def policy_log_line(policy: "NotificationPolicy") -> str:
    """#97：通知两路径一行启动日志（防静默错配：空路径→系统 beep，缺失文件→静默回落 beep）。"""
    import os

    def _describe(label: str, path: str) -> str:
        if not path:
            return f"{label}=(空 → 系统 beep)"
        if not os.path.isfile(path):
            return f"{label}={path}（文件缺失 → 回落系统 beep）"
        return f"{label}={path}"

    return (
        "[notify-policy] "
        + _describe("完成音", policy.completion_sound_path)
        + "; "
        + _describe("审批音", policy.fallback_sound_path)
    )


# 工单 10：状态词映射；status 空时回落旧文案
STATUS_ZH = {"ok": "成功", "failed": "失败", "pending": "等待审批", "skipped": "已跳过"}


def voice_text(ev: TaskDoneEvent) -> str:
    """语音播报文本 = 标题（＋detail 非空时「，详情：…」）。"""
    text = ev.title or "任务完成"
    if ev.detail:
        text = f"{text}，详情：{ev.detail}"
    return text


def email_subject(ev: TaskDoneEvent) -> str:
    """邮件主题：[JARVIS] 标题（＋项目根，非空时）。"""
    subject = f"[JARVIS] {ev.title or '任务完成'}"
    if ev.root:
        subject = f"{subject}（{ev.root}）"
    return subject


def email_content(ev: TaskDoneEvent) -> str:
    """邮件正文（多行纯文本）。"""
    task_id = (
        ev.thread_id[6:] if ev.thread_id.startswith("sched-") else ev.thread_id
    )
    lines = [
        f"标题：{ev.title or '任务完成'}",
        f"项目：{ev.root or '-'}",
        f"会话/任务：{task_id}" if ev.kind == "scheduled" else f"会话：{ev.thread_id or '-'}",
        f"结果文件：{ev.detail}" if ev.detail else "结果：-（无补充信息）",
        f"状态：{STATUS_ZH[ev.status] if ev.status in STATUS_ZH else ('成功' if ev.ok else '失败')}",
    ]
    return "\n".join(lines)


class TaskNotifier:
    """按策略逐通道触发 hooks（sound/voice/email），返回 {通道: 状态}。

    hooks 缺省 = make_hooks()（平台通道；非 Windows 返回 skipped 状态串）。
    通道级异常绝不外抛——通知失败不影响任务本身。
    """

    def __init__(self, hooks: "dict | None" = None, policy: "NotificationPolicy | None" = None) -> None:
        if hooks is None:
            from src.gui.notify_channels import make_hooks

            hooks = make_hooks()
        self.hooks = hooks
        self.policy = policy

    def fire(self, ev: TaskDoneEvent) -> "dict[str, str]":
        pol = self.policy or NotificationPolicy()
        if isinstance(ev, ApprovalEvent):  # #81 审批音：sound-only 快速路径（不走 voice/email）
            if not pol.sound:
                return {"sound": "disabled"}
            return {"sound": self._invoke("sound", (pol.fallback_sound_path, pol.play_count))}
        result: dict[str, str] = {}
        if not pol.sound:
            result["sound"] = "disabled"
        else:
            result["sound"] = self._invoke("sound", (pol.completion_sound_path, pol.play_count))
        if not pol.voice:
            result["voice"] = "disabled"
        else:
            result["voice"] = self._invoke("voice", (voice_text(ev),))
        if not pol.email:
            result["email"] = "disabled"
        else:
            to = str(pol.email_cfg.get("to", "") or "")
            if not to:
                result["email"] = "skipped:no-recipient"
            else:
                result["email"] = self._invoke("email", (to, email_subject(ev), email_content(ev)))
        return result

    def _invoke(self, name: str, args: tuple) -> str:
        fn = self.hooks.get(name)
        if fn is None:
            return "error:missing-hook"
        try:
            r = fn(*args)
            return r if isinstance(r, str) else "ok"
        except Exception as exc:  # noqa: BLE001 — 通道失败只记录状态串
            return f"error:{exc}"
