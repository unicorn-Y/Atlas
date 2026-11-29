"""Approval seam: per-session policy plus one-shot request settlement.

Local counterpart of DSH's ``@deepseek-ai/dsh-user-approval`` service
(``packages/interaction/user-approval/src/index.ts``). The upstream seam asks a
Remote Event waterfall and returns one closed outcome; this module keeps the
same vocabulary and policy semantics but addresses each ask by an issued
:data:`ApprovalRequestId` so an in-process caller (route, CLI, engine gate) can
settle it with :meth:`ApprovalService.decide` and inspect the result.

Deliberate differences from upstream, all documented at the call sites:

* A ``'never'`` policy is decided before any pending state exists, so it is
  deterministic regardless of who might have answered.
* Settled outcomes are retained (bounded) so a duplicate decision replays the
  first outcome instead of resolving a future twice.
* ``'unavailable'`` stays in the vocabulary for wiring parity; this module has
  no answerer chain of its own, so it never produces it.

Beyond the upstream seam, each ask carries an automatic risk grade and an
optional ``tool + path prefix`` scope. A user may answer ``allow-session`` for
that exact scope; a grant recorded this way authorizes later asks for the same
session, tool and path prefix (or a narrower one) without ever widening to
other tools. A grant never covers a risk tier above the one it was granted
for, and ``critical`` asks always require a fresh decision.

Audit and observability
-----------------------
The service takes an optional audit sink (see
:mod:`atlas.safety.approval_audit`). Every request, automatic allow/deny,
decision, timeout and cancellation is reported with the risk grade, policy hit,
actor and elapsed milliseconds. The same records are pushed to any
:meth:`ApprovalService.subscribe` queues, so the HTTP/SSE surface can stream
them without polling.

Concurrency contract
--------------------
Every mutation of service state runs under one :class:`asyncio.Lock`, and the
critical sections contain no ``await`` after the lock is taken, so a
check-then-set cannot interleave with another task. Each pending request owns a
private :class:`asyncio.Future`: waking one request can never wake another.
The only mutation outside the lock is the cancellation cleanup in
:meth:`ApprovalService.request` (see its comment): it is synchronous and
contains no ``await``, which is what makes it safe and also what keeps a
cancelled caller from hanging while it waits for a lock it can no longer take.
"""

from __future__ import annotations

import asyncio
import copy
import os
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, NewType

__all__ = [
    "ApprovalDecision",
    "ApprovalError",
    "ApprovalGrant",
    "ApprovalInputAdjustment",
    "ApprovalOutcome",
    "ApprovalPolicy",
    "ApprovalRequest",
    "ApprovalRequestId",
    "ApprovalRisk",
    "ApprovalService",
    "ApprovalSettlement",
    "InvalidApprovalDecisionError",
    "InvalidApprovalPolicyError",
    "UnknownApprovalRequestError",
    "classify_risk",
    "infer_operation",
    "infer_path_prefix",
    "new_approval_request_id",
]


class ApprovalError(Exception):
    """Base class for typed approval failures."""


class UnknownApprovalRequestError(ApprovalError, LookupError):
    """No pending or retained request carries the supplied id."""

    def __init__(self, request_id: object) -> None:
        self.request_id = str(request_id)
        super().__init__(f"unknown approval request: {self.request_id!r}")


class InvalidApprovalPolicyError(ApprovalError, ValueError):
    """A policy value outside :class:`ApprovalPolicy` was supplied."""


class InvalidApprovalDecisionError(ApprovalError, ValueError):
    """A decision value outside :class:`ApprovalDecision` was supplied."""


class ApprovalPolicy(StrEnum):
    """What happens to an ask before anyone is prompted.

    ``ASK`` delegates to whatever answerer the caller wires up; without one the
    request waits until a decision, a timeout, or a session cancellation.
    ``NEVER`` rejects every ask deterministically without registering a pending
    request (the CI / unattended stance).
    """

    ASK = "ask"
    NEVER = "never"


class ApprovalOutcome(StrEnum):
    """Closed approval outcomes; ``ALLOWED_ONCE`` is the only grant.

    Callers fail closed on anything but ``ALLOWED_ONCE``. Values match the DSH
    wire vocabulary so a future adapter does not need a translation table.
    """

    ALLOWED_ONCE = "allowed-once"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    UNAVAILABLE = "unavailable"


class ApprovalDecision(StrEnum):
    """The interactive answer an arbiter may submit for a pending request.

    ``ALLOW`` grants this one ask. ``ALLOW_SESSION`` also records a grant for
    the ask's exact ``session + tool + path prefix`` scope, so the next ask for
    the same scope does not prompt again. ``DENY`` refuses; cancellations and
    timeouts are service-driven and settle as
    :attr:`ApprovalOutcome.CANCELLED` instead.
    """

    ALLOW = "allow"
    ALLOW_SESSION = "allow-session"
    DENY = "deny"

    @property
    def outcome(self) -> ApprovalOutcome:
        """The closed outcome this decision grants."""
        if self is ApprovalDecision.DENY:
            return ApprovalOutcome.REJECTED
        return ApprovalOutcome.ALLOWED_ONCE


class ApprovalRisk(StrEnum):
    """Automatic risk grading shown before a decision is made.

    ``HIGH`` and ``CRITICAL`` asks force a prominent warning in the UI. The
    grade is assigned from the operation type (credential change, install
    script, out-of-workspace write, sandbox escalation, destructive write),
    never from user-supplied wording alone.
    """

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"

    @property
    def forces_warning(self) -> bool:
        return self in (ApprovalRisk.HIGH, ApprovalRisk.CRITICAL)


ApprovalRequestId = NewType("ApprovalRequestId", str)
"""Service-issued identity pairing one ask with its one settlement."""


def new_approval_request_id() -> ApprovalRequestId:
    """Mint a fresh opaque request id."""
    return ApprovalRequestId(uuid.uuid4().hex)


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    """One pending question, frozen at registration.

    ``call_id`` correlates the ask with an already-presented tool call (the UI
    uses it to attach the prompt); ``reason`` is the asker's human-readable
    explanation. Neither is interpreted by the service.
    """

    id: ApprovalRequestId
    session_id: str
    tool_name: str
    call_id: str | None = None
    reason: str | None = None
    created_at: float = 0.0
    risk: ApprovalRisk = ApprovalRisk.MEDIUM
    operation: str = "tool_call"
    path_prefix: str | None = None
    arguments: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ApprovalGrant:
    """A session-scoped authorization for one tool and path prefix.

    A grant with ``path_prefix`` set covers ask paths equal to, or nested
    beneath, that prefix. ``None`` means the grant is tool-wide inside the
    session (only used when the ask carried no path at all). Grants are never
    persisted: closing the session drops them.
    """

    session_id: str
    tool_name: str
    path_prefix: str | None
    risk: ApprovalRisk
    created_at: float
    request_id: ApprovalRequestId


