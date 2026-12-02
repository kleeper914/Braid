"""运行时规则文件与项目信任记录。

``settings.json`` 由用户手工维护，字段顺序与内容都属于用户。运行时的
``/permission allow`` 不该改写它，因此另设两个文件：

- ``~/.braid/permissions.toml``：全局运行时规则；
- ``<cwd>/.braid/permissions.local.toml``：项目运行时规则。

文件用数组表保存规则，写入时整份重写。这两个文件由工具生成，不承诺保留注释；
用户手写的 ``settings.json`` 永远不被重写。

## 信任

``~/.braid/permission_trust.json`` 记录项目路径与 ``.braid/settings.json`` 的指纹。
未信任项目的 ``permissions.local.toml`` 只取 deny 规则；项目配置里的
``mode``、``default`` 与 allow / ask 规则都不生效。指纹只覆盖 ``settings.json``：
运行时写入 ``permissions.local.toml`` 是用户的显式动作，不该让项目立刻退回未信任。
"""

from __future__ import annotations

import hashlib
import json
import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from braid_ai.types import JsonValue
from braid_coding_agent.config_files import CONFIG_FILE_NAME, PROJECT_CONFIG_DIR
from braid_coding_agent.permissions.model import (
    PERMISSION_MODES,
    PermissionAction,
    PermissionMode,
    RuleScope,
    RuleTable,
    ScopedRule,
)

PERMISSIONS_FILE_NAME = "permissions.toml"
PROJECT_PERMISSIONS_FILE_NAME = "permissions.local.toml"
TRUST_FILE_NAME = "permission_trust.json"
PERMISSIONS_VERSION = 1

_RULE_KEYS = frozenset({"effect", "table", "pattern", "created_at"})
_FILE_KEYS = frozenset({"version", "mode", "rules"})
_TABLES: tuple[RuleTable, ...] = ("tools", "bash", "paths", "domains")
_ACTIONS: tuple[PermissionAction, ...] = ("allow", "ask", "deny")


class PermissionStoreError(ValueError):
    """规则文件不可读、结构不对或写入失败。消息带文件路径。"""


@dataclass(slots=True, frozen=True)
class RuleFile:
    """一份运行时规则文件的内容。``mode`` 为空表示文件没有覆盖模式。"""

    mode: PermissionMode | None
    rules: tuple[ScopedRule, ...]


@dataclass(slots=True, frozen=True)
class TrustRecord:
    """一个已信任项目的指纹与时间。时间只用于排查，不参与判定。"""

    fingerprint: str
    trusted_at: str

    def to_json(self) -> dict[str, JsonValue]:
        return {"fingerprint": self.fingerprint, "trusted_at": self.trusted_at}


