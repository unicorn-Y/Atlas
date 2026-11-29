"""Sidecar helper lifecycle for Computer Use (versioned, fail-closed).

Atlas currently uses the pip ``cua-driver`` package and the in-process Windows
driver.  There is **no officially signed Atlas helper binary**.  This module
adds the lifecycle framework such a helper would need without pretending one
exists:

* every archive is pinned to an expected SHA-256 supplied by a manifest;
* a helper is only launched when its manifest signature verifies against a
  configured public key (or, for local development, a key carried by the
  manifest itself).  With no key the install is staged but reported as
  ``unverified`` and :meth:`HelperLifecycle.ensure` refuses to execute it;
* archives are extracted with explicit path-traversal, size and entry-count
  checks into ``DATA_ROOT/cua/helper/<version>/``;
* the ``current.json`` pointer is replaced atomically and previous versions are
  retained for :meth:`HelperLifecycle.rollback`;
* :meth:`HelperLifecycle.orphan_reaper` only touches processes that carry this
  helper's command-line marker and directories that belong to the helper root.

Signature convention
--------------------
``manifest.signature`` is base64.  A valid signature over the **archive bytes**
is accepted; a signature over the manifest's canonical JSON (sorted keys,
without the ``signature`` field) is accepted as a fallback for release
manifests.  Signature verification uses ``cryptography`` (Ed25519, RSA
PKCS#1 v1.5/SHA-256, or ECDSA/SHA-256).

The module never kills a process unless it is explicitly marked with
``--atlas-cua-helper-id=<helper id>``.  Tests inject a fake process table and a
fake terminator; production defaults use ``psutil``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse

from atlas.atomic_io import atomic_replace, atomic_write_text

from .broker import BrokerPeer, BrokerToken, HelperBroker
from .errors import CUA_BROKER_UNAUTHORIZED, CuaError

DEFAULT_HELPER_ID = "atlas-cua-helper"
DEFAULT_EXECUTABLE = "helper.exe"
DEFAULT_MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
DEFAULT_MAX_UNCOMPRESSED_BYTES = 512 * 1024 * 1024
DEFAULT_MAX_ENTRIES = 10_000
DEFAULT_STARTUP_TIMEOUT = 5.0
DEFAULT_STOP_TIMEOUT = 2.0

POINTER_NAME = "current.json"
STORED_MANIFEST_NAME = "manifest.json"
EMBEDDED_MANIFEST_NAMES = ("helper-manifest.json", "manifest.json", "atlas-helper.json")

MARKER_ID = "--atlas-cua-helper-id"
MARKER_VERSION = "--atlas-cua-helper-version"
MARKER_ROOT = "--atlas-cua-helper-root"

ENV_HELPER_ID = "ATLAS_CUA_HELPER_ID"
ENV_HELPER_VERSION = "ATLAS_CUA_HELPER_VERSION"
ENV_HELPER_ROOT = "ATLAS_CUA_HELPER_ROOT"
ENV_BROKER_TOKEN = "ATLAS_CUA_HELPER_BROKER_TOKEN"
ENV_BROKER_LAUNCHER_PID = "ATLAS_CUA_HELPER_BROKER_LAUNCHER_PID"
ENV_BROKER_LAUNCHER_IDENTITY = "ATLAS_CUA_HELPER_BROKER_LAUNCHER_IDENTITY"

# ``failure_kind`` values returned by ``status()`` / ``ensure()`` / errors.
HELPER_NOT_INSTALLED = "not_installed"
HELPER_UNVERIFIED = "unverified"
HELPER_SIGNATURE_INVALID = "signature_invalid"
HELPER_HASH_MISMATCH = "hash_mismatch"
HELPER_HASH_MISSING = "hash_missing"
HELPER_ARCHIVE_INVALID = "archive_invalid"
HELPER_ARCHIVE_TOO_LARGE = "archive_too_large"
HELPER_PATH_TRAVERSAL = "path_traversal"
HELPER_MANIFEST_INVALID = "manifest_invalid"
HELPER_EXECUTABLE_MISSING = "executable_missing"
HELPER_START_FAILED = "start_failed"
HELPER_HEALTH_FAILED = "health_check_failed"
HELPER_NOT_STARTED = "not_started"
HELPER_INSTALLATION_CORRUPT = "installation_corrupt"
HELPER_NO_PREVIOUS_VERSION = "no_previous_version"
HELPER_INSTALL_FAILED = "install_failed"
HELPER_INVALID_VERSION = "invalid_version"
HELPER_OUTSIDE_ALLOWED_ROOT = "outside_allowed_root"
HELPER_HEALTH_CONFIG_INVALID = "health_config_invalid"
HELPER_VERSION_CONFLICT = "version_conflict"
HELPER_BROKER_FAILED = "broker_failed"

_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_HELPER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_MAX_MANIFEST_BYTES = 1024 * 1024
_CHUNK = 1024 * 1024


class ProcessHandle(Protocol):
    """Minimal subprocess surface used by the lifecycle (and by fake tests)."""

    pid: int

    def poll(self) -> int | None: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...

    def wait(self, timeout: float | None = None) -> int | None: ...


class HelperLifecycleError(CuaError):
    """Typed lifecycle failure with a stable ``failure_kind``."""

    def __init__(
        self,
        failure_kind: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"CUA_HELPER_{failure_kind.upper()}", message, details=details)
        self.failure_kind = failure_kind

    def as_dict(self) -> dict[str, Any]:
        return {
            **super().as_dict(),
            "failure_kind": self.failure_kind,
        }


@dataclass(frozen=True, init=False)
class HelperManifest:
    """Release metadata for one helper archive.

    ``archive_sha256`` is the expected SHA-256 of the archive itself.  The
    aliases ``sha256`` / ``expected_sha256`` / ``expected_hash`` are accepted
    for convenience.  ``executable`` is a relative path inside the archive.
    ``health`` describes the optional readiness probe (``process``, ``http`` or
    ``stdio``); an empty mapping means "the process is alive".
    """

    version: str
    archive_sha256: str
    executable: str
    helper_id: str
    signature: str | None
    signature_algorithm: str
    signature_key_id: str | None
    public_key: str | None
    executable_sha256: str | None
    health: dict[str, Any]
    launch_args: tuple[str, ...]
    max_archive_bytes: int
    max_uncompressed_bytes: int
    max_entries: int
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    def __init__(
        self,
        version: str,
        archive_sha256: str | None = None,
        *,
        sha256: str | None = None,
        expected_sha256: str | None = None,
        expected_hash: str | None = None,
        executable: str | None = None,
        executable_path: str | None = None,
        exe: str | None = None,
        helper_id: str = DEFAULT_HELPER_ID,
        signature: str | None = None,
        signature_algorithm: str = "ed25519",
        signature_key_id: str | None = None,
        key_id: str | None = None,
        public_key: str | None = None,
        public_key_pem: str | None = None,
        executable_sha256: str | None = None,
        exe_sha256: str | None = None,
        health: Mapping[str, Any] | None = None,
        health_check: Mapping[str, Any] | None = None,
        launch_args: Iterable[str] | None = None,
        args: Iterable[str] | None = None,
        max_archive_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES,
        max_uncompressed_bytes: int = DEFAULT_MAX_UNCOMPRESSED_BYTES,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        raw: Mapping[str, Any] | None = None,
    ) -> None:
        digest = archive_sha256 or sha256 or expected_sha256 or expected_hash or ""
        path = executable or executable_path or exe or DEFAULT_EXECUTABLE
        key = public_key if public_key is not None else public_key_pem
        key_id_value = signature_key_id if signature_key_id is not None else key_id
        exe_digest = (
            executable_sha256 if executable_sha256 is not None else exe_sha256
        )
        extra_args = launch_args if launch_args is not None else args
        health_value = health if health is not None else health_check
        object.__setattr__(self, "version", str(version))
        object.__setattr__(self, "archive_sha256", str(digest))
        object.__setattr__(self, "executable", str(path))
        object.__setattr__(self, "helper_id", str(helper_id))
        object.__setattr__(self, "signature", str(signature) if signature else None)
        object.__setattr__(self, "signature_algorithm", str(signature_algorithm or "ed25519"))
        object.__setattr__(
            self, "signature_key_id", str(key_id_value) if key_id_value else None,
        )
        object.__setattr__(self, "public_key", str(key) if key else None)
        object.__setattr__(
            self, "executable_sha256", str(exe_digest) if exe_digest else None,
        )
        object.__setattr__(self, "health", dict(health_value or {}))
        object.__setattr__(self, "launch_args", tuple(str(item) for item in (extra_args or ())))
        object.__setattr__(self, "max_archive_bytes", int(max_archive_bytes))
        object.__setattr__(self, "max_uncompressed_bytes", int(max_uncompressed_bytes))
        object.__setattr__(self, "max_entries", int(max_entries))
        object.__setattr__(self, "raw", dict(raw or {}))

    # -- construction ------------------------------------------------------
    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> HelperManifest:
        if not isinstance(data, Mapping):
            raise HelperLifecycleError(
                HELPER_MANIFEST_INVALID, "Helper manifest must be a JSON object",
            )
        version = data.get("version")
        if not isinstance(version, str) or not version.strip():
            raise HelperLifecycleError(
                HELPER_MANIFEST_INVALID, "Helper manifest is missing a version",
            )
        digest = (
            data.get("archive_sha256")
            or data.get("sha256")
            or data.get("expected_sha256")
            or data.get("expected_hash")
            or data.get("hash")
            or ""
        )
        executable = (
            data.get("executable")
            or data.get("executable_path")
            or data.get("exe")
            or DEFAULT_EXECUTABLE
        )
        health = data.get("health")
        if health is None:
            health = data.get("health_check")
        if health is None:
            health = data.get("probe")
        limits = {
            "max_archive_bytes": data.get("max_archive_bytes", DEFAULT_MAX_ARCHIVE_BYTES),
            "max_uncompressed_bytes": data.get(
                "max_uncompressed_bytes", DEFAULT_MAX_UNCOMPRESSED_BYTES,
            ),
            "max_entries": data.get("max_entries", DEFAULT_MAX_ENTRIES),
        }
        return cls(
            version=version,
            archive_sha256=str(digest),
            executable=str(executable),
            helper_id=str(data.get("helper_id") or DEFAULT_HELPER_ID),
            signature=data.get("signature"),
            signature_algorithm=str(
                data.get("signature_algorithm")
                or data.get("algorithm")
                or "ed25519"
            ),
            signature_key_id=data.get("signature_key_id") or data.get("key_id"),
            public_key=data.get("public_key") or data.get("public_key_pem"),
            executable_sha256=(
                data.get("executable_sha256")
                or data.get("exe_sha256")
                or data.get("payload_sha256")
            ),
            health=health if isinstance(health, Mapping) else {},
            launch_args=data.get("launch_args") or data.get("args") or (),
            raw=dict(data),
            **limits,
        )

    @classmethod
    def from_path(cls, path: str | os.PathLike[str]) -> HelperManifest:
        manifest_path = Path(path)
        try:
            stat_result = manifest_path.stat()
        except OSError as exc:
            raise HelperLifecycleError(
                HELPER_MANIFEST_INVALID, f"Cannot read helper manifest: {exc}",
                details={"path": str(manifest_path)},
            ) from exc
        if stat_result.st_size <= 0 or stat_result.st_size > _MAX_MANIFEST_BYTES:
            raise HelperLifecycleError(
                HELPER_MANIFEST_INVALID,
                "Helper manifest is empty or larger than the allowed size",
                details={"path": str(manifest_path), "size": stat_result.st_size},
            )
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HelperLifecycleError(
                HELPER_MANIFEST_INVALID, f"Helper manifest is not valid JSON: {exc}",
                details={"path": str(manifest_path)},
            ) from exc
        return cls.from_mapping(data)

    # -- serialization -----------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "archive_sha256": self.archive_sha256,
            "executable": self.executable,
            "helper_id": self.helper_id,
            "signature": self.signature,
            "signature_algorithm": self.signature_algorithm,
            "signature_key_id": self.signature_key_id,
            "public_key": self.public_key,
            "executable_sha256": self.executable_sha256,
            "health": dict(self.health),
            "launch_args": list(self.launch_args),
            "max_archive_bytes": self.max_archive_bytes,
            "max_uncompressed_bytes": self.max_uncompressed_bytes,
            "max_entries": self.max_entries,
        }

    def canonical_bytes(self) -> bytes:
        """Canonical payload used by release manifests that sign JSON."""
        source = self.raw or self.to_dict()
        payload = {key: value for key, value in source.items() if key != "signature"}
        return json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _current_uid() -> int | str | None:
    getuid = getattr(os, "getuid", None)
    if callable(getuid):
        try:
            return int(getuid())
        except (OSError, ValueError):
            return None
    return None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_digest(value: str | None) -> str | None:
    if not value:
        return None
    text = str(value).strip().lower()
    if text.startswith("sha256:"):
        text = text[len("sha256:"):]
    if len(text) != 64 or any(ch not in "0123456789abcdef" for ch in text):
        return None
    return text


def _valid_version(version: str) -> bool:
    return bool(_VERSION_RE.match(version)) and version not in {".", ".."} and ".." not in version


def _is_within(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except (OSError, RuntimeError):
        return False


def _safe_member_name(name: str) -> str:
    """Validate one zip member name and return its normalized relative path."""
    if not name:
        raise HelperLifecycleError(HELPER_PATH_TRAVERSAL, "Archive contains an empty path")
    if "\x00" in name or any(ord(ch) < 32 for ch in name):
        raise HelperLifecycleError(
            HELPER_PATH_TRAVERSAL, "Archive contains control characters in a path",
            details={"member": name},
        )
    if "\\" in name:
        raise HelperLifecycleError(
            HELPER_PATH_TRAVERSAL, "Archive contains a Windows-style path separator",
            details={"member": name},
        )
    if name.startswith("/") or name.startswith("~") or _DRIVE_RE.match(name):
        raise HelperLifecycleError(
            HELPER_PATH_TRAVERSAL, "Archive contains an absolute path",
            details={"member": name},
        )
    trimmed = name.rstrip("/")
    parts = trimmed.split("/")
    if not trimmed or any(part in {"", ".", ".."} for part in parts):
        raise HelperLifecycleError(
            HELPER_PATH_TRAVERSAL, "Archive contains a path traversal segment",
            details={"member": name},
        )
    if any(":" in part for part in parts):
        raise HelperLifecycleError(
            HELPER_PATH_TRAVERSAL, "Archive contains an alternate data stream path",
            details={"member": name},
        )
    return trimmed


def _safe_relative_path(value: str) -> str:
    value = str(value).replace("\\", "/")
    return _safe_member_name(value)


def _cmdline_tokens(cmdline: Any) -> list[str]:
    if cmdline is None:
        return []
    if isinstance(cmdline, str):
        try:
            return shlex.split(cmdline, posix=os.name != "nt")
        except ValueError:
            return cmdline.split()
    if isinstance(cmdline, Iterable):
        return [str(token) for token in cmdline]
    return [str(cmdline)]


def _arg_value(tokens: list[str], key: str) -> str | None:
    prefix = f"{key}="
    for index, token in enumerate(tokens):
        if token == key and index + 1 < len(tokens):
            return tokens[index + 1]
        if token.startswith(prefix):
            return token[len(prefix):]
    return None


def _run_signature_tool(command: list[str]) -> tuple[int | None, str]:
    try:
        completed = subprocess.run(
            command, capture_output=True, text=True, timeout=20, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)
    return completed.returncode, (completed.stdout or "") + (completed.stderr or "")


def platform_signature_capabilities() -> dict[str, Any]:
    """Describe the OS signature verifier this build can actually run."""
    if sys.platform == "darwin":
        return {
            "kind": "codesign",
            "available": shutil.which("codesign") is not None,
            "pin_field": "team_id",
            "detail": "codesign --verify --deep --strict + optional spctl assessment",
        }
    if sys.platform.startswith("win"):
        powershell = shutil.which("powershell") or shutil.which("pwsh")
        return {
            "kind": "authenticode",
            "available": bool(powershell),
            "pin_field": "authenticode_thumbprint",
            "detail": (
                "PowerShell Get-AuthenticodeSignature + pinned signer thumbprint/subject"
                if powershell
                else "PowerShell is unavailable; Authenticode cannot be checked"
            ),
        }
    return {
        "kind": "unsupported",
        "available": False,
        "pin_field": None,
        "detail": f"OS executable signature verification is unavailable on {sys.platform}",
    }


def windows_authenticode_verifier(
    executable: Path,
    manifest: Mapping[str, Any],
    *,
    runner: Callable[[list[str]], tuple[int | None, str]] = _run_signature_tool,
) -> tuple[bool, str]:
    """Windows Authenticode gate with a pinned signer identity.

    The verifier is deliberately strict: the file must report ``Valid`` *and*
    match a pinned signer thumbprint or subject.  Without a pin (manifest,
    ``ATLAS_CUA_HELPER_SIGNER_THUMBPRINT`` or ``_SUBJECT``) the helper is
    refused instead of treating "some valid publisher" as the vendor.
    """
    if not sys.platform.startswith("win"):
        return False, f"Authenticode verification is unavailable on {sys.platform}"
    powershell = shutil.which("powershell") or shutil.which("pwsh")
    if powershell is None:
        return False, "PowerShell is unavailable; refusing to launch an unverified Windows helper"
    escaped = str(executable).replace("'", "''")
    script = (
        "$ErrorActionPreference='Stop'; "
        f"$sig=Get-AuthenticodeSignature -LiteralPath '{escaped}'; "
        "$cert=$sig.SignerCertificate; "
        "[pscustomobject]@{Status=[string]$sig.Status; "
        "StatusMessage=[string]$sig.StatusMessage; "
        "Thumbprint=[string]$cert.Thumbprint; "
        "Subject=[string]$cert.Subject} | ConvertTo-Json -Compress"
    )
    code, output = runner([
        powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-Command", script,
    ])
    if code != 0:
        return False, f"Get-AuthenticodeSignature failed: {output.strip()[:300]}"
    payload: dict[str, Any] = {}
    start = output.find("{")
    if start >= 0:
        try:
            parsed = json.loads(output[start:])
            if isinstance(parsed, dict):
                payload = parsed
        except (json.JSONDecodeError, ValueError):
            payload = {}
    status = str(payload.get("Status") or "").strip()
    if status.lower() != "valid":
        message = str(payload.get("StatusMessage") or output or "invalid signature").strip()
        return False, f"Authenticode status is {status or 'unknown'}: {message[:300]}"
    thumbprint = str(payload.get("Thumbprint") or "").replace(" ", "").upper()
    subject = str(payload.get("Subject") or "").strip()
    pinned_thumbprint = str(
        manifest.get("authenticode_thumbprint")
        or manifest.get("signer_thumbprint")
        or os.environ.get("ATLAS_CUA_HELPER_SIGNER_THUMBPRINT")
        or ""
    ).replace(" ", "").upper()
    pinned_subject = str(
        manifest.get("authenticode_subject")
        or manifest.get("signer_subject")
        or os.environ.get("ATLAS_CUA_HELPER_SIGNER_SUBJECT")
        or ""
    ).strip()
    if not pinned_thumbprint and not pinned_subject:
        return False, (
            "No pinned Authenticode signer thumbprint/subject is configured for "
            "the Windows helper"
        )
    if pinned_thumbprint and thumbprint != pinned_thumbprint:
        return False, "Authenticode signer thumbprint does not match the pinned publisher"
    if pinned_subject and pinned_subject.casefold() not in subject.casefold():
        return False, "Authenticode signer subject does not match the pinned publisher"
    identity = pinned_thumbprint or pinned_subject
    return True, f"Authenticode verified (signer {identity[:48]})"


def default_platform_signature_verifier(
    executable: Path, manifest: Mapping[str, Any],
) -> tuple[bool, str]:
    """Verify the OS-level executable signature before every launch.

    macOS: ``codesign --verify --deep --strict`` plus a pinned
    ``TeamIdentifier`` and a Gatekeeper ``spctl --assess`` pass.  Windows:
    :func:`windows_authenticode_verifier` (``Get-AuthenticodeSignature`` plus a
    pinned signer thumbprint/subject).  A platform without an implemented
    verifier fails closed when platform signatures are required.  This is an
    injectable seam (``platform_verifier``) so tests and future signed releases
    share one contract.
    """
    if sys.platform == "darwin":
        if shutil.which("codesign") is None:
            return False, "codesign is unavailable; refusing to launch an unverified macOS helper"
        code, output = _run_signature_tool(
            ["codesign", "--verify", "--deep", "--strict", "--verbose=2", str(executable)]
        )
        if code != 0:
            return False, f"codesign verification failed: {output.strip()[:300]}"
        detail_code, details = _run_signature_tool(
            ["codesign", "-dv", "--verbose=4", str(executable)]
        )
        if detail_code != 0:
            return False, f"codesign identity could not be read: {details.strip()[:300]}"
        team_id = str(
            manifest.get("team_id")
            or os.environ.get("ATLAS_CUA_HELPER_TEAM_ID")
            or ""
        ).strip()
        if not team_id:
            return False, "No pinned TeamIdentifier is configured for the macOS helper"
        if f"TeamIdentifier={team_id}" not in details:
            return False, "codesign TeamIdentifier does not match the pinned team"
        if shutil.which("spctl") is not None:
            assess_code, assess_output = _run_signature_tool(
                ["spctl", "--assess", "--type", "execute", "--verbose=4", str(executable)]
            )
            if assess_code != 0 or "accepted" not in assess_output.lower():
                return False, f"Gatekeeper assessment rejected the helper: {assess_output.strip()[:300]}"
        return True, f"codesign+spctl verified (team {team_id})"
    if sys.platform.startswith("win"):
        return windows_authenticode_verifier(executable, manifest)
    return False, f"Platform executable signature verification is unavailable on {sys.platform}"


class HelperLifecycle:
    """Install, verify, start, monitor, stop and reap one helper family.

    ``root`` defaults to ``DATA_ROOT/cua/helper``.  ``archive_root`` optionally
    confines install inputs to a directory (the REST router passes
    ``DATA_ROOT``).  ``trusted_public_key`` / ``trusted_public_keys`` pin the
    release key(s); without a pinned key the manifest's own public key is used
    for local, self-signed development builds.  If neither is available the
    helper is reported as ``unverified`` and is never executed.

    The injectable seams are ``spawn`` (command, cwd, env) -> process handle,
    ``process_table`` () -> process entries, ``terminate_process`` (pid) and
    ``health_probe`` (process, spec) -> bool.  Production defaults use
    ``subprocess`` and ``psutil``; tests use fakes.
    """

    def __init__(
        self,
        root: str | os.PathLike[str] | None = None,
        *,
        data_root: str | os.PathLike[str] | None = None,
        helper_id: str = DEFAULT_HELPER_ID,
        trusted_public_key: str | None = None,
        trusted_public_keys: Mapping[str, str] | None = None,
        archive_root: str | os.PathLike[str] | None = None,
        spawn: Callable[..., ProcessHandle] | None = None,
        process_table: Callable[[], Iterable[Any]] | None = None,
        terminate_process: Callable[[int], Any] | None = None,
        health_probe: Callable[[ProcessHandle, Mapping[str, Any]], bool] | None = None,
        platform_verifier: Callable[[Path, Mapping[str, Any]], tuple[bool, str]] | None = None,
        require_platform_signature: bool | None = None,
        broker: HelperBroker | None = None,
        launcher_pid: int | None = None,
        startup_timeout: float = DEFAULT_STARTUP_TIMEOUT,
        stop_timeout: float = DEFAULT_STOP_TIMEOUT,
    ) -> None:
        if root is None:
            if data_root is not None:
                root = Path(data_root) / "cua" / "helper"
            else:
                from atlas.config import DATA_ROOT

                root = Path(DATA_ROOT) / "cua" / "helper"
        self._root = Path(root).expanduser()
        self._root.mkdir(parents=True, exist_ok=True)
        self._helper_id = helper_id
        self._archive_root = (
            Path(archive_root).expanduser() if archive_root is not None else None
        )
        self._spawn = spawn
        self._process_table = process_table
        self._terminate_process = terminate_process
        self._health_probe = health_probe
        self._platform_verifier = platform_verifier or default_platform_signature_verifier
        env_required = os.environ.get("ATLAS_CUA_REQUIRE_PLATFORM_SIGNATURE")
        if require_platform_signature is None:
            if env_required is not None:
                require_platform_signature = env_required.strip().lower() not in {"0", "false", "no"}
            else:
                # macOS ships the documented codesign/spctl gate.  Windows has a real
                # Authenticode verifier behind the same seam but stays opt-in until
                # a signed helper build with a pinned signer ships; setting
                # ATLAS_CUA_REQUIRE_PLATFORM_SIGNATURE=1 fails closed instead.
                require_platform_signature = sys.platform == "darwin"
        self._require_platform_signature = bool(require_platform_signature)
        self._platform_signature_ok: bool | None = None
        self._platform_signature_detail: str = ""
        self._startup_timeout = max(0.0, float(startup_timeout))
        self._stop_timeout = max(0.1, float(stop_timeout))
        self._lock = threading.RLock()
        self._process: ProcessHandle | None = None
        self._process_version: str | None = None
        self._started_at: str | None = None
        self._health_ok: bool | None = None
        self._last_failure: dict[str, Any] | None = None
        self._launcher_pid = int(launcher_pid) if launcher_pid is not None else os.getpid()
        self._broker = broker or HelperBroker(peer_uid=_current_uid())
        self._broker_token: BrokerToken | None = None
        self._launcher_identity: str | None = None
        self._process_token_injections: list[dict[str, Any]] = []
        self._trusted_keys: dict[str, str] = {}
        if trusted_public_key:
            self._trusted_keys["default"] = str(trusted_public_key)
        if trusted_public_keys:
            for key_id, material in trusted_public_keys.items():
                self._trusted_keys[str(key_id)] = str(material)

    # ------------------------------------------------------------------
    # Public surface
    # ------------------------------------------------------------------
    @property
    def root(self) -> Path:
        return self._root

    @property
    def helper_id(self) -> str:
        return self._helper_id

    @property
    def broker(self) -> HelperBroker:
        """The broker whose tokens this lifecycle mints and verifies."""
        return self._broker

    @property
    def launcher_pid(self) -> int:
        return self._launcher_pid

    @property
    def launcher_identity(self) -> str | None:
        return self._launcher_identity

    def _bundle_root(self, bundle_root: str | os.PathLike[str] | None = None) -> Path:
        if bundle_root is not None:
            return Path(bundle_root).expanduser()
        return Path(
            os.environ.get("ATLAS_CUA_HELPER_BUNDLE_DIR") or (self._root / "bundles")
        )

    def helper_build_status(
        self, bundle_root: str | os.PathLike[str] | None = None,
    ) -> dict[str, Any]:
        """Describe the bundled build inputs without installing anything.

        ``present`` means at least one ``*.zip`` with a readable manifest is
        available; ``signed`` means the manifest carries a detached signature.
        With no candidate the lifecycle state is ``build_missing`` -- the
        shipped product has no signed artifact yet, which is an external
        blocker rather than an install bug.
        """
        root = self._bundle_root(bundle_root)
        candidates = self._bundle_candidates(root)
        entries: list[dict[str, Any]] = []
        signed_any = False
        for archive, manifest_path in candidates:
            manifest: dict[str, Any] = {}
            if manifest_path is not None:
                try:
                    parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
                    if isinstance(parsed, dict):
                        manifest = parsed
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    manifest = {}
            signed = bool(manifest.get("signature")) and bool(
                manifest.get("public_key")
                or manifest.get("signature_key_id")
                or self._trusted_keys
            )
            signed_any = signed_any or signed
            entries.append({
                "archive": archive.name,
                "version": manifest.get("version"),
                "manifest": manifest_path.name if manifest_path is not None else None,
                "signed": signed,
            })
        blockers: list[str] = []
        if not entries:
            blockers.append("no_signed_helper_build")
        elif not signed_any:
            blockers.append("unsigned_helper_build")
        caps = platform_signature_capabilities()
        if self._require_platform_signature and not caps.get("available"):
            blockers.append("platform_signature_verifier_unavailable")
        return {
            "bundle_dir": str(root),
            "present": bool(entries),
            "candidates": entries,
            "signed": signed_any,
            "blockers": blockers,
        }

    def _platform_signature_status(self) -> dict[str, Any]:
        caps = platform_signature_capabilities()
        checked = self._platform_signature_ok is not None or bool(
            self._platform_signature_detail
        )
        state = (
            "verified" if self._platform_signature_ok is True
            else "failed" if checked
            else "not_checked"
        )
        return {
            "required": self._require_platform_signature,
            "verified": self._platform_signature_ok,
            "detail": self._platform_signature_detail,
            "kind": caps.get("kind"),
            "available": bool(caps.get("available")),
            "pin_field": caps.get("pin_field"),
            "state": state,
        }

    def status(self) -> dict[str, Any]:
        """Return the full lifecycle state; never launches or kills anything."""
        with self._lock:
            pointer = self._read_pointer()
            versions = self._installed_versions()
            build = self.helper_build_status()
            base: dict[str, Any] = {
                "ok": False,
                "helper_id": self._helper_id,
                "installed": False,
                "current": None,
                "version": None,
                "healthy": False,
                "running": False,
                "pid": None,
                "failure_kind": HELPER_NOT_INSTALLED,
                "detail": "No CUA helper is installed",
                "signature_state": HELPER_UNVERIFIED,
                "signature_key_source": None,
                "verified": False,
                "started": False,
                "executable": None,
                "lifecycle_state": (
                    "build_available" if build.get("present") else "build_missing"
                ),
                "state_reason": (
                    "A bundled helper archive exists but is not installed"
                    if build.get("present")
                    else "No CUA helper build is bundled or installed"
                ),
                "allowed_actions": (
                    ["install_bundle"] if build.get("present") else ["provide_signed_build"]
                ),
                "external_blockers": list(build.get("blockers") or []),
                "build": build,
                "platform_signature": self._platform_signature_status(),
                "installed_versions": versions,
                "root": str(self._root),
                "broker": {
                    **self._broker.status(),
                    "token_outstanding": self._broker_token is not None,
                    "launcher_identity": self._launcher_identity,
                    "process_tokens_issued": len(self._process_token_injections),
                },
            }
            if pointer is None:
                return base

            version = str(pointer.get("version") or "")
            manifest = pointer.get("manifest")
            if not isinstance(manifest, Mapping):
                manifest = {}
            signature_state = str(
                pointer.get("signature_state")
                or manifest.get("signature_state")
                or HELPER_UNVERIFIED
            )
            version_dir = self._root / version if _valid_version(version) else None
            executable = self._executable_path(manifest, version_dir)
            tracked_alive = self._tracked_alive()
            running = tracked_alive and self._process_version == version
            pid = getattr(self._process, "pid", None) if running else None

            base.update(
                {
                    "installed": True,
                    "current": version,
                    "version": version,
                    "signature_state": signature_state,
                    "signature_key_source": pointer.get("signature_key_source"),
                    "verified": signature_state == "verified",
                    "running": running,
                    "pid": pid,
                    "executable": str(executable) if executable is not None else None,
                }
            )

            failure_kind: str | None = None
            detail = ""
            if version_dir is None or not version_dir.is_dir():
                failure_kind = HELPER_INSTALLATION_CORRUPT
                detail = "The current helper version directory is missing"
            elif signature_state != "verified":
                failure_kind = HELPER_UNVERIFIED
                detail = (
                    "The helper has no verified signature; it is installed but "
                    "will not be executed"
                )
            elif executable is None or not executable.is_file():
                failure_kind = HELPER_EXECUTABLE_MISSING
                detail = "The helper executable declared by the manifest is missing"
            elif not running:
                if self._last_failure and self._last_failure.get("version") == version:
                    failure_kind = str(self._last_failure.get("failure_kind") or HELPER_NOT_STARTED)
                    detail = str(self._last_failure.get("detail") or "")
                else:
                    failure_kind = HELPER_NOT_STARTED
                    detail = "The helper is installed but not running"
            else:
                spec = manifest.get("health")
                if not isinstance(spec, Mapping):
                    spec = {}
                healthy = self._health_ok
                if healthy is None:
                    # The last ensure() outcome is authoritative; probes like
                    # stdio consume a single response and must not be re-run on
                    # every status read.  Without a recorded outcome, probe a
                    # fresh process once.
                    healthy = self._probe(self._process, spec)
                if healthy:
                    failure_kind = None
                    detail = ""
                    base["ok"] = True
                    base["healthy"] = True
                else:
                    failure_kind = HELPER_HEALTH_FAILED
                    detail = "The helper process is alive but failed its health check"

            base["failure_kind"] = failure_kind
            base["detail"] = detail

            # Explicit lifecycle state machine: every terminal/degraded state is
            # named and only lists transitions the current evidence permits.
            if failure_kind == HELPER_INSTALLATION_CORRUPT:
                lifecycle_state = "installation_corrupt"
            elif failure_kind == HELPER_UNVERIFIED:
                lifecycle_state = "installed_unverified"
            elif failure_kind == HELPER_EXECUTABLE_MISSING:
                lifecycle_state = "installation_corrupt"
            elif failure_kind == HELPER_SIGNATURE_INVALID:
                lifecycle_state = "signature_gate_failed"
            elif not running:
                lifecycle_state = "installed_verified_stopped"
            elif base.get("healthy"):
                lifecycle_state = "running_healthy"
            else:
                lifecycle_state = "running_unhealthy"
            allowed: list[str] = []
            if lifecycle_state == "installed_unverified":
                allowed = ["install_signed_build", "rollback"]
            elif lifecycle_state in {"installation_corrupt", "signature_gate_failed"}:
                allowed = ["install_bundle", "rollback"]
            elif lifecycle_state == "installed_verified_stopped":
                allowed = ["ensure", "rollback"]
            elif lifecycle_state == "running_unhealthy":
                allowed = ["ensure", "stop", "rollback"]
            elif lifecycle_state == "running_healthy":
                allowed = ["stop", "rollback"]
            blockers = list(build.get("blockers") or [])
            if lifecycle_state == "installed_unverified":
                blockers.append("helper_signature_unverified")
            if lifecycle_state == "signature_gate_failed":
                blockers.append("platform_signature_gate_failed")
            base["lifecycle_state"] = lifecycle_state
            base["state_reason"] = detail or lifecycle_state
            base["allowed_actions"] = allowed
            base["external_blockers"] = sorted(set(blockers))
            return base

    def install(
        self,
        archive_path: str | os.PathLike[str],
        *,
        manifest: HelperManifest | Mapping[str, Any] | str | os.PathLike[str] | None = None,
        manifest_path: str | os.PathLike[str] | None = None,
        expected_sha256: str | None = None,
        require_verified: bool = False,
    ) -> dict[str, Any]:
        """Validate, extract and activate one helper archive.

        Fails closed on path traversal, oversize archives, missing/mismatched
        SHA-256 and invalid signatures.  An archive with **no** verification key
        is installed but marked ``unverified``: it cannot be executed by
        :meth:`ensure`.
        """
        with self._lock:
            archive = self._resolve_archive_input(Path(archive_path))
            if not archive.is_file():
                raise HelperLifecycleError(
                    HELPER_ARCHIVE_INVALID, f"Helper archive does not exist: {archive}",
                    details={"archive": str(archive)},
                )

            try:
                archive_file = zipfile.ZipFile(archive)
            except (OSError, zipfile.BadZipFile) as exc:
                raise HelperLifecycleError(
                    HELPER_ARCHIVE_INVALID, f"Helper archive is not a valid zip: {exc}",
                    details={"archive": str(archive)},
                ) from exc

            staging: Path | None = None
            backup: Path | None = None
            version_dir: Path | None = None
            try:
                with archive_file:
                    resolved_manifest = self._coerce_manifest(
                        manifest, manifest_path, archive, archive_file,
                    )
                    self._validate_manifest(resolved_manifest)
                    if resolved_manifest.helper_id != self._helper_id:
                        raise HelperLifecycleError(
                            HELPER_MANIFEST_INVALID,
                            "Helper manifest belongs to a different helper id",
                            details={
                                "manifest_helper_id": resolved_manifest.helper_id,
                                "helper_id": self._helper_id,
                            },
                        )
                    size = archive.stat().st_size
                    if size <= 0 or size > resolved_manifest.max_archive_bytes:
                        raise HelperLifecycleError(
                            HELPER_ARCHIVE_TOO_LARGE,
                            "Helper archive is empty or exceeds the size limit",
                            details={
                                "archive": str(archive),
                                "size": size,
                                "max_archive_bytes": resolved_manifest.max_archive_bytes,
                            },
                        )

                    digest = _sha256_file(archive)
                    raw_expected = expected_sha256 or resolved_manifest.archive_sha256
                    expected = _normalize_digest(raw_expected)
                    if expected is None:
                        if raw_expected:
                            raise HelperLifecycleError(
                                HELPER_HASH_MISMATCH,
                                "The expected helper SHA-256 is not a valid SHA-256 digest",
                                details={"expected": str(raw_expected)},
                            )
                        raise HelperLifecycleError(
                            HELPER_HASH_MISSING,
                            "No expected SHA-256 was supplied by the manifest",
                            details={"archive_sha256": digest},
                        )
                    if digest != expected:
                        raise HelperLifecycleError(
                            HELPER_HASH_MISMATCH,
                            "Helper archive SHA-256 does not match the manifest",
                            details={"expected": expected, "actual": digest},
                        )

                    signature_state, key_source = self._verify_archive_signature(
                        resolved_manifest, archive,
                    )
                    if require_verified and signature_state != "verified":
                        raise HelperLifecycleError(
                            HELPER_UNVERIFIED,
                            "Helper archive has no verified signature and verification "
                            "was required",
                            details={"signature_state": signature_state},
                        )

                    infos = self._validated_members(archive_file, resolved_manifest)
                    staging = Path(
                        tempfile.mkdtemp(prefix=".staging-", dir=str(self._root))
                    )
                    self._extract_members(archive_file, infos, staging, resolved_manifest)
                    executable = self._require_executable(
                        staging, resolved_manifest, final=False,
                    )
                    executable_digest = _sha256_file(executable)
                    expected_exe = _normalize_digest(resolved_manifest.executable_sha256)
                    if expected_exe is not None and executable_digest != expected_exe:
                        raise HelperLifecycleError(
                            HELPER_HASH_MISMATCH,
                            "Helper executable SHA-256 does not match the manifest",
                            details={
                                "expected": expected_exe,
                                "actual": executable_digest,
                            },
                        )

                    stored = resolved_manifest.to_dict()
                    stored.update(
                        {
                            "schema_version": 1,
                            "helper_id": self._helper_id,
                            "archive_sha256": digest,
                            "executable_sha256": executable_digest,
                            "signature_state": signature_state,
                            "signature_key_source": key_source,
                            "installed_at": _now(),
                            "manifest_source": (
                                "manifest" if resolved_manifest.raw else "constructor"
                            ),
                        }
                    )
                    atomic_write_text(
                        staging / STORED_MANIFEST_NAME,
                        json.dumps(stored, ensure_ascii=False, indent=2) + "\n",
                        create_parents=True,
                    )

                    previous = self._read_pointer()
                    previous_version = (
                        str(previous.get("version")) if previous else None
                    )
                    history = self._history_for_install(
                        previous, resolved_manifest.version,
                    )

                    version_dir = self._root / resolved_manifest.version
                    if self._tracked_alive():
                        # Version isolation: an upgrade must not leave the old
                        # version running behind the new pointer.
                        self._stop_tracked("install_replaces_version")
                    if version_dir.exists():
                        backup = self._root / f".old-{resolved_manifest.version}-{uuid.uuid4().hex}"
                        atomic_replace(version_dir, backup)
                    try:
                        atomic_replace(staging, version_dir)
                        staging = None
                    except OSError:
                        if backup is not None:
                            atomic_replace(backup, version_dir)
                            backup = None
                        raise
                    pointer = {
                        "schema_version": 1,
                        "helper_id": self._helper_id,
                        "version": resolved_manifest.version,
                        "manifest": stored,
                        "signature_state": signature_state,
                        "signature_key_source": key_source,
                        "history": history,
                        "installed_at": stored["installed_at"],
                        "activated_at": _now(),
                    }
                    try:
                        self._write_pointer(pointer)
                    except OSError:
                        # The version directory is not current until the pointer
                        # commits; undo the activation so the previous pointer
                        # never references missing or replaced files.
                        failed = self._root / (
                            f".failed-{resolved_manifest.version}-{uuid.uuid4().hex}"
                        )
                        try:
                            atomic_replace(version_dir, failed)
                            if backup is not None:
                                atomic_replace(backup, version_dir)
                                backup = None
                            shutil.rmtree(failed, ignore_errors=True)
                        except OSError:
                            pass
                        raise
                    if backup is not None:
                        shutil.rmtree(backup, ignore_errors=True)
                        backup = None
                    self._last_failure = None
            except HelperLifecycleError:
                raise
            except zipfile.LargeZipFile as exc:
                raise HelperLifecycleError(
                    HELPER_ARCHIVE_TOO_LARGE,
                    f"Helper archive requires ZIP64 support: {exc}",
                    details={"archive": str(archive)},
                ) from exc
            except zipfile.BadZipFile as exc:
                raise HelperLifecycleError(
                    HELPER_ARCHIVE_INVALID,
                    f"Helper archive is corrupt: {exc}",
                    details={"archive": str(archive)},
                ) from exc
            except (OSError, ValueError, TypeError) as exc:
                raise HelperLifecycleError(
                    HELPER_INSTALL_FAILED, f"Helper installation failed: {exc}",
                    details={"archive": str(archive)},
                ) from exc
            finally:
                if staging is not None:
                    shutil.rmtree(staging, ignore_errors=True)

            result = self.status()
            result.update(
                {
                    "ok": True,
                    "activated": True,
                    "previous_version": previous_version,
                    "signature_state": signature_state,
                    "signature_key_source": key_source,
                    "warnings": (
                        []
                        if signature_state == "verified"
                        else [
                            "The helper is unverified and will not be executed by "
                            "ensure() until a trusted signing key is configured."
                        ]
                    ),
                }
            )
            return result

    def ensure(self) -> dict[str, Any]:
        """Start the current helper if verified, then run its health probe.

        Returns a status dictionary.  Failures are explicit and never leave a
        half-started process behind.  An unsigned/unverified helper is refused
        before any process is spawned.
        """
        with self._lock:
            pointer = self._read_pointer()
            if pointer is None:
                return self._record_failure(HELPER_NOT_INSTALLED, "No CUA helper is installed")
            version = str(pointer.get("version") or "")
            if not _valid_version(version):
                return self._record_failure(
                    HELPER_INSTALLATION_CORRUPT, "The helper version pointer is invalid",
                )
            version_dir = self._root / version
            if not version_dir.is_dir():
                return self._record_failure(
                    HELPER_INSTALLATION_CORRUPT,
                    "The current helper version directory is missing",
                )
            stored = self._read_stored_manifest(version) or dict(pointer.get("manifest") or {})
            signature_state = str(
                stored.get("signature_state")
                or pointer.get("signature_state")
                or HELPER_UNVERIFIED
            )
            if signature_state != "verified":
                return self._record_failure(
                    HELPER_UNVERIFIED,
                    "The helper has no verified signature; refusing to execute it",
                )
            executable = self._executable_path(stored, version_dir)
            if executable is None or not executable.is_file():
                return self._record_failure(
                    HELPER_EXECUTABLE_MISSING,
                    "The helper executable declared by the manifest is missing",
                )

            expected_exe = _normalize_digest(
                str(stored.get("executable_sha256") or "") or None
            )
            actual_exe_digest = _sha256_file(executable)
            if expected_exe is not None and actual_exe_digest != expected_exe:
                return self._record_failure(
                    HELPER_HASH_MISMATCH,
                    "The installed helper executable failed its integrity check",
                    details={"expected": expected_exe, "actual": actual_exe_digest},
                )

            # Re-verify the OS executable identity immediately before every
            # launch.  A valid archive hash proves the bytes came from the
            # signed release; codesign/spctl (or an injected verifier) proves
            # the binary itself still carries the vendor identity.
            platform_ok, platform_detail = self._verify_platform_signature(executable, stored)
            if self._require_platform_signature and not platform_ok:
                return self._record_failure(
                    HELPER_SIGNATURE_INVALID,
                    f"Platform signature verification failed: {platform_detail}",
                    details={"platform_signature": platform_detail},
                )

            health_spec = stored.get("health")
            if not isinstance(health_spec, Mapping):
                health_spec = {}
            mode = str(health_spec.get("mode") or "process").lower()
            if mode not in {"process", "http", "stdio"}:
                return self._record_failure(
                    HELPER_HEALTH_CONFIG_INVALID,
                    f"Unsupported helper health probe mode: {mode}",
                )
            if mode == "http" and not self._valid_http_health(health_spec):
                return self._record_failure(
                    HELPER_HEALTH_CONFIG_INVALID,
                    "The HTTP health probe must target a loopback http(s) URL",
                )

            stuck = self._reap_other_versions(version, version_dir)
            if stuck:
                return self._record_failure(
                    HELPER_VERSION_CONFLICT,
                    "Another marked helper version is still running; refusing to "
                    "start a second helper",
                    details={"processes": stuck},
                )

            if self._tracked_alive():
                same_version = self._process_version == version
                if same_version and self._probe(self._process, health_spec):
                    self._health_ok = True
                    self._last_failure = None
                    identity = (
                        f"{self._helper_id}@{version}:sha256:{actual_exe_digest}"
                    )
                    try:
                        self._broker_token = self._broker.mint(
                            helper_id=self._helper_id,
                            launcher_pid=self._launcher_pid,
                            launcher_identity=identity,
                            scope="helper",
                        )
                    except CuaError as exc:
                        return self._record_failure(
                            HELPER_BROKER_FAILED,
                            f"The helper broker token could not be minted: {exc.message}",
                            details=exc.details,
                        )
                    self._launcher_identity = identity
                    result = self.status()
                    result["started"] = False
                    return result
                self._stop_tracked("stale_version_or_unhealthy")

            launcher_identity = (
                f"{self._helper_id}@{version}:sha256:{actual_exe_digest}"
            )
            try:
                broker_token = self._broker.mint(
                    helper_id=self._helper_id,
                    launcher_pid=self._launcher_pid,
                    launcher_identity=launcher_identity,
                    scope="helper",
                )
            except CuaError as exc:
                self._broker_token = None
                self._launcher_identity = None
                return self._record_failure(
                    HELPER_BROKER_FAILED,
                    f"The helper broker token could not be minted: {exc.message}",
                    details=exc.details,
                )

            command = self._build_command(executable, version, version_dir, stored)
            environment = dict(os.environ)
            environment.update(
                {
                    ENV_HELPER_ID: self._helper_id,
                    ENV_HELPER_VERSION: version,
                    ENV_HELPER_ROOT: str(version_dir),
                    ENV_BROKER_TOKEN: broker_token.token,
                    ENV_BROKER_LAUNCHER_PID: str(self._launcher_pid),
                    ENV_BROKER_LAUNCHER_IDENTITY: launcher_identity,
                }
            )
            try:
                process = self._spawn_impl(
                    command,
                    version_dir,
                    environment,
                    capture_stdio=mode == "stdio",
                )
            except (OSError, ValueError) as exc:
                self._broker_token = None
                self._launcher_identity = None
                return self._record_failure(
                    HELPER_START_FAILED, f"Helper process failed to start: {exc}",
                )
            except Exception as exc:  # noqa: BLE001 - injected spawn must fail closed
                self._broker_token = None
                self._launcher_identity = None
                return self._record_failure(
                    HELPER_START_FAILED, f"Helper process failed to start: {exc}",
                )

            self._process = process
            self._process_version = version
            self._started_at = _now()
            self._broker_token = broker_token
            self._launcher_identity = launcher_identity
            self._health_ok = None
            healthy, failure_kind, detail = self._await_health(process, health_spec)
            if not healthy:
                self._stop_tracked("health_check_failed")
                self._health_ok = False
                return self._record_failure(failure_kind, detail)

            self._health_ok = True
            self._last_failure = None
            result = self.status()
            result["started"] = True
            return result

    def _bundle_candidates(self, root: Path) -> list[tuple[Path, Path | None]]:
        """Newest bundled helper archives, optionally with ``<zip>.manifest.json``."""
        try:
            archives = sorted(
                (path for path in root.glob("*.zip") if path.is_file()),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            return []
        candidates: list[tuple[Path, Path | None]] = []
        for archive in archives:
            manifest = archive.with_name(f"{archive.name}.manifest.json")
            candidates.append((archive, manifest if manifest.is_file() else None))
        return candidates

    def auto_ensure(self, *, bundle_root: str | os.PathLike[str] | None = None) -> dict[str, Any]:
        """First-use lifecycle: start an installed helper or install a bundled one.

        This is the "automatic start" seam the REST status/ensure path can call on
        first use. It never downloads anything: a bundle must already be present
        under ``bundle_root`` (default ``<root>/bundles`` or
        ``ATLAS_CUA_HELPER_BUNDLE_DIR``). Unsigned bundles are installed only when
        no trusted key is pinned, and ``ensure()`` refuses to execute them.
        """
        status = self.status()
        if status.get("running"):
            return {**status, "auto_started": False, "source": "running"}
        if status.get("installed"):
            if not status.get("verified"):
                return {**status, "auto_started": False, "source": "installed_unverified"}
            result = self.ensure()
            return {**result, "auto_started": bool(result.get("healthy")), "source": "installed"}
        root = self._bundle_root(bundle_root)
        candidates = self._bundle_candidates(root)
        if not candidates:
            build = self.helper_build_status(root)
            return {
                **status,
                "auto_started": False,
                "source": "no_bundle",
                "lifecycle_state": "build_missing",
                "state_reason": (
                    "No CUA helper is installed and no bundled helper archive was "
                    f"found under {root}"
                ),
                "allowed_actions": ["provide_signed_build"],
                "external_blockers": list(build.get("blockers") or []),
                "build": build,
                "detail": (
                    "No CUA helper is installed and no bundled helper archive was "
                    f"found under {root}"
                ),
            }
        archive, manifest = candidates[0]
        try:
            self.install(
                archive,
                manifest_path=manifest,
                require_verified=bool(self._trusted_keys),
            )
        except HelperLifecycleError as exc:
            return {
                **status,
                "auto_started": False,
                "source": "bundle_invalid",
                "lifecycle_state": "build_invalid",
                "state_reason": exc.message,
                "allowed_actions": ["provide_signed_build"],
                "failure_kind": exc.failure_kind,
                "detail": exc.message,
                "details": exc.details,
            }
        result = self.ensure()
        return {**result, "auto_started": bool(result.get("healthy")), "source": "bundle"}

    def trusted_process_env(self, role: str) -> dict[str, str]:
        """Mint a broker token environment for one trusted local process role.

        Only ``node_repl`` and ``agent`` are accepted.  The helper must be
        installed, signature-verified, running and healthy, and the token is
        bound to the verified launcher pid/identity.  Missing evidence fails
        closed with ``CUA_BROKER_UNAVAILABLE`` instead of returning a partial
        environment; callers that spawn optional processes may catch it and
        continue without Computer Use.
        """
        from .process_tokens import normalize_trusted_role

        trusted = normalize_trusted_role(role)
        with self._lock:
            status = self.status()
            if not (
                status.get("installed")
                and status.get("verified")
                and status.get("running")
                and status.get("healthy")
            ):
                raise CuaError(
                    CUA_BROKER_UNAVAILABLE,
                    "A verified, running and healthy CUA helper is required before "
                    "a trusted process can receive a broker token.",
                    details={
                        "role": trusted,
                        "lifecycle_state": status.get("lifecycle_state"),
                        "failure_kind": status.get("failure_kind"),
                    },
                )
            identity = str(self._launcher_identity or "").strip()
            if not identity:
                raise CuaError(
                    CUA_BROKER_UNAUTHORIZED,
                    "The helper launcher identity is unavailable; refusing token injection.",
                    details={"role": trusted},
                )
            token = self._broker.mint(
                helper_id=self._helper_id,
                launcher_pid=self._launcher_pid,
                launcher_identity=identity,
                scope="helper",
            )
            self._process_token_injections.append({
                "role": trusted,
                "nonce": token.nonce,
                "issued_at": token.issued_at,
                "expires_at": token.expires_at,
            })
            del self._process_token_injections[:-100]
            return {
                ENV_HELPER_ID: self._helper_id,
                ENV_BROKER_TOKEN: token.token,
                ENV_BROKER_LAUNCHER_PID: str(self._launcher_pid),
                ENV_BROKER_LAUNCHER_IDENTITY: identity,
            }

    def verify_helper_peer(
        self,
        token: str,
        peer: BrokerPeer | Mapping[str, Any] | None,
        *,
        consume: bool = True,
    ) -> BrokerToken:
        """Verify a helper's broker token against the live, verified launcher.

        Only the token minted for the currently healthy helper instance is
        accepted; a token from a previous version, a stopped helper, or a
        different launcher fails closed.  ``peer`` must contain the transport
        evidence described by :class:`atlas.cua.broker.BrokerPeer`; a missing
        peer is refused.
        """
        if self._broker_token is None or self._launcher_identity is None:
            raise CuaError(
                CUA_BROKER_UNAUTHORIZED,
                "No helper broker token is outstanding; start a verified helper first.",
            )
        if not self._tracked_alive() or self._health_ok is not True:
            raise CuaError(
                CUA_BROKER_UNAUTHORIZED,
                "The helper is not running and healthy; broker routing is refused.",
            )
        if str(token or "") != self._broker_token.token:
            raise CuaError(
                CUA_BROKER_UNAUTHORIZED,
                "The presented token does not belong to this helper instance.",
            )
        token_info = self._broker.verify(
            token,
            helper_id=self._helper_id,
            peer=peer,
            scope="helper",
            consume=consume,
        )
        if token_info.launcher_identity != self._launcher_identity:
            raise CuaError(
                CUA_BROKER_UNAUTHORIZED,
                "The token launcher identity does not match the verified helper.",
            )
        return token_info

    def stop(
        self,
        *,
        reason: str = "stop",
        process_table: Callable[[], Iterable[Any]] | None = None,
    ) -> dict[str, Any]:
        """Stop the tracked process and any process carrying this helper marker."""
        del reason  # retained for callers that want an audit label; not used here
        with self._lock:
            stopped: list[int] = []
            tracked_pid = getattr(self._process, "pid", None) if self._tracked_alive() else None
            if tracked_pid is not None and self._stop_tracked("stop"):
                stopped.append(int(tracked_pid))
            table = process_table or self._process_table
            for entry in self._iter_processes(table):
                marker = self._marker_for(entry)
                if marker is None:
                    continue
                pid = self._entry_pid(entry)
                if pid is None or pid == tracked_pid:
                    continue
                if pid in {os.getpid(), 0, 1}:
                    continue
                if self._terminate_external(pid):
                    stopped.append(pid)
            self._health_ok = None
            self._last_failure = None
            result = self.status()
            result["stopped"] = bool(stopped)
            result["stopped_pids"] = sorted(set(stopped))
            return result

    def rollback(self, version: str | None = None) -> dict[str, Any]:
        """Re-activate the previous version (or an explicit installed version)."""
        with self._lock:
            pointer = self._read_pointer()
            if pointer is None:
                raise HelperLifecycleError(
                    HELPER_NOT_INSTALLED, "No CUA helper is installed",
                )
            current = str(pointer.get("version") or "")
            history = [
                str(item) for item in pointer.get("history", [])
                if _valid_version(str(item))
            ]
            target = version or (history[-1] if history else None)
            if not target or not _valid_version(target):
                raise HelperLifecycleError(
                    HELPER_NO_PREVIOUS_VERSION,
                    "There is no previous helper version to roll back to",
                )
            target_dir = self._root / target
            stored = self._read_stored_manifest(target)
            if not target_dir.is_dir() or stored is None:
                raise HelperLifecycleError(
                    HELPER_NO_PREVIOUS_VERSION,
                    f"Helper version {target} is not installed",
                    details={"version": target},
                )
            if target == current:
                raise HelperLifecycleError(
                    HELPER_NO_PREVIOUS_VERSION,
                    f"Helper version {target} is already current",
                    details={"version": target},
                )

            new_history = [item for item in history if item != target]
            if (
                current
                and current != target
                and (self._root / current).is_dir()
                and current not in new_history
            ):
                new_history.append(current)
            signature_state = str(
                stored.get("signature_state") or pointer.get("signature_state") or HELPER_UNVERIFIED
            )
            new_pointer = {
                "schema_version": 1,
                "helper_id": self._helper_id,
                "version": target,
                "manifest": stored,
                "signature_state": signature_state,
                "signature_key_source": stored.get("signature_key_source"),
                "history": new_history,
                "installed_at": stored.get("installed_at") or _now(),
                "activated_at": _now(),
                "rolled_back_from": current,
            }
            self._write_pointer(new_pointer)
            if self._tracked_alive() and self._process_version != target:
                self._stop_tracked("rollback")
            self._last_failure = None
            result = self.status()
            result.update(
                {
                    "ok": True,
                    "rolled_back": True,
                    "previous_version": current,
                    "version": target,
                }
            )
            return result

    def orphan_reaper(
        self,
        *,
        process_table: Callable[[], Iterable[Any]] | None = None,
        terminate_process: Callable[[int], Any] | None = None,
        reap_directories: bool = True,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Remove stale marked processes and helper-owned orphan directories.

        Only processes whose command line contains
        ``--atlas-cua-helper-id=<this helper>`` are considered.  Versions listed
        in the current pointer's ``history`` are retained for
        :meth:`rollback`; staging/backup leftovers and unknown version
        directories are removed unless a surviving process still uses them.
        """
        with self._lock:
            pointer = self._read_pointer()
            current = str(pointer.get("version") or "") if pointer else ""
            history = {
                str(item) for item in (pointer or {}).get("history", [])
                if _valid_version(str(item))
            }
            retained = ({current} if current else set()) | history
            killer = terminate_process or self._terminate_process
            table = process_table or self._process_table

            killed: list[int] = []
            kept: list[int] = []
            errors: list[dict[str, Any]] = []
            stuck_versions: set[str] = set()

            if self._tracked_alive() and self._process_version != current:
                pid = getattr(self._process, "pid", None)
                if dry_run:
                    if pid is not None:
                        kept.append(int(pid))
                elif self._stop_tracked("orphan_reaper"):
                    if pid is not None:
                        killed.append(int(pid))

            for entry in self._iter_processes(table):
                marker = self._marker_for(entry)
                if marker is None:
                    continue
                pid = self._entry_pid(entry)
                if pid is None:
                    continue
                if pid in {os.getpid(), 0, 1}:
                    kept.append(pid)
                    continue
                if self._tracked_alive() and pid == getattr(self._process, "pid", None):
                    kept.append(pid)
                    continue
                version = marker.get("version") or ""
                exe_path = str(entry.get("exe") or "")
                cwd_path = str(entry.get("cwd") or "")
                in_current = bool(current) and (
                    (exe_path and _path_text_within(exe_path, self._root / current))
                    or (cwd_path and _path_text_within(cwd_path, self._root / current))
                )
                has_path = bool(exe_path or cwd_path)
                is_current = bool(current) and version == current and (
                    in_current or not has_path
                )
                if is_current:
                    kept.append(pid)
                    continue
                if dry_run:
                    kept.append(pid)
                    continue
                if self._terminate_external(pid, killer):
                    killed.append(pid)
                else:
                    kept.append(pid)
                    if version:
                        stuck_versions.add(version)
                    errors.append(
                        {
                            "failure_kind": "terminate_failed",
                            "pid": pid,
                            "version": version,
                        }
                    )

            removed_dirs: list[str] = []
            skipped_dirs: list[str] = []
            if reap_directories:
                for child in sorted(self._root.iterdir(), key=lambda item: item.name):
                    if child.name == POINTER_NAME or not child.is_dir():
                        continue
                    if child.name in retained:
                        continue
                    if not (
                        _VERSION_RE.match(child.name)
                        or child.name.startswith(".staging-")
                        or child.name.startswith(".old-")
                        or child.name.startswith(".tmp-")
                    ):
                        continue
                    if child.name in stuck_versions:
                        skipped_dirs.append(child.name)
                        continue
                    if dry_run:
                        skipped_dirs.append(child.name)
                        continue
                    try:
                        shutil.rmtree(child)
                        removed_dirs.append(child.name)
                    except OSError as exc:
                        errors.append(
                            {
                                "failure_kind": "directory_removal_failed",
                                "directory": child.name,
                                "error": str(exc),
                            }
                        )
                        skipped_dirs.append(child.name)

            return {
                "ok": not errors,
                "helper_id": self._helper_id,
                "current": current or None,
                "killed": sorted(set(killed)),
                "kept": sorted(set(kept)),
                "removed_dirs": removed_dirs,
                "skipped_dirs": skipped_dirs,
                "errors": errors,
                "dry_run": dry_run,
            }

    # ------------------------------------------------------------------
    # Manifest / archive handling
    # ------------------------------------------------------------------
    def _resolve_archive_input(self, archive: Path) -> Path:
        resolved = archive.expanduser()
        if not resolved.is_absolute():
            resolved = self._root / resolved
        resolved = resolved.resolve()
        if self._archive_root is not None:
            root = self._archive_root.resolve()
            if not resolved.is_relative_to(root):
                raise HelperLifecycleError(
                    HELPER_OUTSIDE_ALLOWED_ROOT,
                    "Helper archive must be inside the allowed data root",
                    details={"archive": str(resolved), "allowed_root": str(root)},
                )
        return resolved

    def _coerce_manifest(
        self,
        manifest: HelperManifest | Mapping[str, Any] | str | os.PathLike[str] | None,
        manifest_path: str | os.PathLike[str] | None,
        archive: Path,
        archive_file: zipfile.ZipFile,
    ) -> HelperManifest:
        if isinstance(manifest, HelperManifest):
            return manifest
        if isinstance(manifest, Mapping):
            return HelperManifest.from_mapping(manifest)
        if manifest is not None:
            path = self._check_manifest_path(Path(manifest).expanduser())
            return HelperManifest.from_path(path)
        if manifest_path is not None:
            path = self._check_manifest_path(Path(manifest_path).expanduser())
            return HelperManifest.from_path(path)

        for candidate in (
            archive.with_name(archive.name + ".manifest.json"),
            archive.with_name(archive.name + ".json"),
            archive.with_suffix(".manifest.json"),
            archive.parent / "helper-manifest.json",
        ):
            if candidate.is_file():
                path = self._check_manifest_path(candidate)
                return HelperManifest.from_path(path)

        for name in EMBEDDED_MANIFEST_NAMES:
            try:
                info = archive_file.getinfo(name)
            except KeyError:
                continue
            self._check_manifest_path(archive.parent / name, must_exist=False)
            if info.file_size <= 0 or info.file_size > _MAX_MANIFEST_BYTES:
                raise HelperLifecycleError(
                    HELPER_MANIFEST_INVALID,
                    "Embedded helper manifest has an invalid size",
                    details={"member": name, "size": info.file_size},
                )
            try:
                data = json.loads(archive_file.read(info).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise HelperLifecycleError(
                    HELPER_MANIFEST_INVALID,
                    f"Embedded helper manifest is not valid JSON: {exc}",
                    details={"member": name},
                ) from exc
            return HelperManifest.from_mapping(data)

        raise HelperLifecycleError(
            HELPER_MANIFEST_INVALID,
            "No helper manifest was supplied or found next to the archive",
            details={"archive": str(archive)},
        )

    def _check_manifest_path(self, path: Path, *, must_exist: bool = True) -> Path:
        resolved = path.expanduser()
        if not resolved.is_absolute():
            resolved = self._root / resolved
        resolved = resolved.resolve()
        if self._archive_root is not None:
            root = self._archive_root.resolve()
            if not resolved.is_relative_to(root):
                raise HelperLifecycleError(
                    HELPER_OUTSIDE_ALLOWED_ROOT,
                    "Helper manifest must be inside the allowed data root",
                    details={"manifest": str(resolved), "allowed_root": str(root)},
                )
        if must_exist and not resolved.is_file():
            raise HelperLifecycleError(
                HELPER_MANIFEST_INVALID,
                f"Helper manifest does not exist: {resolved}",
                details={"manifest": str(resolved)},
            )
        return resolved

    def _validate_manifest(self, manifest: HelperManifest) -> None:
        if not _valid_version(manifest.version):
            raise HelperLifecycleError(
                HELPER_INVALID_VERSION,
                f"Invalid helper version: {manifest.version!r}",
                details={"version": manifest.version},
            )
        if not _HELPER_ID_RE.match(manifest.helper_id):
            raise HelperLifecycleError(
                HELPER_MANIFEST_INVALID,
                f"Invalid helper id: {manifest.helper_id!r}",
                details={"helper_id": manifest.helper_id},
            )
        try:
            _safe_relative_path(manifest.executable)
        except HelperLifecycleError as exc:
            raise HelperLifecycleError(
                HELPER_MANIFEST_INVALID,
                f"Invalid helper executable path: {manifest.executable!r}",
                details={"executable": manifest.executable},
            ) from exc
        if manifest.max_archive_bytes <= 0 or manifest.max_uncompressed_bytes <= 0:
            raise HelperLifecycleError(
                HELPER_MANIFEST_INVALID, "Helper archive size limits must be positive",
            )
        if manifest.max_entries <= 0:
            raise HelperLifecycleError(
                HELPER_MANIFEST_INVALID, "Helper archive entry limit must be positive",
            )
        if not isinstance(manifest.health, dict):
            raise HelperLifecycleError(
                HELPER_MANIFEST_INVALID, "Helper health probe configuration must be an object",
            )

    def _verify_archive_signature(
        self, manifest: HelperManifest, archive: Path,
    ) -> tuple[str, str | None]:
        keys: list[tuple[str, str]] = []
        if self._trusted_keys:
            keys = [
                (f"pinned:{key_id}", material)
                for key_id, material in self._trusted_keys.items()
            ]
        elif manifest.public_key:
            keys = [(manifest.signature_key_id or "manifest", manifest.public_key)]
        if not keys:
            return HELPER_UNVERIFIED, None
        if not manifest.signature:
            raise HelperLifecycleError(
                HELPER_SIGNATURE_INVALID,
                "A verification key is configured but the helper manifest has no signature",
            )
        try:
            archive_bytes = archive.read_bytes()
        except OSError as exc:
            raise HelperLifecycleError(
                HELPER_ARCHIVE_INVALID, f"Helper archive could not be read: {exc}",
            ) from exc

        failures: list[str] = []
        for key_source, material in keys:
            valid, reason = _verify_signature(
                material, manifest, archive_bytes,
            )
            if valid:
                if key_source.startswith("pinned:"):
                    return "verified", key_source
                return "verified", "manifest"
            failures.append(f"{key_source}: {reason}")
        raise HelperLifecycleError(
            HELPER_SIGNATURE_INVALID,
            "Helper archive signature did not verify",
            details={"failures": failures},
        )

    def _validated_members(
        self, archive_file: zipfile.ZipFile, manifest: HelperManifest,
    ) -> list[zipfile.ZipInfo]:
        infos = archive_file.infolist()
        if len(infos) > manifest.max_entries:
            raise HelperLifecycleError(
                HELPER_ARCHIVE_TOO_LARGE,
                "Helper archive contains too many entries",
                details={"entries": len(infos), "max_entries": manifest.max_entries},
            )
        seen: set[str] = set()
        total = 0
        for info in infos:
            normalized = _safe_member_name(info.filename)
            if normalized in seen:
                raise HelperLifecycleError(
                    HELPER_ARCHIVE_INVALID,
                    "Helper archive contains duplicate paths",
                    details={"member": normalized},
                )
            seen.add(normalized)
            if info.flag_bits & 0x1:
                raise HelperLifecycleError(
                    HELPER_ARCHIVE_INVALID,
                    "Encrypted helper archives are not supported",
                    details={"member": normalized},
                )
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise HelperLifecycleError(
                    HELPER_PATH_TRAVERSAL,
                    "Helper archive contains a symbolic link",
                    details={"member": normalized},
                )
            if info.is_dir():
                continue
            if info.file_size < 0 or info.file_size > manifest.max_uncompressed_bytes:
                raise HelperLifecycleError(
                    HELPER_ARCHIVE_TOO_LARGE,
                    "A helper archive member exceeds the uncompressed size limit",
                    details={"member": normalized, "size": info.file_size},
                )
            total += info.file_size
            if total > manifest.max_uncompressed_bytes:
                raise HelperLifecycleError(
                    HELPER_ARCHIVE_TOO_LARGE,
                    "Helper archive exceeds the total uncompressed size limit",
                    details={"total": total, "max": manifest.max_uncompressed_bytes},
                )
        return infos

    def _extract_members(
        self,
        archive_file: zipfile.ZipFile,
        infos: list[zipfile.ZipInfo],
        staging: Path,
        manifest: HelperManifest,
    ) -> None:
        extracted = 0
        for info in infos:
            normalized = _safe_member_name(info.filename)
            target = staging.joinpath(*normalized.split("/"))
            if not _is_within(target, staging):
                raise HelperLifecycleError(
                    HELPER_PATH_TRAVERSAL,
                    "Archive member would escape the staging directory",
                    details={"member": normalized},
                )
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            written = 0
            try:
                with archive_file.open(info) as source, target.open("wb") as destination:
                    while True:
                        chunk = source.read(_CHUNK)
                        if not chunk:
                            break
                        written += len(chunk)
                        extracted += len(chunk)
                        if written > info.file_size:
                            raise HelperLifecycleError(
                                HELPER_ARCHIVE_INVALID,
                                "Archive member expanded beyond its declared size",
                                details={"member": normalized},
                            )
                        if extracted > manifest.max_uncompressed_bytes:
                            raise HelperLifecycleError(
                                HELPER_ARCHIVE_TOO_LARGE,
                                "Helper archive exceeds the total uncompressed size limit",
                            )
                        destination.write(chunk)
            except HelperLifecycleError:
                raise
            except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
                raise HelperLifecycleError(
                    HELPER_ARCHIVE_INVALID,
                    f"Failed to extract helper archive member: {exc}",
                    details={"member": normalized},
                ) from exc
            if written != info.file_size:
                raise HelperLifecycleError(
                    HELPER_ARCHIVE_INVALID,
                    "Archive member is truncated",
                    details={"member": normalized, "expected": info.file_size, "actual": written},
                )

    def _require_executable(
        self, base: Path, manifest: HelperManifest, *, final: bool,
    ) -> Path:
        relative = _safe_relative_path(manifest.executable)
        executable = base.joinpath(*relative.split("/"))
        if not _is_within(executable, base) or not executable.is_file():
            suffix = "installed " if final else ""
            raise HelperLifecycleError(
                HELPER_EXECUTABLE_MISSING,
                f"Helper {suffix}executable is missing from the archive: "
                f"{manifest.executable}",
                details={"executable": manifest.executable},
            )
        return executable

    def _executable_path(
        self, manifest: Mapping[str, Any], version_dir: Path | None,
    ) -> Path | None:
        if version_dir is None:
            return None
        raw = manifest.get("executable") or DEFAULT_EXECUTABLE
        try:
            relative = _safe_relative_path(str(raw))
        except HelperLifecycleError:
            return None
        executable = version_dir.joinpath(*relative.split("/"))
        return executable if _is_within(executable, version_dir) else None

    # ------------------------------------------------------------------
    # Process control
    # ------------------------------------------------------------------
    def _reap_other_versions(
        self, current: str, version_dir: Path,
    ) -> list[dict[str, Any]]:
        """Terminate marked processes that belong to another version.

        Returns the processes that could not be stopped so ``ensure`` can fail
        closed instead of running two helpers against different versions.
        """
        stuck: list[dict[str, Any]] = []
        tracked_pid = (
            getattr(self._process, "pid", None) if self._tracked_alive() else None
        )
        for entry in self._iter_processes(None):
            marker = self._marker_for(entry)
            if marker is None:
                continue
            pid = self._entry_pid(entry)
            if pid is None or pid in {os.getpid(), 0, 1} or pid == tracked_pid:
                continue
            exe_path = str(entry.get("exe") or "")
            cwd_path = str(entry.get("cwd") or "")
            in_current = (
                (exe_path and _path_text_within(exe_path, version_dir))
                or (cwd_path and _path_text_within(cwd_path, version_dir))
            )
            has_path = bool(exe_path or cwd_path)
            if marker.get("version") == current and (in_current or not has_path):
                continue
            if not self._terminate_external(pid):
                stuck.append(
                    {
                        "pid": pid,
                        "version": marker.get("version") or "",
                        "failure_kind": "terminate_failed",
                    }
                )
        return stuck

    def _build_command(
        self,
        executable: Path,
        version: str,
        version_dir: Path,
        manifest: Mapping[str, Any],
    ) -> list[str]:
        launch_args = manifest.get("launch_args") or []
        if not isinstance(launch_args, Iterable) or isinstance(launch_args, (str, bytes)):
            launch_args = []
        return [
            str(executable),
            f"{MARKER_ID}={self._helper_id}",
            f"{MARKER_VERSION}={version}",
            f"{MARKER_ROOT}={version_dir}",
            *[str(item) for item in launch_args],
        ]

    def _spawn_impl(
        self,
        command: list[str],
        version_dir: Path,
        environment: dict[str, str],
        *,
        capture_stdio: bool,
    ) -> ProcessHandle:
        if self._spawn is not None:
            return self._spawn(command, cwd=str(version_dir), env=environment)
        kwargs: dict[str, Any] = {
            "cwd": str(version_dir),
            "env": environment,
            "stdin": subprocess.PIPE if capture_stdio else subprocess.DEVNULL,
            "stdout": subprocess.PIPE if capture_stdio else subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return subprocess.Popen(command, **kwargs)

    def _await_health(
        self, process: ProcessHandle, health_spec: Mapping[str, Any],
    ) -> tuple[bool, str, str]:
        configured = health_spec.get("startup_timeout_seconds")
        try:
            timeout = float(configured) if configured is not None else self._startup_timeout
        except (TypeError, ValueError):
            timeout = self._startup_timeout
        timeout = max(0.0, timeout)
        deadline = time.monotonic() + timeout
        while True:
            try:
                returncode = process.poll()
            except Exception:  # noqa: BLE001 - injected handle
                returncode = -1
            if returncode is not None:
                return (
                    False,
                    HELPER_START_FAILED,
                    f"Helper process exited during startup with code {returncode}",
                )
            if self._probe(process, health_spec):
                return True, "", "ok"
            if time.monotonic() >= deadline:
                return (
                    False,
                    HELPER_HEALTH_FAILED,
                    "Helper process failed its health check",
                )
            time.sleep(0.05)

    def _probe(self, process: ProcessHandle | None, spec: Mapping[str, Any] | None) -> bool:
        if process is None:
            return False
        spec = spec or {}
        if self._health_probe is not None:
            try:
                return bool(self._health_probe(process, spec))
            except Exception:  # noqa: BLE001 - a probe failure means unhealthy
                return False
        mode = str(spec.get("mode") or "process").lower()
        if mode == "process":
            try:
                return process.poll() is None
            except Exception:  # noqa: BLE001
                return False
        if mode == "http":
            return _probe_http(spec)
        if mode == "stdio":
            return _probe_stdio(process, spec)
        return False

    def _valid_http_health(self, spec: Mapping[str, Any]) -> bool:
        url = str(spec.get("url") or "")
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"}:
            return False
        return parsed.hostname in {"127.0.0.1", "::1", "localhost"}

    def _tracked_alive(self) -> bool:
        process = self._process
        if process is None:
            return False
        try:
            returncode = process.poll()
        except Exception:  # noqa: BLE001 - injected handle
            returncode = -1
        if returncode is not None:
            self._process = None
            self._process_version = None
            return False
        return True

    def _stop_tracked(self, reason: str) -> bool:
        del reason
        process = self._process
        self._process = None
        self._process_version = None
        self._started_at = None
        self._health_ok = None
        self._broker_token = None
        self._launcher_identity = None
        if process is None:
            return False
        try:
            process.terminate()
        except Exception:  # noqa: BLE001, S110 - best-effort cleanup
            pass
        try:
            process.wait(timeout=self._stop_timeout)
            return True
        except Exception:  # noqa: BLE001, S110 - fall through to kill
            pass
        try:
            process.kill()
            process.wait(timeout=1.0)
        except Exception:  # noqa: BLE001
            return False
        return True

    def _iter_processes(
        self, table: Callable[[], Iterable[Any]] | None,
    ) -> list[dict[str, Any]]:
        if table is None:
            table = self._process_table or self._default_process_table
        try:
            entries = table()
        except Exception:  # noqa: BLE001 - a broken process table must not kill status
            return []
        normalized: list[dict[str, Any]] = []
        for entry in entries or ():
            data = _normalize_process_entry(entry)
            if data.get("pid") is not None:
                normalized.append(data)
        return normalized

    def _default_process_table(self) -> list[dict[str, Any]]:
        try:
            import psutil
        except ImportError:
            return []
        entries: list[dict[str, Any]] = []
        for process in psutil.process_iter(["pid", "name", "exe", "cmdline", "cwd"]):
            try:
                entries.append(dict(process.info))
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return entries

    def _entry_pid(self, entry: Mapping[str, Any]) -> int | None:
        try:
            pid = int(entry.get("pid"))
        except (TypeError, ValueError):
            return None
        return pid if pid > 0 else None

    def _marker_for(self, entry: Mapping[str, Any]) -> dict[str, str] | None:
        explicit_id = entry.get("helper_id")
        if explicit_id is not None:
            if str(explicit_id) != self._helper_id:
                return None
            return {
                "id": self._helper_id,
                "version": str(entry.get("version") or ""),
                "root": str(entry.get("root") or entry.get("helper_root") or ""),
            }
        tokens = _cmdline_tokens(entry.get("cmdline"))
        helper_id = _arg_value(tokens, MARKER_ID)
        if helper_id != self._helper_id:
            return None
        return {
            "id": helper_id,
            "version": _arg_value(tokens, MARKER_VERSION) or "",
            "root": _arg_value(tokens, MARKER_ROOT) or "",
        }

    def _terminate_external(
        self,
        pid: int,
        killer: Callable[[int], Any] | None = None,
    ) -> bool:
        terminate = killer or self._terminate_process
        if terminate is not None:
            try:
                result = terminate(pid)
                return True if result is None else bool(result)
            except Exception:  # noqa: BLE001 - injected terminator failure
                return False
        try:
            import psutil
        except ImportError:
            return False
        try:
            process = psutil.Process(pid)
            process.terminate()
            try:
                process.wait(timeout=self._stop_timeout)
            except psutil.TimeoutExpired:
                process.kill()
                process.wait(timeout=1.0)
        except psutil.NoSuchProcess:
            return True
        except (psutil.AccessDenied, psutil.TimeoutExpired, OSError):
            return False
        return True

    # ------------------------------------------------------------------
    # Pointer / status helpers
    # ------------------------------------------------------------------
    def _read_pointer(self) -> dict[str, Any] | None:
        path = self._root / POINTER_NAME
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        version = str(data.get("version") or "")
        if not _valid_version(version):
            return None
        return data

    def _write_pointer(self, pointer: Mapping[str, Any]) -> None:
        atomic_write_text(
            self._root / POINTER_NAME,
            json.dumps(pointer, ensure_ascii=False, indent=2) + "\n",
            create_parents=True,
        )

    def _read_stored_manifest(self, version: str) -> dict[str, Any] | None:
        if not _valid_version(version):
            return None
        path = self._root / version / STORED_MANIFEST_NAME
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def _installed_versions(self) -> list[str]:
        versions: list[str] = []
        try:
            children = list(self._root.iterdir())
        except OSError:
            return versions
        for child in children:
            if child.is_dir() and _valid_version(child.name):
                if (child / STORED_MANIFEST_NAME).is_file():
                    versions.append(child.name)
        return sorted(versions)

    def _history_for_install(
        self, previous: Mapping[str, Any] | None, new_version: str,
    ) -> list[str]:
        history: list[str] = []
        if previous is not None:
            history = [
                str(item) for item in previous.get("history", [])
                if _valid_version(str(item)) and str(item) != new_version
            ]
            old_version = str(previous.get("version") or "")
            if (
                old_version
                and old_version != new_version
                and _valid_version(old_version)
                and (self._root / old_version).is_dir()
                and old_version not in history
            ):
                history.append(old_version)
        return history

    def _verify_platform_signature(
        self, executable: Path, manifest: Mapping[str, Any],
    ) -> tuple[bool, str]:
        """Run the injectable platform verifier and record its last result."""
        try:
            ok, detail = self._platform_verifier(executable, manifest)
        except Exception as exc:  # noqa: BLE001 - verifier failures must fail closed
            ok, detail = False, f"Platform signature verifier failed: {exc}"
        self._platform_signature_ok = bool(ok)
        self._platform_signature_detail = str(detail or "")
        return bool(ok), str(detail or "")

    def _record_failure(
        self,
        failure_kind: str,
        detail: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        pointer = self._read_pointer()
        self._last_failure = {
            "failure_kind": failure_kind,
            "detail": detail,
            "version": str(pointer.get("version")) if pointer else None,
            "at": _now(),
            "details": details or {},
        }
        result = self.status()
        result["ok"] = False
        result["failure_kind"] = failure_kind
        result["detail"] = detail
        return result


def _verify_signature(
    key_material: str,
    manifest: HelperManifest,
    archive_bytes: bytes,
) -> tuple[bool, str]:
    """Verify a detached base64 signature; returns ``(valid, reason)``."""
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
    except ImportError:
        return False, "cryptography is not installed"

    try:
        public_key = _load_public_key(key_material, serialization)
    except HelperLifecycleError as exc:
        return False, exc.message
    except (ValueError, TypeError) as exc:
        return False, f"invalid public key: {exc}"

    try:
        signature = base64.b64decode(str(manifest.signature), validate=False)
    except (binascii.Error, ValueError, TypeError):
        try:
            signature = base64.urlsafe_b64decode(str(manifest.signature))
        except (binascii.Error, ValueError, TypeError) as exc:
            return False, f"invalid base64 signature: {exc}"
    if not signature:
        return False, "empty signature"

    payloads = [archive_bytes]
    canonical = manifest.canonical_bytes()
    if canonical != archive_bytes:
        payloads.append(canonical)

    for payload in payloads:
        try:
            if isinstance(public_key, ed25519.Ed25519PublicKey):
                public_key.verify(signature, payload)
            elif isinstance(public_key, rsa.RSAPublicKey):
                public_key.verify(
                    signature, payload, padding.PKCS1v15(), hashes.SHA256(),
                )
            elif isinstance(public_key, ec.EllipticCurvePublicKey):
                public_key.verify(signature, payload, ec.ECDSA(hashes.SHA256()))
            else:
                return False, f"unsupported public key type: {type(public_key).__name__}"
            return True, "ok"
        except InvalidSignature:
            continue
        except (ValueError, TypeError) as exc:
            return False, f"signature verification failed: {exc}"
    return False, "signature does not match the archive or manifest"


def _load_public_key(material: str, serialization: Any) -> Any:
    text = str(material or "").strip()
    if not text:
        raise HelperLifecycleError(HELPER_SIGNATURE_INVALID, "empty public key")
    data: bytes
    if "BEGIN PUBLIC KEY" in text or "BEGIN RSA PUBLIC KEY" in text:
        data = text.encode("utf-8")
    elif text.startswith("ssh-"):
        return serialization.load_ssh_public_key(text.encode("utf-8"))
    else:
        path = Path(text).expanduser()
        if path.is_file():
            data = path.read_bytes()
        else:
            raise HelperLifecycleError(
                HELPER_SIGNATURE_INVALID,
                "Public key is neither PEM text nor a readable key file",
            )
    try:
        return serialization.load_pem_public_key(data)
    except (ValueError, TypeError) as exc:
        raise HelperLifecycleError(
            HELPER_SIGNATURE_INVALID, f"Public key could not be loaded: {exc}",
        ) from exc


def _probe_http(spec: Mapping[str, Any]) -> bool:
    import urllib.error
    import urllib.request

    url = str(spec.get("url") or "")
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return False
    if parsed.hostname not in {"127.0.0.1", "::1", "localhost"}:
        return False
    try:
        timeout = float(spec.get("timeout_seconds", 1.0))
    except (TypeError, ValueError):
        timeout = 1.0
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=max(0.1, timeout)) as response:
            status_code = int(getattr(response, "status", 0) or 0)
            expected = spec.get("expect_status")
            if expected is not None:
                try:
                    return status_code == int(expected)
                except (TypeError, ValueError):
                    return False
            return 200 <= status_code < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _probe_stdio(process: ProcessHandle, spec: Mapping[str, Any]) -> bool:
    stdin = getattr(process, "stdin", None)
    stdout = getattr(process, "stdout", None)
    if stdin is None or stdout is None:
        return False
    request = str(spec.get("request", spec.get("query", "ping\n")))
    if not request.endswith("\n"):
        request += "\n"
    expect = str(spec.get("expect", spec.get("response", "")))
    try:
        timeout = float(spec.get("timeout_seconds", 1.0))
    except (TypeError, ValueError):
        timeout = 1.0
    try:
        try:
            stdin.write(request)
        except TypeError:
            stdin.write(request.encode("utf-8"))
        flush = getattr(stdin, "flush", None)
        if callable(flush):
            flush()
    except (OSError, ValueError, TypeError):
        return False

    outcome: dict[str, str] = {}

    def reader() -> None:
        try:
            line = stdout.readline()
        except (OSError, ValueError):
            return
        if isinstance(line, bytes):
            line = line.decode("utf-8", "replace")
        outcome["line"] = str(line)

    thread = threading.Thread(target=reader, name="atlas-cua-helper-probe", daemon=True)
    thread.start()
    thread.join(max(0.05, timeout))
    if thread.is_alive():
        return False
    line = outcome.get("line", "")
    if not line:
        return False
    return expect in line if expect else True


def _normalize_process_entry(entry: Any) -> dict[str, Any]:
    info = getattr(entry, "info", None)
    if isinstance(info, Mapping):
        data = dict(info)
    elif isinstance(entry, Mapping):
        data = dict(entry)
    else:
        data = {
            key: getattr(entry, key, None)
            for key in ("pid", "name", "exe", "cmdline", "cwd")
        }
    return {
        "pid": data.get("pid"),
        "name": data.get("name"),
        "exe": data.get("exe") or data.get("executable") or data.get("path"),
        "cmdline": (
            data.get("cmdline")
            or data.get("command_line")
            or data.get("command")
        ),
        "cwd": data.get("cwd") or data.get("working_directory"),
        "helper_id": data.get("helper_id") or data.get("atlas_helper_id"),
        "helper_root": data.get("helper_root") or data.get("root"),
        "version": data.get("version"),
    }


def _path_text_within(path_text: str, root: Path) -> bool:
    try:
        path = Path(path_text)
    except (OSError, ValueError):
        return False
    return _is_within(path, root)


__all__ = [
    "DEFAULT_EXECUTABLE",
    "DEFAULT_HELPER_ID",
    "ENV_BROKER_LAUNCHER_IDENTITY",
    "ENV_BROKER_LAUNCHER_PID",
    "ENV_BROKER_TOKEN",
    "ENV_HELPER_ID",
    "ENV_HELPER_ROOT",
    "ENV_HELPER_VERSION",
    "HELPER_BROKER_FAILED",
    "HELPER_ARCHIVE_INVALID",
    "HELPER_ARCHIVE_TOO_LARGE",
    "HELPER_EXECUTABLE_MISSING",
    "HELPER_HASH_MISMATCH",
    "HELPER_HASH_MISSING",
    "HELPER_HEALTH_CONFIG_INVALID",
    "HELPER_HEALTH_FAILED",
    "HELPER_INSTALLATION_CORRUPT",
    "HELPER_INSTALL_FAILED",
    "HELPER_INVALID_VERSION",
    "HELPER_MANIFEST_INVALID",
    "HELPER_NOT_INSTALLED",
    "HELPER_NOT_STARTED",
    "HELPER_NO_PREVIOUS_VERSION",
    "HELPER_OUTSIDE_ALLOWED_ROOT",
    "HELPER_PATH_TRAVERSAL",
    "HELPER_SIGNATURE_INVALID",
    "HELPER_START_FAILED",
    "HELPER_UNVERIFIED",
    "HELPER_VERSION_CONFLICT",
    "HelperLifecycle",
    "HelperLifecycleError",
    "HelperManifest",
    "MARKER_ID",
    "MARKER_ROOT",
    "MARKER_VERSION",
    "ProcessHandle",
]
