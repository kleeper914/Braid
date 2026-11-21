"""完成证据：改了文件没跑验证时追问一次，并给出"未验证"的结算。

六组断言：

1. **追问只发一次**：模型写文件后直接宣称"测试通过"，会话排一条 follow-up 要求它
   给出证据；它第二次仍然不跑，会话不再追问。
2. **验证命令压掉追问**：``bash`` 里跑了 ``uv run pytest`` 就不再追问，事件里的
   ``unverified`` 为假。
3. **失败的工具调用不算改动**：``edit`` 返回 ``is_error`` 时文件没动过，不该追问。
4. **没有 bash 就不追问**：无从验证的工具集里追问只会让模型编一条命令。
5. **没改文件就没有证据事件**：只读的 run 不产生噪音。
6. **失败收尾不追问**：run 以 ``error`` 结束时缺的是成功回合，不是验证。

另外附一张 ``is_verification_command`` 的正负样例表：这条判定的代价是"误判会把
没验证说成验证过"，所以两个方向都要钉住。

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
    TextContent,
    TranscriptContext,
    faux_message,
    faux_tool_call,
)
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.session import (
    AgentSession,
    CompletionEvidenceEvent,
    PromptBuilder,
    SessionEvent,
    SessionManager,
)
from braid_coding_agent.session.evidence import is_verification_command

T0 = 1_760_000_000_000
CHUNK = (4, 4)
REMINDER = "[braid] You changed"

PATH_SCHEMA: dict[str, JsonValue] = {
    "type": "object",
    "properties": {"path": {"type": "string"}},
    "required": ["path"],
    "additionalProperties": False,
}
COMMAND_SCHEMA: dict[str, JsonValue] = {
    "type": "object",
    "properties": {"command": {"type": "string"}},
    "required": ["command"],
    "additionalProperties": False,
}


@pytest.fixture()
def workdir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


def futile_tool(name: str, schema: dict[str, JsonValue], *, is_error: bool = False) -> AgentTool:
    """一个只回一句话的工具。参数名与真实工具一致（``path`` / ``command``）。"""

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        del tool_call_id, signal, on_update
        return AgentToolResult(
            content=[TextContent(text=f"{name} ok: {args}")],
            is_error=is_error,
        )

    return AgentTool(
        name=name,
        label=name.title(),
        description=f"{name} tool",
        parameters=schema,
        execute=execute,
    )


def transcript_text(message: object) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    return "".join(
        block.text
        for block in content  # type: ignore[attr-defined]
        if isinstance(block, TextContent)
    )


@dataclass(slots=True)
class Harness:
    clock: FakeClock
    faux: FauxProvider
    manager: SessionManager
    session: AgentSession
    events: list[SessionEvent] = field(default_factory=list[SessionEvent])
    requests: list[list[str]] = field(default_factory=list[list[str]])

    @classmethod
    def build(cls, session_dir: Path, *, tools: Sequence[AgentTool]) -> Harness:
        clock = FakeClock(now=T0, monotonic=0)
        faux = FauxProvider(chunk_size=CHUNK, clock=clock, models=(_model(),))
        models = Models(auth=EnvAuthResolver({}))
        models.set_provider(faux)
        manager = SessionManager.create("/proj", str(session_dir), clock=clock)
        builder = PromptBuilder(
            cwd="/proj",
            tools=list(tools),
            tool_snippets={tool.name: tool.description for tool in tools},
            tool_guidelines={},
            clock=clock,
        )
        agent = Agent(
            stream_fn=models.stream,
            model=faux.get_model(),
            clock=clock,
            convert_to_llm=convert_to_llm,
        )
        session = AgentSession(
            agent=agent, session=manager, models=models, prompt_builder=builder, clock=clock
        )
        harness = cls(clock=clock, faux=faux, manager=manager, session=session)
        session.subscribe(harness.events.append)
        return harness

    def respond(self, *responses: AssistantMessage) -> None:
        """排响应，并记录每次请求看到的转录文本（用来断言"模型真的收到了追问"）。"""

        def scripted(response: AssistantMessage) -> Callable[..., AssistantMessage]:
            def factory(
                context: TranscriptContext,
                options: StreamOptions | None,
                state: object,
                request_model: Model,
            ) -> AssistantMessage:
                del options, state, request_model
                self.requests.append([transcript_text(message) for message in context.messages])
                return response

            return factory

        self.faux.set_responses([scripted(response) for response in responses])

    async def prompt(self, text: str) -> None:
        async with asyncio.timeout(10):
            await self.session.prompt(text)

    def evidence_events(self) -> list[CompletionEvidenceEvent]:
        return [event for event in self.events if isinstance(event, CompletionEvidenceEvent)]

    def user_texts(self) -> list[str]:
        return [
            transcript_text(message)
            for message in self.session.agent.state.messages
            if getattr(message, "role", None) == "user"
        ]


def _model() -> Model:
    return Model(
        id="faux-1",
        name="faux-1",
        api="faux",
        provider="faux",
        base_url="http://localhost:0",
        reasoning=False,
        input=["text"],
        cost=ModelCost(),
        context_window=128_000,
        max_tokens=4096,
    )


def calls(name: str, arguments: dict[str, JsonValue], *, id: str = "call_1") -> AssistantMessage:
    return faux_message([faux_tool_call(name, arguments, id=id)], stop_reason="toolUse")


# ------------------------------------------------------------------ 追问与结算


async def test_write_then_claiming_tests_passed_triggers_one_reminder(workdir: Path) -> None:
    harness = Harness.build(workdir, tools=[futile_tool("write", PATH_SCHEMA), bash_tool()])
    harness.respond(
        calls("write", {"path": "src/app.py"}),
        faux_message("改好了，全部测试通过。"),
        faux_message("好，我承认这次没有验证。"),
    )

    await harness.prompt("把 app.py 里的 bug 修掉")

    reminders = [text for text in harness.user_texts() if REMINDER in text]
    assert len(reminders) == 1
    assert "src/app.py" in reminders[0]
    # 追问真的到了模型面前：第三次请求的上下文里有它。
    assert any(REMINDER in text for text in harness.requests[-1])

    evidence = harness.evidence_events()
    assert len(evidence) == 1
    assert evidence[0].modified_paths == ["src/app.py"]
    assert evidence[0].verification_commands == []
    assert evidence[0].reminder_sent is True
    assert evidence[0].unverified is True
    assert harness.session.completion_evidence is evidence[0]


async def test_second_refusal_does_not_produce_a_second_reminder(workdir: Path) -> None:
    """模型第二次仍然不验证时，会话把结论标成"未验证"就收尾，不再循环追问。"""
    harness = Harness.build(workdir, tools=[futile_tool("write", PATH_SCHEMA), bash_tool()])
    harness.respond(
        calls("write", {"path": "a.txt"}),
        faux_message("完成了。"),
        faux_message("还是不打算跑测试。"),
    )

    await harness.prompt("改 a.txt")

    assert harness.faux.state.call_count == 3, "追问只该多花一次请求"
    assert sum(REMINDER in text for text in harness.user_texts()) == 1


async def test_verification_command_suppresses_the_reminder(workdir: Path) -> None:
    harness = Harness.build(workdir, tools=[futile_tool("write", PATH_SCHEMA), bash_tool()])
    harness.respond(
        calls("write", {"path": "a.txt"}, id="call_1"),
        calls("bash", {"command": "uv run pytest -q"}, id="call_2"),
        faux_message("改了 a.txt，uv run pytest -q 通过（12 passed）。"),
    )

    await harness.prompt("改 a.txt 并跑测试")

    assert harness.faux.state.call_count == 3
    assert not [text for text in harness.user_texts() if REMINDER in text]
    evidence = harness.evidence_events()[0]
    assert evidence.verification_commands == ["uv run pytest -q"]
    assert evidence.unverified is False
    assert evidence.reminder_sent is False


async def test_failed_edit_is_not_a_modification(workdir: Path) -> None:
    """``edit`` 报错说明文件没被改：既不算改动，也不该触发追问。"""
    harness = Harness.build(
        workdir, tools=[futile_tool("edit", PATH_SCHEMA, is_error=True), bash_tool()]
    )
    harness.respond(
        calls("edit", {"path": "a.txt"}),
        faux_message("没找到要改的内容。"),
    )

    await harness.prompt("改 a.txt")

    assert harness.faux.state.call_count == 2
    assert harness.evidence_events() == []
    assert harness.session.completion_evidence is None


async def test_no_bash_tool_means_no_reminder(workdir: Path) -> None:
    """没有 bash 时无从验证：仍然结算"未验证"，但不追问。"""
    harness = Harness.build(workdir, tools=[futile_tool("write", PATH_SCHEMA)])
    harness.respond(calls("write", {"path": "a.txt"}), faux_message("写好了。"))

    await harness.prompt("写个文件")

    assert harness.faux.state.call_count == 2
    assert not [text for text in harness.user_texts() if REMINDER in text]
    evidence = harness.evidence_events()[0]
    assert evidence.unverified is True
    assert evidence.reminder_sent is False


async def test_read_only_run_produces_no_evidence_event(workdir: Path) -> None:
    harness = Harness.build(workdir, tools=[futile_tool("read", PATH_SCHEMA), bash_tool()])
    harness.respond(calls("read", {"path": "a.txt"}), faux_message("内容是这个。"))

    await harness.prompt("读 a.txt")

    assert harness.evidence_events() == []
    assert not [text for text in harness.user_texts() if REMINDER in text]


async def test_failed_run_does_not_trigger_the_reminder(workdir: Path) -> None:
    harness = Harness.build(workdir, tools=[futile_tool("write", PATH_SCHEMA), bash_tool()])
    harness.respond(
        calls("write", {"path": "a.txt"}),
        faux_message("boom", stop_reason="error", error_message="provider exploded"),
    )

    await harness.prompt("改 a.txt")

    assert harness.faux.state.call_count == 2
    assert not [text for text in harness.user_texts() if REMINDER in text]
    evidence = harness.evidence_events()[0]
    assert evidence.unverified is True
    assert evidence.reminder_sent is False


async def test_evidence_is_reset_between_runs(workdir: Path) -> None:
    """第二次 run 只读时不该继承第一次的改动。"""
    harness = Harness.build(
        workdir, tools=[futile_tool("write", PATH_SCHEMA), futile_tool("read", PATH_SCHEMA)]
    )
    harness.respond(calls("write", {"path": "a.txt"}), faux_message("写好了。"))
    await harness.prompt("写个文件")
    assert harness.session.completion_evidence is not None

    harness.respond(calls("read", {"path": "a.txt"}), faux_message("读完了。"))
    await harness.prompt("读一下")

    assert harness.session.completion_evidence is None
    assert len(harness.evidence_events()) == 1


# ------------------------------------------------------------------ 命令判定


@pytest.mark.parametrize(
    "command",
    [
        "pytest",
        "uv run pytest -q",
        "uv run --env-file .env pytest tests/cli -m network -q",
        "cd packages && uv run pytest -q",
        "python -m pytest tests/",
        "python3 -m unittest discover",
        "npm test",
        "npm run build",
        "pnpm run lint",
        "make verify",
        "go test ./...",
        "cargo clippy",
        "ruff check .",
        "DEEPSEEK_API_KEY=x uv run pytest -q",
        'bash -c "uv run pytest -q"',
    ],
)
def test_commands_that_count_as_verification(command: str) -> None:
    assert is_verification_command(command) is True


@pytest.mark.parametrize(
    "command",
    [
        "",
        "ls -la",
        "cat README.md",
        "grep -rn pytest .",
        "echo pytest",
        "npm install",
        'git commit -m "run pytest"',
        "python script.py",
        "uv sync",
        "poetry install",
    ],
)
def test_commands_that_do_not_count_as_verification(command: str) -> None:
    assert is_verification_command(command) is False


def bash_tool() -> AgentTool:
    return futile_tool("bash", COMMAND_SCHEMA)