@dataclass(frozen=True, slots=True)
class ApprovalInputAdjustment:
    """One client-side patch to a tool call's arguments before execution.

    Mirrors DSH's ``inputAdjustments`` contract: ``path`` addresses one value
    (a key or a list of keys/indexes) and ``value`` replaces it. The service
    never executes a tool; it only persists the requested replacement so the
    gate that owns execution can apply :meth:`ApprovalService.effective_arguments_of`.
    """

    path: tuple[str | int, ...]
    value: Any = None


@dataclass(frozen=True, slots=True)
class ApprovalSettlement:
    """The retained decision detail for one settled ask.

    ``ApprovalOutcome`` is the closed allow/deny vocabulary; this record keeps
    the richer DSH decision contract beside it (reason, modified input,
    input adjustments and permission updates) so duplicate decisions and late
    readers see exactly the same payload.
    """

    request_id: ApprovalRequestId
    outcome: ApprovalOutcome
    decision: ApprovalDecision | None = None
    reason: str | None = None
    modified_input: dict[str, Any] | None = None
    input_adjustments: tuple[ApprovalInputAdjustment, ...] = ()
    permission_updates: tuple[dict[str, Any], ...] = ()
    session_permission_updates: tuple[dict[str, Any], ...] = ()
    settled_at: float = 0.0


@dataclass(slots=True)
class _Pending:
    """A registered request plus the private future that wakes its waiter."""

    request: ApprovalRequest
    future: asyncio.Future
    # External requests (plugin build approvals) have no waiting coroutine;
    # they register a synchronous hook that runs when the ask settles.
    on_settled: Callable[[ApprovalOutcome], None] | None = None


_RISK_ORDER: dict[ApprovalRisk, int] = {
    ApprovalRisk.LOW: 0,
    ApprovalRisk.MEDIUM: 1,
    ApprovalRisk.HIGH: 2,
    ApprovalRisk.CRITICAL: 3,
}

_CREDENTIAL_MARKERS = (
    "credential", "secret", "vault", "password", "passwd", "api_key", "apikey",
    "token", "private_key", "keychain", "auth",
)
_INSTALL_MARKERS = (
    "install", "plugin_build", "build_script", "lifecycle_script", "package_script",
    "postinstall", "preinstall", "npm_script",
)
_SANDBOX_MARKERS = ("sandbox_escalation", "privilege", "danger_full_access",
                    "full_access")
_WRITE_MARKERS = ("write", "edit", "patch", "append", "mkdir", "copy", "move",
                  "delete", "remove", "rename", "commit")
_READ_MARKERS = ("read", "search", "list", "stat", "glob", "grep", "inspect")

_PATH_ARG_KEYS: tuple[str, ...] = (
    "path", "destination", "target", "file", "file_path", "filename", "cwd",
    "workspace", "dir", "directory", "paths",
)
_DIRECTORY_KEYS = frozenset({"cwd", "workspace", "dir", "directory"})

_SENSITIVE_ARG_KEYS = frozenset({
    "api_key", "apikey", "token", "access_token", "refresh_token", "secret",
    "password", "passwd", "credential", "credentials", "private_key",
    "authorization", "cookie", "auth",
})


def _coerce_policy(value: ApprovalPolicy | str) -> ApprovalPolicy:
    if isinstance(value, ApprovalPolicy):
        return value
    try:
        return ApprovalPolicy(value)
    except ValueError as exc:
        allowed = ", ".join(policy.value for policy in ApprovalPolicy)
        message = f"approval policy must be one of: {allowed}; got {value!r}"
        raise InvalidApprovalPolicyError(message) from exc


_DECISION_ALIASES: dict[str, ApprovalDecision] = {
    "allow": ApprovalDecision.ALLOW,
    "allowed": ApprovalDecision.ALLOW,
    "allowed-once": ApprovalDecision.ALLOW,
    "allow_once": ApprovalDecision.ALLOW,
    "allow-once": ApprovalDecision.ALLOW,
    "approve": ApprovalDecision.ALLOW,
    "approved": ApprovalDecision.ALLOW,
    "yes": ApprovalDecision.ALLOW,
    "true": ApprovalDecision.ALLOW,
    "allow-session": ApprovalDecision.ALLOW_SESSION,
    "allow_session": ApprovalDecision.ALLOW_SESSION,
    "allow-always": ApprovalDecision.ALLOW_SESSION,
    "allow_always": ApprovalDecision.ALLOW_SESSION,
    "always": ApprovalDecision.ALLOW_SESSION,
    "session": ApprovalDecision.ALLOW_SESSION,
    "deny": ApprovalDecision.DENY,
    "denied": ApprovalDecision.DENY,
    "reject": ApprovalDecision.DENY,
    "rejected": ApprovalDecision.DENY,
    "no": ApprovalDecision.DENY,
    "false": ApprovalDecision.DENY,
}


def _coerce_decision(value: ApprovalDecision | str) -> ApprovalDecision:
    if isinstance(value, ApprovalDecision):
        return value
    text = str(value).strip().lower()
    if text in _DECISION_ALIASES:
        return _DECISION_ALIASES[text]
    allowed = ", ".join(decision.value for decision in ApprovalDecision)
    message = f"approval decision must be one of: {allowed}; got {value!r}"
    raise InvalidApprovalDecisionError(message)


def _coerce_risk(value: ApprovalRisk | str) -> ApprovalRisk:
    if isinstance(value, ApprovalRisk):
        return value
    try:
        return ApprovalRisk(value)
    except ValueError as exc:
        allowed = ", ".join(risk.value for risk in ApprovalRisk)
        raise ValueError(f"approval risk must be one of: {allowed}; got {value!r}") from exc


def _max_risk(left: ApprovalRisk, right: ApprovalRisk) -> ApprovalRisk:
    return left if _RISK_ORDER[left] >= _RISK_ORDER[right] else right


def _require_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _path_values(arguments: Mapping[str, Any] | None) -> list[str]:
    """Every path-like value in an ask's arguments, in declaration order."""
    if not isinstance(arguments, Mapping):
        return []
    found: list[str] = []
    for key in _PATH_ARG_KEYS:
        if key not in arguments:
            continue
        value = arguments[key]
        if isinstance(value, str) and value.strip():
            found.append(value)
        elif isinstance(value, (list, tuple)):
            found.extend(item for item in value if isinstance(item, str) and item.strip())
    return found


def _is_outside(path: str, workspace: str | None) -> bool:
    if not workspace:
        return False
    try:
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            # Relative tool paths address the workspace, not the server's cwd.
            candidate = Path(workspace).expanduser() / candidate
        candidate = candidate.resolve(strict=False)
    except (OSError, ValueError):
        return True
    try:
        root = Path(workspace).expanduser().resolve(strict=False)
    except (OSError, ValueError):
        return False
    try:
        candidate.relative_to(root)
    except ValueError:
        return True
    return False


