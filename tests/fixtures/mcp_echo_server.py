"""#164 e2e 夹具：最小 FastMCP stdio echo server（仅测试用，不进应用路径）。

tests/test_mcps.py 的 e2e 用例以子进程方式启动本文件：
adapter 加载出的工具为 async-only（与真实 MCP server 同形态），
用于验证同步桥全链路（load → sync invoke → ainvoke 一致）。
"""
from mcp.server.fastmcp import FastMCP

app = FastMCP("echo")


@app.tool()
def echo(text: str) -> str:
    """回显工具：返回 "echo: <text>"。"""
    return f"echo: {text}"


if __name__ == "__main__":
    app.run(transport="stdio")
