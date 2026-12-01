"""S19 假 MCP Server：一行一个 JSON-RPC 消息，走 stdio。

供测试与示例使用。行为：

- ``initialize`` → 协议版本 2025-06-18、tools 能力、服务端信息与说明；
- ``tools/list`` → echo / add / fail_tool / hang 四个工具；
- ``tools/call``：
  - ``echo`` → 原样回显 ``text``；
  - ``add`` → 文本结果 + ``structuredContent``（结构化结果兜底路径）；
  - ``fail_tool`` → ``isError: true`` 的结果（工具语义失败，非 JSON-RPC 错误）；
  - ``hang`` → 永不响应（测试超时/取消/进程崩溃）；
- ``ping`` → 空结果。

两个环境变量驱动额外行为：

- ``FAKE_MCP_EXIT_ON_CALL=<tool>``：调用指定工具后立即 ``os._exit(1)``
  （测试"进程崩溃时待处理请求收到错误"）。
- ``FAKE_MCP_PID_FILE=<path>``：启动时把自己的 pid 写进这个文件，
  供"进程退出后子进程不残留"的断言使用。

``FAKE_MCP_DYNAMIC_TOOLS=1`` 时多一个 ``set_tools`` 工具：调用后把工具表换成
给定的名字，并发一条 ``notifications/tools/list_changed``（测试客户端刷新工具表）。

``FAKE_MCP_LARGE_OUTPUT=1`` 时多三个工具，专门用来验证客户端的结果处理：

- ``big_output`` → 返回 ``lines`` 行文本（默认 3000 行），用于截断与落盘；
- ``binary_blob`` → 返回一个 ``application/octet-stream`` 内嵌资源，用于"二进制写盘
  不内联"；
- ``audio_blob`` → 返回一个 ``audio/wav`` 音频块，同样写盘。

``FAKE_MCP_FULL=1`` 时额外的能力：

- ``references`` 能力声明 ``resources`` 与 ``prompts``；
- ``resources/list`` → 一份文本资源与一份二进制资源；
- ``resources/templates/list`` → 一个文本资源模板；
- ``resources/read`` → 按 URI 返回文本或二进制内容；
- ``prompts/list`` → 一个带参数的评审模板；
- ``prompts/get`` → 把参数拼进消息正文。
"""

from __future__ import annotations

import base64
import json
import os
import sys

# stderr 横幅：客户端据此验证 stderr 截留（对应上游 "stdio fixture ready"）。
print("fake mcp server ready", file=sys.stderr, flush=True)

_pid_file = os.environ.get("FAKE_MCP_PID_FILE")
if _pid_file:
    with open(_pid_file, "w", encoding="utf-8") as handle:
        handle.write(str(os.getpid()))

