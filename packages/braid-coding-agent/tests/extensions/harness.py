"""扩展测试的共享装配：一个接在扩展运行时上的会话，外加请求观察记录。

全部离线：Faux Provider + FakeClock + 真实会话文件。工具真的被执行、事件真的被分发、
提示词差分真的算过——只有模型是脚本化的。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from braid_agent import Agent, AgentTool, AgentToolResult
from braid_ai import (
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    JsonValue,
    Model,
    ModelCost,
    Models,
    TextContent,
    faux_message,
)
from braid_ai.transcript import get_current_system_text, get_current_tools
from braid_ai.types import StreamOptions, TranscriptContext
from braid_coding_agent.compaction import CompactionSettings
from braid_coding_agent.extensions import (
    Extension,
    ExtensionAPI,
    ExtensionError,
    ExtensionRunner,
    InlineExtension,
)
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.session import (
    AgentSession,
    CompactionEntry,
    PromptBuilder,
    SessionManager,
    SessionMessageEntry,
)

T0 = 1_760_000_000_000
CHUNK = (4, 4)
#: 手动压缩测试的轮次体积（与会话级压缩测试同一取值）。
BIG_PROMPT = "q" * 160

ECHO_SCHEMA: dict[str, JsonValue] = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
    "additionalProperties": False,
}


def model(*, context_window: int = 128_000) -> Model:
    return Model(
        id="faux-1",
        name="faux-1",
        api="faux",
        provider="faux",
        base_url="http://localhost:0",
        reasoning=False,
        input=["text"],
        cost=ModelCost(),
        context_window=context_window,
        max_tokens=4_096,
    )


def inline(
    name: str, activate: Callable[[ExtensionAPI], Awaitable[None] | None]
) -> InlineExtension:
    """写一个内联扩展。测试里九成扩展只有一个 ``activate`` 函数。"""
    return InlineExtension(name=name, activate_fn=activate)


def echo_tool(
    name: str = "echo",
    *,
    on_execute: Callable[[dict[str, JsonValue]], Awaitable[None] | None] | None = None,
) -> AgentTool:
    """一个把参数原样回显的工具。用它验证"扩展注册的工具真的能被执行"。"""

    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: object,
        on_update: object,
    ) -> AgentToolResult:
        del tool_call_id, signal, on_update
        if on_execute is not None:
            outcome = on_execute(args)
            if asyncio.iscoroutine(outcome):
                await outcome
        return AgentToolResult(content=[TextContent(text=f"echo:{args['text']}")])

    return AgentTool(
        name=name,
        label=name.title(),
        description="把参数原样回显，用于测试",
        parameters=ECHO_SCHEMA,
        execute=execute,
    )


def roles(messages: Sequence[object]) -> list[str]:
    return [message.role for message in messages]  # type: ignore[attr-defined]


def text_of(message: object) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    return "".join(
        block.text
        for block in content  # type: ignore[attr-defined]
        if isinstance(block, TextContent)
    )


@dataclass(slots=True)
class Request:
    """一次真实发生的模型请求：模型看到了什么。

    ``tool_names`` 是这次请求里**声明**的工具（从系统消息重放得到），
    ``system_text`` 是重放出来的提示词全文。扩展加工具、改提示词、卸工具，都要在
    这里留下可断言的痕迹。
    """

    roles: list[str]
    texts: list[str]
    tool_names: list[str]
    system_text: str


@dataclass(slots=True)
class Harness:
    """一个接在扩展运行时上的会话，外加请求与事件观察记录。"""

    clock: FakeClock
    faux: FauxProvider
    models: Models
    manager: SessionManager
    runner: ExtensionRunner
    session: AgentSession
    requests: list[Request] = field(default_factory=list[Request])
    events: list[object] = field(default_factory=list[object])
    extension_errors: list[ExtensionError] = field(default_factory=list[ExtensionError])

    @classmethod
    async def build(
        cls,
        session_dir: Path,
        *,
        extensions: Sequence[Extension] = (),
        tools: Sequence[AgentTool] = (),
        compaction_settings: CompactionSettings | None = None,
        context_window: int = 128_000,
    ) -> Harness:
        clock = FakeClock(now=T0, monotonic=0)
        agent_model = model(context_window=context_window)
        faux = FauxProvider(chunk_size=CHUNK, clock=clock, models=(agent_model,))
        models = Models(auth=EnvAuthResolver({}))
        models.set_provider(faux)
        manager = SessionManager.create("/proj", str(session_dir), clock=clock)
        builder = PromptBuilder(
            cwd="/proj",
            tools=list(tools),
            tool_snippets={},
            tool_guidelines={},
            clock=clock,
        )
        runner = ExtensionRunner()
        for extension in extensions:
            await runner.load(extension)
        agent = Agent(
            stream_fn=models.stream,
            model=agent_model,
            clock=clock,
            convert_to_llm=convert_to_llm,
        )
        session = AgentSession(
            agent=agent,
            session=manager,
            models=models,
            prompt_builder=builder,
            clock=clock,
            compaction_settings=compaction_settings,
            extensions=runner,
        )
        harness = cls(
            clock=clock,
            faux=faux,
            models=models,
            manager=manager,
            runner=runner,
            session=session,
        )
        session.subscribe(harness._record_event)
        runner.on_error(harness.extension_errors.append)
        return harness

    def _record_event(self, event: object) -> None:
        self.events.append(event)

    def respond(self, *responses: object) -> None:
        """按顺序排脚本响应（消息或工厂）。到达时记录模型看到了什么。"""

        def scripted(response: object) -> Callable[..., object]:
            def factory(
                context: TranscriptContext,
                options: StreamOptions | None,
                state: object,
                request_model: Model,
            ) -> object:
                del options, state, request_model
                self.requests.append(
                    Request(
                        roles=roles(context.messages),
                        texts=[text_of(message) for message in context.messages],
                        tool_names=[tool.name for tool in get_current_tools(context.messages)],
                        system_text=get_current_system_text(context.messages),
                    )
                )
                return response

            return factory

        self.faux.set_responses([scripted(response) for response in responses])

    def event_types(self) -> list[str]:
        """事件类型序列（用 ``type`` 字段，与会话事件的 wire 名一致）。"""
        return [str(getattr(event, "type", type(event).__name__)) for event in self.events]

    def compaction_entries(self) -> list[CompactionEntry]:
        """会话文件里的压缩条目。"""
        return [entry for entry in self.manager.get_entries() if isinstance(entry, CompactionEntry)]

    def system_messages(self) -> list[object]:
        """会话文件里的系统消息，按写入顺序。"""
        return [
            entry.message
            for entry in self.manager.get_entries()
            if isinstance(entry, SessionMessageEntry) and entry.message.role == "system"
        ]

    async def prompt(self, text: str) -> None:
        async with asyncio.timeout(10):
            await self.session.prompt(text)


__all__ = [
    "BIG_PROMPT",
    "CHUNK",
    "ECHO_SCHEMA",
    "T0",
    "Harness",
    "Request",
    "echo_tool",
    "faux_message",
    "inline",
    "model",
    "roles",
    "text_of",
]
