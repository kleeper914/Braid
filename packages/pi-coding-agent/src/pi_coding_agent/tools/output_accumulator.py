"""命令输出的增量累积：只留尾部、超限落盘。

对应上游 ``core/tools/output-accumulator.ts``。一条 ``bash`` 命令可能吐出几百 MB
（``yes``、日志、``find /``），三条约束同时成立：

1. **内存有界**：只保留最后约 ``4 × max_bytes`` 的文本用于快照，更早的内容丢弃；
2. **完整输出可找回**：一旦总量超过上限，就把**原始字节**写进文件，结果里给出路径；
3. **行数/字节数准确**：模型看到的 ``[Showing lines 1998-2000 of 2000 …]`` 必须是真的，
   所以统计在累积时做，不靠事后数快照。

## 文件放在哪里由调用方决定

上游把文件写进系统临时目录，没有任何清理责任。这里改为向 :class:`ToolOutputStore`
申请路径：目录、数量上限与保留期都由仓库管，累积器只负责写。这样"谁创建、谁保留多久"
只有一个答案，不会散落在工具实现里。

## 为什么同时留原始字节与解码文本

原始字节是"完整输出文件"的唯一可靠来源（解码再编码不是恒等变换），解码文本只用于
展示。两者分工与上游一致。

## 分块边界上的半个字符

``bytes.decode`` 在多字节字符中间切断会抛错或产出替换符。用**增量解码器**：它把不完整
的尾字节留在内部缓冲里，等下一块到齐再一起产出。命令结束时 ``finish()`` 冲掉残留
（那里确实是不完整序列，替换成 ``�`` 是唯一诚实的输出）。
"""

from __future__ import annotations

import codecs
import os
from dataclasses import dataclass
from typing import IO, Final

from pi_coding_agent.tools.output_store import ToolOutputStore
from pi_coding_agent.tools.truncate import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_LINES,
    TruncationResult,
    byte_length,
    truncate_tail,
)

#: ``read_full_output`` 的默认上限：1MB。完整输出是给程序化调用方的，不是给模型的。
STRUCTURED_OUTPUT_MAX_BYTES: Final[int] = 1024 * 1024


@dataclass(slots=True, frozen=True)
class OutputSnapshot:
    """某一刻的展示快照：尾部文本、截断账目、完整输出文件路径（若已落盘）。"""

    content: str
    truncation: TruncationResult
    full_output_path: str | None = None


@dataclass(slots=True, frozen=True)
class FullOutput:
    """完整输出（可能被"掐头留尾"）。``truncated`` 为真表示中间有一段被省略。"""

    content: str
    truncated: bool


