"""MCP 服务器配置：读 ``mcp.json``，产出 stdio、http、sse 或 ws 的连接参数。

文件形状沿用其它 MCP 客户端的 ``mcpServers`` 对象，已经有配置的人可以直接复制过来：

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "."]
    },
    "local-db": {
      "type": "stdio",
      "command": "uvx",
      "args": ["mcp-server-sqlite"],
      "env": { "DB": "${DB_PATH}" }
    },
    "issue-tracker": {
      "type": "http",
      "url": "https://mcp.example.com/mcp",
      "headers": { "X-Tenant": "${TENANT_ID}" },
      "oauth": { "scopes": ["issues.read"] },
      "timeout": 30,
      "loading": "lazy",
      "tools": { "create_issue": { "enabled": false } },
      "permissions": { "allow": ["get_*"], "ask": ["create_*"], "deny": ["delete_*"] }
    }
  }
}
```

读取顺序：``~/.braid/mcp.json``（全局）→ ``<cwd>/.braid/mcp.json``（项目）。
项目配置里同名条目**整体替换**全局条目：项目内改一个命令参数，不该出现"全局的
args 拼上项目的 args"这种谁也说不清的合并结果。

## 传输字段是互斥的

``command`` 与 ``url`` 恰好给一个。混用（例如远程地址配 ``env``）在读配置阶段就
报错：这些字段在另一种传输里没有含义，静默忽略只会让人以为设置生效了。

``type`` 可以不写，按字段推断；写了就必须与字段一致。

``http`` 与 ``sse`` 使用 ``http/https`` 地址，``ws`` 使用 ``ws/wss`` 地址。

## 远程地址的安全默认值

``https`` 之外只接受回环地址上的 ``http``：Bearer 令牌与工具参数在明文连接上等于
公开的。想连局域网里的明文服务，请自己架一层 TLS 代理——"我知道我在做什么"这句
话不该由一份被复制来的配置文件替你写。

## ``${NAME}`` 展开

``env``、``args``、``headers`` 与 ``oauth`` 的字符串字段里的 ``${NAME}`` 从进程环境
取值，取不到就把该条目记为错误。凭证写进 ``mcp.json`` 会在仓库里留痕，展开是让
"配置进版本库、密钥进环境"成立的唯一方式。不做 ``!command`` 形式的命令替换：从
配置文件里执行任意命令，等于让一份被复制来的配置直接获得代码执行权。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from braid_ai.types import JsonValue
from braid_coding_agent.netsafe import is_loopback

#: 全局配置文件（相对 ``~/.braid``）。
GLOBAL_CONFIG_NAME = "mcp.json"
#: 项目配置目录（相对工作目录）。
PROJECT_CONFIG_DIR = ".braid"
#: 单条请求的默认超时（秒）。
DEFAULT_TIMEOUT_SECONDS = 60.0

type McpTransportKind = Literal["stdio", "http", "sse", "ws"]

#: 支持的传输类型。
TRANSPORT_NAMES: tuple[McpTransportKind, ...] = ("stdio", "http", "sse", "ws")

#: 使用 ``url`` 的传输。
REMOTE_TRANSPORTS: frozenset[McpTransportKind] = frozenset({"http", "sse", "ws"})

_ENV_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_OAUTH_KEYS = frozenset({"client_id", "client_secret", "scopes", "authorization_server"})


@dataclass(slots=True)
class McpOAuthConfig:
    """远程服务器的 OAuth 设置。全为空表示「自动发现 + 动态注册」。"""

    #: 服务器已经分配过客户端时写它，跳过动态注册。
    client_id: str | None = None
    #: 公开客户端通常没有 secret；有就一起带上。
    client_secret: str | None = None
    #: 请求的 scope。留空用授权服务器元数据里的建议值。
    scopes: tuple[str, ...] = ()
    #: 授权服务器地址。留空按受保护资源元数据发现。
    authorization_server: str | None = None


@dataclass(slots=True)
class McpToolConfig:
    """单个工具的覆盖设置。``eager`` 为空表示跟随服务器与全局默认。"""

    enabled: bool = True
    eager: bool | None = None


@dataclass(slots=True)
class McpPermissionConfig:
    """服务器级与工具级调用策略。模式匹配使用 ``fnmatch``，按工具原名匹配。"""

    allow: tuple[str, ...] = ()
    ask: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()


@dataclass(slots=True)
class McpServerConfig:
    """一个 MCP 服务器的连接参数。

    ``timeout_s`` 是**单条请求**的超时，不是连接超时：握手、``tools/list``、
    ``tools/call`` 各自计时，服务端发进度通知会重新计时（见 ``McpClient._arm_timeout``）。
    """

    name: str
    transport: McpTransportKind = "stdio"
    #: stdio：要启动的命令。
    command: str | None = None
    args: tuple[str, ...] = ()
    cwd: str | None = None
    env: dict[str, str] = field(default_factory=dict[str, str])
    #: HTTP：服务端地址。
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict[str, str])
    oauth: McpOAuthConfig | None = None
    description: str | None = None
    timeout_s: float = DEFAULT_TIMEOUT_SECONDS
    #: 配置里是否显式写了 ``timeout``。没有写时由全局 ``mcp.call_timeout_s`` 决定。
    timeout_explicit: bool = True
    #: 建立连接与握手的上限。空表示用全局 ``mcp.connect_timeout_s``。
    connect_timeout_s: float | None = None
    #: 配置里显式写了 ``"trusted": true``。没有它就要走一次风险确认（见 ``mcp/trust.py``）。
    trusted: bool = False
    #: ``enabled: false`` 的服务器仍留在配置里，状态显示为 ``disabled``。
    enabled: bool = True
    #: 工具加载方式。空表示用全局 ``mcp.loading``。
    loading: Literal["lazy", "eager"] | None = None
    #: 工具名 → 覆盖设置。被禁用的工具不注册，也不进入搜索目录。
    tool_settings: dict[str, McpToolConfig] = field(default_factory=dict[str, McpToolConfig])
    #: 调用策略。与连接信任分开：信任回答"能不能连"，策略回答"调用放不放行"。
    permissions: McpPermissionConfig | None = None

    @property
    def timeout_ms(self) -> float:
        """``braid_mcp`` 用毫秒表达超时。"""
        return self.timeout_s * 1000

    @property
    def endpoint(self) -> str:
        """给人看的一行：stdio 是命令行，HTTP 是地址。"""
        if self.transport in REMOTE_TRANSPORTS:
            return self.url or ""
        return " ".join((self.command or "", *self.args)).strip()


@dataclass(slots=True)
class LoadedMcpConfig:
    """两个配置文件合并后的结果。

    用 ``errors`` 收错误、不抛异常：一条写坏的服务器条目不该让整个进程起不来，其余
    条目照常连接，写坏的那条在 stderr 上说清楚。文件本身不是 JSON 也归到这里，因为它
    同样只影响 MCP 这一块能力。
    """

    servers: dict[str, McpServerConfig] = field(default_factory=dict[str, McpServerConfig])
    errors: list[str] = field(default_factory=list[str])
    sources: list[str] = field(default_factory=list[str])


def load_mcp_config(agent_dir: Path, cwd: str) -> LoadedMcpConfig:
    """读全局与项目配置。两个文件都不存在时返回空结果，不算错误。"""
    loaded = LoadedMcpConfig()
    _read_into(agent_dir / GLOBAL_CONFIG_NAME, loaded)
    _read_into(Path(cwd) / PROJECT_CONFIG_DIR / GLOBAL_CONFIG_NAME, loaded)
    return loaded


def _read_into(path: Path, loaded: LoadedMcpConfig) -> None:
    """读一个文件并并进 ``loaded``。项目文件覆盖同名全局条目。"""
    if not path.is_file():
        return
    try:
        # utf-8-sig：某些编辑器保存时会带 BOM，json 解析器不认它。
        payload: JsonValue = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        loaded.errors.append(f"{path}: 无法读取 MCP 配置：{exc}")
        return
    servers, errors = parse_mcp_document(payload, source=path)
    loaded.errors.extend(errors)
    loaded.servers.update(servers)
    loaded.sources.append(str(path))


def parse_mcp_document(
    payload: JsonValue, *, source: Path
) -> tuple[dict[str, McpServerConfig], list[str]]:
    """把一份 ``mcpServers`` 文档解析成配置表与错误列表。

    单条目校验失败只丢这一条：一个二十个服务器的配置里写错一个名字，
    另外十九个仍然可用。
    """
    if not isinstance(payload, dict):
        return {}, [f"{source}: MCP 配置必须是 JSON 对象"]
    raw_servers = payload.get("mcpServers", {})
    if not isinstance(raw_servers, dict):
        return {}, [f"{source}: mcpServers 必须是对象"]

    servers: dict[str, McpServerConfig] = {}
    errors: list[str] = []
    for name, entry in raw_servers.items():
        if not name:
            errors.append(f"{source}: 服务器名不能为空")
            continue
        config, error = _parse_server(name, entry, source=source)
        if config is not None:
            servers[name] = config
        if error is not None:
            errors.append(error)
    return servers, errors


def _parse_server(
    name: str, entry: JsonValue, *, source: Path
) -> tuple[McpServerConfig | None, str | None]:
    """校验并折叠一条服务器配置。返回 ``(配置, 错误)``，两者至多一个非空。"""
    where = f"{source}: 服务器 {name}"
    if not isinstance(entry, dict):
        return None, f"{where}: 必须是对象"
    raw_enabled = entry.get("enabled", True)
    if not isinstance(raw_enabled, bool):
        return None, f"{where}: enabled 必须是 true 或 false"

    raw_url = entry.get("url")
    raw_command = entry.get("command")
    if raw_url is not None and raw_command is not None:
        return None, f"{where}: command（stdio）与 url（远程）只能给一个"
    if raw_url is None and raw_command is None:
        return None, f"{where}: 缺少 command 或 url"

    declared_type = entry.get("type")
    if declared_type is not None and declared_type not in TRANSPORT_NAMES:
        allowed = "、".join(f'"{item}"' for item in TRANSPORT_NAMES)
        return None, f"{where}: type 只支持 {allowed}，收到 {declared_type!r}"
    transport: McpTransportKind
    if raw_url is not None:
        transport = declared_type if declared_type in REMOTE_TRANSPORTS else "http"
        if declared_type == "stdio":
            return None, f"{where}: type 与字段不一致（url 不能配 stdio）"
    else:
        transport = "stdio"
        if declared_type is not None and declared_type != "stdio":
            return None, f"{where}: type 与字段不一致（command 只能配 stdio）"

    if transport == "stdio":
        return _parse_stdio_server(name, entry, where=where, source=source, enabled=raw_enabled)
    return _parse_remote_server(
        name,
        entry,
        where=where,
        source=source,
        transport=transport,
        enabled=raw_enabled,
    )


def _parse_stdio_server(
    name: str,
    entry: dict[str, JsonValue],
    *,
    where: str,
    source: Path,
    enabled: bool,
) -> tuple[McpServerConfig | None, str | None]:
    command = entry.get("command")
    if not isinstance(command, str) or not command.strip():
        return None, f"{where}: 缺少 command"
    for key in ("headers", "oauth"):
        if key in entry:
            return None, f"{where}: {key} 只用于 url 形式的远程服务器"

    raw_args = entry.get("args", [])
    if not isinstance(raw_args, list):
        return None, f"{where}: args 必须是字符串数组"
    args: list[str] = []
    for index, item in enumerate(raw_args):
        if not isinstance(item, str):
            return None, f"{where}: args 必须是字符串数组"
        expanded, error = _expand(item, server=name, where=f"args[{index}]", source=source)
        if error is not None:
            return None, error
        args.append(expanded)

    raw_env = entry.get("env", {})
    if not isinstance(raw_env, dict):
        return None, f"{where}: env 必须是对象"
    env: dict[str, str] = {}
    for key, value in raw_env.items():
        if not isinstance(value, str):
            return None, f"{where}: env.{key} 必须是字符串"
        expanded, error = _expand(value, server=name, where=f"env.{key}", source=source)
        if error is not None:
            return None, error
        env[str(key)] = expanded

    raw_cwd = entry.get("cwd")
    if raw_cwd is not None and not isinstance(raw_cwd, str):
        return None, f"{where}: cwd 必须是字符串"

    common, error = _parse_common(entry, where=where)
    if error is not None:
        return None, error
    assert common is not None
    return (
        McpServerConfig(
            name=name,
            transport="stdio",
            command=command,
            args=tuple(args),
            cwd=raw_cwd,
            env=env,
            description=common.description,
            timeout_s=common.timeout_s,
            timeout_explicit=common.timeout_explicit,
            connect_timeout_s=common.connect_timeout_s,
            trusted=common.trusted,
            enabled=enabled,
            loading=common.loading,
            tool_settings=common.tool_settings,
            permissions=common.permissions,
        ),
        None,
    )


def _parse_remote_server(
    name: str,
    entry: dict[str, JsonValue],
    *,
    where: str,
    source: Path,
    transport: McpTransportKind,
    enabled: bool,
) -> tuple[McpServerConfig | None, str | None]:
    raw_url = entry.get("url")
    assert isinstance(raw_url, str)
    expanded_url, error = _expand(raw_url, server=name, where="url", source=source)
    if error is not None:
        return None, error
    url_error = _validate_url(expanded_url, transport)
    if url_error is not None:
        return None, f"{where}: {url_error}"

    for key in ("args", "env", "cwd"):
        if key in entry:
            return None, f"{where}: {key} 只用于 stdio 服务器"

    raw_headers = entry.get("headers", {})
    if not isinstance(raw_headers, dict):
        return None, f"{where}: headers 必须是对象"
    headers: dict[str, str] = {}
    for key, value in raw_headers.items():
        if not isinstance(value, str):
            return None, f"{where}: headers.{key} 必须是字符串"
        expanded, error = _expand(value, server=name, where=f"headers.{key}", source=source)
        if error is not None:
            return None, error
        headers[str(key)] = expanded

    oauth, error = _parse_oauth(entry.get("oauth"), server=name, where=where, source=source)
    if error is not None:
        return None, error

    common, error = _parse_common(entry, where=where)
    if error is not None:
        return None, error
    assert common is not None
    return (
        McpServerConfig(
            name=name,
            transport=transport,
            url=expanded_url,
            headers=headers,
            oauth=oauth,
            description=common.description,
            timeout_s=common.timeout_s,
            timeout_explicit=common.timeout_explicit,
            connect_timeout_s=common.connect_timeout_s,
            trusted=common.trusted,
            enabled=enabled,
            loading=common.loading,
            tool_settings=common.tool_settings,
            permissions=common.permissions,
        ),
        None,
    )


@dataclass(slots=True)
class _Common:
    description: str | None
    timeout_s: float
    timeout_explicit: bool
    connect_timeout_s: float | None
    trusted: bool
    loading: Literal["lazy", "eager"] | None
    tool_settings: dict[str, McpToolConfig]
    permissions: McpPermissionConfig | None


def _parse_common(entry: dict[str, JsonValue], *, where: str) -> tuple[_Common | None, str | None]:
    raw_description = entry.get("description")
    if raw_description is not None and not isinstance(raw_description, str):
        return None, f"{where}: description 必须是字符串"

    raw_trusted = entry.get("trusted", False)
    if not isinstance(raw_trusted, bool):
        return None, f"{where}: trusted 必须是 true 或 false"

    raw_timeout = entry.get("timeout", DEFAULT_TIMEOUT_SECONDS)
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, int | float):
        return None, f"{where}: timeout 必须是正数（秒）"
    if raw_timeout <= 0:
        return None, f"{where}: timeout 必须是正数（秒）"
    timeout_explicit = "timeout" in entry

    raw_connect_timeout = entry.get("connectTimeout")
    connect_timeout: float | None = None
    if raw_connect_timeout is not None:
        if isinstance(raw_connect_timeout, bool) or not isinstance(
            raw_connect_timeout, int | float
        ):
            return None, f"{where}: connectTimeout 必须是正数（秒）"
        if raw_connect_timeout <= 0:
            return None, f"{where}: connectTimeout 必须是正数（秒）"
        connect_timeout = float(raw_connect_timeout)

    raw_loading = entry.get("loading")
    if raw_loading is not None and raw_loading not in ("lazy", "eager"):
        return None, f'{where}: loading 只能是 "lazy" 或 "eager"'
    loading: Literal["lazy", "eager"] | None = raw_loading if raw_loading else None

    tool_settings, error = _parse_tool_settings(entry.get("tools"), where=where)
    if error is not None:
        return None, error
    permissions, error = _parse_permissions(entry.get("permissions"), where=where)
    if error is not None:
        return None, error

    return (
        _Common(
            description=raw_description,
            timeout_s=float(raw_timeout),
            timeout_explicit=timeout_explicit,
            connect_timeout_s=connect_timeout,
            trusted=raw_trusted,
            loading=loading,
            tool_settings=tool_settings,
            permissions=permissions,
        ),
        None,
    )


def _parse_tool_settings(
    value: JsonValue | None, *, where: str
) -> tuple[dict[str, McpToolConfig], str | None]:
    """``tools`` 支持 ``{"name": {"enabled": false, "eager": true}}`` 与布尔简写。"""
    if value is None:
        return {}, None
    if not isinstance(value, dict):
        return {}, f"{where}: tools 必须是对象"
    settings: dict[str, McpToolConfig] = {}
    for tool_name, raw in value.items():
        if not tool_name:
            return {}, f"{where}: tools 的工具名必须是非空字符串"
        if isinstance(raw, bool):
            settings[tool_name] = McpToolConfig(enabled=raw)
            continue
        if not isinstance(raw, dict):
            return {}, f"{where}: tools.{tool_name} 必须是布尔或对象"
        unknown = set(raw) - {"enabled", "eager"}
        if unknown:
            return {}, f"{where}: tools.{tool_name} 里有未知字段 {sorted(unknown)}"
        enabled = raw.get("enabled", True)
        eager = raw.get("eager")
        if not isinstance(enabled, bool):
            return {}, f"{where}: tools.{tool_name}.enabled 必须是布尔"
        if eager is not None and not isinstance(eager, bool):
            return {}, f"{where}: tools.{tool_name}.eager 必须是布尔"
        settings[tool_name] = McpToolConfig(enabled=enabled, eager=eager)
    return settings, None


def _parse_permissions(
    value: JsonValue | None, *, where: str
) -> tuple[McpPermissionConfig | None, str | None]:
    if value is None:
        return None, None
    if not isinstance(value, dict):
        return None, f"{where}: permissions 必须是对象"
    unknown = set(value) - {"allow", "ask", "deny"}
    if unknown:
        return None, f"{where}: permissions 里有未知字段 {sorted(unknown)}"
    parsed: dict[str, tuple[str, ...]] = {}
    for key in ("allow", "ask", "deny"):
        raw = value.get(key, [])
        if not isinstance(raw, list):
            return None, f"{where}: permissions.{key} 必须是字符串数组"
        patterns: list[str] = []
        for item in raw:
            if not isinstance(item, str):
                return None, f"{where}: permissions.{key} 必须是字符串数组"
            patterns.append(item)
        parsed[key] = tuple(patterns)
    return (
        McpPermissionConfig(
            allow=parsed["allow"],
            ask=parsed["ask"],
            deny=parsed["deny"],
        ),
        None,
    )


def _parse_oauth(
    value: JsonValue | None, *, server: str, where: str, source: Path
) -> tuple[McpOAuthConfig | None, str | None]:
    """``oauth`` 接受 ``true`` 或对象。``false`` 与缺省都表示不使用 OAuth。"""
    if value is None or value is False:
        return None, None
    if value is True:
        return McpOAuthConfig(), None
    if not isinstance(value, dict):
        return None, f"{where}: oauth 必须是 true 或对象"
    unknown = set(value) - _OAUTH_KEYS
    if unknown:
        return None, f"{where}: oauth 里有未知字段 {sorted(unknown)}"

    raw_client_id = value.get("client_id")
    if raw_client_id is not None and not isinstance(raw_client_id, str):
        return None, f"{where}: oauth.client_id 必须是字符串"
    raw_secret = value.get("client_secret")
    if raw_secret is not None and not isinstance(raw_secret, str):
        return None, f"{where}: oauth.client_secret 必须是字符串"
    raw_server = value.get("authorization_server")
    if raw_server is not None and not isinstance(raw_server, str):
        return None, f"{where}: oauth.authorization_server 必须是字符串"

    raw_scopes = value.get("scopes", [])
    if not isinstance(raw_scopes, list) or any(not isinstance(item, str) for item in raw_scopes):
        return None, f"{where}: oauth.scopes 必须是字符串数组"

    client_id, error = _optional_expand(
        raw_client_id, server=server, where="oauth.client_id", source=source
    )
    if error is not None:
        return None, error
    secret, error = _optional_expand(
        raw_secret, server=server, where="oauth.client_secret", source=source
    )
    if error is not None:
        return None, error
    authorization_server, error = _optional_expand(
        raw_server, server=server, where="oauth.authorization_server", source=source
    )
    if error is not None:
        return None, error

    scopes: list[str] = []
    for index, item in enumerate(raw_scopes):
        assert isinstance(item, str)
        expanded, error = _expand(
            item, server=server, where=f"oauth.scopes[{index}]", source=source
        )
        if error is not None:
            return None, error
        scopes.append(expanded)

    return (
        McpOAuthConfig(
            client_id=client_id,
            client_secret=secret,
            scopes=tuple(scopes),
            authorization_server=authorization_server,
        ),
        None,
    )


def _validate_url(url: str, transport: McpTransportKind) -> str | None:
    """远程地址的形状与安全默认值。WebSocket 用 ws/wss，其余用 http/https。"""
    parsed = urlsplit(url.strip())
    schemes = ("ws", "wss") if transport == "ws" else ("http", "https")
    if parsed.scheme not in schemes:
        return f"url 只支持 {'/'.join(schemes)}，收到 {parsed.scheme or '空'} 协议"
    if not parsed.hostname:
        return "url 缺少主机名"
    if parsed.username is not None or parsed.password is not None:
        return "url 不能内嵌用户名与密码，凭证请写在 headers 或 oauth 里"
    plain = "ws" if transport == "ws" else "http"
    if parsed.scheme == plain and not is_loopback(parsed.hostname):
        return f"非回环地址必须使用 {plain}s（明文 {plain} 会暴露 Authorization 头）"
    return None


def validate_remote_url(url: str, transport: McpTransportKind) -> str | None:
    """给写入侧复用同一套地址校验，返回错误文本或 ``None``。"""
    return _validate_url(url, transport)


def _optional_expand(
    value: str | None, *, server: str, where: str, source: Path
) -> tuple[str | None, str | None]:
    if value is None:
        return None, None
    return _expand(value, server=server, where=where, source=source)


def _expand(value: str, *, server: str, where: str, source: Path) -> tuple[str, str | None]:
    """展开 ``${NAME}``。缺失变量返回 ``(原值, 错误)``，让条目整体作废。"""
    missing: list[str] = []

    def replace(match: re.Match[str]) -> str:
        resolved = os.environ.get(match.group(1))
        if resolved is None:
            missing.append(match.group(1))
            return match.group(0)
        return resolved

    expanded = _ENV_REFERENCE.sub(replace, value)
    if missing:
        names = "、".join(sorted(set(missing)))
        return value, f"{source}: 服务器 {server} 的 {where} 引用了未设置的环境变量：{names}"
    return expanded, None


__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "GLOBAL_CONFIG_NAME",
    "PROJECT_CONFIG_DIR",
    "TRANSPORT_NAMES",
    "LoadedMcpConfig",
    "McpOAuthConfig",
    "McpServerConfig",
    "McpTransportKind",
    "load_mcp_config",
    "parse_mcp_document",
    "validate_remote_url",
]
