"""审批提示里的静态风险等级。"""

from __future__ import annotations

from braid_ai.types import JsonValue
from braid_coding_agent.permissions.engine import build_request
from braid_coding_agent.permissions.risk import assess_request, combine_reviews

CWD = "/workspace/project"


def risk(tool: str, args: dict[str, JsonValue]) -> str:
    return assess_request(build_request(tool, "c1", args, CWD)).level


def test_workspace_read_is_low() -> None:
    assert risk("read", {"path": "src/a.py"}) == "low"


def test_workspace_write_is_medium() -> None:
    assert risk("write", {"path": "src/a.py", "content": "x"}) == "medium"


def test_external_write_is_high() -> None:
    assert risk("write", {"path": "/etc/hosts", "content": "x"}) == "high"


def test_sandbox_escalation_is_high() -> None:
    assert (
        risk(
            "bash",
            {
                "command": "cat notes.txt",
                "sandbox_permissions": "require_escalated",
            },
        )
        == "high"
    )


def test_network_access_is_medium() -> None:
    assert risk("webfetch", {"url": "https://example.com"}) == "medium"
    assert risk("bash", {"command": "curl https://example.com"}) == "medium"


def test_destructive_commands_are_high_or_critical() -> None:
    assert risk("bash", {"command": "git push origin main"}) == "high"
    assert risk("bash", {"command": "rm -rf build"}) == "high"
    assert risk("bash", {"command": "rm -rf /"}) == "critical"
    assert risk("bash", {"command": "cat ~/.ssh/id_ed25519"}) == "critical"


def test_root_deletion_is_not_matched_by_substring() -> None:
    assert risk("bash", {"command": "rm -rf /tmp/build"}) == "high"
    assert risk("bash", {"command": "echo shutdown"}) == "medium"
    assert risk("bash", {"command": "sudo ls"}) == "high"
    assert risk("bash", {"command": "sudo rm -rf /"}) == "critical"


def test_dd_only_escalates_when_it_writes_a_device() -> None:
    assert risk("bash", {"command": "dd if=image of=copy"}) == "medium"
    assert risk("bash", {"command": "dd if=image of=/dev/sda"}) == "critical"


def test_credential_paths_are_critical() -> None:
    assert risk("bash", {"command": "cat ~/.aws/credentials"}) == "critical"
    assert risk("bash", {"command": "cat /etc/shadow"}) == "critical"


def test_combine_reviews_takes_the_highest_level() -> None:
    assert combine_reviews("low", "medium", "high") == "high"
    assert combine_reviews("critical", "high") == "critical"
    assert combine_reviews("low", "low") == "low"
