"""``braid mcp``：配置服务器、查看状态与处理 OAuth 授权。

```bash
braid mcp add fs -- npx -y @modelcontextprotocol/server-filesystem .
braid mcp list
braid mcp get fs
braid mcp remove fs
braid mcp login issue-tracker
braid mcp logout issue-tracker
```

``add`` 与 ``remove`` 只改 ``mcp.json`` 里的一项，保留其它顶层字段；``list`` 默认
只读配置与缓存，``--check`` 才会启动进程或连接远程服务。``login`` 需要浏览器与
回环回调，它不能塞进会话启动路径，所以是一条显式命令。
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import secrets
import sys
import threading
import webbrowser
from collections.abc import Sequence
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import TracebackType
from typing import NoReturn, TextIO
from urllib.parse import parse_qs, urlparse

import httpx

from braid_ai.types import JsonValue
from braid_coding_agent.commands import CommandError
from braid_coding_agent.mcp.cache import CatalogCache
from braid_coding_agent.mcp.config import (
    LoadedMcpConfig,
    McpServerConfig,
    load_mcp_config,
    validate_remote_url,
)
from braid_coding_agent.mcp.config_store import (
    SERVERS_KEY,
    ConfigStoreError,
    McpScope,
    config_path,
    read_document,
    remove_server,
    upsert_server,
)
from braid_coding_agent.mcp.runtime import McpRuntime
from braid_coding_agent.mcp.trust import (
    is_trusted,
    load_trust,
    save_trust,
    server_fingerprint,
)
from braid_coding_agent.settings import McpSettings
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
  管理 MCP 服务器：添加、查看、删除与 OAuth 授权

子命令:
  add <服务器>           写入一个服务器条目
  list                   列出已配置服务器（status 同义）
  get <服务器>           查看配置、缓存与令牌状态
  remove <服务器>        删除条目，并清理令牌、信任记录与缓存
  login <服务器>         浏览器完成 OAuth 授权，把令牌写到本机
  logout <服务器>        删除本机保存的令牌

add 的传输:
  --command CMD --arg VALUE ...      stdio：启动本机进程（也可用 `-- CMD ARG...`）
  --url URL                          http / sse：远程 Streamable HTTP 或旧版 SSE
  --transport ws --url ws://...      WebSocket

add 的其它选项:
  --scope global|project             写入 ~/.braid/mcp.json 或 <cwd>/.braid/mcp.json
  --env KEY=VALUE                    stdio 进程环境，可重复
  --header "Name: value"             远程请求头，可重复
  --oauth                            启用 OAuth（http / sse）
  --oauth-scope SCOPE                请求的 scope，可重复
  --loading lazy|eager               全局加载方式
  --eager-tool NAME                  单个工具预加载，可重复
  --disable-tool NAME                单个工具不注册，可重复
  --allow / --ask / --deny PATTERN   调用策略，可重复
  --timeout 秒 / --connect-timeout 秒
  --trusted                          跳过首次连接的风险确认
  --disabled                         写入但默认不连接
  --force                            覆盖同名条目

list / get:
  --check                            连接一次并显示真实状态
  --trust                            --check 时连接未信任的服务器

通用:
  --cwd PATH                         工作目录（决定读哪个项目的 mcp.json）
  -h, --help                         显示本帮助"""

#: 等待浏览器回调的默认超时。
LOGIN_TIMEOUT_S = 300.0
#: 授权页与令牌端点的网络超时。
OAUTH_HTTP_TIMEOUT_S = 30.0


class _Parser(argparse.ArgumentParser):
    """参数错误抛 :class:`CommandError`，由 CLI 统一翻成退出码。"""

    def error(self, message: str) -> NoReturn:
        raise CommandError(message)


