"""Plan-driven registry attempts for plugin installs.

:mod:`atlas.plugins.registry_plan` answers *which* registries an install may
ask and *what* a failure means. This module executes that plan against a
package manager:

* each registry is tried once, in plan order;
* only a ``registry`` attribution may advance to the next registry, so a
  ``spec-host`` failure (a git/tarball URL) or an ``other`` failure never
  silently falls through to a public registry;
* a real package-manager URL is always the one the caller supplied, including
  credentials, while every stored plan/attempt keeps only the normalized URL;
* process output is redacted before it reaches install state: URL userinfo,
  token assignments, and the configured private roots are removed.

The attempt callable is injected so tests and the runtime can use the same
loop with an npm pack step or a pnpm install step:

.. code-block:: python

    outcome = await run_registry_attempts(
        plan,
        lambda registry: run_package_manager(registry),
        spec=source,
        attempt_urls=attempt_urls,
    )

The caller owns cancellation, process lifetime, and error mapping; this module
never spawns a process itself.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import stat
import sys
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atlas.plugins.registry_plan import (
    OFFICIAL_NPM_REGISTRY,
    InstallSpec,
    RegistryConfig,
    RegistryPlan,
    attribute_failure,
    normalize_registry,
    registry_plan,
)
from atlas.plugins.storage import validate_plugin_name

_MAX_OUTPUT_CHARS = 4000
_MAX_FAILURE_SUMMARY_CHARS = 500

_TIMEOUT_MARKERS = (
    "etimedout", "err_socket_timeout", "timed out", "timeout",
)
_NO_VERSION_MARKERS = (
    "etarget", "no matching version", "err_pnpm_no_matching_version",
)
_NOT_FOUND_MARKERS = (
    "e404", "err_pnpm_fetch_404", "404 not found", "not found in this registry",
    "is not in this registry", "no such package",
)
_NETWORK_MARKERS = (
    "enotfound", "econnrefused", "econnreset", "eai_again", "ehostunreach",
    "enetunreach", "err_pnpm_fetch_5", "err_pnpm_meta_fetch_fail",
    "network request", "network error", "getaddrinfo", "could not resolve",
    "temporary failure in name resolution",
)

_URL_USERINFO = re.compile(r"(?i)\b(https?://)[^/\s@]*@")
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)((?:_authToken|_auth\b|npm_token|node_auth_token|authorization|"
    r"password|passwd|api[_-]?key|secret)\s*[=:]\s*)"
    r"(?:(?:bearer|token)\s+)?[^\s\"';]+",
)
_ENV_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b([A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|API_KEY))"
    r"\s*[=:]\s*[^\s\"';]+",
)
_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:token|auth|access_token|api_key|password|key)=)[^&\s\"']+",
)
_WINDOWS_USER = re.compile(r"(?i)\b([A-Z]:\\Users\\)[^\\\s\"']+")
_POSIX_HOME = re.compile(r"(?<![\w.-])(/home/)[^/\s\"']+")
_ERROR_HINT = re.compile(
    r"(?i)err_|error|fatal:|could not|unable|not found|e[0-9]{3}",
)

_REDACTED = "<redacted>"
_PRIVATE_PATH = "<private-path>"


def classify_registry_failure(returncode: int, output: str) -> str:
    """Read a package-manager failure into a registry-plan failure kind.

    Only signatures that another registry can plausibly change are named:
    ``timeout``, ``no-matching-version``, ``not-found``, and ``network``.
    Everything else is ``other``, which the plan refuses to retry. A zero exit
    code is never a failure kind.
    """
    if int(returncode) == 0:
        return "other"
    text = str(output or "").lower()
    if not text:
        return "other"
    if any(marker in text for marker in _TIMEOUT_MARKERS):
        return "timeout"
    if any(marker in text for marker in _NO_VERSION_MARKERS):
        return "no-matching-version"
    if any(marker in text for marker in _NOT_FOUND_MARKERS):
        return "not-found"
    if any(marker in text for marker in _NETWORK_MARKERS):
        return "network"
    return "other"


def redact_output(
    text: str,
    *,
    sensitive_paths: Sequence[str | Path] = (),
    max_chars: int | None = None,
) -> str:
    """Remove credentials and private paths from captured process output.

    The redaction is intentionally about the forms package managers print:
    ``user:token@`` in URLs, ``_authToken=...``/``NPM_TOKEN=...`` assignments,
    secret query parameters, and the caller-provided roots plus the OS user
    home directory. Redaction happens before output is stored or returned, and
    it is idempotent for already-redacted text.
    """
    value = str(text or "")
    for root in _paths_longest_first(sensitive_paths):
        value = re.sub(re.escape(root), _PRIVATE_PATH, value, flags=_path_flags())
    value = _URL_USERINFO.sub(rf"\1{_REDACTED}@", value)
    value = _SECRET_ASSIGNMENT.sub(rf"\1{_REDACTED}", value)
    value = _ENV_SECRET_ASSIGNMENT.sub(rf"\1={_REDACTED}", value)
    value = _QUERY_SECRET.sub(rf"\1{_REDACTED}", value)
    value = _WINDOWS_USER.sub(rf"\1{_REDACTED}", value)
    value = _POSIX_HOME.sub(rf"\1{_REDACTED}", value)
    if max_chars is not None and len(value) > max_chars:
        value = value[-max_chars:]
    return value


def build_install_plan(
    source: str,
    *,
    registry: str | None,
    fallback_registries: Sequence[str] | None = None,
) -> tuple[RegistryPlan, tuple[str | None, ...]]:
    """Build the plan and the credential-bearing URLs an install may call.

    Atlas has no persistent "configured primary" separate from the request:
    npm's official registry is the public primary, and the request's
    ``registry`` is the requested registry. A private/custom requested
    registry therefore stays a single attempt even when public fallbacks are
    configured; only a request inside the configured set may use them.
    ``registry=None`` means pnpm's own registry, which is asked alone while its
    resolved URL is unknown.
    """
    if fallback_registries is not None and not isinstance(fallback_registries, (list, tuple)):
        raise ValueError("fallbackRegistries must be a list of registry URLs")
    fallbacks = tuple(
        item.strip() for item in (fallback_registries or ())
        if isinstance(item, str) and item.strip()
    )
    configured = RegistryConfig(
        registry=OFFICIAL_NPM_REGISTRY,
        fallback_registries=fallbacks,
    )
    plan = registry_plan(registry, configured=configured, spec=source)
    return plan, raw_registry_urls(
        plan, requested=registry, configured=configured,
    )


def raw_registry_urls(
    plan: RegistryPlan,
    *,
    requested: str | None = None,
    configured: RegistryConfig | None = None,
) -> tuple[str | None, ...]:
    """Map normalized plan entries back to the URLs the caller actually gave.

    ``registry_plan`` stores credential-free normalized URLs because they are
    identity keys. npm/pnpm still need the original URL, credentials included,
    so each plan entry is resolved against the request and configured list.
    Entries with no raw match (for example a plan built by hand) are used as
    stored.
    """
    table: dict[str, str] = {}
    candidates: list[str | None] = [requested]
    if configured is not None:
        candidates.append(configured.registry)
        candidates.extend(configured.fallback_registries)
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        try:
            key = normalize_registry(candidate)
        except ValueError:
            continue
        table.setdefault(key, candidate)
    return tuple(
        None if item is None else table.get(item, item) for item in plan.registries
    )


@dataclass(frozen=True)
class RegistryAttempt:
    """One package-manager attempt and its classified outcome."""

    registry: str | None
    returncode: int
    ok: bool
    failure_kind: str | None
    attribution: str | None
    output: str

    def to_dict(self) -> dict[str, Any]:
        """A JSON-ready attempt record; never carries raw credentials."""
        return {
            "registry": self.registry,
            "returnCode": self.returncode,
            "ok": self.ok,
            "failureKind": self.failure_kind,
            "attribution": self.attribution,
            "output": self.output,
        }


@dataclass(frozen=True)
class RegistryAttemptResult:
    """The whole plan's outcome, with the last attempt's process state."""

    plan: RegistryPlan
    attempts: tuple[RegistryAttempt, ...]
    ok: bool
    returncode: int
    output: str
    final_registry: str | None
    failure_kind: str | None
    attribution: str | None
    failure_summary: str
    fallback_attempted: bool
    fallback_refused: bool

    def to_dict(self) -> dict[str, Any]:
        """A JSON-ready outcome for install state and diagnostics."""
        return {
            "ok": self.ok,
            "finalRegistry": self.final_registry,
            "failureKind": self.failure_kind,
            "attribution": self.attribution,
            "failureSummary": self.failure_summary,
            "fallbackAttempted": self.fallback_attempted,
            "fallbackRefused": self.fallback_refused,
            "attempts": [attempt.to_dict() for attempt in self.attempts],
        }

    def attempts_payload(self) -> list[dict[str, Any]]:
        """Just the attempt records, for a compact install-state field."""
        return [attempt.to_dict() for attempt in self.attempts]


async def run_registry_attempts(
    plan: RegistryPlan,
    attempt: Callable[[str | None], Awaitable[tuple[int, str]]],
    *,
    spec: str | InstallSpec | None = None,
    attempt_urls: Sequence[str | None] | None = None,
    succeeded: Callable[[int, str], bool] | None = None,
    classify: Callable[[int, str], str] | None = None,
    cancelled: Callable[[], bool] | None = None,
    on_attempt: Callable[[dict[str, Any]], None] | None = None,
    sensitive_paths: Sequence[str | Path] = (),
    max_output_chars: int = _MAX_OUTPUT_CHARS,
) -> RegistryAttemptResult:
    """Try the plan's registries in order and stop when retry is not allowed.

    ``attempt`` receives the raw URL to issue (credentials intact) and returns
    ``(returncode, output)``. ``succeeded`` can widen success beyond exit code
    zero (pnpm's ignored-build report is the real case). ``cancelled`` is
    checked before and after every attempt; it raises
    :class:`asyncio.CancelledError` so the caller's task terminates through the
    normal cancellation path. Exceptions from ``attempt`` are propagated
    unchanged: the runtime maps them to its existing terminal error codes.
    """
    urls = tuple(attempt_urls) if attempt_urls is not None else plan.registries
    if len(urls) != len(plan.registries):
        raise ValueError("attempt URLs must align with the registry plan")
    is_success = succeeded or (lambda code, _output: int(code) == 0)
    classify_failure = classify or classify_registry_failure
    records: list[RegistryAttempt] = []

    def record(value: RegistryAttempt) -> None:
        records.append(value)
        if on_attempt is not None:
            on_attempt(value.to_dict())

    def stop() -> None:
        if cancelled is not None and cancelled():
            raise asyncio.CancelledError

    for index, normalized in enumerate(plan.registries):
        stop()
        raw_url = urls[index]
        returncode, output = await attempt(raw_url)
        stop()
        redacted = redact_output(
            output, sensitive_paths=sensitive_paths, max_chars=max_output_chars,
        )
        if is_success(int(returncode), str(output or "")):
            record(RegistryAttempt(
                registry=normalized, returncode=int(returncode), ok=True,
                failure_kind=None, attribution=None, output=redacted,
            ))
            return RegistryAttemptResult(
                plan=plan, attempts=tuple(records), ok=True,
                returncode=int(returncode), output=redacted,
                final_registry=normalized, failure_kind=None, attribution=None,
                failure_summary="", fallback_attempted=len(records) > 1,
                fallback_refused=False,
            )
        kind = classify_failure(int(returncode), str(output or ""))
        attribution = attribute_failure(
            kind, str(output or ""), spec, registry=raw_url,
        )
        record(RegistryAttempt(
            registry=normalized, returncode=int(returncode), ok=False,
            failure_kind=kind, attribution=attribution, output=redacted,
        ))
        has_next = index + 1 < len(plan.registries)
        if not (has_next and plan.retry_allowed(attribution)):
            summary = _failure_summary(redacted)
            return RegistryAttemptResult(
                plan=plan, attempts=tuple(records), ok=False,
                returncode=int(returncode), output=redacted,
                final_registry=normalized, failure_kind=kind,
                attribution=attribution, failure_summary=summary,
                fallback_attempted=len(records) > 1,
                fallback_refused=has_next and attribution != "registry",
            )
    raise AssertionError("unreachable: a registry plan is never empty")


def _failure_summary(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        return ""
    for line in reversed(lines):
        if _ERROR_HINT.search(line):
            return line[:_MAX_FAILURE_SUMMARY_CHARS]
    return lines[-1][:_MAX_FAILURE_SUMMARY_CHARS]


def _paths_longest_first(paths: Sequence[str | Path]) -> list[str]:
    values: list[str] = []
    for path in paths:
        text = str(path or "").strip()
        if not text:
            continue
        values.append(text)
        try:
            resolved = str(Path(text).resolve())
        except (OSError, ValueError):
            continue
        if resolved and resolved not in values:
            values.append(resolved)
    return sorted(set(values), key=len, reverse=True)


def _path_flags() -> int:
    import os

    return re.IGNORECASE if os.name == "nt" else 0


# ---------------------------------------------------------------------------
# Bounded plugin import locks
# ---------------------------------------------------------------------------
#
# A plugin import may load arbitrary code and can therefore hang (a module
# doing a blocking call at import time). Callers that run on an event loop must
# not wait forever for another thread's stuck import: they take a per-plugin
# reentrant lock with a deadline, and give up with ``ImportLockTimeout``. The
# reentrancy is what keeps a nested import of the same plugin (the plugin's own
# module importing a sibling) from deadlocking against itself.


class ImportLockTimeout(TimeoutError):  # noqa: N818 - public API name is fixed by HPACK-20
    """The per-plugin import lock was not acquired before its deadline."""


_IMPORT_LOCKS: dict[str, threading.RLock] = {}
_IMPORT_LOCKS_GUARD = threading.Lock()


@contextmanager
def plugin_import_lock(name: str, *, timeout: float = 30.0) -> Iterator[None]:
    """Serialise imports of one plugin, with a bounded cross-thread wait.

    The same thread re-entering for the same name passes immediately (the lock
    is reentrant); a different thread waits at most *timeout* seconds and then
    raises :class:`ImportLockTimeout`. The lock table is guarded by one short
    module lock, never held while waiting, so a slow plugin cannot block locks
    of other names.
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError("plugin import lock requires a non-empty plugin name")
    lock_name = name.strip()
    wait_seconds = float(timeout)
    if wait_seconds <= 0:
        raise ValueError("plugin import lock timeout must be positive")
    with _IMPORT_LOCKS_GUARD:
        lock = _IMPORT_LOCKS.setdefault(lock_name, threading.RLock())
    if not lock.acquire(timeout=wait_seconds):
        raise ImportLockTimeout(
            f"timed out after {wait_seconds:g}s waiting for the plugin import lock of {lock_name!r}"
        )
    try:
        yield
    finally:
        lock.release()


# ---------------------------------------------------------------------------
# Generation publishing: stage, validate, swap, recover
# ---------------------------------------------------------------------------
#
# An installed plugin is replaced by renaming a prepared directory over it. The
# swap must never delete the live tree first: on Windows a reader's open handle
# makes the rename fail, and the old install has to stay complete and readable
# through that window. Each publish therefore renames the old tree to
# ``.<name>.previous-<generation>`` and only then moves staging into place; a
# failed second rename restores the old tree. The generation counter lives in
# ``<parent>/.plugin-generations/<name>.json`` and is written atomically.

GENERATIONS_DIRNAME = ".plugin-generations"

_FS_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8, 1.6, 2.0)
_TRANSIENT_WINERRORS = frozenset({5, 32, 33})


