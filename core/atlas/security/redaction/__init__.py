"""The Atlas redaction package: one engine, nineteen dimensions, one egress entry.

Public surface:

* :func:`redact_sensitive_text` — the pattern passes (honours the profile policy)
* :func:`redact_for_egress` — the one scrub for text leaving the process
* :func:`redact_terminal_output` / :func:`redact_approval_display` / :func:`redact_cdp_url`
* :func:`redact_structured` / :func:`redact_headers` — structure-aware variants
* :class:`StreamEgressRedactor` — settled-boundary streaming scrub
* vault / secret-source exact-value registration

The historical module ``atlas.engine.agent.redact`` is a compatibility facade that
re-exports these names; it holds no implementation.
"""

from atlas.security.redaction.engine import (
    REDACT_ENV_VAR,
    REDACTION_UNAVAILABLE,
    RedactingFormatter,
    SECRET_HEADER_NAME_LIST,
    clear_secret_source_values,
    clear_vault_redaction_values,
    is_env_dump_command,
    is_secret_field_name,
    mask_secret,
    publish_secret_source_values,
    redact_approval_display,
    redact_cdp_url,
    redact_credential_shapes,
    redact_for_egress,
    redact_headers,
    redact_registered_vault_values,
    redact_sensitive_text,
    redact_structured,
    redact_terminal_output,
    register_redaction_patterns,
    register_secret_source_value,
    register_vault_redaction_value,
)
from atlas.security.redaction.dimensions.approval_display import sanitize_command_for_display
from atlas.security.redaction.dimensions.browser_input import mask_typed_browser_text
from atlas.security.redaction.dimensions.control_split import mask_control_split_tokens
from atlas.security.redaction.dimensions.db_url import redact_db_url_query_passwords
from atlas.security.redaction.dimensions.home_paths import redact_atlas_home_paths
from atlas.security.redaction.dimensions.login_prompt import (
    classify_vault_login_request,
    is_login_or_password_prompt,
)
from atlas.security.redaction.dimensions.phone_policy import (
    chat_keeps_phone_numbers,
    redact_assistant_reply,
    redact_for_chat_egress,
)
from atlas.security.redaction.dimensions.proxy_credentials import (
    clear_proxy_credentials,
    redact_proxy_credentials,
    register_proxy_credential,
)
from atlas.security.redaction.stream import StreamEgressRedactor, redact_to_fixpoint, settled_end
from atlas.security.redaction.values import (
    SECRET_SOURCE_MARKER,
    VAULT_SECRET_MARKER,
    redact_secret_source_values,
)

__all__ = [
    "REDACT_ENV_VAR",
    "REDACTION_UNAVAILABLE",
    "SECRET_HEADER_NAME_LIST",
    "SECRET_SOURCE_MARKER",
    "StreamEgressRedactor",
    "VAULT_SECRET_MARKER",
    "RedactingFormatter",
    "chat_keeps_phone_numbers",
    "classify_vault_login_request",
    "clear_proxy_credentials",
    "clear_secret_source_values",
    "clear_vault_redaction_values",
    "is_env_dump_command",
    "is_login_or_password_prompt",
    "is_secret_field_name",
    "mask_control_split_tokens",
    "mask_secret",
    "mask_typed_browser_text",
    "publish_secret_source_values",
    "redact_approval_display",
    "redact_assistant_reply",
    "redact_atlas_home_paths",
    "redact_cdp_url",
    "redact_credential_shapes",
    "redact_db_url_query_passwords",
    "redact_for_chat_egress",
    "redact_for_egress",
    "redact_headers",
    "redact_proxy_credentials",
    "redact_registered_vault_values",
    "redact_secret_source_values",
    "redact_sensitive_text",
    "redact_structured",
    "redact_terminal_output",
    "redact_to_fixpoint",
    "register_proxy_credential",
    "register_redaction_patterns",
    "register_secret_source_value",
    "register_vault_redaction_value",
    "sanitize_command_for_display",
    "settled_end",
]


def __getattr__(name: str):
    """Live prefix-matcher globals.

    ``register_redaction_patterns`` recompiles the matcher in the engine module; a
    ``from atlas.security.redaction import _PREFIX_RE`` must observe the new object,
    so the private names are looked up at access time instead of snapshotted here.
    """
    if name in {"_PREFIX_RE", "_PREFIX_SUBSTRINGS"}:
        from atlas.security.redaction import engine
        return getattr(engine, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")