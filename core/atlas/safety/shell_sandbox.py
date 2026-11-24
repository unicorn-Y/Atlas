"""Sandbox-consuming shell executors and pre-spawn risk precheck.

Ported from DSH ``packages/shell/pwsh-sandbox`` and
``packages/shell/bash-sandbox`` (master ``2e39e704``): the sandbox-result
classification dialect (``classifyDenial``, ``classifyRunnerFailure``,
``isRunnerSpawnFailure``, ``matchesSignature``), the executor policy plumbing
(per-call policy resolution, confined argv hand-off, per-process facts) and the
workdir validation the local executors imply.

What this module does **not** do is spawn processes.  An executor here assembles
the exact argv/environment, validates the workdir, asks the configured
``confine`` provider for the confined argv, and returns a plan; the existing
execution layer passes its own spawn callable to :meth:`execute` when it wants
the result decorated.  That keeps the security decisions unit-testable without
forking PowerShell.

Atlas additions beyond DSH (Wave 4):

* **Static precheck** — :func:`precheck_command` labels obviously destructive or
  escaping command shapes (``rm -rf /``, disk formatting, ``-EncodedCommand``,
  ``curl | sh`` through a proxy, drive-root writes, ``..`` traversal out of the
  workdir) *before* a child process exists.  It returns labels and reasons only;
  the approval layer decides what to do with them.
* Workdir containment is checked in ``workspace-write`` mode.  DSH leaves the
  cwd to the sandbox provider; Atlas refuses to start a shell in a directory the
  same policy would refuse to write, which closes the "cd outside, then write
  relatively" gap on hosts whose runner grant is coarser than the file policy.
"""

from __future__ import annotations

import asyncio
import errno
import inspect
import ntpath
import os
import posixpath
import re
import stat as stat_module
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from atlas.safety.fs_sandbox import (
    canonicalize_path,
    is_path_under,
    path_style_is_windows,
    writable_roots,
)
from atlas.safety.sandbox_policy import (
    SANDBOX_MODES,
    SandboxExecutionPolicy,
)

__all__ = [
    "SANDBOX_UNAVAILABLE",
    "SANDBOX_WORKDIR_DENIED",
    "SandboxUnavailableError",
    "SandboxWorkdirDenied",
    "RunnerFailureRule",
    "RunnerFailureMatch",
    "ConfinedArgv",
    "ShellRunResult",
    "ShellExecSpec",
    "PreparedCommand",
    "is_usable_workdir",
    "is_runner_spawn_failure",
    "classify_runner_failure",
    "classify_denial",
    "matches_signature",
    "coerce_run_result",
    "coerce_runner_failure_rules",
    "RiskFinding",
    "PrecheckResult",
    "precheck_command",
    "SandboxBashExecutor",
    "SandboxPwshExecutor",
]

SANDBOX_UNAVAILABLE = "SANDBOX_UNAVAILABLE"
SANDBOX_WORKDIR_DENIED = "SANDBOX_WORKDIR_DENIED"

_EXECUTABLE_SPAWN_ERRNOS = frozenset({errno.ENOENT, errno.EACCES})
_EXECUTABLE_EXTENSIONS = (".exe", ".cmd", ".bat", ".com", ".ps1")
_ENFORCEMENT_LEVELS = {"full", "partial"}


# --- errors ----------------------------------------------------------------


class SandboxUnavailableError(RuntimeError):
    """The confinement runner could not be established.

    Distinguishing this from a policy denial is the whole point: a denial means
    "the sandbox refused the command", this means "the sandbox never ran the
    command".  The two demand different agent behaviour (narrow the request vs.
    stop retrying and report infrastructure failure).
    """

    code = SANDBOX_UNAVAILABLE

    def __init__(self, mode: str, detail: str) -> None:
        super().__init__(f"sandbox unavailable ({mode}): {detail}")
        self.mode = mode
        self.detail = detail


class SandboxWorkdirDenied(RuntimeError):  # noqa: N818 - DSH denial vocabulary
    """The requested working directory is unusable or outside the policy."""

    code = SANDBOX_WORKDIR_DENIED

    def __init__(self, workdir: str, mode: str, detail: str) -> None:
        super().__init__(f"working directory {workdir!r} rejected under {mode} mode: {detail}")
        self.workdir = workdir
        self.mode = mode
        self.detail = detail


# --- result classification (DSH helpers.ts) --------------------------------


@dataclass(frozen=True)
class RunnerFailureRule:
    """Structured fatal runner evidence for one confinement dialect."""

    fatal_signatures: tuple[str, ...]
    allowed_exit_codes: tuple[int, ...] | None = None
    informational_lines: tuple[str, ...] | None = None


@dataclass(frozen=True)
class RunnerFailureMatch:
    """The stderr line that matched a fatal runner signature."""

    detail: str


def _as_tuple(values: object) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, (str, bytes)):
        return (values.decode() if isinstance(values, bytes) else values,)
    return tuple(str(item) for item in values)  # type: ignore[arg-type]


def coerce_runner_failure_rules(rules: object) -> tuple[RunnerFailureRule, ...]:
    """Normalize provider facts into immutable rules.

    Accepts :class:`RunnerFailureRule` instances or the camelCase dictionaries
    an SSH host returns (``fatalSignatures`` / ``allowedExitCodes`` /
    ``informationalLines``).
    """
    if rules is None:
        return ()
    if isinstance(rules, (str, bytes)):
        raise ValueError("runner failure rules must be a sequence of rules")
    coerced: list[RunnerFailureRule] = []
    for rule in rules:  # type: ignore[union-attr]
        if isinstance(rule, RunnerFailureRule):
            coerced.append(rule)
            continue
        if not isinstance(rule, Mapping):
            raise ValueError(f"runner failure rule must be a mapping, got {type(rule).__name__}")
        fatal = rule.get("fatal_signatures", rule.get("fatalSignatures"))
        if not isinstance(fatal, Sequence) or isinstance(fatal, (str, bytes)) or not fatal:
            raise ValueError("runner failure rule needs a non-empty fatalSignatures sequence")
        allowed = rule.get("allowed_exit_codes", rule.get("allowedExitCodes"))
        informational = rule.get("informational_lines", rule.get("informationalLines"))
        if allowed is not None:
            if not isinstance(allowed, Sequence) or isinstance(allowed, (str, bytes)):
                raise ValueError("allowedExitCodes must be a sequence of integers")
            allowed = tuple(int(item) for item in allowed)
        coerced.append(
            RunnerFailureRule(
                fatal_signatures=_as_tuple(fatal),
                allowed_exit_codes=allowed,
                informational_lines=None if informational is None else _as_tuple(informational),
            )
        )
    return tuple(coerced)


