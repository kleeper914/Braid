"""候选、提取、提案、审批、来源与执行结果的持久化仓库。

仓库只负责 SQL 与行映射，不判断业务规则。状态流转由服务层决定，仓库在事务里
落实并返回最终状态。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import replace
from typing import cast

from braid_durable.errors import (
    DurableNotFoundError,
    DurableStateError,
    DurableStorageError,
)
from braid_durable.models import (
    CANDIDATE_STATUSES,
    PROPOSAL_STATUSES,
    ApprovalRecord,
    CandidateStatus,
    ChangeResult,
    ConsolidationProposal,
    Evidence,
    ExtractionRecord,
    MemoryCandidate,
    MemoryScope,
    ProposalStatus,
    ProposedChange,
    ProvenanceRecord,
    content_digest,
)
from braid_durable.storage import DurableDatabase

__all__ = [
    "CandidateRepository",
    "ExtractionRepository",
    "ProposalRepository",
    "ProvenanceRepository",
    "StatsRepository",
]


def _dump(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _load(value: str, *, what: str) -> object:
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise DurableStorageError(f"{what}的 JSON 已损坏: {exc}") from exc


def _load_str_list(value: str, *, what: str) -> tuple[str, ...]:
    parsed = _load(value, what=what)
    if not isinstance(parsed, list):
        raise DurableStorageError(f"{what}必须是字符串数组")
    items: list[str] = []
    for item in cast(list[object], parsed):
        if not isinstance(item, str):
            raise DurableStorageError(f"{what}必须是字符串数组")
        items.append(item)
    return tuple(items)


def _load_changes(value: str) -> tuple[ProposedChange, ...]:
    parsed = _load(value, what="提案变更")
    if not isinstance(parsed, list):
        raise DurableStorageError("提案变更必须是数组")
    try:
        return tuple(ProposedChange.from_payload(item) for item in cast(list[object], parsed))
    except ValueError as exc:
        raise DurableStorageError(f"提案变更字段不合法: {exc}") from exc


def _candidate_from_row(row: sqlite3.Row) -> MemoryCandidate:
    evidence = _load(row["evidence_json"], what="候选证据")
    if not isinstance(evidence, list):
        raise DurableStorageError("候选证据必须是数组")
    try:
        return MemoryCandidate(
            id=row["id"],
            content=row["content"],
            kind=row["kind"],
            scope=row["scope"],
            namespace=row["namespace"],
            tags=_load_str_list(row["tags_json"], what="候选标签"),
            importance=float(row["importance"]),
            confidence=float(row["confidence"]),
            source_kind=row["source_kind"],
            source_detail=row["source_detail"],
            evidence=tuple(Evidence.from_payload(item) for item in cast(list[object], evidence)),
            extraction_id=row["extraction_id"],
            status=row["status"],
            created_at=int(row["created_at"]),
            updated_at=int(row["updated_at"]),
            review_note=row["review_note"],
            rejection_reason=row["rejection_reason"],
            applied_memory_id=row["applied_memory_id"],
            proposal_id=row["proposal_id"],
        )
    except ValueError as exc:
        raise DurableStorageError(f"候选 {row['id']} 的字段不合法: {exc}") from exc


def _extraction_from_row(row: sqlite3.Row) -> ExtractionRecord:
    try:
        return ExtractionRecord(
            id=row["id"],
            conversation_id=row["conversation_id"],
            scope=row["scope"],
            namespace=row["namespace"],
            source_digest=row["source_digest"],
            extractor=row["extractor"],
            source_available=bool(row["source_available"]),
            created_at=int(row["created_at"]),
            candidate_count=int(row["candidate_count"]),
            warnings=_load_str_list(row["warnings_json"], what="提取警告"),
        )
    except ValueError as exc:
        raise DurableStorageError(f"提取记录 {row['id']} 的字段不合法: {exc}") from exc


def _proposal_from_row(row: sqlite3.Row) -> ConsolidationProposal:
    try:
        return ConsolidationProposal(
            id=row["id"],
            status=row["status"],
            scope=row["scope"],
            namespace=row["namespace"],
            candidate_ids=_load_str_list(row["candidate_ids_json"], what="提案候选"),
            target_memory_ids=_load_str_list(row["target_memory_ids_json"], what="提案目标"),
            changes=_load_changes(row["changes_json"]),
            conflict_summary=row["conflict_summary"],
            created_at=int(row["created_at"]),
            reviewed_at=None if row["reviewed_at"] is None else int(row["reviewed_at"]),
            approval_id=row["approval_id"],
            note=row["note"],
        )
    except ValueError as exc:
        raise DurableStorageError(f"提案 {row['id']} 的字段不合法: {exc}") from exc


def _provenance_from_row(row: sqlite3.Row) -> ProvenanceRecord:
    try:
        return ProvenanceRecord(
            id=row["id"],
            action=row["action"],
            source_type=row["source_type"],
            created_at=int(row["created_at"]),
            memory_id=row["memory_id"],
            candidate_id=row["candidate_id"],
            extraction_id=row["extraction_id"],
            proposal_id=row["proposal_id"],
            approval_id=row["approval_id"],
            source_id=row["source_id"],
            source_locator=row["source_locator"],
            evidence_quote=row["evidence_quote"],
            detail=row["detail"],
            source_available=bool(row["source_available"]),
            namespace=row["namespace"],
        )
    except ValueError as exc:
        raise DurableStorageError(f"来源记录 {row['id']} 的字段不合法: {exc}") from exc


def _change_result_from_row(row: sqlite3.Row) -> ChangeResult:
    try:
        return ChangeResult(
            proposal_id=row["proposal_id"],
            change_index=int(row["change_index"]),
            status=row["status"],
            memory_id=row["memory_id"],
            error=row["error"],
            applied_at=None if row["applied_at"] is None else int(row["applied_at"]),
        )
    except ValueError as exc:
        raise DurableStorageError(f"变更结果 {row['proposal_id']} 的字段不合法: {exc}") from exc


def _insert_provenance(connection: sqlite3.Connection, records: Iterable[ProvenanceRecord]) -> None:
    connection.executemany(
        """
        INSERT INTO provenance (
            id, action, source_type, created_at, memory_id, candidate_id,
            extraction_id, proposal_id, approval_id, source_id, source_locator,
            evidence_quote, detail, source_available, namespace
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                record.id,
                record.action,
                record.source_type,
                record.created_at,
                record.memory_id,
                record.candidate_id,
                record.extraction_id,
                record.proposal_id,
                record.approval_id,
                record.source_id,
                record.source_locator,
                record.evidence_quote,
                record.detail,
                int(record.source_available),
                record.namespace,
            )
            for record in records
        ],
    )