def infer_operation(
    tool_name: str,
    arguments: Mapping[str, Any] | None = None,
    *,
    workspace: str | None = None,
) -> str:
    """Name the kind of operation an ask represents.

    The classification is intentionally lexical and conservative: it is used
    for risk grading and UI wording, never as the only gate. Unknown tools land
    on ``tool_call`` (medium) rather than being assumed benign.
    """
    tool = str(tool_name or "").strip().lower()
    args = arguments if isinstance(arguments, Mapping) else {}
    if "sandbox_permissions" in args:
        return "sandbox_escalation"
    if any(marker in tool for marker in _CREDENTIAL_MARKERS) or any(
        str(key).lower() in _SENSITIVE_ARG_KEYS for key in args
    ):
        return "credential_change"
    if any(marker in tool for marker in _INSTALL_MARKERS):
        return "install_script"
    paths = _path_values(args)
    if paths and any(_is_outside(path, workspace) for path in paths):
        return "out_of_bounds_write"
    if any(marker in tool for marker in ("delete", "remove", "rm_")):
        return "destructive_write"
    if any(marker in tool for marker in _WRITE_MARKERS):
        return "workspace_write"
    if any(marker in tool for marker in _READ_MARKERS):
        return "read_only"
    return "tool_call"


def classify_risk(
    tool_name: str = "",
    arguments: Mapping[str, Any] | None = None,
    *,
    operation: str | None = None,
    workspace: str | None = None,
    explicit: ApprovalRisk | str | None = None,
) -> tuple[ApprovalRisk, str]:
    """Grade an ask and return ``(risk, operation)``.

    Credential changes and ``danger-full-access`` escalations are
    ``critical``; out-of-workspace writes, install/build scripts and
    destructive writes are ``high``; read-only asks are ``low``; everything
    unknown stays ``medium``. An explicit grade can raise this, never lower it.
    """
    op = str(operation or infer_operation(tool_name, arguments, workspace=workspace))
    args = arguments if isinstance(arguments, Mapping) else {}
    lowered = op.lower()
    risk = ApprovalRisk.MEDIUM
    if "credential" in lowered:
        risk = ApprovalRisk.CRITICAL
    elif "sandbox" in lowered or "privilege" in lowered or "danger" in lowered:
        mode = str(args.get("sandbox_permissions") or "").lower()
        risk = ApprovalRisk.CRITICAL if mode == "danger-full-access" else ApprovalRisk.HIGH
    elif any(marker in lowered for marker in _INSTALL_MARKERS):
        risk = ApprovalRisk.HIGH
    elif "out_of_bounds" in lowered or "outside_workspace" in lowered:
        risk = ApprovalRisk.HIGH
    elif "destructive" in lowered:
        risk = ApprovalRisk.HIGH
    elif "read" in lowered or "observe" in lowered:
        risk = ApprovalRisk.LOW
    if explicit is not None:
        risk = _max_risk(risk, _coerce_risk(explicit))
    return risk, op


def infer_path_prefix(
    tool_name: str, arguments: Mapping[str, Any] | None = None,
) -> str | None:
    """The narrowest path scope an allow-session grant should cover.

    Directory-ish arguments (``cwd``, ``workspace``, ``dir``) are used whole;
    a file path is granted as that exact file, not its parent directory, so one
    "allow this file for the session" cannot silently authorize its siblings.
    """
    del tool_name
    if not isinstance(arguments, Mapping):
        return None
    for key in _PATH_ARG_KEYS:
        value = arguments.get(key)
        if isinstance(value, (list, tuple)):
            value = next((item for item in value if isinstance(item, str) and item.strip()), None)
        if not isinstance(value, str) or not value.strip():
            continue
        try:
            normalized = os.path.normpath(os.path.expanduser(value.strip()))
        except (OSError, ValueError):
            continue
        if key in _DIRECTORY_KEYS or value.rstrip().endswith(("/", "\\")):
            return normalized
        return normalized
    return None


def _path_matches(grant: str | None, asked: str | None) -> bool:
    """True when ``asked`` is the grant scope or nests beneath it."""
    if grant is None:
        # Tool-wide grants are only recorded when the ask carried no path.
        return asked is None
    if asked is None:
        return False
    granted = os.path.normcase(grant)
    candidate = os.path.normcase(asked)
    if candidate == granted:
        return True
    separator = os.sep
    return candidate.startswith(granted.rstrip(separator) + separator)


