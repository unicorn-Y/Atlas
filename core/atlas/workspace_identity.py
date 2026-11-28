"""One workspace identity model shared by every Atlas record that scopes work.

A workspace value is either a local directory or a remote URI. Normalizing it
makes the same workspace produce the same scope no matter which surface wrote
the record (automations, persistent agents, idle tasks, the task index):

* local paths are expanded, made absolute, resolved through ``realpath``,
  written with forward slashes, and case-folded on Windows;
* ``ssh://`` / ``wsl://`` / ``docker://`` URIs keep their scheme, user,
  ``host:port``, normalized path and query string. The host is case-folded and
  a password component is dropped, so the readable identity never carries a
  credential.

:func:`workspace_key` hashes the normalized value with ``sha256`` (full hex,
the same value :mod:`atlas.task_index.repo` stores) and
:func:`workspace_identity` is the readable normalized value truncated for
storage. Records with no workspace get an empty key and the literal
``"no-workspace"`` identity; they are deliberately not grouped into any real
workspace scope.
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

__all__ = [
    "IDENTITY_LIMIT",
    "NO_WORKSPACE_IDENTITY",
    "REMOTE_SCHEMES",
    "normalize_workspace",
    "workspace_fields",
    "workspace_identity",
    "workspace_key",
]

#: Readable identities are truncated so a very long path cannot bloat a record.
IDENTITY_LIMIT = 512
#: Identity of a record that has no workspace at all.
NO_WORKSPACE_IDENTITY = "no-workspace"
#: URI schemes treated as remote workspaces rather than local paths.
REMOTE_SCHEMES = frozenset({"ssh", "wsl", "docker"})

_DRIVE_PATH = re.compile(r"^[A-Za-z]:[\\/]")
_NETWORK_PATH = re.compile(r"^\\\\[^\\]+\\")


def _coerce(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, Path):
        return str(value).strip()
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _netloc_parts(netloc: str) -> tuple[str, str]:
    """``(user, host[:port])`` with a password removed and the host case-folded."""
    if "@" in netloc:
        userinfo, hostport = netloc.rsplit("@", 1)
        user = userinfo.split(":", 1)[0]
    else:
        user, hostport = "", netloc
    return user, hostport.casefold()


def _normalize_remote(raw: str, scheme: str) -> str:
    parts = urlsplit(raw)
    user, hostport = _netloc_parts(parts.netloc)
    netloc = f"{user}@{hostport}" if user else hostport
    path = parts.path or ""
    if path:
        path = posixpath.normpath(path)
        if path == ".":
            path = ""
    # A query string can carry environment/profile selectors; dropping it would
    # merge two distinct remote workspaces into one scope. The fragment never
    # identifies a workspace, so it is discarded.
    return urlunsplit((scheme, netloc, path, parts.query, ""))


def _normalize_local(raw: str) -> str:
    path = os.path.expanduser(raw)
    windows_style = os.name == "nt" or bool(_DRIVE_PATH.match(path)) or bool(
        _NETWORK_PATH.match(path)
    )
    if windows_style:
        path = os.path.abspath(path)
        try:
            path = os.path.realpath(path)
        except OSError:
            pass
        if path.startswith("\\\\?\\"):
            path = path[4:]
        path = path.replace("\\", "/")
        return posixpath.normpath(path).casefold()
    path = os.path.realpath(os.path.abspath(path))
    return posixpath.normpath(path)


def normalize_workspace(value: str | Path | None) -> str:
    """Return the canonical string a workspace is identified by ('' when absent).

    The result is directly comparable between surfaces and is the exact input
    :func:`workspace_key` hashes. It is *not* always human-friendly for a remote
    URI (a password is removed), so use :func:`workspace_identity` to display.
    """
    raw = _coerce(value)
    if not raw:
        return ""
    scheme = urlsplit(raw).scheme.casefold()
    if scheme in REMOTE_SCHEMES:
        return _normalize_remote(raw, scheme)
    return _normalize_local(raw)


def workspace_key(value: str | Path | None) -> str:
    """Stable scope key: ``sha256`` of the normalized workspace ('' when absent).

    The full 64-character hex digest is used deliberately: it is the value
    :func:`atlas.task_index.repo.workspace_key_for` already stores, so one
    workspace has one key across the task index and every other record.
    """
    normalized = normalize_workspace(value)
    if not normalized:
        return ""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def workspace_identity(value: str | Path | None) -> str:
    """Readable normalized workspace identifier, credential-free and bounded."""
    normalized = normalize_workspace(value)
    if not normalized:
        return NO_WORKSPACE_IDENTITY
    return normalized[:IDENTITY_LIMIT]


def workspace_fields(value: str | Path | None) -> dict[str, str]:
    """The two top-level record fields for one workspace value."""
    return {
        "workspace_key": workspace_key(value),
        "workspace_identity": workspace_identity(value),
    }