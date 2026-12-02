"""``braid uninstall``：卸载 uv tool 安装与全局数据目录。

```text
braid uninstall              显示将要删除的路径，确认后执行
braid uninstall --yes        不询问（脚本与 CI 用）
braid uninstall --keep-data  只卸载工具，保留 ~/.braid/
```

卸载顺序固定为工具在前、数据目录在后。uv 卸载失败时直接停止，数据目录保持原样，
避免出现"命令没了但会话与配置也一起丢了"的半完成状态。

统一安装入口使用 ``uv tool install``，因此工具卸载调用
``uv tool uninstall braid-coding-agent``。源码可编辑安装不会执行这一步：当前代码位于
源码树中，uv tool 里即使存在另一份安装也属于独立安装，删掉它不会移除当前源码。
这类运行只清理全局数据目录，并在输出中说明源码目录未被改动。

全局目录来自 ``BRAID_AGENT_DIR`` 或 ``~/.braid``。删除前会拒绝文件系统根目录、
用户主目录、当前工作目录，以及包含当前工作目录或用户主目录的路径。符号链接目录
同样拒绝，避免把链接目标误当成数据目录删除。
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, TextIO

from braid_coding_agent.commands import CommandError
from braid_coding_agent.commands.doctor import installation_kind

USAGE = """braid uninstall [选项]
  卸载 uv tool 安装的 braid-coding-agent，并删除全局数据目录

选项:
  --yes            不询问，直接卸载（脚本用）
  --keep-data      保留全局数据目录，只卸载工具
  -h, --help       显示本帮助

默认删除的全局目录由 BRAID_AGENT_DIR 指定，未设置时是 ~/.braid/。
系统钥匙串中的凭证不会随数据目录删除；需要时先运行 braid auth logout <provider>。

