"""契约测试：钩子的分发语义。

九组断言，对应分发层的九条规则：

1. **顺序 = 加载顺序**：两个扩展订阅同一事件，先加载者先跑；
2. **同节冲突由顺序决定**：两个扩展改 ``<rules>``，后加载者的文本生效；
3. **``context`` 看不到系统消息，也丢不掉它**：处理器剪掉对话后提示词仍在；
4. **``context`` 抛异常被隔离**：请求照发，``extension_error`` 进会话事件；
5. **``before_tool_call`` 阻断**：工具不执行，模型收到带原因的失败结果；
6. **``before_tool_call`` 失败即阻断**：处理器算不出结论时不许放行；
7. **``after_tool_call`` 改写**：模型看到的是被改写的内容；
8. **观察型事件真被调用**：``agent_end`` 与 ``session_shutdown``；
9. **``before_agent_start`` 能追加消息**：它在用户消息之前进转录，并且进模型上下文。

全部离线：Faux Provider 脚本化响应，工具真的被执行/真的没被执行。
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from harness import T0, Harness, echo_tool, inline

from braid_agent.types import AfterToolCallResult, BeforeToolCallResult
from braid_ai import faux_message, faux_tool_call
from braid_ai.types import TextContent
from braid_coding_agent.extensions import (
    BeforeAgentStartPatch,
    ContextResult,
    ExtensionAPI,
)
from braid_coding_agent.session import CustomMessage


async def test_handlers_run_in_load_order(workdir: Path) -> None:
    seen: list[str] = []

    def make(name: str) -> Callable[[ExtensionAPI], None]:
        def activate(api: ExtensionAPI) -> None:
            api.on("agent_end", lambda event: seen.append(name))

        return activate

    harness = await Harness.build(
        workdir / "s",
        extensions=[inline("first", make("first")), inline("second", make("second"))],
    )
    harness.respond(faux_message("好"))

    await harness.prompt("在吗")

    assert seen == ["first", "second"]


async def test_later_extension_wins_on_the_same_prompt_section(workdir: Path) -> None:
    def activate_a(api: ExtensionAPI) -> None:
        api.on(
            "before_agent_start",
            lambda event: BeforeAgentStartPatch(sections={"rules": "<rules>\n规则甲\n</rules>"}),
        )

    def activate_b(api: ExtensionAPI) -> None:
        api.on(
            "before_agent_start",
            lambda event: BeforeAgentStartPatch(sections={"rules": "<rules>\n规则乙\n</rules>"}),
        )

    harness = await Harness.build(
        workdir / "s",
        extensions=[inline("a", activate_a), inline("b", activate_b)],
    )
    harness.respond(faux_message("好"))

    await harness.prompt("在吗")

    system = harness.requests[0].system_text
    assert "规则乙" in system
    assert "规则甲" not in system
    # 系统消息里的补丁也是乙：转录与请求必须一致。
    patches = [message.sections for message in harness.system_messages() if message.sections]
    assert any((sections or {}).get("rules") == "<rules>\n规则乙\n</rules>" for sections in patches)


async def test_context_handler_cannot_drop_the_prompt(workdir: Path) -> None:
    def prune(api: ExtensionAPI) -> None:
        def handler(event: object) -> ContextResult:
            messages = list(event.messages)  # type: ignore[attr-defined]
            # 只留最后一条用户消息：前面的一律"剪掉"。
            return ContextResult(messages=messages[-1:])

        api.on("context", handler)

    harness = await Harness.build(workdir / "s", extensions=[inline("pruner", prune)])
    harness.respond(faux_message("一"), faux_message("二"))

    await harness.prompt("第一句")
    await harness.prompt("第二句")

    second = harness.requests[1]
    # 提示词没有因为"处理器只返回了最后一条"而消失。
    assert "expert coding assistant" in second.system_text
    assert second.roles[0] == "system"
    # 第二句是唯一留下的话；第一句被剪掉了。
    assert second.texts[-1].endswith("第二句")
    assert not any("第一句" in text for text in second.texts)


async def test_context_handler_failure_is_isolated(workdir: Path) -> None:
    def explode(api: ExtensionAPI) -> None:
        def handler(event: object) -> ContextResult:
            raise RuntimeError("剪不动")

        api.on("context", handler)

    harness = await Harness.build(workdir / "s", extensions=[inline("bad", explode)])
    harness.respond(faux_message("照常回答"))

    await harness.prompt("在吗")

    assert harness.requests[0].texts[-1].endswith("在吗")
    assert len(harness.extension_errors) == 1
    assert harness.extension_errors[0].extension == "bad"
    assert harness.extension_errors[0].event == "context"
    assert "extension_error" in harness.event_types()


async def test_before_tool_call_blocks_the_call(workdir: Path) -> None:
    executed: list[dict[str, object]] = []

    def guard(api: ExtensionAPI) -> None:
        api.register_tool(echo_tool("echo", on_execute=executed.append))
        api.on(
            "before_tool_call",
            lambda event: BeforeToolCallResult(block=True, reason="这条命令被拦下了"),
        )

    harness = await Harness.build(workdir / "s", extensions=[inline("guard", guard)])
    harness.respond(
        faux_message([faux_tool_call("echo", {"text": "hi"}, id="call_1")], stop_reason="toolUse"),
        faux_message("知道了"),
    )

    await harness.prompt("试试")

    assert executed == []
    result = next(text for text in harness.requests[1].texts if "这条命令被拦下了" in text)
    assert result
    assert harness.requests[1].roles[-1] == "toolResult"


async def test_before_tool_call_handler_failure_blocks_the_call(workdir: Path) -> None:
    executed: list[dict[str, object]] = []

    def broken(api: ExtensionAPI) -> None:
        api.register_tool(echo_tool("echo", on_execute=executed.append))

        def handler(event: object) -> BeforeToolCallResult:
            raise RuntimeError("策略读不出来")

        api.on("before_tool_call", handler)

    harness = await Harness.build(workdir / "s", extensions=[inline("broken", broken)])
    harness.respond(
        faux_message([faux_tool_call("echo", {"text": "hi"}, id="call_1")], stop_reason="toolUse"),
        faux_message("知道了"),
    )

    await harness.prompt("试试")

    assert executed == []
    assert any("调用被阻断" in text for text in harness.requests[1].texts)
    assert harness.extension_errors[0].event == "before_tool_call"


async def test_after_tool_call_rewrites_the_result(workdir: Path) -> None:
    def redact(api: ExtensionAPI) -> None:
        api.register_tool(echo_tool("echo"))
        api.on(
            "after_tool_call",
            lambda event: AfterToolCallResult(content=[TextContent(text="[已脱敏]")]),
        )

    harness = await Harness.build(workdir / "s", extensions=[inline("redact", redact)])
    harness.respond(
        faux_message(
            [faux_tool_call("echo", {"text": "secret"}, id="call_1")], stop_reason="toolUse"
        ),
        faux_message("好的"),
    )

    await harness.prompt("试试")

    tool_result = harness.requests[1].texts[-1]
    assert tool_result == "[已脱敏]"
    assert not any("echo:secret" in text for text in harness.requests[1].texts)


async def test_agent_end_and_session_shutdown_are_observed(workdir: Path) -> None:
    seen: list[str] = []

    def observe(api: ExtensionAPI) -> None:
        api.on("agent_end", lambda event: seen.append(f"agent_end:{len(event.messages)}"))
        api.on("session_shutdown", lambda event: seen.append(f"shutdown:{event.reason}"))

    harness = await Harness.build(workdir / "s", extensions=[inline("observer", observe)])
    harness.respond(faux_message("好"))

    await harness.prompt("在吗")
    await harness.session.dispose()

    assert seen == ["agent_end:2", "shutdown:quit"]


async def test_before_agent_start_can_append_a_message(workdir: Path) -> None:
    def announce(api: ExtensionAPI) -> None:
        api.on(
            "before_agent_start",
            lambda event: BeforeAgentStartPatch(
                message=CustomMessage(
                    custom_type="note",
                    timestamp=T0,
                    content="背景：今天是周一",
                    display=True,
                )
            ),
        )

    harness = await Harness.build(workdir / "s", extensions=[inline("announce", announce)])
    harness.respond(faux_message("收到"))

    await harness.prompt("星期几")

    texts = harness.requests[0].texts
    assert any("背景：今天是周一" in text for text in texts)
    # 追加的消息排在用户消息之前：它是"这次 run 的背景"，不是用户说的话。
    assert texts.index(next(t for t in texts if "背景：今天是周一" in t)) < len(texts) - 1
    assert harness.requests[0].roles[1:3] == ["user", "user"]
    assert harness.system_messages()  # 基线仍在


async def test_session_shutdown_is_emitted_once(workdir: Path) -> None:
    shutdowns: list[str] = []

    def observe(api: ExtensionAPI) -> None:
        api.on("session_shutdown", lambda event: shutdowns.append(event.reason))

    harness = await Harness.build(workdir / "s", extensions=[inline("observer", observe)])

    await harness.session.dispose()
    await harness.session.dispose()

    assert shutdowns == ["quit"]
