"""SSH sandbox provider contract and remote POSIX path policy.

Ported from DSH ``packages/ssh/sandbox-ssh`` (master ``2e39e704``).  The DSH
provider is deliberately thin: confinement happens on the *same host* as the
filesystem and subprocess providers, so the client only forwards the exact argv
plus the resolved policy and validates the returned facts strictly.  An
unreachable or malformed host is ``SANDBOX_UNAVAILABLE`` — never a silent
unconfined run.

Atlas additions:

* :class:`RemotePosixPathPolicy` applies the Wave 1
  :func:`atlas.safety.sandbox_policy.is_execution_world_path` rule to remote
  paths, so a Windows-looking spelling in a POSIX workspace is rejected instead
  of being accepted by a host ``ntpath.isabs`` accident.
* Path containment is lexical only.  A client cannot see the remote symlink
  graph; the authoritative physical check stays on the host, and this layer's
  job is to reject ambiguous or out-of-grant spellings *before* they are sent.
  That limitation is stated here rather than hidden.
"""

from __future__ import annotations

import inspect
import posixpath
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from atlas.safety.fs_sandbox import is_lexically_under
from atlas.safety.sandbox_policy import (
    SANDBOX_MODES,
    SandboxExecutionPolicy,
    SandboxPolicyError,
    is_execution_world_path,
)
from atlas.safety.shell_sandbox import (
    ConfinedArgv,
    RunnerFailureRule,
    SandboxUnavailableError,
    coerce_runner_failure_rules,
)

__all__ = [
    "SSH_SANDBOX_DENIED",
    "SshSandboxDenied",
    "SshSandboxAborted",
    "SshSandboxProtocolError",
    "RemotePosixPathPolicy",
    "SshSandboxTransport",
    "SshSandboxProvider",
    "is_windows_drive_path",
    "normalize_remote_path",
    "validate_remote_workspace",
    "validate_confined_facts",
]

SSH_SANDBOX_DENIED = "SSH_SANDBOX_DENIED"
_FACT_KEYS = ("argv", "enforcement", "denial_signatures", "runner_failure_rules")
_RULE_KEYS = {"fatal_signatures", "allowed_exit_codes", "informational_lines"}


class SshSandboxDenied(RuntimeError):  # noqa: N818 - DSH denial vocabulary
    """A remote path is outside the policy's grant."""

    code = SSH_SANDBOX_DENIED

    def __init__(
        self,
        message: str,
        *,
        path: str,
        mode: str,
        workspace_root: str,
        writable_roots: Sequence[str] = (),
    ) -> None:
        super().__init__(message)
        self.path = path
        self.mode = mode
        self.workspace_root = workspace_root
        self.writable_roots = tuple(writable_roots)

    def as_payload(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "path": self.path,
            "mode": self.mode,
            "workspace_root": self.workspace_root,
            "writable_roots": list(self.writable_roots),
            "message": str(self),
        }


class SshSandboxAborted(RuntimeError):  # noqa: N818 - cancellation, not an error class name
    """The confinement request was cancelled before or during the round-trip."""

    code = "SSH_SANDBOX_ABORTED"


class SshSandboxProtocolError(ValueError):
    """The SSH host returned facts that do not match the sandbox schema."""

    code = "SSH_SANDBOX_PROTOCOL_ERROR"


_WINDOWS_DRIVE = re.compile(r"^/?([A-Za-z]):([/\\]|$)")


