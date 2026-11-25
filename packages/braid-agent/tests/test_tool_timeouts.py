"""工具执行上限：声明的超时、模型上调、超限与超时之后的结果形状。

这一层的断言不看"函数有没有调用"，而是看**一次调用卡住之后会话还能继续**：

1. 工具声明了上限、模型不给参数 → 到点取消，产出一条 ``is_error`` 结果；
2. 模型在硬顶之内上调 → 用模型给的时长；
3. 模型给的值越过硬顶 → 按硬顶算，不按模型给的算；
4. 参数写法非法 → 就地报错成结果，不去猜一个默认值；
5. 超时取消真的穿透到工具协程（``CancelledError``），而不是把协程丢在那里等它自己结束；
6. 并发批次里一条超时不影响同批另一条，结果仍按调用顺序写回。

全程离线：Faux Provider + 脚本工具，被取消的工具用 ``asyncio.sleep`` 模拟无限等待。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence

from braid_agent import (
    AgentContext,
    AgentEvent,
    AgentLoopConfig,
    AgentTool,
    AgentToolResult,
    agent_loop,
    resolve_tool_timeout,
    tool_declarations,
    tool_timeout_seconds,
)
from braid_agent.types import DEFAULT_TOOL_TIMEOUT_GRACE_SECONDS
from braid_ai import (
    AssistantMessage,
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    JsonValue,
    Message,
    Models,
    SystemMessage,
    TextContent,
    ToolResultMessage,
    UserMessage,
    faux_message,
    faux_tool_call,
)

T0 = 1_760_000_000_000
SLEEP_SCHEMA: dict[str, JsonValue] = {
    "type": "object",
    "properties": {"seconds": {"type": "number"}, "timeout": {"type": "number"}},
    "additionalProperties": False,
}


def llm_messages(messages: list[object]) -> list[Message]:
    return [
        message
        for message in messages
        if isinstance(message, (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage))
    ]


def make_sleep_tool(
    *,
    name: str = "wait",
    default_timeout_s: float | None,
    max_timeout_s: float | None = None,
    timeout_parameter: str | None = None,
    cancelled: list[bool] | None = None,
) -> AgentTool:
    """一个"照参数睡多久就睡多久"的工具，模拟永远等下去的外部调用。"""

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        del tool_call_id, signal, on_update
        seconds = args.get("seconds", 0.0)
        assert isinstance(seconds, int | float)
        try:
            await asyncio.sleep(float(seconds))
        except asyncio.CancelledError:
            if cancelled is not None:
                cancelled.append(True)
            raise
        return AgentToolResult(content=[TextContent(text="done")])

    return AgentTool(
        name=name,
        label=name,
        description=f"{name} for the given number of seconds",
        parameters=SLEEP_SCHEMA,
        execute=execute,  # type: ignore[arg-type]
        default_timeout_s=default_timeout_s,
        max_timeout_s=max_timeout_s,
        timeout_parameter=timeout_parameter,
    )


class Harness:
    """一次 run 的最小装配：faux provider 按脚本回答，工具直接执行。"""

    def __init__(self, responses: Sequence[object], tools: Sequence[AgentTool]) -> None:
        self.clock = FakeClock(now=T0, monotonic=0)
        self.faux = FauxProvider(chunk_size=(4, 4), clock=self.clock)
        self.faux.set_responses(list(responses))  # type: ignore[arg-type]
        self.models = Models(auth=EnvAuthResolver({}))
        self.models.set_provider(self.faux)
        self.context = AgentContext(
            messages=[
                SystemMessage(timestamp=T0, content="", tools_added=tool_declarations(tools))
            ],
            tools=list(tools),
        )
        self.events: list[AgentEvent] = []

    async def run(self, prompt: str, **overrides: object) -> list[object]:
        settings: dict[str, object] = {
            "model": self.faux.get_model(),
            "convert_to_llm": llm_messages,
            "clock": self.clock,
        }
        settings.update(overrides)
        stream = agent_loop(
            [UserMessage(timestamp=T0, content=prompt)],
            self.context,
            AgentLoopConfig(**settings),  # type: ignore[arg-type]
            stream_fn=self.models.stream,
        )
        async with asyncio.timeout(10):
            async for event in stream:
                self.events.append(event)
        return await stream.result()  # type: ignore[return-value]


def calls_tool(
    name: str, arguments: dict[str, JsonValue], *, id: str = "call_1"
) -> AssistantMessage:
    return faux_message([faux_tool_call(name, arguments, id=id)], stop_reason="toolUse")


def result_text(result: ToolResultMessage) -> str:
    return "".join(block.text for block in result.content if isinstance(block, TextContent))


def assistant_text(message: object) -> str:
    assert isinstance(message, AssistantMessage)
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


# ------------------------------------------------------------------ 解析规则


def test_no_declaration_means_no_bound() -> None:
    tool = make_sleep_tool(default_timeout_s=None)
    assert tool_timeout_seconds(tool, {"seconds": 1}) is None


def test_default_applies_when_the_model_gives_nothing() -> None:
    tool = make_sleep_tool(default_timeout_s=120.0, timeout_parameter="timeout")
    assert tool_timeout_seconds(tool, {"seconds": 1}) == 120.0


def test_model_value_wins_below_the_cap() -> None:
    tool = make_sleep_tool(
        default_timeout_s=120.0, max_timeout_s=600.0, timeout_parameter="timeout"
    )
    assert tool_timeout_seconds(tool, {"timeout": 300}) == 300.0


def test_model_value_is_clamped_to_the_cap() -> None:
    tool = make_sleep_tool(
        default_timeout_s=120.0, max_timeout_s=600.0, timeout_parameter="timeout"
    )
    assert tool_timeout_seconds(tool, {"timeout": 99_999}) == 600.0


def test_undeclared_parameter_is_not_read_as_a_timeout() -> None:
    """没有声明 ``timeout_parameter`` 的工具，模型写的 ``timeout`` 不参与计算。"""
    tool = make_sleep_tool(default_timeout_s=120.0)
    assert tool_timeout_seconds(tool, {"timeout": 5}) == 120.0


def test_non_numeric_timeout_is_rejected_at_the_resolution_point() -> None:
    tool = make_sleep_tool(default_timeout_s=120.0, timeout_parameter="timeout")
    try:
        tool_timeout_seconds(tool, {"timeout": "soon"})
    except ValueError as error:
        assert "超时参数" in str(error)
    else:  # pragma: no cover - 没抛异常说明校验没生效
        raise AssertionError("非数字的 timeout 应当报错")


def test_resolution_helper_handles_a_default_only_declaration() -> None:
    """只声明默认值时，模型给的值就是上限——没有别的数字可用。"""
    assert resolve_tool_timeout(requested=90, default_s=60.0, max_s=None) == 60.0


# ------------------------------------------------------------------ 循环行为


async def test_hanging_tool_is_stopped_and_the_run_continues() -> None:
    cancelled: list[bool] = []
    tool = make_sleep_tool(default_timeout_s=0.05, cancelled=cancelled, name="wait")
    harness = Harness(
        responses=[calls_tool("wait", {"seconds": 30}), faux_message("换了个做法")],
        tools=[tool],
    )

    started = time.monotonic()
    messages = await harness.run("等一会儿", tool_timeout_grace_s=0)
    elapsed = time.monotonic() - started

    assert elapsed < 5
    assert [message.role for message in messages] == [  # type: ignore[attr-defined]
        "user",
        "assistant",
        "toolResult",
        "assistant",
    ]
    result = messages[2]
    assert isinstance(result, ToolResultMessage)
    assert result.is_error is True
    assert "stopped after 0.05 seconds" in result_text(result)
    # 同一次 run 里模型看到了失败并换了做法。
    assert assistant_text(messages[3]) == "换了个做法"
    # 取消真的传到了工具协程里，而不是把协程丢下继续跑。
    assert cancelled == [True]


async def test_model_can_raise_the_limit_within_the_cap() -> None:
    tool = make_sleep_tool(default_timeout_s=0.05, max_timeout_s=10.0, timeout_parameter="timeout")
    harness = Harness(
        responses=[calls_tool("wait", {"seconds": 0.2, "timeout": 5}), faux_message("ok")],
        tools=[tool],
    )

    messages = await harness.run("稍微久一点", tool_timeout_grace_s=0)

    result = messages[2]
    assert isinstance(result, ToolResultMessage)
    assert result.is_error is False
    assert result_text(result) == "done"


async def test_model_value_above_the_cap_is_clamped() -> None:
    tool = make_sleep_tool(default_timeout_s=0.05, max_timeout_s=0.1, timeout_parameter="timeout")
    harness = Harness(
        responses=[calls_tool("wait", {"seconds": 30, "timeout": 100}), faux_message("ok")],
        tools=[tool],
    )

    started = time.monotonic()
    messages = await harness.run("要很久", tool_timeout_grace_s=0)
    elapsed = time.monotonic() - started

    assert elapsed < 5
    result = messages[2]
    assert isinstance(result, ToolResultMessage)
    assert result.is_error is True
    assert "stopped after 0.1 seconds" in result_text(result)


async def test_invalid_timeout_argument_becomes_an_error_result() -> None:
    tool = make_sleep_tool(default_timeout_s=1.0, timeout_parameter="timeout")
    harness = Harness(
        responses=[calls_tool("wait", {"seconds": 0.01, "timeout": -3}), faux_message("ok")],
        tools=[tool],
    )

    messages = await harness.run("给我一个负数", tool_timeout_grace_s=0)

    result = messages[2]
    assert isinstance(result, ToolResultMessage)
    assert result.is_error is True
    assert "超时参数" in result_text(result)


async def test_parallel_batch_keeps_source_order_when_one_times_out() -> None:
    """一条超时不妨碍同批的另一条，结果消息仍按调用顺序写回。"""
    fast = make_sleep_tool(name="fast", default_timeout_s=5.0)
    slow = make_sleep_tool(name="slow", default_timeout_s=0.05)
    harness = Harness(
        responses=[
            faux_message(
                [
                    faux_tool_call("slow", {"seconds": 30}, id="call_slow"),
                    faux_tool_call("fast", {"seconds": 0.01}, id="call_fast"),
                ],
                stop_reason="toolUse",
            ),
            faux_message("done"),
        ],
        tools=[fast, slow],
    )

    messages = await harness.run("两条一起跑", tool_timeout_grace_s=0)

    results = [message for message in messages if isinstance(message, ToolResultMessage)]
    assert [result.tool_call_id for result in results] == ["call_slow", "call_fast"]
    assert [result.is_error for result in results] == [True, False]


async def test_grace_widens_the_hard_stop_after_the_declared_limit() -> None:
    """硬停止点 = 工具声明 + 宽限。宽限为 0 时才与声明同点。"""
    tool = make_sleep_tool(default_timeout_s=0.05)
    harness = Harness(
        responses=[calls_tool("wait", {"seconds": 30}), faux_message("ok")], tools=[tool]
    )

    messages = await harness.run("等", tool_timeout_grace_s=0.1)

    result = messages[2]
    assert isinstance(result, ToolResultMessage)
    assert "stopped after 0.15 seconds" in result_text(result)


def test_default_grace_is_a_positive_margin() -> None:
    assert DEFAULT_TOOL_TIMEOUT_GRACE_SECONDS > 0
