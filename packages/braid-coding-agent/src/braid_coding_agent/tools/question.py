"""``question``：在关键歧义处向用户提一个结构化问题。

## 为什么需要一个工具，而不是让模型在文本里问

模型**已经**可以在回答里写"你想用 MySQL 还是 SQLite？"，然后结束这一回合。这条路在
真实使用里有两个问题：

1. 用户要重新组织一句话，模型要重新理解一遍，两边都在猜对方的意思；
2. 用户的回答会作为一条普通 user 消息进入转录，与"任务要求"混在一起，压缩时同等
   对待。一个已经被回答过的疑问，会在三次压缩之后重新变成一段没有上下文的对话。

工具化的提问把这件事变成**一次同步往返**：问题有结构（选项、是否多选），答案有
结构（选了哪几个、补充了什么），并且以 ``toolResult`` 的形式回到模型——它明确挂在
这次调用上，不会被误读成新任务。

## 取消为什么必须是 ``is_error``

用户随时可以不回答。这时模型不能停在那里等，也不能假装自己得到了回答。结果标成
``is_error`` 并给出"采用默认假设继续"的出路，模型才有明确的下一步；把取消伪装成
空回答会让它以为用户说了什么，然后按一个不存在的选择继续做下去。
"""

from __future__ import annotations

from braid_agent.tools import AgentTool, AgentToolResult, ToolUpdateSink
from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue, TextContent
from braid_coding_agent.questions import (
    QuestionAnswer,
    QuestionHandler,
    QuestionOption,
    QuestionRequest,
)
from braid_coding_agent.tools.args import object_list_arg, optional_bool_arg, string_arg

__all__ = [
    "PROMPT_GUIDELINES",
    "PROMPT_SNIPPET",
    "QUESTION_PARAMETERS",
    "create_question_tool",
]

QUESTION_PARAMETERS: dict[str, JsonValue] = {
    "type": "object",
    "properties": {
        "question": {
            "type": "string",
            "description": "The question to ask, in one sentence",
        },
        "options": {
            "type": "array",
            "description": (
                "Candidate answers. An empty list asks for free-form text. Keep it to 2-4 "
                "options; the user can always type something else."
            ),
            "items": {
                "type": "object",
                "properties": {
                    "label": {"type": "string", "description": "Short answer text"},
                    "description": {
                        "type": "string",
                        "description": "What this choice implies (optional)",
                    },
                },
                "required": ["label"],
                "additionalProperties": False,
            },
        },
        "multiple": {
            "type": "boolean",
            "description": "Whether the user may pick more than one option",
        },
    },
    "required": ["question", "options"],
    "additionalProperties": False,
}

#: 取消时的结果文本。三句话各自负责一件事：说明发生了什么、给出下一步、要求交代假设。
_CANCELLED_TEXT = (
    "用户没有回答这个问题（已取消）。请采用最合理的默认假设继续，"
    "并在最终回答里写明你采用了什么假设、为什么。"
)

_EMPTY_TEXT = (
    "用户没有给出有效回答（既没有选择选项也没有补充说明，按取消处理）。"
    "请按默认假设继续，并说明你的假设。"
)


def create_question_tool(ask: QuestionHandler | None) -> AgentTool:
    """构造 ``question``。``ask`` 为 ``None`` 时每次调用都按取消收尾。

    ``None`` 不是错误配置：``print`` 与 ``json`` 模式没有交互通道，那时提问本来
    就没有接收方，立刻返回比挂在一个永远不会到的答案上好。
    """

    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: ToolUpdateSink,
    ) -> AgentToolResult:
        del tool_call_id, on_update
        question = string_arg(args, "question").strip()
        if not question:
            raise ValueError("提问的问题不能为空")
        options = tuple(
            _option(item, index) for index, item in enumerate(object_list_arg(args, "options"), 1)
        )
        request = QuestionRequest(
            question=question,
            options=options,
            multiple=optional_bool_arg(args, "multiple") or False,
        )
        answer = QuestionAnswer(cancelled=True) if ask is None else await ask(request, signal)
        return _result(request, answer)

    return AgentTool(
        name="question",
        label="question",
        description=(
            "Ask the user a structured question when a decision cannot be inferred from the "
            "code or the request (which database, which of two APIs, whether to keep an old "
            "behaviour). Do not use it to confirm what you can verify yourself. The answer "
            "comes back as this tool's result; if the user cancels, pick the most reasonable "
            "default and state the assumption in your final answer."
        ),
        parameters=QUESTION_PARAMETERS,
        execute=execute,
    )


def _option(item: dict[str, JsonValue], index: int) -> QuestionOption:
    raw_label = item.get("label")
    if not isinstance(raw_label, str) or not raw_label.strip():
        raise ValueError(f"第 {index} 个选项缺少 label")
    raw_description = item.get("description")
    return QuestionOption(
        label=raw_label.strip(),
        description=raw_description.strip() if isinstance(raw_description, str) else "",
    )


def _result(request: QuestionRequest, answer: QuestionAnswer) -> AgentToolResult:
    """把回答折成工具结果。取消与空回答都走 ``is_error``。"""
    details: JsonValue = {
        "question": request.question,
        "selected": list(answer.selected),
        "custom": answer.custom,
        "cancelled": answer.cancelled,
    }
    if answer.cancelled:
        return AgentToolResult(
            content=[TextContent(text=_CANCELLED_TEXT)], details=details, is_error=True
        )
    if answer.is_empty:
        return AgentToolResult(
            content=[TextContent(text=_EMPTY_TEXT)], details=details, is_error=True
        )
    selected = "、".join(answer.selected)
    custom = answer.custom.strip()
    if selected and custom:
        text = f"用户选择：{selected}；补充：{custom}"
    elif selected:
        text = f"用户选择：{selected}"
    else:
        text = f"用户回答：{custom}"
    return AgentToolResult(content=[TextContent(text=text)], details=details)


#: 系统提示词里这一行怎么介绍 ``question``。
PROMPT_SNIPPET = "Ask the user to choose between options when the request is ambiguous"

#: 只有 ``question`` 可执行时才出现的规则条目。
PROMPT_GUIDELINES: tuple[str, ...] = (
    "Ask a question only when the ambiguity changes what you would build and you cannot "
    "resolve it by reading the code; prefer one question with concrete options over prose",
    "When a question is cancelled, pick the most reasonable default, continue, and state the "
    "assumption in your final answer",
)