@dataclass
class ShellRunResult:
    """The settlement facts this executor classifies (a subset of DSH's result)."""

    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    spawned: bool = False
    sandbox: dict[str, Any] | None = None
    prepared: PreparedCommand | None = None


def _first_attr(source: object, names: Sequence[str]) -> Any:
    for name in names:
        if isinstance(source, Mapping):
            if name in source:
                return source[name]
            continue
        if hasattr(source, name):
            return getattr(source, name)
    return None


def coerce_run_result(result: object) -> ShellRunResult:
    """Accept this module's result, a mapping, or a duck-typed process record."""
    if isinstance(result, ShellRunResult):
        return result
    exit_code = _first_attr(result, ("exit_code", "returncode", "code"))
    if exit_code is not None and not isinstance(exit_code, int):
        try:
            exit_code = int(exit_code)
        except (TypeError, ValueError):
            exit_code = None
    stdout_raw = _first_attr(result, ("stdout", "out")) or ""
    stderr_raw = _first_attr(result, ("stderr", "err")) or ""
    if isinstance(stdout_raw, bytes):
        stdout_raw = stdout_raw.decode("utf-8", "replace")
    if isinstance(stderr_raw, bytes):
        stderr_raw = stderr_raw.decode("utf-8", "replace")
    stdout = getattr(stdout_raw, "text", None)
    if not isinstance(stdout, str):
        stdout = str(stdout_raw)
    stderr = getattr(stderr_raw, "text", None)
    if not isinstance(stderr, str):
        stderr = str(stderr_raw)
    sandbox = _first_attr(result, ("sandbox",))
    return ShellRunResult(
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        timed_out=bool(_first_attr(result, ("timed_out",)) or False),
        spawned=True,
        sandbox=sandbox if isinstance(sandbox, dict) else None,
    )


def matches_signature(exit_code: int | None, stderr: str, signatures: Sequence[str]) -> bool:
    """Non-zero exit whose stderr contains a case-insensitive signature."""
    if exit_code is None or exit_code == 0:
        return False
    lowered = (stderr or "").lower()
    return any(str(signature).lower() in lowered for signature in signatures if str(signature))


def classify_denial(result: object, signatures: Sequence[str]) -> bool:
    """Whether a settled run matches the selected backend's denial dialect."""
    coerced = coerce_run_result(result)
    return matches_signature(coerced.exit_code, coerced.stderr, signatures)


def classify_runner_failure(
    exit_code: int | None,
    stderr: str,
    rules: Sequence[RunnerFailureRule],
) -> RunnerFailureMatch | None:
    """First fatal runner line, with informational lines excluded per rule.

    A runner failure outranks a denial because the command never ran.  Blank
    signatures are ignored instead of matching every line.
    """
    if exit_code is None or exit_code == 0:
        return None
    lines = re.split(r"\r?\n", stderr or "")
    for rule in rules:
        if rule.allowed_exit_codes is not None and exit_code not in rule.allowed_exit_codes:
            continue
        informational = {line.lower() for line in (rule.informational_lines or ())}
        fatal = [sig.lower() for sig in rule.fatal_signatures if sig.strip()]
        for line in lines:
            lowered = line.lower()
            if lowered in informational:
                continue
            if any(signature in lowered for signature in fatal):
                return RunnerFailureMatch(detail=line)
    return None


def is_usable_workdir(path: object) -> bool:
    """Whether a caller-owned spawn cwd exists, is a directory and is enterable."""
    if not isinstance(path, str) or not path:
        return False
    try:
        info = os.stat(path)
    except OSError:
        return False
    if not stat_module.S_ISDIR(info.st_mode):
        return False
    try:
        return os.access(path, os.X_OK)
    except OSError:  # pragma: no cover - access() does not raise in practice
        return False


def _same_program(left: str, right: str) -> bool:
    if os.name == "nt":
        return os.path.normcase(left) == os.path.normcase(right)
    return left == right


def is_runner_spawn_failure(
    error: object,
    runner_program: str | None,
    workdir: str,
) -> bool:
    """Whether a spawn rejection is evidence about the runner executable itself.

    Python has no ``syscall`` field, so the attribution requires either the
    exception's ``filename`` to name the runner, or the runner to appear in the
    message.  The cwd is ruled out independently; without a usable cwd no
    attribution is made (DSH's conservative rule).
    """
    if not runner_program or not is_usable_workdir(workdir):
        return False
    if getattr(error, "errno", None) not in _EXECUTABLE_SPAWN_ERRNOS:
        return False
    filename = getattr(error, "filename", None)
    if isinstance(filename, str) and filename:
        return _same_program(filename, runner_program)
    message = str(error).lower()
    return runner_program.lower() in message or os.path.basename(runner_program).lower() in message


# --- spec + executor plumbing ----------------------------------------------


@dataclass(frozen=True)
class ShellExecSpec:
    """One resolved shell invocation, including its per-call policy."""

    command: str
    workdir: str | None = None
    env: Mapping[str, str] | None = None
    timeout: float | None = None
    sandbox_policy: SandboxExecutionPolicy | None = None


@dataclass(frozen=True)
class ConfinedArgv:
    """A provider's exact confined argv plus its settlement dialect."""

    argv: tuple[str, ...]
    enforcement: str = "full"
    denial_signatures: tuple[str, ...] = ()
    runner_failure_rules: tuple[RunnerFailureRule, ...] = ()

    def __post_init__(self) -> None:
        if not self.argv or not all(isinstance(item, str) and item for item in self.argv):
            raise ValueError("confined argv must be a non-empty sequence of non-empty strings")
        if self.enforcement not in _ENFORCEMENT_LEVELS:
            raise ValueError(f"unknown sandbox enforcement: {self.enforcement!r}")


@dataclass(frozen=True)
class PreparedCommand:
    """Everything the execution layer needs to spawn, with the policy applied."""

    argv: tuple[str, ...]
    shell: str
    command: str
    workdir: str
    policy: SandboxExecutionPolicy
    env: Mapping[str, str] | None = None
    timeout: float | None = None
    enforcement: str | None = None
    confined: bool = False
    denial_signatures: tuple[str, ...] = ()
    runner_failure_rules: tuple[RunnerFailureRule, ...] = ()
    precheck: PrecheckResult = field(default_factory=lambda: PrecheckResult(()))

    @property
    def mode(self) -> str:
        return self.policy.mode

    @property
    def sandbox_facts(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "denied": False,
            "enforcement": self.enforcement,
            "confined": self.confined,
            "precheck_labels": list(self.precheck.labels),
        }


