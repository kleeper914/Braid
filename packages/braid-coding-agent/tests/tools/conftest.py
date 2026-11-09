"""工具测试的共享夹具。

临时目录用 ``tempfile``：pytest 的 ``tmp_path`` 固定落在临时根下，在限制了写入范围的
沙箱里会直接失败（与 ``packages/braid-ai/tests/conftest.py`` 同一理由）。
"""

from __future__ import annotations

import tempfile
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path

import pytest

from braid_agent.tools import AgentTool, AgentToolResult, ToolUpdateSink
from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue
from braid_coding_agent.tools.output_store import ToolOutputStore


@pytest.fixture
def workspace() -> Iterator[Path]:
    """一个空的可写目录，测试结束时删除。"""
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


@pytest.fixture
def output_store(workspace: Path) -> ToolOutputStore:
    """落在 ``workspace/outputs`` 的完整输出仓库。

    放在工作区里而不是系统临时目录：断言文件系统状态时能一眼看到产物，
    也不会因为测试并行而互相踩。
    """
    return ToolOutputStore(str(workspace / "outputs"))


async def ignore_update(_result: AgentToolResult) -> None:
    """默认的进度回调：什么都不做。"""
    return None


@pytest.fixture
def call() -> Callable[..., Awaitable[AgentToolResult]]:
    """直接调用工具：``await call(tool, path="a.txt")``。

    绕过 Agent 循环是有意的：这些测试要验证的是工具本身的行为，事件顺序与参数校验
    由循环层的契约测试固定。工具端到端（含校验、结果消息）由 ``test_tools_in_loop.py`` 覆盖。
    """

    async def run(tool: AgentTool, **args: JsonValue) -> AgentToolResult:
        return await tool.execute("call_1", args, None, ignore_update)

    return run


@pytest.fixture
def call_with_signal() -> Callable[..., Awaitable[AgentToolResult]]:
    """带取消令牌与进度回调的调用。``on_update`` 可为 None。"""

    async def run(
        tool: AgentTool,
        signal: CancelToken | None,
        on_update: ToolUpdateSink | None,
        **args: JsonValue,
    ) -> AgentToolResult:
        return await tool.execute("call_1", args, signal, on_update or ignore_update)

    return run
