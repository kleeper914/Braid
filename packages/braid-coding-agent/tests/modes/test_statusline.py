"""状态栏字段：注册表、参数解析与纯文本拼接。

REPL 与 TUI 共用这一层，终端渲染只负责宽度；字段名、顺序与显示文本在这里定死，
两边不会出现同一字段叫两个名字的情况。
"""

from __future__ import annotations

import pytest

from braid_coding_agent.statusline import (
    DEFAULT_STATUS_FIELDS,
    STATUS_FIELD_KEYS,
    STATUS_FIELDS,
    StatusLineValues,
    format_token_count,
    parse_status_fields,
    render_status_line,
)


def test_registry_keeps_the_default_order() -> None:
    assert DEFAULT_STATUS_FIELDS == (
        "model",
        "context-used",
        "cost",
        "tools",
        "permission",
        "plan",
        "background",
    )
    assert [field.key for field in STATUS_FIELDS][: len(DEFAULT_STATUS_FIELDS)] == list(
        DEFAULT_STATUS_FIELDS
    )
    assert len(STATUS_FIELD_KEYS) == len(STATUS_FIELDS)
    assert all(field.summary for field in STATUS_FIELDS)


def test_parse_accepts_commas_and_spaces() -> None:
    assert parse_status_fields("model, context-used,cost") == (
        "model",
        "context-used",
        "cost",
    )
    assert parse_status_fields("model context-used cost") == (
        "model",
        "context-used",
        "cost",
    )
    assert parse_status_fields("model，cost、tools") == ("model", "cost", "tools")


def test_parse_rejects_unknown_and_duplicate_fields() -> None:
    with pytest.raises(ValueError, match="未知的状态栏字段"):
        parse_status_fields("model,unknown")
    with pytest.raises(ValueError, match="不能重复"):
        parse_status_fields("model,model")
    with pytest.raises(ValueError, match="至少"):
        parse_status_fields("  ")


def test_render_default_fields_with_plan_and_background() -> None:
    values = StatusLineValues(
        model="faux/faux-1",
        context_percent=42.5,
        cost=0.0123,
        tool_count=16,
        permission="full",
        plan="计划 1/3",
        background=2,
    )

    assert render_status_line(values, DEFAULT_STATUS_FIELDS) == (
        "faux/faux-1 · 42.5% · $0.0123 · 工具 16 · 权限 full · 计划 1/3 · 后台 2"
    )


def test_empty_plan_and_background_are_skipped() -> None:
    values = StatusLineValues(
        model="faux/faux-1", context_percent=1.0, cost=0.0, tool_count=0, permission="full"
    )

    assert render_status_line(values, ("model", "plan", "background", "cost")) == (
        "faux/faux-1 · $0.0000"
    )


def test_optional_context_fields_are_formatted() -> None:
    values = StatusLineValues(
        model="faux/faux-1",
        context_percent=42.5,
        context_remaining=53_000,
        context_window=128_000,
        used_tokens=12_300,
        cost=0.0123,
        cache_hit=0.421,
        tool_count=16,
        permission="full",
    )

    assert (
        render_status_line(
            values,
            ("context-used", "used-tokens", "context-remaining", "context-window", "cache-hit"),
        )
        == "42.5% · 已用 12.3k · 剩余 53.0k · 窗口 128.0k · 缓存 42.1%"
    )


def test_unknown_optional_values_are_skipped() -> None:
    values = StatusLineValues(model="faux/faux-1", context_percent=1.0)

    assert render_status_line(values, ("model", "context-remaining", "context-window")) == (
        "faux/faux-1"
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0, "0"), (999, "999"), (1000, "1.0k"), (12_300, "12.3k"), (1_048_576, "1.0M")],
)
def test_format_token_count(value: int, expected: str) -> None:
    assert format_token_count(value) == expected
