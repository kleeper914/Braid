"""``braid upgrade``：查一次索引，有新版就由用户确认后装。

```text
braid upgrade --check                     只查：当前 0.1.0，索引里最新 0.2.0
braid upgrade                             询问"现在升级？"，回车确认后执行
braid upgrade --yes                       不询问（脚本与 CI 用）
braid upgrade --dist dist/                从本地产物重装（不查索引）
```

## 为什么是显式命令

启动路径不联网是这个仓库的既定约束（模型目录的缓存同理）：每次启动都去索引问一次
"有没有新版"，等于把离线可用性与首屏延迟交给一次外部请求。``braid upgrade`` 是
用户主动发起的那一刻，它可以联网。

## 索引只认 JSON API

默认 ``https://pypi.org/pypi``，按 ``<索引>/<包名>/json`` 取 ``info.version`` 与
``info.requires_python``。``requires_python`` 与本机解释器不匹配时拒绝升级——装一个
自己解释不了的版本，下一次启动就会在导入阶段失败。

## 退出码

```text
0   已是最新版本，或升级成功
10  有新版本（或本地产物）可用，但没有执行安装：--check、非交互终端、用户拒绝
1   索引不可达、索引里没有这个包、本机是源码安装、uv 不存在或安装失败
```

``10`` 让脚本能区分"查过了，确实有新版"与"查失败了"，而不必去解析人读的输出。
"""

from __future__ import annotations

import asyncio
import platform
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, TextIO, cast

import httpx
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from braid_coding_agent import __version__
from braid_coding_agent.commands import CommandError, take_value
from braid_coding_agent.commands.doctor import installation_kind

USAGE = """braid upgrade [选项]
  检查索引里的最新版本；有新版本时询问后执行升级

选项:
  --check          只检查并给出结论，不安装
  --yes            不询问，直接升级（脚本用）
  --dist DIR       从本地产物（含 braid_coding_agent-*.whl 的目录）重装，不查索引
  --index URL      包索引的 JSON API 根地址（默认 https://pypi.org/pypi）
  -h, --help       显示本帮助

退出码: 0 已最新或升级成功；10 有新版本但未安装；1 检查或安装失败"""

#: 索引的默认 JSON API 根地址。
DEFAULT_INDEX_URL: Final[str] = "https://pypi.org/pypi"
#: 发到索引上的包名。
PACKAGE_NAME: Final[str] = "braid-coding-agent"
#: "有可用版本但没安装"的退出码。
UPDATE_PENDING: Final[int] = 10
#: 查询索引的超时（秒）。
INDEX_TIMEOUT_SECONDS: Final[float] = 15.0


@dataclass(slots=True, frozen=True)
class Release:
    """索引里的一条版本信息。"""

    version: Version
    requires_python: str | None


@dataclass(slots=True, frozen=True)
class Plan:
    """一次升级要做的事。``command`` 是最终交给 uv 的 argv。"""

    current: Version
    target: Version | None
    command: tuple[str, ...]
    dist: Path | None = None
    #: 源码可编辑安装的根目录。非空时拒绝执行：升级工具装不到正在运行的这份代码上。
    source_root: Path | None = None


def index_url_for(base: str) -> str:
    """``<索引根>/<包名>/json``。"""
    return f"{base.rstrip('/')}/{PACKAGE_NAME}/json"


def parse_release(payload: object, *, where: str) -> Release:
    """从索引的 JSON 里取版本与 ``requires_python``。"""
    if not isinstance(payload, dict):
        raise CommandError(f"{where}: 索引返回的不是 JSON 对象")
    document = cast("Mapping[str, object]", payload)
    info = document.get("info")
    if not isinstance(info, dict):
        raise CommandError(f"{where}: 索引返回里没有 info 字段")
    fields = cast("Mapping[str, object]", info)
    raw_version = fields.get("version")
    if not isinstance(raw_version, str) or not raw_version.strip():
        raise CommandError(f"{where}: 索引返回里没有 info.version")
    try:
        version = Version(raw_version)
    except InvalidVersion as exc:
        raise CommandError(f"{where}: 索引里的版本 {raw_version!r} 不是合法版本号") from exc
    raw_python = fields.get("requires_python")
    requires = raw_python.strip() if isinstance(raw_python, str) and raw_python.strip() else None
    return Release(version=version, requires_python=requires)


