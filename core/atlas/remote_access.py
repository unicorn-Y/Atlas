"""Remote access: short-lived bearer sessions plus per-resource access control.

Two layers live here, matching the public DSH ``remoteAccess`` contract:

* the original short-lived, revocable bearer sessions for the mobile remote
  page (:func:`create_remote_session`, :func:`remote_token_valid`,
  :func:`revoke_remote_session`);
* a host-side method/resource ACL: policies per non-owner principal kind,
  :func:`decide` for concrete calls, :func:`allows` for list filtering,
  :func:`snapshot_for` and :func:`follow` for the per-peer access snapshot.

The ``remoteAccess/follow`` action and the ``owner`` principal are always
allowed. A policy asks the business package for the principal's bindings; a
resource is allowed only when one binding names it, its role lists the action,
and its optional condition allows. A condition's refusal reason wins over the
policy's ``explain()``, which wins over ``no-allow``. A policy that raises is
contained as ``policy-failed`` and logged once per policy between two
:func:`invalidate` calls.

The module is framework-free: the HTTP/WS surface lives in
:mod:`atlas.api.remote_router`.
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import os
import secrets
import socket
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol

from atlas.config import DATA_ROOT

log = logging.getLogger("atlas.remote_access")

_PATH = DATA_ROOT / "data" / "runtime" / "remote-access.json"
_LOCK = threading.RLock()

FOLLOW_ACTION = "remoteAccess/follow"
GLOBAL_KIND = "global"
OWNER_KIND = "owner"
REMOTE_KIND = "remote"
NO_ALLOW = "no-allow"
POLICY_FAILED = "policy-failed"

# ---------------------------------------------------------------------------
# Public value types
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Principal:
    """A caller identity: ``owner`` or one non-owner principal kind + id."""

    kind: str
    id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        value: dict[str, Any] = {"kind": self.kind}
        if self.id is not None:
            value["id"] = self.id
        return value


@dataclass(frozen=True, slots=True)
class RemoteAccessRole:
    """A named action set over one resource kind."""

    name: str
    resource: str
    actions: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RemoteAccessBinding:
    """One role on one concrete resource, optionally refined per call."""

    role: RemoteAccessRole
    resource: dict[str, Any]
    condition: Callable[[dict[str, Any]], Any] | None = None


@dataclass(frozen=True, slots=True)
class RemoteAccessDecision:
    """Answer of :func:`decide` and of a condition."""

    kind: str
    reason: str | None = None


ALLOW = RemoteAccessDecision("allow")
NO_ALLOW_DECISION = RemoteAccessDecision("deny", NO_ALLOW)
POLICY_FAILED_DECISION = RemoteAccessDecision("deny", POLICY_FAILED)


def allow() -> RemoteAccessDecision:
    """The allow decision, for conditions and policy code."""

    return ALLOW


def deny(reason: str = NO_ALLOW) -> RemoteAccessDecision:
    """A deny decision carrying the reason a refused caller will see."""

    return RemoteAccessDecision("deny", str(reason or NO_ALLOW))


class RemoteAccessPolicy(Protocol):
    """Business rules for one non-owner principal kind."""

    def bindings(self, principal: Principal) -> Iterable[RemoteAccessBinding]:
        """Every binding the principal holds now; called once per question."""

    def explain(self, request: Mapping[str, Any]) -> str | None:
        """Reason for a request no binding allows; never changes the decision."""


#: The invocation whose ``allows(resource)`` answer is being computed.
_CURRENT_INVOCATION: contextvars.ContextVar[tuple[Principal, str] | None] = (
    contextvars.ContextVar("atlas_remote_access_invocation", default=None)
)


@contextmanager
def invocation(principal: Principal | Mapping[str, Any], action: str) -> Iterator[None]:
    """Answer :func:`allows` for this principal and endpoint action in the block."""

    token = _CURRENT_INVOCATION.set((_principal(principal), str(action)))
    try:
        yield
    finally:
        _CURRENT_INVOCATION.reset(token)


# ---------------------------------------------------------------------------
# Session persistence (unchanged file, extended records)
# ---------------------------------------------------------------------------


def _read() -> dict[str, Any]:
    try:
        value = json.loads(_PATH.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {"sessions": {}}
    except (OSError, json.JSONDecodeError):
        return {"sessions": {}}


def _write(value: dict[str, Any]) -> None:
    _PATH.parent.mkdir(parents=True, exist_ok=True)
    temp = _PATH.with_suffix(".json.tmp")
    temp.write_text(json.dumps(value, indent=2), encoding="utf-8")
    try:
        os.chmod(temp, 0o600)
    except OSError:
        pass
    temp.replace(_PATH)


def _normalize_grants(grants: Iterable[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    if grants is None:
        return []
    if isinstance(grants, (str, bytes, Mapping)):
        raise ValueError("Remote access grants must be a list")
    normalized: list[dict[str, Any]] = []
    for item in grants:
        if not isinstance(item, Mapping):
            raise ValueError("Each remote access grant must be an object")
        resource = _resource(item.get("resource"))
        actions = item.get("actions")
        if isinstance(actions, (str, bytes)) or not isinstance(actions, Iterable):
            raise ValueError("Each remote access grant needs an actions list")
        cleaned: list[str] = []
        for action in actions:
            text = str(action)
            if not text:
                raise ValueError("Remote access actions must be non-empty strings")
            if text not in cleaned:
                cleaned.append(text)
        if not cleaned:
            raise ValueError("Each remote access grant needs at least one action")
        normalized.append({"resource": resource, "actions": cleaned})
    return normalized


def create_remote_session(
    ttl_seconds: int = 8 * 60 * 60,
    *,
    principal: Principal | Mapping[str, Any] | None = None,
    grants: Iterable[Mapping[str, Any]] | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    """Mint one bearer session.

    Without ``grants``/``principal`` this keeps the historical behaviour: the
    session acts as the owner (the mobile page currently has full access).
    Passing ``grants`` creates a limited ``remote`` principal whose policy
    bindings are those grants.
    """

    if not 60 <= ttl_seconds <= 24 * 60 * 60:
        raise ValueError("Remote access lifetime must be between 1 minute and 24 hours")
    token = secrets.token_urlsafe(32)
    session_id = secrets.token_hex(12)
    expires_at = int(time.time()) + ttl_seconds
    normalized_grants = _normalize_grants(grants)
    if principal is None:
        principal_value = (
            Principal(REMOTE_KIND, session_id) if grants is not None else Principal(OWNER_KIND)
        )
    else:
        principal_value = _principal(principal)
        if principal_value.kind != OWNER_KIND and principal_value.id is None:
            principal_value = Principal(principal_value.kind, session_id)
    row: dict[str, Any] = {
        "token_hash": hashlib.sha256(token.encode()).hexdigest(),
        "expires_at": expires_at,
        "principal": principal_value.as_dict(),
    }
    if normalized_grants:
        row["grants"] = normalized_grants
    if label:
        row["label"] = str(label)[:120]
    with _LOCK:
        data = _read()
        sessions = data.setdefault("sessions", {})
        sessions[session_id] = row
        data["sessions"] = {
            key: item
            for key, item in sessions.items()
            if isinstance(item, dict) and int(item.get("expires_at", 0)) > int(time.time())
        }
        _write(data)
    return {
        "session_id": session_id,
        "token": token,
        "expires_at": expires_at,
        "principal": principal_value.as_dict(),
        "grants": normalized_grants,
    }


def remote_token_valid(token: str | None) -> bool:
    if not token or len(token) > 256:
        return False
    digest = hashlib.sha256(token.encode()).hexdigest()
    now = int(time.time())
    with _LOCK:
        data = _read()
        sessions = data.get("sessions", {})
        valid = any(
            int(row.get("expires_at", 0)) > now
            and secrets.compare_digest(str(row.get("token_hash", "")), digest)
            for row in sessions.values()
            if isinstance(row, dict)
        )
        if len(sessions) > 0 and any(
            int(row.get("expires_at", 0)) <= now
            for row in sessions.values()
            if isinstance(row, dict)
        ):
            data["sessions"] = {
                key: row
                for key, row in sessions.items()
                if int(row.get("expires_at", 0)) > now
            }
            _write(data)
        return valid


def principal_for_token(token: str | None) -> Principal | None:
    """Resolve a bearer token to the caller it represents, or ``None``.

    The desktop API token is the owner. A valid remote session keeps the
    principal recorded when it was minted; legacy records without a
    ``principal`` field stay owner sessions so existing links keep working.

    Token resolution is imported from :mod:`atlas.origin_guard` instead of being
    re-implemented here: the two copies could disagree on ``ATLAS_DATA_DIR`` and
    the guard would trust a caller this module calls unauthenticated.
    """

    from atlas.origin_guard import _expected_api_token

    if not token or len(token) > 256:
        return None
    expected = _expected_api_token()
    if expected:
        try:
            if secrets.compare_digest(token, expected):
                return Principal(OWNER_KIND)
        except TypeError:  # non-ASCII header value: not this token
            pass
    digest = hashlib.sha256(token.encode()).hexdigest()
    now = int(time.time())
    with _LOCK:
        data = _read()
        sessions = data.get("sessions", {})
        for row in sessions.values():
            if not isinstance(row, dict) or int(row.get("expires_at", 0)) <= now:
                continue
            if secrets.compare_digest(str(row.get("token_hash", "")), digest):
                return _principal(row.get("principal") or {"kind": OWNER_KIND})
    return None


def is_remote_session_token(token: str | None) -> bool:
    """Return whether a valid bearer was minted as a mobile remote session.

    A legacy mobile session may deliberately carry the ``owner`` principal for
    backwards compatibility. Callers that need to distinguish a desktop API
    token from a mobile bearer must therefore check the token record itself,
    rather than relying on its principal kind.
    """
    if not token or len(token) > 256:
        return False
    digest = hashlib.sha256(token.encode()).hexdigest()
    now = int(time.time())
    with _LOCK:
        sessions = _read().get("sessions", {})
        return any(
            isinstance(row, dict)
            and int(row.get("expires_at", 0)) > now
            and secrets.compare_digest(str(row.get("token_hash", "")), digest)
            for row in sessions.values()
        )


def _session_record(session_id: str | None) -> dict[str, Any] | None:
    if not session_id:
        return None
    now = int(time.time())
    with _LOCK:
        row = _read().get("sessions", {}).get(str(session_id))
    if not isinstance(row, dict) or int(row.get("expires_at", 0)) <= now:
        return None
    return row


def session_principal(session_id: str | None) -> Principal | None:
    row = _session_record(session_id)
    if row is None:
        return None
    return _principal(row.get("principal") or {"kind": OWNER_KIND})


def session_grants(session_id: str | None) -> list[dict[str, Any]]:
    row = _session_record(session_id)
    if row is None:
        return []
    return _normalize_grants(row.get("grants") or [])


def update_session_grants(
    session_id: str, grants: Iterable[Mapping[str, Any]] | None
) -> bool:
    """Replace one session's grants and wake its snapshot stream."""

    normalized = _normalize_grants(grants)
    principal: Principal | None = None
    with _LOCK:
        data = _read()
        row = data.get("sessions", {}).get(str(session_id))
        if not isinstance(row, dict) or int(row.get("expires_at", 0)) <= int(time.time()):
            return False
        row["grants"] = normalized
        data["sessions"][str(session_id)] = row
        _write(data)
        principal = _principal(row.get("principal") or {"kind": OWNER_KIND})
    invalidate(principal)
    return True


