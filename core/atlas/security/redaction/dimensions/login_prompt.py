"""Login-prompt dimension: recognise a vault/login password request on an egress path.

The implementation lives in :mod:`atlas.security.secret_sources.vault_login_classifier`
(a dependency-free leaf module) so the channel layer can import it without pulling
in the redaction engine. This module re-exports it for the redaction dimension
table; the import is lazy to keep package initialisation acyclic.
"""

from __future__ import annotations

from typing import Any


def is_login_or_password_prompt(text: object) -> bool:
    """True when *text* asks the reader for a password / passphrase / vault key."""
    from atlas.security.secret_sources.vault_login_classifier import is_login_or_password_prompt as _impl
    return _impl(text)


def classify_vault_login_request(text: object) -> dict[str, Any]:
    """Classify *text* as a login request; the result never carries a secret value."""
    from atlas.security.secret_sources.vault_login_classifier import classify_vault_login_request as _impl
    return _impl(text)


__all__ = ["classify_vault_login_request", "is_login_or_password_prompt"]