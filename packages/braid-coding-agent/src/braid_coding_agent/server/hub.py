"""一个活着的会话：事件缓冲、SSE 订阅者、批准与提问通道。

HTTP 服务与 RPC 的区别在于"一个进程里活着多个会话、每个会话可以有多个客户端"。
这带来三件 RPC 不需要处理的事：

1. **事件要编号并留一段历史。** 客户端断线重连时带 ``Last-Event-ID``，服务端从缓冲
   里补发；没有编号与缓冲，断一次就得重新拉全量状态。
2. **订阅者不能反压模型。** RPC 的写出是 ``await`` 的，慢客户端会让模型一起慢；
   HTTP 有多个客户端，一个卡住的浏览器不能拖住其他人和 Agent。所以每个订阅者一个
   有界队列，队列满了就断开这个订阅者。
3. **批准与提问要能被"当前不在线"的客户端回答。** 请求先作为事件进入同一条流，
   客户端发 HTTP 请求回答；服务端不假设自己知道谁在听。

阻塞当前正在运行的会话为空闲之后才允许下一次 prompt，这一点与 RPC 一致：并发两次
run 会让同一个转录被两个循环同时写。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import queue
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from braid_ai.cancel import CancelToken
from braid_ai.types import AssistantMessage, ImageContent, JsonValue
from braid_coding_agent.modes.json_mode import (
    session_event_to_wire,
    transcript_message_to_wire,
)
from braid_coding_agent.permissions.engine import (
    ApprovalAnswer,
    ApprovalScope,
    PermissionPrompt,
)
from braid_coding_agent.permissions.presentation import request_wire, risk_wire
from braid_coding_agent.questions import QuestionAnswer, QuestionRequest
from braid_coding_agent.session.agent_session import AgentSession, SessionEvent

from .errors import conflict, not_found
from .router import Frame

__all__ = ["SessionHub", "Subscription"]

#: 每个会话保留的事件条数。够覆盖一次断线重连，又不至于让一个长会话吃满内存。
BUFFER_SIZE: Final[int] = 1000

#: 每个订阅者的待发队列上限。满了说明客户端已经不读了，断开它。
SUBSCRIBER_QUEUE_SIZE: Final[int] = 512

#: SSE 心跳间隔（秒）。中间设备会在长时间无数据时掐掉连接。
KEEPALIVE_SECONDS: Final[float] = 15.0

#: 一条提问等客户端回答的上限（秒）。HTTP 没有"连接还在不在"这个信号，
#: 一个走掉的客户端会让 run 永远停在一个 `await` 上。
QUESTION_TIMEOUT_SECONDS: Final[float] = 300.0


@dataclass(slots=True, frozen=True)
class Subscription:
    """一个 SSE 订阅者。

    ``queue`` 里放的是已经带 ``seq`` 的事件 dict；``None`` 是"服务端让你断开"的
    哨兵（队列溢出或会话关闭）。
    """

    id: int
    queue: queue.Queue[dict[str, JsonValue] | None]


def _seq_of(event: Mapping[str, JsonValue]) -> int:
    """事件里的序号。缺字段按 0 处理——补发比较不该因为一条坏记录崩掉。"""
    raw = event.get("seq")
    return raw if isinstance(raw, int) else 0


@dataclass(slots=True)
class _PendingPermission:
    """等待客户端回答的一条权限请求。"""

    future: asyncio.Future[ApprovalAnswer]
    tool: str


@dataclass(slots=True)
class _PendingQuestion:
    """等待客户端回答的一条提问。"""

    future: asyncio.Future[QuestionAnswer]
    question: str


class SessionHub:
    """一个会话的服务端外壳。

    所有公开方法都必须在会话所属的事件循环上调用；SSE 的读线程通过
    :meth:`subscription_frames` 拿数据，那条路径只碰线程安全的 ``queue.Queue``。
    """

    def __init__(
        self,
        session: AgentSession,
        *,
        buffer_size: int = BUFFER_SIZE,
        question_timeout: float = QUESTION_TIMEOUT_SECONDS,
    ) -> None:
        self.session = session
        self._events: deque[dict[str, JsonValue]] = deque(maxlen=buffer_size)
        self._seq = 0
        self._subscribers: dict[int, queue.Queue[dict[str, JsonValue] | None]] = {}
        self._next_subscriber = 0
        self._run_task: asyncio.Task[None] | None = None
        self._unsubscribe: Callable[[], None] | None = None
        self._pending_permissions: dict[str, _PendingPermission] = {}
        self._permission_counter = 0
        self._pending_questions: dict[str, _PendingQuestion] = {}
        self._question_counter = 0
        self._question_timeout = question_timeout
        self._closed = False
        self._loop: asyncio.AbstractEventLoop | None = None

    # ---------------------------------------------------------------- 生命周期

    @property
    def session_id(self) -> str:
        return self.session.session.get_session_id()

    @property
    def seq(self) -> int:
        """已经发布的最大事件序号。``0`` 表示这个会话还没有产生任何事件。"""
        return self._seq

    @property
    def is_busy(self) -> bool:
        """是否有一次 run 正在进行（或刚被接受）。"""
        running = self._run_task is not None and not self._run_task.done()
        return running or self.session.is_streaming

    def start(self) -> None:
        """订阅会话事件。必须在事件循环上调用，且只调用一次。"""
        if self._closed:
            raise RuntimeError("会话已经关闭")
        self._loop = asyncio.get_running_loop()
        self._unsubscribe = self.session.subscribe(self._on_event)

    async def close(self) -> None:
        """取消运行、释放会话、通知订阅者断开。幂等。

        走 ``dispose()`` 而不是自己 abort：会话文件的跨进程锁、工具输出目录与
        ``agent_settled`` 的收尾都在那里。服务端多会话共用一份 MCP 运行时，
        那边的 ``session_shutdown`` 关闭行为由运行时自己的开关控制。
        """
        if self._closed:
            return
        self._closed = True
        self._deny_pending_permissions("会话已关闭")
        self._cancel_pending_questions()
        await self.session.dispose()
        self._run_task = None
        for token in list(self._subscribers.values()):
            token.put(None)
        self._subscribers.clear()
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None

    # ------------------------------------------------------------------ 事件

    def publish(self, record: dict[str, JsonValue]) -> dict[str, JsonValue]:
        """给一条事件编号、入缓冲、投递给全部订阅者。

        ``record`` 不能已经带 ``seq``：序号由这里唯一分配，客户端按它排序与续传。
        """
        self._seq += 1
        event: dict[str, JsonValue] = {"seq": self._seq, **record}
        self._events.append(event)
        for token in list(self._subscribers.values()):
            try:
                token.put_nowait(event)
            except queue.Full:
                # 客户端不读了：断开它，别让一条卡住的连接拖住整个会话。
                self._drop_subscriber(token)
        return event

    async def _on_event(self, event: SessionEvent) -> None:
        """会话事件 → 一条带序号的 wire 记录。

        同步完成，不 ``await`` 任何 I/O：这里的耗时就是模型的耗时。
        """
        self.publish(session_event_to_wire(event))

    def subscribe(self, since: int | None = None) -> Subscription:
        """注册一个订阅者，可选地补发 ``since`` 之后的事件。

        补发与注册都在事件循环上完成，所以中间不会被新事件插队：客户端看到的顺序
        一定是序号顺序。

        :raises ValueError: ``since`` 早于缓冲区最旧的一条，补不齐。
        """
        self._next_subscriber += 1
        token: queue.Queue[dict[str, JsonValue] | None] = queue.Queue(maxsize=SUBSCRIBER_QUEUE_SIZE)
        if since is not None:
            oldest, _ = self.buffered
            if oldest and since < oldest - 1:
                raise ValueError(f"事件 {since} 已经不在缓冲里")
            for event in self._events:
                if _seq_of(event) > since:
                    token.put_nowait(event)
        self._subscribers[self._next_subscriber] = token
        return Subscription(id=self._next_subscriber, queue=token)

    def unsubscribe(self, subscription: Subscription) -> None:
        """移除订阅者。SSE 线程读到断开会话之后调用它。"""
        self._subscribers.pop(subscription.id, None)

    def _drop_subscriber(self, token: queue.Queue[dict[str, JsonValue] | None]) -> None:
        """摘掉一个订阅者，并保证它一定能读到"断开"哨兵。

        队列已满时先挤掉一条再放哨兵：否则 ``put_nowait(None)`` 会再次失败，读线程
        永远等不到结束信号，连接就一直挂着收心跳。
        """
        for key, existing in list(self._subscribers.items()):
            if existing is token:
                del self._subscribers[key]
        if token.full():
            with contextlib.suppress(queue.Empty):
                token.get_nowait()
        with contextlib.suppress(queue.Full):
            token.put_nowait(None)

    @property
    def buffered(self) -> tuple[int, int]:
        """``(最旧序号, 最新序号)``。空缓冲返回 ``(0, 0)``。

        最旧序号按"最新序号减缓冲长度"算：``deque`` 的 ``maxlen`` 一到就会挤掉
        最旧的一条，序号本身单调递增，不需要额外记账。
        """
        if not self._events:
            return (0, 0)
        return (self._seq - len(self._events) + 1, self._seq)

    def subscription_frames(
        self, subscription: Subscription, keepalive: float = KEEPALIVE_SECONDS
    ) -> tuple[list[Frame], bool]:
        """从订阅队列取下一批帧，最多等 ``keepalive`` 秒。

        返回 ``(帧列表, 是否要断开)``。空列表表示该发一次心跳（连接还活着，只是
        没有事件）。这个方法只在 SSE 读线程里调用。
        """
        frames: list[Frame] = []
        closed = False
        try:
            first = subscription.queue.get(timeout=keepalive)
        except queue.Empty:
            return frames, False
        batch: list[dict[str, JsonValue] | None] = [first]
        while True:
            try:
                batch.append(subscription.queue.get_nowait())
            except queue.Empty:
                break
        for event in batch:
            if event is None:
                closed = True
                continue
            data = json.dumps(event, ensure_ascii=False)
            frames.append(
                Frame(
                    id=str(event.get("seq", "")),
                    event=str(event.get("type", "message")),
                    data=data,
                )
            )
        return frames, closed

    # -------------------------------------------------------------- 运行控制

    async def prompt(
        self,
        text: str,
        *,
        images: Sequence[ImageContent] | None = None,
        behavior: str = "prompt",
        wait: bool = False,
    ) -> JsonValue:
        """提交一次输入。

        ``behavior`` 决定它走哪条路：``prompt`` 起一次新 run，``steer`` /
        ``followUp`` 在当前 run 里排队。``wait`` 为真时等到 ``agent_settled``，
        返回最后一条助手消息。
        """
        if self._closed:
            raise conflict("会话已关闭")
        if behavior in ("steer", "followUp"):
            if not self.is_busy:
                raise conflict(f"没有正在运行的回合，{behavior} 无处可排队")
            disposition = (
                await self.session.steer(text, images)
                if behavior == "steer"
                else await self.session.follow_up(text, images)
            )
            return {"disposition": "queued", "mode": disposition}
        if behavior != "prompt":
            raise conflict(f"未知的 behavior: {behavior}")
        if self.is_busy:
            raise conflict(
                "会话正在运行；用 behavior=steer 或 behavior=followUp 排队，或先 abort",
                busy=True,
            )
        task = asyncio.create_task(self.session.prompt(text, images=images))
        self._run_task = task
        task.add_done_callback(self._on_run_done)
        if not wait:
            return {"disposition": "started"}
        await asyncio.shield(task)
        message = self._last_assistant_message()
        return {
            "disposition": "completed",
            "message": transcript_message_to_wire(message) if message is not None else None,
        }

    def _on_run_done(self, task: asyncio.Task[None]) -> None:
        """后台 run 收尾：异常已经在会话层折成错误消息，这里只清指针。"""
        if self._run_task is task:
            self._run_task = None
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            self.publish({"type": "server_error", "message": str(error)})

    def _last_assistant_message(self) -> AssistantMessage | None:
        for message in reversed(self.session.agent.state.messages):
            if isinstance(message, AssistantMessage):
                return message
        return None

    async def abort(self) -> None:
        """取消当前 run。没有 run 时也返回成功：客户端重试 abort 不该报错。"""
        self._deny_pending_permissions("运行被取消")
        self._cancel_pending_questions()
        await self.session.abort()
        task = self._run_task
        if task is not None and not task.done():
            await asyncio.gather(task, return_exceptions=True)

    # ------------------------------------------------------------- 权限通道

    async def request_approval(
        self, prompt: PermissionPrompt, signal: CancelToken | None
    ) -> ApprovalAnswer:
        """把一次批准请求发成事件，等客户端通过 HTTP 回答。

        请求超时由权限引擎控制（``approval_timeout_seconds``）；这里只负责在
        任何退出路径上把挂起项清掉，不留一个永远不醒的 Future。
        """
        del signal
        if self._closed:
            return ApprovalAnswer(scope="deny", note="会话已关闭")
        self._permission_counter += 1
        request_id = f"permission-{self._permission_counter}"
        future: asyncio.Future[ApprovalAnswer] = asyncio.get_running_loop().create_future()
        request = prompt.request
        self._pending_permissions[request_id] = _PendingPermission(
            future=future, tool=request.tool_name
        )
        self.publish(
            {
                "type": "permission_request",
                "requestId": request_id,
                **request_wire(request),
                "reason": prompt.reason,
                "rule": prompt.rule,
                "mode": prompt.mode,
                "work": prompt.work,
                "risk": risk_wire(prompt),
                "sandbox": (None if prompt.sandbox is None else prompt.sandbox.to_json()),
                "options": list(prompt.options),
                "proposal": (
                    None
                    if prompt.proposal is None
                    else {
                        "table": prompt.proposal.table,
                        "pattern": prompt.proposal.pattern,
                    }
                ),
            }
        )
        try:
            return await future
        except asyncio.CancelledError:
            self.publish(
                {
                    "type": "permission_response",
                    "requestId": request_id,
                    "scope": "deny",
                    "tool": request.tool_name,
                    "accepted": False,
                }
            )
            raise
        finally:
            self._pending_permissions.pop(request_id, None)

    def answer_permission(self, request_id: str, scope: ApprovalScope) -> JsonValue:
        """客户端回答一次批准请求。未知 id 返回 404，已结算的同样返回 404。"""
        pending = self._pending_permissions.get(request_id)
        if pending is None or pending.future.done():
            raise not_found(f"没有挂起的权限请求: {request_id}")
        pending.future.set_result(ApprovalAnswer(scope=scope))
        self.publish(
            {
                "type": "permission_response",
                "requestId": request_id,
                "scope": scope,
                "tool": pending.tool,
                "accepted": scope != "deny",
            }
        )
        return {"requestId": request_id, "scope": scope}

    def pending_permissions(self) -> list[JsonValue]:
        """当前挂起的权限请求。客户端重连后据此补画批准界面。"""
        return [
            {"requestId": request_id, "tool": pending.tool}
            for request_id, pending in self._pending_permissions.items()
            if not pending.future.done()
        ]

    def _deny_pending_permissions(self, note: str) -> None:
        for pending in self._pending_permissions.values():
            if not pending.future.done():
                pending.future.set_result(ApprovalAnswer(scope="deny", note=note))

    # ------------------------------------------------------------- 提问通道

    async def request_question(
        self, request: QuestionRequest, signal: CancelToken | None
    ) -> QuestionAnswer:
        """把一次提问发成事件，等客户端回答。取消、超时、会话关闭都按"没有回答"收尾。

        超时是 HTTP 特有的：RPC 能靠"客户端离线"判定，HTTP 没有一条常驻连接可以
        依赖。没有超时，一个走掉的客户端会让整个 run 停在 `await` 上。
        """
        del signal
        if self._closed:
            return QuestionAnswer(cancelled=True)
        self._question_counter += 1
        request_id = f"question-{self._question_counter}"
        future: asyncio.Future[QuestionAnswer] = asyncio.get_running_loop().create_future()
        self._pending_questions[request_id] = _PendingQuestion(
            future=future, question=request.question
        )
        self.publish(
            {
                "type": "question_request",
                "requestId": request_id,
                "question": request.question,
                "header": request.header,
                "options": [
                    {"label": option.label, "description": option.description}
                    for option in request.options
                ],
                "multiple": request.multiple,
            }
        )
        try:
            return await asyncio.wait_for(future, timeout=self._question_timeout)
        except TimeoutError:
            self.publish(
                {
                    "type": "question_response",
                    "requestId": request_id,
                    "selected": [],
                    "custom": "",
                    "cancelled": True,
                    "timeout": True,
                }
            )
            return QuestionAnswer(cancelled=True)
        except asyncio.CancelledError:
            self.publish(
                {
                    "type": "question_response",
                    "requestId": request_id,
                    "selected": [],
                    "custom": "",
                    "cancelled": True,
                }
            )
            raise
        finally:
            self._pending_questions.pop(request_id, None)

    def answer_question(self, request_id: str, selected: Sequence[str], custom: str) -> JsonValue:
        """客户端回答一次提问。全空按取消处理，与 REPL 的空行语义一致。"""
        pending = self._pending_questions.get(request_id)
        if pending is None or pending.future.done():
            raise not_found(f"没有挂起的提问: {request_id}")
        answer = (
            QuestionAnswer(selected=tuple(selected), custom=custom)
            if selected or custom
            else QuestionAnswer(cancelled=True)
        )
        pending.future.set_result(answer)
        self.publish(
            {
                "type": "question_response",
                "requestId": request_id,
                "selected": list(selected),
                "custom": custom,
                "cancelled": answer.cancelled,
            }
        )
        return {"requestId": request_id, "cancelled": answer.cancelled}

    def pending_questions(self) -> list[JsonValue]:
        """当前挂起的提问。"""
        return [
            {"requestId": request_id, "question": pending.question}
            for request_id, pending in self._pending_questions.items()
            if not pending.future.done()
        ]

    def _cancel_pending_questions(self) -> None:
        for pending in self._pending_questions.values():
            if not pending.future.done():
                pending.future.set_result(QuestionAnswer(cancelled=True))
