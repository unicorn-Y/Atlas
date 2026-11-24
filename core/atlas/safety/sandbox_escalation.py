"""Sandbox escalation vocabulary, failure classification and platform probes.

Ported from DSH ``packages/sandbox/sandbox/src/{escalation,diagnostics}.ts`` and
``packages/sandbox/sandbox-local/src/{index,profiles}.ts`` (master
``2e39e704``).  This module is the one home for the pieces both enforcing tool
families (shell and filesystem) must agree on:

* the **strictly-wider ladder** (``read-only`` -> ``workspace-write`` ->
  ``danger-full-access``) and the argument pairing a tool schema cannot
  express (:func:`validate_escalation_args` / :func:`validate_escalation_mode`);
* the model-facing **denial marker** and escalation hint, so a policy denial is
  recognisable identically no matter which family produced it;
* the **failure taxonomy** of :mod:`atlas.safety.windows_acl_sandbox` and the
  POSIX runners: a *runner spawn failure* means the command never ran, a
  *policy denial* means confinement worked, and an *ACL preparation failure*
  means host state could not be built.  Mixing those up is how a retry loop
  starts: a model told "denied" retries with wider permissions, while the real
  fault was a broken runner that the retry cannot fix;
* the **platform profiles and functional probes** (``bwrap``, ``sandbox-exec``,
  and the Windows ACL restricted-token backend);
* Atlas' addition on top of DSH: a **structured denial diagnosis**
  (:class:`SandboxDiagnosis`) with ``category`` / ``blocked_path`` /
  ``can_escalate`` / ``suggested_fix``, returned to the agent alongside the
  error so it can choose between one sanctioned escalation retry and stopping.

Deliberate differences from DSH:

* Node's errno exceptions carry ``{code, path, syscall}``; Python raises
  ``OSError`` subclasses with ``errno`` and ``filename``.  :func:`is_runner_spawn_failure`
  accepts both shapes (dicts/objects with the Node fields, and real ``OSError``
  instances normalised from ``errno``/``filename``) but keeps DSH's attribution
  rules unchanged, including the independent "workdir must be usable" check.
* ``can_escalate`` is deliberately ``False`` for runner and ACL preparation
  failures.  DSH's free-text hints mention ``danger-full-access`` as an operator
  remedy there; a *model-driven* retry with ``sandbox_permissions`` re-runs the
  same broken runner and must not be encouraged.
"""

from __future__ import annotations

import errno
import inspect
import os
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from atlas.safety.sandbox_policy import SANDBOX_MODES, SandboxExecutionPolicy

__all__ = [
    "ACL_PREP_FAILURE",
    "BWRAP_DENIAL_SIGNATURES",
    "BWRAP_RUNNER_FAILURE_RULES",
    "ESCALATION_TARGETS",
    "POLICY_DENIAL",
    "RUNNER_COMMAND_DENIAL_SIGNATURES",
    "RUNNER_SPAWN_FAILURE",
    "SANDBOX_DENIAL_CATEGORIES",
    "SANDBOX_ESCALATION_ERROR_CODES",
    "SANDBOX_PREPARATION_ERROR_CODES",
    "SANDBOX_UNAVAILABLE",
    "SEATBELT_DENIAL_SIGNATURES",
    "SEATBELT_RUNNER_FAILURE_RULES",
    "WIDER_MODES",
    "WINDOWS_ACL_DENIAL_SIGNATURES",
    "WINDOWS_ACL_RUNNER_FAILURE_EXIT",
    "WINDOWS_ACL_RUNNER_FAILURE_RULES",
    "EscalationRequest",
    "RunnerFailureMatch",
    "RunnerFailureRule",
    "SandboxDiagnosis",
    "SandboxEscalationError",
    "SandboxInvalidRootError",
    "SandboxPreparationError",
    "SandboxUnavailableError",
    "acl_preparation_failure",
    "approve_escalation",
    "bwrap_profile_args",
    "canonical_path",
    "classify_approval_outcome",
    "classify_runner_failure",
    "classify_sandbox_error",
    "denial_diagnosis",
    "diagnose_acl_preparation_failure",
    "diagnose_policy_denial",
    "diagnose_process_result",
    "diagnose_runner_spawn_failure",
    "escalation_approval_payload",
    "escalation_display_reason",
    "escalation_hint_marker",
    "escalation_request_from_arguments",
    "is_confined_mode",
    "is_runner_spawn_failure",
    "is_usable_workdir",
    "matches_signature",
    "next_escalation_target",
    "probe_bwrap",
    "probe_seatbelt",
    "probe_windows_acl",
    "resolve_escalation_outcome",
    "runner_unavailable_diagnosis",
    "sandbox_denial_marker",
    "sandbox_permissions_description",
    "seatbelt_profile_args",
    "validate_escalation_args",
    "validate_escalation_mode",
    "workspace_writable_roots",
    "writable_roots",
]

# --- 1. escalation vocabulary ----------------------------------------------

#: Every :class:`SandboxEscalationError` code (DSH ``SANDBOX_ESCALATION_ERROR_CODES``):
#:
#: * ``INVALID_ARGUMENT`` -- the fields are unpaired, the justification is
#:   blank, or the target is not strictly wider than the call's effective mode;
#:   the model corrects the request.
#: * ``UNAVAILABLE`` -- the composition cannot ask for approval: no approval
#:   service, no calling agent, or no approval channel.
#: * ``REJECTED`` -- the user declined; the operation stays denied.
#: * ``CANCELLED`` -- the approval request ended without a decision while the
#:   call itself was not cancelled.
SANDBOX_ESCALATION_ERROR_CODES = (
    "SANDBOX_ESCALATION_INVALID_ARGUMENT",
    "SANDBOX_ESCALATION_UNAVAILABLE",
    "SANDBOX_ESCALATION_REJECTED",
    "SANDBOX_ESCALATION_CANCELLED",
)

