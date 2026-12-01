"""旧版 HTTP+SSE 的测试服务端：GET 事件流 + POST 消息。

只实现``braid_mcp``需要的最小闭环：收到 GET 后先发 ``endpoint`` 帧，POST 的处理
结果写回同一条事件流。JSON-RPC 分发复用 ``http_server.McpHttpServer``。
"""

from __future__ import annotations

import json
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from http_server import McpHttpServer


class McpSseServer:
    """单会话的旧版 MCP SSE 服务端。"""

    def __init__(self) -> None:
        self.protocol = McpHttpServer()
        self._queues: list[queue.Queue[str | None]] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._httpd: ThreadingHTTPServer | None = None

    @property
    def url(self) -> str:
        assert self._httpd is not None
        return f"http://127.0.0.1:{self._httpd.server_address[1]}/sse"

    def start(self) -> None:
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                if urlparse(self.path).path != "/sse":
                    self.send_error(404, "unknown path")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(b"event: endpoint\ndata: /messages?session=1\n\n")
                self.wfile.flush()
                channel: queue.Queue[str | None] = queue.Queue()
                with server._lock:
                    server._queues.append(channel)
                try:
                    while not server._stop.is_set():
                        try:
                            payload = channel.get(timeout=0.1)
                        except queue.Empty:
                            continue
                        if payload is None:
                            break
                        self.wfile.write(f"event: message\ndata: {payload}\n\n".encode())
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    with server._lock:
                        server._queues.remove(channel)

            def do_POST(self) -> None:
                if urlparse(self.path).path != "/messages":
                    self.send_error(404, "unknown path")
                    return
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                try:
                    message = json.loads(raw)
                except json.JSONDecodeError:
                    self.send_error(400, "invalid json")
                    return
                if not isinstance(message, dict):
                    self.send_error(400, "expected object")
                    return
                response = server.protocol.handle_message(message, "sse-1")
                if response is not None:
                    payload = json.dumps(response, ensure_ascii=False)
                    with server._lock:
                        channels = list(server._queues)
                    for channel in channels:
                        channel.put(payload)
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        httpd.daemon_threads = True
        self._httpd = httpd
        threading.Thread(target=httpd.serve_forever, name="mcp-sse-test", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            channels = list(self._queues)
        for channel in channels:
            channel.put(None)
        httpd, self._httpd = self._httpd, None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()

    def __enter__(self) -> McpSseServer:
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.stop()
