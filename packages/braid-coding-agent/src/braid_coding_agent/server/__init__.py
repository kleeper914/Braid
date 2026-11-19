"""HTTP 服务与 Python SDK 的服务端部分。

对外只有三类东西需要被调用方知道：

- :func:`create_service`：把注册表、模型目录与 MCP 运行时组成一套接口；
- :func:`run_http_service` / :func:`serve`：起一个监听端口的服务；
- :class:`SessionRegistry`：会话的创建、打开与删除。

路由表、请求上下文与 schema 属于实现细节，测试可以直接用，产品代码不必关心。
"""

from braid_coding_agent.server.errors import ApiError
from braid_coding_agent.server.http_server import (
    BraidHTTPServer,
    create_http_server,
    run_http_service,
)
from braid_coding_agent.server.registry import SessionRegistry, SessionSummary
from braid_coding_agent.server.router import (
    Frame,
    HttpRequest,
    QueryParam,
    RequestContext,
    Response,
    Route,
    Router,
    SseStream,
)
from braid_coding_agent.server.run import ServerConfigError, ServerOptions, resolve_token, serve
from braid_coding_agent.server.service import Service, create_service, state_wire

__all__ = [
    "ApiError",
    "BraidHTTPServer",
    "Frame",
    "HttpRequest",
    "QueryParam",
    "RequestContext",
    "Response",
    "Route",
    "Router",
    "ServerConfigError",
    "ServerOptions",
    "Service",
    "SessionRegistry",
    "SessionSummary",
    "SseStream",
    "create_http_server",
    "create_service",
    "resolve_token",
    "run_http_service",
    "serve",
    "state_wire",
]
