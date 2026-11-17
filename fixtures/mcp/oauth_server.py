"""测试用的授权服务器：发现、动态注册、授权码 + PKCE、刷新令牌。

它按 RFC 8414 / RFC 7591 / RFC 7636 的最小可用子集实现，用来验证客户端真的会
走完这几步，而不是验证某段被替换掉的逻辑。
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType
from typing import Any
from urllib.parse import parse_qs, urlparse


class OAuthServer:
    """一个跑在线程里的授权服务器。"""

    def __init__(self, *, include_registration: bool = True, auth_code_ttl: float = 60.0) -> None:
        self.include_registration = include_registration
        self.auth_code_ttl = auth_code_ttl
        self.codes: dict[str, dict[str, Any]] = {}
        self.access_tokens: set[str] = set()
        self.refresh_tokens: dict[str, str] = {}
        self.registered_clients: list[dict[str, Any]] = []
        self.token_requests: list[dict[str, str]] = []
        self._httpd: ThreadingHTTPServer | None = None
        self._handler = _make_handler(self)

    # ----------------------------------------------------------- 生命周期

    def start(self) -> None:
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler)
        httpd.daemon_threads = True
        self._httpd = httpd
        threading.Thread(target=httpd.serve_forever, name="oauth-test", daemon=True).start()

    @property
    def port(self) -> int:
        assert self._httpd is not None
        return int(self._httpd.server_address[1])

    @property
    def issuer(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()

    def __enter__(self) -> OAuthServer:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.stop()

    # --------------------------------------------------------------- 状态

    def issue_code(self, *, challenge: str, redirect_uri: str) -> str:
        code = secrets.token_urlsafe(16)
        self.codes[code] = {
            "challenge": challenge,
            "redirect_uri": redirect_uri,
            "expires_at": time.time() + self.auth_code_ttl,
        }
        return code

    def issue_tokens(self) -> dict[str, Any]:
        access = secrets.token_urlsafe(24)
        refresh = secrets.token_urlsafe(24)
        self.access_tokens.add(access)
        self.refresh_tokens[refresh] = access
        return {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": 3600,
            "refresh_token": refresh,
            "scope": "mcp.read",
        }

    # --------------------------------------------------------------- 元数据

    def server_metadata(self) -> dict[str, Any]:
        metadata: dict[str, Any] = {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/authorize",
            "token_endpoint": f"{self.issuer}/token",
            "scopes_supported": ["mcp.read"],
            "code_challenge_methods_supported": ["S256"],
        }
        if self.include_registration:
            metadata["registration_endpoint"] = f"{self.issuer}/register"
        return metadata

    def resource_metadata(self) -> dict[str, Any]:
        return {
            "resource": f"{self.issuer}/mcp",
            "authorization_servers": [self.issuer],
            "scopes_supported": ["mcp.read"],
        }


def s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _make_handler(server: OAuthServer) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path.startswith("/.well-known/oauth-protected-resource"):
                self._json(200, server.resource_metadata())
                return
            if parsed.path.startswith("/.well-known/oauth-authorization-server"):
                self._json(200, server.server_metadata())
                return
            if parsed.path == "/authorize":
                query = parse_qs(parsed.query)
                challenge = (query.get("code_challenge") or [""])[0]
                redirect_uri = (query.get("redirect_uri") or [""])[0]
                state = (query.get("state") or [""])[0]
                if not challenge or not redirect_uri:
                    self._json(400, {"error": "invalid_request"})
                    return
                code = server.issue_code(challenge=challenge, redirect_uri=redirect_uri)
                location = f"{redirect_uri}?code={code}&state={state}"
                self.send_response(302)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            parsed = urlparse(self.path)
            if parsed.path == "/register":
                body = json.loads(raw or b"{}")
                server.registered_clients.append(body)
                self._json(
                    201,
                    {
                        "client_id": f"client-{len(server.registered_clients)}",
                        "token_endpoint_auth_method": "none",
                    },
                )
                return
            if parsed.path == "/token":
                form = {key: values[0] for key, values in parse_qs(raw.decode()).items()}
                server.token_requests.append(form)
                self._token(form)
                return
            self._json(404, {"error": "not_found"})

        def _token(self, form: dict[str, str]) -> None:
            grant = form.get("grant_type")
            if grant == "authorization_code":
                entry = server.codes.pop(form.get("code", ""), None)
                if entry is None:
                    self._json(400, {"error": "invalid_grant"})
                    return
                if entry["expires_at"] < time.time():
                    self._json(400, {"error": "invalid_grant", "error_description": "expired"})
                    return
                if entry["redirect_uri"] != form.get("redirect_uri"):
                    self._json(400, {"error": "invalid_grant"})
                    return
                if s256(form.get("code_verifier", "")) != entry["challenge"]:
                    self._json(
                        400,
                        {"error": "invalid_grant", "error_description": "pkce verification failed"},
                    )
                    return
                self._json(200, server.issue_tokens())
                return
            if grant == "refresh_token":
                refresh = form.get("refresh_token", "")
                if refresh not in server.refresh_tokens:
                    self._json(400, {"error": "invalid_grant"})
                    return
                server.refresh_tokens.pop(refresh)
                self._json(200, server.issue_tokens())
                return
            self._json(400, {"error": "unsupported_grant_type"})

        def _json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


__all__ = ["OAuthServer", "s256"]
