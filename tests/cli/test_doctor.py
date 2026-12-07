"""``braid doctor``：把安装状态查成可读的几行，并按严重程度给出退出码。

进程级用例断言用户看到的东西：缺凭证、坏配置、找不到的 MCP 命令各自以什么状态出现。
``--json`` 与"没有任何凭证"这一类无法在真钥匙串上制造的状态，用注入的环境与钥匙串
在进程内验证。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import braid_coding_agent.commands.doctor as doctor_module
from braid_coding_agent.commands.doctor import (
    Check,
    Environment,
    build_report,
    check_entry,
    check_python,
    collect_checks,
    format_report,
    report_json,
)

ROOT = Path(__file__).resolve().parents[2]
#: 去掉 braid 与 uv 的 PATH：``入口`` 这一项因此可预期。
CLEAN_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
PROVIDER = "probe"


class EmptyKeychain:
    """没有钥匙串的机器：``available`` 为假，读操作一律返回 ``None``。"""

    name = "无（测试注入）"
    available = False

    def get(self, provider_id: str) -> str | None:
        del provider_id
        return None

    def set(self, provider_id: str, secret: str) -> None:
        raise AssertionError("doctor 不该写钥匙串")

    def delete(self, provider_id: str) -> bool:
        raise AssertionError("doctor 不该删钥匙串记录")


def write(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")
    return path


def write_config(path: Path, document: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def run(
    tmp_path: Path,
    *args: str,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    base = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("BRAID_") and key not in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY")
    }
    base.update(
        {
            "PATH": CLEAN_PATH,
            "BRAID_AGENT_DIR": str(tmp_path / "home" / ".braid"),
        }
    )
    if env is not None:
        base.update(env)
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", "doctor", *args],
        capture_output=True,
        text=True,
        cwd=str(cwd or tmp_path),
        env=base,
        timeout=120.0,
    )


def project_with_provider(tmp_path: Path, *, document: dict[str, object] | None = None) -> Path:
    """一份只声明本次 provider 的项目配置；调用方给出 ``PROBE_API_KEY`` 的值。"""
    project = tmp_path / "project"
    write_config(
        project / ".braid" / "settings.json",
        document
        or {
            "providers": {
                PROVIDER: {
                    "base_url": "http://127.0.0.1:9/v1",
                    "env_key": "PROBE_API_KEY",
                }
            },
            "models": {f"{PROVIDER}/local": {"context_window": 8192, "max_tokens": 1024}},
        },
    )
    return project


def test_healthy_machine_exits_zero_and_reports_the_entry_point(tmp_path: Path) -> None:
    project = project_with_provider(tmp_path)

    result = run(tmp_path, "--cwd", str(project), env={"PROBE_API_KEY": "probe-secret-value"})

    assert result.returncode == 0, result.stdout + result.stderr
    assert "[ok] 凭证：probe：环境变量 PROBE_API_KEY" in result.stdout
    assert "[warn] 入口：" in result.stdout  # 测试用 PATH 里没有 braid
    assert "检查完成：" in result.stdout
    assert "0 项必须处理" in result.stdout
    # 密钥本身不出现在任何输出里。
    assert "probe-secret-value" not in result.stdout


def test_missing_default_model_is_a_hard_failure(tmp_path: Path) -> None:
    project = project_with_provider(
        tmp_path,
        document={
            "default_model": f"{PROVIDER}/does-not-exist",
            "providers": {
                PROVIDER: {
                    "base_url": "http://127.0.0.1:9/v1",
                    "env_key": "PROBE_API_KEY",
                }
            },
            "models": {f"{PROVIDER}/local": {"context_window": 8192, "max_tokens": 1024}},
        },
    )

    result = run(tmp_path, "--cwd", str(project), env={"PROBE_API_KEY": "value"})

    assert result.returncode == 1
    assert "[fail] 配置：default_model 里的 probe/does-not-exist 不在模型目录里" in result.stdout
    assert "braid config path" in result.stdout


def test_broken_config_fails_with_the_file_and_key(tmp_path: Path) -> None:
    project = project_with_provider(
        tmp_path,
        document={
            "providers": {
                PROVIDER: {
                    "base_url": "http://127.0.0.1:9/v1",
                    "env_key": "PROBE_API_KEY",
                    "base_urls": "typo",
                }
            },
            "models": {f"{PROVIDER}/local": {"context_window": 8192, "max_tokens": 1024}},
        },
    )

    result = run(tmp_path, "--cwd", str(project))

    assert result.returncode == 1
    assert "base_urls" in result.stdout
    assert str(project / ".braid" / "settings.json") in result.stdout
    assert "Traceback" not in result.stderr + result.stdout
    # 配置读不出来时仍然给出会话目录与终端的结论。
    assert "[fail] 配置：" in result.stdout
    assert "[ok] 会话目录：" in result.stdout


def test_missing_config_version_is_reported_as_current(tmp_path: Path) -> None:
    project = project_with_provider(tmp_path)

    result = run(tmp_path, "--cwd", str(project), env={"PROBE_API_KEY": "value"})

    assert result.returncode == 0, result.stdout
    assert "[ok] 项目配置：" in result.stdout
    assert "（版本 1）" in result.stdout


def test_missing_mcp_command_is_a_warning(tmp_path: Path) -> None:
    project = project_with_provider(tmp_path)
    write(
        tmp_path / "home" / ".braid" / "mcp.json",
        """
        {"mcpServers": {"ghost": {"command": "braid-does-not-exist-xyz"}}}
        """,
    )

    result = run(tmp_path, "--cwd", str(project), env={"PROBE_API_KEY": "value"})

    assert result.returncode == 0, result.stdout
    assert "[warn] MCP：ghost：命令 braid-does-not-exist-xyz 找不到" in result.stdout
    assert "mcp.json 里 ghost" in result.stdout


def test_json_output_matches_the_text_report(tmp_path: Path) -> None:
    project = project_with_provider(tmp_path)

    result = run(tmp_path, "--cwd", str(project), "--json", env={"PROBE_API_KEY": "value"})

    assert result.returncode == 0, result.stderr
    payload: dict[str, Any] = json.loads(result.stdout)
    assert payload["version"] == "0.1.1"
    assert payload["failed"] == 0
    statuses = {check["status"] for check in payload["checks"]}
    assert statuses <= {"ok", "warn", "fail", "info"}
    names = [check["name"] for check in payload["checks"]]
    assert "凭证" in names and "会话目录" in names
    assert payload["passed"] + payload["warned"] + payload["failed"] <= len(payload["checks"])


def test_no_credentials_at_all_is_a_failure(tmp_path: Path) -> None:
    project = project_with_provider(tmp_path)
    environment = Environment(
        agent_dir=tmp_path / "home" / ".braid",
        cwd=str(project),
        env={"PATH": CLEAN_PATH},
        python_version=(3, 12, 13),
        executable=sys.executable,
        platform=sys.platform,
        isatty=False,
        columns=80,
    )

    checks = collect_checks(environment, keychain=EmptyKeychain())
    report = build_report(environment, checks)

    assert report.failed == 1
    fail = next(check for check in report.checks if check.status == "fail")
    assert "没有任何可用的 provider 凭证" in fail.detail
    assert fail.hint is not None and "braid auth login" in fail.hint


def test_old_python_is_a_hard_failure() -> None:
    check = check_python((3, 11, 9), "/usr/bin/python3.11")

    assert check.status == "fail"
    assert "低于要求的 3.12" in check.detail
    assert check.hint is not None and "uv python install 3.12" in check.hint


def test_entry_warns_when_path_points_at_another_install(tmp_path: Path, monkeypatch: Any) -> None:
    install_bin = tmp_path / "install" / "bin"
    install_bin.mkdir(parents=True)
    (install_bin / "braid").write_text("#!/bin/sh\n", encoding="utf-8")
    shadow = tmp_path / "tmp-install" / "braid"
    shadow.parent.mkdir()
    shadow.write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setattr(sys, "executable", str(install_bin / "python3"))
    monkeypatch.setattr(doctor_module.shutil, "which", lambda *_, **__: str(shadow))
    monkeypatch.setattr(doctor_module, "installation_kind", lambda: ("installed", tmp_path))

    check = check_entry(
        Environment(
            agent_dir=tmp_path / ".braid",
            cwd=str(tmp_path),
            env={"PATH": str(shadow.parent)},
            python_version=(3, 12, 0),
            executable=str(install_bin / "python3"),
            platform="darwin",
            isatty=False,
            columns=80,
        )
    )

    assert check.status == "warn"
    assert "不是当前安装" in check.detail
    assert check.hint is not None and "shell 配置" in check.hint


def test_entry_accepts_the_current_install(tmp_path: Path, monkeypatch: Any) -> None:
    install_bin = tmp_path / "install" / "bin"
    install_bin.mkdir(parents=True)
    entry = install_bin / "braid"
    entry.write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setattr(sys, "executable", str(install_bin / "python3"))
    monkeypatch.setattr(doctor_module.shutil, "which", lambda *_, **__: str(entry))
    monkeypatch.setattr(doctor_module, "installation_kind", lambda: ("installed", tmp_path))

    check = check_entry(
        Environment(
            agent_dir=tmp_path / ".braid",
            cwd=str(tmp_path),
            env={"PATH": str(install_bin)},
            python_version=(3, 12, 0),
            executable=str(install_bin / "python3"),
            platform="darwin",
            isatty=False,
            columns=80,
        )
    )

    assert check.status == "ok"
    assert str(entry) in check.detail


def test_report_renders_hints_under_their_check() -> None:
    report = build_report(
        Environment(
            agent_dir=Path("/nonexistent"),
            cwd="/tmp",
            env={},
            python_version=(3, 12, 0),
            executable="/usr/bin/python3",
            platform="linux",
            isatty=False,
            columns=80,
        ),
        [
            Check("凭证", "warn", "probe：未配置", "运行 braid auth login probe"),
            Check("终端", "info", "不是交互终端"),
        ],
    )

    lines = format_report(report)

    assert "[warn] 凭证：probe：未配置" in lines
    assert any(line.strip() == "运行 braid auth login probe" for line in lines)
    assert "2 项必须处理" not in lines[-1]
    assert json.loads(report_json(report))["warned"] == 1
