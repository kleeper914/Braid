"""``braid mcp``：查看服务器状态、授权远程服务器、删除本地令牌。

```bash
braid mcp status              # 每个服务器的传输、地址、信任与令牌状态
braid mcp login issue-tracker # 浏览器授权一次，令牌写进 ~/.braid/agent/mcp_oauth.json
braid mcp logout issue-tracker
```

## 为什么授权是一个独立命令

授权码流程需要浏览器与一次重定向回调，它不能塞进会话启动路径：``-p``/RPC 没有
终端可以打开浏览器，后台任务更没有。把它做成显式命令，启动路径就保持"只读配置、
只连已经授权的服务器"。令牌过期时运行中的会话会尝试刷新；刷新失败就把原因交给
``/mcp`` 与工具结果，让用户知道该回来跑一次 ``login``。

## 回调地址

监听 ``127.0.0.1`` 的随机端口，路径 ``/callback``。使用回环地址是 RFC 8252 对
本机应用的推荐做法：授权码只能被这台机器上的进程收到，不需要自定义 URL scheme。
"""

from __future__ import annotations

import asyncio
import secrets
import sys
import threading
import webbrowser
from collections.abc import Sequence
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import TracebackType
from typing import TextIO
from urllib.parse import parse_qs, urlparse

import httpx

from braid_coding_agent.commands import CommandError
from braid_coding_agent.mcp.config import LoadedMcpConfig, McpServerConfig, load_mcp_config
from braid_coding_agent.mcp.trust import is_trusted, load_trust
from braid_mcp import (
    AuthorizationServerMetadata,
    ClientRegistration,
    OAuthError,
    StoredAuthorization,
    TokenStore,
    build_authorization_url,
    create_pkce_pair,
    discover,
    exchange_authorization_code,
    register_client,
    token_store,
)

USAGE = """braid mcp <子命令> [服务器] [选项]
  管理 MCP 服务器：状态、OAuth 授权与令牌

子命令:
  status [服务器]        列出服务器、传输、信任与令牌状态
  login <服务器>         浏览器完成 OAuth 授权，把令牌写到本机
  logout <服务器>        删除本机保存的令牌

选项:
  --no-browser           只打印授权地址，不自动打开浏览器
  --timeout 秒           等待回调的超时（默认 300）
  --cwd PATH             工作目录（决定读哪个项目的 mcp.json）
  -h, --help             显示本帮助"""

#: 等待浏览器回调的默认超时。
LOGIN_TIMEOUT_S = 300.0
#: 授权页与令牌端点的网络超时。
OAUTH_HTTP_TIMEOUT_S = 30.0


async def run(argv: Sequence[str], *, agent_dir: Path, cwd: str, out: TextIO | None = None) -> int:
    """子命令入口。返回退出码；错误抛 :class:`CommandError`。"""
    stream = out if out is not None else sys.stdout
    command, name, no_browser, timeout, target_cwd = _parse(argv, cwd=cwd)
    if command == "help":
        print(USAGE, file=stream)
        return 0

    loaded = load_mcp_config(agent_dir, target_cwd)
    for message in loaded.errors:
        print(message, file=sys.stderr)
    if command == "status":
        _print_status(loaded, name, agent_dir=agent_dir, out=stream)
        return 0
    if name is None:
        raise CommandError(f"缺少服务器名。用法: braid mcp {command} <服务器>")
    server = loaded.servers.get(name)
    if server is None:
        known = ", ".join(sorted(loaded.servers)) or "（配置里没有服务器）"
        raise CommandError(f"未知 MCP 服务器: {name}（可用: {known}）")
    if command == "logout":
        removed = token_store(agent_dir).remove(name)
        print(
            f"已删除 {name} 的本地令牌" if removed else f"{name} 没有保存过令牌",
            file=stream,
        )
        return 0
    await _login(
        server,
        agent_dir=agent_dir,
        open_browser=not no_browser,
        timeout=timeout,
        out=stream,
    )
    return 0


# ------------------------------------------------------------------ 解析


