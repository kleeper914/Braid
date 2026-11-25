"""``truncate`` 的契约测试：两条上限、UTF-8 字节、不返回半行。

这些断言固定 ``read``/``bash`` 的输出行为，改截断规则时它们必须变红。
"""

from __future__ import annotations

from braid_coding_agent.tools.truncate import (
    TruncationResult,
    byte_length,
    format_size,
    split_lines_for_counting,
    truncate_head,
    truncate_line,
    truncate_middle,
    truncate_tail,
)


def test_no_truncation_keeps_content_verbatim() -> None:
    content = "第一行\n第二行"
    result = truncate_head(content)
    assert result.truncated is False
    assert result.truncated_by is None
    assert result.content == content
    assert (result.total_lines, result.total_bytes) == (2, byte_length(content))


def test_head_stops_at_line_limit() -> None:
    content = "\n".join(f"line{i}" for i in range(1, 11))
    result = truncate_head(content, max_lines=3)
    assert result.content == "line1\nline2\nline3"
    assert result.truncated is True
    assert result.truncated_by == "lines"
    assert result.total_lines == 10
    assert result.output_lines == 3


def test_head_reports_bytes_limit_when_a_line_does_not_fit() -> None:
    content = "\n".join(["0123456789"] * 5)
    result = truncate_head(content, max_bytes=25)
    # 10 + 1 + 10 = 21 字节放得下；再加一行 11 字节就 32 > 25。
    assert result.output_lines == 2
    assert result.truncated_by == "bytes"
    assert result.content == "0123456789\n0123456789"


def test_head_first_line_over_byte_limit_returns_nothing() -> None:
    content = "x" * 40 + "\nsecond"
    result = truncate_head(content, max_bytes=10)
    assert result.content == ""
    assert result.first_line_exceeds_limit is True
    assert result.truncated is True
    assert result.truncated_by == "bytes"


def test_head_counts_utf8_bytes_not_characters() -> None:
    # 每个汉字 3 字节：两个汉字 6 字节，加第二行就超过 10 字节。
    result = truncate_head("中文\n中文", max_bytes=10)
    assert result.content == "中文"
    assert result.truncated_by == "bytes"
    # 截断点落在字符边界上：内容仍是合法的两个汉字。
    assert len(result.content) == 2


def test_tail_keeps_the_end_of_the_output() -> None:
    content = "\n".join(f"line{i}" for i in range(1, 11))
    result = truncate_tail(content, max_lines=2)
    assert result.content == "line9\nline10"
    assert result.truncated_by == "lines"
    assert result.total_lines == 10


def test_tail_takes_partial_last_line_when_it_alone_exceeds_the_limit() -> None:
    content = "short\n" + "z" * 50
    result = truncate_tail(content, max_bytes=20)
    assert result.last_line_partial is True
    assert result.content == "z" * 20
    assert result.output_lines == 1


def test_tail_does_not_split_a_multibyte_character() -> None:
    content = "汉" * 20
    result = truncate_tail(content, max_bytes=10)
    assert result.last_line_partial is True
    # 10 字节放得下 3 个汉字（9 字节），第 4 个汉字被整字丢弃。
    assert result.content == "汉" * 3


def test_truncate_line_appends_marker_only_when_needed() -> None:
    assert truncate_line("abc", 3) == ("abc", False)
    text, truncated = truncate_line("abcdef", 3)
    assert (text, truncated) == ("abc... [truncated]", True)


def test_format_size_uses_binary_units() -> None:
    assert format_size(512) == "512B"
    assert format_size(1536) == "1.5KB"
    assert format_size(2 * 1024 * 1024) == "2.0MB"


def test_split_lines_for_counting_ignores_one_trailing_newline() -> None:
    assert split_lines_for_counting("") == []
    assert split_lines_for_counting("a\nb") == ["a", "b"]
    assert split_lines_for_counting("a\nb\n") == ["a", "b"]
    assert split_lines_for_counting("a\n\n") == ["a", ""]


def test_details_are_json_ready() -> None:
    result = truncate_head("a\nb", max_lines=1)
    details = result.to_details()
    assert details["truncated_by"] == "lines"
    assert details["total_lines"] == 2
    assert details["max_lines"] == 1
    assert isinstance(result, TruncationResult)


def test_middle_keeps_head_and_tail_and_drops_the_centre() -> None:
    content = "\n".join(f"line{i}" for i in range(1, 101))
    result = truncate_middle(content, max_lines=6)

    assert result.truncated is True
    assert result.truncated_by == "lines"
    assert result.total_lines == 100
    assert result.output_lines == 6
    lines = result.content.split("\n")
    assert lines[:3] == ["line1", "line2", "line3"]
    assert lines[-3:] == ["line98", "line99", "line100"]
    assert "line50" not in result.content


def test_middle_without_truncation_is_verbatim() -> None:
    content = "a\nb\nc"
    result = truncate_middle(content, max_lines=10)
    assert result.truncated is False
    assert result.content == content
    assert result.output_lines == 3


def test_middle_splits_the_byte_budget_between_both_ends() -> None:
    content = "\n".join(["0123456789"] * 20)
    result = truncate_middle(content, max_lines=100, max_bytes=40)

    assert result.truncated is True
    assert result.truncated_by == "bytes"
    # 两端各 20 字节：每侧两行 10 字节的行，加上行间换行刚好 21 字节超限，各留 1 行。
    assert result.content == "0123456789\n0123456789"
    assert result.output_bytes <= 40


def test_middle_reports_a_first_line_that_alone_exceeds_half_the_budget() -> None:
    content = "x" * 200 + "\nsecond"
    result = truncate_middle(content, max_lines=10, max_bytes=100)

    assert result.truncated is True
    assert result.first_line_exceeds_limit is True
    assert result.content == ""
    assert result.output_lines == 0
