"""MCP 运行时的离线契约：连接、工具适配、取消、重连与会话释放。

被测的是"产品装配后模型真的能调外部工具"这条链路，因此每一组断言都落在
真实子进程（``fixtures/mcp/fake_server.py``）与真实 ``ExtensionRunner`` 上：

1. **命名**：``mcp__<server>__<tool>``，规范化、长度上限、冲突加哈希；
2. **声明**：``inputSchema`` 补成对象型 schema，描述截到上限；
3. **执行**：调用真的打到服务端，结果映射成模型可见内容，``isError`` 映射成
   ``is_error``；
4. **取消**：``CancelToken`` 置位后 100ms 内返回 aborted 结果（默认超时是 60 秒，
   没有这条接线，用户按 Ctrl+C 之后要等满一分钟）；
5. **重连**：``close()`` 之后下一次调用重新连上（REPL 的 ``/clear`` 会走到这里）；
6. **工具表变化**：``notifications/tools/list_changed`` 之后重新注册，被撤下的工具
   从可执行集合里消失；
7. **生命周期**：``AgentSession.dispose()`` 触发的 ``session_shutdown`` 把子进程收掉；
8. **动态启停**：``enable`` / ``disable`` 增删注册的工具，多会话共用的运行时在
   一个会话释放后保持不变（HTTP 服务走这条路径）。
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from braid_agent import Agent, AgentTool, AgentToolResult
from braid_ai import (
    FakeClock,
    FauxProvider,
    Model,
    ModelCost,
    Models,
    TextContent,
    faux_message,
)
from braid_ai.cancel import CancelToken
from braid_coding_agent.extensions import ExtensionRunner
from braid_coding_agent.mcp import (
    MAX_TOOL_DESCRIPTION_CHARS,
    MAX_TOOL_NAME_LENGTH,
    McpRuntime,
    McpServerConfig,
    McpServerStatus,
    mcp_tool_name,
)
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager
from braid_coding_agent.settings import McpSettings
from braid_coding_agent.tools.truncate import DEFAULT_MAX_BYTES

FIXTURE = Path(__file__).resolve().parents[4] / "fixtures" / "mcp" / "fake_server.py"
T0 = 1_760_000_000_000
EAGER = McpSettings(loading="eager")
FAUX_MODEL = Model(
    id="faux-1",
    name="faux-1",
    api="faux",
    provider="faux",
    base_url="http://localhost:0",
    reasoning=False,
    input=["text"],
    cost=ModelCost(),
    context_window=128_000,
    max_tokens=4_096,
)


def server_config(workdir: Path, **env: str) -> McpServerConfig:
    """指向 fake server 的配置。超时压到 5 秒：失败的用例不该拖住整轮测试。"""
    return McpServerConfig(
        name="fake",
        command=sys.executable,
        args=(str(FIXTURE),),
        env=dict(env),
        timeout_s=5.0,
    )


async def start_runtime(
    workdir: Path, *configs: McpServerConfig
) -> tuple[McpRuntime, ExtensionRunner]:
    """连接并把运行时装进扩展容器——与 CLI 的装配顺序一致。"""
    runtime = McpRuntime(
        configs or (server_config(workdir),),
        cwd=str(workdir),
        agent_dir=workdir,
        settings=EAGER,
    )
    await runtime.connect()
    runner = ExtensionRunner()
    await runner.load(runtime)
    return runtime, runner


def tool_by_name(runner: ExtensionRunner, name: str) -> AgentTool:
    for tool in runner.tools():
        if tool.name == name:
            return tool
    raise AssertionError(f"没有注册 {name}，实际有 {[tool.name for tool in runner.tools()]}")


async def ignore_update(result: AgentToolResult) -> None:
    del result


async def call(
    tool: AgentTool, arguments: dict[str, object], signal: CancelToken | None = None
) -> AgentToolResult:
    return await tool.execute("call_1", arguments, signal, ignore_update)  # type: ignore[arg-type]


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def wait_until(predicate: Callable[[], bool], timeout: float = 3.0) -> bool:
    """轮询等待条件成立。返回是否在超时前成立。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return False