def normalize_remote_path(path: object) -> str:
    """Normalize one remote spelling before the POSIX policy judges it.

    An Atlas SSH workspace can point at a Windows host: the workspace URI keeps
    the drive as ``/D:/Temp/project`` (so it is an absolute POSIX path for the
    far side's SFTP namespace), while models and the Windows-side tools spell
    the same path as ``D:/Temp/project`` or ``D:\\Temp\\project``.  Both are
    absolute on that host and must compare equal; the leading-slash form is the
    canonical one used by ``SSHWorkspaceManager``.

    A path that is not a Windows drive spelling is returned with backslashes
    folded to ``/`` but otherwise untouched, so a POSIX world's semantics are
    unchanged.
    """
    if not isinstance(path, str):
        return str(path)
    text = path.replace("\\", "/")
    drive = _WINDOWS_DRIVE.match(text)
    if drive is None:
        return text
    rest = text[drive.end():] if drive.group(2) in {"/", "\\"} else ""
    return "/" + drive.group(1).upper() + ":/" + rest


def is_windows_drive_path(path: object) -> bool:
    """Whether a remote spelling is a Windows drive path (``D:/...``/``D:\\...``)."""
    normalized = normalize_remote_path(path)
    return bool(_WINDOWS_DRIVE.match(normalized))


def _normalize_remote_grant(path: object) -> str:
    """Normalize a *grant* spelling without accepting a bare Windows drive.

    Workspace/additional roots are remote-world absolute paths.  The Windows
    form accepted here is the SSH workspace manager's own spelling
    (``/D:/Temp/project``), because that is what ``ssh://host/D:/...`` parses
    to.  A bare ``C:\\work`` stays rejected: it is not an absolute POSIX path
    and the old contract (and its tests) deliberately refuses it.
    """
    text = str(path)
    if text.startswith("/") and _WINDOWS_DRIVE.match(text.replace("\\", "/")):
        return normalize_remote_path(text)
    return text


def validate_remote_workspace(workspace_root: object) -> str:
    """Validate a remote SSH workspace root as an absolute execution-world path.

    POSIX paths are the norm.  The SSH workspace manager's Windows spelling
    (``/D:/work``) is accepted because an Atlas SSH workspace may target a
    Windows host; a bare drive-relative spelling (``C:\\work``, ``D:work``) is
    still rejected.  A relative path or a NUL byte is rejected.
    """
    normalized = _normalize_remote_grant(workspace_root)
    if not is_execution_world_path(normalized, windows=False):
        raise SandboxPolicyError(
            "ssh sandbox: workspace root must be an absolute POSIX path "
            "without NUL bytes"
        )
    return posixpath.normpath(normalized)


