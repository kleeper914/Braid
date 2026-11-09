"""端到端：真实编码工具接进 Agent Loop，由脚本化模型驱动。

前面的测试都是"直接调工具"，验证工具自身；这一份验证**工具作为协议的一方**能否工作：
工具声明被折成 schema、模型给出的参数被校验、结果变成 ``toolResult`` 消息、
下一回合的请求带着它。用 Faux Provider 驱动，全程离线。
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path

from braid_agent import (
    AgentContext,
    AgentEvent,
    AgentLoopConfig,
    AgentMessage,
    AgentTool,
    agent_loop,
)
from braid_ai import (
    AssistantMessage,
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    Message,
    Model,
    Models,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
    faux_message,
    faux_tool_call,
)
from braid_coding_agent.tools import create_encoding_tools, tool_declarations
from braid_coding_agent.tools.output_store import ToolOutputStore

T0 = 1_760_000_000_000
CHUNK = (8, 8)


def encoding_tools(workspace: Path) -> list[AgentTool]:
    """工作区里的工具集；``bash`` 的完整输出落在 ``<workspace>/outputs``。"""
    return create_encoding_tools(
        str(workspace), output_store=ToolOutputStore(str(workspace / "outputs"))
    )


def llm_messages(messages: list[AgentMessage]) -> list[Message]:
    return [
        message
        for message in messages
        if isinstance(message, (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage))
    ]


def calls_tool(name: str, arguments: dict[str, object], call_id: str) -> AssistantMessage:
    return faux_message([faux_tool_call(name, arguments, id=call_id)], stop_reason="toolUse")  # type: ignore[arg-type]


def text_of(message: object) -> str:
    assert isinstance(message, (AssistantMessage, ToolResultMessage))
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


async def run_script(
    workspace: Path,
    responses: Sequence[object],
    prompt: str,
) -> tuple[list[AgentMessage], list[AgentEvent], Model]:
    clock = FakeClock(now=T0, monotonic=0)
    faux = FauxProvider(chunk_size=CHUNK, clock=clock)
    faux.set_responses(list(responses))  # type: ignore[arg-type]
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)
    model = faux.get_model()

    tools = encoding_tools(workspace)
    context = AgentContext(
        messages=[
            SystemMessage(
                timestamp=T0,
                content="你是一个编码助手。",
                tools_added=tool_declarations(tools),
            )
        ],
        tools=tools,
    )
    config = AgentLoopConfig(model=model, convert_to_llm=llm_messages, clock=clock)
    events: list[AgentEvent] = []
    stream = agent_loop(
        [UserMessage(timestamp=T0, content=prompt)],
        context,
        config,
        stream_fn=models.stream,
    )
    async with asyncio.timeout(10):
        async for event in stream:
            events.append(event)
    return await stream.result(), events, model


async def test_model_edits_a_file_through_read_edit_and_bash(workspace: Path) -> None:
    (workspace / "note.txt").write_text("status: TODO\n", encoding="utf-8")

    messages, events, _model = await run_script(
        workspace,
        [
            calls_tool("read", {"path": "note.txt"}, "call_read"),
            calls_tool(
                "edit",
                {"path": "note.txt", "edits": [{"oldText": "TODO", "newText": "DONE"}]},
                "call_edit",
            ),
            calls_tool("bash", {"command": "cat note.txt"}, "call_bash"),
            faux_message("已经改好了。"),
        ],
        "把 note.txt 里的 TODO 改成 DONE，然后确认一下。",
    )

    assert [message.role for message in messages] == [
        "user",
        "assistant",
        "toolResult",
        "assistant",
        "toolResult",
        "assistant",
        "toolResult",
        "assistant",
    ]
    assert (workspace / "note.txt").read_text(encoding="utf-8") == "status: DONE\n"

    read_result = messages[2]
    assert isinstance(read_result, ToolResultMessage)
    assert read_result.tool_call_id == "call_read"
    assert text_of(read_result) == "status: TODO\n"

    bash_result = messages[6]
    assert isinstance(bash_result, ToolResultMessage)
    assert text_of(bash_result) == "status: DONE\n"

    assert text_of(messages[7]) == "已经改好了。"
    assert events[0].type == "agent_start"
    assert events[-1].type == "agent_end"


async def test_invalid_arguments_become_error_results_and_the_loop_continues(
    workspace: Path,
) -> None:
    (workspace / "note.txt").write_text("hello\n", encoding="utf-8")

    messages, _events, _model = await run_script(
        workspace,
        [
            # 缺必填的 path：校验失败，工具不执行。
            calls_tool("read", {}, "call_bad"),
            faux_message("我读不到。"),
        ],
        "读一下 note.txt",
    )

    bad = messages[2]
    assert isinstance(bad, ToolResultMessage)
    assert bad.is_error is True
    assert "Validation failed" in text_of(bad)
    assert "path" in text_of(bad)
    assert messages[3].role == "assistant"


async def test_grep_and_ls_results_are_visible_to_the_model(workspace: Path) -> None:
    (workspace / "src").mkdir()
    (workspace / "src" / "app.py").write_text("MARKER = 1\n", encoding="utf-8")

    messages, _events, _model = await run_script(
        workspace,
        [
            calls_tool("ls", {"path": "src"}, "call_ls"),
            calls_tool("grep", {"pattern": "MARKER"}, "call_grep"),
            calls_tool("find", {"pattern": "*.py"}, "call_find"),
            faux_message("找到了。"),
        ],
        "看看 src 里有什么",
    )

    assert text_of(messages[2]) == "app.py"
    assert text_of(messages[4]) == "src/app.py:1: MARKER = 1"
    assert text_of(messages[6]) == "src/app.py"


async def test_write_creates_a_new_file(workspace: Path) -> None:
    messages, _events, _model = await run_script(
        workspace,
        [
            calls_tool("write", {"path": "out/new.txt", "content": "hi"}, "call_write"),
            faux_message("写好了。"),
        ],
        "创建 out/new.txt",
    )

    result = messages[2]
    assert isinstance(result, ToolResultMessage)
    assert text_of(result) == "Successfully wrote to out/new.txt"
    assert (workspace / "out" / "new.txt").read_text(encoding="utf-8") == "hi"


def test_tool_declarations_cover_every_executable_tool(workspace: Path) -> None:
    tools = encoding_tools(workspace)
    declarations = tool_declarations(tools)

    assert [item.name for item in declarations] == [tool.name for tool in tools]
    assert [item.name for item in declarations] == [
        "read",
        "write",
        "edit",
        "bash",
        "grep",
        "find",
        "ls",
    ]
    for declaration, tool in zip(declarations, tools, strict=True):
        assert declaration.parameters == tool.parameters
        assert declaration.description == tool.description


def test_edit_schema_rejects_non_string_old_text() -> None:
    """字段类型由 schema 拦；"至少一段"由执行代码拦。"""
    from braid_ai.validation import ToolArgumentsError, validate_tool_arguments
    from braid_coding_agent.tools import EDIT_PARAMETERS

    empty = ToolCall(id="c", name="edit", arguments={"path": "a", "edits": []})
    assert validate_tool_arguments(EDIT_PARAMETERS, empty) == {"path": "a", "edits": []}

    bad = ToolCall(id="c", name="edit", arguments={"path": "a", "edits": [{"oldText": 1}]})
    try:
        validate_tool_arguments(EDIT_PARAMETERS, bad)
    except ToolArgumentsError as error:
        assert "oldText" in str(error)
    else:  # pragma: no cover - 校验必须拒绝
        raise AssertionError("schema 应当拒绝非字符串的 oldText")
