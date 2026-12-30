"""#348 execute workdir 透传 + 结构化超时 + 输出落盘集成测试。

覆盖面：
- ExecuteWorkdirMiddleware：原始 args 提取 / ContextVar set+reset / 异常复位 / 异步路径 / 全角色挂栈；
- InheritedEnvShellBackend：workdir 三级解析（显式 > ContextVar > 项目根）、
  相对路径基准、不存在/非目录可行动错误（不静默回落）、虚拟前缀提示；
- 结构化超时：超时上限 + 已运行秒数 + 已捕获输出尾部（exit 124 契约不变）；
- 输出超限：全文落盘 .jarvis/tool-output/ + 结果保留尾部 + 路径 + 原始大小/行数；
- 描述广告面：execute 描述含 workdir/timeout/落盘说明（coding 模式同步）。

纪律：目录全部自建（禁 tmp_path）；命令一律单行 `python -c`（跨平台 cmd/POSIX）。
"""
import asyncio
import os
import shutil
import uuid

import pytest

from src.execute_workdir import ExecuteWorkdirMiddleware, workdir_context
from src.shell_backend import InheritedEnvShellBackend
from src.tool_output import tool_output_dir

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))


class _Case:
    """每用例自建目录 + 缺省 backend（timeout=10 足够普通命令）。"""

    def __init__(self, name: str) -> None:
        self.dir = os.path.join(_TESTS_DIR, ".tmp_execute_workdir", name, uuid.uuid4().hex[:8])
        os.makedirs(self.dir, exist_ok=True)
        self.backend = InheritedEnvShellBackend(root_dir=self.dir, timeout=10)

    def teardown(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)


class _Req:
    """ToolCallRequest 形状桩（中间件只读 tool_call）。"""

    def __init__(self, name: str, args: dict) -> None:
        self.tool_call = {"name": name, "args": args, "id": "1"}


# ------------------------------------------------------------------ 中间件单元


def test_middleware_sets_and_resets_contextvar():
    mw = ExecuteWorkdirMiddleware()
    seen = []

    def handler(request):
        seen.append(workdir_context.get())
        return "result"

    out = mw.wrap_tool_call(_Req("execute", {"command": "x", "workdir": "tmp/a"}), handler)
    assert out == "result"
    assert seen == ["tmp/a"]  # handler 执行期间可见
    assert workdir_context.get() is None  # 执行后复位


def test_middleware_ignores_other_tools_and_bad_values():
    mw = ExecuteWorkdirMiddleware()
    seen = []

    def handler(request):
        seen.append(workdir_context.get())
        return "r"

    mw.wrap_tool_call(_Req("read_file", {"workdir": "x"}), handler)  # 非 execute
    mw.wrap_tool_call(_Req("execute", {"command": "x", "workdir": ""}), handler)  # 空串
    mw.wrap_tool_call(_Req("execute", {"command": "x", "workdir": 42}), handler)  # 非字符串
    mw.wrap_tool_call(_Req("execute", {"command": "x"}), handler)  # 缺键
    assert seen == [None, None, None, None]


def test_middleware_resets_on_exception():
    mw = ExecuteWorkdirMiddleware()

    def handler(request):
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        mw.wrap_tool_call(_Req("execute", {"command": "x", "workdir": "d"}), handler)
    assert workdir_context.get() is None  # finally 复位


def test_middleware_async_path():
    mw = ExecuteWorkdirMiddleware()
    seen = []

    async def handler(request):
        seen.append(workdir_context.get())
        return "r"

    async def main():
        return await mw.awrap_tool_call(
            _Req("execute", {"command": "x", "workdir": "ad"}), handler
        )

    assert asyncio.run(main()) == "r"
    assert seen == ["ad"]
    assert workdir_context.get() is None


def test_middleware_in_stack_all_roles():
    """子代理也有 execute（backend 默认注入）→ 四角色全挂。"""
    from src.middleware_stack import build_middleware_stack

    for role in ("main", "researcher", "knowledge_keeper", "config_agent"):
        stack = build_middleware_stack(role, {})
        assert any(isinstance(m, ExecuteWorkdirMiddleware) for m in stack), role


