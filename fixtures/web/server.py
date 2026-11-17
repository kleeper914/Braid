"""测试用的内容服务器：网页、重定向、二进制、搜索三个 provider 的响应。

``webfetch`` 与 ``websearch`` 的行为都要在真套接字上验证：重定向要真的发 302，
内容类型要真的出现在响应头里，搜索 provider 要真的按各自的 wire 形状回包。用
``httpx.MockTransport`` 替换掉这些，测到的只是「我们怎么调自己」。

服务器全部跑在 ``127.0.0.1``：``webfetch`` 默认拒绝私有地址，因此抓取用例要么
在配置里打开 ``allow_private_hosts``，要么断言拒绝——两种都在这台服务器上测。
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType
from typing import Any
from urllib.parse import parse_qs, urlparse

#: 网页里埋的哨兵字符串：断言正文真的被转换过。
CANARY = "braid-canary-42"
#: 网页标题。
TITLE = "示例文档页"

PAGE_HTML = f"""<!DOCTYPE html>
<html lang="zh">
<head>
  <title>{TITLE}</title>
  <style>.hidden {{ display: none }}</style>
  <script>window.secret = "script-should-not-appear";</script>
</head>
<body>
  <h1>安装说明</h1>
  <p>先安装依赖，然后运行命令。哨兵值：{CANARY}。</p>
  <ul>
    <li>第一步</li>
    <li>第二步</li>
  </ul>
  <pre>braid --version
braid mcp status</pre>
  <p>更多内容见 <a href="/details">详情页</a>。</p>
</body>
</html>
"""

RSS_TEMPLATE = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel>
  <title>搜索结果</title>
  <item>
    <title>Python 官方文档</title>
    <link>https://docs.python.org/3/</link>
    <description>&lt;b&gt;Python&lt;/b&gt; 语言参考与教程</description>
  </item>
  <item>
    <title>Braid 项目</title>
    <link>https://example.com/braid</link>
    <description>Agent Harness 客户端</description>
  </item>
</channel></rss>
"""


class ContentServer:
    """一个线程里的内容服务器。"""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self._httpd: ThreadingHTTPServer | None = None
        self._handler = _make_handler(self)

    def start(self) -> None:
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler)
        httpd.daemon_threads = True
        self._httpd = httpd
        threading.Thread(target=httpd.serve_forever, name="web-test", daemon=True).start()

    @property
    def port(self) -> int:
        assert self._httpd is not None
        return int(self._httpd.server_address[1])

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def url(self, path: str) -> str:
        return f"{self.base}{path}"

    def stop(self) -> None:
        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()

    def __enter__(self) -> ContentServer:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.stop()

    def record(self, entry: dict[str, Any]) -> None:
        self.requests.append(entry)

    def paths(self) -> list[str]:
        return [str(entry["path"]) for entry in self.requests]


def _make_handler(server: ContentServer) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            server.record(
                {
                    "method": "GET",
                    "path": parsed.path,
                    "query": parsed.query,
                    "headers": dict(self.headers),
                }
            )
            if parsed.path == "/page.html":
                self._body(PAGE_HTML.encode(), "text/html; charset=utf-8")
                return
            if parsed.path == "/plain.txt":
                self._body(f"纯文本内容 {CANARY}\n第二行\n".encode(), "text/plain; charset=utf-8")
                return
            if parsed.path == "/data.json":
                self._body(json.dumps({"canary": CANARY}).encode(), "application/json")
                return
            if parsed.path == "/image.png":
                self._body(b"\x89PNG\r\n\x1a\n" + bytes(range(64)), "image/png")
                return
            if parsed.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/page.html")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if parsed.path == "/redirect-private":
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if parsed.path == "/redirect-loop":
                self.send_response(302)
                self.send_header("Location", "/redirect-loop")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if parsed.path == "/missing":
                self._body(b"not found here", "text/plain; charset=utf-8", status=404)
                return
            if parsed.path == "/big":
                filler = "<p>" + ("x" * 200) + "</p>"
                self._body(
                    ("<html><body>" + filler * 400 + "</body></html>").encode(),
                    "text/html; charset=utf-8",
                )
                return
            if parsed.path == "/search":
                query = parse_qs(parsed.query)
                if query.get("format") == ["rss"]:
                    self._body(RSS_TEMPLATE.encode(), "application/rss+xml; charset=utf-8")
                    return
            if parsed.path == "/brave":
                token = self.headers.get("X-Subscription-Token")
                if token != "brave-key":
                    self._body(b'{"error":"unauthorized"}', "application/json", status=401)
                    return
                payload = {
                    "web": {
                        "results": [
                            {
                                "title": "Brave 结果",
                                "url": "https://example.com/brave",
                                "description": "<b>Brave</b> 摘要",
                            }
                        ]
                    }
                }
                self._body(json.dumps(payload).encode(), "application/json")
                return
            self._body(b"no such page", "text/plain; charset=utf-8", status=404)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            server.record(
                {
                    "method": "POST",
                    "path": parsed.path,
                    "query": parsed.query,
                    "headers": dict(self.headers),
                    "body": raw,
                }
            )
            if parsed.path == "/tavily":
                if self.headers.get("Authorization") != "Bearer tavily-key":
                    self._body(b'{"error":"unauthorized"}', "application/json", status=401)
                    return
                payload = {
                    "results": [
                        {
                            "title": "Tavily 结果",
                            "url": "https://example.com/tavily",
                            "content": "Tavily 的正文片段",
                        }
                    ]
                }
                self._body(json.dumps(payload).encode(), "application/json")
                return
            self._body(b"no such endpoint", "text/plain; charset=utf-8", status=404)

        def _body(self, payload: bytes, content_type: str, *, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    return Handler


__all__ = ["CANARY", "PAGE_HTML", "TITLE", "ContentServer"]