class PluginInstallRollback(RuntimeError):  # noqa: N818 - public API name is fixed by HPACK-20
    """A publish refused or failed; the previous install is (still) in place."""

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason or message


@dataclass(frozen=True)
class GenerationPublishResult:
    """One successful generation swap and what it replaced."""

    name: str
    generation: int
    path: str
    previous_generation: int
    rolled_back: bool
    staging: str | None


def _transient_fs_error(exc: OSError) -> bool:
    """True when this OSError is a Windows lock that may clear on its own."""
    if os.name != "nt":
        return False
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return int(winerror) in _TRANSIENT_WINERRORS
    return isinstance(exc, PermissionError)


def _retry_path_op(operation: Any) -> Any:
    """Run a rename/replace, retrying transient Windows handle locks."""
    for delay in _FS_RETRY_DELAYS:
        try:
            return operation()
        except OSError as exc:
            if not _transient_fs_error(exc):
                raise
            time.sleep(delay)
    return operation()


def _force_remove(function: Any, path: str, _exc: Any) -> None:
    """rmtree error hook: clear a read-only bit and retry once, giving up quietly."""
    try:
        os.chmod(path, stat.S_IWRITE)
    except OSError:
        return
    try:
        function(path)
    except OSError:
        return


def _remove_path_quiet(path: Path) -> bool:
    """Best-effort removal of a file, symlink or tree; never raises OSError."""
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=_force_remove)
            else:
                shutil.rmtree(path, onerror=_force_remove)
        else:
            return False
    except OSError:
        return False
    return True