INVALID_ARGUMENT = SANDBOX_ESCALATION_ERROR_CODES[0]
ESCALATION_UNAVAILABLE = SANDBOX_ESCALATION_ERROR_CODES[1]
ESCALATION_REJECTED = SANDBOX_ESCALATION_ERROR_CODES[2]
ESCALATION_CANCELLED = SANDBOX_ESCALATION_ERROR_CODES[3]

#: The strictly-wider table: what a call whose effective mode is the key may
#: escalate TO.  Checked at EXECUTION, never baked into a tool schema -- the
#: schema's enum is :data:`ESCALATION_TARGETS`, because schemas are
#: registry-global while the effective mode is per-call truth.
WIDER_MODES: Mapping[str, tuple[str, ...]] = {
    "read-only": ("workspace-write", "danger-full-access"),
    "workspace-write": ("danger-full-access",),
    "danger-full-access": (),
}

#: The closed escalation-target vocabulary -- every mode a call could ever
#: escalate TO (``read-only`` is the floor; nothing escalates to it).
ESCALATION_TARGETS = ("workspace-write", "danger-full-access")

#: Error code for a requested confined mode when no backend is usable.
SANDBOX_UNAVAILABLE = "SANDBOX_UNAVAILABLE"

#: Every :class:`SandboxPreparationError` code:
#:
#: * ``SANDBOX_PREPARATION_FAILED`` -- the provider could not set up host state
#:   the confined process needs, such as an ACL grant or a private temp
#:   directory; ``cause`` holds the platform failure.
#: * ``SANDBOX_INVALID_TEMP_ROOT`` -- the host temp root lies inside the
#:   workspace, so a private temp directory would inherit the workspace grant.
SANDBOX_PREPARATION_ERROR_CODES = (
    "SANDBOX_PREPARATION_FAILED",
    "SANDBOX_INVALID_TEMP_ROOT",
)
SANDBOX_PREPARATION_FAILED = SANDBOX_PREPARATION_ERROR_CODES[0]
SANDBOX_INVALID_TEMP_ROOT = SANDBOX_PREPARATION_ERROR_CODES[1]


class SandboxEscalationError(RuntimeError):
    """A ``sandbox_permissions`` request that did not produce a grant.

    Nothing executed when this is raised; ``code`` is the failure class
    consumers route on (see :data:`SANDBOX_ESCALATION_ERROR_CODES`).
    """

    def __init__(self, message: str, code: str = INVALID_ARGUMENT) -> None:
        if code not in SANDBOX_ESCALATION_ERROR_CODES:
            raise ValueError(f"unknown sandbox escalation error code: {code!r}")
        super().__init__(message)
        self.code = code


class SandboxPreparationError(RuntimeError):
    """Host preparation for an otherwise enforceable mode failed.

    The provider rolls back what it prepared before throwing, and the command
    never runs.  ``cause`` is the platform failure (or an ``ExceptionGroup`` of
    it and its cleanup failures) for infrastructure-error detail.
    """

    def __init__(
        self,
        message: str,
        code: str = SANDBOX_PREPARATION_FAILED,
        *,
        cause: BaseException | None = None,
    ) -> None:
        if code not in SANDBOX_PREPARATION_ERROR_CODES:
            raise ValueError(f"unknown sandbox preparation error code: {code!r}")
        super().__init__(message)
        self.code = code
        self.cause = cause


class SandboxUnavailableError(RuntimeError):
    """No backend can enforce the requested mode on this host (fail closed)."""

    def __init__(self, mode: str, detail: str | None = None) -> None:
        message = (
            f'sandbox mode "{mode}" is requested but no sandbox backend is usable '
            "on this host; refusing to run the command unconfined. Install "
            "bubblewrap or run a Landlock-enforcing kernel (Linux), ensure "
            "sandbox-exec is usable (macOS), or ensure the ACL restricted-token "
            "runner can start (Windows) -- otherwise switch the consumer to "
            "danger-full-access."
        )
        if detail is not None:
            message += f" Runner failure: {detail}"
        super().__init__(message)
        self.code = SANDBOX_UNAVAILABLE
        self.mode = mode


class SandboxInvalidRootError(RuntimeError):
    """A granted directory cannot be enforced without changing its spelling."""

    def __init__(
        self,
        path: str,
        detail: str,
        subject: str = "additional writable directory",
    ) -> None:
        super().__init__(f"Invalid {subject} {path!r}: {detail}")
        self.code = "SANDBOX_INVALID_ROOT"
        self.path = path


def validate_escalation_args(
    sandbox_permissions: str | None,
    justification: str | None,
) -> None:
    """Validate the escalation pairing a tool schema cannot express.

    ``sandbox_permissions`` and ``justification`` travel together -- an
    approval prompt without a reason, or a reason driving nothing, is a
    malformed ask -- and the justification must be a non-empty sentence.
    Raises :class:`SandboxEscalationError` ``SANDBOX_ESCALATION_INVALID_ARGUMENT``.
    """
    if sandbox_permissions is not None and justification is None:
        raise SandboxEscalationError(
            "invalid escalation: sandbox_permissions requires a justification",
            INVALID_ARGUMENT,
        )
    if justification is not None and sandbox_permissions is None:
        raise SandboxEscalationError(
            "invalid escalation: justification is only valid together with "
            "sandbox_permissions",
            INVALID_ARGUMENT,
        )
    if justification is not None and not justification.strip():
        raise SandboxEscalationError(
            "invalid justification: expected a non-empty sentence",
            INVALID_ARGUMENT,
        )


def validate_escalation_mode(
    requested_mode: str,
    effective_mode: str,
    *,
    subject: str = "command",
) -> str:
    """Return the granted mode for one escalation ask, or raise.

    Repeating the call's effective mode needs no approval and returns it.
    Anything that is not strictly wider raises
    ``SANDBOX_ESCALATION_INVALID_ARGUMENT`` before execution.
    """
    if requested_mode == effective_mode:
        return effective_mode
    if requested_mode not in WIDER_MODES.get(effective_mode, ()):
        raise SandboxEscalationError(
            f'sandbox escalation to "{requested_mode}" is not strictly wider '
            f'than this call\'s current "{effective_mode}" mode',
            INVALID_ARGUMENT,
        )
    return requested_mode