def _coerce_spec(request: object) -> ShellExecSpec:
    if isinstance(request, ShellExecSpec):
        return request
    if isinstance(request, str):
        return ShellExecSpec(command=request)
    command = _first_attr(request, ("command", "cmd", "script"))
    if not isinstance(command, str) or not command.strip():
        raise ValueError("shell request needs a non-empty command string")
    workdir = _first_attr(request, ("workdir", "cwd"))
    if workdir is not None and not isinstance(workdir, str):
        raise ValueError("workdir must be a string or None")
    env = _first_attr(request, ("env", "environment"))
    if env is not None and not isinstance(env, Mapping):
        raise ValueError("env must be a mapping or None")
    timeout = _first_attr(request, ("timeout", "timeout_seconds"))
    policy = _first_attr(request, ("sandbox_policy", "sandboxPolicy", "policy"))
    return ShellExecSpec(
        command=command,
        workdir=workdir,
        env=env,
        timeout=None if timeout is None else float(timeout),
        sandbox_policy=policy,
    )


class _SandboxShellExecutor:
    """Shared policy plumbing for the bash and pwsh executors."""

    shell_kind = "bash"

    def __init__(
        self,
        *,
        program: str | None = None,
        login_shell: bool = True,
        default_policy: SandboxExecutionPolicy | None = None,
        resolve_policy: Callable[[], SandboxExecutionPolicy] | None = None,
        base: str | None = None,
        enforce_workdir_containment: bool = True,
        allow_unconfined: bool = False,
        precheck: bool = True,
        temp_roots: Sequence[str] | None = None,
        denial_signatures: Sequence[str] = (),
        runner_failure_rules: Sequence[RunnerFailureRule] = (),
    ) -> None:
        self.program = program
        self.login_shell = login_shell
        self._default_policy = default_policy
        self._resolve_policy = resolve_policy
        self._base = base
        self._enforce_workdir_containment = enforce_workdir_containment
        #: Explicitly allow running without a provider.  Test/dry-run only: a
        #: production executor must never silently execute unconfined.
        self._allow_unconfined = allow_unconfined
        self._precheck = precheck
        self._temp_roots = temp_roots
        self._denial_signatures = tuple(str(item) for item in denial_signatures)
        self._runner_failure_rules = tuple(runner_failure_rules)

    # -- policy ----------------------------------------------------------

    @property
    def sandbox_mode(self) -> str:
        return self._policy_for(None).mode

    def _policy_for(self, policy: SandboxExecutionPolicy | None) -> SandboxExecutionPolicy:
        if policy is not None:
            if policy.mode not in SANDBOX_MODES:
                raise ValueError(f"unknown sandbox mode: {policy.mode!r}")
            return policy
        if self._resolve_policy is not None:
            return self._resolve_policy()
        if self._default_policy is not None:
            return self._default_policy
        raise ValueError("no sandbox policy supplied and none can be resolved")

    def resolve(self, request: object) -> ShellExecSpec:
        """Stamp the per-call policy onto the spec (DSH ``resolve``)."""
        spec = _coerce_spec(request)
        policy = spec.sandbox_policy or self._policy_for(None)
        return replace(spec, sandbox_policy=policy)

    # -- argv ------------------------------------------------------------

    def build_argv(self, spec_or_command: object) -> list[str]:
        """Exact argv for this shell, before confinement."""
        if isinstance(spec_or_command, str):
            command = spec_or_command
        else:
            command = _coerce_spec(spec_or_command).command
        if not isinstance(command, str) or not command.strip():
            raise ValueError("shell command must be a non-empty string")
        program = self.program or ("bash" if self.shell_kind == "bash" else "pwsh")
        if self.shell_kind == "bash":
            flag = "-lc" if self.login_shell else "-c"
            return [program, flag, command]
        return [
            program,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            command,
        ]

    def build_env(self, spec: ShellExecSpec) -> dict[str, str] | None:
        """Child environment: caller values plus an explicit ``SHELL`` for bash."""
        if self.shell_kind != "bash":
            return dict(spec.env) if spec.env is not None else None
        env = dict(spec.env or {})
        env.setdefault("SHELL", self.program or "bash")
        return env

    # -- workdir ---------------------------------------------------------

    def validate_workdir(
        self,
        workdir: object,
        policy: SandboxExecutionPolicy | None = None,
    ) -> str:
        """Resolve and validate the spawn cwd.

        Existence and enterability are mandatory in every mode (matching the
        local executors' own precondition).  ``workspace-write`` additionally
        requires the canonical cwd to live under a writable root so a shell
        cannot simply ``cd`` out of the workspace and write relatively.
        """
        resolved_policy = self._policy_for(policy)
        candidate = workdir if workdir is not None else (self._base or os.getcwd())
        if not isinstance(candidate, str) or not candidate:
            raise SandboxWorkdirDenied(str(workdir), resolved_policy.mode, "empty workdir")
        canonical = canonicalize_path(candidate, base=self._base)
        if not is_usable_workdir(canonical):
            raise SandboxWorkdirDenied(
                canonical, resolved_policy.mode, "directory does not exist or is not enterable"
            )
        if resolved_policy.mode == "workspace-write" and self._enforce_workdir_containment:
            windows = path_style_is_windows(canonical)
            for root in writable_roots(resolved_policy, temp_roots=self._temp_roots):
                root_key = canonicalize_path(root, windows=windows)
                if is_path_under(canonical, root_key, case_sensitive=not windows):
                    return canonical
            raise SandboxWorkdirDenied(
                canonical,
                resolved_policy.mode,
                "outside every writable root",
            )
        return canonical

    # -- prepare ---------------------------------------------------------

    async def prepare(
        self,
        request: object,
        *,
        policy: SandboxExecutionPolicy | None = None,
        confine: Callable[..., object] | None = None,
        argv: Sequence[str] | None = None,
    ) -> PreparedCommand:
        """Assemble argv/env/workdir, apply the policy, and confine the argv.

        No process is created.  Without a ``confine`` provider a confined mode
        fails loudly (:class:`SandboxUnavailableError`) unless the executor was
        constructed with ``allow_unconfined=True``.

        ``argv`` overrides the executor's own assembled argv.  The local
        executors use it to keep their established per-shell launchers
        (PowerShell's UTF-8 preamble, ``cmd /d /s /c``, a resolved Git-Bash
        path) while still running the policy/precheck/workdir/confine steps
        here -- the confined argv is then exactly the launcher the caller
        asked for, not a generic ``bash -lc``.
        """
        spec = _coerce_spec(request)
        resolved_policy = self._policy_for(policy or spec.sandbox_policy)
        workdir = self.validate_workdir(spec.workdir, resolved_policy)
        if argv is None:
            argv = self.build_argv(spec)
        elif not argv or not all(isinstance(item, str) and item for item in argv):
            raise ValueError("prepared argv must be a non-empty sequence of non-empty strings")
        env = self.build_env(spec)
        precheck_result = (
            precheck_command(spec.command, shell=self.shell_kind, workdir=workdir)
            if self._precheck
            else PrecheckResult(())
        )
        if resolved_policy.mode == "danger-full-access":
            return PreparedCommand(
                argv=tuple(argv),
                shell=self.shell_kind,
                command=spec.command,
                workdir=workdir,
                policy=resolved_policy,
                env=env,
                timeout=spec.timeout,
                enforcement=None,
                confined=False,
                precheck=precheck_result,
            )
        provider = confine
        if provider is None:
            if not self._allow_unconfined:
                raise SandboxUnavailableError(
                    resolved_policy.mode,
                    "no confinement provider is configured; refusing to spawn unconfined",
                )
            return PreparedCommand(
                argv=tuple(argv),
                shell=self.shell_kind,
                command=spec.command,
                workdir=workdir,
                policy=resolved_policy,
                env=env,
                timeout=spec.timeout,
                enforcement=None,
                confined=False,
                precheck=precheck_result,
            )
        facts = provider(tuple(argv), resolved_policy)
        if inspect.isawaitable(facts):
            facts = await facts
        confined = _coerce_confined_argv(facts)
        return PreparedCommand(
            argv=confined.argv,
            shell=self.shell_kind,
            command=spec.command,
            workdir=workdir,
            policy=resolved_policy,
            env=env,
            timeout=spec.timeout,
            enforcement=confined.enforcement,
            confined=True,
            denial_signatures=confined.denial_signatures or self._denial_signatures,
            runner_failure_rules=confined.runner_failure_rules or self._runner_failure_rules,
            precheck=precheck_result,
        )

    # -- execute ---------------------------------------------------------

    async def execute(
        self,
        request: object,
        *,
        spawn: Callable[[Sequence[str], str, Mapping[str, str] | None], object] | None = None,
        policy: SandboxExecutionPolicy | None = None,
        confine: Callable[..., object] | None = None,
    ) -> ShellRunResult:
        """Prepare, and optionally spawn through the caller's own runner.

        ``spawn`` is ``(argv, workdir, env) -> result | awaitable``.  With no
        spawn callable this is a dry run that reports the assembled plan — the
        executor itself never creates a process.
        """
        prepared = await self.prepare(request, policy=policy, confine=confine)
        if spawn is None:
            return ShellRunResult(
                exit_code=None,
                sandbox=prepared.sandbox_facts,
                spawned=False,
                prepared=prepared,
            )
        try:
            raw = spawn(prepared.argv, prepared.workdir, prepared.env)
            if inspect.isawaitable(raw):
                raw = await raw
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise
        except BaseException as error:
            if prepared.confined and is_runner_spawn_failure(
                error, prepared.argv[0], prepared.workdir
            ):
                raise SandboxUnavailableError(prepared.mode, str(error)) from error
            raise
        result = coerce_run_result(raw)
        result.spawned = True
        result.prepared = prepared
        self._decorate(prepared, result)
        return result

    # -- settlement decoration ------------------------------------------

    @staticmethod
    def _decorate(prepared: PreparedCommand, result: ShellRunResult) -> None:
        if not prepared.confined:
            result.sandbox = {"mode": prepared.mode, "denied": False}
            return
        runner_failure = classify_runner_failure(
            result.exit_code, result.stderr, prepared.runner_failure_rules
        )
        if runner_failure is not None:
            # The command did not run; a denial report would be a lie.
            raise SandboxUnavailableError(prepared.mode, runner_failure.detail)
        result.sandbox = {
            "mode": prepared.mode,
            "denied": classify_denial(result, prepared.denial_signatures),
            "enforcement": prepared.enforcement,
        }

    def apply_process_facts(
        self,
        process: object,
        stderr: str,
        *,
        provider_rejected: bool = False,
        provider_error: object | None = None,
    ) -> dict[str, Any] | None:
        """Stamp ``process.sandbox`` for a settled background process.

        Mirrors DSH's ``onProcessDone``: a provider rejection is attributed to
        the runner only when the error names argv[0]; settled runner failure
        outranks denial-like diagnostics.
        """
        prepared = getattr(process, "sandbox_prepared", None)
        if not isinstance(prepared, PreparedCommand) or not prepared.confined:
            return None
        exit_code = getattr(process, "exit_code", None)
        if provider_rejected:
            runner_failed = is_runner_spawn_failure(
                provider_error, prepared.argv[0], prepared.workdir
            )
        else:
            runner_failed = (
                classify_runner_failure(exit_code, stderr, prepared.runner_failure_rules)
                is not None
            )
        facts: dict[str, Any] = {
            "mode": prepared.mode,
            "denied": (not runner_failed)
            and matches_signature(exit_code, stderr, prepared.denial_signatures),
            "enforcement": prepared.enforcement,
        }
        if runner_failed:
            facts["runnerFailed"] = True
        try:
            setattr(process, "sandbox", facts)
        except (AttributeError, TypeError):  # pragma: no cover - exotic process object
            return facts
        return facts


