"""File-backed credential store, ported from DSH ``credentials-local``.

Source: ``packages/credentials/credentials-local/src/index.ts`` @ ``2e39e704``.
The credential grammar it depends on lives in :mod:`atlas.models.credential_grammar`
(ported in Wave 1) — this module never re-implements a name or key rule.

One document (``$ATLAS_CREDENTIALS_FILE``, default ``<ATLAS_HOME>/.credentials.yaml``)
holds two disjoint key spaces:

``refs:``
    environment-variable references (``MY_API_KEY``) over non-empty strings.  These
    are the keys an operator edits by hand and the keys :meth:`resolve` reads.
``records:``
    ``<scope>/<id>`` addresses over tagged records (``api-key`` with an optional
    ``key``/``env``, ``grant`` with an opaque JSON ``payload``).  Records belong to
    the plugin named by their scope; the store hands them back verbatim.

Resolution precedence is the upstream one::

    managed document > process environment > <cwd>/.env > <home>/.env

The document always wins, so a credential the user stored in Atlas is not silently
displaced by a stray dotenv in a checkout.  The environment layers are read-only
fallbacks; only the document is ever written.

Writes are the upstream protocol: one serial lock, then a same-directory temp file
created ``O_EXCL`` at ``0600``, flushed, ``fsync``-ed, and renamed over the target.
A failure before the rename leaves the previous document intact and removes the
temp file.  Every read re-validates owner-only permissions and reconciles the
on-disk text, so an external edit (or a loosened mode) is never served stale.

Permissions
-----------
POSIX: the document must satisfy ``mode & 0o077 == 0`` (upstream *GROUP_OTHER_BITS*).
Windows: the upstream build skips the check ("its ACLs are not expressible here");
this port expresses them instead, via ``advapi32`` through :mod:`ctypes` — no
pywin32.  The DACL must grant access only to the current user, ``SYSTEM``,
``Administrators``, ``CREATOR OWNER``/``OWNER RIGHTS`` (owner-equivalent built-ins).
Any other allow-ACE — ``Everyone``, ``Authenticated Users``, ``Users``, another
account — is over-broad and refused with :class:`CredentialPermissionError`.  When
the ctypes read fails, ``icacls`` is parsed as a fallback; if neither can prove the
ACL, the check fails closed.

YAML
----
``PyYAML`` parses and validates; ``ruamel.yaml`` is used for edits when importable
so comments and the spelling of untouched entries survive a write (upstream uses
the ``yaml`` package's comment-preserving ``Document`` API).  Without ``ruamel``
the edit path rebuilds the document, which preserves data and no comments.  Either
way a rendered document is re-parsed and compared against the intended state
before it is committed, so a renderer can never persist a document the read path
would refuse.

Diagnostics never carry a stored value: YAML failures report the parser's exception
class plus line/column (the parser's own message quotes the offending source line,
which in this document is a secret), and key names are shortened through
:func:`atlas.models.credential_grammar.redact_api_key` when they are long enough to
be a mis-keyed secret.  Exception chaining is cut (``raise ... from None``) so the
original parser message cannot surface in a traceback.
"""

from __future__ import annotations

import copy
import ctypes
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog
import yaml

from atlas import atomic_io
from atlas.models.credential_grammar import (
    credential_ref,
    is_credential_ref_name,
    parse_credential_key,
    redact_api_key,
)

log = structlog.get_logger()

try:  # optional: comment-preserving YAML round-trip for edits
    from ruamel.yaml import YAML
    from ruamel.yaml.error import YAMLError as _RuamelYAMLError
except ImportError:  # pragma: no cover - only on installs without ruamel
    YAML = None  # type: ignore[assignment,misc]
    _RuamelYAMLError = yaml.YAMLError

__all__ = [
    "ApiKeyRecord",
    "CREDENTIALS_FILENAME",
    "CredentialDocumentError",
    "CredentialInfo",
    "CredentialLockTimeoutError",
    "CredentialPermissionError",
    "CredentialRecordEntry",
    "CredentialRecordInfo",
    "CredentialStoreClosedError",
    "CredentialStoreError",
    "CredentialsDocument",
    "DOCUMENT_VERSION",
    "GrantRecord",
    "LocalCredentialStore",
    "OWNER_ONLY_MODE",
    "ResolvedCredential",
    "ResolvedSpec",
    "assert_fields",
    "assert_json_value",
    "assert_owner_only",
    "assert_storable_api_key",
    "default_credentials_path",
    "describe_yaml_error",
    "mask_credential",
    "parse_credentials_document",
    "parse_record_env",
    "permission_snapshot",
    "posix_mode_offending_bits",
    "render_flat_layout_migration",
    "resolve_spec",
    "same_json_value",
    "windows_acl_offenders",
]

#: Basename of the credentials document inside the Atlas home (upstream name kept).
CREDENTIALS_FILENAME = ".credentials.yaml"

#: The document layout this build reads and writes.
DOCUMENT_VERSION = 1

#: Permission bits outside the owner; a credentials document must have none of them.
GROUP_OTHER_BITS = 0o077

#: Mode stamped on the fresh temp inode; carried through the rename.
OWNER_ONLY_MODE = 0o600

#: Mode for directories this store creates.
PRIVATE_DIR_MODE = 0o700

#: Upstream sizes the writer-lock wait by a provider request (network round trip).
DEFAULT_LOCK_WAIT_SECONDS = 30.0

#: Generous ceiling for one ``icacls`` probe; it is a local, read-only query.
_ICACLS_TIMEOUT_SECONDS = 10.0

_O_BINARY = getattr(os, "O_BINARY", 0)

# --- Windows ACL constants --------------------------------------------------

_ACCESS_ALLOWED_ACE_TYPE = 0x00
_ACCESS_ALLOWED_OBJECT_ACE_TYPE = 0x04
_INHERIT_ONLY_ACE_FLAG = 0x08
_SE_FILE_OBJECT = 1
_DACL_SECURITY_INFORMATION = 0x00000004
_ACL_SIZE_INFORMATION_CLASS = 2
_ERROR_ACCESS_DENIED = 5
_TOKEN_QUERY = 0x0008
_TOKEN_USER_INFORMATION_CLASS = 1
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ACL_OBJECT_TYPE_PRESENT = 0x1
_ACL_INHERITED_OBJECT_TYPE_PRESENT = 0x2

#: Principals that are not "another user" in any meaningful sense: the OS itself and
#: the built-in owner-equivalent groups (they can take ownership regardless).
_WINDOWS_ALLOWED_SIDS = frozenset({
    "S-1-5-18",     # NT AUTHORITY\SYSTEM
    "S-1-5-32-544",  # BUILTIN\Administrators
    "S-1-3-0",      # CREATOR OWNER (only ever inherits to the owner)
    "S-1-3-4",      # OWNER RIGHTS
})


class CredentialStoreError(Exception):
    """Base class for every refusal this store raises."""


class CredentialPermissionError(CredentialStoreError):
    """The document (or its ACL) is readable beyond its owner."""


class CredentialDocumentError(CredentialStoreError, TypeError):
    """The document is not the layout this build reads.

    Inheriting :class:`TypeError` keeps upstream's type for "wrong shape" failures
    (``credentials-local`` raises ``TypeError`` for a non-mapping root and for
    wrong-typed entries) while giving callers one catchable family.
    """


class CredentialLockTimeoutError(CredentialStoreError):
    """Another writer held the document's cross-process lock past the deadline."""


class CredentialStoreClosedError(CredentialStoreError):
    """A write was attempted after :meth:`LocalCredentialStore.close`."""


# --- record + snapshot types ------------------------------------------------


