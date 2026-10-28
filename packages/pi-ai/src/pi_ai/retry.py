"""可重试错误的分类与有界退避。

对应上游 ``pi/packages/ai/src/utils/retry.ts``。它回答 S14 的第一个问题：
**哪些错误值得再试一次，哪些应该立刻把控制权交回调用方。**

两个职责放在一起的道理（上游同款布局）：

- **分类器**（:func:`is_retryable_assistant_error`）靠错误文本的正则识别"瞬时故障"。
  它必须和重试循环住在同一个模块里，否则每次调整模式都要跨文件对账——文本匹配的
  误报（把配额耗尽当限流）会让重试循环烧钱，漏报会让用户手动重试本来能自动恢复的请求。
- **重试循环**（:func:`retry_assistant_call`）只做三件事：指数退避、可取消的等待、
  把取消归一化成 ``stop_reason="aborted"`` 的助手消息。

错误分类的铁律，全部来自上游注释里的真实事故：

- 配额、账单、订阅限制**永不重试**（``insufficient_quota``/``billing``/月度限额）。
  这些错误重试一次就多扣一次调用，还让用户晚几十秒才知道要充值。
- 状态码匹配必须防"数字撞车"：``429`` 不能匹配到请求 id 里的 ``...429...``，
  所以两侧加了字母数字断言（上游 #11057）。
- ``too many tokens`` 之类的溢出词**不属于这里**——溢出走恢复路径（:mod:`pi_ai.overflow`
  与会话层钩子），重试只会原样再撞一次。

退避公式：``base_delay_ms * 2^(attempt-1)```，上限 ``max_agent_delay_ms``
（缺省 60 秒）。初始调用不算重试；``max_retries=0`` 表示不重试。

与上游的语义差异见 ``PARITY.md`` S14 节：取消令牌是轮询式的
（:mod:`pi_ai.cancel` 的设计），因此退避睡眠按固定间隔检查取消标志，
而不是像 ``AbortSignal`` 那样事件式唤醒。
"""

from __future__ import annotations

import asyncio
import inspect
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Final

from pi_ai.cancel import CancelToken
from pi_ai.types import AssistantMessage

__all__ = [
    "DEFAULT_MAX_AGENT_RETRY_DELAY_MS",
    "RetryBackoffCancelled",
    "RetryCallbacks",
    "RetryPolicy",
    "RetrySleepFn",
    "backoff_sleep",
    "is_retryable_assistant_error",
    "retry_assistant_call",
    "retry_delay_ms",
]

#: 会话层重试延迟的缺省上限（毫秒），与上游 ``DEFAULT_MAX_AGENT_RETRY_DELAY_MS`` 一致。
DEFAULT_MAX_AGENT_RETRY_DELAY_MS: Final[int] = 60_000

#: 退避睡眠检查取消标志的间隔（秒）。取消是轮询式的：最多晚这么久才醒。
_POLL_INTERVAL_SECONDS: Final[float] = 0.05

#: 指数上限。Python 的 int 不会溢出，但 ``2**10000`` 会卡死计算；
#: 2^62 乘任何毫秒级基数都远超 60 秒上限，之后再 ``min`` 截断即可。
_MAX_BACKOFF_EXPONENT: Final[int] = 62


def _join_patterns(patterns: list[str]) -> re.Pattern[str]:
    """把一组子模式合成一个大小写不敏感的正则，与上游 ``buildProviderErrorPattern`` 一致。"""
    return re.compile("|".join(patterns), re.IGNORECASE)


#: 订阅/账户级限额：到顶之后要等的是整月或整个结算周期，重试毫无意义。
_NON_RETRYABLE_PROVIDER_LIMIT_PATTERN: Final[re.Pattern[str]] = _join_patterns(
    [
        # OpenCode Zen 免费档/Go 档返回的 429 JSON 错误类型——是订阅限额，不是瞬时限流。
        r"GoUsageLimitError",
        r"FreeUsageLimitError",
        # OpenCode Go 订阅限额文案：让用户去开通余额支付。
        r"Monthly usage limit reached",
        r"available balance",
        # 通用配额/预算/账单耗尽。``insufficient_quota`` 是 OpenAI 的配额错误码。
        r"insufficient_quota",
        r"out of budget",
        r"quota exceeded",
        r"billing",
        # Sign in with ChatGPT：订阅共享限额，按小时重置而非按秒。
        r"subscription_sharing_usage_limit_exceeded",
        # ChatGPT Business：工作区管理员设置的个人用量上限，只有管理员能调。
        r"subscription_sharing_workplace_individual_usage_limit_exceeded",
    ]
)

