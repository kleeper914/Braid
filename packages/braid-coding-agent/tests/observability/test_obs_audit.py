"""审计记录：权限决策要能回答规则命中、路径、范围与拒绝原因。

覆盖 roadmap S46 验收场景 2。审计记录由权限决策与权限请求构造，
与权限引擎本身保持解耦：引擎只管判定，观测只管记录。
"""

from __future__ import annotations

import json

from braid_coding_agent.observability.audit import AuditLog, permission_audit
from braid_coding_agent.permissions.engine import (
    PermissionAction,
    PermissionDecision,
    PermissionRequest,
)


def request(
    *, paths: tuple[str, ...] = ("/repo/.env",), command: str | None = None
) -> PermissionRequest:
    return PermissionRequest(
        tool_name="read",
        tool_call_id="call_1",
        args={"path": ".env"},
        cwd="/repo",
        paths=paths,
        command=command,
        external=False,
        fingerprint="read:/repo/.env",
    )


def decision(
    *, action: PermissionAction = "deny", rule: str = "paths:**/.env"
) -> PermissionDecision:
    return PermissionDecision(
        action=action,
        reason="权限拒绝：命中 paths 规则 '**/.env'",
        rule=rule,
        tool_name="read",
        tool_call_id="call_1",
        fingerprint="read:/repo/.env",
        scope="deny" if action == "deny" else None,
    )


def test_denial_record_carries_rule_path_and_reason() -> None:
    record = permission_audit(decision(), request(), session_id="s-1", run_id="r-1")
    assert record.kind == "permission_decision"
    assert record.action == "deny"
    assert record.rule == "paths:**/.env"
    assert record.paths == ("/repo/.env",)
    assert "权限拒绝" in record.reason
    assert record.session_id == "s-1" and record.run_id == "r-1"


def test_approval_scope_is_recorded() -> None:
    record = permission_audit(
        decision(action="allow", rule="approval:paths:**/.env"),
        request(),
        session_id="s-1",
        run_id="r-1",
        scope="session",
    )
    assert record.scope == "session"
    assert record.action == "allow"


def test_audit_log_keeps_recent_errors_only() -> None:
    log = AuditLog(max_records=2)
    log.append(permission_audit(decision(), request(), session_id="s", run_id="1"))
    log.append(permission_audit(decision(), request(), session_id="s", run_id="2"))
    log.append(permission_audit(decision(), request(), session_id="s", run_id="3"))
    assert [record.run_id for record in log.records] == ["2", "3"]
    assert len(log.recent_errors()) == 2


def test_audit_record_serializes_to_wire_json() -> None:
    record = permission_audit(decision(), request(), session_id="s", run_id="r")
    payload = json.loads(json.dumps(record.to_wire()))
    assert payload["type"] == "permission_decision"
    assert payload["paths"] == ["/repo/.env"]
