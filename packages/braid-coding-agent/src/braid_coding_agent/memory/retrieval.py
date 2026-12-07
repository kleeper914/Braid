"""基础检索：按内容、标签与类别给记忆打分。

第一阶段不引入向量检索。查询先拆成英文词与中文二元组，再按标签命中、正文命中、
重要性与置信度排序。排序是确定性的：同分时按更新时间、id 排列，测试可复现。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from braid_coding_agent.memory.model import MemoryEntry, MemorySearchHit

__all__ = ["query_terms", "rank_memories"]

_TERM_PATTERN = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+")
_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "for",
        "how",
        "is",
        "of",
        "the",
        "this",
        "to",
        "what",
        "with",
        "的",
        "了",
        "是",
        "在",
        "我",
        "你",
        "他",
        "她",
        "它",
        "请",
        "帮",
        "一下",
        "怎么",
        "什么",
        "如何",
    }
)


def query_terms(query: str) -> tuple[str, ...]:
    """把查询拆成可匹配的词项；中文按二元组补充。"""

    normalized = query.casefold()
    terms: list[str] = []
    for match in _TERM_PATTERN.finditer(normalized):
        token = match.group(0)
        if token.isascii():
            if len(token) > 1 and token not in _STOP_WORDS:
                terms.append(token)
            continue
        if token in _STOP_WORDS:
            continue
        if len(token) == 1:
            terms.append(token)
            continue
        terms.extend(token[index : index + 2] for index in range(len(token) - 1))
        if len(token) >= 4:
            terms.append(token)
    return tuple(dict.fromkeys(terms))


def rank_memories(
    entries: Iterable[MemoryEntry],
    query: str,
    *,
    exclude: Sequence[str] = (),
) -> list[MemorySearchHit]:
    """按查询给记忆打分，返回分数大于 0 的命中。"""

    terms = query_terms(query)
    if not terms:
        return []
    excluded = set(exclude)
    phrase = query.strip().casefold()
    hits: list[MemorySearchHit] = []
    for entry in entries:
        if entry.id in excluded:
            continue
        content = entry.content.casefold()
        tags = set(entry.tags)
        matched: list[str] = []
        score = 0.0
        if phrase and phrase in content:
            score += 8.0
        if phrase and phrase in tags:
            score += 8.0
        for term in terms:
            term_score = 0.0
            if term in tags:
                term_score += 5.0
            occurrences = content.count(term)
            if occurrences:
                term_score += 2.0 * min(occurrences, 3)
            if term in entry.kind:
                term_score += 1.0
            if term_score:
                matched.append(term)
                score += term_score
        if score <= 0:
            continue
        score += entry.importance * 2.0 + entry.confidence
        if entry.source.kind == "user":
            score += 0.5
        hits.append(
            MemorySearchHit(
                entry=entry,
                score=round(score, 4),
                matched_terms=tuple(dict.fromkeys(matched)),
            )
        )
    hits.sort(key=lambda hit: (-hit.score, -hit.entry.updated_at, hit.entry.id))
    return hits
