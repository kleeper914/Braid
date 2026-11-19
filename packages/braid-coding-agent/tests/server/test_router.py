"""路由匹配与查询参数。

匹配规则里唯一容易写错的是"字面量优先"：``/sessions/{id}`` 与
``/sessions/{id}/messages`` 段数不同不会冲突，但 ``/files`` 与
``/files/search`` 必须让后者赢。路由表是显式数据，这里直接断言它的行为。
"""

from __future__ import annotations

import pytest

from braid_coding_agent.server.errors import ApiError
from braid_coding_agent.server.router import (
    QueryParam,
    Route,
    Router,
    json_response,
    query_bool,
    query_int,
    query_str,
)


async def _handler(context: object) -> object:
    del context
    return json_response({})


def _router() -> Router:
    router = Router()
    router.add(Route("GET", "/sessions", _handler, "列表"))
    router.add(Route("POST", "/sessions", _handler, "创建"))
    router.add(Route("GET", "/sessions/{sessionId}", _handler, "详情"))
    router.add(Route("GET", "/sessions/{sessionId}/messages", _handler, "消息"))
    router.add(Route("GET", "/files", _handler, "读文件"))
    router.add(Route("GET", "/files/search", _handler, "搜索"))
    return router


def test_match_extracts_path_parameters() -> None:
    found = _router().match("GET", "/sessions/abc-1/messages")
    assert found is not None
    route, params = found
    assert route.summary == "消息"
    assert params == {"sessionId": "abc-1"}


def test_literal_segments_win_over_parameters() -> None:
    found = _router().match("GET", "/files/search")
    assert found is not None
    assert found[0].summary == "搜索"


def test_method_mismatch_reports_allowed_methods() -> None:
    router = _router()
    assert router.match("DELETE", "/sessions") is None
    assert router.allowed_methods("/sessions") == ["GET", "POST"]


def test_trailing_slash_is_normalized() -> None:
    found = _router().match("GET", "/sessions/abc/")
    assert found is not None
    assert found[1] == {"sessionId": "abc"}


def test_duplicate_route_is_a_programming_error() -> None:
    router = _router()
    with pytest.raises(ValueError):
        router.add(Route("GET", "/sessions", _handler, "重复"))


def test_route_declares_query_and_sse() -> None:
    route = Route(
        "GET",
        "/sessions/{sessionId}/events",
        _handler,
        "事件流",
        query=(QueryParam("since", "起点", {"type": "integer"}),),
        sse=True,
    )
    assert route.sse is True
    assert route.query[0].name == "since"


def test_query_helpers() -> None:
    query = {"limit": "5", "flag": "true", "name": "x"}
    assert query_int(query, "limit") == 5
    assert query_int(query, "missing", 7) == 7
    assert query_bool(query, "flag") is True
    assert query_bool({}, "flag") is False
    assert query_str(query, "name") == "x"
    assert query_str(query, "missing") is None
    assert query_str({"name": ""}, "name", "fallback") == "fallback"


def test_query_helpers_reject_bad_values() -> None:
    for call in (
        lambda: query_int({"n": "abc"}, "n"),
        lambda: query_bool({"b": "maybe"}, "b"),
    ):
        with pytest.raises(ApiError) as excinfo:
            call()
        assert excinfo.value.status == 400
