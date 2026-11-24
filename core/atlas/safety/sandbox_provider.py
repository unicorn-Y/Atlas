"""The same-world sandbox provider facade and its production wiring.

Ported from DSH ``packages/sandbox/sandbox`` (master ``2e39e704``):
``SandboxProvider`` is the capability seam every confined consumer asks for the
argv to spawn instead of its own, and ``additionalRoot``/``writableRoots`` are
the one home for "what ``workspace-write`` means as a canonical allow-list".

Atlas' concrete provider is the Windows ACL runner: ``confine`` returns the
``python -m atlas.safety.windows_acl_sandbox --workspace ... -- ...`` argv the
runner entry (see :func:`atlas.safety.windows_acl_sandbox.main`) executes under
a write-restricted token.  The provider never guesses: an unusable backend
raises :class:`~atlas.safety.shell_sandbox.SandboxUnavailableError`, and the
consumer fails closed instead of spawning unconfined.

Production consumers:

* :mod:`atlas.tools.local_execution` -- shell/exec/process starts, via
  ``SandboxBashExecutor``/``SandboxPwshExecutor``;
* :mod:`atlas.sandbox` -- the Docker-less host fallback validates its policy and
  roots here before choosing a backend;
* :mod:`atlas.agent.tool_node` -- SSH remote path policy and the approval loop.

Deliberate differences from DSH:

* The provider is a plain class, not a DI service: Atlas' composition root is
  the execution runtime, and a process-wide registry would make per-call policy
  resolution ambiguous.
* ``additional_root`` accepts an ``os.PathLike`` and returns the physical path
  on the *host* only.  Remote POSIX grants are validated by
  :mod:`atlas.safety.ssh_sandbox`, never by a local ``realpath``.
"""

from __future__ import annotations

import ntpath
import os
import posixpath
import sys
import tempfile
from collections.abc import Callable, Sequence
from typing import Any

from atlas.safety.fs_sandbox import (
    canonicalize_path,
    is_path_under,
    path_style_is_windows,
    platform_temp_roots,
)
from atlas.safety.sandbox_escalation import (
    SandboxInvalidRootError,
    WINDOWS_ACL_DENIAL_SIGNATURES,
    WINDOWS_ACL_RUNNER_FAILURE_RULES,
)
from atlas.safety.sandbox_policy import (
    SANDBOX_MODES,
    SandboxExecutionPolicy,
    is_execution_world_path,
)
from atlas.safety.shell_sandbox import (
    ConfinedArgv,
    SandboxUnavailableError,
)

__all__ = [
    "DangerFullAccessProvider",
    "HostAclSandboxProvider",
    "SandboxProvider",
    "UnavailableSandboxProvider",
    "additional_root",
    "core_pythonpath",
    "provider_roots",
    "resolve_sandbox_provider",
    "sandbox_provider_capabilities",
]

RUNNER_MODULE = "atlas.safety.windows_acl_sandbox"


def additional_root(path: object) -> str:
    """Resolve one explicit writable grant to the path enforcement compares.

    Mirrors DSH ``additionalRoot``: the grant must be an existing directory and
    the spelling must already be the physical one.  A symlinked/junction alias
    is rejected instead of silently widening the grant to whatever it points
    at -- the caller has to name the physical directory it means.

    Raises :class:`SandboxInvalidRootError` with the caller's spelling.
    """
    if not isinstance(path, str):
        try:
            path = os.fsdecode(os.fspath(path))  # type: ignore[arg-type]
        except TypeError as exc:
            raise SandboxInvalidRootError(str(path), "not a filesystem path") from exc
    if not is_execution_world_path(path):
        raise SandboxInvalidRootError(path, "not an absolute execution-world path")
    try:
        physical = os.path.realpath(path)
        is_directory = os.path.isdir(physical)
    except OSError as exc:
        raise SandboxInvalidRootError(path, f"cannot read the directory: {exc}") from exc
    if not is_directory:
        raise SandboxInvalidRootError(path, "expected an existing directory")
    if os.path.normcase(os.path.abspath(path)) != os.path.normcase(physical):
        raise SandboxInvalidRootError(
            path,
            f"use the physical directory path {physical!r}; symlinked grants are not supported",
        )
    return physical


def provider_roots(policy: SandboxExecutionPolicy) -> tuple[str, ...]:
    """The canonical writable allow-list for one confined local execution.

    ``read-only``/``danger-full-access`` grant nothing here (the mode, not this
    list, is the authority); ``workspace-write`` is the workspace, the explicit
    extra grants and the platform temp areas -- exactly the roots the filesystem
    fence and the process backend must agree on.
    """
    if policy.mode != "workspace-write":
        return ()
    roots: list[str] = [canonicalize_path(policy.workspace_root)]
    for root in policy.additional_writable_roots or ():
        roots.append(canonicalize_path(additional_root(root)))
    roots.extend(canonicalize_path(temp) for temp in platform_temp_roots())
    deduped: list[str] = []
    seen: set[str] = set()
    for root in roots:
        key = os.path.normcase(root)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(root)
    return tuple(deduped)


