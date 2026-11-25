"""异步 SDK：与同步客户端一一对应，用 ``await`` 与 ``async for``。

```python
from braid_coding_agent.sdk import AsyncBraidClient

async with AsyncBraidClient("http://127.0.0.1:4096", token="...") as client:
    session = await client.create_session(name="演示")
    async for event in await client.events(session.id):
        print(event.type)
```

方法名与参数和同步版本完全相同，便于两处互相迁移。共享的常量、错误类型与事件
解析都在 :mod:`.client` / :mod:`.events` 里，这里只重复 I/O 的形状。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from typing import Any

import httpx

from .client import DEFAULT_BASE_URL, DEFAULT_TIMEOUT, JsonBody
from .errors import BraidApiError
from .events import Event, FrameParser, last_assistant_text
from .types import RunResult, Session
from .wire import clean_params, decode_json, dict_items, require_dict, seg

__all__ = ["AsyncBraidClient", "AsyncEventStream"]


class AsyncEventStream:
    """一条打开的 SSE 连接（异步）。"""

    def __init__(self, response: httpx.Response) -> None:
        self._response = response

    def __aiter__(self) -> AsyncIterator[Event]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[Event]:
        parser = FrameParser()
        async for line in self._response.aiter_lines():
            event = parser.feed(line)
            if event is not None:
                yield event
        tail = parser.flush()
        if tail is not None:
            yield tail

    async def aclose(self) -> None:
        await self._response.aclose()

    async def __aenter__(self) -> AsyncEventStream:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()


class AsyncBraidClient:
    """异步客户端。参数含义与 :class:`~braid_coding_agent.sdk.client.BraidClient` 相同。"""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        token: str | None = None,
        timeout: httpx.Timeout | float | None = None,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers=headers,
            timeout=DEFAULT_TIMEOUT if timeout is None else timeout,
            transport=transport,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> AsyncBraidClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    # ------------------------------------------------------------------ 元信息

    async def health(self) -> dict[str, Any]:
        return await self._json("GET", "/health")

    async def openapi(self) -> dict[str, Any]:
        return await self._json("GET", "/openapi.json")

    async def models(self) -> list[dict[str, Any]]:
        return dict_items((await self._json("GET", "/models")).get("models"))

    # -------------------------------------------------------------------- 会话

    async def create_session(
        self, name: str | None = None, *, parent: str | None = None
    ) -> Session:
        payload = await self._json(
            "POST", "/sessions", body={"name": name, "parentSession": parent}, expected=(201,)
        )
        return Session.from_wire(require_dict(payload.get("session")))

    async def list_sessions(self, *, limit: int = 50) -> list[Session]:
        payload = await self._json("GET", "/sessions", params={"limit": limit})
        return [Session.from_wire(item) for item in dict_items(payload.get("sessions"))]

    async def get_session(self, session_id: str) -> Session:
        payload = await self._json("GET", f"/sessions/{seg(session_id)}")
        return Session.from_wire(require_dict(payload.get("session")))

    async def delete_session(self, session_id: str) -> None:
        await self._request("DELETE", f"/sessions/{seg(session_id)}", expected=(204,))

    async def fork_session(self, session_id: str, entry_id: str | None = None) -> Session:
        payload = await self._json(
            "POST",
            f"/sessions/{seg(session_id)}/fork",
            body={"entryId": entry_id},
            expected=(201,),
        )
        return Session.from_wire(require_dict(payload.get("session")))

    async def state(self, session_id: str) -> dict[str, Any]:
        return await self._json("GET", f"/sessions/{seg(session_id)}/state")

    async def plan(
        self, session_id: str, action: str, *, goal: str | None = None
    ) -> dict[str, Any]:
        """进入、批准或退出规划模式，返回 ``planMode`` 状态。"""
        body: dict[str, Any] = {"action": action}
        if goal is not None:
            body["goal"] = goal
        payload = await self._json("POST", f"/sessions/{seg(session_id)}/plan", body=body)
        return require_dict(payload.get("planMode"))

    # -------------------------------------------------------------------- 消息

    async def send_message(
        self,
        session_id: str,
        text: str,
        *,
        images: Sequence[Mapping[str, str]] | None = None,
        behavior: str = "prompt",
        wait: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"text": text, "behavior": behavior, "wait": wait}
        if images is not None:
            body["images"] = list(images)
        return await self._json("POST", f"/sessions/{seg(session_id)}/messages", body=body)

    async def messages(self, session_id: str) -> list[dict[str, Any]]:
        payload = await self._json("GET", f"/sessions/{seg(session_id)}/messages")
        return dict_items(payload.get("messages"))

    async def abort(self, session_id: str) -> None:
        await self._json("POST", f"/sessions/{seg(session_id)}/abort")

    # -------------------------------------------------------------------- 配置

    async def set_model(self, session_id: str, provider: str, model_id: str) -> dict[str, Any]:
        return await self._json(
            "PUT",
            f"/sessions/{seg(session_id)}/model",
            body={"provider": provider, "modelId": model_id},
        )

    async def set_thinking(self, session_id: str, level: str) -> dict[str, Any]:
        return await self._json(
            "PUT", f"/sessions/{seg(session_id)}/thinking", body={"level": level}
        )

    async def compact(self, session_id: str, instructions: str | None = None) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"/sessions/{seg(session_id)}/compact",
            body={"instructions": instructions},
        )

    async def undo(self, session_id: str) -> dict[str, Any]:
        return await self._json("POST", f"/sessions/{seg(session_id)}/undo")

    async def redo(self, session_id: str) -> dict[str, Any]:
        return await self._json("POST", f"/sessions/{seg(session_id)}/redo")

    async def diff(self, session_id: str) -> dict[str, Any]:
        return await self._json("GET", f"/sessions/{seg(session_id)}/diff")

    # ---------------------------------------------------------------- 批准与提问

    async def pending(self, session_id: str) -> dict[str, Any]:
        return await self._json("GET", f"/sessions/{seg(session_id)}/pending")

    async def answer_permission(
        self, session_id: str, request_id: str, scope: str
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"/sessions/{seg(session_id)}/permissions/{seg(request_id)}",
            body={"scope": scope},
        )

    async def answer_question(
        self,
        session_id: str,
        request_id: str,
        *,
        selected: Sequence[str] | None = None,
        custom: str | None = None,
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"/sessions/{seg(session_id)}/questions/{seg(request_id)}",
            body={
                "selected": list(selected) if selected is not None else None,
                "custom": custom,
            },
        )

    # -------------------------------------------------------------------- 文件

    async def read_file(
        self, path: str, *, offset: int | None = None, limit: int | None = None
    ) -> dict[str, Any]:
        return await self._json(
            "GET", "/files", params={"path": path, "offset": offset, "limit": limit}
        )

    async def search(
        self,
        pattern: str,
        *,
        path: str | None = None,
        glob: str | None = None,
        ignore_case: bool = False,
        literal: bool = False,
        context: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        return await self._json(
            "GET",
            "/files/search",
            params={
                "pattern": pattern,
                "path": path,
                "glob": glob,
                "ignoreCase": ignore_case,
                "literal": literal,
                "context": context,
                "limit": limit,
            },
        )

    async def find(
        self, pattern: str, *, path: str | None = None, limit: int = 1000
    ) -> dict[str, Any]:
        return await self._json(
            "GET", "/files/find", params={"pattern": pattern, "path": path, "limit": limit}
        )

    # --------------------------------------------------------------------- MCP

    async def mcp(self) -> dict[str, Any]:
        return await self._json("GET", "/mcp")

    async def enable_mcp(self, name: str) -> dict[str, Any]:
        return await self._json("POST", f"/mcp/{seg(name)}/enable")

    async def disable_mcp(self, name: str) -> dict[str, Any]:
        return await self._json("POST", f"/mcp/{seg(name)}/disable")

    # -------------------------------------------------------------------- 事件

    async def events(self, session_id: str, *, since: int | None = None) -> AsyncEventStream:
        """打开事件流。返回的对象要 ``aclose()``（或用 ``async with``）。"""
        request = self._client.build_request(
            "GET",
            f"/sessions/{seg(session_id)}/events",
            params=None if since is None else {"since": since},
        )
        response = await self._client.send(request, stream=True)
        if response.status_code != 200:
            await response.aread()
            try:
                payload: Any = response.json()
            except ValueError:
                payload = response.text
            await response.aclose()
            raise BraidApiError.from_payload(response.status_code, payload)
        return AsyncEventStream(response)

    async def run(
        self,
        session_id: str,
        text: str,
        *,
        images: Sequence[Mapping[str, str]] | None = None,
        on_event: Callable[[Event], None] | None = None,
    ) -> RunResult:
        """发一条消息并读到 ``agent_settled``。语义与同步客户端一致。"""
        settled = False
        aborted = False
        stream = await self.events(session_id)
        try:
            frames = stream.__aiter__()
            await frames.__anext__()  # ready
            await self.send_message(session_id, text, images=images)
            async for event in frames:
                if on_event is not None:
                    on_event(event)
                if event.type == "agent_settled":
                    settled = True
                    aborted = bool(event.data.get("aborted"))
                    break
        finally:
            await stream.aclose()
        messages = await self.messages(session_id)
        return RunResult(
            text=last_assistant_text(messages),
            messages=messages,
            aborted=aborted,
            settled=settled,
        )

    # -------------------------------------------------------------------- 内部

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: JsonBody = None,
        expected: tuple[int, ...] = (200,),
    ) -> httpx.Response:
        response = await self._client.request(
            method,
            path,
            params=clean_params(params),
            json=dict(body) if body is not None else None,
        )
        if response.status_code not in expected:
            raise BraidApiError.from_payload(response.status_code, decode_json(response))
        return response

    async def _json(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: JsonBody = None,
        expected: tuple[int, ...] = (200,),
    ) -> dict[str, Any]:
        response = await self._request(method, path, params=params, body=body, expected=expected)
        return require_dict(decode_json(response))
