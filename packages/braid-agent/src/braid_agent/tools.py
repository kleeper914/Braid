"""工具协议：**可执行**的工具长什么样，执行完要交回什么。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from braid_ai.cancel import CancelToken
from braid_ai.types import ImageContent, JsonValue, TextContent, Tool, ToolCall, Usage

#: 一批工具调用的执行方式。
#:
#: - ``sequential``：准备、执行、收尾、发结果整套走完，再开始下一个调用。
#: - ``parallel``：逐个准备（可能弹权限框，必须串行），然后允许的调用同时执行；
#:   ``tool_execution_end`` 按完成顺序发，工具结果消息按助手消息里的调用顺序发。
#:
#: 这是``AgentLoopConfig.tool_execution`` 与 ``AgentTool.execution_mode`` 共用的取值。
type ToolExecutionMode = Literal["sequential", "parallel"]

#: 工具上报进度的回调。**必须是 async**：它内部要 ``await`` 事件投递，同步回调会让
#: 工具作者写出"发了事件但没送到"的代码。没有订阅者时循环传一个空实现。
type ToolUpdateSink = Callable[[AgentToolResult], Awaitable[None]]

#: 工具的执行签名：``(tool_call_id, 已校验的参数, 取消令牌, 进度回调) -> 结果``。
#:
#: 参数是**已校验**的副本，工具可以直接修改；``tool_call_id`` 用于关联日志与 UI；
#: ``signal`` 让长任务（子进程、大文件）在取消时自行退出。
type ToolExecute = Callable[
    [str, dict[str, JsonValue], CancelToken | None, ToolUpdateSink],
    Awaitable[AgentToolResult],
]

#: 校验前的参数修补：把旧格式或近似写法改成当前 schema 认可的形态。
#:
#: 它存在的理由是**版本兼容**：模型见过旧版工具声明时，仍可能按旧字段名调用。
#: 修补发生在校验之前，所以它必须返回一个对象（不是 None）；返回原对象表示不改。
type PrepareArguments = Callable[[dict[str, JsonValue]], dict[str, JsonValue]]


@dataclass(slots=True)
class AgentToolResult:
    """一次工具执行的结果。

    ``content`` 是**模型可见**的内容（文本/图片）。空列表是合法的：工具可以只做副作用
    （写文件、发通知），循环会把它原样写进转录，不做 ``None`` 兜底。

    ``is_error`` 表达"执行了但失败了"，与抛异常等价，区别只在保留的结构化信息。

    ``terminate`` 是给循环的**建议**，不是命令：只有整批调用的最终结果都为 ``True``
    时，循环才在这一回合之后停下来（不再请求模型）。单个工具说"我做完了"不足以
    结束，因为同批的其他工具可能还需要模型看一眼结果。
    """

    content: list[TextContent | ImageContent] = field(
        default_factory=list[TextContent | ImageContent]
    )
    #: 给 UI / 日志的结构化细节（截断位置、diff、退出码）。不发给模型。
    details: JsonValue = None
    #: 与工具 ``output_schema`` 对应的机器可读结果。不发给模型，供程序化调用方使用。
    structured_content: JsonValue = None
    is_error: bool = False
    #: 工具自身的用量（例如它内部又调了模型）。不进主对话的 token 统计。
    usage: Usage | None = None
    #: "这一批到此为止"的建议。只有整批都为 ``True`` 才生效。
    terminate: bool = False


@dataclass(slots=True)
class AgentTool:
    """一个可执行工具。

    ``parameters`` 是原始 JSON Schema（``dict``），与发给 Provider 的那份**同一对象来源**：
    声明与校验用同一份 schema，才不会有"模型按 A 声明调用、我们用 B 校验"的错位。

    ``execution_mode`` 是**单工具**的执行方式覆盖，方向只有一个：把整批拉向更保守的一侧。
    任何一个调用命中 ``"sequential"``，整批退化为串行。反过来不成立——单个工具无法把
    批次变成并发，因为并发的前提是"这一批里没有必须独占的调用"。

    三个超时字段是**上限声明**，由循环兑现：``default_timeout_s`` 是模型没给参数时的
    允许时长，``max_timeout_s`` 是模型上调时不能越过的硬顶，``timeout_parameter``
    指向那个可以让模型参与决定的参数名。三者都为 ``None`` 表示"这个工具的执行时长
    不由循环约束"——本地文件操作属于这一类，它们的时间由下层 I/O 决定，而 ``bash``、
    ``task`` 这类能无限等下去的工具必须声明。

    声明之外，工具自己也可以在同一组数字上终止下层操作（``bash`` 杀进程组），这样
    超时时能带回半截输出。两层用的必须是同一份取舍：``resolve_tool_timeout()``
    就是给这两处共用的。
    """

    name: str
    label: str
    description: str
    parameters: dict[str, JsonValue]
    execute: ToolExecute
    #: 校验前的参数修补。``None`` 表示参数已经是当前格式。
    prepare_arguments: PrepareArguments | None = None
    #: 执行方式覆盖。``None`` 表示跟随 ``AgentLoopConfig.tool_execution``。
    execution_mode: ToolExecutionMode | None = None
    #: 模型没指定超时时的允许时长（秒）。``None`` 表示不设上限。
    default_timeout_s: float | None = None
    #: 模型上调的超时不能越过这个值（秒）。``None`` 表示只受 ``default_timeout_s`` 约束。
    max_timeout_s: float | None = None
    #: 承载"这次调用等多长时间"的参数名。声明了它，模型才能在一次调用里上调。
    timeout_parameter: str | None = None


def resolve_tool_timeout(
    *,
    requested: JsonValue,
    default_s: float | None,
    max_s: float | None,
) -> float | None:
    """把"模型这次要多长时间"收进工具声明的范围内，返回秒数。

    三条规则，按顺序生效：

    1. 两个声明都为 ``None`` → ``None``，循环不设上限。
    2. ``requested`` 有值 → 用它，但不越过 ``max_s``。它必须是正的有限数；写成字符串
       或负数就地报错，不做猜测。
    3. ``requested`` 为 ``None`` → ``default_s``；它也没声明时退回 ``max_s``。

    ``max_s`` 只限制模型，不限制默认值：默认值是工具作者写下的常量，与模型临时要求的
    数字不是同一件事。

    抽成纯函数是为了让**工具自己**与**循环**用同一份取舍：``bash`` 在自己的超时点上
    终止子进程（能带回半截输出），循环在晚一点的硬停止点兜底。两处算出的时长必须一致，
    否则会出现"提示里写 120 秒、实际 135 秒才停"这种没人能解释的结果。
    """
    cap = max_s if max_s is not None else default_s
    if default_s is None and cap is None:
        return None
    if requested is not None:
        if isinstance(requested, bool) or not isinstance(requested, int | float):
            raise ValueError(f"超时参数必须是秒数（数字），收到 {requested!r}")
        seconds = float(requested)
        if not 0 < seconds < float("inf"):
            raise ValueError(f"超时参数必须是正的有限秒数，收到 {requested!r}")
        return seconds if cap is None else min(seconds, cap)
    return default_s if default_s is not None else cap


def tool_timeout_seconds(tool: AgentTool, args: Mapping[str, JsonValue]) -> float | None:
    """一次调用允许的时间（秒）。``None`` 表示循环不设上限。

    工具没有声明 ``timeout_parameter`` 时，模型写的任何 ``timeout`` 都不参与计算——
    "这个参数是超时"是工具的声明，不由参数名猜。
    """
    requested = args.get(tool.timeout_parameter) if tool.timeout_parameter is not None else None
    return resolve_tool_timeout(
        requested=requested,
        default_s=tool.default_timeout_s,
        max_s=tool.max_timeout_s,
    )


@dataclass(slots=True)
class AgentToolCallOutcome:
    """一次工具调用的最终产出：调用本体、结果、错误标记、耗时。

    ``duration_ms`` 用**单调时钟**测量，且只覆盖 ``execute`` 本身。没执行（未知工具、
    参数非法）时为 ``None``——不是 0，因为"没跑"和"跑了 0 毫秒"是两件事。
    """

    tool_call: ToolCall
    result: AgentToolResult
    is_error: bool
    duration_ms: int | None = None


def tool_declaration(tool: AgentTool) -> Tool:
    """把一个可执行工具折成模型可见的声明。

    只取三个字段，是刻意的：``label`` 给人看，``execute`` 是运行时行为，两个都不该进
    请求体。声明与执行共享同一份 ``parameters``（同一对象来源），所以模型按什么调用、
    我们就按什么校验。
    """
    return Tool(name=tool.name, description=tool.description, parameters=tool.parameters)


def tool_declarations(tools: Sequence[AgentTool]) -> list[Tool]:
    """按给定顺序折叠成声明列表。顺序即模型看到的顺序。"""
    return [tool_declaration(tool) for tool in tools]


__all__ = [
    "AgentTool",
    "AgentToolCallOutcome",
    "AgentToolResult",
    "PrepareArguments",
    "ToolExecute",
    "ToolExecutionMode",
    "ToolUpdateSink",
    "resolve_tool_timeout",
    "tool_declaration",
    "tool_declarations",
    "tool_timeout_seconds",
]