def sandbox_denial_marker(mode: str) -> str:
    """The model-facing denial marker (DSH ``sandboxDenialMarker``).

    Both enforcing families teach and report this one line, so the model
    recognises a policy denial identically whether the kernel refused a shell
    file effect or the filesystem fence refused a mutation.
    """
    return f"[sandbox: file access denied under {mode} mode]"


def escalation_hint_marker(subject: str) -> str:
    """The same-turn escalation hint that rides a denial.

    ``subject`` is the family's noun for the denied action (``command`` for
    shell, ``operation`` for a filesystem mutation).
    """
    return (
        f"[sandbox: escalation available -- retry this exact {subject} once with "
        "sandbox_permissions (the narrowest wider mode that suffices) + "
        "justification; the approval prompt asks the user]"
    )


def sandbox_permissions_description(subject: str) -> str:
    """The model-facing ``sandbox_permissions`` parameter description."""
    return (
        "The narrowest wider sandbox mode for a one-shot retry of the exact "
        f"{subject} the sandbox just denied; the retry asks the user for approval."
    )


def escalation_display_reason(mode: str, justification: str) -> dict[str, str]:
    """Localised approval text (DSH ``escalationDisplayReason``).

    The audit reason stays verbatim English; this dictionary is for the UI.
    """
    return {
        "en": f"Allow this operation with {mode} permissions: {justification}",
        "zh": f"允许本次操作使用 {mode} 权限：{justification}",
        "ja": f"{mode} 権限でこの操作を許可します：{justification}",
        "es": f"Permitir esta operación con permisos {mode}: {justification}",
        "fr": f"Autoriser cette opération avec les permissions {mode} : {justification}",
        "de": f"Diesen Vorgang mit {mode}-Berechtigungen zulassen: {justification}",
        "ru": f"Разрешить эту операцию с правами {mode}: {justification}",
        "pt": f"Permitir esta operação com permissões {mode}: {justification}",
    }


@dataclass(frozen=True)
class EscalationRequest:
    """One escalation ask, as the approval layer consumes it.

    This is the structured result :func:`escalation_request_from_arguments`
    produces and :func:`escalation_approval_payload` renders for an existing
    approval channel; it deliberately does not call the approval service.
    """

    requested_mode: str
    justification: str
    effective_mode: str
    subject: str = "command"

    def as_dict(self) -> dict[str, Any]:
        return {
            "sandbox_permissions": self.requested_mode,
            "justification": self.justification,
            "effective_mode": self.effective_mode,
            "subject": self.subject,
        }


def escalation_request_from_arguments(
    arguments: Mapping[str, Any],
    *,
    effective_mode: str,
    subject: str = "command",
) -> EscalationRequest | None:
    """Validate one tool call's escalation fields into a request, or ``None``.

    ``None`` means the call asked for no escalation.  Raises
    :class:`SandboxEscalationError` for a malformed or non-widening ask, so the
    caller can surface the model-facing message without executing anything.
    """
    if not isinstance(arguments, Mapping):
        raise SandboxEscalationError(
            "invalid escalation: sandbox_permissions request must be an object",
            INVALID_ARGUMENT,
        )
    permissions = arguments.get("sandbox_permissions")
    justification = arguments.get("justification")
    if permissions is None and justification is None:
        return None
    if not isinstance(permissions, str):
        raise SandboxEscalationError(
            "invalid escalation: sandbox_permissions must be a mode string",
            INVALID_ARGUMENT,
        )
    if justification is not None and not isinstance(justification, str):
        raise SandboxEscalationError(
            "invalid justification: expected a non-empty sentence",
            INVALID_ARGUMENT,
        )
    validate_escalation_args(permissions, justification)
    granted = validate_escalation_mode(permissions, effective_mode, subject=subject)
    return EscalationRequest(
        requested_mode=granted,
        justification=(justification or "").strip()[:4000],
        effective_mode=effective_mode,
        subject=subject,
    )


def escalation_approval_payload(
    request: EscalationRequest,
    *,
    tool_name: str,
    call_id: str,
) -> dict[str, Any]:
    """The approval-channel payload for one escalation request.

    Shaped for the existing Atlas approval seam (``atlas.approval_outcome``):
    it carries the verbatim audit reason, the localised display reason, the
    mode, and Atlas' one-shot marker so the channel cannot turn this into a
    standing grant.
    """
    return {
        "tool_name": str(tool_name),
        "call_id": str(call_id),
        "sandbox_permissions": request.requested_mode,
        "justification": request.justification,
        "_approval_reason": (
            f"escalate sandbox to {request.requested_mode}: {request.justification}"
        ),
        "_approval_no_always": True,
        "display_reason": escalation_display_reason(
            request.requested_mode, request.justification
        ),
    }


def classify_approval_outcome(value: Any) -> str:
    """Normalise any approval answer onto the closed escalation outcome set.

    Atlas' :mod:`atlas.approval_outcome` already speaks the DSH vocabulary
    (``allowed-once`` / ``rejected`` / ``cancelled`` / ``unavailable``); this is
    the single import point so callers here cannot re-implement ``== "allow"``.
    """
    from atlas.approval_outcome import normalize

    return normalize(value)


def resolve_escalation_outcome(
    request: EscalationRequest,
    outcome: Any,
) -> str:
    """Consume one approval outcome and return the granted mode, or raise.

    ``allowed-once`` is the only grant; every other answer throws
    :class:`SandboxEscalationError` with the matching code, so a caller cannot
    accidentally execute after a refusal.
    """
    normalized = classify_approval_outcome(outcome)
    if normalized == "allowed-once":
        return request.requested_mode
    if normalized == "rejected":
        raise SandboxEscalationError(
            f'the user rejected escalating this {request.subject} to '
            f'"{request.requested_mode}"; it stays denied, so stop and explain '
            "instead of working around it",
            ESCALATION_REJECTED,
        )
    if normalized == "cancelled":
        raise SandboxEscalationError(
            f'approval for escalating to "{request.requested_mode}" was cancelled',
            ESCALATION_CANCELLED,
        )
    raise SandboxEscalationError(
        f'sandbox escalation to "{request.requested_mode}" requires approval, '
        "but no approval channel is available",
        ESCALATION_UNAVAILABLE,
    )