async def run(argv: Sequence[str], *, agent_dir: Path, cwd: str, out: TextIO | None = None) -> int:
    """子命令入口。返回退出码；错误抛 :class:`CommandError`。"""
    stream = out if out is not None else sys.stdout
    values = list(argv)
    if not values or values[0] in ("-h", "--help"):
        print(USAGE, file=stream)
        return 0
    trailing: list[str] = []
    if "--" in values:
        index = values.index("--")
        trailing = values[index + 1 :]
        values = values[:index]
    values = _keep_dashed_values(values)
    args = _parser().parse_args(values)
    if getattr(args, "help", False) or args.command is None:
        print(USAGE, file=stream)
        return 0
    target_cwd = args.cwd or cwd
    if args.command == "add":
        _run_add(args, trailing, agent_dir=agent_dir, cwd=target_cwd, out=stream)
        return 0
    if args.command in ("list", "status"):
        await _run_list(args, agent_dir=agent_dir, cwd=target_cwd, out=stream)
        return 0
    if args.command == "get":
        await _run_get(args, agent_dir=agent_dir, cwd=target_cwd, out=stream)
        return 0
    if args.command == "remove":
        _run_remove(args, agent_dir=agent_dir, cwd=target_cwd, out=stream)
        return 0
    if args.command == "logout":
        removed = token_store(agent_dir).remove(args.name)
        print(
            f"已删除 {args.name} 的本地令牌" if removed else f"{args.name} 没有保存过令牌",
            file=stream,
        )
        return 0
    await _run_login(
        args,
        agent_dir=agent_dir,
        cwd=target_cwd,
        out=stream,
    )
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="braid mcp", add_help=False, allow_abbrev=False)
    sub = parser.add_subparsers(dest="command")

    add = sub.add_parser("add", add_help=False, allow_abbrev=False)
    add.add_argument("name")
    add.add_argument("--transport", choices=("stdio", "http", "sse", "ws"))
    add.add_argument("--command", dest="server_command")
    add.add_argument("--arg", dest="server_args", action="append", default=[])
    add.add_argument("--url")
    add.add_argument("--env", action="append", default=[])
    add.add_argument("--header", action="append", default=[])
    add.add_argument("--scope", choices=("global", "project"), default="global")
    add.add_argument("--loading", choices=("lazy", "eager"))
    add.add_argument("--timeout", type=_positive_number)
    add.add_argument("--connect-timeout", type=_positive_number)
    add.add_argument("--description")
    add.add_argument("--server-cwd")
    add.add_argument("--trusted", action="store_true")
    add.add_argument("--disabled", action="store_true")
    add.add_argument("--oauth", action="store_true")
    add.add_argument("--oauth-client-id")
    add.add_argument("--oauth-client-secret")
    add.add_argument("--oauth-scope", action="append", default=[])
    add.add_argument("--oauth-server")
    add.add_argument("--disable-tool", action="append", default=[])
    add.add_argument("--eager-tool", action="append", default=[])
    add.add_argument("--allow", action="append", default=[])
    add.add_argument("--ask", action="append", default=[])
    add.add_argument("--deny", action="append", default=[])
    add.add_argument("--force", action="store_true")
    _add_common(add)

    for name in ("list", "status"):
        listing = sub.add_parser(name, add_help=False, allow_abbrev=False)
        listing.add_argument("--check", action="store_true")
        listing.add_argument("--trust", action="store_true")
        _add_common(listing)

    get = sub.add_parser("get", add_help=False, allow_abbrev=False)
    get.add_argument("name")
    get.add_argument("--check", action="store_true")
    get.add_argument("--trust", action="store_true")
    _add_common(get)

    remove = sub.add_parser("remove", add_help=False, allow_abbrev=False)
    remove.add_argument("name")
    remove.add_argument("--scope", choices=("global", "project"))
    _add_common(remove)

    login = sub.add_parser("login", add_help=False, allow_abbrev=False)
    login.add_argument("name")
    login.add_argument("--no-browser", action="store_true")
    login.add_argument("--timeout", type=_positive_number, default=LOGIN_TIMEOUT_S)
    _add_common(login)

    logout = sub.add_parser("logout", add_help=False, allow_abbrev=False)
    logout.add_argument("name")
    _add_common(logout)
    return parser