@dataclass(frozen=True)
class RemotePosixPathPolicy:
    """Path policy for a POSIX execution world reached over SSH."""

    mode: str
    workspace_root: str
    additional_writable_roots: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.mode not in SANDBOX_MODES:
            raise SandboxPolicyError(f"unknown sandbox mode: {self.mode!r}")
        normalized_workspace = validate_remote_workspace(self.workspace_root)
        normalized_extra: list[str] = []
        for root in self.additional_writable_roots:
            candidate = _normalize_remote_grant(root)
            if not is_execution_world_path(candidate, windows=False):
                raise SandboxPolicyError(
                    f"ssh sandbox: writable root is not an absolute POSIX path: {root!r}"
                )
            normalized_extra.append(posixpath.normpath(candidate))
        object.__setattr__(self, "workspace_root", normalized_workspace)
        object.__setattr__(self, "additional_writable_roots", tuple(normalized_extra))

    @classmethod
    def from_execution_policy(cls, policy: SandboxExecutionPolicy) -> RemotePosixPathPolicy:
        return cls(
            mode=policy.mode,
            workspace_root=policy.workspace_root,
            additional_writable_roots=tuple(policy.additional_writable_roots or ()),
        )

    @property
    def writable_roots(self) -> tuple[str, ...]:
        return (posixpath.normpath(self.workspace_root),) + tuple(
            posixpath.normpath(root) for root in self.additional_writable_roots
        )

    def canonical(self, path: object, *, base: str | None = None) -> str:
        """Absolute, normalized remote path.

        A relative path is joined onto *base* (the remote cwd) when the caller
        knows it, and rejected outright otherwise: forwarding a relative path
        lets the remote shell decide what it meant.
        """
        candidate = normalize_remote_path(path)
        if not candidate or "\x00" in candidate:
            raise SshSandboxDenied(
                "remote path must be a non-empty string without NUL bytes",
                path=str(path),
                mode=self.mode,
                workspace_root=self.workspace_root,
                writable_roots=self.writable_roots,
            )
        if not posixpath.isabs(candidate):
            if base is None:
                raise SshSandboxDenied(
                    f"remote path {path!r} is relative and no remote cwd was supplied",
                    path=normalize_remote_path(path),
                    mode=self.mode,
                    workspace_root=self.workspace_root,
                    writable_roots=self.writable_roots,
                )
            normalized_base = normalize_remote_path(base)
            if not is_execution_world_path(normalized_base, windows=False):
                raise SshSandboxDenied(
                    f"remote cwd {base!r} is not an absolute POSIX path",
                    path=normalize_remote_path(path),
                    mode=self.mode,
                    workspace_root=self.workspace_root,
                    writable_roots=self.writable_roots,
                )
            candidate = posixpath.join(normalized_base, candidate)
        return posixpath.normpath(candidate)

    def check_read(self, path: object, *, base: str | None = None) -> str:
        """Reads are permitted everywhere in every mode; only spelling is judged."""
        return self.canonical(path, base=base)

    def check_write(self, path: object, *, base: str | None = None) -> str:
        """Fence a remote mutation by the mode and the writable grant."""
        candidate = self.canonical(path, base=base)
        if self.mode == "danger-full-access":
            return candidate
        if self.mode == "read-only":
            raise SshSandboxDenied(
                f"cannot write {path!r}: remote file access denied under read-only mode",
                path=candidate,
                mode=self.mode,
                workspace_root=self.workspace_root,
                writable_roots=(),
            )
        for root in self.writable_roots:
            # A Windows-hosted remote compares case-insensitively; a POSIX host
            # keeps its case-sensitive semantics.  The spelling itself decides,
            # never the local host OS.
            case_sensitive = not is_windows_drive_path(root)
            if is_lexically_under(
                candidate, root, case_sensitive=case_sensitive, windows=False
            ):
                return candidate
        raise SshSandboxDenied(
            f"cannot write {path!r}: outside the remote workspace and additional grants",
            path=candidate,
            mode=self.mode,
            workspace_root=self.workspace_root,
            writable_roots=self.writable_roots,
        )


@runtime_checkable
class SshSandboxTransport(Protocol):
    """What the provider needs from ``ctx.ssh`` (DSH's ``ssh.request``)."""

    async def request(
        self,
        capability: str,
        payload: Mapping[str, Any],
        *,
        signal: Any = None,
    ) -> Mapping[str, Any]:  # pragma: no cover - protocol declaration
        ...


def _normalize_fact_keys(facts: Mapping[str, Any]) -> dict[str, Any]:
    aliases = {
        "argv": "argv",
        "enforcement": "enforcement",
        "denialSignatures": "denial_signatures",
        "denial_signatures": "denial_signatures",
        "runnerFailureRules": "runner_failure_rules",
        "runner_failure_rules": "runner_failure_rules",
    }
    normalized: dict[str, Any] = {}
    for key, value in facts.items():
        canonical = aliases.get(str(key))
        if canonical is None:
            raise SshSandboxProtocolError(f"unknown sandbox fact key from SSH host: {key!r}")
        if canonical in normalized:
            raise SshSandboxProtocolError(f"duplicate sandbox fact key from SSH host: {key!r}")
        normalized[canonical] = value
    missing = [key for key in _FACT_KEYS if key not in normalized]
    if missing:
        raise SshSandboxProtocolError(
            "SSH host omitted sandbox fact(s): " + ", ".join(missing)
        )
    return normalized


