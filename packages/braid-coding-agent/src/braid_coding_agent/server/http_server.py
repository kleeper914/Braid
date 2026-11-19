"""标准库 HTTP 适配器：把 ``http.server`` 的请求折成路由调用，把结果写回去。

## 为什么用线程而不是 ASGI

会话的全部状态活在一个 asyncio 事件循环上；HTTP 请求来自另一批线程。适配器做
的只有一件事：把处理函数投递到那个循环上执行，等在请求线程里拿结果。SSE 反向
走：事件在循环上产生，投进订阅者的线程安全队列，请求线程按帧写出。

不引入 ASGI 服务器是一个取舍：少一条依赖链、少一套生命周期，代价是并发模型
要自己写。这个文件就是那点代价，全部约四百行。

## 协议细节

- **HTTP/1.1 必须自己给长度**：普通响应写 ``Content-Length``，SSE 用
  ``Transfer-Encoding: chunked``。两者都不给，客户端会一直等下一条响应。
- **请求体上限**：``Content-Length`` 超过 :data:`MAX_REQUEST_BYTES` 直接 413。
  没有这条限制，一个 ``Content-Length: 10G`` 的请求会把内存吃光。
- **写失败就是客户端断开**：SSE 的 ``BrokenPipeError`` / ``ConnectionResetError``
  按断开处理，不记成服务端错误。
- **认证**：``Authorization: Bearer <token>``，比较用 ``secrets.compare_digest``。
  ``/health`` 不需要令牌，供进程管理器探活；其余路径一律要。

## 错误映射

处理函数抛 ``ApiError`` 就按它的状态码返回；其余异常记一条 traceback，返回 500。
HTTP 是进程边界：一条请求的缺陷不该让整个服务退出，也不该让连接悬着。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import threading
from collections.abc import Callable, Coroutine, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Final
from urllib.parse import parse_qsl, unquote, urlsplit

from braid_coding_agent.modes.lifecycle import TerminationHandler

from .errors import ApiError
from .router import Frame, HttpRequest, RequestContext, Response, SseStream, Transport
from .service import Service

logger = logging.getLogger(__name__)

__all__ = ["BraidHTTPServer", "create_http_server", "run_http_service"]

#: 单个请求体的字节上限。图片用 base64 传输，给到 32MB。
MAX_REQUEST_BYTES: Final[int] = 32 * 1024 * 1024

#: 不需要令牌的路径。
PUBLIC_PATHS: Final[frozenset[str]] = frozenset({"/health"})


class LoopBridge:
    """把协程投递到会话所在的事件循环，并在请求线程里等结果。"""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def run(self, coroutine: Coroutine[Any, Any, Transport], *, timeout: float) -> Transport:
        """执行一个协程。超时会取消它，循环不会留下一个还在跑的孤儿。"""
        if self._loop.is_closed():
            raise ApiError(503, "shutting_down", "服务正在关闭")
        future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        try:
            return future.result(timeout=timeout)
        except TimeoutError:
            future.cancel()
            raise ApiError(504, "timeout", f"请求超过 {timeout:.0f} 秒仍未完成") from None


class BraidHTTPServer(ThreadingHTTPServer):
    """带服务对象的线程化 HTTP 服务器。

    ``daemon_threads``：进程退出时不等正在挂着的 SSE 连接。``allow_reuse_address``
    让测试反复在同一个端口上启停。
    """

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        *,
        service: Service,
        bridge: LoopBridge,
        token: str | None,
        cors_origins: tuple[str, ...] = (),
    ) -> None:
        super().__init__(address, _RequestHandler)
        self.service = service
        self.bridge = bridge
        self.token = token
        self.cors_origins = cors_origins

    def handle_error(self, request: object, client_address: object) -> None:
        """连接层面的异常走日志，不直接往 stderr 打裸 traceback。

        客户端在 SSE 中途断开是正常事件；标准库的默认实现会把它打成一段以
        ``Exception occurred during processing of request from`` 开头的堆栈，
        与真正的服务端缺陷混在一起。真正的处理缺陷在 ``_dispatch`` 里已经记过。
        """
        logger.debug("连接处理异常: %s", client_address, exc_info=True)


class _RequestHandler(BaseHTTPRequestHandler):
    """一条请求一份实例。``server`` 的类型由 :class:`BraidHTTPServer` 保证。"""

    protocol_version = "HTTP/1.1"
    server_version = "braid"
    sys_version = ""

    # ------------------------------------------------------------ 方法分发

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def do_OPTIONS(self) -> None:
        """CORS 预检。没有配置 ``--cors-origin`` 时也返回 204，只是不带允许头。"""
        self.send_response(204)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        """访问日志走 logging，不直接写 stderr——stdout 要给监听地址那一行。"""
        logger.debug("%s - %s", self.address_string(), format % args)

    def finish(self) -> None:
        """收尾时刷缓冲。客户端已经断开就没有什么可刷的了。

        标准库在 ``finish`` 里 ``flush``，连接被对端重置时抛 ``ConnectionResetError``；
        那会被 ``socketserver`` 当作处理异常打印一段堆栈。SSE 客户端关页面就是这种
        情况，属于正常断开。
        """
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            super().finish()

    # -------------------------------------------------------------- 主流程

    def _dispatch(self, method: str) -> None:
        server = self._braid
        split = urlsplit(self.path)
        path = unquote(split.path or "/")
        query = dict(parse_qsl(split.query, keep_blank_values=False))
        try:
            body = self._read_body()
            if path not in PUBLIC_PATHS:
                self._require_token(server)
            found = server.service.router.match(method, path)
            if found is None:
                allowed = server.service.router.allowed_methods(path)
                if allowed:
                    self._write_json(
                        405,
                        {
                            "error": {
                                "code": "method_not_allowed",
                                "message": f"支持: {', '.join(allowed)}",
                            }
                        },
                        extra_headers={"Allow": ", ".join(allowed)},
                    )
                    return
                raise ApiError(404, "not_found", f"没有这条路由: {method} {path}")
            route, params = found
            request = HttpRequest(
                method=method,
                path=path,
                query=query,
                headers={key.lower(): value for key, value in self.headers.items()},
                body=body,
            )
            context = RequestContext(
                request=request,
                params=params,
                service=server.service,
                route=route,
            )

            async def call() -> Transport:
                return await route.handler(context)

            transport = server.bridge.run(call(), timeout=route.timeout)
            if isinstance(transport, SseStream):
                self._write_sse(transport)
            else:
                self._write_response(transport)
        except ApiError as exc:
            self._write_json(exc.status, exc.to_wire())
        except (BrokenPipeError, ConnectionResetError):
            # 客户端在响应写完之前断开：记录即可，没有可写的连接了。
            logger.debug("客户端提前断开: %s %s", method, path)
        except Exception as exc:
            # 进程边界：一条请求的处理缺陷记一条 traceback 返回 500，服务继续。
            logger.exception("HTTP 处理失败: %s %s", method, path)
            self._write_json(
                500, {"error": {"code": "internal", "message": str(exc) or type(exc).__name__}}
            )

    @property
    def _braid(self) -> BraidHTTPServer:
        server = self.server
        assert isinstance(server, BraidHTTPServer)
        return server

    def _read_body(self) -> bytes:
        """读请求体。超过上限直接 413，不把它读进内存。"""
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return b""
        try:
            length = int(raw_length)
        except ValueError:
            raise ApiError(400, "bad_request", f"Content-Length 不是整数: {raw_length}") from None
        if length < 0:
            raise ApiError(400, "bad_request", "Content-Length 不能是负数")
        if length > MAX_REQUEST_BYTES:
            raise ApiError(413, "payload_too_large", f"请求体超过 {MAX_REQUEST_BYTES} 字节")
        return self.rfile.read(length)

    def _require_token(self, server: BraidHTTPServer) -> None:
        """校验 Bearer Token。没有配置令牌时放行（只监听本机时的默认行为）。"""
        expected = server.token
        if expected is None:
            return
        header = self.headers.get("Authorization", "")
        scheme, _, value = header.partition(" ")
        if scheme.lower() != "bearer" or not secrets.compare_digest(value.strip(), expected):
            raise ApiError(401, "unauthorized", "缺少或无效的 Bearer Token")

    # -------------------------------------------------------------- 写响应

    def _write_response(self, response: Response) -> None:
        """JSON 响应。204 不写响应体。"""
        if response.status == 204:
            self.send_response(204)
            self._send_cors_headers()
            for key, value in response.headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._write_json(response.status, response.body, extra_headers=response.headers)

    def _write_json(
        self,
        status: int,
        body: Any,
        *,
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if extra_headers is not None:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _write_sse(self, stream: SseStream) -> None:
        """SSE：chunked 传输，逐帧写出。

        ``on_close`` 放在 ``finally``：客户端断开、服务端关闭、写响应头失败，三条
        路径都要把订阅者摘掉，否则会话里会留下一个永远不会被读的队列。写响应头也
        放在 ``try`` 里面：客户端可能在响应开始之前就断开。
        """
        started = False
        try:
            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("Transfer-Encoding", "chunked")
            for key, value in stream.headers.items():
                self.send_header(key, value)
            self.end_headers()
            started = True
            for frame in stream.frames:
                self._write_chunk(_encode_frame(frame))
        except (BrokenPipeError, ConnectionResetError):
            logger.debug("SSE 客户端断开")
        finally:
            if stream.on_close is not None:
                stream.on_close()
        if not started:
            return
        # 结束分块。客户端已经走了就没什么可写的了。
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self._write_chunk(b"")
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self._write_chunk(b"")

    def _write_chunk(self, data: bytes) -> None:
        """一个 HTTP chunk。``wfile`` 是无缓冲的，写完即上线路。"""
        self.wfile.write(f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n")

    def _send_cors_headers(self) -> None:
        """配置了 ``--cors-origin`` 时补允许头。``*`` 表示任何来源。"""
        origins = self._braid.cors_origins
        if not origins:
            return
        request_origin = self.headers.get("Origin")
        allowed: str | None = None
        if "*" in origins:
            allowed = "*"
        elif request_origin is not None and request_origin in origins:
            allowed = request_origin
        if allowed is None:
            return
        self.send_header("Access-Control-Allow-Origin", allowed)
        self.send_header(
            "Access-Control-Allow-Headers", "authorization, content-type, last-event-id"
        )
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header("Access-Control-Max-Age", "600")


def _encode_frame(frame: Frame) -> bytes:
    """一帧 SSE → 字节。

    ``event`` 为 ``None`` 时写成注释行：SSE 规范里以 ``:`` 开头的行是注释，浏览器
    的 ``EventSource`` 会忽略它，但 TCP 上确实有数据，中间设备因此不会掐连接。
    """
    if frame.event is None:
        return b": keepalive\n\n"
    lines: list[str] = []
    if frame.id is not None:
        lines.append(f"id: {frame.id}")
    lines.append(f"event: {frame.event}")
    for line in frame.data.split("\n"):
        lines.append(f"data: {line}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def create_http_server(
    *,
    service: Service,
    loop: asyncio.AbstractEventLoop,
    host: str,
    port: int,
    token: str | None,
    cors_origins: tuple[str, ...] = (),
) -> BraidHTTPServer:
    """建服务器并绑定端口。``port=0`` 由系统分配，``server_address`` 里读实际端口。"""
    return BraidHTTPServer(
        (host, port),
        service=service,
        bridge=LoopBridge(loop),
        token=token,
        cors_origins=cors_origins,
    )


async def run_http_service(
    *,
    service: Service,
    host: str,
    port: int,
    token: str | None,
    cors_origins: tuple[str, ...] = (),
    on_listening: Callable[[BraidHTTPServer], None] | None = None,
) -> int:
    """启动服务直到收到终止信号。

    :param on_listening: 启动完成后的回调。CLI 用它打印监听地址；测试用它拿到
        ``port=0`` 分配到的端口。
    """
    loop = asyncio.get_running_loop()
    server = create_http_server(
        service=service,
        loop=loop,
        host=host,
        port=port,
        token=token,
        cors_origins=cors_origins,
    )
    thread = threading.Thread(target=server.serve_forever, name="braid-http", daemon=True)
    thread.start()
    if on_listening is not None:
        on_listening(server)

    handler = TerminationHandler()
    handler.install()
    exit_code = 0
    try:
        if handler.installed:
            await handler.wait()
            exit_code = handler.exit_code
        else:
            # 装不上信号处理器（例如在非主线程里跑测试）时，只能等被别人停掉。
            await asyncio.Event().wait()
    finally:
        handler.close()
        # 先停接受循环，再释放会话：SSE 订阅者收到"断开"哨兵后才能把结束分块写出去，
        # 反过来（先关 socket）会让它们撞上一个已经关掉的连接。
        await asyncio.to_thread(server.shutdown)
        await service.close()
        server.server_close()
    return exit_code
