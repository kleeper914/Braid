"""工具目录缓存：``~/.braid/mcp_cache.json``。

缓存解决两个具体问题：

1. ``braid mcp get`` 与 ``/mcp show`` 不必为了显示工具名去启动服务器；
2. 服务器暂时连不上时，诊断里仍能看到"上次发现到了什么"。

缓存带服务器指纹。命令参数、地址或请求头变了，旧目录立刻失效——把上一份配置
的工具名展示给用户，比没有缓存更容易误导。
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from braid_ai.types import JsonValue
from braid_mcp import McpPrompt, McpResource, McpResourceTemplate, McpTool

logger = logging.getLogger(__name__)

#: 缓存文件名（相对 ``~/.braid``）。
CACHE_FILE_NAME = "mcp_cache.json"
#: 缓存结构版本。字段不兼容时直接丢弃旧文件。
CACHE_VERSION = 1


@dataclass(slots=True)
class CachedServer:
    """一个服务器的上次发现结果。"""

    fingerprint: str
    tools: list[dict[str, JsonValue]] = field(default_factory=list[dict[str, JsonValue]])
    resources: list[dict[str, JsonValue]] = field(default_factory=list[dict[str, JsonValue]])
    resource_templates: list[dict[str, JsonValue]] = field(
        default_factory=list[dict[str, JsonValue]]
    )
    prompts: list[dict[str, JsonValue]] = field(default_factory=list[dict[str, JsonValue]])
    updated_at: str = ""

    @property
    def tool_names(self) -> list[str]:
        return [str(item.get("name", "")) for item in self.tools if item.get("name")]

    @property
    def resource_uris(self) -> list[str]:
        return [str(item.get("uri", "")) for item in self.resources if item.get("uri")]

    @property
    def prompt_names(self) -> list[str]:
        return [str(item.get("name", "")) for item in self.prompts if item.get("name")]


class CatalogCache:
    """缓存文件的读写。结构坏了按空缓存处理。"""

    def __init__(self, agent_dir: Path) -> None:
        self.path = agent_dir / CACHE_FILE_NAME

    def load(self) -> dict[str, CachedServer]:
        if not self.path.is_file():
            return {}
        try:
            payload: JsonValue = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            logger.warning("忽略无法读取的 MCP 缓存 %s：%s", self.path, exc)
            return {}
        if not isinstance(payload, dict) or payload.get("version") != CACHE_VERSION:
            return {}
        raw_servers = payload.get("servers")
        if not isinstance(raw_servers, dict):
            return {}
        servers: dict[str, CachedServer] = {}
        for name, raw in raw_servers.items():
            if not isinstance(raw, dict) or not isinstance(raw.get("fingerprint"), str):
                continue
            servers[str(name)] = CachedServer(
                fingerprint=str(raw["fingerprint"]),
                tools=_dict_list(raw.get("tools")),
                resources=_dict_list(raw.get("resources")),
                resource_templates=_dict_list(raw.get("resource_templates")),
                prompts=_dict_list(raw.get("prompts")),
                updated_at=str(raw.get("updated_at", "")),
            )
        return servers

    def get(self, name: str, fingerprint: str) -> CachedServer | None:
        cached = self.load().get(name)
        if cached is None or cached.fingerprint != fingerprint:
            return None
        return cached

    def save(
        self,
        name: str,
        fingerprint: str,
        *,
        tools: list[McpTool],
        resources: list[McpResource],
        resource_templates: list[McpResourceTemplate],
        prompts: list[McpPrompt],
    ) -> None:
        servers = self.load()
        servers[name] = CachedServer(
            fingerprint=fingerprint,
            tools=[_tool_to_json(tool) for tool in tools],
            resources=[_resource_to_json(resource) for resource in resources],
            resource_templates=[_template_to_json(template) for template in resource_templates],
            prompts=[_prompt_to_json(prompt) for prompt in prompts],
            updated_at=datetime.now().astimezone().isoformat(timespec="seconds"),
        )
        payload = {
            "version": CACHE_VERSION,
            "servers": {key: _server_to_json(value) for key, value in sorted(servers.items())},
        }
        temporary = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            os.replace(temporary, self.path)
        except OSError as exc:
            logger.warning("无法写入 MCP 缓存 %s：%s", self.path, exc)
            temporary.unlink(missing_ok=True)

    def remove(self, name: str) -> None:
        servers = self.load()
        if servers.pop(name, None) is None:
            return
        payload = {
            "version": CACHE_VERSION,
            "servers": {key: _server_to_json(value) for key, value in sorted(servers.items())},
        }
        try:
            self.path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        except OSError as exc:
            logger.warning("无法写入 MCP 缓存 %s：%s", self.path, exc)


def _dict_list(value: JsonValue | None) -> list[dict[str, JsonValue]]:
    if not isinstance(value, list):
        return []
    return [dict(item) for item in value if isinstance(item, dict)]


def _tool_to_json(tool: McpTool) -> dict[str, JsonValue]:
    entry: dict[str, JsonValue] = {"name": tool.name, "inputSchema": dict(tool.input_schema)}
    if tool.description is not None:
        entry["description"] = tool.description
    return entry


def _resource_to_json(resource: McpResource) -> dict[str, JsonValue]:
    entry: dict[str, JsonValue] = {"uri": resource.uri, "name": resource.name}
    if resource.description is not None:
        entry["description"] = resource.description
    if resource.mime_type is not None:
        entry["mimeType"] = resource.mime_type
    if resource.size is not None:
        entry["size"] = resource.size
    return entry


def _template_to_json(template: McpResourceTemplate) -> dict[str, JsonValue]:
    entry: dict[str, JsonValue] = {
        "uriTemplate": template.uri_template,
        "name": template.name,
    }
    if template.description is not None:
        entry["description"] = template.description
    if template.mime_type is not None:
        entry["mimeType"] = template.mime_type
    return entry


def _prompt_to_json(prompt: McpPrompt) -> dict[str, JsonValue]:
    entry: dict[str, JsonValue] = {"name": prompt.name}
    if prompt.description is not None:
        entry["description"] = prompt.description
    if prompt.arguments:
        entry["arguments"] = [
            {"name": argument.name, "required": argument.required} for argument in prompt.arguments
        ]
    return entry


def _server_to_json(server: CachedServer) -> dict[str, JsonValue]:
    return {
        "fingerprint": server.fingerprint,
        "tools": list(server.tools),
        "resources": list(server.resources),
        "resource_templates": list(server.resource_templates),
        "prompts": list(server.prompts),
        "updated_at": server.updated_at,
    }


def tool_from_json(item: dict[str, JsonValue]) -> McpTool | None:
    """把缓存里的一条工具记录还原成 ``McpTool``。

    缓存是上一进程写下的外部数据。名字或参数 Schema 缺失时跳过这一条，调用方
    继续使用其余记录；整个缓存坏掉由 :meth:`CatalogCache.load` 统一处理。
    """
    name = item.get("name")
    schema = item.get("inputSchema")
    if not isinstance(name, str) or not name or not isinstance(schema, dict):
        logger.warning("忽略 MCP 缓存里结构不完整的工具记录：%r", item)
        return None
    description = item.get("description")
    return McpTool(
        name=name,
        input_schema={str(key): value for key, value in schema.items()},
        description=description if isinstance(description, str) else None,
    )


__all__ = [
    "CACHE_FILE_NAME",
    "CACHE_VERSION",
    "CachedServer",
    "CatalogCache",
    "tool_from_json",
]