def _parse(argv: Sequence[str], *, cwd: str) -> tuple[str, str | None, bool, float, str]:
    """返回 ``(子命令, 服务器名, 不打开浏览器, 超时, 工作目录)``。"""
    if not argv or argv[0] in ("-h", "--help"):
        return "help", None, False, LOGIN_TIMEOUT_S, cwd
    values = list(argv)
    command = values[0]
    if command not in ("status", "login", "logout"):
        raise CommandError(f"未知子命令: {command}。可用: status / login / logout")
    name: str | None = None
    no_browser = False
    timeout = LOGIN_TIMEOUT_S
    target_cwd = cwd
    index = 1
    while index < len(values):
        argument = values[index]
        if argument == "--no-browser":
            no_browser = True
        elif argument in ("-h", "--help"):
            return "help", None, False, LOGIN_TIMEOUT_S, cwd
        elif argument == "--timeout":
            timeout = _positive_float(_next(values, index, "--timeout"))
            index += 1
        elif argument == "--cwd":
            target_cwd = _next(values, index, "--cwd")
            index += 1
        elif argument.startswith("-"):
            raise CommandError(f"未知选项: {argument}")
        elif name is None:
            name = argument
        else:
            raise CommandError(f"多余的参数: {argument}")
        index += 1
    return command, name, no_browser, timeout, target_cwd


def _next(values: list[str], index: int, flag: str) -> str:
    if index + 1 >= len(values):
        raise CommandError(f"{flag} 需要一个值")
    return values[index + 1]


def _positive_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as error:
        raise CommandError(f"需要一个数字，收到 {value!r}") from error
    if parsed <= 0:
        raise CommandError("超时必须大于 0")
    return parsed


# ------------------------------------------------------------------ 状态


def _print_status(
    loaded: LoadedMcpConfig, only: str | None, *, agent_dir: Path, out: TextIO
) -> None:
    if only is not None and only not in loaded.servers:
        known = ", ".join(sorted(loaded.servers)) or "（配置里没有服务器）"
        raise CommandError(f"未知 MCP 服务器: {only}（可用: {known}）")
    if not loaded.servers:
        print(
            "没有配置 MCP 服务器（~/.braid/agent/mcp.json 或 <工作目录>/.braid/mcp.json）",
            file=out,
        )
        return
    store = token_store(agent_dir)
    records = load_trust(agent_dir)
    names = [only] if only is not None else sorted(loaded.servers)
    print(f"MCP 服务器（{len(names)} 个）：", file=out)
    for name in names:
        server = loaded.servers[name]
        trust = (
            "已信任"
            if server.trusted or is_trusted(records, server)
            else "未信任（首次连接会询问）"
        )
        print(f"  {name}  [{server.transport}] {server.endpoint}", file=out)
        print(f"    信任：{trust}", file=out)
        if server.transport != "http":
            continue
        if server.oauth is None:
            print("    OAuth：未配置", file=out)
            continue
        print(f"    OAuth：{_token_summary(store, name)}", file=out)


def _token_summary(store: TokenStore, name: str) -> str:
    stored = store.load(name)
    if stored is None:
        return "没有本地令牌（运行 braid mcp login " + name + "）"
    tokens = stored.tokens
    if tokens.expires_at is None:
        return "已授权（服务端未给过期时间）"
    if tokens.is_expired(skew_seconds=0):
        refresh = (
            "有 refresh_token，下次连接会尝试刷新" if tokens.refresh_token else "无 refresh_token"
        )
        return f"已过期（{refresh}）"
    expires = datetime.fromtimestamp(tokens.expires_at).strftime("%Y-%m-%d %H:%M")
    return f"已授权（{expires} 过期）"


# ------------------------------------------------------------------ 授权


