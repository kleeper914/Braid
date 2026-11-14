"""工具依赖的 I/O 协议：文件系统原语与命令执行。

按工具各自定一个 I/O 接口（``ReadOperations``、``WriteOperations``、
``EditOperations``、``BashOperations``、``GrepOperations``、``FindOperations``、
``LsOperations``）代价不小：它们其实是同一个对象的七个**部分视图**——
``read`` 只需要"读字节 + 检查可读"，``ls`` 只需要"列目录 + 判断是不是目录"，
接一个远端实现（SSH、容器）要填七个接口，其中五个方法重复。

这里合成两个协议：

- :class:`FileOperations`：本机文件系统的读写原语，七个文件工具共用；
- :class:`ShellOperations`：执行一条命令并流式交出输出。

**为什么工具不直接 ``open()``**：工具的行为要能在临时目录、内存 FS、远端主机之间
一致地测试与替换。工具自己 ``open`` 的那一刻，"换一个环境"就必须改
工具源码；依赖协议则只换一个对象。全部测试正是这么做的——一部分用真实临时
目录，一部分用内存实现验证"工具只用了协议里的方法"。

**为什么 ``check_access`` 不叫 ``access``**：``access`` 是 POSIX 概念（``os.access``），
而它正是本方法在本地实现里调用的东西；同名会让"协议方法"和"系统调用"在阅读时混淆。
"""

from __future__ import annotations

import asyncio
import os
import signal as signal_module
from collections.abc import Callable, Mapping, Sequence
from typing import Final, Protocol

from braid_ai.cancel import CancelToken

#: 等待子进程退出时的轮询间隔（秒）。
#:
#: 为什么是轮询：``CancelToken`` 没有监听器（见 :mod:`braid_ai.cancel`），取消是协作式的。
#: 20 次/秒的空转成本可以忽略，换来的是没有任何"回调在错误的线程里被调用"的可能。
_POLL_INTERVAL: Final[float] = 0.05

#: 每次从子进程读出的字节数。64KB 是管道缓冲的常见大小，再大也不会更快。
_READ_CHUNK: Final[int] = 64 * 1024


class FileOperations(Protocol):
    """文件系统原语。所有方法都是 async：远端实现天然是异步的，本地实现只是在
    线程池里跑阻塞调用，两者对调用方同形。"""

    async def exists(self, path: str) -> bool:
        """路径是否存在（跟随符号链接）。"""
        ...

    async def is_dir(self, path: str) -> bool:
        """是否是目录（跟随符号链接）。"""
        ...

    async def is_symlink(self, path: str) -> bool:
        """是否是符号链接。遍历时用它避免跟进目录链接造成的环。"""
        ...

    async def read_bytes(self, path: str) -> bytes:
        """读取整个文件。``FileNotFoundError`` / ``IsADirectoryError`` 照实抛。"""
        ...

    async def write_text(self, path: str, content: str) -> None:
        """以 UTF-8 写入整个文件（覆盖）。父目录必须已存在。"""
        ...

    async def write_bytes(self, path: str, data: bytes) -> None:
        """按调用方给定的字节覆盖整个文件，不做编码与换行转换。"""
        ...

    async def mkdir(self, path: str) -> None:
        """递归创建目录；已存在视为成功。"""
        ...

    async def readdir(self, path: str) -> list[str]:
        """列出一级子项名字（不含 ``.``/``..``），顺序不保证。"""
        ...

    async def check_access(self, path: str, *, write: bool = False) -> None:
        """检查可读（或可读写）。不可访问时抛 ``OSError``，消息带 errno 名称。"""
        ...


class LocalFileOperations:
    """本机实现。阻塞调用放线程池，避免一次大文件读把事件循环按停。"""

    __slots__ = ()

    async def exists(self, path: str) -> bool:
        return await asyncio.to_thread(os.path.exists, path)

    async def is_dir(self, path: str) -> bool:
        return await asyncio.to_thread(os.path.isdir, path)

    async def is_symlink(self, path: str) -> bool:
        return await asyncio.to_thread(os.path.islink, path)

    async def read_bytes(self, path: str) -> bytes:
        return await asyncio.to_thread(_read_bytes, path)

    async def write_text(self, path: str, content: str) -> None:
        await asyncio.to_thread(_write_text, path, content)

    async def write_bytes(self, path: str, data: bytes) -> None:
        await asyncio.to_thread(_write_bytes, path, data)

    async def mkdir(self, path: str) -> None:
        await asyncio.to_thread(os.makedirs, path, exist_ok=True)

    async def readdir(self, path: str) -> list[str]:
        return await asyncio.to_thread(lambda: list(os.listdir(path)))

    async def check_access(self, path: str, *, write: bool = False) -> None:
        mode = os.R_OK | os.W_OK if write else os.R_OK
        await asyncio.to_thread(_check_access, path, mode)

    def __repr__(self) -> str:
        return "LocalFileOperations()"


