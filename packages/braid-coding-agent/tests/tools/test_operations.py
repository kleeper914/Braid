"""``FileOperations`` 的抽象是否真的成立：换一个内存实现，七个工具照样工作。

这个测试的价值不在于"又跑了一遍 read"，而在于**证明工具没有绕过协议**：
内存实现里没有任何文件系统调用，如果某个工具偷偷 ``open()``，这里的断言会失败
（文件不在磁盘上，读不到内容）。这也是远端执行（SSH/容器）能复用的前提。
"""

from __future__ import annotations

import posixpath
from collections.abc import Awaitable, Callable

import pytest

from braid_agent.tools import AgentToolResult
from braid_coding_agent.tools import (
    create_edit_tool,
    create_find_tool,
    create_grep_tool,
    create_ls_tool,
    create_read_tool,
    create_write_tool,
)

Call = Callable[..., Awaitable[AgentToolResult]]


class MemoryFileOperations:
    """纯内存文件系统。只实现协议声明的方法。"""

    def __init__(self, files: dict[str, str] | None = None, dirs: set[str] | None = None) -> None:
        self.files: dict[str, bytes] = {
            path: content.encode("utf-8") for path, content in (files or {}).items()
        }
        self.dirs: set[str] = {"/"} | set(dirs or ())

    async def exists(self, path: str) -> bool:
        return path in self.files or path in self.dirs

    async def is_dir(self, path: str) -> bool:
        return path in self.dirs

    async def is_symlink(self, path: str) -> bool:
        return False

    async def read_bytes(self, path: str) -> bytes:
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    async def write_text(self, path: str, content: str) -> None:
        self.files[path] = content.encode("utf-8")

    async def write_bytes(self, path: str, data: bytes) -> None:
        self.files[path] = data

    async def mkdir(self, path: str) -> None:
        current = path
        while current not in ("", "/"):
            self.dirs.add(current)
            current = posixpath.dirname(current)

    async def readdir(self, path: str) -> list[str]:
        if path not in self.dirs:
            raise NotADirectoryError(path)
        prefix = path.rstrip("/") + "/"
        names: set[str] = set()
        for known in (*self.files, *self.dirs):
            if known.startswith(prefix):
                names.add(known[len(prefix) :].split("/")[0])
        return sorted(names)

    async def check_access(self, path: str, *, write: bool = False) -> None:
        if path not in self.files:
            raise PermissionError(path)


@pytest.fixture
def memory_ops() -> MemoryFileOperations:
    return MemoryFileOperations(
        files={
            "/ws/notes.txt": "TODO: 写文档\n第二行\n",
            "/ws/src/app.py": "LIMIT = 2000\n",
        },
        dirs={"/ws", "/ws/src"},
    )


async def test_read_works_against_an_in_memory_filesystem(
    memory_ops: MemoryFileOperations, call: Call
) -> None:
    tool = create_read_tool("/ws", operations=memory_ops)

    result = await call(tool, path="notes.txt")

    assert "".join(block.text for block in result.content) == "TODO: 写文档\n第二行\n"


async def test_write_and_edit_work_against_an_in_memory_filesystem(
    memory_ops: MemoryFileOperations, call: Call
) -> None:
    write = create_write_tool("/ws", operations=memory_ops)
    edit = create_edit_tool("/ws", operations=memory_ops)

    await call(write, path="new/dir/a.txt", content="alpha\n")
    assert memory_ops.files["/ws/new/dir/a.txt"] == b"alpha\n"

    await call(edit, path="notes.txt", edits=[{"oldText": "TODO", "newText": "DONE"}])
    assert memory_ops.files["/ws/notes.txt"] == "DONE: 写文档\n第二行\n".encode()


async def test_edit_preserves_non_utf8_bytes_through_the_protocol(
    memory_ops: MemoryFileOperations, call: Call
) -> None:
    """内存实现只搬字节：按 GBK 编辑的文件写回仍是 GBK。"""
    memory_ops.files["/ws/gbk.txt"] = "状态：待办\n".encode("gbk")
    edit = create_edit_tool("/ws", operations=memory_ops)

    result = await call(
        edit,
        path="gbk.txt",
        encoding="gbk",
        edits=[{"oldText": "待办", "newText": "完成"}],
    )

    assert result.details is not None
    assert result.details["encoding"] == "gbk"
    assert memory_ops.files["/ws/gbk.txt"] == "状态：完成\n".encode("gbk")


async def test_search_tools_walk_the_in_memory_tree(
    memory_ops: MemoryFileOperations, call: Call
) -> None:
    grep = create_grep_tool("/ws", operations=memory_ops)
    find = create_find_tool("/ws", operations=memory_ops)
    ls = create_ls_tool("/ws", operations=memory_ops)

    assert "".join(b.text for b in (await call(grep, pattern="LIMIT")).content) == (
        "src/app.py:1: LIMIT = 2000"
    )
    assert "".join(b.text for b in (await call(find, pattern="*.py")).content) == "src/app.py"
    assert "".join(b.text for b in (await call(ls)).content).splitlines() == [
        "notes.txt",
        "src/",
    ]


async def test_grep_skips_binary_looking_content(memory_ops: MemoryFileOperations) -> None:
    memory_ops.files["/ws/blob.bin"] = b"LIMIT\x00\x00"
    grep = create_grep_tool("/ws", operations=memory_ops)

    result = await grep.execute("call", {"pattern": "LIMIT"}, None, _ignore)

    assert "".join(block.text for block in result.content) == "src/app.py:1: LIMIT = 2000"


async def _ignore(_result: AgentToolResult) -> None:
    return None
