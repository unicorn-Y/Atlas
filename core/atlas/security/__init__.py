"""Atlas security primitives: egress redaction, external secret sources, and audit.

Everything here is resolved lazily. Importing this package happens on the way to
any ``atlas.security.*`` submodule, and it must stay cheap: the redaction engine
builds its pattern tables at import time, the secret-source backends probe the
platform keyring, and the audit package pulls an HTTP client. A process that
only needs, say, :mod:`atlas.security.audit.url_safety` should not pay for any of
that, so names are re-exported through ``__getattr__`` and each module is
imported on first use.

The audit surface lives in :mod:`atlas.security.audit` (``audit``,
``refresh_advisories``, ``run_startup_audit``, ``check_advisories``,
``scan_url``, ``check_self_repo_write``, ``check_spill_path``). Those names are
deliberately *not* re-exported at this level: the package already has a submodule
named ``audit``, and a same-named function here would resolve to whichever of the
two was imported first.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

_LAZY_EXPORTS: dict[str, str] = {
    "REDACTION_UNAVAILABLE": "atlas.security.redaction",
    "StreamEgressRedactor": "atlas.security.redaction",
    "clear_vault_redaction_values": "atlas.security.redaction",
    "is_env_dump_command": "atlas.security.redaction",
    "is_secret_field_name": "atlas.security.redaction",
    "mask_secret": "atlas.security.redaction",
    "redact_approval_display": "atlas.security.redaction",
    "redact_cdp_url": "atlas.security.redaction",
    "redact_for_egress": "atlas.security.redaction",
    "redact_headers": "atlas.security.redaction",
    "redact_registered_vault_values": "atlas.security.redaction",
    "redact_sensitive_text": "atlas.security.redaction",
    "redact_structured": "atlas.security.redaction",
    "redact_terminal_output": "atlas.security.redaction",
    "register_redaction_patterns": "atlas.security.redaction",
    "register_vault_redaction_value": "atlas.security.redaction",
    # The secret-source package re-exports the login-prompt classifiers from the
    # redaction package. These two names resolved there under the previous eager
    # imports (secret_sources was imported second), and they still do.
    "classify_vault_login_request": "atlas.security.secret_sources",
    "is_login_or_password_prompt": "atlas.security.secret_sources",
    "CustomSecretSource": "atlas.security.secret_sources",
    "CustomVaultBackendRegistry": "atlas.security.secret_sources",
    "EnvSecretSource": "atlas.security.secret_sources",
    "EnvVaultBackend": "atlas.security.secret_sources",
    "FileSecretSource": "atlas.security.secret_sources",
    "FileVaultBackend": "atlas.security.secret_sources",
    "KeychainVaultBackend": "atlas.security.secret_sources",
    "KeyringSecretSource": "atlas.security.secret_sources",
    "SecretSource": "atlas.security.secret_sources",
    "VaultBackend": "atlas.security.secret_sources",
    "get_secret": "atlas.security.secret_sources",
    "load_secret_sources_from_config": "atlas.security.secret_sources",
    "register_secret_source": "atlas.security.secret_sources",
}

__all__ = [
    "REDACTION_UNAVAILABLE",
    "CustomSecretSource",
    "CustomVaultBackendRegistry",
    "EnvSecretSource",
    "EnvVaultBackend",
    "FileSecretSource",
    "FileVaultBackend",
    "KeychainVaultBackend",
    "KeyringSecretSource",
    "SecretSource",
    "StreamEgressRedactor",
    "VaultBackend",
    "classify_vault_login_request",
    "clear_vault_redaction_values",
    "get_secret",
    "is_env_dump_command",
    "is_login_or_password_prompt",
    "is_secret_field_name",
    "load_secret_sources_from_config",
    "mask_secret",
    "redact_approval_display",
    "redact_cdp_url",
    "redact_for_egress",
    "redact_headers",
    "redact_registered_vault_values",
    "redact_sensitive_text",
    "redact_structured",
    "redact_terminal_output",
    "register_redaction_patterns",
    "register_secret_source",
    "register_vault_redaction_value",
]


def __getattr__(name: str) -> Any:
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module_name), name)


def __dir__() -> list[str]:
    return sorted(__all__)
