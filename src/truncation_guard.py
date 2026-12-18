"""文件执行边界截断占位符护栏（#193 / #192 事故；#246 确认机制；#251 收敛 + 身份边界）。

deepagents SummarizationMiddleware 压缩旧工具调用时把长参数截为
value[:20] + truncation_text（默认 "...(argument truncated)" /
" ...(truncated)"）。模型可能在后续轮次把这段截断副本当"原文"重发给
write_file / edit_file，导致已有长文件被 43 字节占位符静默覆盖（#193 事故）。

本守卫在最终工具执行边界拦截已知截断形态的重提交，返回 error ToolMessage
并附可行动恢复指引；拒绝发生在 backend 写入之前（不预写/不截断目标文件）。

2026-12-17 复核（#246）：检测器改「尾部附近」固定窗口（marker 前缀 ≤ 24 且
尾随 ≤ 16 字符），删旧文案「追加任意字符即可确认」；新增用户显式确认 API
confirm_truncation_write()（路径 + 内容 SHA256 精确匹配 + 30 分钟 TTL + 审计
JSONL，$JARVIS_HOME/memory/truncation_confirmations.jsonl）。

2026-12-18 #251 三层修复：
- A（立即止损）：固定窗口存在「前后拼接越窗即放行」的绕过（蜂群 A2 t02/t03/
  t04 RED 实证）。检测收敛为对已知 marker 集合做全文定位（内容中任何位置出现
  已知 marker 即判疑似截断），不再依赖 24/16 窗口数字，也不是扩大窗口。
  正常内容不含 marker、不受影响；确实有意包含 marker 的合法内容（测试夹具/
  文档引用）沿用独立用户确认途径 confirm_truncation_write()（可审计、可拒绝、
  30 分钟 TTL）。错误文案不要求用户/模型挪位、微调或改写 marker，也不承诺
  检测所有未知损坏。
- B（根因与恢复）：截断副本 = 原文前 20 字符 + marker。完整原文的可信来源 =
  压缩前的 LangGraph checkpoint（/replay 短 id）或用户提供的源文件；压缩后的
  模型上下文与 /conversation_history/ 归档只含截断副本（#195 实证 deepagents
  0.7.6 压缩副本可能进入归档），摘要≠原文，不得当原文重用；checkpoint 不可
  得时（delete_thread/GC）拒绝盲目重用并提示用户提供可信原文。上游 deepagents
  无通用 provenance 接口，属上游阻塞项（#195 已记录），本守卫不虚构「任意
  生成内容完整性可由字符串检测或 SHA256 证明」。
- C（确认身份边界）：审计记录绑定进程级 confirm_token（进程内惰性生成的
  uuid4；agent / subagents / config_agents 的无参 TruncationGuardMiddleware()
  实例共享同一模块级 token）。缺 token 或 token 不符的记录一律不命中
  （fail-closed）：模型侧直接写 JSONL（含 actor=user、精确路径/SHA/TTL）也
  无法伪造放行（#251 RED fixture 实证旧实现可被伪造记录骗过，现已修复）。
  跨进程记录（含未来用户 UI 确认入口——当前产品尚无该入口）不命中本进程
  token；同信任域调试器可读进程内存中的 token，本机制不宣称密码学隔离。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from pathlib import Path

from src.guard import GuardMiddleware
from src.tool_call import ToolCallView

# deepagents 截断 marker（与上游 SummarizationMiddleware 截断逻辑对齐；
# 顺序敏感：M1「...(argument truncated)」含 M2「...(truncated)」为子串，
# 先判 M1 保证命中报告更具体的 marker）
_TRUNCATION_MARKERS: tuple[str, ...] = (
    "...(argument truncated)",
    "...(truncated)",
)

_WRITE_TOOLS: frozenset[str] = frozenset({"write_file", "write"})
_EDIT_TOOLS: frozenset[str] = frozenset({"edit_file", "edit"})

# 显式确认审计记录（仅本进程用户侧记录可命中；模型无工具面可自造命中记录）
_CONFIRM_TTL_SECONDS: int = 30 * 60
_CONFIRM_FUTURE_SLACK_SECONDS: int = 5
_CONFIRMATIONS_SUBPATH: tuple[str, ...] = ("memory", "truncation_confirmations.jsonl")

# C 层身份边界（#251）：进程级确认令牌——本进程经 confirm_truncation_write()
# 写入的审计记录绑定该 token；缺 token 或 token 不符的记录不命中（fail-closed）。
_PROCESS_CONFIRM_TOKEN: str | None = None


def _process_confirm_token() -> str:
    """惰性生成进程级确认令牌（全进程一份；模块级而非实例级，
    agent / subagents / config_agents 的无参实例共享同一份）。"""
    global _PROCESS_CONFIRM_TOKEN
    if _PROCESS_CONFIRM_TOKEN is None:
        _PROCESS_CONFIRM_TOKEN = uuid.uuid4().hex
    return _PROCESS_CONFIRM_TOKEN


_ERROR_TEMPLATE = (
    "[truncation-guard] 拒绝写入：{tool} 参数 {field} 检测到疑似 deepagents 压缩占位符"
    "（已知截断 marker「{marker}」出现在该参数全文中）。"
    "这不是完整内容，直接写入会覆盖/损坏目标文件。\n"
    "注意：把 marker 挪位、在尾部追加空白/换行/标点/注释或任意字符、或其它微调改写，"
    "都不构成确认，仍会被拒绝；请勿改写 marker 试图绕过检测。\n"
    "恢复指引（按顺序）：\n"
    "  1. 用 read_file 读取磁盘上目标文件现状；\n"
    "  2. 优先从压缩前的 LangGraph checkpoint（/replay 短 id）或用户提供的源文件"
    "恢复完整原文；压缩后的模型上下文与 /conversation_history/ 归档中只有"
    "截断副本（摘要≠原文），不得当原文重用；\n"
    "  3. 无法恢复完整原文时（无 checkpoint / 已 GC）：不要盲目重用截断副本，"
    "请向用户索要可信原文来源；\n"
    "  4. 若该内容确为有意内容（合法引用/测试夹具/文档）：需用户显式调用 "
    "confirm_truncation_write(file_path, 该内容) 写入带进程确认令牌的审计记录"
    "（$JARVIS_HOME/memory/truncation_confirmations.jsonl，30 分钟有效）方可放行；"
    "模型自行生成/追加/伪造的任何记录都不会命中该确认。\n"
    "局限：本守卫只检测已知 marker，不承诺检测所有未知损坏。"
)


def _is_truncated_placeholder(value: str) -> str | None:
    """若 value 匹配已知截断占位形态，返回命中的 marker；否则 None。

    #251：全文定位——内容中任何位置出现已知 marker 即判疑似截断
    （固定窗口「前缀 ≤ 24 且 尾随 ≤ 16」存在前后拼接越窗即放行的绕过，
    已废弃）。不承诺检测未知损坏；有意含 marker 的合法内容经
    confirm_truncation_write() 独立用户确认途径放行。
    """
    if not isinstance(value, str) or not value:
        return None
    for marker in _TRUNCATION_MARKERS:
        if marker in value:
            return marker
    return None


def _resolve_jarvis_home(jarvis_home: str | os.PathLike | None) -> Path:
    """审计记录根目录：显参 > env JARVIS_HOME > ~/.jarvis（检查时解析）。"""
    if jarvis_home is not None:
        return Path(jarvis_home).expanduser()
    env = os.environ.get("JARVIS_HOME", "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / ".jarvis"


def confirm_truncation_write(
    file_path: str,
    content: str,
    jarvis_home: str | os.PathLike | None = None,
    now: float | None = None,
) -> dict:
    """用户显式确认「该内容确为有意内容」并写一条审计记录（actor=user）。

    追加 JSONL 到 $JARVIS_HOME/memory/truncation_confirmations.jsonl：
    字段 ts / actor / file_path / file_path_abspath / content_sha256 /
    content_len / confirm_token（C 层 #251：进程级确认令牌）。
    TTL 窗口内，护栏仅放行 (进程 confirm_token 匹配 + 路径匹配 + 内容
    SHA256 精确匹配) 的疑似占位写入。模型侧直接写 JSONL（含 actor=user、
    伪造 token）不会命中——缺 token 或 token 不符一律 fail-closed。
    """
    ts = time.time() if now is None else float(now)
    record = {
        "ts": ts,
        "actor": "user",
        "file_path": file_path,
        "file_path_abspath": os.path.abspath(file_path),
        "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "content_len": len(content),
        "confirm_token": _process_confirm_token(),
    }
    audit_path = _resolve_jarvis_home(jarvis_home).joinpath(*_CONFIRMATIONS_SUBPATH)
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    with open(audit_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


class TruncationGuardMiddleware(GuardMiddleware):
    """最终工具执行边界：拒绝 write_file / edit_file 的截断占位符重提交。

    覆盖主/子代理、sync/async 路径。Yolo / Proxy 审批层不绕过本守卫
    （本守卫在 middleware 链中独立运行，不依赖 permission_state）。

    疑似占位内容若命中本进程用户显式确认审计记录
    （confirm_truncation_write，进程 confirm_token + 路径 + 内容 SHA256
    精确匹配且未过 TTL）则放行——合法含 marker 文件经独立可审计的确认
    流程可写入；拒绝发生在 backend 写入之前。
    """

    def __init__(self, jarvis_home: str | os.PathLike | None = None) -> None:
        # None = 检查时解析 env JARVIS_HOME / ~/.jarvis（无参构造兼容既有接线）
        self.jarvis_home = jarvis_home

    def block(self, view: ToolCallView) -> str | None:
        tool = view.name
        if tool in _WRITE_TOOLS:
            return self._check_write(view)
        if tool in _EDIT_TOOLS:
            return self._check_edit(view)
        return None

    # ------------------------------------------------------------------

    def _check_write(self, view: ToolCallView) -> str | None:
        content = view.args.get("content", "")
        if not isinstance(content, str):
            return None
        marker = _is_truncated_placeholder(content)
        if marker is None:
            return None
        if self._confirmation_hit(view.args.get("file_path", ""), content):
            return None
        return _ERROR_TEMPLATE.format(
            tool=view.name,
            field="content",
            marker=marker,
        )

    def _check_edit(self, view: ToolCallView) -> str | None:
        for field in ("old_string", "new_string"):
            val = view.args.get(field, "")
            if not isinstance(val, str):
                continue
            marker = _is_truncated_placeholder(val)
            if marker is None:
                continue
            if self._confirmation_hit(view.args.get("file_path", ""), val):
                continue
            return _ERROR_TEMPLATE.format(
                tool=view.name,
                field=field,
                marker=marker,
            )
        return None

    def _confirmation_hit(self, file_path: str, value: str) -> bool:
        """查审计记录：进程 confirm_token + 路径匹配（原串或 abspath）
        + 内容 SHA256 精确 + TTL 未过期；缺 token / token 不符一律不命中。"""
        if not isinstance(file_path, str) or not file_path:
            return False
        audit_path = _resolve_jarvis_home(self.jarvis_home).joinpath(*_CONFIRMATIONS_SUBPATH)
        try:
            lines = audit_path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            return False
        sha = hashlib.sha256(value.encode("utf-8")).hexdigest()
        req_abs = os.path.abspath(file_path)
        now = time.time()
        token = _process_confirm_token()
        for line in lines:
            rec = _parse_confirmation_record(line)
            if rec is None:
                continue
            if rec.get("confirm_token") != token:
                continue
            if rec.get("content_sha256") != sha:
                continue
            if not _confirmation_ts_fresh(rec.get("ts"), now):
                continue
            if rec.get("file_path") == file_path or rec.get("file_path_abspath") == req_abs:
                return True
        return False


def _parse_confirmation_record(line: str):
    """解析一行审计记录；仅接受 actor==user 的 JSON 对象，其余返回 None。

    注意：JSONL 行可被任意能写该文件的进程追加（含模型侧 shell/file 工具）；
    身份边界由 _confirmation_hit 的进程 confirm_token 校验兜底（C 层 #251），
    actor==user 字段仅作审计语义，不作信任依据。
    """
    line = line.strip()
    if not line:
        return None
    try:
        rec = json.loads(line)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(rec, dict) or rec.get("actor") != "user":
        return None
    return rec


def _confirmation_ts_fresh(ts, now: float) -> bool:
    """ts 必须是可信数值且在 TTL + 未来松弛窗口内。"""
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return False
    if ts > now + _CONFIRM_FUTURE_SLACK_SECONDS:
        return False
    return now - ts <= _CONFIRM_TTL_SECONDS


__all__ = ["TruncationGuardMiddleware", "_is_truncated_placeholder", "confirm_truncation_write"]