"""真实端点实测：分节提示词与工具装载声明真的到了模型那里（DeepSeek）。

这是本项目会花真钱的测试之一，默认被 ``-m "not network"`` 排除（见 ``pyproject.toml``）：

```bash
uv run --env-file .env pytest \
    packages/braid-coding-agent/tests/prompt/test_prompt_live.py -m network -q -s
```

**请求预算：5 次（硬上限）。** 典型路径是 3 次：第一次纯文本回答、第二次调用 bash、
第三次汇报命令输出。超过第 5 次时 ``stream_fn`` 直接抛错，让 run 立刻失败。

离线测试（``test_system_prompt.py`` / ``test_tool_loadout.py``）证明不了三件事：

1. **``project_context`` 节真的进了请求**：分节拼错、顺序错、被折叠掉，离线断言只
   检查我们自己拼出来的字符串，检查不了"模型有没有看到"。
2. **``toolsAdded`` 声明让模型多了一个可调用工具**：第一次只有 ``read``，
   第二次才有 ``bash``。工具声明不在请求参数里，而在系统消息里——这条链路只有在
   真实端点上跑一次，才能确认模型据它行动。
3. **系统消息里的 ``sections`` 与 ``toolsAdded`` 能共存**：一条消息既是提示词，
   又是工具装载点（PLAN §1.6-6）。
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from collections.abc import Sequence
from pathlib import Path

import pytest

from braid_agent import AgentContext, AgentLoopConfig, AgentMessage, agent_loop, tool_declarations
from braid_ai import (
    AssistantMessage,
    EnvAuthResolver,
    Message,
    Model,
    ModelCost,
    Models,
    OpenAICompatConfig,
    OpenAICompatProvider,
    SimpleStreamOptions,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
    get_current_tools,
)
from braid_coding_agent.prompt import (
    build_system_prompt_sections,
    load_project_context_files,
)
from braid_coding_agent.tools import (
    PROMPT_GUIDELINES,
    PROMPT_SNIPPETS,
    ToolOutputStore,
    create_bash_tool,
    create_read_tool,
)

pytestmark = pytest.mark.network

DEEPSEEK = Model(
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

API_KEY_ENV = "DEEPSEEK_API_KEY"

#: 硬性请求上限。第 6 次请求会直接抛错，宁可测试失败也不要继续花钱。
MAX_REQUESTS = 5

MAX_TOKENS = 512

#: 写进项目说明文件的那句口令。它只出现在 ``project_context`` 节里，
#: 模型复述出来就说明这一节确实到了请求里。
MARKER = "PROJECT-CONTEXT-OK"

#: bash 要打印的字符串。它只可能来自工具结果，不来自提示词。
TOOL_MARKER = "LOADOUT-OK"

AGENTS_MD = f"""# 本项目的规定