def build_session(workdir: Path, runner: ExtensionRunner) -> tuple[AgentSession, FauxProvider]:
    """一个接在 faux 上的会话，扩展工具从 ``runner`` 来——与 CLI 的装配同形。"""
    clock = FakeClock(now=T0, monotonic=0)
    faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(FAUX_MODEL,))
    models = Models(auth=None)
    models.set_provider(faux)
    agent = Agent(
        stream_fn=models.stream,
        model=FAUX_MODEL,
        clock=clock,
        convert_to_llm=convert_to_llm,
    )
    builder = PromptBuilder(
        cwd=str(workdir), tools=[], tool_snippets={}, tool_guidelines={}, clock=clock
    )
    session = AgentSession(
        agent=agent,
        session=SessionManager.in_memory(str(workdir), clock=clock),
        models=models,
        prompt_builder=builder,
        clock=clock,
        extensions=runner,
    )
    return session, faux


class TestToolName:
    def test_plain_name_has_the_server_and_tool(self) -> None:
        assert mcp_tool_name("fake", "add") == "mcp__fake__add"

    def test_characters_outside_the_provider_alphabet_are_replaced(self) -> None:
        assert mcp_tool_name("my server", "read-file") == "mcp__my_server__read_file"

    def test_long_names_are_shortened_with_a_stable_hash(self) -> None:
        name = mcp_tool_name("server" * 10, "tool" * 10)
        assert len(name) <= MAX_TOOL_NAME_LENGTH
        assert name == mcp_tool_name("server" * 10, "tool" * 10)

    def test_taken_name_gets_a_hash_suffix(self) -> None:
        plain = mcp_tool_name("fake", "add")
        taken = mcp_tool_name("fake", "add", is_taken=lambda candidate: candidate == plain)
        assert taken != plain
        assert len(taken) <= MAX_TOOL_NAME_LENGTH
        assert taken.startswith("mcp__fake__add_")


class TestConnection:
    async def test_connect_lists_tools_and_records_status(self, workdir: Path) -> None:
        runtime, _ = await start_runtime(workdir)
        try:
            statuses = runtime.statuses()
            assert len(statuses) == 1
            status = statuses[0]
            assert (status.name, status.state, status.tool_count) == ("fake", "ready", 4)
            assert status.error is None
            assert runtime.tool_names()[:4] == [
                "mcp__fake__echo",
                "mcp__fake__add",
                "mcp__fake__fail_tool",
                "mcp__fake__hang",
            ]
            assert runtime.connections[0].instructions == "这是一个测试服务端。"
        finally:
            await runtime.close()

    async def test_missing_command_fails_without_raising(self, workdir: Path) -> None:
        broken = McpServerConfig(
            name="broken", command=str(workdir / "no-such-binary"), timeout_s=2.0
        )
        runtime = McpRuntime([broken], cwd=str(workdir), agent_dir=workdir, settings=EAGER)
        await runtime.connect()

        status = runtime.statuses()[0]
        assert status.state == "failed"
        assert status.tool_count == 0
        assert status.error is not None
        assert "no-such-binary" in status.error
        await runtime.close()

    async def test_close_kills_the_server_process(self, workdir: Path) -> None:
        pid_file = workdir / "server.pid"
        runtime, _ = await start_runtime(
            workdir, server_config(workdir, FAKE_MCP_PID_FILE=str(pid_file))
        )
        pid = int(pid_file.read_text(encoding="utf-8"))
        assert pid_alive(pid)

        await runtime.close()

        assert await wait_until(lambda: not pid_alive(pid))

    async def test_calls_reconnect_after_close(self, workdir: Path) -> None:
        runtime, runner = await start_runtime(workdir)
        try:
            add = tool_by_name(runner, "mcp__fake__add")
            await runtime.close()
            # 会话刚被 /clear 换掉：工具还在注册表里，连接已经关了。
            result = await call(add, {"a": 1, "b": 2})
            texts = [block.text for block in result.content if isinstance(block, TextContent)]
            assert len(texts) == 1 and "\n3\n" in texts[0]
        finally:
            await runtime.close()


