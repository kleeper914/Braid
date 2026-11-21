"""一个按 PyPI JSON API 形状回包的测试服务器。

``braid upgrade`` 用 ``GET <索引>/<包名>/json`` 读 ``info.version`` 与
``info.requires_python``。这件事只能在真套接字上验证：要断言的是"发出去的路径对不对、
404 与 requires_python 不兼容各自怎么处置"，用替换运输层的方式只能测到"我们怎么调自己"。
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType
from typing import Any
from urllib.parse import urlparse

#: 服务器认的包名。与 ``braid_coding_agent.commands.upgrade.PACKAGE_NAME`` 一致。
PACKAGE = "braid-coding-agent"


class PypiIndex:
    """线程里的一份最小索引。``version`` 与 ``requires_python`` 可在启动前后改。"""

    def __init__(self, *, version: str = "0.2.0", requires_python: str | None = ">=3.12") -> None:
        self.version = version
        self.requires_python = requires_python
        #: 非 ``None`` 时所有请求都回这个状态码，用来测失败路径。
        self.forced_status: int | None = None
        self.requests: list[str] = []
        self._httpd: ThreadingHTTPServer | None = None
        self._handler = _make_handler(self)

    def start(self) -> PypiIndex:
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler)
        httpd.daemon_threads = True
        self._httpd = httpd
        threading.Thread(target=httpd.serve_forever, name="pypi-test", daemon=True).start()
        return self

    @property
    def base(self) -> str:
        assert self._httpd is not None, "服务器还没启动"
        return f"http://127.0.0.1:{self._httpd.server_address[1]}"

    def payload(self) -> dict[str, Any]:
        info: dict[str, Any] = {"name": PACKAGE, "version": self.version}
        if self.requires_python is not None:
            info["requires_python"] = self.requires_python
        return {"info": info, "releases": {self.version: []}}

    def stop(self) -> None:
        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()

    def __enter__(self) -> PypiIndex:
        return self.start()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.stop()


def _make_handler(server: PypiIndex) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            server.requests.append(path)
            if server.forced_status is not None:
                self._body(b'{"detail":"forced"}', status=server.forced_status)
                return
            if path == f"/{PACKAGE}/json":
                self._body(json.dumps(server.payload()).encode())
                return
            self._body(b'{"detail":"not found"}', status=404)

        def _body(self, payload: bytes, *, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    return Handler


__all__ = ["PACKAGE", "PypiIndex"]
