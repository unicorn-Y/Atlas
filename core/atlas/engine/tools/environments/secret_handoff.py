"""In-memory secret handoff between shell snapshots (generation-token registry).

Source: upstream agent@1bddac5b8c (MIT).

A terminal session persists its exported shell state into a snapshot file between
commands. Secret values must never reach that file: a snapshot carrying
``AWS_SECRET_ACCESS_KEY`` is readable by the same user, root, backups and crash dumps
(``umask 077`` only blocks "others"). Instead the dump sends each secret export's
``declare -p`` text down an inherited pipe and writes only its generation id as the
snapshot's first line (``__sgen=<token>``, see
``base_session_env._secret_handoff_snippet``). This registry keeps the declarations
by generation: it turns the raw pipe records into a re-readable declaration script,
bounded in size and count, and rejects an unknown/evicted/wrong generation token
instead of returning another dump's secrets.
"""

from __future__ import annotations

import re
import threading
import uuid
from collections import OrderedDict

#: One dump's ceiling: a runaway export must not grow the host process without bound.
_MAX_HANDOFF_BYTES = 16 * 1024 * 1024
#: Unpublished dumps kept besides the one a snapshot file names. Overlapping commands
#: mean the last to report need not be the last to publish, and a failed publish leaves
#: one that never will, so a couple of generations are kept before evicting.
_PENDING_KEPT = 8

#: First line the snapshot file carries; the value is the generation token.
GENERATION_PREFIX = "__sgen="
_GENERATION_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SHELL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class SecretHandoffError(RuntimeError):
    """The dump could not be published (malformed, unclosed, or over the size cap)."""


class UnknownSecretTokenError(KeyError):
    """No secret declaration is held under the requested generation token."""


def new_generation() -> str:
    """A fresh generation id shared by one snapshot dump and its declaration set."""
    return uuid.uuid4().hex


def valid_generation(token: str) -> bool:
    """Whether *token* is safe to format into a shell script and a snapshot line."""
    return isinstance(token, str) and bool(_GENERATION_RE.fullmatch(token))


def parse_handoff_records(data: bytes) -> dict[str, str] | None:
    """Parse ``NAME=<declare -p NAME>\\0`` records closed by one empty record.

    Returns the declarations by variable name, or ``None`` when the dump never closed
    its records (killed mid-write, failed write, or it did not run) so a truncated
    record can never plant a partial value.
    """
    if not data:
        return None
    if data.startswith(b"\0"):
        body = b""
    else:
        end = data.find(b"\0\0")
        if end < 0:
            return None
        body = data[:end]
    declarations: dict[str, str] = {}
    for record in body.split(b"\0") if body else ():
        name, separator, declaration = record.decode("utf-8", "surrogateescape").partition("=")
        if separator and _SHELL_NAME_RE.fullmatch(name):
            declarations[name] = declaration
    return declarations


def render_declaration_script(declarations: dict[str, str]) -> bytes:
    """The re-readable script the shell ``eval``s to restore one dump's declarations."""
    return "".join(f"{declaration}\n" for declaration in declarations.values()).encode(
        "utf-8", "surrogateescape")


class SecretHandoffRegistry:
    """Per-environment store: generation token -> that dump's declaration script."""

    def __init__(self, *, max_bytes: int = _MAX_HANDOFF_BYTES, pending_kept: int = _PENDING_KEPT):
        self._lock = threading.Lock()
        self._max_bytes = int(max_bytes)
        self._pending_kept = max(1, int(pending_kept))
        self._by_token: OrderedDict[str, bytes] = OrderedDict()
        self._names: set[str] = set()

    def publish(self, payload: bytes, *, token: str | None = None) -> str:
        """Store one dump's raw pipe records; returns the generation token.

        *token* lets the caller publish under the id already written into the snapshot
        (``__sgen=<token>``); without it a fresh id is allocated. Raises
        :class:`SecretHandoffError` for a malformed/unclosed dump or one over the size
        cap, and ``ValueError`` for an unsafe token — a failed dump keeps nothing.
        """
        if not isinstance(payload, (bytes, bytearray, memoryview)):
            raise TypeError("secret handoff payload must be bytes")
        data = bytes(payload)
        if len(data) > self._max_bytes:
            raise SecretHandoffError(
                f"secret handoff payload is {len(data)} bytes, over the {self._max_bytes} cap")
        declarations = parse_handoff_records(data)
        if declarations is None:
            raise SecretHandoffError("secret handoff payload is not closed by an empty record")
        generation = new_generation() if token is None else token
        if not valid_generation(generation):
            raise ValueError(f"invalid secret handoff generation token: {generation!r}")
        script = render_declaration_script(declarations)
        with self._lock:
            self._by_token[generation] = script
            self._by_token.move_to_end(generation)
            self._names.update(declarations)
            while len(self._by_token) > self._pending_kept:
                self._by_token.popitem(last=False)
        return generation

    def restore(self, token: str) -> bytes:
        """The declaration script for *token*; raises :class:`UnknownSecretTokenError`."""
        if not valid_generation(token):
            raise UnknownSecretTokenError(f"invalid secret handoff generation token: {token!r}")
        with self._lock:
            try:
                return self._by_token[token]
            except KeyError:
                raise UnknownSecretTokenError(
                    f"no secret handoff dump is held for generation {token!r}") from None

    def discard(self, token: str) -> bool:
        with self._lock:
            return self._by_token.pop(token, None) is not None

    def names(self) -> set[str]:
        """Every name a dump ever handed off: it stays a secret for the lifetime."""
        with self._lock:
            return set(self._names)

    def clear(self) -> None:
        with self._lock:
            self._by_token.clear()
            self._names.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._by_token)


def read_generation(path) -> str:
    """The generation token named on a snapshot file's first line, or ``""``.

    A snapshot written with CRLF line endings (a hand-edited file on Windows) is read
    the same way: the trailing carriage return is not part of the token.
    """
    try:
        with open(path, "rb") as handle:
            line = handle.readline(256)
    except OSError:
        return ""
    if not line.startswith(GENERATION_PREFIX.encode("ascii")):
        return ""
    token = line[len(GENERATION_PREFIX):].split(b"\n", 1)[0].decode("ascii", "replace").strip()
    return token if valid_generation(token) else ""