class TestRegisteredTools:
    async def test_all_tools_are_registered_under_the_namespace(self, workdir: Path) -> None:
        runtime, runner = await start_runtime(workdir)
        try:
            assert sorted(tool.name for tool in runner.tools()) == sorted(runtime.tool_names())
            add = tool_by_name(runner, "mcp__fake__add")
            assert add.label == "fake/add"
            assert add.description == "两数相加"
        finally:
            await runtime.close()

    async def test_schema_without_properties_is_completed(self, workdir: Path) -> None:
        runtime, runner = await start_runtime(workdir)
        try:
            fail_tool = tool_by_name(runner, "mcp__fake__fail_tool")
            assert fail_tool.parameters == {"type": "object", "properties": {}}
            add = tool_by_name(runner, "mcp__fake__add")
            assert add.parameters["required"] == ["a", "b"]
        finally:
            await runtime.close()

    async def test_long_descriptions_are_cut_to_the_limit(self, workdir: Path) -> None:
        runtime, runner = await start_runtime(
            workdir, server_config(workdir, FAKE_MCP_DYNAMIC_TOOLS="1")
        )
        try:
            long_desc = tool_by_name(runner, "mcp__fake__long_desc")
            assert len(long_desc.description) == MAX_TOOL_DESCRIPTION_CHARS + 1
            assert long_desc.description.endswith("…")
        finally:
            await runtime.close()

    async def test_result_maps_to_model_content_and_details(self, workdir: Path) -> None:
        runtime, runner = await start_runtime(workdir)
        try:
            result = await call(tool_by_name(runner, "mcp__fake__add"), {"a": 3, "b": 4})
            assert result.is_error is False
            # 外部正文按来源包裹：模型能分清"这是 MCP 服务器说的"。
            assert len(result.content) == 1
            text = result.content[0].text  # type: ignore[union-attr]
            assert text.startswith('<untrusted-content source="mcp:fake/add">')
            assert text.endswith("</untrusted-content>")
            assert "\n7\n" in text
            assert result.details == {"server": "fake", "tool": "add"}
            assert result.structured_content == {"sum": 7}
        finally:
            await runtime.close()

    async def test_tool_error_is_a_result_not_an_exception(self, workdir: Path) -> None:
        runtime, runner = await start_runtime(workdir)
        try:
            result = await call(tool_by_name(runner, "mcp__fake__fail_tool"), {})
            assert result.is_error is True
            assert "工具内部失败" in result.content[0].text  # type: ignore[union-attr]
        finally:
            await runtime.close()

    async def test_tool_filter_limits_registration(self, workdir: Path) -> None:
        runtime = McpRuntime(
            [server_config(workdir)], cwd=str(workdir), agent_dir=workdir, settings=EAGER
        )
        await runtime.connect()
        runtime.set_tool_filter({"mcp__fake__add"})
        runner = ExtensionRunner()
        await runner.load(runtime)
        try:
            assert [tool.name for tool in runner.tools()] == ["mcp__fake__add"]
        finally:
            await runtime.close()


class TestCancellation:
    async def test_cancel_returns_aborted_within_100ms(self, workdir: Path) -> None:
        runtime, runner = await start_runtime(workdir)
        try:
            hang = tool_by_name(runner, "mcp__fake__hang")
            token = CancelToken()

            async def cancel_soon() -> None:
                await asyncio.sleep(0.02)
                token.cancel("用户按了 Ctrl+C")

            started = time.monotonic()
            cancel_task = asyncio.create_task(cancel_soon())
            with pytest.raises(Exception) as caught:
                await call(hang, {}, token)
            elapsed = time.monotonic() - started
            await cancel_task

            assert type(caught.value).__name__ == "McpAbortError"
            assert "Ctrl+C" in str(caught.value)
            # 默认请求超时是 60 秒；没有取消接线时这里会挂满整分钟。
            assert elapsed < 0.1, f"取消耗时 {elapsed * 1000:.0f}ms"
        finally:
            await runtime.close()


class TestToolListChanges:
    async def test_list_changed_refreshes_the_registered_tools(self, workdir: Path) -> None:
        runtime, runner = await start_runtime(
            workdir, server_config(workdir, FAKE_MCP_DYNAMIC_TOOLS="1")
        )
        try:
            assert "mcp__fake__echo" in runtime.tool_names()
            await call(tool_by_name(runner, "mcp__fake__set_tools"), {"names": ["add"]})

            refreshed = await wait_until(lambda: "mcp__fake__echo" not in runtime.tool_names())
            assert refreshed, runtime.tool_names()
            assert [
                tool.name for tool in runner.tools() if tool.name.startswith("mcp__fake__")
            ] == [
                "mcp__fake__add",
                "mcp__fake__set_tools",
                "mcp__fake__long_desc",
            ]
        finally:
            await runtime.close()


