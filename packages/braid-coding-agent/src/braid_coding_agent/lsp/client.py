"""一台语言服务器的连接：spawn、握手、请求、诊断缓存、关闭。

## 为什么自己实现 JSON-RPC 客户端

``braid_mcp`` 里有一个形态相近的客户端，但两者的消息面没有交集：MCP 是
``tools/list`` 与 ``tools/call``，LSP 是 ``textDocument/*`` 与服务器主动推送的
``publishDiagnostics``。把两台协议塞进一个泛化客户端，只会得到一个两边都要
写条件的抽象。共用的部分（分帧、错误分类）抽在 :mod:`.protocol`。

## 文档版本与诊断的对应关系

诊断是服务器**主动推送**的：我们发 ``didOpen`` / ``didChange``，它过一会儿发
``publishDiagnostics``。中间没有请求-响应配对，因此需要一个匹配规则，否则会把上一次
的分析结果当成这一次的。

规则用两层：每次推送记一个全局递增序号，请求诊断前记下当前序号；只接受"序号更大
且 ``version`` 不小于自己刚发的版本"的推送。服务器不回 ``version`` 时退回"序号更大"
这一条。内容没变时直接读缓存，不重发 ``didChange``——否则模型连问两次诊断，第二次
必然等到超时。

## 全文同步

服务器通常声明增量同步（``textDocumentSync = 2``），但 LSP 规范允许 ``didChange``
只带 ``text`` 字段表示"整篇替换"，pyright、ruff、gopls 都接受这种写法。这里一律发
全文：算增量 diff 需要维护一份镜像并正确处理 UTF-16 偏移，收益只是少传几 KB。

## 生命周期

第一次用到某个扩展名时才启动服务器（懒启动）。请求超时或进程退出一律**关掉整个
客户端**，下一次调用重新启动：一个卡在分析里的进程没法被复用，而"半死的客户端"
会让后续每次调用都超时。启动参数、工作区根与文档版本都随客户端丢弃，重启后从
``didOpen`` 重来，状态不会错位。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import signal
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import quote

from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue
from braid_coding_agent.cancellation import OperationAborted
from braid_coding_agent.lsp.model import (
    Diagnostic,
    Location,
    Symbol,
    diagnostic_from_wire,
    locations_from_wire,
    path_from_uri,
    symbols_from_document_wire,
    symbols_from_workspace_wire,
)
from braid_coding_agent.lsp.protocol import (
    MAX_HEADER_LINE_BYTES,
    MAX_MESSAGE_BYTES,
    LspError,
    LspProtocolError,
    LspResponseError,
    LspServerGone,
    LspTimeout,
    decode_message,
    encode_message,
)
from braid_coding_agent.lsp.settings import SHUTDOWN_TIMEOUT_SECONDS, LspServerSettings

#: 轮询间隔（秒）。取消令牌与诊断推送都靠它检查，50ms 的粒度对交互无感。
_POLL_SECONDS = 0.05
#: 保留的 stderr 行数。服务器崩溃时这几行通常就是全部线索。
_STDERR_TAIL_LINES = 20


class LspClient:
    """一台语言服务器的进程内代理。非线程安全：只在事件循环里用。"""

    def __init__(self, settings: LspServerSettings, *, root: str) -> None:
        self._settings = settings
        self._root = root
        self._process: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        #: 回复服务器请求的后台任务。持引用，避免被 GC 提前回收。
        self._replies: set[asyncio.Task[None]] = set()
        self._pending: dict[int, asyncio.Future[dict[str, JsonValue]]] = {}
        self._next_id = 1
        self._gone_reason: str | None = None
        self._stderr: list[str] = []
        #: URI → 已发送的文档版本。
        self._versions: dict[str, int] = {}
        #: URI → 已发送内容的摘要。内容没变就不重发。
        self._digests: dict[str, str] = {}
        #: URI → (推送序号, 服务器回的版本, 诊断)。
        self._published: dict[str, tuple[int, int | None, tuple[Diagnostic, ...]]] = {}
        self._seq = 0

    # ------------------------------------------------------------- 只读状态

    @property
    def settings(self) -> LspServerSettings:
        return self._settings

    @property
    def root(self) -> str:
        return self._root

    @property
    def alive(self) -> bool:
        return self._process is not None and self._process.returncode is None

    @property
    def stderr_tail(self) -> str:
        return "\n".join(self._stderr[-_STDERR_TAIL_LINES:])

    # --------------------------------------------------------------- 生命周期

    async def start(self) -> None:
        """spawn 服务器并完成 ``initialize`` 握手。失败时进程已被清理。"""
        if self._process is not None:
            raise RuntimeError(f"语言服务器 {self._settings.name} 已经启动")
        try:
            self._process = await asyncio.create_subprocess_exec(
                *self._settings.command,
                cwd=self._root,
                env={**os.environ, **self._settings.env},
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            raise LspServerGone(
                f"无法启动语言服务器 {self._settings.name}：找不到可执行文件 "
                f"{self._settings.command[0]}（检查 [lsp.{self._settings.name}].command）"
            ) from exc
        except OSError as exc:
            raise LspServerGone(f"无法启动语言服务器 {self._settings.name}：{exc}") from exc

        self._reader_task = asyncio.create_task(self._read_loop())
        self._stderr_task = asyncio.create_task(self._stderr_loop())
        try:
            await self._request("initialize", self._initialize_params())
        except LspError:
            await self.close()
            raise
        await self._notify("initialized", {})

    def _initialize_params(self) -> dict[str, JsonValue]:
        root_uri = _file_uri(self._root)
        return {
            "processId": os.getpid(),
            "clientInfo": {"name": "braid"},
            "rootUri": root_uri,
            # 只给 rootUri 时，部分服务器（包括 pyright）会把工作区根落到自己的安装
            # 目录上，项目配置与解释器全部按错的根解析。workspaceFolders 是权威写法。
            "workspaceFolders": [{"uri": root_uri, "name": Path(self._root).name or "root"}],
            "initializationOptions": dict(self._settings.initialization_options),
            "capabilities": _client_capabilities(),
        }

    async def close(self) -> None:
        """尽力优雅关闭，然后确保进程组被清理。可以重复调用。"""
        if self._process is None:
            return
        # 两条退出消息都可能失败（进程已经退出、管道已关），这里不关心原因：
        # 紧接着的 _terminate 才是收尾的保证。
        try:
            await self._request("shutdown", None, timeout=SHUTDOWN_TIMEOUT_SECONDS)
            await self._notify("exit", None)
        except LspError:
            pass
        await self._terminate()

    async def _terminate(self) -> None:
        process = self._process
        self._process = None
        self._fail_pending("语言服务器已关闭")
        for task in (self._reader_task, self._stderr_task):
            if task is not None:
                task.cancel()
        self._reader_task = None
        self._stderr_task = None
        if process is None:
            return
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
        try:
            await asyncio.wait_for(process.wait(), timeout=SHUTDOWN_TIMEOUT_SECONDS)
        except TimeoutError:
            _kill_process_group(process.pid)
            await process.wait()

    # ------------------------------------------------------------------ 请求

    async def _request(
        self,
        method: str,
        params: JsonValue,
        *,
        timeout: float | None = None,
        signal: CancelToken | None = None,
    ) -> JsonValue:
        """发一条请求并等结果。取消与超时都会抛出，调用方负责关掉客户端。"""
        process = self._process
        if process is None or process.returncode is not None:
            raise LspServerGone(self._gone_message("语言服务器没有运行"))

        request_id = self._next_id
        self._next_id += 1
        future: asyncio.Future[dict[str, JsonValue]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send(
                {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
            )
            message = await self._wait(future, method, timeout, signal=signal)
        finally:
            self._pending.pop(request_id, None)

        if "error" in message:
            raise _response_error(method, message["error"])
        return message.get("result")

    async def _notify(self, method: str, params: JsonValue) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": params})

    async def _send(self, payload: dict[str, JsonValue]) -> None:
        process = self._process
        if process is None or process.stdin is None:
            raise LspServerGone(self._gone_message("语言服务器没有运行"))
        try:
            process.stdin.write(encode_message(payload))
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            self._gone_reason = f"写入语言服务器失败：{exc}"
            raise LspServerGone(self._gone_message("写入失败")) from exc

    async def _wait(
        self,
        future: asyncio.Future[dict[str, JsonValue]],
        method: str,
        timeout: float | None,
        *,
        signal: CancelToken | None,
    ) -> dict[str, JsonValue]:
        """等一个 future，同时响应取消与超时。"""
        limit = self._settings.timeout_seconds if timeout is None else timeout
        loop = asyncio.get_running_loop()
        deadline = loop.time() + limit
        while True:
            if future.done():
                return future.result()
            if signal is not None and signal.cancelled:
                future.cancel()
                raise OperationAborted(f"{method} aborted")
            if loop.time() >= deadline:
                future.cancel()
                raise LspTimeout(method, limit)
            await asyncio.sleep(_POLL_SECONDS)

    # --------------------------------------------------------------- 文档同步

    async def sync(self, path: str, text: str) -> int:
        """把磁盘上的内容推给服务器。返回这次使用的文档版本。

        内容没变时什么都不发，直接返回当前版本——重复的 ``didChange`` 会让服务器
        重新分析一遍，而结果与上一次相同。
        """
        uri = _file_uri(path)
        digest = _digest(text)
        current = self._versions.get(uri)
        if current is None:
            await self._notify(
                "textDocument/didOpen",
                {
                    "textDocument": {
                        "uri": uri,
                        "languageId": self._settings.language_id,
                        "version": 1,
                        "text": text,
                    }
                },
            )
            self._versions[uri] = 1
            self._digests[uri] = digest
            return 1
        if self._digests.get(uri) == digest:
            return current
        version = current + 1
        await self._notify(
            "textDocument/didChange",
            {
                "textDocument": {"uri": uri, "version": version},
                # 全文替换：range 省略即表示整篇更新。
                "contentChanges": [{"text": text}],
            },
        )
        self._versions[uri] = version
        self._digests[uri] = digest
        return version

    async def diagnostics(
        self, path: str, text: str, *, signal: CancelToken | None = None
    ) -> tuple[Diagnostic, ...]:
        """确保服务器看过这份内容，返回它推送的诊断。"""
        uri = _file_uri(path)
        baseline = self._seq
        unchanged = self._digests.get(uri) == _digest(text)
        version = await self.sync(path, text)
        if unchanged:
            cached = self._published.get(uri)
            if cached is not None and (cached[1] is None or cached[1] >= version):
                return cached[2]
        return await self._await_publish(uri, version, baseline, signal)

    async def _await_publish(
        self, uri: str, version: int, baseline: int, signal: CancelToken | None
    ) -> tuple[Diagnostic, ...]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._settings.timeout_seconds
        while True:
            published = self._published.get(uri)
            if published is not None:
                seq, published_version, items = published
                if seq > baseline and (published_version is None or published_version >= version):
                    return items
            if not self.alive:
                # 进程已经退出：再等到超时只会把一个明确原因拖成"超时"。
                raise LspServerGone(self._gone_message("语言服务器在分析期间退出"))
            if signal is not None and signal.cancelled:
                raise OperationAborted("diagnostics aborted")
            if loop.time() >= deadline:
                raise LspTimeout("textDocument/publishDiagnostics", self._settings.timeout_seconds)
            await asyncio.sleep(_POLL_SECONDS)

    # --------------------------------------------------------------- 查询动作

    async def definition(
        self, path: str, line: int, column: int, *, signal: CancelToken | None = None
    ) -> list[Location]:
        result = await self._request(
            "textDocument/definition",
            _position_params(path, line, column),
            signal=signal,
        )
        return locations_from_wire(result)

    async def references(
        self, path: str, line: int, column: int, *, signal: CancelToken | None = None
    ) -> list[Location]:
        params = _position_params(path, line, column)
        params["context"] = {"includeDeclaration": True}
        result = await self._request("textDocument/references", params, signal=signal)
        return locations_from_wire(result)

    async def document_symbols(
        self, path: str, *, signal: CancelToken | None = None
    ) -> list[Symbol]:
        result = await self._request(
            "textDocument/documentSymbol",
            {"textDocument": {"uri": _file_uri(path)}},
            signal=signal,
        )
        return symbols_from_document_wire(result)

    async def workspace_symbols(
        self, query: str, *, signal: CancelToken | None = None
    ) -> list[Symbol]:
        result = await self._request("workspace/symbol", {"query": query}, signal=signal)
        return symbols_from_workspace_wire(result)

    # ------------------------------------------------------------- 读与分发

    async def _read_loop(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            return
        stream = process.stdout
        try:
            while True:
                self._dispatch(await _read_message(stream))
        except asyncio.CancelledError:
            raise
        except (LspError, asyncio.IncompleteReadError, ConnectionResetError, OSError) as exc:
            self._gone_reason = str(exc) or type(exc).__name__
            self._fail_pending(self._gone_message("语言服务器连接中断"))

    def _dispatch(self, message: dict[str, JsonValue]) -> None:
        method = message.get("method")
        request_id = message.get("id")
        if isinstance(method, str):
            if request_id is not None:
                # 服务器发来的请求（注册能力、创建工作进度、读配置）。规范允许回 null，
                # 回得越少越不容易踩到各家的私有约定；主要作用是别让它等在那里。
                self._schedule_reply(request_id)
                return
            self._handle_notification(method, message.get("params"))
            return
        if isinstance(request_id, int):
            future = self._pending.get(request_id)
            if future is not None and not future.done():
                future.set_result(message)

    def _schedule_reply(self, request_id: JsonValue) -> None:
        task = asyncio.create_task(self._send({"jsonrpc": "2.0", "id": request_id, "result": None}))
        self._replies.add(task)
        task.add_done_callback(self._replies.discard)

    def _handle_notification(self, method: str, params: JsonValue) -> None:
        if method != "textDocument/publishDiagnostics" or not isinstance(params, dict):
            return
        uri = params.get("uri")
        if not isinstance(uri, str):
            return
        self._seq += 1
        path = path_from_uri(uri)
        raw_items = params.get("diagnostics")
        items = (
            tuple(diagnostic_from_wire(path, item) for item in raw_items)
            if isinstance(raw_items, list)
            else ()
        )
        version_value = params.get("version")
        version = version_value if isinstance(version_value, int) else None
        self._published[uri] = (self._seq, version, items)

    def _fail_pending(self, reason: str) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        for future in pending:
            if not future.done():
                future.set_exception(LspServerGone(reason))

    async def _stderr_loop(self) -> None:
        process = self._process
        if process is None or process.stderr is None:
            return
        while True:
            line = await process.stderr.readline()
            if not line:
                return
            self._stderr.append(line.decode("utf-8", errors="replace").rstrip())

    def _gone_message(self, prefix: str) -> str:
        pieces = [f"{prefix}（{self._settings.name}）"]
        if self._gone_reason:
            pieces.append(self._gone_reason)
        tail = self.stderr_tail
        if tail:
            pieces.append(f"stderr: {tail}")
        return "；".join(pieces)

    def __repr__(self) -> str:
        state = "alive" if self.alive else "dead"
        return f"LspClient({self._settings.name!r}, root={self._root!r}, {state})"


async def _read_message(stream: asyncio.StreamReader) -> dict[str, JsonValue]:
    """读一条 LSP 帧。头部按规范逐行解析，只认 ``Content-Length``。"""
    length: int | None = None
    while True:
        try:
            line = await stream.readline()
        except ValueError as exc:
            raise LspProtocolError(f"消息头部超长：{exc}") from exc
        if not line:
            raise LspServerGone("语言服务器关闭了输出")
        if len(line) > MAX_HEADER_LINE_BYTES:
            raise LspProtocolError(f"消息头部单行超过 {MAX_HEADER_LINE_BYTES} 字节")
        stripped = line.strip()
        if not stripped:
            break
        name, _, value = stripped.partition(b":")
        if name.strip().lower() == b"content-length":
            try:
                length = int(value.strip())
            except ValueError as exc:
                raise LspProtocolError(f"非法的 Content-Length：{value!r}") from exc
    if length is None:
        raise LspProtocolError("消息缺少 Content-Length 头部")
    if length <= 0 or length > MAX_MESSAGE_BYTES:
        raise LspProtocolError(f"消息长度 {length} 超出允许范围")
    return decode_message(await stream.readexactly(length))


def _client_capabilities() -> dict[str, JsonValue]:
    """只声明我们真的会用的能力。

    不声明 ``textDocument.diagnostic``（拉取诊断）：一旦声明，部分服务器就不再推送
    ``publishDiagnostics``，而推送是兼容面最广的那条路。
    """
    return {
        "workspace": {"workspaceFolders": True, "symbol": {}},
        "textDocument": {
            "publishDiagnostics": {"relatedInformation": True, "versionSupport": True},
            "definition": {"linkSupport": True},
            "references": {},
            "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
        },
    }


def _position_params(path: str, line: int, column: int) -> dict[str, JsonValue]:
    """工具层用 1 基行列，LSP 用 0 基；减一集中在这里做一次。"""
    return {
        "textDocument": {"uri": _file_uri(path)},
        "position": {"line": line - 1, "character": column - 1},
    }


def _response_error(method: str, error: JsonValue) -> LspResponseError:
    details: Mapping[str, JsonValue] = error if isinstance(error, dict) else {}
    code = details.get("code")
    text = details.get("message")
    return LspResponseError(
        method,
        code if isinstance(code, int) else 0,
        text if isinstance(text, str) else str(error),
    )


def _file_uri(path: str) -> str:
    """绝对路径 → ``file://`` URI，转义空格与中文。"""
    normalized = path.replace(os.sep, "/")
    if not normalized.startswith("/"):
        normalized = f"/{normalized}"
    return f"file://{quote(normalized, safe='/:@')}"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _kill_process_group(pid: int) -> None:
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except ProcessLookupError:
        return


__all__ = ["LspClient"]