def revoke_remote_session(session_id: str | None = None) -> int:
    with _LOCK:
        data = _read()
        sessions = data.get("sessions", {})
        if session_id:
            removed = int(session_id in sessions)
            sessions.pop(session_id, None)
        else:
            removed = len(sessions)
            sessions.clear()
        data["sessions"] = sessions
        _write(data)
    if removed:
        # Every open snapshot generation re-reads its bindings: a revoked
        # session loses its grants, and follow() then emits remove frames.
        invalidate()
    return removed


def remote_access_status() -> dict[str, Any]:
    now = int(time.time())
    with _LOCK:
        sessions = _read().get("sessions", {})
    active = [
        row
        for row in sessions.values()
        if isinstance(row, dict) and int(row.get("expires_at", 0)) > now
    ]
    limited = [
        row
        for row in active
        if (row.get("principal") or {}).get("kind", OWNER_KIND) != OWNER_KIND
    ]
    return {
        "active_sessions": len(active),
        "limited_sessions": len(limited),
        "latest_expiry": max((int(row["expires_at"]) for row in active), default=None),
    }


def local_network_address() -> str:
    """Find the interface address used for routed traffic without sending packets."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))
            address = probe.getsockname()[0]
            if not address.startswith("127."):
                return address
    except OSError:
        pass
    return "127.0.0.1"


# ---------------------------------------------------------------------------
# Policy registry and decisions
# ---------------------------------------------------------------------------


def _principal(value: Principal | Mapping[str, Any]) -> Principal:
    if isinstance(value, Principal):
        return value
    if isinstance(value, Mapping):
        kind = str(value.get("kind") or "").strip()
        if not kind:
            raise ValueError("Remote access principal needs a kind")
        identifier = value.get("id")
        return Principal(kind, str(identifier) if identifier is not None else None)
    raise TypeError("Remote access principal must be a Principal or a mapping")


def _resource(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("Remote access resource must be an object")
    kind = str(value.get("kind") or "").strip()
    if not kind:
        raise ValueError("Remote access resource needs a kind")
    resource: dict[str, Any] = {"kind": kind}
    if "id" in value and value.get("id") is not None:
        resource["id"] = str(value.get("id"))
    return resource


def _same_resource(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    return left.get("kind") == right.get("kind") and left.get("id") == right.get("id")


def normalize_resource(value: Any) -> dict[str, Any]:
    """Public form of the ``{kind, id?}`` resource shape."""

    return _resource(value)


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _decision(value: Any) -> RemoteAccessDecision:
    if isinstance(value, RemoteAccessDecision):
        return value
    if isinstance(value, Mapping):
        kind = str(value.get("kind") or "")
        if kind == "allow":
            return ALLOW
        if kind == "deny":
            return RemoteAccessDecision("deny", str(value.get("reason") or NO_ALLOW))
        raise ValueError(f"Unknown remote access decision kind {kind!r}")
    kind = getattr(value, "kind", None)
    if kind == "allow":
        return ALLOW
    if kind == "deny":
        return RemoteAccessDecision("deny", str(getattr(value, "reason", None) or NO_ALLOW))
    raise TypeError("A remote access condition must return an allow/deny decision")


@dataclass(eq=False, slots=True)
class _PolicyEntry:
    kind: str
    policy: Any


_POLICY_LOCK = threading.RLock()
_POLICIES: dict[str, _PolicyEntry] = {}
_REPORTED: set[_PolicyEntry] = set()
_FOLLOWERS: set[Any] = set()


def register_policy(kind: str, policy: Any) -> Callable[[], None]:
    """Register the policy of one non-owner principal kind.

    Returns an idempotent disposer. Registering and removing both invalidate
    open snapshots, matching DSH's effect-scoped registration.
    """

    kind = str(kind or "").strip()
    if not kind:
        raise ValueError("Remote access policy needs a principal kind")
    if kind == OWNER_KIND:
        raise ValueError("The owner principal has no policy")
    with _POLICY_LOCK:
        if kind in _POLICIES:
            raise ValueError(f"remote access: principal kind {kind!r} already has a policy")
        entry = _PolicyEntry(kind, policy)
        _POLICIES[kind] = entry
    invalidate()

    def dispose() -> None:
        with _POLICY_LOCK:
            if _POLICIES.get(kind) is not entry:
                return
            _POLICIES.pop(kind, None)
        invalidate()

    return dispose


def _entry_for(kind: str) -> _PolicyEntry | None:
    with _POLICY_LOCK:
        return _POLICIES.get(kind)


def _is_session_revoked(principal: Principal) -> bool:
    return principal.kind == REMOTE_KIND and _session_record(principal.id) is None


def _report(entry: _PolicyEntry, action: str, error: BaseException) -> None:
    """Log one policy failure per policy until the next invalidate()."""

    with _POLICY_LOCK:
        if entry in _REPORTED:
            return
        _REPORTED.add(entry)
    log.warning(
        "remote access: the %r policy failed to %s; its further failures are not "
        "logged until access state changes",
        entry.kind,
        action,
        exc_info=error,
    )


def _bindings_of(
    entry: _PolicyEntry, principal: Principal, purpose: str
) -> tuple[RemoteAccessBinding, ...] | None:
    """One bindings() call, normalized; ``None`` after a logged failure."""

    try:
        raw = entry.policy.bindings(principal)
        if raw is None or isinstance(raw, (str, bytes)):
            raise TypeError("a policy must return an iterable of bindings")
        bindings: list[RemoteAccessBinding] = []
        for item in raw:
            if isinstance(item, RemoteAccessBinding):
                role, resource, condition = item.role, item.resource, item.condition
            elif isinstance(item, Mapping):
                role_value = item.get("role")
                if isinstance(role_value, Mapping):
                    role = RemoteAccessRole(
                        str(role_value.get("name") or ""),
                        str(role_value.get("resource") or ""),
                        tuple(str(action) for action in role_value.get("actions") or ()),
                    )
                else:
                    role = role_value
                resource = item.get("resource")
                condition = item.get("condition")
            else:
                raise TypeError("a policy binding must be a RemoteAccessBinding or mapping")
            if not isinstance(role, RemoteAccessRole):
                raise TypeError("a policy binding needs a RemoteAccessRole")
            normalized_resource = _resource(resource)
            if role.resource and role.resource != normalized_resource["kind"]:
                raise ValueError("a binding's role and resource kinds must match")
            bindings.append(
                RemoteAccessBinding(role, normalized_resource, condition)
            )
        return tuple(bindings)
    except Exception as error:  # noqa: BLE001 — a policy must never break a shared stream
        _report(entry, f"list bindings for {purpose}", error)
        return None


def _evaluate(
    entry: _PolicyEntry,
    bindings: tuple[RemoteAccessBinding, ...],
    action: str,
    resource: dict[str, Any],
    args: Mapping[str, Any] | None,
) -> RemoteAccessDecision | None:
    """``ALLOW``, the first condition's refusal, or ``None`` when nothing matched."""

    refusal: RemoteAccessDecision | None = None
    for binding in bindings:
        if not _same_resource(binding.resource, resource):
            continue
        if action not in binding.role.actions:
            continue
        if binding.condition is None:
            return ALLOW
        request: dict[str, Any] = {"action": action, "resource": resource}
        if args is not None:
            request["args"] = dict(args)
        try:
            decision = _decision(binding.condition(request))
        except Exception as error:  # noqa: BLE001 — contained to this decision
            _report(entry, f"evaluate a condition for {action}", error)
            return POLICY_FAILED_DECISION
        if decision.kind == "allow":
            return ALLOW
        if refusal is None:
            refusal = decision
    return refusal


