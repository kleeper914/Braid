"""真实端点实测：手动压缩的完整链路（DeepSeek）。

这是会花真钱的测试，默认被 ``-m "not network"`` 排除。运行方式：

```bash
uv run --no-sync --env-file .env pytest \\
    packages/braid-coding-agent/tests/compaction/test_live_compaction.py -m network -q -s
```

**请求预算：4 次**（由 :class:`RequestBudget` 强制，超了立刻失败）。

离线测试已经用 faux 覆盖了压缩的全部分支；这里要证明的是三件只有真端点
才能证明的事：

1. **摘要请求在真实端点上成立**：序列化的 ``<conversation>`` 提示词、
   ``Additional focus`` 自定义指令，DeepSeek 能按结构化格式返回可用的摘要，
   ``stop_reason="stop"``、无工具调用，写入 :class:`CompactionEntry`。
2. **压缩后的投影真实成立**：摘要以 ``compactionSummary``（user 形态）垫在
   上下文最前，保留区间跟在后面；被摘要的原文离开模型上下文，但原始条目
   都还在会话文件里。
3. **压缩后模型仍然记得被摘要掉的事实**：提问"之前给出的数字"，模型从
   摘要里恢复它——这是压缩系统存在的意义，也是唯一无法离线证明的一环。

请求分配：两轮主对话（1、2）→ 手动压缩的摘要请求（3）→ 验证记忆的提问（4）。
"""

from __future__ import annotations

import asyncio
import os
import tempfile

import pytest

from braid_agent import Agent
from braid_ai import (
    AssistantMessage,
    Model,
    ModelCost,
    Models,
    OpenAICompatConfig,
    OpenAICompatProvider,
    SimpleStreamOptions,
    StreamOptions,
    TranscriptContext,
)
from braid_ai.event_stream import AssistantMessageEventStream
from braid_coding_agent.compaction import CompactionSettings
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.session import (
    AgentSession,
    CompactionEndEvent,
    CompactionEntry,
    CompactionStartEvent,
    PromptBuilder,
    SessionManager,
    SessionMessageEntry,
)

pytestmark = pytest.mark.network

BASE_URL = "https://api.deepseek.com/v1"
API_KEY_ENV = "DEEPSEEK_API_KEY"
MODEL_ID = "deepseek-chat"

#: 五次请求的上限：两轮主对话 + 摘要一至两次（切在 assistant 上构成 split
#: turn 时是历史与前缀两次）+ 一次验证提问。仍在本切片"每次实测 ≤ 5 次"的
#: 约束之内。
REQUEST_BUDGET = 5

#: 压缩预算：压到 8 token。chars/4 估算下两轮累计只有 ~75 token，预算必须
#: 小于第二轮的累计体积，切点才会落在 u2 或 a2——保留区间以 user 开场
#: （或只有一条 assistant），请求里不会出现两条连续的 assistant 消息。
#: 实测发现 DeepSeek 会拒绝"summary(user) 之后直接跟两条 assistant"的序列
#: （切在第一轮 assistant 时就会出现），这是真实端点对压缩投影的额外约束。
KEEP_RECENT_TOKENS = 8

MAX_TOKENS = 256

#: 第一轮的输入：足够长（约 500 token），并埋一个"压缩后必须还记得"的事实。
FIRST_TASK = (
    "请记住这个数字：47。后面的任务都要用到它。\n\n"
    "任务背景：我们在做一个命令行工具，需要把用户的操作记录追加到一个 JSONL 文件里。"
    "每行是一条 JSON，包含时间戳、动作类型和动作对象。文件写坏了要能容忍最后一行不完整。"
    "请用三句话概括这个设计里最关键的三个约束。"
)

SECOND_TASK = "继续上面的记录工具：如果两个进程同时追加同一个文件，应该怎么处理？用两句话回答。"

VERIFY_PROMPT = "我之前告诉你的数字是多少？只回答数字本身。"


class RequestBudget:
    """模型请求计数器：到上限就抛错，避免"测试写错→烧掉几十次请求"。"""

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


def chat_model() -> Model:
    return Model(
        id=MODEL_ID,
        name="DeepSeek Chat",
        api="openai-completions",
        provider="deepseek",
        base_url=BASE_URL,
        reasoning=False,
        input=["text"],
        cost=ModelCost(),
        context_window=128_000,
        max_tokens=8_192,
    )