def _coerce_confined_argv(facts: object) -> ConfinedArgv:
    if isinstance(facts, ConfinedArgv):
        return facts
    if isinstance(facts, Mapping):
        argv = facts.get("argv")
        enforcement = facts.get("enforcement", "full")
        signatures = facts.get("denial_signatures", facts.get("denialSignatures", ()))
        rules = facts.get("runner_failure_rules", facts.get("runnerFailureRules", ()))
    else:
        argv = getattr(facts, "argv", None)
        enforcement = getattr(facts, "enforcement", "full")
        signatures = getattr(facts, "denial_signatures", ())
        rules = getattr(facts, "runner_failure_rules", ())
    if not isinstance(argv, (list, tuple)) or not argv:
        raise SandboxUnavailableError("unknown", "confinement provider returned no argv")
    return ConfinedArgv(
        argv=tuple(str(item) for item in argv),
        enforcement=str(enforcement),
        denial_signatures=tuple(str(item) for item in signatures or ()),
        runner_failure_rules=coerce_runner_failure_rules(rules),
    )


class SandboxBashExecutor(_SandboxShellExecutor):
    """``ctx.shell`` twin for bash: ``bash -lc <command>`` confined via the provider."""

    shell_kind = "bash"


class SandboxPwshExecutor(_SandboxShellExecutor):
    """``ctx.shell`` twin for PowerShell: the local pwsh argv confined via the provider."""

    shell_kind = "pwsh"


