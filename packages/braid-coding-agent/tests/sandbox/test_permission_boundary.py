"""审批模式切换如何改变执行边界。"""

from __future__ import annotations

import os

import pytest

from braid_coding_agent.sandbox.backend import SandboxBackend, SandboxUnavailableError
from braid_coding_agent.sandbox.operations import SandboxOperations
from braid_coding_agent.sandbox.policy import NetworkPolicy, SandboxSettings
from braid_coding_agent.sandbox.proxy import EgressProxy


def operations() -> tuple[SandboxOperations, EgressProxy]:
    proxy = EgressProxy(NetworkPolicy(mode="proxy", allow=("api.example.com",)))
    sandbox = SandboxOperations(
        SandboxSettings(mode="network-only"),
        workspace="/repo",
        backend=SandboxBackend(name="seatbelt", executable="/usr/bin/sandbox-exec"),
        proxy=proxy,
    )
    return sandbox, proxy


def test_default_and_auto_keep_the_workspace_boundary() -> None:
    sandbox, proxy = operations()

    sandbox.apply_permission("default", "normal")
    assert sandbox.settings.mode == "workspace-write"
    assert sandbox.command_prefix()[0] == "/usr/bin/sandbox-exec"
    assert sandbox.policy is proxy.policy

    sandbox.apply_permission("auto", "plan")
    assert sandbox.settings.mode == "workspace-write"

    sandbox.apply_permission("auto", "read-only")
    assert sandbox.settings.mode == "read-only"
    profile = sandbox.command_prefix()[2]
    assert '(allow file-write* (subpath "/repo"))' not in profile


def test_switching_between_default_and_auto_keeps_an_explicit_read_only_boundary() -> None:
    sandbox = SandboxOperations(
        SandboxSettings(mode="read-only"),
        workspace="/repo",
        backend=SandboxBackend(name="seatbelt", executable="/usr/bin/sandbox-exec"),
    )

    sandbox.apply_permission("auto", "normal")

    assert sandbox.settings.mode == "read-only"

    sandbox.apply_permission("default", "normal")

    assert sandbox.settings.mode == "read-only"


def test_full_mode_removes_the_boundary_and_masks_the_proxy() -> None:
    sandbox, _ = operations()
    sandbox.apply_permission("default", "normal")

    sandbox.apply_permission("full", "normal")

    assert sandbox.settings.mode == "off"
    assert sandbox.command_prefix() == ()
    assert sandbox.policy is None
    assert sandbox.info.backend == "none"
    assert sandbox.info.filesystem == "unconfined"
    assert sandbox.info.network == "allow"
    assert sandbox.info.proxy is None
    assert sandbox.take_denials() == ()


async def test_full_mode_exec_does_not_inject_proxy_or_start_it() -> None:
    sandbox, proxy = operations()
    sandbox.apply_permission("full", "normal")
    chunks: list[bytes] = []

    code = await sandbox.exec(
        "echo MODE=$BRAID_SANDBOX; echo PROXY=${HTTP_PROXY:-none}",
        os.getcwd(),
        on_data=chunks.append,
        timeout=30,
        signal=None,
        env={"PATH": os.environ.get("PATH", "")},
    )
    await sandbox.close()

    output = b"".join(chunks).decode()
    assert code == 0
    assert "MODE=off" in output
    assert "PROXY=none" in output
    assert proxy.port == 0


async def test_escalated_exec_uses_the_unsandboxed_runner() -> None:
    sandbox = SandboxOperations(
        SandboxSettings(mode="workspace-write", network="allow"),
        workspace="/repo",
        backend=SandboxBackend(name="seatbelt", executable="/usr/bin/sandbox-exec"),
    )
    chunks: list[bytes] = []

    code = await sandbox.exec(
        "echo MODE=$BRAID_SANDBOX",
        os.getcwd(),
        on_data=chunks.append,
        timeout=30,
        signal=None,
        env={"PATH": os.environ.get("PATH", "")},
        escalated=True,
    )
    prefix = sandbox.command_prefix()
    await sandbox.close()

    assert prefix[0] == "/usr/bin/sandbox-exec"
    assert code == 0
    assert "MODE=off" in b"".join(chunks).decode()


def test_switching_back_from_full_fails_closed_without_a_backend() -> None:
    sandbox = SandboxOperations(
        SandboxSettings(mode="off"),
        workspace="/repo",
        backend=None,
        platform="win32",
    )
    sandbox.apply_permission("full", "normal")

    with pytest.raises(SandboxUnavailableError):
        sandbox.apply_permission("read-only", "read-only")

    assert sandbox.settings.mode == "off"


def test_derived_sandbox_keeps_its_boundary_when_the_parent_switches_to_full() -> None:
    sandbox, _ = operations()
    child = sandbox.derive("default", "normal")

    assert child is not sandbox
    assert child.settings.mode == "workspace-write"
    assert child.command_prefix()[0] == "/usr/bin/sandbox-exec"

    sandbox.apply_permission("full", "normal")

    assert sandbox.settings.mode == "off"
    assert child.settings.mode == "workspace-write"


def test_derived_read_only_child_gets_a_read_only_boundary() -> None:
    sandbox, _ = operations()

    child = sandbox.derive("default", "read-only")

    assert child.settings.mode == "read-only"
    profile = child.command_prefix()[2]
    assert '(allow file-write* (subpath "/repo"))' not in profile


def test_derived_sandbox_without_a_proxy_fails_the_network_closed() -> None:
    sandbox = SandboxOperations(
        SandboxSettings(mode="off", network="proxy"),
        workspace="/repo",
        backend=SandboxBackend(name="seatbelt", executable="/usr/bin/sandbox-exec"),
    )

    child = sandbox.derive("default", "normal")

    assert child.settings.network == "deny"
    assert child.policy is None
    assert "(deny network*)" in child.command_prefix()[2]


def test_derived_sandbox_requires_a_backend_when_the_parent_is_full() -> None:
    sandbox = SandboxOperations(
        SandboxSettings(mode="off"),
        workspace="/repo",
        backend=None,
        platform="win32",
    )

    with pytest.raises(SandboxUnavailableError):
        sandbox.derive("default", "normal")
