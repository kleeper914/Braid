"""``question`` 工具：把结构化提问交给交互通道，把回答折回工具结果。

三条边界在这里固定：

1. **取消是数据**。用户不回答时工具返回 ``is_error`` 结果，正文明确给出"采用默认
   假设继续"的出路——模型因此不会卡在一个永远不会到的回答上。
2. **空回答不算回答**。既没选项也没补充文本时按取消处理，不返回一条"用户回答了
   空字符串"，那会让模型以为用户说了什么。
3. **通道缺失按取消**。``print`` / ``json`` 模式没有交互通道，问题不该变成一次
   静默的阻塞。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from braid_agent.tools import AgentTool, AgentToolResult
from braid_ai import JsonValue
from braid_ai.cancel import CancelToken
from braid_coding_agent.questions import (
    QuestionAnswer,
    QuestionHandler,
    QuestionOption,
    QuestionRequest,
)
from braid_coding_agent.tools.question import (
    PROMPT_GUIDELINES,
    PROMPT_SNIPPET,
    QUESTION_PARAMETERS,
    create_question_tool,
)

Call = Callable[..., Awaitable[AgentToolResult]]


def text_of(result: AgentToolResult) -> str:
    return "".join(block.text for block in result.content if hasattr(block, "text"))


def details_of(result: AgentToolResult) -> dict[str, Any]:
    assert isinstance(result.details, dict)
    return result.details


class Recorder:
    """记下收到的请求，按预设答案回答。"""

    def __init__(self, answer: QuestionAnswer) -> None:
        self.answer = answer
        self.requests: list[QuestionRequest] = []

    async def __call__(
        self, request: QuestionRequest, signal: CancelToken | None
    ) -> QuestionAnswer:
        del signal
        self.requests.append(request)
        return self.answer


async def invoke(
    tool: AgentTool, question: str, options: JsonValue, multiple: JsonValue = None
) -> AgentToolResult:
    args: dict[str, JsonValue] = {"question": question, "options": options}
    if multiple is not None:
        args["multiple"] = multiple
    return await tool.execute("call_1", args, None, _ignore)


async def _ignore(_result: AgentToolResult) -> None:
    return None


# ------------------------------------------------------------------ 声明


def test_tool_declaration_shape() -> None:
    tool = create_question_tool(Recorder(QuestionAnswer(cancelled=True)))

    assert tool.name == "question"
    assert tool.parameters is QUESTION_PARAMETERS
    assert tool.parameters["required"] == ["question", "options"]
    option = tool.parameters["properties"]["options"]["items"]  # type: ignore[index]
    assert option["required"] == ["label"]
    assert tool.parameters["properties"]["multiple"]["type"] == "boolean"


def test_prompt_text_is_contributed_by_the_tool() -> None:
    assert PROMPT_SNIPPET
    joined = " ".join(PROMPT_GUIDELINES)
    assert "question" in joined


# ------------------------------------------------------------------ 回答


async def test_single_choice_answer() -> None:
    handler = Recorder(QuestionAnswer(selected=("MySQL",)))
    tool = create_question_tool(handler)

    result = await invoke(
        tool,
        "用哪个数据库？",
        [{"label": "MySQL", "description": "已有实例"}, {"label": "SQLite"}],
    )

    assert result.is_error is False
    assert text_of(result) == "用户选择：MySQL"
    assert details_of(result)["selected"] == ["MySQL"]
    request = handler.requests[0]
    assert request.question == "用哪个数据库？"
    assert request.options[0] == QuestionOption(label="MySQL", description="已有实例")
    assert request.multiple is False


async def test_multiple_choice_answer() -> None:
    handler = Recorder(QuestionAnswer(selected=("单元测试", "集成测试")))
    tool = create_question_tool(handler)

    result = await invoke(
        tool,
        "补哪几种测试？",
        [{"label": "单元测试"}, {"label": "集成测试"}],
        multiple=True,
    )

    assert text_of(result) == "用户选择：单元测试、集成测试"
    assert handler.requests[0].multiple is True


async def test_custom_text_answer() -> None:
    handler = Recorder(QuestionAnswer(custom="用 Postgres"))
    tool = create_question_tool(handler)

    result = await invoke(tool, "用哪个数据库？", [{"label": "MySQL"}])

    assert text_of(result) == "用户回答：用 Postgres"
    assert details_of(result)["custom"] == "用 Postgres"


async def test_selection_plus_custom_text() -> None:
    handler = Recorder(QuestionAnswer(selected=("MySQL",), custom="版本 8"))
    tool = create_question_tool(handler)

    result = await invoke(tool, "用哪个数据库？", [{"label": "MySQL"}])

    assert text_of(result) == "用户选择：MySQL；补充：版本 8"


# ------------------------------------------------------------------ 取消


async def test_cancel_returns_error_result_with_a_way_out() -> None:
    tool = create_question_tool(Recorder(QuestionAnswer(cancelled=True)))

    result = await invoke(tool, "用哪个数据库？", [{"label": "MySQL"}])

    assert result.is_error is True
    text = text_of(result)
    assert "取消" in text
    assert "默认假设" in text
    assert details_of(result)["cancelled"] is True


async def test_empty_answer_is_treated_as_cancelled() -> None:
    tool = create_question_tool(Recorder(QuestionAnswer()))

    result = await invoke(tool, "用哪个数据库？", [{"label": "MySQL"}])

    assert result.is_error is True
    assert "取消" in text_of(result)


async def test_missing_channel_is_cancelled_not_blocked() -> None:
    """没有交互通道时立刻返回，不等待一个永远不会来的回答。"""
    tool = create_question_tool(None)

    result = await invoke(tool, "用哪个数据库？", [{"label": "MySQL"}])

    assert result.is_error is True
    assert "取消" in text_of(result)
    assert details_of(result)["cancelled"] is True


async def test_blank_question_fails_loudly() -> None:
    tool = create_question_tool(Recorder(QuestionAnswer(cancelled=True)))

    with pytest.raises(ValueError, match="问题不能为空"):
        await invoke(tool, "   ", [])


async def test_option_without_label_fails_loudly() -> None:
    tool = create_question_tool(Recorder(QuestionAnswer(cancelled=True)))

    with pytest.raises(ValueError, match="第 1 个选项缺少 label"):
        await invoke(tool, "用哪个？", [{"description": "没有标签"}])


async def test_handler_type_is_exported() -> None:
    """``QuestionHandler`` 是 REPL 与 RPC 都要实现的契约，必须可导入。"""
    handler: QuestionHandler = Recorder(QuestionAnswer(cancelled=True))
    request = QuestionRequest(question="问", options=(), multiple=False)
    assert (await handler(request, None)).cancelled is True
