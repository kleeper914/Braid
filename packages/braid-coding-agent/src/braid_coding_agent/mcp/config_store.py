"""``mcp.json`` 的写入：``braid mcp add`` 与 ``braid mcp remove`` 共用。

读取侧在 :mod:`.config`：它把两个文件合并成有效配置，并把单条错误降级成诊断。
写入侧必须保留文件里其它客户端认识的字段，因此这里只改 ``mcpServers`` 下的一项，
其余顶层键原样写回。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from braid_ai.types import JsonValue
from braid_coding_agent.mcp.config import GLOBAL_CONFIG_NAME, PROJECT_CONFIG_DIR

type McpScope = Literal["global", "project"]

SERVERS_KEY = "mcpServers"


class ConfigStoreError(ValueError):
    """配置文件无法读取或写入。消息带路径。"""


@dataclass(slots=True, frozen=True)
class ScopeDocument:
    """一个作用域的原始文档与它的 ``mcpServers``。"""

    scope: McpScope
    path: Path
    servers: dict[str, JsonValue]


def config_path(agent_dir: Path, cwd: str, scope: McpScope) -> Path:
    """全局写 ``~/.braid/mcp.json``，项目写 ``<cwd>/.braid/mcp.json``。"""
    if scope == "global":
        return agent_dir / GLOBAL_CONFIG_NAME
    if scope == "project":
        return Path(cwd) / PROJECT_CONFIG_DIR / GLOBAL_CONFIG_NAME
    raise ConfigStoreError(f"未知作用域: {scope}（可用: global / project）")


def read_document(path: Path) -> dict[str, JsonValue]:
    """读取整个文档。文件不存在时返回一份空文档。"""
    if not path.is_file():
        return {SERVERS_KEY: {}}
    try:
        payload: JsonValue = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConfigStoreError(f"{path}: 无法读取 MCP 配置：{exc}") from exc
    if not isinstance(payload, dict):
        raise ConfigStoreError(f"{path}: MCP 配置必须是 JSON 对象")
    raw_servers = payload.get(SERVERS_KEY, {})
    if not isinstance(raw_servers, dict):
        raise ConfigStoreError(f"{path}: {SERVERS_KEY} 必须是 JSON 对象")
    payload[SERVERS_KEY] = raw_servers
    return payload


def write_document(path: Path, document: dict[str, JsonValue]) -> None:
    """原子写入。文件里有请求头或客户端密钥，权限收成 0600。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    body = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    try:
        temporary.write_text(body, encoding="utf-8")
        os.replace(temporary, path)
        path.chmod(0o600)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise ConfigStoreError(f"{path}: 无法写入 MCP 配置：{exc}") from exc


def upsert_server(
    agent_dir: Path,
    cwd: str,
    scope: McpScope,
    name: str,
    entry: dict[str, JsonValue],
    *,
    replace: bool,
) -> Path:
    """写入或替换一个服务器条目，返回文件路径。"""
    path = config_path(agent_dir, cwd, scope)
    document = read_document(path)
    servers = _servers(document, path)
    if name in servers and not replace:
        raise ConfigStoreError(f"{path} 里已存在服务器 {name}；要覆盖请加 --force")
    servers[name] = entry
    write_document(path, document)
    return path


def remove_server(agent_dir: Path, cwd: str, scope: McpScope, name: str) -> bool:
    """删除一个条目。文件或条目不存在时返回 ``False``。"""
    path = config_path(agent_dir, cwd, scope)
    if not path.is_file():
        return False
    document = read_document(path)
    servers = _servers(document, path)
    if name not in servers:
        return False
    del servers[name]
    write_document(path, document)
    return True


def read_scope_documents(agent_dir: Path, cwd: str) -> list[ScopeDocument]:
    """按全局、项目的顺序读取两份文档；不存在的文件跳过。"""
    documents: list[ScopeDocument] = []
    for scope in ("global", "project"):
        path = config_path(agent_dir, cwd, scope)
        if not path.is_file():
            continue
        documents.append(
            ScopeDocument(scope=scope, path=path, servers=_servers(read_document(path), path))
        )
    return documents


def _servers(document: dict[str, JsonValue], path: Path) -> dict[str, JsonValue]:
    raw = document.get(SERVERS_KEY, {})
    if not isinstance(raw, dict):
        raise ConfigStoreError(f"{path}: {SERVERS_KEY} 必须是 JSON 对象")
    return raw


__all__ = [
    "SERVERS_KEY",
    "ConfigStoreError",
    "McpScope",
    "ScopeDocument",
    "config_path",
    "read_document",
    "read_scope_documents",
    "remove_server",
    "upsert_server",
    "write_document",
]
