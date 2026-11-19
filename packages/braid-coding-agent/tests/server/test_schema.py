"""请求体 Schema 的生成与校验。

这一层是文档与运行时校验的共同来源：两份定义各写一遍，迟早出现"文档说可选、
服务端说必填"。测试因此同时断言生成结果与校验行为。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

import pytest

from braid_coding_agent.server.errors import ApiError
from braid_coding_agent.server.schema import SCHEMA_KEY, decode_body, describe, schema_for


@dataclass(slots=True)
class Nested:
    """嵌套对象。"""

    value: int = field(metadata={SCHEMA_KEY: "一个整数"})


@dataclass(slots=True)
class Sample:
    """一份用于测试的请求体。"""

    text: str = field(metadata={SCHEMA_KEY: "必填字符串"})
    count: int = 1
    ratio: float = 0.5
    enabled: bool = False
    tags: list[str] = field(default_factory=list[str])
    mode: Literal["a", "b"] = "a"
    note: str | None = None
    nested: Nested | None = None


def test_schema_for_primitives() -> None:
    assert schema_for(str) == {"type": "string"}
    assert schema_for(int) == {"type": "integer"}
    assert schema_for(float) == {"type": "number"}
    assert schema_for(bool) == {"type": "boolean"}
    assert schema_for(list[str]) == {"type": "array", "items": {"type": "string"}}
    assert schema_for(dict[str, int]) == {
        "type": "object",
        "additionalProperties": {"type": "integer"},
    }


def test_schema_for_union_and_literal() -> None:
    assert schema_for(str | None) == {"anyOf": [{"type": "string"}, {"type": "null"}]}
    assert schema_for(Literal["a", "b"]) == {"enum": ["a", "b"]}


def test_object_schema_marks_required_fields_and_descriptions() -> None:
    schema = describe(Sample)
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["text"]
    properties = schema["properties"]
    assert properties["text"]["description"] == "必填字符串"
    assert properties["count"]["type"] == "integer"
    assert properties["tags"]["items"] == {"type": "string"}
    # 嵌套 dataclass 递归展开。
    assert properties["nested"]["anyOf"][0]["properties"]["value"]["type"] == "integer"


def test_decode_body_fills_defaults_and_coerces() -> None:
    decoded = decode_body(Sample, {"text": "hi", "count": 3, "nested": {"value": 7}})
    assert isinstance(decoded, Sample)
    assert decoded.text == "hi"
    assert decoded.count == 3
    assert decoded.ratio == 0.5
    assert isinstance(decoded.nested, Nested)
    assert decoded.nested.value == 7


def test_decode_body_rejects_unknown_field_with_its_name() -> None:
    with pytest.raises(ApiError) as excinfo:
        decode_body(Sample, {"text": "hi", "txt": "typo"})
    assert excinfo.value.status == 400
    assert "txt" in excinfo.value.message


def test_decode_body_rejects_missing_required_field() -> None:
    with pytest.raises(ApiError) as excinfo:
        decode_body(Sample, {"count": 1})
    assert "text" in excinfo.value.message


@pytest.mark.parametrize(
    ("payload", "field_name"),
    [
        ({"text": 1}, "text"),
        ({"text": "hi", "count": "3"}, "count"),
        ({"text": "hi", "count": True}, "count"),
        ({"text": "hi", "enabled": "yes"}, "enabled"),
        ({"text": "hi", "tags": "a"}, "tags"),
        ({"text": "hi", "tags": [1]}, "tags[0]"),
        ({"text": "hi", "mode": "c"}, "mode"),
        ({"text": "hi", "nested": 3}, "nested"),
    ],
)
def test_decode_body_reports_the_offending_field(
    payload: dict[str, object], field_name: str
) -> None:
    with pytest.raises(ApiError) as excinfo:
        decode_body(Sample, payload)
    assert field_name in excinfo.value.message


def test_decode_body_rejects_non_object() -> None:
    with pytest.raises(ApiError) as excinfo:
        decode_body(Sample, ["text"])
    assert "JSON 对象" in excinfo.value.message
