"""分帧与错误的纯函数部分：不需要启动任何进程。

这里覆盖的是"对面不是一台正常语言服务器"时的行为：缺长度、长度非法、正文不是 JSON、
单行头部长得离谱、管道提前关闭。它们的共同点是**不能**被当成"没有诊断"——静默放过
会让模型以为代码没问题。
"""

from __future__ import annotations

import asyncio

import pytest

from braid_coding_agent.lsp.client import _read_message
from braid_coding_agent.lsp.protocol import (
    MAX_MESSAGE_BYTES,
    LspProtocolError,
    LspResponseError,
    LspServerGone,
    LspTimeout,
    decode_message,
    encode_message,
)


def reader_with(data: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    reader.feed_eof()
    return reader


async def test_encode_and_read_round_trip() -> None:
    payload = {"jsonrpc": "2.0", "id": 7, "result": {"文字": "中文也算长度"}}
    frame = encode_message(payload)
    assert frame.startswith(b"Content-Length: ")
    assert b"\r\n\r\n" in frame
    message = await _read_message(reader_with(frame))
    assert message == payload


async def test_unknown_headers_are_ignored() -> None:
    body = b'{"jsonrpc":"2.0","id":1,"result":null}'
    frame = b"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n"
    frame += f"Content-Length: {len(body)}\r\n\r\n".encode() + body
    assert await _read_message(reader_with(frame)) == {
        "jsonrpc": "2.0",
        "id": 1,
        "result": None,
    }


async def test_two_messages_in_one_stream_are_read_one_at_a_time() -> None:
    first = encode_message({"jsonrpc": "2.0", "id": 1, "result": "a"})
    second = encode_message({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics"})
    reader = reader_with(first + second)
    assert (await _read_message(reader))["id"] == 1
    assert (await _read_message(reader))["method"] == "textDocument/publishDiagnostics"


async def test_missing_length_is_a_protocol_error() -> None:
    with pytest.raises(LspProtocolError, match="Content-Length"):
        await _read_message(reader_with(b"X-Other: 1\r\n\r\n{}"))


async def test_invalid_length_is_a_protocol_error() -> None:
    with pytest.raises(LspProtocolError, match="Content-Length"):
        await _read_message(reader_with(b"Content-Length: abc\r\n\r\n{}"))


async def test_absurd_length_is_rejected_before_reading_the_body() -> None:
    header = f"Content-Length: {MAX_MESSAGE_BYTES + 1}\r\n\r\n".encode()
    with pytest.raises(LspProtocolError, match="超出允许范围"):
        await _read_message(reader_with(header))


async def test_body_that_is_not_json_is_a_protocol_error() -> None:
    body = b"{not json"
    frame = f"Content-Length: {len(body)}\r\n\r\n".encode() + body
    with pytest.raises(LspProtocolError, match="合法 JSON"):
        await _read_message(reader_with(frame))


async def test_body_that_is_not_an_object_is_a_protocol_error() -> None:
    body = b"[1, 2, 3]"
    frame = f"Content-Length: {len(body)}\r\n\r\n".encode() + body
    with pytest.raises(LspProtocolError, match="JSON 对象"):
        await _read_message(reader_with(frame))


async def test_closed_stream_is_reported_as_server_gone() -> None:
    with pytest.raises(LspServerGone):
        await _read_message(reader_with(b""))


async def test_partial_body_is_reported_as_incomplete_read() -> None:
    frame = b"Content-Length: 40\r\n\r\n{}"
    with pytest.raises(asyncio.IncompleteReadError):
        await _read_message(reader_with(frame))


def test_decode_message_rejects_scalars() -> None:
    with pytest.raises(LspProtocolError, match="JSON 对象"):
        decode_message(b'"a string"')


def test_error_types_carry_the_context_a_model_can_act_on() -> None:
    response = LspResponseError("textDocument/definition", -32601, "Method not found")
    assert "textDocument/definition" in str(response)
    assert response.code == -32601
    timeout = LspTimeout("textDocument/references", 2.5)
    assert timeout.seconds == 2.5
