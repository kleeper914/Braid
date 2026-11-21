"""``braid config``：查看、创建与迁移配置文件。

```text
braid config path            列出全局、项目与 --config 路径，各自的版本与是否存在
braid config init            写一份默认配置模板（默认 ~/.braid/config.toml）
braid config migrate         把旧布局与旧版本配置迁到当前版本
```

## 三条命令各管一件事

``path`` 只读：它回答"程序到底会读哪些文件"，这是排查"我改了配置怎么没生效"的
第一个问题。``init`` 写一份模板：模板里每一项都带一句用途说明，改之前先知道改什么。
``migrate`` 动用户的文件，所以它有三条硬约束——先报告冲突再动手（``~/.braid/agent/``
里某个条目与现有文件同名时整体停下）、写回前留 ``.bak``、``--check`` 只报告不写。

``init`` 与 ``migrate`` 都不碰 ``settings.json`` 与 ``mcp.json``：那是两份独立格式，
各自的写入命令（``braid auth``、手动编辑）已经存在，混进配置迁移会让"哪份文件被改了"
变得不清楚。
"""

from __future__ import annotations

import shutil
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

from braid_coding_agent.commands import CommandError, take_value
from braid_coding_agent.config_files import (
    BACKUP_SUFFIX,
    CONFIG_FILE_NAME,
    CURRENT_CONFIG_VERSION,
    PROJECT_CONFIG_DIR,
    ConfigFileError,
    apply_legacy_moves,
    file_version,
    legacy_dir_has_entries,
    migrate_text,
    plan_legacy_moves,
    template_text,
)

USAGE = """braid config <子命令> [选项]
  查看、创建与迁移配置文件

子命令:
  path                   列出全局、项目与 --config 路径及其版本
  init                   写一份带注释的默认配置模板
  migrate                迁移旧布局（~/.braid/agent/）与旧版本配置

选项:
  --path FILE            init 的目标文件（默认全局配置）
  --force                init 覆盖已存在的文件
  --check                migrate 只报告要做什么，不写任何文件
  --cwd PATH             工作目录（决定项目配置路径）
  --config PATH          额外配置文件（可重复）
  -h, --help             显示本帮助

退出码: 0 无事可做或已完成；10 有迁移待执行（--check）；1 失败"""

#: ``--check`` 发现有待执行动作时的退出码，与 ``braid upgrade`` 保持一致。
MIGRATION_PENDING = 10


@dataclass(slots=True)
class _Options:
    command: str = "help"
    path: Path | None = None
    force: bool = False
    check: bool = False
    cwd: str = ""
    configs: list[Path] = field(default_factory=list[Path])


def _parse(argv: Sequence[str]) -> _Options:
    options = _Options()
    if not argv or argv[0] in ("-h", "--help"):
        return options
    command = argv[0]
    if command not in ("path", "init", "migrate"):
        raise CommandError(f"未知子命令: {command}（可用: path、init、migrate）")
    options.command = command
    values = list(argv)
    index = 1
    while index < len(values):
        argument = values[index]
        if argument in ("-h", "--help"):
            options.command = "help"
        elif argument == "--force":
            options.force = True
        elif argument == "--check":
            options.check = True
        elif argument == "--path":
            value, index = take_value(values, index, flag="--path")
            options.path = Path(value).expanduser()
        elif argument == "--cwd":
            value, index = take_value(values, index, flag="--cwd")
            options.cwd = value
        elif argument == "--config":
            value, index = take_value(values, index, flag="--config")
            options.configs.append(Path(value))
        else:
            raise CommandError(f"未知参数: {argument}（braid config --help 查看用法）")
        index += 1
    return options


def config_paths(agent_dir: Path, cwd: str, extra: Sequence[Path]) -> list[tuple[str, Path]]:
    """``(标签, 路径)``。顺序就是 ``load_config`` 的读取顺序。"""
    paths: list[tuple[str, Path]] = [
        ("全局配置", agent_dir / CONFIG_FILE_NAME),
        ("项目配置", Path(cwd) / PROJECT_CONFIG_DIR / CONFIG_FILE_NAME),
    ]
    paths.extend(("额外配置", path.expanduser()) for path in extra)
    return paths


