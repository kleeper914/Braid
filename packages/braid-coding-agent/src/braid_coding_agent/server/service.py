"""HTTP 接口的全部处理函数与路由表。

这个模块只做三件事：把请求折成会话操作、把结果折成 JSON、把异常折成
:class:`~braid_coding_agent.server.errors.ApiError`。它不解析 HTTP（那是
:mod:`.http_server` 的事），也不直接管理会话对象（那是 :mod:`.registry` 的事）。

## 与会话层的关系

每个处理函数都走 ``AgentSession`` 的公开方法：``prompt`` / ``abort`` /
``set_model`` / ``compact`` / ``checkpoints``。没有一条路径绕过会话层直接动
``Agent`` 或 ``SessionManager``——绕过一次，落盘、重试、压缩与事件流就会缺一块。

## 事件流的形状

``GET /sessions/{id}/events`` 是唯一一条非 JSON 的路由。它先发一个 ``ready``
事件告诉客户端"从哪个序号开始"，之后按会话事件原样转发。断线重连时客户端带
``Last-Event-ID``（或 ``?since=N``），服务端从缓冲里补发；补不齐就回 409，让
客户端重新拉状态，而不是假装补齐。

## 错误码

| 状态 | 含义 |
|---|---|
| 400 | 请求体或查询参数不合法 |
| 401 | 缺少或错误的 Bearer Token |
| 404 | 会话、文件、挂起请求不存在 |
| 409 | 状态冲突：会话正忙、已被别的进程持有、补不齐事件 |
| 500 | 服务端内部错误，``message`` 里带原因 |
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Literal

from braid_ai import Models
from braid_ai.types import ImageContent, JsonValue
from braid_coding_agent.checkpoint import CheckpointError
from braid_coding_agent.checkpoint.git import GitError
from braid_coding_agent.compaction.summarize import SummarizationError
from braid_coding_agent.mcp import McpRuntime
from braid_coding_agent.modes.json_mode import (
    compaction_result_to_wire,
    model_to_wire,
    transcript_message_to_wire,
)
from braid_coding_agent.modes.wire import (
    checkpoint_wire,
    diff_wire,
    mcp_status_wire,
    undo_wire,
)
from braid_coding_agent.permissions.engine import APPROVAL_SCOPES
from braid_coding_agent.server.errors import ApiError, bad_request, conflict, not_found
from braid_coding_agent.server.hub import SessionHub
from braid_coding_agent.server.openapi import document
from braid_coding_agent.server.registry import SessionRegistry
from braid_coding_agent.server.router import (
    Frame,
    Handler,
    QueryParam,
    RequestContext,
    Response,
    Route,
    Router,
    SseStream,
    json_response,
    query_bool,
    query_int,
    query_str,
)
from braid_coding_agent.server.schema import SCHEMA_KEY, decode_body
from braid_coding_agent.session.status import plan_mode_wire, plan_wire, status_wire_parts
from braid_coding_agent.tools.find import find_paths
from braid_coding_agent.tools.grep import search_contents
from braid_coding_agent.tools.operations import LocalFileOperations
from braid_coding_agent.tools.path_utils import to_posix
from braid_coding_agent.tools.truncate import format_size, truncate_head

__all__ = ["Service", "create_service", "state_wire"]

#: ``/files`` 单次返回的字节上限。比工具读文件的 50KB 宽：编辑器要的是整屏内容。
FILE_MAX_BYTES = 256 * 1024
#: ``/files`` 单次返回的行数上限。
FILE_MAX_LINES = 5000
#: 允许通过 ``/files`` 打开的文件大小上限。超过就拒绝：这个接口把整个文件读进内存，
#: 一个 1GB 的日志会同时占满服务端内存并卡住事件循环。
FILE_MAX_READ_BYTES = 32 * 1024 * 1024

_THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")

_BEHAVIORS = ("prompt", "steer", "followUp")


# ------------------------------------------------------------------ 请求体


@dataclass(slots=True)
class CreateSessionBody:
    """``POST /sessions``。"""

    name: str | None = field(default=None, metadata={SCHEMA_KEY: "会话标题，显示在会话列表里"})
    parentSession: str | None = field(
        default=None, metadata={SCHEMA_KEY: "父会话 id；分叉或派生时写进会话头"}
    )


@dataclass(slots=True)
class ForkSessionBody:
    """``POST /sessions/{id}/fork``。"""

    entryId: str | None = field(
        default=None, metadata={SCHEMA_KEY: "从哪个条目分叉；缺省用当前叶子"}
    )


@dataclass(slots=True)
class ImageBody:
    """一张图片。``data`` 是 base64。"""

    data: str = field(metadata={SCHEMA_KEY: "base64 编码的图片内容"})
    mimeType: str = field(metadata={SCHEMA_KEY: "例如 image/png"})


@dataclass(slots=True)
class SendMessageBody:
    """``POST /sessions/{id}/messages``。"""

    text: str = field(metadata={SCHEMA_KEY: "用户消息文本"})
    images: list[ImageBody] | None = field(default=None, metadata={SCHEMA_KEY: "附带图片"})
    behavior: Literal["prompt", "steer", "followUp"] = field(
        default="prompt",
        metadata={SCHEMA_KEY: "prompt 起新回合；steer / followUp 在当前回合排队"},
    )
    wait: bool = field(
        default=False,
        metadata={SCHEMA_KEY: "true 表示等到回合结束并返回最后一条助手消息"},
    )


@dataclass(slots=True)
class SetModelBody:
    """``PUT /sessions/{id}/model``。"""

    provider: str = field(metadata={SCHEMA_KEY: "提供商 id，例如 deepseek"})
    modelId: str = field(metadata={SCHEMA_KEY: "模型 id，例如 deepseek-flash"})


@dataclass(slots=True)
class SetThinkingBody:
    """``PUT /sessions/{id}/thinking``。"""

    level: Literal["off", "minimal", "low", "medium", "high", "xhigh", "max"] = field(
        metadata={SCHEMA_KEY: "思考级别"}
    )


@dataclass(slots=True)
class CompactBody:
    """``POST /sessions/{id}/compact``。"""

    instructions: str | None = field(default=None, metadata={SCHEMA_KEY: "给摘要模型的额外要求"})


@dataclass(slots=True)
class PlanBody:
    """``POST /sessions/{id}/plan``。"""

    action: Literal["enter", "approve", "leave"] = field(
        metadata={SCHEMA_KEY: "enter 进入规划模式；approve 批准待批计划；leave 退出"}
    )
    goal: str | None = field(default=None, metadata={SCHEMA_KEY: "enter 时的规划目标"})


@dataclass(slots=True)
class PermissionAnswerBody:
    """``POST /sessions/{id}/permissions/{requestId}``。"""

    scope: Literal["once", "session", "deny"] = field(
        metadata={SCHEMA_KEY: "once 只批准这一次；session 记住同类操作；deny 拒绝"}
    )


@dataclass(slots=True)
class QuestionAnswerBody:
    """``POST /sessions/{id}/questions/{requestId}``。"""

    selected: list[str] | None = field(default=None, metadata={SCHEMA_KEY: "选中的选项 label"})
    custom: str | None = field(default=None, metadata={SCHEMA_KEY: "自定义回答"})


# -------------------------------------------------------------------- 服务


@dataclass(slots=True)
class Service:
    """一份运行中的 HTTP 服务：路由表、会话注册表、模型目录与 MCP 运行时。"""

    registry: SessionRegistry
    models: Models
    mcp: McpRuntime | None
    cwd: str
    version: str
    auth: str
    router: Router = field(default_factory=Router)

    def decode(self, cls: type, payload: JsonValue | None) -> object:
        """请求体解码。处理函数通过 ``ctx.body()`` 用到它。"""
        return decode_body(cls, payload)

    def live_session_ids(self) -> list[str]:
        return sorted(self.registry.live_ids())

    async def close(self) -> None:
        """关闭全部会话。MCP 与沙箱由进程收尾统一关闭。"""
        await self.registry.close()


def create_service(
    *,
    registry: SessionRegistry,
    models: Models,
    mcp: McpRuntime | None,
    cwd: str,
    version: str,
    auth: str,
) -> Service:
    """建服务并注册全部路由。"""
    service = Service(
        registry=registry,
        models=models,
        mcp=mcp,
        cwd=cwd,
        version=version,
        auth=auth,
    )

    def add(
        method: str,
        path: str,
        handler: Handler,
        summary: str,
        *,
        body: type | None = None,
        status: int = 200,
        tags: tuple[str, ...] = (),
        query: tuple[QueryParam, ...] = (),
        sse: bool = False,
        timeout: float = 60.0,
        response: dict[str, JsonValue] | None = None,
    ) -> None:
        service.router.add(
            Route(
                method=method,
                path=path,
                handler=handler,
                summary=summary,
                body=body,
                status=status,
                tags=tags,
                query=query,
                sse=sse,
                timeout=timeout,
                response=response,
            )
        )

    # ---- 元信息
    add("GET", "/health", health, "存活检查：版本、工作目录、认证方式")
    add("GET", "/openapi.json", openapi_document, "本服务的 OpenAPI 3.1 文档")
    add("GET", "/models", list_models, "模型目录")

    # ---- 会话
    add(
        "POST",
        "/sessions",
        create_session,
        "新建会话",
        body=CreateSessionBody,
        status=201,
        tags=("sessions",),
    )
    add(
        "GET",
        "/sessions",
        list_sessions,
        "列出会话（磁盘与内存合并，按最后活动时间倒序）",
        tags=("sessions",),
        query=(QueryParam("limit", "最多返回多少条，默认 50", {"type": "integer"}),),
    )
    add("GET", "/sessions/{sessionId}", get_session, "读取一个会话的摘要与状态", tags=("sessions",))
    add(
        "DELETE",
        "/sessions/{sessionId}",
        delete_session,
        "删除会话文件与检查点快照",
        status=204,
        tags=("sessions",),
    )
    add(
        "POST",
        "/sessions/{sessionId}/fork",
        fork_session,
        "从指定条目分叉出一个新会话",
        body=ForkSessionBody,
        status=201,
        tags=("sessions",),
    )

    # ---- 消息与运行控制
    add(
        "POST",
        "/sessions/{sessionId}/messages",
        send_message,
        "发送消息；默认异步返回 started，wait=true 时等到回合结束",
        body=SendMessageBody,
        tags=("messages",),
        timeout=600.0,
    )
    add(
        "GET",
        "/sessions/{sessionId}/messages",
        get_messages,
        "读取转录消息",
        tags=("messages",),
    )
    add(
        "POST",
        "/sessions/{sessionId}/abort",
        abort_session,
        "中止当前回合",
        tags=("messages",),
        timeout=120.0,
    )
    add(
        "GET",
        "/sessions/{sessionId}/events",
        stream_events,
        "会话事件流（Server-Sent Events，可用 Last-Event-ID 续传）",
        tags=("events",),
        sse=True,
        query=(QueryParam("since", "从这个序号之后开始；0 表示从头", {"type": "integer"}),),
    )

    # ---- 状态与模型
    add("GET", "/sessions/{sessionId}/state", get_state, "会话状态：模型、上下文、费用、计划")
    add(
        "PUT",
        "/sessions/{sessionId}/model",
        set_model,
        "切换模型",
        body=SetModelBody,
    )
    add(
        "PUT",
        "/sessions/{sessionId}/thinking",
        set_thinking,
        "设置思考级别",
        body=SetThinkingBody,
    )
    add(
        "POST",
        "/sessions/{sessionId}/compact",
        compact_session,
        "手动压缩上下文",
        body=CompactBody,
        timeout=300.0,
    )
    add(
        "POST",
        "/sessions/{sessionId}/plan",
        plan_session,
        "进入、批准或退出规划模式",
        body=PlanBody,
        tags=("sessions",),
    )

    # ---- 检查点
    add("POST", "/sessions/{sessionId}/undo", undo_session, "撤销最近一个回合")
    add("POST", "/sessions/{sessionId}/redo", redo_session, "重做被撤销的回合")
    add("GET", "/sessions/{sessionId}/diff", get_diff, "当前会话产生的文件差异")

    # ---- 批准与提问
    add(
        "GET",
        "/sessions/{sessionId}/pending",
        pending_requests,
        "当前挂起的权限请求与提问",
    )
    add(
        "POST",
        "/sessions/{sessionId}/permissions/{requestId}",
        answer_permission,
        "回答一次权限请求",
        body=PermissionAnswerBody,
    )
    add(
        "POST",
        "/sessions/{sessionId}/questions/{requestId}",
        answer_question,
        "回答一次提问",
        body=QuestionAnswerBody,
    )

    # ---- 文件
    add(
        "GET",
        "/files",
        read_file,
        "读取工作区内的文本文件",
        tags=("files",),
        query=(
            QueryParam("path", "相对工作区的路径", required=True),
            QueryParam("offset", "起始行号，从 1 开始", {"type": "integer"}),
            QueryParam("limit", "最多读多少行", {"type": "integer"}),
        ),
    )
    add(
        "GET",
        "/files/search",
        search_files,
        "按正则或字面量搜索文件内容",
        tags=("files",),
        query=(
            QueryParam("pattern", "搜索模式", required=True),
            QueryParam("path", "搜索目录，默认工作区"),
            QueryParam("glob", "文件过滤，例如 *.py"),
            QueryParam("ignoreCase", "忽略大小写", {"type": "boolean"}),
            QueryParam("literal", "按字面量而非正则", {"type": "boolean"}),
            QueryParam("context", "每条命中前后各带几行", {"type": "integer"}),
            QueryParam("limit", "最多多少条命中", {"type": "integer"}),
        ),
    )
    add(
        "GET",
        "/files/find",
        find_files,
        "按 glob 查找文件",
        tags=("files",),
        query=(
            QueryParam("pattern", "glob 模式", required=True),
            QueryParam("path", "搜索目录，默认工作区"),
            QueryParam("limit", "最多返回多少个路径", {"type": "integer"}),
        ),
    )

    # ---- MCP
    add("GET", "/mcp", mcp_status, "MCP 服务器状态", tags=("mcp",))
    add(
        "POST",
        "/mcp/{name}/enable",
        enable_mcp,
        "连接一个 MCP 服务器并注册它的工具",
        tags=("mcp",),
    )
    add(
        "POST",
        "/mcp/{name}/disable",
        disable_mcp,
        "断开一个 MCP 服务器并撤下它的工具",
        tags=("mcp",),
    )

    return service


# ------------------------------------------------------------------ 元信息


async def health(ctx: RequestContext) -> Response:
    """存活检查。这是唯一不需要 Token 的路由，供进程管理器探活。"""
    service = ctx.service
    return json_response(
        {
            "status": "ok",
            "version": service.version,
            "protocol": 1,
            "cwd": service.cwd,
            "auth": service.auth,
            "liveSessions": len(service.live_session_ids()),
        }
    )


async def openapi_document(ctx: RequestContext) -> Response:
    """OpenAPI 文档。从路由表生成，不是手写 JSON。"""
    return json_response(document(ctx.service.router.routes, version=ctx.service.version))


async def list_models(ctx: RequestContext) -> Response:
    """模型目录。与 ``braid models`` 读同一份目录对象。"""
    catalog = ctx.service.models.list_models()
    return json_response({"models": [model_to_wire(model) for model in catalog]})


# -------------------------------------------------------------------- 会话


async def create_session(ctx: RequestContext) -> Response:
    body: CreateSessionBody = ctx.body()
    hub = await ctx.service.registry.create(name=body.name, parent=body.parentSession)
    return json_response(
        {
            "session": ctx.service.registry.summary_of(hub.session_id).to_wire(),
            "state": state_wire(hub),
        },
        status=201,
    )


async def list_sessions(ctx: RequestContext) -> Response:
    limit = query_int(ctx.query, "limit", 50)
    assert limit is not None
    if limit <= 0:
        raise bad_request("查询参数 limit 必须是正整数")
    summaries = ctx.service.registry.list(limit=limit)
    return json_response({"sessions": [summary.to_wire() for summary in summaries]})


async def get_session(ctx: RequestContext) -> Response:
    hub = await ctx.service.registry.open(ctx.param("sessionId"))
    summary = ctx.service.registry.summary_of(hub.session_id)
    return json_response({"session": summary.to_wire(), "state": state_wire(hub)})


async def delete_session(ctx: RequestContext) -> Response:
    await ctx.service.registry.delete(ctx.param("sessionId"))
    return Response(status=204)


async def fork_session(ctx: RequestContext) -> Response:
    body: ForkSessionBody = ctx.body()
    hub = await ctx.service.registry.fork(ctx.param("sessionId"), body.entryId)
    return json_response(
        {
            "session": ctx.service.registry.summary_of(hub.session_id).to_wire(),
            "state": state_wire(hub),
        },
        status=201,
    )


# ---------------------------------------------------------------- 消息


async def send_message(ctx: RequestContext) -> Response:
    """提交一条消息。

    默认立刻返回 ``disposition: started``，进度由事件流表达；``wait=true`` 等到
    ``agent_settled`` 再返回最后一条助手消息。两条路径都走
    :meth:`SessionHub.prompt`，区别只在是否等待。
    """
    body: SendMessageBody = ctx.body()
    if not body.text.strip():
        raise bad_request("text 不能为空")
    hub = await _hub(ctx)
    images: list[ImageContent] | None = None
    if body.images:
        images = [ImageContent(data=image.data, mime_type=image.mimeType) for image in body.images]
    result = await hub.prompt(body.text, images=images, behavior=body.behavior, wait=body.wait)
    return json_response(result)


async def get_messages(ctx: RequestContext) -> Response:
    hub = await _hub(ctx)
    return json_response(
        {
            "messages": [
                transcript_message_to_wire(message) for message in hub.session.agent.state.messages
            ]
        }
    )


async def abort_session(ctx: RequestContext) -> Response:
    hub = await _hub(ctx)
    await hub.abort()
    return json_response({"aborted": True})


async def stream_events(ctx: RequestContext) -> SseStream:
    """会话事件流。

    ``ready`` 是第一帧：``{"sessionId", "seq"}``。``truncated=true`` 表示客户端要的
    起点早于缓冲，服务端没有补发——客户端应当重新拉一次状态。
    """
    hub = await _hub(ctx)
    since = _since(ctx)
    truncated = False
    try:
        subscription = hub.subscribe(since)
    except ValueError:
        # 缓冲里已经没有这一段：不补发，让客户端重新拉状态。
        subscription = hub.subscribe(None)
        truncated = True
    loop = asyncio.get_running_loop()
    session_id = hub.session_id

    def frames() -> Iterator[Frame]:
        ready: dict[str, JsonValue] = {"sessionId": session_id, "seq": hub.seq}
        if truncated:
            ready["truncated"] = True
        yield Frame(event="ready", data=_json(ready))
        while True:
            batch, closed = hub.subscription_frames(subscription)
            if closed:
                return
            if not batch:
                yield Frame(event=None)
                continue
            yield from batch

    def close() -> None:
        if not loop.is_closed():
            loop.call_soon_threadsafe(hub.unsubscribe, subscription)

    return SseStream(frames=frames(), headers={"Cache-Control": "no-cache"}, on_close=close)


# ---------------------------------------------------------------- 状态与模型


async def get_state(ctx: RequestContext) -> Response:
    hub = await _hub(ctx)
    return json_response(state_wire(hub))


async def set_model(ctx: RequestContext) -> Response:
    body: SetModelBody = ctx.body()
    hub = await _hub(ctx)
    try:
        await hub.session.set_model(body.provider, body.modelId)
    except ValueError as exc:
        raise not_found(f"模型不存在: {body.provider}/{body.modelId}") from exc
    return json_response({"model": model_to_wire(hub.session.model)})


async def set_thinking(ctx: RequestContext) -> Response:
    body: SetThinkingBody = ctx.body()
    hub = await _hub(ctx)
    await hub.session.set_thinking_level(body.level)
    return json_response({"thinkingLevel": hub.session.thinking_level})


async def compact_session(ctx: RequestContext) -> Response:
    body: CompactBody = ctx.body()
    hub = await _hub(ctx)
    try:
        result = await hub.session.compact(body.instructions)
    except SummarizationError as exc:
        raise conflict(f"上下文压缩失败: {exc}") from exc
    return json_response(compaction_result_to_wire(result))


async def plan_session(ctx: RequestContext) -> Response:
    """规划模式的进入、批准与退出。

    ``approve`` 是客户端的一次显式动作，与模型无关：协议层不提供"模型自己批准"的
    路径。计划正文在 ``get_session`` 的 ``planMode`` 字段里。
    """
    body: PlanBody = ctx.body()
    hub = await _hub(ctx)
    session = hub.session
    if session.plan_mode is None:
        raise conflict("本次运行没有装配规划模式")
    try:
        if body.action == "enter":
            state = await session.enter_plan_mode(body.goal or "")
        elif body.action == "approve":
            state = await session.approve_plan()
        else:
            state = await session.leave_plan_mode()
    except RuntimeError as exc:
        raise conflict(str(exc)) from exc
    return json_response({"planMode": state.to_wire()})


# ---------------------------------------------------------------- 检查点


def _require_checkpoints(hub: SessionHub) -> None:
    if hub.session.checkpoints is None:
        raise conflict("本次运行没有启用检查点（--no-checkpoint 或没有 git）")


def _require_idle(hub: SessionHub) -> None:
    if hub.is_busy:
        raise conflict("会话正在运行，先 abort 再做撤销或重做")


async def undo_session(ctx: RequestContext) -> Response:
    hub = await _hub(ctx)
    _require_checkpoints(hub)
    _require_idle(hub)
    assert hub.session.checkpoints is not None
    try:
        result = await hub.session.checkpoints.undo()
    except (CheckpointError, GitError) as exc:
        raise conflict(str(exc)) from exc
    return json_response(undo_wire(result))


async def redo_session(ctx: RequestContext) -> Response:
    hub = await _hub(ctx)
    _require_checkpoints(hub)
    _require_idle(hub)
    assert hub.session.checkpoints is not None
    try:
        result = await hub.session.checkpoints.redo()
    except (CheckpointError, GitError) as exc:
        raise conflict(str(exc)) from exc
    return json_response(undo_wire(result))


async def get_diff(ctx: RequestContext) -> Response:
    hub = await _hub(ctx)
    _require_checkpoints(hub)
    assert hub.session.checkpoints is not None
    try:
        diff = await hub.session.checkpoints.diff()
    except (CheckpointError, GitError) as exc:
        raise conflict(str(exc)) from exc
    return json_response(diff_wire(diff))


# ------------------------------------------------------------ 批准与提问


async def pending_requests(ctx: RequestContext) -> Response:
    hub = await _hub(ctx)
    return json_response(
        {"permissions": hub.pending_permissions(), "questions": hub.pending_questions()}
    )


async def answer_permission(ctx: RequestContext) -> Response:
    body: PermissionAnswerBody = ctx.body()
    if body.scope not in APPROVAL_SCOPES:
        raise bad_request(f"未知的 scope: {body.scope}")
    hub = await _hub(ctx)
    result = hub.answer_permission(ctx.param("requestId"), body.scope)
    return json_response(result)


async def answer_question(ctx: RequestContext) -> Response:
    body: QuestionAnswerBody = ctx.body()
    hub = await _hub(ctx)
    result = hub.answer_question(ctx.param("requestId"), body.selected or (), body.custom or "")
    return json_response(result)


# -------------------------------------------------------------------- 文件


async def read_file(ctx: RequestContext) -> Response:
    """读取工作区内的文本文件。

    路径必须落在工作区里：一个可以读任意绝对路径的 HTTP 接口等于把整台机器
    交给任何拿到 Token 的客户端。符号链接按真实路径判断。
    """
    raw_path = query_str(ctx.query, "path")
    if raw_path is None:
        raise bad_request("缺少查询参数 path")
    absolute = _within_workspace(ctx.service.cwd, raw_path)
    if not os.path.isfile(absolute):
        raise not_found(f"文件不存在: {raw_path}")
    offset = query_int(ctx.query, "offset")
    limit = query_int(ctx.query, "limit")
    if offset is not None and offset < 1:
        raise bad_request("查询参数 offset 从 1 开始")
    if limit is not None and limit < 1:
        raise bad_request("查询参数 limit 必须是正整数")

    size = os.path.getsize(absolute)
    if size > FILE_MAX_READ_BYTES:
        raise ApiError(
            413,
            "file_too_large",
            f"文件 {size} 字节，超过 /files 的 {FILE_MAX_READ_BYTES} 字节上限；"
            "用 bash 或本地工具查看",
        )
    with open(absolute, encoding="utf-8", errors="replace") as handle:
        text = handle.read()
    lines = text.split("\n")
    total_lines = len(lines)
    start = (offset - 1) if offset is not None else 0
    if start >= total_lines and total_lines > 0:
        raise bad_request(f"offset {offset} 超出文件行数（共 {total_lines} 行）")
    end = min(start + limit, total_lines) if limit is not None else total_lines
    selected = "\n".join(lines[start:end])
    truncation = truncate_head(selected, max_lines=FILE_MAX_LINES, max_bytes=FILE_MAX_BYTES)
    body: dict[str, JsonValue] = {
        "path": to_posix(os.path.relpath(absolute, ctx.service.cwd)),
        "absolutePath": absolute,
        "content": truncation.content,
        "size": size,
        "totalLines": total_lines,
        "truncated": truncation.truncated,
        "truncatedBy": truncation.truncated_by,
        "limitBytes": FILE_MAX_BYTES,
        "limitLines": FILE_MAX_LINES,
    }
    if truncation.truncated:
        body["notice"] = (
            f"内容已截断（上限 {format_size(FILE_MAX_BYTES)} / {FILE_MAX_LINES} 行）；"
            "用 offset 与 limit 继续读"
        )
    return json_response(body)


async def search_files(ctx: RequestContext) -> Response:
    """内容搜索。与 ``grep`` 工具共用 :func:`search_contents`。"""
    pattern = query_str(ctx.query, "pattern")
    if pattern is None:
        raise bad_request("缺少查询参数 pattern")
    search_root = _within_workspace(ctx.service.cwd, query_str(ctx.query, "path") or ".")
    if not os.path.exists(search_root):
        raise not_found(f"路径不存在: {query_str(ctx.query, 'path')}")
    limit = query_int(ctx.query, "limit", 100)
    assert limit is not None
    context = query_int(ctx.query, "context", 0)
    assert context is not None
    outcome = await search_contents(
        LocalFileOperations(),
        search_root,
        pattern=pattern,
        glob=query_str(ctx.query, "glob"),
        ignore_case=query_bool(ctx.query, "ignoreCase"),
        literal=query_bool(ctx.query, "literal"),
        context=max(0, context),
        limit=max(1, limit),
    )
    return json_response(
        {
            "matches": [
                {
                    "path": hit.path,
                    "line": hit.line,
                    "text": hit.text,
                    "context": hit.context,
                }
                for hit in outcome.hits
            ],
            "matchCount": outcome.matches,
            "limitReached": outcome.limit_reached,
            "linesTruncated": outcome.lines_truncated,
        }
    )


async def find_files(ctx: RequestContext) -> Response:
    """按 glob 找文件。与 ``find`` 工具共用 :func:`find_paths`。"""
    pattern = query_str(ctx.query, "pattern")
    if pattern is None:
        raise bad_request("缺少查询参数 pattern")
    search_root = _within_workspace(ctx.service.cwd, query_str(ctx.query, "path") or ".")
    if not os.path.exists(search_root):
        raise not_found(f"路径不存在: {query_str(ctx.query, 'path')}")
    limit = query_int(ctx.query, "limit", 1000)
    assert limit is not None
    outcome = await find_paths(
        LocalFileOperations(), search_root, pattern=pattern, limit=max(1, limit)
    )
    return json_response({"files": list(outcome.paths), "limitReached": outcome.limit_reached})


# -------------------------------------------------------------------- MCP


async def mcp_status(ctx: RequestContext) -> Response:
    runtime = ctx.service.mcp
    if runtime is None:
        return json_response({"available": False, "servers": []})
    return json_response(
        {"available": True, "servers": [mcp_status_wire(item) for item in runtime.statuses()]}
    )


async def enable_mcp(ctx: RequestContext) -> Response:
    runtime = _require_mcp(ctx)
    status = await runtime.enable(ctx.param("name"))
    return json_response(mcp_status_wire(status))


async def disable_mcp(ctx: RequestContext) -> Response:
    runtime = _require_mcp(ctx)
    status = await runtime.disable(ctx.param("name"))
    return json_response(mcp_status_wire(status))


def _require_mcp(ctx: RequestContext) -> McpRuntime:
    runtime = ctx.service.mcp
    if runtime is None:
        raise conflict("本次运行没有连接任何 MCP 服务器")
    return runtime


# ------------------------------------------------------------------ 工具


def state_wire(hub: SessionHub) -> dict[str, JsonValue]:
    """会话状态。字段与 RPC 的 ``get_state`` 一致，客户端两处共用同一套解析。"""
    session = hub.session
    manager = session.session
    status = session.context_status()
    state: dict[str, JsonValue] = {
        "sessionId": manager.get_session_id(),
        "model": model_to_wire(session.model),
        "thinkingLevel": session.thinking_level,
        "isStreaming": hub.is_busy,
        "isCompacting": session.is_compacting,
        "steeringMode": session.agent.steering_mode,
        "followUpMode": session.agent.follow_up_mode,
        "messageCount": len(session.agent.state.messages),
        "pendingMessageCount": len(session.get_steering_messages())
        + len(session.get_follow_up_messages()),
    }
    state.update(status_wire_parts(status))
    plan = plan_wire(status)
    if plan is not None:
        state["plan"] = plan
    plan_mode = plan_mode_wire(status)
    if plan_mode is not None:
        state["planMode"] = plan_mode
    if session.checkpoints is not None:
        state["checkpoint"] = checkpoint_wire(session.checkpoints)
    session_file = manager.get_session_file()
    if session_file is not None:
        state["sessionFile"] = session_file
    name = manager.get_session_name()
    if name is not None:
        state["sessionName"] = name
    return state


async def _hub(ctx: RequestContext) -> SessionHub:
    """按路径参数打开会话。所有 ``/sessions/{id}/...`` 路由共用。"""
    return await ctx.service.registry.open(ctx.param("sessionId"))


def _since(ctx: RequestContext) -> int | None:
    """事件流的起点：``?since=N`` 优先，其次 ``Last-Event-ID`` 头。"""
    since = query_int(ctx.query, "since")
    if since is not None:
        return since
    header = ctx.headers.get("last-event-id")
    if header is None:
        return None
    try:
        return int(header)
    except ValueError:
        raise bad_request(f"Last-Event-ID 必须是整数，收到 {header!r}") from None


def _within_workspace(cwd: str, path: str) -> str:
    """把相对路径解析到工作区内，越界就拒绝。

    ``realpath`` 两边都要做：工作区里的一条符号链接可以指向 ``/etc``，只比较
    字面路径会把这种逃逸放过去。
    """
    root = os.path.realpath(cwd)
    candidate = path if os.path.isabs(path) else os.path.join(root, path)
    resolved = os.path.realpath(candidate)
    if resolved != root and not resolved.startswith(root + os.sep):
        raise ApiError(403, "forbidden_path", f"路径在工作区之外: {path}")
    return resolved


def _json(value: Mapping[str, JsonValue]) -> str:
    """一帧 SSE 的数据体。``ensure_ascii=False``：中文按原文传输。"""
    return json.dumps(dict(value), ensure_ascii=False)
