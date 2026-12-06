"""RPC 模式：用 stdin/stdout 的 JSONL 协议长驻控制一个会话。

实现分成"运行循环 + 命令分发 + 行读取器"三段，命令分发用一次 ``match``。

## 记录类型

- **命令**（stdin）：``{"id"?: str, "type": str, ...}``；
- **响应**（stdout）：``{"id"?: str, "type": "response", "command": str, "success": bool}``，
  成功时带 ``data``，失败时带 ``error``；
- **事件**（stdout）：与 ``--mode json`` 完全同形（:func:`session_event_to_wire`），
  不带命令 ``id``；
- **权限**（stdout/stdin）：``permission_request`` 与 ``permission_response``。权限引擎
  判定为 ``ask`` 时写出前一条并挂起这次工具调用，客户端用同名命令把批准范围送回来；
  服务端收到后写出后一条作为审计确认。
- **提问**（stdout/stdin）：``question_request`` 与 ``question_response``。``question``
  工具需要用户回答时写出前一条并挂起，客户端带 ``selected``/``custom`` 回答；
  双缺省按取消处理，服务端收到后同样写出审计确认。

``id`` 是客户端自选的关联键，响应原样带回。事件与响应都是"会话活动"或"命令结果"，
两者会交错，所以写入必须串行（见 :attr:`RpcServer._write_lock`）。
权限与提问的 ``requestId`` 关联的是一次工具调用，不是一条客户端命令；
两类请求的编号空间分开（``permission-N`` / ``question-N``），按 ``requestId`` 配对。

## 为什么 RPC 不发会话头

``--mode json`` 的第一行是 ``{"type":"session", ...}``：那是一次性的单发进程，
消费方需要知道"这批事件属于哪个会话"。RPC 进程是长驻的，会话可以在中途被
``new_session`` 换掉，一行头既描述不了全程，也会让"头只出现一次"这条单发契约
变成谎言。会话标识改由 ``get_state.sessionId`` 按需查询。

## 契约要点

- **响应只覆盖命令处理，不覆盖模型工作。** ``prompt`` 的响应在 run *被接受*时
  就发出（``disposition: "started"``），模型的成败随后由事件流表达。把响应攒到
  run 结束才发，客户端就没法在同一个连接上继续发 ``abort``。
- **长命令不阻塞事件。** ``prompt`` 起后台任务，读循环立刻回去读下一行；其余命令
  按到达顺序串行处理。
- **任何异常都变成错误响应**，异常信息只进日志（stderr 侧），stdout 上永远只有协议记录。
- **关掉 stdin 就是优雅退出**：退订事件、``dispose`` 会话（取消在跑的 run）、
  等后台任务收尾，然后返回。挂起的权限与提问全部按拒绝/取消收尾。
- **``SIGTERM`` / ``SIGHUP`` 也走同一条收尾**：停止读循环，取消在跑的
  run，等它把 ``aborted`` 消息写进会话，刷 stdout，返回 143 / 129。服务化部署时
  进程管理器发的就是 ``SIGTERM``，客户端因此仍能收到 ``agent_settled``。
"""

from __future__ import annotations

import asyncio
import codecs
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, cast

from braid_ai.cancel import CancelToken
from braid_ai.types import ImageContent, JsonValue, ModelThinkingLevel
from braid_coding_agent.checkpoint import CheckpointError, CheckpointStore
from braid_coding_agent.checkpoint.git import GitError
from braid_coding_agent.compaction.summarize import SummarizationError
from braid_coding_agent.mcp import McpRuntime, McpServerStatus
from braid_coding_agent.modes.json_mode import (
    compaction_result_to_wire,
    model_to_wire,
    session_event_to_wire,
    transcript_message_to_wire,
)
from braid_coding_agent.modes.wire import (
    checkpoint_wire,
    diff_wire,
    mcp_status_wire,
    undo_wire,
)
from braid_coding_agent.permissions.engine import (
    APPROVAL_SCOPES,
    ApprovalAnswer,
    PermissionPrompt,
)
from braid_coding_agent.permissions.presentation import request_wire, risk_wire
from braid_coding_agent.questions import QuestionAnswer, QuestionRequest
from braid_coding_agent.session.agent_session import AgentSession, SessionEvent
from braid_coding_agent.session.status import plan_mode_wire, plan_wire, status_wire_parts
from braid_coding_agent.startup.monitor import StartupMonitor
from braid_coding_agent.startup.scheduler import BackgroundScheduler, ScheduledTask
from braid_coding_agent.subagents.runtime import SubagentRuntime

from .lifecycle import TerminationHandler, shutdown_session

logger = logging.getLogger(__name__)

