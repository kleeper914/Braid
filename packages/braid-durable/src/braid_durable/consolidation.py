"""把候选与正式记忆比较，生成结构化变更提案。

规则保守：文本相似只用来寻找相关记忆，不能单独决定合并。精确覆盖产生无操作，
明确的更新或取代标记产生修改，否定或数值冲突产生冲突提案，其余高重叠内容按
新增、更新或合成分别处理。冲突永远不会被自动写入。
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from braid_durable.clock import Clock
from braid_durable.errors import DurableStateError, DurableValidationError
from braid_durable.models import (
    MAX_CONTENT_CHARS,
    MAX_DIFF_LINES,
    ConflictInfo,
    ConsolidationOutcome,
    ConsolidationProposal,
    MemoryCandidate,
    MemoryRecord,
    MemoryScope,
    MemorySnapshot,
    ProposedChange,
    ProvenanceRecord,
    new_id,
)
from braid_durable.protocol import MemoryRepository
from braid_durable.repositories import (
    CandidateRepository,
    ProposalRepository,
    ProvenanceRepository,
)

__all__ = ["ConsolidationService", "Consolidator"]

_ENGLISH_WORDS = re.compile(r"[a-z0-9_]+")
_CHINESE_RUNS = re.compile(r"[\u4e00-\u9fff]+")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_ENGLISH_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "with",
    }
)
_CHINESE_STOP_CHARS = frozenset("的了是在和与就也都而及或被把对于中上下来去个这那")
_NEGATION_PHRASES = (
    "不要",
    "不能",
    "不会",
    "不再",
    "不允许",
    "禁止",
    "避免",
    "取消",
    "无需",
    "not",
    "never",
    "avoid",
    "without",
    "no longer",
)
_SUPERSEDE_PHRASES = (
    "改为",
    "改成",
    "改用",
    "换成",
    "取代",
    "替代",
    "不再",
    "instead",
    "replace",
    "switch to",
    "supersede",
    "deprecated",
    "no longer",
)


@dataclass(slots=True, frozen=True)
class _Match:
    jaccard: float
    coverage: float
    memory: MemoryRecord


class Consolidator:
    """按固定阈值把候选映射成变更。"""

    def __init__(
        self,
        repository: MemoryRepository,
        *,
        related_threshold: float = 0.35,
        update_threshold: float = 0.45,
        merge_threshold: float = 0.65,
    ) -> None:
        self._repository = repository
        self._related_threshold = related_threshold
        self._update_threshold = update_threshold
        self._merge_threshold = merge_threshold

    async def consolidate(
        self,
        candidates: Sequence[MemoryCandidate],
        *,
        scope: MemoryScope,
    ) -> tuple[ProposedChange, ...]:
        memories = await self._repository.list_memories(scope)
        claimed: set[str] = set()
        changes: list[ProposedChange] = []
        for index, candidate in enumerate(candidates):
            change = _classify(
                candidate,
                memories=memories,
                claimed=claimed,
                index=index,
                related_threshold=self._related_threshold,
                update_threshold=self._update_threshold,
                merge_threshold=self._merge_threshold,
            )
            if change.target_memory_id is not None and change.operation in (
                "update",
                "merge",
                "supersede",
            ):
                claimed.add(change.target_memory_id)
            changes.append(change)
        return tuple(changes)


class ConsolidationService:
    """选择候选、生成提案并持久化。"""

    def __init__(
        self,
        *,
        candidates: CandidateRepository,
        proposals: ProposalRepository,
        provenance: ProvenanceRepository,
        repository: MemoryRepository,
        clock: Clock,
    ) -> None:
        self._candidates = candidates
        self._proposals = proposals
        self._provenance = provenance
        self._consolidator = Consolidator(repository)
        self._clock = clock

    async def run(
        self,
        *,
        namespace: str,
        scope: MemoryScope,
        candidate_ids: Sequence[str] | None = None,
    ) -> ConsolidationOutcome:
        warnings: list[str] = []
        if candidate_ids:
            if len(set(candidate_ids)) != len(candidate_ids):
                raise DurableValidationError("候选 id 不能重复")
            selected = list(self._candidates.by_ids(candidate_ids))
            for candidate in selected:
                if candidate.namespace != namespace or candidate.scope != scope:
                    raise DurableValidationError(
                        f"候选 {candidate.id} 不属于当前项目的 {scope} 范围"
                    )
                if candidate.status not in ("pending", "approved"):
                    raise DurableStateError(
                        f"候选 {candidate.id} 的状态是 {candidate.status}，不能整合"
                    )
        else:
            selected = [
                *self._candidates.list(
                    namespace=namespace, scope=scope, status="pending", limit=100
                ),
                *self._candidates.list(
                    namespace=namespace, scope=scope, status="approved", limit=100
                ),
            ]
            selected.sort(key=lambda item: (item.created_at, item.id))
        if not selected:
            raise DurableStateError(f"{scope} 范围没有待整合的候选")

        ready: list[MemoryCandidate] = []
        for candidate in selected:
            if candidate.proposal_id is None:
                ready.append(candidate)
                continue
            proposal = self._proposals.get(candidate.proposal_id)
            if proposal.status in ("pending", "approved"):
                warnings.append(f"候选 {candidate.id} 已在提案 {proposal.id} 中，本次跳过")
                continue
            if proposal.status == "rejected":
                self._candidates.clear_proposal(
                    candidate.id,
                    proposal_id=proposal.id,
                    updated_at=self._clock.now_ms(),
                )
                ready.append(candidate)
                continue
            warnings.append(f"候选 {candidate.id} 已在 {proposal.status} 提案中，本次跳过")
        if not ready:
            raise DurableStateError("没有可以整合的候选；已在提案中的候选需要先处理")

        changes = await self._consolidator.consolidate(ready, scope=scope)
        now = self._clock.now_ms()
        proposal_id = new_id("prop")
        conflict_lines = [
            change.conflict.description for change in changes if change.conflict is not None
        ]
        proposal = ConsolidationProposal(
            id=proposal_id,
            status="pending",
            scope=scope,
            namespace=namespace,
            candidate_ids=tuple(candidate.id for candidate in ready),
            target_memory_ids=tuple(
                dict.fromkeys(
                    change.target_memory_id
                    for change in changes
                    if change.target_memory_id is not None
                )
            ),
            changes=changes,
            conflict_summary="；".join(conflict_lines)[:1_000],
            created_at=now,
        )
        provenance: list[ProvenanceRecord] = []
        for candidate, change in zip(ready, changes, strict=True):
            source = self._provenance.for_candidate(candidate.id)
            first = next((record for record in source if record.action == "extracted"), None)
            provenance.append(
                ProvenanceRecord(
                    id=new_id("prov"),
                    action="proposed",
                    source_type="conversation" if first is not None else "system",
                    created_at=now,
                    candidate_id=candidate.id,
                    extraction_id=candidate.extraction_id,
                    proposal_id=proposal.id,
                    source_id=None if first is None else first.source_id,
                    source_locator=None if first is None else first.source_locator,
                    evidence_quote="" if first is None else first.evidence_quote,
                    detail=f"operation={change.operation}",
                    source_available=False if first is None else first.source_available,
                    namespace=candidate.namespace,
                )
            )
        self._proposals.create(proposal, provenance)
        return ConsolidationOutcome(proposal=proposal, created=True, warnings=tuple(warnings))


def _classify(
    candidate: MemoryCandidate,
    *,
    memories: Sequence[MemoryRecord],
    claimed: set[str],
    index: int,
    related_threshold: float,
    update_threshold: float,
    merge_threshold: float,
) -> ProposedChange:
    candidate_tokens = _tokens(candidate.content)
    matches: list[_Match] = []
    for memory in memories:
        memory_tokens = _tokens(memory.content)
        jaccard = _jaccard(candidate_tokens, memory_tokens)
        if jaccard >= related_threshold:
            matches.append(
                _Match(
                    jaccard=jaccard,
                    coverage=_coverage(candidate_tokens, memory_tokens),
                    memory=memory,
                )
            )
    matches.sort(key=lambda item: (-item.jaccard, item.memory.id))
    if not matches:
        return _add_change(candidate, index, related=None)

    top = matches[0]
    exact = [
        item for item in matches if _normalize(candidate.content) == _normalize(item.memory.content)
    ]
    if exact:
        return _noop_change(candidate, exact[0].memory, index, "正式记忆与候选内容完全相同")
    covered = [
        item
        for item in matches
        if item.coverage >= 0.9 and candidate_tokens <= _tokens(item.memory.content)
    ]
    if covered:
        return _noop_change(
            candidate,
            covered[0].memory,
            index,
            "正式记忆已经完整覆盖候选内容",
        )

    if _has_supersede_marker(candidate.content) and top.jaccard >= related_threshold:
        if top.memory.id in claimed:
            return _batch_conflict(candidate, matches, index)
        return _update_like_change(candidate, top.memory, index, "supersede")

    conflict = _detect_conflict(candidate, top, matches)
    if conflict is not None:
        return _conflict_change(candidate, top.memory, index, conflict)

    if (
        top.jaccard >= merge_threshold
        and top.memory.kind == candidate.kind
        and _has_unique_tokens(candidate_tokens, _tokens(top.memory.content))
    ):
        if top.memory.id in claimed:
            return _batch_conflict(candidate, matches, index)
        merged = _merge_content(top.memory.content, candidate.content)
        if merged is None:
            return _conflict_change(
                candidate,
                top.memory,
                index,
                ConflictInfo(
                    kind="ambiguous",
                    description="合并后的内容超过单条记忆上限，需要人工处理",
                    memory_ids=(top.memory.id,),
                ),
            )
        return _merge_change(candidate, top.memory, index, merged)

    if top.jaccard >= update_threshold and top.memory.kind == candidate.kind:
        if top.memory.id in claimed:
            return _batch_conflict(candidate, matches, index)
        return _update_like_change(candidate, top.memory, index, "update")

    return _add_change(candidate, index, related=top)


def _detect_conflict(
    candidate: MemoryCandidate, top: _Match, matches: Sequence[_Match]
) -> ConflictInfo | None:
    if top.jaccard >= 0.5 and top.memory.kind != candidate.kind:
        return ConflictInfo(
            kind="kind",
            description=(
                f"候选与记忆 {top.memory.id} 内容相近但类别不同"
                f"（{candidate.kind} / {top.memory.kind}），需要人工判断"
            ),
            memory_ids=(top.memory.id,),
        )
    if _polarity_conflict(candidate.content, top.memory.content):
        return ConflictInfo(
            kind="polarity",
            description=f"候选与记忆 {top.memory.id} 在否定语义上相反",
            memory_ids=tuple(item.memory.id for item in matches if item.jaccard >= 0.5),
        )
    candidate_numbers = _numbers(candidate.content)
    memory_numbers = _numbers(top.memory.content)
    if candidate_numbers and memory_numbers and candidate_numbers != memory_numbers:
        return ConflictInfo(
            kind="numeric",
            description=(
                f"候选与记忆 {top.memory.id} 的数值或日期不同："
                f"{sorted(candidate_numbers)} / {sorted(memory_numbers)}"
            ),
            memory_ids=(top.memory.id,),
        )
    return None


def _add_change(
    candidate: MemoryCandidate, index: int, *, related: _Match | None
) -> ProposedChange:
    after = MemorySnapshot(
        content=candidate.content,
        kind=candidate.kind,
        tags=candidate.tags,
        importance=candidate.importance,
        confidence=candidate.confidence,
    )
    reason = "没有找到需要合并的正式记忆"
    if related is not None:
        reason = (
            f"与记忆 {related.memory.id} 相关（相似度 {related.jaccard:.2f}），"
            "但差异足够大，建议新增"
        )
    diff = (
        "操作: add",
        f"候选: {candidate.id}",
        *(f"+ {line}" for line in candidate.content.splitlines()),
    )
    return ProposedChange(
        index=index,
        operation="add",
        candidate_id=candidate.id,
        target_memory_id=None,
        before=None,
        after=after,
        reason=reason,
        evidence=candidate.evidence,
        confidence=candidate.confidence,
        expected_updated_at=None,
        conflict=None,
        diff=diff,
    )


def _noop_change(
    candidate: MemoryCandidate, memory: MemoryRecord, index: int, reason: str
) -> ProposedChange:
    before = memory.snapshot()
    after = MemorySnapshot(
        content=before.content,
        kind=before.kind,
        tags=before.tags,
        importance=before.importance,
        confidence=before.confidence,
    )
    return ProposedChange(
        index=index,
        operation="noop",
        candidate_id=candidate.id,
        target_memory_id=memory.id,
        before=before,
        after=after,
        reason=reason,
        evidence=candidate.evidence,
        confidence=candidate.confidence,
        expected_updated_at=None,
        conflict=None,
        diff=("操作: noop", f"目标: {memory.id}", reason),
    )


def _update_like_change(
    candidate: MemoryCandidate,
    memory: MemoryRecord,
    index: int,
    operation: Literal["update", "supersede"],
) -> ProposedChange:
    before = memory.snapshot()
    after = MemorySnapshot(
        content=candidate.content,
        kind=candidate.kind,
        tags=_union_tags(memory.tags, candidate.tags),
        importance=max(memory.importance, candidate.importance),
        confidence=candidate.confidence,
    )
    reason = (
        "候选包含明确的取代标记，建议用新内容替换旧记忆"
        if operation == "supersede"
        else f"候选与记忆 {memory.id} 属于同一主题，建议更新内容"
    )
    diff = _build_diff(before, after, operation=operation, target=memory.id)
    return ProposedChange(
        index=index,
        operation="supersede" if operation == "supersede" else "update",
        candidate_id=candidate.id,
        target_memory_id=memory.id,
        before=before,
        after=after,
        reason=reason,
        evidence=candidate.evidence,
        confidence=candidate.confidence,
        expected_updated_at=memory.updated_at,
        conflict=None,
        diff=diff,
    )


def _merge_change(
    candidate: MemoryCandidate,
    memory: MemoryRecord,
    index: int,
    merged: str,
) -> ProposedChange:
    before = memory.snapshot()
    after = MemorySnapshot(
        content=merged,
        kind=memory.kind,
        tags=_union_tags(memory.tags, candidate.tags),
        importance=max(memory.importance, candidate.importance),
        confidence=max(memory.confidence, candidate.confidence),
    )
    return ProposedChange(
        index=index,
        operation="merge",
        candidate_id=candidate.id,
        target_memory_id=memory.id,
        before=before,
        after=after,
        reason=f"候选与记忆 {memory.id} 高度重叠且各有补充信息，建议合并",
        evidence=candidate.evidence,
        confidence=candidate.confidence,
        expected_updated_at=memory.updated_at,
        conflict=None,
        diff=_build_diff(before, after, operation="merge", target=memory.id),
    )


def _conflict_change(
    candidate: MemoryCandidate,
    memory: MemoryRecord,
    index: int,
    conflict: ConflictInfo,
) -> ProposedChange:
    before = memory.snapshot()
    after = MemorySnapshot(
        content=candidate.content,
        kind=candidate.kind,
        tags=_union_tags(memory.tags, candidate.tags),
        importance=max(memory.importance, candidate.importance),
        confidence=candidate.confidence,
    )
    return ProposedChange(
        index=index,
        operation="conflict",
        candidate_id=candidate.id,
        target_memory_id=memory.id,
        before=before,
        after=after,
        reason=conflict.description,
        evidence=candidate.evidence,
        confidence=candidate.confidence,
        expected_updated_at=memory.updated_at,
        conflict=conflict,
        diff=_build_diff(before, after, operation="conflict", target=memory.id),
    )


def _batch_conflict(
    candidate: MemoryCandidate, matches: Sequence[_Match], index: int
) -> ProposedChange:
    top = matches[0].memory
    return _conflict_change(
        candidate,
        top,
        index,
        ConflictInfo(
            kind="batch",
            description="同一批次中多条候选指向同一条正式记忆，需要人工拆分",
            memory_ids=tuple(item.memory.id for item in matches[:3]),
        ),
    )


def _build_diff(
    before: MemorySnapshot,
    after: MemorySnapshot,
    *,
    operation: str,
    target: str,
) -> tuple[str, ...]:
    lines = [f"操作: {operation}", f"目标: {target}"]
    if before.kind != after.kind:
        lines.append(f"类别: {before.kind} -> {after.kind}")
    if before.tags != after.tags:
        lines.append(f"标签: {','.join(before.tags) or '无'} -> {','.join(after.tags) or '无'}")
    if before.importance != after.importance:
        lines.append(f"重要性: {before.importance:.2f} -> {after.importance:.2f}")
    if before.confidence != after.confidence:
        lines.append(f"置信度: {before.confidence:.2f} -> {after.confidence:.2f}")
    content_diff = list(
        difflib.unified_diff(
            before.content.splitlines(),
            after.content.splitlines(),
            fromfile=f"a/{target}",
            tofile=f"b/{target}",
            lineterm="",
        )
    )
    lines.extend(content_diff or ["内容未变化"])
    if len(lines) > MAX_DIFF_LINES:
        return (*lines[: MAX_DIFF_LINES - 1], "（Diff 已截断）")
    return tuple(lines)


def _tokens(text: str) -> set[str]:
    lowered = text.casefold()
    tokens = {word for word in _ENGLISH_WORDS.findall(lowered) if word not in _ENGLISH_STOPWORDS}
    for run in _CHINESE_RUNS.findall(lowered):
        if len(run) == 1:
            if run not in _CHINESE_STOP_CHARS:
                tokens.add(run)
            continue
        for index in range(len(run) - 1):
            bigram = run[index : index + 2]
            if not all(character in _CHINESE_STOP_CHARS for character in bigram):
                tokens.add(bigram)
    return tokens


def _jaccard(left: set[str], right: set[str]) -> float:
    if not left and not right:
        return 1.0
    union = left | right
    if not union:
        return 1.0
    return len(left & right) / len(union)


def _coverage(candidate: set[str], memory: set[str]) -> float:
    if not candidate:
        return 0.0
    return len(candidate & memory) / len(candidate)


def _has_unique_tokens(left: set[str], right: set[str]) -> bool:
    return bool(left - right) and bool(right - left)


def _normalize(text: str) -> str:
    return " ".join(text.split()).casefold()


def _polarity_conflict(left: str, right: str) -> bool:
    return _has_negation(left) != _has_negation(right)


def _has_negation(text: str) -> bool:
    lowered = text.casefold()
    return any(phrase in lowered for phrase in _NEGATION_PHRASES)


def _has_supersede_marker(text: str) -> bool:
    lowered = text.casefold()
    return any(phrase in lowered for phrase in _SUPERSEDE_PHRASES)


def _numbers(text: str) -> set[str]:
    return set(_NUMBER.findall(text))


def _union_tags(left: tuple[str, ...], right: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(dict.fromkeys((*left, *right)))


def _merge_content(existing: str, candidate: str) -> str | None:
    normalized_existing = _normalize(existing)
    normalized_candidate = _normalize(candidate)
    if normalized_existing in normalized_candidate:
        merged = candidate
    elif normalized_candidate in normalized_existing:
        merged = existing
    else:
        seen: set[str] = set()
        lines: list[str] = []
        for line in (*existing.splitlines(), *candidate.splitlines()):
            stripped = line.strip()
            key = _normalize(stripped)
            if not stripped or key in seen:
                continue
            seen.add(key)
            lines.append(stripped)
        merged = "\n".join(lines)
    if len(merged) > MAX_CONTENT_CHARS:
        return None
    return merged
