"""``braid upgrade``：查索引、比较版本、按确认执行。

索引是 ``fixtures/pypi`` 里真起在回环地址上的服务器。进程级用例断言用户看到什么与
退出码，进程内用例固定版本解析与命令拼装——``uv tool install`` 本身只在手工实测里
执行，测试不会改动本机安装。
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from collections.abc import Iterator, Mapping
from io import StringIO
from pathlib import Path

import pytest
from packaging.version import Version
from pypi_index import PypiIndex

from braid_coding_agent.commands import CommandError
from braid_coding_agent.commands.doctor import installation_kind
from braid_coding_agent.commands.upgrade import (
    UPDATE_PENDING,
    Release,
    build_plan,
    check_python_requirement,
    describe,
    execute,
    index_url_for,
    latest_local_version,
    parse_release,
    plan_is_actionable,
)

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def index() -> Iterator[PypiIndex]:
    with PypiIndex() as server:
        yield server


def run(
    tmp_path: Path,
    *args: str,
    env: Mapping[str, str] | None = None,
    stdin: str = "",
) -> subprocess.CompletedProcess[str]:
    base = {key: value for key, value in os.environ.items() if not key.startswith("BRAID_")}
    base["BRAID_AGENT_DIR"] = str(tmp_path / "home" / ".braid")
    if env is not None:
        base.update(env)
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", "upgrade", *args],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env=base,
        timeout=120.0,
    )


def test_up_to_date_check_reports_and_exits_zero(tmp_path: Path, index: PypiIndex) -> None:
    index.version = "0.1.1"

    result = run(tmp_path, "--check", "--index", index.base)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "已是最新版本（0.1.1）" in result.stdout
    assert index.requests == ["/braid-coding-agent/json"]


def test_newer_version_check_exits_ten_and_shows_the_command(
    tmp_path: Path, index: PypiIndex
) -> None:
    index.version = "0.2.0"

    result = run(tmp_path, "--check", "--index", index.base)

    assert result.returncode == UPDATE_PENDING
    assert "当前 0.1.1，最新 0.2.0" in result.stdout
    assert "tool install --reinstall --force braid-coding-agent==0.2.0" in result.stdout


def test_without_yes_it_never_runs_uv() -> None:
    plan = build_plan(current=Version("0.1.0"), release=Release(Version("0.2.0"), None))
    out = StringIO()

    code = asyncio.run(execute(plan, assume_yes=False, out=out))

    assert code == UPDATE_PENDING
    assert "没有终端可以确认" in out.getvalue()
    assert "--yes" in out.getvalue()
    assert "执行：" not in out.getvalue()


def test_yes_in_a_source_checkout_refuses(tmp_path: Path, index: PypiIndex) -> None:
    kind, _ = installation_kind()
    if kind != "source":
        pytest.skip("这份用例只对源码可编辑安装成立")

    index.version = "0.2.0"
    result = run(tmp_path, "--yes", "--index", index.base)

    assert result.returncode == 1
    assert "源码可编辑安装" in result.stderr
    assert "uv sync" in result.stderr


def test_incompatible_requires_python_is_refused(tmp_path: Path, index: PypiIndex) -> None:
    index.version = "0.9.0"
    index.requires_python = ">=3.99"

    result = run(tmp_path, "--check", "--index", index.base)

    assert result.returncode == 1
    assert "要求 Python >=3.99" in result.stderr
    assert "0.1.1" in result.stderr


def test_unpublished_package_points_at_local_artifacts(tmp_path: Path, index: PypiIndex) -> None:
    index.forced_status = 404

    result = run(tmp_path, "--check", "--index", index.base)

    assert result.returncode == 1
    assert "索引里没有 braid-coding-agent" in result.stderr
    assert "--dist" in result.stderr


def test_server_error_is_reported_with_the_status(tmp_path: Path, index: PypiIndex) -> None:
    index.forced_status = 503

    result = run(tmp_path, "--check", "--index", index.base)

    assert result.returncode == 1
    assert "索引返回 503" in result.stderr


def test_dist_check_prints_the_local_install_command(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "braid_coding_agent-0.2.0-py3-none-any.whl").write_bytes(b"placeholder")

    result = run(tmp_path, "--check", "--dist", str(dist))

    assert result.returncode == UPDATE_PENDING
    assert f"--find-links {dist}" in result.stdout
    assert "tool install --reinstall --force" in result.stdout
    if installation_kind()[0] == "source":
        assert "源码可编辑安装" in result.stdout


def test_missing_dist_directory_is_a_usage_error(tmp_path: Path) -> None:
    result = run(tmp_path, "--check", "--dist", str(tmp_path / "nope"))

    assert result.returncode == 1
    assert "--dist 指向的目录不存在" in result.stderr


def test_index_url_is_joined_with_the_package_name() -> None:
    assert (
        index_url_for("https://pypi.org/pypi/") == "https://pypi.org/pypi/braid-coding-agent/json"
    )


def test_parse_release_reads_version_and_python_requirement() -> None:
    release = parse_release(
        {"info": {"version": "1.2.3", "requires_python": ">=3.12"}}, where="probe"
    )

    assert release.version == Version("1.2.3")
    assert release.requires_python == ">=3.12"


def test_parse_release_rejects_a_payload_without_version() -> None:
    with pytest.raises(CommandError, match=r"info\.version"):
        parse_release({"info": {}}, where="probe")


def test_check_python_requirement_accepts_the_current_interpreter() -> None:
    check_python_requirement(Release(Version("0.2.0"), ">=3.12"), "3.12.13")

    with pytest.raises(CommandError, match="要求 Python"):
        check_python_requirement(Release(Version("0.2.0"), ">=3.99"), "3.12.13")


def test_plan_and_description_agree_on_whether_an_update_exists() -> None:
    older = build_plan(current=Version("0.1.0"), release=Release(Version("0.2.0"), None))
    same = build_plan(current=Version("0.2.0"), release=Release(Version("0.2.0"), None))

    assert plan_is_actionable(older)
    assert older.command[-1] == "braid-coding-agent==0.2.0"
    assert not plan_is_actionable(same)
    assert describe(Version("0.2.0"), Version("0.2.0")) == "已是最新版本（0.2.0）"
    assert describe(Version("0.1.0"), Version("0.2.0")) == "当前 0.1.0，最新 0.2.0"


def test_latest_local_version_reads_the_wheel_name(tmp_path: Path) -> None:
    (tmp_path / "braid_coding_agent-0.3.1-py3-none-any.whl").write_bytes(b"placeholder")

    assert latest_local_version(tmp_path) == Version("0.3.1")


def test_latest_local_version_requires_a_wheel(tmp_path: Path) -> None:
    with pytest.raises(CommandError, match="没有 braid_coding_agent"):
        latest_local_version(tmp_path)