#: 一行协议记录。JSON 边界，值类型只能是 JSON 能表达的。
type JsonRecord = dict[str, Any]

#: 写一条协议的出口。实现方负责真正落到 stdout 并 flush。
type Stdout = Callable[[JsonRecord], Awaitable[None]]

#: 造一个新会话。参数是"被替换掉的那个会话"与"头的 ``parentSession``"。
#:
#: 传入被替换的会话是为了让它自己回答"cwd 在哪、要不要落盘"——装配参数在组合根，
#: RPC 层不该知道 ``--session-dir`` 这类细节（与 REPL 的 ``build_session`` 同一思路）。
type NewSessionFn = Callable[[AgentSession, "str | None"], Awaitable[AgentSession]]

#: 思考级别的七个档位。
_THINKING_LEVELS: Final[frozenset[str]] = frozenset(
    {"off", "minimal", "low", "medium", "high", "xhigh", "max"}
)

#: 三句拒绝文案。RPC 的错误文本是协议的一部分，客户端会按它分支，
#: 所以这里不翻译（其余 CLI 文案仍是中文）。
_DISPOSED = "Session has been disposed"
_COMPACTING = (
    "Cannot submit a prompt while compaction is in progress. "
    "Wait for compaction to finish and retry."
)
_BUSY = (
    "Agent is already processing. Specify streamingBehavior ('steer' or 'followUp') "
    "to queue the message."
)


class _InvalidCommand(ValueError):
    """命令字段不合法。转成 ``success: false`` 的响应，不打断读循环。"""


@dataclass(slots=True)
class _PendingPermission:
    """一条等待客户端回答的权限请求。``tool`` 只用于响应的审计记录。"""

    future: asyncio.Future[ApprovalAnswer]
    tool: str


@dataclass(slots=True)
class _PendingQuestion:
    """一条等待客户端回答的提问。``question`` 只用于审计记录。"""

    future: asyncio.Future[QuestionAnswer]
    question: str


# ------------------------------------------------------------------ 行切分


async def iter_json_lines(chunks: AsyncIterator[bytes]) -> AsyncIterator[str]:
    """把字节流切成 JSONL 记录（不含行尾）。

    三条规则都是踩过的坑：

    - **只按 ``\\n`` 切**。``readline`` 一类的读取器还会在 ``U+2028``/``U+2029``
      处断行，而这两个字符在 JSON 字符串里是合法的（模型输出里就有）；
    - **容忍 CRLF**：行尾的 ``\\r`` 去掉，不当成 JSON 的一部分；
    - **增量解码 UTF-8**：一个中文字符可能被拆在两个 chunk 里，逐 chunk
      ``decode`` 会直接抛错。

    最后一段没有换行的内容照样产出一行。
    """
    decoder = codecs.getincrementaldecoder("utf-8")()
    buffer = ""
    async for chunk in chunks:
        buffer += decoder.decode(chunk)
        while (index := buffer.find("\n")) != -1:
            line = buffer[:index]
            buffer = buffer[index + 1 :]
            yield line[:-1] if line.endswith("\r") else line
    buffer += decoder.decode(b"", final=True)
    if buffer:
        yield buffer


# ------------------------------------------------------------------ 记录构造


def _success(request_id: str | None, command: str, data: JsonRecord | None = None) -> JsonRecord:
    """成功响应。``data`` 省略表示"这个命令没有返回值"。"""
    record: JsonRecord = {
        "type": "response",
        "command": command,
        "success": True,
    }
    if request_id is not None:
        record["id"] = request_id
    if data is not None:
        record["data"] = data
    return record


def _error(request_id: str | None, command: str, message: str) -> JsonRecord:
    """失败响应。``id`` 缺失就不写这个键（解析失败时本来也没有 id）。"""
    record: JsonRecord = {
        "type": "response",
        "command": command,
        "success": False,
        "error": message,
    }
    if request_id is not None:
        record["id"] = request_id
    return record


def _task_wire(task: ScheduledTask) -> JsonRecord:
    """后台任务快照 → 协议记录。``priority`` 用数值，客户端自己排顺序。"""
    return {
        "name": task.name,
        "priority": int(task.priority),
        "policy": task.policy,
        "state": task.state,
        "attempts": task.attempts,
        "durationMs": round(task.duration_ms, 3),
        "cpuMs": round(task.cpu_ms, 3),
        "error": task.error,
    }


def _require_str(command: Mapping[str, JsonValue], key: str, kind: str) -> str:
    """必填字符串字段。缺了或类型不对都算客户端的问题，直接回一条错误响应。"""
    value = command.get(key)
    if not isinstance(value, str):
        raise _InvalidCommand(f"{kind} requires a string '{key}' field")
    return value


