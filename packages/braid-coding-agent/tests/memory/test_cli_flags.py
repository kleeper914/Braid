"""CLI 参数：``--no-memory`` 明确关闭记忆装配。"""

from __future__ import annotations

from braid_coding_agent.cli import build_parser


def test_no_memory_flag_is_parsed() -> None:
    parser = build_parser()
    assert parser.parse_args(["--no-memory"]).no_memory is True
    assert parser.parse_args([]).no_memory is False
