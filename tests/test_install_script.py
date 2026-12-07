"""一键安装脚本的进程级契约。

用假的 ``uv``、``braid``、``curl`` 与 ``uname`` 跑真实 shell 脚本，覆盖环境检测、
最新 Release Tag 解析、wheel 下载、SHA-256 校验、本地产物安装、PATH 配置与安装验证。
测试不访问网络，也不碰用户目录。
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "install.sh"

WHEELS = (
    "braid_ai-0.1.0-py3-none-any.whl",
    "braid_agent-0.1.0-py3-none-any.whl",
    "braid_coding_agent-0.1.0-py3-none-any.whl",
    "braid_durable-0.1.0-py3-none-any.whl",
    "braid_mcp-0.1.0-py3-none-any.whl",
    "braid_tui-0.1.0-py3-none-any.whl",
)


def write_executable(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fake_uv(bin_dir: Path) -> None:
    write_executable(
        bin_dir / "uv",
        """#!/bin/sh
printf '%s\\n' "$*" >> "$UV_LOG"
case "$1 $2" in
  "tool dir") printf '%s\\n' "$FAKE_TOOL_BIN" ;;
esac
exit 0
""",
    )


def fake_braid(tool_bin: Path) -> None:
    write_executable(
        tool_bin / "braid",
        """#!/bin/sh
printf '%s\\n' "$*" >> "$BRAID_LOG"
if [ "$1" = "--version" ]; then
  printf 'braid 0.1.0\\n'
fi
if [ "$1" = "setup" ]; then
  printf 'setup ok\\n'
fi
exit 0
""",
    )


def fake_curl(bin_dir: Path) -> None:
    write_executable(
        bin_dir / "curl",
        """#!/bin/sh
printf '%s\\n' "$*" >> "$CURL_LOG"
for arg in "$@"; do
  if [ "$arg" = "%{url_effective}" ]; then
    printf '%s\\n' "${FAKE_LATEST_URL:-}"
    exit 0
  fi
done
dest=""
prev=""
last=""
for arg in "$@"; do
  if [ "$prev" = "-o" ]; then
    dest="$arg"
  fi
  prev="$arg"
  last="$arg"
done
case "$last" in
  *astral.sh/uv/install.sh)
    mkdir -p "$HOME/.local/bin"
    cp "$FAKE_UV_SOURCE" "$HOME/.local/bin/uv"
    chmod +x "$HOME/.local/bin/uv"
    exit 0
    ;;
esac
name="${last##*/}"
source="${FAKE_RELEASE_DIR:-}/$name"
if [ -n "${FAKE_RELEASE_DIR:-}" ] && [ -f "$source" ]; then
  cp "$source" "$dest"
  exit 0