def _explain(entry: _PolicyEntry, request: Mapping[str, Any]) -> RemoteAccessDecision:
    explain = getattr(entry.policy, "explain", None)
    if explain is None:
        return NO_ALLOW_DECISION
    try:
        reason = explain(request)
    except Exception as error:  # noqa: BLE001 — contained to this decision
        _report(entry, f"explain a refusal of {request.get('action')}", error)
        return POLICY_FAILED_DECISION
    return NO_ALLOW_DECISION if reason is None else deny(str(reason))


def decide(
    request: Mapping[str, Any] | None = None,
    *,
    principal: Principal | Mapping[str, Any] | None = None,
    action: str | None = None,
    resources: Iterable[Mapping[str, Any]] | None = None,
    args: Mapping[str, Any] | None = None,
) -> RemoteAccessDecision:
    """Decide one request: may ``principal`` take ``action`` on ``resources``.

    Accepts either a request mapping (``{principal, action, resources, args}``)
    or the same fields as keyword arguments. The owner and
    ``remoteAccess/follow`` are always allowed; every listed resource must be
    allowed by a matching binding.
    """

    if request is not None:
        principal = request.get("principal", principal)
        action = request.get("action", action)
        resources = request.get("resources", resources)
        args = request.get("args", args)
    if principal is None:
        raise ValueError("Remote access decision needs a principal")
    if action is None:
        raise ValueError("Remote access decision needs an action")
    caller = _principal(principal)
    endpoint = str(action)
    if caller.kind == OWNER_KIND or endpoint == FOLLOW_ACTION:
        return ALLOW
    entry = _entry_for(caller.kind)
    if entry is None:
        return NO_ALLOW_DECISION
    bindings = _bindings_of(entry, caller, endpoint)
    if bindings is None:
        return POLICY_FAILED_DECISION
    normalized_resources = [_resource(item) for item in (resources or ())]
    normalized_request: dict[str, Any] = {
        "principal": caller.as_dict(),
        "action": endpoint,
        "resources": normalized_resources,
    }
    if args is not None:
        normalized_request["args"] = dict(args)
    for resource in normalized_resources:
        evaluation = _evaluate(entry, bindings, endpoint, resource, args)
        if evaluation is ALLOW:
            continue
        if evaluation is POLICY_FAILED_DECISION:
            return POLICY_FAILED_DECISION
        if evaluation is not None:
            return evaluation
        return _explain(entry, normalized_request)
    return ALLOW