#: 这些选项后面的值可能以连字符开头（例如 ``--arg -y``），argparse 会当成新选项。
_VALUE_FLAGS = ("--arg", "--env", "--header")
#: 出现在值位置说明用户漏了参数，留给 argparse 报错。
_OPTION_NAMES = frozenset(
    {
        "--transport",
        "--command",
        "--arg",
        "--url",
        "--env",
        "--header",
        "--scope",
        "--loading",
        "--timeout",
        "--connect-timeout",
        "--description",
        "--server-cwd",
        "--trusted",
        "--disabled",
        "--oauth",
        "--oauth-client-id",
        "--oauth-client-secret",
        "--oauth-scope",
        "--oauth-server",
        "--disable-tool",
        "--eager-tool",
        "--allow",
        "--ask",
        "--deny",
        "--force",
        "--cwd",
        "--check",
        "--trust",
        "--no-browser",
        "-h",
        "--help",
    }
)


def _keep_dashed_values(values: list[str]) -> list[str]:
    """把 ``--arg -y`` 改写成 ``--arg=-y``，让以连字符开头的值原样进入配置。"""
    result: list[str] = []
    index = 0
    while index < len(values):
        item = values[index]
        if (
            item in _VALUE_FLAGS
            and index + 1 < len(values)
            and values[index + 1] not in _OPTION_NAMES
        ):
            result.append(f"{item}={values[index + 1]}")
            index += 2
            continue
        result.append(item)
        index += 1
    return result


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--cwd")
    parser.add_argument("-h", "--help", action="store_true")


def _positive_number(text: str) -> float:
    try:
        value = float(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"需要一个数字，收到 {text!r}") from error
    if value <= 0:
        raise argparse.ArgumentTypeError("超时必须大于 0")
    return value


# ------------------------------------------------------------------ 添加


def _run_add(
    args: argparse.Namespace,
    trailing: list[str],
    *,
    agent_dir: Path,
    cwd: str,
    out: TextIO,
) -> None:
    """构造一条 ``mcpServers`` 条目并写回配置文件。"""
    command: str | None = args.server_command
    url: str | None = args.url
    transport: str | None = args.transport
    arguments = list(args.server_args)

    if trailing:
        if command is not None or url is not None:
            raise CommandError("`--` 后面的命令与 --command / --url 只能给一种")
        command = trailing[0]
        arguments.extend(trailing[1:])
    if command is not None and url is not None:
        raise CommandError("command（stdio）与 url（远程）只能给一个")
    if command is None and url is None:
        raise CommandError("缺少 --command 或 --url（也可用 `-- CMD ARG...`）")

    if command is not None:
        if not command.strip():
            raise CommandError("--command 不能为空")
        if transport not in (None, "stdio"):
            raise CommandError(f"command 只能配 stdio，收到 {transport}")
        transport = "stdio"
    else:
        if transport is None:
            transport = "http"
        if transport == "stdio":
            raise CommandError("url 不能配 stdio；请用 http、sse 或 ws")

    entry: dict[str, JsonValue] = {"type": transport}
    if transport == "stdio":
        entry["command"] = command
        if arguments:
            entry["args"] = [str(item) for item in arguments]
        if args.server_cwd is not None:
            entry["cwd"] = args.server_cwd
        if args.header or args.oauth or args.oauth_scope or args.oauth_client_id:
            raise CommandError("headers 与 oauth 只用于远程服务器")
        env = _pairs(args.env, separator="=", flag="--env")
        if env:
            entry["env"] = env
    else:
        if arguments:
            raise CommandError("--arg 只用于 stdio；远程服务器没有启动参数")
        if args.env or args.server_cwd is not None:
            raise CommandError("--env 与 --server-cwd 只用于 stdio")
        assert url is not None
        problem = validate_remote_url(url, transport)  # type: ignore[arg-type]
        if problem is not None:
            raise CommandError(problem)
        entry["url"] = url
        headers = _headers(args.header)
        if headers:
            entry["headers"] = headers
        oauth = _oauth_entry(args, transport)
        if oauth is not None:
            entry["oauth"] = oauth

    if args.loading is not None:
        entry["loading"] = args.loading
    if args.timeout is not None:
        entry["timeout"] = _json_number(args.timeout)
    if args.connect_timeout is not None:
        entry["connectTimeout"] = _json_number(args.connect_timeout)
    if args.description:
        entry["description"] = args.description
    if args.trusted:
        entry["trusted"] = True
    if args.disabled:
        entry["enabled"] = False
    tools = _tool_settings(args.disable_tool, args.eager_tool)
    if tools:
        entry["tools"] = tools
    permissions = _permissions(args.allow, args.ask, args.deny)
    if permissions:
        entry["permissions"] = permissions

    scope: McpScope = args.scope
    try:
        path = upsert_server(agent_dir, cwd, scope, args.name, entry, replace=args.force)
    except ConfigStoreError as exc:
        raise CommandError(str(exc)) from exc
    print(f"已添加 {args.name} [{transport}]（{scope}）：{path}", file=out)