def _safe_name(name: str) -> str:
    """Validate a plugin directory name with the storage module's one rule set."""
    return validate_plugin_name(name)


def _generation_file(target: Path) -> Path:
    return target.parent / GENERATIONS_DIRNAME / f"{target.name}.json"


def _read_generation(target: Path) -> int:
    """The stored generation for *target*, or 0 when absent or unreadable."""
    path = _generation_file(target)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return 0
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return 0
    value = data.get("generation") if isinstance(data, dict) else None
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


def _write_generation(target: Path, generation: int) -> None:
    """Atomically record the generation number next to the installed tree."""
    directory = target.parent / GENERATIONS_DIRNAME
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{target.name}.json"
    temporary = directory / f".{target.name}.json.tmp-{uuid.uuid4().hex}"
    payload = {
        "name": target.name,
        "generation": generation,
        "updatedAt": datetime.now(UTC).isoformat(),
    }
    try:
        temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        _retry_path_op(lambda: temporary.replace(path))
    finally:
        if os.path.lexists(temporary):
            _remove_path_quiet(temporary)


def _assert_direct_child(path: Path, *, role: str) -> None:
    """Refuse a path that is not exactly one safe segment under its parent."""
    name = path.name
    if not name or name in {".", ".."} or Path(name).name != name:
        raise ValueError(f"{role} must name one directory segment: {str(path)!r}")
    _safe_name(name)
    resolved = path.resolve()
    if resolved.parent != path.parent.resolve():
        raise ValueError(f"{role} escapes its parent directory: {str(path)!r}")