async def approve_escalation(
    request: EscalationRequest,
    *,
    approver: Any | None,
    agent: Any | None = None,
    call_id: str = "",
    tool_name: str = "",
    signal: Any = None,
) -> str:
    """Resolve a ``sandbox_permissions`` request before execution (DSH port).

    Mirror of DSH ``approveEscalation``: repeating the call's effective mode
    returns it without approval; only a strictly wider mode may be granted, and
    only by a one-shot approval.  Nothing executes before this returns.

    ``approver`` is the approval channel: either an object exposing
    ``request(payload)`` or a plain callable.  The payload is the shape
    :func:`escalation_approval_payload` renders plus the risk/operation keys the
    Atlas approval service grades on.  Any non-grant outcome raises
    :class:`SandboxEscalationError`, so a caller cannot accidentally execute.
    """
    mode = request.requested_mode
    if mode == request.effective_mode:
        return request.effective_mode
    if mode not in WIDER_MODES.get(request.effective_mode, ()):
        raise SandboxEscalationError(
            f'sandbox escalation to "{mode}" is not strictly wider than this '
            f'call\'s current "{request.effective_mode}" mode',
            INVALID_ARGUMENT,
        )
    if approver is None:
        raise SandboxEscalationError(
            f'sandbox escalation to "{mode}" requires approval, but no approval '
            "service is composed",
            ESCALATION_UNAVAILABLE,
        )
    # DSH fails closed when the call has no agent to route the ask through; an
    # adapter that is already agent-bound passes itself here.
    if agent is None:
        raise SandboxEscalationError(
            f'sandbox escalation to "{mode}" requires approval, but the call has '
            "no agent to route it through",
            ESCALATION_UNAVAILABLE,
        )
    _check_abort_signal(signal)
    payload = escalation_approval_payload(request, tool_name=tool_name, call_id=call_id)
    payload.update({
        "agent": agent,
        "risk": "critical",
        "operation": "sandbox_escalation",
        "arguments": {
            "sandbox_permissions": mode,
            "justification": request.justification,
        },
        "reason": payload["_approval_reason"],
    })
    ask = getattr(approver, "request", None)
    try:
        response = ask(payload) if callable(ask) else approver(payload)
        if inspect.isawaitable(response):
            response = await response
    except (SandboxEscalationError, SandboxUnavailableError):
        raise
    except BaseException as error:
        _check_abort_signal(signal)
        raise SandboxEscalationError(
            f'approval for escalating to "{mode}" failed: {type(error).__name__}: {error}',
            ESCALATION_UNAVAILABLE,
        ) from error
    _check_abort_signal(signal)
    outcome = classify_approval_outcome(response)
    if outcome == "cancelled":
        # DSH rethrows the call's own cancellation so the registry records an
        # abort rather than a refusal.
        _check_abort_signal(signal)
    return resolve_escalation_outcome(request, response)


def _check_abort_signal(signal: Any) -> None:
    """Raise when the call's cancellation signal is set (DSH ``throwIfAborted``)."""
    if signal is None:
        return
    thrower = getattr(signal, "throw_if_aborted", None)
    if callable(thrower):
        thrower()
        return
    if getattr(signal, "aborted", False) or getattr(signal, "is_set", lambda: False)():
        raise SandboxEscalationError("approval request was aborted", ESCALATION_CANCELLED)


# --- 2. runner / denial diagnostics (DSH diagnostics.ts) ---------------------

#: Node-local spawn codes proven to identify executable resolution or
#: permission failure.
_EXECUTABLE_SPAWN_CODES = frozenset({"EACCES", "ENOENT"})

_ERRNO_SPAWN_CODES = {
    errno.ENOENT: "ENOENT",
    errno.EACCES: "EACCES",
}


@dataclass(frozen=True)
class RunnerFailureRule:
    """Evidence that a runner failed before executing the wrapped command.

    A consumer first applies ``allowed_exit_codes`` when present, removes
    ``informational_lines`` by case-insensitive exact line equality, then
    matches ``fatal_signatures`` case-insensitively within each remaining
    stderr line.  Exit status alone never proves runner failure.
    """

    fatal_signatures: tuple[str, ...]
    allowed_exit_codes: tuple[int, ...] | None = None
    informational_lines: tuple[str, ...] = ()


@dataclass(frozen=True)
class RunnerFailureMatch:
    """The first stderr line that matched a fatal runner signature."""

    detail: str


def _rule_field(rule: Any, name: str, default: Any) -> Any:
    """Read one structured-rule field from a dataclass or a mapping."""
    if isinstance(rule, Mapping):
        return rule.get(name, default)
    return getattr(rule, name, default)


def is_usable_workdir(path: object) -> bool:
    """Whether the caller-owned spawn cwd can be entered (DSH ``isUsableWorkdir``)."""
    try:
        if not isinstance(path, (str, bytes, os.PathLike)) or not path:
            return False
        if not stat.S_ISDIR(os.stat(path).st_mode):
            return False
        return os.access(path, os.X_OK)
    except (OSError, TypeError, ValueError):
        return False


