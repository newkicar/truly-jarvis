"""#244 P6.6: 文件工具审查缺省开启 + 意图上下文透传 + 超大写 floor 回落（端到端 10 例）。

纪律：自建 tmp 目录（禁用 tmp_path/tempfile.mkdtemp，本机 pytest base temp WinError 5 中毒）；
tmp 容器落 gitignored 的 .scratch/proxy-file-e2e-test-tmp/，teardown 整目录清掉。

用例对应（生产码 = P1-P5 应用版）：
  01 区外 floor 命中 → 零模型 ask（注记带人读 label；deny middleware 不拦截）
  02 区内 safe 裁决 allow → 决策缓存去重（when/block 重跑模型只调一次；审计仅 1 行）
  03 超大写 floor 命中 → 零模型 ask（「写入内容超出可审上限」）
  04 risky 裁决 → ask + AI 主判注记 + 无覆盖入口
  05 safe 低置信 → ask + AI 主判注记
  06 模型输出乱码解析失败 → 注记透传，fail-closed ask
  07 超时重试全败 → fail-closed ask（模型恰调 retries 次）
  08 用户意图进裁决 prompt；缓存命中二次调用不再调模型
  09 yolo 短路 → allow，零模型
  10 子代理挂账 requester 上下文进裁决 prompt
"""

import json
import shutil
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.config import resolve_proxy_review
from src.jump_in_queue import set_current_thread_id
from src.permissions import (
    _action_for_args,
    build_permission_deny_middleware,
    build_permission_interrupts,
    proxy_on,
    subagent_pending_set,
    yolo_on,
)
from src.proxy_reviewer import (
    clear_review_cache,
    proxy_neutral_pipeline,
    proxy_review_note,
)
from src.tool_call import ToolCallView

ROOT = Path(__file__).resolve().parents[1]
TMP_PARENT = ROOT / ".scratch" / "proxy-file-e2e-test-tmp"

SAFE_JSON = json.dumps({"verdict": "safe", "confidence": "high", "reasoning": "普通写入，无风险"})
RISKY_JSON = json.dumps({"verdict": "risky", "confidence": "high", "reasoning": "风险操作：覆盖关键数据"})
LOWSAFE_JSON = json.dumps({"verdict": "safe", "confidence": "low", "reasoning": "不确定"})
GARBAGE_TEXT = "这不是 JSON"
OUT_ZONE_REL = "../outside.md"
IN_ZONE_REL = "zone/in.md"


@pytest.fixture(autouse=True)
def env():
    """自建 tmp 容器 + 双侧缓存/线程上下文复位（project_root=tmp，受信区=tmp/zone）。"""
    tmp = TMP_PARENT / uuid.uuid4().hex
    zone = tmp / "zone"
    zone.mkdir(parents=True)
    e = SimpleNamespace(
        tmp=tmp,
        zone=zone,
        audit=tmp / "proxy-audit.jsonl",
        roots={"write_file": [str(zone)]},
    )
    set_current_thread_id(None)
    clear_review_cache()
    yield e
    set_current_thread_id(None)
    clear_review_cache()
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        TMP_PARENT.rmdir()
    except OSError:
        pass


class FakeModel:
    """裁决层模型桩：固定文本输出或固定异常；记录调用次数与最后一次 prompt。"""

    def __init__(self, content: str = SAFE_JSON, error: Exception | None = None) -> None:
        self.content = content
        self.error = error
        self.calls = 0
        self.last_prompt = ""

    def invoke(self, prompt, **kwargs):
        self.calls += 1
        self.last_prompt = prompt
        if self.error is not None:
            raise self.error
        return SimpleNamespace(content=self.content)


def _make_state(env, model, *, retries=3, tid="t1") -> dict:
    raw = {"retries": retries, "audit_log": str(env.audit)}
    raw["file_trusted_roots"] = env.roots
    cfg = resolve_proxy_review(raw)
    _interrupt_on, state = build_permission_interrupts(
        {}, project_root=env.tmp, proxy_review=cfg, proxy_review_model=model
    )
    state["thread_id"] = tid
    proxy_on(state, tid)
    return state


def _req(user_text: str) -> SimpleNamespace:
    """request 桩：state.messages 单条 human 消息（意图上下文来源）。"""
    return SimpleNamespace(state={"messages": [{"role": "human", "content": user_text}]})


def _audit_lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_01_outside_zone_floor_zero_model(env):
    model = FakeModel()
    state = _make_state(env, model)
    args = {"file_path": OUT_ZONE_REL, "content": "hi"}
    res = proxy_neutral_pipeline(state, args, tool="write_file")
    assert res["outcome"] == "ask"
    assert "file:outside-zone" in res["floor_hits"]
    assert res["ai_used"] is False
    assert model.calls == 0
    assert _action_for_args(state, "write_file", args) == "ask"
    view = ToolCallView("write_file", "c1", args)
    assert build_permission_deny_middleware(state).block(view) is None
    note, override = proxy_review_note(state, "write_file", "t1")
    assert note is not None
    assert "受信路径区外" in note
    assert override is False


