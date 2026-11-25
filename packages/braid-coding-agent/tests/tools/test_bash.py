"""``bash`` 的行为测试：合并输出、退出码、超时、取消、尾部截断与完整输出文件。

取消/超时的断言都带时间上限：如果杀不掉进程组，测试会卡死在 ``sleep`` 上。
这比断言"抛了异常"更接近真实故障。

完整输出的落盘位置由 ``output_store`` 夹具决定（``workspace/outputs``），所以
"文件真的在磁盘上"可以直接断言文件系统状态。
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from braid_agent.tools import AgentToolResult, tool_timeout_seconds
from braid_ai.cancel import CancelToken
from braid_coding_agent.tools import bash
from braid_coding_agent.tools.bash import create_bash_tool
from braid_coding_agent.tools.operations import LocalShellOperations
from braid_coding_agent.tools.output_store import ToolOutputStore

Call = Callable[..., Awaitable[AgentToolResult]]


def text_of(result: AgentToolResult) -> str:
    return "".join(block.text for block in result.content)


async def test_merges_stdout_and_stderr(
    workspace: Path, output_store: ToolOutputStore, call: Call
) -> None:
    tool = create_bash_tool(str(workspace), output_store=output_store)
    result = await call(tool, command="echo out; echo err >&2")
    # 末尾换行原样保留：命令打印了什么就返回什么，不由工具改写。
    assert text_of(result) == "out\nerr\n"
    assert result.is_error is False


async def test_no_output_is_labelled(
    workspace: Path, output_store: ToolOutputStore, call: Call
) -> None:
    tool = create_bash_tool(str(workspace), output_store=output_store)
    result = await call(tool, command="true")
    assert text_of(result) == "(no output)"


async def test_non_zero_exit_is_an_error_that_keeps_the_output(
    workspace: Path, output_store: ToolOutputStore, call: Call
) -> None:
    tool = create_bash_tool(str(workspace), output_store=output_store)
    result = await call(tool, command="echo before-failure; exit 7")

    body = text_of(result)
    assert result.is_error is True
    assert "before-failure" in body
    assert body.rstrip().endswith("Command exited with code 7")
    assert result.structured_content is not None
    assert result.structured_content["exit_code"] == 7


async def test_runs_in_the_tool_cwd(
    workspace: Path, output_store: ToolOutputStore, call: Call
) -> None:
    (workspace / "sub").mkdir()
    (workspace / "sub" / "marker.txt").write_text("here")
    tool = create_bash_tool(str(workspace / "sub"), output_store=output_store)

    result = await call(tool, command="cat marker.txt")

    assert text_of(result) == "here"


async def test_timeout_kills_the_command_and_keeps_partial_output(
    workspace: Path, output_store: ToolOutputStore, call: Call
) -> None:
    tool = create_bash_tool(str(workspace), output_store=output_store)
    started = time.monotonic()

    with pytest.raises(RuntimeError, match=r"Command timed out after 0\.2 seconds"):
        await call(tool, command="echo started; sleep 10", timeout=0.2)

    assert time.monotonic() - started < 5


async def test_timeout_message_includes_output_produced_so_far(
    workspace: Path, output_store: ToolOutputStore, call: Call
) -> None:
    tool = create_bash_tool(str(workspace), output_store=output_store)

    with pytest.raises(RuntimeError) as error:
        await call(tool, command="echo before-timeout; sleep 10", timeout=0.2)

    assert "before-timeout" in str(error.value)
    assert "Command timed out after 0.2 seconds" in str(error.value)


async def test_cancel_already_requested_aborts_without_running(
    workspace: Path, output_store: ToolOutputStore
) -> None:
    tool = create_bash_tool(str(workspace), output_store=output_store)
    token = CancelToken()
    token.cancel("user")

    with pytest.raises(RuntimeError, match="Command aborted"):
        await tool.execute("call_1", {"command": "echo never"}, token, _ignore)


async def test_cancel_mid_run_kills_the_process_group(
    workspace: Path, output_store: ToolOutputStore
) -> None:
    """后台子进程也必须死：它继承了 stdout/stderr 管道，活着会让读端等不到 EOF。"""
    tool = create_bash_tool(str(workspace), output_store=output_store)
    token = CancelToken()
    marker = workspace / "background-ran.txt"

    async def cancel_soon() -> None:
        await asyncio.sleep(0.2)
        token.cancel("user")

    canceller = asyncio.create_task(cancel_soon())
    with pytest.raises(RuntimeError, match="Command aborted"):
        await tool.execute(
            "call_1",
            {"command": f"(sleep 1; echo late > {marker}) & echo spawned; sleep 10"},
            token,
            _ignore,
        )
    await canceller

    # 如果进程组没被杀掉，后台子进程会在 1 秒后写下这个文件。
    await asyncio.sleep(1.2)
    assert not marker.exists()


async def test_tail_truncation_points_at_the_full_output_file(
    workspace: Path, output_store: ToolOutputStore, call: Call
) -> None:
    tool = create_bash_tool(str(workspace), output_store=output_store, max_lines=5)

    result = await call(tool, command="seq 1 100")

    body = text_of(result)
    assert body.startswith("96\n97\n98\n99\n100")
    assert "[Showing lines 96-100 of 100. Full output: " in body
    details = result.details
    assert details is not None
    full_output_path = details["full_output_path"]
    assert isinstance(full_output_path, str)
    # 完整输出真的落在磁盘上，模型可以接着 read/grep 它。
    assert Path(full_output_path).read_text(encoding="utf-8").count("\n") == 100
    # 而且落在会话的输出目录里，不是系统临时目录的根下。
    assert Path(full_output_path).parent == Path(output_store.directory)


async def test_full_output_path_is_absolute_and_private(
    workspace: Path, output_store: ToolOutputStore, call: Call
) -> None:
    """路径必须是绝对路径（换工作目录后仍能打开），文件只给本人读写。"""
    tool = create_bash_tool(str(workspace), output_store=output_store, max_lines=2)
    result = await call(tool, command="seq 1 10")

    assert result.details is not None
    path = Path(str(result.details["full_output_path"]))
    assert path.is_absolute()
    assert (path.stat().st_mode & 0o777) == 0o600


async def test_structured_content_carries_the_full_output(
    workspace: Path, output_store: ToolOutputStore, call: Call
) -> None:
    tool = create_bash_tool(str(workspace), output_store=output_store, max_lines=3)
    result = await call(tool, command="seq 1 50")

    assert result.structured_content is not None
    output = result.structured_content["output"]
    assert isinstance(output, str)
    assert output.startswith("1\n2\n3")
    assert output.rstrip().endswith("50")
    assert result.structured_content["truncated"] is False


async def test_streaming_updates_are_emitted(
    workspace: Path, output_store: ToolOutputStore
) -> None:
    tool = create_bash_tool(str(workspace), output_store=output_store)
    updates: list[str] = []

    async def on_update(result: AgentToolResult) -> None:
        updates.append("".join(block.text for block in result.content))

    await tool.execute(
        "call_1",
        {"command": "for i in 1 2 3 4 5; do echo line$i; sleep 0.12; done"},
        None,
        on_update,
    )

    # 第一次是空快照（"开始执行"），之后至少有一次带内容的增量。
    assert updates[0] == ""
    assert any("line1" in text for text in updates[1:])
    assert updates[-1] != ""


async def test_invalid_timeout_is_rejected(
    workspace: Path, output_store: ToolOutputStore, call: Call
) -> None:
    tool = create_bash_tool(str(workspace), output_store=output_store)

    with pytest.raises(ValueError, match="超时参数"):
        await call(tool, command="echo hi", timeout=0)


async def test_timeout_is_clamped_to_the_maximum(
    workspace: Path,
    output_store: ToolOutputStore,
    call: Call,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """超过上限的值按上限算：模型要多久都不会让工具无限等下去。"""
    monkeypatch.setattr(bash, "DEFAULT_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(bash, "MAX_TIMEOUT_SECONDS", 0.3)
    tool = create_bash_tool(str(workspace), output_store=output_store)

    with pytest.raises(RuntimeError, match=r"Command timed out after 0\.3 seconds"):
        await call(tool, command="echo started; sleep 10", timeout=99_999)


async def test_default_timeout_applies_when_the_model_omits_it(
    workspace: Path,
    output_store: ToolOutputStore,
    call: Call,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """不给 ``timeout`` 时按默认值掐断，而不是一直等下去。"""
    monkeypatch.setattr(bash, "DEFAULT_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(bash, "MAX_TIMEOUT_SECONDS", 5.0)
    tool = create_bash_tool(str(workspace), output_store=output_store)

    started = time.monotonic()
    with pytest.raises(RuntimeError, match=r"Command timed out after 0\.2 seconds"):
        await call(tool, command="echo started; sleep 10")

    assert time.monotonic() - started < 5


def test_tool_declares_the_same_bounds_that_bash_applies(
    workspace: Path, output_store: ToolOutputStore
) -> None:
    """循环侧算出的时长必须与 ``bash`` 自己用的一致，否则结果里写的秒数对不上。"""
    tool = create_bash_tool(str(workspace), output_store=output_store)

    assert tool.default_timeout_s == bash.DEFAULT_TIMEOUT_SECONDS
    assert tool.max_timeout_s == bash.MAX_TIMEOUT_SECONDS
    assert tool.timeout_parameter == "timeout"
    assert tool_timeout_seconds(tool, {"command": "true"}) == bash.DEFAULT_TIMEOUT_SECONDS
    assert tool_timeout_seconds(tool, {"command": "true", "timeout": 30}) == 30.0
    assert (
        tool_timeout_seconds(tool, {"command": "true", "timeout": 99_999})
        == bash.MAX_TIMEOUT_SECONDS
    )


async def test_command_prefix_runs_before_the_command(
    workspace: Path, output_store: ToolOutputStore, call: Call
) -> None:
    tool = create_bash_tool(
        str(workspace), output_store=output_store, command_prefix="export GREETING=hello"
    )
    result = await call(tool, command="echo $GREETING")
    assert text_of(result) == "hello\n"


async def test_shell_operations_report_signal_death_as_128_plus_signal(
    workspace: Path,
) -> None:
    ops = LocalShellOperations()
    chunks: list[bytes] = []
    code = await asyncio.wait_for(
        ops.exec(
            "kill -TERM $$",
            os.path.abspath(workspace),
            on_data=chunks.append,
            timeout=None,
            signal=None,
            env=None,
        ),
        timeout=5,
    )
    assert code == 128 + 15


async def _ignore(_result: AgentToolResult) -> None:
    return None
