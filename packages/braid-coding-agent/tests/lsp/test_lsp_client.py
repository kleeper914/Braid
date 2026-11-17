"""LSP 客户端与管理器：对着一个真的语言服务器进程验证协议行为。

这些用例锁住四件事：

1. **文档同步**：``didOpen`` 一次、内容变化时 ``didChange``、内容没变时不重发；
2. **诊断匹配**：只接受"序号在本次请求之后、版本不低于刚发的版本"的推送；
3. **服务器请求**：对面发来的 ``client/registerCapability`` 要回 null，否则假服务器
   不会推送诊断（见 ``fixtures/lsp/server.py``）；
4. **失败处理**：超时抛 ``LspTimeout`` 并把客户端丢弃，进程崩溃抛出带名字的错误。
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from lsp_files import fake_server_settings, write

from braid_coding_agent.lsp import (
    LspManager,
    LspServerGone,
    LspServerSettings,
    LspTimeout,
    create_lsp_tool,
)
from braid_coding_agent.lsp.client import LspClient


async def test_diagnostics_come_back_with_positions_and_severities(manager: LspManager) -> None:
    target = write(Path(manager.cwd) / "sample.py", "x = 1\nBROKEN line\nwarn_me here\n")
    items = await manager.diagnostics(str(target))
    assert [(item.severity, item.line, item.code) for item in items] == [
        ("error", 2, "fake-broken"),
        ("warning", 3, None),
    ]
    assert items[0].message == "BROKEN token on line 2"


async def test_editing_a_file_resends_the_document_and_drops_old_diagnostics(
    workdir: Path,
) -> None:
    """改内容之后必须重发 didChange，并且只认新版本的推送。"""
    settings = fake_server_settings()
    target = write(workdir / "sample.py", "BROKEN\n")
    client = LspClient(settings.servers[0], root=str(workdir))
    await client.start()
    try:
        first = await client.diagnostics(str(target), target.read_text(encoding="utf-8"))
        assert [item.line for item in first] == [1]

        target.write_text("def ok() -> int:\n    return 1\n", encoding="utf-8")
        second = await client.diagnostics(str(target), target.read_text(encoding="utf-8"))
        assert second == ()
        # 再次问同一个内容：走缓存，不再等待新推送。
        third = await asyncio.wait_for(
            client.diagnostics(str(target), target.read_text(encoding="utf-8")), timeout=1.0
        )
        assert third == ()
    finally:
        await client.close()


async def test_repeating_the_same_query_reads_the_cache_instead_of_waiting(
    workdir: Path,
) -> None:
    """内容没变时不重发 didChange；否则第二次调用必然等到超时。"""
    settings = fake_server_settings(timeout_seconds=3.0)
    target = write(workdir / "sample.py", "warn_me\n")
    client = LspClient(settings.servers[0], root=str(workdir))
    await client.start()
    try:
        text = target.read_text(encoding="utf-8")
        first = await client.diagnostics(str(target), text)
        second = await asyncio.wait_for(client.diagnostics(str(target), text), timeout=1.0)
        assert first == second
        assert len(first) == 1
    finally:
        await client.close()


async def test_definition_and_references_use_one_based_positions(manager: LspManager) -> None:
    target = write(
        Path(manager.cwd) / "sample.py",
        "def greet(name):\n    return name\n\nresult = greet('x')\n",
    )
    definitions = await manager.definition(str(target), 1, 5)
    assert [(item.line, item.column) for item in definitions] == [(1, 5)]

    references = await manager.references(str(target), 1, 5)
    assert [(item.line, item.column) for item in references] == [(1, 5), (4, 10)]


async def test_document_symbols_keep_the_nesting(manager: LspManager) -> None:
    target = write(
        Path(manager.cwd) / "sample.py",
        "class Greeter:\n    def hello(self):\n        return 1\n\ndef top():\n    return 2\n",
    )
    symbols = await manager.document_symbols(str(target))
    assert [(symbol.kind, symbol.name, symbol.line) for symbol in symbols] == [
        ("class", "Greeter", 1),
        ("function", "top", 5),
    ]
    assert [(child.kind, child.name) for child in symbols[0].children] == [("function", "hello")]


async def test_workspace_symbols_report_the_file_they_live_in(manager: LspManager) -> None:
    target = write(Path(manager.cwd) / "sample.py", "def unique_marker():\n    return 1\n")
    await manager.document_symbols(str(target))
    found = await manager.workspace_symbols("unique_marker")
    assert [(item.name, item.path, item.line) for item in found] == [
        ("unique_marker", str(target), 1)
    ]


async def test_a_silent_server_times_out_and_is_discarded(workdir: Path) -> None:
    settings = fake_server_settings(timeout_seconds=0.5, env={"FAKE_LSP_NO_DIAGNOSTICS": "1"})
    manager = LspManager(settings, cwd=str(workdir))
    target = write(workdir / "sample.py", "x = 1\n")
    try:
        with pytest.raises(LspTimeout) as error:
            await manager.diagnostics(str(target))
        assert error.value.method == "textDocument/publishDiagnostics"
        # 客户端被丢弃：下一次调用重新 spawn，而不是复用一个卡住的进程。
        with pytest.raises(LspTimeout):
            await manager.diagnostics(str(target))
    finally:
        await manager.close()


async def test_a_crashing_server_is_reported_instead_of_waiting_for_the_timeout(
    workdir: Path,
) -> None:
    settings = fake_server_settings(timeout_seconds=30.0, env={"FAKE_LSP_EXIT_ON_INIT": "1"})
    manager = LspManager(settings, cwd=str(workdir))
    target = write(workdir / "sample.py", "x = 1\n")
    try:
        with pytest.raises(LspServerGone) as error:
            await asyncio.wait_for(manager.diagnostics(str(target)), timeout=10.0)
        assert "fake" in str(error.value)
    finally:
        await manager.close()


async def test_missing_executable_names_the_config_key() -> None:
    client = LspClient(
        LspServerSettings(
            name="missing",
            command=("/nonexistent/braid-lsp-server", "--stdio"),
            extensions=(".py",),
            language_id="python",
        ),
        root=os.getcwd(),
    )
    with pytest.raises(LspServerGone) as error:
        await client.start()
    assert "[lsp.missing].command" in str(error.value)


async def test_tool_accepts_paths_relative_to_the_session_cwd(manager: LspManager) -> None:
    """模型几乎总是给相对路径；按会话 cwd 解析，不能落到进程的当前目录上。"""
    write(Path(manager.cwd) / "relative.py", "BROKEN\n")
    tool = create_lsp_tool(manager, cwd=manager.cwd)
    result = await tool.execute(
        "call_1", {"action": "diagnostics", "path": "relative.py"}, None, _ignore
    )
    assert result.is_error is False, result.content[0].text  # type: ignore[union-attr]
    assert "relative.py:1:1 error" in result.content[0].text  # type: ignore[union-attr]


async def test_tool_reports_actionable_errors_for_unrouted_files(manager: LspManager) -> None:
    tool = create_lsp_tool(manager, cwd=manager.cwd)
    target = write(Path(manager.cwd) / "notes.txt", "hello\n")
    result = await tool.execute(
        "call_1", {"action": "diagnostics", "path": str(target)}, None, _ignore
    )
    assert result.is_error is True
    assert "没有语言服务器处理 .txt" in result.content[0].text  # type: ignore[union-attr]


async def test_tool_filters_by_severity_and_caps_the_list(manager: LspManager) -> None:
    tool = create_lsp_tool(manager, cwd=manager.cwd)
    lines = "\n".join(f"BROKEN {index}" for index in range(5)) + "\nwarn_me\n"
    target = write(Path(manager.cwd) / "many.py", lines)
    result = await tool.execute(
        "call_1",
        {"action": "diagnostics", "path": str(target), "severity": "error", "limit": 2},
        None,
        _ignore,
    )
    text = result.content[0].text  # type: ignore[union-attr]
    assert "5 shown of 6 (5 error, 1 warning)" in text
    assert text.count("error: BROKEN token") == 2
    assert "3 more" in text


async def _ignore(_result: object) -> None:
    return None
