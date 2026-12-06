"""记忆的文件存储、范围隔离与增删改查。

每个范围一个目录，一条记忆一个 ``.md`` 文件。读取时以文件名作为 id、以所在目录
作为范围，并要求 frontmatter 与两者一致。目录扫描按文件签名（名字、修改时间、
大小）缓存；外部改动会在下一次读取时被发现，删除或改写过的记忆不会继续生效。

目录不可读、文件为空、frontmatter 损坏都不会抛到会话层：存储层跳过这一条，记录
一条只含路径与原因的诊断，其余记忆照常可用。
"""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from braid_ai.utils.clock import Clock, SystemClock
from braid_coding_agent.memory.format import dump_memory, load_memory
from braid_coding_agent.memory.model import (
    MEMORY_KINDS,
    STORED_MEMORY_SCOPES,
    MemoryAccess,
    MemoryConflictError,
    MemoryDiagnostic,
    MemoryEntry,
    MemoryFormatError,
    MemoryKind,
    MemoryNotFoundError,
    MemoryPermissionError,
    MemoryScope,
    MemorySearchHit,
    MemorySource,
    MemoryStorageError,
    MemoryValidationError,
)
from braid_coding_agent.memory.paths import MemoryOptions, MemorySessionRef
from braid_coding_agent.memory.retrieval import rank_memories

__all__ = [
    "MemoryReloadReport",
    "MemoryScopeStatus",
    "MemoryStore",
    "build_memory_store",
]

logger = logging.getLogger(__name__)

_MEMORY_SUFFIX = ".md"
MAX_MEMORY_FILE_BYTES = 64 * 1024


@dataclass(slots=True, frozen=True)
class MemoryScopeStatus:
    """一个范围的路径、条数与写入能力。"""

    scope: MemoryScope
    path: Path
    count: int
    writable: bool


@dataclass(slots=True, frozen=True)
class MemoryReloadReport:
    """一次重新扫描的结果。"""

    total: int
    counts: tuple[tuple[MemoryScope, int], ...]
    diagnostics: tuple[MemoryDiagnostic, ...]


