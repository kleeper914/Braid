"""摘要的生成与压缩主流程。

压缩 = 准备（:mod:`.prepare`，纯计算）+ 摘要（本模块，一次或两次 LLM 调用）+
落盘（会话层，:meth:`SessionManager.append_compaction`）。本模块回答三个问题：

1. **摘要请求长什么样**：系统提示词禁止续写；用户消息是
   ``<conversation>``（序列化的历史）+ 可选 ``<previous-summary>`` + 结构化
   格式要求。格式（Goal / Constraints / Progress / Key Decisions / Next Steps /
   Critical Context）是**模型侧的协议**——下游的消费方是"下一次请求里的模型"，
   固定格式让它能可靠地找到"接下来做什么"。
2. **重复压缩怎么合并**：有 ``previous_summary`` 时换用"增量更新"提示词——
   保留旧信息、并入新进展。两次压缩各自摘要全量历史会让旧信息在两次改写中
   漂移，增量更新只改该改的部分。
3. **失败怎么界定**：``error`` 与 ``length`` 的响应不能当检查点（前者没有
   内容，后者是半截文本）；试图调用工具的响应同样是废品。三者都抛
   :class:`SummarizationError`，由调用方决定放弃——**失败的压缩不写条目，
   会话保持原样**。

split turn（切点落在一个回合中间）会发**两次**摘要请求：历史一份、被切断的
回合前缀一份，格式不同（前缀摘要只回答"用户要什么、做到哪了"），最后用
固定分隔符合并成一条。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Final, cast

from braid_agent.types import StreamFn
from braid_ai.cancel import CancelToken
from braid_ai.retry import RetryCallbacks, RetryPolicy, retry_assistant_call
from braid_ai.types import (
    AssistantMessage,
    JsonValue,
    Model,
    SimpleStreamOptions,
    SystemMessage,
    TextContent,
    TranscriptContext,
    Usage,
    UserMessage,
)
from braid_ai.utils.clock import Clock, SystemClock
from braid_ai.wire import content_text
from braid_coding_agent.compaction.prepare import CompactionPreparation
from braid_coding_agent.compaction.utils import (
    SUMMARIZATION_SYSTEM_PROMPT,
    compute_file_lists,
    format_file_operations,
    serialize_conversation,
)
from braid_coding_agent.messages import convert_to_llm

__all__ = [
    "SUMMARIZATION_PROMPT",
    "TURN_PREFIX_SUMMARIZATION_PROMPT",
    "UPDATE_SUMMARIZATION_PROMPT",
    "CompactionResult",
    "SummarizationError",
    "SummaryWithUsage",
    "compact",
    "complete_summarization",
    "generate_summary",
    "generate_summary_with_usage",
    "get_summarization_failure",
]

#: 首次摘要的用户提示词。
SUMMARIZATION_PROMPT: Final[
    str
] = """The messages above are a conversation to summarize. Create a structured context checkpoint summary that another LLM will use to continue the work.

Use this EXACT format:

## Goal
[What is the user trying to accomplish? Can be multiple items if the session covers different tasks.]

## Constraints & Preferences
- [Any constraints, preferences, or requirements mentioned by user]
- [Or "(none)" if none were mentioned]

## Progress
### Done
- [x] [Completed tasks/changes]

### In Progress
- [ ] [Current work]

### Blocked
- [Issues preventing progress, if any]

## Key Decisions
- **[Decision]**: [Brief rationale]

## Next Steps
1. [Ordered list of what should happen next]

## Critical Context
- [Any data, examples, or references needed to continue]
- [Or "(none)" if not applicable]

Keep each section concise. Preserve exact file paths, function names, and error messages."""

#: 重复压缩时的更新指令（嵌在 ``UPDATE_SUMMARIZATION_PROMPT`` 里）。
_UPDATE_SUMMARIZATION_INSTRUCTIONS: Final[
    str
] = """Update the existing structured summary with new information. RULES:
- PRESERVE all existing information from the previous summary
- ADD new progress, decisions, and context from the new messages
- UPDATE the Progress section: move items from "In Progress" to "Done" when completed
- UPDATE "Next Steps" based on what was accomplished
- PRESERVE exact file paths, function names, and error messages
- If something is no longer relevant, you may remove it

Use this EXACT format:

## Goal
[Preserve existing goals, add new ones if the task expanded]

## Constraints & Preferences
- [Preserve existing, add new ones discovered]

## Progress
### Done
- [x] [Include previously done items AND newly completed items]

### In Progress
- [ ] [Current work - update based on progress]

### Blocked
- [Current blockers - remove if resolved]

## Key Decisions
- **[Decision]**: [Brief rationale] (preserve all previous, add new)

## Next Steps
1. [Update based on current state]

## Critical Context
- [Preserve important context, add new if needed]

