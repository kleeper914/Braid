"""敏感信息过滤：观测输出里不记录 API Key、完整环境变量与凭证文件内容。

三层策略，按开销从低到高：

1. 已知秘密值：装配时收进来的凭证原文，逐字替换；
2. 键名模式：``api_key`` / ``password`` / ``token`` / ``secret`` 一类键的值整体替换；
3. 值形状：``sk-`` 开头的长串、PEM 私钥块、``Bearer <token>``。

过滤只作用于写向 stderr 的日志与会话文件里的审计条目，绝不改发往模型的消息：
工具参数要照原样交给执行层，观测层拿到的是同一份数据的副本。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

from braid_ai.types import JsonValue

REDACTED = "[REDACTED]"

#: 值形状。``sk-`` 覆盖 OpenAI / DeepSeek，``ghp_`` / ``github_pat_`` 覆盖 GitHub，
#: ``AKIA`` 覆盖 AWS；都是"看起来就像密钥"的高置信片段。
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bAKIA[A-Z0-9]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"),
)

#: 键名里出现这些片段就整体替换值，避免"我知道值长什么样"之外的泄漏。
_SENSITIVE_KEY_PARTS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "token",
    "secret",
    "password",
    "passwd",
    "credential",
    "authorization",
    "private_key",
    "access_key",
)


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(part in lowered for part in _SENSITIVE_KEY_PARTS)


class Redactor:
    """一份秘密清单 + 一组形状规则。构造一次，日志与审计共用。"""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        self._secrets: tuple[str, ...] = tuple(
            sorted(
                (secret for secret in secrets if secret),
                key=len,
                reverse=True,
            )
        )

    def add(self, secret: str) -> None:
        """追加一个已知秘密值。重复值不影响结果。"""
        if secret and secret not in self._secrets:
            self._secrets = (*self._secrets, secret)

    def redact_text(self, text: str) -> str:
        """按已知值与形状规则替换文本里的秘密片段。"""
        cleaned = text
        for secret in self._secrets:
            if secret in cleaned:
                cleaned = cleaned.replace(secret, REDACTED)
        for pattern in _SECRET_PATTERNS:
            cleaned = pattern.sub(REDACTED, cleaned)
        return cleaned

    def redact_value(self, value: JsonValue) -> JsonValue:
        """递归处理 JSON 值：敏感键整体替换，字符串走文本规则。"""
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, Mapping):
            return {
                key: (REDACTED if _is_sensitive_key(key) else self.redact_value(item))
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [self.redact_value(item) for item in value]
        return value


def redact_mapping(value: Mapping[str, JsonValue], *, secrets: Iterable[str] = ()) -> JsonValue:
    """一次性构造过滤器并处理一个映射。给不想持有 :class:`Redactor` 的调用方用。"""
    return Redactor(secrets).redact_value(dict(value))
