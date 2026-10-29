"""S19 假 MCP Server：一行一个 JSON-RPC 消息，走 stdio。

供测试与示例使用。行为：

- ``initialize`` → 协议版本 2025-06-18、tools 能力、服务端信息与说明；
- ``tools/list`` → echo / add / fail_tool / hang 四个工具；
- ``tools/call``：
  - ``echo`` → 原样回显 ``text``；
  - ``add`` → 文本结果 + ``structuredContent``（结构化结果兜底路径）；
  - ``fail_tool`` → ``isError: true`` 的结果（工具语义失败，非 JSON-RPC 错误）；
  - ``hang`` → 永不响应（测试超时/取消/进程崩溃）；
- ``ping`` → 空结果；
- 环境变量 ``FAKE_MCP_EXIT_ON_CALL=<tool>``：调用指定工具后立即 ``os._exit(1)``
  （测试"进程崩溃时待处理请求收到错误"）。
"""

from __future__ import annotations

import json
import os
import sys

# stderr 横幅：客户端据此验证 stderr 截留（对应上游 "stdio fixture ready"）。
print("fake mcp server ready", file=sys.stderr, flush=True)

TOOLS = [
    {
        "name": "echo",
        "description": "原样回显文本",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "add",
        "description": "两数相加",
        "inputSchema": {
            "type": "object",
            "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
            "required": ["a", "b"],
        },
    },
    {"name": "fail_tool", "description": "总是报工具错误", "inputSchema": {"type": "object"}},
    {"name": "hang", "description": "永不返回", "inputSchema": {"type": "object"}},
]


def send(message: dict[str, object]) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle(request: dict[str, object]) -> None:
    method = request.get("method")
    request_id = request.get("id")
    if request_id is None:
        return  # 通知：不需要响应。
    if method == "initialize":
        result = {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "fake-mcp-server", "version": "1.0.0"},
            "instructions": "这是一个测试服务端。",
        }
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = request.get("params") or {}
        assert isinstance(params, dict)
        name = params.get("name")
        arguments = params.get("arguments") or {}
        assert isinstance(arguments, dict)
        exit_on = os.environ.get("FAKE_MCP_EXIT_ON_CALL")
        if exit_on and exit_on == name:
            os._exit(1)
        if name == "echo":
            result = {"content": [{"type": "text", "text": str(arguments.get("text", ""))}]}
        elif name == "add":
            value = float(arguments.get("a", 0)) + float(arguments.get("b", 0))
            result = {
                "content": [
                    {"type": "text", "text": str(int(value) if value.is_integer() else value)}
                ],
                "structuredContent": {"sum": int(value) if value.is_integer() else value},
            }
        elif name == "fail_tool":
            result = {
                "content": [{"type": "text", "text": "工具内部失败：演示用"}],
                "isError": True,
            }
        else:
            # hang：写一行注释到 stderr 再悬挂，帮助诊断卡住的是谁。
            print(f"hang: ignoring {name}", file=sys.stderr, flush=True)
            return
    elif method == "ping":
        result = {}
    else:
        send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32601, "message": f"not found: {method}"},
            }
        )
        return
    send({"jsonrpc": "2.0", "id": request_id, "result": result})


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(request, dict):
            handle(request)


if __name__ == "__main__":
    main()
