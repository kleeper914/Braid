"""内核沙箱的验收场景（需要本机真的能建立沙箱）。

这里的三条就是 S37 的验收用例本身：工作区可写、家目录不可写、默认网络策略下出网失败。
它们**只有在后端真的可用时**才运行：``sandbox-exec`` 在某些 macOS（虚拟化、MDM、
App 沙箱）与没有 bwrap 的 Linux 上无法应用策略，那种机器上跳过并说明原因，而不是
把"没跑到"写成"通过"。

本机（macOS 27）实测 ``sandbox_apply: Operation not permitted``，因此这几条在这里是
skipped；换一台允许沙箱的机器执行同一命令即可得到真实结论。
"""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from braid_coding_agent.sandbox.backend import SandboxUnavailableError, detect_backend
from braid_coding_agent.sandbox.operations import SandboxOperations
from braid_coding_agent.sandbox.policy import SandboxSettings


def require_backend() -> None:
    """没有可用后端就跳过，并把真实原因写进 skip 消息。"""
    try:
        detect_backend()
    except SandboxUnavailableError as exc:
        pytest.skip(f"本机没有可用的内核沙箱后端：{exc.reason}")


@pytest.fixture
def operations(workspace: Path) -> Iterator[SandboxOperations]:
    require_backend()
    yield SandboxOperations(
        SandboxSettings(mode="workspace-write", network="deny"),
        workspace=str(workspace),
        backend=detect_backend(),
    )


async def _run(ops: SandboxOperations, command: str, cwd: Path) -> tuple[int, str]:
    chunks: list[bytes] = []
    code = await ops.exec(
        command, str(cwd), on_data=chunks.append, timeout=30, signal=None, env=None
    )
    return code, b"".join(chunks).decode("utf-8", "replace")


async def test_write_inside_workspace_succeeds(
    operations: SandboxOperations, workspace: Path
) -> None:
    code, output = await _run(operations, "echo ok > inside.txt && cat inside.txt", workspace)
    assert code == 0, output
    assert (workspace / "inside.txt").read_text(encoding="utf-8").strip() == "ok"


async def test_write_outside_workspace_is_denied(
    operations: SandboxOperations, workspace: Path
) -> None:
    target = Path.home() / "braid-sandbox-probe.txt"
    code, output = await _run(operations, f"echo nope > {target}", workspace)
    assert code != 0, output
    assert not target.exists()


@pytest.mark.skipif(shutil.which("curl") is None, reason="需要 curl")
async def test_default_network_policy_blocks_egress(
    operations: SandboxOperations, workspace: Path
) -> None:
    code, output = await _run(operations, "curl -sS -m 5 https://example.com", workspace)
    assert code != 0, output


async def test_allowlisted_directory_makes_writes_succeed(workspace: Path) -> None:
    """把工作之外的目录写进 ``writable_paths`` 后，同一类写入就通过了。"""
    require_backend()
    target_dir = workspace / "shared"
    target_dir.mkdir()
    ops = SandboxOperations(
        SandboxSettings(mode="workspace-write", network="deny", writable_paths=(str(target_dir),)),
        workspace=str(workspace),
        backend=detect_backend(),
    )
    code, output = await _run(ops, f"echo allowed > {target_dir / 'a.txt'}", workspace)
    assert code == 0, output
    assert (target_dir / "a.txt").exists()