class MemoryStore:
    """一个会话持有的记忆存储。

    :param locations: 允许访问的范围与目录。不在这里的范围一律拒绝。
    :param access: 当前会话的授权范围与写入能力。子代理按定义只拿到一个范围，
        并且 ``writable = False``。
    :param clock: 创建与更新时间戳。
    """

    def __init__(
        self,
        *,
        locations: Mapping[MemoryScope, Path],
        access: MemoryAccess,
        session_id: str,
        clock: Clock | None = None,
    ) -> None:
        unknown = [scope for scope in access.scopes if scope not in locations]
        if unknown:
            raise MemoryValidationError(f"缺少记忆范围目录: {', '.join(unknown)}")
        self._locations = {scope: Path(path) for scope, path in locations.items()}
        self._access = access
        self._session_id = session_id
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._entries: dict[MemoryScope, dict[str, MemoryEntry]] = {
            scope: {} for scope in access.scopes
        }
        self._signatures: dict[MemoryScope, tuple[tuple[str, int, int], ...]] = {}
        self._loaded_scopes: set[MemoryScope] = set()
        self._diagnostics: list[MemoryDiagnostic] = []

    # ---------------------------------------------------------------- 只读

    @property
    def access(self) -> MemoryAccess:
        return self._access

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def session_dir(self) -> Path:
        """会话范围目录。子代理复用它来读父会话的会话记忆。"""
        return self._locations["session"]

    @property
    def diagnostics(self) -> tuple[MemoryDiagnostic, ...]:
        return tuple(self._diagnostics)

    def path_for(self, scope: MemoryScope) -> Path:
        """范围目录。未授权范围抛 :class:`MemoryPermissionError`。"""
        self._require_scope(scope)
        return self._locations[scope]

    def status(self) -> tuple[MemoryScopeStatus, ...]:
        """按固定顺序返回各范围的条数。"""
        self.refresh_if_changed()
        return tuple(
            MemoryScopeStatus(
                scope=scope,
                path=self._locations[scope],
                count=len(self._entries.get(scope, {})),
                writable=self._access.writable,
            )
            for scope in STORED_MEMORY_SCOPES
            if scope in self._access.scopes
        )

    def list_entries(self, scope: MemoryScope | None = None) -> list[MemoryEntry]:
        """列出记忆，按更新时间倒序。``scope = None`` 表示全部授权范围。"""
        self.refresh_if_changed()
        if scope is not None:
            self._require_scope(scope)
            entries = list(self._entries.get(scope, {}).values())
        else:
            entries = [
                entry
                for current in self._access.scopes
                for entry in self._entries[current].values()
            ]
        entries.sort(key=lambda entry: (-entry.updated_at, entry.id))
        return entries

    def get(self, memory_id: str) -> MemoryEntry:
        """按完整 id 或唯一前缀取一条记忆。"""
        self.refresh_if_changed()
        return self._resolve(memory_id)

    def search(self, query: str, *, limit: int = 20) -> list[MemorySearchHit]:
        """在授权范围内检索内容、标签与类别。"""
        self.refresh_if_changed()
        hits = rank_memories(self.list_entries(), query)
        return hits[: max(0, limit)]

    def reload(self) -> MemoryReloadReport:
        """丢掉缓存，重新读取全部授权范围。"""
        self._entries = {scope: {} for scope in self._access.scopes}
        self._signatures.clear()
        self._loaded_scopes.clear()
        self._diagnostics.clear()
        self.refresh()
        counts: tuple[tuple[MemoryScope, int], ...] = tuple(
            (scope, len(self._entries.get(scope, {})))
            for scope in STORED_MEMORY_SCOPES
            if scope in self._access.scopes
        )
        return MemoryReloadReport(
            total=sum(count for _, count in counts),
            counts=counts,
            diagnostics=self.diagnostics,
        )

    # ---------------------------------------------------------------- 写入

    def add(
        self,
        *,
        content: str,
        kind: MemoryKind,
        scope: MemoryScope,
        tags: Sequence[str] = (),
        importance: float = 0.6,
        confidence: float = 1.0,
        source_kind: str = "user",
        source_detail: str = "",
    ) -> MemoryEntry:
        """新增一条记忆并立即落盘。"""
        self._require_write(scope)
        if source_kind not in ("user", "agent"):
            raise MemoryValidationError(f"未知的记忆来源: {source_kind!r}")
        if source_kind == "agent" and confidence >= 1.0:
            raise MemoryValidationError("Agent 推断的记忆置信度必须低于 1")
        now = self._clock.now_ms()
        entry = MemoryEntry(
            id=_new_id(),
            content=content,
            kind=kind,
            scope=scope,
            source=MemorySource(
                kind="agent" if source_kind == "agent" else "user",
                session_id=self._session_id,
                detail=source_detail,
            ),
            created_at=now,
            updated_at=now,
            importance=importance,
            confidence=confidence,
            tags=tuple(tags),
        )
        self.refresh_if_changed()
        while entry.id in self._entries[scope]:
            entry = replace(entry, id=_new_id())
        self._write(entry)
        self._entries[scope][entry.id] = entry
        self._refresh_signature(scope)
        return entry

    def update(
        self,
        memory_id: str,
        *,
        content: str | None = None,
        kind: MemoryKind | None = None,
        tags: Sequence[str] | None = None,
        importance: float | None = None,
        confidence: float | None = None,
        expected_updated_at: int | None = None,
    ) -> MemoryEntry:
        """更新一条记忆。范围、来源与创建时间保持不变。

        ``expected_updated_at`` 是乐观并发检查：调用方读到的是旧版本时，更新会
        在写入前失败，避免覆盖另一方的修改。
        """
        self.refresh_if_changed()
        current = self._resolve(memory_id)
        self._require_write(current.scope)
        if expected_updated_at is not None and current.updated_at != expected_updated_at:
            raise MemoryConflictError(
                f"记忆 {current.id} 已被其他操作修改"
                f"（当前版本 {current.updated_at}，期望 {expected_updated_at}）"
            )
        if kind is not None and kind not in MEMORY_KINDS:
            raise MemoryValidationError(f"未知的记忆类别: {kind!r}")
        # 版本标记必须严格递增，否则同一毫秒内的两次更新无法区分。
        updated = replace(
            current,
            content=current.content if content is None else content,
            kind=current.kind if kind is None else kind,
            tags=current.tags if tags is None else tuple(tags),
            importance=current.importance if importance is None else importance,
            confidence=current.confidence if confidence is None else confidence,
            updated_at=max(self._clock.now_ms(), current.updated_at + 1),
        )
        if updated == current:
            return current
        self._write(updated)
        self._entries[current.scope][current.id] = updated
        self._refresh_signature(current.scope)
        return updated

    def delete(self, memory_id: str) -> MemoryEntry:
        """删除一条记忆并立即从缓存移除。"""
        self.refresh_if_changed()
        entry = self._resolve(memory_id)
        self._require_write(entry.scope)
        path = self._entry_path(entry.scope, entry.id)
        try:
            path.unlink()
        except FileNotFoundError as exc:
            raise MemoryNotFoundError(f"记忆文件已经不存在: {path}") from exc
        except OSError as exc:
            raise MemoryStorageError(f"无法删除记忆文件 {path}: {exc}") from exc
        self._entries[entry.scope].pop(entry.id, None)
        self._refresh_signature(entry.scope)
        return entry

    # ---------------------------------------------------------------- 刷新

    def refresh(self) -> None:
        """重新读取全部授权范围。"""
        diagnostics: list[MemoryDiagnostic] = []
        for scope in self._access.scopes:
            entries, signature, issues = self._scan(scope)
            self._entries[scope] = entries
            self._signatures[scope] = signature
            self._loaded_scopes.add(scope)
            diagnostics.extend(issues)
        self._diagnostics = diagnostics
        for issue in diagnostics:
            logger.warning("跳过记忆文件 %s：%s", issue.path, issue.message)

    def refresh_if_changed(self) -> None:
        """按文件签名重读发生变化的范围。"""
        changed = False
        diagnostics: list[MemoryDiagnostic] = []
        for scope in self._access.scopes:
            signature, issues = self._signature(scope)
            diagnostics.extend(issues)
            if scope not in self._loaded_scopes or signature != self._signatures.get(scope):
                entries, actual, scan_issues = self._scan(scope)
                self._entries[scope] = entries
                self._signatures[scope] = actual
                self._loaded_scopes.add(scope)
                diagnostics.extend(scan_issues)
                changed = True
        if changed or diagnostics:
            self._diagnostics = diagnostics
        if changed:
            for issue in diagnostics:
                logger.warning("跳过记忆文件 %s：%s", issue.path, issue.message)

    # ---------------------------------------------------------------- 内部

    def _require_scope(self, scope: MemoryScope) -> None:
        if scope not in STORED_MEMORY_SCOPES or not self._access.allows(scope):
            raise MemoryPermissionError(f"当前会话不能访问 {scope} 范围的记忆")

    def _require_write(self, scope: MemoryScope) -> None:
        self._require_scope(scope)
        if not self._access.writable:
            raise MemoryPermissionError("当前会话只能读取记忆，不能修改")

    def _resolve(self, memory_id: str) -> MemoryEntry:
        text = memory_id.strip()
        if not text:
            raise MemoryNotFoundError("记忆 id 不能为空")
        exact: list[MemoryEntry] = []
        prefix: list[MemoryEntry] = []
        for scope in self._access.scopes:
            for entry in self._entries.get(scope, {}).values():
                if entry.id == text:
                    exact.append(entry)
                elif entry.id.startswith(text):
                    prefix.append(entry)
        if exact:
            if len(exact) > 1:
                raise MemoryValidationError(f"记忆 id {text!r} 在多个范围里重复")
            return exact[0]
        if not prefix:
            raise MemoryNotFoundError(f"没有找到记忆 {text!r}")
        if len(prefix) > 1:
            ids = ", ".join(sorted(entry.id for entry in prefix))
            raise MemoryValidationError(f"记忆前缀 {text!r} 不唯一：{ids}")
        return prefix[0]

    def _scan(
        self, scope: MemoryScope
    ) -> tuple[dict[str, MemoryEntry], tuple[tuple[str, int, int], ...], list[MemoryDiagnostic]]:
        directory = self._locations[scope]
        diagnostics: list[MemoryDiagnostic] = []
        try:
            if not directory.exists():
                return {}, (), diagnostics
            if not directory.is_dir():
                diagnostics.append(MemoryDiagnostic(str(directory), "记忆路径不是目录"))
                return {}, (), diagnostics
            files = sorted(
                path for path in directory.iterdir() if path.name.endswith(_MEMORY_SUFFIX)
            )
        except OSError as exc:
            diagnostics.append(MemoryDiagnostic(str(directory), f"无法读取记忆目录：{exc}"))
            return {}, (), diagnostics

        entries: dict[str, MemoryEntry] = {}
        signature: list[tuple[str, int, int]] = []
        for path in files:
            try:
                stat = path.stat()
            except OSError as exc:
                diagnostics.append(MemoryDiagnostic(str(path), f"无法读取文件状态：{exc}"))
                continue
            signature.append((path.name, stat.st_mtime_ns, stat.st_size))
            if path.is_symlink():
                diagnostics.append(MemoryDiagnostic(str(path), "记忆文件不能是符号链接"))
                continue
            if not path.is_file():
                diagnostics.append(MemoryDiagnostic(str(path), "记忆路径不是普通文件"))
                continue
            if stat.st_size > MAX_MEMORY_FILE_BYTES:
                diagnostics.append(
                    MemoryDiagnostic(
                        str(path),
                        f"记忆文件超过 {MAX_MEMORY_FILE_BYTES} 字节",
                    )
                )
                continue
            memory_id = path.stem
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                diagnostics.append(MemoryDiagnostic(str(path), f"无法读取文件：{exc}"))
                continue
            try:
                entry = load_memory(
                    text,
                    scope=scope,
                    expected_id=memory_id,
                    path=str(path),
                )
            except MemoryFormatError as exc:
                diagnostics.append(MemoryDiagnostic(str(path), str(exc)))
                continue
            if entry.id in entries:
                diagnostics.append(MemoryDiagnostic(str(path), f"记忆 id {entry.id!r} 重复"))
                continue
            entries[entry.id] = entry
        return entries, tuple(signature), diagnostics

    def _signature(
        self, scope: MemoryScope
    ) -> tuple[tuple[tuple[str, int, int], ...], list[MemoryDiagnostic]]:
        directory = self._locations[scope]
        diagnostics: list[MemoryDiagnostic] = []
        try:
            if not directory.exists():
                return (), diagnostics
            if not directory.is_dir():
                return (), [MemoryDiagnostic(str(directory), "记忆路径不是目录")]
            values: list[tuple[str, int, int]] = []
            for path in directory.iterdir():
                if not path.name.endswith(_MEMORY_SUFFIX):
                    continue
                try:
                    stat = path.stat()
                except OSError as exc:
                    diagnostics.append(MemoryDiagnostic(str(path), f"无法读取文件状态：{exc}"))
                    continue
                values.append((path.name, stat.st_mtime_ns, stat.st_size))
            values.sort()
            return tuple(values), diagnostics
        except OSError as exc:
            diagnostics.append(MemoryDiagnostic(str(directory), f"无法读取记忆目录：{exc}"))
            return (), diagnostics

    def _refresh_signature(self, scope: MemoryScope) -> None:
        signature, issues = self._signature(scope)
        self._signatures[scope] = signature
        self._loaded_scopes.add(scope)
        if issues:
            self._diagnostics = [*self._diagnostics, *issues]
            for issue in issues:
                logger.warning("跳过记忆文件 %s：%s", issue.path, issue.message)

    def _entry_path(self, scope: MemoryScope, memory_id: str) -> Path:
        directory = self._locations[scope]
        path = directory / f"{memory_id}{_MEMORY_SUFFIX}"
        try:
            parent = path.parent.resolve()
            base = directory.resolve()
        except OSError as exc:
            raise MemoryStorageError(f"无法解析记忆目录 {directory}: {exc}") from exc
        if parent != base:
            raise MemoryPermissionError(f"记忆路径越界: {path}")
        if path.is_symlink():
            raise MemoryPermissionError(f"记忆文件不能是符号链接: {path}")
        return path

    def _write(self, entry: MemoryEntry) -> None:
        directory = self._locations[entry.scope]
        path = self._entry_path(entry.scope, entry.id)
        try:
            directory.mkdir(parents=True, exist_ok=True)
            os.chmod(directory, 0o700)
        except OSError as exc:
            raise MemoryStorageError(f"无法创建记忆目录 {directory}: {exc}") from exc
        temporary = directory / f".{entry.id}.{uuid.uuid4().hex}.tmp"
        try:
            with temporary.open("w", encoding="utf-8", newline="\n") as handle:
                handle.write(dump_memory(entry))
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        except OSError as exc:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as cleanup_error:
                logger.debug("清理临时记忆文件失败：%s", cleanup_error)
            raise MemoryStorageError(f"无法写入记忆文件 {path}: {exc}") from exc


def build_memory_store(
    *,
    options: MemoryOptions,
    session_id: str,
    session_dir: Path,
    access: MemoryAccess,
    parent: MemorySessionRef | None = None,
    clock: Clock | None = None,
) -> MemoryStore:
    """按授权范围建立存储。

    ``session`` 范围优先使用父会话的位置：子代理读的是父会话当前的会话记忆，不会
    在派生时新建一份只有自己看得到的空目录。
    """

    if not options.enabled or not access.scopes:
        raise MemoryValidationError("没有启用任何记忆范围")
    locations: dict[MemoryScope, Path] = {
        "user": options.agent_dir / "memory" / "user",
        "project": options.project_dir,
    }
    if parent is not None and "session" in access.scopes:
        locations["session"] = parent.session_dir
    else:
        locations["session"] = session_dir
    return MemoryStore(
        locations=locations,
        access=access,
        session_id=session_id,
        clock=clock,
    )


def _new_id() -> str:
    return f"mem-{uuid.uuid4().hex[:12]}"