def _spawn_evidence(
    error: object,
    runner_program: str,
) -> tuple[str | None, str | None, str | None]:
    """Normalise a Node-shaped or Python-shaped spawn rejection.

    Returns ``(code, path, syscall)``.  A Node ``error`` (mapping or object)
    keeps its fields verbatim; an ``OSError`` is translated from
    ``errno``/``filename`` and given the ``spawn <runner>`` syscall the kernel
    call would have carried.  Only executable-resolution codes survive here.
    """
    code: Any = _rule_field(error, "code", None)
    path: Any = _rule_field(error, "path", None)
    syscall: Any = _rule_field(error, "syscall", None)
    if code is not None:
        return (
            code if isinstance(code, str) else None,
            path if isinstance(path, str) else None,
            syscall if isinstance(syscall, str) else None,
        )
    if not isinstance(error, OSError):
        return (None, None, None)
    code = _ERRNO_SPAWN_CODES.get(error.errno)
    if code is None:
        return (None, None, None)
    filename = error.filename
    path = os.fspath(filename) if filename is not None else None
    # Python exposes no syscall field; the caller's spawn either named the
    # runner (a resolution failure for argv[0]) or let the OS resolve it.
    exact = f"spawn {runner_program}"
    syscall = exact if path is None or path == runner_program else "spawn"
    return (code, path, syscall)


def is_runner_spawn_failure(
    error: object,
    runner_program: str | None,
    workdir: object,
) -> bool:
    """Attribute only failures that identify the runner executable itself.

    A supplied error path must exactly identify the runner; without one, the
    syscall must.  With a usable cwd, ``ENOENT``/``EACCES`` describe resolution
    or execute permission for that argv[0] or its shebang interpreter, and for
    nothing else -- a missing *input file* opened by the child, or a policy
    denial inside a command that did run, never qualifies.
    """
    if runner_program is None or not is_usable_workdir(workdir):
        return False
    if error is None:
        return False
    code, path, syscall = _spawn_evidence(error, runner_program)
    if code is None or code not in _EXECUTABLE_SPAWN_CODES:
        return False
    if not isinstance(syscall, str):
        return False
    exact_syscall = f"spawn {runner_program}"
    if path is None:
        return syscall == exact_syscall
    if not path or path != runner_program:
        return False
    return syscall in ("spawn", exact_syscall)


def classify_runner_failure(
    exit_code: int | None,
    stderr: str,
    rules: Sequence[Any],
) -> RunnerFailureMatch | None:
    """Classify one settled process against the backend's runner-failure rules.

    Each rule requires a nonzero exit, its optional exit-code gate, and a fatal
    signature on one stderr line after exact informational lines are excluded.
    ``None`` means the evidence is insufficient -- in particular, a nonzero
    exit for the *wrapped command* is not runner failure evidence.
    """
    if exit_code is None or exit_code == 0:
        return None
    text = stderr if isinstance(stderr, str) else ""
    lines = re.split(r"\r?\n", text)
    for rule in rules:
        allowed = _rule_field(rule, "allowed_exit_codes", None)
        if allowed is not None and exit_code not in tuple(allowed):
            continue
        informational = {
            str(line).lower()
            for line in (_rule_field(rule, "informational_lines", ()) or ())
        }
        signatures = [
            str(signature).lower()
            for signature in (_rule_field(rule, "fatal_signatures", ()) or ())
            if str(signature).strip()
        ]
        if not signatures:
            continue
        for line in lines:
            lowered = line.lower()
            if lowered in informational:
                continue
            if any(signature in lowered for signature in signatures):
                return RunnerFailureMatch(detail=line)
    return None


def matches_signature(
    exit_code: int | None,
    stderr: str,
    signatures: Sequence[str],
) -> bool:
    """Match a non-zero exit against case-insensitive stderr signatures."""
    if exit_code is None or exit_code == 0:
        return False
    text = stderr if isinstance(stderr, str) else ""
    lowered = text.lower()
    return any(str(signature).lower() in lowered for signature in signatures if signature)


# --- 3. ACL preparation failures (DSH sandbox-local aclPreparationFailure) ---

def acl_preparation_failure(
    step: str,
    error: BaseException,
    cleanup_failures: Sequence[BaseException] = (),
) -> SandboxPreparationError:
    """Build the coded preparation failure for one failed ACL step.

    Returns the exception instead of raising so a caller can attach its own
    ``raise ... from error`` while keeping the platform failure as ``cause``.
    """
    failed = f"{step} failed" if not cleanup_failures else (
        f"{step} failed and its cleanup also failed"
    )
    message = (
        f"sandbox-local: windows-acl {failed}: {error}. The command did not run; "
        "check that the current user can change permissions on the workspace and "
        "temp directories, or run with danger-full-access."
    )
    cause: BaseException = error
    if cleanup_failures:
        try:
            cause = ExceptionGroup(
                f"sandbox-local windows-acl {failed}",
                [error, *cleanup_failures],
            )
        except TypeError:  # pragma: no cover - non-exception cleanup values
            cause = error
    return SandboxPreparationError(message, SANDBOX_PREPARATION_FAILED, cause=cause)


# --- 4. platform profiles (DSH sandbox-local profiles.ts) -------------------

def canonical_path(path: str) -> str:
    """Resolve a grant to the path the enforcement layer actually compares.

    Falls back to the spelling as-is when resolution fails (a missing root
    matches nothing until it exists -- inventing a fallback would grant a path
    the caller never named).
    """
    try:
        return os.path.realpath(os.fspath(path))
    except (OSError, TypeError, ValueError):
        return os.fspath(path)


def _policy_field(policy: Any, name: str, default: Any) -> Any:
    if isinstance(policy, Mapping):
        return policy.get(name, default)
    return getattr(policy, name, default)


def _additional_root(path: str) -> str:
    """Resolve one explicit grant, rejecting aliases and non-directories."""
    try:
        physical = canonical_path(path)
        directory = stat.S_ISDIR(os.stat(physical).st_mode)
    except (OSError, TypeError, ValueError) as exc:
        raise SandboxInvalidRootError(path, f"cannot read the directory: {exc}") from exc
    if not directory:
        raise SandboxInvalidRootError(path, "expected an existing directory")
    spelled = os.path.abspath(os.fspath(path))
    if os.path.normcase(spelled) != os.path.normcase(physical):
        raise SandboxInvalidRootError(
            path,
            f"use the physical directory path {physical!r}; symlinked grants are "
            "not supported",
        )
    return physical