def core_pythonpath() -> str | None:
    """The repository ``core`` directory, so the runner module is importable."""
    candidate = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    if os.path.isdir(os.path.join(candidate, "atlas")):
        return candidate
    return None


class SandboxProvider:
    """Abstract same-world process-confinement provider (DSH ``SandboxProvider``).

    ``confine`` must return an enforcing argv or raise; returning the caller's
    argv unchanged is only legal for the explicit ``danger-full-access``
    provider, whose class name states that it enforces nothing.
    """

    provider_name = "sandbox"
    enforcement = "full"

    def __init__(self, *, name: str | None = None) -> None:
        if name is not None:
            if not isinstance(name, str) or not name.strip():
                raise ValueError("sandbox provider name must be a non-empty string")
            self.provider_name = name
        self._name = self.provider_name

    @property
    def name(self) -> str:
        """The service name (DSH registers providers as ``ctx.sandbox``)."""
        return self._name

    def validate_policy(self, policy: SandboxExecutionPolicy) -> SandboxExecutionPolicy:
        if not isinstance(policy, SandboxExecutionPolicy):
            raise TypeError("sandbox provider needs a SandboxExecutionPolicy")
        if policy.mode not in SANDBOX_MODES:
            raise ValueError(f"unknown sandbox mode: {policy.mode!r}")
        if not is_execution_world_path(policy.workspace_root):
            raise SandboxInvalidRootError(
                str(policy.workspace_root),
                "workspace root must be an absolute execution-world path",
                subject="workspace root",
            )
        for root in policy.additional_writable_roots or ():
            if policy.mode == "workspace-write":
                additional_root(root)
        return policy

    def runner_env(self, env: dict[str, str] | None = None) -> dict[str, str]:
        """Environment the runner process needs (import path for ``-m``)."""
        merged = dict(env or {})
        core = core_pythonpath()
        if core is not None:
            existing = merged.get("PYTHONPATH")
            merged["PYTHONPATH"] = core if not existing else core + os.pathsep + existing
        return merged

    async def confine(
        self,
        argv: Sequence[str],
        policy: SandboxExecutionPolicy,
        signal: Any = None,
    ) -> ConfinedArgv:  # pragma: no cover - abstract contract
        raise NotImplementedError


class HostAclSandboxProvider(SandboxProvider):
    """Windows write-restricted-token provider; confines by re-executing argv.

    The returned argv starts the module runner, which builds the restricted
    token, applies the capability grants, spawns the wrapped command with
    inherited stdio and mirrors its exit code.  ``--temp`` is a private-temp
    *parent* the runner creates one child directory under and removes again; it
    must lie outside the workspace so the temp grant cannot inherit the
    workspace grant.
    """

    provider_name = "windows-acl"

    def __init__(
        self,
        *,
        temp_root: str | None = None,
        python_executable: str | None = None,
    ) -> None:
        super().__init__()
        self._temp_root = temp_root
        self._python = python_executable or sys.executable

    @property
    def temp_root(self) -> str:
        return self._temp_root or tempfile.gettempdir()

    def validate_policy(self, policy: SandboxExecutionPolicy) -> SandboxExecutionPolicy:
        super().validate_policy(policy)
        if policy.mode not in ("read-only", "workspace-write"):
            raise ValueError(
                f"the ACL provider only confines read-only/workspace-write, got {policy.mode!r}"
            )
        workspace = canonicalize_path(policy.workspace_root)
        if not os.path.isdir(workspace):
            raise SandboxInvalidRootError(
                str(policy.workspace_root),
                "workspace root is not an existing directory",
                subject="workspace root",
            )
        if policy.mode == "workspace-write":
            temp = os.path.realpath(self.temp_root)
            if not os.path.isdir(temp):
                raise SandboxInvalidRootError(temp, "temporary root is not a directory",
                                              subject="temporary root")
            if is_path_under(temp, workspace):
                raise SandboxInvalidRootError(
                    temp,
                    "temporary root lies inside the workspace; a private temp grant "
                    "would inherit the workspace grant",
                    subject="temporary root",
                )
        return policy

    def runner_argv(
        self,
        argv: Sequence[str],
        policy: SandboxExecutionPolicy,
    ) -> list[str]:
        """The exact argv the runner entry understands (stable contract)."""
        if not argv or not all(isinstance(item, str) and item for item in argv):
            raise SandboxUnavailableError(
                policy.mode, "confine needs a non-empty argv of non-empty strings"
            )
        self.validate_policy(policy)
        workspace = canonicalize_path(policy.workspace_root)
        # No --write-sid/--temp-write-sid pair: the runner runs in standalone
        # mode, derives both capability SIDs itself, creates and removes its own
        # private temp directory, and revokes its temp grant.  Passing only one
        # of the pair would be rejected by the runner (they travel together).
        from atlas.safety.windows_acl_sandbox import build_runner_argv

        return build_runner_argv(
            workspace,
            os.path.realpath(self.temp_root),
            policy.mode,
            argv,
            python_executable=self._python,
        )

    async def confine(
        self,
        argv: Sequence[str],
        policy: SandboxExecutionPolicy,
        signal: Any = None,
    ) -> ConfinedArgv:
        if signal is not None and (
            getattr(signal, "aborted", False)
            or getattr(signal, "is_set", lambda: False)()
        ):
            raise SandboxUnavailableError(policy.mode, "confinement request was aborted")
        return ConfinedArgv(
            argv=tuple(self.runner_argv(argv, policy)),
            enforcement="full",
            denial_signatures=WINDOWS_ACL_DENIAL_SIGNATURES,
            runner_failure_rules=WINDOWS_ACL_RUNNER_FAILURE_RULES,
        )


