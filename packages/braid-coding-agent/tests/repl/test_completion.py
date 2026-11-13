"""交互输入的 Tab 补全：按键序列由 prompt_toolkit 的无头输入输出驱动。

``create_pipe_input`` 写入真实按键字节，经过 Vt100Parser 与 KeyProcessor；
``DummyOutput`` 接管绘制。测试没有构造假的按键事件或替身对象。
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from braid_coding_agent.modes.repl import PromptToolkitInput

COMMANDS = ("/help", "/model", "/mcp", "/memory", "/quit")


def read_line(keys: str, commands: Sequence[str] = COMMANDS) -> str | None:
    with create_pipe_input() as pipe:
        pipe.send_text(keys)
        source = PromptToolkitInput(commands=commands, input=pipe, output=DummyOutput())
        return asyncio.run(source.read_line("braid> "))


async def read_line_with_open_menu(before: str, after: str) -> str | None:
    """先等补全菜单真的生成，再送入按键，模拟人在终端里打完字后按 Tab。"""
    with create_pipe_input() as pipe:
        source = PromptToolkitInput(commands=COMMANDS, input=pipe, output=DummyOutput())
        task = asyncio.create_task(source.read_line("braid> "))
        pipe.send_text(before)
        buffer = source._session.default_buffer
        for _ in range(200):
            await asyncio.sleep(0)
            state = buffer.complete_state
            if state is not None and state.completions:
                break
        else:
            raise AssertionError("补全菜单没有生成")
        pipe.send_text(after)
        return await task


def test_tab_writes_the_first_candidate_into_the_line() -> None:
    assert read_line("/mo\t\n") == "/model"


def test_repeated_tab_keeps_the_accepted_candidate() -> None:
    assert read_line("/m\t\t\n") == "/model"


async def test_repeated_tab_does_not_switch_candidates_with_the_menu_open() -> None:
    assert await read_line_with_open_menu("/m", "\t\t\n") == "/model"


def test_tab_does_not_insert_a_character_into_an_ordinary_prompt() -> None:
    assert read_line("读一下 readme\t再看看\n") == "读一下 readme再看看"


def test_tab_without_a_matching_command_leaves_the_line_alone() -> None:
    assert read_line("/bogus\t\n") == "/bogus"