def allows(resource: Mapping[str, Any]) -> bool:
    """Filter one list item for the invocation active in this context.

    Outside a Remote invocation the answer is true (there is no caller to
    filter for). Inside one, it re-reads the policy's bindings every time, so
    a long-running stream observes grant changes from its next check.
    """

    current = _CURRENT_INVOCATION.get()
    if current is None:
        return True
    caller, endpoint = current
    if caller.kind == OWNER_KIND:
        return True
    entry = _entry_for(caller.kind)
    if entry is None:
        return False
    bindings = _bindings_of(entry, caller, endpoint)
    if bindings is None:
        return False
    evaluation = _evaluate(entry, bindings, endpoint, _resource(resource), None)
    return evaluation is ALLOW


def invalidate(principal: Principal | Mapping[str, Any] | None = None) -> None:
    """Report that bindings or condition answers may have changed.

    Clears the once-per-policy failure log and wakes every open snapshot
    follower for the principal (all followers when omitted).
    """

    with _POLICY_LOCK:
        _REPORTED.clear()
        followers = tuple(_FOLLOWERS)
    key = None if principal is None else _canonical(_principal(principal).as_dict())
    for follower in followers:
        if key is None or _canonical(follower.principal.as_dict()) == key:
            follower.touch()


def grants_for(principal: Principal | Mapping[str, Any]) -> list[dict[str, Any]]:
    """One grant per bound resource: actions allowed there without call args."""

    caller = _principal(principal)
    if caller.kind == OWNER_KIND:
        return []
    entry = _entry_for(caller.kind)
    if entry is None:
        return []
    bindings = _bindings_of(entry, caller, "a snapshot")
    if bindings is None:
        return []
    grants: list[dict[str, Any]] = []
    seen: list[dict[str, Any]] = []
    for binding in bindings:
        resource = binding.resource
        if any(_same_resource(other, resource) for other in seen):
            continue
        seen.append(resource)
        candidates: list[str] = []
        for candidate_binding in bindings:
            if not _same_resource(candidate_binding.resource, resource):
                continue
            for candidate_action in candidate_binding.role.actions:
                if candidate_action.startswith("event:"):
                    continue
                if candidate_action not in candidates:
                    candidates.append(candidate_action)
        allowed = sorted(
            candidate
            for candidate in candidates
            if _evaluate(entry, bindings, candidate, resource, None) is ALLOW
        )
        if allowed:
            grants.append({"resource": dict(resource), "actions": allowed})
    return grants


