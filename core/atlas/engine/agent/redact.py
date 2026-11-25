"""Compatibility facade for the historical ``atlas.engine.agent.redact`` import path.

This module holds **no implementation**. The redaction engine moved to
:mod:`atlas.security.redaction.engine` (plus its per-dimension modules and the
streaming redactor in :mod:`atlas.security.redaction.stream`); every name that
used to live here is re-exported below, and unknown attributes are resolved
against the engine module at access time so ``_PREFIX_RE`` /
``_PREFIX_SUBSTRINGS`` observe plugin re-registration.

Callers are encouraged to import from :mod:`atlas.security.redaction`; the
facade exists so the eight pre-existing importers (agent display, browser tools,
skill curator, presentation preset, ...) keep working unchanged.
"""

from atlas.security.redaction import (
    REDACT_ENV_VAR,
    REDACTION_UNAVAILABLE,
    SECRET_HEADER_NAME_LIST,
    RedactingFormatter,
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
from atlas.security.redaction.engine import _PREFIX_PATTERNS  # noqa: F401
from atlas.security.redaction.dimensions.approval_display import sanitize_command_for_display  # noqa: F401
from atlas.security.redaction.dimensions.browser_input import mask_typed_browser_text  # noqa: F401
from atlas.security.redaction.dimensions.command_segments import _command_segments  # noqa: F401
from atlas.security.redaction.dimensions.connstr import (  # noqa: F401
    _KV_CONNSTR_GATE_RE,
    _redact_kv_connection_strings,
)
from atlas.security.redaction.dimensions.control_split import _CONTROL_CHARS_RE  # noqa: F401
from atlas.security.redaction.dimensions.credential_stores import (  # noqa: F401
    _LINE_NUMBER_GUTTER,
    _SECRET_CFG_NAMES,
    aws_credential_process_keys,
    outside_spans,
    redact_credential_store_lines,
)
from atlas.security.redaction.dimensions.db_url import (  # noqa: F401
    _DSN_PW_PLACEHOLDER_RE,
    _is_userinfo_placeholder,
    redact_db_url_query_passwords,
)
from atlas.security.redaction.dimensions.headers import (  # noqa: F401
    _SECRET_HEADER_NAMES,
    _SECRET_HEADER_INLINE_RE,
)
from atlas.security.redaction.dimensions.partial_keys import _redact_partial_private_keys  # noqa: F401
from atlas.security.redaction.dimensions.pattern_shape import (  # noqa: F401
    _pattern_structure,
    _skip_char_class,
    _unbounded_quantifier_follows,
)
from atlas.security.redaction.dimensions.spaced_cfg import redact_spaced_cfg_assignments  # noqa: F401
from atlas.security.redaction.dimensions.vendors import _ZHIPU_API_KEY_RE  # noqa: F401
from atlas.security.redaction.values import (  # noqa: F401
    _VAULT_REDACTION_LOCK,
    _VAULT_REDACTION_MAX_PER_PROFILE,
    _VAULT_REDACTION_VALUES,
    _profile_scope as _vault_scope,
)

# The historical module kept this simple compiled pattern as module state. It is a fixed
# constant (header names are not plugin-extended), so the facade can keep serving it.
_SECRET_HEADER_RE = _SECRET_HEADER_INLINE_RE

__all__ = [
    "REDACT_ENV_VAR",
    "REDACTION_UNAVAILABLE",
    "RedactingFormatter",
    "SECRET_HEADER_NAME_LIST",
    "clear_secret_source_values",
    "clear_vault_redaction_values",
    "is_env_dump_command",
    "is_secret_field_name",
    "mask_secret",
    "mask_typed_browser_text",
    "publish_secret_source_values",
    "redact_approval_display",
    "redact_cdp_url",
    "redact_credential_shapes",
    "redact_for_egress",
    "redact_headers",
    "redact_registered_vault_values",
    "redact_sensitive_text",
    "redact_structured",
    "redact_terminal_output",
    "register_redaction_patterns",
    "register_secret_source_value",
    "register_vault_redaction_value",
    "sanitize_command_for_display",
]


def __getattr__(name: str):
    """Delegate every remaining historical symbol to the live engine module.

    The old module exported private helpers (``_PREFIX_RE``,
    ``_PREFIX_SUBSTRINGS``, ``_mask_token``, ...) that callers and tests import
    directly. Resolving them lazily keeps them in sync with
    ``register_redaction_patterns`` instead of freezing the initial matcher.
    """
    if name == "_mask_control_split_tokens":
        # Old two-argument shape (text, mask_fn) over the shared prefix matcher; the
        # dimension function is the only implementation.
        from atlas.security.redaction.dimensions.control_split import mask_control_split_tokens
        from atlas.security.redaction.engine import _PREFIX_RE

        def _legacy_mask_control_split_tokens(text, mask_fn):
            return mask_control_split_tokens(text, mask_fn, _PREFIX_RE)

        return _legacy_mask_control_split_tokens
    from atlas.security.redaction import engine
    try:
        return getattr(engine, name)
    except AttributeError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None