fi
echo "curl: 404 $last" >&2
exit 22
""",
    )


def make_dist(path: Path) -> Path:
    path.mkdir()
    for name in WHEELS:
        (path / name).write_bytes(name.encode("utf-8"))
    return path


def make_release(path: Path, *, bad_wheel: str = "") -> Path:
    path.mkdir()
    lines: list[str] = []
    for name in WHEELS:
        file = path / name
        file.write_bytes(name.encode("utf-8"))
        digest = "0" * 64 if name == bad_wheel else sha256(file)
        lines.append(f"{digest}  {name}")
    sdist = path / "braid_coding_agent-0.1.0.tar.gz"
    sdist.write_bytes(b"sdist")
    lines.append(f"{sha256(sdist)}  {sdist.name}")
    (path / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def base_env(tmp_path: Path) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("BRAID_", "UV_", "UV_TOOL_", "TMPDIR"))
    }
    env["HOME"] = str(tmp_path / "home")
    env["TMPDIR"] = str(tmp_path / "tmp")
    env["UV_LOG"] = str(tmp_path / "uv.log")
    env["BRAID_LOG"] = str(tmp_path / "braid.log")
    env["CURL_LOG"] = str(tmp_path / "curl.log")
    env["FAKE_TOOL_BIN"] = str(tmp_path / "tool-bin")
    env["FAKE_RELEASE_DIR"] = str(tmp_path / "release")
    env["FAKE_LATEST_URL"] = "https://github.com/kleeper914/braid/releases/tag/v0.1.0"
    return env


def prepare(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tool_bin = tmp_path / "tool-bin"
    tool_bin.mkdir()
    (tmp_path / "tmp").mkdir()
    fake_uv(bin_dir)
    fake_curl(bin_dir)
    fake_braid(tool_bin)
    env = base_env(tmp_path)
    env["PATH"] = f"{bin_dir}:{os.defpath}"
    return bin_dir, tool_bin, env


def logs(tmp_path: Path, name: str) -> list[str]:
    path = tmp_path / name
    if not path.exists():
        return []
    return path.read_text(encoding="utf-8").splitlines()


def test_installer_comments_and_messages_use_english() -> None:
    for path in (INSTALL, ROOT / "install.ps1"):
        assert re.search(r"[\u4e00-\u9fff]", path.read_text(encoding="utf-8")) is None


def run_piped(work: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash"],
        input=INSTALL.read_text(encoding="utf-8"),
        capture_output=True,
        text=True,
        cwd=str(work),
        env=env,
        timeout=60.0,
    )


def test_piped_install_downloads_latest_release_wheels_and_verifies(
    tmp_path: Path,
) -> None:
    _, _, env = prepare(tmp_path)
    release = make_release(tmp_path / "release")
    env["FAKE_RELEASE_DIR"] = str(release)
    work = tmp_path / "work"
    work.mkdir()
    local = make_dist(work / "dist")

    result = run_piped(work, env)

    assert result.returncode == 0, result.stderr
    assert "Installing from GitHub Release v0.1.0" in result.stdout
    curl_log = "\n".join(logs(tmp_path, "curl.log"))
    assert "releases/latest" in curl_log
    assert "/releases/download/v0.1.0/SHA256SUMS" in curl_log
    for name in WHEELS:
        assert name in curl_log
    install = next(call for call in logs(tmp_path, "uv.log") if call.startswith("tool install"))
    assert "--with" in install
    for name in WHEELS:
        assert name in install
    assert str(local) not in install
    assert "--version" in logs(tmp_path, "braid.log")
    assert "setup" in logs(tmp_path, "braid.log")
    assert not list((tmp_path / "tmp").iterdir())


def test_piped_install_uses_braid_version_instead_of_latest(tmp_path: Path) -> None:
    _, _, env = prepare(tmp_path)
    env["BRAID_VERSION"] = "v0.2.0"
    env["FAKE_RELEASE_DIR"] = str(make_release(tmp_path / "release"))
    work = tmp_path / "work"
    work.mkdir()

    result = run_piped(work, env)

    assert result.returncode == 0, result.stderr
    curl_log = "\n".join(logs(tmp_path, "curl.log"))
    assert "/releases/download/v0.2.0/SHA256SUMS" in curl_log
    assert "releases/latest" not in curl_log


def test_remote_install_rejects_a_bad_checksum(tmp_path: Path) -> None:
    _, _, env = prepare(tmp_path)
    env["FAKE_RELEASE_DIR"] = str(make_release(tmp_path / "release", bad_wheel=WHEELS[0]))
    work = tmp_path / "work"
    work.mkdir()

    result = run_piped(work, env)

    assert result.returncode == 1
    assert "Checksum mismatch" in result.stderr
    assert not any(call.startswith("tool install") for call in logs(tmp_path, "uv.log"))


def test_latest_release_redirect_must_point_to_a_version_tag(tmp_path: Path) -> None:
    _, _, env = prepare(tmp_path)
    env["FAKE_RELEASE_DIR"] = str(make_release(tmp_path / "release"))
    env["FAKE_LATEST_URL"] = "https://github.com/kleeper914/braid/releases/latest"
    work = tmp_path / "work"
    work.mkdir()

    result = run_piped(work, env)

    assert result.returncode == 1
    assert "Could not resolve a release tag" in result.stderr
    assert not any(call.startswith("tool install") for call in logs(tmp_path, "uv.log"))


def test_unsupported_platform_is_rejected_before_uv(tmp_path: Path) -> None:
    bin_dir, _, env = prepare(tmp_path)
    write_executable(
        bin_dir / "uname",
        """#!/bin/sh