def _coerce_modified_input(value: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Validate a full replacement of a tool's arguments."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("modified_input must be a mapping or None")
    return dict(value)


def _coerce_input_adjustments(
    values: object,
) -> tuple[ApprovalInputAdjustment, ...]:
    """Normalize DSH ``inputAdjustments`` entries (``{path, value}``).

    ``path`` is either one key/index or a sequence of them. The normalized
    record keeps the path as a tuple so duplicate decisions replay the same
    value and a later reader cannot mutate the retained settlement.
    """
    if values is None:
        return ()
    if isinstance(values, (str, bytes, Mapping)) or not hasattr(values, "__iter__"):
        raise ValueError("input_adjustments must be an iterable of mappings")
    adjustments: list[ApprovalInputAdjustment] = []
    for item in values:
        if not isinstance(item, Mapping):
            raise ValueError("input_adjustments entries must be mappings")
        raw_path = item.get("path")
        if isinstance(raw_path, (str, int)) and not isinstance(raw_path, bool):
            path: tuple[str | int, ...] = (raw_path,)
        elif isinstance(raw_path, (list, tuple)) and raw_path:
            path = tuple(raw_path)
        else:
            raise ValueError("input_adjustments.path must be a key or a non-empty sequence")
        if any(
            not isinstance(part, (str, int)) or isinstance(part, bool)
            for part in path
        ):
            raise ValueError("input_adjustments.path entries must be strings or integers")
        adjustments.append(
            ApprovalInputAdjustment(path=path, value=item.get("value")),
        )
    return tuple(adjustments)


def _coerce_permission_updates(
    values: object,
    *,
    field: str,
) -> tuple[dict[str, Any], ...]:
    """Normalize ``permissionUpdates`` / ``sessionPermissionUpdates`` entries."""
    if values is None:
        return ()
    if isinstance(values, (str, bytes, Mapping)) or not hasattr(values, "__iter__"):
        raise ValueError(f"{field} must be an iterable of mappings")
    updates: list[dict[str, Any]] = []
    for item in values:
        if not isinstance(item, Mapping):
            raise ValueError(f"{field} entries must be mappings")
        update = dict(item)
        tool = update.get("tool") or update.get("tool_name")
        if tool is not None and (not isinstance(tool, str) or not tool.strip()):
            raise ValueError(f"{field}.tool must be a non-empty string")
        updates.append(update)
    return tuple(updates)


def _apply_input_adjustments(
    arguments: Mapping[str, Any],
    adjustments: tuple[ApprovalInputAdjustment, ...],
) -> dict[str, Any]:
    """Apply normalized adjustments to a deep copy of ``arguments``."""
    result: dict[str, Any] = copy.deepcopy(dict(arguments))
    for adjustment in adjustments:
        path = adjustment.path
        target: Any = result
        for part in path[:-1]:
            if isinstance(part, int):
                if not isinstance(target, list) or not 0 <= part < len(target):
                    raise ValueError("input_adjustments path does not exist")
                target = target[part]
            else:
                if not isinstance(target, dict) or part not in target:
                    raise ValueError("input_adjustments path does not exist")
                target = target[part]
        final = path[-1]
        if isinstance(final, int):
            if not isinstance(target, list) or not 0 <= final < len(target):
                raise ValueError("input_adjustments path does not exist")
            target[final] = adjustment.value
        else:
            if not isinstance(target, dict) or final not in target:
                raise ValueError("input_adjustments path does not exist")
            target[final] = adjustment.value
    return result


class ApprovalService:
    """Per-session approval policy and one-shot settlement of pending asks."""

    def __init__(
        self,
        *,
        default_policy: ApprovalPolicy | str = ApprovalPolicy.ASK,
        history_limit: int = 1024,
        audit: Callable[[dict[str, Any]], None] | Any | None = None,
    ) -> None:
        """Build a service for the current (single) event loop.

        :param default_policy: policy for sessions without an override.
        :param history_limit: settled outcomes retained for duplicate-decision
            replay; older entries are dropped first.
        :param audit: callable receiving one record dict, or an object with a
            ``record(record)`` method (for example
            :class:`atlas.safety.approval_audit.ApprovalAuditLog`). Failures in
            the sink never fail an approval.
        """
        if not isinstance(history_limit, int) or history_limit < 1:
            raise ValueError("history_limit must be a positive integer")
        self._default_policy = _coerce_policy(default_policy)
        self._history_limit = history_limit
        self._audit = audit
        self._lock = asyncio.Lock()
        self._pending: dict[ApprovalRequestId, _Pending] = {}
        # Ordered so trimming drops the oldest settlement first.
        self._outcomes: OrderedDict[ApprovalRequestId, ApprovalOutcome] = OrderedDict()
        # Rich DSH decision payloads (reason / modified input / adjustments /
        # permission updates) retained with the same lifetime as the outcome.
        self._settlements: OrderedDict[ApprovalRequestId, ApprovalSettlement] = OrderedDict()
        # Original ask retained beside a settlement so a late reader can still
        # rebuild the effective arguments after the pending entry is gone.
        self._settled_requests: OrderedDict[ApprovalRequestId, ApprovalRequest] = OrderedDict()
        # Human reason attached to a rejection, retained beside the outcome so
        # a tool gate can show it without widening the closed outcome enum.
        self._reasons: OrderedDict[ApprovalRequestId, str] = OrderedDict()
        self._overrides: dict[str, ApprovalPolicy] = {}
        # Grants are keyed by (session, tool, normalized path prefix). Nothing
        # is persisted: a session's grants die with the service process.
        self._grants: dict[tuple[str, str, str], ApprovalGrant] = {}
        # Session-scoped permission updates supplied with an allow decision.
        # They are the durable half of DSH's ``sessionPermissionUpdates``: a
        # later ask in the same session sees the recorded rule and can skip the
        # prompt. Plain ``permissionUpdates`` are retained per session too so
        # the owner of the durable grant store can apply them out of band.
        self._permission_updates: dict[str, list[dict[str, Any]]] = {}
        self._session_permission_updates: dict[str, list[dict[str, Any]]] = {}
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    @property
    def default_policy(self) -> ApprovalPolicy:
        """The policy used by sessions without an override."""
        return self._default_policy

    @property
    def audit_sink(self) -> Any:
        """The configured audit sink (``None`` when unwired)."""
        return self._audit

    async def set_policy(self, session_id: str, policy: ApprovalPolicy | str) -> ApprovalPolicy:
        """Set the durable policy override for exactly one session.

        Applies to asks made after this call; already-pending asks keep their
        own lifetime and are not re-decided (the asker asked under the old
        policy and must be answered or cancelled explicitly).

        :param session_id: session whose subsequent asks follow ``policy``.
        :param policy: ``'ask'`` or ``'never'``.
        :returns: the coerced policy now in effect.
        :raises InvalidApprovalPolicyError: when ``policy`` is outside the enum.
        """
        session = _require_text(session_id, "session_id")
        coerced = _coerce_policy(policy)
        async with self._lock:
            self._overrides[session] = coerced
        return coerced

    def override_of(self, session_id: str) -> ApprovalPolicy | None:
        """Return the session's explicit override, if it has one.

        Reads do not touch the lock: a single ``dict.get`` cannot observe a
        half-applied mutation, and every mutation is a whole-value assignment.
        """
        return self._overrides.get(_require_text(session_id, "session_id"))

    def effective_policy(self, session_id: str) -> ApprovalPolicy:
        """Return the policy that governs the session's next ask."""
        return self.override_of(session_id) or self._default_policy

    def pending_ids(self, session_id: str | None = None) -> tuple[ApprovalRequestId, ...]:
        """Ids of asks still waiting for a decision, oldest first."""
        if session_id is None:
            return tuple(self._pending)
        session = _require_text(session_id, "session_id")
        return tuple(
            request_id
            for request_id, pending in self._pending.items()
            if pending.request.session_id == session
        )

    def pending_requests(self, session_id: str | None = None) -> tuple[ApprovalRequest, ...]:
        """The frozen requests still waiting for a decision, oldest first."""
        if session_id is None:
            return tuple(pending.request for pending in self._pending.values())
        session = _require_text(session_id, "session_id")
        return tuple(
            pending.request
            for pending in self._pending.values()
            if pending.request.session_id == session
        )

    def find_pending_by_call_id(self, call_id: str) -> ApprovalRequest | None:
        """The pending ask presented under ``call_id``, if any.

        A ``call_id`` is the frontend event id (``approval:<tool-call-id>``), so
        this is the bridge from a transport response to the service request it
        settles. Reads never take the lock.
        """
        if not call_id:
            return None
        for pending in self._pending.values():
            if pending.request.call_id == call_id:
                return pending.request
        return None

    def outcome_of(self, request_id: ApprovalRequestId | str) -> ApprovalOutcome | None:
        """The retained outcome for an id, or ``None`` while still pending."""
        try:
            key = self._request_key(request_id)
        except UnknownApprovalRequestError:
            return None
        return self._outcomes.get(key)

    def reason_of(self, request_id: ApprovalRequestId | str) -> str | None:
        """The decision reason retained for a settled ask, if it had one."""
        try:
            key = self._request_key(request_id)
        except UnknownApprovalRequestError:
            return None
        return self._reasons.get(key)

    def settlement_of(self, request_id: ApprovalRequestId | str) -> ApprovalSettlement | None:
        """The richer retained settlement (modified input, updates, reason).

        Returns ``None`` while the ask is still pending or after history
        trimming. A denied ask still has a settlement, so callers can read the
        reason and any session permission updates from one place.
        """
        try:
            key = self._request_key(request_id)
        except UnknownApprovalRequestError:
            return None
        return self._settlements.get(key)

    def effective_arguments_of(
        self, request_id: ApprovalRequestId | str,
    ) -> dict[str, Any] | None:
        """The tool arguments to execute after an allowed modified-input decision.

        ``None`` means no replacement was requested, or the ask was not
        allowed. The service never mutates the caller's dict; a new dict is
        built from the original request's arguments before applying the
        recorded ``modified_input`` / ``input_adjustments``.
        """
        settlement = self.settlement_of(request_id)
        if settlement is None or settlement.outcome is not ApprovalOutcome.ALLOWED_ONCE:
            return None
        if settlement.modified_input is None and not settlement.input_adjustments:
            return None
        key = self._request_key(request_id)
        pending_request = self._request_for(key)
        base = dict(pending_request.arguments) if pending_request is not None else {}
        if settlement.modified_input is not None:
            base = copy.deepcopy(dict(settlement.modified_input))
        return _apply_input_adjustments(base, settlement.input_adjustments)

    def permission_updates(self, session_id: str | None = None) -> tuple[dict[str, Any], ...]:
        """Retained non-session permission updates (newest last)."""
        if session_id is None:
            return tuple(
                update
                for updates in self._permission_updates.values()
                for update in updates
            )
        session = _require_text(session_id, "session_id")
        return tuple(self._permission_updates.get(session, ()))

    def session_permission_updates(
        self, session_id: str | None = None,
    ) -> tuple[dict[str, Any], ...]:
        """Retained session-scoped permission updates (newest last)."""
        if session_id is None:
            return tuple(
                update
                for updates in self._session_permission_updates.values()
                for update in updates
            )
        session = _require_text(session_id, "session_id")
        return tuple(self._session_permission_updates.get(session, ()))

    def _request_for(self, request_id: ApprovalRequestId) -> ApprovalRequest | None:
        """The pending request or its retained settlement's original ask."""
        pending = self._pending.get(request_id)
        if pending is not None:
            return pending.request
        return self._settled_requests.get(request_id)

    def grants(self, session_id: str | None = None) -> tuple[ApprovalGrant, ...]:
        """Session grants in creation order (all sessions when omitted)."""
        values = list(self._grants.values())
        if session_id is None:
            return tuple(values)
        session = _require_text(session_id, "session_id")
        return tuple(grant for grant in values if grant.session_id == session)

    async def revoke_grant(
        self, session_id: str, tool_name: str, path_prefix: str | None,
    ) -> bool:
        """Drop one exact grant. Returns whether it existed."""
        session = _require_text(session_id, "session_id")
        tool = _require_text(tool_name, "tool_name")
        key = (session, tool, self._prefix_key(path_prefix))
        async with self._lock:
            return self._grants.pop(key, None) is not None

    async def clear_grants(self, session_id: str | None = None) -> int:
        """Drop all session grants (or exactly one session's)."""
        async with self._lock:
            if session_id is None:
                count = len(self._grants)
                self._grants.clear()
                return count
            session = _require_text(session_id, "session_id")
            keys = [key for key in self._grants if key[0] == session]
            for key in keys:
                del self._grants[key]
            return len(keys)

    async def request(
        self,
        *,
        tool_name: str,
        session_id: str = "default",
        call_id: str | None = None,
        reason: str | None = None,
        timeout: float | None = None,
        on_pending: Callable[[ApprovalRequest], None] | None = None,
        operation: str | None = None,
        risk: ApprovalRisk | str | None = None,
        path_prefix: str | None = None,
        arguments: Mapping[str, Any] | None = None,
    ) -> ApprovalOutcome:
        """Register one ask and await its single settlement.

        The request is registered under a fresh id and the caller's
        ``on_pending`` callback (if any) receives the frozen
        :class:`ApprovalRequest` so an arbiter can publish the id before the
        first await; without a callback the ask can still be settled through
        :meth:`pending_ids`.

        Exactly one settlement wakes this call: :meth:`decide` with the issued
        id, :meth:`cancel_session` for this session, ``timeout`` elapsing, or
        cancellation of the awaiting task. Timeout/cancellation settle the ask
        as :attr:`ApprovalOutcome.CANCELLED` and leave nothing pending.

        :param tool_name: tool whose operation needs a decision.
        :param session_id: session whose policy applies and whose cancellation
            settles this ask.
        :param call_id: exact tool call, when the asker has one.
        :param reason: asker's human-readable explanation.
        :param timeout: seconds to wait; ``None`` waits indefinitely.
        :param on_pending: optional publication hook run once after
            registration and before waiting.
        :param operation: operation kind; inferred from the tool and arguments
            when omitted.
        :param risk: explicit grade; automatic grading may still raise it.
        :param path_prefix: allow-session grant scope; inferred when omitted.
        :param arguments: the ask's arguments, used for grading, scope
            inference and the audit record (scrubbed by the audit sink).
        :returns: the closed outcome; ``ALLOWED_ONCE`` is the only grant.
        :raises ValueError: for empty identifiers or a negative timeout.
        :raises InvalidApprovalPolicyError: if the session override is corrupt.
        """
        tool = _require_text(tool_name, "tool_name")
        session = _require_text(session_id, "session_id")
        if timeout is not None:
            timeout = float(timeout)
            if timeout < 0:
                raise ValueError("timeout must be non-negative or None")
        resolved_risk, resolved_operation = classify_risk(
            tool, arguments, operation=operation, explicit=risk,
        )
        resolved_prefix = (
            self._normalize_prefix(path_prefix)
            if path_prefix is not None else infer_path_prefix(tool, arguments)
        )
        loop = asyncio.get_running_loop()
        request = ApprovalRequest(
            id=new_approval_request_id(),
            session_id=session,
            tool_name=tool,
            call_id=call_id,
            reason=reason,
            created_at=time.time(),
            risk=resolved_risk,
            operation=resolved_operation,
            path_prefix=resolved_prefix,
            arguments=dict(arguments or {}),
        )
        auto_outcome: ApprovalOutcome | None = None
        auto_source = "policy_denied"
        async with self._lock:
            # 'never' is decided here, before a future exists: the outcome is
            # knowable without asking and must not depend on who is listening.
            if self._policy_for(session) is ApprovalPolicy.NEVER:
                self._record_outcome(request.id, ApprovalOutcome.REJECTED)
                auto_outcome = ApprovalOutcome.REJECTED
            else:
                grant = self._match_grant_locked(request)
                if grant is not None:
                    self._record_outcome(request.id, ApprovalOutcome.ALLOWED_ONCE)
                    auto_outcome = ApprovalOutcome.ALLOWED_ONCE
                    auto_source = "session_grant"
                else:
                    future: asyncio.Future = loop.create_future()
                    self._pending[request.id] = _Pending(request=request, future=future)
        if auto_outcome is not None:
            self._record_auto_settlement(request, auto_outcome)
            self._audit_event(
                auto_source, request, outcome=auto_outcome, source=auto_source,
                actor="policy",
            )
            return auto_outcome
        self._audit_event("requested", request)
        try:
            if on_pending is not None:
                on_pending(request)
            if timeout is None:
                return await future
            # Shield the request's own future: wait_for cancels only the
            # wrapper on timeout, so the still-pending future can be settled
            # CANCELLED here instead of surfacing InvalidStateError. Shield on
            # a Future creates a wrapper Future, not a Task, so nothing is left
            # scheduled behind the timeout.
            return await asyncio.wait_for(asyncio.shield(future), timeout)
        except TimeoutError:
            return self._settle(request.id, ApprovalOutcome.CANCELLED, source="timeout")
        except asyncio.CancelledError:
            # Awaiting the lock during cancellation can hang or re-raise, so
            # cleanup is a synchronous settle: it removes the pending entry and
            # resolves the future in one uninterrupted step (no await), then the
            # cancellation propagates to the caller.
            self._settle(request.id, ApprovalOutcome.CANCELLED, source="caller_cancelled")
            raise
        except BaseException:
            # The publication hook failed; the ask must not stay registered
            # without a waiter.
            self._settle(request.id, ApprovalOutcome.CANCELLED, source="publish_failed")
            raise

    async def register_external(
        self,
        *,
        tool_name: str,
        session_id: str,
        call_id: str | None = None,
        reason: str | None = None,
        operation: str | None = None,
        risk: ApprovalRisk | str | None = None,
        path_prefix: str | None = None,
        arguments: Mapping[str, Any] | None = None,
        on_settled: Callable[[ApprovalOutcome], None] | None = None,
    ) -> ApprovalRequest:
        """Register an ask that is settled by an external decision surface.

        Used for plugin lifecycle/build approvals, whose existing installer
        waits on its own event. The returned request is visible in the same
        pending list and audit trail as tool asks; :meth:`decide` runs
        ``on_settled`` synchronously after the usual audit record.
        """
        tool = _require_text(tool_name, "tool_name")
        session = _require_text(session_id, "session_id")
        resolved_risk, resolved_operation = classify_risk(
            tool, arguments, operation=operation, explicit=risk,
        )
        resolved_prefix = (
            self._normalize_prefix(path_prefix)
            if path_prefix is not None else infer_path_prefix(tool, arguments)
        )
        request = ApprovalRequest(
            id=new_approval_request_id(),
            session_id=session,
            tool_name=tool,
            call_id=call_id,
            reason=reason,
            created_at=time.time(),
            risk=resolved_risk,
            operation=resolved_operation,
            path_prefix=resolved_prefix,
            arguments=dict(arguments or {}),
        )
        future = asyncio.get_running_loop().create_future()
        async with self._lock:
            if self._policy_for(session) is ApprovalPolicy.NEVER:
                self._record_outcome(request.id, ApprovalOutcome.REJECTED)
                outcome = ApprovalOutcome.REJECTED
            else:
                self._pending[request.id] = _Pending(
                    request=request, future=future, on_settled=on_settled,
                )
                outcome = None
        if outcome is not None:
            self._record_auto_settlement(request, outcome)
            self._audit_event(
                "policy_denied", request, outcome=outcome,
                source="policy_denied", actor="policy",
            )
            return request
        self._audit_event("requested", request)
        return request

    async def decide(
        self,
        request_id: ApprovalRequestId | str,
        decision: ApprovalDecision | str,
        *,
        actor: str = "user",
        source: str = "api",
        reason: str | None = None,
        modified_input: Mapping[str, Any] | None = None,
        input_adjustments: object = None,
        permission_updates: object = None,
        session_permission_updates: object = None,
    ) -> ApprovalOutcome:
        """Settle a pending ask exactly once with an interactive decision.

        Idempotent by construction: the first settlement (decision, timeout,
        cancellation) is retained and replayed, so a duplicate or conflicting
        decision returns the original outcome and never resolves the future a
        second time. Deciding an ask that was already cancelled returns
        ``CANCELLED``.

        ``ALLOW_SESSION`` additionally records a session grant for the ask's
        tool and path prefix. A ``critical`` ask never creates such a grant:
        the session answer only allows that one call.

        ``modified_input`` replaces the tool arguments for this one call;
        ``input_adjustments`` patches individual values (DSH
        ``inputAdjustments``). Both are only valid on an allowing decision.
        ``session_permission_updates`` may also carry allow rules that become
        session grants for the named tool/path scope.

        :param request_id: id issued for the ask.
        :param decision: ``'allow'``, ``'allow-session'`` or ``'deny'``.
        :param actor: who decided (``user`` / ``gateway`` / ``telegram``).
        :param source: transport that carried the decision.
        :param reason: optional human-readable decision reason.
        :param modified_input: full replacement of the ask's arguments.
        :param input_adjustments: iterable of ``{path, value}`` patches.
        :param permission_updates: iterable of durable permission-rule updates.
        :param session_permission_updates: iterable of session-scoped updates.
        :returns: the outcome that settled the ask (possibly an earlier one).
        :raises UnknownApprovalRequestError: when no pending or retained ask has the
            id.
        :raises InvalidApprovalDecisionError: when ``decision`` is outside the enum.
        :raises ValueError: when modified input/adjustments are malformed or
            supplied with a denying decision.
        """
        verdict = _coerce_decision(decision)
        key = self._request_key(request_id)
        replacement = _coerce_modified_input(modified_input)
        adjustments = _coerce_input_adjustments(input_adjustments)
        durable_updates = _coerce_permission_updates(
            permission_updates, field="permission_updates",
        )
        session_updates = _coerce_permission_updates(
            session_permission_updates, field="session_permission_updates",
        )
        if verdict is ApprovalDecision.DENY and (
            replacement is not None or adjustments
        ):
            raise ValueError("modified_input/input_adjustments require an allowing decision")
        async with self._lock:
            settled = self._outcomes.get(key)
            if settled is not None:
                return settled
            pending = self._pending.get(key)
            if pending is None:
                raise UnknownApprovalRequestError(key)
            if replacement is not None or adjustments:
                base = replacement if replacement is not None else dict(pending.request.arguments)
                # Fail at decision time: an adjustment that addresses a missing
                # path must not leave a "successful" allow that later cannot run.
                _apply_input_adjustments(base, adjustments)
            if verdict is ApprovalDecision.ALLOW_SESSION:
                self._grant_locked(pending.request)
            if session_updates:
                self._apply_session_permission_updates_locked(pending.request, session_updates)
            self._remember_permission_updates_locked(
                pending.request.session_id, durable_updates, session_updates,
            )
            return self._settle(
                key, verdict.outcome, source=source, actor=actor,
                decision=verdict.value, reason=reason,
                modified_input=replacement,
                input_adjustments=adjustments,
                permission_updates=durable_updates,
                session_permission_updates=session_updates,
            )

    async def decide_by_call_id(
        self,
        call_id: str,
        decision: ApprovalDecision | str,
        *,
        actor: str = "user",
        source: str = "ws",
        reason: str | None = None,
    ) -> ApprovalOutcome | None:
        """Settle the pending ask presented under ``call_id``.

        Returns ``None`` when no ask carries that call id (the transport should
        then fall back to any legacy future). The lookup is a lock-free read;
        the decision itself goes through the normal idempotent path.
        """
        request = self.find_pending_by_call_id(call_id)
        if request is None:
            return None
        return await self.decide(request.id, decision, actor=actor, source=source,
                                 reason=reason)

    async def cancel(
        self,
        request_id: ApprovalRequestId | str,
        *,
        source: str = "cancel",
        actor: str = "system",
    ) -> ApprovalOutcome:
        """Cancel one pending ask; already-settled ids replay their outcome."""
        key = self._request_key(request_id)
        async with self._lock:
            settled = self._outcomes.get(key)
            if settled is not None:
                return settled
            if key not in self._pending:
                raise UnknownApprovalRequestError(key)
            return self._settle(
                key, ApprovalOutcome.CANCELLED, source=source, actor=actor,
            )

    async def cancel_session(self, session_id: str) -> tuple[ApprovalRequestId, ...]:
        """Cancel every ask registered for one session.

        Each cancelled ask settles ``CANCELLED`` immediately and its waiter
        wakes; the settled outcome is retained, so a later :meth:`decide` is an
        idempotent replay rather than an unknown-id error.

        :param session_id: session whose pending asks are withdrawn.
        :returns: ids settled by this call, in registration order.
        """
        session = _require_text(session_id, "session_id")
        async with self._lock:
            cancelled = tuple(
                request_id
                for request_id, pending in self._pending.items()
                if pending.request.session_id == session
            )
            for request_id in cancelled:
                self._settle(
                    request_id, ApprovalOutcome.CANCELLED,
                    source="session_cancelled", actor="session",
                )
            return cancelled

    async def cancel_all(self) -> tuple[ApprovalRequestId, ...]:
        """Cancel every pending ask (lifespan shutdown / test cleanup)."""
        async with self._lock:
            cancelled = tuple(self._pending)
            for request_id in cancelled:
                self._settle(
                    request_id, ApprovalOutcome.CANCELLED,
                    source="service_cancelled", actor="system",
                )
            return cancelled

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        """A queue receiving one audit record per approval lifecycle event.

        The queue is bounded (256); a slow consumer drops its oldest record
        instead of blocking the approval path.
        """
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        """Stop publishing to a queue returned by :meth:`subscribe`."""
        self._subscribers.discard(queue)

    # -- internals ---------------------------------------------------------

    @staticmethod
    def _prefix_key(path_prefix: str | None) -> str:
        return "" if path_prefix is None else os.path.normcase(path_prefix)

    @staticmethod
    def _normalize_prefix(path_prefix: str | None) -> str | None:
        if path_prefix is None:
            return None
        value = str(path_prefix).strip()
        if not value:
            return None
        try:
            return os.path.normpath(os.path.expanduser(value))
        except (OSError, ValueError):
            return value

    def _match_grant_locked(self, request: ApprovalRequest) -> ApprovalGrant | None:
        """The session grant covering this ask, if one exists.

        The grant must match session, tool and path; its recorded risk must be
        at least the ask's risk. ``critical`` asks are never auto-allowed.
        """
        if request.risk is ApprovalRisk.CRITICAL:
            return None
        for grant in self._grants.values():
            if grant.session_id != request.session_id:
                continue
            if grant.tool_name != request.tool_name:
                continue
            if not _path_matches(grant.path_prefix, request.path_prefix):
                continue
            if _RISK_ORDER[request.risk] > _RISK_ORDER[grant.risk]:
                continue
            return grant
        return None

    def _grant_locked(self, request: ApprovalRequest) -> ApprovalGrant | None:
        """Record the session grant an ``ALLOW_SESSION`` decision implies."""
        if request.risk is ApprovalRisk.CRITICAL:
            # A critical ask may be allowed once, but never folded into a
            # standing session scope: credentials and sandbox escapes are
            # exactly the calls a blind replay must not authorize.
            return None
        return self._record_grant_locked(
            session_id=request.session_id,
            tool_name=request.tool_name,
            path_prefix=request.path_prefix,
            risk=request.risk,
            request_id=request.id,
            request=request,
        )

    def _record_grant_locked(
        self,
        *,
        session_id: str,
        tool_name: str,
        path_prefix: str | None,
        risk: ApprovalRisk,
        request_id: ApprovalRequestId,
        request: ApprovalRequest | None = None,
    ) -> ApprovalGrant | None:
        """Create one session grant from an explicit scope, deduplicating by key."""
        if risk is ApprovalRisk.CRITICAL:
            return None
        prefix = self._normalize_prefix(path_prefix)
        key = (session_id, tool_name, self._prefix_key(prefix))
        existing = self._grants.get(key)
        if existing is not None:
            return existing
        grant = ApprovalGrant(
            session_id=session_id,
            tool_name=tool_name,
            path_prefix=prefix,
            risk=risk,
            created_at=time.time(),
            request_id=request_id,
        )
        self._grants[key] = grant
        if request is not None:
            self._audit_event(
                "grant_created", request, outcome=ApprovalOutcome.ALLOWED_ONCE,
                source="session_grant", actor="user",
                extra={"grant": {
                    "session_id": grant.session_id,
                    "tool": grant.tool_name,
                    "path_prefix": grant.path_prefix,
                    "risk": grant.risk.value,
                }},
            )
        return grant

    def _apply_session_permission_updates_locked(
        self,
        request: ApprovalRequest,
        updates: tuple[dict[str, Any], ...],
    ) -> None:
        """Turn ``sessionPermissionUpdates`` allow rules into session grants.

        The contract is intentionally narrow: only an allow-like behavior with
        a concrete ``tool`` name creates a grant. ``ask``/``deny`` updates are
        retained (the caller owns their lasting effect) but never widened into
        an auto-allow here.
        """
        allow_behaviors = {"allow", "allow-session", "allow_session", "always", "allow_always"}
        for update in updates:
            behavior = str(update.get("behavior") or update.get("decision") or "").lower()
            if behavior not in allow_behaviors:
                continue
            tool = update.get("tool") or update.get("tool_name")
            if not isinstance(tool, str) or not tool.strip():
                continue
            scope = (
                update.get("path_prefix") if "path_prefix" in update
                else update.get("pathPrefix")
            )
            prefix = (
                self._normalize_prefix(scope)
                if isinstance(scope, str) and scope.strip()
                else request.path_prefix if tool == request.tool_name else None
            )
            self._record_grant_locked(
                session_id=request.session_id,
                tool_name=tool.strip(),
                path_prefix=prefix,
                risk=request.risk,
                request_id=request.id,
                request=request,
            )

    def _remember_permission_updates_locked(
        self,
        session_id: str,
        permission_updates: tuple[dict[str, Any], ...],
        session_permission_updates: tuple[dict[str, Any], ...],
    ) -> None:
        """Retain both update lists for the session in decision order."""
        if permission_updates:
            self._permission_updates.setdefault(session_id, []).extend(
                copy.deepcopy(dict(item)) for item in permission_updates
            )
        if session_permission_updates:
            self._session_permission_updates.setdefault(session_id, []).extend(
                copy.deepcopy(dict(item)) for item in session_permission_updates
            )

    def _policy_for(self, session_id: str) -> ApprovalPolicy:
        """Effective policy while the caller holds the lock."""
        return self._overrides.get(session_id, self._default_policy)

    def _settle(
        self,
        request_id: ApprovalRequestId,
        outcome: ApprovalOutcome,
        *,
        source: str = "service",
        actor: str = "system",
        decision: str | None = None,
        reason: str | None = None,
        modified_input: dict[str, Any] | None = None,
        input_adjustments: tuple[ApprovalInputAdjustment, ...] = (),
        permission_updates: tuple[dict[str, Any], ...] = (),
        session_permission_updates: tuple[dict[str, Any], ...] = (),
    ) -> ApprovalOutcome:
        """Resolve one ask, first settlement wins.

        Synchronous and free of awaits: it must stay safe to call from the
        cancellation path, where taking the lock is not guaranteed to return.
        Runs either under the lock (decide / cancel_session) or in the
        cancellation cleanup, never concurrently with itself for one id.
        """
        existing = self._outcomes.get(request_id)
        if existing is not None:
            return existing
        pending = self._pending.pop(request_id, None)
        if pending is not None and not pending.future.done():
            pending.future.set_result(outcome)
        self._record_outcome(request_id, outcome)
        if pending is not None:
            self._settled_requests[request_id] = pending.request
            self._settlements[request_id] = ApprovalSettlement(
                request_id=request_id,
                outcome=outcome,
                decision=ApprovalDecision(decision) if decision is not None else None,
                reason=str(reason)[:1000] if reason else None,
                modified_input=copy.deepcopy(modified_input),
                input_adjustments=input_adjustments,
                permission_updates=permission_updates,
                session_permission_updates=session_permission_updates,
                settled_at=time.time(),
            )
        if reason:
            self._reasons[request_id] = str(reason)[:1000]
            while len(self._reasons) > self._history_limit:
                self._reasons.popitem(last=False)
        if pending is not None:
            extra: dict[str, Any] = {}
            if modified_input is not None:
                extra["modified_input"] = copy.deepcopy(modified_input)
            if input_adjustments:
                extra["input_adjustments"] = [
                    {"path": list(item.path), "value": copy.deepcopy(item.value)}
                    for item in input_adjustments
                ]
            if permission_updates:
                extra["permission_updates"] = copy.deepcopy(list(permission_updates))
            if session_permission_updates:
                extra["session_permission_updates"] = copy.deepcopy(
                    list(session_permission_updates)
                )
            self._audit_event(
                "decided" if decision is not None else "cancelled",
                pending.request, outcome=outcome, source=source, actor=actor,
                decision=decision, reason=reason, extra=extra or None,
            )
            if pending.on_settled is not None:
                try:
                    pending.on_settled(outcome)
                except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
                        ImportError, AssertionError):
                    # external hook must not fail settlement
                    pass
        return outcome

    def _record_auto_settlement(
        self, request: ApprovalRequest, outcome: ApprovalOutcome,
    ) -> None:
        """Retain the ask + no-prompt settlement for an automatic decision."""
        self._settled_requests[request.id] = request
        self._settlements[request.id] = ApprovalSettlement(
            request_id=request.id,
            outcome=outcome,
            settled_at=time.time(),
        )

    def _record_outcome(self, request_id: ApprovalRequestId, outcome: ApprovalOutcome) -> None:
        self._outcomes[request_id] = outcome
        while len(self._outcomes) > self._history_limit:
            oldest, _ = self._outcomes.popitem(last=False)
            self._settlements.pop(oldest, None)
            self._settled_requests.pop(oldest, None)
            self._reasons.pop(oldest, None)

    def _audit_event(
        self,
        event: str,
        request: ApprovalRequest,
        *,
        outcome: ApprovalOutcome | str | None = None,
        source: str | None = None,
        actor: str | None = None,
        decision: str | None = None,
        reason: str | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build one lifecycle record, feed the audit sink and subscribers."""
        record: dict[str, Any] = {
            "event": event,
            "request_id": str(request.id),
            "session_id": request.session_id,
            "tool": request.tool_name,
            "call_id": request.call_id,
            "reason": request.reason,
            "risk": request.risk.value,
            "operation": request.operation,
            "path_prefix": request.path_prefix,
            "policy": self._policy_for(request.session_id).value,
            "arguments": dict(request.arguments),
            "created_at": request.created_at,
            "age_ms": int(max(0.0, time.time() - request.created_at) * 1000),
        }
        if outcome is not None:
            record["outcome"] = str(outcome)
        if source is not None:
            record["source"] = source
        if actor is not None:
            record["actor"] = actor
        if decision is not None:
            record["decision"] = decision
        if reason:
            record["decision_reason"] = str(reason)[:1000]
        if extra:
            record.update(extra)
        record["ts"] = time.time()
        sink = self._audit
        if sink is not None:
            try:
                if callable(sink):
                    sink(dict(record))
                else:
                    sink.record(dict(record))
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
                    ImportError, AssertionError):
                # audit must never fail an approval
                pass
        for queue in tuple(self._subscribers):
            try:
                queue.put_nowait(dict(record))
            except asyncio.QueueFull:
                try:
                    queue.get_nowait()
                    queue.put_nowait(dict(record))
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    pass
        return record

    @staticmethod
    def _request_key(request_id: ApprovalRequestId | str) -> ApprovalRequestId:
        if not isinstance(request_id, str) or not request_id:
            raise UnknownApprovalRequestError(request_id)
        return ApprovalRequestId(request_id)