Keep each section concise. Preserve exact file paths, function names, and error messages."""

#: 重复压缩的用户提示词。
UPDATE_SUMMARIZATION_PROMPT: Final[str] = (
    "The messages above are NEW conversation messages to incorporate into the existing "
    "summary provided in <previous-summary> tags.\n\n" + _UPDATE_SUMMARIZATION_INSTRUCTIONS
)

#: split turn 时，被切断回合前缀的摘要提示词。
TURN_PREFIX_SUMMARIZATION_PROMPT: Final[
    str
] = """The messages above are earlier context from an ongoing conversation. Later messages are stored separately and do not need to be reconstructed.

Create a concise checkpoint of the user's request and the progress shown above. This checkpoint will be placed before the later messages so the conversation can continue with the necessary context.

## Original Request
[What did the user ask for?]

## Progress So Far
- [Key decisions and work completed in these messages]

## Context Needed to Continue
- [Information from these messages needed to understand the later work]

Only summarize information explicitly present above. Do not infer or recreate later messages."""


class SummarizationError(RuntimeError):
    """摘要响应不可用：error / length / 试图调用工具。压缩流程会就地失败，
    上层保证此时不写任何会话条目。"""


@dataclass(slots=True)
class SummaryWithUsage:
    """摘要文本 + 生成它的那次调用的用量。用量进压缩条目，会话总账才完整。"""

    text: str
    usage: Usage


@dataclass(slots=True)
class CompactionResult:
    """一次压缩的产出，:meth:`SessionManager.append_compaction` 的输入。

    ``details`` 的键是 camelCase（``readFiles``/``modifiedFiles``）：它原样
    写进会话文件，键名跟着 wire 约定走。
    """

    summary: str
    first_kept_entry_id: str
    tokens_before: int
    estimated_tokens_after: int | None = None
    usage: Usage | None = None
    details: JsonValue | None = None


def get_summarization_failure(response: AssistantMessage, label: str) -> str | None:
    """响应能否作为检查点持久化。不能时返回失败原因，能时返回 ``None``。

    ``length`` 停止的响应带着半截文本，存成检查点会污染后续每一次请求；
    这与主对话的处理不同——主对话里 ``length`` 是一条普通的助手消息，
    这里它是**要被反复重放的摘要**，标准必须更严。
    """
    if response.stop_reason == "error":
        return f"{label} failed: {response.error_message or 'Unknown error'}"
    if response.stop_reason == "length":
        return f"{label} failed: generation hit the token cap and the summary is incomplete"
    return None


def _summarization_options(
    model: Model,
    api_key: str | None,
    headers: dict[str, str] | None,
    signal: CancelToken | None,
    thinking_level: str | None,
) -> SimpleStreamOptions:
    """摘要请求的选项。不设 ``max_tokens``：摘要用模型自己的输出上限，
    设小了摘要会被截成废品。

    ``cache_breakpoints=()`` 关掉提示词缓存断点：这是一次性请求，写进缓存只会多付
    一笔缓存写费用，而它写的那段前缀（系统提示词 + 单条摘要指令）以后不会再被读到。
    """
    options = SimpleStreamOptions(
        signal=signal, api_key=api_key, headers=headers, cache_breakpoints=()
    )
    if model.reasoning and thinking_level and thinking_level != "off":
        options.reasoning = thinking_level  # type: ignore[assignment]
    return options


async def complete_summarization(
    model: Model,
    context: TranscriptContext,
    options: SimpleStreamOptions,
    stream_fn: StreamFn,
    *,
    retry: RetryPolicy | None = None,
    signal: CancelToken | None = None,
    callbacks: RetryCallbacks | None = None,
    sleep_fn: object | None = None,
) -> AssistantMessage:
    """所有摘要调用的唯一入口：单次 LLM 调用 + 有界重试。

    流式中断（socket 断开、``terminated``）不该让整次压缩功亏一篑，所以这里
    复用 :func:`braid_ai.retry.retry_assistant_call`；确定性错误与取消立即返回。
    """
    produce = _produce_response(stream_fn, model, context, options)
    return await retry_assistant_call(
        produce,
        retry,
        signal,
        callbacks,
        sleep_fn=sleep_fn,  # type: ignore[arg-type]
    )


def _produce_response(
    stream_fn: StreamFn, model: Model, context: TranscriptContext, options: SimpleStreamOptions
) -> Callable[[], Awaitable[AssistantMessage]]:
    async def produce() -> AssistantMessage:
        stream = stream_fn(model, context, options)
        return await stream.result()

    return produce


def _build_summarization_context(prompt_text: str, clock: Clock) -> TranscriptContext:
    """独立的摘要请求上下文：一条系统提示词 + 一条包裹好的用户消息。

    与主对话的转录完全无关——摘要模型看到的是一份材料，历史原文（虽然是
    序列化过的）都在这条用户消息里。
    """
    now = clock.now_ms()
    return TranscriptContext(
        messages=[
            SystemMessage(timestamp=now, content=SUMMARIZATION_SYSTEM_PROMPT),
            UserMessage(timestamp=now, content=[TextContent(text=prompt_text)]),
        ]
    )


async def generate_summary_with_usage(
    current_messages: Sequence[object],
    model: Model,
    *,
    stream_fn: StreamFn,
    api_key: str | None = None,
    headers: dict[str, str] | None = None,
    signal: CancelToken | None = None,
    custom_instructions: str | None = None,
    previous_summary: str | None = None,
    thinking_level: str | None = None,
    retry: RetryPolicy | None = None,
    callbacks: RetryCallbacks | None = None,
    clock: Clock | None = None,
    sleep_fn: object | None = None,
) -> SummaryWithUsage:
    """生成（或增量更新）一份结构化摘要，返回文本与用量。

    ``current_messages`` 是转录消息（可含编码层自定义角色），先过
    :func:`convert_to_llm` 折成 LLM 消息再序列化。
    """
    resolved_clock: Clock = clock if clock is not None else SystemClock()

    base_prompt = UPDATE_SUMMARIZATION_PROMPT if previous_summary else SUMMARIZATION_PROMPT
    if custom_instructions:
        base_prompt = f"{base_prompt}\n\nAdditional focus: {custom_instructions}"

    # 先折角色再序列化：custom / 摘要等编码层角色也要进材料。
    llm_messages = convert_to_llm(current_messages)  # type: ignore[arg-type]
    conversation_text = serialize_conversation(llm_messages)

    prompt_text = f"<conversation>\n{conversation_text}\n</conversation>\n\n"
    if previous_summary:
        prompt_text += f"<previous-summary>\n{previous_summary}\n</previous-summary>\n\n"
    prompt_text += base_prompt

    options = _summarization_options(model, api_key, headers, signal, thinking_level)
    response = await complete_summarization(
        model,
        _build_summarization_context(prompt_text, resolved_clock),
        options,
        stream_fn,
        retry=retry,
        signal=signal,
        callbacks=callbacks,
        sleep_fn=sleep_fn,
    )

    failure = get_summarization_failure(response, "Summarization")
    if failure:
        raise SummarizationError(failure)
    if any(block.__class__.__name__ == "ToolCall" for block in response.content):
        raise SummarizationError("Summarization attempted to call a tool")

    return SummaryWithUsage(text=content_text(response.content), usage=response.usage)


async def generate_summary(
    current_messages: Sequence[object],
    model: Model,
    *,
    stream_fn: StreamFn,
    api_key: str | None = None,
    headers: dict[str, str] | None = None,
    signal: CancelToken | None = None,
    custom_instructions: str | None = None,
    previous_summary: str | None = None,
    thinking_level: str | None = None,
    retry: RetryPolicy | None = None,
    callbacks: RetryCallbacks | None = None,
    clock: Clock | None = None,
    sleep_fn: object | None = None,
) -> str:
    """:func:`generate_summary_with_usage` 的只取文本便捷形式。"""
    result = await generate_summary_with_usage(
        current_messages,
        model,
        stream_fn=stream_fn,
        api_key=api_key,
        headers=headers,
        signal=signal,
        custom_instructions=custom_instructions,
        previous_summary=previous_summary,
        thinking_level=thinking_level,
        retry=retry,
        callbacks=callbacks,
        clock=clock,
        sleep_fn=sleep_fn,
    )
    return result.text


async def generate_turn_prefix_summary(
    messages: Sequence[object],
    model: Model,
    *,
    stream_fn: StreamFn,
    api_key: str | None = None,
    headers: dict[str, str] | None = None,
    signal: CancelToken | None = None,
    thinking_level: str | None = None,
    retry: RetryPolicy | None = None,
    callbacks: RetryCallbacks | None = None,
    custom_instructions: str | None = None,
    clock: Clock | None = None,
    sleep_fn: object | None = None,
) -> SummaryWithUsage:
    """split turn 的回合前缀摘要：只概括"用户要什么、做到哪了"。

    与历史摘要分开请求、分开提示词：前缀消息**还活着**（后面的保留消息是
    它的延续），摘要只需垫场，无需接管全部历史。
    """
    resolved_clock: Clock = clock if clock is not None else SystemClock()
    llm_messages = convert_to_llm(messages)  # type: ignore[arg-type]
    conversation_text = serialize_conversation(llm_messages)
    prompt_text = (
        f"# Conversation\n{conversation_text}\n\n# Instructions\n{TURN_PREFIX_SUMMARIZATION_PROMPT}"
    )
    if custom_instructions:
        prompt_text = f"{prompt_text}\n\nAdditional focus: {custom_instructions}"

    options = _summarization_options(model, api_key, headers, signal, thinking_level)
    response = await complete_summarization(
        model,
        _build_summarization_context(prompt_text, resolved_clock),
        options,
        stream_fn,
        retry=retry,
        signal=signal,
        callbacks=callbacks,
        sleep_fn=sleep_fn,
    )

    failure = get_summarization_failure(response, "Turn prefix summarization")
    if failure:
        raise SummarizationError(failure)
    if any(block.__class__.__name__ == "ToolCall" for block in response.content):
        raise SummarizationError("Turn prefix summarization attempted to call a tool")

    return SummaryWithUsage(text=content_text(response.content), usage=response.usage)


async def compact(
    preparation: CompactionPreparation,
    model: Model,
    *,
    stream_fn: StreamFn,
    api_key: str | None = None,
    headers: dict[str, str] | None = None,
    custom_instructions: str | None = None,
    signal: CancelToken | None = None,
    thinking_level: str | None = None,
    retry: RetryPolicy | None = None,
    callbacks: RetryCallbacks | None = None,
    clock: Clock | None = None,
    sleep_fn: object | None = None,
) -> CompactionResult:
    """执行一次压缩：按准备结果生成摘要并附上文件清单。

    这是压缩的**纯计算 + 模型调用**部分，不碰会话文件——落盘由调用方完成，
    这样"摘要成功但落盘失败"只有一种处理方式（放弃本次压缩，会话不变），
    不会出现"条目写了一半"的中间态。
    """
    read_files, modified_files = compute_file_lists(preparation.file_ops)

    if preparation.is_split_turn and preparation.turn_prefix_messages:
        history_text = preparation.previous_summary or "No prior history."
        history_usage: Usage | None = None
        if preparation.messages_to_summarize:
            history = await generate_summary_with_usage(
                preparation.messages_to_summarize,
                model,
                stream_fn=stream_fn,
                api_key=api_key,
                headers=headers,
                signal=signal,
                custom_instructions=custom_instructions,
                previous_summary=preparation.previous_summary,
                thinking_level=thinking_level,
                retry=retry,
                callbacks=callbacks,
                clock=clock,
                sleep_fn=sleep_fn,
            )
            history_text = history.text
            history_usage = history.usage
        prefix = await generate_turn_prefix_summary(
            preparation.turn_prefix_messages,
            model,
            stream_fn=stream_fn,
            api_key=api_key,
            headers=headers,
            signal=signal,
            thinking_level=thinking_level,
            retry=retry,
            callbacks=callbacks,
            custom_instructions=custom_instructions,
            clock=clock,
            sleep_fn=sleep_fn,
        )
        summary = f"{history_text}\n\n---\n\n**Turn Context (split turn):**\n\n{prefix.text}"
        summary_usage = (
            prefix.usage if history_usage is None else _combine_usage(history_usage, prefix.usage)
        )
    else:
        result = await generate_summary_with_usage(
            preparation.messages_to_summarize,
            model,
            stream_fn=stream_fn,
            api_key=api_key,
            headers=headers,
            signal=signal,
            custom_instructions=custom_instructions,
            previous_summary=preparation.previous_summary,
            thinking_level=thinking_level,
            retry=retry,
            callbacks=callbacks,
            clock=clock,
            sleep_fn=sleep_fn,
        )
        summary = result.text
        summary_usage = result.usage

    summary += format_file_operations(read_files, modified_files)

    if not preparation.first_kept_entry_id:
        raise SummarizationError("First kept entry has no UUID - session may need migration")

    return CompactionResult(
        summary=summary,
        first_kept_entry_id=preparation.first_kept_entry_id,
        tokens_before=preparation.tokens_before,
        usage=summary_usage,
        # details 是写进会话文件的 JSON 边界：键名用 camelCase。
        details=cast(JsonValue, {"readFiles": read_files, "modifiedFiles": modified_files}),
    )


def _combine_usage(first: Usage, second: Usage) -> Usage:
    """两次摘要调用的用量合并。split turn 会发
    两次请求，条目里的 usage 是两次之和，总账才不缺斤少两。"""
    return Usage(
        input=first.input + second.input,
        output=first.output + second.output,
        cache_read=first.cache_read + second.cache_read,
        cache_write=first.cache_write + second.cache_write,
        total_tokens=first.total_tokens + second.total_tokens,
        cost=type(first.cost)(
            input=first.cost.input + second.cost.input,
            output=first.cost.output + second.cost.output,
            cache_read=first.cost.cache_read + second.cost.cache_read,
            cache_write=first.cost.cache_write + second.cost.cache_write,
            total=first.cost.total + second.cost.total,
            total_from_provider=(
                first.cost.total_from_provider is True and second.cost.total_from_provider is True
            ),
        ),
    )
