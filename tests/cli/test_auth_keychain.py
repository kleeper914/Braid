"""``braid auth``：写入、查看、删除系统钥匙串里的 API Key（进程级）。

用真钥匙串（``keyring``），但先声明一个本次运行独占的 provider 名，结束时删掉：
断言因此不受开发机上的真实登录状态影响，也不会留下垃圾记录。
写入与删除用例要求机器上有可用的钥匙串后端；容器与无桌面会话的 Linux 会跳过。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from braid_coding_agent.credentials import SystemKeychain

ROOT = Path(__file__).resolve().parents[2]

#: 本次运行独占的 provider 名。真钥匙串里的账户名就是它。
PROVIDER = f"probe{uuid.uuid4().hex[:8]}"

#: 写入与删除都要落在真钥匙串上；容器与无桌面会话的机器没有可用后端。
requires_system_keychain = pytest.mark.skipif(
    not SystemKeychain().available, reason="这台机器没有可用的系统钥匙串后端"
)


def write(path: Path, document: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def run(tmp_path: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    # HOME 保持真实：系统钥匙串按它定位 login keychain，改掉之后写入会失败。
    # 全局配置目录仍然指到临时位置，配置这一层是隔离的。
    env = {
        **os.environ,
        "BRAID_AGENT_DIR": str(tmp_path / "home" / ".braid"),
        # 环境变量这一层留空：要让断言落在钥匙串上。
        f"{PROVIDER.upper()}_API_KEY": "",
    }
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env=env,
        timeout=60.0,
    )


@pytest.fixture
def project(tmp_path: Path) -> Iterator[Path]:
    """一份只声明本次 provider 的项目配置。"""
    config = write(
        tmp_path / "project" / ".braid" / "settings.json",
        {
            "providers": {
                PROVIDER: {
                    "base_url": "http://127.0.0.1:9/v1",
                    "env_key": f"{PROVIDER.upper()}_API_KEY",
                }
            },
            "models": {f"{PROVIDER}/local": {"context_window": 8192, "max_tokens": 1024}},
        },
    )
    yield config.parent.parent
    run(tmp_path, "auth", "logout", PROVIDER, "--cwd", str(config.parent.parent))


@requires_system_keychain
def test_login_status_logout_round_trip(tmp_path: Path, project: Path) -> None:
    login = run(
        tmp_path,
        "auth",
        "login",
        PROVIDER,
        "--key-stdin",
        "--cwd",
        str(project),
        stdin="probe-secret-value\n",
    )
    assert login.returncode == 0, login.stderr
    assert "已写入" in login.stdout
    # 密钥本身不出现在任何输出里。
    assert "probe-secret-value" not in login.stdout
    assert "probe-secret-value" not in login.stderr

    status = run(tmp_path, "auth", "status", "--cwd", str(project))
    assert status.returncode == 0, status.stderr
    assert f"{PROVIDER}" in status.stdout
    assert "Keyring" in status.stdout

    models = run(tmp_path, "models", "--cwd", str(project))
    assert models.returncode == 0, models.stderr
    # 有了钥匙串里的 Key，这家 provider 的模型不再标"不可用"。
    row = next(line for line in models.stdout.splitlines() if f"{PROVIDER}/local" in line)
    assert "不可用" not in row

    logout = run(tmp_path, "auth", "logout", PROVIDER, "--cwd", str(project))
    assert logout.returncode == 0, logout.stderr
    assert "已删除" in logout.stdout

    after = run(tmp_path, "models", "--cwd", str(project))
    row = next(line for line in after.stdout.splitlines() if f"{PROVIDER}/local" in line)
    assert row.endswith("不可用")


@requires_system_keychain
def test_logout_without_a_record_is_not_an_error(tmp_path: Path, project: Path) -> None:
    result = run(tmp_path, "auth", "logout", PROVIDER, "--cwd", str(project))

    assert result.returncode == 0, result.stderr
    assert "没有" in result.stdout and "这条记录" in result.stdout


def test_empty_key_writes_nothing(tmp_path: Path, project: Path) -> None:
    result = run(
        tmp_path, "auth", "login", PROVIDER, "--key-stdin", "--cwd", str(project), stdin="\n"
    )

    assert result.returncode == 1
    assert "Key 为空" in result.stderr


def test_placeholder_key_is_rejected(tmp_path: Path, project: Path) -> None:
    result = run(
        tmp_path,
        "auth",
        "login",
        PROVIDER,
        "--key-stdin",
        "--cwd",
        str(project),
        stdin="sk-replace-with-your-key\n",
    )

    assert result.returncode == 1
    assert "占位符" in result.stderr


def test_unknown_provider_is_rejected(tmp_path: Path, project: Path) -> None:
    result = run(
        tmp_path,
        "auth",
        "login",
        "nowhere",
        "--key-stdin",
        "--cwd",
        str(project),
        stdin="probe-secret-value\n",
    )

    assert result.returncode == 1
    assert "未知 provider: nowhere" in result.stderr


def test_login_needs_a_provider_name(tmp_path: Path, project: Path) -> None:
    result = run(tmp_path, "auth", "login", "--cwd", str(project))

    assert result.returncode == 1
    assert "需要一个 provider 名" in result.stderr


def test_help_lists_the_three_subcommands(tmp_path: Path) -> None:
    result = run(tmp_path, "auth", "--help")

    assert result.returncode == 0
    for word in ("status", "login", "logout"):
        assert word in result.stdout