def snapshot_for(principal: Principal | Mapping[str, Any]) -> dict[str, Any]:
    """The baseline a page opens with before its snapshot stream connects."""

    caller = _principal(principal)
    if caller.kind == OWNER_KIND:
        return {"type": "baseline", "owner": True}
    return {"type": "baseline", "owner": False, "grants": grants_for(caller)}


class _AccessFollower:
    """One open snapshot generation; changes coalesce until its reader wakes."""

    __slots__ = ("principal", "loop", "wake")

    def __init__(self, principal: Principal) -> None:
        self.principal = principal
        self.loop = asyncio.get_running_loop()
        self.wake = asyncio.Event()

    def touch(self) -> None:
        try:
            self.loop.call_soon_threadsafe(self.wake.set)
        except RuntimeError:  # the reader's loop is gone
            pass

    async def wait(self, cancel: asyncio.Event | None) -> bool:
        if cancel is not None and cancel.is_set():
            return False
        if self.wake.is_set():
            self.wake.clear()
            return True
        if cancel is None:
            await self.wake.wait()
            self.wake.clear()
            return True
        wake_task = asyncio.create_task(self.wake.wait())
        cancel_task = asyncio.create_task(cancel.wait())
        try:
            await asyncio.wait(
                (wake_task, cancel_task), return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for task in (wake_task, cancel_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(wake_task, cancel_task, return_exceptions=True)
        self.wake.clear()
        return not cancel.is_set()


async def follow(
    principal: Principal | Mapping[str, Any],
    cancel: asyncio.Event | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Stream the caller's access snapshot: baseline, then upsert/remove.

    A ``remote`` principal that loses its session ends the generation with
    ``remove`` frames for everything it had, then a ``deny`` frame whose reason
    is ``revoked``. The endpoint closes the socket after that frame.
    """

    caller = _principal(principal)
    if caller.kind == OWNER_KIND:
        yield {"type": "baseline", "owner": True}
        if cancel is None:
            await asyncio.Event().wait()
        else:
            await cancel.wait()
        return
    follower = _AccessFollower(caller)
    with _POLICY_LOCK:
        _FOLLOWERS.add(follower)
    try:
        sent = grants_for(caller)
        yield {"type": "baseline", "owner": False, "grants": sent}
        while True:
            if not await follower.wait(cancel):
                return
            next_grants = grants_for(caller)
            if _is_session_revoked(caller):
                for grant in sent:
                    yield {"type": "remove", "resource": grant["resource"]}
                yield {
                    "type": "deny",
                    "code": "remote-access/denied",
                    "reason": "revoked",
                }
                return
            for grant in next_grants:
                before = next(
                    (
                        previous
                        for previous in sent
                        if _same_resource(previous["resource"], grant["resource"])
                    ),
                    None,
                )
                if before is None or before["actions"] != grant["actions"]:
                    yield {"type": "upsert", "grant": grant}
            for grant in sent:
                if not any(
                    _same_resource(other["resource"], grant["resource"])
                    for other in next_grants
                ):
                    yield {"type": "remove", "resource": grant["resource"]}
            sent = next_grants
    finally:
        with _POLICY_LOCK:
            _FOLLOWERS.discard(follower)


class _SessionGrantPolicy:
    """The built-in policy for limited ``remote`` sessions."""

    def bindings(self, principal: Principal) -> tuple[RemoteAccessBinding, ...]:
        if principal.kind != REMOTE_KIND:
            return ()
        grants = session_grants(principal.id)
        bindings: list[RemoteAccessBinding] = []
        for grant in grants:
            resource = grant["resource"]
            bindings.append(
                RemoteAccessBinding(
                    RemoteAccessRole(
                        "session-grant", resource["kind"], tuple(grant["actions"])
                    ),
                    resource,
                )
            )
        return tuple(bindings)

    def explain(self, request: Mapping[str, Any]) -> str | None:
        principal = _principal(request.get("principal") or {})
        if _is_session_revoked(principal):
            return "session-revoked"
        return None


def _ensure_session_policy() -> None:
    if _entry_for(REMOTE_KIND) is None:
        try:
            register_policy(REMOTE_KIND, _SessionGrantPolicy())
        except ValueError:
            pass


def _reset_state_for_tests() -> None:
    """Drop every registered policy/follower; tests only."""

    with _POLICY_LOCK:
        _POLICIES.clear()
        _REPORTED.clear()
        _FOLLOWERS.clear()
    _ensure_session_policy()


_ensure_session_policy()


# Camel-case aliases mirror the DSH public surface for readers comparing code.
registerPolicy = register_policy  # noqa: N816
snapshotFor = snapshot_for  # noqa: N816
