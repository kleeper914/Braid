"""记忆数据模型的字段校验与来源区分。"""

from __future__ import annotations

import pytest

from braid_coding_agent.memory import (
    MemoryEntry,
    MemorySource,
    MemoryValidationError,
)


def entry(**overrides: object) -> MemoryEntry:
    values: dict[str, object] = {
        "id": "mem-abc123",
        "content": "用户偏好使用中文回答",
        "kind": "preference",
        "scope": "user",
        "source": MemorySource(kind="user", session_id="s1"),
        "created_at": 1_000,
        "updated_at": 2_000,
        "importance": 0.8,
        "confidence": 1.0,
        "tags": ("语言", "中文"),
    }
    values.update(overrides)
    return MemoryEntry(**values)  # type: ignore[arg-type]


def test_user_source_can_be_certain() -> None:
    item = entry()
    assert item.source.kind == "user"
    assert item.confidence == 1.0


def test_agent_inference_cannot_be_certain() -> None:
    with pytest.raises(MemoryValidationError, match="置信度必须低于 1"):
        entry(source=MemorySource(kind="agent"), confidence=1.0)


def test_empty_content_is_rejected() -> None:
    with pytest.raises(MemoryValidationError, match="内容不能为空"):
        entry(content="   \n ")


def test_tags_are_casefolded_and_deduplicated() -> None:
    item = entry(tags=("Python", "python", " 测试 "))
    assert item.tags == ("python", "测试")


@pytest.mark.parametrize("value", [-0.1, 1.1, float("nan")])
def test_unit_intervals_are_enforced(value: float) -> None:
    with pytest.raises(MemoryValidationError):
        entry(importance=value)


def test_scope_none_is_not_a_stored_scope() -> None:
    with pytest.raises(MemoryValidationError, match="不能使用范围"):
        entry(scope="none")
