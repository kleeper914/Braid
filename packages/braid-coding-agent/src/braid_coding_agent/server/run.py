"""``braid serve`` 的启动流程：令牌检查、注册表、服务对象、监听行。

CLI 负责把装配参数准备好（模型、工具、权限、MCP 都在那边），这里只把它们变成
一个长期运行的服务。两者的边界是 :class:`~braid_coding_agent.assembly.SessionAssembler`：
服务端不重新解释命令行参数，也不自己造工具。

## 监听地址与令牌

默认只监听 ``127.0.0.1``。监听其他地址时必须给出令牌：一个把 Agent 的读写能力
暴露到局域网的 HTTP 服务，没有令牌就等于没有认证。令牌来源是 ``--token`` 或
``BRAID_SERVER_TOKEN``，两者都没有又监听非本机地址时直接拒绝启动。

已经配置令牌时，``/health`` 仍然不需要它——进程管理器探活不该依赖业务凭证。

## 启动行

stdout 上打印一行 JSON，脚本与测试据此拿到实际端口（``--port 0`` 由系统分配）：

```json
{"type":"listening","url":"http://127.0.0.1:4096","host":"127.0.0.1","port":4096,"auth":"token"}
```
"""

from __future__ import annotations

import ipaddress
import json
import os
import sys
from dataclasses import dataclass

from braid_ai import Models
from braid_ai.utils.clock import Clock
from braid_coding_agent.assembly import SessionAssembler
from braid_coding_agent.mcp import McpRuntime
from braid_coding_agent.server.http_server import BraidHTTPServer, run_http_service
from braid_coding_agent.server.registry import SessionRegistry
from braid_coding_agent.server.service import create_service

__all__ = ["ServerConfigError", "resolve_token", "serve"]

#: 令牌的环境变量名。
TOKEN_ENV = "BRAID_SERVER_TOKEN"


class ServerConfigError(Exception):
    """服务启动参数不成立（监听地址、端口、令牌）。CLI 翻成退出码 1。"""


@dataclass(slots=True)
class ServerOptions:
    """启动服务的全部参数。"""

    host: str = "127.0.0.1"
    port: int = 4096
    token: str | None = None
    cors_origins: tuple[str, ...] = ()


def resolve_token(host: str, explicit: str | None) -> str | None:
    """定下这次运行使用的令牌。

    :raises ServerConfigError: 监听非本机地址又没有令牌。
    """
    token = explicit if explicit is not None else os.environ.get(TOKEN_ENV)
    if token is not None and not token.strip():
        raise ServerConfigError("令牌不能是空字符串")
    if token is None and not _is_loopback(host):
        raise ServerConfigError(
            f"监听 {host} 时必须配置令牌：用 --token 或环境变量 {TOKEN_ENV}。"
            "否则任何能访问这个端口的人都能读写你的工作区"
        )
    return token


def _is_loopback(host: str) -> bool:
    """主机名或地址是否是本机回环。"""
    if host in ("localhost", ""):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        # 不是 IP 字面量：一个主机名可能解析到本机，也可能不是。按"不是本机"处理，
        # 于是这类地址必须配令牌——失败关闭。
        return False


async def serve(
    *,
    assembler: SessionAssembler,
    models: Models,
    mcp: McpRuntime | None,
    cwd: str,
    session_dir: str | None,
    clock: Clock,
    version: str,
    options: ServerOptions,
) -> int:
    """启动 HTTP 服务，直到收到 ``SIGTERM`` / ``SIGHUP``。

    :param session_dir: ``None`` 表示只保留内存会话（``--no-session``）。
    :param options: 监听地址、端口、令牌与 CORS 来源。
    """
    token = resolve_token(options.host, options.token)
    if not 0 <= options.port <= 65535:
        raise ServerConfigError(f"端口必须在 0 到 65535 之间，收到 {options.port}")
    registry = SessionRegistry(
        assembler=assembler,
        cwd=cwd,
        session_dir=session_dir,
        clock=clock,
    )
    service = create_service(
        registry=registry,
        models=models,
        mcp=mcp,
        cwd=cwd,
        version=version,
        auth="token" if token is not None else "none",
    )

    def announce(server: BraidHTTPServer) -> None:
        """把实际监听地址写给调用方。``--port 0`` 时这里才是真实端口。"""
        host, port = server.server_address[0], server.server_address[1]
        record = {
            "type": "listening",
            "url": f"http://{host}:{port}",
            "host": host,
            "port": port,
            "auth": "token" if token is not None else "none",
        }
        print(json.dumps(record, ensure_ascii=False), file=sys.stdout, flush=True)
        if token is not None:
            print(
                f"braid: 使用 Authorization: Bearer <token> 访问（令牌来自 "
                f"--token 或 {TOKEN_ENV}）",
                file=sys.stderr,
                flush=True,
            )

    return await run_http_service(
        service=service,
        host=options.host,
        port=options.port,
        token=token,
        cors_origins=options.cors_origins,
        on_listening=announce,
    )