async def fetch_release(index_url: str, *, client: httpx.AsyncClient | None = None) -> Release:
    """读索引里的最新版本。404 说明这个包还没有发布到那里。"""
    url = index_url_for(index_url)
    owned = client is None
    http = client if client is not None else httpx.AsyncClient(timeout=INDEX_TIMEOUT_SECONDS)
    try:
        response = await http.get(url, headers={"Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise CommandError(f"访问索引失败：{url}：{exc}") from exc
    finally:
        if owned:
            await http.aclose()
    if response.status_code == 404:
        raise CommandError(
            f"索引里没有 {PACKAGE_NAME}（{url} 返回 404）：它还没有发布到那里。"
            "用 braid upgrade --dist <含 wheel 的目录> 从本地产物升级"
        )
    if response.status_code != 200:
        raise CommandError(f"索引返回 {response.status_code}：{url}")
    try:
        payload: object = response.json()
    except ValueError as exc:
        raise CommandError(f"索引返回的不是 JSON：{url}") from exc
    return parse_release(payload, where=url)


def check_python_requirement(release: Release, python_version: str) -> None:
    """索引里的 ``requires_python`` 与本机解释器不兼容时拒绝升级。"""
    if release.requires_python is None:
        return
    try:
        specifier = SpecifierSet(release.requires_python)
    except InvalidSpecifier as exc:
        raise CommandError(
            f"{PACKAGE_NAME} {release.version} 的 requires_python 写法无法解析："
            f"{release.requires_python}"
        ) from exc
    if not specifier.contains(python_version, prereleases=True):
        raise CommandError(
            f"{PACKAGE_NAME} {release.version} 要求 Python {release.requires_python}，"
            f"本机是 {python_version}；先升级解释器，或留在当前版本 {__version__}"
        )


def latest_local_version(dist: Path) -> Version:
    """本地产物目录里 braid 的版本。目录里没有 wheel 时报错。"""
    wheels = sorted(dist.glob("braid_coding_agent-*.whl"))
    if not wheels:
        raise CommandError(f"{dist} 里没有 braid_coding_agent-*.whl；先运行 make dist")
    # 文件名形如 braid_coding_agent-0.1.0-py3-none-any.whl，版本在第二个连字符段。
    stem = wheels[-1].name[: -len(".whl")]
    parts = stem.split("-")
    if len(parts) < 2:
        raise CommandError(f"看不懂的 wheel 文件名：{wheels[-1].name}")
    try:
        return Version(parts[1])
    except InvalidVersion as exc:
        raise CommandError(f"{wheels[-1].name} 里的版本号不合法") from exc


def build_plan(
    *,
    current: Version,
    release: Release | None = None,
    dist: Path | None = None,
    source_root: Path | None = None,
    uv: str = "uv",
) -> Plan:
    """组合出要执行的命令。``release`` 为空表示从本地产物装。"""
    argv: list[str] = [uv, "tool", "install", "--reinstall", "--force"]
    target: str = PACKAGE_NAME
    if dist is not None:
        argv.extend(["--find-links", str(dist)])
    elif release is not None:
        target = f"{PACKAGE_NAME}=={release.version}"
    argv.append(target)
    return Plan(
        current=current,
        target=None if release is None else release.version,
        command=tuple(argv),
        dist=dist,
        source_root=source_root,
    )


def plan_is_actionable(plan: Plan) -> bool:
    """有没有需要装的版本。本地产物一律视为可执行。"""
    if plan.target is None:
        return True
    return plan.target > plan.current


def describe(current: Version, latest: Version) -> str:
    """索引查询的一行结论。本地产物那条路径另有一行说明目录与版本。"""
    if latest > current:
        return f"当前 {current}，最新 {latest}"
    return f"已是最新版本（{current}）"


async def execute(plan: Plan, *, assume_yes: bool, out: TextIO) -> int:
    """确认之后执行 ``uv tool install``。

    源码可编辑安装直接拒绝：``uv tool install`` 装的是另一份代码，正在运行的这份
    不会变，用户会以为升级成功了。
    """
    if plan.source_root is not None:
        raise CommandError(
            f"当前是源码可编辑安装（{plan.source_root}），braid upgrade 不会改变它；"
            "在源码树里用 git pull 后 uv sync，或先 uv tool uninstall braid-coding-agent 再安装"
        )
    command = " ".join(plan.command)
    if not assume_yes:
        if not sys.stdin.isatty():
            print("\n没有终端可以确认。要现在执行，请加 --yes：", file=out)
            print(f"  {command}", file=out)
            return UPDATE_PENDING
        print(f"\n将要执行：\n  {command}", file=out, flush=True)
        print("继续？[y/N] ", end="", file=out, flush=True)
        answer = sys.stdin.readline().strip().lower()
        if answer not in ("y", "yes"):
            print("已取消，没有改动任何东西", file=out)
            return UPDATE_PENDING

    uv = plan.command[0]
    if shutil.which(uv) is None:
        raise CommandError(
            f"找不到 {uv}：先安装 uv（curl -LsSf https://astral.sh/uv/install.sh | sh）"
        )
    print(f"执行：{command}", file=out, flush=True)
    process = await asyncio.create_subprocess_exec(*plan.command)
    code = await process.wait()
    if code != 0:
        raise CommandError(f"升级失败：{command} 退出码 {code}")
    print("\n升级完成。新版本：", file=out)
    print(f"  {installed_version(uv) or '运行 braid --version 确认'}", file=out)
    return 0


def installed_version(uv: str) -> str | None:
    """``uv tool dir --bin`` 下的 ``braid --version``。读不到就返回 ``None``。"""
    try:
        listing = subprocess.run(
            [uv, "tool", "dir", "--bin"], capture_output=True, text=True, check=False
        )
    except OSError:
        return None
    if listing.returncode != 0:
        return None
    launcher = Path(listing.stdout.strip()) / "braid"
    if not launcher.is_file():
        return None
    probe = subprocess.run(
        [str(launcher), "--version"], capture_output=True, text=True, check=False
    )
    if probe.returncode != 0:
        return None
    return probe.stdout.strip() or None


# ------------------------------------------------------------------ 入口


@dataclass(slots=True)
class _Options:
    check: bool = False
    yes: bool = False
    dist: Path | None = None
    index: str = DEFAULT_INDEX_URL
    help: bool = False


def _parse(argv: Sequence[str]) -> _Options:
    options = _Options()
    values = list(argv)
    index = 0
    while index < len(values):
        argument = values[index]
        if argument in ("-h", "--help"):
            options.help = True
        elif argument == "--check":
            options.check = True
        elif argument == "--yes":
            options.yes = True
        elif argument == "--dist":
            value, index = take_value(values, index, flag="--dist")
            options.dist = Path(value).expanduser()
        elif argument == "--index":
            value, index = take_value(values, index, flag="--index")
            options.index = value
        else:
            raise CommandError(f"未知参数: {argument}（braid upgrade --help 查看用法）")
        index += 1
    if options.dist is not None and options.index != DEFAULT_INDEX_URL:
        raise CommandError("--dist 与 --index 二选一：一个从本地产物装，一个从索引装")
    if options.dist is not None and not options.dist.is_dir():
        raise CommandError(f"--dist 指向的目录不存在：{options.dist}")
    return options


async def run(argv: Sequence[str], *, agent_dir: Path, cwd: str, out: TextIO | None = None) -> int:
    del agent_dir, cwd  # 升级与本机配置、工作目录无关；参数只为与其他子命令同形
    options = _parse(argv)
    stream = sys.stdout if out is None else out
    if options.help:
        print(USAGE)
        return 0

    current = Version(__version__)
    kind, source_root = installation_kind()
    release: Release | None = None
    if options.dist is not None:
        local = latest_local_version(options.dist)
        plan = build_plan(
            current=current,
            dist=options.dist,
            source_root=source_root if kind == "source" else None,
        )
        print(f"本地产物：{options.dist}（版本 {local}）", file=stream)
    else:
        release = await fetch_release(options.index)
        check_python_requirement(release, platform.python_version())
        plan = build_plan(
            current=current,
            release=release,
            source_root=source_root if kind == "source" else None,
        )
        print(describe(current, release.version), file=stream)

    if not plan_is_actionable(plan):
        return 0
    if options.check:
        print("要安装就运行（不带 --check）：", file=stream)
        print(f"  {' '.join(plan.command)}", file=stream)
        if plan.source_root is not None:
            print(
                "注意：当前是源码可编辑安装，这条命令装的是另一份代码；"
                "在源码树里请用 git pull 后 uv sync",
                file=stream,
            )
        return UPDATE_PENDING
    return await execute(plan, assume_yes=options.yes, out=stream)


__all__ = [
    "DEFAULT_INDEX_URL",
    "PACKAGE_NAME",
    "UPDATE_PENDING",
    "Plan",
    "Release",
    "build_plan",
    "check_python_requirement",
    "describe",
    "execute",
    "fetch_release",
    "index_url_for",
    "installed_version",
    "latest_local_version",
    "parse_release",
    "plan_is_actionable",
    "run",
]