@dataclass(frozen=True)
class ApiKeyRecord:
    """An ``api-key`` record: a secret, provider environment values, or both.

    Either field may be absent; a record carrying neither states that the owner
    confirmed the route authenticates through ambient discovery.  ``__repr__`` never
    prints the key.
    """

    kind: str = field(default="api-key", init=False, repr=False)
    key: str | None = None
    env: Mapping[str, str] | None = None

    def __repr__(self) -> str:
        names = sorted(self.env) if self.env else []
        return f"ApiKeyRecord(key={redact_api_key(self.key)!r}, env={names!r})"


@dataclass(frozen=True)
class GrantRecord:
    """A ``grant`` record: an owner-defined JSON payload the store never reshapes."""

    kind: str = field(default="grant", init=False, repr=False)
    payload: Any = None

    def __repr__(self) -> str:
        shape = type(self.payload).__name__
        names = sorted(self.payload) if isinstance(self.payload, Mapping) else None
        return f"GrantRecord(payload={shape}, keys={names!r})"


CredentialRecord = ApiKeyRecord | GrantRecord


@dataclass(frozen=True)
class CredentialsDocument:
    """One parsed document: both key spaces plus top-level keys this build ignores."""

    refs: dict[str, str] = field(default_factory=dict)
    records: dict[str, CredentialRecord] = field(default_factory=dict)
    ignored_keys: tuple[str, ...] = ()

    def __repr__(self) -> str:
        return (
            f"CredentialsDocument(refs={len(self.refs)}, records={len(self.records)},"
            f" ignored_keys={list(self.ignored_keys)!r})"
        )


@dataclass(frozen=True)
class ResolvedCredential:
    """A value and the layer it came from (``file``/``env``/``project-env``...)."""

    value: str = field(repr=False)
    source: str

    def __repr__(self) -> str:
        return f"ResolvedCredential(value={redact_api_key(self.value)!r}, source={self.source!r})"


@dataclass(frozen=True)
class CredentialInfo:
    """Configuration facts for one reference; never the credential itself."""

    configured: bool
    source: str | None = None
    writable: bool = True
    masked: str | None = None


@dataclass(frozen=True)
class CredentialRecordInfo:
    """Presence and tag of one record; the payload is not part of this view."""

    configured: bool
    kind: str | None = None
    writable: bool = True


@dataclass(frozen=True)
class CredentialRecordEntry:
    """One entry of :meth:`LocalCredentialStore.list_records`."""

    key: str
    kind: str


@dataclass(frozen=True)
class ResolvedSpec:
    """Fully resolved document location."""

    filename: str


# --- spec + default location ------------------------------------------------


def default_credentials_path() -> Path:
    """Resolve the default document path without importing Atlas config eagerly.

    ``ATLAS_CREDENTIALS_FILE`` wins, then ``ATLAS_HOME``, then ``DATA_ROOT/engine``
    (the engine home already holds ``auth.json``/``vault`` and is gitignored), then
    ``~/.atlas``.
    """
    override = os.environ.get("ATLAS_CREDENTIALS_FILE", "").strip()
    if override:
        return Path(os.path.expandvars(os.path.expanduser(override))).resolve()
    home = os.environ.get("ATLAS_HOME", "").strip()
    if home:
        return Path(os.path.expandvars(os.path.expanduser(home))) / CREDENTIALS_FILENAME
    try:  # importing atlas.config pins ATLAS_HOME as a side effect; keep it lazy
        from atlas.config import DATA_ROOT

        return Path(DATA_ROOT) / "engine" / CREDENTIALS_FILENAME
    except (ImportError, AttributeError, OSError, ValueError, RuntimeError):  # noqa: BLE001 - a config import is optional at this layer
        return Path.home() / ".atlas" / CREDENTIALS_FILENAME


def resolve_spec(
    path: str | os.PathLike[str] | None = None,
    *,
    home: str | os.PathLike[str] | None = None,
) -> ResolvedSpec:
    """Resolve the document location: explicit ``path`` wins over ``home``."""
    if path is not None:
        filename = os.path.abspath(os.path.expandvars(os.path.expanduser(os.fspath(path))))
    elif home is not None:
        root = os.path.abspath(os.path.expandvars(os.path.expanduser(os.fspath(home))))
        filename = os.path.join(root, CREDENTIALS_FILENAME)
    else:
        filename = str(default_credentials_path())
    return ResolvedSpec(filename=filename)


# --- permission checks ------------------------------------------------------


def posix_mode_offending_bits(mode: int) -> int:
    """The group/other permission bits a POSIX mode exposes; ``0`` is owner-only."""
    return stat.S_IMODE(mode) & GROUP_OTHER_BITS


def windows_acl_offenders(
    entries: list[tuple[str, int]], current_sid: str,
    *, allowed: frozenset[str] = _WINDOWS_ALLOWED_SIDS,
) -> list[str]:
    """SIDs in an allowed-ACE list that can read the file beyond its owner."""
    return sorted({
        sid for sid, mask in entries
        if sid not in allowed and sid != current_sid and mask
    })


def assert_owner_only(path: str | os.PathLike[str]) -> None:
    """Refuse a credentials document another OS user can read.

    Absence is not this function's business (a fresh install has no document yet).
    POSIX inspects the mode; Windows inspects the DACL (see module docstring).
    """
    target = os.fspath(path)
    try:
        info = os.stat(target)
    except FileNotFoundError:
        return
    if os.name == "nt":
        _assert_windows_owner_only(target)
        return
    mode = stat.S_IMODE(info.st_mode)
    offending = posix_mode_offending_bits(mode)
    if offending == 0:
        return
    raise CredentialPermissionError(
        f"credentials: {target} is readable beyond its owner (mode {mode:03o});"
        f' run "chmod 600 {target}" before starting again'
    )


def _display_key(value: object) -> str:
    """One diagnostic-safe spelling of a key name (never of a value).

    A string that satisfies the reference or record-key grammar *is* a name by
    definition and is printed as-is; anything else is redacted, because a key slot
    holding a secret is exactly the case a diagnostic must not echo.
    """
    if not isinstance(value, str):
        return f"<{type(value).__name__}>"
    if is_credential_ref_name(value):
        return value
    try:
        parse_credential_key(value)
    except TypeError:
        return redact_api_key(value)
    return value


def _quoted(value: object) -> str:
    return json.dumps(_display_key(value))


def _require_ref_name(name: object, where: str) -> str:
    """Admit a reference name, restating a grammar rejection without the value."""
    try:
        return credential_ref(name)
    except TypeError:
        raise CredentialDocumentError(
            f"credentials: {where} has a key {_quoted(name)}"
            " that is not a valid reference name"
        ) from None


def _require_record_key(name: object, filename: str) -> str:
    """Admit a record address, restating a grammar rejection without the value."""
    try:
        return parse_credential_key(name)
    except TypeError:
        raise CredentialDocumentError(
            f"credentials: the record key {_quoted(name)} in {filename}"
            ' is not "<scope>/<id>"'
        ) from None


def _redacted_scalar_repr(value: object) -> str:
    """JSON spelling of a scalar that could have been meant as a secret."""
    if isinstance(value, str):
        return json.dumps(redact_api_key(value) if len(value) > 8 else value)
    if value is None or isinstance(value, (bool, int, float)):
        return json.dumps(value)
    return f"<{type(value).__name__}>"


