"""质量工作流契约：提交快速检查、每日全量测试与标签发布。"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
CI = WORKFLOWS / "ci.yml"
FULL_TESTS = WORKFLOWS / "full-tests.yml"
RELEASE = WORKFLOWS / "release.yml"
MAKEFILE = ROOT / "Makefile"


def _workflow(path: Path) -> dict[str, Any]:
    assert path.is_file(), f"缺少工作流 {path.relative_to(ROOT)}"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path.name} 的顶层必须是一个映射"
    return data


def _triggers(data: dict[str, Any]) -> dict[str, Any]:
    triggers = data.get("on", data.get(True))
    assert isinstance(triggers, dict)
    return triggers


def _jobs(data: dict[str, Any]) -> dict[str, Any]:
    jobs = data.get("jobs")
    assert isinstance(jobs, dict) and jobs, "工作流至少要有一个 job"
    return jobs


def _run_commands(job: dict[str, Any]) -> list[str]:
    """收集一个 job 里所有 ``run:`` 文本，按出现顺序。"""
    commands: list[str] = []
    steps = job.get("steps") or []
    assert isinstance(steps, list)
    for step in steps:
        assert isinstance(step, dict)
        run = step.get("run")
        if isinstance(run, str):
            commands.append(run.strip())
    return commands


def _job_text(job: dict[str, Any]) -> str:
    parts: list[str] = []
    for step in job.get("steps", []):
        parts.append(str(step.get("name", "")))
        run = step.get("run")
        if isinstance(run, str):
            parts.append(run.strip())
    return "\n".join(parts)


def test_push_ci_runs_fast_checks_only_on_linux() -> None:
    data = _workflow(CI)
    triggers = _triggers(data)
    assert "push" in triggers
    assert "pull_request" in triggers

    jobs = _jobs(data)
    assert set(jobs) == {"fast", "platform"}
    fast = jobs["fast"]
    assert fast["runs-on"] == "ubuntu-latest"
    assert "strategy" not in fast
    commands = _run_commands(fast)
    assert "uv sync --frozen" in commands
    assert "make fast-check" in commands
    assert all("make verify" not in command for command in commands)

    platform = jobs["platform"]
    assert platform["runs-on"] == "macos-latest"
    assert "strategy" not in platform
    assert "make platform-check" in _run_commands(platform)
    assert "ubuntu-latest" not in str(platform)


def test_ci_branch_push_does_not_duplicate_release_tag_runs() -> None:
    triggers = _triggers(_workflow(CI))
    assert triggers["push"] == {"branches": ["**"]}


def test_fast_ci_installs_the_linux_sandbox_backend() -> None:
    fast = _jobs(_workflow(CI))["fast"]
    text = _job_text(fast)
    assert "bubblewrap" in text
    assert "sudo apt-get install --yes bubblewrap" in text


def test_fast_workflows_keep_network_tests_off_and_carry_no_secrets() -> None:
    for path in (CI, FULL_TESTS):
        text = path.read_text(encoding="utf-8")
        assert "-m network" not in text, f"{path.name} 不能运行真实端点用例"
        assert "secrets." not in text, f"{path.name} 不需要任何密钥"
        assert "api_key" not in text.lower(), f"{path.name} 不能携带 API Key"


def test_full_tests_run_daily_manually_and_before_release() -> None:
    triggers = _triggers(_workflow(FULL_TESTS))
    schedule = triggers["schedule"]
    assert schedule == [{"cron": "0 18 * * *"}]
    assert "workflow_dispatch" in triggers
    assert "workflow_call" in triggers


def test_full_tests_run_the_full_gate_on_both_platforms() -> None:
    data = _workflow(FULL_TESTS)
    job = _jobs(data)["verify"]
    assert job["strategy"]["matrix"]["os"] == ["ubuntu-latest", "macos-latest"]
    commands = _run_commands(job)
    assert "uv sync --frozen" in commands
    assert "make verify" in commands


def test_release_waits_for_full_tests_before_publishing() -> None:
    data = _workflow(RELEASE)
    jobs = _jobs(data)

    assert jobs["full-tests"]["uses"] == "./.github/workflows/full-tests.yml"
    release = jobs["release"]
    assert "full-tests" in release["needs"]
    assert all("make verify" not in command for command in _run_commands(release))

    text = _job_text(release)
    assert text.count("--trusted-publishing always") == 6
    assert "make smoke" in text
    assert text.index('make release-check TAG="$RELEASE_TAG"') < text.index("发布 braid-ai")
    assert text.index("发布 braid-ai") < text.index("发布顶层包")


def test_release_declares_trusted_publishing_and_the_pypi_environment() -> None:
    data = _workflow(RELEASE)
    permissions = data.get("permissions")
    assert permissions["contents"] == "write"
    assert permissions["id-token"] == "write"

    release = _jobs(data)["release"]
    assert release["environment"]["name"] == "pypi"
    assert release["environment"]["url"] == "https://pypi.org/project/braid-coding-agent/"


def test_release_checks_the_tag_before_dependencies_and_uses_exact_artifacts() -> None:
    release = _jobs(_workflow(RELEASE))["release"]
    text = _job_text(release)
    assert 'make release-check TAG="$RELEASE_TAG"' in text
    assert '--tag "$RELEASE_TAG"' in text
    assert "GITHUB_REF_NAME" not in text

    expected = (
        ("发布 braid-ai", "braid_ai-"),
        ("发布 braid-agent", "braid_agent-"),
        ("发布 braid-mcp", "braid_mcp-"),
        ("发布 braid-tui", "braid_tui-"),
        ("发布 braid-durable", "braid_durable-"),
        ("发布顶层包", "braid_coding_agent-"),
    )
    names = [step.get("name") for step in release["steps"]]
    positions = []
    for step_name, stem in expected:
        step = next(step for step in release["steps"] if step.get("name") == step_name)
        assert f"dist/{stem}*" in step["run"]
        positions.append(names.index(step_name))
    assert positions == sorted(positions)


def test_release_keeps_tag_dispatch_and_install_verification() -> None:
    data = _workflow(RELEASE)
    triggers = _triggers(data)
    assert triggers["push"] == {"tags": ["v*"]}
    version = triggers["workflow_dispatch"]["inputs"]["version"]
    assert version["required"] is True
    assert version["default"] == "v0.1.1"
    assert data["env"]["RELEASE_TAG"] == (
        "${{ github.event_name == 'workflow_dispatch' && inputs.version || github.ref_name }}"
    )

    jobs = _jobs(data)
    for name in ("release", "install-smoke"):
        checkout = jobs[name]["steps"][0]
        assert checkout["uses"] == "actions/checkout@v4"
        assert "ref" not in checkout.get("with", {})

    smoke = jobs["install-smoke"]
    assert smoke["strategy"]["matrix"]["os"] == ["ubuntu-latest", "macos-latest"]
    text = _job_text(smoke)
    assert 'releases/download/${RELEASE_TAG}/install.sh" | bash' in text
    assert "braid --version" in text
    assert "braid setup" in text
    assert "braid -p --model faux/faux-1" in text
    assert "${{ runner." not in str(smoke)
    assert 'export BRAID_AGENT_DIR="$RUNNER_TEMP/braid-agent"' in text


def test_release_uploads_packages_and_installers() -> None:
    release = _jobs(_workflow(RELEASE))["release"]
    upload = next(
        step for step in release["steps"] if step.get("uses") == "softprops/action-gh-release@v2"
    )
    assert upload["with"]["tag_name"] == "${{ env.RELEASE_TAG }}"
    files = upload["with"]["files"]
    for name in ("install.sh", "install.ps1", "SHA256SUMS", "dist/*.whl", "dist/*.tar.gz"):
        assert name in files


def test_makefile_exposes_the_layered_verification_targets() -> None:
    text = MAKEFILE.read_text(encoding="utf-8")
    for target in (
        "verify",
        "fast-check",
        "platform-check",
        "test-fast",
        "test-sandbox-linux",
        "test-sandbox-macos",
        "test-integration",
        "test-slow",
    ):
        assert f"{target}:" in text, f"Makefile 缺少 {target}"
    assert "verify: lint fmt-check test-all" in text
    assert "fast-check: lint fmt-check test-fast test-sandbox-linux" in text
    assert "platform-check: test-sandbox-macos" in text
    assert "not slow and not integration and not sandbox and not network" in text
    assert "-n $(PYTEST_WORKERS)" in text


def test_macos_platform_check_runs_only_seatbelt_coverage() -> None:
    text = MAKEFILE.read_text(encoding="utf-8")
    target = text.split("test-sandbox-macos:", 1)[1].split("\n\n", 1)[0]
    assert "test_backend.py" in target
    assert "test_seatbelt_profile.py" in target
    assert "test_sandbox_enforcement.py" in target
    assert "test_sandbox_operations.py" in target
    assert "-k seatbelt" in target
    assert "test_bubblewrap_argv.py" not in target
    assert "test_policy.py" not in target
    assert "test_proxy.py" not in target


def test_pytest_registers_all_layer_markers_and_xdist() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    options = config["tool"]["pytest"]["ini_options"]
    markers = options["markers"]
    for name in ("slow", "integration", "sandbox", "network"):
        assert any(marker.startswith(f"{name}:") for marker in markers), f"缺少 {name} 标记"

    dev = config["dependency-groups"]["dev"]
    assert any(dependency.startswith("pytest-xdist") for dependency in dev)
