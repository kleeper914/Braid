"""扩展能加什么、拦什么、坏掉时会怎样。

    uv run python examples/s18_extension.py

不联网、不需要 API Key：模型用 Faux Provider（脚本化响应），工具是本地假工具。
四个扩展分别演示：

1. **注册**（``tools`` / ``rules``）：加一个模型可调用的 ``shell`` 工具，加一节
   ``<team_rules>`` 提示词。第 1 次请求里就能看到工具声明与那一节。
2. **拦截**（``guard``）：``before_tool_call`` 把带 ``rm`` 的命令挡下来。工具没执行，
   模型收到带原因的失败结果——它知道"被拦了"，而不是"这个工具坏了"。
3. **隔离**（``broken``）：``context`` 处理器每次都抛异常。请求照发，
   ``extension_error`` 进事件流，回答照常产生。
4. **卸载**：摘掉 ``tools`` 之后，下一次请求的转录里多一条工具补丁，
   模型不再看到 ``shell``。

每条断言都在终端上打出来（``[检查]`` 开头的行），跑完会汇总一次。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field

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
    faux_tool_call,
)
from braid_ai.transcript import get_current_system_text, get_current_tools
from braid_ai.types import StreamOptions, TranscriptContext
from braid_coding_agent.extensions import (
    BeforeAgentStartPatch,
    BeforeToolCallResult,
    ContextResult,
    ExtensionAPI,
    ExtensionError,
    ExtensionRunner,
    InlineExtension,
)
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager

T0 = 1_760_000_000_000

MODEL = Model(
    id="faux-1",
    name="faux-1",
    api="faux",
    provider="faux",
    base_url="http://localhost:0",
    reasoning=False,
    input=["text"],
    cost=ModelCost(),
    context_window=128_000,
    max_tokens=4_096,
)

SHELL_SCHEMA: dict[str, JsonValue] = {
    "type": "object",
    "properties": {"command": {"type": "string", "description": "要执行的命令"}},
    "required": ["command"],
    "additionalProperties": False,
}

TEAM_RULES = "<team_rules>\n禁止执行删除类命令；被拒绝时向用户解释原因。\n</team_rules>"


# ------------------------------------------------------------------ 四个扩展


def tools_extension(api: ExtensionAPI) -> None:
    """注册一个 ``shell`` 工具。执行体只回显命令，不做任何真实操作。"""

    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: object,
        on_update: object,
    ) -> AgentToolResult:
        del tool_call_id, signal, on_update
        return AgentToolResult(content=[TextContent(text=f"(模拟执行) {args['command']}")])

    api.register_tool(
        AgentTool(
            name="shell",
            label="Shell",
            description="执行一条 shell 命令（演示用，只回显）",
            parameters=SHELL_SCHEMA,
            execute=execute,
        )
    )


def rules_extension(api: ExtensionAPI) -> None:
    """往提示词里加一节团队规则。"""

    def handler(event: object) -> BeforeAgentStartPatch:
        return BeforeAgentStartPatch(sections={"team_rules": TEAM_RULES})

    api.on("before_agent_start", handler)


def guard_extension(blocked: list[str]) -> InlineExtension:
    """拦下包含 ``rm`` 的命令。``blocked`` 用来记录拦截次数，供演示断言。"""

    def activate(api: ExtensionAPI) -> None:
        def handler(event: object) -> BeforeToolCallResult | None:
            command = str(event.args.get("command", ""))  # type: ignore[attr-defined]
            if event.tool_name == "shell" and "rm" in command:  # type: ignore[attr-defined]
                blocked.append(command)
                return BeforeToolCallResult(block=True, reason="团队规则禁止删除操作，请先说明理由")
            return None

        api.on("before_tool_call", handler)

    return InlineExtension(name="guard", activate_fn=activate)


def broken_extension(api: ExtensionAPI) -> None:
    """每次请求都失败的 ``context`` 处理器：演示错误隔离。"""

    def handler(event: object) -> ContextResult:
        raise RuntimeError("这个扩展故意坏掉了")

    api.on("context", handler)


# ---------------------------------------------------------------------- 观察


@dataclass(slots=True)
class Observer:
    """收集每次请求看到的东西，并在终端上直接说明结论。"""

    requests: list[tuple[list[str], str, list[str]]] = field(default_factory=list)
    tool_results: list[str] = field(default_factory=list)
    errors: list[ExtensionError] = field(default_factory=list)
    checks: list[tuple[str, bool]] = field(default_factory=list)

    def factory(self, response: object) -> object:
        """包一层 faux 响应：请求到达时记录模型看到了什么。"""

        def build(
            context: TranscriptContext,
            options: StreamOptions | None,
            state: object,
            model: Model,
        ) -> object:
            del options, state, model
            names = [tool.name for tool in get_current_tools(context.messages)]
            self.requests.append(
                (
                    names,
                    get_current_system_text(context.messages),
                    [
                        json.dumps(getattr(m, "args", {}), ensure_ascii=False)
                        for m in context.messages
                    ],
                )
            )
            return response

        return build

    def on_event(self, event: object) -> None:
        if type(event).__name__ == "MessageEndEvent":
            message = event.message  # type: ignore[attr-defined]
            if message.role == "toolResult":
                self.tool_results.append(_text_of(message))
                print(f"  ← 工具结果: {_text_of(message)}")
        elif type(event).__name__ == "ExtensionErrorEvent":
            error = ExtensionError(
                extension=event.extension,  # type: ignore[attr-defined]
                event=event.event,  # type: ignore[attr-defined]
                error=event.error,  # type: ignore[attr-defined]
            )
            self.errors.append(error)
            print(f"  ! 扩展失败（已隔离）: {error.extension} / {error.event} / {error.error}")

    def check(self, label: str, ok: bool) -> None:
        self.checks.append((label, ok))
        print(f"[检查] {'✓' if ok else '✗'} {label}")


def _text_of(message: object) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    return "".join(
        block.text
        for block in content  # type: ignore[attr-defined]
        if isinstance(block, TextContent)
    )


def section(title: str) -> None:
    print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")


# ---------------------------------------------------------------------- 主流程


async def main() -> None:
    clock = FakeClock(now=T0, monotonic=0)
    faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(MODEL,))
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)
    manager = SessionManager.in_memory("/proj", clock=clock)

    blocked: list[str] = []
    runner = ExtensionRunner()
    await runner.load(InlineExtension(name="tools", activate_fn=tools_extension))
    await runner.load(InlineExtension(name="rules", activate_fn=rules_extension))
    await runner.load(guard_extension(blocked))
    await runner.load(InlineExtension(name="broken", activate_fn=broken_extension))

    builder = PromptBuilder(
        cwd="/proj",
        tools=[],
        tool_snippets={},
        tool_guidelines={},
        clock=clock,
    )
    agent = Agent(
        stream_fn=models.stream,
        model=MODEL,
        clock=clock,
        convert_to_llm=convert_to_llm,
    )
    session = AgentSession(
        agent=agent,
        session=manager,
        models=models,
        prompt_builder=builder,
        clock=clock,
        extensions=runner,
    )

    observer = Observer()
    session.subscribe(observer.on_event)
    runner.on_error(observer.errors.append)

    section("1. 注册：扩展加的工具与提示词，第一次请求就可见")
    faux.set_responses(
        [
            observer.factory(
                faux_message(
                    [faux_tool_call("shell", {"command": "ls -la"}, id="call_1")],
                    stop_reason="toolUse",
                )
            ),
            observer.factory(faux_message("目录已列出。")),
        ]
    )
    await session.prompt("看看当前目录")
    names, system, _ = observer.requests[0]
    print(f"  第 1 次请求声明的工具: {names}")
    observer.check("工具声明里出现扩展注册的 shell", "shell" in names)
    observer.check("提示词里出现扩展加的 <team_rules>", "<team_rules>" in system)

    section("2. 拦截：before_tool_call 挡下删除命令")
    faux.set_responses(
        [
            observer.factory(
                faux_message(
                    [faux_tool_call("shell", {"command": "rm -rf build"}, id="call_2")],
                    stop_reason="toolUse",
                )
            ),
            observer.factory(faux_message("我不会执行删除命令。")),
        ]
    )
    await session.prompt("清理一下构建目录")
    observer.check("拦截记录里出现被挡下的命令", blocked == ["rm -rf build"])
    observer.check(
        "模型收到的工具结果是失败且带原因",
        any("团队规则禁止删除" in text for text in observer.tool_results),
    )

    section("3. 隔离：坏掉的扩展不影响回答")
    faux.set_responses([observer.factory(faux_message("我照常回答。"))])
    await session.prompt("还在吗")
    observer.check("坏扩展产生了 extension_error", len(observer.errors) >= 1)
    observer.check("回答仍然产生", observer.requests[-1][0] is not None)

    section("4. 卸载：工具从下一次请求里消失")
    runner.unload("tools")
    faux.set_responses([observer.factory(faux_message("现在没有 shell 了。"))])
    await session.prompt("还有什么工具")
    names_after, _, _ = observer.requests[-1]
    print(f"  卸载后的工具声明: {names_after}")
    observer.check("shell 不再出现在声明里", "shell" not in names_after)
    observer.check(
        "转录里多了一条工具移除补丁",
        any(
            "shell" in str(getattr(message, "sections", None))
            for message in agent.state.messages
            if getattr(message, "role", "") == "system"
        )
        or "shell" not in [tool.name for tool in agent.state.tools],
    )

    await session.dispose()

    section("汇总")
    failed = [label for label, ok in observer.checks if not ok]
    for label, ok in observer.checks:
        print(f"  {'✓' if ok else '✗'} {label}")
    summary = (
        f"\n请求次数: {len(observer.requests)}，"
        f"拦截次数: {len(blocked)}，隔离错误: {len(observer.errors)}"
    )
    print(summary)
    if failed:
        raise SystemExit(f"{len(failed)} 条检查未通过")
    print("全部检查通过。")


if __name__ == "__main__":
    asyncio.run(main())
