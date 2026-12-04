"""契约测试：``AgentSession`` 的编排、落盘、恢复与模型选择。

八组断言，对应这一层新增的八条规则：

1. **落盘时机**：用户消息在请求之前就进了会话文件；助手消息在 ``message_end`` 进；
   工具结果与助手消息一起构成可重放的转录。
2. **恢复是投影**：重开一个会话文件、新建 AgentSession，转录等于 ``build_context``，
   下一轮请求真的带上了历史。
3. **选择可重放**：换模型写 ``model_change``、换思考级别写 ``thinking_level_change``，
   恢复时读得回来；历史助手消息保留当时的模型名。
4. **提示词是补丁**：分节变了就写一条系统消息补丁，插在用户消息之前。
5. **会话级事件**：``agent_settled`` 在 ``agent_end`` 之后，且是最后一个。
6. **队列**：``steer`` 排队的文本在真正送达时从待办清单里消失，并广播 ``queue_update``。
7. **释放**：``dispose`` 可重复调用，之后再 ``prompt`` 直接报错。
8. **订阅者异常**：会话监听器抛错让整次 run 进入失败处理，状态复位，后面的监听器
   收不到那条事件。

全部离线：Faux Provider + FakeClock + 临时目录里的真实会话文件。
"""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from braid_agent import Agent, AgentTool, AgentToolResult
from braid_ai import (
    AssistantMessage,
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    JsonValue,
    Model,
    ModelCost,
    Models,
    StreamOptions,
    SystemMessage,
    TextContent,
    TranscriptContext,
    UserMessage,
    faux_message,
    faux_tool_call,
)
from braid_ai.transcript import get_current_system_text
from braid_coding_agent.config import AgentConfig
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.session import (
    AgentSession,
    AgentSettledEvent,
    CompactionEntry,
    ModelChangedEvent,
    ModelChangeEntry,
    PromptBuilder,
    QueueUpdateEvent,
    SessionManager,
    SessionMessageEntry,
    ThinkingLevelChangedEvent,
    ThinkingLevelChangeEntry,
)
from braid_coding_agent.session.agent_session import SessionEvent

T0 = 1_760_000_000_000
CHUNK = (4, 4)

READ_SCHEMA: dict[str, JsonValue] = {
    "type": "object",
    "properties": {"path": {"type": "string"}},
    "required": ["path"],
    "additionalProperties": False,
}

SYSTEM_APPEND = "回答只用一句话。"


@pytest.fixture()
def workdir() -> Iterator[Path]:
    """每个测试一个临时目录。用 ``tempfile`` 而不是 ``tmp_path``：与仓库其余测试一致。"""
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


def model(
    model_id: str,
    *,
    reasoning: bool,
    default_effort: str | None = None,
) -> Model:
    return Model(
        id=model_id,
        name=model_id,
        api="faux",
        provider="faux",
        base_url="http://localhost:0",
        reasoning=reasoning,
        input=["text"],
        cost=ModelCost(),
        context_window=128_000,
        max_tokens=4096,
        default_effort=default_effort,  # type: ignore[arg-type]
    )


@dataclass(slots=True)
class Request:
    """一次真实发生的模型请求：发给谁、带了什么。"""

    model: str
    reasoning: str | None
    roles: list[str]
    texts: list[str]
    session_roles_at_request: list[str]


def text_of(message: object) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    return "".join(
        block.text
        for block in content  # type: ignore[attr-defined]
        if isinstance(block, TextContent)
    )


def roles(messages: Sequence[object]) -> list[str]:
    return [message.role for message in messages]  # type: ignore[attr-defined]


def read_tool(on_execute: Callable[[], object] | None = None) -> AgentTool:
    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        del tool_call_id, signal, on_update
        if on_execute is not None:
            outcome = on_execute()
            if asyncio.iscoroutine(outcome):
                await outcome
        return AgentToolResult(content=[TextContent(text=f"{args['path']}: 第一行")])

    return AgentTool(
        name="read",
        label="Read",
        description="读取一个文本文件",
        parameters=READ_SCHEMA,
        execute=execute,
    )