class PermissionStore:
    """运行时规则文件与信任记录的读写入口。"""

    def __init__(self, *, agent_dir: Path, cwd: str) -> None:
        self.agent_dir = agent_dir
        self.cwd = str(Path(cwd).resolve())

    @property
    def global_path(self) -> Path:
        return self.agent_dir / PERMISSIONS_FILE_NAME

    @property
    def project_path(self) -> Path:
        return Path(self.cwd) / PROJECT_CONFIG_DIR / PROJECT_PERMISSIONS_FILE_NAME

    @property
    def trust_path(self) -> Path:
        return self.agent_dir / TRUST_FILE_NAME

    def load_global(self) -> RuleFile:
        return load_rule_file(self.global_path, scope="global", source=str(self.global_path))

    def load_project(self, *, trusted: bool) -> RuleFile:
        return load_rule_file(
            self.project_path,
            scope="project",
            source=str(self.project_path),
            trusted=trusted,
        )

    def append_rule(self, rule: ScopedRule, *, replace: bool = False) -> RuleFile:
        """写入一条规则。同一文件里同表同模式的效果被替换。

        ``replace=False`` 时，若已有同模式但不同效果的规则，抛出
        :class:`PermissionStoreError`。批准提示写入项目规则时走这条路：把已有的
        deny 静默改成 allow 是放宽动作，必须由用户显式加 ``--force``。
        """
        path = self._path_for(rule.scope)
        current = load_rule_file(path, scope=rule.scope, source=str(path))
        existing = next(
            (
                item
                for item in current.rules
                if (item.table, item.pattern) == (rule.table, rule.pattern)
            ),
            None,
        )
        if existing is not None and existing.effect != rule.effect and not replace:
            raise PermissionStoreError(
                f'{path}: 已有 {rule.table} "{rule.pattern}" = {existing.effect}；'
                "要改成 allow 请加 --force"
            )
        merged = [
            item
            for item in current.rules
            if (item.table, item.pattern) != (rule.table, rule.pattern)
        ]
        merged.append(ScopedRule(rule.table, rule.pattern, rule.effect, rule.scope, str(path)))
        write_rule_file(path, mode=current.mode, rules=tuple(merged))
        return RuleFile(mode=current.mode, rules=tuple(merged))

    def remove_rule(self, rule: ScopedRule) -> bool:
        """删除一条规则。规则不在该文件里时返回 ``False``。"""
        path = self._path_for(rule.scope)
        current = load_rule_file(path, scope=rule.scope, source=str(path))
        kept = [
            item
            for item in current.rules
            if (item.table, item.pattern) != (rule.table, rule.pattern)
        ]
        if len(kept) == len(current.rules):
            return False
        write_rule_file(path, mode=current.mode, rules=tuple(kept))
        return True

    def write_mode(self, mode: PermissionMode, *, scope: RuleScope) -> None:
        path = self._path_for(scope)
        current = load_rule_file(path, scope=scope, source=str(path))
        write_rule_file(path, mode=mode, rules=current.rules)

    def reset(self, *, scope: RuleScope) -> int:
        """清空一份运行时规则文件，返回删除的规则数。"""
        path = self._path_for(scope)
        current = load_rule_file(path, scope=scope, source=str(path))
        write_rule_file(path, mode=None, rules=())
        return len(current.rules)

    def is_project_trusted(self) -> bool:
        records = load_trust(self.agent_dir)
        record = records.get(self.cwd)
        if record is None:
            return False
        try:
            fingerprint = self.project_fingerprint()
        except OSError:
            return False
        return record.fingerprint == fingerprint

    def project_fingerprint(self) -> str:
        config = Path(self.cwd) / PROJECT_CONFIG_DIR / CONFIG_FILE_NAME
        payload = config.read_bytes() if config.is_file() else b""
        return hashlib.sha256(payload).hexdigest()

    def remember_project(self) -> TrustRecord:
        records = load_trust(self.agent_dir)
        record = TrustRecord(
            fingerprint=self.project_fingerprint(),
            trusted_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        records[self.cwd] = record
        save_trust(self.agent_dir, records)
        return record

    def revoke_project(self) -> bool:
        records = load_trust(self.agent_dir)
        if records.pop(self.cwd, None) is None:
            return False
        save_trust(self.agent_dir, records)
        return True

    def _path_for(self, scope: RuleScope) -> Path:
        if scope == "global":
            return self.global_path
        if scope == "project":
            return self.project_path
        raise PermissionStoreError(f"{scope} 规则不能写入文件")


def load_rule_file(
    path: Path,
    *,
    scope: RuleScope,
    source: str,
    trusted: bool = True,
) -> RuleFile:
    """读一份运行时规则文件。``trusted=False`` 时只保留 deny 规则与丢弃模式。"""
    if not path.is_file():
        return RuleFile(mode=None, rules=())
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise PermissionStoreError(f"{path}: 无法读取权限规则文件：{exc}") from exc
    except UnicodeDecodeError as exc:
        raise PermissionStoreError(f"{path}: 权限规则文件不是 UTF-8：{exc}") from exc
    try:
        document = cast("Mapping[str, object]", tomllib.loads(text))
    except tomllib.TOMLDecodeError as exc:
        raise PermissionStoreError(f"{path}: 不是合法的 TOML：{exc}") from exc

    unknown = sorted(set(document) - _FILE_KEYS)
    if unknown:
        raise PermissionStoreError(
            f"{path}: 未知字段 {', '.join(unknown)}（可用: {', '.join(sorted(_FILE_KEYS))}）"
        )
    version = document.get("version")
    if version != PERMISSIONS_VERSION:
        raise PermissionStoreError(
            f"{path}: version 必须是 {PERMISSIONS_VERSION}，收到 {version!r}"
        )

    mode: PermissionMode | None = None
    raw_mode = document.get("mode")
    if raw_mode is not None:
        if not isinstance(raw_mode, str) or raw_mode not in PERMISSION_MODES:
            raise PermissionStoreError(
                f"{path}: mode 只支持 {', '.join(PERMISSION_MODES)}，收到 {raw_mode!r}"
            )
        mode = raw_mode

    raw_rules = document.get("rules", [])
    if not isinstance(raw_rules, list):
        raise PermissionStoreError(f"{path}: rules 必须是数组表")
    rules: list[ScopedRule] = []
    seen: set[tuple[str, str]] = set()
    for index, raw in enumerate(cast("list[object]", raw_rules)):
        spot = f"{path}: rules[{index}]"
        if not isinstance(raw, dict):
            raise PermissionStoreError(f"{spot} 必须是一个表")
        entry = cast("Mapping[str, object]", raw)
        unknown = sorted(set(entry) - _RULE_KEYS)
        if unknown:
            raise PermissionStoreError(
                f"{spot}: 未知字段 {', '.join(unknown)}（可用: {', '.join(sorted(_RULE_KEYS))}）"
            )
        effect = _as_action(entry.get("effect"), where=f"{spot}.effect")
        table = _as_table(entry.get("table"), where=f"{spot}.table")
        pattern = entry.get("pattern")
        if not isinstance(pattern, str) or not pattern.strip():
            raise PermissionStoreError(f"{spot}.pattern 必须是非空字符串")
        if (table, pattern) in seen:
            raise PermissionStoreError(f'{spot}: 同一文件里重复的规则 {table} "{pattern}"')
        seen.add((table, pattern))
        if not trusted and effect != "deny":
            continue
        rules.append(ScopedRule(table, pattern, effect, scope, source))

    if not trusted:
        mode = None
    return RuleFile(mode=mode, rules=tuple(rules))


def write_rule_file(
    path: Path,
    *,
    mode: PermissionMode | None,
    rules: tuple[ScopedRule, ...],
) -> None:
    """整份重写运行时规则文件。先写临时文件再替换，失败时旧文件不变。"""
    lines = [f"version = {PERMISSIONS_VERSION}", ""]
    if mode is not None:
        lines.insert(1, f"mode = {_quote(mode)}")
    for rule in rules:
        lines.extend(
            (
                "[[rules]]",
                f"effect = {_quote(rule.effect)}",
                f"table = {_quote(rule.table)}",
                f"pattern = {_quote(rule.pattern)}",
                "",
            )
        )
    text = "\n".join(lines).rstrip() + "\n"
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        raise PermissionStoreError(f"{path}: 无法写入权限规则文件：{exc}") from exc


def load_trust(agent_dir: Path) -> dict[str, TrustRecord]:
    """读信任表。文件不存在、读坏或结构不对都返回空表：宁可多问一次。"""
    path = agent_dir / TRUST_FILE_NAME
    if not path.is_file():
        return {}
    try:
        payload: JsonValue = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    raw_projects = payload.get("projects")
    if not isinstance(raw_projects, dict):
        return {}
    records: dict[str, TrustRecord] = {}
    for name, entry in raw_projects.items():
        if not isinstance(entry, dict):
            continue
        fingerprint = entry.get("fingerprint")
        trusted_at = entry.get("trusted_at")
        if isinstance(fingerprint, str) and fingerprint:
            records[str(name)] = TrustRecord(
                fingerprint=fingerprint,
                trusted_at=trusted_at if isinstance(trusted_at, str) else "",
            )
    return records


def save_trust(agent_dir: Path, records: dict[str, TrustRecord]) -> None:
    path = agent_dir / TRUST_FILE_NAME
    payload = {"projects": {name: record.to_json() for name, record in records.items()}}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        raise PermissionStoreError(f"{path}: 无法写入项目信任记录：{exc}") from exc


def _as_action(value: object, *, where: str) -> PermissionAction:
    if not isinstance(value, str) or value not in _ACTIONS:
        raise PermissionStoreError(f"{where} 只支持 {', '.join(_ACTIONS)}，收到 {value!r}")
    return value


def _as_table(value: object, *, where: str) -> RuleTable:
    if not isinstance(value, str) or value not in _TABLES:
        raise PermissionStoreError(f"{where} 只支持 {', '.join(_TABLES)}，收到 {value!r}")
    return value


def _quote(value: str) -> str:
    """TOML 基本字符串。JSON 的转义规则在这里与 TOML 兼容。"""
    return json.dumps(value, ensure_ascii=False)


__all__ = [
    "PERMISSIONS_FILE_NAME",
    "PERMISSIONS_VERSION",
    "PROJECT_PERMISSIONS_FILE_NAME",
    "TRUST_FILE_NAME",
    "PermissionStore",
    "PermissionStoreError",
    "RuleFile",
    "TrustRecord",
    "load_rule_file",
    "load_trust",
    "save_trust",
    "write_rule_file",
]