# --- static precheck (Atlas beyond-DSH point B) -----------------------------

_SEVERITY_RANK = {"low": 1, "medium": 2, "high": 3, "critical": 4}

_ROOTISH_TARGETS = frozenset(
    {
        "/",
        "/*",
        "/.",
        "~",
        "~/",
        "~/*",
        "*",
        ".",
        "..",
        "$home",
        "${home}",
        "%userprofile%",
        "%homepath%",
        "%systemdrive%",
        "%systemroot%",
        "c:\\",
        "c:/",
    }
)
_SYSTEM_TARGETS = (
    "/etc",
    "/usr",
    "/bin",
    "/sbin",
    "/boot",
    "/dev",
    "/var",
    "/home",
    "/root",
    "/system",
    "c:\\windows",
    "c:/windows",
    "c:\\program files",
    "c:/program files",
    "c:\\users",
)

_SHELL_PIPE = re.compile(
    r"\|\s*(?:sudo\s+)?(?:sh|bash|zsh|dash|ksh|csh|fish)\b"
    r"|\|\s*(?:iex|invoke-expression)\b",
    re.IGNORECASE,
)
_FETCH_COMMANDS = re.compile(
    r"\b(?:curl|wget|iwr|invoke-webrequest|invoke-restmethod|certutil|bitsadmin)\b",
    re.IGNORECASE,
)
_PROXY_FLAGS = re.compile(
    r"(?:^|\s)(?:-x|--proxy|-proxy|--proxy-server)\s|(?:https?_proxy|all_proxy)\s*=",
    re.IGNORECASE,
)
_INLINE_FETCH_EXEC = re.compile(
    r"\b(?:bash|sh|zsh|pwsh|powershell|iex)\b[^\n;|&]*(?:<\(|\$\(|`)"
    r"\s*(?:curl|wget|iwr|invoke-webrequest)\b",
    re.IGNORECASE,
)
_ENCODED_PWSH = re.compile(
    r"\b(?:powershell|pwsh)(?:\.exe)?\b[^\n;|&]*?\s-(?:encodedcommand|enc|ec)\b",
    re.IGNORECASE,
)
_POLICY_BYPASS = re.compile(
    r"\b(?:powershell|pwsh)(?:\.exe)?\b[^\n;|&]*?\s-(?:executionpolicy|ep)\s+(?:bypass|unrestricted)\b"
    r"|\bset-executionpolicy\s+(?:bypass|unrestricted)\b",
    re.IGNORECASE,
)
_BASE64_EXEC = re.compile(
    r"\bbase64\s+(?:-d|--decode)\b[^\n]*\|[^\n]*\b(?:sh|bash|zsh)\b"
    r"|\bfrombase64string\b[^\n]*\|[^\n]*\b(?:iex|invoke-expression)\b",
    re.IGNORECASE,
)
_DRIVE_ROOT_REDIRECT = re.compile(
    r"(?:>|>>|1>)\s*[A-Za-z]:[\\/](?:[^\\/\s|&;]+)\s*$",
    re.MULTILINE,
)
_POSIX_SYSTEM_REDIRECT = re.compile(
    r"(?:>|>>|1>)\s*/(?:etc|usr|bin|sbin|boot|dev|proc|sys)/",
    re.IGNORECASE,
)
_SYSTEM_WRITE_VERB = re.compile(
    r"\b(?:copy|move|set-content|out-file|add-content|new-item|tee-object|scp)\b"
    r"[^\n;|&]*(?:c:[\\/]windows|/etc/|/usr/bin/|/boot/|/dev/)",
    re.IGNORECASE,
)
_CREDENTIAL_PATH = re.compile(
    r"/etc/(?:shadow|gshadow)\b"
    r"|\.ssh[\\/]id_(?:rsa|dsa|ecdsa|ed25519)\b"
    r"|%userprofile%[\\/]\.ssh\b"
    r"|\bntds\.dit\b"
    r"|\.aws[\\/]credentials\b"
    r"|\.docker[\\/]config\.json\b"
    r"|\.netrc\b",
    re.IGNORECASE,
)
_PSEXEC = re.compile(r"\bstart-process\b[^\n;|&]*\s-verb\s+runas\b", re.IGNORECASE)
_PRIVILEGE_PREFIX = frozenset({"sudo", "doas", "runas", "pkexec"})
_COMMAND_PREFIX_WORDS = frozenset(
    {
        "sudo",
        "doas",
        "runas",
        "pkexec",
        "exec",
        "command",
        "builtin",
        "nohup",
        "env",
        "start",
        "time",
    }
)
_PREFIX_FLAGS_WITH_VALUE = frozenset(
    {"-u", "-g", "-p", "-c", "-h", "-r", "-t", "--user", "--group"}
)
_WINDOWS_SHELLS = frozenset({"cmd", "cmd.exe"})


@dataclass(frozen=True)
class RiskFinding:
    """One labelled static risk, with the human-readable reason."""

    label: str
    severity: str
    reason: str
    excerpt: str = ""

    def as_payload(self) -> dict[str, str]:
        return {
            "label": self.label,
            "severity": self.severity,
            "reason": self.reason,
            "excerpt": self.excerpt,
        }


@dataclass(frozen=True)
class PrecheckResult:
    """The pre-spawn verdict consumed by the approval layer.

    This deliberately carries no decision: ``requires_approval`` is a hint that
    at least one finding exists, not a policy.  Critical/high findings should be
    surfaced before a child process is created.
    """

    findings: tuple[RiskFinding, ...] = ()

    @property
    def labels(self) -> tuple[str, ...]:
        return tuple(finding.label for finding in self.findings)

    @property
    def severity(self) -> str | None:
        if not self.findings:
            return None
        return max((finding.severity for finding in self.findings), key=_SEVERITY_RANK.get)

    @property
    def requires_approval(self) -> bool:
        return bool(self.findings)

    @property
    def reasons(self) -> tuple[str, ...]:
        return tuple(finding.reason for finding in self.findings)

    def as_payload(self) -> dict[str, Any]:
        return {
            "labels": list(self.labels),
            "severity": self.severity,
            "requires_approval": self.requires_approval,
            "findings": [finding.as_payload() for finding in self.findings],
        }


@dataclass(frozen=True)
class _QuoteRegion:
    start: int
    end: int
    quote: str
    executable_payload: bool


_PAYLOAD_FLAGS = frozenset(
    {
        "-c",
        "-command",
        "-encodedcommand",
        "-ec",
        "-e",
        "/c",
        "/k",
        "-file",
        "--eval",
        "eval",
        "source",
        "iex",
        "invoke-expression",
    }
)


