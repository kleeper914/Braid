"""先吐一行垃圾再正常应答的服务端。

验证 stdio 传输的分帧容错：坏行变成 error 事件，连接不中断，后续请求照常。
"""

from __future__ import annotations

import json
import sys

# 第一行输出不是合法 JSON：客户端必须上报解析错误但不能死掉。
sys.stdout.write("this is definitely not json\n")
sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        request = json.loads(line)
    except json.JSONDecodeError:
        continue
    if request.get("id") is None:
        continue
    if request.get("method") == "initialize":
        result = {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "serverInfo": {"name": "garbage-server", "version": "1.0.0"},
        }
    elif request.get("method") == "ping":
        result = {}
    else:
        sys.stdout.write(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": request["id"],
                    "error": {"code": -32601, "message": "not found"},
                }
            )
            + "\n"
        )
        sys.stdout.flush()
        continue
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}) + "\n")
    sys.stdout.flush()
