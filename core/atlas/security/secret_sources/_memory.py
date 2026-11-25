"""Register a resolved secret value with the redaction registries.

Both the secret-source registry and the vault backends route every value they
hand out through here, so an opaque credential (no vendor prefix, arbitrary
shape) is scrubbed from every later egress text by exact substring. Failures are
swallowed: a redaction-registration problem must never break a credential read.
"""

from __future__ import annotations


def remember_secret(value: object) -> None:
    """Register *value* as an exact redaction value (vault namespace + source namespace)."""
    if not isinstance(value, str) or not value.strip():
        return
    try:
        from atlas.security.redaction.values import (
            register_secret_source_value,
            register_vault_redaction_value,
        )
        register_secret_source_value(value)
        register_vault_redaction_value(value)
    except Exception:  # health: a registration failure must not break the caller
        return


__all__ = ["remember_secret"]