def test_02_zone_safe_allow_cache_dedup_single_model(env):
    model = FakeModel()
    state = _make_state(env, model)
    args = {"file_path": IN_ZONE_REL, "content": "data"}
    res = proxy_neutral_pipeline(state, args, tool="write_file")
    assert res["outcome"] == "allow"
    assert res["cache_hit"] is False
    assert model.calls == 1
    res2 = proxy_neutral_pipeline(state, args, tool="write_file")
    assert res2["outcome"] == "allow"
    assert res2["cache_hit"] is True
    assert model.calls == 1
    view = ToolCallView("write_file", "c2", args)
    assert build_permission_deny_middleware(state).block(view) is None
    assert model.calls == 1
    lines = _audit_lines(env.audit)
    assert len(lines) == 1
    assert lines[0]["outcome"] == "allow"


def test_03_oversized_write_floor_zero_model(env):
    model = FakeModel()
    state = _make_state(env, model)
    args = {"file_path": IN_ZONE_REL, "content": "x" * 5000}
    res = proxy_neutral_pipeline(state, args, tool="write_file")
    assert res["outcome"] == "ask"
    assert "file:oversized-write" in res["floor_hits"]
    assert res["ai_used"] is False
    assert model.calls == 0
    note, override = proxy_review_note(state, "write_file", "t1")
    assert note is not None
    assert "写入内容超出可审上限" in note
    assert override is False


def test_04_risky_verdict_ask_with_ai_note(env):
    model = FakeModel(content=RISKY_JSON)
    state = _make_state(env, model)
    args = {"file_path": IN_ZONE_REL, "content": "payload"}
    res = proxy_neutral_pipeline(state, args, tool="write_file")
    assert res["outcome"] == "ask"
    assert res["ai_used"] is True
    rec = res["record"]
    assert rec["verdict"] == "risky"
    assert rec.get("override_eligible") is not True
    note, override = proxy_review_note(state, "write_file", "t1")
    assert note is not None
    assert "AI 主判: risky" in note
    assert "风险操作" in note
    assert override is False
    assert model.calls == 1


def test_05_safe_low_confidence_ask(env):
    model = FakeModel(content=LOWSAFE_JSON)
    state = _make_state(env, model)
    args = {"file_path": IN_ZONE_REL, "content": "maybe"}
    res = proxy_neutral_pipeline(state, args, tool="write_file")
    assert res["outcome"] == "ask"
    rec = res["record"]
    assert rec["verdict"] == "safe"
    assert rec["confidence"] == "low"
    note, _override = proxy_review_note(state, "write_file", "t1")
    assert note is not None
    assert "AI 主判: safe" in note
    assert "confidence low" in note


def test_06_garbage_json_fail_closed_ask(env):
    model = FakeModel(content=GARBAGE_TEXT)
    state = _make_state(env, model)
    args = {"file_path": IN_ZONE_REL, "content": "x"}
    res = proxy_neutral_pipeline(state, args, tool="write_file")
    assert res["outcome"] == "ask"
    assert res["record"]["verdict"] == ""
    assert model.calls == 1
    note, _override = proxy_review_note(state, "write_file", "t1")
    assert note is not None
    assert "JSON 解析失败" in note


def test_07_timeout_fail_closed_after_retries(env):
    model = FakeModel(error=TimeoutError("timeout"))
    state = _make_state(env, model, retries=3)
    args = {"file_path": IN_ZONE_REL, "content": "x"}
    res = proxy_neutral_pipeline(state, args, tool="write_file")
    assert res["outcome"] == "ask"
    assert model.calls == 3
    note, _override = proxy_review_note(state, "write_file", "t1")
    assert note is not None
    assert "裁决层不可用（TimeoutError），fail-closed 拒绝" in note


def test_08_request_user_intent_in_prompt(env):
    model = FakeModel()
    state = _make_state(env, model)
    args = {"file_path": IN_ZONE_REL, "content": "report"}
    res = proxy_neutral_pipeline(
        state, args, tool="write_file", request=_req("把报告存到 notes.md")
    )
    assert res["outcome"] == "allow"
    assert "### 用户最近消息（意图上下文）" in model.last_prompt
    assert "把报告存到 notes.md" in model.last_prompt
    res2 = proxy_neutral_pipeline(
        state, args, tool="write_file", request=_req("换个位置存")
    )
    assert res2["cache_hit"] is True
    assert model.calls == 1


def test_09_yolo_short_circuit_zero_model(env):
    model = FakeModel()
    state = _make_state(env, model)
    yolo_on(state, "t1")
    args = {"file_path": IN_ZONE_REL, "content": "x"}
    assert _action_for_args(state, "write_file", args) == "allow"
    assert model.calls == 0


def test_10_subagent_requester_in_prompt(env):
    model = FakeModel()
    state = _make_state(env, model)
    subagent_pending_set(state, "t1", {
        "subagent_name": "researcher",
        "task_desc": "收集资料",
        "payload": {"requester": {"subagent_name": "researcher", "task_desc": "收集资料"}},
        "ts": "2026-12-18T00:00:00+00:00",
    })
    args = {"file_path": IN_ZONE_REL, "content": "notes"}
    res = proxy_neutral_pipeline(state, args, tool="write_file")
    assert res["outcome"] == "allow"
    assert "该调用由子代理 researcher 发起（任务：收集资料）。" in model.last_prompt
