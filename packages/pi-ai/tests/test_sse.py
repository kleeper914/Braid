"""S03 契约测试（二）：SSE 分帧。

SSE 的坑全在"边界"上：一帧跨多个字节块、一个字节块里有多个帧、CRLF 被切成
``\\r`` + ``\\n``、UTF-8 多字节字符跨块。这些都不是理论问题——真实网络下都会发生。

这里只测解码器，不测 HTTP：Provider 的集成测试在 ``providers/test_openai_compat.py``。
"""

from __future__ import annotations

import pytest

from pi_ai.sse import SseDecoder, iter_sse_payloads


def decode(chunks: list[bytes]) -> list[str]:
    decoder = SseDecoder()
    payloads: list[str] = []
    for chunk in chunks:
        payloads.extend(decoder.feed(chunk))
    payloads.extend(decoder.flush())
    return payloads


def test_single_frame() -> None:
    assert decode([b'data: {"a":1}\n\n']) == ['{"a":1}']


def test_multiple_frames_in_one_chunk() -> None:
    assert decode([b"data: one\n\ndata: two\n\n"]) == ["one", "two"]


def test_frame_without_trailing_blank_line_is_delivered_on_flush() -> None:
    """有些服务在最后一个 chunk 后直接关连接，不会补空行。"""
    assert decode([b"data: last"]) == ["last"]


def test_multiline_data_is_joined_with_newlines() -> None:
    assert decode([b'data: {"a":\ndata: 1}\n\n']) == ['{"a":\n1}']


def test_comment_lines_are_ignored() -> None:
    assert decode([b": keep-alive\n\ndata: x\n\n"]) == ["x"]


def test_field_without_colon_is_an_empty_data_line() -> None:
    assert decode([b"data\n\n"]) == [""]


def test_exactly_one_space_after_the_colon_is_stripped() -> None:
    assert decode([b"data:  two spaces\n\n"]) == [" two spaces"]


def test_unknown_fields_are_dropped() -> None:
    assert decode([b"event: message\nid: 7\nretry: 100\ndata: x\n\n"]) == ["x"]


@pytest.mark.parametrize("newline", [b"\n", b"\r\n", b"\r"])
def test_all_three_line_endings(newline: bytes) -> None:
    body = b"data: a" + newline + newline + b"data: b" + newline + newline
    assert decode([body]) == ["a", "b"]


def test_crlf_split_across_chunks_is_one_line_break() -> None:
    """``\\r`` 与 ``\\n`` 分属两个网络块时，不能被当成两个换行（那会多切一帧）。

    第一块的结尾是 ``\\r``：它可能是空行的前半，必须等下一块才能判定。
    """
    assert decode([b"data: a\r\n\r", b"\ndata: b\r\n\r\n"]) == ["a", "b"]


def test_frame_split_across_arbitrary_chunk_boundaries() -> None:
    body = b'data: {"message":"hello"}\n\ndata: [DONE]\n\n'
    for size in (1, 2, 3, 7, 16):
        chunks = [body[i : i + size] for i in range(0, len(body), size)]
        assert decode(chunks) == ['{"message":"hello"}', "[DONE]"], size


def test_utf8_character_split_across_chunks() -> None:
    body = "data: 你好\n\n".encode()
    # 逐个字节喂：多字节字符必然被切开。
    assert decode([body[i : i + 1] for i in range(len(body))]) == ["你好"]


def test_invalid_utf8_is_replaced_instead_of_raising() -> None:
    assert decode([b"data: a\xffb\n\n"]) == ["a\ufffdb"]


def test_flush_is_idempotent() -> None:
    decoder = SseDecoder()
    decoder.feed(b"data: x\n\n")
    assert decoder.flush() == []
    assert decoder.flush() == []


async def test_iter_sse_payloads_wraps_a_byte_stream() -> None:
    async def chunks() -> object:
        for piece in (b"data: a\n", b"\ndata: b\n\n"):
            yield piece

    payloads = [payload async for payload in iter_sse_payloads(chunks())]  # type: ignore[arg-type]
    assert payloads == ["a", "b"]
