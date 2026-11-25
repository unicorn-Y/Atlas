"""Process-local model/credential circuit breaker (replaces ``fallback_cooldown``).

The pre-HPACK-36 module (``atlas.agent.fallback_cooldown``) kept one cooldown
per model name: any credential's failures poisoned every other key for that
model, and a success anywhere cleared every key. This module keeps the same
public surface — :func:`cool`, :func:`is_cooling`, :func:`record_failure`,
:func:`record_success`, :func:`clear` — plus an optional ``credential_id`` on
each function so a failure benches exactly ``(credential, model)``:

* ``record_failure(model)`` / ``cool(model, ...)`` with no credential id stay
  the coarse model-level breaker (3 consecutive failures → 60 s), which is what
  ``atlas.engine.kernel.model_call`` uses to skip a fallback candidate;
* ``record_failure(model, credential_id=key)`` opens only ``(key, model)``;
* :func:`is_cooling` with no credential id reports the model-level breaker only:
  a benched key never makes the coarse fallback-candidate check skip a model
  whose sibling key is healthy. Pass the credential id for a slot check;
* :func:`record_success` clears the model-level breaker and, when a credential
  id is given, only that key's slot.

``time.monotonic`` stays the single clock source; tests monkeypatch
``atlas.models.credential_pool.cooldown.time.monotonic`` exactly like the old
suite patched ``atlas.agent.fallback_cooldown.time.monotonic``.
"""

from __future__ import annotations

import time

__all__ = [
    "BREAKER_COOLDOWN_SECONDS",
    "BREAKER_FAILURE_THRESHOLD",
    "clear",
    "cool",
    "is_cooling",
    "record_failure",
    "record_success",
    "snapshot",
]

BREAKER_FAILURE_THRESHOLD = 3
BREAKER_COOLDOWN_SECONDS = 60.0

# Key shape: (model, credential_id or ""). The empty credential id is the
# model-level slot the coarse breaker and pre-HPACK-36 callers use.
_cooldowns: dict[tuple[str, str], float] = {}
_failures: dict[tuple[str, str], int] = {}


def _key(model: str, credential_id: str | None) -> tuple[str, str]:
    return (str(model or ""), str(credential_id or ""))


def cool(model: str, seconds: float = BREAKER_COOLDOWN_SECONDS, *, credential_id: str | None = None) -> None:
    """Keep ``(model[, credential])`` out of selection for ``seconds``."""
    _cooldowns[_key(model, credential_id)] = time.monotonic() + max(0.0, float(seconds))


def is_cooling(model: str, credential_id: str | None = None) -> bool:
    """Whether a cooldown blocks ``model`` (for ``credential_id`` when given).

    Without a credential id only the model-level breaker (opened by
    ``record_failure(model)`` / ``cool(model, ...)`` with no credential) counts:
    a benched *key* must never make the coarse fallback-candidate check skip a
    model whose sibling key is healthy.
    """
    now = time.monotonic()
    key = _key(model, credential_id)
    until = _cooldowns.get(key, 0.0)
    if until <= now:
        _cooldowns.pop(key, None)
        return False
    return True


def record_failure(
    model: str, *, seconds: float = BREAKER_COOLDOWN_SECONDS,
    credential_id: str | None = None,
) -> bool:
    """Record one consecutive failure; True when the breaker just opened.

    Three consecutive failures for the same ``(model[, credential])`` open a
    60-second cooldown and reset the counter (the next success or timeout
    probes again instead of permanently poisoning the route).
    """
    key = _key(model, credential_id)
    failures = _failures.get(key, 0) + 1
    _failures[key] = failures
    if failures >= BREAKER_FAILURE_THRESHOLD:
        cool(model, seconds, credential_id=credential_id)
        _failures[key] = 0
        return True
    return False


def record_success(model: str, *, credential_id: str | None = None) -> None:
    """Clear the breaker for a successful call.

    With a credential id that slot (and the model-level breaker) clears. Without
    one only the model-level breaker clears: a success on one key must not lift
    another key's recorded cooldown.
    """
    model_name = str(model or "")
    _failures.pop(_key(model_name, None), None)
    _cooldowns.pop(_key(model_name, None), None)
    if credential_id is not None:
        _failures.pop(_key(model_name, credential_id), None)
        _cooldowns.pop(_key(model_name, credential_id), None)


def clear() -> None:
    """Drop every breaker and cooldown (test seam and process reset)."""
    _cooldowns.clear()
    _failures.clear()


def snapshot() -> dict[str, dict[str, float]]:
    """Read-only view for diagnostics: ``{"model": {"credential": until_epoch}}``."""
    now = time.monotonic()
    view: dict[str, dict[str, float]] = {}
    for (model, credential), until in list(_cooldowns.items()):
        if until <= now:
            continue
        view.setdefault(model, {})[credential or "model"] = until
    return view