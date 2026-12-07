"""自动化、共享、贡献、审计与 Curator 的 SQLite 仓库。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from typing import cast

from braid_durable.errors import (
    DurableNotFoundError,
    DurableStateError,
    DurableStorageError,
)
from braid_durable.governance import (
    AUTOMATION_JOB_KINDS,
    AUTOMATION_JOB_STATUSES,
    CURATOR_CATEGORIES,
    AgentKind,
    AuditEvent,
    AutomationEvent,
    AutomationJob,
    AutomationJobKind,
    AutomationJobStatus,
    AutomationMetrics,
    AutomationPolicy,
    ContributionRecord,
    ContributionStatus,
    CuratorFinding,
    CuratorMode,
    CuratorReport,
    MemoryGrant,
    MemoryPermission,
    QualityMetrics,
)
from braid_durable.models import MemoryScope
from braid_durable.storage import DurableDatabase

__all__ = [
    "AuditRepository",
    "AutomationEventRepository",
    "AutomationJobRepository",
    "ContributionRepository",
    "CuratorRepository",
    "GrantRepository",
    "PolicyRepository",
    "RetrievalUsageRepository",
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


def _grant_from_row(row: sqlite3.Row) -> MemoryGrant:
    try:
        return MemoryGrant(
            id=row["id"],
            grantee_id=row["grantee_id"],
            grantee_kind=row["grantee_kind"],
            owner_id=row["owner_id"],
            scope=row["scope"],
            namespace=row["namespace"],
            permissions=cast(
                "tuple[MemoryPermission, ...]",
                _load_str_list(row["permissions_json"], what="授权权限"),
            ),
            memory_ids=_load_str_list(row["memory_ids_json"], what="授权记忆"),
            issued_by=row["issued_by"],
            issued_at=int(row["issued_at"]),
            expires_at=None if row["expires_at"] is None else int(row["expires_at"]),
            revoked_at=None if row["revoked_at"] is None else int(row["revoked_at"]),
            revoke_reason=row["revoke_reason"],
            source=row["source"],
        )
    except (ValueError, TypeError) as exc:
        raise DurableStorageError(f"授权 {row['id']} 已损坏: {exc}") from exc


def _contribution_from_row(row: sqlite3.Row) -> ContributionRecord:
    try:
        return ContributionRecord(
            id=row["id"],
            agent_id=row["agent_id"],
            agent_kind=row["agent_kind"],
            parent_agent_id=row["parent_agent_id"],
            session_id=row["session_id"],
            scope=row["scope"],
            namespace=row["namespace"],
            task_ref=row["task_ref"],
            authorization_id=row["authorization_id"],
            status=row["status"],
            candidate_id=row["candidate_id"],
            proposal_id=row["proposal_id"],
            adopted_memory_id=row["adopted_memory_id"],
            created_at=int(row["created_at"]),
            updated_at=int(row["updated_at"]),
        )
    except (ValueError, TypeError) as exc:
        raise DurableStorageError(f"贡献 {row['id']} 已损坏: {exc}") from exc


def _audit_from_row(row: sqlite3.Row) -> AuditEvent:
    try:
        return AuditEvent(
            id=row["id"],
            actor_id=row["actor_id"],
            actor_kind=row["actor_kind"],
            action=row["action"],
            target_type=row["target_type"],
            target_id=row["target_id"],
            scope=row["scope"],
            permission=row["permission"],
            outcome=row["outcome"],
            detail=row["detail"],
            created_at=int(row["created_at"]),
            namespace=row["namespace"],
            correlation_id=row["correlation_id"],
        )
    except (ValueError, TypeError) as exc:
        raise DurableStorageError(f"审计记录 {row['id']} 已损坏: {exc}") from exc


def _job_from_row(row: sqlite3.Row) -> AutomationJob:
    try:
        return AutomationJob(
            id=row["id"],
            kind=row["kind"],
            status=row["status"],
            trigger=row["trigger"],
            actor_id=row["actor_id"],
            scope=row["scope"],
            namespace=row["namespace"],
            event_key=row["event_key"],
            source_ref=row["source_ref"],
            source_digest=row["source_digest"],
            policy_version=int(row["policy_version"]),
            parent_job_id=row["parent_job_id"],
            root_id=row["root_id"],
            depth=int(row["depth"]),
            attempts=int(row["attempts"]),
            max_attempts=int(row["max_attempts"]),
            created_at=int(row["created_at"]),
            started_at=None if row["started_at"] is None else int(row["started_at"]),
            finished_at=None if row["finished_at"] is None else int(row["finished_at"]),
            heartbeat_at=None if row["heartbeat_at"] is None else int(row["heartbeat_at"]),
            error=row["error"],
            result_summary=row["result_summary"],
            candidate_ids=_load_str_list(row["candidate_ids_json"], what="任务候选"),
            proposal_ids=_load_str_list(row["proposal_ids_json"], what="任务提案"),
            candidate_count=int(row["candidate_count"]),
            proposal_count=int(row["proposal_count"]),
            applied_count=int(row["applied_count"]),
            warning_count=int(row["warning_count"]),
            cancel_requested=bool(row["cancel_requested"]),
        )
    except (ValueError, TypeError) as exc:
        raise DurableStorageError(f"任务 {row['id']} 已损坏: {exc}") from exc


def _event_from_row(row: sqlite3.Row) -> AutomationEvent:
    try:
        return AutomationEvent(
            id=row["id"],
            event_key=row["event_key"],
            kind=row["kind"],
            origin=row["origin"],
            actor_id=row["actor_id"],
            scope=row["scope"],
            root_id=row["root_id"],
            causation_id=row["causation_id"],
            depth=int(row["depth"]),
            created_at=int(row["created_at"]),
            namespace=row["namespace"],
            detail=row["detail"],
        )
    except (ValueError, TypeError) as exc:
        raise DurableStorageError(f"事件 {row['id']} 已损坏: {exc}") from exc


def _finding_from_row(row: sqlite3.Row) -> CuratorFinding:
    try:
        return CuratorFinding(
            id=row["id"],
            run_id=row["run_id"],
            category=row["category"],
            severity=row["severity"],
            scope=row["scope"],
            memory_ids=_load_str_list(row["memory_ids_json"], what="发现记忆"),
            candidate_ids=_load_str_list(row["candidate_ids_json"], what="发现候选"),
            proposal_ids=_load_str_list(row["proposal_ids_json"], what="发现提案"),
            description=row["description"],
            recommendation=row["recommendation"],
            auto_applied=bool(row["auto_applied"]),
            created_at=int(row["created_at"]),
        )
    except (ValueError, TypeError) as exc:
        raise DurableStorageError(f"Curator 发现 {row['id']} 已损坏: {exc}") from exc


class PolicyRepository:
    """自动化策略的唯一持久化位置。"""

    def __init__(self, database: DurableDatabase) -> None:
        self._db = database

    def load(self) -> tuple[AutomationPolicy, int, str] | None:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT version, policy_json, updated_by FROM memory_automation_policy WHERE id = 1"
            ).fetchone()
        if row is None:
            return None
        return (
            AutomationPolicy.from_payload(_load(row["policy_json"], what="自动化策略")),
            int(row["version"]),
            row["updated_by"],
        )

    def save(self, policy: AutomationPolicy, *, actor_id: str, now_ms: int) -> None:
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO memory_automation_policy (
                    id, version, policy_json, updated_at, updated_by
                )
                VALUES (1, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    version = excluded.version,
                    policy_json = excluded.policy_json,
                    updated_at = excluded.updated_at,
                    updated_by = excluded.updated_by
                """,
                (policy.version, _dump(policy.to_payload()), now_ms, actor_id),
            )


