"""External secret sources and vault backends for Atlas.

Both surfaces are opt-in and empty by default: no external manager is probed and
no vault file is read unless the profile configures one. Resolved values are
remembered by the redaction registries, so an opaque credential is scrubbed from
every later egress text.
"""

from atlas.security.secret_sources._memory import remember_secret
from atlas.security.secret_sources.sources import (
    CustomSecretSource,
    EnvSecretSource,
    FileSecretSource,
    KeyringSecretSource,
    SecretSource,
    clear_secret_sources,
    describe_secret_sources,
    get_secret,
    load_secret_sources_from_config,
    register_secret_source,
    secret_source_names,
    unregister_secret_source,
)
from atlas.security.secret_sources.vault_backends import (
    CUSTOM_VAULT_BACKENDS,
    CustomVaultBackendRegistry,
    EnvVaultBackend,
    FileVaultBackend,
    KeychainVaultBackend,
    VaultBackend,
    VaultBackendReadOnly,
    VaultCorruptedError,
    resolve_vault_secret,
)
from atlas.security.secret_sources.vault_login_classifier import (
    classify_vault_login_request,
    is_login_or_password_prompt,
)

__all__ = [
    "CUSTOM_VAULT_BACKENDS",
    "CustomSecretSource",
    "CustomVaultBackendRegistry",
    "EnvSecretSource",
    "EnvVaultBackend",
    "FileSecretSource",
    "FileVaultBackend",
    "KeychainVaultBackend",
    "KeyringSecretSource",
    "SecretSource",
    "VaultBackend",
    "VaultBackendReadOnly",
    "VaultCorruptedError",
    "classify_vault_login_request",
    "clear_secret_sources",
    "describe_secret_sources",
    "get_secret",
    "is_login_or_password_prompt",
    "load_secret_sources_from_config",
    "register_secret_source",
    "remember_secret",
    "resolve_vault_secret",
    "secret_source_names",
    "unregister_secret_source",
]