def build_session(
    api_key: str, workspace: str, events: list[object]
) -> tuple[AgentSession, RequestBudget]:
    budget = RequestBudget(REQUEST_BUDGET)
    provider = OpenAICompatProvider(
        OpenAICompatConfig(base_url=BASE_URL, api_key=api_key),
        provider_id="deepseek",
        models=(chat_model(),),
    )
    models = Models()
    models.set_provider(provider)

    def stream_fn(
        model: Model, context: TranscriptContext, options: StreamOptions | None
    ) -> AssistantMessageEventStream:
        budget.charge()
        prompt_chars = sum(len(str(getattr(m, "content", ""))) for m in context.messages)
        print(f"    [live] 第 {budget.used} 次请求（输入约 {prompt_chars} 字符）")
        return models.stream(model, context, options)

    builder = PromptBuilder(
        cwd=workspace,
        tools=[],
        tool_snippets={},
        tool_guidelines={},
        append_system_prompt="用中文回答，简洁。",
    )
    agent = Agent(
        stream_fn=stream_fn,  # type: ignore[arg-type]
        model=chat_model(),
        convert_to_llm=convert_to_llm,
        stream_options=SimpleStreamOptions(max_tokens=MAX_TOKENS, temperature=0.0),
    )
    session = AgentSession(
        agent=agent,
        session=SessionManager.create(workspace),
        models=models,
        prompt_builder=builder,
        compaction_settings=CompactionSettings(keep_recent_tokens=KEEP_RECENT_TOKENS),
    )

    def record(event: object) -> None:
        events.append(event)

    session.subscribe(record)
    return session, budget


def compaction_entry(session: AgentSession) -> CompactionEntry | None:
    for entry in session.session.get_entries():
        if isinstance(entry, CompactionEntry):
            return entry
    return None


async def test_live_manual_compaction_preserves_fact_through_summary() -> None:
    require_key()
    api_key = os.environ[API_KEY_ENV]
    events: list[object] = []

    with tempfile.TemporaryDirectory() as tmp:
        session, budget = build_session(api_key, tmp, events)
        async with asyncio.timeout(300):
            await session.prompt(FIRST_TASK)
            await session.prompt(SECOND_TASK)

            result: object = None
            try:
                result = await session.compact("重点保留用户给出的数字，逐字保留")
            except Exception:
                # 诊断信息：打印每条条目的估算体积与切点推演，避免盲目重跑。
                from braid_coding_agent.compaction import estimate_tokens

                for e in session.session.get_entries():
                    tokens = (
                        estimate_tokens(e.message) if isinstance(e, SessionMessageEntry) else None
                    )
                    print(f"    [诊断] entry={e.type} tokens={tokens}")
                raise

            await session.prompt(VERIFY_PROMPT)

    # ---- 压缩条目与事件 ------------------------------------------------
    entry = compaction_entry(session)
    assert entry is not None, "手动压缩应写入一条 CompactionEntry"
    assert entry.first_kept_entry_id
    assert entry.tokens_before > 0
    assert result.estimated_tokens_after is not None
    assert isinstance(entry.details, dict)
    assert set(entry.details) == {"readFiles", "modifiedFiles"}
    starts = [e for e in events if isinstance(e, CompactionStartEvent)]
    ends = [e for e in events if isinstance(e, CompactionEndEvent)]
    assert [e.reason for e in starts] == ["manual"]
    assert len(ends) == 1 and ends[0].error_message is None

    # ---- 压缩后的投影：摘要在前，原始历史仍在文件里 --------------------
    context = session.session.build_context()
    roles = [message.role for message in context.messages]
    assert roles[0] == "system"
    assert "compactionSummary" in roles, f"摘要应进入模型上下文：{roles}"
    raw_entries = [e for e in session.session.get_entries() if isinstance(e, SessionMessageEntry)]
    assert len(raw_entries) >= 5, "原始条目一个都不能少（压缩不删除历史）"
    # 被摘要的第一轮原文还在原始历史里，但已不在模型投影中。
    projection_texts = [str(getattr(m, "content", "")) for m in context.messages]
    assert not any("JSONL" in text and "追加" in text for text in projection_texts), (
        "第一轮的原文应已离开模型上下文"
    )

    # ---- 模型从摘要里恢复事实 ------------------------------------------
    final = session.agent.state.messages[-1]
    assert isinstance(final, AssistantMessage)
    assert final.stop_reason == "stop", f"验证提问失败：{final.error_message!r}"
    answer = final.content[0].text
    assert "47" in answer, f"模型应从摘要里恢复数字 47，实际回答：{answer!r}"

    assert budget.used == REQUEST_BUDGET
    print(f"\n[live] 摘要（前 120 字符）：{entry.summary[:120]!r}")
    after = result.estimated_tokens_after
    print(f"[live] tokens_before={entry.tokens_before} estimated_after={after}")
    print(f"[live] 压缩后上下文角色：{roles}")
    print(f"[live] 验证提问的回答：{answer!r}")
