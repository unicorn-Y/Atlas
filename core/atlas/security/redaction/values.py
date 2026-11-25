"""Exact-value registries for secrets that no shape regex can recognise.

Generic credential regexes cannot catch an arbitrary user password or an
opaque field issued by an external secret manager, so the paths that *know* a
secret value register the exact bytes here and every later egress scrub
removes them by exact substring. Two namespaces:

* **vault values** — secrets that transited a server-side vault fill. Keyed by
  the profile home so a multiplexed gateway never scrubs profile B's output
  with profile A's passwords (which would also confirm to B that the bytes
  exist), bounded per profile so a fill-heavy session cannot grow forever.
* **secret-source values** — values applied from an external secret source or
  vault backend. A publish replaces the profile's set, so the size tracks the
  configured source instead of growing with every re-pull. Only values worth
  scrubbing are registered: a bulk source also supplies ordinary configuration
  (``AWS_REGION=eu-central-1``), and an unanchored substring scrub over every
  later result would mask a legitimate path or host.

Memory only: never persisted or logged.
"""

from __future__ import annotations

import json
import re
import threading
from typing import Iterable, Mapping

_VAULT_REDACTION_MAX_PER_PROFILE = 64
_SECRET_SOURCE_MAX_PER_PROFILE = 256

# profile home -> ordered {value: None}
_VAULT_REDACTION_VALUES: dict = {}
_VAULT_REDACTION_LOCK = threading.Lock()

# home key -> tuple of exact values (classify once per publish), or the applied map
_SECRET_SOURCE_VALUES: dict = {}
_SECRET_SOURCE_LOCK = threading.Lock()

VAULT_SECRET_MARKER = "«redacted-vault-secret»"
SECRET_SOURCE_MARKER = "«redacted:secret-source»"

# A value under a secret-named variable may still be ordinary configuration: a single
# dictionary-style word or a lowercase hostname (``AUTH_MODE=password``,
# ``AUTH_PROVIDER=localhost``). A ``*PASSWORD``/``*PWD`` name keeps any value.
_MIN_VALUE_CHARS = 8
_PLAIN_WORD_OR_HOST_RE = re.compile(r"[A-Za-z][a-z]*|[a-z0-9-]+(?:\.[a-z0-9-]+)+")
# Only a PEM-armored value contributes individual lines; only body lines are registered.
_PEM_ARMOR = "-----BEGIN "
_SECRET_LINE_RE = re.compile(r"[A-Za-z0-9+/=]{16,}")


def _profile_scope() -> str:
    from atlas.engine.atlas_constants import get_atlas_home
    return str(get_atlas_home())


def _home_key() -> str:
    from atlas.engine.atlas_constants import atlas_home_key
    return atlas_home_key()


# ---------------------------------------------------------------------------
# Vault values
# ---------------------------------------------------------------------------

def register_vault_redaction_value(value) -> None:
    """Register an exact vault secret value for model-facing redaction.

    Called by the vault fill path BEFORE the injection happens, so no later browser tool result
    can echo the value back into model context. Also registers the form a text input normalizes
    it to (CR/LF stripped), since that is what the page holds.
    """
    if not isinstance(value, str) or not value:
        return
    normalized = value.replace("\r", "").replace("\n", "")
    with _VAULT_REDACTION_LOCK:
        bucket = _VAULT_REDACTION_VALUES.setdefault(_profile_scope(), {})
        for v in (value, normalized):
            if v:
                bucket.pop(v, None)  # re-registering refreshes recency
                bucket[v] = None
        while len(bucket) > _VAULT_REDACTION_MAX_PER_PROFILE:
            del bucket[next(iter(bucket))]


def clear_vault_redaction_values() -> None:
    """Drop the current profile's registered values (profile teardown / explicit lock)."""
    with _VAULT_REDACTION_LOCK:
        _VAULT_REDACTION_VALUES.pop(_profile_scope(), None)


def redact_registered_vault_values(text: str) -> str:
    """Exact-substring scrub of every vault secret value registered for the current profile."""
    if not _VAULT_REDACTION_VALUES or not isinstance(text, str) or not text:
        return text
    with _VAULT_REDACTION_LOCK:
        bucket = _VAULT_REDACTION_VALUES.get(_profile_scope())
        values = sorted(bucket, key=len, reverse=True) if bucket else ()  # longest first
    for value in values:
        if value in text:
            text = text.replace(value, VAULT_SECRET_MARKER)
    return text


# ---------------------------------------------------------------------------
# Secret-source values
# ---------------------------------------------------------------------------

def _pem_texts(value: str) -> list[str]:
    """Every PEM-bearing text in *value*: itself, and each string inside it when it is JSON (a
    service-account ``private_key`` carries its key as ``\\n``-escaped text, compact or pretty)."""
    texts = [value] if _PEM_ARMOR in value else []
    if _PEM_ARMOR in value and "\\n" in value:
        try:
            stack = [json.loads(value)]
        except ValueError:
            stack = [value.replace("\\n", "\n")]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, str) and _PEM_ARMOR in item:
                texts.append(item)
                if "\\n" in item:
                    texts.append(item.replace("\\r\\n", "\n").replace("\\n", "\n"))
    return texts


def _multiline_fragments(value: str) -> list[str]:
    """The joined form (what a text input or ``tr -d '\\n'`` leaves) and, for a PEM value (or a JSON
    value holding one), each body line."""
    out: list[str] = []
    if "\n" in value or "\r" in value:
        joined = value.replace("\r", "").replace("\n", "")
        if len(joined) >= _MIN_VALUE_CHARS * 2:
            out.append(joined)
    for text in _pem_texts(value):
        out.extend(ln for ln in (raw.strip() for raw in text.splitlines()) if _SECRET_LINE_RE.fullmatch(ln))
    return out