def permission_snapshot(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Read-only permission description for diagnostics (never file contents)."""
    target = os.fspath(path)
    snapshot: dict[str, Any] = {"path": target, "exists": False, "mode": None, "acl": None}
    try:
        info = os.stat(target)
    except FileNotFoundError:
        return snapshot
    snapshot["exists"] = True
    snapshot["mode"] = f"{stat.S_IMODE(info.st_mode):03o}" if os.name != "nt" else None
    if os.name == "nt":
        try:
            snapshot["acl"] = _windows_acl_summary(target)
        except OSError as error:  # noqa: BLE001 - diagnostics only; report the failure
            snapshot["acl"] = {"error": f"{type(error).__name__}: {error}"}
    return snapshot


def _assert_windows_owner_only(path: str) -> None:
    try:
        current = _windows_current_user_sid()
        entries = _windows_acl_entries(path)
    except (OSError, ValueError, AttributeError):
        _assert_windows_owner_only_via_icacls(path)
        return
    if entries is None:
        raise CredentialPermissionError(
            f"credentials: {path} has no DACL, so every local user has full access;"
            f' run "icacls \\"{path}\\" /inheritance:r /grant:r \\"%USERNAME%\\":(F)"'
        )
    offenders = windows_acl_offenders(entries, current)
    if not offenders:
        return
    raise CredentialPermissionError(
        f"credentials: {path} is accessible beyond its owner (ACL grants {', '.join(offenders)});"
        f' run "icacls \\"{path}\\" /inheritance:r /grant:r \\"%USERNAME%\\":(F)"'
    )


def _windows_acl_summary(path: str) -> dict[str, Any]:
    entries = _windows_acl_entries(path)
    if entries is None:
        return {"dacl": None}
    current = _windows_current_user_sid()
    return {
        "current_user": current,
        "principals": sorted({sid for sid, _mask in entries}),
        "offenders": windows_acl_offenders(entries, current),
    }


class _AclSizeInformation(ctypes.Structure):
    _fields_ = [
        ("AceCount", ctypes.c_ulong),
        ("AclBytesInUse", ctypes.c_ulong),
        ("AclBytesFree", ctypes.c_ulong),
    ]


class _AceHeader(ctypes.Structure):
    _fields_ = [
        ("AceType", ctypes.c_ubyte),
        ("AceFlags", ctypes.c_ubyte),
        ("AceSize", ctypes.c_ushort),
    ]


def _windows_current_user_sid() -> str:
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    advapi32.OpenProcessToken.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.OpenProcessToken.restype = ctypes.c_int
    advapi32.GetTokenInformation.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    advapi32.GetTokenInformation.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int

    token = ctypes.c_void_p()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = ctypes.c_ulong()
        advapi32.GetTokenInformation(
            token, _TOKEN_USER_INFORMATION_CLASS, None, 0, ctypes.byref(size),
        )
        buffer = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(
            token, _TOKEN_USER_INFORMATION_CLASS, buffer, size.value, ctypes.byref(size),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        # TOKEN_USER starts with SID_AND_ATTRIBUTES { PSID Sid; DWORD Attributes; }.
        sid_pointer = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]
        return _sid_to_string(sid_pointer)
    finally:
        kernel32.CloseHandle(token)


def _sid_to_string(sid_pointer: int | None) -> str:
    if not sid_pointer:
        raise OSError("null SID pointer")
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p),
    ]
    advapi32.ConvertSidToStringSidW.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    text = ctypes.c_wchar_p()
    if not advapi32.ConvertSidToStringSidW(
        ctypes.c_void_p(sid_pointer), ctypes.byref(text),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return text.value or ""
    finally:
        kernel32.LocalFree(ctypes.cast(text, ctypes.c_void_p))


def _windows_acl_entries(path: str) -> list[tuple[str, int]] | None:
    """Allowed (SID, mask) pairs from the file's DACL; ``None`` when there is no DACL."""
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.GetNamedSecurityInfoW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_int, ctypes.c_ulong,
        ctypes.c_void_p, ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = ctypes.c_ulong
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_int),
    ]
    advapi32.GetSecurityDescriptorDacl.restype = ctypes.c_int
    advapi32.GetAclInformation.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int,
    ]
    advapi32.GetAclInformation.restype = ctypes.c_int
    advapi32.GetAce.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetAce.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    descriptor = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    status = advapi32.GetNamedSecurityInfoW(
        path, _SE_FILE_OBJECT, _DACL_SECURITY_INFORMATION,
        None, None, ctypes.byref(dacl), None, ctypes.byref(descriptor),
    )
    if status != 0:
        raise OSError(status, f"GetNamedSecurityInfoW failed with {status}")
    try:
        present = ctypes.c_int()
        defaulted = ctypes.c_int()
        if not advapi32.GetSecurityDescriptorDacl(
            descriptor, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if not present.value:
            return None  # NULL DACL: everyone has full control
        size = _AclSizeInformation()
        if not advapi32.GetAclInformation(
            dacl, ctypes.byref(size), ctypes.sizeof(size), _ACL_SIZE_INFORMATION_CLASS,
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        entries: list[tuple[str, int]] = []
        for index in range(size.AceCount):
            ace_pointer = ctypes.c_void_p()
            if not advapi32.GetAce(dacl.value, index, ctypes.byref(ace_pointer)):
                raise ctypes.WinError(ctypes.get_last_error())
            header = ctypes.cast(ace_pointer, ctypes.POINTER(_AceHeader)).contents
            if header.AceFlags & _INHERIT_ONLY_ACE_FLAG:
                continue  # applies to children only, not to this file
            if header.AceType == _ACCESS_ALLOWED_ACE_TYPE:
                # ACCESS_ALLOWED_ACE { header; ACCESS_MASK Mask; DWORD SidStart; }
                mask = ctypes.c_ulong.from_address(ace_pointer.value + 4).value
                sid_offset = 8
            elif header.AceType == _ACCESS_ALLOWED_OBJECT_ACE_TYPE:
                # ACCESS_ALLOWED_OBJECT_ACE { header; Mask; Flags; GUID...; SidStart; }
                mask = ctypes.c_ulong.from_address(ace_pointer.value + 4).value
                flags = ctypes.c_ulong.from_address(ace_pointer.value + 8).value
                sid_offset = 12
                if flags & _ACL_OBJECT_TYPE_PRESENT:
                    sid_offset += 16
                if flags & _ACL_INHERITED_OBJECT_TYPE_PRESENT:
                    sid_offset += 16
            else:
                continue  # deny/MAC ACEs: they narrow access, they cannot widen it
            entries.append((_sid_to_string(ace_pointer.value + sid_offset), int(mask)))
        return entries
    finally:
        kernel32.LocalFree(descriptor)


def _assert_windows_owner_only_via_icacls(path: str) -> None:
    """Fallback ACL check through ``icacls``; fails closed when it cannot decide."""
    try:
        completed = subprocess.run(
            ["icacls", path],
            capture_output=True,
            text=True, encoding="utf-8",
            errors="replace",  # never inherit the host code page; invalid bytes are replaced
            timeout=_ICACLS_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise CredentialPermissionError(
            f"credentials: could not verify the ACL of {path} ({type(error).__name__});"
            f' run "icacls \\"{path}\\" /inheritance:r /grant:r \\"%USERNAME%\\":(F)"'
        ) from None
    if completed.returncode != 0:
        raise CredentialPermissionError(
            f"credentials: could not verify the ACL of {path} (icacls exit {completed.returncode})"
        )
    user = os.environ.get("USERNAME", "").lower()
    allowed_roots = {"nt authority\\system", "builtin\\administrators"}
    offenders: list[str] = []
    for line in completed.stdout.splitlines():
        if "(" not in line or ":" not in line:
            continue  # "Successfully processed 1 files" and blank lines carry no ACE
        principal = line.rsplit(":", 1)[0].strip()
        lowered = principal.lower()
        if lowered.endswith(f"\\{user}") or lowered == user:
            continue
        if any(lowered.endswith(root) or lowered == root for root in allowed_roots):
            continue
        if lowered.endswith("\\creator owner") or lowered.endswith("\\owner rights"):
            continue
        offenders.append(principal)
    if offenders:
        raise CredentialPermissionError(
            f"credentials: {path} is accessible beyond its owner"
            f" (ACL grants {', '.join(sorted(set(offenders)))});"
            f' run "icacls \\"{path}\\" /inheritance:r /grant:r \\"%USERNAME%\\":(F)"'
        )


def _windows_pid_is_alive(pid: int) -> bool:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong),
    ]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int

    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
    if not handle:
        error = ctypes.get_last_error()
        # Access denied proves a process exists under another user; anything else
        # (invalid parameter) proves the PID is free.
        return error == _ERROR_ACCESS_DENIED
    try:
        code = ctypes.c_ulong()
        if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return code.value == _STILL_ACTIVE
        return True  # unproven: never steal a lock on a guess
    finally:
        kernel32.CloseHandle(handle)


# --- YAML diagnostics + parsing --------------------------------------------


def describe_yaml_error(error: BaseException) -> str:
    """Describe a parser failure without quoting the source line.

    The parser's own message embeds the offending line — in this document a secret —
    so only the exception class and its position leave this function.
    """
    mark = getattr(error, "problem_mark", None) or getattr(error, "context_mark", None)
    where = "" if mark is None else f" at line {mark.line + 1}, column {mark.column + 1}"
    return f"{type(error).__name__}{where}"


def _compose(text: str) -> yaml.Node | None:
    try:
        return yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError as error:
        # ``from None`` is deliberate: the YAMLError's own text quotes the source
        # line, which may be a stored secret, and a chained traceback would print it.
        raise CredentialDocumentError(
            f"credentials: invalid document: {describe_yaml_error(error)}"
        ) from None


def _assert_unique_keys(node: yaml.Node | None, filename: str) -> None:
    """Reject duplicate mapping keys, which ``PyYAML`` would silently collapse."""
    if isinstance(node, yaml.MappingNode):
        seen: set[str] = set()
        for key_node, value_node in node.value:
            if isinstance(key_node, yaml.ScalarNode):
                name = key_node.value
                if name in seen:
                    raise CredentialDocumentError(
                        f"credentials: duplicate key {_quoted(name)} in {filename}"
                        f" at line {key_node.start_mark.line + 1},"
                        f" column {key_node.start_mark.column + 1}"
                    )
                seen.add(name)
            _assert_unique_keys(value_node, filename)
    elif isinstance(node, yaml.SequenceNode):
        for item in node.value:
            _assert_unique_keys(item, filename)


def parse_credentials_document(text: str, filename: str) -> CredentialsDocument:
    """Parse one credentials document.

    Inside ``refs`` and ``records`` everything is rejected rather than skipped — an
    unaddressable key, a wrong-typed value, an unknown record tag or field — because
    a silently ignored entry reads as "the credential I stored has no effect".  An
    unknown *top-level* key is returned in :attr:`CredentialsDocument.ignored_keys`
    so a foreign entry another tool wrote does not stop boot.  An empty document is
    the empty store and needs no version; an unversioned non-empty one is the
    pre-release flat layout and gets a migration hint.
    """
    node = _compose(text)
    _assert_unique_keys(node, filename)
    try:
        root = yaml.safe_load(text)
    except yaml.YAMLError as error:
        # Construction errors (unknown tags, ...) also quote source; cut the chain.
        raise CredentialDocumentError(
            f"credentials: invalid document: {describe_yaml_error(error)}"
        ) from None
    if root is None:
        return CredentialsDocument()
    if not isinstance(root, dict):
        raise CredentialDocumentError(f"credentials: {filename} must be a mapping")
    keys = list(root)
    if not keys:
        return CredentialsDocument()
    if "version" not in root:
        count = len(keys)
        raise CredentialDocumentError(
            f"credentials: {filename} uses the pre-release flat layout."
            f" Add `version: {DOCUMENT_VERSION}` and nest the existing {count}"
            f" {'entry' if count == 1 else 'entries'} under `refs:`."
            " No values need to change."
        )
    version = root["version"]
    if version != DOCUMENT_VERSION or isinstance(version, bool):
        raise CredentialDocumentError(
            f"credentials: {filename} declares version {_redacted_scalar_repr(version)};"
            f" this build reads version {DOCUMENT_VERSION}"
        )
    return CredentialsDocument(
        refs=_parse_refs(root.get("refs"), filename),
        records=_parse_records(root.get("records"), filename),
        ignored_keys=tuple(
            key for key in keys if key not in ("version", "refs", "records")
        ),
    )


def _as_section(section: object, name: str, filename: str) -> Mapping[Any, Any]:
    """One section as a plain mapping; absent and null both mean empty."""
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise CredentialDocumentError(
            f'credentials: "{name}" in {filename} must be a mapping'
        )
    return section


def _parse_refs(section: object, filename: str) -> dict[str, str]:
    entries: dict[str, str] = {}
    for name, value in _as_section(section, "refs", filename).items():
        if not isinstance(name, str):
            raise CredentialDocumentError(
                f"credentials: every key under \"refs\" in {filename} must be a string"
            )
        _require_ref_name(name, f'"refs" in {filename}')
        if not isinstance(value, str):
            raise CredentialDocumentError(
                f'credentials: the value for {_quoted(name)} in {filename} must be a string'
            )
        if not value:
            raise CredentialDocumentError(
                f'credentials: the value for {_quoted(name)} in {filename} is empty;'
                " remove the key instead"
            )
        entries[name] = value
    return entries


def _parse_records(section: object, filename: str) -> dict[str, CredentialRecord]:
    entries: dict[str, CredentialRecord] = {}
    for name, value in _as_section(section, "records", filename).items():
        if not isinstance(name, str):
            raise CredentialDocumentError(
                f'credentials: every key under "records" in {filename} must be a string'
            )
        key = _require_record_key(name, filename)
        entries[key] = _parse_record(key, value, filename)
    return entries


def _parse_record(key: str, value: object, filename: str) -> CredentialRecord:
    """Admit one record, rejecting an unknown tag or field rather than dropping it."""
    if not isinstance(value, dict):
        raise CredentialDocumentError(
            f'credentials: record "{key}" in {filename} must be a mapping'
        )
    fields = value
    kind = fields.get("kind")
    if kind == "api-key":
        assert_fields(key, fields, ["kind", "key", "env"], filename)
        api_key = fields.get("key")
        if api_key is not None and (not isinstance(api_key, str) or not api_key):
            raise CredentialDocumentError(
                f'credentials: record "{key}" in {filename} has a non-string or empty key'
            )
        env = parse_record_env(key, fields.get("env"), filename)
        return ApiKeyRecord(
            key=api_key,
            env=None if env is None else dict(env),
        )
    if kind == "grant":
        assert_fields(key, fields, ["kind", "payload"], filename)
        if "payload" not in fields:
            raise CredentialDocumentError(
                f'credentials: record "{key}" in {filename} has no payload'
            )
        assert_json_value(f'record "{key}" payload in {filename}', fields["payload"], set())
        return GrantRecord(payload=fields["payload"])
    if kind is None:
        raise CredentialDocumentError(
            f'credentials: record "{key}" in {filename} has no kind'
        )
    raise CredentialDocumentError(
        f'credentials: record "{key}" in {filename} has unknown kind'
        f" {_redacted_scalar_repr(kind)}"
    )


def assert_fields(
    key: str, fields: Mapping[str, Any], allowed: list[str] | tuple[str, ...],
    filename: str,
) -> None:
    """Reject a field the tag does not define, so a typo is not silently dropped."""
    for name in fields:
        if name not in allowed:
            raise CredentialDocumentError(
                f'credentials: record "{key}" in {filename} has unknown field {_quoted(name)}'
            )


def parse_record_env(
    key: str, env: object, filename: str,
) -> dict[str, str] | None:
    """Admit an api-key record's provider environment: POSIX names over strings."""
    if env is None:
        return None
    if not isinstance(env, dict):
        raise CredentialDocumentError(
            f'credentials: record "{key}" in {filename} has a non-mapping env'
        )
    parsed: dict[str, str] = {}
    for name, value in env.items():
        if not isinstance(name, str):
            raise CredentialDocumentError(
                f'credentials: record "{key}" in {filename} has a non-string env name'
            )
        _require_ref_name(name, f'record "{key}" env in {filename}')
        if not isinstance(value, str) or not value:
            raise CredentialDocumentError(
                f'credentials: record "{key}" env "{_quoted(name)}" in {filename}'
                " must be a non-empty string"
            )
        parsed[name] = value
    return parsed


def assert_storable_api_key(key: str, record: ApiKeyRecord) -> None:
    """Refuse an api-key record the read path could not admit, before it is rendered.

    An empty key, an env name outside the reference grammar, or an empty env value
    would persist a document :func:`_parse_record` rejects at the next boot — a
    durable-boundary write is validated where it is written.  No value is quoted.
    """
    if record.key is not None and record.key == "":
        raise CredentialDocumentError(
            f'credentials: record "{key}" has an empty key; omit the field instead'
        )
    for name, value in (record.env or {}).items():
        _require_ref_name(name, f'record "{key}" env')
        if not isinstance(value, str) or not value:
            raise CredentialDocumentError(
                f'credentials: record "{key}" env "{_quoted(name)}" must be a non-empty string'
            )


def assert_json_value(where: str, value: object, seen: set[int] | None = None) -> None:
    """Reject a payload that cannot survive a JSON round trip.

    Applied on the way in (a caller's mutation) and on the way out (a document an
    external editor wrote).  Neither the value nor any nested value is quoted.
    """
    path = set() if seen is None else seen
    if value is None or isinstance(value, (str, bool)):
        return
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise CredentialDocumentError(
                f"credentials: {where} holds a non-finite number"
            )
        return
    if isinstance(value, (dict, list)):
        identity = id(value)
        if identity in path:
            raise CredentialDocumentError(f"credentials: {where} is cyclic")
        path.add(identity)
        try:
            if isinstance(value, dict):
                for nested_key, nested in value.items():
                    if not isinstance(nested_key, str):
                        raise CredentialDocumentError(
                            f"credentials: {where} has a non-string key"
                        )
                    assert_json_value(where, nested, path)
            else:
                for nested in value:
                    assert_json_value(where, nested, path)
        finally:
            path.discard(identity)
        return
    raise CredentialDocumentError(
        f"credentials: {where} holds a value JSON cannot represent"
        f" ({type(value).__name__})"
    )


def same_json_value(left: object, right: object) -> bool:
    """Structural equality over two admitted records (key order ignored)."""
    return left == right


def mask_credential(value: object) -> str:
    """Provider-prefix-preserving preview: never the full credential.

    Keeps the identifier up to its first ``-``/``_`` plus five leading and four
    trailing code points only when at least eight code points stay hidden.
    """
    if not isinstance(value, str) or not value:
        return ""
    chars = list(value)
    provider_end = next(
        (index + 1 for index, char in enumerate(chars) if char in "-_"), 0,
    )
    hidden = len(chars) - provider_end - 5 - 4
    if hidden < 8:
        return "\u2022" * len(chars)
    return "".join(chars[: provider_end + 5]) + "\u2022" * hidden + "".join(chars[-4:])


_DIRECTIVE_LINE = re.compile(r"^(%|---|\.\.\.)")


def render_flat_layout_migration(text: str) -> str | None:
    """Render the version-1 layout for a pre-release flat document, or ``None``.

    The flat layout is recognized exactly — a non-empty top-level mapping of
    addressable reference names to non-empty string scalars, with no ``version`` key
    and no document directives — and the rewrite nests the original lines verbatim
    under ``refs:`` at two spaces' indent, so comments, blank lines, and each
    value's spelling survive byte for byte.  Anything the recognizer declines keeps
    :func:`parse_credentials_document`'s loud rejection.
    """
    try:
        node = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError:
        return None
    if not isinstance(node, yaml.MappingNode) or not node.value:
        return None
    for line in text.split("\n"):
        # A directive or document marker would not survive being indented into the
        # ``refs:`` block; no shipped writer ever emitted one here.
        if _DIRECTIVE_LINE.match(line):
            return None
    for key_node, value_node in node.value:
        if not isinstance(key_node, yaml.ScalarNode) or not isinstance(value_node, yaml.ScalarNode):
            return None
        if key_node.tag != "tag:yaml.org,2002:str":
            return None
        name = key_node.value
        if not name or name == "version" or not is_credential_ref_name(name):
            return None
        if value_node.tag != "tag:yaml.org,2002:str" or not value_node.value:
            return None
    body = "\n".join(
        line if line == "" else f"  {line}" for line in text.split("\n")
    )
    return (
        f"version: {DOCUMENT_VERSION}\nrefs:\n{body}"
        f"{'' if text.endswith(chr(10)) else chr(10)}"
    )


# --- atomic write -----------------------------------------------------------


def _replace(source: str, destination: str) -> None:
    """Commit the rename; module level so a test can interrupt before the commit."""
    os.replace(source, destination)


def _write_text_atomic(filename: str, text: str) -> None:
    """Replace ``filename`` with ``text`` in one atomic, owner-only step.

    The complete content is written to a same-directory sibling opened with
    ``O_EXCL`` (so a symlink planted at the temp path is refused), narrowed to
    ``0600`` before the rename (defeating a permissive umask), flushed, and
    ``fsync``-ed.  Any failure before the rename removes the temp file and leaves
    the previous document intact.
    """
    directory = os.path.dirname(os.path.abspath(filename))
    os.makedirs(directory, mode=PRIVATE_DIR_MODE, exist_ok=True)
    temp = f"{filename}.{os.urandom(6).hex()}.tmp"
    descriptor = -1
    try:
        descriptor = os.open(
            temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _O_BINARY, OWNER_ONLY_MODE,
        )
        if hasattr(os, "fchmod"):
            os.fchmod(descriptor, OWNER_ONLY_MODE)
        with os.fdopen(descriptor, "wb", closefd=True) as handle:
            descriptor = -1
            handle.write(text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(temp, filename)
    except BaseException:
        if descriptor >= 0:
            with suppress(OSError):
                os.close(descriptor)
        with suppress(OSError):
            os.unlink(temp)
        raise
    _fsync_directory(directory)


def _replace_with_retry(temp: str, filename: str) -> None:
    """Retry transient Windows sharing failures via the shared atomic I/O policy.

    ``_replace`` stays the module-level seam tests use to interrupt the commit;
    only the retry timing and error classification moved to :mod:`atlas.atomic_io`.
    """
    atomic_io.retry_replace(lambda: _replace(temp, filename))


def _fsync_directory(directory: str) -> None:
    """Best-effort parent-directory fsync so the rename itself is durable (POSIX)."""
    if os.name == "nt":
        return
    descriptor = -1
    try:
        descriptor = os.open(directory, os.O_RDONLY)
        os.fsync(descriptor)
    except OSError:  # noqa: S110 - durability is best-effort, the rename already committed
        pass
    finally:
        if descriptor >= 0:
            with suppress(OSError):
                os.close(descriptor)


# --- cross-process writer lock ---------------------------------------------


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        return _windows_pid_is_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists under another user
    except OSError:
        return True  # unproven: never steal a lock on a guess
    return True


def _read_lock_record(lock_path: str) -> str | None:
    try:
        with open(lock_path, encoding="utf-8") as handle:
            return handle.read()
    except OSError:
        return None


def _holder_exited(record: str) -> bool:
    """Whether the holder a ``<pid>\\n`` record names is proven gone."""
    if not re.fullmatch(r"\d+\n", record):
        return False  # other content is being written or was cut short
    pid = int(record.strip())
    if pid == 0 or pid > 0x7FFFFFFF:
        return False
    if pid == os.getpid():
        return False  # this process is running; never take over our own lock
    return not _pid_is_alive(pid)


def _unlink_best_effort(path: str) -> bool:
    """Remove a lock file, retrying transient Windows sharing violations.

    A reader probing the lock (``_read_lock_record``) holds a share handle for
    a few milliseconds, so ``os.unlink`` can report WinError 32 even when no
    writer owns the lock.  Retry with the shared policy, then report whether the
    path is gone; callers decide whether an unremovable lock is fatal.
    """
    try:
        atomic_io.retry_replace(lambda: os.unlink(path))
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def _take_over_exited_lock(lock_path: str) -> bool:
    """Remove a lock whose recorded holder exited, under a claim file."""
    record = _read_lock_record(lock_path)
    if record is None or not _holder_exited(record):
        return False
    claim = f"{lock_path}.takeover-{hashlib.sha256(record.encode()).hexdigest()[:16]}"
    try:
        descriptor = os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY, OWNER_ONLY_MODE)
    except FileExistsError:
        return False
    except OSError:
        return False
    try:
        try:
            with os.fdopen(descriptor, "wb", closefd=True) as handle:
                handle.write(f"{os.getpid()}\n".encode())
        except OSError:
            return False  # the claim never carried a record, so it blocks nothing
        if _read_lock_record(lock_path) != record or not _holder_exited(record):
            return False
        if not _unlink_best_effort(lock_path):
            return False
        return True
    finally:
        with suppress(OSError):
            os.unlink(claim)


@contextmanager
def _file_lock(lock_path: str, wait_seconds: float) -> Iterator[None]:
    """Hold the cross-process writer lock around one read-render-commit cycle."""
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    delay = 0.02
    while True:
        try:
            descriptor = os.open(
                lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, OWNER_ONLY_MODE,
            )
        except FileExistsError:
            if _take_over_exited_lock(lock_path):
                continue
        except PermissionError:
            # Windows can report exclusive-create contention as EPERM; it is
            # contention only when the lock path exists, and the lock can be
            # released between the create and the probe. Either way the loop falls
            # through to the deadline/sleep below rather than spinning.
            if os.path.exists(lock_path) and _take_over_exited_lock(lock_path):
                continue
        else:
            try:
                with os.fdopen(descriptor, "wb", closefd=True) as handle:
                    handle.write(f"{os.getpid()}\n".encode())
                    handle.flush()
                yield
            finally:
                # Another process may be probing the record right now; a
                # WinError 32 here must not surface as the writer's failure.
                _unlink_best_effort(lock_path)
            return
        if time.monotonic() >= deadline:
            raise CredentialLockTimeoutError(
                f"credentials: timed out waiting for the writer lock at {lock_path}"
            )
        time.sleep(delay)
        delay = min(delay * 2, 0.2)


def _read_text_or_none(filename: str) -> str | None:
    try:
        with open(filename, encoding="utf-8") as handle:
            return handle.read()
    except FileNotFoundError:
        return None


def _file_stamp(filename: str) -> tuple[int, int] | None:
    """Cheap change detector: ``(mtime_ns, size)``, or ``None`` while absent."""
    try:
        info = os.stat(filename)
    except FileNotFoundError:
        return None
    return (info.st_mtime_ns, info.st_size)


# --- edit renderers ---------------------------------------------------------


def _record_to_mapping(record: CredentialRecord) -> dict[str, Any]:
    if isinstance(record, ApiKeyRecord):
        mapping: dict[str, Any] = {"kind": "api-key"}
        if record.key is not None:
            mapping["key"] = record.key
        if record.env is not None:
            mapping["env"] = dict(record.env)
        return mapping
    return {"kind": "grant", "payload": record.payload}


def _render_with_ruamel(
    text: str | None, section: str, key: str, value: object,
) -> str | None:
    """Comment-preserving edit; ``None`` when ruamel is absent or declines."""
    if YAML is None:  # pragma: no cover - exercised on installs without ruamel
        return None
    import io  # noqa: PLC0415 - only needed on this path

    round_trip = YAML()
    round_trip.preserve_quotes = True
    document = round_trip.load(text) if text is not None else None
    if document is None:
        document = {}
    if not isinstance(document, dict):
        return None
    document["version"] = DOCUMENT_VERSION
    if value is None:
        existing = document.get(section)
        if isinstance(existing, dict):
            existing.pop(key, None)
    else:
        nested = document.get(section)
        if not isinstance(nested, dict):
            nested = {}
            document[section] = nested
        nested[key] = value
    buffer = io.StringIO()
    round_trip.dump(document, buffer)
    return buffer.getvalue()


def _render_with_pyyaml(
    text: str | None, section: str, key: str, value: object,
) -> str:
    """Rebuild the document; data-exact, formatting/comments not preserved."""
    try:
        document = yaml.safe_load(text) if text is not None else None
    except yaml.YAMLError as error:
        raise CredentialDocumentError(
            f"credentials: invalid document: {describe_yaml_error(error)}"
        ) from None
    if document is None:
        document = {}
    if not isinstance(document, dict):
        raise CredentialDocumentError("credentials: the document root must be a mapping")
    document["version"] = DOCUMENT_VERSION
    if value is None:
        existing = document.get(section)
        if isinstance(existing, dict):
            existing.pop(key, None)
    else:
        nested = document.get(section)
        if not isinstance(nested, dict):
            nested = {}
            document[section] = nested
        nested[key] = value
    return yaml.safe_dump(
        document, sort_keys=False, default_flow_style=False, allow_unicode=True,
    )


def _render_change(
    text: str | None, section: str, key: str, value: object,
) -> str:
    """Render one ref/record edit, preferring the comment-preserving path."""
    if YAML is not None:
        try:
            rendered = _render_with_ruamel(text, section, key, value)
        except (_RuamelYAMLError, yaml.YAMLError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):  # noqa: BLE001 - any ruamel failure falls back to PyYAML
            log.debug("credential_store.ruamel_render_failed", section=section)
            rendered = None
        if rendered is not None:
            return rendered
    return _render_with_pyyaml(text, section, key, value)


# --- dotenv fallbacks -------------------------------------------------------

_DOTENV_LINE = re.compile(r"^(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?P<value>.*)$")


def _read_dotenv(path: Path | None) -> dict[str, str]:
    """A minimal ``.env`` reader; unreadable or malformed files contribute nothing."""
    if path is None:
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        match = _DOTENV_LINE.match(line)
        if match is None:
            continue
        value = match.group("value").strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if value:
            values[match.group("key")] = value
    return values


# --- the store --------------------------------------------------------------


class LocalCredentialStore:
    """File-backed credentials store over one credentials document.

    Reads are served from a snapshot that is reconciled with the disk on boot, on
    :meth:`refresh`, and before every write.  Writes take a process lock and the
    document's cross-process lock, re-read, render, and commit atomically.

    ``on_reference_updated``/``on_record_updated`` run after the commit while the
    store's write lock is still held, so a listener must not call back into the
    same store synchronously; a listener's failure is contained and logged.
    """

    def __init__(
        self,
        path: str | os.PathLike[str] | None = None,
        *,
        home: str | os.PathLike[str] | None = None,
        environment: Mapping[str, str] | None = None,
        project_env_path: str | os.PathLike[str] | None = None,
        user_env_path: str | os.PathLike[str] | None = None,
        lock_wait_seconds: float = DEFAULT_LOCK_WAIT_SECONDS,
        on_reference_updated: Callable[[str], None] | None = None,
        on_record_updated: Callable[[str], None] | None = None,
    ) -> None:
        self._spec = resolve_spec(path, home=home)
        self.filename = self._spec.filename
        self._environment = environment
        self._project_env_path = (
            Path(os.fspath(project_env_path))
            if project_env_path is not None
            else Path.cwd() / ".env"
        )
        self._user_env_path = (
            Path(os.fspath(user_env_path))
            if user_env_path is not None
            else Path(self.filename).parent / ".env"
        )
        self._lock_wait_seconds = float(lock_wait_seconds)
        self._write_lock = threading.Lock()
        self._text: str | None = None
        self._refs: dict[str, str] = {}
        self._records: dict[str, CredentialRecord] = {}
        self._ignored_keys: tuple[str, ...] = ()
        self._stamp: tuple[int, int] | None = None
        self._loaded = False
        self._closed = False
        self._on_reference_updated = on_reference_updated
        self._on_record_updated = on_record_updated

    def __repr__(self) -> str:
        return (
            f"<LocalCredentialStore path={self.filename!r}"
            f" refs={len(self._refs)} records={len(self._records)}"
            f" loaded={self._loaded} closed={self._closed}>"
        )

    # --- lifecycle ---------------------------------------------------------

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        """Refuse further writes; queued work that already holds the lock finishes."""
        self._closed = True

    def load(self) -> None:
        """Boot read; an absent file is an empty store, an invalid one fails loud."""
        self._ensure_loaded()

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        with self._write_lock:
            self._load_locked()

    def _ensure_loaded_locked(self) -> None:
        if not self._loaded:
            self._load_locked()

    def _sync_before_read(self) -> None:
        """Re-validate permissions and reconcile the snapshot before a read.

        A first read boots loudly (an invalid document fails the store).  A later
        read re-checks the owner-only gate on every call — an external editor or a
        restored backup can loosen the mode — and reconciles when the document's
        ``(mtime, size)`` moved, so an external edit is served without a watcher.
        A mid-edit document that does not parse keeps the last good snapshot, on the
        same terms as :meth:`refresh`.
        """
        if self._closed:
            return
        if not self._loaded:
            with self._write_lock:
                self._load_locked()
            return
        assert_owner_only(self.filename)
        if _file_stamp(self.filename) == self._stamp:
            return
        with self._write_lock:
            if self._closed:
                return
            assert_owner_only(self.filename)
            if _file_stamp(self.filename) == self._stamp:
                return
            try:
                changed_refs, changed_records = self._reconcile_locked()
            except CredentialPermissionError:
                raise
            except (CredentialStoreError, yaml.YAMLError, OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as error:  # noqa: BLE001 - keep the last good snapshot
                log.warning(
                    "credential_store.reload_failed",
                    path=self.filename,
                    error=self._safe_error(error),
                )
                return
            self._notify_references(changed_refs)
            self._notify_records(changed_records)

    def _load_locked(self) -> None:
        assert_owner_only(self.filename)
        text = _read_text_or_none(self.filename)
        if text is not None and render_flat_layout_migration(text) is not None:
            # A key stored by an earlier build must survive the layout change.
            text = self._migrate_flat_document()
        if text is None:
            self._text = None
            self._refs = {}
            self._records = {}
            self._ignored_keys = ()
        else:
            document = parse_credentials_document(text, self.filename)
            self._warn_ignored_keys(document)
            self._text = text
            self._refs = dict(document.refs)
            self._records = dict(document.records)
            self._ignored_keys = document.ignored_keys
        self._stamp = _file_stamp(self.filename)
        self._loaded = True

    def _migrate_flat_document(self) -> str:
        """Upgrade the recognized flat layout once, under the document's lock."""
        with _file_lock(f"{self.filename}.lock", self._lock_wait_seconds):
            current = _read_text_or_none(self.filename)
            if current is None:
                return ""
            migrated = render_flat_layout_migration(current)
            if migrated is None:
                return current  # another boot migrated first; parse what it wrote
            _write_text_atomic(self.filename, migrated)
            log.info(
                "credential_store.migrated_flat_layout",
                path=self.filename,
                version=DOCUMENT_VERSION,
            )
            return migrated

    # --- resolution --------------------------------------------------------

    def resolve(self, ref: str) -> ResolvedCredential | None:
        """Resolve one reference through the document, then the environment layers."""
        self._sync_before_read()
        stored = self._refs.get(ref)
        if stored is not None:
            return ResolvedCredential(value=stored, source="file")
        inherited = self._environment_value(ref)
        if inherited is not None:
            return ResolvedCredential(value=inherited, source="env")
        return self._dotenv_value(ref)

    def describe(self, ref: str) -> CredentialInfo:
        """Configuration facts for one reference; the value is only ever masked."""
        self._sync_before_read()
        stored = self._refs.get(ref)
        if stored is not None:
            return CredentialInfo(
                configured=True, source="file", writable=True, masked=mask_credential(stored),
            )
        # Every reference is writable: a set writes the managed file, which outranks
        # every fallback, and an unset exposes the fallback again.
        inherited = self._environment_value(ref)
        if inherited is not None:
            return CredentialInfo(configured=True, source="env", writable=True)
        fallback = self._dotenv_value(ref)
        if fallback is not None:
            return CredentialInfo(configured=True, source=fallback.source, writable=True)
        return CredentialInfo(configured=False, writable=True)

    def _environment_value(self, ref: str) -> str | None:
        environment = os.environ if self._environment is None else self._environment
        value = environment.get(ref, "")
        return value or None

    def _dotenv_value(self, ref: str) -> ResolvedCredential | None:
        for path, source in (
            (self._project_env_path, "project-env"),
            (self._user_env_path, "user-env"),
        ):
            value = _read_dotenv(path).get(ref)
            if value:
                return ResolvedCredential(value=value, source=source)
        return None

    # --- reference writes ---------------------------------------------------

    def set_ref(self, ref: str, value: str) -> None:
        """Store one reference; an empty value is refused (use :meth:`unset_ref`)."""
        credential_ref(ref)
        if not isinstance(value, str) or not value:
            raise CredentialStoreError(
                f'credentials: an empty value cannot be stored for "{ref}"; use unset_ref'
            )
        self._write_reference(ref, value)

    def unset_ref(self, ref: str) -> None:
        """Remove one stored reference; a reference that is not stored is a no-op."""
        credential_ref(ref)
        self._write_reference(ref, None)

    def _write_reference(self, ref: str, value: str | None) -> None:
        self._ensure_open()
        with self._write_lock:
            self._ensure_open()
            self._ensure_loaded_locked()
            self._ensure_directory()
            with _file_lock(f"{self.filename}.lock", self._lock_wait_seconds):
                changed_refs, changed_records = self._reconcile_locked()
                existing = self._refs.get(ref)
                if value is None and existing is None:
                    self._notify_references(changed_refs)
                    self._notify_records(changed_records)
                    return
                next_refs = dict(self._refs)
                if value is None:
                    next_refs.pop(ref, None)
                else:
                    next_refs[ref] = value
                next_text = _render_change(self._text, "refs", ref, value)
                self._verify_render(next_text, next_refs, self._records)
                _write_text_atomic(self.filename, next_text)
                self._text = next_text
                self._stamp = _file_stamp(self.filename)
                self._refs = next_refs
                self._notify_references([*changed_refs, ref])
                self._notify_records(changed_records)

    # --- record API ---------------------------------------------------------

    def read_record(self, key: str) -> CredentialRecord | None:
        """One record by ``<scope>/<id>``, as a copy the caller may mutate freely."""
        self._sync_before_read()
        record = self._records.get(parse_credential_key(key))
        return None if record is None else copy.deepcopy(record)

    def describe_record(self, key: str) -> CredentialRecordInfo:
        """Presence and tag of one record; no layer ranks above this document."""
        self._sync_before_read()
        stored = self._records.get(parse_credential_key(key))
        if stored is None:
            return CredentialRecordInfo(configured=False, writable=True)
        return CredentialRecordInfo(configured=True, kind=stored.kind, writable=True)

    def list_records(self) -> list[CredentialRecordEntry]:
        """Every stored record address with its tag, in document order."""
        self._sync_before_read()
        return [
            CredentialRecordEntry(key=key, kind=record.kind)
            for key, record in self._records.items()
        ]

    def modify_record(
        self,
        key: str,
        mutate: Callable[[CredentialRecord | None], CredentialRecord | None],
    ) -> CredentialRecord | None:
        """Read-modify-write one record under the document's locks.

        ``mutate`` decides against the record as it stands on disk now, not as this
        process last saw it — another process may have rotated it since.  Returning
        ``None`` leaves the stored record (the previous one) alone.  ``mutate`` runs
        while both locks are held, so it must stay synchronous and bounded; upstream
        sizes the lock wait for a provider round trip (:data:`DEFAULT_LOCK_WAIT_SECONDS`).
        """
        parsed = parse_credential_key(key)
        self._ensure_open()
        with self._write_lock:
            self._ensure_open()
            self._ensure_loaded_locked()
            self._ensure_directory()
            with _file_lock(f"{self.filename}.lock", self._lock_wait_seconds):
                changed_refs, changed_records = self._reconcile_locked()
                current = self._records.get(parsed)
                mutated = mutate(None if current is None else copy.deepcopy(current))
                if mutated is None:
                    self._notify_references(changed_refs)
                    self._notify_records(changed_records)
                    return None if current is None else copy.deepcopy(current)
                if not isinstance(mutated, (ApiKeyRecord, GrantRecord)):
                    raise TypeError(
                        "credentials: modify_record must return an ApiKeyRecord,"
                        " a GrantRecord, or None"
                    )
                if isinstance(mutated, GrantRecord):
                    assert_json_value(f'record "{parsed}" payload', mutated.payload, set())
                else:
                    assert_storable_api_key(parsed, mutated)
                next_records = dict(self._records)
                next_records[parsed] = mutated
                next_text = _render_change(
                    self._text, "records", parsed, _record_to_mapping(mutated),
                )
                self._verify_render(next_text, self._refs, next_records)
                _write_text_atomic(self.filename, next_text)
                self._text = next_text
                self._stamp = _file_stamp(self.filename)
                self._records = next_records
                self._notify_references(changed_refs)
                self._notify_records([*changed_records, parsed])
                return copy.deepcopy(mutated)

    def delete_record(self, key: str) -> None:
        """Remove one record; a key that is not stored is a no-op."""
        parsed = parse_credential_key(key)
        self._ensure_open()
        with self._write_lock:
            self._ensure_open()
            self._ensure_loaded_locked()
            if parsed not in self._records:
                return
            self._ensure_directory()
            with _file_lock(f"{self.filename}.lock", self._lock_wait_seconds):
                changed_refs, changed_records = self._reconcile_locked()
                if parsed not in self._records:
                    self._notify_references(changed_refs)
                    self._notify_records(changed_records)
                    return
                next_records = dict(self._records)
                next_records.pop(parsed, None)
                next_text = _render_change(self._text, "records", parsed, None)
                self._verify_render(next_text, self._refs, next_records)
                _write_text_atomic(self.filename, next_text)
                self._text = next_text
                self._stamp = _file_stamp(self.filename)
                self._records = next_records
                self._notify_references(changed_refs)
                self._notify_records([*changed_records, parsed])

    # --- reload -------------------------------------------------------------

    def refresh(self) -> bool:
        """Re-read the document; a failure keeps the last good snapshot and warns."""
        if self._closed:
            return False
        with self._write_lock:
            if self._closed:
                return False
            try:
                changed_refs, changed_records = self._reconcile_locked()
            except (CredentialStoreError, yaml.YAMLError, OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as error:  # noqa: BLE001 - a live reload must not crash
                log.warning(
                    "credential_store.reload_failed",
                    path=self.filename,
                    error=self._safe_error(error),
                )
                return False
            self._notify_references(changed_refs)
            self._notify_records(changed_records)
            return bool(changed_refs or changed_records)

    def reconcile_from_disk(self) -> bool:
        """Re-read and publish any difference; raises on an unreadable/invalid file."""
        self._ensure_open()
        with self._write_lock:
            changed_refs, changed_records = self._reconcile_locked()
            self._notify_references(changed_refs)
            self._notify_records(changed_records)
            return bool(changed_refs or changed_records)

    def _reconcile_locked(self) -> tuple[list[str], list[str]]:
        """Compare the on-disk text against the snapshot; caller holds the lock."""
        # Re-checked on every reload and before every write: an external editor or a
        # restored backup can loosen the mode after boot.
        assert_owner_only(self.filename)
        text = _read_text_or_none(self.filename)
        if self._loaded and text == self._text:
            return [], []
        if text is None:
            document = CredentialsDocument()
        else:
            document = parse_credentials_document(text, self.filename)
            self._warn_ignored_keys(document)
        changed_refs = _changed_refs(self._refs, document.refs)
        changed_records = _changed_records(self._records, document.records)
        self._text = text
        self._refs = dict(document.refs)
        self._records = dict(document.records)
        self._ignored_keys = document.ignored_keys
        self._stamp = _file_stamp(self.filename)
        self._loaded = True
        return changed_refs, changed_records

    # --- internals ----------------------------------------------------------

    def _ensure_open(self) -> None:
        if self._closed:
            raise CredentialStoreClosedError(
                f"credentials: the store for {self.filename} is closed"
            )

    def _ensure_directory(self) -> None:
        os.makedirs(
            os.path.dirname(os.path.abspath(self.filename)),
            mode=PRIVATE_DIR_MODE,
            exist_ok=True,
        )

    def _verify_render(
        self,
        text: str,
        expected_refs: Mapping[str, str],
        expected_records: Mapping[str, CredentialRecord],
    ) -> None:
        """Prove a rendered document parses back to exactly the intended state."""
        document = parse_credentials_document(text, self.filename)
        if document.refs != dict(expected_refs) or document.records != dict(expected_records):
            raise CredentialStoreError(
                "credentials: refusing to commit a document that does not read back"
                " as the intended state (render verification failed)"
            )

    def _warn_ignored_keys(self, document: CredentialsDocument) -> None:
        """Report top-level keys that resolve nothing; only key names are printed."""
        if not document.ignored_keys:
            return
        log.warning(
            "credential_store.ignored_keys",
            keys=[_display_key(key) for key in document.ignored_keys],
            path=self.filename,
            detail="only `refs` and `records` entries resolve",
        )

    def _notify_references(self, subjects: list[str]) -> None:
        self._notify(self._on_reference_updated, subjects, "reference")

    def _notify_records(self, subjects: list[str]) -> None:
        self._notify(self._on_record_updated, subjects, "record")

    def _notify(
        self, callback: Callable[[str], None] | None, subjects: list[str], kind: str,
    ) -> None:
        if callback is None:
            return
        for subject in dict.fromkeys(subjects):
            try:
                callback(subject)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, ImportError, AssertionError):  # noqa: BLE001 - a broken observer never fails the write
                log.warning(
                    "credential_store.listener_failed",
                    kind=kind,
                    subject=_display_key(subject),
                )

    def _safe_error(self, error: BaseException) -> str:
        """A log-safe error summary.

        Our own errors and ``OSError`` messages name a position or a path and never
        a stored value; any other exception type could embed document content, so
        only its class name is logged.
        """
        if isinstance(error, (CredentialStoreError, OSError)):
            return f"{type(error).__name__}: {str(error)[:200]}"
        return f"{type(error).__name__} (message withheld)"


def _changed_refs(previous: Mapping[str, str], current: Mapping[str, str]) -> list[str]:
    return [
        key for key in dict.fromkeys([*previous, *current])
        if previous.get(key) != current.get(key)
    ]


def _changed_records(
    previous: Mapping[str, CredentialRecord], current: Mapping[str, CredentialRecord],
) -> list[str]:
    return [
        key for key in dict.fromkeys([*previous, *current])
        if not same_json_value(previous.get(key), current.get(key))
    ]
