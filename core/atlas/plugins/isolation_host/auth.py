"""Authentication material for the plugin-host channel.

The parent generates a fresh 32-byte URL-safe token for every worker start and
hands it to the child through :data:`TOKEN_ENV` (or, for launchers that cannot
put secrets in an environment, a ``0o600``-best-effort token file the worker
consumes — reads and deletes — before any plugin code runs).

The token is the only credential on the channel: the worker rejects an
``initialize`` carrying another value with ``HOST_UNAUTHORIZED`` and exits
before importing the plugin. Every helper here participates in keeping the
token out of diagnostics: :func:`redact` is applied to stderr tails and remote
error messages, and the exceptions raised by :class:`TokenFile` name the path,
never the contents.
"""

from __future__ import annotations

import hmac
import logging
import os
import secrets
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

#: Environment variable that carries the token into the worker process.
TOKEN_ENV = "ATLAS_PLUGIN_HOST_TOKEN"

#: File name :meth:`TokenFile.write` creates inside the directory it is given.
TOKEN_FILE_NAME = "plugin-host.token"

#: Replacement text used by :func:`redact`.
REDACTED = "[redacted]"


class TokenFileError(RuntimeError):
    """A host token file could not be written, read or consumed."""


def generate_token() -> str:
    """Return a fresh unguessable channel token (43 URL-safe characters)."""
    return secrets.token_urlsafe(32)


def constant_time_equal(left: str, right: str) -> bool:
    """Compare two tokens without an early exit; non-strings are never equal.

    ``hmac.compare_digest`` walks both byte strings for the same amount of work
    regardless of where they differ and does not short-circuit on length.
    """
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def redact(text: str, *tokens: str) -> str:
    """Replace every known token in ``text`` with :data:`REDACTED`.

    Callers pass the token(s) they hold; no global registry of secrets exists.
    Every non-empty token is replaced, longest first, so a token that is also a
    substring of another cannot leave a fragment behind.
    """
    if text is None:
        return ""
    result = str(text)
    secrets_found = sorted(
        {token for token in tokens if isinstance(token, str) and token},
        key=len,
        reverse=True,
    )
    for token in secrets_found:
        result = result.replace(token, REDACTED)
    return result


class TokenFile:
    """A one-shot token file for launchers that cannot pass the token via env."""

    @staticmethod
    def write(directory: Path, token: str) -> Path:
        """Write ``token`` into ``directory`` and return the file path.

        The mode is tightened to ``0o600`` on POSIX. On Windows this is
        best-effort: ``chmod`` only toggles the read-only flag, so the token's
        confidentiality there rests on the directory ACL the caller chose.
        """
        if not isinstance(token, str) or not token:
            raise TokenFileError("refusing to write an empty host token")
        directory = Path(directory)
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise TokenFileError(
                f"cannot create the token directory: {type(exc).__name__}"
            ) from exc
        target = directory / TOKEN_FILE_NAME
        handle_fd, temporary_name = tempfile.mkstemp(
            prefix=".atlas-host-token-", dir=directory,
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(handle_fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(token + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            TokenFile._tighten(temporary)
            os.replace(temporary, target)
        except OSError as exc:
            TokenFile._discard(temporary)
            raise TokenFileError(f"cannot write the host token file: {type(exc).__name__}") from exc
        TokenFile._tighten(target)
        return target

    @staticmethod
    def read(path: Path) -> str:
        """Read a token file; raise :class:`TokenFileError` without echoing it."""
        try:
            text = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise TokenFileError(
                f"cannot read the host token file {Path(path).name}: {type(exc).__name__}"
            ) from exc
        token = text.strip()
        if not token:
            raise TokenFileError(f"the host token file {Path(path).name} is empty")
        return token

    @staticmethod
    def consume(path: Path) -> str:
        """Read the token and delete the file immediately (worker startup path)."""
        token = TokenFile.read(path)
        try:
            Path(path).unlink()
        except OSError as exc:
            logger.warning(
                "host token file %s could not be removed after reading: %s",
                Path(path).name, type(exc).__name__,
            )
        return token

    @staticmethod
    def cleanup(path: Path) -> bool:
        """Delete a token file if present; return whether something was removed."""
        target = Path(path)
        try:
            target.unlink()
        except FileNotFoundError:
            return False
        except OSError as exc:
            logger.warning("host token file cleanup failed: %s", type(exc).__name__)
            return False
        return True

    @staticmethod
    def _tighten(path: Path) -> None:
        try:
            os.chmod(path, 0o600)
        except OSError as exc:
            logger.debug("host token file permissions not tightened: %s", type(exc).__name__)

    @staticmethod
    def _discard(path: Path) -> None:
        try:
            path.unlink()
        except OSError as exc:
            logger.debug("temporary host token file not removed: %s", type(exc).__name__)


__all__ = [
    "REDACTED",
    "TOKEN_ENV",
    "TOKEN_FILE_NAME",
    "TokenFile",
    "TokenFileError",
    "constant_time_equal",
    "generate_token",
    "redact",
]
