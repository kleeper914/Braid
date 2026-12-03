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
    assert triggers["push"] == {"tags": ["v*"]}
    permissions = data.get("permissions")
    assert permissions["contents"] == "write"
    assert permissions["id-token"] == "write"

    release = _jobs(data)["release"]
    assert release["environment"]["name"] == "pypi"
    text = _run_text(release)
    assert text.count("--trusted-publishing always") == 5


def test_release_can_be_dispatched_for_an_existing_tag() -> None:
    data = _workflow()
    triggers = data.get("on", data.get(True))
    version = triggers["workflow_dispatch"]["inputs"]["version"]
    assert version["required"] is True
    assert version["default"] == "v0.1.0"

    assert data["env"]["RELEASE_TAG"] == (
        "${{ github.event_name == 'workflow_dispatch' && inputs.version || github.ref_name }}"
    )
    jobs = _jobs(data)
    for name in ("release", "install-smoke"):
        checkout = jobs[name]["steps"][0]
        assert checkout["uses"] == "actions/checkout@v4"
        assert "ref" not in checkout.get("with", {})

    release = jobs["release"]
    text = _run_text(release)
    assert 'make release-check TAG="$RELEASE_TAG"' in text
    assert '--tag "$RELEASE_TAG"' in text
    assert "GITHUB_REF_NAME" not in text


def test_release_checks_the_tag_and_publishes_dependencies_first() -> None:
    release = _jobs(_workflow())["release"]
    text = _run_text(release)
    tag_check = text.index('make release-check TAG="$RELEASE_TAG"')
    dependencies = text.index("发布 braid-ai")
    top_level = text.index("发布顶层包")

    assert tag_check < dependencies < top_level

    expected = {
        "braid-ai": "braid_ai-",
        "braid-agent": "braid_agent-",
        "braid-mcp": "braid_mcp-",
        "braid-tui": "braid_tui-",
    }
    for package, stem in expected.items():
        step = next(step for step in release["steps"] if step.get("name") == f"发布 {package}")
        assert f"dist/{stem}*" in step["run"]

    top = next(step for step in release["steps"] if step.get("name") == "发布顶层包")
    assert "dist/braid_coding_agent-*" in top["run"]


def test_release_uploads_installers_and_checksums() -> None:
    release = _jobs(_workflow())["release"]
    upload = next(
        step for step in release["steps"] if step.get("uses") == "softprops/action-gh-release@v2"
    )
    assert upload["with"]["tag_name"] == "${{ env.RELEASE_TAG }}"
    files = upload["with"]["files"]

    for name in ("install.sh", "install.ps1", "SHA256SUMS", "dist/*.whl", "dist/*.tar.gz"):
        assert name in files


def test_clean_runners_use_the_same_one_line_install_and_faux_request() -> None:
    data = _workflow()
    smoke = _jobs(data)["install-smoke"]
    assert smoke["strategy"]["matrix"]["os"] == ["ubuntu-latest", "macos-latest"]
    text = _run_text(smoke)

    assert 'releases/download/${RELEASE_TAG}/install.sh" | bash' in text
    assert "braid --version" in text
    assert "braid setup" in text
    assert "braid -p --model faux/faux-1" in text
    assert "-m network" not in text


def test_install_smoke_uses_runner_temp_for_agent_dir() -> None:
    smoke = _jobs(_workflow())["install-smoke"]
    assert "${{ runner." not in str(smoke)

    for name in ("一句话安装", "验证安装、初始化与 faux 请求"):
        step = next(step for step in smoke["steps"] if step.get("name") == name)
        assert 'export BRAID_AGENT_DIR="$RUNNER_TEMP/braid-agent"' in step["run"]