def _oauth_entry(args: argparse.Namespace, transport: str) -> dict[str, JsonValue] | None:
    wants = args.oauth or bool(
        args.oauth_client_id or args.oauth_client_secret or args.oauth_scope or args.oauth_server
    )
    if not wants:
        return None
    if transport == "ws":
        raise CommandError("WebSocket 传输的 OAuth 尚未接线；请改用 http 或 sse")
    oauth: dict[str, JsonValue] = {}
    if args.oauth_client_id:
        oauth["client_id"] = args.oauth_client_id
    if args.oauth_client_secret:
        oauth["client_secret"] = args.oauth_client_secret
    if args.oauth_scope:
        oauth["scopes"] = [str(scope) for scope in args.oauth_scope]
    if args.oauth_server:
        oauth["authorization_server"] = args.oauth_server
    return oauth


def _pairs(values: list[str], *, separator: str, flag: str) -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {}
    for item in values:
        key, found, value = item.partition(separator)
        if not found or not key.strip():
            raise CommandError(f"{flag} 需要 KEY{separator}VALUE，收到 {item!r}")
        result[key.strip()] = value
    return result


def _headers(values: list[str]) -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {}
    for item in values:
        name, found, value = item.partition(":")
        if not found or not name.strip():
            raise CommandError(f'--header 需要 "Name: value"，收到 {item!r}')
        result[name.strip()] = value.strip()
    return result


def _tool_settings(disabled: list[str], eager: list[str]) -> dict[str, JsonValue]:
    tools: dict[str, JsonValue] = {}
    for name in disabled:
        if not name:
            raise CommandError("--disable-tool 需要一个工具名")
        tools[name] = {"enabled": False}
    for name in eager:
        if not name:
            raise CommandError("--eager-tool 需要一个工具名")
        current = tools.get(name)
        if isinstance(current, dict):
            current["eager"] = True
        else:
            tools[name] = {"eager": True}
    return tools


def _permissions(allow: list[str], ask: list[str], deny: list[str]) -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {}
    if allow:
        result["allow"] = [str(pattern) for pattern in allow]
    if ask:
        result["ask"] = [str(pattern) for pattern in ask]
    if deny:
        result["deny"] = [str(pattern) for pattern in deny]
    return result


def _json_number(value: float) -> int | float:
    return int(value) if value.is_integer() else value


# ------------------------------------------------------------------ 列表与详情


async def _run_list(args: argparse.Namespace, *, agent_dir: Path, cwd: str, out: TextIO) -> None:
    loaded = _load_effective(agent_dir, cwd)
    scopes = _scope_entries(agent_dir, cwd)
    if not loaded.servers:
        print(
            "没有配置 MCP 服务器（~/.braid/mcp.json 或 <工作目录>/.braid/mcp.json）",
            file=out,
        )
        return
    store = token_store(agent_dir)
    records = load_trust(agent_dir)
    cache = CatalogCache(agent_dir)
    names = sorted(loaded.servers)
    print(f"MCP 服务器（{len(names)} 个）：", file=out)
    for name in names:
        server = loaded.servers[name]
        scope = scopes[name][0] if name in scopes else "global"
        enabled = "启用" if server.enabled else "禁用"
        print(f"  {name}  [{server.transport}]  {scope}  {enabled}", file=out)
        print(f"    {server.endpoint}", file=out)
        trust = (
            "已信任"
            if server.trusted or is_trusted(records, server)
            else "未信任（首次连接会询问）"
        )
        print(f"    信任：{trust}", file=out)
        if server.transport in ("http", "sse") and server.oauth is not None:
            print(f"    OAuth：{_token_summary(store, name)}", file=out)
        elif server.transport in ("http", "sse", "ws"):
            print("    OAuth：未配置", file=out)
        _print_cache(cache, server, out=out)
    if args.check:
        await _check_servers(
            list(loaded.servers.values()),
            agent_dir=agent_dir,
            cwd=cwd,
            trust_all=args.trust,
            out=out,
        )


