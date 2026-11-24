"""Credential services that are not plain provider key slots.

``deepseek_account`` is the browser-authorized DeepSeek account session (grant
stored in the OS credential store, used as ``x-dsh-auth-token``). Provider API
keys keep their existing homes: ``[web.keys]`` / ``DEEPSEEK_API_KEY`` for web
search and the model credential store for chat routing.
"""

from __future__ import annotations

from atlas.credentials.deepseek_account import (
    AccountConfig,
    AccountUnauthorized,
    DeepSeekAccountService,
    PlatformAuthError,
)

__all__ = [
    "AccountConfig",
    "AccountUnauthorized",
    "DeepSeekAccountService",
    "PlatformAuthError",
]