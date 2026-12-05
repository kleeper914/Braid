"""CLI 把审批模式转换成实际沙箱模式。"""

from __future__ import annotations

import pytest

from braid_coding_agent.cli import CliError, _sandbox_mode_for


def test_default_and_auto_force_workspace_write() -> None:
    assert _sandbox_mode_for("default", "normal", None, "off") == "workspace-write"
    assert _sandbox_mode_for("auto", "normal", None, "off") == "workspace-write"


def test_read_only_restriction_tightens_the_boundary() -> None:
    assert _sandbox_mode_for("default", "read-only", None, "workspace-write") == "read-only"
    assert _sandbox_mode_for("auto", "normal", "read-only", "off") == "read-only"
    assert _sandbox_mode_for("full", "read-only", None, "off") == "read-only"
    assert _sandbox_mode_for("full", "plan", None, "off") == "workspace-write"


def test_default_and_auto_reject_an_explicitly_disabled_sandbox() -> None:
    with pytest.raises(CliError):
        _sandbox_mode_for("default", "normal", "off", "off")
    with pytest.raises(CliError):
        _sandbox_mode_for("auto", "normal", "network-only", "off")


def test_full_mode_ignores_the_configured_boundary_but_keeps_an_explicit_one() -> None:
    assert _sandbox_mode_for("full", "normal", None, "off") == "off"
    assert _sandbox_mode_for("full", "normal", None, "workspace-write") == "off"
    assert _sandbox_mode_for("full", "normal", "network-only", "off") == "network-only"