async def _run_get(args: argparse.Namespace, *, agent_dir: Path, cwd: str, out: TextIO) -> None:
    loaded = _load_effective(agent_dir, cwd)
    server = loaded.servers.get(args.name)
    if server is None:
        known = ", ".join(sorted(loaded.servers)) or "（配置里没有服务器）"
        raise CommandError(f"未知 MCP 服务器: {args.name}（可用: {known}）")
    scopes = _scope_entries(agent_dir, cwd)
    scope, path, raw = scopes.get(args.name, ("global", config_path(agent_dir, cwd, "global"), {}))
    print(f"{args.name}  [{server.transport}]  来源：{path}（{scope}）", file=out)
    print(f"  地址：{server.endpoint}", file=out)
    print(f"  启用：{'是' if server.enabled else '否'}", file=out)
    print(
        f"  超时：调用 {server.timeout_s:g} 秒"
        + (
            f" · 连接 {server.connect_timeout_s:g} 秒"
            if server.connect_timeout_s is not None
            else ""
        ),
        file=out,
    )
    print(f"  配置：\n{json.dumps(_redact_entry(raw), ensure_ascii=False, indent=4)}", file=out)
    _print_cache(CatalogCache(agent_dir), server, out=out)
    if server.transport in ("http", "sse") and server.oauth is not None:
        print(f"  OAuth：{_token_summary(token_store(agent_dir), args.name)}", file=out)
    if args.check:
        await _check_servers(
            [server],
            agent_dir=agent_dir,
            cwd=cwd,
            trust_all=args.trust,
            out=out,
        )


def _print_cache(cache: CatalogCache, server: McpServerConfig, *, out: TextIO) -> None:
    cached = cache.get(server.name, server_fingerprint(server))
    if cached is None:
        print("    缓存：无（连接成功后写入工具目录）", file=out)
        return
    print(
        f"    缓存：{len(cached.tool_names)} 个工具 · "
        f"{len(cached.resource_uris)} 个资源 · {len(cached.prompt_names)} 个提示词"
        + (f"（{cached.updated_at}）" if cached.updated_at else ""),
        file=out,
    )
    if cached.tool_names:
        print(f"    工具：{', '.join(cached.tool_names)}", file=out)


async def _check_servers(
    servers: Sequence[McpServerConfig],
    *,
    agent_dir: Path,
    cwd: str,
    trust_all: bool,
    out: TextIO,
) -> None:
    records = load_trust(agent_dir)
    selected: list[McpServerConfig] = []
    for server in servers:
        if not server.enabled:
            continue
        if trust_all or server.trusted or is_trusted(records, server):
            selected.append(server)
    skipped = [
        server.name
        for server in servers
        if server.enabled and not (trust_all or server.trusted or is_trusted(records, server))
    ]
    if not selected:
        print("连接检查：没有可检查的服务器", file=out)
        if skipped:
            print(f"  未信任，跳过：{', '.join(skipped)}（加 --trust）", file=out)
        return
    print("连接检查：", file=out)
    runtime = McpRuntime(
        selected,
        cwd=cwd,
        agent_dir=agent_dir,
        settings=McpSettings(),
        close_on_session_shutdown=False,
    )
    try:
        await runtime.connect()
        for status in runtime.statuses():
            line = (
                f"  {status.name}: {status.state} · {status.tool_count} 个工具"
                f" · {status.resource_count} 个资源 · {status.prompt_count} 个提示词"
            )
            if status.error:
                line += f"\n    最近错误：{' '.join(status.error.split())}"
            print(line, file=out)
    finally:
        await runtime.close()
    if skipped:
        print(f"  未信任，跳过：{', '.join(skipped)}（加 --trust）", file=out)


