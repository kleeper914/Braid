"""S19 跨包契约：MCP 工具经适配层进入 Agent 循环（faux 离线）。

pi-mcp 按约定不依赖 pi-agent，"McpTool → AgentTool" 的适配层属于使用方。
这份测试固定适配层的三个语义：

1. **声明**：MCP 工具的 ``inputSchema`` 原样成为 AgentTool 的 ``parameters``
   （同一份 schema，声明与校验同源）；
2. **执行**：模型调用 → ``client.call_tool`` → 服务端真的收到请求与参数；
3. **结果**：``to_llm_content`` 的产物进转录的 ``ToolResultMessage``；
   ``isError=True`` 映射为 ``is_error=True``（不是异常、不中断循环）。
"""

from __future__ import annotations

import sys
from pathlib import Path

from pi_agent import Agent, AgentTool, AgentToolResult
from pi_ai import (
    FakeClock,
    FauxProvider,
    JsonValue,
    Model,
    ModelCost,
    Models,
    faux_message,
    faux_tool_call,
)
from pi_ai.cancel import CancelToken
from pi_ai.types import ImageContent, TextContent
from pi_mcp import (
    McpClient,
    McpClientOptions,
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


def mcp_tool_to_agent_tool(
    tool: McpTool,
    client: McpClient,
    *,
    call_log: list[tuple[str, dict[str, JsonValue]]] | None = None,
) -> AgentTool:
    """适配层：MCP 工具 → Agent 工具。

    这段代码属于使用方（PLAN S19：pi-mcp 不依赖 pi-agent）。上游在
    coding-agent 的扩展运行时里做同样的事（``mcp__<server>__<tool>`` 命名）。
    """

    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: object,
    ) -> AgentToolResult:
        del tool_call_id, on_update
        if call_log is not None:
            call_log.append((tool.name, dict(args)))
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


async def start_mcp_client() -> McpClient:
    transport = StdioTransport(StdioTransportOptions(command=sys.executable, args=[str(FIXTURE)]))
    client = McpClient(McpClientOptions(name="integration-test", version="1.0.0"))
    await client.connect(transport)
    return client


class TestMcpToolThroughAgentLoop:
    async def test_model_call_reaches_server_and_result_enters_transcript(self) -> None:
        clock = FakeClock(now=T0, monotonic=0)
        client = await start_mcp_client()
        try:
            tools_raw = await client.list_tools()
            add_tool = next(tool for tool in tools_raw if tool.name == "add")
            echo_tool = next(tool for tool in tools_raw if tool.name == "echo")
            calls: list[tuple[str, dict[str, JsonValue]]] = []
            agent_tools = [
                mcp_tool_to_agent_tool(add_tool, client, call_log=calls),
                mcp_tool_to_agent_tool(echo_tool, client),
            ]

            faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(MODEL,))
            models = Models(auth=None)
            models.set_provider(faux)
            agent = Agent(
                stream_fn=models.stream,
                model=MODEL,
                tools=agent_tools,
                clock=clock,
            )
            faux.set_responses(
                [
                    faux_message(
                        faux_tool_call("add", {"a": 3, "b": 4}, id="call_1"),
                        stop_reason="toolUse",
                    ),
                    faux_message("3 加 4 等于 7。"),
                ]
            )
            await agent.prompt("请计算 3+4")
            await agent.wait_for_idle()

            # 服务端真的收到了调用与参数。
            assert calls == [("add", {"a": 3, "b": 4})]
            # 转录里出现 toolResult：模型可见内容来自 to_llm_content。
            tool_results = [
                m for m in agent.state.messages if getattr(m, "role", "") == "toolResult"
            ]
            assert len(tool_results) == 1
            result_message = tool_results[0]
            assert result_message.tool_call_id == "call_1"
            assert result_message.is_error is False
            texts = [
                block.text for block in result_message.content if isinstance(block, TextContent)
            ]
            assert "7" in texts
            # 最后一轮助手文本。
            last = agent.state.messages[-1]
            assert getattr(last, "stop_reason", "") == "stop"
        finally:
            await client.close()

    async def test_tool_error_result_maps_to_is_error(self) -> None:
        clock = FakeClock(now=T0, monotonic=0)
        client = await start_mcp_client()
        try:
            tools_raw = await client.list_tools()
            fail_tool = next(tool for tool in tools_raw if tool.name == "fail_tool")
            agent_tool = mcp_tool_to_agent_tool(fail_tool, client)

            faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(MODEL,))
            models = Models(auth=None)
            models.set_provider(faux)
            agent = Agent(stream_fn=models.stream, model=MODEL, tools=[agent_tool], clock=clock)
            faux.set_responses(
                [
                    faux_message(
                        faux_tool_call("fail_tool", {}, id="call_err"),
                        stop_reason="toolUse",
                    ),
                    faux_message("工具失败了，我会向用户说明。"),
                ]
            )
            await agent.prompt("调用 fail_tool")
            await agent.wait_for_idle()

            tool_results = [
                m for m in agent.state.messages if getattr(m, "role", "") == "toolResult"
            ]
            assert len(tool_results) == 1
            # isError=True 是结果数据，不是异常：循环继续走完了第二回合。
            assert tool_results[0].is_error is True
            assert agent.state.messages[-1].stop_reason == "stop"
        finally:
            await client.close()

    async def test_declaration_uses_the_same_schema(self) -> None:
        client = await start_mcp_client()
        try:
            tools_raw = await client.list_tools()
            echo_tool = next(tool for tool in tools_raw if tool.name == "echo")
            agent_tool = mcp_tool_to_agent_tool(echo_tool, client)
            # inputSchema 原样成为 parameters：声明与校验同源。
            assert agent_tool.parameters == {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            }
        finally:
            await client.close()