def _read_bytes(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


def _write_text(path: str, content: str) -> None:
    # newline="" 保留内容里原有的换行符：做一次平台转换会把 CRLF 改回 LF（或者反过来）。
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(content)


def _write_bytes(path: str, data: bytes) -> None:
    # edit 已经完成编码、BOM 与换行还原；二进制写不再引入任何平台转换。
    with open(path, "wb") as handle:
        handle.write(data)


def _check_access(path: str, mode: int) -> None:
    if not os.access(path, mode):
        kind = "读写" if mode & os.W_OK else "读"
        raise PermissionError(f"{path} 不可{kind}")


class OperationAborted(RuntimeError):
    """操作因取消而终止。

    工具的取消出口只有这一个：Agent 循环会在执行阶段捕获异常并翻成 ``is_error``
    结果（取消时抛取消错误，由 Agent 转成错误结果）。工具自己吞掉
    取消会让循环以为"做完了"，于是带着一份不完整的结果继续下一回合。
    """


class CommandTimedOut(RuntimeError):
    """命令超时。携带超时秒数，供工具拼出 ``Command timed out after N seconds``。"""

    def __init__(self, seconds: float) -> None:
        super().__init__(f"timeout:{seconds:g}")
        self.seconds = seconds


def ensure_not_cancelled(signal: CancelToken | None) -> None:
    """在 I/O 前后检查取消标志。工具不必在每个 ``await`` 上都检查，但每个阶段之间必须。"""
    if signal is not None and signal.cancelled:
        raise OperationAborted("Operation aborted")


class ShellOperations(Protocol):
    """命令执行。返回退出码；取消/超时用 :class:`OperationAborted` /
    :class:`CommandTimedOut` 表达，其余失败照实抛 ``OSError``。"""

    async def exec(
        self,
        command: str,
        cwd: str,
        *,
        on_data: Callable[[bytes], None],
        timeout: float | None,
        signal: CancelToken | None,
        env: Mapping[str, str] | None,
    ) -> int:
        """执行 ``command``，把 stdout/stderr 的字节块交给 ``on_data``。

        ``timeout`` 单位是秒，``None`` 表示不设超时。实现必须保证**超时与取消时杀掉
        整个进程组**：只杀 shell 会让它启动的后台进程继续持有管道，调用方读不到 EOF。
        """
        ...


class LocalShellOperations:
    """用 ``bash -c`` 在本机执行。``start_new_session=True`` 让命令成为新进程组的组长，
    这样"杀一组"等价于"杀 shell 和它启动的全部子进程"。

    ``prefix`` 是插在 ``bash`` 之前的 argv（例如 ``sandbox-exec -p <profile>``）。
    沙箱不需要另写一个 ``exec`` 实现：进程创建、输出泵、超时与取消杀组的逻辑只该
    有一份，边界只是命令前面多的几个参数。
    """

    __slots__ = ("_prefix", "_shell")

    def __init__(self, shell: str = "bash", prefix: Sequence[str] = ()) -> None:
        self._shell = shell
        self._prefix = tuple(prefix)

    async def exec(
        self,
        command: str,
        cwd: str,
        *,
        on_data: Callable[[bytes], None],
        timeout: float | None,
        signal: CancelToken | None,
        env: Mapping[str, str] | None,
    ) -> int:
        if not os.path.isdir(cwd):
            raise FileNotFoundError(f"Working directory does not exist: {cwd}")
        process = await asyncio.create_subprocess_exec(
            *self._prefix,
            self._shell,
            "-c",
            command,
            cwd=cwd,
            env=dict(env) if env is not None else None,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        pumps = [
            asyncio.create_task(_pump(process.stdout, on_data)),
            asyncio.create_task(_pump(process.stderr, on_data)),
        ]
        timed_out: float | None = None
        loop = asyncio.get_running_loop()
        started = loop.time()
        while process.returncode is None:
            if signal is not None and signal.cancelled:
                _kill_process_group(process.pid)
                break
            if timeout is not None and loop.time() - started >= timeout:
                timed_out = timeout
                _kill_process_group(process.pid)
                break
            await asyncio.sleep(_POLL_INTERVAL)
        await process.wait()
        await asyncio.gather(*pumps)
        if timed_out is not None:
            raise CommandTimedOut(timed_out)
        if signal is not None and signal.cancelled:
            raise OperationAborted("Command aborted")
        code = process.returncode if process.returncode is not None else 1
        # 被信号杀死的进程没有退出码；按 shell 惯例报 128 + 信号编号。
        return code if code >= 0 else 128 + abs(code)

    def __repr__(self) -> str:
        prefix = f", prefix={len(self._prefix)} argv" if self._prefix else ""
        return f"LocalShellOperations(shell={self._shell!r}{prefix})"


async def _pump(stream: asyncio.StreamReader | None, on_data: Callable[[bytes], None]) -> None:
    if stream is None:
        return
    while True:
        chunk = await stream.read(_READ_CHUNK)
        if not chunk:
            return
        on_data(chunk)


def _kill_process_group(pid: int) -> None:
    """杀掉以 ``pid`` 为组长的整个进程组。

    ``ProcessLookupError`` 是正常竞态（进程在我们动手前刚好退出），不是错误。
    """
    try:
        os.killpg(os.getpgid(pid), signal_module.SIGKILL)
    except ProcessLookupError:
        return


__all__ = [
    "CommandTimedOut",
    "FileOperations",
    "LocalFileOperations",
    "LocalShellOperations",
    "OperationAborted",
    "ShellOperations",
    "ensure_not_cancelled",
]