def _normalize_rule_keys(rule: object) -> Mapping[str, Any]:
    if not isinstance(rule, Mapping):
        raise SshSandboxProtocolError("runner failure rule must be an object")
    aliases = {
        "fatalSignatures": "fatal_signatures",
        "fatal_signatures": "fatal_signatures",
        "allowedExitCodes": "allowed_exit_codes",
        "allowed_exit_codes": "allowed_exit_codes",
        "informationalLines": "informational_lines",
        "informational_lines": "informational_lines",
    }
    normalized: dict[str, Any] = {}
    for key, value in rule.items():
        canonical = aliases.get(str(key))
        if canonical is None:
            raise SshSandboxProtocolError(f"unknown runner failure rule key: {key!r}")
        normalized[canonical] = value
    if "fatal_signatures" not in normalized:
        raise SshSandboxProtocolError("runner failure rule needs fatalSignatures")
    return normalized


def validate_confined_facts(facts: object) -> ConfinedArgv:
    """Strictly validate the facts an SSH host returns (DSH's zod schema)."""
    if not isinstance(facts, Mapping):
        raise SshSandboxProtocolError(
            f"sandbox facts from SSH host must be an object, got {type(facts).__name__}"
        )
    normalized = _normalize_fact_keys(facts)
    argv = normalized["argv"]
    if not isinstance(argv, (list, tuple)) or not argv:
        raise SshSandboxProtocolError("sandbox argv must be a non-empty array")
    if not all(isinstance(item, str) and item for item in argv):
        raise SshSandboxProtocolError("sandbox argv entries must be non-empty strings")
    enforcement = normalized["enforcement"]
    if enforcement not in {"full", "partial"}:
        raise SshSandboxProtocolError(f"unknown sandbox enforcement: {enforcement!r}")
    signatures = normalized["denial_signatures"]
    if not isinstance(signatures, (list, tuple)) or not all(
        isinstance(item, str) for item in signatures
    ):
        raise SshSandboxProtocolError("denialSignatures must be an array of strings")
    rules = normalized["runner_failure_rules"]
    if not isinstance(rules, (list, tuple)):
        raise SshSandboxProtocolError("runnerFailureRules must be an array")
    normalized_rules = [_normalize_rule_keys(rule) for rule in rules]
    try:
        coerced_rules = coerce_runner_failure_rules(normalized_rules)
    except ValueError as exc:
        raise SshSandboxProtocolError(str(exc)) from exc
    return ConfinedArgv(
        argv=tuple(argv),
        enforcement=str(enforcement),
        denial_signatures=tuple(str(item) for item in signatures),
        runner_failure_rules=coerced_rules,
    )


def _check_signal(signal: Any) -> None:
    if signal is None:
        return
    thrower = getattr(signal, "throw_if_aborted", None)
    if callable(thrower):
        thrower()
        return
    if getattr(signal, "aborted", False) or getattr(signal, "is_set", lambda: False)():
        raise SshSandboxAborted("confinement request was aborted")


async def _invoke_transport(
    transport: object,
    payload: Mapping[str, Any],
    signal: Any,
) -> object:
    request = getattr(transport, "request", None)
    if request is None and callable(transport):
        request = transport
    if request is None:
        raise SshSandboxProtocolError(
            "SSH transport must expose request(capability, payload, signal=...) or be callable"
        )
    try:
        parameters = inspect.signature(request).parameters
    except (TypeError, ValueError):  # pragma: no cover - builtins/exotic callables
        parameters = {}
    if "signal" in parameters:
        result = request("sandbox", payload, signal=signal)
    else:
        result = request("sandbox", payload)
    if inspect.isawaitable(result):
        result = await result
    return result