def workspace_writable_roots(policy: Any) -> list[str]:
    """The workspace-owned writable roots as a canonical, deduplicated list.

    Empty under ``read-only``; under ``workspace-write`` the canonical workspace
    root plus every validated explicit extra directory.
    """
    mode = _policy_field(policy, "mode", None)
    if mode != "workspace-write":
        return []
    extra = _policy_field(policy, "additional_writable_roots", None) or ()
    roots = [canonical_path(_policy_field(policy, "workspace_root", ""))]
    roots.extend(_additional_root(str(root)) for root in extra)
    return list(dict.fromkeys(roots))


def writable_roots(policy: Any) -> list[str]:
    """The roots one confined execution may WRITE under (POSIX dialects).

    ``read-only`` allows nothing; ``workspace-write`` allows the workspace-owned
    roots plus the host ``/tmp`` and the per-user temp dir.  Only the bwrap and
    Seatbelt profile builders consume this.
    """
    if _policy_field(policy, "mode", None) != "workspace-write":
        return []
    roots = [
        *workspace_writable_roots(policy),
        canonical_path("/tmp"),
        canonical_path(tempfile.gettempdir()),
    ]
    return list(dict.fromkeys(roots))


def _sbpl_string(path: str) -> str:
    """Quote one path as an SBPL string literal."""
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def bwrap_profile_args(policy: Any) -> list[str]:
    """Build the bwrap profile arguments for one file-effect policy."""
    args = [
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--unshare-pid",
        "--proc", "/proc",
        "--die-with-parent",
    ]
    if _policy_field(policy, "mode", None) == "workspace-write":
        args.extend(["--tmpfs", "/tmp"])
        for root in workspace_writable_roots(policy):
            args.extend(["--bind", root, root])
    return args


def seatbelt_profile_args(policy: Any) -> list[str]:
    """Build the sandbox-exec arguments and SBPL profile for one policy."""
    forms = [
        "(version 1)",
        "(allow default)",
        "(deny file-write*)",
        f"(allow file-write* (literal {_sbpl_string('/dev/null')}))",
    ]
    roots = writable_roots(policy)
    if roots:
        subpaths = " ".join(f"(subpath {_sbpl_string(root)})" for root in roots)
        forms.append(f"(allow file-write* {subpaths})")
    return ["-p", " ".join(forms)]


# --- 5. functional probes ---------------------------------------------------

def _assert_positive_finite(name: str, value: object) -> float:
    """A probe bound must be positive and finite, or the probe is unbounded."""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"sandbox-local: {name} must be a positive finite number") from exc
    if number != number or number in (float("inf"), float("-inf")) or number <= 0:
        raise ValueError(f"sandbox-local: {name} must be a positive finite number")
    return number


def _probe_status(
    argv: Sequence[str],
    timeout_ms: float,
    spawn: Any,
) -> bool:
    """Run one functional probe; any failure means ``unusable`` (never raises)."""
    try:
        completed = spawn(
            list(argv),
            timeout=timeout_ms / 1000.0,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError, TypeError, ValueError):
        return False
    return getattr(completed, "returncode", None) == 0


def probe_bwrap(timeout_ms: float = 5000, *, spawn: Any = subprocess.run) -> bool:
    """Probe whether ``bwrap`` can create the ``read-only`` profile.

    Exit 0 means the kernel accepted the profile and ran ``true`` under it; a
    missing binary fails the spawn and probes ``unusable``.
    """
    timeout = _assert_positive_finite("timeout_ms", timeout_ms)
    policy = SandboxExecutionPolicy("read-only", "/")
    return _probe_status(
        ["bwrap", *bwrap_profile_args(policy), "--", "true"], timeout, spawn
    )


def probe_seatbelt(
    seatbelt_exec: str = "sandbox-exec",
    timeout_ms: float = 5000,
    *,
    spawn: Any = subprocess.run,
) -> bool:
    """Apply the real ``read-only`` SBPL profile through ``sandbox-exec``.

    ``sandbox-exec`` exits non-zero when ``sandbox_init`` refuses the profile,
    so exit 0 is kernel-accepted evidence, not merely "the binary exists".
    """
    timeout = _assert_positive_finite("timeout_ms", timeout_ms)
    policy = SandboxExecutionPolicy("read-only", "/")
    return _probe_status(
        [seatbelt_exec, *seatbelt_profile_args(policy), "--", "true"], timeout, spawn
    )


def probe_windows_acl(
    runner_invocation: Sequence[str] | None = None,
    timeout_ms: float = 5000,
    *,
    spawn: Any = subprocess.run,
) -> bool:
    """Functional probe for the Windows ACL restricted-token backend.

    With ``runner_invocation`` (an external runner argv prefix, DSH-style) the
    probe spawns that runner in ``read-only`` mode around ``cmd /c exit 0``.
    Without it, the probe exercises Atlas' in-process truth source
    (:class:`atlas.safety.windows_acl_sandbox.AclSandbox`): create the
    restricted token, spawn ``cmd.exe /c exit 0`` under it, and require exit 0.
    A missing backend, a refused token, or a failed spawn all answer ``False``.
    """
    timeout = _assert_positive_finite("timeout_ms", timeout_ms)
    if runner_invocation is not None:
        invocation = [str(part) for part in runner_invocation]
        if not invocation or not invocation[0]:
            return False
        return _probe_status(
            [
                *invocation,
                "--workspace", tempfile.gettempdir(),
                "--temp", tempfile.gettempdir(),
                "--mode", "read-only",
                "--", "cmd", "/c", "exit", "0",
            ],
            timeout,
            spawn,
        )
    if sys.platform != "win32":
        return False
    sandbox = None
    try:
        from atlas.safety.windows_acl_sandbox import AclSandbox

        sandbox = AclSandbox(writable_dirs=[], mode="read-only")
        sandbox.init()
        child = sandbox.spawn("cmd.exe", ["/d", "/s", "/c", "exit 0"])
        return child.wait(timeout).exit_code == 0
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError,
            AssertionError):
        # a probe answers yes/no, never raises
        return False
    finally:
        if sandbox is not None:
            try:
                sandbox.dispose()
            except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
                # a probe never raises on cleanup
                pass


