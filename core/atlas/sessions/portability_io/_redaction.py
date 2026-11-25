"""导出用的共享脱敏与密钥字面量检测。

会话导出和 Profile 导出都必须先经过 :func:`scrub_text` / :func:`scrub_payload`，
清洗后再用 :func:`assert_no_secret_literals` 做一次 fail-closed 扫描：任何仍然
呈现 API key 形状、又不是 ``${VAR}`` 引用的字面量都会让导出被拒绝。
"""

from __future__ import annotations

import json
import re
from typing import Any

__all__ = [
    "SecretLiteralError",
    "assert_no_secret_literals",
    "find_secret_literals",
    "scrub_payload",
    "scrub_text",
]

# ``${VAR}`` / ``${VAR:-default}`` 是配置里允许的凭据引用，不是字面量。
_ENV_REF_RE = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*(?::[^}]*)?\}")

#: 已知的 API key / 私钥形状。只用于清洗后的复核；正常输入会被引擎先行遮盖。
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?<![A-Za-z0-9])sk_(?:live|test)_[A-Za-z0-9]{16,}"),
    re.compile(r"(?<![A-Za-z0-9])(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"),
    re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"),
    re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"(?<![A-Za-z0-9])(?:npm|glpat|hf|dop_v1)_[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?<![A-Za-z0-9])SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?<![A-Za-z0-9])Bearer\s+[A-Za-z0-9._~+/=-]{24,}"),
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
        re.DOTALL,
    ),
)
_MAX_REPORTED = 8


class SecretLiteralError(ValueError):
    """清洗后仍留下密钥形状的字面量；导出必须拒绝，不能带着明文发布。"""


def find_secret_literals(text: object) -> list[str]:
    """返回 *text* 中形如 API key / 私钥的字面量（已排除 ``${VAR}`` 引用）。"""
    scan = _ENV_REF_RE.sub("", str(text or ""))
    found: list[str] = []
    for pattern in _SECRET_PATTERNS:
        for match in pattern.finditer(scan):
            literal = match.group(0)
            if literal not in found:
                found.append(literal)
    return found[:_MAX_REPORTED]


def scrub_text(text: str) -> tuple[str, int]:
    """单段文本过一遍强制出口脱敏；返回 ``(清洗后文本, 是否发生变化)``。"""
    if not isinstance(text, str) or not text:
        return text, 0
    from atlas.security.redaction import redact_for_egress

    cleaned = redact_for_egress(text)
    return cleaned, int(cleaned != text)


def _count_changes(before: Any, after: Any) -> int:
    """递归对比清洗前后的 JSON 形状，统计发生变化的叶子数。

    ``redact_structured`` 保持映射的插入顺序（只可能改写键名），因此同长度的
    字典按位置配对即可覆盖「键被脱敏」的情况。
    """
    if isinstance(before, dict) and isinstance(after, dict):
        before_keys, after_keys = list(before), list(after)
        if len(before_keys) != len(after_keys):
            common = sum(
                _count_changes(before[key], after[key]) for key in before_keys if key in after
            )
            return common + max(len(before_keys), len(after_keys))
        count = 0
        for old_key, new_key in zip(before_keys, after_keys, strict=True):
            count += int(str(old_key) != str(new_key))
            count += _count_changes(before[old_key], after[new_key])
        return count
    if isinstance(before, (list, tuple)) and isinstance(after, (list, tuple)):
        return sum(
            _count_changes(left, right) for left, right in zip(before, after, strict=False)
        ) + abs(len(before) - len(after))
    if before != after:
        return 1
    return 0


def scrub_payload(payload: Any) -> tuple[Any, int]:
    """结构化载荷走 :func:`redact_structured`；返回 ``(清洗后载荷, 变化叶子数)``。"""
    from atlas.security.redaction import redact_structured

    cleaned = redact_structured(payload)
    return cleaned, _count_changes(payload, cleaned)


def assert_no_secret_literals(payload: Any, *, origin: str = "导出内容") -> None:
    """序列化后复核；发现密钥字面量就抛出 :class:`SecretLiteralError`。"""
    serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    literals = find_secret_literals(serialized)
    if literals:
        raise SecretLiteralError(
            f"{origin}仍包含 {len(literals)} 处密钥字面量；已拒绝导出。"
            "请在配置中改用 ${VAR} 形式的引用。"
        )