if [ "$1" = "-s" ]; then
  printf 'FreeBSD\\n'
else
  printf 'x86_64\\n'
fi
""",
    )
    work = tmp_path / "work"
    work.mkdir()

    result = run_piped(work, env)

    assert result.returncode == 1
    assert "Unsupported operating system" in result.stderr
    assert logs(tmp_path, "uv.log") == []


def test_unsupported_architecture_is_rejected_before_uv(tmp_path: Path) -> None:
    bin_dir, _, env = prepare(tmp_path)
    write_executable(
        bin_dir / "uname",
        """#!/bin/sh
if [ "$1" = "-s" ]; then
  printf 'Darwin\\n'
else
  printf 'riscv64\\n'
fi
""",
    )
    work = tmp_path / "work"
    work.mkdir()

    result = run_piped(work, env)

    assert result.returncode == 1
    assert "Unsupported processor architecture" in result.stderr
    assert logs(tmp_path, "uv.log") == []


def test_local_install_uses_the_built_wheels(tmp_path: Path) -> None:
    _, _, env = prepare(tmp_path)
    dist = make_dist(tmp_path / "dist")

    result = subprocess.run(
        ["bash", str(INSTALL), str(dist)],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        env=env,
        timeout=60.0,
    )

    assert result.returncode == 0, result.stderr
    install = next(call for call in logs(tmp_path, "uv.log") if call.startswith("tool install"))
    for name in WHEELS:
        assert str(dist / name) in install
    assert "Installing from local artifacts" in result.stdout
    assert "releases/latest" not in "\n".join(logs(tmp_path, "curl.log"))


def test_local_install_rejects_a_wheel_with_a_wrong_checksum(tmp_path: Path) -> None:
    _, _, env = prepare(tmp_path)
    dist = make_dist(tmp_path / "dist")
    lines = []
    for index, name in enumerate(WHEELS):
        digest = sha256(dist / name)
        if index == 0:
            digest = "0" * 64
        lines.append(f"{digest}  {name}")
    (dist / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")

    result = subprocess.run(
        ["bash", str(INSTALL), str(dist)],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        env=env,
        timeout=60.0,
    )

    assert result.returncode == 1
    assert "Checksum mismatch" in result.stderr
    assert not any(call.startswith("tool install") for call in logs(tmp_path, "uv.log"))


def test_local_install_warns_when_another_braid_shadows_the_new_entry(
    tmp_path: Path,
) -> None:
    bin_dir, _, env = prepare(tmp_path)
    write_executable(bin_dir / "braid", "#!/bin/sh\nexit 0\n")
    dist = make_dist(tmp_path / "dist")
    env["LC_ALL"] = "C"
    env["LANG"] = "C"

    result = subprocess.run(
        ["bash", str(INSTALL), str(dist)],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        env=env,
        timeout=60.0,
    )

    assert result.returncode == 0, result.stderr
    assert "may shadow the new version" in result.stdout


def test_missing_uv_is_installed_into_the_user_directory(tmp_path: Path) -> None:
    tool_bin = tmp_path / "tool-bin"
    tool_bin.mkdir()
    (tmp_path / "tmp").mkdir()
    fake_braid(tool_bin)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_curl(bin_dir)
    uv_source = tmp_path / "uv-source"
    write_executable(
        uv_source,
        """#!/bin/sh
printf '%s\\n' "$*" >> "$UV_LOG"
case "$1 $2" in
  "tool dir") printf '%s\\n' "$FAKE_TOOL_BIN" ;;
esac
exit 0
""",
    )
    env = base_env(tmp_path)
    env["PATH"] = f"{bin_dir}:{os.defpath}"
    env["FAKE_UV_SOURCE"] = str(uv_source)
    env["FAKE_RELEASE_DIR"] = str(make_release(tmp_path / "release"))
    work = tmp_path / "work"
    work.mkdir()

    result = run_piped(work, env)

    assert result.returncode == 0, result.stderr
    assert "uv was not found" in result.stdout
    curl_log = (tmp_path / "curl.log").read_text(encoding="utf-8")
    assert "https://astral.sh/uv/install.sh" in curl_log
    assert "python install 3.12" in logs(tmp_path, "uv.log")