class TestSessionLifecycle:
    async def test_dispose_shuts_down_the_mcp_child_process(self, workdir: Path) -> None:
        pid_file = workdir / "server.pid"
        runtime, runner = await start_runtime(
            workdir, server_config(workdir, FAKE_MCP_PID_FILE=str(pid_file))
        )
        session, faux = build_session(workdir, runner)
        pid = int(pid_file.read_text(encoding="utf-8"))
        try:
            # 扩展工具已经进了可执行集合，也进了提示词基线里的工具声明。
            assert "mcp__fake__add" in [tool.name for tool in session.agent.state.tools]
            baseline = session.agent.state.messages[0]
            declared = [tool.name for tool in baseline.tools_added or []]  # type: ignore[attr-defined]
            assert "mcp__fake__add" in declared
            assert pid_alive(pid)

            await session.dispose()

            assert await wait_until(lambda: not pid_alive(pid))
        finally:
            del faux
            await runtime.close()


class TestDeclarationChanges:
    async def test_list_changed_reaches_the_model_on_the_next_request(self, workdir: Path) -> None:
        """撤下的工具必须让模型知道：否则它会按旧声明调用一个已经不存在的工具。

        这条用例把两层接在一起：``list_changed`` 让注册表变化（运行时层），
        ``declare_tool_changes`` 让它变成下一条系统消息的 ``toolsRemoved``（循环层）。
        """
        runtime, runner = await start_runtime(
            workdir, server_config(workdir, FAKE_MCP_DYNAMIC_TOOLS="1")
        )
        session, faux = build_session(workdir, runner)
        try:
            faux.set_responses([faux_message("第一次回答。"), faux_message("第二次回答。")])
            await session.prompt("第一问")
            assert "mcp__fake__echo" not in _removed_tool_names(session)

            await call(tool_by_name(runner, "mcp__fake__set_tools"), {"names": ["add"]})
            assert await wait_until(lambda: "mcp__fake__echo" not in runtime.tool_names())

            await session.prompt("第二问")

            removed = _removed_tool_names(session)
            assert "mcp__fake__echo" in removed
            assert "mcp__fake__add" not in removed
        finally:
            await session.dispose()
            await runtime.close()


def _removed_tool_names(session: AgentSession) -> list[str]:
    """转录里全部系统消息撤下的工具名。"""
    names: list[str] = []
    for message in session.agent.state.messages:
        if message.role == "system":
            names.extend(ref.name for ref in (message.tools_removed or []))  # type: ignore[attr-defined]
    return names


class TestStatusShape:
    async def test_status_fields_describe_a_failed_server(self, workdir: Path) -> None:
        runtime = McpRuntime(
            [McpServerConfig(name="broken", command=str(workdir / "nope"), timeout_s=2.0)],
            cwd=str(workdir),
            agent_dir=workdir,
            settings=EAGER,
        )
        await runtime.connect()
        status = runtime.statuses()[0]
        assert isinstance(status, McpServerStatus)
        assert status.transport == "stdio"
        assert status.tools == []
        await runtime.close()


class TestDynamicEnableDisable:
    async def test_enable_and_disable_swap_the_registered_tools(self, workdir: Path) -> None:
        """HTTP 的 ``/mcp/{name}/enable`` 与 ``disable`` 走的就是这两个方法。

        刚启动时一个服务器都没连，``runner.tools()`` 为空；enable 之后工具出现，
        disable 之后又全部撤下。下一次 ``prompt`` 起模型看到的声明因此跟着变。
        """
        runtime = McpRuntime(
            (server_config(workdir),), cwd=str(workdir), agent_dir=workdir, settings=EAGER
        )
        runner = ExtensionRunner()
        await runner.load(runtime)
        try:
            names = [tool.name for tool in runner.tools() if tool.name.startswith("mcp__fake__")]
            assert names == []

            enabled = await runtime.enable("fake")
            assert enabled.state == "ready"
            names = [tool.name for tool in runner.tools()]
            assert "mcp__fake__add" in names

            disabled = await runtime.disable("fake")
            assert disabled.state == "disabled"
            names = [tool.name for tool in runner.tools() if tool.name.startswith("mcp__fake__")]
            assert names == []
        finally:
            await runtime.close()

    async def test_unknown_server_is_a_key_error(self, workdir: Path) -> None:
        runtime = McpRuntime(
            (server_config(workdir),), cwd=str(workdir), agent_dir=workdir, settings=EAGER
        )
        try:
            with pytest.raises(KeyError):
                await runtime.enable("nope")
        finally:
            await runtime.close()

    async def test_shared_runtime_survives_one_session_shutdown(self, workdir: Path) -> None:
        """服务端一个进程多个会话：一个会话结束不能关掉别人的 MCP 连接。"""
        runtime = McpRuntime(
            (server_config(workdir),),
            cwd=str(workdir),
            agent_dir=workdir,
            close_on_session_shutdown=False,
            settings=EAGER,
        )
        await runtime.connect()
        runner = ExtensionRunner()
        await runner.load(runtime)
        session, _faux = build_session(workdir, runner)
        try:
            await session.dispose()
            assert runtime.statuses()[0].state == "ready"
            assert [tool.name for tool in runner.tools()]
        finally:
            await runtime.close()


