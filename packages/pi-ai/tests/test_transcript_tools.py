"""工具状态差异：把"可执行工具集"折算成转录里的增量。

对应上游 ``pi/packages/ai/src/utils/transcript.ts`` 的 ``toToolDeclaration`` /
``declarationsEqual`` / ``getToolStateChanges`` / ``getDeclaredTools``。

这一层只做纯函数运算，所以断言可以写得很硬：输入两个工具列表，输出两个列表。
Agent Loop 里"要不要发一条系统消息"的判断依赖这里的正确性——这里错一处，
模型就会拿着过期或冲突的工具定义去调用。
"""

from __future__ import annotations

import copy

from pi_ai.transcript import (
    declarations_equal,
    get_current_tools,
    get_declared_tools,
    get_tool_state_changes,
    to_tool_declaration,
)
from pi_ai.types import JsonValue, SystemMessage, Tool, ToolReference, UserMessage

SCHEMA: dict[str, JsonValue] = {
    "type": "object",
    "properties": {"path": {"type": "string"}},
    "required": ["path"],
    "additionalProperties": False,
}


def tool(
    name: str, *, description: str = "", parameters: dict[str, JsonValue] | None = None
) -> Tool:
    return Tool(
        name=name,
        description=description or f"{name} tool",
        parameters=copy.deepcopy(SCHEMA if parameters is None else parameters),
    )


def system(
    *,
    tools_added: list[Tool] | None = None,
    tools_removed: list[ToolReference] | None = None,
    sections: dict[str, str | None] | None = None,
    content: str = "",
) -> SystemMessage:
    return SystemMessage(
        timestamp=0,
        content=content,
        sections=sections,
        tools_added=tools_added,
        tools_removed=tools_removed,
    )


# ------------------------------------------------------------------ 归一化


def test_declaration_deep_copies_parameters() -> None:
    """声明与来源共享参数字典时，调用方之后改 schema 不会污染已发出的声明。"""
    parameters: dict[str, JsonValue] = {"type": "object", "properties": {}}
    original = tool("read", parameters=parameters)
    declaration = to_tool_declaration(original)

    parameters["properties"] = {"path": {"type": "string"}}

    assert declaration.parameters == {"type": "object", "properties": {}}
    assert declaration is not original


def test_declaration_keeps_unmodelled_fields() -> None:
    """``extra`` 里是未建模的声明字段（如 ``constrainedSampling``），比较时不能丢。"""
    left = tool("read")
    left.extra = {"constrainedSampling": "grammar"}
    assert to_tool_declaration(left).extra == {"constrainedSampling": "grammar"}


def test_declarations_equal_ignores_key_order() -> None:
    """同样的 schema、不同的键顺序，是同一个接口。

    Pi 用 ``JSON.stringify`` 比字符串会判成"变了"，于是每次重建工具都白发一遍
    移除+添加（PARITY P-20）。
    """
    left = tool("read", parameters={"type": "object", "required": ["path"], "properties": {}})
    right = tool("read", parameters={"properties": {}, "required": ["path"], "type": "object"})
    assert declarations_equal(left, right)


def test_declarations_equal_distinguishes_boolean_from_number() -> None:
    """``true`` 与 ``1`` 在 JSON 里是两种值，在 Python 里却相等；比较必须走 JSON 文本。"""
    left = tool("read", parameters={"default": True})
    right = tool("read", parameters={"default": 1})
    assert not declarations_equal(left, right)


def test_declarations_equal_sees_description_changes() -> None:
    assert not declarations_equal(tool("read", description="old"), tool("read", description="new"))


# ------------------------------------------------------------------ 差异计算


def test_no_changes_is_empty() -> None:
    changes = get_tool_state_changes([tool("read")], [tool("read")])
    assert changes.is_empty
    assert changes.tools_added == []
    assert changes.tools_removed == []


def test_added_tools_carry_full_declarations() -> None:
    changes = get_tool_state_changes([tool("read")], [tool("read"), tool("bash")])
    assert [item.name for item in changes.tools_added] == ["bash"]
    # 添加要带完整声明：模型没见过这个工具，只给名字它无法调用。
    assert changes.tools_added[0].parameters == SCHEMA
    assert changes.tools_removed == []


def test_removed_tools_are_name_references() -> None:
    changes = get_tool_state_changes([tool("read"), tool("bash")], [tool("read")])
    assert changes.tools_added == []
    assert [item.name for item in changes.tools_removed] == ["bash"]


def test_redefined_tool_is_removed_then_added() -> None:
    """同名但 schema 改过 = 先移除、再添加。

    只发添加会让模型手里同时存在两份同名定义，调用参数按哪份校验就成了运气问题。
    """
    changes = get_tool_state_changes(
        [tool("edit", description="v1")],
        [tool("edit", description="v2")],
    )
    assert [item.name for item in changes.tools_added] == ["edit"]
    assert [item.name for item in changes.tools_removed] == ["edit"]
    assert changes.tools_removed[0] == ToolReference(name="edit")


def test_order_follows_the_current_list() -> None:
    """差异里的顺序跟随各自的列表顺序，这样补丁文本在多轮之间稳定。"""
    changes = get_tool_state_changes(
        [tool("a"), tool("b")],
        [tool("b"), tool("c"), tool("a")],
    )
    assert [item.name for item in changes.tools_added] == ["c"]
    assert [item.name for item in changes.tools_removed] == []


# ------------------------------------------------------------------ 转录侧


def test_declared_tools_keep_first_declaration_order() -> None:
    """``get_declared_tools`` 是"曾经声明过"，与"此刻可用"是两件事。"""
    messages = [
        system(tools_added=[tool("read"), tool("bash")]),
        UserMessage(timestamp=0, content="hi"),
        system(tools_removed=[ToolReference(name="bash")]),
    ]
    assert [item.name for item in get_declared_tools(messages)] == ["read", "bash"]
    assert [item.name for item in get_current_tools(messages)] == ["read"]


def test_current_tools_follow_transcript_patches() -> None:
    """补丁之后的工具集必须能重放出来，否则恢复会话就丢工具声明。"""
    messages = [
        system(tools_added=[tool("read")]),
        system(tools_added=[tool("bash")], tools_removed=[ToolReference(name="read")]),
    ]
    assert [item.name for item in get_current_tools(messages)] == ["bash"]


def test_sections_do_not_affect_tool_state() -> None:
    """分节补丁与工具补丁互不干扰：一条只改提示词的系统消息不该改变工具集。"""
    messages = [
        system(tools_added=[tool("read")]),
        system(sections={"cwd": "/tmp"}, content="追加指令"),
    ]
    assert [item.name for item in get_current_tools(messages)] == ["read"]