@dataclass(slots=True)
class Harness:
    """一个接在 Faux Provider 上的会话，外加每次请求的观察记录。"""

    clock: FakeClock
    faux: FauxProvider
    models: Models
    manager: SessionManager
    builder: PromptBuilder
    session: AgentSession
    requests: list[Request] = field(default_factory=list[Request])

    @classmethod
    def build(
        cls,
        session_dir: Path,
        *,
        tools: Sequence[AgentTool] = (),
        manager: SessionManager | None = None,
        cwd: str = "/proj",
        append_system_prompt: str = SYSTEM_APPEND,
        effort: str | None = None,
        config: AgentConfig | None = None,
    ) -> Harness:
        clock = FakeClock(now=T0, monotonic=0)
        faux = FauxProvider(
            chunk_size=CHUNK,
            clock=clock,
            models=(
                model("faux-1", reasoning=False),
                model("faux-2", reasoning=True, default_effort="medium"),
            ),
        )
        models = Models(auth=EnvAuthResolver({}))
        models.set_provider(faux)

        opened = (
            manager
            if manager is not None
            else SessionManager.create(cwd, str(session_dir), clock=clock)
        )
        builder = PromptBuilder(
            cwd=cwd,
            tools=list(tools),
            tool_snippets={"read": "读取一个文本文件"},
            tool_guidelines={"read": ("读之前先确认路径存在",)},
            append_system_prompt=append_system_prompt,
            clock=clock,
        )
        agent = Agent(
            stream_fn=models.stream,
            model=faux.get_model("faux-1"),
            clock=clock,
            convert_to_llm=convert_to_llm,
        )
        session = AgentSession(
            agent=agent,
            session=opened,
            models=models,
            prompt_builder=builder,
            clock=clock,
            effort=effort,  # type: ignore[arg-type]
            config=config,
        )
        return cls(
            clock=clock,
            faux=faux,
            models=models,
            manager=opened,
            builder=builder,
            session=session,
        )

    def respond(self, *responses: AssistantMessage) -> None:
        """把固定响应排进脚本，并在每次请求时记录"模型看到了什么"。"""

        def scripted(response: AssistantMessage) -> Callable[..., AssistantMessage]:
            def factory(
                context: TranscriptContext,
                options: StreamOptions | None,
                state: object,
                request_model: Model,
            ) -> AssistantMessage:
                del state
                self.requests.append(
                    Request(
                        model=request_model.id,
                        reasoning=getattr(options, "reasoning", None),
                        roles=roles(context.messages),
                        texts=[text_of(message) for message in context.messages],
                        session_roles_at_request=roles(self.manager.build_context().messages),
                    )
                )
                return response

            return factory

        self.faux.set_responses([scripted(response) for response in responses])

    def respond_with(self, *factories: Callable[..., object]) -> None:
        """直接给动态工厂（需要等待取消或按上下文决定响应时用）。"""
        self.faux.set_responses(list(factories))  # type: ignore[arg-type]

    async def prompt(self, text: str) -> None:
        async with asyncio.timeout(10):
            await self.session.prompt(text)

    def message_entries(self) -> list[SessionMessageEntry]:
        return [
            entry for entry in self.manager.get_entries() if isinstance(entry, SessionMessageEntry)
        ]

    def recorded_roles(self) -> list[str]:
        """会话文件里按顺序记下的消息角色。"""
        return roles([entry.message for entry in self.message_entries()])

    def file_lines(self) -> list[str]:
        path = self.manager.get_session_file()
        assert path is not None
        return Path(path).read_text(encoding="utf-8").splitlines()

    def reload(self) -> SessionManager:
        path = self.manager.get_session_file()
        assert path is not None
        # 模拟"进程重启后重新打开"：同一个文件只能有一个写入者，
        # 交接之前把旧管理器的锁放掉。
        self.manager.release_lock()
        return SessionManager.open(path, clock=self.clock)