退出码: 0 卸载完成或已经不存在；10 非交互环境没有 --yes，未执行；1 卸载失败"""

#: 发布到包索引的包名，也是 uv tool 记录的包名。
PACKAGE_NAME: Final[str] = "braid-coding-agent"

#: 检测到可执行动作但没有执行时使用，与 ``braid upgrade`` 保持一致。
UNINSTALL_PENDING: Final[int] = 10


@dataclass(slots=True, frozen=True)
class Plan:
    """一次卸载要处理的路径与安装方式。"""

    agent_dir: Path
    cwd: Path
    home: Path
    source_root: Path | None
    keep_data: bool
    uv: str = "uv"


@dataclass(slots=True)
class _Options:
    yes: bool = False
    keep_data: bool = False
    help: bool = False


def _parse(argv: Sequence[str]) -> _Options:
    options = _Options()
    for argument in argv:
        if argument in ("-h", "--help"):
            options.help = True
        elif argument == "--yes":
            options.yes = True
        elif argument == "--keep-data":
            options.keep_data = True
        else:
            raise CommandError(f"未知参数: {argument}（braid uninstall --help 查看用法）")
    return options


def build_plan(
    *,
    agent_dir: Path,
    cwd: Path,
    source_root: Path | None,
    keep_data: bool,
    home: Path | None = None,
    uv: str = "uv",
) -> Plan:
    """组合出要删除的路径。``source_root`` 非空表示当前运行来自源码树。"""
    return Plan(
        agent_dir=agent_dir,
        cwd=cwd,
        home=Path.home() if home is None else home,
        source_root=source_root,
        keep_data=keep_data,
        uv=uv,
    )


def validate_agent_dir(agent_dir: Path, *, cwd: Path, home: Path) -> Path:
    """删除前的安全检查，返回解析后的绝对路径。

    数据目录必须是普通目录，或者尚不存在。根目录、主目录、当前工作目录与它们的
    上级目录都拒绝，避免一个写错的 ``BRAID_AGENT_DIR`` 把用户目录整个删掉。
    """
    raw = agent_dir.expanduser()
    if raw.is_symlink():
        raise CommandError(f"拒绝删除符号链接目录：{raw}；指向真实目录后再执行")
    try:
        resolved = raw.resolve()
        cwd_resolved = cwd.expanduser().resolve()
        home_resolved = home.expanduser().resolve()
    except OSError as exc:
        raise CommandError(f"无法解析卸载路径：{raw}：{exc}") from exc
    if resolved.parent == resolved:
        raise CommandError(f"拒绝删除文件系统根目录：{resolved}")
    if home_resolved.is_relative_to(resolved):
        raise CommandError(f"拒绝删除用户主目录或它的上级目录：{resolved}")
    if cwd_resolved.is_relative_to(resolved):
        raise CommandError(f"拒绝删除包含当前工作目录的路径：{resolved}")
    if not resolved.exists():
        return resolved
    if not resolved.is_dir():
        raise CommandError(f"全局数据路径不是目录：{resolved}")
    return resolved


def _process_detail(completed: subprocess.CompletedProcess[str]) -> str:
    text = (completed.stderr or completed.stdout).strip()
    return f"：{text}" if text else ""


def tool_is_installed(uv: str) -> bool:
    """``uv tool list`` 里有没有本包。列表失败直接报错，不猜。"""
    try:
        completed = subprocess.run(
            [uv, "tool", "list"], capture_output=True, text=True, check=False
        )
    except OSError as exc:
        raise CommandError(f"无法执行 {uv}：{exc}") from exc
    if completed.returncode != 0:
        raise CommandError(
            f"读取 uv tool 安装列表失败（退出码 {completed.returncode}）"
            f"{_process_detail(completed)}"
        )
    for line in completed.stdout.splitlines():
        fields = line.split()
        if fields and fields[0] == PACKAGE_NAME:
            return True
    return False


def uninstall_tool(uv: str) -> None:
    """调用 ``uv tool uninstall``，失败时保留调用方的后续步骤。"""
    try:
        completed = subprocess.run(
            [uv, "tool", "uninstall", PACKAGE_NAME],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise CommandError(f"无法执行 {uv}：{exc}") from exc
    if completed.returncode != 0:
        raise CommandError(
            f"卸载 {PACKAGE_NAME} 失败（退出码 {completed.returncode}）{_process_detail(completed)}"
        )


def remove_data_dir(path: Path) -> None:
    """删除已经通过安全检查的数据目录。"""
    try:
        shutil.rmtree(path)
    except OSError as exc:
        raise CommandError(f"删除全局数据目录失败：{path}：{exc}") from exc


def execute(plan: Plan, *, assume_yes: bool, out: TextIO) -> int:
    """按计划执行卸载。返回进程退出码。"""
    if plan.keep_data:
        try:
            agent_dir = plan.agent_dir.expanduser().resolve()
        except OSError as exc:
            raise CommandError(f"无法解析全局数据路径：{plan.agent_dir}：{exc}") from exc
    else:
        agent_dir = validate_agent_dir(plan.agent_dir, cwd=plan.cwd, home=plan.home)
    print("将要卸载 Braid：", file=out)
    if plan.source_root is None:
        print(f"  工具：uv tool 安装的 {PACKAGE_NAME}", file=out)
    else:
        print(f"  工具：源码安装（{plan.source_root}，不会删除源码目录）", file=out)
    if plan.keep_data:
        print(f"  数据：保留 {agent_dir}", file=out)
    elif agent_dir.exists():
        print(f"  数据：{agent_dir}（配置、会话、技能与子代理）", file=out)
    else:
        print(f"  数据：{agent_dir} 不存在，跳过", file=out)

    if not assume_yes:
        if not sys.stdin.isatty():
            print("\n没有终端可以确认。要现在卸载，请加 --yes：", file=out)
            print("  braid uninstall --yes", file=out)
            return UNINSTALL_PENDING
        print("\n继续？[y/N] ", end="", file=out, flush=True)
        answer = sys.stdin.readline().strip().lower()
        if answer not in ("y", "yes"):
            print("已取消，没有改动任何东西", file=out)
            return 0

    if plan.source_root is None:
        uv = shutil.which(plan.uv)
        if uv is None:
            raise CommandError(
                f"找不到 {plan.uv}：先安装 uv，再运行 braid uninstall；"
                "也可以手动执行 uv tool uninstall braid-coding-agent"
            )
        if tool_is_installed(uv):
            uninstall_tool(uv)
            print(f"已卸载 uv tool：{PACKAGE_NAME}", file=out)
        else:
            print(f"uv tool 中没有 {PACKAGE_NAME}，跳过工具卸载", file=out)
    else:
        print("当前是源码安装，跳过 uv tool 卸载；源码目录保持不变", file=out)

    if plan.keep_data:
        print(f"按 --keep-data 保留全局数据目录：{agent_dir}", file=out)
    elif agent_dir.exists():
        remove_data_dir(agent_dir)
        print(f"已删除全局数据目录：{agent_dir}", file=out)
    else:
        print(f"全局数据目录已经不存在：{agent_dir}", file=out)

    print("卸载完成。", file=out)
    print(
        "系统钥匙串中的凭证没有改动；清理凭证应在卸载前运行 braid auth logout <provider>。",
        file=out,
    )
    return 0


def run(argv: Sequence[str], *, agent_dir: Path, cwd: str, out: TextIO | None = None) -> int:
    options = _parse(argv)
    stream = sys.stdout if out is None else out
    if options.help:
        print(USAGE, file=stream)
        return 0

    kind, source_root = installation_kind()
    plan = build_plan(
        agent_dir=agent_dir,
        cwd=Path(cwd),
        source_root=source_root if kind == "source" else None,
        keep_data=options.keep_data,
    )
    return execute(plan, assume_yes=options.yes, out=stream)


__all__ = [
    "PACKAGE_NAME",
    "UNINSTALL_PENDING",
    "Plan",
    "build_plan",
    "execute",
    "remove_data_dir",
    "run",
    "tool_is_installed",
    "uninstall_tool",
    "validate_agent_dir",
]
