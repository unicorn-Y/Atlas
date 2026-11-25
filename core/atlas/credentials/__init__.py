"""Credential services that are not plain provider key slots.

``deepseek_account`` is the browser-authorized DeepSeek account session (grant
stored in the OS credential store, used as ``x-dsh-auth-token``). Provider API
keys keep their existing homes: ``[web.keys]`` / ``DEEPSEEK_API_KEY`` for web
search and the model credential store for chat routing.

``connector_credentials`` is the unified connector lifecycle (connector +
workspace/profile bindings, TTL/refresh state, full erase on disconnect) built
on the one durable record authority in :mod:`atlas.connectors.service` and the
owner-only document in :mod:`atlas.models.credential_store`.  ``authorization``
is the flow seam that obtains a credential from a human and commits it through
that lifecycle.  ``secrets`` holds the zeroizable buffer and masking helpers.

``atlas/models/**`` stays the single authority for LLM provider keys; nothing
here reads or writes them.
"""

from __future__ import annotations

from atlas.credentials.authorization import (
    AuthorizationDeclinedError,
    AuthorizationError,
    AuthorizationFlow,
    AuthorizationMethod,
    AuthorizationNotice,
    AuthorizationOutcome,
    AuthorizationPrompt,
    AuthorizationService,
    HeadlessInteraction,
    authorization_service,
)
from atlas.credentials.connector_credentials import (
    ConnectorCredentialError,
    ConnectorCredentialNotConfigured,
    ConnectorCredentialStore,
    CredentialBinding,
    ErasureReport,
    reset_connector_credentials,
    set_connector_credentials,
)
from atlas.credentials.deepseek_account import (
    AccountConfig,
    AccountUnauthorized,
    DeepSeekAccountService,
    PlatformAuthError,
)
from atlas.credentials.secrets import SecretBuffer, mask_secret

__all__ = [
    "AccountConfig",
    "AccountUnauthorized",
    "AuthorizationDeclinedError",
    "AuthorizationError",
    "AuthorizationFlow",
    "AuthorizationMethod",
    "AuthorizationNotice",
    "AuthorizationOutcome",
    "AuthorizationPrompt",
    "AuthorizationService",
    "ConnectorCredentialError",
    "ConnectorCredentialNotConfigured",
    "ConnectorCredentialStore",
    "CredentialBinding",
    "DeepSeekAccountService",
    "ErasureReport",
    "HeadlessInteraction",
    "PlatformAuthError",
    "SecretBuffer",
    "authorization_service",
    "mask_secret",
    "reset_connector_credentials",
    "set_connector_credentials",
]
