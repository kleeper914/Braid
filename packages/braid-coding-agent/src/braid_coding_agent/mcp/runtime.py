"""MCP 运行时：连接服务器、发现能力，并把它们接进模型可调用的工具集合。

这一层是 ``braid_mcp``（协议客户端）与 ``braid_agent``（工具协议）之间的适配者，
两个包都不该知道对方的存在。

## 状态机

```text
disabled
disconnected ──connect()──► connecting ──成功──► discovering ──成功──► ready
      ▲                          │                    │
      │                          ├──认证失败──► needs_auth
      │                          └──其它失败──► failed
      └──────────────close() / 连接断开──────────┘
```

``connect`` 幂等，失败不抛异常：状态记在连接上，``/mcp`` 能显示原因，下一次调用会
重试。``enabled: false`` 的服务器直接显示为 ``disabled``。

## 工具名

``mcp__<server>__<tool>``，非 ``[A-Za-z0-9_]`` 的字符替换成 ``_``，超过 64 字符时
截断并加 8 位哈希后缀。名字一旦定下就不再变化。

## 延迟加载

默认只向模型提供搜索与加载工具，完整描述与参数 Schema 留在目录里；
``mcp_load_tool`` 之后下一回合才出现原生工具声明。``loading: "eager"`` 或单工具的
``eager: true`` 直接注册。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue
from braid_coding_agent.extensions import (
    BeforeAgentStartEvent,
    BeforeAgentStartPatch,
    ExtensionAPI,
)
from braid_coding_agent.mcp.cache import CatalogCache, tool_from_json
from braid_coding_agent.mcp.catalog import ToolCatalog, ToolEntry, estimate_tokens
from braid_coding_agent.mcp.config import McpServerConfig, load_mcp_config
from braid_coding_agent.mcp.inspector import CallInspector, CallRecord
from braid_coding_agent.mcp.tools import (
    HELPER_TOOL_NAMES,
    MAX_TOOL_DESCRIPTION_CHARS,
    build_agent_tool,
    first_line,
    helper_tools,
)
from braid_coding_agent.mcp.trust import is_trusted, load_trust, server_fingerprint
from braid_coding_agent.permissions.model import PermissionAction
from braid_coding_agent.settings import McpSettings
from braid_coding_agent.tools.output_store import ToolOutputStore
from braid_mcp import (
    JSON_RPC_ERROR_CODES,
    CallToolResult,
    GetPromptResult,
    McpAuthRequiredError,
    McpClient,
    McpClientOptions,
    McpError,
    McpPrompt,
    McpRequestOptions,
    McpResource,
    McpResourceTemplate,
    McpSessionExpiredError,
    McpTool,
    McpTransport,
    OAuthTokenProvider,
    ReadResourceResult,
    Root,
    SseTransport,
    SseTransportOptions,
    StdioTransport,
    StdioTransportOptions,
    StreamableHttpTransport,
    StreamableHttpTransportOptions,
    WebSocketTransport,
    WebSocketTransportOptions,
    token_store,
)

logger = logging.getLogger(__name__)

#: 扩展名。``session_shutdown`` 的分发按它归因错误，``/mcp`` 的说明也用它。
MCP_EXTENSION_NAME = "mcp"
#: 工具名前缀，也是模型侧"这是外部工具"的唯一线索。
TOOL_NAME_PREFIX = "mcp__"
#: Provider 侧工具名长度上限（OpenAI 兼容端点与 Anthropic 都是 64）。
MAX_TOOL_NAME_LENGTH = 64
#: 服务端工具列表变化时发的通知方法名。
TOOLS_LIST_CHANGED = "notifications/tools/list_changed"
#: 延迟加载目录注入的系统提示词分节名。
MCP_PROMPT_SECTION = "mcp"
#: 服务器说明进入提示词时的长度上限。
MAX_INSTRUCTIONS_CHARS = 512

_SANITIZE = re.compile(r"[^A-Za-z0-9_]")

type McpServerState = Literal[
    "disabled",
    "disconnected",
    "connecting",
    "discovering",
    "ready",
    "needs_auth",
    "failed",
]


@dataclass(slots=True)
class McpServerStatus:
    """一个服务器的当前状态。``/mcp`` 与 ``mcp_status`` 都读它。"""

    name: str
    state: McpServerState
    #: ``stdio`` / ``http`` / ``sse`` / ``ws``。
    transport: str = "stdio"
    tool_count: int = 0
    tools: list[str] = field(default_factory=list[str])
    resource_count: int = 0
    prompt_count: int = 0
    #: 已经通过 ``mcp_load_tool`` 载入的工具数。
    loaded_tools: int = 0
    #: 最近一次错误。成功连接与成功调用会清掉它。
    error: str | None = None
    #: 当前工具目录来自上次发现的缓存，服务器尚未连上。
    cached: bool = False


def mcp_tool_name(server: str, tool: str, *, is_taken: Callable[[str], bool] | None = None) -> str:
    """``mcp__<server>__<tool>`` 的规范化形式。"""
    taken = is_taken if is_taken is not None else _never_taken
    plain = _SANITIZE.sub("_", f"{TOOL_NAME_PREFIX}{server}__{tool}")
    if len(plain) <= MAX_TOOL_NAME_LENGTH and not taken(plain):
        return plain
    digest = hashlib.sha256(f"{server}\0{tool}".encode()).hexdigest()[:8]
    return f"{plain[: MAX_TOOL_NAME_LENGTH - len(digest) - 1]}_{digest}"


def _never_taken(name: str) -> bool:
    del name
    return False


class McpServerConnection:
    """一个配置项对应的一条连接。"""

    def __init__(
        self,
        config: McpServerConfig,
        *,
        cwd: str,
        agent_dir: Path,
        connect_timeout_s: float,
        call_timeout_s: float,
    ) -> None:
        self.config = config
        self._cwd = cwd
        self._agent_dir = agent_dir
        self._connect_timeout_s = connect_timeout_s
        self._call_timeout_s = call_timeout_s
        self._client: McpClient | None = None
        self._state: McpServerState = "disabled" if not config.enabled else "disconnected"
        self._error: str | None = None
        self._capabilities: frozenset[str] = frozenset()
        self._server_name: str | None = None
        self._tools: list[McpTool] = []
        self._resources: list[McpResource] = []
        self._resource_templates: list[McpResourceTemplate] = []
        self._prompts: list[McpPrompt] = []
        self._cached = False
        self._instructions: str | None = None
        self._lock = asyncio.Lock()
        self._refresh_task: asyncio.Task[None] | None = None
        #: 发现完成或工具表变化后的回调，由 :class:`McpRuntime` 挂上。
        self.on_tools_changed: Callable[[McpServerConnection], None] | None = None

    # ------------------------------------------------------------- 只读状态

    @property
    def name(self) -> str:
        """配置里的服务器名。"""
        return self.config.name

    @property
    def state(self) -> McpServerState:
        """连接状态。"""
        return self._state

    @property
    def error(self) -> str | None:
        """最近一次错误文本。"""
        return self._error

    @property
    def capabilities(self) -> frozenset[str]:
        """服务端声明的能力名。"""
        return self._capabilities

    @property
    def server_name(self) -> str | None:
        """服务端在 ``initialize`` 里报出的名字。"""
        return self._server_name

    @property
    def tools(self) -> list[McpTool]:
        """服务端上次声明出来的工具。"""
        return list(self._tools)

    @property
    def resources(self) -> list[McpResource]:
        """服务端上次声明出来的资源。"""
        return list(self._resources)

    @property
    def resource_templates(self) -> list[McpResourceTemplate]:
        """服务端上次声明出来的资源模板。"""
        return list(self._resource_templates)

    @property
    def prompts(self) -> list[McpPrompt]:
        """服务端上次声明出来的提示词模板。"""
        return list(self._prompts)

    @property
    def instructions(self) -> str | None:
        """握手时服务端给的使用说明。"""
        return self._instructions

    @property
    def cached(self) -> bool:
        """工具目录是否来自缓存。连接成功并完成发现后回到 ``False``。"""
        return self._cached

    @property
    def call_timeout_s(self) -> float:
        """单次调用与单个发现请求使用的超时。"""
        return self._call_timeout_s

    def load_cached_tools(self, tools: Sequence[McpTool]) -> None:
        """在连接之前装入上次发现的工具元信息。"""
        if self._client is not None:
            return
        self._tools = list(tools)
        self._cached = True

    # --------------------------------------------------------------- 连接

    async def connect(self) -> None:
        """建立连接并发现能力。已连接时直接返回。"""
        if not self.config.enabled:
            self._state = "disabled"
            return
        async with self._lock:
            if self._state == "ready" and self._client is not None:
                return
            self._state = "connecting"
            self._error = None
            transport = self._create_transport()
            client = McpClient(
                McpClientOptions(
                    name="braid",
                    version=_client_version(),
                    request_timeout_ms=self._call_timeout_s * 1000,
                    roots=[Root(uri=Path(self._cwd).as_uri(), name=Path(self._cwd).name)],
                )
            )
            client.on_error(self._record_error)
            try:
                await asyncio.wait_for(client.connect(transport), self._connect_timeout_s)
            except TimeoutError:
                self._state = "failed"
                self._error = f"连接超时（{self._connect_timeout_s:g} 秒）"
                await client.close()
                return
            except McpAuthRequiredError as exc:
                self._state = "needs_auth"
                self._error = f"需要授权：{_describe(exc)}"
                await client.close()
                return
            except Exception as exc:
                self._state = "failed"
                stderr = transport.stderr.strip() if isinstance(transport, StdioTransport) else ""
                self._error = _with_stderr(_describe(exc), stderr)
                await client.close()
                return
            client.on_close(lambda: self._on_transport_closed(client))
            client.on_notification(TOOLS_LIST_CHANGED, self._on_tools_list_changed)
            self._client = client
            self._instructions = client.instructions
            self._server_name = client.server_info.name if client.server_info is not None else None
            self._state = "discovering"
            try:
                await self._discover(client)
            except Exception as exc:
                self._client = None
                self._state = "failed"
                self._error = f"能力发现失败：{_describe(exc)}"
                await client.close()
                return
            if client.connection_state != "connected":
                self._state = "disconnected"
                self._error = "连接已断开"
                return
            self._state = "ready"
            self._error = None
            self._cached = False
            self._notify_changed()

    async def call_tool(
        self,
        tool: str,
        arguments: dict[str, JsonValue],
        signal: CancelToken | None,
    ) -> CallToolResult:
        """调用一个工具。取消令牌直接交给 MCP 客户端。"""
        client = await self._require_client()
        try:
            return await client.call_tool(
                tool,
                arguments,
                McpRequestOptions(timeout_ms=self._call_timeout_s * 1000, cancel=signal),
            )
        except McpSessionExpiredError:
            await self.close()
            client = await self._require_client()
            return await client.call_tool(
                tool,
                arguments,
                McpRequestOptions(timeout_ms=self._call_timeout_s * 1000, cancel=signal),
            )
        except Exception as exc:
            self._error = _describe(exc)
            raise

    async def read_resource(
        self, uri: str, signal: CancelToken | None = None
    ) -> ReadResourceResult:
        """读取一个资源。"""
        client = await self._require_client()
        try:
            return await client.read_resource(
                uri, McpRequestOptions(timeout_ms=self._call_timeout_s * 1000, cancel=signal)
            )
        except Exception as exc:
            self._error = _describe(exc)
            raise

    async def get_prompt(
        self,
        name: str,
        arguments: dict[str, JsonValue] | None,
        signal: CancelToken | None = None,
    ) -> GetPromptResult:
        """取出一条提示词模板的完整消息。"""
        client = await self._require_client()
        try:
            return await client.get_prompt(
                name,
                arguments,
                McpRequestOptions(timeout_ms=self._call_timeout_s * 1000, cancel=signal),
            )
        except Exception as exc:
            self._error = _describe(exc)
            raise

    async def refresh_tools(self) -> None:
        """重读能力并通知运行时重新注册。"""
        await self.refresh()

    async def refresh(self) -> None:
        """重新发现全部能力。连接不在时先连上。"""
        if not self.config.enabled:
            return
        if self._client is None:
            await self.connect()
            return
        client = self._client
        self._state = "discovering"
        try:
            await self._discover(client)
        except Exception as exc:
            self._state = "failed"
            self._error = f"刷新能力失败：{_describe(exc)}"
            return
        self._state = "ready"
        self._error = None
        self._notify_changed()

    async def close(self) -> None:
        """断开连接。幂等；之后仍可再次 ``connect``。"""
        if self._refresh_task is not None:
            self._refresh_task.cancel()
            self._refresh_task = None
        client, self._client = self._client, None
        self._state = "disabled" if not self.config.enabled else "disconnected"
        self._capabilities = frozenset()
        self._tools = []
        self._resources = []
        self._resource_templates = []
        self._prompts = []
        self._cached = False
        self._instructions = None
        self._server_name = None
        if client is not None:
            await client.close()

    def mark_untrusted(self) -> None:
        """记成未确认信任。用于配置重载时跳过新出现的服务器。"""
        self._state = "failed"
        self._error = '未确认信任：在终端运行 braid mcp list 后确认，或在该条目写 "trusted": true'

    # --------------------------------------------------------------- 内部

    def _create_transport(self) -> McpTransport:
        """按配置造一条传输。远程传输的 OAuth 令牌每次请求前重新求值。"""
        if self.config.transport in ("http", "sse", "ws"):
            url = self.config.url
            assert url is not None
            auth = (
                OAuthTokenProvider(token_store(self._agent_dir), self.config.name)
                if self.config.oauth is not None
                else None
            )
            headers = dict(self.config.headers)
            if self.config.transport == "http":
                return StreamableHttpTransport(
                    StreamableHttpTransportOptions(
                        url=url,
                        headers=headers,
                        timeout_ms=self._call_timeout_s * 1000,
                        auth=auth,
                    )
                )
            if self.config.transport == "sse":
                return SseTransport(
                    SseTransportOptions(
                        url=url,
                        headers=headers,
                        timeout_ms=self._call_timeout_s * 1000,
                        auth=auth,
                    )
                )
            return WebSocketTransport(
                WebSocketTransportOptions(
                    url=url,
                    headers=headers,
                    timeout_ms=self._call_timeout_s * 1000,
                    auth=auth,
                )
            )
        return StdioTransport(
            StdioTransportOptions(
                command=os.path.expanduser(self.config.command or ""),
                args=[os.path.expanduser(arg) for arg in self.config.args],
                cwd=self._resolve_cwd(),
                env=dict(self.config.env),
            )
        )

    def _resolve_cwd(self) -> str | None:
        """配置里的 ``cwd`` 相对会话工作目录解析；绝对路径原样用。"""
        configured = self.config.cwd
        if configured is None:
            return None
        return os.path.join(self._cwd, os.path.expanduser(configured))

    async def _require_client(self) -> McpClient:
        client = self._client
        if client is not None and client.connection_state == "connected":
            return client
        await self.connect()
        client = self._client
        if client is None:
            raise RuntimeError(f"MCP 服务器 {self.name} 未连接：{self._error or '原因未知'}")
        return client

    async def _discover(self, client: McpClient) -> None:
        """按服务端声明的能力分别发现工具、资源与提示词。"""
        capabilities = frozenset(client.server_capabilities)
        options = McpRequestOptions(timeout_ms=self._call_timeout_s * 1000)
        tools = await self._list_tools(client, options) if "tools" in capabilities else []
        resources: list[McpResource] = []
        templates: list[McpResourceTemplate] = []
        prompts: list[McpPrompt] = []
        if "resources" in capabilities:
            resources = await client.list_resources(options)
            templates = await _optional_list(client.list_resource_templates(options))
        if "prompts" in capabilities:
            prompts = await client.list_prompts(options)
        self._capabilities = capabilities
        self._tools = tools
        self._resources = resources
        self._resource_templates = templates
        self._prompts = prompts

    async def _list_tools(
        self, client: McpClient, options: McpRequestOptions | None = None
    ) -> list[McpTool]:
        """声明了 tools 能力的服务端才问工具列表。"""
        if "tools" not in client.server_capabilities:
            return []
        return await client.list_tools(
            options or McpRequestOptions(timeout_ms=self._call_timeout_s * 1000)
        )

    def _record_error(self, error: Exception) -> None:
        """传输层与协议层的非致命错误（坏行、未知 id）。"""
        self._error = _describe(error)

    def _on_transport_closed(self, client: McpClient) -> None:
        """连接断了：下一次调用重连。主动 ``close`` 时这里已经换过指针。"""
        if self._client is not client:
            return
        self._client = None
        self._state = "disabled" if not self.config.enabled else "disconnected"
        self._error = "连接已断开"

    def _on_tools_list_changed(self, params: JsonValue | None) -> None:
        del params
        if self._refresh_task is not None and not self._refresh_task.done():
            return
        self._refresh_task = asyncio.get_running_loop().create_task(self.refresh())

    def _notify_changed(self) -> None:
        if self.on_tools_changed is not None:
            self.on_tools_changed(self)


async def _optional_list(value: object) -> list[McpResourceTemplate]:
    """把 ``-32601`` 当作空列表，其余错误照常抛出。"""
    try:
        return await value  # type: ignore[misc]
    except McpError as exc:
        if exc.code == JSON_RPC_ERROR_CODES["method_not_found"]:
            return []
        raise


class McpRuntime:
    """全部 MCP 服务器的容器，同时是一个扩展。"""

    name: str = MCP_EXTENSION_NAME

    def __init__(
        self,
        configs: Sequence[McpServerConfig],
        *,
        cwd: str,
        agent_dir: Path,
        close_on_session_shutdown: bool = True,
        output_store: ToolOutputStore | None = None,
        settings: McpSettings | None = None,
    ) -> None:
        self._cwd = cwd
        self._agent_dir = agent_dir
        self._settings = settings or McpSettings()
        self._connections = [
            McpServerConnection(
                config,
                cwd=cwd,
                agent_dir=agent_dir,
                connect_timeout_s=config.connect_timeout_s or self._settings.connect_timeout_s,
                call_timeout_s=(
                    config.timeout_s if config.timeout_explicit else self._settings.call_timeout_s
                ),
            )
            for config in configs
        ]
        self._catalog = ToolCatalog()
        self._cache = CatalogCache(agent_dir) if self._settings.cache else None
        self._inspector = CallInspector()
        self._api: ExtensionAPI | None = None
        self._close_on_session_shutdown = close_on_session_shutdown
        self._output_store = (
            output_store
            if output_store is not None
            else ToolOutputStore(os.path.join(str(agent_dir), "mcp-outputs"))
        )
        #: 工具名 → 拥有者键（``server\0tool``）。名字一旦分配就不再变。
        self._owners: dict[str, str] = {}
        self._names: dict[str, str] = {}
        self._registered: dict[str, set[str]] = {}
        self._helper_tools: set[str] = set()
        #: 通过 ``mcp_load_tool`` 载入的工具（Provider 侧名字）。
        self._loaded: set[str] = set()
        self._tool_filter: set[str] | None = None

    # ------------------------------------------------------------- 只读状态

    @property
    def connections(self) -> list[McpServerConnection]:
        """按配置顺序的服务器列表。"""
        return list(self._connections)

    @property
    def output_store(self) -> ToolOutputStore:
        """截断全文与二进制资源的落盘目录。"""
        return self._output_store

    @property
    def catalog(self) -> ToolCatalog:
        """发现出来的工具目录。"""
        return self._catalog

    @property
    def inspector(self) -> CallInspector:
        """有界调用历史。"""
        return self._inspector

    @property
    def loaded_tools(self) -> frozenset[str]:
        """已经载入的延迟加载工具名。"""
        return frozenset(self._loaded)

    @property
    def settings(self) -> McpSettings:
        """全局 MCP 设置。"""
        return self._settings

    def statuses(self) -> list[McpServerStatus]:
        """每个服务器的状态快照。"""
        return [
            McpServerStatus(
                name=connection.name,
                state=connection.state,
                transport=connection.config.transport,
                tool_count=len(connection.tools),
                tools=[self.name_for(connection.name, tool.name) for tool in connection.tools],
                resource_count=len(connection.resources),
                prompt_count=len(connection.prompts),
                loaded_tools=sum(
                    1
                    for entry in self._catalog.by_server(connection.name)
                    if entry.provider_name in self._loaded
                ),
                error=connection.error,
                cached=connection.cached,
            )
            for connection in self._connections
        ]

    def status(self, name: str) -> McpServerStatus:
        """按名字取一个状态快照；不存在时抛 ``KeyError``。"""
        return self._status_of(name)

    def tool_names(self) -> list[str]:
        """当前配置会暴露给模型的全部工具名，按服务器与工具声明顺序。"""
        names = [entry.provider_name for entry in self._catalog.entries]
        if self._connections:
            names.extend(HELPER_TOOL_NAMES)
        return names

    def name_for(self, server: str, tool: str) -> str:
        """服务器工具 → Provider 侧工具名。"""
        owner = f"{server}\0{tool}"
        existing = self._names.get(owner)
        if existing is not None:
            return existing
        name = mcp_tool_name(
            server,
            tool,
            is_taken=lambda candidate: self._owners.get(candidate, owner) != owner,
        )
        self._names[owner] = name
        self._owners[name] = owner
        return name

    def connection(self, name: str) -> McpServerConnection:
        """按名字取一条连接；不存在时抛 ``KeyError``。"""
        for connection in self._connections:
            if connection.name == name:
                return connection
        known = ", ".join(connection.name for connection in self._connections) or "（没有服务器）"
        raise KeyError(f"未知 MCP 服务器: {name}（可用: {known}）")

    def history(self, limit: int | None = None) -> list[CallRecord]:
        """最近的工具调用记录。"""
        return list(self._inspector.recent(limit))

    def cached_server(self, name: str) -> object | None:
        """上次发现结果（来自 ``mcp_cache.json``），指纹不匹配时返回 ``None``。"""
        if self._cache is None:
            return None
        return self._cache.get(name, server_fingerprint(self.connection(name).config))

    def permission_rules(self) -> dict[str, PermissionAction]:
        """服务器级与工具级策略 → 精确到 Provider 工具名的规则。"""
        rules: dict[str, PermissionAction] = {}
        for connection in self._connections:
            permissions = connection.config.permissions
            if permissions is None:
                continue
            action_patterns: tuple[tuple[PermissionAction, tuple[str, ...]], ...] = (
                ("allow", permissions.allow),
                ("ask", permissions.ask),
                ("deny", permissions.deny),
            )
            entries = self._catalog.by_server(connection.name)
            if not entries:
                # 服务器还没发现过工具时也要先把策略装进权限引擎：后台连接完成后
                # 注册出来的工具不能绕过服务器条目里写下的 deny / ask。
                for action, patterns in action_patterns:
                    for pattern in patterns:
                        rules[_provider_pattern(connection.name, pattern)] = action
                continue
            for entry in entries:
                for action, patterns in action_patterns:
                    if any(
                        _matches(entry.tool.name, entry.provider_name, pattern)
                        for pattern in patterns
                    ):
                        rules[entry.provider_name] = action
        return rules

    # --------------------------------------------------------------- 装配

    def set_tool_filter(self, allowed: Collection[str] | None) -> None:
        """限定注册哪些工具。``None`` 表示全部。"""
        self._tool_filter = None if allowed is None else set(allowed)

    def hydrate_cache(self) -> int:
        """把缓存里的工具目录装进运行时，返回命中的服务器数。

        这一步只读 ``~/.braid/mcp_cache.json``，不启动任何子进程。命中时工具
        元信息立刻进入目录与扩展注册表，首次界面不必等任何服务器。
        """
        if self._cache is None:
            return 0
        cached_servers = self._cache.load()
        hydrated = 0
        for connection in self._connections:
            if not connection.config.enabled:
                continue
            cached = cached_servers.get(connection.name)
            if cached is None or cached.fingerprint != server_fingerprint(connection.config):
                continue
            tools = [tool for item in cached.tools if (tool := tool_from_json(item)) is not None]
            connection.load_cached_tools(tools)
            self._catalog.replace_server(connection.name, self._entries_for(connection))
            hydrated += 1
        return hydrated

    async def connect(self) -> None:
        """并发连接全部服务器。每个连接自己记账，失败不影响其它服务器。"""
        if not self._connections:
            return
        await asyncio.gather(
            *(self.connect_server(connection.name) for connection in self._connections)
        )

    async def connect_server(self, name: str) -> McpServerStatus:
        """连接一个服务器并刷新它的目录。启动后台任务按服务器逐个调用。"""
        connection = self.connection(name)
        await connection.connect()
        self._register_helpers()
        self._refresh_catalog(connection)
        return self._status_of(name)

    async def activate(self, api: ExtensionAPI) -> None:
        """扩展激活：注册工具，并接管会话释放与提示词目录。"""
        self._api = api
        for connection in self._connections:
            connection.on_tools_changed = self._refresh_catalog
        for connection in self._connections:
            self._refresh_catalog(connection)
        self._register_helpers()
        api.on("before_agent_start", self._on_before_agent_start)
        api.on("session_shutdown", self._on_session_shutdown)

    async def enable(self, name: str) -> McpServerStatus:
        """连接一个服务器并把它的工具注册给模型。"""
        connection = self.connection(name)
        connection.config.enabled = True
        await connection.connect()
        self._register_helpers()
        self._refresh_catalog(connection)
        return self._status_of(name)

    async def disable(self, name: str) -> McpServerStatus:
        """断开一个服务器并撤下它的工具。"""
        connection = self.connection(name)
        connection.config.enabled = False
        await connection.close()
        self._refresh_catalog(connection)
        return self._status_of(name)

    async def reconnect(self, name: str) -> McpServerStatus:
        """断开后重新连接一个服务器。"""
        connection = self.connection(name)
        connection.config.enabled = True
        await connection.close()
        await connection.connect()
        self._register_helpers()
        self._refresh_catalog(connection)
        return self._status_of(name)

    async def refresh(self, name: str) -> McpServerStatus:
        """重新发现一个服务器的能力。"""
        connection = self.connection(name)
        await connection.refresh()
        self._refresh_catalog(connection)
        return self._status_of(name)

    async def reload(self) -> None:
        """重新读取两份配置文件，关闭旧连接并连接仍然受信任的服务器。"""
        loaded = load_mcp_config(self._agent_dir, self._cwd)
        records = load_trust(self._agent_dir)
        await self.close()
        self._connections = [
            McpServerConnection(
                config,
                cwd=self._cwd,
                agent_dir=self._agent_dir,
                connect_timeout_s=config.connect_timeout_s or self._settings.connect_timeout_s,
                call_timeout_s=(
                    config.timeout_s if config.timeout_explicit else self._settings.call_timeout_s
                ),
            )
            for config in loaded.servers.values()
        ]
        for connection in self._connections:
            connection.on_tools_changed = self._refresh_catalog
            if connection.config.trusted or is_trusted(records, connection.config):
                await connection.connect()
            else:
                connection.mark_untrusted()
            self._refresh_catalog(connection)
        self._register_helpers()

    def load_tool(self, provider_name: str) -> ToolEntry:
        """把一个延迟加载的工具加入原生工具声明。"""
        entry = self._catalog.get(provider_name)
        if entry is None:
            known = ", ".join(item.provider_name for item in self._catalog.entries[:20])
            raise KeyError(f"未知 MCP 工具: {provider_name}（可用: {known or '（没有工具）'}）")
        self._loaded.add(provider_name)
        self._register_server(self.connection(entry.server))
        return entry

    def _status_of(self, name: str) -> McpServerStatus:
        for status in self.statuses():
            if status.name == name:
                return status
        raise KeyError(f"未知 MCP 服务器: {name}")

    async def close(self) -> None:
        """关闭全部连接。幂等；会话释放与进程退出都会走到这里。"""
        await asyncio.gather(
            *(connection.close() for connection in self._connections), return_exceptions=True
        )

    # --------------------------------------------------------------- 内部

    async def _on_session_shutdown(self, event: object) -> None:
        """会话释放：子进程与管道在这里收掉。"""
        del event
        if not self._close_on_session_shutdown:
            return
        await self.close()

    def _on_before_agent_start(self, event: BeforeAgentStartEvent) -> BeforeAgentStartPatch:
        """把服务器说明与延迟加载目录注入提示词。"""
        del event
        text = self._prompt_section_text()
        return BeforeAgentStartPatch(sections={MCP_PROMPT_SECTION: text or None})

    def _prompt_section_text(self) -> str:
        parts: list[str] = []
        for connection in self._connections:
            instructions = (connection.instructions or "").strip()
            if not instructions:
                continue
            clipped = instructions[:MAX_INSTRUCTIONS_CHARS].rstrip()
            if len(instructions) > MAX_INSTRUCTIONS_CHARS:
                clipped += "…"
            parts.append(f"[{connection.name}] {clipped}")

        budget = self._settings.tool_token_budget
        lazy = self._catalog.lazy()
        if lazy and budget > 0:
            header = (
                "以下 MCP 工具按需加载：先用 mcp_search_tools 搜索，"
                "再用 mcp_load_tool 载入完整参数，然后调用。"
            )
            lines: list[str] = []
            used = estimate_tokens(header)
            for entry in lazy:
                description = first_line(entry.tool.description)
                line = (
                    f"- {entry.provider_name}: {description}"
                    if description
                    else f"- {entry.provider_name}"
                )
                cost = estimate_tokens(line) + 1
                if used + cost > budget:
                    break
                used += cost
                lines.append(line)
            remaining = len(lazy) - len(lines)
            if remaining > 0:
                lines.append(f"（另有 {remaining} 个工具，用 mcp_search_tools 搜索）")
            parts.append("\n".join([header, *lines]))
        if not parts:
            return ""
        return f"<{MCP_PROMPT_SECTION}>\n" + "\n\n".join(parts) + f"\n</{MCP_PROMPT_SECTION}>"

    def _refresh_catalog(self, connection: McpServerConnection) -> None:
        """从连接当前的能力表重建目录，再按注册策略落成工具。"""
        self._catalog.replace_server(connection.name, self._entries_for(connection))
        self._save_cache(connection)
        self._register_server(connection)

    def _entries_for(self, connection: McpServerConnection) -> list[ToolEntry]:
        """一个连接当前能力表对应的目录项。连接前后共用同一套加载策略。"""
        entries: list[ToolEntry] = []
        for tool in connection.tools:
            setting = connection.config.tool_settings.get(tool.name)
            if setting is not None and not setting.enabled:
                continue
            entries.append(
                ToolEntry(
                    server=connection.name,
                    tool=tool,
                    provider_name=self.name_for(connection.name, tool.name),
                    loading=self._resolve_loading(
                        connection.config, setting.eager if setting else None
                    ),
                )
            )
        return entries

    def _resolve_loading(
        self, config: McpServerConfig, tool_eager: bool | None
    ) -> Literal["lazy", "eager"]:
        if tool_eager is not None:
            return "eager" if tool_eager else "lazy"
        if config.loading is not None:
            return config.loading
        return self._settings.loading

    def _save_cache(self, connection: McpServerConnection) -> None:
        if self._cache is None or connection.state != "ready":
            return
        self._cache.save(
            connection.name,
            server_fingerprint(connection.config),
            tools=connection.tools,
            resources=connection.resources,
            resource_templates=connection.resource_templates,
            prompts=connection.prompts,
        )

    def _register_server(self, connection: McpServerConnection) -> None:
        """按目录里的加载策略注册或撤下工具。"""
        api = self._api
        if api is None:
            return
        previous = self._registered.get(connection.name, set())
        current: set[str] = set()
        for entry in self._catalog.by_server(connection.name):
            if self._tool_filter is not None:
                if entry.provider_name not in self._tool_filter:
                    continue
            elif entry.loading == "lazy" and entry.provider_name not in self._loaded:
                continue
            api.register_tool(
                build_agent_tool(
                    connection,
                    entry.tool,
                    entry.provider_name,
                    self._output_store,
                    self._inspector,
                )
            )
            current.add(entry.provider_name)
        for name in previous - current:
            api.unregister_tool(name)
        self._registered[connection.name] = current

    def _register_helpers(self) -> None:
        api = self._api
        if api is None:
            return
        if not self._catalog.entries and not any(
            connection.state == "ready" for connection in self._connections
        ):
            return
        for tool in helper_tools(self):
            if self._tool_filter is not None and tool.name not in self._tool_filter:
                continue
            api.register_tool(tool)
            self._helper_tools.add(tool.name)


def _client_version() -> str:
    from braid_coding_agent import __version__

    return __version__


def _describe(error: BaseException) -> str:
    return str(error) or type(error).__name__


def _with_stderr(message: str, stderr: str) -> str:
    """错误文本带上服务端 stderr 尾部。"""
    return f"{message}\n{stderr}" if stderr else message


def _matches(tool_name: str, provider_name: str, pattern: str) -> bool:
    from fnmatch import fnmatchcase

    return fnmatchcase(tool_name, pattern) or fnmatchcase(provider_name, pattern)


_GLOB_CHARS = frozenset("*?[")
_PATTERN_SAFE = re.compile(r"[^A-Za-z0-9_*?\[\]!-]")


def _provider_pattern(server: str, pattern: str) -> str:
    """把服务器条目的工具匹配模式换算成 Provider 侧工具名模式。

    没有通配符的名字走与真实工具名相同的规范化函数；带通配符的名字只清理不合法
    字符，保留 ``*``、``?`` 与字符组。缓存缺失时权限规则先按这个模式生效。
    """
    if not (_GLOB_CHARS & set(pattern)):
        return mcp_tool_name(server, pattern)
    server_part = _SANITIZE.sub("_", server)
    tool_part = _PATTERN_SAFE.sub("_", pattern)
    return f"{TOOL_NAME_PREFIX}{server_part}__{tool_part}"


__all__ = [
    "HELPER_TOOL_NAMES",
    "MAX_TOOL_DESCRIPTION_CHARS",
    "MAX_TOOL_NAME_LENGTH",
    "MCP_EXTENSION_NAME",
    "MCP_PROMPT_SECTION",
    "TOOLS_LIST_CHANGED",
    "TOOL_NAME_PREFIX",
    "McpRuntime",
    "McpServerConnection",
    "McpServerState",
    "McpServerStatus",
    "mcp_tool_name",
]