def _previous_dirs(parent: Path, name: str) -> list[tuple[int, Path]]:
    """Numbered ``.<name>.previous-<n>`` trees, newest generation first."""
    prefix = f".{name}.previous-"
    try:
        children = list(parent.iterdir())
    except OSError:
        return []
    found: list[tuple[int, Path]] = []
    for child in children:
        if not child.name.startswith(prefix):
            continue
        suffix = child.name[len(prefix):]
        if suffix.isdigit():
            found.append((int(suffix), child))
    return sorted(found, key=lambda item: item[0], reverse=True)


def _safe_glob(parent: Path, pattern: str) -> list[Path]:
    try:
        return list(parent.glob(pattern))
    except OSError:
        return []


def _cleanup_orphans(parent: Path, name: str) -> None:
    """Remove staging/incoming leftovers of an interrupted publish for *name*.

    Only interrupted-attempt names are touched; a live install's staging is
    protected by the caller holding the plugin mutation/import lock. Never
    enumerates other plugins' trees.
    """
    for pattern in (
        f".{name}.incoming", f".{name}.staging-*", f".{name}.prepared-*",
    ):
        for path in _safe_glob(parent, pattern):
            _remove_path_quiet(path)


def _prune_previous(parent: Path, name: str, keep: int) -> list[str]:
    """Keep the newest *keep* previous generations, delete older ones."""
    limit = max(1, int(keep))
    removed: list[str] = []
    for _generation, path in _previous_dirs(parent, name)[limit:]:
        if _remove_path_quiet(path):
            removed.append(path.name)
    return removed


