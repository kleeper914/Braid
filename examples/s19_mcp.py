"""MCP 客户端的完整生命周期与内容映射。

    uv run python examples/s19_mcp.py

不联网、不需要 API Key。模型用 Faux Provider（脚本化响应），MCP 服务端是
``fixtures/mcp/fake_server.py``（真实子进程，走 stdio）。

六幕，覆盖 MCP 客户端的主要机制：

1. **握手**：connect 完成 initialize → initialized 的完整顺序，打印协商出的
   协议版本、服务端能力与说明。
2. **列工具**：tools/list 拿到四个工具；声明里能看到原始 JSON Schema。
3. **调用**：tools/call 走一遍 add（文本 + structuredContent）与 echo。
4. **内容映射**：``to_llm_content`` 把五类内容块折叠成模型可用的文本/图片，
   错误结果（``isError=True``）是数据，不是异常。
5. **协议错误**：JSON-RPC 层错误抛 ``McpError``（code/data 保留）；超时把
   调用方放出来并向服务端补发撤回通知。
6. **关闭**：close 幂等；close 后一切请求立即失败。

每条断言打在终端上（``[检查]`` 开头），跑完汇总。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from braid_agent import Agent, AgentTool, AgentToolResult
from braid_ai import (
    FakeClock,
    FauxProvider,
    JsonValue,
    Model,
    ModelCost,
    Models,
    TextContent,
    faux_message,
    faux_tool_call,
)
from braid_ai.cancel import CancelToken
from braid_ai.types import ImageContent
from braid_mcp import (
    McpClient,
    McpClientOptions,
    McpError,
    McpRequestOptions,
    McpTool,
    StdioTransport,
    StdioTransportOptions,
    to_llm_content,
)

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "mcp" / "fake_server.py"
T0 = 1_760_000_000_000

MODEL = Model(
    id="faux-1",
    name="faux-1",
    api="faux",
    provider="faux",
    base_url="http://localhost:0",
    reasoning=False,
    input=["text"],
    cost=ModelCost(),
    context_window=128_000,
    max_tokens=4_096,
)

CHECKS: list[tuple[str, bool]] = []


def check(label: str, ok: bool) -> None:
    CHECKS.append((label, ok))
    print(f"  [检查] {'✓' if ok else '✗'} {label}")


def section(title: str) -> None:
    print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")


def mcp_tool_to_agent_tool(tool: McpTool, client: McpClient) -> AgentTool:
    """适配层：MCP 工具 → Agent 工具（生产版本见 braid_coding_agent.mcp.runtime）。"""

    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: object,
    ) -> AgentToolResult:
        del tool_call_id, on_update
        # 取消令牌必须传下去：丢了它，Ctrl+C 之后要等满整条请求超时。
        result = await client.call_tool(tool.name, args, McpRequestOptions(cancel=signal))
        content: list[TextContent | ImageContent] = list(to_llm_content(result))
        return AgentToolResult(content=content, is_error=result.is_error)

    return AgentTool(
        name=tool.name,
        label=tool.name,
        description=tool.description or tool.name,
        parameters=tool.input_schema,
        execute=execute,
    )


async def main() -> None:
    # ── 1. 握手 ────────────────────────────────────────────────────────────
    section("1. 握手：initialize → initialized")
    transport = StdioTransport(StdioTransportOptions(command=sys.executable, args=[str(FIXTURE)]))
    client = McpClient(McpClientOptions(name="s19-demo", version="1.0.0"))
    result = await client.connect(transport)
    print(f"  协议版本: {result.protocol_version}")
    print(f"  服务端:   {result.server_info.name} v{result.server_info.version}")
    print(f"  能力:     {result.capabilities.raw}")
    print(f"  说明:     {result.instructions}")
    check("连接进入 connected 态", client.connection_state == "connected")
    check("服务端声明了 tools 能力", result.capabilities.supports("tools"))

    # ── 2. 列工具 ──────────────────────────────────────────────────────────
    section("2. 列工具：tools/list")
    tools = await client.list_tools()
    for tool in tools:
        print(f"  - {tool.name}: {tool.description}")
    check("拿到 4 个工具", len(tools) == 4)
    echo = next(tool for tool in tools if tool.name == "echo")
    check("schema 是原始 JSON Schema（原样透传）", echo.input_schema.get("type") == "object")

    # ── 3. 调用 ────────────────────────────────────────────────────────────
    section("3. 调用：tools/call")
    add_result = await client.call_tool("add", {"a": 3, "b": 4})
    print(f"  add(3, 4) → content={[b.text for b in add_result.content if hasattr(b, 'text')]}")
    print(f"  add(3, 4) → structuredContent={add_result.structured_content}")
    check("文本结果正确", any(getattr(b, "text", "") == "7" for b in add_result.content))
    check("结构化结果正确", add_result.structured_content == {"sum": 7})
    echo_result = await client.call_tool("echo", {"text": "hello mcp"})
    check("echo 原样回显", echo_result.content[0].text == "hello mcp")  # type: ignore[union-attr]

    # ── 4. 内容映射与错误结果 ──────────────────────────────────────────────
    section("4. 内容映射：to_llm_content 与 isError")
    mapped = to_llm_content(add_result)
    shapes = [(b.type, getattr(b, "text", getattr(b, "data", ""))) for b in mapped]
    print(f"  add 的模型可见内容: {shapes}")
    check("映射产出模型可用的文本块", len(mapped) == 1 and isinstance(mapped[0], TextContent))
    fail_result = await client.call_tool("fail_tool")
    fail_texts = [getattr(b, "text", "") for b in fail_result.content]
    print(f"  fail_tool → isError={fail_result.is_error}, content={fail_texts}")
    check("isError=True 是结果数据，不是异常", fail_result.is_error is True)
    mapped_error = to_llm_content(fail_result)
    check(
        "错误内容也走同一映射", any("工具内部失败" in getattr(b, "text", "") for b in mapped_error)
    )

    # ── 5. 协议错误与超时 ──────────────────────────────────────────────────
    section("5. 协议错误与超时")
    try:
        await client.request("resources/list")
        check("未知方法应抛 McpError", False)
    except McpError as error:
        print(f"  未知方法 → McpError(code={error.code}): {error}")
        check("未知方法抛 McpError 且保留错误码", error.code == -32601)
    try:
        await client.call_tool("hang", {}, McpRequestOptions(timeout_ms=100))
        check("超时应抛 McpTimeoutError", False)
    except Exception as error:
        print(f"  hang + timeout=100ms → {type(error).__name__}: {error}")
        check("超时把调用方放出来", type(error).__name__ == "McpTimeoutError")

    # ── 6. 模型经 Agent 循环调用 MCP 工具（faux 离线）──────────────────────
    section("6. MCP 工具进入 Agent 循环（faux 模型）")
    clock = FakeClock(now=T0, monotonic=0)
    add_tool = next(tool for tool in tools if tool.name == "add")
    faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(MODEL,))
    models = Models(auth=None)
    models.set_provider(faux)
    agent = Agent(
        stream_fn=models.stream,
        model=MODEL,
        tools=[mcp_tool_to_agent_tool(add_tool, client)],
        clock=clock,
    )
    faux.set_responses(
        [
            faux_message(
                faux_tool_call("add", {"a": 20, "b": 22}, id="call_1"), stop_reason="toolUse"
            ),
            faux_message("20 加 22 等于 42。"),
        ]
    )
    await agent.prompt("用工具算一下 20+22")
    await agent.wait_for_idle()
    tool_results = [m for m in agent.state.messages if getattr(m, "role", "") == "toolResult"]
    texts = [b.text for m in tool_results for b in m.content if isinstance(b, TextContent)]
    print(f"  转录中的工具结果: {texts}")
    check("模型的一次调用真的打到了 MCP 服务端", texts == ["42"])
    check("第二回合模型看到了工具结果", agent.state.messages[-1].stop_reason == "stop")

    # ── 7. 关闭 ────────────────────────────────────────────────────────────
    section("7. 关闭：close 幂等，之后一切立即失败")
    await client.close()
    await client.close()  # 幂等
    print("  close 两次无异常")
    try:
        await client.ping()
        check("close 后请求应立即失败", False)
    except Exception as error:
        print(f"  close 后 ping → {type(error).__name__}")
        check("close 后请求立即失败", type(error).__name__ == "McpConnectionClosedError")

    section("汇总")
    failed = [label for label, ok in CHECKS if not ok]
    for label, ok in CHECKS:
        print(f"  {'✓' if ok else '✗'} {label}")
    if failed:
        raise SystemExit(f"{len(failed)} 条检查未通过")
    print(f"\n全部 {len(CHECKS)} 条检查通过。")


if __name__ == "__main__":
    asyncio.run(main())