class SshSandboxProvider:
    """``ctx.sandbox`` provider resolved on the SSH host.

    The provider never guesses at confinement locally: it forwards the exact
    argv and the resolved policy, then trusts only facts that pass
    :func:`validate_confined_facts`.  Every transport failure becomes
    :class:`~atlas.safety.shell_sandbox.SandboxUnavailableError`, mirroring DSH.
    """

    provider_name = "ssh"
    capability = "sandbox"

    def __init__(
        self,
        transport: object,
        *,
        default_mode: str | None = None,
        path_policy: RemotePosixPathPolicy | None = None,
    ) -> None:
        if default_mode is not None and default_mode not in SANDBOX_MODES:
            raise SandboxPolicyError(f"unknown sandbox mode: {default_mode!r}")
        self._transport = transport
        self._default_mode = default_mode
        self._path_policy = path_policy

    @property
    def default_mode(self) -> str | None:
        return self._default_mode

    @property
    def path_policy(self) -> RemotePosixPathPolicy | None:
        return self._path_policy

    def validate_policy(self, policy: SandboxExecutionPolicy) -> RemotePosixPathPolicy:
        """Validate the remote workspace and return the path policy."""
        if not isinstance(policy, SandboxExecutionPolicy):
            raise TypeError("SSH sandbox needs a SandboxExecutionPolicy")
        if policy.mode not in SANDBOX_MODES:
            raise SandboxPolicyError(f"unknown sandbox mode: {policy.mode!r}")
        validate_remote_workspace(policy.workspace_root)
        for root in policy.additional_writable_roots or ():
            if not is_execution_world_path(_normalize_remote_grant(root), windows=False):
                raise SandboxPolicyError(
                    f"ssh sandbox: writable root is not an absolute POSIX path: {root!r}"
                )
        return RemotePosixPathPolicy.from_execution_policy(policy)

    def check_remote_write(self, path: object, policy: SandboxExecutionPolicy, *,
                           base: str | None = None) -> str:
        return self.validate_policy(policy).check_write(path, base=base)

    def check_remote_read(self, path: object, policy: SandboxExecutionPolicy, *,
                          base: str | None = None) -> str:
        return self.validate_policy(policy).check_read(path, base=base)

    async def confine(
        self,
        argv: Sequence[str],
        policy: SandboxExecutionPolicy,
        signal: Any = None,
    ) -> ConfinedArgv:
        """Forward one confinement request and validate the host's facts."""
        if (
            not isinstance(argv, (list, tuple))
            or not argv
            or not all(isinstance(item, str) and item for item in argv)
        ):
            raise SshSandboxProtocolError("argv must be a non-empty sequence of non-empty strings")
        self.validate_policy(policy)
        _check_signal(signal)
        payload = {
            "argv": list(argv),
            "policy": {
                "mode": policy.mode,
                "workspaceRoot": validate_remote_workspace(policy.workspace_root),
                "additionalWritableRoots": [
                    normalize_remote_path(root)
                    for root in policy.additional_writable_roots or ()
                ],
            },
        }
        try:
            facts = await _invoke_transport(self._transport, payload, signal)
        except (SshSandboxDenied, SshSandboxProtocolError):
            raise
        except BaseException as error:
            _check_signal(signal)
            raise SandboxUnavailableError(policy.mode, str(error)) from error
        _check_signal(signal)
        try:
            return validate_confined_facts(facts)
        except SshSandboxProtocolError as error:
            # DSH wraps schema failures as unavailability: the host answered,
            # but not in a shape that can be trusted to confine anything.
            raise SandboxUnavailableError(
                policy.mode, f"invalid sandbox facts from SSH host: {error}"
            ) from error


def _runner_failure_rule_payload(rule: RunnerFailureRule) -> dict[str, Any]:
    """Round-trip helper for host implementations and tests."""
    payload: dict[str, Any] = {"fatalSignatures": list(rule.fatal_signatures)}
    if rule.allowed_exit_codes is not None:
        payload["allowedExitCodes"] = list(rule.allowed_exit_codes)
    if rule.informational_lines is not None:
        payload["informationalLines"] = list(rule.informational_lines)
    return payload