# --- 6. backend dialects (DSH sandbox-local DENIAL_SIGNATURES/RULES) --------

WINDOWS_ACL_RUNNER_FAILURE_EXIT = 127

#: pwsh/.NET: "Access to the path '...' is denied."; cmd: "Access is denied.";
#: Node EACCES: "permission denied"; EPERM: "operation not permitted".
#:
#: Atlas addition: cmd and .NET localize their denial text with the OS UI
#: language.  Atlas ships on Chinese Windows, where cmd prints "拒绝访问。" and
#: .NET prints "对路径…的访问被拒绝。"; without these the boundary still works but
#: the denial is unclassifiable and would look like a plain command failure, so
#: the model would neither get the denial marker nor the sanctioned retry.
#: Runner-failure rules are matched FIRST, so a localized runner message can
#: never be pulled into this dialect.
WINDOWS_ACL_DENIAL_SIGNATURES = (
    "access is denied",
    "access to the path",
    "permission denied",
    "operation not permitted",
    "拒绝访问",            # cmd "拒绝访问。"
    "访问被拒绝",          # .NET "对路径…的访问被拒绝。"
    "アクセスが拒否されました",  # ja
    "zugriff verweigert",      # de
    "accès refusé",            # fr
    "acceso denegado",         # es
    "отказано в доступе",      # ru
    "acesso negado",           # pt
)

#: The windows-acl runner prints ``windows-acl-run: <detail>`` on every
#: runner-side failure and exits 127; the exit gate keeps a confined command
#: that merely PRINTS the signature from ever being misread as "did not run".
WINDOWS_ACL_RUNNER_FAILURE_RULES = (
    RunnerFailureRule(
        fatal_signatures=("windows-acl-run: ",),
        allowed_exit_codes=(WINDOWS_ACL_RUNNER_FAILURE_EXIT,),
    ),
)

BWRAP_DENIAL_SIGNATURES = ("read-only file system",)
BWRAP_RUNNER_FAILURE_RULES = (
    RunnerFailureRule(fatal_signatures=("bwrap: ",)),
)

SEATBELT_DENIAL_SIGNATURES = ("operation not permitted",)
SEATBELT_RUNNER_FAILURE_RULES = (
    RunnerFailureRule(fatal_signatures=("sandbox-exec: ",)),
)

RUNNER_COMMAND_DENIAL_SIGNATURES = ("read-only file system", "permission denied")


# --- 7. structured denial diagnosis (Atlas addition) -----------------------

POLICY_DENIAL = "policy_denial"
RUNNER_SPAWN_FAILURE = "runner_spawn_failure"
ACL_PREP_FAILURE = "acl_prep_failure"

#: The closed diagnosis vocabulary.  A caller can route on ``category`` alone:
#: only :data:`POLICY_DENIAL` is retry-able with ``sandbox_permissions``.
SANDBOX_DENIAL_CATEGORIES = (POLICY_DENIAL, RUNNER_SPAWN_FAILURE, ACL_PREP_FAILURE)

SUGGESTED_FIX_POLICY = (
    "retry this exact {subject} once with sandbox_permissions={target} plus a "
    "one-sentence justification; the approval prompt asks the user"
)
SUGGESTED_FIX_RUNNER = (
    "the sandbox runner could not start, so the command never ran: repair or "
    "install the runner (bubblewrap / Landlock / sandbox-exec / the Windows ACL "
    "restricted-token backend), or switch the consumer to danger-full-access; "
    "retrying with sandbox_permissions re-runs the same broken runner and cannot "
    "fix it"
)
SUGGESTED_FIX_ACL = (
    "the Windows ACL grants could not be prepared, so the command did not run: "
    "fix WRITE_OWNER/WRITE_DAC on the workspace and temp directories (or move the "
    "temp root outside the workspace), or switch the consumer to "
    "danger-full-access; retrying with sandbox_permissions cannot fix this"
)


def next_escalation_target(mode: str, requested: str | None = None) -> str | None:
    """The narrowest wider mode that could satisfy a denied call.

    ``None`` under ``danger-full-access`` (nothing is wider) or an unknown mode.
    """
    targets = WIDER_MODES.get(mode, ())
    if not targets:
        return None
    if requested is not None and requested in targets:
        return requested
    return targets[0]


@dataclass(frozen=True)
class SandboxDiagnosis:
    """A structured denial report an agent can consume without guessing.

    ``category`` is one of :data:`SANDBOX_DENIAL_CATEGORIES`, ``blocked_path``
    names the path the failure is attributed to (when one is known),
    ``can_escalate`` says whether one ``sandbox_permissions`` retry is the
    sanctioned next move, and ``suggested_fix`` is the one sentence to act on.
    """

    category: str
    blocked_path: str | None
    can_escalate: bool
    suggested_fix: str
    detail: str = ""
    mode: str | None = None
    escalation_target: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "blocked_path": self.blocked_path,
            "can_escalate": self.can_escalate,
            "suggested_fix": self.suggested_fix,
            "detail": self.detail,
            "mode": self.mode,
            "escalation_target": self.escalation_target,
        }


def _policy_denial_diagnosis(
    *,
    mode: str | None,
    blocked_path: str | None,
    detail: str,
    requested_mode: str | None = None,
    subject: str = "command",
) -> SandboxDiagnosis:
    target = next_escalation_target(mode or "", requested_mode)
    return SandboxDiagnosis(
        category=POLICY_DENIAL,
        blocked_path=blocked_path,
        can_escalate=target is not None,
        suggested_fix=(
            SUGGESTED_FIX_POLICY.format(subject=subject, target=target)
            if target is not None
            else "no wider mode exists for this call; retrying with sandbox_permissions "
                 "cannot widen anything -- inspect the command's own error"
        ),
        detail=detail,
        mode=mode,
        escalation_target=target,
    )