def _scope_entries(
    agent_dir: Path, cwd: str
) -> dict[str, tuple[McpScope, Path, dict[str, JsonValue]]]:
    """服务器名 → 最高优先级文件里的原始条目。"""
    entries: dict[str, tuple[McpScope, Path, dict[str, JsonValue]]] = {}
    for scope in ("global", "project"):
        path = config_path(agent_dir, cwd, scope)
        if not path.is_file():
            continue
        try:
            document = read_document(path)
        except ConfigStoreError as exc:
            print(str(exc), file=sys.stderr)
            continue
        raw = document.get(SERVERS_KEY, {})
        if not isinstance(raw, dict):
            continue
        for name, entry in raw.items():
            if isinstance(entry, dict):
                entries[str(name)] = (scope, path, entry)
    return entries


def _load_effective(agent_dir: Path, cwd: str) -> LoadedMcpConfig:
    loaded = load_mcp_config(agent_dir, cwd)
    for message in loaded.errors:
        print(message, file=sys.stderr)
    return loaded


_SENSITIVE = ("authorization", "token", "secret", "password", "api-key", "apikey", "credential")


def _redact_entry(entry: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """打印配置前遮住请求头、环境变量与 client_secret 里的凭证。"""
    copy_entry = copy.deepcopy(entry)
    headers = copy_entry.get("headers")
    if isinstance(headers, dict):
        for key, value in headers.items():
            if isinstance(value, str) and _looks_secret(key, value):
                headers[key] = "***"
    env = copy_entry.get("env")
    if isinstance(env, dict):
        for key, value in env.items():
            if isinstance(value, str) and _looks_secret(key, value):
                env[key] = "***"
    oauth = copy_entry.get("oauth")
    if isinstance(oauth, dict) and isinstance(oauth.get("client_secret"), str):
        oauth["client_secret"] = "***"
    return copy_entry


def _looks_secret(name: str, value: str) -> bool:
    if "${" in value:
        return False
    lowered = name.lower()
    return any(word in lowered for word in _SENSITIVE)


# ------------------------------------------------------------------ 删除


def _run_remove(args: argparse.Namespace, *, agent_dir: Path, cwd: str, out: TextIO) -> None:
    scopes: tuple[McpScope, ...] = ("project", "global") if args.scope is None else (args.scope,)
    removed: tuple[McpScope, Path] | None = None
    for scope in scopes:
        try:
            path = config_path(agent_dir, cwd, scope)
            if remove_server(agent_dir, cwd, scope, args.name):
                removed = (scope, path)
                break
        except ConfigStoreError as exc:
            raise CommandError(str(exc)) from exc
    if removed is None:
        raise CommandError(f"配置里没有服务器 {args.name}")
    scope, path = removed
    CatalogCache(agent_dir).remove(args.name)
    token_store(agent_dir).remove(args.name)
    records = load_trust(agent_dir)
    if records.pop(args.name, None) is not None:
        save_trust(agent_dir, records)
    print(f"已删除 {args.name}（{scope}）：{path}", file=out)


# ------------------------------------------------------------------ 授权


async def _run_login(args: argparse.Namespace, *, agent_dir: Path, cwd: str, out: TextIO) -> None:
    loaded = _load_effective(agent_dir, cwd)
    server = loaded.servers.get(args.name)
    if server is None:
        known = ", ".join(sorted(loaded.servers)) or "（配置里没有服务器）"
        raise CommandError(f"未知 MCP 服务器: {args.name}（可用: {known}）")
    await _login(
        server,
        agent_dir=agent_dir,
        open_browser=not args.no_browser,
        timeout=args.timeout,
        out=out,
    )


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
    if server.transport == "ws":
        raise CommandError("WebSocket 传输的 OAuth 尚未接线；请改用 http 或 sse")
    if server.transport not in ("http", "sse") or server.url is None:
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
