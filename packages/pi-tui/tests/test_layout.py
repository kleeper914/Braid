"""``pi_tui.layout``：宽度/换行/截断的单元与契约测试。"""

from __future__ import annotations

from pi_tui.layout import (
    SEGMENT_RESET,
    ansi_code_length,
    char_width,
    pad_to_width,
    slice_by_column,
    strip_ansi,
    truncate_to_width,
    visible_width,
    wrap_text,
)

# ---------------------------------------------------------------- 宽度计算


def test_visible_width_ascii() -> None:
    assert visible_width("hello") == 5
    assert visible_width("") == 0


def test_visible_width_wide_chars() -> None:
    # PLAN S20 坑位：len("中") == 1 但终端占 2 列。
    assert visible_width("中文") == 4
    assert visible_width("中文abc") == 7
    assert char_width("Ａ") == 2  # 全角拉丁


def test_visible_width_emoji() -> None:
    assert visible_width("🎉") == 2
    assert visible_width("⠋done") == 5  # 盲文 spinner 宽 1
    # ZWJ 家庭序列：终端按一个 2 列字形渲染。
    assert visible_width("\U0001f468\u200d\U0001f469\u200d\U0001f467") == 2
    # 旗帜（区域指示符对）。
    assert visible_width("\U0001f1e8\U0001f1f3") == 4  # 每半 2 列，保守不折叠


def test_visible_width_zero_width() -> None:
    # 组合附标（e + combining acute）不占列。
    assert visible_width("e\u0301") == 1
    # 变体选择子。
    assert visible_width("#\ufe0f") == 1
    # ANSI / OSC / APC 序列零宽。
    assert visible_width("\x1b[31mred\x1b[0m") == 3
    assert visible_width("\x1b]8;;https://example.com\x07link\x1b]8;;\x07") == 4
    assert visible_width("a\x1b_pi:c\x07b") == 2


def test_visible_width_tab_counts_three() -> None:
    assert visible_width("a\tb") == 5


# ---------------------------------------------------------------- ANSI 识别


def test_ansi_code_length_categories() -> None:
    assert ansi_code_length("\x1b[31m", 0) == 5  # CSI SGR
    assert ansi_code_length("\x1b[2K", 0) == 4  # CSI EL
    assert ansi_code_length("\x1b]8;;url\x07", 0) == 9  # OSC BEL 结尾
    assert ansi_code_length("\x1b]8;;url\x1b\\", 0) == 10  # OSC ST 结尾
    assert ansi_code_length("\x1b_pi:c\x07", 0) == 7  # APC（光标标记）
    assert ansi_code_length("plain", 0) == 0
    assert ansi_code_length("\x1b[?25l", 0) == 6


def test_strip_ansi() -> None:
    assert strip_ansi("\x1b[31mred\x1b[0m") == "red"
    assert strip_ansi("\x1b]8;;u\x07text\x1b]8;;\x07") == "text"
    assert strip_ansi("no-esc") == "no-esc"


# ---------------------------------------------------------------- 换行


def test_wrap_latin_words_move_whole() -> None:
    lines = wrap_text("the quick brown fox", 10)
    assert lines == ["the quick", "brown fox"]


def test_wrap_cjk_breaks_anywhere() -> None:
    # CJK 字符之间允许任意断行（上游 cjkBreakRegex 语义）。
    lines = wrap_text("差分渲染器", 4)
    assert all(visible_width(line) <= 4 for line in lines)
    assert "".join(lines) == "差分渲染器"


def test_wrap_mixed_content() -> None:
    lines = wrap_text("hello 世界 world", 7)
    assert "".join(lines).replace(" ", "") == "hello世界world"
    assert all(visible_width(line) <= 7 for line in lines)


def test_wrap_long_token_hard_break() -> None:
    lines = wrap_text("abcdefghij", 4)
    assert lines == ["abcd", "efgh", "ij"]


def test_wrap_preserves_ansi_across_lines() -> None:
    # 活跃 SGR 跨行保留：新行行首重开、行尾重置。
    lines = wrap_text("\x1b[31m红色文本内容\x1b[0m", 8)
    assert len(lines) == 2
    assert visible_width(lines[0]) == 8
    # 第二行行首重开红色。
    assert lines[1].startswith("\x1b[31m")
    # 第一行行尾有重置。
    assert "\x1b[0m" in lines[0]


def test_wrap_newline_splits_segments() -> None:
    assert wrap_text("a\nb", 10) == ["a", "b"]
    assert wrap_text("a\r\nb", 10) == ["a", "b"]


def test_wrap_empty_and_no_wrap() -> None:
    assert wrap_text("", 10) == [""]
    assert wrap_text("short", 10) == ["short"]


def test_wrap_trailing_space_not_carried() -> None:
    # 断行时空格 token 丢弃，行首不带空格（上游同款）。
    lines = wrap_text("aaaa bbbb cccc", 8)
    assert lines == ["aaaa", "bbbb", "cccc"] or lines == ["aaaa bbbb", "cccc"]
    assert not any(line.startswith(" ") for line in lines)


# ---------------------------------------------------------------- 截断 / 补齐


def test_truncate_noop_when_fits() -> None:
    assert truncate_to_width("short", 10) == "short"


def test_truncate_appends_ellipsis() -> None:
    # 预算 8-3=5 列给正文，剩余给省略号。
    result = truncate_to_width("a very long line", 8)
    assert visible_width(result) == 8
    assert result.endswith("...")
    assert strip_ansi(result) == "a ver..."


def test_truncate_wide_chars() -> None:
    # 宽字符不切一半：6 列预算 + "..." = 中文… → "中文"（4 列）+ "..."。
    result = truncate_to_width("中文中文", 7)
    assert visible_width(result) == 7
    assert strip_ansi(result) == "中文..."


def test_truncate_keeps_ansi_prefix() -> None:
    result = truncate_to_width("\x1b[31m红色文本很长\x1b[0m", 8)
    assert result.startswith("\x1b[31m")
    # 宽字符跨预算时整块不取（保守）：红色 4 列 + ... 3 列 = 7。
    assert visible_width(result) == 7
    assert strip_ansi(result) == "红色..."


def test_pad_to_width() -> None:
    assert visible_width(pad_to_width("ab", 5)) == 5
    assert pad_to_width("abcde", 3) == "abcde"  # 超出不裁
    assert pad_to_width("", 3) == "   "


def test_slice_by_column() -> None:
    assert slice_by_column("hello world", 6, 5) == "world"
    # 宽字符整块：中文占 0-1、2-3 列。取 [2,4)。
    assert slice_by_column("中文ab", 2, 2) == "文"
    # 跨右边界的宽字符不取（避免半字）。
    assert slice_by_column("中a", 0, 2) == "中"
    assert slice_by_column("中文", 1, 1) == ""


def test_segment_reset_constant() -> None:
    # 行尾重置 = SGR 重置 + OSC 8 关闭（与上游 SEGMENT_RESET 一致）。
    assert SEGMENT_RESET == "\x1b[0m\x1b]8;;\x07"
