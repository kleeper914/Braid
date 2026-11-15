"""跑 git 子命令：argv 直传、环境隔离、可超时、可取消。

## 为什么不用 shell

命令里的路径可能带空格、中文或前缀 ``-``。走 ``bash -c`` 就要自己拼引号，而拼引号
的错误只有在某个用户目录名叫 ``a b`` 时才暴露。这里一律 argv 直传：调用方给什么，
``execve`` 收到什么。

## 为什么要隔离环境

检查点用的是**影子仓库**：``GIT_DIR`` 指向会话目录，``GIT_WORK_TREE`` 指向工作目录。
如果不显式设置，git 会沿着 ``cwd`` 往上找到用户自己的仓库，快照就会写进他的 ``.git``
里——那是不可接受的副作用。另外三项也要固定：

- ``GIT_TERMINAL_PROMPT=0``：需要凭据时立刻失败，不要卡在一个没有终端的提示上；
- ``LC_ALL=C``：错误文本与 porcelain 输出不随用户语言变化；
- ``GIT_PAGER=cat``：不给一个不存在的终端分页。

行尾转换由影子仓库自己的 ``core.autocrlf = false`` 关掉（见 :meth:`Git.init`）。
跟随用户的全局设置会让一次撤销把 LF 文件写回 CRLF，整篇文件的 diff 都会变脏。

## 超时与取消

git 平常几十毫秒返回，但仓库很大、磁盘很慢、或者用户机器上有个卡住的 ``fsmonitor``
时，一条命令可以挂很久。所有调用都带超时；取消走 ``CancelToken`` 轮询，与
:class:`~braid_coding_agent.tools.operations.LocalShellOperations` 同一套做法——
杀进程组，不留下拿着管道的孤儿进程。
"""

from __future__ import annotations

import asyncio
import os
import signal as signal_module
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final

from braid_ai.cancel import CancelToken
from braid_coding_agent.tools.operations import OperationAborted

#: 等待子进程时的轮询间隔（秒）。20 次/秒的空转成本可以忽略。
_POLL: Final[float] = 0.05

#: 单条 git 命令的默认超时（秒）。大仓库上 ``add -A`` 也就几秒。
DEFAULT_TIMEOUT_SECONDS: Final[float] = 30.0

#: 影子仓库的固定配置。走 ``GIT_CONFIG_*`` 环境变量注入，不落盘也不需要额外进程。
SHADOW_CONFIG: Final[Mapping[str, str]] = MappingProxyType(
    {
        "core.bare": "false",
        "core.autocrlf": "false",
        "core.safecrlf": "false",
        "core.fsmonitor": "false",
        "core.quotePath": "false",
        "gc.auto": "0",
    }
)


class GitError(RuntimeError):
    """git 命令返回非零退出码。``command`` 与 ``stderr`` 都在消息里，便于定位。"""

    def __init__(self, command: str, returncode: int, stderr: str) -> None:
        detail = stderr.strip() or "(没有错误输出)"
        super().__init__(f"git {command} 失败（退出码 {returncode}）：{detail}")
        self.command = command
        self.returncode = returncode
        self.stderr = stderr


class GitUnavailableError(GitError):
    """找不到 git 可执行文件。调用方据此关闭检查点并明确告知用户。"""

    def __init__(self, executable: str) -> None:
        RuntimeError.__init__(
            self,
            f"找不到 git 可执行文件 {executable!r}；检查点需要 git，"
            "安装 git 后重试，或用 --no-checkpoint 关闭检查点",
        )
        self.command = executable
        self.returncode = 127
        self.stderr = ""


class GitTimeout(GitError):
    """命令超过时限，已被杀掉。"""

    def __init__(self, command: str, timeout: float) -> None:
        RuntimeError.__init__(self, f"git {command} 超时（超过 {timeout:g} 秒），已终止")
        self.command = command
        self.returncode = -signal_module.SIGKILL
        self.stderr = ""


@dataclass(slots=True, frozen=True)
class GitResult:
    """一条命令的完整结果。``stdout`` 保持字节，路径解析由调用方决定解码方式。"""

    argv: tuple[str, ...]
    returncode: int
    stdout: bytes
    stderr: bytes

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    @property
    def content(self) -> bytes:
        return self.stdout

    @property
    def text(self) -> str:
        return self.stdout.decode("utf-8", errors="replace")

    @property
    def error_text(self) -> str:
        return self.stderr.decode("utf-8", errors="replace")


