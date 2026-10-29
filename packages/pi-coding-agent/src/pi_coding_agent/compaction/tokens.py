"""上下文体积的估算（S15）。

对应上游 ``pi/packages/coding-agent/src/core/compaction/compaction.ts`` 的
"Token calculation" 一节。压缩系统回答两个问题，都要先知道"现在用了多少 token"：

1. **该不该压缩**：``tokens > context_window - reserve_tokens``（:func:`should_compact`）；
2. **从哪里切**：从尾部向前累计消息体积，到 ``keep_recent_tokens`` 为止
   （:func:`find_cut_point`，在 :mod:`.prepare`）。

两个问题的精度要求不同：触发判断宁可用**真实 usage**（Provider 自报，最准），
切点选择只用**字符估算**（chars/4，宁高勿低）。于是这里有两套算法，由
:func:`estimate_context_tokens` 组合：最后一条带有效 usage 的助手消息之前的
历史按 usage 计，之后的尾巴按估算计。

为什么估算用 chars/4：英文平均 4 字符/token，中文约 1.5~2 字符/token，
所以对中文内容会**高估**——高估只会让压缩提前触发、多留一些余量，
低估却会让请求撞上窗口上限。这是刻意选错方向的"保守"估算。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from pi_ai.types import (
    AssistantMessage,
    ImageContent,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from pi_ai.wire import message_to_wire
from pi_coding_agent.session.entries import (
    BranchSummaryMessage,
    CompactionSummaryMessage,
    CustomMessage,
)

__all__ = [
    "ESTIMATED_IMAGE_CHARS",
    "ContextUsageEstimate",
    "calculate_context_tokens",
    "estimate_context_tokens",
    "estimate_tokens",
    "get_last_assistant_usage",
    "should_compact",
]

#: 一张图片在估算里折合的字符数。取自上游：一张中等分辨率的图片按 base64
#: 送进请求约几千 token，折算成 chars/4 口径就是 4800 字符。
ESTIMATED_IMAGE_CHARS: Final[int] = 4800


@dataclass(slots=True)
class ContextUsageEstimate:
    """上下文体积的估算结果，带出处。

    ``usage_tokens`` 是 Provider 自报的部分，``trailing_tokens`` 是其后的
    估算尾巴；``last_usage_index`` 是最后一条有效 usage 消息的下标，
    没有任何 usage 时为 ``None``。
    """

    tokens: int
    usage_tokens: int
    trailing_tokens: int
    last_usage_index: int | None


def calculate_context_tokens(usage: Usage) -> int:
    """一次调用的上下文占用。优先 Provider 自报的 ``total_tokens``，缺了再自己加。

    ``total_tokens`` 为 0 视为"没报"：部分 Provider 不填这个字段，
    组件相加（input + output + cache_read + cache_write）是同一件事的另一种报法。
    """
    return usage.total_tokens or usage.input + usage.output + usage.cache_read + usage.cache_write


def _content_chars(content: str | Sequence[TextContent | ImageContent]) -> int:
    """user/custom/toolResult 内容的字符数：text 按长度，image 按固定占位。

    块类型由参数类型约束（只有 text 与 image 两种），排除 text 后即是 image。
    """
    if isinstance(content, str):
        return len(content)
    chars = 0
    for block in content:
        if isinstance(block, TextContent):
            chars += len(block.text)
        else:
            chars += ESTIMATED_IMAGE_CHARS
    return chars


def estimate_tokens(message: object) -> int:
    """一条消息的 token 估算：字符数除以 4，向上取整。

    覆盖全部七种转录角色（``bashExecution`` 属 S16，尚无生产者）。
    各角色的体积构成与上游逐条对应：

    - **system**：content + 每个 section + ``tools_added`` 的 JSON 文本。
      工具声明是请求体的一部分，必须计入；
    - **assistant**：text/thinking 按文本，toolCall 按名字 + 参数 JSON；
    - **user / custom / toolResult**：文本与图片（见 :func:`_content_chars`）；
    - **branchSummary / compactionSummary**：摘要文本。

    认不出的消息返回 0：未来的自定义角色宁可少算，也不该在这里抛异常
    把一次压缩打断。
    """
    chars = 0
    match message:
        case SystemMessage():
            chars = _content_chars(message.content)
            if message.sections:
                for section in message.sections.values():
                    if section:
                        chars += len(section)
            if message.tools_added:
                chars += len(json.dumps(_tools_added_wire(message), ensure_ascii=False))
        case UserMessage() | CustomMessage():
            chars = _content_chars(message.content)  # type: ignore[arg-type]
        case AssistantMessage():
            for block in message.content:
                if isinstance(block, TextContent):
                    chars += len(block.text)
                elif isinstance(block, ToolCall):
                    chars += len(block.name) + len(json.dumps(block.arguments, ensure_ascii=False))
        case ToolResultMessage():
            chars = _content_chars(message.content)
        case BranchSummaryMessage() | CompactionSummaryMessage():
            chars = len(message.summary)  # type: ignore[attr-defined]
        case _:
            return 0
    return -(-chars // 4)  # ceil(chars / 4)，不引入浮点


def _tools_added_wire(message: SystemMessage) -> object:
    """工具声明按 **wire** 形状计数。

    不能直接 ``json.dumps(message.tools_added)``：那是 :class:`pi_ai.types.Tool`
    数据类，不是 JSON（S16 接上带工具声明的会话时踩到：``TypeError: Object of type
    Tool is not JSON serializable``，而估算路径只在 usage 缺失或错误响应时才走到，
    所以 S15 的测试没暴露它）。走 ``message_to_wire`` 让"算进预算的字节"与
    "真正发给模型的字节"是同一份编码。
    """
    return message_to_wire(message).get("toolsAdded", [])


def get_last_assistant_usage(messages: Sequence[object]) -> tuple[Usage, int] | None:
    """从后往前找最后一条带有效 usage 的助手消息，返回 ``(usage, 下标)``。

    aborted / error / 全零 usage 的消息不算：取消的请求没有真实账单，
    错误消息的 usage 也不反映真实上下文体积，拿它们估算会得出错误的触发判断。
    """
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if not isinstance(message, AssistantMessage):
            continue
        if message.stop_reason in ("aborted", "error"):
            continue
        usage = message.usage
        if calculate_context_tokens(usage) > 0:
            return usage, index
    return None


def estimate_context_tokens(messages: Sequence[object]) -> ContextUsageEstimate:
    """从消息列表估算上下文体积：usage 为主、估算补尾。

    混合策略的理由：Provider 的 usage 是服务端真实计数（含提示词模板、
    工具声明等客户端算不到的开销），最后一条助手消息的 usage 就是"那一刻
    的全部上下文"；之后新进来的消息（工具结果、用户消息）只能估算。
    两段相加，比纯估算准得多，比逐条拿 usage 简单得多。
    """
    found = get_last_assistant_usage(messages)
    if found is None:
        estimated = sum(estimate_tokens(message) for message in messages)
        return ContextUsageEstimate(
            tokens=estimated, usage_tokens=0, trailing_tokens=estimated, last_usage_index=None
        )

    usage, index = found
    usage_tokens = calculate_context_tokens(usage)
    trailing_tokens = sum(estimate_tokens(message) for message in messages[index + 1 :])
    return ContextUsageEstimate(
        tokens=usage_tokens + trailing_tokens,
        usage_tokens=usage_tokens,
        trailing_tokens=trailing_tokens,
        last_usage_index=index,
    )


def should_compact(context_tokens: int, context_window: int, settings: object) -> bool:
    """是否达到压缩触发线：``tokens > window - reserve``。

    ``settings`` 是 :class:`~pi_coding_agent.compaction.prepare.CompactionSettings`；
    类型在这里放宽是为了避免 tokens → prepare 的反向依赖。
    """
    if not getattr(settings, "enabled", False):
        return False
    return context_tokens > context_window - settings.reserve_tokens  # type: ignore[attr-defined]
