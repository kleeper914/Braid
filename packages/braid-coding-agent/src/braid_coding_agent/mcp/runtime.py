"""MCP 运行时：把配置里的服务器连起来，做成模型能调用的工具。

这一层是 ``braid_mcp``（协议客户端）与 ``braid_agent``
（工具协议）之间的适配者，两个包都不该知道对方的存在。

## 为什么是一个"扩展"

工具注册、``session_shutdown`` 生命周期、工具集变化后通知模型，这三件事
由 :class:`~braid_coding_agent.extensions.runner.ExtensionRunner` 提供：
它把工具并进 :class:`~braid_coding_agent.session.agent_session.AgentSession` 的可执行
集合（下一回合的声明差异由循环自己算），``session_shutdown`` 正是"关掉自己开的
资源"的挂点。另起一条通路要复制这三份逻辑，还会让"会话释放时关 MCP"变成
两处实现。

## 状态机

```text
idle ──connect()──► connecting ──成功──► connected
  ▲                     │                  │
  │                     └──失败──► failed  │
  └────────close() / 连接断开──────────────┘
```

``close()`` 之后状态回到 ``idle``：REPL 的 ``/clear`` 会释放旧会话
（触发 ``session_shutdown`` → ``close``），新会话复用同一批已经注册的工具，
下一次调用必须能重新连上。

## 工具名

``mcp__<server>__<tool>``，非 ``[A-Za-z0-9_]`` 的字符替换成 ``_``，超过 64 字符
（各家 Provider 的硬上限）时截断并加 8 位哈希后缀。名字一旦定下就不再变化：
模型可能在下一回合按旧名字调用，改名等于让那条调用凭空失败。

## 结果不可信

MCP 服务端是外部代码，它返回的正文用 ``<untrusted-content>`` 包起来（见
:mod:`braid_coding_agent.untrusted`）。标注不改变内容，只标明来源；真正的边界是
连接前的信任确认与工具调用时没有额外的放行规则。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import logging
import os
import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from braid_agent.tools import AgentTool, AgentToolResult
from braid_ai.cancel import CancelToken
from braid_ai.types import ImageContent, JsonValue, TextContent
from braid_coding_agent.extensions import ExtensionAPI
from braid_coding_agent.mcp.config import McpServerConfig
from braid_coding_agent.tools.output_store import ToolOutputStore
from braid_coding_agent.tools.truncate import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_LINES,
    format_size,
    truncate_middle,
)
from braid_coding_agent.untrusted import wrap_untrusted
from braid_mcp import (
    AudioBlock,
    BlobResourceContents,
    CallToolResult,
    EmbeddedResourceBlock,
    McpClient,
    McpClientOptions,
    McpRequestOptions,
    McpSessionExpiredError,
    McpTool,
    McpTransport,
    OAuthTokenProvider,
    Root,
    StdioTransport,
    StdioTransportOptions,
    StreamableHttpTransport,
    StreamableHttpTransportOptions,
    block_to_llm_content,
    to_llm_content,
    token_store,
)

logger = logging.getLogger(__name__)

#: 扩展名。``session_shutdown`` 的分发按它归因错误，``/mcp`` 的说明也用它。
MCP_EXTENSION_NAME = "mcp"
#: 工具名前缀，也是模型侧"这是外部工具"的唯一线索。
TOOL_NAME_PREFIX = "mcp__"
#: Provider 侧工具名长度上限（OpenAI 兼容端点与 Anthropic 都是 64）。
MAX_TOOL_NAME_LENGTH = 64
#: 工具描述的长度上限。外部服务器可以用一段十万字的描述占满上下文，
#: 而描述对模型的价值在前两千字之内。
MAX_TOOL_DESCRIPTION_CHARS = 2_048
#: 服务端工具列表变化时发的通知方法名。
TOOLS_LIST_CHANGED = "notifications/tools/list_changed"

_SANITIZE = re.compile(r"[^A-Za-z0-9_]")

type McpServerState = Literal["idle", "connecting", "connected", "failed"]


@dataclass(slots=True)
class McpServerStatus:
    """一个服务器的当前状态。``/mcp`` 与 ``mcp_status`` 都读它。"""

    name: str
    state: McpServerState
    #: ``stdio`` 或 ``http``，用于在 ``/mcp`` 里说清这条连接是什么形状。
    transport: str = "stdio"
    tool_count: int = 0
    tools: list[str] = field(default_factory=list[str])
    #: 最近一次错误（连接失败、传输错误、调用失败）。成功连接与成功调用会清掉它。
    error: str | None = None


def mcp_tool_name(server: str, tool: str, *, is_taken: Callable[[str], bool] | None = None) -> str:
    """``mcp__<server>__<tool>`` 的规范化形式。

    :param is_taken: 判断候选名是否已被**别的**工具占用。规范化会把 ``a-b`` 与
        ``a_b`` 映射成同一个名字，两者都要加哈希后缀。只给后来者加会让"谁拿到
        短名字"取决于工具列表的顺序。
    """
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
    """一个配置项对应的一条连接。

    ``connect`` 幂等，失败也不抛异常：状态记成 ``failed`` 并留下原因，``/mcp``
    能显示它，下一次调用会重试：一个暂时起不来的服务器不该让 CLI 退不出去。
    """

    def __init__(self, config: McpServerConfig, *, cwd: str, agent_dir: Path) -> None:
        self.config = config
        self._cwd = cwd
        self._agent_dir = agent_dir
        self._client: McpClient | None = None
        self._state: McpServerState = "idle"
        self._error: str | None = None
        self._tools: list[McpTool] = []
        self._instructions: str | None = None
        self._lock = asyncio.Lock()
        self._refresh_task: asyncio.Task[None] | None = None
        #: 服务端工具列表变化后的回调，由 :class:`McpRuntime` 挂上。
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
    def tools(self) -> list[McpTool]:
        """服务端上次声明出来的工具。"""
        return list(self._tools)

    @property
    def instructions(self) -> str | None:
        """握手时服务端给的使用说明。"""
        return self._instructions

    # --------------------------------------------------------------- 连接

    async def connect(self) -> None:
        """建立连接并拉取工具列表。已连接时直接返回。"""
        async with self._lock:
            if self._state == "connected" and self._client is not None:
                return
            self._state = "connecting"
            self._error = None
            transport = self._create_transport()
            client = McpClient(
                McpClientOptions(
                    name="braid",
                    version=_client_version(),
                    request_timeout_ms=self.config.timeout_ms,
                    roots=[Root(uri=Path(self._cwd).as_uri(), name=Path(self._cwd).name)],
                )
            )
            client.on_error(self._record_error)
            try:
                await client.connect(transport)
            except Exception as exc:
                # 握手失败时连接已经被客户端自己关掉；stderr 里是"为什么不理我"。
                self._state = "failed"
                stderr = transport.stderr.strip() if isinstance(transport, StdioTransport) else ""
                self._error = _with_stderr(_describe(exc), stderr)
                return
            client.on_close(lambda: self._on_transport_closed(client))
            client.on_notification(TOOLS_LIST_CHANGED, self._on_tools_list_changed)
            self._client = client
            self._instructions = client.instructions
            try:
                self._tools = await self._list_tools(client)
            except Exception as exc:
                self._client = None
                self._state = "failed"
                self._error = f"tools/list 失败：{_describe(exc)}"
                await client.close()
                return
            self._state = "connected"
            self._error = None

    async def call_tool(
        self,
        tool: str,
        arguments: dict[str, JsonValue],
        signal: CancelToken | None,
    ) -> CallToolResult:
        """调用一个工具。取消令牌直接交给 MCP 客户端——它按 20ms 轮询。

        连接不在了就先重连：会话刚被 ``/clear`` 换掉、服务端重启过，这两种情况
        都会让工具仍然注册着但连接已经关闭。服务端不认会话（HTTP 404 + 会话头）时
        按规范重新握手并重试一次——远端回收会话是正常运维动作，不该变成一次工具失败。
        """
        client = await self._require_client()
        try:
            return await client.call_tool(
                tool,
                arguments,
                McpRequestOptions(timeout_ms=self.config.timeout_ms, cancel=signal),
            )
        except McpSessionExpiredError:
            await self.close()
            client = await self._require_client()
            return await client.call_tool(
                tool,
                arguments,
                McpRequestOptions(timeout_ms=self.config.timeout_ms, cancel=signal),
            )
        except Exception as exc:
            self._error = _describe(exc)
            raise

    async def refresh_tools(self) -> None:
        """重读工具列表，并通知运行时重新注册。"""
        client = self._client
        if client is None:
            return
        try:
            self._tools = await self._list_tools(client)
        except Exception as exc:
            self._error = f"刷新工具列表失败：{_describe(exc)}"
            return
        if self.on_tools_changed is not None:
            self.on_tools_changed(self)

    async def close(self) -> None:
        """断开连接。幂等；之后仍可再次 ``connect``。

        工具表与说明一并清空：断开之后这个服务器什么也提供不了，留着旧工具会让
        ``disable`` 把它们重新注册一遍（运行时按"当前工具表"决定注册与撤下）。
        """
        if self._refresh_task is not None:
            self._refresh_task.cancel()
            self._refresh_task = None
        client, self._client = self._client, None
        self._state = "idle"
        self._tools = []
        self._instructions = None
        if client is not None:
            await client.close()

    # --------------------------------------------------------------- 内部

    def _create_transport(self) -> McpTransport:
        """按配置造一条传输。HTTP 的 OAuth 令牌来源每次请求前重新求值。"""
        if self.config.transport == "http":
            url = self.config.url
            assert url is not None
            auth = (
                OAuthTokenProvider(token_store(self._agent_dir), self.config.name)
                if self.config.oauth is not None
                else None
            )
            return StreamableHttpTransport(
                StreamableHttpTransportOptions(
                    url=url,
                    headers=dict(self.config.headers),
                    timeout_ms=self.config.timeout_ms,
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

    async def _list_tools(self, client: McpClient) -> list[McpTool]:
        """声明了 tools 能力的服务端才问工具列表。

        只有 resources 或 prompts 的服务端不答 ``tools/list``，问了会得到一条
        ``-32601`` 错误，然后整个服务器被判成连接失败。
        """
        if "tools" not in client.server_capabilities:
            return []
        return await client.list_tools(McpRequestOptions(timeout_ms=self.config.timeout_ms))

    def _record_error(self, error: Exception) -> None:
        """传输层与协议层的非致命错误（坏行、未知 id）。"""
        self._error = _describe(error)

    def _on_transport_closed(self, client: McpClient) -> None:
        """连接断了：下一次调用重连。主动 ``close`` 时这里已经换过指针。"""
        if self._client is not client:
            return
        self._client = None
        self._state = "idle"
        self._error = "连接已断开"

    def _on_tools_list_changed(self, params: JsonValue | None) -> None:
        del params
        if self._refresh_task is not None and not self._refresh_task.done():
            return
        self._refresh_task = asyncio.get_running_loop().create_task(self.refresh_tools())


class McpRuntime:
    """全部 MCP 服务器的容器，同时是一个扩展。

    ``connect`` 与 ``activate`` 分开是有意的：CLI 要先知道"这次到底有哪些工具名"
    才能校验 ``--tools`` 白名单，而注册发生在扩展装载时。
    """

    #: 满足 :class:`~braid_coding_agent.extensions.api.Extension` 协议。
    name: str = MCP_EXTENSION_NAME

    def __init__(
        self,
        configs: Sequence[McpServerConfig],
        *,
        cwd: str,
        agent_dir: Path,
        close_on_session_shutdown: bool = True,
        output_store: ToolOutputStore | None = None,
    ) -> None:
        """
        :param close_on_session_shutdown: 会话释放时是否关闭全部连接。CLI 一个进程
            一个主会话，关掉是对的；HTTP 服务一个进程多个会话共用这份运行时，
            要设成 ``False``，由进程收尾统一关闭。
        :param output_store: 截断后的全文与二进制资源落在这里。``None`` 表示用
            ``<agent_dir>/mcp-outputs``：MCP 连接与工具是进程级的（HTTP 服务里多个
            会话共用同一批），落盘位置因此也跟进程走，不跟会话走。
        """
        self._connections = [
            McpServerConnection(config, cwd=cwd, agent_dir=agent_dir) for config in configs
        ]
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

    def statuses(self) -> list[McpServerStatus]:
        """每个服务器的状态快照。"""
        return [
            McpServerStatus(
                name=connection.name,
                state=connection.state,
                transport=connection.config.transport,
                tool_count=len(connection.tools),
                tools=[self.name_for(connection.name, tool.name) for tool in connection.tools],
                error=connection.error,
            )
            for connection in self._connections
        ]

    def tool_names(self) -> list[str]:
        """当前会暴露给模型的全部工具名，按服务器与工具声明顺序。"""
        return [
            self.name_for(connection.name, tool.name)
            for connection in self._connections
            for tool in connection.tools
        ]

    def name_for(self, server: str, tool: str) -> str:
        """服务器工具 → Provider 侧工具名。同一个 ``(server, tool)`` 永远得到同一个名字。"""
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

    # --------------------------------------------------------------- 装配

    def set_tool_filter(self, allowed: Collection[str] | None) -> None:
        """限定注册哪些工具。``None`` 表示全部（``--tools`` 没给时的行为）。"""
        self._tool_filter = None if allowed is None else set(allowed)

    async def connect(self) -> None:
        """并发连接全部服务器。每个连接自己记账，失败不影响其它服务器。"""
        if not self._connections:
            return
        await asyncio.gather(*(connection.connect() for connection in self._connections))

    async def activate(self, api: ExtensionAPI) -> None:
        """扩展激活：注册工具，并接管会话释放。"""
        self._api = api
        for connection in self._connections:
            connection.on_tools_changed = self._register_server
        self._register_all()
        api.on("session_shutdown", self._on_session_shutdown)

    async def enable(self, name: str) -> McpServerStatus:
        """连接一个服务器并把它的工具注册给模型。

        连接失败不抛异常：状态里带 ``state="failed"`` 与 ``error``，调用方按状态
        显示原因。与启动时的连接行为一致。
        """
        connection = self._connection(name)
        await connection.connect()
        self._register_server(connection)
        return self._status_of(name)

    async def disable(self, name: str) -> McpServerStatus:
        """断开一个服务器并撤下它的工具。下一次 ``prompt`` 起模型就看不到它们。"""
        connection = self._connection(name)
        await connection.close()
        self._register_server(connection)
        return self._status_of(name)

    def _connection(self, name: str) -> McpServerConnection:
        for connection in self._connections:
            if connection.name == name:
                return connection
        known = ", ".join(connection.name for connection in self._connections) or "（没有服务器）"
        raise KeyError(f"未知 MCP 服务器: {name}（可用: {known}）")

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
        """会话释放：子进程与管道在这里收掉。

        多会话的服务端把这个行为关掉：一个会话结束不该让其他会话的工具消失，
        进程收尾时由调用方显式 ``close()``。
        """
        del event
        if not self._close_on_session_shutdown:
            return
        await self.close()

    def _register_all(self) -> None:
        for connection in self._connections:
            self._register_server(connection)

    def _register_server(self, connection: McpServerConnection) -> None:
        """按服务器当前的工具表注册/撤下工具。"""
        api = self._api
        if api is None:
            return
        previous = self._registered.get(connection.name, set())
        current: set[str] = set()
        for tool in connection.tools:
            name = self.name_for(connection.name, tool.name)
            if self._tool_filter is not None and name not in self._tool_filter:
                continue
            api.register_tool(_build_agent_tool(connection, tool, name, self._output_store))
            current.add(name)
        for name in previous - current:
            api.unregister_tool(name)
        self._registered[connection.name] = current


def _build_agent_tool(
    connection: McpServerConnection,
    tool: McpTool,
    name: str,
    store: ToolOutputStore,
) -> AgentTool:
    """一个 MCP 工具 → 一个可执行工具。

    取消令牌原样传下去：丢了它，Ctrl+C 之后用户要等满整条请求超时（默认 60 秒）。
    """

    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: object,
    ) -> AgentToolResult:
        del tool_call_id, on_update
        result = await connection.call_tool(tool.name, dict(args), signal)
        content: list[TextContent | ImageContent] = _result_content(connection, tool, result, store)
        if result.is_error and not content:
            content = [TextContent(text=f"MCP 工具 {connection.name}/{tool.name} 返回了错误")]
        return AgentToolResult(
            content=content,
            details={"server": connection.name, "tool": tool.name},
            structured_content=result.structured_content,
            is_error=result.is_error,
        )

    return AgentTool(
        name=name,
        label=f"{connection.name}/{tool.name}",
        description=_tool_description(connection.name, tool),
        parameters=_tool_parameters(tool.input_schema),
        execute=execute,
        # 服务器自己的请求超时（``timeout_s``）是第一条线，客户端到点报错；循环这一层
        # 只是兜底，防止某条调用在客户端之外的地方卡住。
        default_timeout_s=connection.config.timeout_s,
        max_timeout_s=connection.config.timeout_s,
    )


def _result_content(
    connection: McpServerConnection,
    tool: McpTool,
    result: CallToolResult,
    store: ToolOutputStore,
) -> list[TextContent | ImageContent]:
    """一次 ``tools/call`` 的结果 → 模型可见的内容块。

    这里是"外部字节进入转录"的唯一入口，三件事都在这里做：

    1. **文本截中间**。服务端返回几 MB 文本时，整段进转录会把上下文推过窗口，
       下一回合要么触发压缩（细节丢失），要么被端点拒绝。保头保尾、写全文、
       在结果里给路径。
    2. **二进制写盘**。音频与二进制资源没法内联，映射层原本把它们降级成一行占位
       文本，内容就此消失；这里把它们写成文件，文本里给路径，模型仍能读到。
    3. **不可信标记**。文本整体包一层 ``<untrusted-content>``：MCP 服务端是外部代码。

    图片块原样保留在文本之后。文本块的先后顺序在拼接时保留，但不再与图片交错——
    "一段文本 + 若干图片"是模型能处理的形状，"文本、图片、文本"对它的价值没有区别。
    """
    if not result.content:
        # 只有 structuredContent 的结果：映射层负责把它序列化成文本。
        converted = to_llm_content(result)
        texts = [block.text for block in converted if isinstance(block, TextContent)]
        images: list[ImageContent] = [
            block for block in converted if isinstance(block, ImageContent)
        ]
        return _assemble(connection, tool, texts, images, store)

    texts: list[str] = []
    images: list[ImageContent] = []
    for block in result.content:
        if isinstance(block, AudioBlock):
            # 模型接口不收音频，但"丢掉"与"给个路径"是两回事：写盘之后模型至少知道
            # 这段音频存在，用户可以按路径取走。
            data = _decode_blob(block.data, f"音频块（{block.mime_type}）")
            path = store.write_output(
                data, prefix=f"{connection.name}-{tool.name}-audio", suffix=".bin"
            )
            texts.append(f"[audio {block.mime_type} saved to {path}]")
            continue
        if isinstance(block, EmbeddedResourceBlock) and isinstance(
            block.resource, BlobResourceContents
        ):
            resource = block.resource
            if resource.mime_type is not None and resource.mime_type.startswith("image/"):
                images.append(ImageContent(data=resource.blob, mime_type=resource.mime_type))
                continue
            path = _store_blob(connection, tool, resource, store)
            texts.append(
                f"[binary resource {resource.uri} "
                f"({resource.mime_type or 'unknown type'}) saved to {path}]"
            )
            continue
        converted = block_to_llm_content(block)
        if isinstance(converted, TextContent):
            texts.append(converted.text)
        else:
            images.append(converted)
    return _assemble(connection, tool, texts, images, store)


def _assemble(
    connection: McpServerConnection,
    tool: McpTool,
    texts: list[str],
    images: list[ImageContent],
    store: ToolOutputStore,
) -> list[TextContent | ImageContent]:
    """把文本段拼成一段（必要时截断落盘），图片跟在后面。"""
    body = "\n".join(part for part in texts if part)
    if not body:
        return list(images)
    wrapped = wrap_untrusted(f"mcp:{connection.name}/{tool.name}", body)
    return [TextContent(text=_bounded_text(connection, tool, wrapped, store)), *images]


def _bounded_text(
    connection: McpServerConnection,
    tool: McpTool,
    text: str,
    store: ToolOutputStore,
) -> str:
    """超过展示上限时保留头尾、写全文，并把路径写进结果。

    上限与内建工具一致（2000 行 / 50KB）：模型对"一次工具结果大概多长"的预期不该
    因为工具来自外部就变。
    """
    truncation = truncate_middle(text, max_lines=DEFAULT_MAX_LINES, max_bytes=DEFAULT_MAX_BYTES)
    if not truncation.truncated:
        return text
    path = store.write_output(
        text.encode("utf-8"),
        prefix=f"{connection.name}-{tool.name}",
        suffix=".log",
    )
    if truncation.first_line_exceeds_limit:
        return (
            f"[MCP 结果共 {format_size(truncation.total_bytes)}，首行就超过单次展示上限"
            f"（{format_size(DEFAULT_MAX_BYTES)}），因此没有内联。全文：{path}]"
        )
    return (
        f"{truncation.content}\n\n"
        f"[MCP 结果已截断：共 {truncation.total_lines} 行 / "
        f"{format_size(truncation.total_bytes)}，中间部分省略。全文：{path}]"
    )


def _store_blob(
    connection: McpServerConnection,
    tool: McpTool,
    resource: BlobResourceContents,
    store: ToolOutputStore,
) -> str:
    """把一个二进制内嵌资源写成文件，返回路径。"""
    data = _decode_blob(resource.blob, f"MCP 资源 {resource.uri}")
    return store.write_output(
        data,
        prefix=f"{connection.name}-{tool.name}-blob",
        suffix=".bin",
    )


def _decode_blob(blob: str, label: str) -> bytes:
    """base64 → 字节。解不开时带上来源再报，不带来源的报错看不出是哪条结果坏的。"""
    try:
        return base64.b64decode(blob, validate=True)
    except binascii.Error as error:
        raise ValueError(f"{label} 的 base64 不合法：{error}") from error


def _tool_description(server: str, tool: McpTool) -> str:
    """工具描述：服务端原文，截到上限；没有描述时给一句能读懂来历的兜底。"""
    text = (tool.description or "").strip()
    if not text:
        return f"MCP tool {tool.name} from server {server}"
    if len(text) > MAX_TOOL_DESCRIPTION_CHARS:
        return text[:MAX_TOOL_DESCRIPTION_CHARS].rstrip() + "…"
    return text


def _tool_parameters(schema: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """把服务端的 ``inputSchema`` 补成对象型 schema。

    有些服务端省略 ``type``，有些给 ``{"type": "object"}`` 却没有 ``properties``；
    两者都会被部分 Provider 拒收。声明与校验共用这一份，补在这里只做一次。
    """
    parameters = dict(schema)
    parameters.setdefault("type", "object")
    parameters.setdefault("properties", {})
    return parameters


def _client_version() -> str:
    from braid_coding_agent import __version__

    return __version__


def _describe(error: BaseException) -> str:
    return str(error) or type(error).__name__


def _with_stderr(message: str, stderr: str) -> str:
    """错误文本带上服务端 stderr 尾部：协议层错误往往只说"超时"，原因在 stderr。"""
    return f"{message}\n{stderr}" if stderr else message


__all__ = [
    "MAX_TOOL_DESCRIPTION_CHARS",
    "MAX_TOOL_NAME_LENGTH",
    "MCP_EXTENSION_NAME",
    "TOOLS_LIST_CHANGED",
    "TOOL_NAME_PREFIX",
    "McpRuntime",
    "McpServerConnection",
    "McpServerState",
    "McpServerStatus",
    "mcp_tool_name",
]
