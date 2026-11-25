"""Atlas multi-credential pool package (HPACK-36).

The storage and cooldown matrix live in :mod:`atlas.models.credentials`
(``AtlasCredentialPool`` / ``AtlasCredentialEntry``: settings metadata plus the
OS credential store or the local credential document). This package is the new
public surface and adds **no second credential store**:

* :class:`CredentialPool` — strategy-aware subclass (fill-first default,
  round-robin, least-used, random), ``choose``/``commit``, per-``(credential,
  model)`` cooldown preservation, ``recover_from_failure`` and
  ``token_is_blocked``;
* :mod:`atlas.models.credential_pool.selection` — pure strategy functions;
* :mod:`atlas.models.credential_pool.cooldown` — the in-process breaker that
  replaces the deleted ``atlas.agent.fallback_cooldown`` (module-level
  ``cool``/``is_cooling``/``record_failure``/``record_success``/``clear``, now
  credential-aware);
* :mod:`atlas.models.credential_pool.auth_recovery` — 401/403 episode memory,
  one forced refresh per episode, transient-401 backoff, entitlement-403
  fail-fast, rotation through the pool (no network);
* :mod:`atlas.models.credential_pool.custom_entries` — entry-scoped custom
  endpoint/model keys that never mix with a provider pool.
"""

from __future__ import annotations

from atlas.models.credential_pool.auth_recovery import (
    AuthRecoveryAction,
    AuthRecoveryResult,
    AuthRecoveryState,
    TRANSIENT_AUTH_BACKOFF_S,
    is_entitlement_403,
)
from atlas.models.credential_pool.cooldown import (
    BREAKER_COOLDOWN_SECONDS,
    BREAKER_FAILURE_THRESHOLD,
    clear,
    cool,
    is_cooling,
    record_failure,
    record_success,
    snapshot,
)
from atlas.models.credential_pool.custom_entries import CustomEntry, CustomEntryPool
from atlas.models.credential_pool.pool import (
    CredentialPool,
    RecoveryResult,
    supported_strategies,
)
from atlas.models.credential_pool.selection import (
    STRATEGY_FILL_FIRST,
    STRATEGY_LEAST_USED,
    STRATEGY_RANDOM,
    STRATEGY_ROUND_ROBIN,
    SUPPORTED_STRATEGIES,
    normalize_strategy,
    pick_entry,
    reorder_after_pick,
)
from atlas.models.credentials import (
    EXHAUSTED_TTL_401_SECONDS,
    EXHAUSTED_TTL_429_SECONDS,
    EXHAUSTED_TTL_DEFAULT_SECONDS,
    EXHAUSTED_TTL_SOLE_CREDENTIAL_SECONDS,
    FAILURE_REASON_BILLING,
    FAILURE_REASON_BILLING_UNVERIFIED,
    FAILURE_REASON_MODEL_ENTITLEMENT,
    STATUS_EXHAUSTED,
    STATUS_OK,
    AtlasCredentialEntry,
    AtlasCredentialPool,
    model_cooldown_until,
)

__all__ = [
    "AtlasCredentialEntry",
    "AtlasCredentialPool",
    "AuthRecoveryAction",
    "AuthRecoveryResult",
    "AuthRecoveryState",
    "BREAKER_COOLDOWN_SECONDS",
    "BREAKER_FAILURE_THRESHOLD",
    "CredentialPool",
    "CustomEntry",
    "CustomEntryPool",
    "EXHAUSTED_TTL_401_SECONDS",
    "EXHAUSTED_TTL_429_SECONDS",
    "EXHAUSTED_TTL_DEFAULT_SECONDS",
    "EXHAUSTED_TTL_SOLE_CREDENTIAL_SECONDS",
    "FAILURE_REASON_BILLING",
    "FAILURE_REASON_BILLING_UNVERIFIED",
    "FAILURE_REASON_MODEL_ENTITLEMENT",
    "RecoveryResult",
    "STATUS_EXHAUSTED",
    "STATUS_OK",
    "STRATEGY_FILL_FIRST",
    "STRATEGY_LEAST_USED",
    "STRATEGY_RANDOM",
    "STRATEGY_ROUND_ROBIN",
    "SUPPORTED_STRATEGIES",
    "TRANSIENT_AUTH_BACKOFF_S",
    "clear",
    "cool",
    "is_cooling",
    "is_entitlement_403",
    "model_cooldown_until",
    "normalize_strategy",
    "pick_entry",
    "record_failure",
    "record_success",
    "reorder_after_pick",
    "snapshot",
    "supported_strategies",
]