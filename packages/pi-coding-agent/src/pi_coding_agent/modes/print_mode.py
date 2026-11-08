"""print 模式：单发提示 → 输出 → 退出（``-p`` 与 ``--mode json`` 的共同实现）。

对应上游 ``pi/packages/coding-agent/src/modes/print-mode.ts``。上游在此文件里
还处理扩展绑定与输出背压（``output-guard``）；本切片没有扩展机制（S18），
Python 的 ``print(..., flush=True)`` 阻塞写天然形成同样的反压，两者都省去，
保留的是进程契约的骨架：

1. JSON 模式先发一行会话头（内存会话没有头，一行都不发）；
2. 订阅会话事件，每条序列化成一行 JSONL 写 stdout（:mod:`.json_mode`）；
3. 逐条 ``session.prompt``，await 到整次 run（含落盘）结束；
4. text 模式每轮 prompt 结束就输出这一轮的文本块（每块一行），
   ``error``/``aborted`` 的错误信息与 ``length`` 截断告警写 stderr，退出码 1。

## 为什么每条提示都输出

上游只在全部 ``prompt`` 跑完之后读转录的最后一条助手消息，``pi -p "A" "B"`` 的
第一条回答因此消失。这里把"输出"挪进循环：一轮跑完就写这一轮的答案。退出码
仍然只在函数末尾决定，取第一条非零——中途被截断或被端点拒掉的进程整体不算成功。

## stdout 是协议通道

两种模式共用同一条纪律：stdout 只放产物，诊断一律 stderr。JSON 流里混进
一行日志，``jq`` 这类管道消费方就会整体失败。所以本模块自己 ``print``，
不配 logging handler。

## 管道断开

读端提前关闭（``| head -1``、调用方进程退出）时写 stdout 会抛
``BrokenPipeError``。这不是"这条回答失败"，而是"没有人在看"：收尾照常做完，
退出码是 ``128 + SIGPIPE``（141），并且先把这个流指到 ``/dev/null``，免得
解释器退出时再刷一次缓冲、把 ``Exception ignored`` 与追踪打到 stderr。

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

from pi_ai.types import AssistantMessage, ImageContent, TextContent
from pi_coding_agent.session.agent_session import AgentSession, SessionEvent
from pi_coding_agent.session.manager import SessionManager

from .json_mode import session_event_to_wire, session_header_to_wire
from .lifecycle import (
    BROKEN_PIPE_EXIT_CODE,
    TerminationHandler,
    shutdown_session,
    silence_broken_pipe,
)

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

    正常情况下退出码来自第一条失败的回答（0 表示全部成功）；收到 ``SIGTERM`` /
    ``SIGHUP`` 时是 143 / 129，且不再输出最终回答——run 已经被取消了；读端提前
    关闭时是 141。
    """
    manager: SessionManager = session.session

    def on_event(event: SessionEvent) -> None:
        _emit(session_event_to_wire(event), stdout)

    handler = TerminationHandler()
    handler.install()
    watcher = asyncio.create_task(handler.wait()) if handler.installed else None
    exit_code = 0
    try:
        if options.mode == "json":
            header = session_header_to_wire(manager)
            if header is not None:
                _emit(header, stdout)
            session.subscribe(on_event)

        run = asyncio.create_task(
            _run_prompts(
                session,
                options,
                stdout,
                stderr,
                stopped=lambda: handler.signum is not None,
            )
        )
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
    except BrokenPipeError:
        # 读端已经关了。继续写只会再抛一次，继续跑模型更是白花钱：把流指到
        # /dev/null，收尾照常做完，按 128 + SIGPIPE 退出。
        silence_broken_pipe(stdout)
        exit_code = BROKEN_PIPE_EXIT_CODE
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
    """按顺序发提示；text 模式每轮结束就输出这一轮的答案。``stopped`` 为真就不再开新的 run。

    退出码取**第一条**非零：一条被截断或失败，进程整体就不算成功，哪怕后面的
    提示答得正常。只留最后一次的结果，会让"最后一条正常"掩盖掉前面的失败。
    """
    exit_code = 0
    try:
        if options.initial_message is not None and not stopped():
            turn_code = await _run_one(
                session,
                options,
                options.initial_message,
                stdout,
                stderr,
                images=options.initial_images or None,
            )
            exit_code = exit_code or turn_code
        for message in options.messages:
            if stopped():
                break
            turn_code = await _run_one(session, options, message, stdout, stderr, images=None)
            exit_code = exit_code or turn_code
    except BrokenPipeError:
        # 管道断了和"这条提示失败"是两件事：交给上层按 141 收尾，别在这儿报成 1。
        raise
    except Exception as exc:
        print(str(exc), file=stderr)
        return 1
    return exit_code


async def _run_one(
    session: AgentSession,
    options: PrintModeOptions,
    text: str,
    stdout: TextIO,
    stderr: TextIO,
    *,
    images: Sequence[ImageContent] | None,
) -> int:
    """发一条提示。text 模式立刻把这一轮的回答写出去，JSON 模式只靠事件流。"""
    start = len(session.agent.state.messages)
    await session.prompt(text, images=images)
    if options.mode != "text":
        return 0
    return _print_turn_text(session, start, stdout, stderr)


def _print_turn_text(session: AgentSession, start: int, stdout: TextIO, stderr: TextIO) -> int:
    """输出这一轮最后一条助手消息的文本块；失败或截断返回 1。

    读转录而不是攒流式增量：``message_end`` 落盘的消息就是权威终态。只看
    ``start`` 之后的消息——前面几轮的回答已经输出过，再把历史打印一遍等于
    同一条回答出现两次。

    "未验证"写 stderr 而不是 stdout：stdout 是这次任务的产物，管道消费方拿到的
    应当是模型说的话；"这句话有没有执行证据"是诊断信息。退出码保持 0——结论可能
    本来就是文档改动，没跑验证不代表失败。
    """
    produced = [
        message
        for message in session.agent.state.messages[start:]
        if isinstance(message, AssistantMessage)
    ]
    if not produced:
        _print_unverified(session, stderr)
        return 0
    last = produced[-1]
    if last.stop_reason in ("error", "aborted"):
        print(last.error_message or f"Request {last.stop_reason}", file=stderr)
        return 1
    for block in last.content:
        if isinstance(block, TextContent):
            # 逐块 flush：管道断开要在这里当场抛出来，而不是等到退出时的收尾刷写。
            print(block.text, file=stdout, flush=True)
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
