"""In-memory secret handling shared by the connector credential lifecycle.

Python strings are immutable, so a cached plaintext *string* cannot be wiped in
place: dropping the reference is the best a runtime can do, and the interpreter
may still hold a copy in its uncollected heap.  Two mitigations are possible
without a compiled extension, and both are implemented here:

* never cache a plaintext ``str`` — the lifecycle layer keeps :class:`SecretBuffer`
  instances, which wrap a mutable :class:`bytearray` the owner can zero in place;
* resolve a credential *per operation* into a short-lived ``str`` and hand it
  straight to the HTTP layer (the DSH ``credentials`` rule: consumers re-resolve
  at each operation and must not cache across operations).

:func:`assert_no_plaintext` is the write-side guard that keeps the credential
out of the record *metadata* in the first place: a metadata value that contains
the secret is refused before it reaches disk.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from typing import Any

__all__ = [
    "SecretBuffer",
    "assert_no_plaintext",
    "mask_secret",
    "walk_strings",
]

# Masking follows the DSH ``maskCredential`` shape: keep a short identifier
# prefix and four trailing code points only when at least eight code points stay
# hidden; otherwise hide everything.  A caller therefore never receives enough
# of the value to reconstruct it.
_MASK_MIN_HIDDEN = 8
_MASK_TAIL = 4
_MASK_PREFIX = 5


def mask_secret(value: object) -> str:
    """Return a same-length masked preview of a stored credential."""
    chars = list(str(value or ""))
    if not chars:
        return ""
    separator = min(
        (index for index, char in enumerate(chars) if char in "-_"),
        default=-1,
    )
    provider_end = separator + 1
    hidden = len(chars) - provider_end - _MASK_PREFIX - _MASK_TAIL
    if hidden < _MASK_MIN_HIDDEN:
        return "•" * len(chars)
    head = "".join(chars[: provider_end + _MASK_PREFIX])
    tail = "".join(chars[-_MASK_TAIL:])
    return f"{head}{'•' * hidden}{tail}"


class SecretBuffer:
    """A credential held in a mutable buffer that can be zeroized in place.

    ``reveal()`` materializes a ``str`` for one operation; that string is the
    caller's to discard immediately.  ``zeroize()`` overwrites the backing
    buffer and marks the instance unusable, so an erased credential cannot be
    read back from a lingering reference.
    """

    __slots__ = ("_buffer", "_zeroized")

    def __init__(self, value: str | bytes) -> None:
        raw = value.encode("utf-8") if isinstance(value, str) else bytes(value)
        if not raw:
            raise ValueError("a secret buffer cannot be empty")
        self._buffer = bytearray(raw)
        self._zeroized = False

    def __repr__(self) -> str:
        # Never render the value, not even a prefix.
        state = "zeroized" if self._zeroized else "live"
        return f"<SecretBuffer {state} bytes={len(self._buffer)}>"

    @property
    def zeroized(self) -> bool:
        return self._zeroized

    def __len__(self) -> int:
        return 0 if self._zeroized else len(self._buffer)

    def __bool__(self) -> bool:
        return not self._zeroized

    def reveal(self) -> str:
        if self._zeroized:
            raise ValueError("the secret buffer has been zeroized")
        return self._buffer.decode("utf-8")

    def export(self) -> bytearray:
        """The live backing buffer, for tests proving a disconnect zeroized it."""
        return self._buffer

    def zeroize(self) -> None:
        for index in range(len(self._buffer)):
            self._buffer[index] = 0
        del self._buffer[:]
        self._zeroized = True


def walk_strings(value: Any) -> Iterator[str]:
    """Yield every string inside a JSON-shaped value."""
    if isinstance(value, str):
        yield value
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key)
            yield from walk_strings(item)
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            yield from walk_strings(item)


def assert_no_plaintext(value: Any, secret: str | None, *, where: str) -> None:
    """Refuse a metadata payload that would persist the credential itself.

    ``where`` names the subject without quoting any value, so the raised message
    is safe to log.  A payload that cannot be serialised is the caller's problem;
    the plaintext scan is skipped in that case and the JSON copy raises its own
    diagnostic.
    """
    if not secret:
        return
    if any(secret in text for text in walk_strings(value)):
        raise ValueError(f"{where} must not contain the credential value")
    try:
        rendered = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return
    if secret in rendered:
        raise ValueError(f"{where} must not contain the credential value")