# ------------------------------------------------------------------ workdir 解析


def test_workdir_relative_subdir_executes():
    """AC：workdir 子目录执行成功，断言目录内容。"""
    c = _Case("rel")
    try:
        sub = os.path.join(c.dir, "wd", "sub")
        os.makedirs(sub)
        with open(os.path.join(sub, "marker.txt"), "w", encoding="utf-8") as f:
            f.write("m")
        res = c.backend.execute(
            "python -c \"import os;print(sorted(os.listdir('.')))\"", workdir="wd/sub"
        )
        assert res.exit_code == 0, res.output
        assert "marker.txt" in res.output  # 看到的确实是子目录内容
    finally:
        c.teardown()


def test_workdir_nonexistent_actionable_error():
    """AC：不存在的 workdir → 可行动错误，命令未执行、不静默回落项目根。"""
    c = _Case("missing")
    try:
        res = c.backend.execute(
            "python -c \"open('pwned.txt','w').write('x')\"", workdir="no/such/dir"
        )
        assert res.exit_code == 1
        assert "workdir 目录不存在" in res.output
        assert "no/such/dir" in res.output  # 原参数回显
        assert "项目根" in res.output  # 基准说明
        assert not os.path.exists(os.path.join(c.dir, "pwned.txt"))  # 命令未执行
    finally:
        c.teardown()


def test_workdir_is_file_error():
    c = _Case("isfile")
    try:
        with open(os.path.join(c.dir, "afile.txt"), "w", encoding="utf-8") as f:
            f.write("x")
        res = c.backend.execute("echo hi", workdir="afile.txt")
        assert res.exit_code == 1
        assert "workdir 不是目录" in res.output
    finally:
        c.teardown()


def test_workdir_virtual_prefix_hint():
    """/ 开头的 workdir（虚拟前缀误用）→ 错误附「用相对路径/真实路径」提示。"""
    c = _Case("vprefix")
    try:
        res = c.backend.execute("echo hi", workdir="/workspace/definitely-not-here")
        assert res.exit_code == 1
        assert "虚拟前缀" in res.output
        assert "项目根相对路径" in res.output
    finally:
        c.teardown()


def test_contextvar_workdir_used_when_no_explicit():
    """中间件路径：无显式参数时 backend 读 ContextVar（模拟 wrap_tool_call 已 set）。"""
    c = _Case("ctxvar")
    try:
        sub = os.path.join(c.dir, "ctxdir")
        os.makedirs(sub)
        with open(os.path.join(sub, "inner.txt"), "w", encoding="utf-8") as f:
            f.write("x")
        token = workdir_context.set("ctxdir")
        try:
            res = c.backend.execute("python -c \"import os;print(sorted(os.listdir('.')))\"")
        finally:
            workdir_context.reset(token)
        assert res.exit_code == 0, res.output
        assert "inner.txt" in res.output
    finally:
        c.teardown()


def test_explicit_workdir_overrides_contextvar():
    c = _Case("precedence")
    try:
        for name, marker in (("a", "in-a.txt"), ("b", "in-b.txt")):
            d = os.path.join(c.dir, name)
            os.makedirs(d)
            with open(os.path.join(d, marker), "w", encoding="utf-8") as f:
                f.write("x")
        token = workdir_context.set("a")
        try:
            res = c.backend.execute(
                "python -c \"import os;print(sorted(os.listdir('.')))\"", workdir="b"
            )
        finally:
            workdir_context.reset(token)
        assert res.exit_code == 0, res.output
        assert "in-b.txt" in res.output
        assert "in-a.txt" not in res.output
    finally:
        c.teardown()


