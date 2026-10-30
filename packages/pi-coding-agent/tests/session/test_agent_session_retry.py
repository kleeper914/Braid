"""S14 契约测试：``AgentSession`` 的自动重试与溢出恢复。

八组断言，对应 PLAN S14 里属于会话层的八条规则：

1. **可重试错误自动重试**：失败尝试留在原始历史里、从模型投影里省略，
   重试请求从失败前的尾部续跑；``auto_retry_start``/``auto_retry_end`` 完整成对。
2. **配额错误快速失败**：一次请求，零重试事件。
3. **预算耗尽**：返回最后一次错误，``auto_retry_end(success=False)`` 带终态错误。
4. **退避中取消**：``auto_retry_end(success=False, finalError="Retry cancelled")``，
   没有第二次请求。
5. **默认不重试**：策略是显式选择的（与上游 settings 默认开启的差异，见 PARITY）。
6. **溢出恢复**：显式报错、静默溢出、截断式 `length` 三种识别都通向恢复钩子；
   成功后重试一次，失败则保留原始错误，且只尝试一次。调用方显式给了输出预算时
   `length` 不算截断：停在那个数字上正是它要的结果。
7. **``agent_end.willRetry``**：JSON 协议里"低层 run 结束但会话还有重试"的预告。
8. **恢复失败不留残余**：下一次 prompt 从干净状态开始，正常收尾。

全部离线：Faux Provider + FakeClock + 注入的假退避睡眠 + 临时目录里的真实会话文件。
"""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from pi_agent import Agent
from pi_ai import (
    AssistantMessage,
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    Model,
    ModelCost,
    Models,
    RetryBackoffCancelled,
    RetryPolicy,
    SimpleStreamOptions,
    StreamOptions,
    TextContent,
    TranscriptContext,
    faux_message,
)
from pi_ai.cancel import CancelToken
from pi_coding_agent.messages import convert_to_llm
from pi_coding_agent.modes.json_mode import session_event_to_wire
from pi_coding_agent.session import (
    AgentEndWithRetryEvent,
    AgentSession,
    AgentSettledEvent,
    AutoRetryEndEvent,
    AutoRetryStartEvent,
    ContextEditEntry,
    OverflowRecoveryRequest,
    PromptBuilder,
    SessionManager,
    SessionMessageEntry,
)

T0 = 1_760_000_000_000
CHUNK = (4, 4)


@pytest.fixture()
def workdir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


