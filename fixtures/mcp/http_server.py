"""测试用的 Streamable HTTP MCP 服务端：真实套接字、真实 SSE。

为什么不用 ``httpx.MockTransport``：这一层要验证的正是**线格式**——会话头怎么传、
SSE 怎么分帧、GET 监听流怎么存活、DELETE 什么时候发。MockTransport 把线格式换成
了函数调用，测出来的只是"我们自己怎么调自己"。

服务端只实现被测客户端会用到的那部分协议：initialize、ping、tools/list、
tools/call、通知与 DELETE。每个响应结束时关连接（HTTP/1.0 语义），SSE 流也一样。
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType
from typing import Any, cast

#: 服务端声明的协议版本。
PROTOCOL_VERSION = "2025-11-25"

DEFAULT_TOOLS: list[dict[str, Any]] = [
    {
        "name": "echo",
        "description": "回显文本",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "add",
        "description": "两数相加",
        "inputSchema": {
            "type": "object",
            "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
            "required": ["a", "b"],
        },
    },
]


class McpHttpServer:
    """一个跑在线程里的 MCP HTTP 服务端。"""

    def __init__(
        self,
        *,
        sse: bool = True,
        require_auth: str | None = None,
        session_required: bool = True,
        slow_call_seconds: float = 0.0,
    ) -> None:
        self.sse = sse
        self.require_auth = require_auth
        self.session_required = session_required
        self.slow_call_seconds = slow_call_seconds
        self.tools: list[dict[str, Any]] = [dict(tool) for tool in DEFAULT_TOOLS]
        self.requests: list[dict[str, Any]] = []
        self.headers_seen: list[dict[str, str]] = []
        self.deleted_sessions: list[str] = []
        self.sessions: set[str] = set()
        self.listen_opened = threading.Event()
        self._pushes: list[dict[str, Any]] = []
        self._push_lock = threading.Lock()
        self._stop = threading.Event()
        self._httpd: ThreadingHTTPServer | None = None
        self._handler = _make_handler(self)

    # ----------------------------------------------------------- 生命周期

    def start(self) -> None:
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler)
        httpd.daemon_threads = True
        self._httpd = httpd
        thread = threading.Thread(target=httpd.serve_forever, name="mcp-http-test", daemon=True)
        thread.start()

    @property
    def port(self) -> int:
        assert self._httpd is not None
        return int(self._httpd.server_address[1])

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    def stop(self) -> None:
        self._stop.set()
        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()

    def __enter__(self) -> McpHttpServer:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.stop()

    # --------------------------------------------------------------- 控制

    def add_tool(self, tool: dict[str, Any]) -> None:
        self.tools.append(dict(tool))

    def drop_sessions(self) -> None:
        """忘掉所有会话：之后的请求带旧会话头会得到 404（模拟服务端回收会话）。"""
        self.sessions.clear()

    def push(self, message: dict[str, Any]) -> None:
        """往 GET 监听流推一条消息。没有打开的流时先缓存。"""
        with self._push_lock:
            self._pushes.append(message)

    def wait_for_listen(self, timeout: float = 5.0) -> bool:
        return self.listen_opened.wait(timeout)

    def calls(self, method: str) -> list[dict[str, Any]]:
        return [record for record in self.requests if record.get("method") == method]

    # --------------------------------------------------------------- 分发

    def handle_message(
        self, message: dict[str, Any], session_id: str | None
    ) -> dict[str, Any] | None:
        """处理一条 JSON-RPC 消息。返回要回的响应；通知返回 ``None``。"""
        self.requests.append(message)
        method = message.get("method")
        request_id = message.get("id")
        if method == "initialize":
            self.sessions.add(session_id or "")
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": True}},
                    "serverInfo": {"name": "fake-http-server", "version": "1.0.0"},
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": request_id, "result": {}}
        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"tools": self.tools},
            }
        if method == "tools/call":
            params = message.get("params") or {}
            name = params.get("name")
            arguments = params.get("arguments") or {}
            if self.slow_call_seconds:
                time.sleep(self.slow_call_seconds)
            if name == "add":
                total = float(arguments.get("a", 0)) + float(arguments.get("b", 0))
                text = str(int(total)) if total.is_integer() else str(total)
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {"content": [{"type": "text", "text": text}]},
                }
            if name == "echo":
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {"content": [{"type": "text", "text": str(arguments.get("text"))}]},
                }
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "content": [{"type": "text", "text": f"unknown tool {name}"}],
                    "isError": True,
                },
            }
        if request_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def take_pushes(self) -> list[dict[str, Any]]:
        with self._push_lock:
            items = list(self._pushes)
            self._pushes.clear()
        return items

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()


def _make_handler(server: McpHttpServer) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, format: str, *args: Any) -> None:
            return

        # -------------------------------------------------------- 方法

        def do_POST(self) -> None:
            if self.path != "/mcp":
                self.send_error(404, "unknown path")
                return
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            server.headers_seen.append({key: value for key, value in self.headers.items()})
            try:
                message = json.loads(raw)
            except json.JSONDecodeError:
                self.send_error(400, "invalid json")
                return
            if not isinstance(message, dict):
                self.send_error(400, "expected object")
                return

            if server.require_auth is not None:
                expected = f"Bearer {server.require_auth}"
                if self.headers.get("Authorization") != expected:
                    self.send_response(401)
                    self.send_header(
                        "WWW-Authenticate",
                        'Bearer resource_metadata="http://127.0.0.1/.well-known/oauth-protected-resource"',
                    )
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

            session_id = self.headers.get("Mcp-Session-Id")
            method = message.get("method")
            if (
                server.session_required
                and session_id is not None
                and method != "initialize"
                and session_id not in server.sessions
            ):
                # 服务端已经不认这个会话：按规范回 404。
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if (
                server.session_required
                and method not in (None, "initialize")
                and self.headers.get("MCP-Protocol-Version") is None
            ):
                self.send_response(400)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            response = server.handle_message(message, session_id)
            if response is None:
                self.send_response(202)
                if session_id is not None:
                    self.send_header("Mcp-Session-Id", session_id)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            new_session = method == "initialize"
            if new_session:
                session_id = f"session-{len(server.sessions) + 1}"
                server.sessions.add(session_id)

            if server.sse:
                self._send_sse([response], session_id=session_id)
            else:
                body = json.dumps(response).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                if session_id is not None:
                    self.send_header("Mcp-Session-Id", session_id)
                self.end_headers()
                self.wfile.write(body)

        def do_GET(self) -> None:
            if "text/event-stream" not in (self.headers.get("Accept") or ""):
                self.send_error(406, "accept must include text/event-stream")
                return
            session_id = self.headers.get("Mcp-Session-Id")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            if session_id is not None:
                self.send_header("Mcp-Session-Id", session_id)
            self.end_headers()
            self.wfile.flush()
            server.listen_opened.set()
            while not server.stopping:
                for message in server.take_pushes():
                    self._write_event(message)
                time.sleep(0.02)
            self.close_connection = True

        def do_DELETE(self) -> None:
            session_id = self.headers.get("Mcp-Session-Id")
            if session_id is not None:
                server.deleted_sessions.append(session_id)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        # -------------------------------------------------------- 写出

        def _send_sse(self, messages: list[dict[str, Any]], *, session_id: str | None) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            if session_id is not None:
                self.send_header("Mcp-Session-Id", session_id)
            self.end_headers()
            for message in messages:
                self._write_event(message)
            self.close_connection = True

        def _write_event(self, message: dict[str, Any]) -> None:
            payload = json.dumps(message, ensure_ascii=False).encode()
            self.wfile.write(b"data: " + payload + b"\n\n")
            self.wfile.flush()

    return Handler


def iter_events(records: list[str]) -> Iterator[dict[str, Any]]:
    """把 SSE 文本切成消息对象（测试里对照用）。"""
    for record in records:
        for block in record.split("\n\n"):
            for line in block.splitlines():
                if line.startswith("data: "):
                    yield cast(dict[str, Any], json.loads(line[len("data: ") :]))
