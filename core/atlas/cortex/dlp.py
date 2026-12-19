from __future__ import annotations

import re
from typing import Tuple

# 高风险敏感凭据脱敏规则（写入索引库前强制执行，绝不存明文密钥）
_DLP_RULES: list[tuple[str, re.Pattern[str], str]] = [
    (
        "PRIVATE_KEY_BLOCK",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED:PRIVATE_KEY]",
    ),
    (
        "OPENAI_OR_SK_KEY",
        re.compile(r"\bsk-(?:proj-|live-|test-|ant-api\d+-)?[A-Za-z0-9_-]{20,}\b"),
        "[REDACTED:API_KEY]",
    ),
    (
        "GITHUB_TOKEN",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{30,}\b"),
        "[REDACTED:GITHUB_TOKEN]",
    ),
    (
        "GOOGLE_API_KEY",
        re.compile(r"\bAIza[0-9A-Za-z\-_]{30,}\b"),
        "[REDACTED:GOOGLE_API_KEY]",
    ),
    (
        "AWS_ACCESS_KEY",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "[REDACTED:AWS_KEY]",
    ),
    (
        "BEARER_TOKEN",
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]{24,}={0,2}\b"),
        "Bearer [REDACTED:TOKEN]",
    ),
    (
        "JWT_TOKEN",
        re.compile(r"\beyJ[A-Za-z0-9_-]{12,}\.eyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\b"),
        "[REDACTED:JWT]",
    ),
    (
        "KV_SECRET",
        re.compile(
            r"""(?ai)\b((?:api[_-]?key|secret[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|password|passwd|db_password)["']?\s*[:=]\s*["']?)([A-Za-z0-9_\-./+]{12,})(["']?)"""
        ),
        r"\1[REDACTED:SECRET]\3",
    ),
]

_DATA_URI_BASE64 = re.compile(r"data:[a-zA-Z0-9/+.-]+;base64,[A-Za-z0-9+/=]{200,}")


def sanitize_text(text: str, max_chars: int = 12000) -> Tuple[str, dict[str, int]]:
    """脱敏 + 剥离超大 base64 + 合理截断，返回 (清洗后文本, 命中规则计数)。"""
    if not text:
        return "", {}

    hits: dict[str, int] = {}
    cleaned = _DATA_URI_BASE64.sub("[INLINE_BASE64_OMITTED]", text)

    for rule_name, pattern, repl in _DLP_RULES:
        cleaned, count = pattern.subn(repl, cleaned)
        if count:
            hits[rule_name] = hits.get(rule_name, 0) + count

    if max_chars and len(cleaned) > max_chars:
        head = cleaned[: int(max_chars * 0.7)]
        tail = cleaned[-int(max_chars * 0.2) :]
        omitted = len(cleaned) - len(head) - len(tail)
        cleaned = f"{head}\n\n... [已折叠 {omitted:,} 字符以保持索引轻量] ...\n\n{tail}"

    return cleaned, hits