def publish_generation(
    staging: Path, target: Path, *,
    name: str,
    validate: Callable[[Path], None] | None = None,
    keep: int = 2,
) -> GenerationPublishResult:
    """Validate a staged plugin tree and swap it over *target* atomically.

    *staging* must be an existing directory and a direct child of the target's
    parent, so an install can never prepare bytes in one tree and publish them
    into another. ``validate(staging)`` runs before the live tree is touched; on
    failure (or when it raises), staging is removed and
    :class:`PluginInstallRollback` is raised with the target unchanged.

    Success renames the old target to ``.<name>.previous-<generation>``, moves
    staging into place, and keeps at most *keep* previous trees. The generation
    counter is recorded atomically before the swap (a failed swap can only skip
    a number); if the second rename fails the old tree is renamed back and the
    call raises a rollback error.
    """
    staging_path = Path(staging)
    target_path = Path(target)
    _safe_name(name)
    if not staging_path.is_dir():
        raise ValueError(f"staging directory does not exist: {staging_path}")
    _assert_direct_child(target_path, role="generation target")
    staging_resolved = staging_path.resolve()
    target_resolved = target_path.resolve()
    parent_resolved = target_path.parent.resolve()
    if staging_resolved.parent != parent_resolved:
        raise ValueError(
            "staging directory must be a direct child of the target's parent directory"
        )
    if staging_resolved == target_resolved:
        raise ValueError("staging and target directories must differ")

    previous_generation = _read_generation(target_path)
    generation = previous_generation + 1
    moved_old = False
    previous_path = target_path.parent / f".{name}.previous-{previous_generation}"
    try:
        if validate is not None:
            try:
                validate(staging_path)
            except PluginInstallRollback:
                raise
            except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError) as exc:
                raise PluginInstallRollback(
                    f"staged plugin {name!r} failed validation: {exc}",
                    reason=f"validation-failed: {type(exc).__name__}",
                ) from exc
        # Record the counter before the swap: if the swap then fails, the only
        # damage is a skipped number, never a live tree that claims a generation
        # it does not have. The counter file is written atomically.
        try:
            _write_generation(target_path, generation)
        except OSError as exc:
            raise PluginInstallRollback(
                f"could not record generation {generation} for plugin {name!r}: {exc}",
                reason="generation-write-failed",
            ) from exc
        try:
            if os.path.lexists(previous_path):
                if os.path.lexists(target_path):
                    # An orphaned backup from a crashed attempt; the live tree
                    # is authoritative, so the stale copy is redundant.
                    _remove_path_quiet(previous_path)
                else:
                    raise PluginInstallRollback(
                        f"cannot publish {name!r}: generation {previous_generation} is "
                        f"already parked at {previous_path}",
                        reason="generation-backup-conflict",
                    )
            if os.path.lexists(target_path):
                _retry_path_op(lambda: target_path.replace(previous_path))
                moved_old = True
            _retry_path_op(lambda: staging_path.replace(target_path))
        except OSError as exc:
            if moved_old and os.path.lexists(previous_path):
                try:
                    _retry_path_op(lambda: previous_path.replace(target_path))
                except OSError as restore_exc:
                    raise PluginInstallRollback(
                        f"publishing {name!r} failed ({exc}) and restoring the previous "
                        f"generation failed ({restore_exc}); the previous tree is at "
                        f"{previous_path}",
                        reason="publish-and-restore-failed",
                    ) from restore_exc
            raise PluginInstallRollback(
                f"publishing plugin {name!r} failed: {exc}",
                reason="publish-failed",
            ) from exc
        _prune_previous(target_path.parent, name, keep)
    finally:
        if os.path.lexists(staging_path):
            _remove_path_quiet(staging_path)
    return GenerationPublishResult(
        name=name,
        generation=generation,
        path=str(target_path),
        previous_generation=previous_generation,
        rolled_back=False,
        staging=None,
    )


