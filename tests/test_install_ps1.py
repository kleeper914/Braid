"""Windows 安装脚本的静态契约。"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "install.ps1"


def test_ps1_installs_uv_and_pins_the_package_version() -> None:
    text = SCRIPT.read_text(encoding="utf-8")

    assert "https://astral.sh/uv/install.ps1" in text
    assert "Invoke-RestMethod" in text
    assert "python install $PythonVersion" in text
    assert '"tool", "install", "--reinstall", "--force"' in text
    assert '"https://api.github.com/repos/$RepoSlug/releases/latest"' in text
    assert '"https://github.com/$RepoSlug/releases/download/$Tag"' in text
    assert "Get-FileHash" in text
    assert "$WheelPackages" in text
    assert '"--with", $wheel' in text
    assert "BRAID_REPO" in text


def test_ps1_preserves_isolation_and_reports_path_shadowing() -> None:
    text = SCRIPT.read_text(encoding="utf-8")

    assert "$env:UV_TOOL_BIN_DIR -or $env:UV_TOOL_DIR" in text
    assert "skipping PATH configuration and first-run setup" in text
    assert "braid on PATH resolves to" in text
    assert "uv tool uninstall" in text


def test_ps1_runs_setup_and_a_version_check_after_install() -> None:
    text = SCRIPT.read_text(encoding="utf-8")

    assert "& $Braid --version" in text
    assert "& $Braid setup" in text
    assert "braid doctor" in text
