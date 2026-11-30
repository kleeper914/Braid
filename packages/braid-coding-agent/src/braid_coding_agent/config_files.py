"""配置文件的模板、版本戳与迁移。

``config.toml`` 里有一个 ``config_version``。它是**文件格式**的版本，与程序版本
无关：一个 0.3 的程序可能还在读版本 1 的配置。没有这个键的文件按版本 0 处理。

## 为什么迁移在文本上做

迁移函数拿到的是文件原文，返回改写后的原文，而不是"解析成 dict 再序列化"：

```text
原文件（含注释与顺序） → 迁移函数 → 新文件（注释与顺序不变） → tomllib 校验
```

用 TOML 写回器会把用户的注释、空行与字段顺序全部压平。配置是用户手工维护的
文件，一份"迁移完看起来像别人写的"配置比不迁移更糟。文本级迁移的代价是每一步
只能做文本上说得清的事（加一个键、改一个值、移动一段），这恰好覆盖了配置结构的
演进方式。每一步执行完立刻用 ``tomllib`` 读一次版本号，写错会当场失败。

## 旧目录

早期版本的全局目录是 ``~/.braid/agent/``，后来去掉这一层。``plan_legacy_moves``
把旧目录里的条目逐个搬到 ``~/.braid/``，目标已存在的条目记为冲突：两份不同的
``config.toml`` 都可能有用户手写的内容，覆盖任何一份都会丢东西。
"""

from __future__ import annotations

import re
import shutil
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

#: 全局配置文件（相对全局目录）与项目配置目录（相对工作目录）。
CONFIG_FILE_NAME = "config.toml"
PROJECT_CONFIG_DIR = ".braid"

#: 当前程序能写的配置版本。
CURRENT_CONFIG_VERSION = 1

#: 旧版全局目录里多出来的那一层，迁移时把它下面的条目搬上来。
LEGACY_AGENT_SUBDIR = "agent"

#: 迁移备份的后缀。同名文件会被本次迁移覆盖，它只保最近一次。
BACKUP_SUFFIX = ".bak"

_VERSION_LINE = re.compile(r"^config_version\s*=\s*(?P<value>.+?)\s*(?:#.*)?$")
#: tomllib 在 Python 3.12 的错误消息里带 ``at line N, column M``，没有该属性可查。
_TOML_LINE = re.compile(r"at line (\d+), column (\d+)")


class ConfigFileError(ValueError):
    """配置文件版本不可读或迁移失败。消息带文件路径。"""


@dataclass(slots=True, frozen=True)
class ConfigMigration:
    """一步迁移。

    ``version`` 是这一步完成后的版本号，必须比上一步大 1；``apply`` 接收原文并
    返回改写后的原文。``summary`` 出现在 ``braid config migrate`` 的输出里。
    """

    version: int
    summary: str
    apply: Callable[[str], str]


def _stamp(version: int) -> Callable[[str], str]:
    """返回一个"把版本戳写成 ``version``"的迁移函数。

    文件里已有顶层 ``config_version`` 行时只换这一行的值；没有就插在文件最前面。
    两种情况都不动其它字节：注释、空行与字段顺序保持原样。
    """

    def apply(text: str) -> str:
        lines = text.splitlines(keepends=True)
        limit = _first_table_index(lines)
        for index in range(limit):
            line = lines[index]
            stripped = line.rstrip("\r\n")
            if _VERSION_LINE.match(stripped):
                ending = line[len(stripped) :]
                lines[index] = f"config_version = {version}{ending}"
                return "".join(lines)
        return f"config_version = {version}\n{text}"

    return apply


def _first_table_index(lines: list[str]) -> int:
    """第一行表头（``[section]``）的下标；没有表头时是行数。

    顶层键只能出现在第一个表头之前，所以找 ``config_version`` 只在这一段里找。
    """
    for index, line in enumerate(lines):
        if line.lstrip().startswith("["):
            return index
    return len(lines)


#: 全部迁移，按版本升序。新增一步时在末尾追加，并把 ``CURRENT_CONFIG_VERSION`` 加一。
MIGRATIONS: tuple[ConfigMigration, ...] = (
    ConfigMigration(
        version=1,
        summary="补上 config_version 字段",
        apply=_stamp(1),
    ),
)


def toml_error_line(message: str, text: str) -> int:
    """从 tomllib 的错误消息里取行号；"at end of document" 时算到文件末行。"""
    match = _TOML_LINE.search(message)
    return int(match.group(1)) if match is not None else text.count("\n") + 1


