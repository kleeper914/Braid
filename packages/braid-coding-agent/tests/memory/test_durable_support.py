"""可选包检测：已安装与未安装两种环境下的行为。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import braid_coding_agent
from braid_coding_agent.memory.durable_support import (
    DURABLE_ACTIONS,
    durable_available,
)


def test_durable_is_available_in_the_workspace() -> None:
    assert durable_available() is True
    assert {"extract", "extractions", "extraction", "candidates", "stats"} <= DURABLE_ACTIONS


def test_missing_durable_reports_install_hint(tmp_path: Path) -> None:
    module_path = Path(braid_coding_agent.__file__).parent / "memory" / "durable_support.py"
    script = (
        "import importlib.util\n"
        f"spec = importlib.util.spec_from_file_location('durable_probe', {str(module_path)!r})\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "print(module.durable_available())\n"
        "print(module.durable_unavailable_message())\n"
    )
    environment = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    result = subprocess.run(
        [sys.executable, "-S", "-c", script],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    available, message = result.stdout.splitlines()

    assert available == "False"
    assert "braid-durable" in message
    assert "uv sync --extra durable" in message
