"""路由表与请求上下文。

路由是显式的数据，不是装饰器在导入期收集的副作用：一份路由表同时喂给
HTTP 适配器、OpenAPI 文档与测试，三处读同一份定义。

## 路径参数

模板写成 ``/sessions/{sessionId}/messages``，匹配时按 ``{name}`` 切段。只支持
整段参数，不支持段内通配——本服务的资源 id 都是单个路径段，段的内部结构交给
服务端校验。

## 查询参数

``query_int`` / ``query_bool`` / ``query_str`` 做类型转换，转不动就是 400。
让处理函数自己 ``int(...)`` 会在异常文本里漏出 Python 的类型名，客户端拿它
没法判断这是不是自己的错。
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from braid_ai.types import JsonValue

from .errors import ApiError, bad_request

if TYPE_CHECKING:
    from .service import Service

__all__ = [
    "Frame",
    "HttpRequest",
    "QueryParam",
    "RequestContext",
    "Response",
    "Route",
    "Router",
    "SseStream",
    "json_response",
    "query_bool",
    "query_int",
    "query_str",
]


@dataclass(slots=True, frozen=True)
class HttpRequest:
    """一条已经读进内存的 HTTP 请求。请求体大小由适配器先设上限。"""

    method: str
    path: str
    query: Mapping[str, str]
    headers: Mapping[str, str]
    body: bytes


@dataclass(slots=True)
class Response:
    """JSON 响应。``body`` 为 ``None`` 时不写响应体（204）。"""

    status: int = 200
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict[str, str])


@dataclass(slots=True, frozen=True)
class Frame:
    """一帧 SSE。``event`` 为 ``None`` 时写成注释行（心跳），客户端不会看到事件。"""

    event: str | None
    data: str = ""
    id: str | None = None


@dataclass(slots=True)
class SseStream:
    """SSE 响应：适配器负责分帧与心跳，处理函数只产出帧。

    ``frames`` 在请求线程里迭代；``on_close`` 在同一线程的 ``finally`` 里调用，
    用来把订阅者从会话上摘掉。它必须是线程安全的（通常是
    ``loop.call_soon_threadsafe`` 的包装）。
    """

    frames: Iterator[Frame]
    headers: dict[str, str] = field(default_factory=dict[str, str])
    on_close: Callable[[], None] | None = None


type Handler = Callable[[RequestContext], Awaitable[Response | SseStream]]
type Transport = Response | SseStream


def json_response(body: Any, status: int = 200) -> Response:
    """JSON 响应。所有 2xx 的业务返回都走它。"""
    return Response(status=status, body=body)


@dataclass(slots=True, frozen=True)
class QueryParam:
    """一条查询参数声明。只用于生成 OpenAPI；实际读取由处理函数完成。"""

    name: str
    description: str
    schema: dict[str, Any] = field(default_factory=lambda: {"type": "string"})
    required: bool = False


@dataclass(slots=True, frozen=True)
class Route:
    """一条路由。

    :param body: 请求体的 dataclass 类型。``None`` 表示这条路由不收请求体。
        它只用于生成 OpenAPI 文档；解码由处理函数调用 :meth:`RequestContext.body`
        完成，那一步才带字段级错误信息。
    :param summary: 一句话说明，进 OpenAPI。
    :param response: 成功响应的 Schema，进 OpenAPI。
    :param query: 查询参数声明，进 OpenAPI。
    """

    method: str
    path: str
    handler: Handler
    summary: str
    body: type | None = None
    response: dict[str, Any] | None = None
    status: int = 200
    tags: tuple[str, ...] = ()
    query: tuple[QueryParam, ...] = ()
    sse: bool = False
    #: 处理函数在事件循环上的最长等待秒数。``wait=true`` 的发送与压缩要放宽。
    timeout: float = 60.0


class Router:
    """路由集合。按"路径段数 + 字面量优先"匹配，避免 ``/sessions/{id}`` 抢走
    ``/sessions/{id}/messages``。"""

    def __init__(self) -> None:
        self._routes: list[Route] = []

    @property
    def routes(self) -> list[Route]:
        """全部路由，按注册顺序。OpenAPI 文档与测试都读它。"""
        return list(self._routes)

    def add(self, route: Route) -> None:
        """注册一条路由。同方法同模板重复注册直接失败——那是代码缺陷。"""
        for existing in self._routes:
            if existing.method == route.method and existing.path == route.path:
                raise ValueError(f"重复路由: {route.method} {route.path}")
        self._routes.append(route)

    def match(self, method: str, path: str) -> tuple[Route, dict[str, str]] | None:
        """找到路由与路径参数。路径先做一次 ``rstrip('/')`` 归一化。"""
        normalized = path.rstrip("/") or "/"
        best: tuple[Route, dict[str, str]] | None = None
        best_score = -1
        for route in self._routes:
            if route.method != method:
                continue
            params = _match_path(route.path, normalized)
            if params is None:
                continue
            score = _specificity(route.path)
            if score > best_score:
                best = (route, params)
                best_score = score
        return best

    def allowed_methods(self, path: str) -> list[str]:
        """这条路径上还有哪些方法（用于 405 响应里的 ``Allow`` 头）。"""
        normalized = path.rstrip("/") or "/"
        return [
            route.method
            for route in self._routes
            if _match_path(route.path, normalized) is not None
        ]


def _match_path(template: str, path: str) -> dict[str, str] | None:
    """按段匹配。字面量段必须相等，``{name}`` 段吃掉一段非空路径。"""
    template_parts = [part for part in template.strip("/").split("/") if part]
    path_parts = [part for part in path.strip("/").split("/") if part]
    if len(template_parts) != len(path_parts):
        return None
    params: dict[str, str] = {}
    for expected, actual in zip(template_parts, path_parts, strict=True):
        if expected.startswith("{") and expected.endswith("}"):
            params[expected[1:-1]] = actual
        elif expected != actual:
            return None
    return params


def _specificity(template: str) -> int:
    """字面量段越多越具体。``/sessions/{id}/messages`` 因此压过 ``/sessions/{id}/{x}``。"""
    return sum(1 for part in template.strip("/").split("/") if not part.startswith("{"))


@dataclass(slots=True)
class RequestContext:
    """一次路由调用需要的全部输入。

    ``body()`` 延迟解码：GET 路由不收请求体，解码它只会把一条正常的查询变成 400。
    """

    request: HttpRequest
    params: dict[str, str]
    service: Service
    route: Route
    _decoded: Any = None
    _decoded_done: bool = False

    @property
    def query(self) -> Mapping[str, str]:
        return self.request.query

    @property
    def headers(self) -> Mapping[str, str]:
        return self.request.headers

    def param(self, name: str) -> str:
        """路径参数。模板与匹配器保证它存在。"""
        value = self.params.get(name)
        if value is None:
            raise ApiError(500, "internal", f"路由缺少路径参数 {name}")
        return value

    def body(self) -> Any:
        """按路由声明的 dataclass 解码请求体，结果缓存。"""
        if self._decoded_done:
            return self._decoded
        payload: JsonValue | None = None
        if self.request.body:
            try:
                payload = json.loads(self.request.body)
            except json.JSONDecodeError as exc:
                raise bad_request(f"请求体不是合法 JSON: {exc.msg}") from None
        decoded = None if self.route.body is None else self.service.decode(self.route.body, payload)
        self._decoded = decoded
        self._decoded_done = True
        return decoded


def query_int(query: Mapping[str, str], name: str, default: int | None = None) -> int | None:
    """读一个整数查询参数。缺省返回 ``default``，给了却不是整数就 400。"""
    raw = query.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        raise bad_request(f"查询参数 {name} 必须是整数，收到 {raw!r}") from None


def query_bool(query: Mapping[str, str], name: str, default: bool = False) -> bool:
    """读一个布尔查询参数，接受 ``true/1/yes`` 与 ``false/0/no``。"""
    raw = query.get(name)
    if raw is None or raw == "":
        return default
    lowered = raw.lower()
    if lowered in ("true", "1", "yes"):
        return True
    if lowered in ("false", "0", "no"):
        return False
    raise bad_request(f"查询参数 {name} 必须是布尔值，收到 {raw!r}")


def query_str(query: Mapping[str, str], name: str, default: str | None = None) -> str | None:
    """读一个字符串查询参数。空串按缺省处理。"""
    raw = query.get(name)
    return default if raw is None or raw == "" else raw
