"""工单 06 — 记录重建 thread_record：tool_call_id 配对 / 错误态 / 多模态 content。"""

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from src.gui.replay import thread_record


def _agent(messages):
    class _St:
        values = {"messages": messages}

    class _Agent:
        def get_state(self, cfg):
            return _St()

    return _Agent()


def test_user_ai_tool_pairing_by_call_id():
    ai = AIMessage(
        content="",
        tool_calls=[
            {"name": "execute", "args": {"command": "ls"}, "id": "c1", "type": "tool_call"},
            {"name": "write_file", "args": {"file_path": "a.txt", "content": "x"}, "id": "c2"},
        ],
    )
    msgs = [
        HumanMessage(content="看下文件"),
        ai,
        ToolMessage(content="[Command succeeded] 1 item", tool_call_id="c1", name="execute"),
        ToolMessage(content="wrote a.txt", tool_call_id="c2", name="write_file"),
        AIMessage(content="完成了"),
    ]
    recs = thread_record(_agent(msgs), "t1")
    kinds = [r.kind for r in recs]
    assert kinds == ["user", "tool", "tool", "ai"]
    tools = [r.tool for r in recs if r.kind == "tool"]
    assert tools[0].name == "execute" and "ls" in tools[0].args_text and not tools[0].error
    assert tools[0].output.startswith("[Command succeeded]")
    assert tools[1].name == "write_file"
    assert [r.text for r in recs if r.kind == "ai"] == ["完成了"]


def test_error_tool_marked():
    ai = AIMessage(
        content="",
        tool_calls=[{"name": "execute", "args": {"command": "nope"}, "id": "c9"}],
    )
    msgs = [
        ai,
        ToolMessage(
            content="[Command failed with exit code 1]",
            tool_call_id="c9",
            status="error",
            name="execute",
        ),
    ]
    recs = thread_record(_agent(msgs), "t2")
    tool = next(r for r in recs if r.kind == "tool")
    assert tool.tool.error is True
    assert "exit code 1" in tool.tool.output


def test_multimodal_content_blocks_flattened():
    h = HumanMessage(content=[{"type": "text", "text": "看这个"}, {"type": "image_url", "image_url": {"url": "data:..."}}])
    a = AIMessage(content=[{"type": "text", "text": "收到图片"}])
    recs = thread_record(_agent([h, a]), "t3")
    assert [r.text for r in recs if r.kind == "user"] == ["看这个"]  # 只取 text 块
    assert [r.text for r in recs if r.kind == "ai"] == ["收到图片"]


def test_missing_tool_message_keeps_call_line():
    ai = AIMessage(content="", tool_calls=[{"name": "grep", "args": {"pattern": "x"}, "id": "g1"}])
    recs = thread_record(_agent([ai]), "t4")  # 无对应 ToolMessage（中断轮）
    tool = next(r for r in recs if r.kind == "tool")
    assert tool.tool.name == "grep" and tool.tool.output == ""


def test_skip_first_drops_boundary_and_inherited_history():
    """#118：侧边会话切片 = 1(boundary SystemMessage) + 继承主线历史；主线 skip=0 不变。"""
    from langchain_core.messages import SystemMessage

    msgs = [
        SystemMessage(content="[side] 边界"),
        HumanMessage(content="主线M1"),
        AIMessage(content="主线A1"),
        HumanMessage(content="侧边S1"),
        AIMessage(content="侧边A1"),
    ]
    recs = thread_record(_agent(msgs), "ts1", skip_first=3)  # 1 边界 + 2 继承
    assert [r.kind for r in recs] == ["user", "ai"]
    assert [r.text for r in recs] == ["侧边S1", "侧边A1"]
    # 主线展示不变：skip_first 默认 0（SystemMessage 本不产记录）
    recs0 = thread_record(_agent(msgs), "ts1")
    assert [r.kind for r in recs0] == ["user", "ai", "user", "ai"]


def test_skip_first_applied_before_tail_window():
    """#118：切片发生在 max_messages 尾窗之前——切片后全保留（切掉的部分不回填窗口）。"""
    from langchain_core.messages import SystemMessage

    msgs = [
        SystemMessage(content="[side] 边界"),
        HumanMessage(content="主线M1"),
        AIMessage(content="主线A1"),
        HumanMessage(content="侧边S1"),
    ]
    recs = thread_record(_agent(msgs), "ts2", skip_first=3, max_messages=1)
    # 切片后 [侧边S1] 长度 1 ≤ 窗口 1 → 全保留；若先尾窗后切片（错序）此处得 []
    assert [(r.kind, r.text) for r in recs] == [("user", "侧边S1")]


# ---------------------------------------------------------------- #395 思考块回放


def test_ai_reasoning_content_yields_thinking_record_before_text():
    """#395: AIMessage.additional_kwargs.reasoning_content → thinking 记录在正文之前。"""
    ai = AIMessage(
        content="完成了",
        additional_kwargs={"reasoning_content": "先看文件再回答"},
    )
    recs = thread_record(_agent([HumanMessage(content="干啥"), ai]), "t1")
    kinds = [r.kind for r in recs]
    assert kinds == ["user", "thinking", "ai"]
    think = next(r for r in recs if r.kind == "thinking")
    assert think.text == "先看文件再回答"


def test_ai_reasoning_takes_priority_over_official_summary():
    """#395: reasoning_content 优先于官方 reasoning.summary（与 extract_reasoning 一致）。"""
    ai = AIMessage(
        content="x",
        additional_kwargs={
            "reasoning_content": "网关字段",
            "reasoning": {"summary": [{"text": "官方摘要"}]},
        },
    )
    recs = thread_record(_agent([ai]), "t1")
    think = next(r for r in recs if r.kind == "thinking")
    assert think.text == "网关字段"


def test_ai_reasoning_official_summary_fallback():
    """#395: 无 reasoning_content 时回落官方 reasoning.summary（多 part 换行拼接）。"""
    ai = AIMessage(
        content="x",
        additional_kwargs={"reasoning": {"summary": [{"text": "甲"}, {"text": "乙"}]}},
    )
    recs = thread_record(_agent([ai]), "t1")
    think = next(r for r in recs if r.kind == "thinking")
    assert think.text == "甲\n乙"


def test_ai_without_reasoning_no_thinking_record():
    """AC：无思考的轮次不产 thinking 记录（不出现空块）。"""
    ai = AIMessage(content="直接回答")
    recs = thread_record(_agent([ai]), "t1")
    assert [r.kind for r in recs] == ["ai"]


def test_blank_reasoning_content_no_thinking_record():
    """AC：空白 reasoning_content 不产 thinking 记录。"""
    ai = AIMessage(content="x", additional_kwargs={"reasoning_content": "   "})
    recs = thread_record(_agent([ai]), "t1")
    assert [r.kind for r in recs] == ["ai"]