class AutomationEventRepository:
    """自动化事件去重与因果链。"""

    def __init__(self, database: DurableDatabase) -> None:
        self._db = database

    def find(self, event_key: str) -> AutomationEvent | None:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM memory_automation_events WHERE event_key = ?",
                (event_key,),
            ).fetchone()
        return None if row is None else _event_from_row(row)

    def create(self, event: AutomationEvent) -> AutomationEvent:
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO memory_automation_events (
                    id, event_key, kind, origin, actor_id, scope, root_id,
                    causation_id, depth, created_at, namespace, detail
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.id,
                    event.event_key,
                    event.kind,
                    event.origin,
                    event.actor_id,
                    event.scope,
                    event.root_id,
                    event.causation_id,
                    event.depth,
                    event.created_at,
                    event.namespace,
                    event.detail,
                ),
            )
            row = connection.execute(
                "SELECT * FROM memory_automation_events WHERE event_key = ?",
                (event.event_key,),
            ).fetchone()
        if row is None:
            raise DurableStorageError(f"无法保存自动化事件 {event.event_key}")
        return _event_from_row(row)

    def count(self) -> int:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS total FROM memory_automation_events"
            ).fetchone()
        return 0 if row is None else int(row["total"])


class AutomationJobRepository:
    """自动化任务队列。"""

    def __init__(self, database: DurableDatabase) -> None:
        self._db = database

    def find_by_event(self, kind: AutomationJobKind, event_key: str) -> AutomationJob | None:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM memory_automation_jobs WHERE kind = ? AND event_key = ?",
                (kind, event_key),
            ).fetchone()
        return None if row is None else _job_from_row(row)

    def create(self, job: AutomationJob) -> tuple[AutomationJob, bool]:
        with self._db.connect(immediate=True) as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO memory_automation_jobs (
                    id, kind, status, trigger, actor_id, scope, namespace, event_key,
                    source_ref, source_digest, policy_version, parent_job_id, root_id,
                    depth, attempts, max_attempts, created_at, started_at, finished_at,
                    heartbeat_at, error, result_summary, candidate_ids_json,
                    proposal_ids_json, candidate_count, proposal_count, applied_count,
                    warning_count, cancel_requested
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?
                )
                """,
                (
                    job.id,
                    job.kind,
                    job.status,
                    job.trigger,
                    job.actor_id,
                    job.scope,
                    job.namespace,
                    job.event_key,
                    job.source_ref,
                    job.source_digest,
                    job.policy_version,
                    job.parent_job_id,
                    job.root_id,
                    job.depth,
                    job.attempts,
                    job.max_attempts,
                    job.created_at,
                    job.started_at,
                    job.finished_at,
                    job.heartbeat_at,
                    job.error,
                    job.result_summary,
                    _dump(list(job.candidate_ids)),
                    _dump(list(job.proposal_ids)),
                    job.candidate_count,
                    job.proposal_count,
                    job.applied_count,
                    job.warning_count,
                    int(job.cancel_requested),
                ),
            )
            row = connection.execute(
                "SELECT * FROM memory_automation_jobs WHERE kind = ? AND event_key = ?",
                (job.kind, job.event_key),
            ).fetchone()
        if row is None:
            raise DurableStorageError(f"无法保存自动化任务 {job.event_key}")
        created = cursor.rowcount > 0
        return _job_from_row(row), created

    def get(self, job_id: str) -> AutomationJob:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM memory_automation_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        if row is None:
            raise DurableNotFoundError(f"没有找到自动化任务 {job_id!r}")
        return _job_from_row(row)

    def list(
        self,
        *,
        namespaces: Sequence[str],
        status: AutomationJobStatus | None = None,
        kind: AutomationJobKind | None = None,
        limit: int = 100,
    ) -> tuple[AutomationJob, ...]:
        unique = tuple(dict.fromkeys(namespaces))
        if not unique:
            return ()
        query = "SELECT * FROM memory_automation_jobs"
        params: list[object] = list(unique)
        clauses: list[str] = [f"namespace IN ({','.join('?' for _ in unique)})"]
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(max(0, limit))
        with self._db.connect() as connection:
            rows = connection.execute(query, params).fetchall()
        return tuple(_job_from_row(row) for row in rows)

    def claimable(self, *, namespaces: Sequence[str], limit: int) -> tuple[AutomationJob, ...]:
        unique = tuple(dict.fromkeys(namespaces))
        if not unique:
            return ()
        with self._db.connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM memory_automation_jobs
                WHERE namespace IN ({})
                  AND status IN ('queued', 'failed')
                  AND cancel_requested = 0
                  AND attempts < max_attempts
                ORDER BY created_at, id
                LIMIT ?
                """.format(",".join("?" for _ in unique)),
                (*unique, max(0, limit)),
            ).fetchall()
        return tuple(_job_from_row(row) for row in rows)

    def claim(self, job_id: str, *, now_ms: int, namespace: str | None = None) -> AutomationJob:
        namespace_clause = "" if namespace is None else "AND namespace = ?"
        params: tuple[object, ...] = (
            (now_ms, now_ms, job_id) if namespace is None else (now_ms, now_ms, job_id, namespace)
        )
        with self._db.connect(immediate=True) as connection:
            cursor = connection.execute(
                f"""
                UPDATE memory_automation_jobs
                SET status = 'running', attempts = attempts + 1,
                    started_at = ?, heartbeat_at = ?
                WHERE id = ? AND status IN ('queued', 'failed')
                  AND cancel_requested = 0 AND attempts < max_attempts
                  {namespace_clause}
                """,
                params,
            )
            if cursor.rowcount == 0:
                row = connection.execute(
                    "SELECT status, attempts, max_attempts, cancel_requested "
                    "FROM memory_automation_jobs WHERE id = ?",
                    (job_id,),
                ).fetchone()
                if row is None:
                    raise DurableNotFoundError(f"没有找到自动化任务 {job_id!r}")
                raise DurableStateError(
                    f"任务 {job_id} 当前状态是 {row['status']}，"
                    f"尝试 {row['attempts']}/{row['max_attempts']}，不能开始执行"
                )
            row = connection.execute(
                "SELECT * FROM memory_automation_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        if row is None:
            raise DurableNotFoundError(f"没有找到自动化任务 {job_id!r}")
        return _job_from_row(row)

    def complete(
        self,
        job_id: str,
        *,
        status: AutomationJobStatus,
        now_ms: int,
        result_summary: str,
        candidate_ids: Sequence[str] = (),
        proposal_ids: Sequence[str] = (),
        candidate_count: int = 0,
        proposal_count: int = 0,
        applied_count: int = 0,
        warning_count: int = 0,
        error: str = "",
    ) -> AutomationJob:
        with self._db.connect(immediate=True) as connection:
            cursor = connection.execute(
                """
                UPDATE memory_automation_jobs
                SET status = ?, finished_at = ?, heartbeat_at = ?, error = ?,
                    result_summary = ?, candidate_ids_json = ?, proposal_ids_json = ?,
                    candidate_count = ?, proposal_count = ?, applied_count = ?,
                    warning_count = ?
                WHERE id = ?
                """,
                (
                    status,
                    now_ms,
                    now_ms,
                    error,
                    result_summary,
                    _dump(list(candidate_ids)),
                    _dump(list(proposal_ids)),
                    candidate_count,
                    proposal_count,
                    applied_count,
                    warning_count,
                    job_id,
                ),
            )
            if cursor.rowcount == 0:
                raise DurableNotFoundError(f"没有找到自动化任务 {job_id!r}")
            row = connection.execute(
                "SELECT * FROM memory_automation_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        if row is None:
            raise DurableNotFoundError(f"没有找到自动化任务 {job_id!r}")
        return _job_from_row(row)

    def request_cancel(self, job_id: str, *, now_ms: int) -> AutomationJob:
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                """
                UPDATE memory_automation_jobs
                SET cancel_requested = 1,
                    status = CASE WHEN status = 'queued' THEN 'cancelled' ELSE status END,
                    finished_at = CASE WHEN status = 'queued' THEN ? ELSE finished_at END
                WHERE id = ?
                """,
                (now_ms, job_id),
            )
            row = connection.execute(
                "SELECT * FROM memory_automation_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        if row is None:
            raise DurableNotFoundError(f"没有找到自动化任务 {job_id!r}")
        return _job_from_row(row)

    def counts(self, namespaces: Sequence[str]) -> tuple[tuple[AutomationJobStatus, int], ...]:
        unique = tuple(dict.fromkeys(namespaces))
        if not unique:
            return tuple((status, 0) for status in AUTOMATION_JOB_STATUSES)
        with self._db.connect() as connection:
            rows = connection.execute(
                "SELECT status, COUNT(*) AS total FROM memory_automation_jobs "
                f"WHERE namespace IN ({','.join('?' for _ in unique)}) GROUP BY status",
                unique,
            ).fetchall()
        found = {row["status"]: int(row["total"]) for row in rows}
        return tuple((status, found.get(status, 0)) for status in AUTOMATION_JOB_STATUSES)

    def kind_counts(self, namespaces: Sequence[str]) -> tuple[tuple[AutomationJobKind, int], ...]:
        unique = tuple(dict.fromkeys(namespaces))
        if not unique:
            return tuple((kind, 0) for kind in AUTOMATION_JOB_KINDS)
        with self._db.connect() as connection:
            rows = connection.execute(
                "SELECT kind, COUNT(*) AS total FROM memory_automation_jobs "
                f"WHERE namespace IN ({','.join('?' for _ in unique)}) GROUP BY kind",
                unique,
            ).fetchall()
        found = {row["kind"]: int(row["total"]) for row in rows}
        return tuple((kind, found.get(kind, 0)) for kind in AUTOMATION_JOB_KINDS)

    def metrics(self, namespaces: Sequence[str]) -> AutomationMetrics:
        unique = tuple(dict.fromkeys(namespaces))
        if not unique:
            return AutomationMetrics(
                jobs_by_status=self.counts(unique),
                jobs_by_kind=self.kind_counts(unique),
                total_attempts=0,
                retried_jobs=0,
                average_duration_ms=0,
                last_finished_at=None,
            )
        with self._db.connect() as connection:
            row = connection.execute(
                """
                SELECT
                    COALESCE(SUM(attempts), 0) AS attempts,
                    COALESCE(SUM(CASE WHEN attempts > 1 THEN 1 ELSE 0 END), 0) AS retried,
                    COALESCE(AVG(CASE WHEN finished_at IS NOT NULL AND started_at IS NOT NULL
                        THEN finished_at - started_at END), 0) AS duration,
                    MAX(finished_at) AS last_finished
                FROM memory_automation_jobs
                WHERE namespace IN ({})
                """.format(",".join("?" for _ in unique)),
                unique,
            ).fetchone()
        return AutomationMetrics(
            jobs_by_status=self.counts(unique),
            jobs_by_kind=self.kind_counts(unique),
            total_attempts=0 if row is None else int(row["attempts"]),
            retried_jobs=0 if row is None else int(row["retried"]),
            average_duration_ms=0 if row is None else int(row["duration"]),
            last_finished_at=(
                None if row is None or row["last_finished"] is None else int(row["last_finished"])
            ),
        )


class GrantRepository:
    """共享授权的持久化。"""

    def __init__(self, database: DurableDatabase) -> None:
        self._db = database

    def create(self, grant: MemoryGrant) -> MemoryGrant:
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO memory_grants (
                    id, grantee_id, grantee_kind, owner_id, scope, namespace,
                    permissions_json, memory_ids_json, issued_by, issued_at,
                    expires_at, revoked_at, revoke_reason, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    grant.id,
                    grant.grantee_id,
                    grant.grantee_kind,
                    grant.owner_id,
                    grant.scope,
                    grant.namespace,
                    _dump(list(grant.permissions)),
                    _dump(list(grant.memory_ids)),
                    grant.issued_by,
                    grant.issued_at,
                    grant.expires_at,
                    grant.revoked_at,
                    grant.revoke_reason,
                    grant.source,
                ),
            )
        return grant

    def get(self, grant_id: str) -> MemoryGrant:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM memory_grants WHERE id = ?", (grant_id,)
            ).fetchone()
        if row is None:
            raise DurableNotFoundError(f"没有找到共享授权 {grant_id!r}")
        return _grant_from_row(row)

    def list(
        self,
        *,
        grantee_id: str | None = None,
        grantee_kind: AgentKind | None = None,
        include_revoked: bool = False,
        namespaces: Sequence[str] | None = None,
        limit: int = 200,
    ) -> tuple[MemoryGrant, ...]:
        query = "SELECT * FROM memory_grants"
        params: list[object] = []
        clauses: list[str] = []
        if namespaces is not None:
            unique = tuple(dict.fromkeys(namespaces))
            if not unique:
                return ()
            clauses.append(f"namespace IN ({','.join('?' for _ in unique)})")
            params.extend(unique)
        if grantee_id is not None:
            clauses.append("grantee_id = ?")
            params.append(grantee_id)
        if grantee_kind is not None:
            clauses.append("grantee_kind = ?")
            params.append(grantee_kind)
        if not include_revoked:
            clauses.append("revoked_at IS NULL")
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY issued_at DESC, id DESC LIMIT ?"
        params.append(max(0, limit))
        with self._db.connect() as connection:
            rows = connection.execute(query, params).fetchall()
        return tuple(_grant_from_row(row) for row in rows)

    def active_for(
        self,
        grantee_id: str,
        *,
        now_ms: int,
        namespaces: Sequence[str] | None = None,
    ) -> tuple[MemoryGrant, ...]:
        namespace_clause = ""
        params: list[object] = [grantee_id, now_ms]
        if namespaces is not None:
            unique = tuple(dict.fromkeys(namespaces))
            if not unique:
                return ()
            namespace_clause = f"AND namespace IN ({','.join('?' for _ in unique)})"
            params.extend(unique)
        with self._db.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM memory_grants
                WHERE grantee_id = ? AND revoked_at IS NULL
                  AND (expires_at IS NULL OR expires_at > ?)
                  {namespace_clause}
                ORDER BY issued_at DESC, id DESC
                """,
                params,
            ).fetchall()
        return tuple(_grant_from_row(row) for row in rows)

    def revoke(self, grant_id: str, *, now_ms: int, reason: str) -> MemoryGrant:
        with self._db.connect(immediate=True) as connection:
            cursor = connection.execute(
                """
                UPDATE memory_grants
                SET revoked_at = ?, revoke_reason = ?
                WHERE id = ? AND revoked_at IS NULL
                """,
                (now_ms, reason, grant_id),
            )
            if cursor.rowcount == 0:
                row = connection.execute(
                    "SELECT revoked_at FROM memory_grants WHERE id = ?", (grant_id,)
                ).fetchone()
                if row is None:
                    raise DurableNotFoundError(f"没有找到共享授权 {grant_id!r}")
                raise DurableStateError(f"共享授权 {grant_id} 已经撤销")
            row = connection.execute(
                "SELECT * FROM memory_grants WHERE id = ?", (grant_id,)
            ).fetchone()
        if row is None:
            raise DurableNotFoundError(f"没有找到共享授权 {grant_id!r}")
        return _grant_from_row(row)

    def counts(self, namespaces: Sequence[str] | None = None) -> tuple[int, int]:
        namespace_clause = ""
        params: tuple[str, ...] = ()
        if namespaces is not None:
            unique = tuple(dict.fromkeys(namespaces))
            if not unique:
                return 0, 0
            namespace_clause = f"WHERE namespace IN ({','.join('?' for _ in unique)})"
            params = unique
        with self._db.connect() as connection:
            row = connection.execute(
                f"""
                SELECT
                    SUM(CASE WHEN revoked_at IS NULL THEN 1 ELSE 0 END) AS active,
                    SUM(CASE WHEN revoked_at IS NOT NULL THEN 1 ELSE 0 END) AS revoked
                FROM memory_grants
                {namespace_clause}
                """,
                params,
            ).fetchone()
        if row is None:
            return 0, 0
        return int(row["active"] or 0), int(row["revoked"] or 0)


class ContributionRepository:
    """Agent 贡献的持久化。"""

    def __init__(self, database: DurableDatabase) -> None:
        self._db = database

    def create(self, record: ContributionRecord) -> ContributionRecord:
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO memory_contributions (
                    id, agent_id, agent_kind, parent_agent_id, session_id, scope,
                    namespace, task_ref, authorization_id, status, candidate_id,
                    proposal_id, adopted_memory_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.id,
                    record.agent_id,
                    record.agent_kind,
                    record.parent_agent_id,
                    record.session_id,
                    record.scope,
                    record.namespace,
                    record.task_ref,
                    record.authorization_id,
                    record.status,
                    record.candidate_id,
                    record.proposal_id,
                    record.adopted_memory_id,
                    record.created_at,
                    record.updated_at,
                ),
            )
        return record

    def get(self, contribution_id: str) -> ContributionRecord:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM memory_contributions WHERE id = ?", (contribution_id,)
            ).fetchone()
        if row is None:
            raise DurableNotFoundError(f"没有找到记忆贡献 {contribution_id!r}")
        return _contribution_from_row(row)

    def list(
        self,
        *,
        agent_id: str | None = None,
        agent_kind: AgentKind | None = None,
        status: ContributionStatus | None = None,
        namespaces: Sequence[str] | None = None,
        limit: int = 100,
    ) -> tuple[ContributionRecord, ...]:
        query = "SELECT * FROM memory_contributions"
        params: list[object] = []
        clauses: list[str] = []
        if namespaces is not None:
            unique = tuple(dict.fromkeys(namespaces))
            if not unique:
                return ()
            clauses.append(f"namespace IN ({','.join('?' for _ in unique)})")
            params.extend(unique)
        if agent_id is not None:
            clauses.append("agent_id = ?")
            params.append(agent_id)
        if agent_kind is not None:
            clauses.append("agent_kind = ?")
            params.append(agent_kind)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(max(0, limit))
        with self._db.connect() as connection:
            rows = connection.execute(query, params).fetchall()
        return tuple(_contribution_from_row(row) for row in rows)

    def update(
        self,
        contribution_id: str,
        *,
        status: ContributionStatus | None = None,
        proposal_id: str | None = None,
        adopted_memory_id: str | None = None,
        updated_at: int,
    ) -> ContributionRecord:
        assignments = ["updated_at = ?"]
        params: list[object] = [updated_at]
        if status is not None:
            assignments.append("status = ?")
            params.append(status)
        if proposal_id is not None:
            assignments.append("proposal_id = ?")
            params.append(proposal_id)
        if adopted_memory_id is not None:
            assignments.append("adopted_memory_id = ?")
            params.append(adopted_memory_id)
        params.append(contribution_id)
        with self._db.connect(immediate=True) as connection:
            cursor = connection.execute(
                f"UPDATE memory_contributions SET {', '.join(assignments)} WHERE id = ?",
                params,
            )
            if cursor.rowcount == 0:
                raise DurableNotFoundError(f"没有找到记忆贡献 {contribution_id!r}")
        return self.get(contribution_id)

    def for_proposal(
        self,
        proposal_id: str,
        *,
        namespace: str | None = None,
    ) -> tuple[ContributionRecord, ...]:
        namespace_clause = "" if namespace is None else "AND namespace = ?"
        params: tuple[str, ...] = (proposal_id,) if namespace is None else (proposal_id, namespace)
        with self._db.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM memory_contributions WHERE proposal_id = ? "
                f"{namespace_clause} ORDER BY created_at, id",
                params,
            ).fetchall()
        return tuple(_contribution_from_row(row) for row in rows)

    def for_candidate(
        self,
        candidate_id: str,
        *,
        namespace: str | None = None,
    ) -> tuple[ContributionRecord, ...]:
        namespace_clause = "" if namespace is None else "AND namespace = ?"
        params: tuple[str, ...] = (
            (candidate_id,) if namespace is None else (candidate_id, namespace)
        )
        with self._db.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM memory_contributions WHERE candidate_id = ? "
                f"{namespace_clause} ORDER BY created_at, id",
                params,
            ).fetchall()
        return tuple(_contribution_from_row(row) for row in rows)

    def counts(self, namespaces: Sequence[str] | None = None) -> tuple[int, int, int]:
        namespace_clause = ""
        params: tuple[str, ...] = ()
        if namespaces is not None:
            unique = tuple(dict.fromkeys(namespaces))
            if not unique:
                return 0, 0, 0
            namespace_clause = f"WHERE namespace IN ({','.join('?' for _ in unique)})"
            params = unique
        with self._db.connect() as connection:
            row = connection.execute(
                f"""
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN status = 'adopted' THEN 1 ELSE 0 END) AS adopted,
                    SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END) AS rejected
                FROM memory_contributions
                {namespace_clause}
                """,
                params,
            ).fetchone()
        if row is None:
            return 0, 0, 0
        return int(row["total"]), int(row["adopted"] or 0), int(row["rejected"] or 0)


class AuditRepository:
    """审计记录。"""

    def __init__(self, database: DurableDatabase) -> None:
        self._db = database

    def record(self, event: AuditEvent) -> AuditEvent:
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO memory_audit (
                    id, actor_id, actor_kind, action, target_type, target_id, scope,
                    permission, outcome, detail, created_at, namespace, correlation_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.id,
                    event.actor_id,
                    event.actor_kind,
                    event.action,
                    event.target_type,
                    event.target_id,
                    event.scope,
                    event.permission,
                    event.outcome,
                    event.detail,
                    event.created_at,
                    event.namespace,
                    event.correlation_id,
                ),
            )
        return event

    def list(
        self,
        *,
        namespaces: Sequence[str] | None = None,
        limit: int = 100,
    ) -> tuple[AuditEvent, ...]:
        namespace_clause = ""
        params: list[object] = []
        if namespaces is not None:
            unique = tuple(dict.fromkeys(namespaces))
            if not unique:
                return ()
            namespace_clause = f"WHERE namespace IN ({','.join('?' for _ in unique)})"
            params.extend(unique)
        params.append(max(0, limit))
        with self._db.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM memory_audit "
                f"{namespace_clause} ORDER BY created_at DESC, id DESC LIMIT ?",
                params,
            ).fetchall()
        return tuple(_audit_from_row(row) for row in rows)

    def count(self, namespaces: Sequence[str] | None = None) -> int:
        namespace_clause = ""
        params: tuple[str, ...] = ()
        if namespaces is not None:
            unique = tuple(dict.fromkeys(namespaces))
            if not unique:
                return 0
            namespace_clause = f"WHERE namespace IN ({','.join('?' for _ in unique)})"
            params = unique
        with self._db.connect() as connection:
            row = connection.execute(
                f"SELECT COUNT(*) AS total FROM memory_audit {namespace_clause}",
                params,
            ).fetchone()
        return 0 if row is None else int(row["total"])

    def count_action(self, action: str) -> int:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS total FROM memory_audit WHERE action = ?", (action,)
            ).fetchone()
        return 0 if row is None else int(row["total"])


class CuratorRepository:
    """Curator 运行与发现的持久化。"""

    def __init__(self, database: DurableDatabase) -> None:
        self._db = database

    def create_run(
        self,
        *,
        run_id: str,
        mode: CuratorMode,
        scope: MemoryScope | None,
        namespace: str,
        started_at: int,
    ) -> None:
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO memory_curator_runs (
                    id, mode, status, scope, namespace, started_at, finished_at,
                    scanned, finding_count, applied_count, error
                ) VALUES (?, ?, 'running', ?, ?, ?, NULL, 0, 0, 0, '')
                """,
                (run_id, mode, scope, namespace, started_at),
            )

    def complete_run(self, report: CuratorReport) -> None:
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                """
                UPDATE memory_curator_runs
                SET status = ?, finished_at = ?, scanned = ?, finding_count = ?,
                    applied_count = ?, error = ?
                WHERE id = ? AND namespace = ?
                """,
                (
                    report.status,
                    report.finished_at,
                    report.scanned,
                    len(report.findings),
                    report.applied_count,
                    report.error,
                    report.id,
                    report.namespace,
                ),
            )
            if report.findings:
                connection.executemany(
                    """
                    INSERT INTO memory_curator_findings (
                        id, run_id, category, severity, scope, memory_ids_json,
                        candidate_ids_json, proposal_ids_json, description,
                        recommendation, auto_applied, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            finding.id,
                            finding.run_id,
                            finding.category,
                            finding.severity,
                            finding.scope,
                            _dump(list(finding.memory_ids)),
                            _dump(list(finding.candidate_ids)),
                            _dump(list(finding.proposal_ids)),
                            finding.description,
                            finding.recommendation,
                            int(finding.auto_applied),
                            finding.created_at,
                        )
                        for finding in report.findings
                    ],
                )

    def get(self, run_id: str, *, namespace: str) -> CuratorReport:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM memory_curator_runs WHERE id = ? AND namespace = ?",
                (run_id, namespace),
            ).fetchone()
            if row is None:
                raise DurableNotFoundError(f"没有找到 Curator 运行 {run_id!r}")
            findings = connection.execute(
                "SELECT * FROM memory_curator_findings WHERE run_id = ? ORDER BY created_at, id",
                (run_id,),
            ).fetchall()
        return CuratorReport(
            id=row["id"],
            mode=row["mode"],
            status=row["status"],
            scope=row["scope"],
            namespace=row["namespace"],
            started_at=int(row["started_at"]),
            finished_at=None if row["finished_at"] is None else int(row["finished_at"]),
            scanned=int(row["scanned"]),
            findings=tuple(_finding_from_row(finding) for finding in findings),
            applied_count=int(row["applied_count"]),
            error=row["error"],
        )

    def latest(self, *, namespace: str) -> CuratorReport | None:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT id FROM memory_curator_runs WHERE namespace = ? "
                "ORDER BY started_at DESC, id DESC LIMIT 1",
                (namespace,),
            ).fetchone()
        return None if row is None else self.get(row["id"], namespace=namespace)

    def list(self, *, namespace: str, limit: int = 20) -> tuple[CuratorReport, ...]:
        with self._db.connect() as connection:
            rows = connection.execute(
                "SELECT id FROM memory_curator_runs WHERE namespace = ? "
                "ORDER BY started_at DESC, id DESC LIMIT ?",
                (namespace, max(0, limit)),
            ).fetchall()
        return tuple(self.get(row["id"], namespace=namespace) for row in rows)

    def counts(self, *, namespace: str) -> tuple[tuple[str, int], ...]:
        with self._db.connect() as connection:
            rows = connection.execute(
                """
                SELECT findings.category, COUNT(*) AS total
                FROM memory_curator_findings AS findings
                JOIN memory_curator_runs AS runs ON runs.id = findings.run_id
                WHERE runs.namespace = ?
                GROUP BY findings.category
                """,
                (namespace,),
            ).fetchall()
        found = {row["category"]: int(row["total"]) for row in rows}
        return tuple((category, found.get(category, 0)) for category in CURATOR_CATEGORIES)


class RetrievalUsageRepository:
    """检索使用的聚合记录，不保存查询正文。"""

    def __init__(self, database: DurableDatabase) -> None:
        self._db = database

    def record(
        self,
        *,
        usage_id: str,
        agent_id: str,
        namespace: str,
        scope: str,
        query_digest: str,
        hits: int,
        latency_ms: int,
        created_at: int,
    ) -> None:
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO memory_retrieval_usage (
                    id, agent_id, namespace, scope, query_digest, hits, latency_ms,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    usage_id,
                    agent_id,
                    namespace,
                    scope,
                    query_digest,
                    hits,
                    latency_ms,
                    created_at,
                ),
            )

    def count(self, namespaces: Sequence[str] | None = None) -> int:
        namespace_clause = ""
        params: tuple[str, ...] = ()
        if namespaces is not None:
            unique = tuple(dict.fromkeys(namespaces))
            if not unique:
                return 0
            namespace_clause = f"WHERE namespace IN ({','.join('?' for _ in unique)})"
            params = unique
        with self._db.connect() as connection:
            row = connection.execute(
                f"SELECT COUNT(*) AS total FROM memory_retrieval_usage {namespace_clause}",
                params,
            ).fetchone()
        return 0 if row is None else int(row["total"])


def quality_metrics(
    *,
    candidate_total: int,
    candidate_pending: int,
    candidate_applied: int,
    candidate_rejected: int,
    proposal_total: int,
    proposal_pending: int,
    proposal_applied: int,
    proposal_rejected: int,
    conflict_total: int,
    duplicate_memories: int,
    contribution_total: int,
    contribution_adopted: int,
    contribution_rejected: int,
    grant_active: int,
    grant_revoked: int,
    retrieval_events: int,
    audit_events: int,
) -> QualityMetrics:
    """构造质量指标，集中处理计数默认值。"""
    return QualityMetrics(
        candidate_total=candidate_total,
        candidate_pending=candidate_pending,
        candidate_applied=candidate_applied,
        candidate_rejected=candidate_rejected,
        proposal_total=proposal_total,
        proposal_pending=proposal_pending,
        proposal_applied=proposal_applied,
        proposal_rejected=proposal_rejected,
        conflict_total=conflict_total,
        duplicate_memories=duplicate_memories,
        contribution_total=contribution_total,
        contribution_adopted=contribution_adopted,
        contribution_rejected=contribution_rejected,
        grant_active=grant_active,
        grant_revoked=grant_revoked,
        retrieval_events=retrieval_events,
        audit_events=audit_events,
    )