def _worth_registering(name: str, value: str) -> bool:
    from atlas.security.redaction.engine import (
        _has_password_keyword,
        _is_glued_credential_env,
        _key_has_secret_keyword,
        redact_credential_shapes,
    )

    stripped = value.strip()
    if len(stripped) < _MIN_VALUE_CHARS:
        return False
    if "\n" in stripped or redact_credential_shapes(stripped, force=True) != stripped:
        return True
    if _has_password_keyword(name) or _is_glued_credential_env(name):
        return True
    return _key_has_secret_keyword(name) and not _PLAIN_WORD_OR_HOST_RE.fullmatch(stripped)


def _exact_forms(values: Mapping[str, str]) -> tuple[str, ...]:
    exact: dict[str, None] = {}
    for name, value in values.items():
        if not isinstance(value, str) or not _worth_registering(name, value):
            continue
        exact[value] = None
        exact[value.strip()] = None  # what a shell prints after word splitting / echo
        # How a tool that serialises its result as JSON carries it.
        exact[json.dumps(value)[1:-1]] = None
        exact[json.dumps(value, ensure_ascii=False)[1:-1]] = None
        exact.update(dict.fromkeys(_multiline_fragments(value)))
    # Longest first, so a value that is a substring of another never shadows its superstring.
    return tuple(sorted(exact, key=len, reverse=True))


def publish_secret_source_values(values: Mapping[str, str] | Iterable[str]) -> None:
    """Replace the current profile's registered secret-source values."""
    key = _home_key()
    if isinstance(values, Mapping):
        applied = {name: value for name, value in values.items() if isinstance(value, str)}
        with _SECRET_SOURCE_LOCK:
            if applied:
                _SECRET_SOURCE_VALUES[key] = _exact_forms(applied) or ()
            else:
                _SECRET_SOURCE_VALUES.pop(key, None)
        return
    exact: dict[str, None] = {}
    for value in values:
        if isinstance(value, str) and len(value.strip()) >= _MIN_VALUE_CHARS:
            exact[value] = None
            exact[value.strip()] = None
    with _SECRET_SOURCE_LOCK:
        if exact:
            _SECRET_SOURCE_VALUES[key] = tuple(sorted(exact, key=len, reverse=True))
        else:
            _SECRET_SOURCE_VALUES.pop(key, None)


def register_secret_source_value(value: str) -> None:
    """Register one exact value resolved from a secret source (additive, bounded, deduped)."""
    if not isinstance(value, str) or len(value.strip()) < _MIN_VALUE_CHARS:
        return
    key = _home_key()
    with _SECRET_SOURCE_LOCK:
        current = list(_SECRET_SOURCE_VALUES.get(key, ()))
        for form in (value, value.strip()):
            if form and form not in current:
                current.append(form)
        if current:
            _SECRET_SOURCE_VALUES[key] = tuple(sorted(current, key=len, reverse=True))
        while len(_SECRET_SOURCE_VALUES.get(key, ())) > _SECRET_SOURCE_MAX_PER_PROFILE:
            _SECRET_SOURCE_VALUES[key] = _SECRET_SOURCE_VALUES[key][:-1]


def clear_secret_source_values() -> None:
    with _SECRET_SOURCE_LOCK:
        _SECRET_SOURCE_VALUES.pop(_home_key(), None)


def redact_secret_source_values(text: str) -> str:
    """Exact-substring scrub of the current profile's applied secret-source values."""
    if not _SECRET_SOURCE_VALUES or not isinstance(text, str) or not text:
        return text
    with _SECRET_SOURCE_LOCK:
        values = _SECRET_SOURCE_VALUES.get(_home_key(), ())
    for value in values:
        if value and value in text:
            text = text.replace(value, SECRET_SOURCE_MARKER)
    return text


def longest_registered_value_suffix(text: str) -> int:
    """Length of the longest suffix of *text* that is a prefix of a registered exact value.

    A streaming boundary cannot emit any part of a registered secret: the value has no
    vendor shape, and its prefix alone is not registered (registering prefixes would
    scrub ordinary words). The stream redactor holds from the first matching character,
    which keeps the whole value in the settled tail until it can be scrubbed exactly.
    """
    if not isinstance(text, str) or not text:
        return 0
    if not _VAULT_REDACTION_VALUES and not _SECRET_SOURCE_VALUES:
        return 0  # no registered values: the default hot path skips path resolution too
    with _VAULT_REDACTION_LOCK:
        vault = tuple(_VAULT_REDACTION_VALUES.get(_profile_scope(), ()))
    with _SECRET_SOURCE_LOCK:
        source = _SECRET_SOURCE_VALUES.get(_home_key(), ())
    best = 0
    for value in (*vault, *source):
        if not value:
            continue
        limit = min(len(value), len(text), 4096)
        for size in range(limit, best, -1):
            if text.endswith(value[:size]):
                best = size
                break
    return best


__all__ = [
    "SECRET_SOURCE_MARKER",
    "VAULT_SECRET_MARKER",
    "clear_secret_source_values",
    "clear_vault_redaction_values",
    "longest_registered_value_suffix",
    "publish_secret_source_values",
    "redact_registered_vault_values",
    "redact_secret_source_values",
    "register_secret_source_value",
    "register_vault_redaction_value",
]