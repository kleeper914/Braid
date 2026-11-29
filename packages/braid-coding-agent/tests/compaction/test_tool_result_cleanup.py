"""工具结果清理的决策层：保留哪几条、清掉哪几条、替换成什么。

这一层是纯函数，输入是投影与体积，输出是一份清理计划。所有取舍都集中在这里：
触发比例、最近条数、单条下限、错误结果豁免、已经清过的不再动。会话层只负责把计划
写成 ``context_edit`` 条目并发出事件。
"""

from __future__ import annotations

import itertools

from braid_ai.types import ImageContent, TextContent, ToolResultMessage
from braid_coding_agent.compaction.tool_results import (
    ToolResultCleanupPlan,
    ToolResultCleanupSettings,
    plan_tool_result_cleanup,
)
from braid_coding_agent.session.entries import (
    ContextEditEntry,
    ContextReplacement,
    SessionMessageEntry,
)
from braid_coding_agent.session.projection import build_session_projection

TS = "2026-01-01T00:00:00.000Z"
NOW = 1_760_000_000_000

#: 每条结果 4000 字符：远高于默认下限，便于只靠条数控制用例。
BIG = 4000


def _tool_result(
    index: int,
    *,
    text: str | None = "x" * BIG,
    tool: str = "bash",
    is_error: bool = False,
    images: tuple[str, ...] = (),
) -> SessionMessageEntry:
    content: list[TextContent | ImageContent] = []
    if text is not None:
        content.append(TextContent(text=text))
    content.extend(ImageContent(data=data, mime_type="image/png") for data in images)
    return SessionMessageEntry(
        id=f"e{index}",
        parent_id=None,
        timestamp=TS,
        message=ToolResultMessage(
            tool_call_id=f"c{index}",
            tool_name=tool,
            timestamp=NOW + index,
            content=content,
            is_error=is_error,
        ),
    )


def _chain(entries: list[SessionMessageEntry]) -> list[SessionMessageEntry]:
    """把条目串成一条链：投影按 ``parent_id`` 回溯路径。"""
    for previous, current in itertools.pairwise(entries):
        current.parent_id = previous.id
    return entries


def _plan(
    entries: list[SessionMessageEntry],
    *,
    tokens: int = 100_000,
    window: int = 128_000,
    settings: ToolResultCleanupSettings | None = None,
) -> ToolResultCleanupPlan:
    projection = build_session_projection(entries)
    return plan_tool_result_cleanup(
        projection,
        entries,
        tokens=tokens,
        context_window=window,
        settings=settings or ToolResultCleanupSettings(),
    )


def test_below_the_trigger_ratio_keeps_everything() -> None:
    entries = _chain([_tool_result(index) for index in range(6)])

    plan = _plan(entries, tokens=50_000, window=128_000)

    assert plan.targets == ()


def test_keeps_the_most_recent_results_and_clears_the_older_ones() -> None:
    entries = _chain([_tool_result(index) for index in range(10)])

    plan = _plan(entries, settings=ToolResultCleanupSettings(keep_recent=4))

    assert [target.entry_id for target in plan.targets] == [f"e{index}" for index in range(6)]


def test_small_results_are_never_cleared() -> None:
    entries = _chain([_tool_result(index, text="ok") for index in range(6)])

    plan = _plan(entries, settings=ToolResultCleanupSettings(keep_recent=1))

    assert plan.targets == ()


def test_error_results_are_never_cleared() -> None:
    # 错误结果通常就是模型接下来要处理的对象：路径写错、命令不存在、堆栈在哪一行。
    entries = _chain([_tool_result(index, is_error=True) for index in range(6)])

    plan = _plan(entries, settings=ToolResultCleanupSettings(keep_recent=1))

    assert plan.targets == ()


def test_a_result_cleared_once_is_not_cleared_again() -> None:
    entries = _chain([_tool_result(index) for index in range(6)])
    entries.append(
        ContextEditEntry(
            id="edit-1",
            parent_id="e5",
            timestamp=TS,
            target_id="e0",
            replacement=ContextReplacement(content="[工具结果已清理：bash，原文 4000 字符。]"),
        )
    )

    plan = _plan(entries, settings=ToolResultCleanupSettings(keep_recent=1))

    assert "e0" not in [target.entry_id for target in plan.targets]
    assert [target.entry_id for target in plan.targets] == ["e1", "e2", "e3", "e4"]


def test_an_omitted_result_is_not_a_cleanup_target() -> None:
    entries = _chain([_tool_result(index) for index in range(6)])
    entries.append(
        ContextEditEntry(
            id="edit-1",
            parent_id="e5",
            timestamp=TS,
            target_id="e0",
            replacement=None,
        )
    )

    plan = _plan(entries, settings=ToolResultCleanupSettings(keep_recent=1))

    assert "e0" not in [target.entry_id for target in plan.targets]


def test_unknown_context_window_disables_cleanup() -> None:
    # 窗口为 0 表示"这个模型没声明上下文大小"，此时按比例判断没有依据。
    entries = _chain([_tool_result(index) for index in range(6)])

    plan = _plan(entries, window=0, settings=ToolResultCleanupSettings(keep_recent=1))

    assert plan.targets == ()


def test_disabled_settings_do_nothing() -> None:
    entries = _chain([_tool_result(index) for index in range(6)])

    plan = _plan(entries, settings=ToolResultCleanupSettings(enabled=False, keep_recent=1))

    assert plan.targets == ()


def test_replacement_carries_tool_name_size_and_opening_line() -> None:
    text = "pytest -q 输出：\n" + "y" * BIG
    entries = _chain([_tool_result(0, text=text, tool="bash"), _tool_result(1)])

    plan = _plan(entries, settings=ToolResultCleanupSettings(keep_recent=1))

    (target,) = plan.targets
    assert target.tool_name == "bash"
    assert target.chars == len(text)
    assert "bash" in target.replacement
    assert str(len(text)) in target.replacement
    assert "pytest -q 输出" in target.replacement
    # 一行：替换文本本身不能再带换行，否则"一行摘要"会把上下文撑成两行。
    assert "\n" not in target.replacement


def test_replacement_without_text_still_says_what_it_was() -> None:
    entries = _chain([_tool_result(0, text=None, images=("a" * 5000,)), _tool_result(1)])

    plan = _plan(entries, settings=ToolResultCleanupSettings(keep_recent=1))

    (target,) = plan.targets
    assert target.entry_id == "e0"
    assert target.chars == 5000
    assert "图片" in target.replacement


def test_plan_reports_the_character_budget() -> None:
    entries = _chain([_tool_result(index) for index in range(3)])

    plan = _plan(entries, settings=ToolResultCleanupSettings(keep_recent=1))

    assert len(plan.targets) == 2
    assert plan.chars_before == 2 * BIG
    assert plan.chars_after == sum(len(target.replacement) for target in plan.targets)
    assert plan.chars_after < plan.chars_before


def test_targets_follow_tree_order() -> None:
    entries = _chain([_tool_result(index) for index in range(8)])

    plan = _plan(entries, settings=ToolResultCleanupSettings(keep_recent=2))

    assert [target.entry_id for target in plan.targets] == [f"e{index}" for index in range(6)]