class OutputAccumulator:
    """一边收字节一边维护尾部快照与统计。只在事件循环线程里用。"""

    __slots__ = (
        "_completed_lines",
        "_current_line_bytes",
        "_decoder",
        "_finished",
        "_has_open_line",
        "_max_bytes",
        "_max_lines",
        "_raw_chunks",
        "_store",
        "_tail_bytes",
        "_tail_text",
        "_temp_file",
        "_temp_path",
        "_temp_prefix",
        "_total_decoded_bytes",
        "_total_lines",
        "_total_raw_bytes",
    )

    def __init__(
        self,
        *,
        store: ToolOutputStore,
        max_lines: int = DEFAULT_MAX_LINES,
        max_bytes: int = DEFAULT_MAX_BYTES,
        temp_prefix: str = "pi-bash",
    ) -> None:
        self._max_lines = max_lines
        self._max_bytes = max_bytes
        self._temp_prefix = temp_prefix
        self._store = store
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._raw_chunks: list[bytes] = []
        self._tail_text = ""
        self._tail_bytes = 0
        self._total_raw_bytes = 0
        self._total_decoded_bytes = 0
        self._completed_lines = 0
        self._total_lines = 0
        self._current_line_bytes = 0
        self._has_open_line = False
        self._finished = False
        self._temp_file: IO[bytes] | None = None
        self._temp_path: str | None = None

    # ------------------------------------------------------------- 写入

    def append(self, data: bytes) -> None:
        """接一块原始输出。超过上限后自动开始落盘。"""
        self._total_raw_bytes += len(data)
        self._append_text(self._decoder.decode(data, False))
        if self._temp_path is not None:
            self._write_temp(data)
        elif self._should_use_temp_file():
            self._ensure_temp_file()
            self._write_temp(data)
        elif data:
            self._raw_chunks.append(data)

    def finish(self) -> None:
        """命令结束：冲掉增量解码器的残留字节，必要时补建临时文件。"""
        if self._finished:
            return
        self._finished = True
        self._append_text(self._decoder.decode(b"", True))
        if self._should_use_temp_file():
            self._ensure_temp_file()

    # ------------------------------------------------------------- 快照

    def snapshot(self, *, persist_if_truncated: bool = False) -> OutputSnapshot:
        """取当前展示快照。``persist_if_truncated`` 为真时，只要发生截断就落盘。"""
        tail = truncate_tail(self._tail_text, max_lines=self._max_lines, max_bytes=self._max_bytes)
        truncated = (
            self._total_lines > self._max_lines or self._total_decoded_bytes > self._max_bytes
        )
        if not truncated:
            truncated_by = None
        elif tail.truncated_by is not None:
            truncated_by = tail.truncated_by
        else:
            truncated_by = "bytes" if self._total_decoded_bytes > self._max_bytes else "lines"
        truncation = TruncationResult(
            content=tail.content,
            truncated=truncated,
            truncated_by=truncated_by,
            total_lines=self._total_lines,
            total_bytes=self._total_decoded_bytes,
            output_lines=tail.output_lines,
            output_bytes=tail.output_bytes,
            last_line_partial=tail.last_line_partial,
            first_line_exceeds_limit=False,
            max_lines=self._max_lines,
            max_bytes=self._max_bytes,
        )
        if persist_if_truncated and truncated:
            self._ensure_temp_file()
        return OutputSnapshot(
            content=truncation.content,
            truncation=truncation,
            full_output_path=self._temp_path,
        )

    def read_full_output(self, max_bytes: int = STRUCTURED_OUTPUT_MAX_BYTES) -> FullOutput:
        """完整输出。只在 :meth:`finish` 与 :meth:`close` 之后调用。

        超过 ``max_bytes`` 时保留头尾各一半，中间写一段省略说明：程序化调用方要的是
        "能不能 grep 到关键行"，不是几十 MB 的原文。
        """
        if self._temp_path is None:
            return FullOutput(
                content=b"".join(self._raw_chunks).decode("utf-8", errors="replace"),
                truncated=False,
            )
        size = os.path.getsize(self._temp_path)
        if size <= max_bytes:
            with open(self._temp_path, "rb") as handle:
                return FullOutput(handle.read().decode("utf-8", errors="replace"), truncated=False)
        head_size = max_bytes // 2
        tail_size = max_bytes - head_size
        with open(self._temp_path, "rb") as handle:
            head = handle.read(head_size)
            handle.seek(size - tail_size)
            tail = handle.read(tail_size)
        # errors="ignore" 分别丢掉"被切断的尾序列"与"开头的续字节"，正好是拼接需要的语义。
        return FullOutput(
            content=(
                f"{head.decode('utf-8', errors='ignore')}\n\n"
                f"[... {size - max_bytes} bytes omitted ...]\n\n"
                f"{tail.decode('utf-8', errors='ignore')}"
            ),
            truncated=True,
        )

    def close(self) -> None:
        """关闭文件并把"写完了"告诉仓库。可重复调用。"""
        handle = self._temp_file
        self._temp_file = None
        if handle is not None:
            handle.close()
        if self._temp_path is not None:
            self._store.close_output_file(self._temp_path)

    def last_line_bytes(self) -> int:
        """最后一行（可能还没写完）的字节数。用于"整行被截断"的提示。"""
        return self._current_line_bytes

    # ------------------------------------------------------------- 内部

    def _append_text(self, text: str) -> None:
        if not text:
            return
        size = byte_length(text)
        self._total_decoded_bytes += size
        self._tail_text += text
        self._tail_bytes += size
        if self._tail_bytes > self._max_bytes * 4:
            self._trim_tail()

        newlines = text.count("\n")
        if newlines == 0:
            self._current_line_bytes += size
            self._has_open_line = True
        else:
            last = text.rfind("\n")
            self._completed_lines += newlines
            self._current_line_bytes = byte_length(text[last + 1 :])
            self._has_open_line = last + 1 < len(text)
        self._total_lines = self._completed_lines + (1 if self._has_open_line else 0)

    def _trim_tail(self) -> None:
        """把尾部文本裁到 ``2 × max_bytes`` 以内，并丢掉被切断的半行。"""
        raw = self._tail_text.encode("utf-8")
        keep = self._max_bytes * 2
        start = len(raw) - keep
        # 0b10xxxxxx 是续字节：往后挪到字符边界，否则 decode 会产出替换符。
        while start < len(raw) and (raw[start] & 0xC0) == 0x80:
            start += 1
        text = raw[start:].decode("utf-8")
        newline = text.find("\n")
        if newline != -1:
            text = text[newline + 1 :]
        self._tail_text = text
        self._tail_bytes = byte_length(text)

    def _should_use_temp_file(self) -> bool:
        return (
            self._total_raw_bytes > self._max_bytes
            or self._total_decoded_bytes > self._max_bytes
            or self._total_lines > self._max_lines
        )

    def _ensure_temp_file(self) -> None:
        if self._temp_path is not None:
            return
        path, descriptor = self._store.open_output_file(self._temp_prefix)
        self._temp_path = path
        self._temp_file = os.fdopen(descriptor, "wb")
        for chunk in self._raw_chunks:
            self._write_temp(chunk)
        self._raw_chunks.clear()

    def _write_temp(self, data: bytes) -> None:
        handle = self._temp_file
        assert handle is not None, "临时文件尚未创建"
        handle.write(data)


__all__ = [
    "STRUCTURED_OUTPUT_MAX_BYTES",
    "FullOutput",
    "OutputAccumulator",
    "OutputSnapshot",
]