CATALOG = [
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

SET_TOOLS = {
    "name": "set_tools",
    "description": "把工具表换成给定的名字，并通知客户端",
    "inputSchema": {
        "type": "object",
        "properties": {"names": {"type": "array", "items": {"type": "string"}}},
        "required": ["names"],
    },
}

#: 一段 4000 字的工具描述：验证客户端把模型可见的描述截到上限。
LONG_DESC = {
    "name": "long_desc",
    "description": "很长的描述。" * 800,
    "inputSchema": {"type": "object"},
}

DYNAMIC = bool(os.environ.get("FAKE_MCP_DYNAMIC_TOOLS"))
LARGE_OUTPUT = bool(os.environ.get("FAKE_MCP_LARGE_OUTPUT"))
FULL = bool(os.environ.get("FAKE_MCP_FULL"))

#: 一次返回几千行的文本：验证客户端截中间、写全文。
BIG_OUTPUT = {
    "name": "big_output",
    "description": "返回很多行文本",
    "inputSchema": {
        "type": "object",
        "properties": {"lines": {"type": "number"}, "prefix": {"type": "string"}},
    },
}

#: 二进制内嵌资源：验证客户端写盘，而不是内联成占位文本。
BINARY_BLOB = {
    "name": "binary_blob",
    "description": "返回一个二进制内嵌资源",
    "inputSchema": {"type": "object"},
}

#: 音频块：模型接口不收，验证客户端写盘并给出路径。
AUDIO_BLOB = {
    "name": "audio_blob",
    "description": "返回一个音频块",
    "inputSchema": {"type": "object"},
}

TOOLS = [*CATALOG, SET_TOOLS, LONG_DESC] if DYNAMIC else list(CATALOG)
if LARGE_OUTPUT:
    TOOLS.extend([BIG_OUTPUT, BINARY_BLOB, AUDIO_BLOB])


def send(message: dict[str, object]) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle(request: dict[str, object]) -> None:
    method = request.get("method")
    request_id = request.get("id")
    if request_id is None:
        return  # 通知：不需要响应。
    if method == "initialize":
        capabilities: dict[str, object] = {"tools": {}}
        if FULL:
            capabilities["resources"] = {}
            capabilities["prompts"] = {}
        result = {
            "protocolVersion": "2025-06-18",
            "capabilities": capabilities,
            "serverInfo": {"name": "fake-mcp-server", "version": "1.0.0"},
            "instructions": "这是一个测试服务端。",
        }
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif FULL and method == "resources/list":
        result = {
            "resources": [
                {
                    "uri": "file:///demo/readme.txt",
                    "name": "readme",
                    "description": "演示资源",
                    "mimeType": "text/plain",
                },
                {
                    "uri": "file:///demo/blob.bin",
                    "name": "blob",
                    "mimeType": "application/octet-stream",
                },
            ]
        }
    elif FULL and method == "resources/templates/list":
        result = {
            "resourceTemplates": [
                {
                    "uriTemplate": "file:///demo/{name}.txt",
                    "name": "demo-file",
                    "description": "按名字取演示文件",
                    "mimeType": "text/plain",
                }
            ]
        }
    elif FULL and method == "resources/read":
        params = request.get("params") or {}
        assert isinstance(params, dict)
        uri = params.get("uri")
        if uri == "file:///demo/blob.bin":
            result = {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/octet-stream",
                        "blob": base64.b64encode(bytes(range(64))).decode("ascii"),
                    }
                ]
            }
        else:
            result = {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "text/plain",
                        "text": f"资源正文：{uri}",
                    }
                ]
            }
    elif FULL and method == "prompts/list":
        result = {
            "prompts": [
                {
                    "name": "review",
                    "description": "代码评审模板",
                    "arguments": [{"name": "target", "description": "评审目标", "required": True}],
                }
            ]
        }
    elif FULL and method == "prompts/get":
        params = request.get("params") or {}
        assert isinstance(params, dict)
        arguments = params.get("arguments") or {}
        assert isinstance(arguments, dict)
        result = {
            "description": "代码评审模板",
            "messages": [
                {
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": f"请评审：{arguments.get('target', '未指定')}",
                    },
                }
            ],
        }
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
        elif name == "set_tools":
            replace_tools(arguments.get("names") or [])
            send({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
            result = {"content": [{"type": "text", "text": json.dumps(TOOLS_NAMES)}]}
        elif name == "fail_tool":
            result = {
                "content": [{"type": "text", "text": "工具内部失败：演示用"}],
                "isError": True,
            }
        elif name == "big_output":
            lines = int(arguments.get("lines") or 3000)
            prefix = str(arguments.get("prefix") or "line")
            body = "\n".join(f"{prefix}-{index:05d} " + "x" * 40 for index in range(lines))
            result = {"content": [{"type": "text", "text": body}]}
        elif name == "binary_blob":
            payload = bytes(range(256)) * 4
            result = {
                "content": [
                    {
                        "type": "resource",
                        "resource": {
                            "uri": "file:///demo/blob.bin",
                            "mimeType": "application/octet-stream",
                            "blob": base64.b64encode(payload).decode("ascii"),
                        },
                    }
                ]
            }
        elif name == "audio_blob":
            payload = b"RIFF....WAVEfmt " + bytes(range(64))
            result = {
                "content": [
                    {
                        "type": "audio",
                        "mimeType": "audio/wav",
                        "data": base64.b64encode(payload).decode("ascii"),
                    }
                ]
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


TOOLS_NAMES: list[str] = []


def replace_tools(names: object) -> None:
    """把工具表换成 ``names`` 里列出的那些，``set_tools`` 自己保留。

    只认 ``CATALOG`` 里的名字：拼错的名字被忽略，而不是造出一个不存在的工具。
    """
    global TOOLS
    assert isinstance(names, list)
    wanted = {name for name in names if isinstance(name, str)}
    selected = [tool for tool in CATALOG if tool["name"] in wanted]
    TOOLS = [*selected, SET_TOOLS, LONG_DESC] if DYNAMIC else selected
    TOOLS_NAMES.clear()
    TOOLS_NAMES.extend(str(tool["name"]) for tool in TOOLS)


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