def read_version(text: str, *, where: str) -> int:
    """读一份配置原文的版本号。没有该键时是 0（版本戳出现之前的文件）。"""
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        line = toml_error_line(str(exc), text)
        raise ConfigFileError(f"{where}: 第 {line} 行不是合法的 TOML：{exc}") from exc
    value = document.get("config_version", 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ConfigFileError(f"{where}: config_version 必须是非负整数，收到 {value!r}")
    return value


def file_version(path: Path) -> int | None:
    """磁盘上一份配置的版本号；文件不存在返回 ``None``。"""
    if not path.is_file():
        return None
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except OSError as exc:
        raise ConfigFileError(f"{path}: 无法读取配置文件：{exc}") from exc
    except UnicodeDecodeError as exc:
        raise ConfigFileError(f"{path}: 配置文件不是 UTF-8：{exc}") from exc
    return read_version(text, where=str(path))


def migrate_text(text: str, *, where: str) -> tuple[str, tuple[ConfigMigration, ...]]:
    """把原文迁到当前版本，返回 ``(新原文, 执行过的迁移)``。

    已经是当前版本时原样返回，执行过的迁移为空元组。文件版本高于本程序时直接
    失败：读一份未来格式的配置，等于用旧语义解释新字段。
    """
    version = read_version(text, where=where)
    if version > CURRENT_CONFIG_VERSION:
        raise ConfigFileError(
            f"{where}: 配置版本 {version} 高于本程序支持的 {CURRENT_CONFIG_VERSION}"
            "（它由更新的 braid 写入）；先升级 braid 再读这份配置"
        )
    applied: list[ConfigMigration] = []
    for migration in MIGRATIONS:
        if migration.version <= version:
            continue
        if migration.version != version + 1:
            raise ConfigFileError(
                f"{where}: 没有从版本 {version} 到 {migration.version} 的迁移"
                f"（下一步必须到 {version + 1}）"
            )
        text = migration.apply(text)
        reached = read_version(text, where=where)
        if reached != migration.version:
            raise ConfigFileError(
                f"{where}: 迁移到版本 {migration.version} 后读到版本 {reached}，迁移函数写错了"
            )
        applied.append(migration)
        version = reached
    return text, tuple(applied)


def migration_steps() -> tuple[ConfigMigration, ...]:
    """备案给测试与 ``braid config migrate`` 用的迁移表。"""
    return MIGRATIONS


# ------------------------------------------------------------------ 旧目录


@dataclass(slots=True, frozen=True)
class LegacyMove:
    """一条"旧位置 → 新位置"的搬迁。"""

    source: Path
    target: Path


def plan_legacy_moves(agent_dir: Path) -> tuple[tuple[LegacyMove, ...], tuple[str, ...]]:
    """列出 ``~/.braid/agent/`` 的搬迁计划与冲突。

    返回 ``(可搬迁的条目, 冲突说明)``。冲突指目标位置已经有同名条目；调用方应当
    在有任何冲突时整体停下，不做部分搬迁。
    """
    legacy = agent_dir / LEGACY_AGENT_SUBDIR
    if not legacy.is_dir():
        return (), ()
    moves: list[LegacyMove] = []
    conflicts: list[str] = []
    for entry in sorted(legacy.iterdir()):
        target = agent_dir / entry.name
        if target.exists():
            conflicts.append(f"{target} 已存在（旧位置 {entry}）")
        else:
            moves.append(LegacyMove(source=entry, target=target))
    return tuple(moves), tuple(conflicts)


def apply_legacy_moves(moves: Iterable[LegacyMove]) -> tuple[Path, ...]:
    """执行搬迁，返回实际搬动的目标路径。

    搬完不删旧目录：迁移只做"把东西放到新位置"，删目录留给用户。空目录不占空间，
    而自动删掉一个用户可能还想留着查看的目录，是不可逆的动作。
    """
    moved: list[Path] = []
    for move in moves:
        shutil.move(str(move.source), str(move.target))
        moved.append(move.target)
    return tuple(moved)


def legacy_dir_has_entries(agent_dir: Path) -> bool:
    """旧布局目录是否还有没搬走的条目。空目录不算。"""
    legacy = agent_dir / LEGACY_AGENT_SUBDIR
    return legacy.is_dir() and any(legacy.iterdir())


# ------------------------------------------------------------------ 模板

#: ``braid config init`` 写出的内容。每一段都带一句说明用途与可选项。
CONFIG_TEMPLATE = """\
# Braid 全局配置：~/.braid/config.toml
# 这里只放最常用的几项，完整字段与示例见 docs/user_docs/usage.md。
# 改完运行 braid doctor 检查，braid models 查看当前模型目录。

config_version = 1

# 默认模型，写成 provider/模型 id。
# default_model = "deepseek/deepseek-flash"
# 默认思考档位：off / low / high / max。
# default_thinking = "off"

[retry]
# 瞬时错误自动退避重试。--no-retry 与 --max-retries 只在单次运行里覆盖它。
enabled = true
max_retries = 3
base_delay_ms = 2000

[compaction]
# 上下文接近窗口上限时压缩历史。
enabled = true
reserve_tokens = 16384
keep_recent_tokens = 20000
# 更早的大块工具结果会先被换成一行摘要，字段见 [compaction.tool_results]（默认开启）。

[statusline]
# 状态栏显示哪些字段，顺序即显示顺序。可用字段：
# model / context-used / cost / tools / permission / plan / background /
# context-remaining / context-window / used-tokens / cache-hit
# 项目里的 .braid/config.toml 写了 [statusline] 时整体替换这份清单。
fields = ["model", "context-used", "cost", "tools", "permission", "plan", "background"]

[permission]
# full：按规则放行；accept-edits：改文件不问、执行命令要问；
# plan：只读并允许写计划；read-only：拒绝全部写操作与命令。
mode = "full"

[sandbox]
# off 不做任何干预。要开内核沙箱改成 workspace-write（macOS 用 sandbox-exec，
# Linux 用 bwrap）；先跑 braid doctor 确认这台机器的后端可用。
mode = "off"
"""


def template_text() -> str:
    """默认配置模板。写出的文件必须能被 :func:`braid_coding_agent.config.load_config` 读懂。"""
    return CONFIG_TEMPLATE


__all__ = [
    "BACKUP_SUFFIX",
    "CONFIG_FILE_NAME",
    "CONFIG_TEMPLATE",
    "CURRENT_CONFIG_VERSION",
    "LEGACY_AGENT_SUBDIR",
    "MIGRATIONS",
    "PROJECT_CONFIG_DIR",
    "ConfigFileError",
    "ConfigMigration",
    "LegacyMove",
    "apply_legacy_moves",
    "file_version",
    "legacy_dir_has_entries",
    "migrate_text",
    "migration_steps",
    "plan_legacy_moves",
    "read_version",
    "template_text",
    "toml_error_line",
]
