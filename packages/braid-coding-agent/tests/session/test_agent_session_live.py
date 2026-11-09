"""真实端点实测：``AgentSession`` 的持久化、恢复与模型切换（DeepSeek）。

这是会花真钱的测试，默认被 ``-m "not network"`` 排除。运行方式：

```bash
uv run --env-file .env pytest \
    packages/braid-coding-agent/tests/session/test_agent_session_live.py -m network -q -s
```

**请求预算：4 次**（由 :class:`RequestBudget` 在代码里强制执行，超了立刻失败）。
第 1 次提问会产生两轮请求（工具调用 + 基于结果的回答），所以三次 ``prompt`` 共四次。

离线测试已经覆盖了落盘时机、恢复、补丁与模型选择的每个分支；这里要证明的是三件只有
真端点才能证明的事：

1. **工具结果真的成了消息**：模型的回答引用了 ``read`` 读到的内容，说明工具结果既进了
   转录，也在落盘后仍能被下一轮请求看见。
2. **恢复带着历史**：第 2 次请求前会话从磁盘重新打开（全新的 SessionManager 与
   AgentSession），``usage.input`` 明显大于第 1 次，说明历史确实发出去了。
3. **换模型对下一次请求生效**：``set_model`` 之后那条助手消息的 ``model`` 是新模型，
   历史消息仍写着旧模型名。
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from collections.abc import Sequence
from pathlib import Path

import pytest

from braid_agent import Agent, AgentTool
from braid_ai import (
    AssistantMessage,
    Model,
    ModelCost,
    Models,
    OpenAICompatConfig,
    OpenAICompatProvider,
    SimpleStreamOptions,
    StreamOptions,
    SystemMessage,
    TextContent,
    ToolResultMessage,
    TranscriptContext,
)
from braid_ai.event_stream import AssistantMessageEventStream
from braid_ai.utils.clock import SystemClock
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.session import (
    AgentSession,
    ModelChangeEntry,
    PromptBuilder,
    SessionManager,
    SessionMessageEntry,
    ThinkingLevelChangeEntry,
)
from braid_coding_agent.tools import PROMPT_GUIDELINES, PROMPT_SNIPPETS, create_read_tool

pytestmark = pytest.mark.network

BASE_URL = "https://api.deepseek.com/v1"
API_KEY_ENV = "DEEPSEEK_API_KEY"

#: 两个模型都由控制台提供（``GET /models`` 实测返回这两个 id）。两者都能返回
#: ``reasoning_content``，所以 ``reasoning=True``；单价未知，留零。
FLASH = Model(
    id="deepseek-flash",
    name="DeepSeek Flash",
    api="openai-completions",
    provider="deepseek",
    base_url=BASE_URL,
    reasoning=True,
    input=["text"],
    cost=ModelCost(),
    context_window=128_000,
    max_tokens=8192,
)
PRO = Model(
    id="deepseek-v4-pro",
    name="DeepSeek V4 Pro",
    api="openai-completions",
    provider="deepseek",
    base_url=BASE_URL,
    reasoning=True,
    input=["text"],
    cost=ModelCost(),
    context_window=128_000,
    max_tokens=8192,
)

#: 一次回答留够空间：思考模型的 reasoning token 也算在 max_tokens 里。
MAX_TOKENS = 800

#: 四次请求的上限。超过说明测试写错了（例如某个 prompt 意外多跑了一轮）。
REQUEST_BUDGET = 4


class RequestBudget:
    """模型请求计数器：到上限就抛错，避免"测试写错→烧掉几十次请求"。"""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self.used = 0

    def charge(self) -> None:
        self.used += 1
        if self.used > self._limit:
            raise RuntimeError(f"实测请求数超过预算 {self._limit} 次，测试中止")


def require_key() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")


def live_models() -> Models:
    provider = OpenAICompatProvider(
        OpenAICompatConfig(base_url=BASE_URL),
        provider_id="deepseek",
        env_keys=(API_KEY_ENV,),
        models=(FLASH, PRO),
    )
    models = Models()
    models.set_provider(provider)
    return models


def text_of(message: object) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    return "".join(
        block.text
        for block in content  # type: ignore[attr-defined]
        if isinstance(block, TextContent)
    )


def build_session(
    models: Models,
    budget: RequestBudget,
    manager: SessionManager,
    workspace: str,
) -> AgentSession:
    """新造一个 AgentSession：每次恢复都从零组装，不共享任何内存状态。"""

    def stream_fn(
        model: Model, context: TranscriptContext, options: StreamOptions | None
    ) -> AssistantMessageEventStream:
        budget.charge()
        return models.stream(model, context, options)

    read: AgentTool = create_read_tool(workspace)
    builder = PromptBuilder(
        cwd=workspace,
        tools=[read],
        tool_snippets={"read": PROMPT_SNIPPETS["read"]},
        tool_guidelines={"read": PROMPT_GUIDELINES["read"]},
        append_system_prompt="用中文回答，一次只说一句话。",
        clock=SystemClock(),
    )
    agent = Agent(
        stream_fn=stream_fn,
        model=FLASH,
        convert_to_llm=convert_to_llm,
        stream_options=_options(),
    )
    return AgentSession(
        agent=agent,
        session=manager,
        models=models,
        prompt_builder=builder,
        clock=SystemClock(),
    )


def _options() -> SimpleStreamOptions:
    return SimpleStreamOptions(max_tokens=MAX_TOKENS, temperature=0.0)


def message_entries(manager: SessionManager) -> list[SessionMessageEntry]:
    return [entry for entry in manager.get_entries() if isinstance(entry, SessionMessageEntry)]


def roles(messages: Sequence[object]) -> list[str]:
    return [getattr(message, "role", "?") for message in messages]


async def test_live_session_persists_restores_and_switches_models() -> None:
    require_key()
    models = live_models()
    budget = RequestBudget(REQUEST_BUDGET)
    marker = "会话编排是这一片的主角"

    async with asyncio.timeout(300):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "ws"
            workspace.mkdir()
            (workspace / "notes.txt").write_text(
                f"第一行：{marker}。\n第二行：所有消息都要落盘。\n", encoding="utf-8"
            )
            session_dir = Path(tmp) / "sessions"
            manager = SessionManager.create(str(workspace), str(session_dir))

            # ---- 请求 1 + 2：工具调用 + 基于结果的回答
            session = build_session(models, budget, manager, str(workspace))
            await session.prompt(
                "请调用 read 工具读取 notes.txt 的全部内容，然后用一句话概括它说了什么。"
            )
            session_file = manager.get_session_file()
            assert session_file is not None and os.path.exists(session_file)

            entries = message_entries(manager)
            assert roles([entry.message for entry in entries]) == [
                "system",
                "user",
                "assistant",
                "toolResult",
                "assistant",
            ]
            tool_result = entries[3].message
            assert isinstance(tool_result, ToolResultMessage)
            assert tool_result.is_error is False
            assert marker in text_of(tool_result), "read 工具没有读到真实文件"
            first_answer = entries[4].message
            assert isinstance(first_answer, AssistantMessage)
            assert first_answer.stop_reason == "stop"
            assert text_of(first_answer).strip()
            input_1 = first_answer.usage.input
            assert input_1 > 0

            # ---- 恢复：全新的 Manager 与 AgentSession，从磁盘读回
            resumed_manager = SessionManager.open(session_file)
            resumed = build_session(models, budget, resumed_manager, str(workspace))
            assert roles(resumed.agent.state.messages) == [
                "system",
                "user",
                "assistant",
                "toolResult",
                "assistant",
            ]
            assert resumed.model.id == FLASH.id

            # ---- 请求 3：带着历史追问
            await resumed.prompt("刚才那个文件里，第一行说了什么？原样引用它。")
            second = resumed_manager.build_context().messages[-1]
            assert isinstance(second, AssistantMessage)
            assert second.stop_reason == "stop"
            input_2 = second.usage.input
            assert input_2 > input_1, f"恢复后的请求没有带上历史：{input_1} -> {input_2}"

            # ---- 请求 4：换模型 + 换思考级别
            await resumed.set_model("deepseek", PRO.id)
            await resumed.set_thinking_level("high")
            assert resumed.thinking_level == "high"
            await resumed.prompt("用一句话说明你现在是哪一个模型在回答。")

            third = resumed.agent.state.messages[-1]
            assert isinstance(third, AssistantMessage)
            assert third.stop_reason == "stop"
            assert third.model == PRO.id
            assert third.provider == "deepseek"
            assert text_of(third).strip()

            changes = [
                entry
                for entry in resumed_manager.get_entries()
                if isinstance(entry, ModelChangeEntry)
            ]
            assert [(entry.provider, entry.model_id) for entry in changes] == [("deepseek", PRO.id)]
            levels = [
                entry.thinking_level
                for entry in resumed_manager.get_entries()
                if isinstance(entry, ThinkingLevelChangeEntry)
            ]
            assert levels == ["high"]
            # 历史助手消息仍写着旧模型名
            history = [
                message
                for message in resumed.agent.state.messages
                if isinstance(message, AssistantMessage)
            ]
            assert {message.model for message in history} == {FLASH.id, PRO.id}

            system_messages = [
                message
                for message in resumed.agent.state.messages
                if isinstance(message, SystemMessage)
            ]
            assert len(system_messages) == 1, "同一次会话不该重复写系统消息基线"

            print(f"\n[live] 请求数 {budget.used}/{REQUEST_BUDGET}（含工具往返）")
            print(f"[live] usage.input：{input_1} -> {input_2}")
            print(f"[live] 回答 1：{text_of(first_answer)!r}")
            print(f"[live] 回答 2：{text_of(second)!r}")
            print(f"[live] 回答 3（{third.model}，thinking=high）：{text_of(third)!r}")
            file_lines = Path(session_file).read_text(encoding="utf-8").splitlines()
            print(f"[live] 会话文件 {len(file_lines)} 行")