async def _login(
    server: McpServerConfig,
    *,
    agent_dir: Path,
    open_browser: bool,
    timeout: float,
    out: TextIO,
) -> None:
    """走完发现 → 注册 → 授权码 + PKCE → 存令牌。"""
    oauth = server.oauth
    if server.transport != "http" or server.url is None:
        raise CommandError(f"{server.name} 是本地 stdio 服务器，不需要 OAuth 授权")
    if oauth is None:
        raise CommandError(
            f'{server.name} 没有配置 OAuth。在 mcp.json 的该条目里加 "oauth": true 后重试'
        )
    store = token_store(agent_dir)
    existing = store.load(server.name)
    async with httpx.AsyncClient(timeout=OAUTH_HTTP_TIMEOUT_S) as client:
        try:
            discovery = await discover(
                client,
                resource_url=server.url,
                authorization_server=oauth.authorization_server,
            )
        except OAuthError as error:
            raise CommandError(f"读取授权服务器元数据失败：{error}") from error
        metadata = discovery.metadata
        with _CallbackServer() as callback:
            registration = await _resolve_registration(
                client,
                metadata,
                existing=existing,
                oauth_client_id=oauth.client_id,
                oauth_client_secret=oauth.client_secret,
                scopes=oauth.scopes,
                redirect_uri=callback.redirect_uri,
            )
            verifier, challenge = create_pkce_pair()
            state = secrets.token_urlsafe(16)
            url = build_authorization_url(
                metadata,
                client_id=registration.client_id,
                redirect_uri=callback.redirect_uri,
                code_challenge=challenge,
                state=state,
                scopes=oauth.scopes or metadata.scopes_supported,
                resource=server.url,
            )
            print(f"在浏览器里完成 {server.name} 的授权：\n{url}", file=out)
            if open_browser:
                webbrowser.open(url)
            params = await callback.wait(timeout)
            if params is None:
                raise CommandError(
                    f"等待授权回调超时（{timeout:.0f} 秒）。重新运行 braid mcp login {server.name}"
                )
            if "error" in params:
                raise CommandError(f"授权被拒绝：{params['error'][0]}")
            if params.get("state", [""])[0] != state:
                raise CommandError("回调里的 state 不匹配，已放弃这次授权")
            code = params.get("code", [""])[0]
            if not code:
                raise CommandError("回调里没有授权码")
            try:
                tokens = await exchange_authorization_code(
                    client,
                    metadata,
                    code=code,
                    code_verifier=verifier,
                    client_id=registration.client_id,
                    client_secret=registration.client_secret,
                    redirect_uri=callback.redirect_uri,
                    resource=server.url,
                )
            except OAuthError as error:
                raise CommandError(f"换取令牌失败：{error}") from error
    store.save(
        server.name,
        StoredAuthorization(
            metadata=metadata,
            client=registration,
            tokens=tokens,
            resource=server.url,
        ),
    )
    print(f"已保存 {server.name} 的令牌（{token_store(agent_dir).path}）", file=out)


async def _resolve_registration(
    client: httpx.AsyncClient,
    metadata: AuthorizationServerMetadata,
    *,
    existing: StoredAuthorization | None,
    oauth_client_id: str | None,
    oauth_client_secret: str | None,
    scopes: tuple[str, ...],
    redirect_uri: str,
) -> ClientRegistration:
    """已有客户端就复用，配置里写了就用配置，否则动态注册。

    复用有条件：令牌文件里的注册信息必须属于同一台授权服务器。换了
    ``authorization_server`` 之后沿用旧 ``client_id`` 会被对端拒绝，错误还会发生在
    换票那一步，很难看出原因。
    """
    if oauth_client_id is not None:
        return ClientRegistration(client_id=oauth_client_id, client_secret=oauth_client_secret)
    if existing is not None and existing.metadata.issuer == metadata.issuer:
        return existing.client
    try:
        return await register_client(
            client,
            metadata,
            redirect_uris=(redirect_uri,),
            client_name="braid",
            scopes=scopes,
        )
    except OAuthError as error:
        raise CommandError(f"动态注册失败：{error}") from error


class _CallbackServer:
    """回环地址上的单次回调接收器。"""

    def __init__(self) -> None:
        self._params: dict[str, list[str]] | None = None
        self._ready = threading.Event()
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _callback_handler(self))
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, name="braid-mcp-oauth", daemon=True
        )

    @property
    def redirect_uri(self) -> str:
        port = int(self._httpd.server_address[1])
        return f"http://127.0.0.1:{port}/callback"

    def __enter__(self) -> _CallbackServer:
        self._thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    def complete(self, params: dict[str, list[str]]) -> None:
        if self._params is None:
            self._params = params
            self._ready.set()

    async def wait(self, timeout: float) -> dict[str, list[str]] | None:
        await asyncio.to_thread(self._ready.wait, timeout)
        return self._params


def _callback_handler(owner: _CallbackServer) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path != "/callback":
                self.send_error(404, "not found")
                return
            owner.complete(parse_qs(parsed.query))
            body = (
                "<html><meta charset='utf-8'><body>"
                "<h3>授权完成</h3><p>可以关闭这个页面，回到终端继续。</p>"
                "</body></html>"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


__all__ = ["LOGIN_TIMEOUT_S", "USAGE", "run"]