class DangerFullAccessProvider(SandboxProvider):
    """The explicit no-confinement provider; only legal under that mode."""

    provider_name = "danger-full-access"

    def __init__(self) -> None:
        super().__init__()

    async def confine(
        self,
        argv: Sequence[str],
        policy: SandboxExecutionPolicy,
        signal: Any = None,
    ) -> ConfinedArgv:
        if policy.mode != "danger-full-access":
            raise SandboxUnavailableError(
                policy.mode, "the no-confinement provider only accepts danger-full-access"
            )
        if not argv:
            raise ValueError("confine needs a non-empty argv")
        return ConfinedArgv(argv=tuple(argv), enforcement="partial")


class UnavailableSandboxProvider(SandboxProvider):
    """Fail-closed provider for hosts with no enforceable backend."""

    provider_name = "unavailable"

    def __init__(self, detail: str = "no sandbox backend is usable on this host") -> None:
        super().__init__()
        self._detail = detail

    async def confine(
        self,
        argv: Sequence[str],
        policy: SandboxExecutionPolicy,
        signal: Any = None,
    ) -> ConfinedArgv:
        raise SandboxUnavailableError(policy.mode, self._detail)


def acl_backend_available() -> bool:
    """Whether the ACL runner can be built on this host, without probing a child."""
    if sys.platform != "win32":
        return False
    try:
        from atlas.safety.windows_acl_sandbox import windows_acl_available

        return bool(windows_acl_available())
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError):
        # an unimportable backend is unavailable
        return False


def resolve_sandbox_provider(
    policy: SandboxExecutionPolicy,
    *,
    available: Callable[[], bool] | None = None,
) -> SandboxProvider:
    """Choose the provider for *policy* on this host.

    ``danger-full-access`` resolves to the explicit no-confinement provider;
    every confining mode requires the ACL backend on Windows and fails closed
    everywhere else (bwrap/Landlock consumers resolve their own provider).
    """
    if policy.mode == "danger-full-access":
        return DangerFullAccessProvider()
    probe = available or acl_backend_available
    if probe():
        return HostAclSandboxProvider()
    if sys.platform != "win32":
        detail = (
            "no same-world confinement backend is wired for this platform; "
            "bubblewrap/Landlock consumers must resolve their own provider"
        )
    else:
        detail = (
            "the Windows ACL restricted-token runner is unavailable on this host"
        )
    return UnavailableSandboxProvider(detail)


def sandbox_provider_capabilities() -> dict[str, Any]:
    """The honest capability report used by settings/UI and diagnosis."""
    acl = acl_backend_available()
    return {
        "provider": "windows-acl" if acl else None,
        "platform": sys.platform,
        "confined_modes": ["read-only", "workspace-write"] if acl else [],
        "enforcement": "full" if acl else None,
        "temp_roots": list(platform_temp_roots()),
        "detail": (
            "write-restricted token + capability SIDs + Low integrity"
            if acl
            else "no local confining backend; confining modes fail closed"
        ),
    }


def path_under_any(path: str, roots: Sequence[str], *, windows: bool | None = None) -> bool:
    """Convenience containment check over a provider root list."""
    if windows is None:
        windows = path_style_is_windows(path)
    mod = ntpath if windows else posixpath
    normalized = mod.normpath(path)
    for root in roots:
        if is_path_under(normalized, mod.normpath(root), case_sensitive=not windows):
            return True
    return False