# ------------------------------------------------------- 结果截断与二进制落盘


def text_of_result(result: AgentToolResult) -> str:
    return "".join(block.text for block in result.content if isinstance(block, TextContent))


def saved_path(text: str) -> Path:
    """取出"全文：<path>"或"saved to <path>"里的绝对路径。"""
    match = re.search(r"(?:全文：|saved to)\s*(/[^\s\]]+)", text)
    assert match is not None, text[-400:]
    return Path(match.group(1))


async def test_huge_result_is_truncated_in_the_middle_and_saved(tmp_path: Path) -> None:
    """几 MB 的结果不应该整段进转录：头尾留下，全文落盘，路径写进结果。"""
    runtime, runner = await start_runtime(
        tmp_path, server_config(tmp_path, FAKE_MCP_LARGE_OUTPUT="1")
    )
    try:
        tool = tool_by_name(runner, "mcp__fake__big_output")
        result = await call(tool, {"lines": 5000, "prefix": "row"})

        assert result.is_error is False
        text = text_of_result(result)
        assert "row-00000" in text  # 开头是"这是什么"
        assert "row-04999" in text  # 结尾是"结论"
        assert "row-02500" not in text  # 中间被省略
        assert "MCP 结果已截断" in text
        assert len(text.encode("utf-8")) <= DEFAULT_MAX_BYTES + 400

        path = saved_path(text)
        assert path.is_absolute()
        assert path.parent == Path(runtime.output_store.directory)
        full = path.read_text(encoding="utf-8")
        assert "row-00000" in full and "row-02500" in full and "row-04999" in full
    finally:
        await runtime.close()


async def test_binary_resource_is_saved_instead_of_dropped(tmp_path: Path) -> None:
    """二进制内嵌资源无法内联，写盘并给出路径，而不是留一行"已省略"的占位。"""
    runtime, runner = await start_runtime(
        tmp_path, server_config(tmp_path, FAKE_MCP_LARGE_OUTPUT="1")
    )
    try:
        tool = tool_by_name(runner, "mcp__fake__binary_blob")
        result = await call(tool, {})

        text = text_of_result(result)
        assert "file:///demo/blob.bin" in text
        assert "saved to" in text
        assert "omitted" not in text
        blob = saved_path(text)
        assert blob.suffix == ".bin"
        assert blob.read_bytes() == bytes(range(256)) * 4
    finally:
        await runtime.close()


async def test_small_result_is_not_written_to_disk(tmp_path: Path) -> None:
    """没有超限的结果原样给模型，不产生文件。"""
    runtime, runner = await start_runtime(tmp_path)
    try:
        tool = tool_by_name(runner, "mcp__fake__echo")
        result = await call(tool, {"text": "短结果"})

        assert "短结果" in text_of_result(result)
        assert runtime.output_store.files() == []
    finally:
        await runtime.close()


async def test_audio_block_is_saved_with_a_path(tmp_path: Path) -> None:
    """音频块同样写盘：模型接口不收音频，但"给个路径"比"已省略"有用。"""
    runtime, runner = await start_runtime(
        tmp_path, server_config(tmp_path, FAKE_MCP_LARGE_OUTPUT="1")
    )
    try:
        result = await call(tool_by_name(runner, "mcp__fake__audio_blob"), {})

        text = text_of_result(result)
        assert "[audio audio/wav saved to" in text
        blob = saved_path(text)
        assert blob.suffix == ".bin"
        assert blob.read_bytes().startswith(b"RIFF")
    finally:
        await runtime.close()
