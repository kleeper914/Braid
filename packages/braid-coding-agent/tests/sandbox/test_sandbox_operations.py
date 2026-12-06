"""``SandboxOperations``：argv 前缀、环境注入、信息字段与装配入口。

两类断言分开：argv / profile 用纯构造检查（不需要真的起沙箱），执行行为用真实的
``LocalShellOperations`` 跑一条无害命令（``network-only`` 不需要内核后端，所以这条
路径在任何机器上都能跑）。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from braid_coding_agent.sandbox.backend import SandboxBackend, SandboxUnavailableError
from braid_coding_agent.sandbox.operations import SandboxOperations, build_sandbox_operations
from braid_coding_agent.sandbox.policy import NetworkPolicy, SandboxSettings
from braid_coding_agent.sandbox.proxy import EgressProxy


def _collect() -> tuple[list[bytes], object]:
    chunks: list[bytes] = []

    def on_data(data: bytes) -> None:
        chunks.append(data)

    return chunks, on_data


async def test_seatbelt_prefix_carries_the_profile() -> None:
    proxy = EgressProxy(NetworkPolicy(mode="proxy", allow=("api.example",)))
    await proxy.start()
    settings = SandboxSettings(mode="workspace-write")
    operations = SandboxOperations(
        settings,
        workspace="/repo",
        backend=SandboxBackend(name="seatbelt", executable="/usr/bin/sandbox-exec"),
        proxy=proxy,
    )
    prefix = operations.command_prefix()
    await proxy.close()
    assert prefix[0] == "/usr/bin/sandbox-exec"
    assert prefix[1] == "-p"
    assert '(subpath "/repo")' in prefix[2]
    assert f"localhost:{proxy.port}" in prefix[2]
    assert "127.0.0.1:" not in prefix[2]


async def test_seatbelt_deny_mode_still_reaches_the_proxy_for_a_reason() -> None:
    """``network = "deny"`` + 内核沙箱：出口只有"代理端口"这一个，代理把全部请求 403。

    这样模型拿得到"为什么被拒"，而不是一个没有原因的 connect 失败；强度不变——
    除代理端口外仍然没有第二个出口。
    """
    proxy = EgressProxy(NetworkPolicy(mode="deny"))
    await proxy.start()
    operations = SandboxOperations(
        SandboxSettings(mode="workspace-write", network="deny"),
        workspace="/repo",
        backend=SandboxBackend(name="seatbelt", executable="/usr/bin/sandbox-exec"),
        proxy=proxy,
    )
    prefix = operations.command_prefix()
    await proxy.close()
    assert f"localhost:{proxy.port}" in prefix[2]
    assert "127.0.0.1:" not in prefix[2]
    assert "(deny network*)" not in prefix[2]


def test_seatbelt_without_a_proxy_falls_back_to_kernel_deny() -> None:
    operations = SandboxOperations(
        SandboxSettings(mode="workspace-write", network="deny"),
        workspace="/repo",
        backend=SandboxBackend(name="seatbelt", executable="/usr/bin/sandbox-exec"),
    )
    assert "(deny network*)" in operations.command_prefix()[2]


def test_seatbelt_network_allow_mode_opens_the_network() -> None:
    operations = SandboxOperations(
        SandboxSettings(mode="workspace-write", network="allow"),
        workspace="/repo",
        backend=SandboxBackend(name="seatbelt", executable="/usr/bin/sandbox-exec"),
    )
    assert "(allow network*)" in operations.command_prefix()[2]


async def test_bubblewrap_prefix_uses_unshare_net_for_deny() -> None:
    settings = SandboxSettings(mode="workspace-write", network="deny")
    operations = SandboxOperations(
        settings,
        workspace="/repo",
        backend=SandboxBackend(name="bubblewrap", executable="/usr/bin/bwrap"),
    )
    prefix = operations.command_prefix()
    assert prefix[0] == "bwrap"
    assert "--unshare-net" in prefix
    assert prefix[-1] == "--"


def test_no_backend_means_no_prefix() -> None:
    operations = SandboxOperations(SandboxSettings(mode="network-only"), workspace="/repo")
    assert operations.command_prefix() == ()


async def test_network_only_marks_the_filesystem_unconfined() -> None:
    operations = SandboxOperations(SandboxSettings(mode="network-only"), workspace="/repo")
    proxy = EgressProxy(NetworkPolicy(mode="proxy"))
    await proxy.start()
    operations = SandboxOperations(
        SandboxSettings(mode="network-only"), workspace="/repo", proxy=proxy
    )
    info = operations.info
    await proxy.close()
    assert info.filesystem == "unconfined"
    assert info.backend == "none"
    assert info.note is not None
    assert "仅出口过滤" in info.note
    assert info.to_json()["network"] == "proxy"


async def test_linux_proxy_mode_is_reported_as_cooperative() -> None:
    operations = SandboxOperations(
        SandboxSettings(mode="workspace-write", network="proxy"),
        workspace="/repo",
        backend=SandboxBackend(name="bubblewrap", executable="/usr/bin/bwrap"),
    )
    note = operations.info.note
    assert note is not None
    assert "硬边界" in note


async def test_exec_injects_proxy_and_marker_env() -> None:
    proxy = EgressProxy(NetworkPolicy(mode="proxy"))
    await proxy.start()
    operations = SandboxOperations(
        SandboxSettings(mode="network-only"), workspace="/repo", proxy=proxy
    )
    await operations.start()
    chunks, on_data = _collect()
    try:
        code = await operations.exec(
            "echo PROXY=$HTTP_PROXY; echo MODE=$BRAID_SANDBOX",
            os.getcwd(),
            on_data=on_data,
            timeout=30,
            signal=None,
            env=None,
        )
    finally:
        await operations.close()
    output = b"".join(chunks).decode()
    assert code == 0
    assert f"PROXY={proxy.url}" in output
    assert "MODE=network-only" in output


async def test_switching_from_full_starts_the_proxy_before_the_next_execution() -> None:
    operations = SandboxOperations(
        SandboxSettings(mode="off"),
        workspace="/repo",
        backend=SandboxBackend(name="seatbelt", executable="/usr/bin/sandbox-exec"),
    )
    assert operations.info.proxy is None

    operations.apply_permission("auto", "normal")

    assert operations.settings.mode == "workspace-write"
    assert operations.info.proxy is None
    await operations.start()
    try:
        assert operations.info.proxy is not None
        assert operations.command_prefix()[0] == "/usr/bin/sandbox-exec"
    finally:
        await operations.close()


async def test_exec_keeps_caller_env_and_overrides_nothing_else() -> None:
    operations = SandboxOperations(SandboxSettings(mode="network-only"), workspace="/repo")
    await operations.start()
    chunks, on_data = _collect()
    try:
        await operations.exec(
            "echo VALUE=$ONLY_MINE",
            os.getcwd(),
            on_data=on_data,
            timeout=30,
            signal=None,
            env={"ONLY_MINE": "42"},
        )
    finally:
        await operations.close()
    assert b"VALUE=42" in b"".join(chunks)


async def test_take_denials_is_empty_without_a_proxy() -> None:
    operations = SandboxOperations(SandboxSettings(mode="network-only"), workspace="/repo")
    assert operations.take_denials() == ()


async def test_build_returns_none_when_mode_is_off(workspace: Path) -> None:
    assert await build_sandbox_operations(SandboxSettings(), workspace=str(workspace)) is None


async def test_build_refuses_windows(workspace: Path) -> None:
    with pytest.raises(SandboxUnavailableError):
        await build_sandbox_operations(
            SandboxSettings(mode="workspace-write"), workspace=str(workspace), platform="win32"
        )


async def test_build_wires_proxy_and_model_hosts(workspace: Path) -> None:
    operations = await build_sandbox_operations(
        SandboxSettings(mode="network-only", allow_domains=("extra.example",)),
        workspace=str(workspace),
        model_hosts=["api.deepseek.com"],
    )
    assert operations is not None
    try:
        policy = operations.policy
        assert policy is not None
        assert policy.allow == ("api.deepseek.com", "extra.example")
        assert operations.info.proxy is not None
    finally:
        await operations.close()
