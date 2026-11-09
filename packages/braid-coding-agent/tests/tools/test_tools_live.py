"""真实端点实测：模型用真实的 read / edit / bash 改一个真实文件（DeepSeek）。

这是本项目会花真钱的测试之一，默认被 ``-m "not network"`` 排除（见 ``pyproject.toml``）：

```bash
uv run --env-file .env pytest \
    packages/braid-coding-agent/tests/tools/test_tools_live.py -m network -q -s
```

**请求预算：5 次（硬上限）。** 典型路径是 4 次——读文件、改文件、跑命令确认、
一句话汇报；第 5 次留给模型多做一次确认。超过第 5 次时 ``stream_fn`` 直接抛错，
让 run 立刻失败，避免继续烧 token。

离线测试（``test_read.py`` / ``test_edit.py`` / ``test_bash.py``）证明不了三件事：

1. **工具声明送到真实端点后模型真的会用**：``tools_added`` → 请求体 ``tools`` 数组
   这条链路错一个字段，模型就开始"凭空编造文件内容"；
2. **模型写的参数能通过我们的 schema 校验**：``edits[].oldText`` 这种嵌套结构，
   真实模型经常写成 JSON 字符串或单对象；
3. **改完的文件是模型看到的那一份**：``edit`` 的匹配跑在真实文件上，
   测试里构造的字符串证明不了这一点。
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path

import pytest

from braid_agent import AgentContext, AgentLoopConfig, AgentMessage, agent_loop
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
)
from braid_coding_agent.tools import create_encoding_tools, tool_declarations
from braid_coding_agent.tools.output_store import ToolOutputStore

pytestmark = pytest.mark.network

#: 实测用的模型条目。DeepSeek Chat 支持 function calling，参数也是多帧到达的。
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

PROMPT = (
    "工作区里有 notes.txt。请按顺序完成，不要跳步：\n"
    "1) 用 read 读取 notes.txt；\n"
    "2) 用 edit 把其中的 TODO 改成 DONE（oldText 要逐字照抄文件里的内容）；\n"
    "3) 用 bash 运行 cat notes.txt 确认改动落盘；\n"
    "4) 用一句中文汇报结果。"
)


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


async def test_live_read_edit_bash_workflow() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        target = root / "notes.txt"
        target.write_text("# 待办\n- 修 TODO 标记\n- 保持缩进\n", encoding="utf-8")

        tools = create_encoding_tools(
            str(root), output_store=ToolOutputStore(str(root / "tool-outputs"))
        )
        models = live_models()
        requests = {"n": 0}

        def counting_stream(model: Model, context: object, options: object) -> object:
            requests["n"] += 1
            if requests["n"] > MAX_REQUESTS:
                raise RuntimeError(f"实测请求数超过上限 {MAX_REQUESTS}，已中止")
            return models.stream(model, context, options)  # type: ignore[arg-type]

        context = AgentContext(
            messages=[
                SystemMessage(
                    timestamp=0,
                    content=(
                        "你是一个严谨的编码助手。改动文件必须使用 edit 工具，"
                        "不要用 write 重写整个文件。回答保持一句话。"
                    ),
                    tools_added=tool_declarations(tools),
                )
            ],
            tools=tools,
        )
        config = AgentLoopConfig(
            model=DEEPSEEK,
            convert_to_llm=to_llm,
            stream_options=SimpleStreamOptions(max_tokens=MAX_TOKENS, temperature=0.0),
        )

        stream = agent_loop(
            [UserMessage(timestamp=0, content=PROMPT)],
            context,
            config,
            stream_fn=counting_stream,  # type: ignore[arg-type]
        )
        async with asyncio.timeout(300):
            async for _event in stream:
                pass
        messages = await stream.result()

        # ① 预算：真的没有超
        assert requests["n"] <= MAX_REQUESTS, f"请求数 {requests['n']} 超过上限"

        # ② 文件真的被改了，而且只改了 TODO 这一处
        final_text = target.read_text(encoding="utf-8")
        assert "DONE" in final_text
        assert "TODO" not in final_text
        assert final_text == "# 待办\n- 修 DONE 标记\n- 保持缩进\n"

        # ③ 转录形状：每次工具调用都有对应的结果消息
        roles = [message.role for message in messages]
        assert roles.count("toolResult") >= 2
        results = [message for message in messages if isinstance(message, ToolResultMessage)]
        assert all(result.is_error is False for result in results), [
            text_of(result) for result in results if result.is_error
        ]

        # ④ 工具按预期的顺序被使用：read → edit → bash
        used = [
            name
            for message in messages
            if isinstance(message, AssistantMessage)
            for name in tool_names(message)
        ]
        assert used == ["read", "edit", "bash"], used

        # ⑤ read 拿到的确实是文件内容，bash 看到的是改后的内容
        read_result = results[0]
        assert "修 TODO 标记" in text_of(read_result)
        bash_result = results[-1]
        assert "修 DONE 标记" in text_of(bash_result)

        # ⑥ 最后一次回答是纯文本（没有工具调用）
        answer = messages[-1]
        assert isinstance(answer, AssistantMessage)
        assert answer.stop_reason == "stop"
        assert text_of(answer).strip()

        usage = [message.usage for message in messages if isinstance(message, AssistantMessage)]
        print(
            f"\n[live] requests={requests['n']} tools={used} "
            f"prompt_tokens={[item.input + item.cache_read for item in usage]} "
            f"output_tokens={[item.output for item in usage]} "
            f"file={final_text!r} answer={text_of(answer)!r}"
        )
