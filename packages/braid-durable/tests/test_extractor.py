"""LLM Extractor：结构化校验、围栏剥离、空结果与超时。"""

from __future__ import annotations

import asyncio

import pytest
from support import conversation

from braid_durable import (
    ExtractionError,
    ExtractionRequest,
    LLMMemoryExtractor,
)


class StaticChat:
    name = "static"

    def __init__(self, text: str) -> None:
        self.text = text

    async def complete(
        self,
        *,
        system: str,
        user: str,
        max_tokens: int | None = None,
    ) -> str:
        del system, user, max_tokens
        return self.text


class SlowChat:
    name = "slow"

    async def complete(
        self,
        *,
        system: str,
        user: str,
        max_tokens: int | None = None,
    ) -> str:
        del system, user, max_tokens
        await asyncio.sleep(1)
        return "{}"


def request() -> ExtractionRequest:
    return ExtractionRequest(
        conversation=conversation("项目使用 uv 管理依赖"),
        scope="project",
    )


async def test_fenced_json_is_parsed_and_valid_candidates_returned() -> None:
    extractor = LLMMemoryExtractor(
        StaticChat(
            """```json
{"candidates": [{
  "content": "项目使用 uv 管理依赖",
  "kind": "decision",
  "scope": "project",
  "tags": ["构建"],
  "importance": 0.9,
  "confidence": 0.8,
  "source_kind": "user",
  "source_detail": "会话",
  "evidence": [{"turn_id": "turn-1", "quote": "项目使用 uv 管理依赖"}]
}]}
```"""
        )
    )

    response = await extractor.extract(request())

    assert len(response.candidates) == 1
    assert response.candidates[0].content == "项目使用 uv 管理依赖"
    assert response.candidates[0].tags == ("构建",)
    assert response.candidates[0].evidence[0].turn_id == "turn-1"


async def test_malformed_json_fails_instead_of_returning_empty_candidates() -> None:
    extractor = LLMMemoryExtractor(StaticChat("not json"))

    with pytest.raises(ExtractionError, match="合法 JSON"):
        await extractor.extract(request())


async def test_invalid_candidate_is_skipped_with_warning() -> None:
    extractor = LLMMemoryExtractor(
        StaticChat(
            """{"candidates": [
  {"content": "缺字段"},
  {"content": "项目使用 uv", "kind": "fact", "scope": "project",
   "importance": 0.5, "confidence": 0.6, "source_kind": "agent",
   "evidence": [{"turn_id": "turn-1", "quote": "项目使用 uv"}]}
]}"""
        )
    )

    response = await extractor.extract(request())

    assert [item.content for item in response.candidates] == ["项目使用 uv"]
    assert any("第 1 条候选" in warning for warning in response.warnings)


async def test_timeout_is_reported_as_extraction_error() -> None:
    extractor = LLMMemoryExtractor(SlowChat(), timeout_seconds=0.01)

    with pytest.raises(ExtractionError, match="已放弃保存"):
        await extractor.extract(request())
