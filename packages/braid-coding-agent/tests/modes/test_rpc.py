"""契约测试：RPC 模式的行切分、命令分发与事件转发。

进程级端到端在 ``tests/cli/test_rpc.py``（真进程、真管道）。这里只验**协议本身**
的规则，全部离线（Faux Provider + FakeClock + 内存会话）：

1. **记录形状**：响应带 ``id``/``command``/``success``，事件与 ``--mode json`` 同形，
   没有会话头；
2. **响应早于 run**：``prompt`` 的响应在 ``agent_end`` 之前发出，``disposition`` 说明
   这次提交走的是"起一次 run"还是"排队"；
3. **拒绝路径**：流式中不给 ``streamingBehavior``、压缩中、已释放、未知命令、坏 JSON
   都回错误响应，读循环不死；
4. **状态与消息**：``get_state`` 的字段、``get_messages`` 的转录形状；
5. **模型与思考级别**：``set_model`` 返回完整模型对象，未知模型回同形文案；
   思考级别按模型能力钳制；
6. **压缩**：``compact`` 返回 ``CompactionResult``，投影真的变短；
7. **换会话**：``new_session`` 换掉会话、旧会话被释放、没有工厂时回错误；
8. **关闭 stdin**：读循环返回、会话被释放；
9. **行切分**：只按 LF 切、CRLF 容错、UTF-8 跨块、末尾无换行。
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from braid_agent import Agent
from braid_ai import (
    AssistantMessage,
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    ImageContent,
    Model,
    ModelCost,
    Models,
    faux_message,
)
from braid_coding_agent.compaction import CompactionSettings
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.modes.rpc import RpcServer, iter_json_lines
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager
from braid_coding_agent.startup.monitor import StartupMonitor
from braid_coding_agent.startup.scheduler import BackgroundScheduler

T0 = 1_760_000_000_000
CHUNK = (4, 4)


@pytest.fixture()
def workdir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


def model(model_id: str, *, reasoning: bool = False) -> Model:
    return Model(
        id=model_id,
        name=model_id,
        api="faux",
        provider="faux",
        base_url="http://localhost:0",
        reasoning=reasoning,
        input=["text", "image"],
        cost=ModelCost(),
        context_window=128_000,
        max_tokens=4_096,
    )


@dataclass(slots=True)
class Harness:
    """一个接在 Faux Provider 上的会话，外加脚本与请求记录。"""

    clock: FakeClock
    faux: FauxProvider
    models: Models
    manager: SessionManager
    session: AgentSession
    requests: list[list[Any]] = field(default_factory=list[list[Any]])

    @classmethod
    def build(
        cls,
        *,
        in_memory: bool = True,
        session_dir: Path | None = None,
        compaction_settings: CompactionSettings | None = None,
        delay_ms: float = 0,
        models: Sequence[Model] | None = None,
    ) -> Harness:
        clock = FakeClock(now=T0, monotonic=0)
        catalog = tuple(models) if models is not None else (model("faux-1"),)
        faux = FauxProvider(
            chunk_size=CHUNK,
            chunk_delay_ms=delay_ms,
            clock=clock,
            models=catalog,
        )
        registry = Models(auth=EnvAuthResolver({}))
        registry.set_provider(faux)
        manager = (
            SessionManager.in_memory("/proj", clock=clock)
            if in_memory
            else SessionManager.create("/proj", str(session_dir), clock=clock)
        )
        builder = PromptBuilder(
            cwd="/proj", tools=[], tool_snippets={}, tool_guidelines={}, clock=clock
        )
        agent = Agent(
            stream_fn=registry.stream,
            model=catalog[0],
            clock=clock,
            convert_to_llm=convert_to_llm,
        )
        session = AgentSession(
            agent=agent,
            session=manager,
            models=registry,
            prompt_builder=builder,
            clock=clock,
            compaction_settings=compaction_settings,
        )
        harness = cls(clock=clock, faux=faux, models=registry, manager=manager, session=session)
        return harness

    def respond(self, *replies: AssistantMessage) -> None:
        """按顺序排脚本响应，并在每次请求时记录它看到的消息。"""
        self.faux.set_responses([self._recording(reply) for reply in replies])

    def _recording(self, reply: AssistantMessage) -> Callable[..., AssistantMessage]:
        def factory(context: Any, options: Any, state: Any, model_arg: Model) -> AssistantMessage:
            del options, state, model_arg
            self.requests.append(list(context.messages))
            return reply

        return factory


class Pipe:
    """把命令喂给服务器，并收集它写出的每一条记录。

    stdin 保持打开直到 :meth:`close`：这正是 RPC 的用法——关 stdin 等于"结束进程"，
    所以测试要显式决定什么时候关。
    """

    def __init__(self, server: RpcServer) -> None:
        self._server = server
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self.records: list[dict[str, Any]] = []

    async def __aenter__(self) -> Pipe:
        self._task = asyncio.create_task(self._server.run(self._chunks(), self._write))
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def _chunks(self) -> AsyncIterator[bytes]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item

    async def _write(self, record: dict[str, Any]) -> None:
        self.records.append(record)

    def send(self, command: dict[str, Any]) -> None:
        self.send_raw(json.dumps(command, ensure_ascii=False).encode() + b"\n")

    def send_raw(self, data: bytes) -> None:
        self._queue.put_nowait(data)

    async def close(self) -> None:
        if self._task is None:
            return
        task, self._task = self._task, None
        self._queue.put_nowait(None)
        await asyncio.wait_for(task, timeout=10)

    async def wait_for(
        self, predicate: Callable[[dict[str, Any]], bool], *, timeout: float = 10.0
    ) -> dict[str, Any]:
        """等到某条记录出现。服务器与测试共用一个事件循环，轮询即让出控制权。"""

        async def poll() -> dict[str, Any]:
            while True:
                for record in self.records:
                    if predicate(record):
                        return record
                await asyncio.sleep(0)

        return await asyncio.wait_for(poll(), timeout=timeout)

    def types(self) -> list[str]:
        return [str(record.get("type")) for record in self.records]

    def responses(self) -> list[dict[str, Any]]:
        return [record for record in self.records if record.get("type") == "response"]

    async def settled(self, *, nth: int = 1, timeout: float = 10.0) -> dict[str, Any]:
        """等到第 ``nth`` 条 ``agent_settled``。两轮对话要等第二次结束。"""

        async def poll() -> dict[str, Any]:
            while True:
                settled = [
                    record for record in self.records if record.get("type") == "agent_settled"
                ]
                if len(settled) >= nth:
                    return settled[nth - 1]
                await asyncio.sleep(0)

        return await asyncio.wait_for(poll(), timeout=timeout)


# ------------------------------------------------------------------ 状态与消息


async def test_get_state_reports_the_session_facts() -> None:
    harness = Harness.build()
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send({"id": "req-1", "type": "get_state"})
        response = await pipe.wait_for(lambda r: r.get("id") == "req-1")
        await pipe.close()

    assert response["type"] == "response"
    assert response["command"] == "get_state"
    assert response["success"] is True
    state = response["data"]
    assert state["model"]["id"] == "faux-1"
    assert state["model"]["provider"] == "faux"
    assert state["thinkingLevel"] == "off"
    assert state["isStreaming"] is False
    assert state["isCompacting"] is False
    assert state["steeringMode"] == "one-at-a-time"
    assert state["followUpMode"] == "one-at-a-time"
    assert state["autoCompactionEnabled"] is False
    # 只有系统消息基线：这条会话还没有说过话。
    assert state["messageCount"] == 1
    assert state["pendingMessageCount"] == 0
    assert state["sessionId"] == harness.manager.get_session_id()
    # 内存会话没有文件：键要省略（不写 null）。
    assert "sessionFile" not in state


async def test_get_monitor_reports_checkpoints_and_background_tasks() -> None:
    harness = Harness.build()
    monitor = StartupMonitor()
    monitor.begin()
    monitor.metric("ttfp_ms", 123.0)
    scheduler = BackgroundScheduler(monitor=monitor)
    await scheduler.start()
    scheduler.submit("demo", lambda: None)
    await scheduler.wait_idle()

    async with Pipe(
        RpcServer(session=harness.session, monitor=monitor, scheduler=scheduler)
    ) as pipe:
        pipe.send({"id": "monitor-1", "type": "get_monitor"})
        response = await pipe.wait_for(lambda r: r.get("id") == "monitor-1")
        await pipe.close()
    await scheduler.shutdown()

    assert response["success"] is True
    data = response["data"]
    assert data["monitor"]["metrics"]["ttfp_ms"] == 123.0
    assert data["tasks"][0]["name"] == "demo"
    assert data["tasks"][0]["state"] == "succeeded"


async def test_get_messages_returns_the_transcript_after_a_turn() -> None:
    harness = Harness.build()
    harness.respond(faux_message("答一"))
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send({"type": "prompt", "message": "问一"})
        await pipe.settled()
        pipe.send({"id": "m", "type": "get_messages"})
        response = await pipe.wait_for(lambda r: r.get("id") == "m")
        await pipe.close()

    messages = response["data"]["messages"]
    assert [m["role"] for m in messages] == ["system", "user", "assistant"]
    assert messages[1]["content"][0]["text"] == "问一"
    assert messages[2]["content"][0]["text"] == "答一"
    assert messages[2]["stopReason"] == "stop"


# ------------------------------------------------------------------ prompt


async def test_prompt_responds_before_the_run_it_started() -> None:
    harness = Harness.build()
    harness.respond(faux_message("你好！"))
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send({"id": "p", "type": "prompt", "message": "你好"})
        await pipe.settled()
        await pipe.close()

    response = next(record for record in pipe.records if record.get("id") == "p")
    assert response["data"] == {"disposition": "started"}
    order = pipe.types()
    assert order.index("response") < order.index("agent_start")
    assert order[-1] == "agent_settled"
    # 事件流里能看到答案，且没有会话头（RPC 不适用于单发进程的头）。
    assert "session" not in order
    assert any(
        record.get("type") == "message_end"
        and record["message"]["role"] == "assistant"
        and record["message"]["content"][0]["text"] == "你好！"
        for record in pipe.records
    )
    assert pipe.records[-1]["aborted"] is False


async def test_prompt_with_images_lands_in_the_transcript() -> None:
    harness = Harness.build()
    harness.respond(faux_message("看到图了"))
    image = ImageContent(data="aGVsbG8=", mime_type="image/png")
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send(
            {
                "type": "prompt",
                "message": "这是什么",
                "images": [{"type": "image", "data": image.data, "mimeType": image.mime_type}],
            }
        )
        await pipe.settled()
        await pipe.close()

    user = next(
        record["message"]
        for record in pipe.records
        if record.get("type") == "message_end" and record["message"]["role"] == "user"
    )
    assert user["content"][1] == {
        "type": "image",
        "data": "aGVsbG8=",
        "mimeType": "image/png",
    }
    # 图片真的进了请求上下文（不只是在转录里）。
    assert any(isinstance(block, ImageContent) for block in harness.requests[0][-1].content)


async def test_prompt_while_streaming_requires_a_streaming_behavior() -> None:
    harness = Harness.build(delay_ms=30)
    harness.respond(faux_message("慢" * 40), faux_message("插话后的回答"))
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send({"id": "a", "type": "prompt", "message": "第一问"})
        await pipe.wait_for(lambda r: r.get("type") == "message_update")
        pipe.send({"id": "b", "type": "prompt", "message": "插话"})
        rejected = await pipe.wait_for(lambda r: r.get("id") == "b")
        pipe.send({"id": "c", "type": "prompt", "message": "插话", "streamingBehavior": "steer"})
        queued = await pipe.wait_for(lambda r: r.get("id") == "c")
        await pipe.settled()
        await pipe.close()

    assert rejected["success"] is False
    assert "streamingBehavior" in rejected["error"]
    assert queued["success"] is True
    assert queued["data"] == {"disposition": "queued"}
    # 排队事件带上了这条插话，客户端据此更新待办清单。
    assert any(
        record.get("type") == "queue_update" and record["steering"] == ["插话"]
        for record in pipe.records
    )


async def test_second_prompt_in_the_same_tick_is_rejected() -> None:
    """两条 prompt 挨着到达时，第二条不能起第二个 run。

    ``is_streaming`` 由 Agent 在任务跑起来之后才置位；只按它判断，第二条会绕过
    检查、起一个必然失败的 run，而客户端已经收到 ``started``。
    """
    harness = Harness.build()
    harness.respond(faux_message("只答一次"))
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send({"id": "a", "type": "prompt", "message": "第一问"})
        pipe.send({"id": "b", "type": "prompt", "message": "第二问"})
        second = await pipe.wait_for(lambda r: r.get("id") == "b")
        await pipe.settled()
        await pipe.close()

    assert second["success"] is False
    assert "streamingBehavior" in second["error"]
    # 转录里只有一条用户消息：第二条没有进任何队列。
    roles = [getattr(message, "role", "") for message in harness.session.agent.state.messages]
    assert roles.count("user") == 1


async def test_prompt_right_after_settle_is_accepted() -> None:
    """前一次 run 刚结束就来的下一条 prompt 必须被接受。

    "已接受但未开始"这个标记只能在 `agent_start` 之前有效：如果它靠"任务对象还
    在"来判断，那么 `agent_settled` 之后紧跟的一条 prompt 会被误判成忙。
    """
    harness = Harness.build()
    harness.respond(faux_message("答一"), faux_message("答二"))
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send({"id": "a", "type": "prompt", "message": "第一问"})
        settled = await pipe.settled()
        pipe.send({"id": "b", "type": "prompt", "message": "第二问"})
        second = await pipe.wait_for(lambda r: r.get("id") == "b")
        await pipe.settled(nth=2)
        await pipe.close()

    assert settled["aborted"] is False
    assert second["success"] is True
    assert second["data"] == {"disposition": "started"}
    roles = [getattr(message, "role", "") for message in harness.session.agent.state.messages]
    assert roles.count("user") == 2


async def test_steer_and_follow_up_queue_without_a_run() -> None:
    harness = Harness.build()
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send({"id": "s", "type": "steer", "message": "改方向"})
        pipe.send({"id": "f", "type": "follow_up", "message": "做完再说"})
        second = await pipe.wait_for(lambda r: r.get("id") == "f")
        pipe.send({"id": "state", "type": "get_state"})
        state = await pipe.wait_for(lambda r: r.get("id") == "state")
        # 待办清单只在会话活着时存在：``dispose`` 会清空它，所以趁早读。
        steering = harness.session.get_steering_messages()
        follow_up = harness.session.get_follow_up_messages()
        await pipe.close()

    assert second["data"] == {"disposition": "queued"}
    assert steering == ["改方向"]
    assert follow_up == ["做完再说"]
    # 排队不产生 run：状态里只是待办计数变了。
    assert state["data"]["pendingMessageCount"] == 2
    assert "agent_start" not in pipe.types()


async def test_abort_stops_the_run_and_the_run_ends_aborted() -> None:
    harness = Harness.build(delay_ms=30)
    harness.respond(faux_message("慢" * 60))
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send({"id": "p", "type": "prompt", "message": "长回答"})
        await pipe.wait_for(lambda r: r.get("type") == "message_update")
        pipe.send({"id": "a", "type": "abort"})
        aborted = await pipe.wait_for(lambda r: r.get("id") == "a")
        settled = await pipe.settled()
        await pipe.close()

    assert aborted["success"] is True
    assert aborted["command"] == "abort"
    assert settled["aborted"] is True
    last = next(
        record["message"]
        for record in reversed(pipe.records)
        if record.get("type") == "message_end" and record["message"]["role"] == "assistant"
    )
    assert last["stopReason"] == "aborted"


# ------------------------------------------------------------------ 错误路径


async def test_unknown_command_and_malformed_json_keep_the_loop_alive() -> None:
    harness = Harness.build()
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send_raw(b'{"id":"u","type":"teleport"}\n')
        pipe.send_raw(b"not json at all\n")
        pipe.send_raw(b'["type", "get_state"]\n')
        pipe.send({"id": "ok", "type": "get_state"})
        await pipe.wait_for(lambda r: r.get("id") == "ok")
        await pipe.close()

    unknown = next(record for record in pipe.records if record.get("id") == "u")
    assert unknown["success"] is False
    assert unknown["command"] == "teleport"
    assert unknown["error"] == "Unknown command: teleport"

    parse_errors = [
        record
        for record in pipe.records
        if record.get("type") == "response" and record["command"] == "parse"
    ]
    assert len(parse_errors) == 2
    assert all(record["success"] is False for record in parse_errors)
    # 解析失败本来就没有 id：不许编一个出来。
    assert all("id" not in record for record in parse_errors)
    # 读循环还活着：后面那条命令正常响应。
    assert next(r for r in pipe.records if r.get("id") == "ok")["success"] is True


async def test_blank_line_is_a_parse_error_like_upstream() -> None:
    harness = Harness.build()
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send_raw(b"\n")
        pipe.send({"id": "ok", "type": "get_state"})
        await pipe.wait_for(lambda r: r.get("id") == "ok")
        await pipe.close()

    assert pipe.responses()[0]["command"] == "parse"


async def test_missing_message_field_is_rejected() -> None:
    harness = Harness.build()
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send({"id": "p", "type": "prompt"})
        response = await pipe.wait_for(lambda r: r.get("id") == "p")
        await pipe.close()

    assert response["success"] is False
    assert "message" in response["error"]


async def test_prompt_after_dispose_is_rejected() -> None:
    harness = Harness.build()
    await harness.session.dispose()
    response = await RpcServer(session=harness.session).handle(
        {"id": "p", "type": "prompt", "message": "还在吗"}
    )
    assert response["success"] is False
    assert response["error"] == "Session has been disposed"


# ------------------------------------------------------------------ 模型与思考级别


async def test_set_model_returns_the_full_model_and_unknown_model_is_an_error() -> None:
    harness = Harness.build(models=(model("faux-1"), model("faux-2", reasoning=True)))
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send({"id": "m1", "type": "set_model", "provider": "faux", "modelId": "faux-2"})
        switched = await pipe.wait_for(lambda r: r.get("id") == "m1")
        pipe.send({"id": "m2", "type": "set_model", "provider": "faux", "modelId": "nope"})
        missing = await pipe.wait_for(lambda r: r.get("id") == "m2")
        await pipe.close()

    assert switched["success"] is True
    assert switched["data"]["id"] == "faux-2"
    assert switched["data"]["reasoning"] is True
    assert switched["data"]["contextWindow"] == 128_000
    assert harness.session.model.id == "faux-2"

    assert missing["success"] is False
    assert missing["error"] == "Model not found: faux/nope"


async def test_set_thinking_level_clamps_to_the_model_capability() -> None:
    harness = Harness.build(models=(model("faux-2", reasoning=True),))
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send({"id": "t", "type": "set_thinking_level", "level": "xhigh"})
        await pipe.wait_for(lambda r: r.get("id") == "t")
        pipe.send({"id": "state", "type": "get_state"})
        state = await pipe.wait_for(lambda r: r.get("id") == "state")
        pipe.send({"id": "bad", "type": "set_thinking_level", "level": "turbo"})
        bad = await pipe.wait_for(lambda r: r.get("id") == "bad")
        await pipe.close()

    # 没有 thinkingLevelMap 时 xhigh 钳到 high。
    assert state["data"]["thinkingLevel"] == "high"
    assert bad["success"] is False
    assert bad["error"] == "Unknown thinking level: turbo"


# ------------------------------------------------------------------ 压缩


async def test_compact_returns_the_result_and_shrinks_the_projection() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        harness = Harness.build(
            in_memory=False,
            session_dir=Path(tmp),
            compaction_settings=CompactionSettings(keep_recent_tokens=80),
        )
        big = "q" * 160
        harness.respond(
            faux_message("回" * 160),
            faux_message("回" * 160),
            faux_message("## Goal\nRPC 手动摘要"),
        )
        async with Pipe(RpcServer(session=harness.session)) as pipe:
            pipe.send({"type": "prompt", "message": big})
            await pipe.settled()
            pipe.send({"type": "prompt", "message": big})
            await pipe.settled(nth=2)
            pipe.send({"id": "c", "type": "compact", "customInstructions": "重点讲压缩"})
            response = await pipe.wait_for(lambda r: r.get("id") == "c")
            pipe.send({"id": "state", "type": "get_state"})
            state = await pipe.wait_for(lambda r: r.get("id") == "state")
            await pipe.close()

    assert response["success"] is True
    assert response["data"]["summary"] == "## Goal\nRPC 手动摘要"
    assert response["data"]["tokensBefore"] > 0
    assert "firstKeptEntryId" in response["data"]
    # 摘要请求带自定义侧重点。
    summary_body = harness.requests[2][-1].content[0].text
    assert "Additional focus: 重点讲压缩" in summary_body
    # 投影里出现 compactionSummary：压缩换的是投影，原始历史仍在文件里。
    roles = [message.role for message in harness.manager.build_context().messages]
    assert roles[0] == "system"
    assert roles[1] == "compactionSummary"
    assert state["data"]["messageCount"] == len(roles)


async def test_compact_on_a_tiny_session_returns_an_error() -> None:
    harness = Harness.build()
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send({"id": "c", "type": "compact"})
        response = await pipe.wait_for(lambda r: r.get("id") == "c")
        await pipe.close()

    assert response["success"] is False
    assert "too small" in response["error"]


# ------------------------------------------------------------------ 换会话


async def test_new_session_replaces_and_disposes_the_previous_one() -> None:
    harness = Harness.build()
    previous = harness.session
    created: list[AgentSession] = []

    async def new_session(current: AgentSession, parent: str | None) -> AgentSession:
        assert current is previous
        assert parent == "/parent/session.jsonl"
        fresh = Harness.build().session
        created.append(fresh)
        return fresh

    async with Pipe(RpcServer(session=harness.session, new_session=new_session)) as pipe:
        pipe.send({"id": "n", "type": "new_session", "parentSession": "/parent/session.jsonl"})
        response = await pipe.wait_for(lambda r: r.get("id") == "n")
        pipe.send({"id": "state", "type": "get_state"})
        state = await pipe.wait_for(lambda r: r.get("id") == "state")
        await pipe.close()

    assert response["data"] == {"cancelled": False}
    assert previous.is_disposed is True
    assert len(created) == 1
    assert state["data"]["messageCount"] == 1
    assert state["data"]["sessionId"] == created[0].session.get_session_id()


async def test_new_session_without_a_factory_is_an_error() -> None:
    harness = Harness.build()
    response = await RpcServer(session=harness.session).handle({"id": "n", "type": "new_session"})
    assert response["success"] is False
    assert "not supported" in response["error"]


async def test_a_failed_new_session_keeps_the_current_one_usable() -> None:
    """先造后拆：新会话建不起来时，旧会话必须原样还在。"""

    async def broken(current: AgentSession, parent: str | None) -> AgentSession:
        del current, parent
        raise OSError("磁盘满了")

    harness = Harness.build()
    async with Pipe(RpcServer(session=harness.session, new_session=broken)) as pipe:
        pipe.send({"id": "n", "type": "new_session"})
        failed = await pipe.wait_for(lambda r: r.get("id") == "n")
        pipe.send({"id": "s", "type": "get_state"})
        state = await pipe.wait_for(lambda r: r.get("id") == "s")
        await pipe.close()

    assert failed["success"] is False
    assert "磁盘满了" in failed["error"]
    # 会话没被释放，事件订阅也还在（get_state 正常回话就是证据）。
    assert state["success"] is True
    assert "agent_start" not in pipe.types()


async def test_concurrent_writes_never_interleave() -> None:
    """事件与响应会同时到达写出口：加锁保证一次只有一个写者。

    这里用一个"写得很慢"的 stdout 把重叠窗口撑开。没有写锁时，run 的事件与
    命令的响应会在 ``await`` 处交错，两个写者同时处于"正在写"的状态。
    """
    harness = Harness.build(delay_ms=10)
    harness.respond(faux_message("慢" * 40))
    commands: asyncio.Queue[bytes | None] = asyncio.Queue()
    records: list[dict[str, Any]] = []
    active = 0
    overlapped = False

    async def stdout(record: dict[str, Any]) -> None:
        nonlocal active, overlapped
        active += 1
        if active > 1:
            overlapped = True
        await asyncio.sleep(0.002)
        records.append(record)
        active -= 1

    async def stdin() -> AsyncIterator[bytes]:
        while True:
            item = await commands.get()
            if item is None:
                return
            yield item

    server = RpcServer(session=harness.session)
    task = asyncio.create_task(server.run(stdin(), stdout))
    commands.put_nowait(json.dumps({"type": "prompt", "message": "说长话"}).encode() + b"\n")
    # 流式期间再插一条命令：它的响应与正在产生的事件会抢同一个写出口。
    await asyncio.sleep(0.02)
    commands.put_nowait(json.dumps({"id": "s", "type": "get_state"}).encode() + b"\n")
    while not any(record.get("type") == "agent_settled" for record in records):
        await asyncio.sleep(0.005)
    commands.put_nowait(None)
    await asyncio.wait_for(task, timeout=10)

    assert overlapped is False
    assert [record.get("type") for record in records][-1] == "agent_settled"


# ------------------------------------------------------------------ 生命周期


async def test_closing_stdin_disposes_the_session() -> None:
    harness = Harness.build()
    async with Pipe(RpcServer(session=harness.session)):
        pass
    assert harness.session.is_disposed is True


async def test_run_refuses_a_second_call() -> None:
    harness = Harness.build()

    async def empty() -> AsyncIterator[bytes]:
        return
        yield b""  # 让这个函数成为异步生成器

    async def sink(record: dict[str, Any]) -> None:
        del record

    server = RpcServer(session=harness.session)
    async with Pipe(server):
        await asyncio.sleep(0)  # 让第一次 run 真正开始（create_task 只是排队）
        with pytest.raises(RuntimeError, match="只能调用一次"):
            await server.run(empty(), sink)


# ------------------------------------------------------------------ 行切分


async def collect(chunks: Sequence[bytes]) -> list[str]:
    async def source() -> AsyncIterator[bytes]:
        for chunk in chunks:
            yield chunk

    return [line async for line in iter_json_lines(source())]


async def test_reader_splits_on_lf_only() -> None:
    # U+2028 / U+2029 在 JSON 字符串里合法，绝不能当行边界。
    payload = '{"message":"a\u2028b\u2029c"}'
    lines = await collect([payload.encode() + b"\n", b'{"id":"2"}\n'])
    assert lines == [payload, '{"id":"2"}']
    assert json.loads(lines[0])["message"] == "a\u2028b\u2029c"


async def test_reader_tolerates_crlf_and_a_missing_final_newline() -> None:
    lines = await collect([b'{"id":"1"}\r\n{"id":"2"}\n{"id":"3"}'])
    assert lines == ['{"id":"1"}', '{"id":"2"}', '{"id":"3"}']


async def test_reader_decodes_utf8_split_across_chunks() -> None:
    raw = '{"message":"中文"}\n'.encode()
    # 把 UTF-8 序列从中间切开：逐 chunk decode 会抛错，增量解码不会。
    lines = await collect([raw[:14], raw[14:16], raw[16:]])
    assert json.loads(lines[0])["message"] == "中文"
