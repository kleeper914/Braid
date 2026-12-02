"""发布工作流契约：标签、Trusted Publishing、资产与安装验证。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"


def _workflow() -> dict[str, Any]:
    assert WORKFLOW.is_file(), "仓库根缺少 .github/workflows/release.yml"
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _jobs(data: dict[str, Any]) -> dict[str, Any]:
    jobs = data.get("jobs")
    assert isinstance(jobs, dict)
    return jobs


def _run_text(job: dict[str, Any]) -> str:
    commands: list[str] = []
    for step in job.get("steps", []):
        assert isinstance(step, dict)
        name = step.get("name")
        if isinstance(name, str):
            commands.append(name)
        run = step.get("run")
        if isinstance(run, str):
            commands.append(run)
    return "\n".join(commands)


def test_release_runs_on_version_tags_with_trusted_publishing() -> None:
    data = _workflow()
    triggers = data.get("on", data.get(True))
    assert triggers == {"push": {"tags": ["v*"]}}
    permissions = data.get("permissions")
    assert permissions["contents"] == "write"
    assert permissions["id-token"] == "write"

    release = _jobs(data)["release"]
    assert release["environment"]["name"] == "pypi"
    text = _run_text(release)
    assert text.count("--trusted-publishing always") == 2


def test_release_checks_the_tag_and_publishes_dependencies_first() -> None:
    text = _run_text(_jobs(_workflow())["release"])
    tag_check = text.index('make release-check TAG="$GITHUB_REF_NAME"')
    dependencies = text.index("发布四个依赖包")
    top_level = text.index("发布顶层包")

    assert tag_check < dependencies < top_level
    dependency_command = text[dependencies:top_level]
    for package in ("braid_ai-", "braid_agent-", "braid_mcp-", "braid_tui-"):
        assert package in dependency_command
    assert "braid_coding_agent-" in text[top_level:]


def test_release_uploads_installers_and_checksums() -> None:
    release = _jobs(_workflow())["release"]
    upload = next(
        step for step in release["steps"] if step.get("uses") == "softprops/action-gh-release@v2"
    )
    files = upload["with"]["files"]

    for name in ("install.sh", "install.ps1", "SHA256SUMS", "dist/*.whl", "dist/*.tar.gz"):
        assert name in files


def test_clean_runners_use_the_same_one_line_install_and_faux_request() -> None:
    data = _workflow()
    smoke = _jobs(data)["install-smoke"]
    assert smoke["strategy"]["matrix"]["os"] == ["ubuntu-latest", "macos-latest"]
    text = _run_text(smoke)

    assert 'releases/latest/download/install.sh" | bash' in text
    assert "braid --version" in text
    assert "braid setup" in text
    assert "braid -p --model faux/faux-1" in text
    assert "-m network" not in text


def test_install_smoke_passes_isolated_agent_dir_at_step_level() -> None:
    smoke = _jobs(_workflow())["install-smoke"]
    job_env = smoke.get("env") or {}
    assert not any("runner." in str(value) for value in job_env.values())

    for name in ("一句话安装", "验证安装、初始化与 faux 请求"):
        step = next(step for step in smoke["steps"] if step.get("name") == name)
        assert step["env"]["BRAID_AGENT_DIR"] == "${{ runner.temp }}/braid-agent"