def _quote_regions(command: str) -> list[_QuoteRegion]:
    """Quote spans with a judgement about whether the span is executable code.

    ``git commit -m "rm -rf /"`` carries a dangerous spelling as data;
    ``sh -c "rm -rf /"`` carries it as code.  The token preceding the opening
    quote is what distinguishes them.
    """
    regions: list[_QuoteRegion] = []
    index = 0
    length = len(command)
    while index < length:
        char = command[index]
        # A backslash is an escape only before a quote or another backslash.
        # Treating `\W` as an escape would eat Windows path separators and hide
        # spellings like `C:\Windows` from the analyzers.
        if char == "\\" and index + 1 < length and command[index + 1] in {"'", '"', "\\"}:
            index += 2
            continue
        if char not in {"'", '"'}:
            index += 1
            continue
        quote = char
        start = index
        index += 1
        while index < length:
            current = command[index]
            if current == "\\" and index + 1 < length and command[index + 1] in {quote, "\\"}:
                index += 2
                continue
            if quote == "'" and current == "'" and index + 1 < length and command[index + 1] == "'":
                index += 2  # PowerShell doubled single quote
                continue
            if current == quote:
                index += 1
                break
            index += 1
        end = index
        before = command[:start].rstrip()
        regions.append(
            _QuoteRegion(
                start=start,
                end=end,
                quote=quote,
                executable_payload=_quote_is_executable_payload(before),
            )
        )
    return regions


def _quote_is_executable_payload(before: str) -> bool:
    if not before:
        return False
    if before.endswith(("|", "||", "&&", ";")):
        return True
    token = re.split(r"[\s;|&()]", before)[-1].lower() if before else ""
    return token in _PAYLOAD_FLAGS


def _mask_inert_quotes(command: str) -> str:
    """Blank quoted spans that are data, keeping offsets stable."""
    characters = list(command)
    for region in _quote_regions(command):
        if region.executable_payload:
            continue
        for position in range(region.start, min(region.end, len(characters))):
            if characters[position] not in "\r\n":
                characters[position] = " "
    return "".join(characters)


def _mask_all_quotes(command: str) -> str:
    """Blank every quoted span (used for top-level separator splitting)."""
    characters = list(command)
    for region in _quote_regions(command):
        for position in range(region.start, min(region.end, len(characters))):
            if characters[position] not in "\r\n":
                characters[position] = " "
    return "".join(characters)


def _split_segments(command: str):
    """Split on top-level ``;``, ``&&``, ``||``, ``|`` and newlines."""
    text = _mask_all_quotes(command)
    segments: list[str] = []
    start = 0
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char in ";|\n" or (char == "&" and index + 1 < length and text[index + 1] == "&"):
            segment = command[start:index]
            if segment.strip():
                segments.append(segment)
            if char == "&" and index + 1 < length and text[index + 1] == "&":
                index += 2
            elif char == "|" and index + 1 < length and text[index + 1] == "|":
                index += 2
            else:
                index += 1
            start = index
            continue
        index += 1
    tail = command[start:length]
    if tail.strip():
        segments.append(tail)
    return segments


def _tokenize(text: str) -> list[str]:
    """Tolerant shlex-style tokenizer: quotes group, escapes unwrap, no failure."""
    tokens: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        while index < length and text[index].isspace():
            index += 1
        if index >= length:
            break
        buffer: list[str] = []
        while index < length and not text[index].isspace():
            char = text[index]
            if char in {"'", '"'}:
                quote = char
                index += 1
                while index < length:
                    current = text[index]
                    if (
                        current == "\\"
                        and quote == '"'
                        and index + 1 < length
                        and text[index + 1] in {'"', "\\"}
                    ):
                        buffer.append(text[index + 1])
                        index += 2
                        continue
                    if (
                        quote == "'"
                        and current == "'"
                        and index + 1 < length
                        and text[index + 1] == "'"
                    ):
                        buffer.append("'")
                        index += 2
                        continue
                    if current == quote:
                        index += 1
                        break
                    buffer.append(current)
                    index += 1
                continue
            buffer.append(char)
            index += 1
        tokens.append("".join(buffer))
    return tokens


def _program_name(token: str) -> str:
    name = token.replace("/", "\\") if "\\" in token else token
    base = posixpath.basename(ntpath.basename(name)).lower()
    for extension in _EXECUTABLE_EXTENSIONS:
        if base.endswith(extension):
            return base[: -len(extension)]
    return base


def _is_rootish_target(token: str) -> bool:
    value = token.strip().strip("'\"").lower()
    if value in _ROOTISH_TARGETS:
        return True
    if re.fullmatch(r"[a-z]:[\\/]?", value):
        return True
    if re.fullmatch(r"[a-z]:[\\/]\*", value):
        return True
    if value.startswith("$home") or value.startswith("${home}"):
        return True
    return False


def _is_system_target(token: str) -> bool:
    value = token.strip().strip("'\"").lower().replace("/", "\\")
    value = value.rstrip("\\*")
    for system in _SYSTEM_TARGETS:
        normalized = system.replace("/", "\\").rstrip("\\")
        if value == normalized or value.startswith(normalized + "\\"):
            return True
    return False


def _finding(
    findings: list[RiskFinding],
    label: str,
    severity: str,
    reason: str,
    excerpt: str = "",
) -> None:
    findings.append(
        RiskFinding(label=label, severity=severity, reason=reason, excerpt=excerpt[:200])
    )


def _flag_values(
    args: Sequence[str], *, windows_flags: bool = False
) -> tuple[list[str], list[str]]:
    """Split argv into flags (``/x`` or ``-x``, short and long) and operands.

    ``windows_flags`` enables the cmd.exe convention where a one- or two-letter
    ``/s``-style token is a switch rather than a POSIX absolute path.
    """
    flags: list[str] = []
    operands: list[str] = []
    end_of_options = False
    for argument in args:
        if end_of_options:
            operands.append(argument)
        elif argument == "--":
            end_of_options = True
        elif argument.startswith("-") and len(argument) > 1:
            flags.append(argument.lower())
        elif windows_flags and re.fullmatch(r"/[A-Za-z]{1,2}", argument):
            flags.append(argument.lower())
        else:
            operands.append(argument)
    return flags, operands


def _short_flag_set(flags: Sequence[str]) -> set[str]:
    letters: set[str] = set()
    for flag in flags:
        if flag.startswith("-") and not flag.startswith("--"):
            letters.update(flag[1:])
    return letters


