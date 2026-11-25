"""Auth-failure recovery for pooled credentials (401/403) without network I/O.

Ported behaviour from NousResearch/hermes-agent@663362680b6ffa4fbffeb58f6682564239a1953b
``agent/credential_auth_recovery.py`` (MIT, (c) Nous Research), adapted to
Atlas's static-key pool:

* :class:`AuthRecoveryState` keeps one episode per ``(provider, entry_id)``.
  Within an episode exactly one forced refresh is attempted; the static-key
  Atlas pool returns ``None`` from ``try_refresh_matching`` (there is no
  refresh token), which counts as that one spent attempt.
* A first **401** in an episode is treated as the "unexpired key refused"
  transient shape: it waits one injectable backoff step (5 s, then 15/30 s for
  later episodes) and recommends ``retry_same`` — no rotation. A second 401 in
  the same episode rotates through ``mark_exhausted_and_rotate`` (401 benches
  the credential for the inherited 5-minute window).
* A persistent non-entitlement **403** refreshes once (there is nothing to
  refresh on the static pool, so it rotates immediately) and otherwise fails.
* An entitlement-shaped 403 ("not supported for this account", "not entitled",
  plan/subscription wording, or ``failure_reason == model_entitlement``) fails
  fast **without** calling ``try_refresh_matching``: the account lacks the
  model, a refresh cannot change that.

No HTTP call happens here. ``sleep`` is injectable so tests record waits.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable

__all__ = [
    "AuthRecoveryAction",
    "AuthRecoveryResult",
    "AuthRecoveryState",
    "TRANSIENT_AUTH_BACKOFF_S",
    "is_entitlement_403",
]

#: Waits before retrying an unexpired key that keeps answering 401.
TRANSIENT_AUTH_BACKOFF_S: tuple[float, ...] = (5.0, 15.0, 30.0)
#: Cap same-entry refreshes on a persistent auth failure.
MAX_AUTH_REFRESH_ATTEMPTS = 2
#: A 401 this long after the episode's last one starts a new episode.
EPISODE_IDLE_S = 120.0

_ENTITLEMENT_MARKERS = (
    "not supported for this account",
    "is not supported when using",
    "does not support this model",
    "not entitled",
    "entitlement",
    "plan does not include",
    "requires a subscription",
    "your plan",
)


class AuthRecoveryAction(str, Enum):
    """What the caller does after an auth failure."""

    retry_same = "retry_same"
    rotate = "rotate"
    fail = "fail"


@dataclass(frozen=True)
class AuthRecoveryResult:
    """One auth-recovery decision, with the entry to use next when rotating."""

    action: AuthRecoveryAction
    reason: str
    status_code: int | None = None
    entry: Any | None = None
    refreshed: Any | None = None
    waited_s: float = 0.0
    transient: bool = False
    error_context: dict[str, Any] = field(default_factory=dict)

    @property
    def should_retry(self) -> bool:
        return self.action in {AuthRecoveryAction.retry_same, AuthRecoveryAction.rotate}

    @property
    def should_rotate(self) -> bool:
        return self.action is AuthRecoveryAction.rotate


def is_entitlement_403(status_code: int | None, error_context: dict[str, Any] | None) -> bool:
    """An account-level 403 that a refresh cannot fix."""
    if status_code != 403:
        return False
    context = dict(error_context or {})
    reason = str(context.get("failure_reason") or context.get("reason") or "").strip().lower()
    if reason in {"model_entitlement", "model_not_found", "entitlement"}:
        return True
    message = str(context.get("message") or "").strip().lower()
    return any(marker in message for marker in _ENTITLEMENT_MARKERS)


def _entry_for(pool: Any, credential_id: str | None, api_key_hint: str | None) -> Any | None:
    entries = list(pool.entries()) if hasattr(pool, "entries") else []
    if credential_id:
        found = next((entry for entry in entries if getattr(entry, "id", None) == credential_id), None)
        if found is not None:
            return found
    if api_key_hint:
        return next(
            (entry for entry in entries if getattr(entry, "runtime_api_key", None) == api_key_hint),
            None,
        )
    return None


def _try_refresh(pool: Any, credential_id: str | None, api_key_hint: str | None) -> Any | None:
    refresh = getattr(pool, "try_refresh_matching", None)
    if not callable(refresh):
        return None
    try:
        return refresh(api_key_hint=api_key_hint, credential_id=credential_id)
    except TypeError:  # a pool implementing only the one-key form
        return refresh(api_key_hint=api_key_hint)


class AuthRecoveryState:
    """Per-process episode memory for 401/403 recovery on pooled credentials."""

    def __init__(
        self,
        *,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
        backoff: tuple[float, ...] = TRANSIENT_AUTH_BACKOFF_S,
        max_refresh_attempts: int = MAX_AUTH_REFRESH_ATTEMPTS,
        episode_idle_s: float = EPISODE_IDLE_S,
        transient_401: bool = True,
    ) -> None:
        self._sleep = sleep or time.sleep
        self._clock = clock or time.monotonic
        self._backoff = tuple(float(step) for step in backoff)
        self._max_refresh_attempts = max(1, int(max_refresh_attempts))
        self._episode_idle_s = max(0.0, float(episode_idle_s))
        self._transient_401 = bool(transient_401)
        self._episodes: dict[tuple[str, str], dict[str, Any]] = {}

    # -- episode bookkeeping ---------------------------------------------
    def reset(self) -> None:
        """Forget every episode (new turn / new session)."""
        self._episodes.clear()

    def episode(self, provider: str, entry_id: str | None) -> dict[str, Any]:
        """The live episode state for ``(provider, entry_id)``, created on first 401."""
        key = (str(provider or ""), str(entry_id or ""))
        now = self._clock()
        state = self._episodes.get(key)
        if state is None or now - float(state.get("last", 0.0)) > self._episode_idle_s:
            state = {"refreshes": 0, "waits": 0, "last": now}
            self._episodes[key] = state
        state["last"] = now
        return state

    def refreshed_this_episode(self, provider: str, entry_id: str | None) -> bool:
        return bool(self.episode(provider, entry_id).get("refreshes"))

    def _next_wait(self, episode: dict[str, Any]) -> float | None:
        step = int(episode.get("waits") or 0)
        if step >= len(self._backoff):
            return None
        episode["waits"] = step + 1
        return self._backoff[step]

    # -- recovery ---------------------------------------------------------
    def recover(
        self,
        pool: Any,
        *,
        status_code: int | None,
        provider: str = "",
        credential_id: str | None = None,
        api_key_hint: str | None = None,
        model: str | None = None,
        error_context: dict[str, Any] | None = None,
        failure_reason: str | None = None,
    ) -> AuthRecoveryResult:
        """Decide retry/rotate/fail for one 401/403 on the dispatched key.

        ``pool`` is a credential pool exposing ``entries()``,
        ``try_refresh_matching`` and ``mark_exhausted_and_rotate`` (Atlas's
        ``CredentialPool`` / ``AtlasCredentialPool`` both qualify).
        """
        context = dict(error_context or {})
        if failure_reason:
            context.setdefault("failure_reason", failure_reason)
        provider_name = str(provider or getattr(pool, "provider", "") or "")
        failed_entry = _entry_for(pool, credential_id, api_key_hint)
        entry_id = str(getattr(failed_entry, "id", "") or credential_id or "")

        if status_code not in {401, 403}:
            return AuthRecoveryResult(
                action=AuthRecoveryAction.fail, reason="not_an_auth_failure",
                status_code=status_code, error_context=context,
            )
        if is_entitlement_403(status_code, context):
            # Account lacks the model: one refresh cannot change the plan.
            return AuthRecoveryResult(
                action=AuthRecoveryAction.fail, reason="entitlement_403",
                status_code=status_code, error_context=context,
            )

        episode = self.episode(provider_name, entry_id)
        if status_code == 401 and self._transient_401 and not episode.get("refreshes"):
            refreshed = _try_refresh(pool, credential_id or entry_id or None, api_key_hint)
            episode["refreshes"] = int(episode.get("refreshes") or 0) + 1
            if refreshed is not None and getattr(refreshed, "id", None) != (entry_id or None):
                return AuthRecoveryResult(
                    action=AuthRecoveryAction.retry_same, reason="refreshed",
                    status_code=status_code, refreshed=refreshed, entry=refreshed,
                    error_context=context,
                )
            # No refresh token (static Atlas pool) or the same bearer came back:
            # this is a server-side refusal of a valid key — wait one step and
            # retry the same credential before benching it.
            wait = self._next_wait(episode)
            if wait is not None:
                if wait > 0:
                    self._sleep(wait)
                return AuthRecoveryResult(
                    action=AuthRecoveryAction.retry_same, reason="transient_401",
                    status_code=status_code, entry=failed_entry, waited_s=wait,
                    transient=True, error_context=context,
                )

        if status_code == 403:
            # A non-entitlement 403 (permission/region/auth): one refresh per
            # episode, then rotate; there is no transient-403 retry path.
            if not episode.get("refreshes"):
                refreshed = _try_refresh(pool, credential_id or entry_id or None, api_key_hint)
                episode["refreshes"] = int(episode.get("refreshes") or 0) + 1
                if refreshed is not None and getattr(refreshed, "id", None) != (entry_id or None):
                    return AuthRecoveryResult(
                        action=AuthRecoveryAction.retry_same, reason="refreshed",
                        status_code=status_code, refreshed=refreshed, entry=refreshed,
                        error_context=context,
                    )
        return self._rotate(
            pool, status_code=status_code, model=model, credential_id=credential_id or entry_id,
            api_key_hint=api_key_hint, context=context,
        )

    def _rotate(
        self, pool: Any, *, status_code: int, model: str | None, credential_id: str | None,
        api_key_hint: str | None, context: dict[str, Any],
    ) -> AuthRecoveryResult:
        rotate = getattr(pool, "mark_exhausted_and_rotate", None)
        if not callable(rotate):
            return AuthRecoveryResult(
                action=AuthRecoveryAction.fail, reason="pool_cannot_rotate",
                status_code=status_code, error_context=context,
            )
        next_entry = rotate(
            status_code=status_code,
            error_context={**context, "reason": "auth"},
            api_key_hint=api_key_hint,
            credential_id=credential_id,
            failure_reason="auth",
            model=model,
        )
        if next_entry is None:
            return AuthRecoveryResult(
                action=AuthRecoveryAction.fail, reason="auth_persistent",
                status_code=status_code, error_context=context,
            )
        return AuthRecoveryResult(
            action=AuthRecoveryAction.rotate, reason="auth_rotated",
            status_code=status_code, entry=next_entry, error_context=context,
        )