def _version_text(path: Path) -> str:
    """一份配置的状态说明。读不出来时返回带原因的短句，不抛。"""
    try:
        version = file_version(path)
    except ConfigFileError as exc:
        return f"读不出来：{exc}"
    if version is None:
        return "不存在"
    if version > CURRENT_CONFIG_VERSION:
        return f"版本 {version}，高于本程序支持的 {CURRENT_CONFIG_VERSION}"
    if version < CURRENT_CONFIG_VERSION:
        return f"版本 {version}，需要迁移"
    return f"版本 {version}"


def _path_command(agent_dir: Path, options: _Options, out: TextIO) -> int:
    print(f"全局目录：{agent_dir}", file=out)
    for label, path in config_paths(agent_dir, options.cwd, options.configs):
        print(f"  {label}：{path}（{_version_text(path)}）", file=out)
    legacy = agent_dir / "agent"
    if legacy_dir_has_entries(agent_dir):
        print(f"  旧布局：{legacy} 还有条目，运行 braid config migrate 搬到 {agent_dir}", file=out)
    return 0


def _init_command(agent_dir: Path, options: _Options, out: TextIO) -> int:
    target = options.path or (agent_dir / CONFIG_FILE_NAME)
    if target.exists() and not options.force:
        raise CommandError(f"{target} 已存在；要覆盖请加 --force")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(template_text(), encoding="utf-8")
    print(f"已写入配置模板：{target}", file=out)
    print("下一步：braid auth login <provider> 配置密钥，braid doctor 检查整机状态", file=out)
    return 0


def _migrate_command(agent_dir: Path, options: _Options, out: TextIO) -> int:
    cwd = options.cwd or "."
    moves, conflicts = plan_legacy_moves(agent_dir)
    if conflicts:
        lines = "\n  ".join(conflicts)
        raise CommandError(
            f"旧布局 {agent_dir / 'agent'} 里有条目与新位置同名，整体停下没有改动：\n  {lines}\n"
            "逐个确认要保留哪一份，删掉或改名后再运行 braid config migrate"
        )
    # 配置读取按"搬迁之后"的位置算：旧目录里的 config.toml 即将成为全局配置。
    pending_source = {move.target: move.source for move in moves}

    plan_lines: list[str] = [f"  旧布局：{move.source} → {move.target}" for move in moves]
    writes: list[tuple[Path, str]] = []
    for label, path in config_paths(agent_dir, cwd, options.configs):
        source = path if path.is_file() else pending_source.get(path)
        if source is None or not source.is_file():
            continue
        try:
            version = file_version(source)
            text = source.read_bytes().decode("utf-8-sig")
            migrated, applied = migrate_text(text, where=str(path))
        except (OSError, UnicodeDecodeError, ConfigFileError) as exc:
            raise CommandError(str(exc)) from exc
        if not applied:
            continue
        steps = "、".join(migration.summary for migration in applied)
        plan_lines.append(
            f"  {label}：{path}（版本 {version} → {CURRENT_CONFIG_VERSION}；{steps}）"
        )
        writes.append((path, migrated))

    if not plan_lines:
        print("配置已经是最新版本，没有需要迁移的内容", file=out)
        return 0
    header = "将要执行：" if options.check else "执行："
    print(header, file=out)
    for line in plan_lines:
        print(line, file=out)
    if options.check:
        return MIGRATION_PENDING

    # 先搬动再写回：写回的目标是搬迁后的位置，备份也留在新位置旁边。
    try:
        for target in apply_legacy_moves(moves):
            print(f"已搬动到 {target}", file=out)
        for path, text in writes:
            backup = path.with_name(path.name + BACKUP_SUFFIX)
            shutil.copy2(path, backup)
            path.write_text(text, encoding="utf-8")
            print(f"已写入 {path}（原文件备份为 {backup.name}）", file=out)
    except OSError as exc:
        raise CommandError(f"迁移过程中读写失败：{exc}") from exc
    if moves:
        print(f"旧目录 {agent_dir / 'agent'} 已经空了，确认无误后可以删除", file=out)
    return 0


def run(argv: Sequence[str], *, agent_dir: Path, cwd: str, out: TextIO | None = None) -> int:
    options = _parse(argv)
    if options.command == "help":
        print(USAGE)
        return 0
    options.cwd = options.cwd or cwd
    stream = sys.stdout if out is None else out
    if options.command == "path":
        return _path_command(agent_dir, options, stream)
    if options.command == "init":
        return _init_command(agent_dir, options, stream)
    return _migrate_command(agent_dir, options, stream)


__all__ = ["MIGRATION_PENDING", "config_paths", "run"]
