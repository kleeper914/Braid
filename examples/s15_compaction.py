"""上下文压缩。

    uv run python examples/s15_compaction.py --script fixtures/traces/s15_compaction/input.json

不联网、不需要 API Key：Faux Provider（脚本化响应）+ FakeClock，摘要请求与
主对话共用同一个 Provider。

三个场景，对应压缩的三种触发方式：

1. **阈值自动压缩（threshold）**：``tokens > window - reserve`` 越线后，
   请求前的检查自动把旧历史换成摘要——第二轮长输入发出之前上下文已经变小。
2. **手动压缩（manual）**：``/compact`` 的库入口 ``AgentSession.compact()``，
   自定义 instructions 进入摘要提示词；自动压缩被 ``enabled=False`` 关闭时
   手动压缩依然可用，重复压缩会得到 "Already compacted"。
3. **溢出恢复（overflow）**：显式溢出错误 → 省略失败尝试 → 压缩 → 续跑，
   一次有界的"压缩后重试"。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from braid_agent import Agent
from braid_ai import (
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    Model,
    ModelCost,
    Models,
    faux_message,
)
from braid_coding_agent.compaction import CompactionSettings
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.modes.json_mode import session_event_to_wire
from braid_coding_agent.session import (
    AgentSession,
    CompactionEndEvent,
    CompactionStartEvent,
    PromptBuilder,
    SessionManager,
)

ROOT: Final[Path] = Path(__file__).resolve().parents[1]
DEFAULT_SCRIPT: Final[Path] = ROOT / "fixtures" / "traces" / "s15_compaction" / "input.json"


@dataclass(slots=True)
class Spec:
    """trace fixture 的解析结果。"""

    clock_ms: int
    chunk_size: tuple[int, int]
    model: Model
    compaction: CompactionSettings
    big_prompt_chars: int
    overflow_error: str
    summaries: dict[str, str]


def load_spec(script: Path) -> Spec:
    data: dict[str, object] = json.loads(script.read_text(encoding="utf-8"))
    model_spec = data["model"]
    assert isinstance(model_spec, dict)
    compaction_spec = data["compaction"]
    assert isinstance(compaction_spec, dict)
    provider_spec = data["provider"]
    assert isinstance(provider_spec, dict)
    chunk = provider_spec["chunk_size"]
    assert isinstance(chunk, list)
    summaries_spec = data["summary_texts"]
    assert isinstance(summaries_spec, dict)
    return Spec(
        clock_ms=int(str(data["clock_ms"])),
        chunk_size=(int(str(chunk[0])), int(str(chunk[1]))),
        model=Model(
            id=str(model_spec["id"]),
            name=str(model_spec.get("name", model_spec["id"])),
            api="faux",
            provider="faux",
            base_url="http://localhost:0",
            reasoning=False,
            input=["text"],
            cost=ModelCost(),
            context_window=int(str(model_spec["context_window"])),
            max_tokens=int(str(model_spec["max_tokens"])),
        ),
        compaction=CompactionSettings(
            reserve_tokens=int(str(compaction_spec["reserve_tokens"])),
            keep_recent_tokens=int(str(compaction_spec["keep_recent_tokens"])),
        ),
        big_prompt_chars=int(str(data["big_prompt_chars"])),
        overflow_error=str(data["overflow_error"]),
        summaries={key: str(value) for key, value in summaries_spec.items()},
    )


@dataclass(slots=True)
class Rig:
    """一个装配好的会话与其 Faux Provider（演示里用它排脚本）。"""

    session: AgentSession
    provider: FauxProvider


def build_rig(spec: Spec, session_dir: Path, *, enabled: bool) -> Rig:
    """按 trace 装配一个会话。``enabled`` 只影响自动触发，手动压缩不受它约束。"""
    clock = FakeClock(now=spec.clock_ms, monotonic=0)
    faux = FauxProvider(chunk_size=spec.chunk_size, clock=clock, models=(spec.model,))
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)
    manager = SessionManager.create("/proj", str(session_dir), clock=clock)
    builder = PromptBuilder(
        cwd="/proj", tools=[], tool_snippets={}, tool_guidelines={}, clock=clock
    )
    agent = Agent(
        stream_fn=models.stream, model=spec.model, clock=clock, convert_to_llm=convert_to_llm
    )
    session = AgentSession(
        agent=agent,
        session=manager,
        models=models,
        prompt_builder=builder,
        clock=clock,
        compaction_settings=CompactionSettings(
            enabled=enabled,
            reserve_tokens=spec.compaction.reserve_tokens,
            keep_recent_tokens=spec.compaction.keep_recent_tokens,
        ),
    )
    return Rig(session=session, provider=faux)


def roles_of(session: AgentSession) -> list[str]:
    return [message.role for message in session.agent.state.messages]


def print_compaction_ends(rig: Rig, events: list[object]) -> None:
    ends = [event for event in events if isinstance(event, CompactionEndEvent)]
    for event in ends:
        assert event.result is not None
        print(
            f"  compaction_end: reason={event.reason}"
            f" tokens_before={event.result.tokens_before}"
            f" estimated_after={event.result.estimated_tokens_after}"
            f" first_kept={event.result.first_kept_entry_id[:8]}…"
        )
        wire = session_event_to_wire(event)
        print(f"  wire：{wire['type']} / reason={wire['reason']} / willRetry={wire['willRetry']}")
    starts = [event for event in events if isinstance(event, CompactionStartEvent)]
    print(f"  事件序列：{[event.reason for event in starts]}")
    print(f"  压缩后模型上下文角色：{roles_of(rig.session)}")


async def demo_threshold(spec: Spec) -> None:
    print("\n=== 1. 阈值自动压缩（threshold） ===")
    events: list[object] = []
    with tempfile.TemporaryDirectory() as sessions:
        rig = build_rig(spec, Path(sessions) / "s", enabled=True)
        rig.session.subscribe(events.append)
        rig.provider.set_responses(
            [
                faux_message("回" * 400),
                faux_message("回" * 400),
                faux_message(spec.summaries["threshold"]),
            ]
        )

        big = "x" * spec.big_prompt_chars
        print(
            f"  第一轮：{spec.big_prompt_chars} 字符输入（未过线；切点落在自己头上，摘要输入为空）"
        )
        await rig.session.prompt(big)
        entries = [e for e in rig.session.session.get_entries() if e.type == "compaction"]
        print(f"  压缩条目数：{len(entries)}")
        print(f"  第二轮：{spec.big_prompt_chars} 字符输入（请求前检查越线 → 先压缩再发请求）")
        await rig.session.prompt(big)

    print_compaction_ends(rig, events)


async def demo_manual(spec: Spec) -> None:
    print("\n=== 2. 手动压缩（/compact，enabled=False 依然可用） ===")
    with tempfile.TemporaryDirectory() as sessions:
        rig = build_rig(spec, Path(sessions) / "s", enabled=False)
        rig.provider.set_responses(
            [
                faux_message("回" * 400),
                faux_message("回" * 400),
                faux_message(spec.summaries["manual"]),
            ]
        )

        big = "q" * 500  # 125 token 一轮；两轮累计越过 keep_recent_tokens=200。
        await rig.session.prompt(big)
        await rig.session.prompt(big)
        print("  自动压缩已关闭（enabled=False）：手动压缩不受它约束")
        result = await rig.session.compact("重点讲压缩机制")
        print(
            f"  manual compact: tokens_before={result.tokens_before}"
            f" estimated_after={result.estimated_tokens_after}"
        )
        print(f"  摘要开头：{result.summary[:44]!r}")
        print(f"  details：{result.details}")
        print(f"  压缩后模型上下文角色：{roles_of(rig.session)}")

        try:
            await rig.session.compact()
        except Exception as exc:  # 演示重复压缩的报错路径。
            print(f"  再次压缩 → {type(exc).__name__}: {exc}")


async def demo_overflow(spec: Spec) -> None:
    print("\n=== 3. 溢出恢复（overflow → 压缩后续跑） ===")
    with tempfile.TemporaryDirectory() as sessions:
        rig = build_rig(spec, Path(sessions) / "s", enabled=True)
        rig.provider.set_responses(
            [
                faux_message("回" * 400),
                faux_message("回" * 400),
                faux_message("", stop_reason="error", error_message=spec.overflow_error),
                faux_message(spec.summaries["overflow"]),
                faux_message("恢复之后的回答"),
            ]
        )

        await rig.session.prompt("第一问")
        await rig.session.prompt("第二问")
        await rig.session.prompt("第三问")

    final = rig.session.agent.state.messages[-1]
    text = getattr(final, "content", [None])[0].text
    print("  第三轮以溢出错误结束 → 省略失败尝试 → 压缩 → 续跑")
    print(f"  最终回答：{text!r}")
    print(f"  压缩后模型上下文角色：{roles_of(rig.session)}（失败尝试已离开投影）")


async def main() -> None:
    parser = argparse.ArgumentParser(description="压缩演示（离线）")
    parser.add_argument(
        "--script",
        type=Path,
        default=DEFAULT_SCRIPT,
        help="trace fixture 的 input.json（默认用 s15_compaction）",
    )
    args = parser.parse_args()
    spec = load_spec(args.script)

    await demo_threshold(spec)
    await demo_manual(spec)
    await demo_overflow(spec)
    print("\n完成：以上全部离线运行，没有发出任何网络请求。")


if __name__ == "__main__":
    asyncio.run(main())
