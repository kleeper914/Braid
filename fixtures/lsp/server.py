"""测试用的 LSP 服务器：真的 subprocess、真的 ``Content-Length`` 分帧、真的 JSON-RPC。

行为由被打开文档的内容决定，因此断言可以写得很具体：

- 某一行包含 ``BROKEN`` → 该行产生一条 ``error`` 诊断；
- 某一行包含 ``warn_me`` → 该行产生一条 ``warning`` 诊断；
- ``textDocument/definition`` → 返回文档里第一个 ``def`` / ``class`` 所在位置；
- ``textDocument/references`` → 返回所有包含光标下那个词的行；
- ``textDocument/documentSymbol`` → 按 ``def`` / ``class`` 行生成符号（带嵌套方法）；
- ``workspace/symbol`` → 在所有已打开文档里按名字子串搜索。

``initialize`` 期间会向客户端发一条 ``client/registerCapability`` 请求。客户端必须回一个
``null`` 结果，否则这个假服务器不会进入"已就绪"状态——这条路径正是真实服务器
（pyright 会发 ``window/workDoneProgress/create``）依赖的，用假服务器锁住它。

环境变量：

- ``FAKE_LSP_NO_DIAGNOSTICS=1``：永不推送诊断，用于验证客户端超时；
- ``FAKE_LSP_PID_FILE=<path>``：启动时写入自己的 pid，供"进程被清理"的断言使用；
- ``FAKE_LSP_EXIT_ON_INIT=1``：握手后立刻退出，用于验证"服务器崩溃"的错误措辞。
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

_DOCS: dict[str, dict[str, Any]] = {}
#: 客户端回过 ``client/registerCapability`` 之后才推送诊断。没回就一直等，
#: 于是"客户端不回服务器的请求"会表现为诊断超时，而不是一个悄悄通过的断言。
_HANDSHAKE_DONE = False
_DEFERRED: list[str] = []

_pid_file = os.environ.get("FAKE_LSP_PID_FILE")
if _pid_file:
    with open(_pid_file, "w", encoding="utf-8") as handle:
        handle.write(str(os.getpid()))

print("fake lsp server ready", file=sys.stderr, flush=True)


def read_message() -> dict[str, Any] | None:
    length: int | None = None
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        stripped = line.strip()
        if not stripped:
            break
        name, _, value = stripped.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value.strip())
    if length is None:
        return None
    body = sys.stdin.buffer.read(length)
    parsed: dict[str, Any] = json.loads(body)
    return parsed


def send(payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    sys.stdout.buffer.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    sys.stdout.buffer.flush()


def respond(request_id: Any, result: Any) -> None:
    send({"jsonrpc": "2.0", "id": request_id, "result": result})


def publish(uri: str) -> None:
    if os.environ.get("FAKE_LSP_NO_DIAGNOSTICS"):
        return
    if not _HANDSHAKE_DONE:
        _DEFERRED.append(uri)
        return
    doc = _DOCS.get(uri)
    if doc is None:
        return
    diagnostics: list[dict[str, Any]] = []
    for index, line in enumerate(str(doc["text"]).splitlines()):
        if "BROKEN" in line:
            diagnostics.append(
                {
                    "range": {
                        "start": {"line": index, "character": 0},
                        "end": {"line": index, "character": len(line)},
                    },
                    "severity": 1,
                    "message": f"BROKEN token on line {index + 1}",
                    "code": "fake-broken",
                    "source": "fake-lsp",
                }
            )
        if "warn_me" in line:
            diagnostics.append(
                {
                    "range": {
                        "start": {"line": index, "character": 0},
                        "end": {"line": index, "character": len(line)},
                    },
                    "severity": 2,
                    "message": "warn_me is a warning",
                    "source": "fake-lsp",
                }
            )
    send(
        {
            "jsonrpc": "2.0",
            "method": "textDocument/publishDiagnostics",
            "params": {"uri": uri, "version": doc["version"], "diagnostics": diagnostics},
        }
    )


def symbols_for(uri: str) -> list[dict[str, Any]]:
    doc = _DOCS.get(uri)
    if doc is None:
        return []
    symbols: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for index, line in enumerate(str(doc["text"]).splitlines()):
        stripped = line.strip()
        if stripped.startswith("def "):
            name = stripped[4:].split("(")[0].strip()
            selection = {
                "start": {"line": index, "character": 4},
                "end": {"line": index, "character": 4 + len(name)},
            }
            symbol = {
                "name": name,
                "kind": 12,
                "range": {"start": {"line": index, "character": 0}, "end": selection["end"]},
                "selectionRange": selection,
                "children": [],
            }
            if line.startswith("    ") and current is not None:
                current["children"].append(symbol)
            else:
                symbols.append(symbol)
                current = symbol
        elif stripped.startswith("class "):
            name = stripped[6:].split(":")[0].split("(")[0].strip()
            selection = {
                "start": {"line": index, "character": 6},
                "end": {"line": index, "character": 6 + len(name)},
            }
            symbol = {
                "name": name,
                "kind": 5,
                "range": {"start": {"line": index, "character": 0}, "end": selection["end"]},
                "selectionRange": selection,
                "children": [],
            }
            symbols.append(symbol)
            current = symbol
    return symbols


def word_at(uri: str, line: int, character: int) -> str:
    doc = _DOCS.get(uri)
    if doc is None:
        return ""
    lines = str(doc["text"]).splitlines()
    if line >= len(lines):
        return ""
    text = lines[line]
    if character >= len(text):
        return ""
    start = character
    while start > 0 and (text[start - 1].isalnum() or text[start - 1] == "_"):
        start -= 1
    end = character
    while end < len(text) and (text[end].isalnum() or text[end] == "_"):
        end += 1
    return text[start:end]


def handle(message: dict[str, Any]) -> None:
    method = message.get("method")
    params = message.get("params") or {}
    request_id = message.get("id")

    if method == "initialize":
        respond(
            request_id,
            {
                "capabilities": {
                    "textDocumentSync": 2,
                    "definitionProvider": True,
                    "referencesProvider": True,
                    "documentSymbolProvider": True,
                    "workspaceSymbolProvider": True,
                },
                "serverInfo": {"name": "fake-lsp", "version": "0.1.0"},
            },
        )
        # 服务器 → 客户端请求：客户端必须回 null，_READY 才会打开。
        send(
            {
                "jsonrpc": "2.0",
                "id": "srv-1",
                "method": "client/registerCapability",
                "params": {"registrations": []},
            }
        )
        return
    if method == "initialized":
        return
    if method == "shutdown":
        respond(request_id, None)
        return
    if method == "exit":
        sys.exit(0)

    if method == "textDocument/didOpen":
        doc = params["textDocument"]
        _DOCS[doc["uri"]] = {"version": doc["version"], "text": doc["text"]}
        if os.environ.get("FAKE_LSP_EXIT_ON_INIT"):
            sys.exit(1)
        publish(doc["uri"])
        return
    if method == "textDocument/didChange":
        doc = params["textDocument"]
        entry = _DOCS.setdefault(doc["uri"], {"version": doc["version"], "text": ""})
        entry["version"] = doc["version"]
        entry["text"] = params["contentChanges"][-1]["text"]
        publish(doc["uri"])
        return
    if method == "textDocument/definition":
        uri = params["textDocument"]["uri"]
        symbols = symbols_for(uri)
        if not symbols:
            respond(request_id, None)
            return
        first = symbols[0]
        respond(request_id, [{"uri": uri, "range": first["selectionRange"]}])
        return
    if method == "textDocument/references":
        uri = params["textDocument"]["uri"]
        word = word_at(uri, params["position"]["line"], params["position"]["character"])
        doc = _DOCS.get(uri)
        locations = []
        if word and doc is not None:
            for index, line in enumerate(str(doc["text"]).splitlines()):
                if word in line:
                    locations.append(
                        {
                            "uri": uri,
                            "range": {
                                "start": {"line": index, "character": line.index(word)},
                                "end": {
                                    "line": index,
                                    "character": line.index(word) + len(word),
                                },
                            },
                        }
                    )
        respond(request_id, locations)
        return
    if method == "textDocument/documentSymbol":
        respond(request_id, symbols_for(params["textDocument"]["uri"]))
        return
    if method == "workspace/symbol":
        query = str(params.get("query", ""))
        found: list[dict[str, Any]] = []
        for uri in _DOCS:
            for symbol in symbols_for(uri):
                if query in symbol["name"]:
                    found.append(
                        {
                            "name": symbol["name"],
                            "kind": symbol["kind"],
                            "location": {"uri": uri, "range": symbol["selectionRange"]},
                        }
                    )
        respond(request_id, found)
        return
    if request_id is not None:
        send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        )


def main() -> None:
    global _HANDSHAKE_DONE
    while True:
        message = read_message()
        if message is None:
            return
        if "method" not in message:
            # 客户端对我们请求（``client/registerCapability``）的回应。协议上必须回；
            # 收到之后才推送之前攒下的诊断。
            _HANDSHAKE_DONE = True
            deferred, _DEFERRED[:] = list(_DEFERRED), []
            for uri in deferred:
                publish(uri)
            continue
        handle(message)


if __name__ == "__main__":
    main()
