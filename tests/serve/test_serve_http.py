"""HTTP 服务的进程级端到端：真子进程、真端口、真 SSE。

进程内测试覆盖不到的东西全在这里：

1. **启动行**：``--port 0`` 时实际端口只从 stdout 的那一行 JSON 里拿；
2. **认证**：未带令牌的请求返回 401，``/health`` 例外；
3. **协议形状**：OpenAPI 文档、错误体、405 的 ``Allow`` 头；
4. **SSE**：帧里同时有 ``id`` 与 ``event``，序号单调，``since`` 能补发；
5. **SIGTERM**：退出码 143，会话文件写完。

模型是 faux：脚本固定、时钟固定，断言可以逐字比对。
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator

import httpx
import pytest
from _serve_process import ROOT, SLOW, ServeProcess

from braid_coding_agent.sdk import BraidApiError, BraidClient


@pytest.fixture()
def client(server: ServeProcess) -> Iterator[BraidClient]:
    with BraidClient(server.url, token="test-token") as built:
        yield built


# ------------------------------------------------------------------ 存活与认证


def test_health_needs_no_token(server: ServeProcess) -> None:
    with server.client() as raw:
        response = raw.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["protocol"] == 1
    assert body["auth"] == "token"
    assert body["cwd"] == os.path.realpath(str(ROOT))


def test_protected_route_rejects_missing_and_wrong_token(server: ServeProcess) -> None:
    with server.client() as raw:
        missing = raw.get("/sessions")
        wrong = raw.get("/sessions", headers={"Authorization": "Bearer nope"})
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "unauthorized"
    assert wrong.status_code == 401


def test_token_opens_the_api(server: ServeProcess) -> None:
    with server.authed() as raw:
        response = raw.get("/sessions")
    assert response.status_code == 200
    assert isinstance(response.json()["sessions"], list)


# ------------------------------------------------------------------ 文档与路由


def test_openapi_document_is_generated_from_routes(client: BraidClient) -> None:
    document = client.openapi()
    assert document["openapi"] == "3.1.0"
    paths = document["paths"]
    assert "/sessions/{sessionId}/messages" in paths
    post = paths["/sessions"]["post"]
    schema = post["requestBody"]["content"]["application/json"]["schema"]
    assert {"type": "string"} in schema["properties"]["name"]["anyOf"]
    assert schema["additionalProperties"] is False
    events = paths["/sessions/{sessionId}/events"]["get"]
    assert "text/event-stream" in events["responses"]["200"]["content"]
    assert document["components"]["securitySchemes"]["bearer"]["scheme"] == "bearer"


def test_unknown_route_and_wrong_method(server: ServeProcess) -> None:
    with server.authed() as raw:
        missing = raw.get("/nope")
        wrong = raw.delete("/health")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"
    assert wrong.status_code == 405
    assert "GET" in wrong.headers["allow"]


def test_bad_body_names_the_offending_field(server: ServeProcess) -> None:
    with server.authed() as raw:
        response = raw.post("/sessions", json={"name": "x", "nmae": "typo"})
    assert response.status_code == 400
    assert "nmae" in response.json()["error"]["message"]


def test_models_catalog_is_the_same_directory(client: BraidClient) -> None:
    models = client.models()
    ids = {f"{model['provider']}/{model['id']}" for model in models}
    assert "faux/faux-1" in ids
    assert "deepseek/deepseek-flash" in ids


# ------------------------------------------------------------------ 会话与消息


def test_session_crud(client: BraidClient) -> None:
    created = client.create_session(name="端到端")
    assert created.id
    assert created.name == "端到端"
    assert created.live is True

    listed = {session.id for session in client.list_sessions()}
    assert created.id in listed

    fetched = client.get_session(created.id)
    assert fetched.id == created.id

    client.delete_session(created.id)
    with pytest.raises(BraidApiError) as excinfo:
        client.get_session(created.id)
    assert excinfo.value.status == 404


def test_plan_mode_over_http(client: BraidClient) -> None:
    """HTTP 入口也能进入、查看与退出规划模式：模式是会话状态，不是界面状态。"""
    session = client.create_session()

    entered = client.plan(session.id, "enter", goal="加 MCP 支持")
    assert entered["active"] is True
    assert entered["goal"] == "加 MCP 支持"
    assert client.state(session.id)["planMode"]["active"] is True

    left = client.plan(session.id, "leave")
    assert left["active"] is False
    assert client.state(session.id)["planMode"]["active"] is False


def test_plan_approve_without_a_plan_is_409(client: BraidClient) -> None:
    session = client.create_session()
    client.plan(session.id, "enter")

    with pytest.raises(BraidApiError) as excinfo:
        client.plan(session.id, "approve")

    assert excinfo.value.status == 409
    assert "没有可批准" in str(excinfo.value)


def test_run_returns_the_faux_text_and_settles(client: BraidClient) -> None:
    session = client.create_session()
    seen: list[str] = []
    result = client.run(session.id, "你好", on_event=lambda event: seen.append(event.type))
    assert result.settled is True
    assert result.aborted is False
    assert result.text == "你好！我是 Braid 的 faux 模型。"
    assert [message["role"] for message in result.messages] == ["system", "user", "assistant"]
    # 关键事件都在流里，且 message_update 的增量确实出现过。
    assert "agent_start" in seen
    assert "message_update" in seen
    assert seen[-1] == "agent_settled"


def test_async_send_then_wait(client: BraidClient) -> None:
    session = client.create_session()
    stream = client.events(session.id)
    try:
        frames = iter(stream)
        ready = next(frames)
        assert ready.type == "ready"
        assert ready.data["sessionId"] == session.id
        first = client.send_message(session.id, "不用等")
        assert first["disposition"] == "started"
        types = [event.type for event in frames_for_settled(frames)]
    finally:
        stream.close()
    assert types[-1] == "agent_settled"


def frames_for_settled(frames: Iterator[object]) -> list[object]:
    """读到 ``agent_settled`` 为止。"""
    collected: list[object] = []
    for event in frames:
        collected.append(event)
        if getattr(event, "type", None) == "agent_settled":
            break
    return collected


def test_state_reports_model_and_usage(client: BraidClient) -> None:
    session = client.create_session()
    client.run(session.id, "你好")
    state = client.state(session.id)
    assert state["model"]["id"] == "faux-1"
    assert state["messageCount"] == 3
    assert state["usage"]["input"] >= 0
    assert state["sessionId"] == session.id
    assert "sessionFile" not in state  # --no-session


def test_switch_model(client: BraidClient) -> None:
    session = client.create_session()
    switched = client.set_model(session.id, "deepseek", "deepseek-flash")
    assert switched["model"]["id"] == "deepseek-flash"
    assert client.state(session.id)["model"]["provider"] == "deepseek"


def test_switch_to_unknown_model_is_404(client: BraidClient) -> None:
    session = client.create_session()
    with pytest.raises(BraidApiError) as excinfo:
        client.set_model(session.id, "deepseek", "no-such-model")
    assert excinfo.value.status == 404


# -------------------------------------------------------------------- 事件流


def test_sse_frames_carry_id_event_and_data(server: ServeProcess, client: BraidClient) -> None:
    session = client.create_session()
    client.run(session.id, "你好")
    lines = _collect_sse(
        server,
        f"/sessions/{session.id}/events?since=0",
        stop_after=lambda collected: any("agent_settled" in line for line in collected),
    )
    text = "\n".join(lines)
    assert "event: agent_start" in text
    assert "id: 1" in text
    assert '"seq": 1' in text


def test_since_replays_only_later_events(server: ServeProcess, client: BraidClient) -> None:
    session = client.create_session()
    client.run(session.id, "你好")
    lines = _collect_sse(
        server,
        f"/sessions/{session.id}/events?since=0",
        stop_after=lambda collected: any("agent_settled" in line for line in collected),
    )
    seqs = [int(line[4:]) for line in lines if line.startswith("id: ")]
    assert seqs == sorted(seqs)
    assert seqs[0] >= 1

    # since 指向最新一条之后：只有 ready，没有事件帧。
    tail = _collect_sse(server, f"/sessions/{session.id}/events?since={seqs[-1]}")
    event_frames = [line for line in tail if line.startswith("event: ")]
    assert event_frames == ["event: ready"]
    # Last-Event-ID 与查询参数等价。
    header_lines = _collect_sse(
        server,
        f"/sessions/{session.id}/events",
        headers={"Last-Event-ID": str(seqs[-1])},
    )
    assert [line for line in header_lines if line.startswith("event: ")] == ["event: ready"]


def _collect_sse(
    server: ServeProcess,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    stop_after: Callable[[list[str]], bool] | None = None,
) -> list[str]:
    """读一段 SSE。

    有 ``stop_after`` 时读到满足条件就断开；没有时读到读超时（服务端在空闲时只发
    心跳，连接不会自己结束）。
    """
    request_headers = {"Authorization": f"Bearer {server.token}"} if server.token else {}
    if headers:
        request_headers.update(headers)
    timeout = httpx.Timeout(connect=10.0, read=2.0, write=10.0, pool=10.0)
    collected: list[str] = []
    with httpx.Client(base_url=server.url, headers=request_headers, timeout=timeout) as raw:
        try:
            with raw.stream("GET", path) as response:
                assert response.status_code == 200
                for line in response.iter_lines():
                    collected.append(line)
                    if stop_after is not None and stop_after(collected):
                        break
        except httpx.ReadTimeout:
            pass
    return collected


# -------------------------------------------------------------------- 文件接口


def test_read_file_search_and_find(client: BraidClient) -> None:
    read = client.read_file("README.md")
    assert "Braid" in read["content"]
    assert read["totalLines"] > 10
    assert read["path"] == "README.md"

    search = client.search("Braid", limit=3)
    assert search["matchCount"] >= 1
    first = search["matches"][0]
    assert first["path"] and not first["path"].startswith("/")
    assert isinstance(first["line"], int)
    assert "Braid" in first["text"]

    found = client.find("*.toml", limit=50)
    assert any(path.endswith("braid-ai/pyproject.toml") for path in found["files"])


def test_file_path_outside_workspace_is_forbidden(client: BraidClient) -> None:
    with pytest.raises(BraidApiError) as excinfo:
        client.read_file("../../etc/passwd")
    assert excinfo.value.status == 403


def test_missing_file_is_404(client: BraidClient) -> None:
    with pytest.raises(BraidApiError) as excinfo:
        client.read_file("no-such-file.txt")
    assert excinfo.value.status == 404


def test_paging_a_file(client: BraidClient) -> None:
    first = client.read_file("README.md", offset=1, limit=2)
    assert first["content"].count("\n") == 1
    second = client.read_file("README.md", offset=2, limit=2)
    assert first["content"] != second["content"]


# ----------------------------------------------------------------------- MCP


def test_mcp_status_without_servers(client: BraidClient) -> None:
    status = client.mcp()
    assert status["available"] is False
    assert status["servers"] == []


def test_mcp_enable_without_runtime_is_conflict(client: BraidClient) -> None:
    with pytest.raises(BraidApiError) as excinfo:
        client.enable_mcp("missing")
    assert excinfo.value.status == 409


# ------------------------------------------------------------------ 中止与冲突


@pytest.fixture(scope="module")
def slow_server() -> Iterator[ServeProcess]:
    process = ServeProcess(
        "--port",
        "0",
        "--model",
        "faux/faux-1",
        "--script",
        str(SLOW),
        "--no-session",
        "--no-mcp",
        "--no-context-files",
    )
    try:
        yield process
    finally:
        process.stop()


def test_busy_session_conflicts_and_abort_settles(slow_server: ServeProcess) -> None:
    with BraidClient(slow_server.url, token="test-token") as client:
        session = client.create_session()
        stream = client.events(session.id)
        try:
            frames = iter(stream)
            next(frames)
            assert client.send_message(session.id, "慢慢说")["disposition"] == "started"
            with pytest.raises(BraidApiError) as excinfo:
                client.send_message(session.id, "插一句")
            assert excinfo.value.status == 409
            assert excinfo.value.code == "conflict"

            client.abort(session.id)
            types, settled = _read_until_settled(frames)
        finally:
            stream.close()
    assert "agent_settled" in types
    assert settled["aborted"] is True


def _read_until_settled(frames: Iterator[object]) -> tuple[list[str], dict[str, object]]:
    """读到 ``agent_settled``，返回事件类型序列与它的数据。"""
    types: list[str] = []
    for event in frames:
        event_type = getattr(event, "type", "")
        types.append(event_type)
        if event_type == "agent_settled":
            return types, getattr(event, "data", {})
    raise AssertionError("没有读到 agent_settled")


def test_steer_without_a_running_turn_is_conflict(client: BraidClient) -> None:
    session = client.create_session()
    with pytest.raises(BraidApiError) as excinfo:
        client.send_message(session.id, "插一句", behavior="steer")
    assert excinfo.value.status == 409


def test_openapi_is_json_serializable(client: BraidClient) -> None:
    document = client.openapi()
    assert json.loads(json.dumps(document))["openapi"] == "3.1.0"
