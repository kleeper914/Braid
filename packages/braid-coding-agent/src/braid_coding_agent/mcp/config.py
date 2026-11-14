"""MCP 服务器配置：读 ``mcp.json``，产出本地 stdio 服务器的连接参数。

文件形状沿用其它 MCP 客户端的 ``mcpServers`` 对象，已经有配置的人可以直接复制过来：

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "."]
    },
    "local-db": {
      "command": "uvx",
      "args": ["mcp-server-sqlite"],
      "env": { "DB": "${DB_PATH}" }
    }
  }
}
```

读取顺序：``~/.braid/agent/mcp.json``（全局）→ ``<cwd>/.braid/mcp.json``（项目）。
项目配置里同名条目**整体替换**全局条目：项目内改一个命令参数，不该出现"全局的
args 拼上项目的 args"这种谁也说不清的合并结果。

## 只用本地 stdio

不支持 ``url``（Streamable HTTP 与 OAuth）条目：``braid_mcp`` 只有 stdio 传输，
写一个"能读进配置、连不上"的远程分支只会把故障推迟到握手超时。所以 ``url`` 条目
在读配置阶段就报错，错误信息里写明只支持 ``command``。

## ``${NAME}`` 展开

``env`` 与 ``args`` 里的 ``${NAME}`` 从进程环境取值，取不到就把该条目记为错误。
凭证写进 ``mcp.json`` 会在仓库里留痕，展开是让"配置进版本库、密钥进环境"成立的
唯一方式。不做 ``!command`` 形式的命令替换：从配置文件里执行任意
命令，等于让一份被复制来的配置直接获得代码执行权。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from braid_ai.types import JsonValue

#: 全局配置文件（相对 ``~/.braid/agent``）。
GLOBAL_CONFIG_NAME = "mcp.json"
#: 项目配置目录（相对工作目录）。
PROJECT_CONFIG_DIR = ".braid"
#: 单条请求的默认超时（秒）。
DEFAULT_TIMEOUT_SECONDS = 60.0

_ENV_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


@dataclass(slots=True)
class McpServerConfig:
    """一个本地 MCP 服务器的连接参数。

    ``timeout_s`` 是**单条请求**的超时，不是连接超时：握手、``tools/list``、
    ``tools/call`` 各自计时，服务端发进度通知会重新计时（见 ``McpClient._arm_timeout``）。
    """

    name: str
    command: str
    args: tuple[str, ...] = ()
    cwd: str | None = None
    env: dict[str, str] = field(default_factory=dict[str, str])
    description: str | None = None
    timeout_s: float = DEFAULT_TIMEOUT_SECONDS
    #: 配置里显式写了 ``"trusted": true``。没有它就要走一次风险确认（见 ``mcp/trust.py``）。
    trusted: bool = False

    @property
    def timeout_ms(self) -> float:
        """``braid_mcp`` 用毫秒表达超时。"""
        return self.timeout_s * 1000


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
    if "url" in entry:
        return None, f"{where}: 只支持本地 stdio 服务器（command），不支持 url"
    server_type = entry.get("type")
    if server_type is not None and server_type != "stdio":
        return None, f'{where}: type 只支持 "stdio"，收到 {server_type!r}'
    command = entry.get("command")
    if not isinstance(command, str) or not command.strip():
        return None, f"{where}: 缺少 command"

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
        McpServerConfig(
            name=name,
            command=command,
            args=tuple(args),
            cwd=raw_cwd,
            env=env,
            description=raw_description,
            timeout_s=float(raw_timeout),
            trusted=raw_trusted,
        ),
        None,
    )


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
    "LoadedMcpConfig",
    "McpServerConfig",
    "load_mcp_config",
    "parse_mcp_document",
]
