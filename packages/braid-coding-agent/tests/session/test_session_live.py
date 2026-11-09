"""真实端点实测：会话树的持久化、重载与分支（DeepSeek）。

这是会花真钱的测试，默认被 ``-m "not network"`` 排除。运行方式：

```bash
uv run --env-file .env pytest \
    packages/braid-coding-agent/tests/session/test_session_live.py -m network -q -s
```

**请求预算：3 次。** 每次都在真实端点上完成"写会话 → 重载 → 再问"的完整链路。
``max_tokens`` 压得很低，回答限制在一句话内。

离线测试已经覆盖了树、投影、迁移的每个分支；这里要证明的是三件只有真端点才能证明的事：

1. **持久化文件就是事实来源**：第 2 次请求前会话从磁盘重新打开（全新的 SessionManager
   对象），模型的回答仍能接上第一次的回答——上下文不在内存里，就在那 8 行 JSONL 里。
2. **上下文随历史增长**：第 2 次请求的 ``usage.input`` 大于第 1 次，证明重载后的
   system + user + assistant 确实发给了模型。
3. **分支真的裁掉了历史**：拨回用户消息再问，第 3 次请求的 ``usage.input`` 回落；
   旧分支的回答仍在文件里，fork 出的新文件 parentSession 指回源文件。
"""

from __future__ import annotations

import asyncio
import os
import tempfile

import pytest

from braid_ai import (
    AssistantMessage,
    DoneEvent,
    ErrorEvent,
    Model,
    ModelCost,
    Models,
    OpenAICompatConfig,
    OpenAICompatProvider,
    SimpleStreamOptions,
    SystemMessage,
    TranscriptContext,
    UserMessage,
)
from braid_ai.utils.clock import SystemClock
from braid_coding_agent.session import SessionManager, SessionMessageEntry

pytestmark = pytest.mark.network

DEEPSEEK = Model(
    id="deepseek-chat",
    name="DeepSeek Chat",
    api="openai-completions",
    provider="deepseek",
    base_url="https://api.deepseek.com/v1",
    reasoning=False,
    input=["text"],
    cost=ModelCost(input=0.27, output=1.1),
    context_window=64_000,
    max_tokens=8192,
)

#: 凭证由 ``uv --env-file .env`` 注入进程环境，代码里不留任何密钥。
API_KEY_ENV = "DEEPSEEK_API_KEY"

MAX_TOKENS = 120


def require_key() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")


def live_models() -> Models:
    provider = OpenAICompatProvider(
        OpenAICompatConfig(base_url=DEEPSEEK.base_url),
        provider_id=DEEPSEEK.provider,
        env_keys=(API_KEY_ENV,),
        models=(DEEPSEEK,),
    )
    models = Models()
    models.set_provider(provider)
    return models


def text_of(message: AssistantMessage) -> str:
    return "".join(block.text for block in message.content if hasattr(block, "text"))


async def ask(models: Models, manager: SessionManager, question: str) -> AssistantMessage:
    """把问题写进会话，用会话投影出的上下文请求真实端点，把回答写回会话。"""
    manager.append_message(UserMessage(timestamp=SystemClock().now_ms(), content=question))
    context = manager.build_context()
    stream = models.stream_simple(
        DEEPSEEK,
        TranscriptContext(messages=context.messages),  # type: ignore[arg-type]
        SimpleStreamOptions(max_tokens=MAX_TOKENS, temperature=0.0),
    )
    final: AssistantMessage | None = None
    error: str | None = None
    async for event in stream:
        if isinstance(event, DoneEvent):
            final = event.message
        elif isinstance(event, ErrorEvent):
            error = event.message.error_message
    if final is None:
        raise AssertionError(f"真实端点没有返回最终消息: {error}")
    manager.append_message(final)
    return final


async def test_live_session_tree_persistence_and_branching() -> None:
    require_key()
    models = live_models()
    answers: list[AssistantMessage] = []

    async with asyncio.timeout(240):
        with tempfile.TemporaryDirectory() as tmp:
            manager = SessionManager.create("/proj", os.path.join(tmp, "sessions"))
            manager.append_message(
                SystemMessage(timestamp=SystemClock().now_ms(), content="回答只用一句话。")
            )

            # ---- 请求 1：首次提问，会话文件从此刻开始存在
            first = await ask(models, manager, "用一句话解释什么是会话树持久化。")
            answers.append(first)
            session_file = manager.get_session_file()
            assert session_file is not None and os.path.exists(session_file)
            assert first.stop_reason == "stop"
            with open(session_file, encoding="utf-8") as handle:
                assert len(handle.read().splitlines()) == 4
            input_1 = first.usage.input

            # ---- 重载 = resume：全新对象，从磁盘读回
            resumed = SessionManager.open(session_file)
            assert resumed.get_entry_count() == 3
            context = resumed.build_context()
            assert [message.role for message in context.messages] == ["system", "user", "assistant"]
            assert context.model is not None
            assert context.model.provider == DEEPSEEK.provider

            # ---- 请求 2：在重载后的会话上追问，输入必须大于第 1 次
            second = await ask(models, resumed, "它和把对话存成一个列表有什么区别？")
            answers.append(second)
            assert second.stop_reason == "stop"
            input_2 = second.usage.input
            assert input_2 > input_1, f"重载后的第 2 次请求没有带上历史：{input_1} -> {input_2}"

            # ---- 分支：拨回第一条用户消息，换一个问法
            user_entry = next(
                entry
                for entry in resumed.get_entries()
                if isinstance(entry, SessionMessageEntry) and isinstance(entry.message, UserMessage)
            )
            resumed.move_to(user_entry.id)
            third = await ask(models, resumed, "用打比方的说法再解释一次。")
            answers.append(third)
            assert third.stop_reason == "stop"
            input_3 = third.usage.input
            assert input_3 < input_2, "分支后的请求仍带着被放弃分支的回答"

            # ---- 旧分支仍在文件里；头 + system + user + a1 + user2 + a2 + user3 + a3 = 8 行
            with open(session_file, encoding="utf-8") as handle:
                assert len(handle.read().splitlines()) == 8
            assert len(resumed.get_children(user_entry.id)) == 2

            # ---- fork：把"第一次提问之前"的状态复制成新会话
            forked = resumed.fork(user_entry.id)
            forked_file = forked.get_session_file()
            assert forked_file is not None and forked_file != session_file
            forked_header = forked.get_header()
            assert forked_header is not None
            assert forked_header.parent_session == session_file

            print(f"\n[live] 3 次请求 usage.input：{input_1} -> {input_2} -> {input_3}")
            for index, answer in enumerate(answers, start=1):
                print(f"[live] 回答 {index}：{text_of(answer)!r}")
