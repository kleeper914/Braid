"""``braid doctor``：一条命令回答"这台机器上的 braid 能不能用，哪里不能用"。

```text
[ok]   入口：/Users/roy/.local/bin/braid
[ok]   Python：3.12.13（/Users/roy/.local/bin/python3.12）
[ok]   全局配置：/Users/roy/.braid/config.toml（版本 1）
[warn] 凭证：deepseek 未配置
       环境变量 DEEPSEEK_API_KEY 为空；运行 braid auth login deepseek 写入系统钥匙串
[ok]   沙箱：后端 seatbelt 可用（当前 mode = off，未启用）
...
检查完成：8 项通过，1 项建议处理，0 项必须处理
```

## 三档结论

- ``ok``：这项正常。
- ``warn``：不影响启动，但用户大概率想处理（缺凭证、缺沙箱后端、MCP 命令找不到）。
- ``fail``：现在就用不起来（Python 版本过低、配置读不出来、没有任何可用凭证、
  会话目录写不进去、默认模型不在目录里）。退出码为 1。

``warn`` 不改变退出码：一台只做离线 faux 调试的机器没有 API Key 是正常的，让
``doctor`` 因此失败会把"检查"变成"噪音"。

## 不联网

``doctor`` 只读本机状态：配置文件、环境变量、钥匙串、``PATH``、沙箱后端探测
（起一个最小 ``/bin/true``）。版本更新检查属于 ``braid upgrade --check``，
启动路径与自检路径都不发模型请求、不查包索引。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, TextIO
from urllib.parse import urlsplit

import braid_coding_agent
from braid_coding_agent import __version__
from braid_coding_agent.commands import CommandError, take_value
from braid_coding_agent.config import AgentConfig, ConfigError, load_config
from braid_coding_agent.config_files import CONFIG_FILE_NAME, PROJECT_CONFIG_DIR
from braid_coding_agent.credentials import Credentials, Keychain
from braid_coding_agent.mcp.config import load_mcp_config
from braid_coding_agent.sandbox.backend import SandboxUnavailableError, detect_backend
from braid_coding_agent.sandbox.policy import SandboxSettings
from braid_coding_agent.session.manager import default_session_dir

USAGE = """braid doctor [选项]
  检查本机安装：Python 版本、配置文件、凭证、沙箱后端、MCP 服务器与终端能力

选项:
  --json           以 JSON 输出全部检查项（脚本与 CI 用）
  --cwd PATH       工作目录（决定项目配置与会话目录）
  --config PATH    额外配置文件（可重复）
  -h, --help       显示本帮助