- 每次回答的第一行必须单独写 {MARKER}，不要加任何前缀。
- 之后的回答保持一句话。
"""


def live_models() -> Models:
    provider = OpenAICompatProvider(
        OpenAICompatConfig(base_url=DEEPSEEK.base_url),
        provider_id=DEEPSEEK.provider,
        env_keys=(API_KEY_ENV,),
        models=(DEEPSEEK,),
    )
    models = Models(auth=EnvAuthResolver())
    models.set_provider(provider)
    return models


def to_llm(messages: list[AgentMessage]) -> list[Message]:
    return [
        message
        for message in messages
        if isinstance(message, (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage))
    ]


def text_of(message: AssistantMessage | ToolResultMessage) -> str:
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


def tool_names(message: AssistantMessage) -> list[str]:
    return [block.name for block in message.content if isinstance(block, ToolCall)]


def system_messages(messages: Sequence[AgentMessage]) -> list[SystemMessage]:
    return [message for message in messages if isinstance(message, SystemMessage)]


async def test_live_prompt_sections_and_tool_loadout() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "AGENTS.md").write_text(AGENTS_MD, encoding="utf-8")

        models = live_models()
        requests = {"n": 0}

        def counting_stream(model: Model, context: object, options: object) -> object:
            requests["n"] += 1
            if requests["n"] > MAX_REQUESTS:
                raise RuntimeError(f"实测请求数超过上限 {MAX_REQUESTS}，已中止")
            return models.stream(model, context, options)  # type: ignore[arg-type]

        read_tool = create_read_tool(str(root))
        bash_tool = create_bash_tool(
            str(root), output_store=ToolOutputStore(str(root / "tool-outputs"))
        )

        # 首条系统消息同时承担两件事：提示词分节 + 工具声明（PLAN §1.6-6）。
        sections = build_system_prompt_sections(
            cwd=str(root),
            selected_tools=["read"],
            tool_snippets=PROMPT_SNIPPETS,
            tool_guidelines=PROMPT_GUIDELINES,
            context_files=load_project_context_files(str(root)),
        )
        assert "project_context" in sections, "没有读到 AGENTS.md，实测前提不成立"
        context = AgentContext(
            messages=[
                SystemMessage(
                    timestamp=0,
                    content="",
                    sections=sections,
                    tools_added=tool_declarations([read_tool]),
                )
            ],
            tools=[read_tool],
        )
        config = AgentLoopConfig(
            model=DEEPSEEK,
            convert_to_llm=to_llm,
            stream_options=SimpleStreamOptions(max_tokens=MAX_TOKENS, temperature=0.0),
        )

        # ① 第一次：只有 read 可用。模型应当复述项目说明文件里的口令。
        stream = agent_loop(
            [UserMessage(timestamp=0, content="用一句话说明这个仓库在做什么。")],
            context,
            config,
            stream_fn=counting_stream,  # type: ignore[arg-type]
        )
        async with asyncio.timeout(300):
            async for _event in stream:
                pass
        first = await stream.result()

        first_answer = first[-1]
        assert isinstance(first_answer, AssistantMessage)
        assert first_answer.stop_reason == "stop", first_answer.error_message
        first_text = text_of(first_answer)
        assert MARKER in first_text, first_text
        # 只有 read 可用时，模型不会去调用 bash（它还不知道 bash 存在）。
        assert tool_names(first_answer) == []

        # ② 第二次：把可执行集合换成 read + bash，让循环去声明新增的 bash。
        context = AgentContext(
            messages=[*context.messages, *first],
            tools=[read_tool, bash_tool],
        )
        stream = agent_loop(
            [
                UserMessage(
                    timestamp=1,
                    content=f"用 bash 运行 `echo {TOOL_MARKER}`，然后原样告我它打印了什么。",
                )
            ],
            context,
            config,
            stream_fn=counting_stream,  # type: ignore[arg-type]
        )
        async with asyncio.timeout(300):
            async for _event in stream:
                pass
        second = await stream.result()

        # ③ 转录里的声明链：第一条系统消息声明 read，后面某条补丁声明 bash。
        declared = [
            tool.name
            for message in system_messages([*context.messages, *second])
            for tool in message.tools_added or []
        ]
        assert declared == ["read", "bash"], declared

        patch = next(
            message
            for message in system_messages(second)
            if any(tool.name == "bash" for tool in message.tools_added or [])
        )
        assert patch.content == "", "工具补丁不该带正文"
        assert [item.name for item in patch.tools_removed or []] == []
        # 补丁出现在第二轮的用户消息之前。
        assistant_messages = [m for m in second if isinstance(m, AssistantMessage)]
        assert [name for m in assistant_messages for name in tool_names(m)] == ["bash"]

        results = [message for message in second if isinstance(message, ToolResultMessage)]
        assert results, "模型没有调用工具"
        assert results[0].is_error is False, text_of(results[0])
        assert TOOL_MARKER in text_of(results[0])

        # ④ 重放不变式：转录重放出来的工具集等于可执行集合。
        replayed = [tool.name for tool in get_current_tools([*context.messages, *second])]
        assert replayed == ["read", "bash"], replayed

        final_answer = second[-1]
        assert isinstance(final_answer, AssistantMessage)
        assert final_answer.stop_reason == "stop"
        assert MARKER in text_of(final_answer), text_of(final_answer)

        usage = [
            message.usage for message in [*first, *second] if isinstance(message, AssistantMessage)
        ]
        print(
            f"\n[live] requests={requests['n']} "
            f"declared={declared} patch_tools={[t.name for t in patch.tools_added or []]} "
            f"used={[name for m in assistant_messages for name in tool_names(m)]} "
            f"prompt_tokens={[item.input + item.cache_read for item in usage]} "
            f"output_tokens={[item.output for item in usage]} "
            f"tool_output={text_of(results[0])!r}"
        )
