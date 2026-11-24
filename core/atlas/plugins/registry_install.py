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
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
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


__all__ = [
    "RegistryAttempt",
    "RegistryAttemptResult",
    "build_install_plan",
    "classify_registry_failure",
    "raw_registry_urls",
    "redact_output",
    "run_registry_attempts",
]
