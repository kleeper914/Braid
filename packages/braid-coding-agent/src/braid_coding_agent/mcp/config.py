"""MCP 服务器配置：读 ``mcp.json``，产出 stdio 或 Streamable HTTP 的连接参数。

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
      "timeout": 30
    }
  }
}
```

读取顺序：``~/.braid/agent/mcp.json``（全局）→ ``<cwd>/.braid/mcp.json``（项目）。
项目配置里同名条目**整体替换**全局条目：项目内改一个命令参数，不该出现"全局的
args 拼上项目的 args"这种谁也说不清的合并结果。

## 两种传输的字段是互斥的

``command`` 与 ``url`` 恰好给一个。混用（例如远程地址配 ``env``）在读配置阶段就
报错：这些字段在另一种传输里没有含义，静默忽略只会让人以为设置生效了。

``type`` 可以不写，按字段推断；写了就必须与字段一致。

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

#: 全局配置文件（相对 ``~/.braid/agent``）。
GLOBAL_CONFIG_NAME = "mcp.json"
#: 项目配置目录（相对工作目录）。
PROJECT_CONFIG_DIR = ".braid"
#: 单条请求的默认超时（秒）。
DEFAULT_TIMEOUT_SECONDS = 60.0

type McpTransportKind = Literal["stdio", "http"]

#: 支持的传输类型。
TRANSPORT_NAMES: tuple[McpTransportKind, ...] = ("stdio", "http")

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
    #: 配置里显式写了 ``"trusted": true``。没有它就要走一次风险确认（见 ``mcp/trust.py``）。
    trusted: bool = False

    @property
    def timeout_ms(self) -> float:
        """``braid_mcp`` 用毫秒表达超时。"""
        return self.timeout_s * 1000

    @property
    def endpoint(self) -> str:
        """给人看的一行：stdio 是命令行，HTTP 是地址。"""
        if self.transport == "http":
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
    if entry.get("enabled") is False:
        # 显式关闭不是错误，也不连接：同一份配置可以在某个项目里关掉一个服务器。
        return None, None

    raw_url = entry.get("url")
    raw_command = entry.get("command")
    if raw_url is not None and raw_command is not None:
        return None, f"{where}: command（stdio）与 url（http）只能给一个"
    if raw_url is None and raw_command is None:
        return None, f"{where}: 缺少 command 或 url"

    declared_type = entry.get("type")
    if declared_type is not None and declared_type not in TRANSPORT_NAMES:
        return None, f'{where}: type 只支持 "stdio" 或 "http"，收到 {declared_type!r}'
    transport: McpTransportKind = "http" if raw_url is not None else "stdio"
    if declared_type is not None and declared_type != transport:
        return None, f"{where}: type 与字段不一致（type={declared_type!r}，实际是 {transport}）"

    if transport == "http":
        return _parse_http_server(name, entry, where=where, source=source)
    return _parse_stdio_server(name, entry, where=where, source=source)


def _parse_stdio_server(
    name: str, entry: dict[str, JsonValue], *, where: str, source: Path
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
            trusted=common.trusted,
        ),
        None,
    )


def _parse_http_server(
    name: str, entry: dict[str, JsonValue], *, where: str, source: Path
) -> tuple[McpServerConfig | None, str | None]:
    raw_url = entry.get("url")
    assert isinstance(raw_url, str)
    expanded_url, error = _expand(raw_url, server=name, where="url", source=source)
    if error is not None:
        return None, error
    url_error = _validate_url(expanded_url)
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
            transport="http",
            url=expanded_url,
            headers=headers,
            oauth=oauth,
            description=common.description,
            timeout_s=common.timeout_s,
            trusted=common.trusted,
        ),
        None,
    )


@dataclass(slots=True)
class _Common:
    description: str | None
    timeout_s: float
    trusted: bool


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

    return (
        _Common(
            description=raw_description,
            timeout_s=float(raw_timeout),
            trusted=raw_trusted,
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


def _validate_url(url: str) -> str | None:
    """远程地址的形状与安全默认值。"""
    parsed = urlsplit(url.strip())
    if parsed.scheme not in ("http", "https"):
        return f"url 只支持 http/https，收到 {parsed.scheme or '空'} 协议"
    if not parsed.hostname:
        return "url 缺少主机名"
    if parsed.username is not None or parsed.password is not None:
        return "url 不能内嵌用户名与密码，凭证请写在 headers 或 oauth 里"
    if parsed.scheme == "http" and not is_loopback(parsed.hostname):
        return "非回环地址必须使用 https（明文 http 会暴露 Authorization 头）"
    return None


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
]
