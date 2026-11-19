"""``tests/serve`` 的共享装置：一个跑 faux 脚本的 HTTP 服务。

模块级作用域：每个测试模块起一次服务、跑完停掉。faux 是确定性的，多个用例共用
一个进程不会互相干扰——会话按用例各自创建。
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from _serve_process import HELLO, ServeProcess


@pytest.fixture(scope="module")
def server() -> Iterator[ServeProcess]:
    process = ServeProcess(
        "--port",
        "0",
        "--model",
        "faux/faux-1",
        "--script",
        str(HELLO),
        "--no-session",
        "--no-mcp",
        "--no-context-files",
    )
    try:
        yield process
    finally:
        assert process.stop() == 143
