"""从标准化会话提取候选记忆。

职责分成两层：

- :class:`LLMMemoryExtractor` 只负责把模型输出解析成 ``CandidateDraft``；
- :class:`ExtractionService` 把任何 Extractor 的输出都当作不可信数据，重新核验
  证据、范围、置信度与敏感信息，再写入 SQLite。

这样替换 Extractor 或模型 Provider 时，安全边界不依赖某个实现的自觉。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Sequence
from typing import Literal, cast

from braid_durable.clock import Clock
from braid_durable.errors import DurableValidationError, ExtractionError
from braid_durable.models import (
    MEMORY_KINDS,
    MEMORY_SCOPES,
    CandidateDraft,
    Conversation,
    ConversationTurn,
    Evidence,
    ExtractionOutcome,
    ExtractionRecord,
    ExtractionRequest,
    ExtractionResponse,
    MemoryCandidate,
    MemoryScope,
    ProvenanceRecord,
    new_id,
)
from braid_durable.protocol import ChatModel, MemoryExtractor, MemoryRepository
from braid_durable.repositories import CandidateRepository, ExtractionRepository

__all__ = ["ExtractionService", "LLMMemoryExtractor", "is_sensitive_text"]

_EXTRACTION_SYSTEM_PROMPT = """\
You extract durable memories from a conversation for a coding agent.

Return one JSON object with a "candidates" array. Each candidate must have:
- content: one self-contained statement, at most 400 characters
- kind: one of preference, fact, decision, lesson, workflow
- scope: the scope supplied by the caller
- tags: zero to eight short lowercase tags
- importance: number from 0 to 1
- confidence: number from 0 to 1
- source_kind: "user" only when the user explicitly stated it, otherwise "agent"
- source_detail: a short note about where it came from
- evidence: array of objects with "turn_id" and "quote"

Rules:
- Keep only long-lived, reusable information: user preferences, stable facts,
  confirmed project decisions, reusable lessons, and repeated workflows.
- Skip greetings, temporary tasks, one-off commands, speculation, secrets,
  credentials, private keys, and personal data that is not needed.
- Do not infer a user preference from silence. Do not turn an agent suggestion
  into a user-confirmed fact.
- Copy each quote exactly from the referenced turn. If there is no evidence,
  do not emit the candidate.
- Do not repeat an existing memory. If the conversation updates an existing
  memory, extract the updated statement instead.