def model(model_id: str, *, context_window: int = 128_000, max_tokens: int = 4_096) -> Model:
    return Model(
        id=model_id,
        name=model_id,
        api="faux",
        provider="faux",
        base_url="http://localhost:0",
        reasoning=False,
        input=["text"],
        cost=ModelCost(),
        context_window=context_window,
        max_tokens=max_tokens,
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


class SleepSwitch:
    """可切换的假退避睡眠：记录每次延迟，具体行为由测试随时切换。

    - ``instant``：立刻返回（重试成功路径用）；
    - ``blocking``：等到取消令牌被取消才醒来（取消测试用它挡住重试）。
    """

    def __init__(self) -> None:
        self.delays: list[int] = []
        self.released = asyncio.Event()
        self.mode: str = "instant"

    async def __call__(self, delay_ms: int, token: CancelToken | None) -> None:
        self.delays.append(delay_ms)
        if self.mode == "blocking":
            self.released.set()
            if token is not None:
                while not token.cancelled:
                    await asyncio.sleep(0)
            raise RetryBackoffCancelled()

    def use_blocking(self) -> None:
        self.mode = "blocking"


@dataclass(slots=True)
class Request:
    """一次真实发生的模型请求：发给谁、看到了什么。"""

    model: str
    roles: list[str]


@dataclass(slots=True)
class Harness:
    """一个带重试/溢出策略的会话，外加请求与事件观察记录。"""

    clock: FakeClock
    faux: FauxProvider
    models: Models
    manager: SessionManager
    session: AgentSession
    sleep: SleepSwitch
    requests: list[Request] = field(default_factory=list[Request])
    events: list[object] = field(default_factory=list[object])

    @classmethod
    def build(
        cls,
        session_dir: Path,
        *,
        retry_policy: RetryPolicy | None = None,
        overflow_recovery: Callable[[OverflowRecoveryRequest], object] | None = None,
        context_window: int = 128_000,
        stream_max_tokens: int | None = None,
    ) -> Harness:
        clock = FakeClock(now=T0, monotonic=0)
        faux = FauxProvider(
            chunk_size=CHUNK,
            clock=clock,
            models=(model("faux-1", context_window=context_window),),
        )
        models = Models(auth=EnvAuthResolver({}))
        models.set_provider(faux)
        manager = SessionManager.create("/proj", str(session_dir), clock=clock)
        builder = PromptBuilder(
            cwd="/proj",
            tools=[],
            tool_snippets={},
            tool_guidelines={},
            clock=clock,
        )
        agent = Agent(
            stream_fn=models.stream,
            model=faux.get_model("faux-1"),
            clock=clock,
            convert_to_llm=convert_to_llm,
            stream_options=SimpleStreamOptions(max_tokens=stream_max_tokens),
        )
        sleep = SleepSwitch()
        session = AgentSession(
            agent=agent,
            session=manager,
            models=models,
            prompt_builder=builder,
            clock=clock,
            retry_policy=retry_policy,
            overflow_recovery=overflow_recovery,  # type: ignore[arg-type]
            retry_sleep=sleep,
        )
        harness = cls(
            clock=clock,
            faux=faux,
            models=models,
            manager=manager,
            session=session,
            sleep=sleep,
        )
        session.subscribe(harness._record_event)
        return harness

    def _record_event(self, event: object) -> None:
        self.events.append(event)

    def respond(self, *responses: AssistantMessage) -> None:
        def scripted(response: AssistantMessage) -> Callable[..., AssistantMessage]:
            def factory(
                context: TranscriptContext,
                options: StreamOptions | None,
                state: object,
                request_model: Model,
            ) -> AssistantMessage:
                del state
                self.requests.append(Request(model=request_model.id, roles=roles(context.messages)))
                return response

            return factory

        self.faux.set_responses([scripted(response) for response in responses])

    async def prompt(self, text: str) -> None:
        async with asyncio.timeout(10):
            await self.session.prompt(text)

    def retry_events(self) -> list[AutoRetryStartEvent | AutoRetryEndEvent]:
        return [
            event
            for event in self.events
            if isinstance(event, (AutoRetryStartEvent, AutoRetryEndEvent))
        ]

    def agent_end_events(self) -> list[AgentEndWithRetryEvent]:
        return [event for event in self.events if isinstance(event, AgentEndWithRetryEvent)]

    def message_entries(self) -> list[SessionMessageEntry]:
        return [
            entry for entry in self.manager.get_entries() if isinstance(entry, SessionMessageEntry)
        ]

    def recorded_roles(self) -> list[str]:
        return roles([entry.message for entry in self.message_entries()])

    def context_edit_targets(self) -> list[str]:
        return [
            entry.target_id
            for entry in self.manager.get_entries()
            if isinstance(entry, ContextEditEntry) and entry.replacement is None
        ]


# ------------------------------------------------------------ 1. 自动重试


async def test_retryable_error_is_retried_and_succeeds(workdir: Path) -> None:
    harness = Harness.build(
        workdir / "sessions", retry_policy=RetryPolicy(max_retries=3, base_delay_ms=1000)
    )
    harness.respond(
        faux_message("", stop_reason="error", error_message="503 Service Unavailable"),
        faux_message("好了"),
    )

    await harness.prompt("在吗")

    # 两次请求：第二次的上下文里已经没有失败的尝试。
    assert [request.roles for request in harness.requests] == [
        ["system", "user"],
        ["system", "user"],
    ]
    # 重试事件成对且带完整的延迟与错误信息。
    starts = [event for event in harness.retry_events() if isinstance(event, AutoRetryStartEvent)]
    ends = [event for event in harness.retry_events() if isinstance(event, AutoRetryEndEvent)]
    assert [(s.attempt, s.max_attempts, s.delay_ms, s.error_message) for s in starts] == [
        (1, 3, 1000, "503 Service Unavailable")
    ]
    assert [(e.success, e.attempt) for e in ends] == [(True, 1)]
    assert harness.sleep.delays == [1000]
    # 原始历史保留失败尝试；投影里只剩成功路径。
    assert harness.recorded_roles() == ["system", "user", "assistant", "assistant"]
    assert roles(harness.session.agent.state.messages) == ["system", "user", "assistant"]
    assert text_of(harness.session.agent.state.messages[-1]) == "好了"
    # 省略是条目级的 context_edit，指向失败的那条助手消息。
    error_entry = harness.message_entries()[2]
    assert harness.context_edit_targets() == [error_entry.id]
    # 成功后计数归零。
    assert harness.session.retry_attempt == 0


async def test_quota_error_fails_fast_without_retry(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions", retry_policy=RetryPolicy(max_retries=5))
    harness.respond(
        faux_message("", stop_reason="error", error_message="insufficient_quota: 请检查账单")
    )

    await harness.prompt("在吗")

    assert len(harness.requests) == 1
    assert harness.retry_events() == []


async def test_exhausted_budget_reports_the_final_error(workdir: Path) -> None:
    harness = Harness.build(
        workdir / "sessions", retry_policy=RetryPolicy(max_retries=2, base_delay_ms=500)
    )
    harness.respond(
        faux_message("", stop_reason="error", error_message="503 overloaded"),
        faux_message("", stop_reason="error", error_message="502 bad gateway"),
        faux_message("", stop_reason="error", error_message="504 gateway timeout"),
    )

    await harness.prompt("在吗")

    assert len(harness.requests) == 3
    ends = [event for event in harness.retry_events() if isinstance(event, AutoRetryEndEvent)]
    assert [(e.success, e.attempt, e.final_error) for e in ends] == [
        (False, 2, "504 gateway timeout")
    ]
    # 前两次失败被省略；最后一次失败没有再排定重试，原样留在投影与历史里。
    state = harness.session.agent.state.messages
    assert roles(state) == ["system", "user", "assistant"]
    final = state[-1]
    assert isinstance(final, AssistantMessage) and final.error_message == "504 gateway timeout"
    assert harness.recorded_roles() == ["system", "user", "assistant", "assistant", "assistant"]


async def test_abort_during_backoff_cancels_the_retry(workdir: Path) -> None:
    harness = Harness.build(
        workdir / "sessions", retry_policy=RetryPolicy(max_retries=3, base_delay_ms=60_000)
    )
    harness.sleep.use_blocking()
    harness.respond(
        faux_message("", stop_reason="error", error_message="503 overloaded"),
        faux_message("不该被用到"),
    )

    prompt_task = asyncio.create_task(harness.session.prompt("在吗"))
    await asyncio.wait_for(harness.sleep.released.wait(), timeout=5)
    assert harness.session.is_retrying
    await harness.session.abort()
    await asyncio.wait_for(prompt_task, timeout=5)

    assert len(harness.requests) == 1
    ends = [event for event in harness.retry_events() if isinstance(event, AutoRetryEndEvent)]
    assert [(e.success, e.attempt, e.final_error) for e in ends] == [(False, 1, "Retry cancelled")]
    settled = [event for event in harness.events if isinstance(event, AgentSettledEvent)]
    assert settled[-1].aborted is True
    assert not harness.session.is_retrying


async def test_default_session_does_not_retry(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions")
    harness.respond(faux_message("", stop_reason="error", error_message="503 Service Unavailable"))

    await harness.prompt("在吗")

    assert len(harness.requests) == 1
    assert harness.retry_events() == []
    assert [event.will_retry for event in harness.agent_end_events()] == [False]


# ------------------------------------------------------------ 2. 溢出恢复


async def test_explicit_overflow_triggers_hook_and_retry(workdir: Path) -> None:
    hooks: list[OverflowRecoveryRequest] = []

    async def recovery(request: OverflowRecoveryRequest) -> bool:
        hooks.append(request)
        return True

    harness = Harness.build(
        workdir / "sessions",
        retry_policy=RetryPolicy(max_retries=3, base_delay_ms=1000),
        overflow_recovery=recovery,
    )
    harness.respond(
        faux_message(
            "", stop_reason="error", error_message="prompt is too long: 90000 tokens > 8192 maximum"
        ),
        faux_message("压缩后回答"),
    )

    await harness.prompt("在吗")

    assert len(harness.requests) == 2
    assert [(r.kind, r.will_retry) for r in hooks] == [("error_overflow", True)]
    # 恢复同样先省略失败尝试再续跑。
    assert [request.roles for request in harness.requests] == [
        ["system", "user"],
        ["system", "user"],
    ]
    assert roles(harness.session.agent.state.messages) == ["system", "user", "assistant"]
    assert text_of(harness.session.agent.state.messages[-1]) == "压缩后回答"


async def test_overflow_recovery_failure_keeps_the_error(workdir: Path) -> None:
    hooks: list[OverflowRecoveryRequest] = []

    async def recovery(request: OverflowRecoveryRequest) -> bool:
        hooks.append(request)
        return False

    harness = Harness.build(workdir / "sessions", overflow_recovery=recovery)
    harness.respond(
        faux_message(
            "", stop_reason="error", error_message="prompt is too long: 90000 tokens > 8192 maximum"
        )
    )

    await harness.prompt("在吗")

    # 没有第二次请求，没有重试事件。省略先于恢复发生：失败尝试离开了投影，
    # 但原始历史里保留这条错误——"保留原始错误"指的是它仍是本次 run 的终态。
    assert len(harness.requests) == 1
    assert harness.retry_events() == []
    assert len(hooks) == 1
    assert harness.recorded_roles()[-1] == "assistant"
    error_entry = harness.message_entries()[-1].message
    assert isinstance(error_entry, AssistantMessage) and error_entry.stop_reason == "error"


async def test_overflow_recovery_is_only_attempted_once(workdir: Path) -> None:
    hooks: list[OverflowRecoveryRequest] = []

    async def recovery(request: OverflowRecoveryRequest) -> bool:
        hooks.append(request)
        return True

    harness = Harness.build(
        workdir / "sessions",
        retry_policy=RetryPolicy(max_retries=5, base_delay_ms=1000),
        overflow_recovery=recovery,
    )
    harness.respond(
        faux_message("", stop_reason="error", error_message="prompt is too long: 90000 tokens"),
        faux_message("", stop_reason="error", error_message="prompt is too long: 80000 tokens"),
        faux_message("不该被用到"),
    )

    await harness.prompt("在吗")

    # 第一次恢复后重试又溢出：不再尝试第二次。原始历史以错误告终。
    assert len(harness.requests) == 2
    assert len(hooks) == 1
    assert harness.recorded_roles()[-1] == "assistant"


async def test_silent_overflow_compacts_without_retry(workdir: Path) -> None:
    hooks: list[OverflowRecoveryRequest] = []

    async def recovery(request: OverflowRecoveryRequest) -> bool:
        hooks.append(request)
        return True

    # 窗口 1000：5000 字符的输入按 4 字符/token 估算约 1250，超过窗口。
    harness = Harness.build(
        workdir / "sessions",
        overflow_recovery=recovery,
        context_window=1_000,
    )
    harness.respond(faux_message("收到"))

    await harness.prompt("x" * 5_000)

    assert len(harness.requests) == 1
    assert [(r.kind, r.will_retry) for r in hooks] == [("silent_overflow", False)]


async def test_truncated_length_triggers_recovery_and_retry(workdir: Path) -> None:
    hooks: list[OverflowRecoveryRequest] = []

    async def recovery(request: OverflowRecoveryRequest) -> bool:
        hooks.append(request)
        return True

    harness = Harness.build(
        workdir / "sessions",
        retry_policy=RetryPolicy(max_retries=3, base_delay_ms=1000),
        overflow_recovery=recovery,
    )
    harness.respond(
        faux_message("截断的回答", stop_reason="length"),
        faux_message("完整回答"),
    )

    await harness.prompt("在吗")

    assert len(harness.requests) == 2
    assert [(r.kind, r.will_retry) for r in hooks] == [("truncated_length", True)]
    assert text_of(harness.session.agent.state.messages[-1]) == "完整回答"


async def test_explicit_output_budget_is_not_a_truncation(workdir: Path) -> None:
    """调用方给了输出预算：停在 ``length`` 是预算命中，压缩续跑救不回来。"""
    hooks: list[OverflowRecoveryRequest] = []

    async def recovery(request: OverflowRecoveryRequest) -> bool:
        hooks.append(request)
        return True

    harness = Harness.build(
        workdir / "sessions",
        overflow_recovery=recovery,
        stream_max_tokens=128,
    )
    harness.respond(faux_message("被预算截断的回答", stop_reason="length"))

    await harness.prompt("在吗")

    assert len(harness.requests) == 1
    assert hooks == []


async def test_overflow_without_hook_is_ignored(workdir: Path) -> None:
    harness = Harness.build(workdir / "sessions")
    harness.respond(
        faux_message("", stop_reason="error", error_message="prompt is too long: 90000 tokens")
    )

    await harness.prompt("在吗")

    assert len(harness.requests) == 1
    assert harness.retry_events() == []


# ------------------------------------------------------------ 3. 协议面


async def test_agent_end_carries_will_retry_and_retry_events_serialize(workdir: Path) -> None:
    harness = Harness.build(
        workdir / "sessions", retry_policy=RetryPolicy(max_retries=3, base_delay_ms=1000)
    )
    harness.respond(
        faux_message("", stop_reason="error", error_message="503 overloaded"),
        faux_message("好了"),
    )

    await harness.prompt("在吗")

    ends = harness.agent_end_events()
    assert [event.will_retry for event in ends] == [True, False]
    wire = [session_event_to_wire(event) for event in harness.events]  # type: ignore[arg-type]
    agent_end_wires = [item for item in wire if item["type"] == "agent_end"]
    assert [item["willRetry"] for item in agent_end_wires] == [True, False]
    retry_wires = [item for item in wire if str(item["type"]).startswith("auto_retry")]
    assert retry_wires == [
        {
            "type": "auto_retry_start",
            "attempt": 1,
            "maxAttempts": 3,
            "delayMs": 1000,
            "errorMessage": "503 overloaded",
        },
        {"type": "auto_retry_end", "success": True, "attempt": 1},
    ]


async def test_failed_recovery_leaves_no_residue_for_the_next_prompt(workdir: Path) -> None:
    hooks: list[OverflowRecoveryRequest] = []

    async def recovery(request: OverflowRecoveryRequest) -> bool:
        hooks.append(request)
        return False

    harness = Harness.build(workdir / "sessions", overflow_recovery=recovery)
    harness.respond(
        faux_message("", stop_reason="error", error_message="prompt is too long: 90000 tokens"),
        faux_message("第二次正常回答"),
    )

    await harness.prompt("在吗")
    await harness.prompt("再问一次")

    # 第一次 prompt 以溢出错误告终且恢复失败；第二次 prompt 完全正常，
    # 没有残余的重试或恢复被触发。
    assert len(harness.requests) == 2
    assert len(hooks) == 1
    assert harness.retry_events() == []
    last = harness.session.agent.state.messages[-1]
    assert isinstance(last, AssistantMessage)
    assert last.stop_reason == "stop"
    assert text_of(last) == "第二次正常回答"