class ExtractionRepository:
    """提取记录与候选的写入。"""

    def __init__(self, database: DurableDatabase) -> None:
        self._db = database

    def find(
        self,
        *,
        conversation_id: str,
        scope: MemoryScope,
        namespace: str,
        source_digest: str,
    ) -> ExtractionRecord | None:
        with self._db.connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM extractions
                WHERE conversation_id = ? AND scope = ? AND namespace = ? AND source_digest = ?
                """,
                (conversation_id, scope, namespace, source_digest),
            ).fetchone()
        return None if row is None else _extraction_from_row(row)

    def create_with_candidates(
        self,
        extraction: ExtractionRecord,
        candidates: Sequence[MemoryCandidate],
        provenance: Sequence[ProvenanceRecord],
    ) -> tuple[ExtractionRecord, tuple[MemoryCandidate, ...], int, int]:
        """在一个事务里写入提取记录、候选与来源。

        返回最终提取记录、本次关联的候选、新建数量与复用已有候选的数量。
        """
        with self._db.connect(immediate=True) as connection:
            existing = connection.execute(
                """
                SELECT * FROM extractions
                WHERE conversation_id = ? AND scope = ? AND namespace = ? AND source_digest = ?
                """,
                (
                    extraction.conversation_id,
                    extraction.scope,
                    extraction.namespace,
                    extraction.source_digest,
                ),
            ).fetchone()
            if existing is not None:
                record = _extraction_from_row(existing)
                rows = connection.execute(
                    """
                    SELECT c.* FROM candidates c
                    JOIN extraction_candidates ec ON ec.candidate_id = c.id
                    WHERE ec.extraction_id = ?
                    ORDER BY c.created_at, c.id
                    """,
                    (record.id,),
                ).fetchall()
                return record, tuple(_candidate_from_row(row) for row in rows), 0, len(rows)

            connection.execute(
                """
                INSERT INTO extractions (
                    id, conversation_id, scope, namespace, source_digest, extractor,
                    source_available, created_at, candidate_count, warnings_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    extraction.id,
                    extraction.conversation_id,
                    extraction.scope,
                    extraction.namespace,
                    extraction.source_digest,
                    extraction.extractor,
                    int(extraction.source_available),
                    extraction.created_at,
                    0,
                    _dump(list(extraction.warnings)),
                ),
            )
            stored: list[MemoryCandidate] = []
            created = 0
            reused = 0
            for candidate in candidates:
                try:
                    connection.execute(
                        """
                        INSERT INTO candidates (
                            id, extraction_id, content, content_hash, kind, scope, namespace,
                            tags_json, importance, confidence, source_kind, source_detail,
                            evidence_json, status, created_at, updated_at, review_note,
                            rejection_reason, applied_memory_id, proposal_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            candidate.id,
                            candidate.extraction_id,
                            candidate.content,
                            candidate.content_hash,
                            candidate.kind,
                            candidate.scope,
                            candidate.namespace,
                            _dump(list(candidate.tags)),
                            candidate.importance,
                            candidate.confidence,
                            candidate.source_kind,
                            candidate.source_detail,
                            _dump([item.to_payload() for item in candidate.evidence]),
                            candidate.status,
                            candidate.created_at,
                            candidate.updated_at,
                            candidate.review_note,
                            candidate.rejection_reason,
                            candidate.applied_memory_id,
                            candidate.proposal_id,
                        ),
                    )
                except sqlite3.IntegrityError:
                    row = connection.execute(
                        """
                        SELECT * FROM candidates
                        WHERE namespace = ? AND scope = ? AND content_hash = ?
                          AND status IN ('pending', 'approved')
                        """,
                        (candidate.namespace, candidate.scope, candidate.content_hash),
                    ).fetchone()
                    if row is None:
                        raise
                    stored_candidate = _candidate_from_row(row)
                    stored.append(stored_candidate)
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO extraction_candidates
                            (extraction_id, candidate_id, reused)
                        VALUES (?, ?, 1)
                        """,
                        (extraction.id, stored_candidate.id),
                    )
                    reused += 1
                else:
                    stored.append(candidate)
                    connection.execute(
                        """
                        INSERT INTO extraction_candidates
                            (extraction_id, candidate_id, reused)
                        VALUES (?, ?, 0)
                        """,
                        (extraction.id, candidate.id),
                    )
                    created += 1
            connection.execute(
                "UPDATE extractions SET candidate_count = ? WHERE id = ?",
                (len(stored), extraction.id),
            )
            if provenance:
                _insert_provenance(connection, provenance)
            final = replace(extraction, candidate_count=len(stored))
            return final, tuple(stored), created, reused

    def get(self, extraction_id: str) -> ExtractionRecord:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM extractions WHERE id = ?", (extraction_id,)
            ).fetchone()
        if row is None:
            raise DurableNotFoundError(f"没有找到提取记录 {extraction_id!r}")
        return _extraction_from_row(row)

    def list(
        self,
        *,
        namespace: str,
        scope: MemoryScope | None = None,
        limit: int = 100,
    ) -> tuple[ExtractionRecord, ...]:
        query = "SELECT * FROM extractions WHERE namespace = ?"
        params: list[object] = [namespace]
        if scope is not None:
            query += " AND scope = ?"
            params.append(scope)
        query += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(max(0, limit))
        with self._db.connect() as connection:
            rows = connection.execute(query, params).fetchall()
        return tuple(_extraction_from_row(row) for row in rows)

    def candidates_for(self, extraction_id: str) -> tuple[MemoryCandidate, ...]:
        with self._db.connect() as connection:
            rows = connection.execute(
                """
                SELECT c.* FROM candidates c
                JOIN extraction_candidates ec ON ec.candidate_id = c.id
                WHERE ec.extraction_id = ?
                ORDER BY c.created_at, c.id
                """,
                (extraction_id,),
            ).fetchall()
        return tuple(_candidate_from_row(row) for row in rows)


