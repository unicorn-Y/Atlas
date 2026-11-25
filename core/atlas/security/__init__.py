"""Atlas security primitives: egress redaction and external secret sources.

The public surface is re-exported from :mod:`atlas.security.redaction` and
:mod:`atlas.security.secret_sources`; callers that need a stable import path for
the historical engine seam keep using :mod:`atlas.engine.agent.redact` (a thin
compatibility facade over this package).
"""

from atlas.security.redaction import (  # noqa: F401
    REDACTION_UNAVAILABLE,
    StreamEgressRedactor,
    clear_vault_redaction_values,
    is_env_dump_command,
    is_secret_field_name,
    mask_secret,
    redact_approval_display,
    redact_cdp_url,
    redact_for_egress,
    redact_headers,
    redact_registered_vault_values,
    redact_sensitive_text,
    redact_structured,
    redact_terminal_output,
    register_redaction_patterns,
    register_vault_redaction_value,
)
from atlas.security.secret_sources import (  # noqa: F401
    CustomSecretSource,
    CustomVaultBackendRegistry,
    EnvSecretSource,
    EnvVaultBackend,
    FileSecretSource,
    FileVaultBackend,
    KeychainVaultBackend,
    KeyringSecretSource,
    SecretSource,
    VaultBackend,
    classify_vault_login_request,
    get_secret,
    is_login_or_password_prompt,
    load_secret_sources_from_config,
    register_secret_source,
)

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