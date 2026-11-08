"""S12 离线演示：把 Agent、会话树、提示词与模型选择组装成一个会话对象。

    uv run python examples/s12_session.py
    uv run python examples/s12_session.py --script fixtures/traces/s12_session/input.json

不联网、不需要 API Key：Faux Provider + FakeClock + 临时目录里的真实会话文件。

演示五件事：

1. **落盘时机**：用户消息在请求之前进文件，助手消息与工具结果在 ``message_end`` 进；
   跑完打印整个 JSONL，并和 golden 对拍事件类型序列；
2. **恢复是投影**：重新打开同一个文件、新建一个 AgentSession，转录等于 ``build_context``；
3. **模型切换可重放**：``set_model`` / ``set_thinking_level`` 写成 session 条目，
   下一次请求真的换了模型，历史助手消息保留原来的模型名；
4. **提示词是补丁**：把 ``cwd`` 换掉再问，转录里多出一条只含 ``cwd`` 节的系统消息；
5. **工具声明不重复发**：每一次请求前由循环比对"可执行集合 vs 转录里的声明"，
   一致时不产生任何系统消息。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from pi_agent import Agent, AgentTool, AgentToolResult
from pi_ai import (
    AssistantMessage,
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    JsonValue,
    Model,
    ModelCost,
    Models,
    SystemMessage,
    TextContent,
    ToolResultMessage,
    faux_message,
    faux_tool_call,
)
from pi_ai.types import AssistantMessageEvent
from pi_coding_agent.messages import convert_to_llm
from pi_coding_agent.session import (
    AgentSession,
    AgentSettledEvent,
    ModelChangedEvent,
    ModelChangeEntry,
    PromptBuilder,
    QueueUpdateEvent,
    SessionManager,
    SessionMessageEntry,
    ThinkingLevelChangedEvent,
    ThinkingLevelChangeEntry,
)
from pi_coding_agent.session.agent_session import SessionEvent

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SCRIPT = ROOT / "fixtures" / "traces" / "s12_session" / "input.json"


# ------------------------------------------------------------------------ 装配


@dataclass(slots=True)
class Trace:
    spec: dict[str, JsonValue]
    clock: FakeClock
    faux: FauxProvider
    models: Models
    tools: list[AgentTool]
    builder: PromptBuilder
    manager: SessionManager
    first_model: str
    second_model: str
    prompts: list[str]
    golden_types: list[str] = field(default_factory=list[str])

    def agent(self) -> Agent:
        return Agent(
            stream_fn=self.models.stream,
            model=self.faux.get_model(self.first_model),
            clock=self.clock,
            convert_to_llm=convert_to_llm,
        )

    def open_session(
        self, *, cwd: str | None = None, manager: SessionManager | None = None
    ) -> AgentSession:
        """按当前 trace 造一个会话；``cwd`` 变了就换一个新的 PromptBuilder。

        ``manager`` 省略时用 trace 自己那份。会话文件同一时刻只能有一个写入者
        （S30），所以"恢复"之后要把新的管理器显式传进来。
        """
        builder = self.builder
        if cwd is not None:
            builder = PromptBuilder(
                cwd=cwd,
                tools=self.builder.tools,
                tool_snippets=self.builder.tool_snippets,
                tool_guidelines=self.builder.tool_guidelines,
                append_system_prompt=self.builder.append_system_prompt,
                clock=self.clock,
            )
        return AgentSession(
            agent=self.agent(),
            session=manager if manager is not None else self.manager,
            models=self.models,
            prompt_builder=builder,
            clock=self.clock,
        )


def load_trace(script: Path, session_dir: Path) -> Trace:
    spec: dict[str, JsonValue] = json.loads(script.read_text(encoding="utf-8"))
    clock = FakeClock(now=int(spec["clock_ms"]), monotonic=0)  # type: ignore[arg-type]
    provider_spec = _dict(spec["provider"])
    models_spec = [_dict(item) for item in _list(spec["models"])]
    low, high = (int(item) for item in _list(provider_spec["chunk_size"]))  # type: ignore[arg-type]
    faux = FauxProvider(
        seed=int(provider_spec["seed"]),  # type: ignore[arg-type]
        chunk_size=(low, high),
        clock=clock,
        models=tuple(_model(item) for item in models_spec),
    )
    faux.set_responses([_response(item) for item in _list(spec["script"])])
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)

    prompt_spec = _dict(spec["system_prompt"])
    tools = [_tool(item) for item in _list(spec["tools"])]
    builder = PromptBuilder(
        cwd=str(prompt_spec["cwd"]),
        tools=tools,
        tool_snippets={str(item["name"]): str(item["snippet"]) for item in _list(spec["tools"])},
        tool_guidelines={
            str(item["name"]): tuple(str(line) for line in _list(item["guidelines"]))
            for item in _list(spec["tools"])
        },
        append_system_prompt=str(prompt_spec.get("append", "")),
        clock=clock,
    )
    manager = SessionManager.create(str(prompt_spec["cwd"]), str(session_dir), clock=clock)
    return Trace(
        spec=spec,
        clock=clock,
        faux=faux,
        models=models,
        tools=tools,
        builder=builder,
        manager=manager,
        first_model=str(spec["models"][0]["id"]),  # type: ignore[index]
        second_model=str(spec["models"][1]["id"]),  # type: ignore[index]
        prompts=[str(item) for item in _list(spec["prompts"])],
        golden_types=_golden_types(script.parent / "events.jsonl"),
    )


def _dict(value: JsonValue) -> dict[str, JsonValue]:
    assert isinstance(value, dict), value
    return value


def _list(value: JsonValue) -> list[JsonValue]:
    assert isinstance(value, list), value
    return value


def _model(spec: dict[str, JsonValue]) -> Model:
    return Model(
        id=str(spec["id"]),
        name=str(spec.get("name", spec["id"])),
        api="faux",
        provider="faux",
        base_url="http://localhost:0",
        reasoning=bool(spec.get("reasoning", False)),
        input=["text"],
        cost=ModelCost(),
        context_window=128_000,
        max_tokens=4096,
    )


def _response(spec: JsonValue) -> AssistantMessage:
    data = _dict(spec)
    blocks: list[TextContent] = []
    raw_calls = data.get("tool_calls")
    if isinstance(raw_calls, list):
        for raw in raw_calls:
            call = _dict(raw)
            blocks.append(  # type: ignore[arg-type]
                faux_tool_call(str(call["name"]), _dict(call["arguments"]), id=str(call["id"]))
            )
    text = data.get("text")
    if isinstance(text, str) and text:
        blocks.append(TextContent(text=text))
    return faux_message(blocks, stop_reason=str(data.get("stop_reason", "stop")))  # type: ignore[arg-type]


def _tool(spec: JsonValue) -> AgentTool:
    data = _dict(spec)
    result_text = str(_dict(data["result"])["text"])

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        del tool_call_id, signal, on_update
        return AgentToolResult(
            content=[TextContent(text=f"{result_text}（{args.get('path', '?')}）")]
        )

    return AgentTool(
        name=str(data["name"]),
        label=str(data.get("label", data["name"])),
        description=str(data.get("description", "")),
        parameters=_dict(data["parameters"]),
        execute=execute,
    )


def _golden_types(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [
        str(json.loads(line)["type"])
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ------------------------------------------------------------------------ 打印


def section(title: str) -> None:
    print(f"\n{'=' * 70}\n{title}\n{'=' * 70}")


def describe(event: SessionEvent) -> dict[str, JsonValue]:
    """把一条事件压成一行可比的记录。``message_update`` 只留类型与块下标。"""
    match event:
        case ModelChangedEvent():
            return {"type": event.type, "model": f"{event.model.provider}/{event.model.id}"}
        case ThinkingLevelChangedEvent():
            return {"type": event.type, "level": event.level}
        case QueueUpdateEvent():
            return {"type": event.type, "steering": event.steering, "follow_up": event.follow_up}
        case AgentSettledEvent():
            return {"type": event.type, "aborted": event.aborted}
        case _:
            pass
    record: dict[str, JsonValue] = {"type": event.type}
    message = getattr(event, "message", None)
    if message is not None:
        record["role"] = getattr(message, "role", "?")
        record["text"] = _text_of(message)
    assistant_event = getattr(event, "assistant_message_event", None)
    if assistant_event is not None:
        record["event"] = _event_type(assistant_event)
    tool_name = getattr(event, "tool_name", None)
    if tool_name is not None:
        record["tool"] = tool_name
    return record


def _event_type(event: AssistantMessageEvent) -> str:
    return str(event.type)


def _text_of(message: object) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    return "".join(
        block.text
        for block in content  # type: ignore[attr-defined]
        if isinstance(block, TextContent)
    )


def print_transcript(messages: list[object]) -> None:
    print("\n转录：")
    for index, message in enumerate(messages):
        role = getattr(message, "role", "?")
        if isinstance(message, AssistantMessage):
            calls = [
                f"{block.name}({json.dumps(block.arguments, ensure_ascii=False)})"  # type: ignore[attr-defined]
                for block in message.content
                if getattr(block, "type", "") == "toolCall"
            ]
            detail = ", ".join(filter(None, [_text_of(message), *calls]))
            print(f"  {index}. assistant   {message.stop_reason:8s} {detail!r} [{message.model}]")
        elif isinstance(message, ToolResultMessage):
            state = "error" if message.is_error else "ok"
            print(f"  {index}. toolResult  {message.tool_name} {state} {_text_of(message)!r}")
        elif isinstance(message, SystemMessage):
            print(f"  {index}. system      分节={list(message.sections or {})} ")
        else:
            print(f"  {index}. {role:11s} {_text_of(message)!r}")


# ------------------------------------------------------------------------ 演示


async def play(trace: Trace) -> list[dict[str, JsonValue]]:
    """跑完四段演示，返回按顺序记录的事件摘要（golden 就是这份摘要的 JSONL）。"""
    recorded: list[dict[str, JsonValue]] = []
    session = trace.open_session()
    session.subscribe(lambda event: recorded.append(describe(event)))

    section("1. 第一次提问：工具调用 + 回答，全程落盘")
    await session.prompt(trace.prompts[0])
    print_transcript(list(session.agent.state.messages))
    path = session.session.get_session_file()
    assert path is not None
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    print(f"\n会话文件 {len(lines)} 行（头 + {len(lines) - 1} 个条目）：")
    for line in lines:
        print(f"  {line}")

    section("2. 恢复：先放掉这个会话，再从文件里新建一个 AgentSession")
    # 同一个会话文件同一时刻只能有一个写入者（S30）。真实场景里是"进程退出后另一个
    # 进程打开它"，这里用 dispose 模拟那一刻：落盘收尾 + 交出文件锁。
    await session.dispose()
    manager = SessionManager.open(path, clock=trace.clock)
    projected = manager.build_context()
    print(f"投影出的消息：{_roles(projected.messages)}")
    print(f"记录里的模型：{projected.model}，思考级别：{projected.thinking_level}")
    session = trace.open_session(manager=manager)
    session.subscribe(lambda event: recorded.append(describe(event)))

    section("3. 换模型与思考级别：写成条目，下一次请求生效")
    await session.set_model("faux", trace.second_model)
    await session.set_thinking_level("high")
    for entry in session.session.get_entries():
        if isinstance(entry, ModelChangeEntry):
            print(f"  {entry.type:22s} {entry.provider}/{entry.model_id}")
        elif isinstance(entry, ThinkingLevelChangeEntry):
            print(f"  {entry.type:22s} {entry.thinking_level}")
    await session.prompt(trace.prompts[1])
    last = session.agent.state.messages[-1]
    assert isinstance(last, AssistantMessage)
    print(f"  最后一条助手消息来自：{last.provider}/{last.model}")
    print(f"  累计用量：input={session.usage.input} output={session.usage.output}")

    section("4. 提示词补丁：cwd 变了，只发一条含 cwd 节的系统消息")
    moved_cwd = trace.spec.get("moved_cwd", "/elsewhere")
    moved = trace.open_session(cwd=str(moved_cwd), manager=manager)
    moved.subscribe(lambda event: recorded.append(describe(event)))
    await moved.prompt(trace.prompts[2])
    patches = [
        entry.message
        for entry in moved.session.get_entries()
        if isinstance(entry, SessionMessageEntry) and isinstance(entry.message, SystemMessage)
    ]
    print(f"  转录里的系统消息共 {len(patches)} 条")
    print(f"  最后一条的分节：{list(patches[-1].sections or {})}")
    print(f"  分节内容：{(patches[-1].sections or {}).get('cwd', '')!r}")
    return recorded


async def run(trace: Trace) -> bool:
    recorded = await play(trace)

    section("5. 与 golden 对拍")
    seen = [record["type"] for record in recorded]
    if not trace.golden_types:
        print("  fixture 目录里没有 events.jsonl，跳过对拍")
        return True
    matched = seen == trace.golden_types
    print(f"  {len(seen)} 个事件，类型序列{'一致' if matched else '不一致'}")
    if not matched:
        print(f"  实际：{seen}")
        print(f"  期望：{trace.golden_types}")
    return matched


def _roles(messages: list[object]) -> list[str]:
    return [getattr(message, "role", "?") for message in messages]


async def main() -> None:
    parser = argparse.ArgumentParser(description="S12 AgentSession 编排演示（离线）")
    parser.add_argument(
        "--script",
        type=Path,
        default=DEFAULT_SCRIPT,
        help="trace fixture 的 input.json（默认用 s12_session）",
    )
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as tmp:
        trace = load_trace(args.script, Path(tmp) / "sessions")
        matched = await run(trace)

    print("\n完成：以上全部离线运行，没有发出任何网络请求。")
    if not matched:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