class CandidateRepository:
    """候选的查询与状态更新。"""

    def __init__(self, database: DurableDatabase) -> None:
        self._db = database

    def scrub_for_memory(self, memory_id: str, namespace: str) -> None:
        """清除已永久删除记忆对应的候选正文与证据。"""
        placeholder = "[内容已删除]"
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                """
                UPDATE candidates
                SET content = ?, content_hash = ?, evidence_json = '[]',
                    review_note = '', rejection_reason = ''
                WHERE applied_memory_id = ? AND namespace = ?
                """,
                (placeholder, content_digest(placeholder), memory_id, namespace),
            )

    def get(self, candidate_id: str) -> MemoryCandidate:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM candidates WHERE id = ?", (candidate_id,)
            ).fetchone()
        if row is None:
            raise DurableNotFoundError(f"没有找到候选 {candidate_id!r}")
        return _candidate_from_row(row)

    def list(
        self,
        *,
        namespace: str,
        scope: MemoryScope | None = None,
        status: CandidateStatus | None = None,
        limit: int = 100,
    ) -> tuple[MemoryCandidate, ...]:
        query = "SELECT * FROM candidates WHERE namespace = ?"
        params: list[object] = [namespace]
        if scope is not None:
            query += " AND scope = ?"
            params.append(scope)
        if status is not None:
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(max(0, limit))
        with self._db.connect() as connection:
            rows = connection.execute(query, params).fetchall()
        return tuple(_candidate_from_row(row) for row in rows)

    def by_ids(self, candidate_ids: Sequence[str]) -> tuple[MemoryCandidate, ...]:
        if not candidate_ids:
            return ()
        placeholders = ",".join("?" for _ in candidate_ids)
        with self._db.connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM candidates WHERE id IN ({placeholders})",
                list(candidate_ids),
            ).fetchall()
        found = {row["id"]: _candidate_from_row(row) for row in rows}
        missing = [candidate_id for candidate_id in candidate_ids if candidate_id not in found]
        if missing:
            raise DurableNotFoundError(f"没有找到候选：{', '.join(missing)}")
        return tuple(found[candidate_id] for candidate_id in candidate_ids)

    def update(
        self,
        candidate_id: str,
        *,
        status: CandidateStatus | None = None,
        expected_statuses: Sequence[CandidateStatus] | None = None,
        updated_at: int | None = None,
        review_note: str | None = None,
        rejection_reason: str | None = None,
        applied_memory_id: str | None = None,
        proposal_id: str | None = None,
        provenance: Sequence[ProvenanceRecord] = (),
    ) -> MemoryCandidate:
        assignments: list[str] = []
        params: list[object] = []
        if status is not None:
            assignments.append("status = ?")
            params.append(status)
        if updated_at is not None:
            assignments.append("updated_at = ?")
            params.append(updated_at)
        if review_note is not None:
            assignments.append("review_note = ?")
            params.append(review_note)
        if rejection_reason is not None:
            assignments.append("rejection_reason = ?")
            params.append(rejection_reason)
        if applied_memory_id is not None:
            assignments.append("applied_memory_id = ?")
            params.append(applied_memory_id)
        if proposal_id is not None:
            assignments.append("proposal_id = ?")
            params.append(proposal_id)
        if not assignments and not provenance:
            return self.get(candidate_id)
        condition = ""
        condition_params: list[object] = []
        if expected_statuses:
            placeholders = ",".join("?" for _ in expected_statuses)
            condition = f" AND status IN ({placeholders})"
            condition_params.extend(expected_statuses)
        params.append(candidate_id)
        params.extend(condition_params)
        with self._db.connect(immediate=True) as connection:
            if assignments:
                cursor = connection.execute(
                    f"UPDATE candidates SET {', '.join(assignments)} WHERE id = ?{condition}",
                    params,
                )
                if cursor.rowcount == 0:
                    row = connection.execute(
                        "SELECT status, proposal_id FROM candidates WHERE id = ?",
                        (candidate_id,),
                    ).fetchone()
                    if row is None:
                        raise DurableNotFoundError(f"没有找到候选 {candidate_id!r}")
                    owner = row["proposal_id"] or "无"
                    raise DurableStateError(
                        f"候选 {candidate_id} 的状态是 {row['status']}，"
                        f"所属提案是 {owner}，不能执行这次更新"
                    )
            if provenance:
                _insert_provenance(connection, provenance)
        return self.get(candidate_id)

    def clear_proposal(self, candidate_id: str, *, proposal_id: str, updated_at: int) -> bool:
        """仅当候选仍属于该提案时解除关联。

        返回是否发生修改。候选已被另一个提案占用时保持现状，避免把新提案的关联
        误清除。
        """
        with self._db.connect(immediate=True) as connection:
            cursor = connection.execute(
                """
                UPDATE candidates SET proposal_id = NULL, updated_at = ?
                WHERE id = ? AND proposal_id = ?
                """,
                (updated_at, candidate_id, proposal_id),
            )
            if cursor.rowcount > 0:
                return True
            row = connection.execute(
                "SELECT id FROM candidates WHERE id = ?", (candidate_id,)
            ).fetchone()
        if row is None:
            raise DurableNotFoundError(f"没有找到候选 {candidate_id!r}")
        return False

    def counts(self, *, namespace: str) -> tuple[tuple[CandidateStatus, int], ...]:
        with self._db.connect() as connection:
            rows = connection.execute(
                """
                SELECT status, COUNT(*) AS total FROM candidates
                WHERE namespace = ? GROUP BY status
                """,
                (namespace,),
            ).fetchall()
        counts = {row["status"]: int(row["total"]) for row in rows}
        return tuple((status, counts.get(status, 0)) for status in CANDIDATE_STATUSES)