# ------------------------------------------------------- 1. 落盘时机与内容


async def test_prompt_persists_system_user_and_assistant(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions")
    harness.respond(faux_message("一句话回答"))

    await harness.prompt("在吗")

    # 头 + system + user + assistant
    assert len(harness.file_lines()) == 4
    assert harness.recorded_roles() == ["system", "user", "assistant"]


async def test_user_message_reaches_the_file_before_the_request(workdir: Path) -> None:
    """请求发出时用户消息已经在文件里：进程崩在长请求中途，用户的话不丢。"""
    harness = Harness.build(workdir / "sessions")
    harness.respond(faux_message("好"))

    await harness.prompt("这句话必须先落盘")

    assert harness.requests[0].session_roles_at_request == ["system", "user"]


async def test_tool_results_are_persisted_and_survive_reload(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions", tools=[read_tool()])
    harness.respond(
        faux_message(
            [faux_tool_call("read", {"path": "a.txt"}, id="call_1")], stop_reason="toolUse"
        ),
        faux_message("读到了"),
    )

    await harness.prompt("读 a.txt")

    context = harness.reload().build_context()
    assert roles(context.messages) == ["system", "user", "assistant", "toolResult", "assistant"]
    tool_result = context.messages[3]
    assert text_of(tool_result) == "a.txt: 第一行"
    assert tool_result.tool_call_id == "call_1"
    assert tool_result.is_error is False
    # 第 2 次请求里模型看得到工具结果
    assert harness.requests[1].roles == ["system", "user", "assistant", "toolResult"]


async def test_dispose_hands_the_session_file_back(workdir: Path) -> None:
    """``dispose()`` 是会话文件的交接点：锁要在它返回时已经放开。"""
    harness = Harness.build(workdir / "sessions")
    harness.respond(faux_message("答一句"))

    await harness.prompt("问一句")
    path = harness.manager.get_session_file()
    assert path is not None
    assert harness.manager.is_locked is True

    await harness.session.dispose()

    assert harness.manager.is_locked is False
    reopened = SessionManager.open(path, clock=harness.clock)
    assert reopened.get_entry_count() == harness.manager.get_entry_count()
    reopened.release_lock()


async def test_usage_totals_follow_the_assistant_messages(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions")
    harness.respond(faux_message("一"), faux_message("二"))

    await harness.prompt("第一句")
    await harness.prompt("第二句")

    assistants = [
        entry.message
        for entry in harness.message_entries()
        if isinstance(entry.message, AssistantMessage)
    ]
    assert len(assistants) == 2
    assert harness.session.usage.input == sum(item.usage.input for item in assistants)
    assert harness.session.usage.total_tokens > 0


# --------------------------------------------------------------- 2. 恢复


async def test_restored_session_continues_with_history(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions")
    harness.respond(faux_message("第一次回答"))
    await harness.prompt("第一个问题")

    resumed = Harness.build(workdir / "sessions", manager=harness.reload())
    assert roles(resumed.session.agent.state.messages) == ["system", "user", "assistant"]

    resumed.respond(faux_message("第二次回答"))
    await resumed.prompt("第二个问题")

    assert resumed.requests[0].roles == ["system", "user", "assistant", "user"]
    assert resumed.requests[0].texts[1:3] == ["第一个问题", "第一次回答"]
    assert len(resumed.file_lines()) == 6


# ----------------------------------------------------------- 3. 选择可重放


async def test_model_switch_writes_an_entry_and_routes_the_next_request(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions")
    harness.respond(faux_message("旧模型的回答"), faux_message("新模型的回答"))

    await harness.prompt("第一句")
    await harness.session.set_model("faux", "faux-2")
    await harness.prompt("第二句")

    assert harness.requests[0].model == "faux-1"
    assert harness.requests[1].model == "faux-2"
    changes = [
        entry for entry in harness.manager.get_entries() if isinstance(entry, ModelChangeEntry)
    ]
    assert [(entry.provider, entry.model_id) for entry in changes] == [("faux", "faux-2")]
    # 历史消息保留当时的模型名
    first = harness.session.agent.state.messages[2]
    assert isinstance(first, AssistantMessage)
    assert first.model == "faux-1"


async def test_model_switch_is_restored_from_the_session(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions")
    harness.respond(faux_message("一"))
    await harness.prompt("第一句")
    await harness.session.set_model("faux", "faux-2")

    resumed = Harness.build(workdir / "sessions", manager=harness.reload())

    assert resumed.session.model.id == "faux-2"


async def test_thinking_level_switch_is_clamped_and_recorded(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions")
    harness.respond(faux_message("一"), faux_message("二"))

    await harness.session.set_model("faux", "faux-2")  # reasoning=True
    await harness.session.set_thinking_level("high")
    await harness.prompt("用高阶思考")

    levels = [
        entry.thinking_level
        for entry in harness.manager.get_entries()
        if isinstance(entry, ThinkingLevelChangeEntry)
    ]
    assert levels == ["high"]
    assert harness.requests[0].reasoning == "high"

    # 换回不支持 reasoning 的模型：实际档位钳制到 off，用户选择 high 仍然保留。
    await harness.session.set_model("faux", "faux-1")
    await harness.prompt("再问一次")

    assert harness.session.thinking_level == "off"
    assert harness.session.effort == "high"
    assert harness.requests[1].reasoning is None
    levels = [
        entry.thinking_level
        for entry in harness.manager.get_entries()
        if isinstance(entry, ThinkingLevelChangeEntry)
    ]
    assert levels == ["high", "high"]


async def test_startup_effort_is_not_persisted_on_model_switch(workdir: Path) -> None:
    """启动参数与配置只影响本次进程；切换模型不能把它们写成会话选择。"""
    harness = Harness.build(workdir / "sessions", effort="high")

    await harness.session.set_model("faux", "faux-2")

    assert harness.session.effort == "high"
    assert harness.session.thinking_level == "high"
    levels = [
        entry.thinking_level
        for entry in harness.manager.get_entries()
        if isinstance(entry, ThinkingLevelChangeEntry)
    ]
    assert levels == []


async def test_effort_without_effective_change_is_still_recorded(workdir: Path) -> None:
    """用户选择了 high，即使当前模型实际只能 off，会话也要记住这个选择。"""
    harness = Harness.build(workdir / "sessions")

    await harness.session.set_effort("high")

    assert harness.session.thinking_level == "off"
    assert harness.session.effort == "high"
    levels = [
        entry.thinking_level
        for entry in harness.manager.get_entries()
        if isinstance(entry, ThinkingLevelChangeEntry)
    ]
    assert levels == ["high"]


async def test_auto_effort_uses_the_model_default(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions")
    harness.respond(faux_message("一"))

    await harness.session.set_model("faux", "faux-2")
    await harness.session.set_effort("auto")
    await harness.prompt("用默认档位")

    assert harness.session.effort == "auto"
    assert harness.session.thinking_level == "medium"
    assert harness.requests[0].reasoning == "medium"
    levels = [
        entry.thinking_level
        for entry in harness.manager.get_entries()
        if isinstance(entry, ThinkingLevelChangeEntry)
    ]
    assert levels == ["auto"]


async def test_auto_effort_is_re_resolved_after_a_model_switch(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions", effort="auto")
    events: list[SessionEvent] = []
    harness.session.subscribe(events.append)

    assert harness.session.effort == "auto"
    assert harness.session.thinking_level == "off"

    await harness.session.set_model("faux", "faux-2")

    assert harness.session.effort == "auto"
    assert harness.session.thinking_level == "medium"
    assert [event.type for event in events] == ["model_changed", "thinking_level_changed"]
    level = events[1]
    assert isinstance(level, ThinkingLevelChangedEvent)
    assert (level.previous, level.level) == ("off", "medium")

    await harness.session.set_model("faux", "faux-1")

    assert harness.session.effort == "auto"
    assert harness.session.thinking_level == "off"


async def test_auto_effort_uses_the_configured_model_effort_after_a_switch(workdir: Path) -> None:
    config = AgentConfig(providers=(), model_efforts={"faux/faux-2": "low"})
    harness = Harness.build(workdir / "sessions", effort="auto", config=config)

    await harness.session.set_model("faux", "faux-2")

    assert harness.session.effort == "auto"
    assert harness.session.thinking_level == "low"


async def test_auto_effort_falls_through_to_the_startup_value(workdir: Path) -> None:
    config = AgentConfig(providers=(), model_efforts={"faux/faux-2": "low"})
    harness = Harness.build(workdir / "sessions", effort="high", config=config)

    await harness.session.set_model("faux", "faux-2")
    await harness.session.set_effort("auto")

    assert harness.session.effort == "auto"
    assert harness.session.thinking_level == "high"


async def test_resumed_auto_effort_falls_through_to_the_startup_value(workdir: Path) -> None:
    config = AgentConfig(providers=(), model_efforts={"faux/faux-2": "low"})
    harness = Harness.build(workdir / "sessions", effort="low", config=config)
    harness.respond(faux_message("一"))
    await harness.prompt("第一句")
    await harness.session.set_model("faux", "faux-2")
    await harness.session.set_effort("auto")
    levels = [
        entry.thinking_level
        for entry in harness.manager.get_entries()
        if isinstance(entry, ThinkingLevelChangeEntry)
    ]
    assert levels == ["auto"]

    reopened = harness.reload()
    assert [
        entry.thinking_level
        for entry in reopened.get_branch()
        if isinstance(entry, ThinkingLevelChangeEntry)
    ] == ["auto"]

    resumed = Harness.build(
        workdir / "sessions",
        manager=reopened,
        effort="high",
        config=config,
    )

    assert resumed.session.effort == "auto"
    assert resumed.session.thinking_level == "high"


async def test_session_effort_is_restored_and_wins_over_the_startup_value(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions", effort="low")
    harness.respond(faux_message("一"))
    await harness.session.set_model("faux", "faux-2")
    await harness.session.set_effort("high")
    await harness.prompt("记住这个档位")

    resumed = Harness.build(
        workdir / "sessions",
        manager=harness.reload(),
        effort="low",
    )

    assert resumed.session.effort == "high"
    assert resumed.session.thinking_level == "high"


async def test_rewind_restores_the_effort_from_the_new_branch(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions", effort="auto")
    await harness.session.set_model("faux", "faux-2")
    await harness.session.set_effort("low")
    harness.respond(faux_message("一"))
    await harness.prompt("第一句")
    await harness.session.set_effort("high")
    assert harness.session.thinking_level == "high"

    target = next(
        entry.id
        for entry in harness.manager.get_branch()
        if isinstance(entry, SessionMessageEntry) and isinstance(entry.message, UserMessage)
    )
    harness.session.rewind_conversation(target, summary="回到选择高强度之前")

    assert harness.session.effort == "low"
    assert harness.session.thinking_level == "low"


async def test_rewind_without_an_effort_record_falls_back_to_the_model_default(
    workdir: Path,
) -> None:
    harness = Harness.build(workdir / "sessions", effort="auto")
    await harness.session.set_model("faux", "faux-2")
    harness.respond(faux_message("一"))
    await harness.prompt("第一句")
    await harness.session.set_effort("high")
    assert harness.session.thinking_level == "high"

    target = next(
        entry.id
        for entry in harness.manager.get_branch()
        if isinstance(entry, SessionMessageEntry) and isinstance(entry.message, UserMessage)
    )
    harness.session.rewind_conversation(target, summary="回到选择高强度之前")

    assert harness.session.effort == "auto"
    assert harness.session.thinking_level == "medium"


async def test_new_session_uses_the_startup_effort(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions", effort="auto")

    assert harness.session.effort == "auto"
    assert harness.session.thinking_level == "off"


async def test_unknown_recorded_effort_fails_on_resume(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions")
    harness.manager.append_message(UserMessage(timestamp=T0, content="早先的一问"))
    harness.manager.append_thinking_level_change("extreme")
    reloaded = harness.reload()
    assert any(
        isinstance(entry, ThinkingLevelChangeEntry) and entry.thinking_level == "extreme"
        for entry in reloaded.get_branch()
    )

    with pytest.raises(ValueError, match="未知的思考强度"):
        Harness.build(workdir / "sessions", manager=reloaded)


async def test_unknown_model_is_rejected(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions")

    with pytest.raises(ValueError, match="未知模型"):
        await harness.session.set_model("faux", "nope")


# --------------------------------------------------------- 4. 提示词补丁


async def test_changed_prompt_is_written_as_a_patch_before_the_user_message(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions")
    harness.respond(faux_message("一"))
    await harness.prompt("第一句")

    # 换一个工作目录再打开同一个会话：``cwd`` 分节变了
    resumed = Harness.build(workdir / "sessions", manager=harness.reload(), cwd="/elsewhere")
    resumed.respond(faux_message("换了目录"))
    await resumed.prompt("第二句")

    entries = resumed.message_entries()
    assert roles([entry.message for entry in entries]) == [
        "system",
        "user",
        "assistant",
        "system",
        "user",
        "assistant",
    ]
    patch = entries[3].message
    assert isinstance(patch, SystemMessage)
    assert list(patch.sections or {}) == ["cwd"]
    assert "/elsewhere" in (patch.sections or {})["cwd"] or ""
    # 补丁在第二条用户消息之前
    second_user = entries[4].message
    assert isinstance(second_user, UserMessage)
    assert text_of(second_user) == "第二句"
    # 重放整条转录：提示词里的 cwd 已经换成新目录
    replayed = get_current_system_text(
        [entry.message for entry in entries if isinstance(entry.message, SystemMessage)]
    )
    assert "/elsewhere" in replayed
    assert "/proj" not in replayed


async def test_unchanged_prompt_sends_no_patch(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions")
    harness.respond(faux_message("一"), faux_message("二"))

    await harness.prompt("第一句")
    await harness.prompt("第二句")

    assert harness.recorded_roles() == ["system", "user", "assistant", "user", "assistant"]


# ------------------------------------------------------------ 5. 会话事件


async def test_agent_settled_comes_after_agent_end_and_is_last(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions")
    harness.respond(faux_message("好"))
    seen: list[str] = []

    harness.session.subscribe(lambda event: seen.append(event.type))
    await harness.prompt("在吗")

    assert seen[0] == "agent_start"
    assert seen[-2:] == ["agent_end", "agent_settled"]
    assert seen.count("agent_settled") == 1


async def test_abort_marks_the_settled_event(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions")
    settled: list[bool] = []

    async def waits_for_cancel(
        context: TranscriptContext,
        options: StreamOptions | None,
        state: object,
        request_model: Model,
    ) -> AssistantMessage:
        del context, state, request_model
        signal = getattr(options, "signal", None)
        while signal is None or not signal.cancelled:
            await asyncio.sleep(0.005)
        return faux_message("被取消")

    harness.respond_with(waits_for_cancel)
    harness.session.subscribe(
        lambda event: (
            settled.append(event.aborted) if isinstance(event, AgentSettledEvent) else None
        )
    )

    task = asyncio.create_task(harness.session.prompt("开始"))
    async with asyncio.timeout(5):
        while not harness.session.is_streaming:
            await asyncio.sleep(0)
    await harness.session.abort()
    await asyncio.wait_for(task, 5)

    assert settled == [True]
    last = harness.session.agent.state.messages[-1]
    assert isinstance(last, AssistantMessage)
    assert last.stop_reason == "aborted"


# ---------------------------------------------------------------- 6. 队列


async def test_steering_is_delivered_at_the_turn_boundary(workdir: Path) -> None:
    holder: dict[str, AgentSession] = {}

    def steer() -> object:
        return holder["session"].steer("改读 b.txt")

    harness = Harness.build(workdir / "sessions", tools=[read_tool(steer)])
    holder["session"] = harness.session
    harness.respond(
        faux_message(
            [faux_tool_call("read", {"path": "a.txt"}, id="call_1")], stop_reason="toolUse"
        ),
        faux_message("改了"),
    )
    updates: list[tuple[list[str], list[str]]] = []

    def watch(event: SessionEvent) -> None:
        if isinstance(event, QueueUpdateEvent):
            updates.append((event.steering, event.follow_up))

    harness.session.subscribe(watch)
    await harness.prompt("读 a.txt")

    assert harness.session.get_steering_messages() == []
    assert harness.requests[1].texts[-1] == "改读 b.txt"
    assert updates == [(["改读 b.txt"], []), ([], [])]


async def test_follow_up_runs_after_the_agent_would_stop(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions")
    harness.respond(faux_message("一"), faux_message("二"))

    await harness.session.follow_up("再补一句")
    await harness.prompt("开始")

    assert harness.requests[1].texts[-1] == "再补一句"
    assert harness.session.get_follow_up_messages() == []


# --------------------------------------------------------- 7. 释放与选择事件


async def test_dispose_is_idempotent_and_blocks_prompt(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions")

    await harness.session.dispose()
    await harness.session.dispose()

    with pytest.raises(RuntimeError, match="disposed"):
        await harness.session.prompt("还在吗")


async def test_model_and_thinking_events_are_emitted(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions", effort="off")
    events: list[SessionEvent] = []
    harness.session.subscribe(events.append)

    await harness.session.set_model("faux", "faux-2")
    await harness.session.set_thinking_level("low")

    assert [event.type for event in events] == ["model_changed", "thinking_level_changed"]
    changed = events[0]
    assert isinstance(changed, ModelChangedEvent)
    assert changed.model.id == "faux-2"
    level = events[1]
    assert isinstance(level, ThinkingLevelChangedEvent)
    assert level.level == "low"


# ------------------------------------------------------ 8. 订阅者异常的边界


async def test_listener_error_fails_the_run_and_stops_delivery(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions")
    harness.respond(faux_message("不该看到这句"))
    after: list[str] = []

    def failing(event: SessionEvent) -> None:
        if event.type == "message_update":
            raise ValueError("listener boom")

    harness.session.subscribe(failing)
    harness.session.subscribe(lambda event: after.append(event.type))

    await harness.session.prompt("在吗")

    last = harness.session.agent.state.messages[-1]
    assert isinstance(last, AssistantMessage)
    assert last.stop_reason == "error"
    assert last.error_message == "listener boom"
    assert harness.session.is_streaming is False
    # 抛错那条事件没走到第二个监听器；收尾事件照常发出
    assert "message_update" not in after
    assert after[-1] == "agent_settled"


# ------------------------------------------------------- 附：压缩后的恢复


async def test_compaction_summary_is_restored_without_replaying_tools(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions", tools=[read_tool()])
    harness.respond(
        faux_message(
            [faux_tool_call("read", {"path": "a.txt"}, id="call_1")], stop_reason="toolUse"
        ),
        faux_message("读完了"),
        faux_message("压缩后继续"),
    )
    await harness.prompt("读 a.txt")

    harness.manager.append_compaction(summary="用户让我读 a.txt", tokens_before=900)
    await harness.prompt("压缩后的问题")

    resumed = Harness.build(workdir / "sessions", manager=harness.reload())
    projected = resumed.manager.build_context().messages
    assert roles(resumed.session.agent.state.messages) == roles(projected)
    assert roles(projected) == ["system", "compactionSummary", "user", "assistant"]
    assert any(isinstance(entry, CompactionEntry) for entry in resumed.manager.get_entries())
    # 摘要以 user 消息的形态进模型上下文，并带包裹标签
    converted = convert_to_llm(resumed.session.agent.state.messages)
    assert "<summary>" in text_of(converted[1])
