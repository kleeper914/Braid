"""按文件路径串行化修改操作。

对应上游 ``core/tools/file-mutation-queue.ts``。存在的理由只有一条：**读—改—写**不是
原子操作。两个 ``edit`` 同时作用在同一个文件上时，后写的那个会基于"自己读到的旧内容"
覆盖前一个的结果，前一个修改无声消失——而模型与用户都以为两次都成功了。

## 三处设计选择

1. **键是 ``realpath``**。``a/../b``、``./b`` 与指向 ``b`` 的符号链接必须命中同一把锁，
   否则绕过同步只需换一种写法。文件还不存在时（新建）退回 ``abspath``：``realpath``
   对不存在的路径仍然会规范化到父目录的真实路径，因此两个"新建同一路径"的调用
   依然同键。
2. **不同路径永不互相阻塞**。锁表按路径分片，``grep`` 之类的读操作完全不进这张表。
3. **锁在没人用时被移除**。否则一次遍历几十万个文件的会话会把锁表留成内存泄漏；
   计数在 ``finally`` 里减，保证异常路径也会释放。
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from typing import Final

type _Operation[T] = Callable[[], Awaitable[T]]


class _Entry:
    """一条路径上的锁与使用者计数。计数只在事件循环线程里读写。"""

    __slots__ = ("lock", "users")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.users = 0


class FileMutationQueue:
    """按绝对路径互斥。同一个实例必须在同一事件循环里使用（``asyncio.Lock`` 的要求）。"""

    __slots__ = ("_entries", "_guard")

    def __init__(self) -> None:
        self._entries: dict[str, _Entry] = {}
        self._guard = asyncio.Lock()

    async def run[T](self, file_path: str, operation: _Operation[T]) -> T:
        """在 ``file_path`` 的锁内执行 ``operation``，返回它的结果。"""
        key = mutation_key(file_path)
        async with self._guard:
            entry = self._entries.get(key)
            if entry is None:
                entry = _Entry()
                self._entries[key] = entry
            entry.users += 1
        try:
            async with entry.lock:
                return await operation()
        finally:
            async with self._guard:
                entry.users -= 1
                if entry.users == 0 and self._entries.get(key) is entry:
                    del self._entries[key]

    def locked_paths(self) -> int:
        """当前登记的路径数。测试用它确认锁表不会无限增长。"""
        return len(self._entries)


def mutation_key(file_path: str) -> str:
    """锁键：真实路径（解析符号链接）；解析失败时退回绝对路径。"""
    absolute = os.path.abspath(file_path)
    return os.path.realpath(absolute)


#: 进程级默认队列。工具在构造时默认用它，测试可以传入自己的实例以获得隔离。
DEFAULT_MUTATION_QUEUE: Final[FileMutationQueue] = FileMutationQueue()


async def with_file_mutation_queue[T](file_path: str, operation: _Operation[T]) -> T:
    """在默认队列上执行一次修改操作。"""
    return await DEFAULT_MUTATION_QUEUE.run(file_path, operation)


__all__ = [
    "DEFAULT_MUTATION_QUEUE",
    "FileMutationQueue",
    "mutation_key",
    "with_file_mutation_queue",
]
