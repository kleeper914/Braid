"""同步 SDK：把 HTTP 接口包成方法调用。

```python
from braid_coding_agent.sdk import BraidClient

with BraidClient("http://127.0.0.1:4096", token="...") as client:
    session = client.create_session(name="演示")
    result = client.run(session.id, "读一下 README 并概括")
    print(result.text)
```

## 两条使用路径

- **细粒度**：``send_message`` 立刻返回 ``started``，进度从 ``events`` 读。适合编辑器
  与服务端事件绑定的场景——UI 要边收边画。
- **粗粒度**：``run`` 打开事件流、发消息、读到 ``agent_settled``，再返回最后一条助手
  消息。脚本与 CI 用这一条就够。

## 超时

默认读超时是 ``None``：一次 Agent 回合可能跑几分钟，SSE 连接在两次事件之间也会
安静很久。连接超时仍是 10 秒——连不上本机服务应该立刻失败。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any

import httpx

from .errors import BraidApiError
from .events import Event, last_assistant_text, parse_frames
from .types import RunResult, Session
from .wire import clean_params, decode_json, dict_items, require_dict, seg

__all__ = ["BraidClient", "EventStream"]

#: 默认监听地址。与 ``braid serve`` 的默认值一致。
DEFAULT_BASE_URL = "http://127.0.0.1:4096"

#: 默认超时。读不设上限：长回合与长连接都是正常情况。
DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=None, write=60.0, pool=10.0)

JsonBody = Mapping[str, Any] | None


class EventStream:
    """一条打开的 SSE 连接。可迭代、可关闭、可当上下文管理器用。"""

    def __init__(self, response: httpx.Response) -> None:
        self._response = response
        self._lines = response.iter_lines()

    def __iter__(self) -> Iterator[Event]:
        yield from parse_frames(self._lines)

    def close(self) -> None:
        self._response.close()

    def __enter__(self) -> EventStream:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class BraidClient:
    """同步客户端。

    :param base_url: 服务地址，例如 ``http://127.0.0.1:4096``。
    :param token: 服务端配置的 Bearer Token；没配令牌时省略。
    :param client: 自带 ``httpx.Client``（代理、自定义 TLS、测试传输）。给了它
        就不由本对象关闭。
    :param transport: 传给内部 ``httpx.Client`` 的传输层，测试用 ``MockTransport``。
    """

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        token: str | None = None,
        timeout: httpx.Timeout | float | None = None,
        client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._owns_client = client is None
        self._client = client or httpx.Client(
            base_url=base_url.rstrip("/"),
            headers=headers,
            timeout=DEFAULT_TIMEOUT if timeout is None else timeout,
            transport=transport,
        )

    # ---------------------------------------------------------------- 生命周期

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> BraidClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # ------------------------------------------------------------------ 元信息

    def health(self) -> dict[str, Any]:
        """存活检查。不需要令牌。"""
        return self._json("GET", "/health")

    def openapi(self) -> dict[str, Any]:
        """服务端的 OpenAPI 文档。"""
        return self._json("GET", "/openapi.json")

    def models(self) -> list[dict[str, Any]]:
        """模型目录。"""
        return dict_items(self._json("GET", "/models").get("models"))

    # -------------------------------------------------------------------- 会话

    def create_session(self, name: str | None = None, *, parent: str | None = None) -> Session:
        payload = self._json(
            "POST",
            "/sessions",
            body={"name": name, "parentSession": parent},
            expected=(201,),
        )
        return Session.from_wire(require_dict(payload.get("session")))

    def list_sessions(self, *, limit: int = 50) -> list[Session]:
        payload = self._json("GET", "/sessions", params={"limit": limit})
        return [Session.from_wire(item) for item in dict_items(payload.get("sessions"))]

    def get_session(self, session_id: str) -> Session:
        """读取一个会话。这条调用会把磁盘上的会话打开成活的会话。"""
        payload = self._json("GET", f"/sessions/{seg(session_id)}")
        return Session.from_wire(require_dict(payload.get("session")))

    def delete_session(self, session_id: str) -> None:
        self._request("DELETE", f"/sessions/{seg(session_id)}", expected=(204,))

    def fork_session(self, session_id: str, entry_id: str | None = None) -> Session:
        payload = self._json(
            "POST",
            f"/sessions/{seg(session_id)}/fork",
            body={"entryId": entry_id},
            expected=(201,),
        )
        return Session.from_wire(require_dict(payload.get("session")))

    def state(self, session_id: str) -> dict[str, Any]:
        """会话状态：模型、上下文、费用、计划、检查点。"""
        return self._json("GET", f"/sessions/{seg(session_id)}/state")

    def plan(self, session_id: str, action: str, *, goal: str | None = None) -> dict[str, Any]:
        """进入、批准或退出规划模式，返回 ``planMode`` 状态。

        ``action`` 是 ``enter`` / ``approve`` / ``leave``。批准是客户端的一次显式
        动作：计划正文本就在 ``state()["planMode"]["plan"]`` 里。
        """
        body: dict[str, Any] = {"action": action}
        if goal is not None:
            body["goal"] = goal
        payload = self._json("POST", f"/sessions/{seg(session_id)}/plan", body=body)
        return require_dict(payload.get("planMode"))

    # -------------------------------------------------------------------- 消息

    def send_message(
        self,
        session_id: str,
        text: str,
        *,
        images: Sequence[Mapping[str, str]] | None = None,
        behavior: str = "prompt",
        wait: bool = False,
    ) -> dict[str, Any]:
        """发送一条消息。``wait=True`` 时服务端等到回合结束才返回。"""
        body: dict[str, Any] = {"text": text, "behavior": behavior, "wait": wait}
        if images is not None:
            body["images"] = list(images)
        return self._json("POST", f"/sessions/{seg(session_id)}/messages", body=body)

    def messages(self, session_id: str) -> list[dict[str, Any]]:
        payload = self._json("GET", f"/sessions/{seg(session_id)}/messages")
        return dict_items(payload.get("messages"))

    def abort(self, session_id: str) -> None:
        self._json("POST", f"/sessions/{seg(session_id)}/abort")

    # -------------------------------------------------------------------- 配置

    def set_model(self, session_id: str, provider: str, model_id: str) -> dict[str, Any]:
        return self._json(
            "PUT",
            f"/sessions/{seg(session_id)}/model",
            body={"provider": provider, "modelId": model_id},
        )

    def set_thinking(self, session_id: str, level: str) -> dict[str, Any]:
        return self._json("PUT", f"/sessions/{seg(session_id)}/thinking", body={"level": level})

    def compact(self, session_id: str, instructions: str | None = None) -> dict[str, Any]:
        return self._json(
            "POST",
            f"/sessions/{seg(session_id)}/compact",
            body={"instructions": instructions},
        )

    def undo(self, session_id: str) -> dict[str, Any]:
        return self._json("POST", f"/sessions/{seg(session_id)}/undo")

    def redo(self, session_id: str) -> dict[str, Any]:
        return self._json("POST", f"/sessions/{seg(session_id)}/redo")

    def diff(self, session_id: str) -> dict[str, Any]:
        return self._json("GET", f"/sessions/{seg(session_id)}/diff")

    # ---------------------------------------------------------------- 批准与提问

    def pending(self, session_id: str) -> dict[str, Any]:
        return self._json("GET", f"/sessions/{seg(session_id)}/pending")

    def answer_permission(self, session_id: str, request_id: str, scope: str) -> dict[str, Any]:
        return self._json(
            "POST",
            f"/sessions/{seg(session_id)}/permissions/{seg(request_id)}",
            body={"scope": scope},
        )

    def answer_question(
        self,
        session_id: str,
        request_id: str,
        *,
        selected: Sequence[str] | None = None,
        custom: str | None = None,
    ) -> dict[str, Any]:
        return self._json(
            "POST",
            f"/sessions/{seg(session_id)}/questions/{seg(request_id)}",
            body={"selected": list(selected) if selected is not None else None, "custom": custom},
        )

    # -------------------------------------------------------------------- 文件

    def read_file(
        self, path: str, *, offset: int | None = None, limit: int | None = None
    ) -> dict[str, Any]:
        """读工作区内的文本文件。路径必须落在工作区里。"""
        return self._json("GET", "/files", params={"path": path, "offset": offset, "limit": limit})

    def search(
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
        """内容搜索。与模型的 ``grep`` 工具同一套匹配规则。"""
        return self._json(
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

    def find(self, pattern: str, *, path: str | None = None, limit: int = 1000) -> dict[str, Any]:
        """按 glob 找文件。"""
        return self._json(
            "GET", "/files/find", params={"pattern": pattern, "path": path, "limit": limit}
        )

    # --------------------------------------------------------------------- MCP

    def mcp(self) -> dict[str, Any]:
        return self._json("GET", "/mcp")

    def enable_mcp(self, name: str) -> dict[str, Any]:
        return self._json("POST", f"/mcp/{seg(name)}/enable")

    def disable_mcp(self, name: str) -> dict[str, Any]:
        return self._json("POST", f"/mcp/{seg(name)}/disable")

    # -------------------------------------------------------------------- 事件

    def events(self, session_id: str, *, since: int | None = None) -> EventStream:
        """打开会话事件流。返回的对象要关闭（或用 ``with``）。

        打开成功意味着服务端已经完成订阅：在它之后发送的消息不会漏掉事件。
        """
        request = self._client.build_request(
            "GET",
            f"/sessions/{seg(session_id)}/events",
            params=None if since is None else {"since": since},
        )
        response = self._client.send(request, stream=True)
        if response.status_code != 200:
            response.read()
            payload = decode_json(response)
            response.close()
            raise BraidApiError.from_payload(response.status_code, payload)
        return EventStream(response)

    def run(
        self,
        session_id: str,
        text: str,
        *,
        images: Sequence[Mapping[str, str]] | None = None,
        on_event: Callable[[Event], None] | None = None,
    ) -> RunResult:
        """发一条消息并读到 ``agent_settled``，返回最终结果。

        先开事件流再发消息：反过来的话，从发送到订阅之间产生的事件会丢。
        """
        settled = False
        aborted = False
        stream = self.events(session_id)
        try:
            frames = iter(stream)
            next(frames, None)  # ready
            self.send_message(session_id, text, images=images)
            for event in frames:
                if on_event is not None:
                    on_event(event)
                if event.type == "agent_settled":
                    settled = True
                    aborted = bool(event.data.get("aborted"))
                    break
        finally:
            stream.close()
        messages = self.messages(session_id)
        return RunResult(
            text=last_assistant_text(messages),
            messages=messages,
            aborted=aborted,
            settled=settled,
        )

    # -------------------------------------------------------------------- 内部

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: JsonBody = None,
        expected: tuple[int, ...] = (200,),
    ) -> httpx.Response:
        response = self._client.request(
            method,
            path,
            params=clean_params(params),
            json=dict(body) if body is not None else None,
        )
        if response.status_code not in expected:
            raise BraidApiError.from_payload(response.status_code, decode_json(response))
        return response

    def _json(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: JsonBody = None,
        expected: tuple[int, ...] = (200,),
    ) -> dict[str, Any]:
        response = self._request(method, path, params=params, body=body, expected=expected)
        return require_dict(decode_json(response))