def _traversal_escapes(token: str, workdir: str | None) -> tuple[bool, str]:
    """Whether a relative token climbs out of *workdir*."""
    if ".." not in token:
        return False, ""
    windows = path_style_is_windows(token)
    separator = r"[\\/]" if windows else "/"
    if not re.search(rf"(?:^|{separator})\.\.(?:{separator}|$)", token):
        return False, ""
    if workdir is None:
        depth = len(re.findall(r"(?:^|[/\\])\.\.(?:[/\\]|$)", token))
        return depth >= 2, "relative path climbs multiple directories"
    module = ntpath if windows else posixpath
    base_key = canonicalize_path(workdir, physical=False)
    resolved = canonicalize_path(module.join(workdir, token), physical=False)
    if not is_path_under(resolved, base_key, physical=False):
        return True, f"relative path escapes the working directory to {resolved}"
    return False, ""


def _analyze_rm(args: Sequence[str], workdir: str | None, findings: list[RiskFinding]) -> None:
    flags, operands = _flag_values(args)
    letters = _short_flag_set(flags)
    recursive = "r" in letters or any(flag in {"--recursive"} for flag in flags)
    force = "f" in letters or "--force" in flags
    if not recursive:
        return
    for operand in operands:
        if _is_rootish_target(operand):
            _finding(
                findings,
                "destructive_recursive_delete",
                "critical",
                f"recursive delete of a root/home/wildcard target ({operand})",
                operand,
            )
            return
    if force:
        for operand in operands:
            escapes, detail = _traversal_escapes(operand, workdir)
            if escapes:
                _finding(
                    findings,
                    "delete_above_workspace",
                    "critical",
                    f"recursive delete targets a path above the workspace: {detail}",
                    operand,
                )
                return


def _analyze_windows_delete(
    args: Sequence[str], findings: list[RiskFinding], *, recurse_flag: str
) -> None:
    flags, operands = _flag_values(args, windows_flags=True)
    recursive = any(recurse_flag in flag for flag in flags) or any(
        "recurse" in flag for flag in flags
    )
    if not recursive:
        return
    for operand in operands:
        if _is_rootish_target(operand) or _is_system_target(operand):
            _finding(
                findings,
                "destructive_recursive_delete",
                "critical",
                f"recursive Windows delete of a system/root path ({operand})",
                operand,
            )
            return


def _analyze_remove_item(args: Sequence[str], findings: list[RiskFinding]) -> None:
    flags, operands = _flag_values(args)
    recursive = any(flag.startswith(("-recurse", "-r")) for flag in flags)
    if not recursive:
        return
    for operand in operands:
        if _is_rootish_target(operand) or _is_system_target(operand):
            _finding(
                findings,
                "destructive_recursive_delete",
                "critical",
                f"PowerShell Remove-Item recursion over a system/root path ({operand})",
                operand,
            )
            return


def _analyze_dd(args: Sequence[str], findings: list[RiskFinding]) -> None:
    for argument in args:
        lowered = argument.lower()
        if lowered.startswith("of=") and (
            lowered[3:].startswith("/dev/") or lowered[3:].startswith("\\\\.\\physicaldrive")
        ):
            _finding(
                findings,
                "disk_destruction",
                "critical",
                f"raw device write via dd ({argument})",
                argument,
            )
            return


def _analyze_segment(
    segment: str,
    workdir: str | None,
    findings: list[RiskFinding],
    depth: int,
) -> None:
    tokens = _tokenize(segment)
    if not tokens:
        return
    index = 0
    if tokens[0].lower() in _PRIVILEGE_PREFIX:
        _finding(
            findings,
            "privilege_escalation",
            "high",
            f"privilege escalation wrapper ({tokens[0]})",
            tokens[0],
        )
    # Skip wrappers and env assignments to find the real command word.
    index = 0
    while index < len(tokens) and tokens[index].lower() in _COMMAND_PREFIX_WORDS:
        index += 1
        # Wrapper flags (`sudo -u root rm ...`) belong to the wrapper.
        while index < len(tokens) and tokens[index].startswith("-"):
            flag = tokens[index].lower()
            index += 1
            if flag in _PREFIX_FLAGS_WITH_VALUE and index < len(tokens):
                index += 1
    while index < len(tokens) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tokens[index]):
        index += 1
    if index >= len(tokens):
        return
    program = _program_name(tokens[index])
    args = tokens[index + 1 :]

    if program in {"rm"}:
        _analyze_rm(args, workdir, findings)
        return
    if program in {"del", "erase"}:
        _analyze_windows_delete(args, findings, recurse_flag="/s")
        return
    if program in {"rd", "rmdir"}:
        _analyze_windows_delete(args, findings, recurse_flag="/s")
        return
    if program in {"remove-item", "ri"}:
        _analyze_remove_item(args, findings)
        return
    if program in {"format"}:
        _finding(findings, "disk_destruction", "critical", "disk format command", segment)
        return
    if program in {"diskpart"}:
        if any(argument.lower() == "clean" for argument in args):
            _finding(
                findings, "disk_destruction", "critical", "diskpart clean wipes a disk", segment
            )
        return
    if program in {"mkfs"} or program.startswith("mkfs."):
        _finding(
            findings,
            "disk_destruction",
            "critical",
            "filesystem creation on a block device",
            segment,
        )
        return
    if program in {"wipefs", "blkdiscard"}:
        _finding(
            findings, "disk_destruction", "critical", "block-device signature wipe", segment
        )
        return
    if program == "dd":
        _analyze_dd(args, findings)
        return
    if program == "shred":
        target = next((argument for argument in args if not argument.startswith("-")), "")
        if target.startswith("/dev/"):
            _finding(findings, "disk_destruction", "critical", f"device shred ({target})", segment)
        else:
            _finding(findings, "destructive_overwrite", "high", "irreversible file shred", segment)
        return
    if program == "cipher" and any(argument.lower().startswith("/w") for argument in args):
        _finding(findings, "disk_destruction", "high", "free-space wipe (cipher /w)", segment)
        return
    if program in {"chmod"}:
        lowered_args = [argument.lower() for argument in args]
        if (
            any(argument.startswith("-r") for argument in lowered_args)
            and "777" in lowered_args
        ):
            if any(
                _is_rootish_target(argument) or _is_system_target(argument)
                for argument in args
            ):
                _finding(
                    findings,
                    "permission_widening",
                    "high",
                    "recursive world-writable permission change on a system path",
                    segment,
                )
        return
    if program in {"cp", "copy", "mv", "move", "install", "xcopy", "robocopy"}:
        windows_flags = program in {"copy", "move", "xcopy", "robocopy"}
        _, operands = _flag_values(args, windows_flags=windows_flags)
        if operands and _is_rootish_target(operands[-1]):
            _finding(
                findings,
                "system_path_write",
                "high",
                f"write/copy targets a filesystem root ({operands[-1]})",
                segment,
            )
        return
    if program in {"start-process"} and _PSEXEC.search(segment):
        _finding(findings, "privilege_escalation", "high", "Start-Process -Verb RunAs", segment)
        return
    if program in _WINDOWS_SHELLS and depth < 3:
        # `cmd /c del /s /q C:\` — analyze the nested command, not cmd itself.
        for position, argument in enumerate(args):
            if argument.lower() in {"/c", "/k"}:
                nested = " ".join(args[position + 1 :])
                if nested:
                    _analyze_segment(nested, workdir, findings, depth + 1)
                break
        return
    if program in {"powershell", "pwsh"} and depth < 3:
        for position, argument in enumerate(args):
            if argument.lower() in {"-command", "-c"}:
                nested = " ".join(args[position + 1 :])
                if nested:
                    _analyze_segment(nested, workdir, findings, depth + 1)
                break
        return


