"""Trusted-process token injection for the CUA helper broker.

ZCode scopes its broker token to the trusted ``node_repl`` process instead of
putting it in the global environment.  Atlas keeps the same rule here:

* only roles in :data:`TRUSTED_PROCESS_ROLES` can receive a token;
* a token is minted only while the helper lifecycle reports an installed,
  signature-verified, running and healthy helper;
* no provider (or an unhealthy helper) yields an empty environment, so a
  caller never accidentally inherits a stale or helper-launch token;
* the returned environment carries just the broker token, launcher pid and
  launcher identity -- never the helper signing key.

The provider is process-global (set once by the server lifespan) and is read by
the Node REPL child-environment builder.  Tests inject providers/lifecycles
directly; the API remains fail-closed when nothing is registered.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from typing import Any

from .errors import CUA_BROKER_UNAUTHORIZED, CUA_BROKER_UNAVAILABLE, CuaError
from .helper_lifecycle import (
    ENV_BROKER_LAUNCHER_IDENTITY,
    ENV_BROKER_LAUNCHER_PID,
    ENV_BROKER_TOKEN,
    ENV_HELPER_ID,
)

TRUSTED_PROCESS_ROLES = frozenset({"node_repl", "agent"})
_ROLE_ENV = "ATLAS_CUA_TRUSTED_PROCESS_ROLE"
_MAX_INJECTION_RECORDS = 100

_LOCK = threading.RLock()
_provider: Callable[[str], Mapping[str, str]] | None = None
_injections: deque[dict[str, Any]] = deque(maxlen=_MAX_INJECTION_RECORDS)


def normalize_trusted_role(role: Any) -> str:
    value = str(role or "").strip().lower().replace("-", "_")
    if value not in TRUSTED_PROCESS_ROLES:
        raise CuaError(
            CUA_BROKER_UNAUTHORIZED,
            "Only the trusted node_repl/agent process roles may receive a helper broker token.",
            details={"role": str(role or "")},
        )
    return value


def set_trusted_process_env_provider(
    provider: Callable[[str], Mapping[str, str]] | None,
) -> None:
    """Install the lifecycle-backed provider (or clear it for tests/shutdown)."""
    global _provider
    with _LOCK:
        _provider = provider


def trusted_process_env(role: str) -> dict[str, str]:
    """Return the token environment for one trusted role, or ``{}``.

    No provider means no helper lifecycle is attached: return an empty mapping
    (fail closed) rather than an inherited token.  A provider may raise a
    :class:`CuaError` when the helper exists but is unverified/unhealthy; the
    Node REPL builder catches it and starts the child without a token.
    """
    trusted = normalize_trusted_role(role)
    with _LOCK:
        provider = _provider
    if provider is None:
        return {}
    env = dict(provider(trusted) or {})
    if not env:
        return {}
    allowed = {
        ENV_BROKER_TOKEN,
        ENV_BROKER_LAUNCHER_PID,
        ENV_BROKER_LAUNCHER_IDENTITY,
        ENV_HELPER_ID,
        _ROLE_ENV,
    }
    filtered = {key: str(value) for key, value in env.items() if key in allowed}
    if ENV_BROKER_TOKEN not in filtered:
        return {}
    filtered[_ROLE_ENV] = trusted
    with _LOCK:
        _injections.append({
            "role": trusted,
            "at": time.time(),
            "helper_id": filtered.get(ENV_HELPER_ID, ""),
            "launcher_pid": filtered.get(ENV_BROKER_LAUNCHER_PID),
        })
    return filtered


def process_token_status() -> dict[str, Any]:
    """Diagnostics: whether a provider is attached and recent injections."""
    with _LOCK:
        return {
            "provider_attached": _provider is not None,
            "trusted_roles": sorted(TRUSTED_PROCESS_ROLES),
            "injections": list(_injections),
        }


def lifecycle_env_provider(lifecycle: Any) -> Callable[[str], Mapping[str, str]]:
    """Build the provider used by the server lifespan.

    The lifecycle's :meth:`trusted_process_env` performs the gate on every
    spawn, so a helper that stops or is revoked later stops producing tokens
    immediately.
    """

    def provider(role: str) -> Mapping[str, str]:
        env_for = getattr(lifecycle, "trusted_process_env", None)
        if not callable(env_for):
            raise CuaError(
                CUA_BROKER_UNAVAILABLE,
                "The attached CUA helper lifecycle cannot issue trusted process tokens.",
            )
        return env_for(role)

    return provider


__all__ = [
    "TRUSTED_PROCESS_ROLES",
    "normalize_trusted_role",
    "set_trusted_process_env_provider",
    "trusted_process_env",
    "process_token_status",
    "lifecycle_env_provider",
]