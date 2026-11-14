"""项目上下文快照：把两类规则合成一份可刷新的状态。

``PromptBuilder.context_files`` 在装配期就固定了。Codex 与 Claude Code 也只在会话
启动时读规则文件；S35 要的是"改完规则下一回合就生效"，于是这里保存加载参数，让
``AgentSession`` 在每次 ``prompt()`` 之前重读磁盘，按**原文内容哈希**判断有没有变化。

哈希按截断前的原文与文件路径一起算：被 32k 预算裁掉的那半段发生变化，模型手上的
文本没变，但磁盘规则确实变了，下一次刷新必须发现它。变化只更新 ``context_files``，
系统消息的 ``project_context`` 补丁仍由既有的分节差分算出，协议形状不变。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from braid_ai.utils.clock import Clock, SystemClock
from braid_coding_agent.prompt.context_files import (
    DEFAULT_MAX_TOTAL_CHARS,
    ContextFile,
    apply_budget,
    load_instruction_files,
    load_project_context_files,
)

_KIND_LABELS: dict[str, str] = {
    "global": "全局",
    "project": "项目",
    "instructions": "指令",
}


@dataclass(slots=True, frozen=True)
class ContextSnapshot:
    """一次加载的结果：生效的文件、内容指纹与呈现所需的数据。"""

    files: tuple[ContextFile, ...]
    digest: str
    loaded_at_ms: int
    changed_at_ms: int | None
    max_total_chars: int
    project_files_enabled: bool
    instructions_enabled: bool
    instructions: tuple[str, ...]
    raw_chars: int

    def status_lines(self) -> list[str]:
        """``/context`` 的文本：来源开关、逐文件字符数、截断情况与变化时间。"""
        used = sum(len(item.content) for item in self.files)
        lines = [
            "项目规则："
            f"{'开' if self.project_files_enabled else '关'} · 额外指令："
            f"{'开' if self.instructions_enabled else '关'} · 预算 {self.max_total_chars} 字符",
            f"已加载 {len(self.files)} 个文件 · 合计 {used} 字符",
        ]
        for item in self.files:
            suffix = f" · 已截断（原文 {item.original_chars} 字符）" if item.truncated else ""
            label = _KIND_LABELS.get(item.kind, item.kind)
            lines.append(f"  [{label}] {item.path} · {len(item.content)} 字符{suffix}")
        if self.changed_at_ms is None:
            lines.append("最近变化：本次启动后未变化")
        else:
            lines.append(f"最近变化：{_format_ms(self.changed_at_ms)}")
        return lines


class ProjectContext:
    """持有加载参数，在两次提问之间重读规则文件。

    构造时读一次；:meth:`refresh` 返回 ``True`` 表示磁盘内容与上一份快照不同。禁用
    两类来源时完全不碰磁盘，便于 ``--no-project-context`` 与 ``--no-instructions``
    做隔离调试。
    """

    def __init__(
        self,
        *,
        cwd: str | Path,
        agent_dir: str | Path | None = None,
        instructions: Sequence[str] = (),
        project_files: bool = True,
        extra_instructions: bool = True,
        max_total_chars: int = DEFAULT_MAX_TOTAL_CHARS,
        clock: Clock | None = None,
    ) -> None:
        self._cwd = str(Path(cwd).expanduser().resolve())
        self._agent_dir = (
            str(Path(agent_dir).expanduser().resolve()) if agent_dir is not None else None
        )
        self._instructions = tuple(instructions)
        self._project_files = project_files
        self._extra_instructions = extra_instructions
        self._max_total_chars = max_total_chars
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._loaded_at_ms = self._clock.now_ms()
        self._refresh_count = 0
        self._snapshot = self._load(changed_at_ms=None)

    @property
    def snapshot(self) -> ContextSnapshot:
        return self._snapshot

    @property
    def files(self) -> tuple[ContextFile, ...]:
        """当前应当交给 ``PromptBuilder`` 的文件（已应用预算）。"""
        return self._snapshot.files

    @property
    def instructions(self) -> tuple[str, ...]:
        return self._instructions

    @property
    def refresh_count(self) -> int:
        return self._refresh_count

    def refresh(self) -> bool:
        """重读磁盘；内容变化时更新快照并返回 ``True``。"""
        candidate = self._load(changed_at_ms=self._snapshot.changed_at_ms)
        self._refresh_count += 1
        if candidate.digest == self._snapshot.digest:
            return False
        self._snapshot = replace(candidate, changed_at_ms=self._clock.now_ms())
        return True

    def status_lines(self) -> list[str]:
        return self._snapshot.status_lines()

    def _load(self, *, changed_at_ms: int | None) -> ContextSnapshot:
        project = (
            load_project_context_files(self._cwd, agent_dir=self._agent_dir, max_total_chars=0)
            if self._project_files
            else []
        )
        extra = (
            load_instruction_files(self._cwd, self._instructions)
            if self._extra_instructions
            else []
        )
        seen = {item.path for item in project}
        merged = [*project, *(item for item in extra if item.path not in seen)]
        raw_chars = sum(len(item.content) for item in merged)
        return ContextSnapshot(
            files=tuple(apply_budget(merged, self._max_total_chars)),
            digest=_digest(merged),
            loaded_at_ms=self._loaded_at_ms,
            changed_at_ms=changed_at_ms,
            max_total_chars=self._max_total_chars,
            project_files_enabled=self._project_files,
            instructions_enabled=self._extra_instructions,
            instructions=self._instructions,
            raw_chars=raw_chars,
        )


def _digest(files: Sequence[ContextFile]) -> str:
    payload = json.dumps(
        [[item.path, item.content] for item in files],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _format_ms(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(timestamp_ms / 1000).strftime("%Y-%m-%d %H:%M:%S")


__all__ = ["ContextSnapshot", "ProjectContext"]