def _scan_pipes(command: str, findings: list[RiskFinding]) -> None:
    masked = _mask_inert_quotes(command)
    for match in _SHELL_PIPE.finditer(masked):
        left_start = max(
            masked.rfind(";", 0, match.start()),
            masked.rfind("&&", 0, match.start()),
            masked.rfind("\n", 0, match.start()),
        )
        left = masked[left_start + 1 : match.start()]
        if not _FETCH_COMMANDS.search(left):
            continue
        _finding(
            findings,
            "remote_code_pipe",
            "critical",
            "downloads code and pipes it straight into a shell",
            match.group(0),
        )
        if _PROXY_FLAGS.search(left):
            _finding(
                findings,
                "proxy_download_exec",
                "critical",
                "proxied download executed through an interpreter",
                left.strip()[:200],
            )
    if _INLINE_FETCH_EXEC.search(masked):
        _finding(
            findings,
            "remote_code_pipe",
            "critical",
            "inline command substitution executes fetched code",
            _INLINE_FETCH_EXEC.search(masked).group(0),  # type: ignore[union-attr]
        )


def _scan_flags(command: str, findings: list[RiskFinding]) -> None:
    masked = _mask_inert_quotes(command)
    if _ENCODED_PWSH.search(masked):
        _finding(
            findings,
            "encoded_execution",
            "high",
            "PowerShell -EncodedCommand hides the executed script",
            _ENCODED_PWSH.search(masked).group(0),  # type: ignore[union-attr]
        )
    if _POLICY_BYPASS.search(masked):
        _finding(
            findings,
            "policy_bypass",
            "high",
            "PowerShell execution policy bypass",
            _POLICY_BYPASS.search(masked).group(0),  # type: ignore[union-attr]
        )
    if _BASE64_EXEC.search(masked):
        _finding(
            findings,
            "encoded_execution",
            "high",
            "base64-decoded payload piped into an interpreter",
            _BASE64_EXEC.search(masked).group(0),  # type: ignore[union-attr]
        )
    if _DRIVE_ROOT_REDIRECT.search(masked):
        _finding(
            findings,
            "system_path_write",
            "high",
            "redirect writes a file into a drive root",
            _DRIVE_ROOT_REDIRECT.search(masked).group(0),  # type: ignore[union-attr]
        )
    if _POSIX_SYSTEM_REDIRECT.search(masked):
        _finding(
            findings,
            "system_path_write",
            "high",
            "redirect writes into a POSIX system directory",
            _POSIX_SYSTEM_REDIRECT.search(masked).group(0),  # type: ignore[union-attr]
        )
    if _SYSTEM_WRITE_VERB.search(masked):
        _finding(
            findings,
            "system_path_write",
            "high",
            "copy/write verb targets a system directory",
            _SYSTEM_WRITE_VERB.search(masked).group(0),  # type: ignore[union-attr]
        )
    credential = _CREDENTIAL_PATH.search(masked)
    if credential is not None:
        _finding(
            findings,
            "credential_access",
            "high",
            "touches a credential store or private key",
            credential.group(0),
        )
    # diskpart reads a script; `clean` on its own line is the destructive verb.
    if re.search(r"\bdiskpart\b", masked, re.IGNORECASE) and re.search(
        r"(?:^|[\r\n;&])\s*clean\b", masked, re.IGNORECASE
    ):
        _finding(
            findings,
            "disk_destruction",
            "critical",
            "diskpart clean wipes a disk",
            "diskpart clean",
        )


def _scan_traversal(
    command: str, workdir: str | None, findings: list[RiskFinding]
) -> None:
    for segment in _split_segments(command):
        for token in _tokenize(segment):
            escapes, detail = _traversal_escapes(token, workdir)
            if escapes:
                _finding(
                    findings,
                    "path_traversal",
                    "high" if workdir is not None else "medium",
                    detail,
                    token,
                )
                return


def _dedupe(findings: Iterable[RiskFinding]) -> tuple[RiskFinding, ...]:
    ordered = sorted(findings, key=lambda finding: -_SEVERITY_RANK.get(finding.severity, 0))
    seen: set[tuple[str, str]] = set()
    unique: list[RiskFinding] = []
    for finding in ordered:
        key = (finding.label, finding.reason)
        if key in seen:
            continue
        seen.add(key)
        unique.append(finding)
    return tuple(unique)


def _scan(command: str, workdir: str | None, findings: list[RiskFinding], depth: int) -> None:
    if depth > 3:
        return
    _scan_pipes(command, findings)
    _scan_flags(command, findings)
    _scan_traversal(command, workdir, findings)
    for segment in _split_segments(command):
        _analyze_segment(segment, workdir, findings, depth)
    for region in _quote_regions(command):
        if not region.executable_payload:
            continue
        payload = command[region.start + 1 : max(region.start + 1, region.end - 1)]
        if payload.strip():
            _scan(payload, workdir, findings, depth + 1)


def precheck_command(
    command: object,
    *,
    shell: str | None = None,
    workdir: str | None = None,
) -> PrecheckResult:
    """Label obvious destructive or escaping command shapes before spawning.

    *shell* is accepted for caller symmetry (``"bash"`` / ``"pwsh"``); the
    scanner is shared and dialect-agnostic.  *workdir*, when known, turns a
    ``..`` token into a concrete escape judgement against the workspace.
    """
    if not isinstance(command, str) or not command.strip():
        return PrecheckResult(())
    findings: list[RiskFinding] = []
    _scan(command, workdir, findings, 0)
    return PrecheckResult(_dedupe(findings))
