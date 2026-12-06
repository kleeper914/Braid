"""运行时规则文件与项目信任记录。

``settings.json`` 由用户手工维护，字段顺序与内容都属于用户。运行时的
``/permission-rules`` 不该改写它，因此另设两份文件：

- ``~/.braid/permissions.json``：全局运行时规则；
- ``<cwd>/.braid/permissions.json``：项目运行时规则。

两份文件都用 Claude Code 风格的三张列表：

```json
{
  "version": 1,
  "mode": "full",
  "allow": ["Bash(git status *)"],
  "ask": ["Bash(git push *)"],
  "deny": ["Read(./.env)"]
}
```

## 信任

``~/.braid/permission_trust.json`` 记录项目路径与 ``.braid/settings.json`` 的指纹。
未信任项目的项目级规则只取 deny；项目配置里的 ``mode``、``default`` 与 allow /
ask 规则都不生效。指纹只覆盖 ``settings.json``：运行时写入 ``permissions.json``
是用户的显式动作，不该让项目立刻退回未信任。
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from braid_ai.types import JsonValue
from braid_coding_agent.config_files import CONFIG_FILE_NAME, PROJECT_CONFIG_DIR
from braid_coding_agent.permissions.defaults import default_rules
from braid_coding_agent.permissions.model import (
    LEGACY_PERMISSION_MODES,
    PERMISSION_MODES,
    PERMISSION_RESTRICTIONS,
    PermissionAction,
    PermissionMode,
    PermissionRestriction,
    RuleScope,
    ScopedRule,
)
from braid_coding_agent.permissions.rules import (
    PermissionRuleError,
    parse_rule,
    rule_text,
)

PERMISSIONS_FILE_NAME = "permissions.json"
PROJECT_PERMISSIONS_FILE_NAME = "permissions.json"
TRUST_FILE_NAME = "permission_trust.json"
PERMISSIONS_VERSION = 1

_FILE_KEYS = frozenset({"version", "mode", "restriction", "allow", "ask", "deny"})
_EFFECTS: tuple[PermissionAction, ...] = ("allow", "ask", "deny")


class PermissionStoreError(ValueError):
    """规则文件不可读、结构不对或写入失败。消息带文件路径。"""


@dataclass(slots=True, frozen=True)
class RuleFile:
    """一份运行时规则文件的内容。``mode`` 为空表示文件没有覆盖模式。"""

    mode: PermissionMode | None
    rules: tuple[ScopedRule, ...]
    restriction: PermissionRestriction | None = None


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

    def ensure_defaults(self) -> RuleFile:
        """全局规则文件不存在时写入默认规则；已存在时原样读取。"""
        if not self.global_path.is_file():
            rules = tuple(
                parse_rule(text).to_scoped(effect, "global", str(self.global_path))
                for effect, text in default_rules()
            )
            write_rule_file(self.global_path, mode=None, rules=rules)
        return self.load_global()

    def append_rule(self, rule: ScopedRule, *, replace: bool = False) -> RuleFile:
        """写入一条规则。同一文本在文件里只保留一个动作。

        ``replace=False`` 时，若同一文本已有不同动作，抛出
        :class:`PermissionStoreError`。批准提示写入项目规则时走这条路：把已有的
        deny 静默改成 allow 是放宽动作，必须由用户显式加 ``--force``。
        """
        path = self._path_for(rule.scope)
        current = load_rule_file(path, scope=rule.scope, source=str(path))
        text = rule.text or rule_text(rule.table, rule.pattern, tool=rule.tool, param=rule.param)
        existing = next((item for item in current.rules if _rule_key(item) == text), None)
        if existing is not None and existing.effect != rule.effect and not replace:
            raise PermissionStoreError(
                f"{path}: 已有 {text} = {existing.effect}；要改成 {rule.effect} 请加 --force"
            )
        merged = [item for item in current.rules if _rule_key(item) != text]
        merged.append(
            ScopedRule(
                rule.table,
                rule.pattern,
                rule.effect,
                rule.scope,
                str(path),
                tool=rule.tool,
                param=rule.param,
                text=text,
            )
        )
        write_rule_file(
            path,
            mode=current.mode,
            restriction=current.restriction,
            rules=tuple(merged),
        )
        return RuleFile(
            mode=current.mode,
            rules=tuple(merged),
            restriction=current.restriction,
        )

    def move_rule(self, rule: ScopedRule, effect: PermissionAction) -> RuleFile:
        """把同一条规则换到另一类；不存在时按新规则写入。"""
        return self.append_rule(
            ScopedRule(
                rule.table,
                rule.pattern,
                effect,
                rule.scope,
                rule.source,
                tool=rule.tool,
                param=rule.param,
                text=rule.text,
            ),
            replace=True,
        )

    def remove_rule(self, rule: ScopedRule) -> bool:
        """删除一条规则。规则不在该文件里时返回 ``False``。"""
        path = self._path_for(rule.scope)
        current = load_rule_file(path, scope=rule.scope, source=str(path))
        text = rule.text or rule_text(rule.table, rule.pattern, tool=rule.tool, param=rule.param)
        kept = [item for item in current.rules if _rule_key(item) != text]
        if len(kept) == len(current.rules):
            return False
        write_rule_file(
            path,
            mode=current.mode,
            restriction=current.restriction,
            rules=tuple(kept),
        )
        return True

    def write_mode(self, mode: PermissionMode, *, scope: RuleScope) -> None:
        path = self._path_for(scope)
        current = load_rule_file(path, scope=scope, source=str(path))
        write_rule_file(
            path,
            mode=mode,
            restriction=current.restriction,
            rules=current.rules,
        )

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
        return RuleFile(mode=None, rules=(), restriction=None)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise PermissionStoreError(f"{path}: 无法读取权限规则文件：{exc}") from exc
    except UnicodeDecodeError as exc:
        raise PermissionStoreError(f"{path}: 权限规则文件不是 UTF-8：{exc}") from exc
    try:
        document = cast("Mapping[str, object]", json.loads(text))
    except ValueError as exc:
        raise PermissionStoreError(f"{path}: 不是合法的 JSON：{exc}") from exc
    if not isinstance(document, dict):
        raise PermissionStoreError(f"{path}: 顶层必须是 JSON 对象")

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
    restriction: PermissionRestriction | None = None
    raw_mode = document.get("mode")
    if raw_mode is not None:
        if not isinstance(raw_mode, str):
            raise PermissionStoreError(
                f"{path}: mode 只支持 {', '.join(PERMISSION_MODES)}，收到 {raw_mode!r}"
            )
        if raw_mode in PERMISSION_MODES:
            mode = raw_mode
        elif raw_mode in LEGACY_PERMISSION_MODES:
            mode, legacy_restriction = LEGACY_PERMISSION_MODES[raw_mode]
            restriction = legacy_restriction
        else:
            raise PermissionStoreError(
                f"{path}: mode 只支持 {', '.join(PERMISSION_MODES)}，收到 {raw_mode!r}"
            )
    raw_restriction = document.get("restriction")
    if raw_restriction is not None:
        if not isinstance(raw_restriction, str) or raw_restriction not in PERMISSION_RESTRICTIONS:
            raise PermissionStoreError(
                f"{path}: restriction 只支持 {', '.join(PERMISSION_RESTRICTIONS)}，"
                f"收到 {raw_restriction!r}"
            )
        restriction = raw_restriction

    rules: list[ScopedRule] = []
    seen: set[str] = set()
    for effect in _EFFECTS:
        raw_rules = document.get(effect, [])
        if not isinstance(raw_rules, list):
            raise PermissionStoreError(f"{path}: {effect} 必须是字符串数组")
        for index, raw in enumerate(cast("list[object]", raw_rules)):
            spot = f"{path}: {effect}[{index}]"
            if not isinstance(raw, str):
                raise PermissionStoreError(f"{spot} 必须是字符串")
            try:
                parsed = parse_rule(raw)
                rule = parsed.to_scoped(effect, scope, source)
            except PermissionRuleError as exc:
                raise PermissionStoreError(f"{spot}: {exc}") from exc
            if parsed.text in seen:
                raise PermissionStoreError(f"{spot}: 同一文件里重复的规则 {parsed.text!r}")
            seen.add(parsed.text)
            if not trusted and effect != "deny":
                continue
            rules.append(rule)

    if not trusted:
        mode = None
        restriction = None
    return RuleFile(mode=mode, rules=tuple(rules), restriction=restriction)


def write_rule_file(
    path: Path,
    *,
    mode: PermissionMode | None,
    restriction: PermissionRestriction | None = None,
    rules: tuple[ScopedRule, ...],
) -> None:
    """整份重写运行时规则文件。先写临时文件再替换，失败时旧文件不变。"""
    grouped: dict[PermissionAction, list[str]] = {effect: [] for effect in _EFFECTS}
    for rule in rules:
        text = rule.text or rule_text(rule.table, rule.pattern, tool=rule.tool, param=rule.param)
        if text not in grouped[rule.effect]:
            grouped[rule.effect].append(text)
    document: dict[str, JsonValue] = {"version": PERMISSIONS_VERSION}
    if mode is not None:
        document["mode"] = mode
    if restriction is not None:
        document["restriction"] = restriction
    for effect in _EFFECTS:
        document[effect] = cast("list[JsonValue]", grouped[effect])
    text = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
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


def _rule_key(rule: ScopedRule) -> str:
    return rule.text or rule_text(rule.table, rule.pattern, tool=rule.tool, param=rule.param)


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
