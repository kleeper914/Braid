"""后端探测：这台机器到底能不能把进程关进笼子。

探测**不是** ``shutil.which``。macOS 27 上 ``/usr/bin/sandbox-exec`` 还在，但应用任何
profile 都直接返回 ``sandbox_apply: Operation not permitted``（虚拟化环境、MDM 策略与
App Sandbox 都会造成这一结果）；Linux 上 ``bwrap`` 装好了却因为不允许非特权用户命名空间
而失败的情况同样常见。只查文件存在，等于把「沙箱已经生效」这句话变成一句谎。

所以每个后端都要跑一次真实的最小调用：

- macOS：``sandbox-exec -p "(version 1)(allow default)" /usr/bin/true``
- Linux：``bwrap --unshare-user --unshare-net --ro-bind / / /bin/true``

失败时 :class:`SandboxUnavailableError` 带上后端名、原始错误与可执行的修复建议。
调用方（CLI）把它翻成退出码 1——**不允许静默退回无沙箱执行**，那会让用户以为自己在
沙箱里，而实际上没有。
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NoReturn

from braid_coding_agent.sandbox.policy import BackendName

#: 探测超时（秒）。正常机器上是毫秒级；卡住说明系统调用在等一个不会来的应答。
PROBE_TIMEOUT_SECONDS = 10.0


class SandboxUnavailableError(RuntimeError):
    """请求了内核沙箱，但这台机器给不出来。CLI 用它作为启动失败的原因。"""

    def __init__(self, *, backend: str, reason: str, hint: str) -> None:
        super().__init__(reason)
        self.backend = backend
        self.reason = reason
        self.hint = hint

    def message(self) -> str:
        """给用户看的一行结论 + 一段修复建议。"""
        return f"沙箱不可用（{self.backend}）：{self.reason}\n修复方式：{self.hint}"


@dataclass(slots=True, frozen=True)
class SandboxBackend:
    """一个可用的后端。``executable`` 是最终执行的绝对路径。"""

    name: Literal["seatbelt", "bubblewrap"]
    executable: str

    def probe(self) -> str | None:
        """再探一次（幂等）。返回 ``None`` 表示可用，否则是不可用原因。"""
        if self.name == "seatbelt":
            return probe_seatbelt(self.executable)
        return probe_bubblewrap(self.executable)


def probe_seatbelt(executable: str) -> str | None:
    """用最小 profile 起一个 ``true``。失败原因取 stderr 的第一行有用信息。"""
    return _run_probe(executable, ["-p", "(version 1)(allow default)", "/usr/bin/true"], "seatbelt")


def probe_bubblewrap(executable: str) -> str | None:
    """按 Codex 的探测方式起一个 ``/bin/true``：同时验证 bwrap 与用户命名空间。"""
    return _run_probe(
        executable,
        ["--unshare-user", "--unshare-net", "--ro-bind", "/", "/", "/bin/true"],
        "bubblewrap",
    )


def _run_probe(executable: str, argv: list[str], backend: str) -> str | None:
    try:
        # 固定 argv，无 shell 展开，不引入注入面。
        completed = subprocess.run(
            [executable, *argv],
            capture_output=True,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"{executable} 在 {PROBE_TIMEOUT_SECONDS:g} 秒内没有返回（{backend} 探测超时）"
    except OSError as exc:
        return f"无法执行 {executable}：{exc}"
    if completed.returncode == 0:
        return None
    stderr = completed.stderr.decode("utf-8", "replace").strip()
    detail = _first_meaningful_line(stderr) or f"退出码 {completed.returncode}"
    return f"{Path(executable).name} 探测失败：{detail}"


def _first_meaningful_line(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def detect_backend(
    preferred: BackendName = "auto",
    *,
    platform: str | None = None,
    executable: str | None = None,
) -> SandboxBackend:
    """挑一个能用的后端；一个都没有时抛 :class:`SandboxUnavailableError`。

    ``auto`` 只按当前平台试它自己的那一个：跨平台的候选（在 macOS 上找 bwrap）没有
    意义，两个平台的隔离语义差别大到不能互换。
    """
    current = platform if platform is not None else sys.platform
    if current.startswith("win"):
        raise SandboxUnavailableError(
            backend="windows",
            reason="Windows 原生沙箱尚未实现（S37 首版要求 WSL）",
            hint=(
                "在 WSL2 里运行 braid：`wsl --install`，进入 WSL 后安装 bubblewrap，"
                "再在那里跑 `braid --sandbox workspace-write`；或改用 `--sandbox network-only`"
            ),
        )

    if current == "darwin":
        name: Literal["seatbelt", "bubblewrap"] = "seatbelt"
        program = "sandbox-exec"
    else:
        name = "bubblewrap"
        program = "bwrap"

    if preferred != "auto" and preferred != name:
        raise SandboxUnavailableError(
            backend=str(preferred),
            reason=f"当前平台 {current} 不支持后端 {preferred}（只有 {name} 可用）",
            hint=_INSTALL_HINTS[name],
        )

    resolved = executable if executable is not None else shutil.which(program)
    if resolved is None:
        raise SandboxUnavailableError(
            backend=name, reason=f"PATH 上找不到 {program}", hint=_INSTALL_HINTS[name]
        )
    backend = SandboxBackend(name=name, executable=resolved)
    failure = backend.probe()
    if failure is not None:
        raise SandboxUnavailableError(backend=name, reason=failure, hint=_INSTALL_HINTS[name])
    return backend


_INSTALL_HINTS: dict[str, str] = {
    "seatbelt": (
        "sandbox-exec 随 macOS 提供，不需要安装。它在这里无法应用 profile，通常是因为"
        "进程本身已在另一个沙箱里（虚拟化环境、MDM 策略或 App 沙箱会禁止嵌套）。"
        '在普通终端里重试，或改用 `[sandbox] mode = "network-only"` 只做出口过滤'
    ),
    "bubblewrap": (
        "安装 bubblewrap：Debian/Ubuntu `sudo apt install bubblewrap`，"
        "Fedora `sudo dnf install bubblewrap`，Arch `sudo pacman -S bubblewrap`；"
        "并确认允许非特权用户命名空间（`sysctl kernel.unprivileged_userns_clone=1`）"
    ),
}


def install_hint(backend: str) -> str:
    """某个后端的安装/修复建议。未知后端返回一句通用说明。"""
    return _INSTALL_HINTS.get(backend, "请检查平台的沙箱工具是否安装并可用")


def raise_unavailable(backend: str, reason: str) -> NoReturn:
    """给调用方一个统一的抛法，避免各处自己拼 hint。"""
    raise SandboxUnavailableError(backend=backend, reason=reason, hint=install_hint(backend))


__all__ = [
    "PROBE_TIMEOUT_SECONDS",
    "SandboxBackend",
    "SandboxUnavailableError",
    "detect_backend",
    "install_hint",
    "probe_bubblewrap",
    "probe_seatbelt",
    "raise_unavailable",
]