class Git:
    """在一组固定的 ``GIT_DIR`` / ``GIT_WORK_TREE`` 上跑命令。

    :param cwd: 子进程的工作目录。相对路径都相对它解释。
    :param git_dir: ``GIT_DIR``。``None`` 表示"用用户自己的仓库"，供
        :class:`~braid_coding_agent.checkpoint.workspace.GitWorkspace` 使用。
    :param work_tree: ``GIT_WORK_TREE``。影子仓库必须显式给出。
    :param executable: git 可执行文件，测试可以指向一个不存在的路径。
    :param config: 每条命令都生效的配置项。用 ``GIT_CONFIG_*`` 环境变量传，不写进
        仓库、也不多一次 ``git config`` 进程。
    """

    def __init__(
        self,
        *,
        cwd: str,
        git_dir: str | None = None,
        work_tree: str | None = None,
        executable: str = "git",
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        config: Mapping[str, str] | None = None,
    ) -> None:
        self._cwd = os.path.abspath(cwd)
        self._git_dir = os.path.abspath(git_dir) if git_dir is not None else None
        self._work_tree = os.path.abspath(work_tree) if work_tree is not None else None
        self._executable = executable
        self._timeout = timeout
        self._config = dict(config) if config is not None else {}

    # ---------------------------------------------------------------- 只读面

    @property
    def cwd(self) -> str:
        return self._cwd

    @property
    def git_dir(self) -> str | None:
        return self._git_dir

    @property
    def work_tree(self) -> str | None:
        return self._work_tree

    # ------------------------------------------------------------------ 生命周期

    async def init(self, *, exclude: Sequence[str] = ()) -> None:
        """建好影子仓库并写排除表。可重复调用。

        :param exclude: 追加到 ``info/exclude`` 的模式。``.git/`` 总是写入：
            工作树里那个目录属于用户的项目仓库，不是快照对象。
        """
        assert self._git_dir is not None
        assert self._work_tree is not None
        os.makedirs(self._git_dir, exist_ok=True)
        if not (Path(self._git_dir) / "HEAD").exists():
            await self.out("init", "-q")
        await self._ensure_config()
        info = Path(self._git_dir) / "info"
        info.mkdir(parents=True, exist_ok=True)
        patterns = [".git/", *exclude]
        (info / "exclude").write_text("\n".join(patterns) + "\n", encoding="utf-8")

    async def _ensure_config(self) -> None:
        """确认固定配置真的生效，没生效就逐条写进仓库。

        ``GIT_CONFIG_*`` 是 git 2.31 起的特性。更老的 git 会**静默忽略**这几个变量，
        而它们当中 ``core.autocrlf`` 直接决定撤销会不会写坏行尾。所以这里查一次：
        生效就一次进程都不多花，不生效才退回六次 ``git config``。
        """
        if not self._config:
            return
        current = await self.run("config", "--get", "core.autocrlf")
        if current.ok and current.text.strip() == self._config["core.autocrlf"]:
            return
        for key, value in self._config.items():
            await self.out("config", key, value)

    # -------------------------------------------------------------------- 执行

    async def run(
        self,
        *args: str,
        stdin: bytes | None = None,
        timeout: float | None = None,
        signal: CancelToken | None = None,
    ) -> GitResult:
        """跑一条命令，**不**检查退出码。超时与取消都抛异常。"""
        argv = (self._executable, *args)
        limit = self._timeout if timeout is None else timeout
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=self._cwd,
                env=self._env(),
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except FileNotFoundError as error:
            raise GitUnavailableError(self._executable) from error
        assert process.stdout is not None
        assert process.stderr is not None
        communicate = asyncio.create_task(process.communicate(stdin))
        loop = asyncio.get_running_loop()
        started = loop.time()
        timed_out = False
        cancelled = False
        while not communicate.done():
            if signal is not None and signal.cancelled:
                cancelled = True
                _kill_process_group(process.pid)
                break
            if loop.time() - started >= limit:
                timed_out = True
                _kill_process_group(process.pid)
                break
            await asyncio.sleep(_POLL)
        stdout, stderr = await communicate
        command = " ".join(args)
        if cancelled:
            raise OperationAborted(f"git {command} 已取消")
        if timed_out:
            raise GitTimeout(command, limit)
        return GitResult(
            argv=argv,
            returncode=process.returncode if process.returncode is not None else 1,
            stdout=stdout,
            stderr=stderr,
        )

    async def out(
        self,
        *args: str,
        stdin: bytes | None = None,
        timeout: float | None = None,
        signal: CancelToken | None = None,
    ) -> str:
        """跑一条命令，要求退出码为 0，返回去掉首尾空白的 stdout。"""
        result = await self.run(*args, stdin=stdin, timeout=timeout, signal=signal)
        if not result.ok:
            raise GitError(" ".join(args), result.returncode, result.error_text or result.text)
        return result.text.strip()

    # -------------------------------------------------------------------- 环境

    def _env(self) -> dict[str, str]:
        """子进程环境：只加 git 需要的几项，其余继承（``HOME`` 影响全局配置）。"""
        env = dict(os.environ)
        if self._git_dir is not None:
            env["GIT_DIR"] = self._git_dir
        if self._work_tree is not None:
            env["GIT_WORK_TREE"] = self._work_tree
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GIT_PAGER"] = "cat"
        env["GIT_OPTIONAL_LOCKS"] = "0"
        env["LC_ALL"] = "C"
        if self._config:
            env["GIT_CONFIG_COUNT"] = str(len(self._config))
            for index, (key, value) in enumerate(self._config.items()):
                env[f"GIT_CONFIG_KEY_{index}"] = key
                env[f"GIT_CONFIG_VALUE_{index}"] = value
        return env


def _kill_process_group(pid: int) -> None:
    """杀掉以 ``pid`` 为组长的进程组。进程已退出是正常竞态。"""
    try:
        os.killpg(os.getpgid(pid), signal_module.SIGKILL)
    except ProcessLookupError:
        return


__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "SHADOW_CONFIG",
    "Git",
    "GitError",
    "GitResult",
    "GitTimeout",
    "GitUnavailableError",
]
