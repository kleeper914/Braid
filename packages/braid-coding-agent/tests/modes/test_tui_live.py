"""S44 真实端点实测（DeepSeek）：全屏 TUI 的事件驱动链路。

运行方式：

```bash
uv run --env-file .env pytest \
  packages/braid-coding-agent/tests/modes/test_tui_live.py -m network -q -s
```

**请求预算：硬上限 5 次。** 单次 prompt 里模型会顺序调用 update_plan、read、
再更新计划并回答，实测 3–4 次请求。`RequestBudget` 在 stream_fn 上计数，超过
上限立即抛错，避免"测试写错→烧掉几十次请求"。

离线用例已覆盖视图模型归约、布局与 resize；这里只回答离线回答不了的问题：
真实 reasoning 模型的 ``ThinkingDelta`` 事件能否在执行期间驱动"小思考卡"滚动、
真实工具调用能否生成独立工具卡、真实 ``update_plan`` 事件能否让计划面板在一次
运行里同步到完成状态。
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path

import pytest

from braid_agent import Agent, AgentTool
from braid_ai import (
    Model,
    ModelCost,
    Models,
    OpenAICompatConfig,
    OpenAICompatProvider,
    SimpleStreamOptions,
    StreamOptions,
    TextContent,
    ToolResultMessage,
)
from braid_ai.event_stream import AssistantMessageEventStream
from braid_ai.types import TranscriptContext
from braid_ai.utils.clock import SystemClock
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.modes.tui_model import TuiModel, TuiSnapshot
from braid_coding_agent.render.theme import LIGHT_THEME
from braid_coding_agent.session import AgentSession, PlanStore, PromptBuilder, SessionManager
from braid_coding_agent.session.agent_session import SessionEvent
from braid_coding_agent.session.entries import SessionMessageEntry
from braid_coding_agent.tools import (
    PROMPT_GUIDELINES,
    PROMPT_SNIPPETS,
    create_read_tool,
    create_update_plan_tool,
)

pytestmark = pytest.mark.network

BASE_URL = "https://api.deepseek.com/v1"
API_KEY_ENV = "DEEPSEEK_API_KEY"
MODEL = Model(
    id="deepseek-flash",
    name="DeepSeek Flash",
    api="openai-completions",
    provider="deepseek",
    base_url=BASE_URL,
    reasoning=True,
    input=["text"],
    cost=ModelCost(),
    context_window=128_000,
    max_tokens=8192,
)
REQUEST_BUDGET = 5
MAX_TOKENS = 800


class RequestBudget:
    def __init__(self, limit: int) -> None:
        self._limit = limit
        self.used = 0

    def charge(self) -> None:
        self.used += 1
        if self.used > self._limit:
            raise RuntimeError(f"实测请求数超过预算 {self._limit} 次，测试中止")


def require_key() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")


def live_models() -> Models:
    provider = OpenAICompatProvider(
        OpenAICompatConfig(base_url=BASE_URL),
        provider_id="deepseek",
        env_keys=(API_KEY_ENV,),
        models=(MODEL,),
    )
    models = Models()
    models.set_provider(provider)
    return models


def text_of(message: object) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    return "".join(
        block.text
        for block in content  # type: ignore[attr-defined]
        if isinstance(block, TextContent)
    )


async def test_live_tui_event_pipeline() -> None:
    require_key()
    models = live_models()
    budget = RequestBudget(REQUEST_BUDGET)
    marker = "TUI 状态呈现来自真实事件"

    async with asyncio.timeout(300):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "ws"
            workspace.mkdir()
            notes = "第一行：" + marker + "。\n第二行：测试结束。\n"
            (workspace / "notes.txt").write_text(notes, encoding="utf-8")
            manager = SessionManager.create(
                str(workspace), str(Path(tmp) / "sessions"), clock=SystemClock()
            )
            plan_store = PlanStore(session=manager)

            def stream_fn(
                model: Model, context: TranscriptContext, options: StreamOptions | None
            ) -> AssistantMessageEventStream:
                budget.charge()
                return models.stream(model, context, options)

            read: AgentTool = create_read_tool(str(workspace))
            plan_tool: AgentTool = create_update_plan_tool(plan_store)
            builder = PromptBuilder(
                cwd=str(workspace),
                tools=[read, plan_tool],
                tool_snippets={
                    "read": PROMPT_SNIPPETS["read"],
                    "update_plan": PROMPT_SNIPPETS["update_plan"],
                },
                tool_guidelines={
                    "read": PROMPT_GUIDELINES["read"],
                    "update_plan": PROMPT_GUIDELINES["update_plan"],
                },
                append_system_prompt="用中文回答，一次只说一句话。",
                clock=SystemClock(),
            )
            agent = Agent(
                stream_fn=stream_fn,
                model=MODEL,
                thinking_level="high",
                convert_to_llm=convert_to_llm,
                stream_options=SimpleStreamOptions(max_tokens=MAX_TOKENS, temperature=0.0),
            )
            session = AgentSession(
                agent=agent,
                session=manager,
                models=models,
                prompt_builder=builder,
                clock=SystemClock(),
                plan=plan_store,
            )

            # TUI 视图模型订阅真实会话事件。额外抓每一帧快照，证明思考卡在
            # **执行过程中**真的被 reasoning 事件填充过（回合末尾会收起）。
            view = TuiModel(model=MODEL, theme=LIGHT_THEME, color=False, permission_mode="full")
            snapshots_during_run: list[TuiSnapshot] = []

            def observe(event: SessionEvent) -> None:
                view.handle_event(event)
                snapshots_during_run.append(view.snapshot())

            unsubscribe = session.subscribe(observe)

            # 单次 prompt：真实计划更新 + 工具调用 + reasoning + 计划同步到完成。
            await session.prompt(
                "任务分几步按顺序做：先用 update_plan 列两步计划（读文件、汇报）；"
                "再用 read 工具读取 notes.txt 全部内容；"
                "读到后把计划两步都标为 completed；最后用一句话概括文件内容。"
            )
            snap = view.snapshot()

            print(
                f"[live] requests={budget.used}/{REQUEST_BUDGET}\n"
                f"[live] tool_cards="
                f"{[(c.call_id, c.label, c.status) for c in snap.tool_cards]}\n"
                f"[live] 思考卡出现帧数="
                f"{sum(1 for s in snapshots_during_run if s.thinking)}\n"
                f"[live] plan={snap.plan}\n"
                f"[live] history_lines={len(snap.history_lines)}"
            )

            # 真实工具调用产生了按 id 独立的完成卡片。
            assert len(snap.tool_cards) >= 1, (
                f"真实工具调用应生成工具卡，实际卡数 {len(snap.tool_cards)}"
            )
            assert any(
                card.label.startswith("read") and card.status == "done" for card in snap.tool_cards
            ), f"read 工具卡应完成，实际 {[c.label for c in snap.tool_cards]}"

            # 真实 reasoning 事件在执行期间驱动了小思考卡滚动。
            # 回合末尾思考卡会收起，所以看运行期间抓到的快照。
            thinking_lines = [
                len(s.thinking.lines)
                for s in snapshots_during_run
                if s.thinking is not None and s.thinking.lines
            ]
            assert thinking_lines, "执行过程中 reasoning 应驱动小思考卡出现"
            assert max(thinking_lines) <= 4, "思考卡只应滚动展示末尾几行"

            # 真实 update_plan 事件让计划面板出现，并在同一次运行里同步完成状态。
            assert snap.plan is not None, "真实 update_plan 应让计划面板出现"
            assert snap.plan.total >= 2, f"计划应有至少两步，实际 {snap.plan.total}"
            assert snap.plan.completed >= 1, (
                f"模型应把计划步骤标记完成，实际 {snap.plan.completed}/{snap.plan.total}"
            )

            # 工具结果真的进了转录。
            entries = manager.get_entries()
            tool_results = [
                entry.message
                for entry in entries
                if isinstance(entry, SessionMessageEntry)
                and isinstance(entry.message, ToolResultMessage)
            ]
            assert tool_results, "真实工具调用应产生工具结果消息"
            assert any(marker in text_of(message) for message in tool_results)

            unsubscribe()
            assert budget.used <= REQUEST_BUDGET