#: 瞬时故障：服务端过载、限流、网络与传输层中断。模式逐条对应上游注释里的真实事故编号。
_RETRYABLE_PROVIDER_ERROR_PATTERN: Final[re.Pattern[str]] = _join_patterns(
    [
        # 通用的服务端负载与瞬时故障文案。
        r"overloaded",
        r"server_busy",
        r"servers are currently busy",
        r"currently experiencing high demand",
        r"model is at capacity",
        r"rate.?limit",
        r"too many requests",
        # 状态码两侧断言：不能是更长单词或数字的一部分，比如请求 id 里的数字（#11057）。
        r"(?<![a-z0-9])(?:429|500|502|503|504|520|524)(?![a-z0-9])",
        # "The service is temporarily unavailable"（#10965）。
        r"service.?(?:is.?)?(?:temporarily.?)?unavailable",
        r"server.?error",
        r"internal.?error",
        # 包装层/网关转发上游失败：OpenRouter "Provider returned error"（#2264）等。
        r"provider.?returned.?(?:an.?)?error",
        r"exceeded request buffer limit while retrying upstream",
        # 网关以 response.failed 事件转发上游流失败（#10920）。
        r"unable to forward upstream",
        r"upstream.?request.?failed",
        r"upstream_stream_read_error",
        r"stream was interrupted",
        r"http/?2 stream failed",
        # 网络、代理与 fetch 传输失败，含 DNS 解析失败与 socket 中断（#733、#3317）。
        r"network.?error",
        r"connection.?error",
        r"connection.?refused",
        r"connection.?lost",
        r"other side closed",
        r"fetch failed",
        # node-fetch 系统错误，例如 google-vertex 刷新 OAuth 令牌失败，reason 常为空（#10996）。
        r"request to \S+ failed, reason:",
        r"getaddrinfo",
        r"ENOTFOUND",
        r"EAI_AGAIN",
        r"upstream.?connect",
        r"reset before headers",
        r"socket hang up",
        r"socket connection was closed",
        r"timed? out",
        r"timeout",
        r"terminated",
        # WebSocket 传输层用 close/error 文本报告失败。
        r"websocket.?closed",
        r"websocket.?error",
        # SDK 与传输层提前断流：Anthropic（#4433）、Bedrock/Smithy（#3594）等。
        r"ended without",
        r"stream ended before message_stop",
        r"stream ended before a terminal response event",
        r"http2 request did not get a response",
        # 包裹 Codex CLI 的代理在中途断流（#11057）。
        r"stream disconnected before completion",
        # Node ERR_HTTP2_STREAM_CANCEL：HTTP/2 会话在请求发出前死亡（#10379）。
        r"pending stream has been canceled",
        # Provider 要求的重试延迟超上限，交给外层重试策略处理（#1123）。
        r"retry delay",
        # OpenAI Responses 与 Bedrock 流异常中的显式重试指引（#6019）。
        r"you can retry your request",
        r"try your request again",
        r"please retry your request",
        # gRPC 系 provider（如 NVIDIA NIM）的资源耗尽。
        r"ResourceExhausted",
        # Sign in with ChatGPT：用量或用户数据暂时不可用，可能不带 503 出现。
        r"subscription_sharing_usage_unavailable",
        r"subscription_sharing_user_unavailable",
    ]
)


@dataclass(slots=True)
class RetryPolicy:
    """重试策略：有界次数 + 指数退避。

    与上游 ``RetryPolicy`` 接口一致，也对应 coding-agent 设置里的 ``retry`` 段。
    ``max_retries`` 是**重试次数上限**，初始调用不计入：``max_retries=0`` 表示
    请求失败后原样返回，一次都不再试。
    """

    enabled: bool = True
    max_retries: int = 3
    base_delay_ms: int = 2_000
    max_agent_delay_ms: int | None = None


def retry_delay_ms(policy: RetryPolicy, attempt: int) -> int:
    """第 ``attempt`` 次（1 起）重试前应等待的毫秒数。

    ``base_delay_ms * 2^(attempt-1)``，再截断到 ``max_agent_delay_ms``
    （缺省 :data:`DEFAULT_MAX_AGENT_RETRY_DELAY_MS`）。指数先钳制再求幂，
    防止极端 ``attempt`` 让乘方运算本身卡住。
    """
    exponent = min(max(0, attempt - 1), _MAX_BACKOFF_EXPONENT)
    delay = policy.base_delay_ms * 2**exponent
    cap = policy.max_agent_delay_ms
    if cap is None:
        cap = DEFAULT_MAX_AGENT_RETRY_DELAY_MS
    return min(delay, cap)


@dataclass(slots=True)
class RetryCallbacks:
    """重试循环在各阶段的回调。同步或异步均可；省略即不通知。

    三个时机的用途：``on_retry_scheduled`` 给 UI 显示"将在 N 毫秒后重试"；
    ``on_retry_attempt_start`` 用来重建"重试中"指示器；``on_retry_finished``
    无论成功、耗尽还是取消都恰好发一次，负责收尾。
    """

    on_retry_scheduled: Callable[[int, int, int, str], Awaitable[None] | None] | None = None
    on_retry_attempt_start: Callable[[], Awaitable[None] | None] | None = None
    on_retry_finished: Callable[[bool, int, str | None], Awaitable[None] | None] | None = None


class RetryBackoffCancelled(Exception):
    """退避等待期间被取消。

    这是内部控制流异常：重试循环捕获它并把结果归一化成 ``stop_reason="aborted"``
    的助手消息，调用方不需要区分"取消发生在请求里还是退避里"。
    """


