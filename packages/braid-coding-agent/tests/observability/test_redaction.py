"""敏感信息过滤：日志与审计记录里不得出现 API Key、完整环境变量与凭证内容。

覆盖 roadmap S46 验收场景 3：日志中搜索不到 API Key。
过滤器按"已知秘密值 + 键名模式 + 值形状"三层拦截，只作用在观测输出层，
不改动发往模型的输入（那里需要完整工具参数）。
"""

from __future__ import annotations

import json

from braid_coding_agent.observability.redaction import Redactor, redact_mapping


def test_known_secret_value_is_masked_everywhere() -> None:
    redactor = Redactor(secrets=["sk-live-secret-12345"])
    text = "调用端点时用了 sk-live-secret-12345 作为凭证"
    assert "sk-live-secret-12345" not in redactor.redact_text(text)
    assert "[REDACTED]" in redactor.redact_text(text)


def test_key_like_pattern_is_masked_without_known_secret() -> None:
    redactor = Redactor()
    assert "sk-" not in redactor.redact_text("Authorization: Bearer sk-abcdefghijklmnopqrstuvwx")


def test_nested_structures_are_redacted_recursively() -> None:
    redactor = Redactor(secrets=["sk-known-99999"])
    value = {
        "command": "curl -H 'Authorization: Bearer sk-known-99999' https://api.example.com",
        "env": {"DEEPSEEK_API_KEY": "sk-known-99999", "HOME": "/home/me"},
        "note": "nothing secret here",
    }
    cleaned = redactor.redact_value(value)
    assert cleaned["note"] == "nothing secret here"
    assert cleaned["env"]["HOME"] == "/home/me"
    assert "sk-known-99999" not in json.dumps(cleaned, ensure_ascii=False)


def test_sensitive_key_names_are_masked_even_with_unknown_values() -> None:
    redactor = Redactor()
    cleaned = redactor.redact_value(
        {"api_key": "abcd1234", "password": "hunter2", "access_token": "tok_xyz", "path": "/tmp/a"}
    )
    assert cleaned["api_key"] == "[REDACTED]"
    assert cleaned["password"] == "[REDACTED]"
    assert cleaned["access_token"] == "[REDACTED]"
    assert cleaned["path"] == "/tmp/a"


def test_redact_mapping_uses_same_policy() -> None:
    cleaned = redact_mapping({"token": "tok_secret", "count": 3}, secrets=["tok_secret"])
    assert cleaned["token"] == "[REDACTED]"
    assert cleaned["count"] == 3
