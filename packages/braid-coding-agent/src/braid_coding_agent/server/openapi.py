"""从路由表生成 OpenAPI 3.1 文档。

文档不是手写 JSON，也不是另一份路由声明：路径、方法、查询参数、请求体与成功响应
全部来自 :class:`~braid_coding_agent.server.router.Route` 与请求体 dataclass 的类型
注解。新增一条路由，文档自动多一条——手写文档最典型的失败是"代码改了，文档没改"。

请求体 Schema 由 :func:`braid_coding_agent.server.schema.describe` 生成，与运行时
校验读同一份注解，因此不会出现"文档说可选、服务端说必填"。

## 401 与错误体

除 ``/health`` 之外的路径都可能返回 401，错误形状统一是
``{"error": {"code", "message"}}``。这两条写在文档的 ``components`` 里，
每条路由用 ``$ref`` 引用，不重复展开。
"""

from __future__ import annotations

import re
from typing import Any

from .router import Route
from .schema import describe

__all__ = ["document", "error_responses"]

_PATH_PARAM = re.compile(r"\{([^}]+)\}")

_ERROR_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "error": {
            "type": "object",
            "properties": {
                "code": {"type": "string"},
                "message": {"type": "string"},
                "details": {"type": "object"},
            },
            "required": ["code", "message"],
        }
    },
    "required": ["error"],
}


def document(routes: list[Route], *, version: str, title: str = "Braid HTTP API") -> dict[str, Any]:
    """路由表 → OpenAPI 文档。"""
    paths: dict[str, dict[str, Any]] = {}
    for route in routes:
        entry = paths.setdefault(route.path, {})
        entry[route.method.lower()] = _operation(route)
    return {
        "openapi": "3.1.0",
        "info": {
            "title": title,
            "version": version,
            "description": (
                "Braid 的 HTTP 接口。会话、消息、事件流、模型、文件、MCP 与检查点"
                "共用一套 JSON 形状；事件流是 Server-Sent Events。"
            ),
        },
        "servers": [{"url": "/"}],
        "paths": paths,
        "components": {
            "schemas": {"Error": _ERROR_SCHEMA},
            "responses": error_responses(),
            "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}},
        },
        "security": [{"bearer": []}],
    }


def _operation(route: Route) -> dict[str, Any]:
    """一条路由 → 一个 operation 对象。"""
    operation: dict[str, Any] = {
        "summary": route.summary,
        "operationId": _operation_id(route),
        "responses": {
            str(route.status): {"description": "成功", **_response_content(route)},
            "400": {"$ref": "#/components/responses/BadRequest"},
            "401": {"$ref": "#/components/responses/Unauthorized"},
            "404": {"$ref": "#/components/responses/NotFound"},
        },
    }
    if route.tags:
        operation["tags"] = list(route.tags)
    parameters = _parameters(route)
    if parameters:
        operation["parameters"] = parameters
    if route.body is not None:
        operation["requestBody"] = {
            "required": True,
            "content": {"application/json": {"schema": describe(route.body)}},
        }
    return operation


def _response_content(route: Route) -> dict[str, Any]:
    """成功响应体。SSE 路由声明成 ``text/event-stream``。"""
    if route.sse:
        return {"content": {"text/event-stream": {"schema": {"type": "string"}}}}
    if route.response is None:
        return {"content": {}}
    return {"content": {"application/json": {"schema": route.response}}}


def _parameters(route: Route) -> list[Any]:
    """路径参数 + 查询参数。"""
    parameters: list[Any] = [
        {
            "name": name,
            "in": "path",
            "required": True,
            "schema": {"type": "string"},
        }
        for name in _PATH_PARAM.findall(route.path)
    ]
    for param in route.query:
        parameters.append(
            {
                "name": param.name,
                "in": "query",
                "required": param.required,
                "description": param.description,
                "schema": param.schema,
            }
        )
    return parameters


def _operation_id(route: Route) -> str:
    """``GET /sessions/{id}/messages`` → ``get_sessions_id_messages``。"""
    pieces = [route.method.lower()]
    for part in route.path.strip("/").split("/"):
        if not part:
            continue
        pieces.append(_PATH_PARAM.sub(r"\1", part).replace("-", "_"))
    return "_".join(pieces)


def error_responses() -> dict[str, Any]:
    """错误响应的共享定义，放进 ``components.responses``。"""
    schema = {"$ref": "#/components/schemas/Error"}
    return {
        "BadRequest": {
            "description": "请求不合法",
            "content": {"application/json": {"schema": schema}},
        },
        "Unauthorized": {
            "description": "缺少或无效的 Bearer Token",
            "content": {"application/json": {"schema": schema}},
        },
        "NotFound": {
            "description": "资源不存在",
            "content": {"application/json": {"schema": schema}},
        },
    }