#: 退避睡眠的形状：毫秒数 + 取消令牌。测试注入假实现来断言延迟序列。
type RetrySleepFn = Callable[[int, CancelToken | None], Awaitable[None]]


async def backoff_sleep(delay_ms: int, signal: CancelToken | None) -> None:
    """可取消的退避等待。

    入口已取消或等待途中令牌被取消，抛 :class:`RetryBackoffCancelled`。
    :class:`~pi_ai.cancel.CancelToken` 没有回调机制（设计取舍见该模块 docstring），
    所以按固定间隔轮询取消标志；对秒级退避来说，最多晚一个间隔才醒。
    """
    if signal is not None and signal.cancelled:
        raise RetryBackoffCancelled()
    deadline = time.monotonic() + delay_ms / 1000
    while True:
        if signal is not None and signal.cancelled:
            raise RetryBackoffCancelled()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        await asyncio.sleep(min(remaining, _POLL_INTERVAL_SECONDS))


async def retry_assistant_call(
    produce: Callable[[], Awaitable[AssistantMessage]],
    policy: RetryPolicy | None,
    signal: CancelToken | None,
    callbacks: RetryCallbacks | None = None,
    *,
    sleep_fn: RetrySleepFn | None = None,
) -> AssistantMessage:
    """跑一次"产出助手消息"的调用，按策略对瞬时错误做有界重试。

    行为契约（与上游 ``retryAssistantCall`` 一致）：

    - 成功（非 ``error`` 非 ``aborted``）立刻返回；``aborted`` 是终态，永不重试，
      但如果它发生在已经安排过重试之后，``on_retry_finished`` 仍会收到
      ``success=False``——用户取消了一次进行中的恢复。
    - 不可重试的错误（配额、账单、认证等）立刻原样返回，快速失败。
    - 可重试的错误按指数退避重试至多 ``max_retries`` 次；耗尽后返回**最后一次**的错误。
    - 退避期间取消：返回 ``stop_reason="aborted"`` 的消息（错误文本被清除，与上游
      的展开替换一致），调用方无需关心取消发生在哪个阶段。

    ``policy`` 为 ``None`` 或 ``enabled=False`` 时等价于直接调用 ``produce()``。
    ``sleep_fn`` 供测试注入；缺省用 :func:`backoff_sleep`。
    """
    sleep = sleep_fn if sleep_fn is not None else backoff_sleep
    max_attempts = policy.max_retries if (policy is not None and policy.enabled) else 0

    attempt = 0
    last_retry: tuple[int, str] | None = None
    while True:
        response = await produce()

        # 取消是终态：原样返回，不算成功。
        if response.stop_reason == "aborted":
            if last_retry is not None:
                await _emit(callbacks, "on_retry_finished", False, last_retry[0], None)
            return response

        # 成功：后续调用不再报错。
        if response.stop_reason != "error":
            if last_retry is not None:
                await _emit(callbacks, "on_retry_finished", True, last_retry[0], None)
            return response

        # 不可重试，或预算耗尽：返回最终错误。
        if attempt >= max_attempts or not is_retryable_assistant_error(response):
            if last_retry is not None:
                await _emit(
                    callbacks, "on_retry_finished", False, last_retry[0], response.error_message
                )
            return response

        attempt += 1
        error_message = response.error_message or "Unknown error"
        last_retry = (attempt, error_message)
        # 只有 max_attempts > 0 时才会走到这里，而那要求 policy 非空且启用。
        assert policy is not None
        delay_ms = retry_delay_ms(policy, attempt)
        await _emit(callbacks, "on_retry_scheduled", attempt, max_attempts, delay_ms, error_message)

        try:
            await sleep(delay_ms, signal)
        except RetryBackoffCancelled:
            await _emit(callbacks, "on_retry_finished", False, attempt, error_message)
            return replace_as_aborted(response)
        await _emit(callbacks, "on_retry_attempt_start")


def replace_as_aborted(response: AssistantMessage) -> AssistantMessage:
    """把一条失败消息改写成取消终态：保留其余字段，清除错误文本。"""
    return replace(response, stop_reason="aborted", error_message=None)


def is_retryable_assistant_error(message: AssistantMessage) -> bool:
    """判断一条失败的助手消息是否像瞬时故障。

    只看 ``stop_reason="error"`` 且带错误文本的消息。先排除订阅/账户级限额
    （它们常伪装成 429），再匹配瞬时故障模式。
    """
    if message.stop_reason != "error" or not message.error_message:
        return False
    error_message = message.error_message
    if _NON_RETRYABLE_PROVIDER_LIMIT_PATTERN.search(error_message):
        return False
    return _RETRYABLE_PROVIDER_ERROR_PATTERN.search(error_message) is not None


async def _emit(callbacks: RetryCallbacks | None, name: str, *args: object) -> None:
    """调用一个可选回调，兼容同步与异步两种实现。"""
    if callbacks is None:
        return
    handler = getattr(callbacks, name, None)
    if handler is None:
        return
    result = handler(*args)
    if inspect.isawaitable(result):
        await result