class ProposalRepository:
    """提案、审批与逐项执行结果。"""

    def __init__(self, database: DurableDatabase) -> None:
        self._db = database

    def scrub_for_memory(self, memory_id: str, namespace: str) -> None:
        """清除提案快照中属于已永久删除记忆的正文。"""
        with self._db.connect() as connection:
            rows = connection.execute(
                "SELECT id, changes_json FROM proposals WHERE namespace = ?",
                (namespace,),
            ).fetchall()
            result_rows = connection.execute(
                """
                SELECT proposal_id, change_index FROM change_results
                WHERE memory_id = ?
                """,
                (memory_id,),
            ).fetchall()
        produced: dict[str, set[int]] = {}
        for row in result_rows:
            produced.setdefault(row["proposal_id"], set()).add(int(row["change_index"]))
        updates: list[tuple[str, str, str]] = []
        for row in rows:
            try:
                changes = json.loads(row["changes_json"])
            except json.JSONDecodeError as exc:
                raise DurableStorageError(f"提案 {row['id']} 的变更 JSON 已损坏: {exc}") from exc
            if not isinstance(changes, list):
                raise DurableStorageError(f"提案 {row['id']} 的变更必须是数组")
            indices = produced.get(row["id"], set())
            changed = False
            for item in cast("list[object]", changes):
                if not isinstance(item, dict):
                    raise DurableStorageError(f"提案 {row['id']} 的变更项必须是对象")
                change = cast("dict[str, object]", item)
                index = change.get("index")
                target = change.get("target_memory_id")
                if target != memory_id and index not in indices:
                    continue
                for key in ("before", "after"):
                    snapshot = change.get(key)
                    if isinstance(snapshot, dict):
                        cast("dict[str, object]", snapshot)["content"] = "[内容已删除]"
                change["evidence"] = []
                change["diff"] = []
                changed = True
            if changed:
                updates.append(
                    (
                        json.dumps(changes, ensure_ascii=False, sort_keys=True),
                        row["id"],
                        "[内容已删除]",
                    )
                )
        if not updates:
            return
        with self._db.connect(immediate=True) as connection:
            connection.executemany(
                "UPDATE proposals SET changes_json = ?, conflict_summary = ? WHERE id = ?",
                [(changes, summary, proposal_id) for changes, proposal_id, summary in updates],
            )

    def create(
        self,
        proposal: ConsolidationProposal,
        provenance: Sequence[ProvenanceRecord],
    ) -> None:
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO proposals (
                    id, status, scope, namespace, candidate_ids_json, target_memory_ids_json,
                    changes_json, conflict_summary, created_at, reviewed_at, approval_id, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    proposal.id,
                    proposal.status,
                    proposal.scope,
                    proposal.namespace,
                    _dump(list(proposal.candidate_ids)),
                    _dump(list(proposal.target_memory_ids)),
                    _dump([change.to_payload() for change in proposal.changes]),
                    proposal.conflict_summary,
                    proposal.created_at,
                    proposal.reviewed_at,
                    proposal.approval_id,
                    proposal.note,
                ),
            )
            connection.executemany(
                "INSERT INTO proposal_candidates (proposal_id, candidate_id) VALUES (?, ?)",
                [(proposal.id, candidate_id) for candidate_id in proposal.candidate_ids],
            )
            connection.executemany(
                "INSERT INTO proposal_targets (proposal_id, memory_id) VALUES (?, ?)",
                [(proposal.id, memory_id) for memory_id in proposal.target_memory_ids],
            )
            for candidate_id in proposal.candidate_ids:
                cursor = connection.execute(
                    """
                    UPDATE candidates
                    SET proposal_id = ?, updated_at = ?
                    WHERE id = ? AND proposal_id IS NULL
                      AND status IN ('pending', 'approved')
                    """,
                    (proposal.id, proposal.created_at, candidate_id),
                )
                if cursor.rowcount == 0:
                    row = connection.execute(
                        "SELECT status, proposal_id FROM candidates WHERE id = ?",
                        (candidate_id,),
                    ).fetchone()
                    if row is None:
                        raise DurableNotFoundError(f"没有找到候选 {candidate_id!r}")
                    raise DurableStateError(f"候选 {candidate_id} 已经被其他提案占用，不能重复整合")
            if provenance:
                _insert_provenance(connection, provenance)

    def get(self, proposal_id: str) -> ConsolidationProposal:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM proposals WHERE id = ?", (proposal_id,)
            ).fetchone()
        if row is None:
            raise DurableNotFoundError(f"没有找到提案 {proposal_id!r}")
        return _proposal_from_row(row)

    def list(
        self,
        *,
        namespace: str,
        scope: MemoryScope | None = None,
        status: ProposalStatus | None = None,
        limit: int = 100,
    ) -> tuple[ConsolidationProposal, ...]:
        query = "SELECT * FROM proposals WHERE namespace = ?"
        params: list[object] = [namespace]
        if scope is not None:
            query += " AND scope = ?"
            params.append(scope)
        if status is not None:
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(max(0, limit))
        with self._db.connect() as connection:
            rows = connection.execute(query, params).fetchall()
        return tuple(_proposal_from_row(row) for row in rows)

    def pending_for_candidate(self, candidate_id: str) -> ConsolidationProposal | None:
        with self._db.connect() as connection:
            row = connection.execute(
                """
                SELECT p.* FROM proposals p
                JOIN proposal_candidates pc ON pc.proposal_id = p.id
                WHERE pc.candidate_id = ? AND p.status IN ('pending', 'approved')
                ORDER BY p.created_at DESC LIMIT 1
                """,
                (candidate_id,),
            ).fetchone()
        return None if row is None else _proposal_from_row(row)

    def record_approval(
        self,
        approval: ApprovalRecord,
        provenance: Sequence[ProvenanceRecord],
    ) -> None:
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO approvals (id, proposal_id, decision, reviewer, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    approval.id,
                    approval.proposal_id,
                    approval.decision,
                    approval.reviewer,
                    approval.note,
                    approval.created_at,
                ),
            )
            connection.execute(
                """
                UPDATE proposals
                SET status = ?, reviewed_at = ?, approval_id = ?, note = ?
                WHERE id = ? AND status = 'pending'
                """,
                (
                    approval.decision,
                    approval.created_at,
                    approval.id,
                    approval.note,
                    approval.proposal_id,
                ),
            )
            row = connection.execute(
                "SELECT status FROM proposals WHERE id = ?", (approval.proposal_id,)
            ).fetchone()
            if row is None:
                raise DurableNotFoundError(f"没有找到提案 {approval.proposal_id!r}")
            if row["status"] != approval.decision:
                raise DurableStateError(
                    f"提案 {approval.proposal_id} 的状态是 {row['status']}，不能重复审批"
                )
            if provenance:
                _insert_provenance(connection, provenance)

    def approval_for(self, proposal_id: str) -> ApprovalRecord | None:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM approvals WHERE proposal_id = ?", (proposal_id,)
            ).fetchone()
        if row is None:
            return None
        return ApprovalRecord(
            id=row["id"],
            proposal_id=row["proposal_id"],
            decision=row["decision"],
            reviewer=row["reviewer"],
            note=row["note"],
            created_at=int(row["created_at"]),
        )

    def set_status(
        self,
        proposal_id: str,
        status: ProposalStatus,
        *,
        reviewed_at: int | None = None,
    ) -> None:
        with self._db.connect(immediate=True) as connection:
            if reviewed_at is None:
                cursor = connection.execute(
                    "UPDATE proposals SET status = ? WHERE id = ?", (status, proposal_id)
                )
            else:
                cursor = connection.execute(
                    "UPDATE proposals SET status = ?, reviewed_at = ? WHERE id = ?",
                    (status, reviewed_at, proposal_id),
                )
            if cursor.rowcount == 0:
                raise DurableNotFoundError(f"没有找到提案 {proposal_id!r}")

    def record_change_result(
        self,
        result: ChangeResult,
        provenance: Sequence[ProvenanceRecord],
    ) -> None:
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO change_results (
                    proposal_id, change_index, status, memory_id, error, applied_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(proposal_id, change_index) DO UPDATE SET
                    status = excluded.status,
                    memory_id = excluded.memory_id,
                    error = excluded.error,
                    applied_at = excluded.applied_at
                """,
                (
                    result.proposal_id,
                    result.change_index,
                    result.status,
                    result.memory_id,
                    result.error,
                    result.applied_at,
                ),
            )
            if provenance:
                _insert_provenance(connection, provenance)

    def results(self, proposal_id: str) -> tuple[ChangeResult, ...]:
        with self._db.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM change_results WHERE proposal_id = ? ORDER BY change_index",
                (proposal_id,),
            ).fetchall()
        return tuple(_change_result_from_row(row) for row in rows)

    def proposals_for_memory(self, memory_id: str) -> tuple[ConsolidationProposal, ...]:
        with self._db.connect() as connection:
            rows = connection.execute(
                """
                SELECT p.* FROM proposals p
                JOIN proposal_targets pt ON pt.proposal_id = p.id
                WHERE pt.memory_id = ?
                ORDER BY p.created_at, p.id
                """,
                (memory_id,),
            ).fetchall()
        return tuple(_proposal_from_row(row) for row in rows)

    def conflicts(
        self, *, namespace: str, scope: MemoryScope | None = None
    ) -> tuple[ConsolidationProposal, ...]:
        proposals = self.list(namespace=namespace, scope=scope, status="pending", limit=500)
        return tuple(proposal for proposal in proposals if proposal.has_conflicts)

    def counts(self, *, namespace: str) -> tuple[tuple[ProposalStatus, int], ...]:
        with self._db.connect() as connection:
            rows = connection.execute(
                """
                SELECT status, COUNT(*) AS total FROM proposals
                WHERE namespace = ? GROUP BY status
                """,
                (namespace,),
            ).fetchall()
        counts = {row["status"]: int(row["total"]) for row in rows}
        return tuple((status, counts.get(status, 0)) for status in PROPOSAL_STATUSES)


class ProvenanceRepository:
    """来源记录查询。"""

    def __init__(self, database: DurableDatabase) -> None:
        self._db = database

    def insert(self, record: ProvenanceRecord) -> None:
        with self._db.connect(immediate=True) as connection:
            _insert_provenance(connection, (record,))

    def scrub_memory(self, memory_id: str, namespace: str) -> None:
        """清除已永久删除记忆的来源证据与关联候选证据。"""
        with self._db.connect(immediate=True) as connection:
            candidate_rows = connection.execute(
                """
                SELECT id FROM candidates
                WHERE applied_memory_id = ? AND namespace = ?
                """,
                (memory_id, namespace),
            ).fetchall()
            candidate_ids = [row["id"] for row in candidate_rows]
            connection.execute(
                """
                UPDATE provenance
                SET evidence_quote = '', detail = '[内容已删除]'
                WHERE memory_id = ? AND namespace = ?
                """,
                (memory_id, namespace),
            )
            if candidate_ids:
                placeholders = ", ".join("?" for _ in candidate_ids)
                connection.execute(
                    f"""
                    UPDATE provenance
                    SET evidence_quote = '', detail = '[内容已删除]'
                    WHERE namespace = ? AND candidate_id IN ({placeholders})
                    """,
                    (namespace, *candidate_ids),
                )

    def for_memory(
        self, memory_id: str, *, namespace: str | None = None
    ) -> tuple[ProvenanceRecord, ...]:
        query = "SELECT * FROM provenance WHERE memory_id = ?"
        params: list[object] = [memory_id]
        if namespace is not None:
            query += " AND namespace = ?"
            params.append(namespace)
        query += " ORDER BY created_at, id"
        with self._db.connect() as connection:
            rows = connection.execute(query, params).fetchall()
        return tuple(_provenance_from_row(row) for row in rows)

    def for_candidate(
        self, candidate_id: str, *, namespace: str | None = None
    ) -> tuple[ProvenanceRecord, ...]:
        query = "SELECT * FROM provenance WHERE candidate_id = ?"
        params: list[object] = [candidate_id]
        if namespace is not None:
            query += " AND namespace = ?"
            params.append(namespace)
        query += " ORDER BY created_at, id"
        with self._db.connect() as connection:
            rows = connection.execute(query, params).fetchall()
        return tuple(_provenance_from_row(row) for row in rows)

    def count(self, *, namespace: str | None = None) -> int:
        query = "SELECT COUNT(*) AS total FROM provenance"
        params: list[object] = []
        if namespace is not None:
            query += " WHERE namespace = ?"
            params.append(namespace)
        with self._db.connect() as connection:
            row = connection.execute(query, params).fetchone()
        return 0 if row is None else int(row["total"])


class StatsRepository:
    """Durable 状态计数。"""

    def __init__(self, database: DurableDatabase) -> None:
        self._db = database

    def extractions(self, *, namespace: str) -> int:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS total FROM extractions WHERE namespace = ?",
                (namespace,),
            ).fetchone()
        return 0 if row is None else int(row["total"])
