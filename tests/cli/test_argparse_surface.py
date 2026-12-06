"""命令行的解析面：三种位置参数写法、错误收集、别名与选项表本身。

这些用例钉的是 ``argparse`` 迁移之后必须保持不变的行为，以及迁移带来的一条新契约：
解析器声明的字段与 :class:`CliArgs` 的字段必须一一对应——少一个会让某个选项悄悄失效，
多一个会让帮助文本出现一个没人读的开关。
"""

from __future__ import annotations

import dataclasses

import pytest

from braid_coding_agent.cli import CliArgs, build_parser, parse_args

#: 由 :func:`parse_args` 自己算出来的字段，不在解析器的命名空间里。
DERIVED_FIELDS = frozenset(
    {"messages", "file_args", "diagnostics", "serve", "mode_explicit", "serve_option_used"}
)

#: 位置参数的原始列表。构造 :class:`CliArgs` 之前就被拆成 ``messages`` 与 ``file_args``。
POSITIONAL_FIELD = "items"


def test_prompt_may_come_before_or_after_options() -> None:
    before = parse_args(["任务", "--model", "deepseek/deepseek-flash"])
    after = parse_args(["--model", "deepseek/deepseek-flash", "任务"])

    assert before.messages == ["任务"]
    assert after.messages == ["任务"]
    assert before.model == after.model == "deepseek/deepseek-flash"


def test_double_dash_stops_option_parsing() -> None:
    args = parse_args(["-p", "--", "--不是选项", "-x"])

    assert args.print_mode is True
    assert args.messages == ["--不是选项", "-x"]
    assert args.diagnostics == []


def test_at_prefix_collects_files_and_the_rest_are_prompts() -> None:
    args = parse_args(["@notes.txt", "看一下这个", "@shot.png"])

    assert args.file_args == ["notes.txt", "shot.png"]
    assert args.messages == ["看一下这个"]


def test_repeated_options_accumulate_and_scalars_take_the_last_one() -> None:
    args = parse_args(
        ["--config", "a.toml", "--config", "b.toml", "--model", "one/x", "--model", "two/y"]
    )

    assert args.configs == ["a.toml", "b.toml"]
    assert args.model == "two/y"


def test_unknown_option_is_reported_in_diagnostics() -> None:
    args = parse_args(["--nope", "hi"])

    assert args.diagnostics
    assert "Unknown option: --nope" in args.diagnostics[0][1]


def test_missing_value_is_reported_in_diagnostics() -> None:
    args = parse_args(["--model"])

    assert args.diagnostics
    assert "--model" in args.diagnostics[0][1]


def test_abbreviations_are_not_accepted() -> None:
    # ``--mod`` 在默认的 allow_abbrev 下会被当成 --model；那样写错一个参数名就会
    # 悄悄改掉模型，而不是报错。
    args = parse_args(["--mod", "x"])

    assert args.diagnostics


@pytest.mark.parametrize("value", ["0", "-5", "abc", "1.5"])
def test_positive_counters_reject_non_positive_values(value: str) -> None:
    assert parse_args(["--max-tokens", value]).diagnostics
    assert parse_args(["--max-turns", value]).diagnostics


def test_retry_count_accepts_zero_but_not_text() -> None:
    assert parse_args(["--max-retries", "0"]).max_retries == 0
    assert parse_args(["--max-retries", "abc"]).diagnostics


def test_mode_explicit_tracks_only_channel_options() -> None:
    assert parse_args([]).mode_explicit is False
    assert parse_args(["任务"]).mode_explicit is False
    assert parse_args(["-p", "任务"]).mode_explicit is True
    assert parse_args(["--mode", "json"]).mode_explicit is True
    # ``--`` 之后的 -p 是提示文本，不是通道开关。
    assert parse_args(["--", "-p"]).mode_explicit is False


def test_serve_options_are_marked_even_in_the_equals_form() -> None:
    assert parse_args(["--port", "8080"]).serve_option_used is True
    assert parse_args(["--port=8080"]).serve_option_used is True
    assert parse_args(["--model", "deepseek/deepseek-flash"]).serve_option_used is False
    assert parse_args(["--port", "8080"]).port == 8080


def test_log_level_is_case_insensitive() -> None:
    assert parse_args(["--log-level", "debug"]).log_level == "DEBUG"


def test_context_file_aliases_all_work() -> None:
    for flag in ("--no-context-files", "-nc", "--no-project-context"):
        assert parse_args([flag]).no_context_files is True, flag


def test_help_and_version_are_flags_not_exits() -> None:
    # 解析器不打印、不退出：帮助与版本的输出时机由入口决定。
    assert parse_args(["--help"]).help is True
    assert parse_args(["-h"]).help is True
    assert parse_args(["--version"]).version is True
    assert parse_args(["-v"]).version is True


def test_help_text_is_generated_from_the_parser() -> None:
    parser = build_parser()
    text = parser.format_help()

    for option in (
        "--model",
        "--max-turns",
        "--permission-mode",
        "--sandbox-allow-domain",
        "--theme",
        "--cors-origin",
    ):
        assert option in text
    # 与选项表一致：帮助里出现的开关都真的能解析。
    assert parser.parse_known_intermixed_args(["--theme", "dark"])[0].theme == "dark"


def test_parser_covers_every_cli_field() -> None:
    namespace, extras = build_parser().parse_known_intermixed_args([])

    declared = {field.name for field in dataclasses.fields(CliArgs)}
    assert POSITIONAL_FIELD in vars(namespace)
    assert (set(vars(namespace)) - {POSITIONAL_FIELD}) | DERIVED_FIELDS == declared
    assert extras == []


def test_defaults_match_the_dataclass() -> None:
    args = parse_args([])
    defaults = CliArgs()

    assert args.mode == defaults.mode == "text"
    assert args.host == defaults.host
    assert args.port == defaults.port
    assert args.theme == defaults.theme
    assert args.effort is None
    assert args.messages == []


def test_effort_accepts_auto_and_legacy_thinking_alias() -> None:
    assert parse_args(["--effort", "auto"]).effort == "auto"
    assert parse_args(["--effort", "high"]).effort == "high"
    assert parse_args(["--thinking", "low"]).effort == "low"
    assert parse_args(["--effort", "extreme"]).diagnostics
