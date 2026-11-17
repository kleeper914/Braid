"""LSP 测试的共享夹具。

``fixtures/lsp/server.py`` 是一个真的 LSP 服务器（真的 stdio 分帧、真的 JSON-RPC），
按文档内容产出诊断与符号。测试不替换客户端里的任何东西：spawn、握手、文档同步、
诊断等待、超时与重启都走生产代码路径。

客户端用 ``sys.executable`` 启动这个服务器，因此不依赖本机装了哪门语言的语言服务器。
真实 pyright 的用例单独放在 ``test_pyright_server.py``，二进制不在时跳过。
"""

from __future__ import annotations

import sys
import tempfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest

from braid_coding_agent.lsp import LspManager

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from lsp_files import fake_server_settings  # noqa: E402


@pytest.fixture
def workdir() -> Iterator[Path]:
    """一个空的可写目录，测试结束时删除。"""
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


@pytest.fixture
async def manager(workdir: Path) -> AsyncIterator[LspManager]:
    """一个已装配的 LSP 管理器；用例结束时关掉所有子进程。"""
    created = LspManager(fake_server_settings(), cwd=str(workdir))
    try:
        yield created
    finally:
        await created.close()
