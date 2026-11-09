"""契约测试：注册面本身。

六组断言，对应注册面的六条规则：

1. **订阅可撤销**：``on`` 返回的函数让后续分发不再调用该处理器；
2. **工具注册要校验**：非空名字、对象型 schema，否则立刻报错（装载期失败）；
3. **命令名有形状**：小写字母开头，不含斜杠，同一扩展内不可重名；
4. **跨扩展同名先到先得**：后加载者的同名工具/命令不生效，但会记一条
   ``extension_error``——先注册者静默获胜会让人以为自己的扩展有问题；
5. **卸载整体生效**：工具、命令、处理器一起消失，其余扩展不受影响；
6. **装载失败就地报错**：``activate`` 抛异常、模块没有 ``activate``、同名重复装载。

全部离线，不需要会话。
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from harness import echo_tool, inline

from braid_agent.types import AgentEndEvent
from braid_coding_agent.extensions import (
    ExtensionAPI,
    ExtensionLoadError,
    ExtensionRunner,
    InlineExtension,
)
from braid_coding_agent.extensions.api import ContextResult


def _noop(api: ExtensionAPI) -> None:
    del api


def _end() -> AgentEndEvent:
    return AgentEndEvent(messages=[])


async def test_on_returns_an_unsubscribe_that_stops_dispatch() -> None:
    runner = ExtensionRunner()
    seen: list[str] = []
    unsubscribes: list[Callable[[], None]] = []

    def activate(api: ExtensionAPI) -> None:
        unsubscribes.append(api.on("agent_end", lambda event: seen.append("first")))
        api.on("agent_end", lambda event: seen.append("second"))

    await runner.load(inline("observer", activate))
    await runner.emit(_end())
    assert seen == ["first", "second"]

    unsubscribes[0]()
    seen.clear()
    await runner.emit(_end())
    assert seen == ["second"]


async def test_register_tool_rejects_empty_name_and_non_object_schema() -> None:
    runner = ExtensionRunner()
    errors: list[str] = []

    def activate(api: ExtensionAPI) -> None:
        try:
            api.register_tool(echo_tool(""))
        except ValueError as exc:
            errors.append(str(exc))
        broken = echo_tool("broken")
        broken.parameters = []  # type: ignore[assignment]
        try:
            api.register_tool(broken)
        except ValueError as exc:
            errors.append(str(exc))

    await runner.load(inline("bad-tools", activate))

    assert len(errors) == 2
    assert "非空名字" in errors[0]
    assert "JSON Schema 对象" in errors[1]
    assert runner.tools() == []


async def test_register_command_validates_name_and_rejects_duplicates() -> None:
    runner = ExtensionRunner()
    errors: list[str] = []

    def activate(api: ExtensionAPI) -> None:
        api.register_command("hello", lambda args: None, description="打招呼")
        for bad in ("", "/", "Hello", "he llo"):
            try:
                api.register_command(bad, lambda args: None)
            except ValueError as exc:
                errors.append(str(exc))
        try:
            api.register_command("hello", lambda args: None)
        except ValueError as exc:
            errors.append(str(exc))

    await runner.load(inline("commands", activate))

    commands = runner.commands()
    assert list(commands) == ["hello"]
    assert commands["hello"].description == "打招呼"
    assert commands["hello"].extension == "commands"
    assert len(errors) == 5
    assert "已被本扩展注册过" in errors[-1]


async def test_same_tool_name_across_extensions_keeps_the_first_and_reports() -> None:
    runner = ExtensionRunner()
    reported: list[str] = []
    runner.on_error(lambda error: reported.append(f"{error.extension}:{error.event}"))

    await runner.load(inline("first", lambda api: api.register_tool(echo_tool("echo"))))
    await runner.load(
        inline("second", lambda api: api.register_tool(echo_tool("echo", on_execute=None)))
    )

    tools = runner.tools()
    assert [tool.name for tool in tools] == ["echo"]
    assert reported == ["second:register_tool"]


async def test_unload_removes_only_that_extension() -> None:
    runner = ExtensionRunner()
    await runner.load(inline("a", lambda api: api.register_tool(echo_tool("echo"))))
    await runner.load(
        inline(
            "b",
            lambda api: api.register_command("ping", lambda args: None, description="ping"),
        )
    )

    assert runner.unload("a") is True
    assert runner.unload("a") is False
    assert runner.tools() == []
    assert list(runner.commands()) == ["ping"]
    assert runner.names == ["b"]


async def test_load_failures_are_immediate(workdir: Path) -> None:
    runner = ExtensionRunner()

    def exploding(api: ExtensionAPI) -> None:
        del api
        raise RuntimeError("装不起来")

    with pytest.raises(ExtensionLoadError, match="激活失败"):
        await runner.load(inline("boom", exploding))
    assert runner.extensions == []

    await runner.load(inline("dup", _noop))
    with pytest.raises(ExtensionLoadError, match="已装载"):
        await runner.load(inline("dup", _noop))

    missing = workdir / "no_activate.py"
    missing.write_text("VALUE = 1\n", encoding="utf-8")
    with pytest.raises(ExtensionLoadError, match="没有定义 activate"):
        await runner.load_module(missing)


async def test_load_module_reads_activate_from_the_file(workdir: Path) -> None:
    module = workdir / "greeting.py"
    module.write_text(
        "def activate(api):\n"
        "    api.register_command('greet', lambda args: None, description='来自文件')\n",
        encoding="utf-8",
    )
    runner = ExtensionRunner()

    loaded = await runner.load_module(module)

    assert loaded.name == "greeting"
    assert loaded.source == str(module)
    assert runner.commands()["greet"].description == "来自文件"


async def test_handler_result_type_is_validated_not_guessed() -> None:
    """处理器返回错类型时报一条错误、继续分发，而不是把它当结果用。"""
    runner = ExtensionRunner()
    reported: list[str] = []
    runner.on_error(lambda error: reported.append(error.error))

    async def bad(api: ExtensionAPI) -> None:
        api.on("context", lambda event: ContextResult(messages=[]))
        api.on("context", lambda event: "not a result")

    await runner.load(InlineExtension(name="mixed", activate_fn=bad))

    assert await runner.emit_context([]) == []
    assert len(reported) == 1
    assert "ContextResult" in reported[0]