def test_middleware_to_backend_seam():
    """端到端 seam：中间件从原始 args 提取 → ContextVar → backend.execute 读取。

    模拟 deepagents 工具闭包形状（backend.execute(command, timeout=...) 不带 workdir）。
    """
    c = _Case("seam")
    try:
        sub = os.path.join(c.dir, "seamdir")
        os.makedirs(sub)
        with open(os.path.join(sub, "seam-marker.txt"), "w", encoding="utf-8") as f:
            f.write("x")
        mw = ExecuteWorkdirMiddleware()

        def handler(request):
            return c.backend.execute(
                "python -c \"import os;print(sorted(os.listdir('.')))\""
            )

        out = mw.wrap_tool_call(_Req("execute", {"command": "x", "workdir": "seamdir"}), handler)
        assert "seam-marker.txt" in out.output
        assert workdir_context.get() is None  # 调用后复位
    finally:
        c.teardown()


# ------------------------------------------------------------------ 结构化超时


def test_timeout_structured_message_with_tail():
    """AC：超时返回标记 + 已捕获输出尾部，不挂起（exit 124 契约不变）。"""
    c = _Case("timeout")
    try:
        cmd = "python -u -c \"import time;print('HELLO-BEFORE-TIMEOUT');time.sleep(60)\""
        res = c.backend.execute(cmd, timeout=3)
        assert res.exit_code == 124
        assert "timed out" in res.output  # 既有契约措辞（test_timeout_returns_124）
        assert "timeout=3s" in res.output  # 超时上限
        assert "elapsed" in res.output  # 已运行秒数
        assert "Captured output tail" in res.output
        assert "HELLO-BEFORE-TIMEOUT" in res.output  # 已捕获输出尾部
    finally:
        c.teardown()


# ------------------------------------------------------------------ 输出超限落盘


def test_overflow_dumps_full_output_and_keeps_tail():
    """AC：大输出截断 → 完整 dump + 路径 + 原始大小；结果保留尾部。"""
    c = _Case("overflow")
    try:
        b = InheritedEnvShellBackend(root_dir=c.dir, timeout=10, max_output_bytes=500)
        cmd = "python -c \"for i in range(200):print('line'+str(i))\""
        res = b.execute(cmd)
        assert res.truncated is True
        assert "line199" in res.output  # 尾部保留（最后 50 行）
        assert "line0\n" not in res.output  # 头部不在结果里（只在 dump）
        assert "200" in res.output  # 总行数
        # dump 落 .jarvis/tool-output/ 且含全文
        logs = list(tool_output_dir(c.dir).glob("*.log"))
        assert len(logs) == 1
        content = logs[0].read_text(encoding="utf-8")
        assert "line0" in content
        assert "line199" in content
        assert str(logs[0]) in res.output  # 结果含全文路径
    finally:
        c.teardown()


def test_overflow_dump_failure_degrades_gracefully():
    """落盘目录不可写 → 结果降级为仅尾部，不炸工具主流程。"""
    c = _Case("overflow-fail")
    try:
        # .jarvis/tool-output 位置预置为文件 → mkdir 失败
        jarvis = os.path.join(c.dir, ".jarvis")
        os.makedirs(jarvis)
        with open(os.path.join(jarvis, "tool-output"), "w", encoding="utf-8") as f:
            f.write("blocker")
        b = InheritedEnvShellBackend(root_dir=c.dir, timeout=10, max_output_bytes=500)
        res = b.execute("python -c \"for i in range(200):print('line'+str(i))\"")
        assert res.truncated is True
        assert "落盘失败" in res.output
        assert "line199" in res.output  # 尾部仍可用
    finally:
        c.teardown()


# ------------------------------------------------------------------ 描述广告面


def test_execute_description_advertises_workdir_timeout_dump():
    from src.agent import TOOL_DESCRIPTION_OVERRIDES

    desc = TOOL_DESCRIPTION_OVERRIDES["execute"]
    assert "workdir" in desc
    assert "timeout" in desc
    assert "tool-output" in desc
    assert "single-line" in desc  # cmd 单行约束保留（issue 要求）


def test_coding_execute_description_advertises_workdir():
    from src.prompts_coding import CODING_TOOL_DESCRIPTION_OVERRIDES

    desc = CODING_TOOL_DESCRIPTION_OVERRIDES["execute"]
    assert "workdir" in desc
    assert "timeout" in desc
    assert "tool-output" in desc
    assert "single-line" in desc