- If nothing qualifies, return {"candidates": []}.
- Output JSON only. Do not wrap it in a Markdown fence.
"""

_SENSITIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\b(api[_-]?key|secret|password|passwd|access[_-]?token)\b\s*[:=]\s*\S{8,}"),
    re.compile(r"\b(?:\d[ -]?){13,19}\b"),
)

_MIN_QUOTE_CHARS = 2


class LLMMemoryExtractor:
    """用一次独立文本补全提取候选。"""

    def __init__(self, chat: ChatModel, *, timeout_seconds: float = 120.0) -> None:
        if timeout_seconds <= 0:
            raise DurableValidationError("提取超时时间必须大于 0")
        self._chat = chat
        self._timeout_seconds = timeout_seconds

    @property
    def name(self) -> str:
        return f"llm:{self._chat.name}"

    async def extract(self, request: ExtractionRequest) -> ExtractionResponse:
        conversation = request.conversation
        if conversation.total_chars > request.max_chars:
            raise ExtractionError(
                f"会话共 {conversation.total_chars} 字符，超过提取上限 {request.max_chars}；"
                "请缩短会话或提高 max_chars"
            )
        user = _build_user_prompt(request)
        try:
            async with asyncio.timeout(self._timeout_seconds):
                text = await self._chat.complete(
                    system=_EXTRACTION_SYSTEM_PROMPT,
                    user=user,
                    max_tokens=2_000,
                )
        except TimeoutError as exc:
            raise ExtractionError(
                f"提取请求超过 {self._timeout_seconds:.0f} 秒，已放弃保存"
            ) from exc
        return _parse_response(text, request.max_candidates)


class ExtractionService:
    """验证、去重并持久化候选。"""

    def __init__(
        self,
        *,
        extractions: ExtractionRepository,
        candidates: CandidateRepository,
        repository: MemoryRepository,
        extractor: MemoryExtractor,
        clock: Clock,
        min_confidence: float,
        max_candidates: int,
        max_conversation_chars: int,
    ) -> None:
        self._extractions = extractions
        self._candidates = candidates
        self._repository = repository
        self._extractor = extractor
        self._clock = clock
        self._min_confidence = min_confidence
        self._max_candidates = max_candidates
        self._max_conversation_chars = max_conversation_chars

    async def run(
        self,
        conversation: Conversation,
        *,
        scope: MemoryScope,
        namespace: str,
    ) -> ExtractionOutcome:
        if conversation.total_chars > self._max_conversation_chars:
            raise ExtractionError(
                f"会话共 {conversation.total_chars} 字符，超过提取上限 "
                f"{self._max_conversation_chars}"
            )
        source_digest = _source_digest(conversation, scope, self._extractor.name)
        existing = self._extractions.find(
            conversation_id=conversation.conversation_id,
            scope=scope,
            namespace=namespace,
            source_digest=source_digest,
        )
        if existing is not None:
            candidates = self._extractions.candidates_for(existing.id)
            return ExtractionOutcome(
                extraction=existing,
                candidates=candidates,
                warnings=existing.warnings,
                reused=True,
                created_count=0,
                reused_count=len(candidates),
            )

        memories = await self._repository.list_memories(scope)
        ordered = sorted(memories, key=lambda item: (-item.updated_at, item.id))[:50]
        request = ExtractionRequest(
            conversation=conversation,
            scope=scope,
            existing_memories=tuple(ordered),
            max_candidates=self._max_candidates,
            max_chars=self._max_conversation_chars,
        )
        response = await self._extractor.extract(request)

        extraction_id = new_id("ext")
        now = self._clock.now_ms()
        candidates, warnings = _validate_drafts(
            response.candidates,
            conversation=conversation,
            scope=scope,
            namespace=namespace,
            extraction_id=extraction_id,
            now=now,
            min_confidence=self._min_confidence,
            max_candidates=self._max_candidates,
        )
        warnings = [*response.warnings, *warnings]
        record = ExtractionRecord(
            id=extraction_id,
            conversation_id=conversation.conversation_id,
            scope=scope,
            namespace=namespace,
            source_digest=source_digest,
            extractor=self._extractor.name,
            source_available=conversation.source_available,
            created_at=now,
            candidate_count=len(candidates),
            warnings=tuple(warnings),
        )
        provenance = [
            _extraction_provenance(
                candidate,
                conversation=conversation,
                extractor=self._extractor.name,
                now=now,
            )
            for candidate in candidates
        ]
        stored_record, stored_candidates, created_count, reused_count = (
            self._extractions.create_with_candidates(record, candidates, provenance)
        )
        return ExtractionOutcome(
            extraction=stored_record,
            candidates=stored_candidates,
            warnings=tuple(warnings),
            reused=False,
            created_count=created_count,
            reused_count=reused_count,
        )


def _source_digest(conversation: Conversation, scope: MemoryScope, extractor: str) -> str:
    material = f"{conversation.digest()}|{scope}|{extractor}|v1"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _build_user_prompt(request: ExtractionRequest) -> str:
    lines = [f"Scope: {request.scope}", ""]
    if request.existing_memories:
        lines.append("Existing memories (do not repeat them; extract an update instead):")
        for memory in request.existing_memories[:30]:
            first_line = memory.content.splitlines()[0] if memory.content else ""
            lines.append(f"- [{memory.id}] ({memory.kind}/{memory.scope}) {first_line[:200]}")
        lines.append("")
    lines.append("Conversation:")
    for turn in request.conversation.turns:
        lines.append(f"[{turn.turn_id}] {turn.role}: {turn.content}")
    return "\n".join(lines)


def _parse_response(text: str, max_candidates: int) -> ExtractionResponse:
    payload_text = _strip_fence(text.strip())
    if not payload_text:
        raise ExtractionError("模型返回了空文本")
    try:
        payload = json.loads(payload_text)
    except json.JSONDecodeError as exc:
        raise ExtractionError(f"模型输出不是合法 JSON：{exc.msg}") from exc
    if not isinstance(payload, dict):
        raise ExtractionError("模型输出的顶层必须是对象")
    data = cast(dict[str, object], payload)
    raw_candidates = data.get("candidates")
    if not isinstance(raw_candidates, list):
        raise ExtractionError('模型输出缺少 "candidates" 数组')
    items = cast(list[object], raw_candidates)
    warnings: list[str] = []
    candidates: list[CandidateDraft] = []
    for index, raw in enumerate(items):
        if len(candidates) >= max_candidates:
            warnings.append(f"模型返回的候选超过上限 {max_candidates}，其余已跳过")
            break
        draft = _parse_candidate(raw, index, warnings)
        if draft is not None:
            candidates.append(draft)
    return ExtractionResponse(candidates=tuple(candidates), warnings=tuple(warnings))


def _strip_fence(text: str) -> str:
    if not text.startswith("```"):
        return text
    lines = text.splitlines()
    if len(lines) < 2:
        return text
    first = lines[0].strip().lower()
    if first not in ("```", "```json"):
        return text
    for index in range(len(lines) - 1, 0, -1):
        if lines[index].strip() == "```":
            return "\n".join(lines[1:index]).strip()
    return text


def _parse_candidate(raw: object, index: int, warnings: list[str]) -> CandidateDraft | None:
    if not isinstance(raw, dict):
        warnings.append(f"跳过第 {index + 1} 条候选：不是对象")
        return None
    data = cast(dict[str, object], raw)
    try:
        content = _string(data, "content")
        kind = _string(data, "kind")
        scope = _string(data, "scope")
        if kind not in MEMORY_KINDS:
            raise DurableValidationError(f"未知的记忆类别 {kind!r}")
        if scope not in MEMORY_SCOPES:
            raise DurableValidationError(f"未知的记忆范围 {scope!r}")
        tags = _string_list(data.get("tags"), "tags")
        importance = _number(data, "importance")
        confidence = _number(data, "confidence")
        source_kind = _string(data, "source_kind")
        if source_kind not in ("user", "agent"):
            raise DurableValidationError(f"未知的候选来源 {source_kind!r}")
        source_detail = _optional_string(data, "source_detail")
        evidence = _parse_evidence(data.get("evidence"), index, warnings)
        return CandidateDraft(
            content=content,
            kind=kind,
            scope=scope,
            tags=tags,
            importance=importance,
            confidence=confidence,
            source_kind=source_kind,
            source_detail=source_detail,
            evidence=evidence,
        )
    except (DurableValidationError, TypeError, ValueError) as exc:
        warnings.append(f"跳过第 {index + 1} 条候选：{exc}")
        return None


def _parse_evidence(raw: object, candidate_index: int, warnings: list[str]) -> tuple[Evidence, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        warnings.append(f"第 {candidate_index + 1} 条候选的 evidence 不是数组，已忽略")
        return ()
    evidence: list[Evidence] = []
    for item in cast(list[object], raw):
        if not isinstance(item, dict):
            warnings.append(f"第 {candidate_index + 1} 条候选包含无效证据，已跳过")
            continue
        data = cast(dict[str, object], item)
        try:
            evidence.append(
                Evidence(
                    turn_id=_string(data, "turn_id"),
                    quote=_string(data, "quote"),
                    role=_optional_role(data),
                    source_id=_optional_string(data, "source_id") or None,
                )
            )
        except DurableValidationError as exc:
            warnings.append(f"第 {candidate_index + 1} 条候选的证据无效：{exc}")
    return tuple(evidence)


def _validate_drafts(
    drafts: Sequence[CandidateDraft],
    *,
    conversation: Conversation,
    scope: MemoryScope,
    namespace: str,
    extraction_id: str,
    now: int,
    min_confidence: float,
    max_candidates: int,
) -> tuple[tuple[MemoryCandidate, ...], list[str]]:
    warnings: list[str] = []
    turns = {turn.turn_id: turn for turn in conversation.turns}
    seen: dict[str, MemoryCandidate] = {}
    for index, draft in enumerate(drafts):
        candidate, issues = _validate_draft(
            draft,
            conversation=conversation,
            turns=turns,
            scope=scope,
            namespace=namespace,
            extraction_id=extraction_id,
            now=now,
            min_confidence=min_confidence,
            index=index,
        )
        warnings.extend(issues)
        if candidate is None:
            continue
        existing = seen.get(candidate.content_hash)
        if existing is not None:
            if candidate.confidence > existing.confidence:
                seen[candidate.content_hash] = candidate
            warnings.append(f"跳过第 {index + 1} 条候选：与本次提取中的另一条候选重复")
            continue
        seen[candidate.content_hash] = candidate
    validated = list(seen.values())
    if len(validated) > max_candidates:
        warnings.append(f"有效候选超过上限 {max_candidates}，按置信度保留前 {max_candidates} 条")
        validated.sort(key=lambda item: (-item.confidence, item.created_at, item.id))
        validated = validated[:max_candidates]
    validated.sort(key=lambda item: (item.created_at, item.id))
    return tuple(validated), warnings


def _validate_draft(
    draft: CandidateDraft,
    *,
    conversation: Conversation,
    turns: dict[str, ConversationTurn],
    scope: MemoryScope,
    namespace: str,
    extraction_id: str,
    now: int,
    min_confidence: float,
    index: int,
) -> tuple[MemoryCandidate | None, list[str]]:
    warnings: list[str] = []
    label = f"第 {index + 1} 条候选"
    if draft.scope != scope:
        return None, [f"跳过{label}：模型给出的范围 {draft.scope!r} 与请求范围 {scope!r} 不一致"]
    if draft.confidence < min_confidence:
        return None, [f"跳过{label}：置信度 {draft.confidence:.2f} 低于阈值 {min_confidence:.2f}"]
    if is_sensitive_text(draft.content) or any(
        is_sensitive_text(item.quote) for item in draft.evidence
    ):
        return None, [f"跳过{label}：可能包含敏感信息"]

    valid_evidence: list[Evidence] = []
    for item in draft.evidence:
        turn = turns.get(item.turn_id)
        if turn is None:
            warnings.append(f"{label}的证据轮次 {item.turn_id!r} 不在会话中，已忽略")
            continue
        if len(item.quote.strip()) < _MIN_QUOTE_CHARS:
            warnings.append(f"{label}的证据片段过短，已忽略")
            continue
        if _normalize_for_match(item.quote) not in _normalize_for_match(turn.content):
            warnings.append(f"{label}的证据片段无法在轮次 {item.turn_id!r} 中定位，已忽略")
            continue
        valid_evidence.append(
            Evidence(
                turn_id=item.turn_id,
                quote=item.quote,
                role=turn.role,
                source_id=conversation.conversation_id,
            )
        )
    if not valid_evidence:
        warnings.append(f"跳过{label}：没有可核验的证据")
        return None, warnings

    source_kind = draft.source_kind
    confidence = draft.confidence
    if source_kind == "user" and not any(item.role == "user" for item in valid_evidence):
        source_kind = "agent"
        confidence = min(confidence, 0.7)
        warnings.append(f"{label}声称来自用户，但证据不在用户轮次中，已降级为 Agent 推断")
    if source_kind == "agent" and confidence >= 1.0:
        confidence = 0.95
        warnings.append(f"{label}是 Agent 推断，置信度已限制在 0.95")

    source_detail = draft.source_detail
    if not source_detail:
        first = valid_evidence[0]
        source_detail = f"conversation {conversation.conversation_id} turn {first.turn_id}"
    candidate = MemoryCandidate(
        id=new_id("cand"),
        content=draft.content,
        kind=draft.kind,
        scope=scope,
        namespace=namespace,
        tags=draft.tags,
        importance=draft.importance,
        confidence=confidence,
        source_kind=source_kind,
        source_detail=source_detail,
        evidence=tuple(valid_evidence),
        extraction_id=extraction_id,
        status="pending",
        created_at=now,
        updated_at=now,
    )
    return candidate, warnings


def _extraction_provenance(
    candidate: MemoryCandidate,
    *,
    conversation: Conversation,
    extractor: str,
    now: int,
) -> ProvenanceRecord:
    first = candidate.evidence[0]
    return ProvenanceRecord(
        id=new_id("prov"),
        action="extracted",
        source_type="conversation",
        created_at=now,
        candidate_id=candidate.id,
        extraction_id=candidate.extraction_id,
        source_id=conversation.conversation_id,
        source_locator=first.turn_id,
        evidence_quote=first.quote,
        detail=f"extractor={extractor}",
        source_available=conversation.source_available,
        namespace=candidate.namespace,
    )


def is_sensitive_text(text: str) -> bool:
    """判断文本是否包含常见凭据、私钥或支付卡号。"""
    return any(pattern.search(text) for pattern in _SENSITIVE_PATTERNS)


def _normalize_for_match(text: str) -> str:
    return " ".join(text.split()).casefold()


def _string(payload: dict[str, object], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        raise DurableValidationError(f"{key} 必须是字符串")
    return value


def _optional_string(payload: dict[str, object], key: str) -> str:
    value = payload.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise DurableValidationError(f"{key} 必须是字符串")
    return value


def _string_list(value: object, key: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise DurableValidationError(f"{key} 必须是字符串数组")
    items: list[str] = []
    for item in cast(list[object], value):
        if not isinstance(item, str):
            raise DurableValidationError(f"{key} 必须是字符串数组")
        items.append(item)
    return tuple(items)


def _number(payload: dict[str, object], key: str) -> float:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DurableValidationError(f"{key} 必须是数字")
    return float(value)


def _optional_role(
    payload: dict[str, object],
) -> Literal["user", "assistant", "system", "tool"] | None:
    value = payload.get("role")
    if value is None:
        return None
    if value not in ("user", "assistant", "system", "tool"):
        raise DurableValidationError(f"未知的证据角色: {value!r}")
    return value