退出码: 0 全部必须项通过；1 有必须处理的问题"""

#: 程序声明的最低 Python 版本（与五个包的 ``requires-python`` 一致）。
REQUIRED_PYTHON: tuple[int, int] = (3, 12)

type CheckStatus = Literal["ok", "warn", "fail", "info"]

#: 输出顺序固定：先安装面，再配置面，最后运行环境。
_STATUS_LABELS: Mapping[CheckStatus, str] = {
    "ok": "ok",
    "warn": "warn",
    "fail": "fail",
    "info": "info",
}


@dataclass(slots=True, frozen=True)
class Check:
    """一项检查结论。``hint`` 是用户接下来该做什么。"""

    name: str
    status: CheckStatus
    detail: str
    hint: str | None = None


@dataclass(slots=True, frozen=True)
class Environment:
    """检查要用到的本机事实。测试注入一份具体取值，不替换检查逻辑。"""

    agent_dir: Path
    cwd: str
    env: Mapping[str, str]
    python_version: tuple[int, int, int]
    executable: str
    platform: str
    isatty: bool
    columns: int

    @property
    def python_text(self) -> str:
        major, minor, patch = self.python_version
        return f"{major}.{minor}.{patch}"


def current_environment(*, agent_dir: Path, cwd: str) -> Environment:
    """从进程读一份事实。``doctor`` 的默认入口用它。"""
    version = sys.version_info
    return Environment(
        agent_dir=agent_dir,
        cwd=cwd,
        env=dict(os.environ),
        python_version=(version.major, version.minor, version.micro),
        executable=sys.executable,
        platform=sys.platform,
        isatty=sys.stdout.isatty(),
        columns=shutil.get_terminal_size((80, 24)).columns,
    )


@dataclass(slots=True, frozen=True)
class Report:
    """一次自检的完整结果。``failed`` 决定退出码。"""

    version: str
    python: str
    executable: str
    platform: str
    checks: tuple[Check, ...]

    @property
    def failed(self) -> int:
        return sum(1 for check in self.checks if check.status == "fail")

    @property
    def warned(self) -> int:
        return sum(1 for check in self.checks if check.status == "warn")

    @property
    def passed(self) -> int:
        return sum(1 for check in self.checks if check.status == "ok")


# ------------------------------------------------------------------ 检查项


def check_python(version: tuple[int, int, int], executable: str) -> Check:
    """版本够不够。低于 ``REQUIRED_PYTHON`` 时进程多半根本起不来。"""
    if version[:2] >= REQUIRED_PYTHON:
        return Check("Python", "ok", f"{'.'.join(str(part) for part in version)}（{executable}）")
    required = ".".join(str(part) for part in REQUIRED_PYTHON)
    return Check(
        "Python",
        "fail",
        f"{'.'.join(str(part) for part in version)} 低于要求的 {required}",
        f"用 uv python install {required} 准备解释器，再重建安装环境",
    )


def check_entry(environment: Environment) -> Check:
    """``braid`` 在不在 ``PATH`` 上，以及它是不是当前这份安装。

    已安装包被另一份 braid 遮住时，用户敲的 ``braid`` 跑的不是升级后的代码。
    这类影子安装多半来自临时目录：安装验证把 ``UV_TOOL_BIN_DIR`` 指到临时目录，
    ``uv tool update-shell`` 又把它写进了 shell 配置。只报路径不够，必须指出
    两者不是同一个文件。
    """
    found = shutil.which("braid", path=environment.env.get("PATH", ""))
    if found is None:
        return Check(
            "入口",
            "warn",
            "当前 PATH 上找不到 braid 命令",
            "安装后重开终端；仍不行就运行 uv tool update-shell，或把 ~/.local/bin 加入 PATH",
        )
    kind, _ = installation_kind()
    expected = _installed_entry()
    # 源码安装时 PATH 上的 braid 本来就可能来自别处，不做影子判断。
    if kind == "installed" and expected is not None and Path(found).resolve() != expected:
        return Check(
            "入口",
            "warn",
            f"PATH 上的 braid 不是当前安装：{found}（当前安装的入口是 {expected}）",
            "旧安装会遮住新版本：从 shell 配置里删掉它的目录，或卸载旧安装后重开终端",
        )
    return Check("入口", "ok", found)


def _installed_entry() -> Path | None:
    """当前解释器所在环境的 ``braid`` 启动器；不存在时返回 ``None``。"""
    directory = Path(sys.executable).parent
    for name in ("braid", "braid.exe"):
        candidate = directory / name
        if candidate.is_file():
            return candidate.resolve()
    return None


def installation_kind() -> tuple[str, Path]:
    """这次运行的代码来自哪里：``source``（源码可编辑安装）或 ``installed``（打包产物）。

    判据是模块文件往上最近的一个 ``pyproject.toml``：可编辑安装指向包目录，wheel
    安装只会落在 ``site-packages`` 里。升级命令据此拒绝在源码树里执行。
    """
    package_file = Path(braid_coding_agent.__file__).resolve()
    for parent in package_file.parents:
        if (parent / "pyproject.toml").is_file():
            return "source", parent
    return "installed", package_file.parents[1]


def check_install_kind() -> Check:
    kind, location = installation_kind()
    if kind == "source":
        return Check("安装方式", "info", f"源码可编辑安装（{location}）")
    return Check("安装方式", "ok", f"已安装包（{location}）")


def _config_checks(
    environment: Environment, config: AgentConfig, extra_files: Sequence[Path]
) -> list[Check]:
    """逐个配置文件：在不在、版本多少、需不需要迁移。"""
    checks: list[Check] = []
    global_path = environment.agent_dir / CONFIG_FILE_NAME
    project_path = Path(environment.cwd) / PROJECT_CONFIG_DIR / CONFIG_FILE_NAME
    for label, path in (("全局配置", global_path), ("项目配置", project_path)):
        if not path.is_file():
            checks.append(Check(label, "info", f"{path} 不存在（使用内置默认值）"))
            continue
        if str(path) in config.pending_migrations:
            checks.append(
                Check(
                    label,
                    "warn",
                    f"{path} 是旧版本格式，已按当前结构读取",
                    "运行 braid config migrate 写回磁盘",
                )
            )
        else:
            checks.append(Check(label, "ok", f"{path}（版本 {config.config_version}）"))
    for path in extra_files:
        expanded = path.expanduser()
        checks.append(Check("额外配置", "ok", f"{expanded}（--config）"))
    return checks


def _credential_checks(
    config: AgentConfig, environment: Environment, keychain: Keychain | None
) -> list[Check]:
    credentials = Credentials(config, env=environment.env, keychain=keychain)
    checks: list[Check] = []
    for status in credentials.statuses():
        checks.append(
            Check(
                "凭证",
                "ok" if status.available else "warn",
                f"{status.provider_id}：{status.detail}",
            )
        )
    if not any(status.available for status in credentials.statuses()):
        first = config.providers[0].id if config.providers else "deepseek"
        checks.append(
            Check(
                "凭证",
                "fail",
                "没有任何可用的 provider 凭证，braid 无法发起请求",
                f"运行 braid auth login {first} 写入系统钥匙串，或导出对应的环境变量",
            )
        )
    return checks


def _model_check(config: AgentConfig) -> list[Check]:
    """默认模型。指向不存在的模型时 ``load_config`` 已经拒绝，这里只报告生效值。"""
    if config.default_model is None:
        return [Check("默认模型", "info", "未设置 default_model（按凭证推断一家可用端点）")]
    return [
        Check(
            "默认模型",
            "ok",
            f"{config.default_model}（来自 {config.default_model_source}）",
        )
    ]


def _sandbox_check(settings: SandboxSettings) -> Check:
    """后端能不能用，以及当前配置是否依赖它。"""
    try:
        backend = detect_backend(settings.backend, executable=settings.executable)
    except SandboxUnavailableError as exc:
        if settings.needs_kernel_backend:
            return Check("沙箱", "fail", exc.reason, exc.hint)
        return Check(
            "沙箱",
            "info",
            f"后端不可用（{exc.reason}）；当前 mode = {settings.mode}，不依赖沙箱",
            exc.hint,
        )
    return Check("沙箱", "ok", f"后端 {backend.name} 可用（当前 mode = {settings.mode}）")


def _mcp_checks(agent_dir: Path, cwd: str, environment: Environment) -> list[Check]:
    loaded = load_mcp_config(agent_dir, cwd)
    checks = [Check("MCP", "warn", message) for message in loaded.errors]
    if not loaded.servers:
        checks.append(Check("MCP", "info", "没有配置 MCP 服务器（mcp.json 不存在或为空）"))
        return checks
    for name, server in loaded.servers.items():
        if server.transport == "http":
            scheme = urlsplit(server.url or "").scheme
            status: CheckStatus = "ok" if scheme in ("http", "https") else "warn"
            checks.append(Check("MCP", status, f"{name}：{server.url}（http）"))
            continue
        command = server.command or ""
        resolved = (
            shutil.which(command, path=environment.env.get("PATH", ""))
            if os.sep not in command
            else (command if Path(command).is_file() else None)
        )
        if resolved is None:
            checks.append(
                Check(
                    "MCP",
                    "warn",
                    f"{name}：命令 {command} 找不到",
                    f"安装它，或改掉 mcp.json 里 {name} 的 command",
                )
            )
        else:
            trust = "已信任" if server.trusted else "首次连接需确认"
            checks.append(Check("MCP", "ok", f"{name}：{resolved}（{trust}）"))
    return checks


def _session_dir_check(environment: Environment) -> Check:
    """会话目录必须可写：写不进去时每个回合都会丢历史。"""
    try:
        directory = Path(default_session_dir(environment.cwd, str(environment.agent_dir)))
        probe = directory / ".doctor-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        return Check(
            "会话目录",
            "fail",
            str(exc),
            "换一个可写的位置：braid --session-dir <目录>，或调整 BRAID_AGENT_DIR",
        )
    return Check("会话目录", "ok", str(directory))


def _terminal_check(environment: Environment) -> Check:
    if environment.isatty:
        return Check("终端", "ok", f"交互终端，{environment.columns} 列（TUI 可用）")
    return Check(
        "终端",
        "info",
        "不是交互终端：默认走行式 REPL，--tui 不可用",
    )


def collect_checks(
    environment: Environment,
    *,
    extra_files: Sequence[Path] = (),
    keychain: Keychain | None = None,
) -> tuple[Check, ...]:
    """按固定顺序产出全部检查项。

    :param extra_files: ``--config`` 给出的文件，只用于在输出里标出它们参与了合并。
    :param keychain: 凭证后端；``None`` 时用系统钥匙串。
    """
    checks: list[Check] = [
        check_install_kind(),
        check_python(environment.python_version, environment.executable),
        check_entry(environment),
    ]
    try:
        config = load_config(
            agent_dir=environment.agent_dir,
            cwd=environment.cwd,
            extra_files=tuple(extra_files),
            env=environment.env,
        )
    except ConfigError as exc:
        checks.append(Check("配置", "fail", str(exc), "按提示改配置文件；braid config path 看路径"))
        checks.append(_session_dir_check(environment))
        checks.append(_terminal_check(environment))
        return tuple(checks)

    checks.extend(_config_checks(environment, config, extra_files))
    checks.extend(_credential_checks(config, environment, keychain))
    checks.extend(_model_check(config))
    checks.append(_sandbox_check(config.sandbox))
    checks.extend(_mcp_checks(environment.agent_dir, environment.cwd, environment))
    checks.append(_session_dir_check(environment))
    checks.append(_terminal_check(environment))
    return tuple(checks)


def build_report(environment: Environment, checks: Sequence[Check]) -> Report:
    return Report(
        version=__version__,
        python=environment.python_text,
        executable=environment.executable,
        platform=environment.platform,
        checks=tuple(checks),
    )


# ------------------------------------------------------------------ 输出


def format_report(report: Report) -> list[str]:
    """人读的行。名字后面直接接内容，不按宽度对齐：中文宽度让定宽列必然错位。"""
    lines = [
        f"braid {report.version}（{report.platform}，Python {report.python}，{report.executable}）",
        "",
    ]
    for check in report.checks:
        label = _STATUS_LABELS[check.status]
        lines.append(f"[{label}] {check.name}：{check.detail}")
        if check.hint is not None:
            lines.append(f"       {check.hint}")
    lines.append("")
    lines.append(
        f"检查完成：{report.passed} 项通过，{report.warned} 项建议处理，{report.failed} 项必须处理"
    )
    return lines


def report_json(report: Report) -> str:
    payload = {
        "version": report.version,
        "python": report.python,
        "executable": report.executable,
        "platform": report.platform,
        "passed": report.passed,
        "warned": report.warned,
        "failed": report.failed,
        "checks": [
            {
                "name": check.name,
                "status": check.status,
                "detail": check.detail,
                "hint": check.hint,
            }
            for check in report.checks
        ],
    }
    return json.dumps(payload, ensure_ascii=False)


# ------------------------------------------------------------------ 入口


@dataclass(slots=True)
class _Options:
    as_json: bool = False
    cwd: str = ""
    configs: list[Path] = field(default_factory=list[Path])
    help: bool = False


def _parse(argv: Sequence[str]) -> _Options:
    options = _Options()
    values = list(argv)
    index = 0
    while index < len(values):
        argument = values[index]
        if argument in ("-h", "--help"):
            options.help = True
        elif argument == "--json":
            options.as_json = True
        elif argument == "--cwd":
            value, index = take_value(values, index, flag="--cwd")
            options.cwd = value
        elif argument == "--config":
            value, index = take_value(values, index, flag="--config")
            options.configs.append(Path(value))
        else:
            raise CommandError(f"未知参数: {argument}（braid doctor --help 查看用法）")
        index += 1
    return options


def run(argv: Sequence[str], *, agent_dir: Path, cwd: str, out: TextIO | None = None) -> int:
    options = _parse(argv)
    if options.help:
        print(USAGE)
        return 0
    environment = current_environment(agent_dir=agent_dir, cwd=options.cwd or cwd)
    checks = collect_checks(environment, extra_files=tuple(options.configs))
    report = build_report(environment, checks)
    stream = sys.stdout if out is None else out
    if options.as_json:
        print(report_json(report), file=stream)
    else:
        for line in format_report(report):
            print(line, file=stream)
    return 1 if report.failed else 0


__all__ = [
    "REQUIRED_PYTHON",
    "Check",
    "Environment",
    "Report",
    "build_report",
    "check_entry",
    "check_install_kind",
    "check_python",
    "collect_checks",
    "current_environment",
    "format_report",
    "installation_kind",
    "report_json",
    "run",
]
