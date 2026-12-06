"""``bash``：在本机执行一条命令，把 stdout 与 stderr 合成一段输出。

这个工具是整套工具里唯一能产生**任意副作用**的一个，
所以它的边界条件比其他六个都多：

1. **stdout 与 stderr 合并**。模型不关心一段报错走的是哪个文件描述符，分两段发给它
   反而要它自己拼时间顺序。合并后按到达顺序排列——这也是人看终端时的顺序。
2. **超时与取消都要杀进程组**。只 ``kill`` shell 不够：``bash -c 'sleep 100 &'`` 的
   后台进程会继续持有管道，读端等不到 EOF，工具就永远不返回。
3. **非 0 退出码是错误结果，但输出必须完整保留**。模型需要看到命令打印了什么才能
   判断为什么失败；``is_error=True`` 只影响下一回合的措辞，不影响内容。
4. **截断保留尾部**。命令输出"结尾最重要"：最后的报错、最后的统计。完整输出落盘，
   结果里给出路径，模型可以接着 ``read`` 或 ``grep`` 它。文件放在调用方给的
   :class:`ToolOutputStore` 里，目录与保留期由会话决定。

超时单位是**秒**。不给参数时用 :data:`DEFAULT_TIMEOUT_SECONDS`（120 秒），上限是
:data:`MAX_TIMEOUT_SECONDS`（600 秒）：一条编译命令跑几分钟是正常的，但"永远等下去"
不是——模型看不到终端的计时器，只能靠结果里的那句话知道自己等在哪一步。
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from braid_agent.tools import AgentTool, AgentToolResult, ToolUpdateSink, resolve_tool_timeout
from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue, TextContent
from braid_coding_agent.sandbox.proxy import NetworkDenial
from braid_coding_agent.tools.args import optional_number_arg, optional_string_arg, string_arg
from braid_coding_agent.tools.operations import (
    CommandTimedOut,
    LocalShellOperations,
    OperationAborted,
    ShellOperations,
)
from braid_coding_agent.tools.output_accumulator import OutputAccumulator, OutputSnapshot
from braid_coding_agent.tools.output_store import ToolOutputStore
from braid_coding_agent.tools.truncate import DEFAULT_MAX_BYTES, DEFAULT_MAX_LINES, format_size

if TYPE_CHECKING:
    # 运行时不导入：``sandbox.operations`` 依赖 ``tools.operations``，导入会成环。
    from braid_coding_agent.sandbox.operations import SandboxOperations

BASH_UPDATE_THROTTLE_MS = 100

#: 模型没给 ``timeout`` 时的执行上限（秒）。
DEFAULT_TIMEOUT_SECONDS = 120.0

#: ``timeout`` 的上限（秒）。更长的命令应当拆小，或交给后台任务。
MAX_TIMEOUT_SECONDS = 600.0

#: 更新循环的检查间隔（秒）。50ms 的粒度意味着"停止更新"最多晚 50ms，可忽略。
_TICK_SECONDS = 0.05

BASH_PARAMETERS: dict[str, JsonValue] = {
    "type": "object",
    "properties": {
        "command": {"type": "string", "description": "Shell command to execute"},
        "timeout": {
            "type": "number",
            "description": (
                f"Timeout in seconds. Defaults to {DEFAULT_TIMEOUT_SECONDS:g}; "
                f"the maximum is {MAX_TIMEOUT_SECONDS:g}."
            ),
        },
        "sandbox_permissions": {
            "type": "string",
            "enum": ["inherit", "require_escalated"],
            "description": (
                "Use require_escalated when the command must access paths outside the "
                "workspace sandbox. In default and auto modes this asks for approval "
                "before running without the sandbox."
            ),
        },
        "justification": {
            "type": "string",
            "description": "One sentence explaining why the sandbox boundary must be crossed.",
        },
    },
    "required": ["command"],
    "additionalProperties": False,
}


def create_bash_tool(
    cwd: str,
    *,
    output_store: ToolOutputStore,
    operations: ShellOperations | None = None,
    shell: str = "bash",
    command_prefix: str | None = None,
    env: Mapping[str, str] | None = None,
    max_lines: int = DEFAULT_MAX_LINES,
    max_bytes: int = DEFAULT_MAX_BYTES,
    sandbox: SandboxOperations | None = None,
) -> AgentTool:
    """构造 ``bash`` 工具。

    :param output_store: 完整输出的落盘目录。会话级，负责数量上限与保留期。
    :param command_prefix: 每条命令前先执行的一段脚本（例如 ``source .venv/bin/activate``）。
    :param env: 额外环境变量；``None`` 表示继承当前进程环境。
    :param sandbox: 沙箱执行层。给了就把它当作 ``operations``，并把「这次生效的边界」
        写进结果——模型看不到进程边界，只能从结果里读出来。
    """
    ops: ShellOperations = (
        sandbox
        if sandbox is not None
        else operations
        if operations is not None
        else LocalShellOperations(shell=shell)
    )

    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: ToolUpdateSink,
    ) -> AgentToolResult:
        command = string_arg(args, "command")
        sandbox_permission = optional_string_arg(args, "sandbox_permissions") or "inherit"
        if sandbox_permission not in ("inherit", "require_escalated"):
            raise ValueError(
                'sandbox_permissions 只支持 "inherit" 与 "require_escalated"，'
                f"收到 {sandbox_permission!r}"
            )
        active_sandbox = sandbox if sandbox is not None and sandbox.info.mode != "off" else None
        escalated = active_sandbox is not None and sandbox_permission == "require_escalated"
        timeout = resolve_tool_timeout(
            requested=optional_number_arg(args, "timeout"),
            default_s=DEFAULT_TIMEOUT_SECONDS,
            max_s=MAX_TIMEOUT_SECONDS,
        )
        resolved_command = f"{command_prefix}\n{command}" if command_prefix else command
        output = OutputAccumulator(
            store=output_store, max_lines=max_lines, max_bytes=max_bytes, temp_prefix="braid-bash"
        )
        started = time.monotonic()
        reporter = _Reporter(output, on_update)

        def on_data(data: bytes) -> None:
            output.append(data)
            reporter.mark_dirty()

        await on_update(AgentToolResult())
        await reporter.start()
        try:
            if active_sandbox is not None:
                exit_code = await active_sandbox.exec(
                    resolved_command,
                    os.path.abspath(cwd),
                    on_data=on_data,
                    timeout=timeout,
                    signal=signal,
                    env=env,
                    escalated=escalated,
                )
            else:
                exit_code = await ops.exec(
                    resolved_command,
                    os.path.abspath(cwd),
                    on_data=on_data,
                    timeout=timeout,
                    signal=signal,
                    env=env,
                )
        except CommandTimedOut as error:
            raise RuntimeError(
                _failure_text(output, f"Command timed out after {error.seconds:g} seconds")
            ) from error
        except OperationAborted as error:
            raise RuntimeError(_failure_text(output, "Command aborted")) from error
        finally:
            await reporter.stop()

        snapshot = _finish(output)
        wall_time = round((time.monotonic() - started) * 10) / 10
        # 先关再读：临时文件是缓冲写，不 close 就读只能读到一半。
        output.close()
        full_output = output.read_full_output()

        # 拒绝记录在命令退出后取：代理是异步的，执行期间可能刚好记下一条。
        denials = active_sandbox.take_denials() if active_sandbox is not None else ()
        formatted = _format_output(snapshot)
        text = formatted.text
        if denials:
            text = _append_status(text, _denial_text(denials))

        structured: dict[str, JsonValue] = {
            "output": full_output.content,
            "truncated": full_output.truncated,
            "exit_code": exit_code,
            "wall_time_seconds": wall_time,
        }
        if full_output.truncated and snapshot.full_output_path is not None:
            structured["full_output_path"] = snapshot.full_output_path
        if active_sandbox is not None:
            structured["sandbox"] = {
                **active_sandbox.info.to_json(),
                "network_denials": [denial.to_json() for denial in denials],
                "escalated": escalated,
            }

        if exit_code != 0:
            return AgentToolResult(
                content=[
                    TextContent(text=_append_status(text, f"Command exited with code {exit_code}"))
                ],
                details=formatted.details,
                structured_content=structured,
                is_error=True,
            )
        return AgentToolResult(
            content=[TextContent(text=text)],
            details=formatted.details,
            structured_content=structured,
        )

    description = (
        "Execute a bash command in the current working directory. Returns stdout and "
        f"stderr. Output is truncated to last {max_lines} lines or {max_bytes // 1024}KB "
        "(whichever is hit first). If truncated, full output is saved to a temp file. "
        f"The command is stopped after {DEFAULT_TIMEOUT_SECONDS:g} seconds unless you pass "
        f"a larger timeout (maximum {MAX_TIMEOUT_SECONDS:g})."
    )
    if sandbox is not None:
        info = sandbox.info
        if info.mode == "off":
            description += (
                " Sandbox: off. Commands run with the current user's full local access;"
                " no workspace or network boundary is applied."
            )
        else:
            description += (
                f" Sandbox: {info.mode} (filesystem {info.filesystem}, network {info.network})."
                " Writes outside the workspace and temp dirs are denied; network egress is"
                " filtered by policy and denied hosts are reported in the result."
                " If a command needs a path outside this boundary, retry it with"
                ' sandbox_permissions="require_escalated" and a short justification;'
                " default mode asks the user and auto mode asks the reviewer."
            )

    return AgentTool(
        name="bash",
        label="bash",
        description=description,
        parameters=BASH_PARAMETERS,
        execute=execute,
        default_timeout_s=DEFAULT_TIMEOUT_SECONDS,
        max_timeout_s=MAX_TIMEOUT_SECONDS,
        timeout_parameter="timeout",
    )


class _FormattedOutput:
    """模型可见文本 + ``details``。两者必须同时产出，否则截断信息会丢一处。"""

    __slots__ = ("details", "text")

    def __init__(self, text: str, details: JsonValue) -> None:
        self.text = text
        self.details = details


def _finish(output: OutputAccumulator) -> OutputSnapshot:
    """结束累积并取快照。超时/取消/正常退出三条路径都要走它。"""
    output.finish()
    return output.snapshot(persist_if_truncated=True)


def _failure_text(output: OutputAccumulator, status: str) -> str:
    """失败时的错误文本：已产生的输出 + 失败原因。

    只抛一句 ``Command timed out`` 会让模型丢掉"超时前打印了什么"——而那通常是
    判断"要不要缩小范围重试"的唯一线索。
    """
    snapshot = _finish(output)
    output.close()
    return _append_status(_format_output(snapshot, empty_text="").text, status)


def _format_output(
    snapshot: OutputSnapshot, *, empty_text: str = "(no output)"
) -> _FormattedOutput:
    truncation = snapshot.truncation
    text = snapshot.content or empty_text
    details: JsonValue = None
    if truncation.truncated:
        details = {
            "truncation": truncation.to_details(),
            "full_output_path": snapshot.full_output_path,
        }
        start_line = truncation.total_lines - truncation.output_lines + 1
        end_line = truncation.total_lines
        if truncation.last_line_partial:
            text += (
                f"\n\n[Showing last {format_size(truncation.output_bytes)} of line {end_line}. "
                f"Full output: {snapshot.full_output_path}]"
            )
        elif truncation.truncated_by == "lines":
            text += (
                f"\n\n[Showing lines {start_line}-{end_line} of {truncation.total_lines}. "
                f"Full output: {snapshot.full_output_path}]"
            )
        else:
            text += (
                f"\n\n[Showing lines {start_line}-{end_line} of {truncation.total_lines} "
                f"({format_size(truncation.max_bytes)} limit). "
                f"Full output: {snapshot.full_output_path}]"
            )
    return _FormattedOutput(text, details)


def _append_status(text: str, status: str) -> str:
    return f"{text}\n\n{status}" if text else status


def _denial_text(denials: Sequence[NetworkDenial]) -> str:
    """把被拒绝的出站连接写成模型能行动的一段话。

    只说 ``exit code 1`` 时模型会重试同一条命令；写清主机与被哪条策略拦下，它才有
    机会换域名、换方案或请用户加白名单。
    """
    lines = ["sandbox network requests denied:"]
    for denial in denials:
        lines.append(f"- {denial.method} {denial.host}:{denial.port} — {denial.reason}")
    lines.append(
        "Add the host to sandbox.allow_domains, pass --sandbox-allow-domain, or set"
        ' network = "allow" if the user really wants unrestricted egress.'
    )
    return "\n".join(lines)


class _Reporter:
    """把累积中的输出按固定间隔推给 UI。

    用"轮询 + 脏标记"：命令可能每秒产出几千块，逐块推会把事件流塞满；固定间隔则
    无论多快都只推 10 次/秒。停止也不用取消任务——循环自己看标志退出，避免
    ``Task.cancel()`` 穿透到 ``on_update`` 里的 await。
    """

    __slots__ = ("_dirty", "_on_update", "_output", "_stopped", "_task")

    def __init__(self, output: OutputAccumulator, on_update: ToolUpdateSink) -> None:
        self._output = output
        self._on_update = on_update
        self._dirty = False
        self._stopped = False
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    def mark_dirty(self) -> None:
        self._dirty = True

    async def stop(self) -> None:
        self._stopped = True
        task = self._task
        self._task = None
        if task is not None:
            await task

    async def _run(self) -> None:
        last_emit = time.monotonic()
        while not self._stopped:
            await asyncio.sleep(_TICK_SECONDS)
            if not self._dirty:
                continue
            if time.monotonic() - last_emit < BASH_UPDATE_THROTTLE_MS / 1000:
                continue
            self._dirty = False
            last_emit = time.monotonic()
            snapshot = self._output.snapshot(persist_if_truncated=True)
            await self._on_update(
                AgentToolResult(
                    content=[TextContent(text=snapshot.content)],
                    details={"full_output_path": snapshot.full_output_path},
                )
            )


PROMPT_SNIPPET = "Execute bash commands (ls, grep, find, etc.)"

PROMPT_GUIDELINES: tuple[str, ...] = (
    "You can inspect PI_* environment variables for current model and session details.",
)


__all__ = [
    "BASH_PARAMETERS",
    "BASH_UPDATE_THROTTLE_MS",
    "DEFAULT_TIMEOUT_SECONDS",
    "MAX_TIMEOUT_SECONDS",
    "PROMPT_GUIDELINES",
    "PROMPT_SNIPPET",
    "create_bash_tool",
]
