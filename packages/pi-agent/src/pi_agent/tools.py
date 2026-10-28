"""工具协议：**可执行**的工具长什么样，执行完要交回什么。

对应上游 `pi/packages/agent/src/types.ts` 的 ``AgentTool`` / ``AgentToolResult`` /
``AgentToolCallOutcome``。这里只有数据与回调类型，没有控制流；谁在什么时候调用
``execute``、失败了怎么办、并发还是排队，都在 :mod:`pi_agent.loop`。

## 三样东西必须分开

| 用途 | 字段 | 谁会读 |
|---|---|---|
| 给**模型**看的声明 | ``name`` / ``description`` / ``parameters`` | Provider 的 ``tools`` 数组 |
| 给**人**看的标签 | ``label`` | UI（S20）；循环不读 |
| 给**程序**看的结果 | ``details`` / ``structured_content`` | UI、日志、后续工具；模型看不到 |

``details`` 与模型可见内容分开，是 S10 编码工具的核心约束：``read`` 的截断信息、
``bash`` 的退出码都进 ``details``，模型只看到它需要的那段文本。把结构化信息塞进
``content`` 会让模型读到一堆它无法行动的字段。

## 失败有两条路，出口相同

工具可以 ``raise``，也可以返回 ``AgentToolResult(is_error=True)``。循环把两者都翻译成
``ToolResultMessage(is_error=True)`` 进转录。

返回错误结果的价值在于**保留 ``details`` 与 ``structured_content``**：抛异常的结果只有
一行文本，UI 拿不到结构化信息；而"文件不存在"这种预期内的失败，往往需要把路径、
尝试过的候选位置一起交给 UI。真正意料之外的崩溃才适合抛异常。

**不要把失败写成普通文本**。``content`` 里写"出错了"而 ``is_error=False``，模型会以为
工具成功了，接着基于一个不存在的文件继续推理。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Literal

from pi_ai.cancel import CancelToken
from pi_ai.types import ImageContent, JsonValue, TextContent, Tool, ToolCall, Usage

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
    "tool_declaration",
    "tool_declarations",
]
