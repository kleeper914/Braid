"""S18 契约测试（三）：扩展与会话的接缝。

七组断言，对应"把扩展接到会话上"的七条规则：

1. **扩展工具真的可用**：声明进请求、调用被执行、结果回到转录；
2. **卸载是真卸载**：下一回合的请求不再声明它，转录里多一条工具补丁；
3. **提示词分节进请求**：扩展加的 ``<team_rules>`` 出现在系统消息与请求里；
4. **错误进事件流**：扩展失败时 ``extension_error`` 是会话事件，主流程照跑；
5. **压缩可被取消**：``session_before_compact`` 返回 ``cancel`` → 不写条目、事件标 aborted；
6. **压缩可被接管**：扩展给出摘要时不再调用模型，直接写条目；
7. **``append_entry`` 落到会话文件**：扩展状态可持久化，但不进模型上下文。

全部离线：Faux Provider 脚本化响应。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from harness import BIG_PROMPT, Harness, echo_tool, inline

from pi_ai import faux_message, faux_tool_call
from pi_coding_agent.compaction import (
    CompactionResult,
    CompactionSettings,
    SummarizationError,
)
from pi_coding_agent.extensions import (
    ExtensionAPI,
    SessionBeforeCompactResult,
)
from pi_coding_agent.session import (
    CompactionEndEvent,
    CustomEntry,
    ExtensionErrorEvent,
)


async def test_extension_tool_is_declared_and_callable(workdir: Path) -> None:
    executed: list[dict[str, object]] = []

    def tools(api: ExtensionAPI) -> None:
        api.register_tool(echo_tool("echo", on_execute=executed.append))

    harness = await Harness.build(workdir / "s", extensions=[inline("tools", tools)])
    harness.respond(
        faux_message([faux_tool_call("echo", {"text": "hi"}, id="call_1")], stop_reason="toolUse"),
        faux_message("回声是 hi"),
    )

    await harness.prompt("回声一下")

    assert "echo" in harness.requests[0].tool_names
    assert executed == [{"text": "hi"}]
    # 第二次请求里带上了工具结果，模型才知道工具真的跑过。
    assert harness.requests[1].roles[-1] == "toolResult"
    assert harness.requests[1].texts[-1] == "echo:hi"


async def test_unloaded_tool_disappears_from_the_next_request(workdir: Path) -> None:
    def tools(api: ExtensionAPI) -> None:
        api.register_tool(echo_tool("echo"))

    harness = await Harness.build(workdir / "s", extensions=[inline("tools", tools)])
    harness.respond(faux_message("一"), faux_message("二"))

    await harness.prompt("第一句")
    assert "echo" in harness.requests[0].tool_names

    assert harness.runner.unload("tools") is True

    await harness.prompt("第二句")
    assert "echo" not in harness.requests[1].tool_names
    # 工具声明差异写成一条系统消息：模型看到的是"这个工具没了"，不是静默消失。
    patches = [message.sections for message in harness.system_messages()]
    assert any("echo" in str(patch) for patch in patches)


async def test_extension_prompt_section_reaches_the_request(workdir: Path) -> None:
    from pi_coding_agent.extensions import BeforeAgentStartPatch

    def rules(api: ExtensionAPI) -> None:
        api.on(
            "before_agent_start",
            lambda event: BeforeAgentStartPatch(
                sections={"team_rules": "<team_rules>\n回答要带一个表情\n</team_rules>"}
            ),
        )

    harness = await Harness.build(workdir / "s", extensions=[inline("rules", rules)])
    harness.respond(faux_message("好🙂"))

    await harness.prompt("在吗")

    assert "<team_rules>" in harness.requests[0].system_text
    assert "回答要带一个表情" in harness.requests[0].system_text


async def test_extension_error_becomes_a_session_event(workdir: Path) -> None:
    def explode(api: ExtensionAPI) -> None:
        def handler(event: object) -> None:
            raise RuntimeError("观察失败")

        api.on("agent_end", handler)

    harness = await Harness.build(workdir / "s", extensions=[inline("bad", explode)])
    harness.respond(faux_message("照常回答"))

    await harness.prompt("在吗")

    assert harness.requests[0].texts[-1].endswith("在吗")
    events = [event for event in harness.events if isinstance(event, ExtensionErrorEvent)]
    assert len(events) == 1
    assert events[0].extension == "bad"
    assert "观察失败" in events[0].error


async def test_compaction_can_be_cancelled_by_an_extension(workdir: Path) -> None:
    def veto(api: ExtensionAPI) -> None:
        api.on(
            "session_before_compact",
            lambda event: SessionBeforeCompactResult(cancel=True),
        )

    harness = await Harness.build(
        workdir / "s",
        extensions=[inline("veto", veto)],
        compaction_settings=CompactionSettings(keep_recent_tokens=80),
    )
    harness.respond(faux_message("回" * 160), faux_message("回" * 160))
    await harness.prompt(BIG_PROMPT)
    await harness.prompt(BIG_PROMPT)

    with pytest.raises(SummarizationError, match="cancelled by extension"):
        await harness.session.compact()

    assert harness.compaction_entries() == []
    ends = [event for event in harness.events if isinstance(event, CompactionEndEvent)]
    assert ends[-1].aborted is True
    assert ends[-1].result is None
    # 取消发生在摘要请求之前：两次对话请求之外没有第三条（摘要）请求。
    assert len(harness.requests) == 2


async def test_extension_can_provide_the_summary(workdir: Path) -> None:
    def curate(api: ExtensionAPI) -> None:
        def handler(event: object) -> SessionBeforeCompactResult:
            preparation = event.preparation  # type: ignore[attr-defined]
            return SessionBeforeCompactResult(
                compaction=CompactionResult(
                    summary="## Goal\n扩展写的摘要",
                    first_kept_entry_id=preparation.first_kept_entry_id,
                    tokens_before=preparation.tokens_before,
                )
            )

        api.on("session_before_compact", handler)

    harness = await Harness.build(
        workdir / "s",
        extensions=[inline("curate", curate)],
        compaction_settings=CompactionSettings(keep_recent_tokens=80),
    )
    harness.respond(faux_message("回" * 160), faux_message("回" * 160))
    await harness.prompt(BIG_PROMPT)
    await harness.prompt(BIG_PROMPT)

    result = await harness.session.compact()

    assert result.summary == "## Goal\n扩展写的摘要"
    assert len(harness.compaction_entries()) == 1
    # 会话文件里留痕：这条摘要不是模型生成的（上游 fromHook 语义）。
    assert harness.compaction_entries()[0].from_hook is True
    # 摘要由扩展提供，没有再向模型要一次。
    assert len(harness.requests) == 2
    ends = [event for event in harness.events if isinstance(event, CompactionEndEvent)]
    assert ends[-1].aborted is False and ends[-1].result is not None


async def test_append_entry_persists_without_entering_the_context(workdir: Path) -> None:
    """``append_entry`` 在钩子里调用：装载期动作还没绑定会话（与上游一致）。

    注册发生在装载期（会话可能还不存在），动作只在运行期可用。所以扩展把"这次会话
    用过什么"这类状态写在钩子里，而不是 ``activate`` 里。
    """

    def stateful(api: ExtensionAPI) -> None:
        api.on("agent_end", lambda event: api.append_entry("probe", {"seen": 1}))

    harness = await Harness.build(workdir / "s", extensions=[inline("stateful", stateful)])
    harness.respond(faux_message("好"))

    await harness.prompt("在吗")

    entries = [entry for entry in harness.manager.get_entries() if isinstance(entry, CustomEntry)]
    assert [entry.custom_type for entry in entries] == ["probe"]
    assert entries[0].data == {"seen": 1}
    # 自定义条目不进模型上下文。
    assert not any("probe" in text for text in harness.requests[0].texts)
    assert harness.compaction_entries() == []


async def test_append_entry_outside_a_session_fails_loudly() -> None:
    """没有绑定会话时调用动作要立刻报错，而不是静默丢数据。"""
    from pi_coding_agent.extensions import ExtensionLoadError, ExtensionRunner

    runner = ExtensionRunner()
    with pytest.raises(ExtensionLoadError, match="append_entry"):
        await runner.load(inline("eager", lambda api: api.append_entry("probe", None)))