def denial_diagnosis(
    *,
    mode: str,
    blocked_path: str | None,
    detail: str,
    subject: str = "operation",
    requested_mode: str | None = None,
) -> SandboxDiagnosis:
    """Build a policy-denial diagnosis from a raised fence refusal.

    A filesystem fence refuses *before* a process exists, so there is no exit
    code or stderr to match; the refusal itself is the evidence.  Under
    ``danger-full-access`` nothing is wider, so ``can_escalate`` stays False.
    """
    return _policy_denial_diagnosis(
        mode=mode,
        blocked_path=blocked_path,
        detail=detail,
        requested_mode=requested_mode,
        subject=subject,
    )


def diagnose_policy_denial(
    exit_code: int | None,
    stderr: str,
    *,
    mode: str,
    denial_signatures: Sequence[str] = WINDOWS_ACL_DENIAL_SIGNATURES,
    blocked_path: str | None = None,
    requested_mode: str | None = None,
    subject: str = "command",
) -> SandboxDiagnosis | None:
    """Diagnose a *confined child* exit as a policy denial, or ``None``.

    Requires a nonzero exit **and** one of the backend's denial signatures.  A
    plain command failure (no signature) stays undiagnosed: calling it a policy
    denial would invite a pointless escalation.  ``danger-full-access`` is not a
    confining mode, so nothing there can be a sandbox policy denial.
    """
    if mode == "danger-full-access":
        return None
    if not matches_signature(exit_code, stderr, denial_signatures):
        return None
    line = next(
        (raw for raw in re.split(r"\r?\n", stderr or "") if raw.strip()),
        "",
    )
    return _policy_denial_diagnosis(
        mode=mode,
        blocked_path=blocked_path,
        detail=line.strip(),
        requested_mode=requested_mode,
        subject=subject,
    )


def diagnose_runner_spawn_failure(
    error: object,
    *,
    runner_program: str | None,
    workdir: object,
    mode: str | None = None,
    blocked_path: str | None = None,
) -> SandboxDiagnosis | None:
    """Diagnose a spawn rejection as runner failure, or ``None``.

    The attribution rules are :func:`is_runner_spawn_failure`'s; a rejection
    that does not name the runner stays undiagnosed so a caller cannot report
    "runner broken" for a missing input file.
    """
    if not is_runner_spawn_failure(error, runner_program, workdir):
        return None
    return SandboxDiagnosis(
        category=RUNNER_SPAWN_FAILURE,
        blocked_path=blocked_path or runner_program,
        can_escalate=False,
        suggested_fix=SUGGESTED_FIX_RUNNER,
        detail=f"{type(error).__name__}: {error}",
        mode=mode,
    )


def runner_unavailable_diagnosis(
    detail: str,
    *,
    mode: str | None = None,
    blocked_path: str | None = None,
) -> SandboxDiagnosis:
    """Diagnose a backend that reported itself unusable (fail-closed path)."""
    return SandboxDiagnosis(
        category=RUNNER_SPAWN_FAILURE,
        blocked_path=blocked_path,
        can_escalate=False,
        suggested_fix=SUGGESTED_FIX_RUNNER,
        detail=str(detail),
        mode=mode,
    )


def diagnose_acl_preparation_failure(
    error: BaseException,
    *,
    mode: str | None = None,
    blocked_path: str | None = None,
) -> SandboxDiagnosis:
    """Diagnose a failed ACL grant / temp setup as ``acl_prep_failure``."""
    return SandboxDiagnosis(
        category=ACL_PREP_FAILURE,
        blocked_path=blocked_path,
        can_escalate=False,
        suggested_fix=SUGGESTED_FIX_ACL,
        detail=f"{type(error).__name__}: {error}",
        mode=mode,
    )


def diagnose_process_result(
    exit_code: int | None,
    stderr: str,
    *,
    mode: str,
    denial_signatures: Sequence[str] = WINDOWS_ACL_DENIAL_SIGNATURES,
    runner_failure_rules: Sequence[Any] = WINDOWS_ACL_RUNNER_FAILURE_RULES,
    blocked_path: str | None = None,
    requested_mode: str | None = None,
    subject: str = "command",
) -> SandboxDiagnosis | None:
    """Classify one settled confined process, runner failure first.

    Order is load-bearing (DSH): a matching runner failure means the command
    never ran, while a denial means confinement worked and blocked it.  A
    runner that fails *and* prints a denial-looking line must not be reported
    as a policy denial, or the model retries an escalation that cannot work.
    """
    runner = classify_runner_failure(exit_code, stderr, runner_failure_rules)
    if runner is not None:
        return SandboxDiagnosis(
            category=RUNNER_SPAWN_FAILURE,
            blocked_path=blocked_path,
            can_escalate=False,
            suggested_fix=SUGGESTED_FIX_RUNNER,
            detail=runner.detail.strip(),
            mode=mode,
        )
    return diagnose_policy_denial(
        exit_code,
        stderr,
        mode=mode,
        denial_signatures=denial_signatures,
        blocked_path=blocked_path,
        requested_mode=requested_mode,
        subject=subject,
    )


def classify_sandbox_error(
    error: object,
    *,
    mode: str | None = None,
    runner_program: str | None = None,
    workdir: object = None,
    blocked_path: str | None = None,
) -> SandboxDiagnosis | None:
    """Route a raised sandbox exception to one of the three categories.

    Preparation errors and unavailable backends are explicit classes; a raw
    spawn rejection is attributed only when it names the runner.  ``None``
    means "not a sandbox-category failure" and the caller should re-raise.
    """
    if isinstance(error, SandboxPreparationError):
        return diagnose_acl_preparation_failure(
            error, mode=mode, blocked_path=blocked_path
        )
    if isinstance(error, SandboxUnavailableError):
        return runner_unavailable_diagnosis(
            str(error), mode=mode, blocked_path=blocked_path
        )
    return diagnose_runner_spawn_failure(
        error,
        runner_program=runner_program,
        workdir=workdir,
        mode=mode,
        blocked_path=blocked_path,
    )


def is_confined_mode(mode: str) -> bool:
    """Whether *mode* is a confining (non-``danger-full-access``) mode."""
    return mode in SANDBOX_MODES and mode != "danger-full-access"
