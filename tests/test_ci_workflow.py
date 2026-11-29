"""CI 工作流契约：提交时跑的是本地同一条门禁。

流水线最容易失效的方式是"它其实在跑另一套检查"：少一条静态检查、把真实端点用例
也带上、或者依赖一个只在某台机器上存在的环境变量。这三个断言固定住可观察的部分：
触发条件、安装与检查命令、以及"没有密钥、没有联网用例"。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"


def _workflow() -> dict[str, Any]:
    assert WORKFLOW.is_file(), "仓库根缺少 .github/workflows/ci.yml"
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(data, dict), "ci.yml 的顶层必须是一个映射"
    return data


def _jobs(data: dict[str, Any]) -> dict[str, Any]:
    jobs = data.get("jobs")
    assert isinstance(jobs, dict) and jobs, "ci.yml 至少要有一个 job"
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


def test_workflow_triggers_on_push_and_pull_request() -> None:
    # YAML 把裸 `on` 读成布尔 True，两种写法都要接受。
    triggers = _workflow().get("on", _workflow().get(True))
    assert isinstance(triggers, dict)
    assert "push" in triggers
    assert "pull_request" in triggers


def test_every_job_installs_the_workspace_and_runs_the_gate() -> None:
    for name, job in _jobs(_workflow()).items():
        assert isinstance(job, dict), f"job {name} 不是映射"
        commands = _run_commands(job)
        assert any(command == "uv sync" for command in commands), f"job {name} 没有 uv sync"
        assert any(command == "make verify" for command in commands), (
            f"job {name} 没有跑 make verify：CI 应当与本地门禁是同一条命令"
        )


def test_workflow_keeps_network_tests_off_and_carries_no_secrets() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "-m network" not in text, "真实端点用例不能进 CI：它需要密钥与外部网络"
    assert "secrets." not in text, "CI 里不需要任何密钥"
    assert "api_key" not in text.lower()
