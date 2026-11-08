"""print 模式：单发提示 → 输出 → 退出（``-p`` 与 ``--mode json`` 的共同实现）。

对应上游 ``pi/packages/coding-agent/src/modes/print-mode.ts``。上游在此文件里
还处理扩展绑定与输出背压（``output-guard``）；本切片没有扩展机制（S18），
Python 的 ``print(..., flush=True)`` 阻塞写天然形成同样的反压，两者都省去，
保留的是进程契约的骨架：

1. JSON 模式先发一行会话头（内存会话没有头，一行都不发）；
2. 订阅会话事件，每条序列化成一行 JSONL 写 stdout（:mod:`.json_mode`）；
3. 逐条 ``session.prompt``，await 到整次 run（含落盘）结束；
4. text 模式读转录最后一条助手消息：文本块写 stdout（每块一行），
   ``error``/``aborted`` 的错误信息与 ``length`` 截断告警写 stderr，退出码 1。

## stdout 是协议通道

两种模式共用同一条纪律：stdout 只放产物，诊断一律 stderr。JSON 流里混进
一行日志，``jq`` 这类管道消费方就会整体失败。所以本模块自己 ``print``，
不配 logging handler。

## 信号

SIGINT 的注册与 130 退出码在 :mod:`pi_coding_agent.cli`（进程边界）；SIGTERM 与
SIGHUP 在本模块：信号到达时取消当前 run、让会话把 ``aborted`` 消息写完，然后按
``128 + 信号编号`` 退出（143 / 129）。收尾动作与其余两种模式共用
:func:`pi_coding_agent.modes.lifecycle.shutdown_session`。
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable, Sequence
from typing import TextIO

from pi_ai.types import AssistantMessage, ImageContent
from pi_coding_agent.session.agent_session import AgentSession, SessionEvent
from pi_coding_agent.session.manager import SessionManager

from .json_mode import session_event_to_wire, session_header_to_wire
from .lifecycle import TerminationHandler, shutdown_session

__all__ = ["PrintModeOptions", "run_print_mode"]


class PrintModeOptions:
    """一次 print 运行的参数（上游 ``PrintModeOptions`` 同形）。

    ``initial_message`` 与 ``messages`` 分开：前者可携带 ``@file`` 展开的内容
    与图片附件（``initial_images``），后者是随后的多条提示。全部按顺序逐条发送。
    """

    __slots__ = ("initial_images", "initial_message", "messages", "mode")

    def __init__(
        self,
        *,
        mode: str,
        messages: Sequence[str] = (),
        initial_message: str | None = None,
        initial_images: Sequence[ImageContent] = (),
    ) -> None:
        assert mode in ("text", "json"), f"未知输出模式: {mode}"
        self.mode = mode
        self.messages = list(messages)
        self.initial_message = initial_message
        self.initial_images = list(initial_images)


async def run_print_mode(
    session: AgentSession,
    options: PrintModeOptions,
    *,
    stdout: TextIO = sys.stdout,
    stderr: TextIO = sys.stderr,
) -> int:
    """跑完所有提示，返回退出码。退出前一定 ``dispose``（含释放会话文件锁）。

    正常情况下退出码来自最后一条回答（0 或 1）；收到 ``SIGTERM`` / ``SIGHUP`` 时
    是 143 / 129，且不再输出最终回答——run 已经被取消了。
    """
    manager: SessionManager = session.session
    if options.mode == "json":
        header = session_header_to_wire(manager)
        if header is not None:
            _emit(header, stdout)

        def on_event(event: SessionEvent) -> None:
            _emit(session_event_to_wire(event), stdout)

        session.subscribe(on_event)

    handler = TerminationHandler()
    handler.install()
    watcher = asyncio.create_task(handler.wait()) if handler.installed else None
    try:
        run = asyncio.create_task(
            _run_prompts(
                session,
                options,
                stdout,
                stderr,
                stopped=lambda: handler.signum is not None,
            )
        )
        exit_code = 0
        if watcher is None:
            exit_code = await run
        else:
            await asyncio.wait({run, watcher}, return_when=asyncio.FIRST_COMPLETED)
            if run.done():
                exit_code = run.result()
            else:
                # 信号先到：先取消当前 run 并等它把 aborted 消息写完，再按信号退出。
                exit_code = handler.exit_code
                await session.abort()
                await run
    finally:
        handler.close()
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        await shutdown_session(session, flush=stdout.flush)
    return exit_code


async def _run_prompts(
    session: AgentSession,
    options: PrintModeOptions,
    stdout: TextIO,
    stderr: TextIO,
    *,
    stopped: Callable[[], bool],
) -> int:
    """按顺序发提示并在 text 模式输出最终回答。``stopped`` 为真就不再开新的 run。"""
    try:
        if options.initial_message is not None and not stopped():
            await session.prompt(options.initial_message, images=options.initial_images or None)
        for message in options.messages:
            if stopped():
                break
            await session.prompt(message)

        if options.mode == "text" and not stopped():
            return _print_final_text(session, stdout, stderr)
    except Exception as exc:
        print(str(exc), file=stderr)
        return 1
    return 0


def _print_final_text(session: AgentSession, stdout: TextIO, stderr: TextIO) -> int:
    """text 模式：转录最后一条是助手消息时输出文本；失败或截断返回 1。

    读转录而不是攒流式增量：``message_end`` 落盘的消息就是权威终态，
    "最后一条助手消息"天然是最终回答。

    "未验证"写 stderr 而不是 stdout：stdout 是这次任务的产物，管道消费方拿到的
    应当是模型说的话；"这句话有没有执行证据"是诊断信息。退出码保持 0——结论可能
    本来就是文档改动，没跑验证不代表失败。
    """
    messages = list(session.agent.state.messages)
    if not messages:
        _print_unverified(session, stderr)
        return 0
    last = messages[-1]
    if not isinstance(last, AssistantMessage):
        _print_unverified(session, stderr)
        return 0
    if last.stop_reason in ("error", "aborted"):
        print(last.error_message or f"Request {last.stop_reason}", file=stderr)
        return 1
    for block in last.content:
        if getattr(block, "type", None) == "text":
            print(block.text, file=stdout)  # type: ignore[attr-defined]
    if last.stop_reason == "length":
        print("Response was truncated: the model reached its output token limit.", file=stderr)
        return 1
    _print_unverified(session, stderr)
    return 0


def _print_unverified(session: AgentSession, stderr: TextIO) -> None:
    """改了文件却没有验证命令时，在 stderr 补一句"未验证"。

    它必须出现在 stdout 之外：回答本身照常输出，标记只说明这份结论缺执行证据。
    """
    evidence = session.completion_evidence
    if evidence is None or not evidence.unverified:
        return
    paths = ", ".join(evidence.modified_paths[:3])
    print(
        f"Unverified: {len(evidence.modified_paths)} file(s) changed ({paths}) "
        "without any verification command in this run.",
        file=stderr,
    )


def _emit(record: dict[str, object], stdout: TextIO) -> None:
    """写一行 JSONL 并立刻 flush。管道消费方读不到缓冲里的半行记录。"""
    print(json.dumps(record, ensure_ascii=False), file=stdout, flush=True)
