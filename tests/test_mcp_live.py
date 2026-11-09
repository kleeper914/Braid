"""实测：MCP 工具经 Agent 循环被真实模型调用（DeepSeek ``deepseek-chat``）。

会花真钱，默认被 ``-m "not network"`` 排除。运行方式::

    uv run --env-file .env pytest tests/test_mcp_live.py -m network -q -s

**模型请求预算：2 次，上限 3 次。** 一次工具调用回合 + 一次基于结果的回答回合；
``max_tokens=256``。MCP 层的验证（列工具、直接调工具）打的是本地假服务端，
零模型请求，不计入预算。

只有真实端点才能证明的事：MCP 工具的声明（原始 JSON Schema 透传）被 OpenAI
兼容端点接受，模型真的按声明发起调用，工具结果（经 ``to_llm_content`` 映射）
进入下一回合的上下文并影响最终回答。
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

from braid_agent import Agent, AgentTool, AgentToolResult
from braid_ai import (
    JsonValue,
    Model,
    ModelCost,
    Models,
    OpenAICompatConfig,
    OpenAICompatProvider,
    SimpleStreamOptions,
    TextContent,
)
from braid_ai.cancel import CancelToken
from braid_ai.types import (
    AssistantMessage,
    ImageContent,
    SystemMessage,
    ToolResultMessage,
)
from braid_mcp import (
    McpClient,
    McpClientOptions,
    McpTool,
    StdioTransport,
    StdioTransportOptions,
    to_llm_content,
)

pytestmark = pytest.mark.network

API_KEY_ENV = "DEEPSEEK_API_KEY"
MODEL = Model(
    id="deepseek-chat",
    name="DeepSeek Chat",
    api="openai-completions",
    provider="deepseek",
    base_url="https://api.deepseek.com/v1",
    reasoning=False,
    input=["text"],
    cost=ModelCost(input=0.27, output=1.1),
    context_window=64_000,
    max_tokens=8192,
)
MAX_TOKENS = 256
#: 预算护栏：写死在这里，测试失控立刻失败，不至于烧钱。
REQUEST_BUDGET = 3

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "mcp" / "fake_server.py"


def require_key() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")


def mcp_tool_to_agent_tool(tool: McpTool, client: McpClient) -> AgentTool:
    """与 tests/test_mcp_agent.py 相同的适配层（使用方职责）。"""

    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: object,
    ) -> AgentToolResult:
        del tool_call_id, signal, on_update
        result = await client.call_tool(tool.name, args)
        content: list[TextContent | ImageContent] = list(to_llm_content(result))
        return AgentToolResult(content=content, is_error=result.is_error)

    return AgentTool(
        name=tool.name,
        label=tool.name,
        description=tool.description or tool.name,
        parameters=tool.input_schema,
        execute=execute,
    )


def text_of(message: AssistantMessage | ToolResultMessage) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    return "".join(getattr(block, "text", "") for block in content)


async def test_mcp_tool_called_by_real_model() -> None:
    require_key()
    transport = StdioTransport(StdioTransportOptions(command=sys.executable, args=[str(FIXTURE)]))
    client = McpClient(McpClientOptions(name="s19-live", version="1.0.0"))
    result = await client.connect(transport)
    assert result.server_info is not None and result.server_info.name == "fake-mcp-server"

    # ── MCP 层（0 次模型请求）：声明与直调 ──────────────────────────────
    tools_raw = await client.list_tools()
    assert [tool.name for tool in tools_raw] == ["echo", "add", "fail_tool", "hang"]
    add_raw = next(tool for tool in tools_raw if tool.name == "add")
    direct = await client.call_tool("add", {"a": 1, "b": 2})
    assert any(getattr(block, "text", "") == "3" for block in direct.content)

    # ── Agent 循环（≤2 次模型请求）───────────────────────────────────────
    agent_tool = mcp_tool_to_agent_tool(add_raw, client)
    provider = OpenAICompatProvider(
        OpenAICompatConfig(base_url=MODEL.base_url),
        provider_id=MODEL.provider,
        env_keys=(API_KEY_ENV,),
        models=(MODEL,),
    )
    models = Models()
    models.set_provider(provider)
    agent = Agent(
        stream_fn=models.stream,
        model=MODEL,
        messages=[
            SystemMessage(
                timestamp=0,
                content=(
                    "你是一个严谨的计算助手。所有算术必须调用 add 工具完成，"
                    "不要心算。拿到工具结果后用一句中文回答，并给出数字。"
                ),
            )
        ],
        tools=[agent_tool],
        stream_options=SimpleStreamOptions(max_tokens=MAX_TOKENS, temperature=0.0),
    )
    try:
        await agent.prompt("请用工具计算 384 加 380 等于多少？")
        await asyncio.wait_for(agent.wait_for_idle(), timeout=180)
    finally:
        await client.close()

    assistants = [m for m in agent.state.messages if getattr(m, "role", "") == "assistant"]
    tool_results = [m for m in agent.state.messages if getattr(m, "role", "") == "toolResult"]
    assert len(assistants) <= REQUEST_BUDGET, f"模型请求超预算: {len(assistants)} 次"
    assert tool_results, "没有产生工具结果消息"
    assert tool_results[0].is_error is False
    assert "764" in text_of(tool_results[0])
    # 工具结果真的进了下一回合：最终回答包含计算结果。
    final_text = text_of(assistants[-1])
    assert "764" in final_text, f"最终回答没有使用工具结果: {final_text!r}"
    usage1 = assistants[0].usage
    usage2 = assistants[-1].usage

    # 实测证据（-s 才看得到）。
    print(
        f"\n[live] 模型 {MODEL.provider}/{MODEL.id}，模型请求数 {len(assistants)}/{REQUEST_BUDGET}"
    )
    print(f"[live] 工具结果: {text_of(tool_results[0])!r}")
    print(f"[live] 最终回答: {final_text!r}")
    print(f"[live] usage.input: {usage1.input} -> {usage2.input}（第二回合带上了工具结果）")
    print(f"[live] usage.output: {usage1.output} -> {usage2.output}")