def _opt_str(command: Mapping[str, JsonValue], key: str, kind: str) -> str | None:
    """可选字符串字段。存在但类型不对同样报错——静默忽略等于丢掉用户输入。"""
    value = command.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _InvalidCommand(f"{kind} requires '{key}' to be a string")
    return value


def _images_from(command: Mapping[str, JsonValue]) -> list[ImageContent] | None:
    """``images`` 字段 → 内容块。形状与消息 wire 里的图片块一致。"""
    raw = command.get("images")
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise _InvalidCommand("'images' must be an array of image content blocks")
    images: list[ImageContent] = []
    for item in raw:
        if not isinstance(item, dict):
            raise _InvalidCommand("each image must be an object")
        data = item.get("data")
        mime_type = item.get("mimeType")
        if not isinstance(data, str) or not isinstance(mime_type, str):
            raise _InvalidCommand("image requires string 'data' and 'mimeType' fields")
        images.append(ImageContent(data=data, mime_type=mime_type))
    return images or None


# ------------------------------------------------------------------ 服务器


class RpcServer:
    """一条 stdin/stdout 上的长驻会话。

    :param session: 初始会话。``new_session`` 之后指向新的那个。
    :param new_session: 造新会话的回调。``None`` 表示这个运行时没有会话管理能力，
        ``new_session`` 命令会回一条错误响应，不假装成功。
    :param mcp: MCP 运行时。``mcp_status`` 从这里读状态；``None`` 时回空列表。
    :param subagents: 子代理运行时。``get_agents`` 从这里读定义与任务状态。
    :param monitor: 启动监控。``get_monitor`` 从这里读检查点与派生指标。
    :param scheduler: 后台调度器。``get_monitor`` 同时返回任务快照。

    生命周期只有一次：:meth:`run` 退订、释放会话、等后台任务收尾，然后返回。
    """

    def __init__(
        self,
        *,
        session: AgentSession,
        new_session: NewSessionFn | None = None,
        mcp: McpRuntime | None = None,
        subagents: SubagentRuntime | None = None,
        monitor: StartupMonitor | None = None,
        scheduler: BackgroundScheduler | None = None,
    ) -> None:
        self._session = session
        self._new_session_factory = new_session
        self._mcp = mcp
        self._subagents = subagents
        self._monitor = monitor
        self._scheduler = scheduler
        self._stdout: Stdout | None = None
        self._write_lock: asyncio.Lock | None = None
        self._unsubscribe: Callable[[], None] | None = None
        self._run_tasks: set[asyncio.Task[None]] = set()
        #: 有一条 prompt 已被接受、但 run 还没真正开始（见 :meth:`_is_busy`）。
        self._run_pending = False
        #: 权限请求按 requestId 配对；客户端离线时全部按拒绝收尾。
        self._pending_permissions: dict[str, _PendingPermission] = {}
        self._permission_counter = 0
        #: 提问请求同样按 requestId 配对；收尾语义与权限一致（按取消）。
        self._pending_questions: dict[str, _PendingQuestion] = {}
        self._question_counter = 0
        self._client_online = False

    # ------------------------------------------------------------ 只读状态

    @property
    def session(self) -> AgentSession:
        """当前会话。``new_session`` 之后指向新的那个。"""
        return self._session

    # ---------------------------------------------------------------- 主循环

    async def run(
        self,
        stdin: AsyncIterator[bytes],
        stdout: Stdout,
        *,
        flush: Callable[[], None] | None = None,
    ) -> int:
        """读到 stdin 结束或收到终止信号为止，返回进程退出码。

        读循环是单消费者：命令按到达顺序处理。``prompt`` 会起一个后台任务跑整次
        run，因此"发一条 prompt 再发 abort"在同一个连接上成立——这正是响应必须
        早于 run 结束发出的原因。

        退出码只区分"正常结束"（0）与"被信号打断"（143 / 129）：协议内部的失败
        都是响应，不是进程失败。

        :param flush: 收尾时刷新 stdout。协议通道丢了半行，客户端会一直等下去。
        """
        if self._stdout is not None:
            raise RuntimeError("RpcServer.run() 只能调用一次")
        self._stdout = stdout
        self._write_lock = asyncio.Lock()
        self._client_online = True
        self._unsubscribe = self._session.subscribe(self._on_event)
        handler = TerminationHandler()
        handler.install()
        reader = asyncio.create_task(self._read_loop(stdin))
        exit_code = 0
        try:
            if handler.installed:
                watcher = asyncio.create_task(handler.wait())
                try:
                    await asyncio.wait({reader, watcher}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    watcher.cancel()
                    await asyncio.gather(watcher, return_exceptions=True)
                if reader.done():
                    # 读循环里未预期的异常照常抛出：那是代码缺陷，不是协议数据。
                    reader.result()
                else:
                    exit_code = handler.exit_code
            else:
                await reader
        finally:
            handler.close()
            # 先停读循环再释放会话：新的命令不该在收尾途中被接受。
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
            # 客户端走了就没有批准与回答来源：挂起的调用按拒绝/取消收尾，run 才能结束，
            # shutdown_session 才不会一直等一个永远不醒的后台任务。
            self._client_online = False
            self._deny_pending_permissions("客户端已离线")
            self._deny_pending_questions("客户端已离线")
            await shutdown_session(
                self._session,
                unsubscribe=self._detach_events,
                drain=self._drain_run_tasks,
                flush=flush,
            )
            self._stdout = None
            self._write_lock = None
        return exit_code

    def _detach_events(self) -> None:
        """退订会话事件。收尾路径与 ``new_session`` 共用。"""
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None

    async def _read_loop(self, stdin: AsyncIterator[bytes]) -> None:
        """一行一条命令，直到 stdin 结束。

        客户端把读端关了（``BrokenPipeError``）就没有接收方，继续读下去也只会在
        下一次写时炸；非法 UTF-8 是一条协议数据，回错误响应后继续。
        """
        try:
            async for line in iter_json_lines(stdin):
                await self._handle_line(line)
        except BrokenPipeError:
            logger.debug("RPC 客户端关闭了 stdout，停止读循环")
        except UnicodeDecodeError as exc:
            await self._emit(_error(None, "parse", f"Failed to parse command: {exc}"))
        finally:
            # stdin 关闭就等于批准与回答通道消失，不必等引擎的超时上限。
            self._client_online = False
            self._deny_pending_permissions("客户端已离线")
            self._deny_pending_questions("客户端已离线")

    async def _handle_line(self, line: str) -> None:
        """一行 → 解析 → 处理 → 写响应。解析失败不打断循环。"""
        try:
            parsed: object = json.loads(line)
        except json.JSONDecodeError as exc:
            await self._emit(_error(None, "parse", f"Failed to parse command: {exc.msg}"))
            return
        if not isinstance(parsed, dict):
            await self._emit(
                _error(None, "parse", "Failed to parse command: expected a JSON object")
            )
            return
        response = await self.handle(cast(dict[str, JsonValue], parsed))
        await self._emit(response)

    # ---------------------------------------------------------------- 命令

    async def handle(self, command: Mapping[str, JsonValue]) -> JsonRecord:
        """处理一条命令，返回要写出的响应记录。**永不抛异常。**

        命令处理的任何失败都是协议数据（``success: false``）：RPC 是进程边界，
        调用方看不到我们的异常信息，把异常漏出去只会让客户端读到半个进程的输出。
        真正的诊断走日志。
        """
        raw_id = command.get("id")
        request_id = raw_id if isinstance(raw_id, str) else None
        kind = command.get("type")
        if not isinstance(kind, str):
            return _error(request_id, "parse", "Command is missing a string 'type' field")
        try:
            return await self._dispatch(kind, request_id, command)
        except _InvalidCommand as exc:
            return _error(request_id, kind, str(exc))
        except Exception as exc:
            logger.exception("RPC 命令 %s 处理失败", kind)
            return _error(request_id, kind, str(exc) or type(exc).__name__)

    async def _dispatch(
        self, kind: str, request_id: str | None, command: Mapping[str, JsonValue]
    ) -> JsonRecord:
        match kind:
            case "prompt":
                return await self._prompt(request_id, command)
            case "steer":
                return await self._queue(request_id, command, kind)
            case "follow_up":
                return await self._queue(request_id, command, kind)
            case "abort":
                self._deny_pending_permissions("运行被取消")
                self._deny_pending_questions("运行被取消")
                await self._session.abort()
                return _success(request_id, kind)
            case "permission_response":
                return await self._permission_response(request_id, command)
            case "question_response":
                return await self._question_response(request_id, command)
            case "get_state":
                return _success(request_id, kind, self._state())
            case "plan":
                return await self._plan(request_id, command)
            case "get_messages":
                return _success(
                    request_id,
                    kind,
                    {
                        "messages": [
                            transcript_message_to_wire(message)
                            for message in self._session.agent.state.messages
                        ]
                    },
                )
            case "set_model":
                return await self._set_model(request_id, command)
            case "set_thinking_level":
                return await self._set_thinking_level(request_id, command)
            case "compact":
                return await self._compact(request_id, command)
            case "undo":
                return await self._undo(request_id, kind)
            case "redo":
                return await self._redo(request_id, kind)
            case "get_diff":
                return await self._get_diff(request_id, kind)
            case "new_session":
                return await self._new_session(request_id, command)
            case "mcp_status":
                return _success(
                    request_id,
                    kind,
                    {"servers": [mcp_status_wire(status) for status in self._mcp_statuses()]},
                )
            case "get_agents":
                return _success(request_id, kind, self._agents_state())
            case "get_monitor":
                return _success(request_id, kind, self._monitor_state())
            case _:
                return _error(request_id, kind, f"Unknown command: {kind}")

    async def _prompt(self, request_id: str | None, command: Mapping[str, JsonValue]) -> JsonRecord:
        """提交一次 prompt。

        三种去向：正在跑就按
        ``streamingBehavior`` 排队、正在压缩就拒绝、空闲就起一次 run。响应里的
        ``disposition`` 说明这次提交去了哪条路。
        """
        kind = "prompt"
        text = _require_str(command, "message", kind)
        images = _images_from(command)
        if self._session.is_disposed:
            return _error(request_id, kind, _DISPOSED)
        if self._session.is_compacting:
            return _error(request_id, kind, _COMPACTING)
        if self._is_busy():
            behavior = command.get("streamingBehavior")
            if behavior == "steer":
                await self._session.steer(text, images)
                return _success(request_id, kind, {"disposition": "queued"})
            if behavior == "followUp":
                await self._session.follow_up(text, images)
                return _success(request_id, kind, {"disposition": "queued"})
            return _error(request_id, kind, _BUSY)
        self._start_run(text, images)
        return _success(request_id, kind, {"disposition": "started"})

    def _is_busy(self) -> bool:
        """是否已经有一次 run 在进行，或刚被接受但还没开始。

        ``is_streaming`` 由 Agent 在任务真正跑起来时才置位，而响应在起任务之后
        立刻发出：两条 ``prompt`` 挨着到达时，第二条会看到 ``is_streaming`` 还是
        ``False``。只看它就会为同一条会话起两个 run，第二个必然在 Agent 里炸掉，
        而客户端已经收到了 ``started``。

        ``_run_pending`` 补的正是"已接受、还没开始"这一段，由
        :meth:`_on_run_done` 在任务收尾时清掉。整段 run 期间 ``is_streaming`` 为真，
        所以清单里不会出现"两次都在跑"的判断依据重叠问题。
        """
        return self._session.is_streaming or self._run_pending

    async def _queue(
        self, request_id: str | None, command: Mapping[str, JsonValue], kind: str
    ) -> JsonRecord:
        """``steer`` / ``follow_up``：只排队，不等回合边界。"""
        text = _require_str(command, "message", kind)
        images = _images_from(command)
        if self._session.is_disposed:
            return _error(request_id, kind, _DISPOSED)
        disposition = (
            await self._session.steer(text, images)
            if kind == "steer"
            else await self._session.follow_up(text, images)
        )
        return _success(request_id, kind, {"disposition": disposition})

    async def _plan(self, request_id: str | None, command: Mapping[str, JsonValue]) -> JsonRecord:
        """``plan``：进入、批准或退出规划模式。

        审批在这里是客户端的一次显式动作（``action: "approve"``），与模型无关：
        协议层不提供"模型自己批准"的路径。计划正文本就在 ``plan_mode`` 事件与
        ``get_state.planMode`` 里，客户端不必再取一次。
        """
        kind = "plan"
        mode = self._session.plan_mode
        if mode is None:
            return _error(request_id, kind, "Session does not support plan mode")
        action = command.get("action")
        if action == "enter":
            goal = command.get("goal")
            state = await self._session.enter_plan_mode(goal if isinstance(goal, str) else "")
        elif action == "approve":
            state = await self._session.approve_plan()
        elif action == "leave":
            state = await self._session.leave_plan_mode()
        else:
            return _error(request_id, kind, f"Unknown plan action: {action}")
        return _success(request_id, kind, {"planMode": state.to_wire()})

    async def _set_model(
        self, request_id: str | None, command: Mapping[str, JsonValue]
    ) -> JsonRecord:
        """切换模型。解析失败返回 ``Model not found: provider/id``。"""
        kind = "set_model"
        provider = _require_str(command, "provider", kind)
        model_id = _require_str(command, "modelId", kind)
        try:
            await self._session.set_model(provider, model_id)
        except ValueError:
            return _error(request_id, kind, f"Model not found: {provider}/{model_id}")
        return _success(request_id, kind, model_to_wire(self._session.model))

    async def _set_thinking_level(
        self, request_id: str | None, command: Mapping[str, JsonValue]
    ) -> JsonRecord:
        """设置思考级别。钳制交给会话层，响应只说"收到了"。"""
        kind = "set_thinking_level"
        level = _require_str(command, "level", kind)
        if level not in _THINKING_LEVELS:
            return _error(request_id, kind, f"Unknown thinking level: {level}")
        await self._session.set_thinking_level(cast(ModelThinkingLevel, level))
        return _success(request_id, kind)

    async def _compact(
        self, request_id: str | None, command: Mapping[str, JsonValue]
    ) -> JsonRecord:
        """手动压缩。压不动（会话太小/已压缩）是正常结果，用错误响应说清楚。"""
        kind = "compact"
        instructions = _opt_str(command, "customInstructions", kind)
        try:
            result = await self._session.compact(instructions)
        except SummarizationError as exc:
            return _error(request_id, kind, str(exc))
        return _success(request_id, kind, compaction_result_to_wire(result))

    # ---------------------------------------------------------------- 检查点

    def _require_checkpoints(self) -> CheckpointStore:
        """检查点没启用时回一条明确的错误，不让客户端以为"撤销成功但什么都没变"。"""
        checkpoints = self._session.checkpoints
        if checkpoints is None:
            raise _InvalidCommand("Checkpointing is disabled in this runtime")
        return checkpoints

    def _require_idle(self) -> None:
        """跑着的时候不许撤销。

        模型可能正在写文件，此时把工作区拨回上一个回合，接下来的工具调用会落在
        一个半新半旧的工作区上。撤销是一次全量恢复，必须独占。
        """
        if self._is_busy():
            raise _InvalidCommand("Cannot undo or redo while a run is in progress")

    async def _undo(self, request_id: str | None, kind: str) -> JsonRecord:
        self._require_idle()
        try:
            result = await self._require_checkpoints().undo()
        except (CheckpointError, GitError) as exc:
            return _error(request_id, kind, str(exc))
        return _success(request_id, kind, undo_wire(result))

    async def _redo(self, request_id: str | None, kind: str) -> JsonRecord:
        self._require_idle()
        try:
            result = await self._require_checkpoints().redo()
        except (CheckpointError, GitError) as exc:
            return _error(request_id, kind, str(exc))
        return _success(request_id, kind, undo_wire(result))

    async def _get_diff(self, request_id: str | None, kind: str) -> JsonRecord:
        try:
            diff = await self._require_checkpoints().diff()
        except (CheckpointError, GitError) as exc:
            return _error(request_id, kind, str(exc))
        return _success(request_id, kind, diff_wire(diff))

    async def _new_session(
        self, request_id: str | None, command: Mapping[str, JsonValue]
    ) -> JsonRecord:
        """换一个新会话：造新的 → 退订旧的 → 释放旧的 → 换指针 → 重新订阅。

        先造后拆：新会话建不起来（磁盘、参数）时旧的原样还在，客户端拿到一条错误
        响应就能继续用；反过来先拆再造，一次失败会让整个进程变成没有会话的壳。
        """
        kind = "new_session"
        if self._new_session_factory is None:
            return _error(request_id, kind, "new_session is not supported in this runtime")
        parent = _opt_str(command, "parentSession", kind)
        current = self._session
        replacement = await self._new_session_factory(current, parent)
        self._deny_pending_permissions("会话已切换")
        self._deny_pending_questions("会话已切换")
        self._detach_events()
        await current.dispose()
        self._session = replacement
        if self._stdout is not None:
            self._unsubscribe = replacement.subscribe(self._on_event)
        return _success(request_id, kind, {"cancelled": False})

    # ---------------------------------------------------------------- 状态

    def _state(self) -> JsonRecord:
        """``get_state`` 的数据体。

        状态与用量数据合并进 ``get_state``：客户端一次查询就能拿到模型、上下文与
        账单，既有字段一个不少。
        """
        session = self._session
        manager = session.session
        settings = session.compaction_settings
        state: JsonRecord = {
            "model": model_to_wire(session.model),
            "thinkingLevel": session.thinking_level,
            "isStreaming": session.is_streaming,
            "isCompacting": session.is_compacting,
            "steeringMode": session.agent.steering_mode,
            "followUpMode": session.agent.follow_up_mode,
            "autoCompactionEnabled": bool(settings is not None and settings.enabled),
            "messageCount": len(session.agent.state.messages),
            "pendingMessageCount": len(session.get_steering_messages())
            + len(session.get_follow_up_messages()),
            "sessionId": manager.get_session_id(),
        }
        state.update(status_wire_parts(session.context_status()))
        plan = plan_wire(session.context_status())
        if plan is not None:
            state["plan"] = plan
        plan_mode = plan_mode_wire(session.context_status())
        if plan_mode is not None:
            state["planMode"] = plan_mode
        if session.checkpoints is not None:
            state["checkpoint"] = checkpoint_wire(session.checkpoints)
        session_file = manager.get_session_file()
        if session_file is not None:
            state["sessionFile"] = session_file
        name = manager.get_session_name()
        if name is not None:
            state["sessionName"] = name
        return state

    def _mcp_statuses(self) -> Sequence[McpServerStatus]:
        """MCP 服务器状态快照；这次进程没接 MCP 时为空。"""
        return () if self._mcp is None else tuple(self._mcp.statuses())

    def _agents_state(self) -> JsonRecord:
        """子代理定义、运行参数与任务状态。客户端一次查询就能画出一个面板。"""
        runtime = self._subagents
        if runtime is None:
            return {
                "available": False,
                "agents": [],
                "tasks": [],
                "settings": {},
                "definitionDiagnostics": [],
            }
        return {
            "available": True,
            "agents": runtime.agents_wire(),
            "tasks": runtime.tasks_wire(),
            "settings": runtime.settings_wire(),
            "definitionDiagnostics": runtime.diagnostics_wire(),
        }

    def _monitor_state(self) -> JsonRecord:
        """启动检查点、派生指标与后台任务。客户端按同一形状画监控面板。"""
        return {
            "monitor": (None if self._monitor is None else self._monitor.snapshot().wire()),
            "tasks": [
                _task_wire(task)
                for task in (() if self._scheduler is None else self._scheduler.snapshot())
            ],
        }

    # ---------------------------------------------------------- 后台 run

    def _start_run(self, text: str, images: Sequence[ImageContent] | None) -> None:
        """起一次 run 并立刻返回。响应由调用方发出，事件由订阅关系发出。"""
        self._run_pending = True
        task = asyncio.create_task(self._session.prompt(text, images=images))
        self._run_tasks.add(task)
        task.add_done_callback(self._on_run_done)

    def _on_run_done(self, task: asyncio.Task[None]) -> None:
        """后台 run 的收尸：异常只进日志。

        走到这里说明响应早就发出去了（``disposition: started``），所以没有"第二个
        响应"可以发：接受之后的失败只能通过事件与消息表达。
        """
        self._run_tasks.discard(task)
        self._run_pending = False
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.error("RPC prompt 失败: %s", error)

    async def _drain_run_tasks(self) -> None:
        if not self._run_tasks:
            return
        await asyncio.gather(*list(self._run_tasks), return_exceptions=True)

    # ---------------------------------------------------------- 权限批准

    async def request_approval(
        self, prompt: PermissionPrompt, signal: CancelToken | None
    ) -> ApprovalAnswer:
        """写一条 ``permission_request``，等配对的 ``permission_response`` 命令。

        ``requestId`` 关联一次工具调用，命令的 ``id`` 关联一条客户端命令，
        两者分开：服务端对命令仍按常规回 ``_success`` / ``_error``。
        """
        del signal
        if self._stdout is None or not self._client_online:
            return ApprovalAnswer(scope="deny", note="RPC 客户端不在线")
        request = prompt.request
        self._permission_counter += 1
        request_id = f"permission-{self._permission_counter}"
        future: asyncio.Future[ApprovalAnswer] = asyncio.get_running_loop().create_future()
        self._pending_permissions[request_id] = _PendingPermission(
            future=future, tool=request.tool_name
        )
        await self._emit(
            {
                "type": "permission_request",
                "requestId": request_id,
                **request_wire(request),
                "reason": prompt.reason,
                "rule": prompt.rule,
                "mode": prompt.mode,
                "work": prompt.work,
                "risk": risk_wire(prompt),
                "sandbox": (None if prompt.sandbox is None else prompt.sandbox.to_json()),
                "options": list(prompt.options),
                "proposal": (
                    None
                    if prompt.proposal is None
                    else {
                        "table": prompt.proposal.table,
                        "pattern": prompt.proposal.pattern,
                    }
                ),
            }
        )
        try:
            return await future
        finally:
            self._pending_permissions.pop(request_id, None)

    async def _permission_response(
        self, request_id: str | None, command: Mapping[str, JsonValue]
    ) -> JsonRecord:
        kind = "permission_response"
        target = _require_str(command, "requestId", kind)
        scope = _require_str(command, "scope", kind)
        if scope not in APPROVAL_SCOPES:
            raise _InvalidCommand(f"Unknown permission scope: {scope}")
        pending = self._pending_permissions.get(target)
        if pending is None or pending.future.done():
            return _error(request_id, kind, f"Unknown or settled permission request: {target}")
        pending.future.set_result(ApprovalAnswer(scope=scope))
        await self._emit(
            {
                "type": "permission_response",
                "requestId": target,
                "scope": scope,
                "tool": pending.tool,
                "accepted": True,
            }
        )
        return _success(request_id, kind, {"requestId": target, "scope": scope})

    def _deny_pending_permissions(self, note: str) -> None:
        """客户端离线、运行被取消或会话切换时，把挂起请求全部收成拒绝。"""
        for pending in self._pending_permissions.values():
            if not pending.future.done():
                pending.future.set_result(ApprovalAnswer(scope="deny", note=note))

    # ---------------------------------------------------------- 提问通道

    async def request_question(
        self, request: QuestionRequest, signal: CancelToken | None
    ) -> QuestionAnswer:
        """写一条 ``question_request``，等配对的 ``question_response`` 命令。

        ``requestId`` 形如 ``question-N``，与权限请求的编号空间分开：两类请求可以
        同时挂起，客户端不必区分"下一个回应谁"——按 ``requestId`` 配对就够了。
        """
        del signal
        if self._stdout is None or not self._client_online:
            return QuestionAnswer(cancelled=True)
        self._question_counter += 1
        request_id = f"question-{self._question_counter}"
        future: asyncio.Future[QuestionAnswer] = asyncio.get_running_loop().create_future()
        self._pending_questions[request_id] = _PendingQuestion(
            future=future, question=request.question
        )
        await self._emit(
            {
                "type": "question_request",
                "requestId": request_id,
                "question": request.question,
                "header": request.header,
                "options": [
                    {"label": option.label, "description": option.description}
                    for option in request.options
                ],
                "multiple": request.multiple,
            }
        )
        try:
            return await future
        finally:
            self._pending_questions.pop(request_id, None)

    async def _question_response(
        self, request_id: str | None, command: Mapping[str, JsonValue]
    ) -> JsonRecord:
        """接收客户端对一次提问的回答。

        ``selected`` / ``custom`` 都缺省时按取消处理——与 REPL 的空行语义一致，
        工具会把取消折成 ``is_error`` 结果并提示模型采用默认假设。
        """
        kind = "question_response"
        target = _require_str(command, "requestId", kind)
        raw_selected = command.get("selected")
        selected: list[str] = []
        if raw_selected is not None:
            if not isinstance(raw_selected, list) or not all(
                isinstance(item, str) for item in raw_selected
            ):
                raise _InvalidCommand("'selected' must be an array of strings")
            selected = [item for item in raw_selected if isinstance(item, str)]
        custom = _opt_str(command, "custom", kind) or ""
        pending = self._pending_questions.get(target)
        if pending is None or pending.future.done():
            return _error(request_id, kind, f"Unknown or settled question request: {target}")
        answer = (
            QuestionAnswer(selected=tuple(selected), custom=custom)
            if selected or custom
            else QuestionAnswer(cancelled=True)
        )
        pending.future.set_result(answer)
        await self._emit(
            {
                "type": "question_response",
                "requestId": target,
                "selected": selected,
                "custom": custom,
                "cancelled": answer.cancelled,
            }
        )
        return _success(request_id, kind, {"requestId": target, "cancelled": answer.cancelled})

    def _deny_pending_questions(self, note: str) -> None:
        """与权限同一套收尾：提问没有回答来源时按取消处理。"""
        del note  # 取消没有原因字段：对模型来说"用户没有回答"就是全部信息。
        for pending in self._pending_questions.values():
            if not pending.future.done():
                pending.future.set_result(QuestionAnswer(cancelled=True))

    # ---------------------------------------------------------------- 输出

    async def _on_event(self, event: SessionEvent) -> None:
        """会话事件 → 一条 JSONL。

        这里写成协程：``AgentSession`` 会 ``await`` 监听器，于是 stdout 写得慢就
        等于模型跑得慢，反压因此传回模型。
        另起一个任务转发会把顺序交给调度器（事件乱序落盘），反压也随之消失。
        """
        if self._stdout is None:
            return
        await self._emit(session_event_to_wire(event))

    async def _emit(self, record: JsonRecord) -> None:
        """写一条记录。加锁保证"一次写 = 一整行"——事件与响应会交错到达这里。"""
        stdout = self._stdout
        lock = self._write_lock
        if stdout is None or lock is None:
            raise RuntimeError("RpcServer 未在运行，无法写出记录")
        async with lock:
            await stdout(record)


__all__ = ["JsonRecord", "NewSessionFn", "RpcServer", "Stdout", "iter_json_lines"]