def recover_generation(target: Path, *, name: str) -> dict[str, Any]:
    """Restore a crashed publish and clean interrupted-attempt leftovers.

    If *target* is missing but ``.<name>.previous-<n>`` trees exist, the newest
    is renamed back and reported. If the target is present, nothing is
    restored. Both cases remove orphaned ``.<name>.incoming``/``.staging-*``
    trees, and the call is idempotent. Run it at startup (or while holding the
    plugin mutation lock) — it deletes staging trees it cannot tell apart from
    a live attempt otherwise.
    """
    target_path = Path(target)
    _safe_name(name)
    parent = target_path.parent
    _assert_direct_child(target_path, role="generation target")
    if not parent.is_dir():
        return {"name": name, "recovered": False, "generation": 0}
    _cleanup_orphans(parent, name)
    if os.path.lexists(target_path):
        return {
            "name": name,
            "recovered": False,
            "generation": _read_generation(target_path),
        }
    candidates = _previous_dirs(parent, name)
    if not candidates:
        return {"name": name, "recovered": False, "generation": 0}
    generation, parked = candidates[0]
    _retry_path_op(lambda: parked.replace(target_path))
    return {
        "name": name,
        "recovered": True,
        "generation": generation,
        "restored_from": parked.name,
    }


__all__ = [
    "GenerationPublishResult",
    "ImportLockTimeout",
    "PluginInstallRollback",
    "RegistryAttempt",
    "RegistryAttemptResult",
    "build_install_plan",
    "classify_registry_failure",
    "plugin_import_lock",
    "publish_generation",
    "raw_registry_urls",
    "recover_generation",
    "redact_output",
    "run_registry_attempts",
]
