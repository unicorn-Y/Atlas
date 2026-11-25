"""Deterministic token-budget primitives for context assembly.

The default estimator is a characters-per-token heuristic: it never tokenizes,
never calls a provider, and depends only on the text it is given, so two runs
that hold the same inputs produce the same numbers under any
``PYTHONHASHSEED``. A caller that owns a real tokenizer passes any object with
an ``estimate(text) -> int`` method; the assembler uses only that method.

Clipping is the budget enforcement point, so it is conservative: it accepts a
candidate only after the configured estimator confirms it fits. A pathological
(non-monotone) estimator can therefore make clipping less efficient, never
overshoot the cap.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

__all__ = [
    "DEFAULT_CHARS_PER_TOKEN",
    "TRUNCATION_MARKER",
    "HeuristicEstimator",
    "TokenEstimator",
    "allocate_order",
    "clip_text",
    "coerce_estimator",
    "fit_prefix",
    "require_non_negative_int",
]

#: Default heuristic: four characters per token, mirroring the kernel's
#: ``BYTES_PER_TOKEN`` constant and DSH's session-reference sizing heuristic.
DEFAULT_CHARS_PER_TOKEN = 4

#: Marker appended to clipped text. The marker is constant (it carries no
#: per-call numbers) so the fit search stays monotone in the prefix length.
TRUNCATION_MARKER = "\n\u2026 [truncated to fit the context budget]"


class TokenEstimator(Protocol):
    """Anything that can price a string in tokens."""

    def estimate(self, text: str) -> int:
        """Return the estimated token count of ``text`` (non-negative)."""


@dataclass(frozen=True, slots=True)
class HeuristicEstimator:
    """Characters-per-token estimator; the default when none is supplied."""

    chars_per_token: int = DEFAULT_CHARS_PER_TOKEN

    def __post_init__(self) -> None:
        require_non_negative_int(self.chars_per_token, "chars_per_token")
        if self.chars_per_token < 1:
            raise ValueError("chars_per_token must be at least 1")

    def estimate(self, text: str) -> int:
        if not text:
            return 0
        return (len(text) + self.chars_per_token - 1) // self.chars_per_token


@dataclass(frozen=True, slots=True)
class _FunctionEstimator:
    """Adapter for a plain ``Callable[[str], int]`` estimator."""

    function: Callable[[str], int]

    def estimate(self, text: str) -> int:
        value = self.function(text)
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError("token estimator callables must return an int")
        if value < 0:
            raise ValueError("token estimator callables must not return negative counts")
        return value


EstimatorLike = TokenEstimator | Callable[[str], int] | None


def coerce_estimator(estimator: EstimatorLike = None) -> TokenEstimator:
    """Normalize ``None``, a protocol object, or a plain callable."""
    if estimator is None:
        return HeuristicEstimator()
    if hasattr(estimator, "estimate") and callable(getattr(estimator, "estimate")):
        return estimator  # type: ignore[return-value]
    if callable(estimator):
        return _FunctionEstimator(estimator)
    raise TypeError("estimator must expose estimate(text) -> int or be callable")


def require_non_negative_int(value: object, name: str) -> int:
    """Validate a budget field and return it typed as ``int``."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int")
    if value < 0:
        raise ValueError(f"{name} must not be negative")
    return value


def fit_prefix(text: str, limit: int, estimator: EstimatorLike = None) -> str:
    """Return the longest character prefix of ``text`` within ``limit`` tokens.

    Precondition failures (empty text, non-positive limit) return ``""``.
    """
    resolved = coerce_estimator(estimator)
    limit = require_non_negative_int(limit, "limit")
    if limit <= 0 or not text:
        return ""
    if resolved.estimate(text) <= limit:
        return text
    low, high, best = 0, len(text), 0
    while low <= high:
        middle = (low + high) // 2
        if resolved.estimate(text[:middle]) <= limit:
            best = middle
            low = middle + 1
        else:
            high = middle - 1
    return text[:best]


def clip_text(
    text: str,
    limit: int,
    estimator: EstimatorLike = None,
    *,
    marker: str = TRUNCATION_MARKER,
) -> tuple[str, bool]:
    """Fit ``text`` into ``limit`` tokens, appending a truncation marker.

    Returns ``(fitted_text, truncated)``. The fitted text always satisfies
    ``estimator.estimate(fitted_text) <= limit``; when even the marker cannot
    fit, the longest fitting prefix of the marker (possibly ``""``) is
    returned instead.
    """
    resolved = coerce_estimator(estimator)
    limit = require_non_negative_int(limit, "limit")
    if not text:
        return "", False
    if limit <= 0:
        return "", True
    if resolved.estimate(text) <= limit:
        return text, False
    low, high, best = 0, len(text), None
    while low <= high:
        middle = (low + high) // 2
        candidate = text[:middle].rstrip() + marker
        if resolved.estimate(candidate) <= limit:
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    if best is None:
        return fit_prefix(marker, limit, resolved), True
    return best, True


def allocate_order(priority: Sequence[str], complete: Sequence[str]) -> tuple[str, ...]:
    """Return a deterministic allocation order.

    ``priority`` names the sections that allocate first (in that order);
    every name in ``complete`` that ``priority`` omits follows in
    ``complete``'s own order. Duplicate or unknown names are configuration
    errors, so a caller cannot silently shadow a section.
    """
    known = tuple(dict.fromkeys(complete))
    known_set = set(known)
    ordered: list[str] = []
    seen: set[str] = set()
    for name in priority:
        if name not in known_set:
            raise ValueError(f"unknown section in budget priority: {name!r}")
        if name in seen:
            raise ValueError(f"duplicate section in budget priority: {name!r}")
        seen.add(name)
        ordered.append(name)
    for name in known:
        if name not in seen:
            ordered.append(name)
    return tuple(ordered)
