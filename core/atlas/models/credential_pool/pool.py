"""Atlas credential pool: selection strategies, choose/commit and failure recovery.

``atlas.models.credentials.AtlasCredentialPool`` already owns credential
storage (settings metadata + the OS credential store / local credential
document) and the per-``(credential, model)`` cooldown matrix. This module adds
the behaviours HPACK-36 needs without duplicating that storage:

* selectable strategy (``fill_first`` default, ``round_robin``, ``least_used``,
  ``random``) through :mod:`atlas.models.credential_pool.selection`;
* :meth:`CredentialPool.choose` (peek without counting) and
  :meth:`CredentialPool.commit` (record the pick once the key is actually used);
* :meth:`CredentialPool.recover_from_failure`, which classifies the failure
  through the unified ``atlas.agent.error_classifier`` and, for auth (401/403),
  rate limit (429) and billing/quota verdicts, calls the inherited
  ``mark_exhausted_and_rotate`` (model-scoped cooldowns preserved);
* :meth:`CredentialPool.token_is_blocked` so a key handed out by another path
  (env/borrowed) cannot bypass a recorded cooldown.

Secrets never leave the store: entries expose ``runtime_api_key`` (read
through the inherited store seam) and nothing here writes settings or logs a
secret.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any

from atlas.agent.error_classifier import ClassifiedError, FailoverReason, classify_api_error
from atlas.models.credential_pool.selection import (
    STRATEGY_ROUND_ROBIN,
    SUPPORTED_STRATEGIES,
    normalize_strategy,
    pick_entry,
    reorder_after_pick,
)
from atlas.models.credentials import (
    AtlasCredentialEntry,
    AtlasCredentialPool,
    model_cooldown_until,
)

__all__ = ["CredentialPool", "RecoveryResult"]


class _CredentialFailure(Exception):
    """Minimal exception shape the classifier understands (status + wording)."""

    def __init__(self, status_code: int | None, message: str = "") -> None:
        text = str(message or "").strip()
        if text:
            super().__init__(text)
        elif status_code is not None:
            super().__init__(f"HTTP {status_code}")
        else:
            super().__init__("credential failure")
        self.status_code = status_code
        self.body = text


@dataclass(frozen=True)
class RecoveryResult:
    """What the credential pool recommends after one failed request.

    ``action`` is ``retry_same`` (transient failure on a healthy key),
    ``rotate`` (the failure was benched and another entry took over) or
    ``fail`` (nothing left / deterministic failure). ``entry`` is the entry to
    use next, when rotation succeeded.
    """

    action: str
    reason: str
    model_scoped: bool = False
    retryable: bool = False
    status_code: int | None = None
    entry: AtlasCredentialEntry | None = None
    classified: ClassifiedError | None = None
    error_context: dict[str, Any] = field(default_factory=dict)

    @property
    def should_retry(self) -> bool:
        return self.action in {"retry_same", "rotate"}

    @property
    def should_rotate(self) -> bool:
        return self.action == "rotate"

    def as_tuple(self) -> tuple[bool, bool, AtlasCredentialEntry | None]:
        """``(retry, rotated, next_entry)`` for callers that prefer a tuple."""
        return self.should_retry, self.should_rotate, self.entry


#: Reasons a pool must bench: the credential itself (or this credential/model
#: pair) is what the provider refused. Everything else retries the same key.
_ROTATING_REASONS = frozenset({
    FailoverReason.auth,
    FailoverReason.auth_permanent,
    FailoverReason.billing,
    FailoverReason.quota,
    FailoverReason.rate_limit,
    FailoverReason.model_entitlement,
})


class CredentialPool(AtlasCredentialPool):
    """Strategy-aware credential pool over Atlas's existing credential storage."""

    def __init__(
        self,
        provider_id: str,
        *,
        strategy: str = "fill_first",
        store: Any | None = None,
        now: Any | None = None,
        local_store: Any | None = None,
        rng: random.Random | None = None,
    ) -> None:
        super().__init__(provider_id, store=store, now=now, local_store=local_store)
        self._strategy = normalize_strategy(strategy)
        self._rng = rng

    # -- strategy ---------------------------------------------------------
    @property
    def strategy(self) -> str:
        return self._strategy

    def set_strategy(self, strategy: str) -> str:
        """Switch strategy; an unsupported name falls back to ``fill_first``."""
        self._strategy = normalize_strategy(strategy)
        return self._strategy

    # -- selection --------------------------------------------------------
    def _pick(self, available: list[AtlasCredentialEntry]) -> AtlasCredentialEntry | None:
        return pick_entry(available, self._strategy, rng=self._rng)

    def _record_pick(self, entry: AtlasCredentialEntry) -> AtlasCredentialEntry:
        """Count one used request; round-robin moves the entry to the back."""
        entry._bump_request_count()
        if self._strategy == STRATEGY_ROUND_ROBIN:
            self._rotate_order(entry.id)
        self._persist()
        self._current_id = entry.id
        return entry

    def _rotate_order(self, chosen_id: str) -> None:
        self._entries = reorder_after_pick(self._entries, chosen_id)
        by_id = {str(meta.get("id") or ""): meta for meta in self._metas}
        self._metas = [by_id[str(getattr(entry, "id", "") or "")] for entry in self._entries
                       if str(getattr(entry, "id", "") or "") in by_id]

    def select(self, *, model: str | None = None) -> AtlasCredentialEntry | None:
        """Pick the strategy's entry for ``model`` and count it as used."""
        available = self._available(clear_expired=True, model=model)
        entry = self._pick(available)
        if entry is None:
            self._current_id = None
            return None
        return self._record_pick(entry)

    def choose(self, *, model: str | None = None) -> AtlasCredentialEntry | None:
        """What :meth:`select` would pick now — no count, no rotation, no persist.

        A later :meth:`select` may pick another entry under ``random``; call
        :meth:`commit` only once the chosen key is actually used.
        """
        available = self._available(model=model)
        return self._pick(available)

    def commit(
        self, credential_id: str, *, model: str | None = None,
    ) -> AtlasCredentialEntry | None:
        """Record a :meth:`choose` result as used; None when it is unavailable."""
        available = self._available(clear_expired=True, model=model)
        entry = next((item for item in available if item.id == str(credential_id)), None)
        if entry is None:
            return None
        return self._record_pick(entry)

    def peek(self, *, model: str | None = None) -> AtlasCredentialEntry | None:
        """Read-only view: the current entry when still available, else the pick."""
        available = self._available(model=model)
        current = self.current()
        if current is not None and any(item.id == current.id for item in available):
            return current
        return self._pick(available)

    def token_is_blocked(self, token: str, *, model: str | None = None) -> bool:
        """Whether a recorded cooldown blocks ``token`` for ``model``.

        Tokens the pool does not know fail open: no row can attribute a
        cooldown to them.
        """
        if not token:
            return False
        now = float(self._now())
        return any(
            entry.runtime_api_key == token
            and model_cooldown_until(entry, model, now) is not None
            for entry in self._entries
        )

    # -- failure recovery -------------------------------------------------
    def recover_from_failure(
        self,
        status_code: int | None,
        *,
        model: str | None = None,
        api_key_hint: str | None = None,
        credential_id: str | None = None,
        error_context: dict[str, Any] | None = None,
        failure_reason: str | None = None,
    ) -> RecoveryResult:
        """Classify one failed request and decide whether to retry or rotate.

        Auth (401/403), billing/quota (402) and rate limit (429) verdicts call
        ``mark_exhausted_and_rotate``; a 429 or a model-entitlement verdict
        benches only ``(credential, model)`` so sibling models keep working.
        Transient 5xx/timeout/overload verdicts retry the same credential.
        A deterministic request-shape verdict fails so the caller can fix or
        fall back; it never benches a healthy key.
        """
        context = dict(error_context or {})
        message = str(context.get("message") or context.get("reason") or "")
        failure = _CredentialFailure(status_code, message)
        classified = classify_api_error(failure)
        reason = str(failure_reason or classified.reason.value)
        model_scoped = bool(classified.model_scoped) or reason == FailoverReason.model_entitlement.value

        if classified.should_rotate_credential or classified.reason in _ROTATING_REASONS:
            hint = api_key_hint
            if hint is None and credential_id is None:
                current = self.current()
                hint = current.runtime_api_key if current is not None else None
            next_entry = self.mark_exhausted_and_rotate(
                status_code=status_code,
                error_context={**context, "reason": reason},
                api_key_hint=hint,
                credential_id=credential_id,
                failure_reason=reason,
                model=model,
            )
            action = "rotate" if next_entry is not None else "fail"
            return RecoveryResult(
                action=action,
                reason=reason,
                model_scoped=model_scoped,
                retryable=classified.retryable,
                status_code=status_code,
                entry=next_entry,
                classified=classified,
                error_context=dict(classified.error_context),
            )

        return RecoveryResult(
            action="retry_same" if classified.retryable else "fail",
            reason=reason,
            model_scoped=model_scoped,
            retryable=classified.retryable,
            status_code=status_code,
            entry=None,
            classified=classified,
            error_context=dict(classified.error_context),
        )


def supported_strategies() -> frozenset[str]:
    """The strategy names :class:`CredentialPool` accepts."""
    return SUPPORTED_STRATEGIES