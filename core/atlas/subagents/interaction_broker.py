"""Route a child agent's blocking interactions to its parent session.

ZCode parity (``apps/zcode-cli/packages/core/src/runtime/helpers/
subagent-interaction-broker.ts``): a child's ``AskUserQuestion``, permission
prompt and ``ExitPlanMode`` are never answered inside the child session — the
parent UI is the only place a human can see them. The broker wraps the parent
callbacks into a child-shaped callback set and adds the two facts the child
cannot observe for itself:

* **origin** — which child (agent id/type, child session, description, parent
  tool call) asked, so the parent card and the logs can attribute the request;
* **lifetime** — the parent session owns the wait. A parent cancel cancels the
  child interaction; an unanswered interaction settles on a bounded timeout
  instead of hanging the child forever.

Stacking follows the same contract as the ZCode broker: the outermost session
that actually has a broker registration is the one the prompt is addressed to,
while ``origin`` always keeps the innermost child that initiated the request.
No second session store, no second permission authority and no new event names
are introduced here.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from atlas.approval_outcome import ALLOWED as APPROVAL_ALLOWED
from atlas.approval_outcome import normalize as normalize_approval

logger = logging.getLogger(__name__)

#: ``details["subagent_origin"]`` carries the child attribution without
#: inventing a new wire event: every existing input card already forwards the
#: details object, so a parent can render the origin when it cares.
ORIGIN_DETAIL_KEY = "subagent_origin"

#: AskUserQuestion's ZCode auto-resolution deadline is 300s. Approval waits in
#: Atlas already use a 600s ceiling; a child interaction is shorter by design
#: because the parent may have moved on. Callers can override per binding.
DEFAULT_INTERACTION_TIMEOUT_SECONDS = 300.0

_PLAN_TOOL_NAME = "ExitPlanMode"


class InteractionCancelledError(RuntimeError):
    """The parent (or the child) cancelled while the interaction was waiting."""


class InteractionTimedOutError(RuntimeError):
    """No human answered the interaction inside its deadline."""


class InteractionUnavailableError(RuntimeError):
    """The routed parent has no channel for this interaction kind."""


@dataclass(frozen=True)
class SubagentInteractionOrigin:
    """Attribution for one child-originated interaction."""

    agent_id: str
    agent_type: str
    child_session_id: str
    parent_session_id: str
    description: str = ""
    parent_tool_call_id: str | None = None
    child_run_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "kind": "subagent",
            "agent_id": self.agent_id,
            "agent_type": self.agent_type,
            "child_session_id": self.child_session_id,
            "parent_session_id": self.parent_session_id,
        }
        if self.description:
            data["description"] = self.description
        if self.parent_tool_call_id:
            data["parent_tool_call_id"] = self.parent_tool_call_id
        if self.child_run_id:
            data["child_run_id"] = self.child_run_id
        return data


@dataclass
class _ParentBinding:
    session_id: str
    token: str
    input_callback: Callable[..., Any] | None = None
    approval_callback: Callable[..., Any] | None = None
    plan_approval_callback: Callable[..., Any] | None = None
    cancel_event: Any | None = None
    timeout_seconds: float = DEFAULT_INTERACTION_TIMEOUT_SECONDS
    closed: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class _ChildBinding:
    child_session_id: str
    parent_session_id: str
    token: str
    origin: SubagentInteractionOrigin
    cancel_event: Any | None = None
    timeout_seconds: float | None = None


@dataclass(frozen=True)
class ChildInteractionCallbacks:
    """The three blocking callbacks a child runtime should install.

    A field is ``None`` when the routed parent has no channel for that kind;
    the child keeps its previous behaviour (for input and plan approval that
    means the tool reports "no interactive channel" instead of hanging).
    """

    input_callback: Callable[..., Any] | None = None
    approval_callback: Callable[..., Any] | None = None
    plan_approval_callback: Callable[..., Any] | None = None
    origin: SubagentInteractionOrigin | None = None
    token: str = ""


def _is_awaitable(value: Any) -> bool:
    return inspect.isawaitable(value)


async def _maybe_await(value: Any) -> Any:
    if _is_awaitable(value):
        return await value
    return value


def _event_set(event: Any) -> bool:
    """Read a plain or asyncio cancel flag without assuming one implementation."""
    if event is None:
        return False
    checker = getattr(event, "is_set", None)
    if callable(checker):
        try:
            return bool(checker())
        except Exception:  # noqa: BLE001 - a broken guard must not wedge a child
            return False
    value = getattr(event, "set", None)
    return bool(value) if isinstance(value, bool) else False


async def _wait_event(event: Any) -> bool:
    waiter = getattr(event, "wait", None)
    if callable(waiter):
        await _maybe_await(waiter())
        return True
    while not _event_set(event):
        await asyncio.sleep(0.05)
    return True


def _with_origin(arguments: dict[str, Any], origin: SubagentInteractionOrigin) -> dict[str, Any]:
    """Attach attribution without overwriting an inner child's own origin."""
    routed = dict(arguments)
    routed.setdefault(ORIGIN_DETAIL_KEY, origin.to_dict())
    routed.setdefault("subtask_id", origin.child_session_id)
    return routed


def _with_origin_details(
    details: dict[str, Any] | None, origin: SubagentInteractionOrigin,
) -> dict[str, Any]:
    routed = dict(details or {})
    routed.setdefault(ORIGIN_DETAIL_KEY, origin.to_dict())
    return routed


async def _call_input(
    callback: Callable[..., Any], event_id: str, question: str,
    options: list[str] | None, details: dict[str, Any],
) -> Any:
    """Call an input callback with its native arity (3-arg or 4-arg)."""
    try:
        return await _maybe_await(callback(event_id, question, options, details))
    except TypeError as exc:
        if "positional" not in str(exc) and "argument" not in str(exc):
            raise
        return await _maybe_await(callback(event_id, question, options))


class InteractionBroker:
    """One in-process registry of parent channels and child bindings.

    Registration is deliberately cheap and idempotent: a run begins, registers
    its session, spawns children, and releases on exit. The broker holds no
    durable state; a restarted process has no in-flight interactions to route.
    """

    def __init__(self) -> None:
        self._children: dict[str, _ChildBinding] = {}
        self._parents: dict[str, _ParentBinding] = {}
        self._lock = threading.RLock()

    # -- registration -----------------------------------------------------

    def register_parent(
        self,
        session_id: str,
        *,
        input_callback: Callable[..., Any] | None = None,
        approval_callback: Callable[..., Any] | None = None,
        plan_approval_callback: Callable[..., Any] | None = None,
        cancel_event: Any | None = None,
        timeout_seconds: float | None = None,
    ) -> str:
        """Register (or refresh) the interactive channels of one host session."""
        key = str(session_id or "").strip()
        if not key:
            raise ValueError("parent session id is required")
        token = uuid.uuid4().hex
        binding = _ParentBinding(
            session_id=key,
            token=token,
            input_callback=input_callback if callable(input_callback) else None,
            approval_callback=approval_callback if callable(approval_callback) else None,
            plan_approval_callback=(
                plan_approval_callback if callable(plan_approval_callback) else None
            ),
            cancel_event=cancel_event,
            timeout_seconds=max(0.0, float(
                DEFAULT_INTERACTION_TIMEOUT_SECONDS if timeout_seconds is None
                else timeout_seconds
            )),
        )
        with self._lock:
            previous = self._parents.get(key)
            if previous is not None and not previous.closed.is_set():
                # A newer turn of the same session replaces the channel; an old
                # wait must not keep the session bound after its turn ended.
                previous.closed.set()
            self._parents[key] = binding
        return token

    def release_parent(self, session_id: str, token: str | None = None) -> bool:
        """Release one session and settle every interaction it still owns."""
        key = str(session_id or "").strip()
        with self._lock:
            binding = self._parents.get(key)
            if binding is None or (token is not None and binding.token != token):
                return False
            self._parents.pop(key, None)
            binding.closed.set()
            children = [
                child for child in self._children.values()
                if self._root_parent(child.child_session_id) == key
            ]
        for child in children:
            self.cancel_child(child.child_session_id, reason="parent_released")
        return True

    def register_child(
        self,
        child_session_id: str,
        parent_session_id: str,
        *,
        agent_id: str = "",
        agent_type: str = "general",
        description: str = "",
        parent_tool_call_id: str | None = None,
        child_run_id: str | None = None,
        cancel_event: Any | None = None,
        timeout_seconds: float | None = None,
    ) -> ChildInteractionCallbacks:
        """Bind one child session to its parent and return routed callbacks."""
        child = str(child_session_id or "").strip()
        parent = str(parent_session_id or "").strip()
        if not child:
            raise ValueError("child session id is required")
        if not parent:
            # No parent means no interactive authority; do not fabricate one.
            return ChildInteractionCallbacks()
        origin = SubagentInteractionOrigin(
            agent_id=str(agent_id or "").strip(),
            agent_type=str(agent_type or "general").strip() or "general",
            child_session_id=child,
            parent_session_id=parent,
            description=str(description or "").strip(),
            parent_tool_call_id=(str(parent_tool_call_id).strip()
                                 if parent_tool_call_id else None),
            child_run_id=str(child_run_id).strip() if child_run_id else None,
        )
        binding = _ChildBinding(
            child_session_id=child,
            parent_session_id=parent,
            token=uuid.uuid4().hex,
            origin=origin,
            cancel_event=cancel_event,
            timeout_seconds=(
                None if timeout_seconds is None else max(0.0, float(timeout_seconds))
            ),
        )
        with self._lock:
            self._children[child] = binding
        return self.child_callbacks(child, binding.token)

    def child_callbacks(
        self, child_session_id: str, token: str | None = None,
    ) -> ChildInteractionCallbacks:
        child = str(child_session_id or "").strip()
        with self._lock:
            binding = self._children.get(child)
            if binding is None or (token is not None and binding.token != token):
                return ChildInteractionCallbacks()
            parent = self._root_parent(child)
            parent_binding = self._parents.get(parent)
            origin = binding.origin
        return ChildInteractionCallbacks(
            input_callback=(
                self._make_input_callback(child, origin)
                if parent_binding is not None and parent_binding.input_callback
                else None
            ),
            approval_callback=(
                self._make_approval_callback(child, origin)
                if parent_binding is not None and parent_binding.approval_callback
                else None
            ),
            plan_approval_callback=(
                self._make_plan_approval_callback(child, origin)
                if parent_binding is not None
                and (parent_binding.plan_approval_callback
                     or parent_binding.approval_callback)
                else None
            ),
            origin=origin,
            token=binding.token,
        )

    def release_child(self, child_session_id: str, token: str | None = None) -> bool:
        child = str(child_session_id or "").strip()
        with self._lock:
            binding = self._children.get(child)
            if binding is None or (token is not None and binding.token != token):
                return False
            self._children.pop(child, None)
        return True

    def cancel_child(self, child_session_id: str, *, reason: str = "cancelled") -> int:
        """Cancel pending interactions owned by one child (and its descendants)."""
        child = str(child_session_id or "").strip()
        cancelled = 0
        with self._lock:
            descendants = [
                key for key, binding in self._children.items()
                if key == child or self._parent_chain(binding.parent_session_id).count(child)
            ]
            for key in descendants:
                binding = self._children.get(key)
                if binding is not None and binding.cancel_event is not None:
                    setter = getattr(binding.cancel_event, "set", None)
                    if callable(setter):
                        setter()
                        cancelled += 1
        logger.debug(
            "subagent.interaction.cancel", child=child, reason=reason,
            cancelled=cancelled, children=len(descendants),
        )
        return cancelled

    # -- routing ----------------------------------------------------------

    def _parent_chain(self, session_id: str) -> list[str]:
        chain: list[str] = []
        seen: set[str] = set()
        current = str(session_id or "").strip()
        while current and current not in seen:
            seen.add(current)
            chain.append(current)
            binding = self._children.get(current)
            if binding is None:
                break
            current = binding.parent_session_id
        return chain

    def _root_parent(self, child_session_id: str) -> str:
        """Outermost session that still has a registered channel; else the direct parent."""
        chain = self._parent_chain(child_session_id)
        for candidate in reversed(chain[1:] if chain and chain[0] == child_session_id else chain):
            if candidate in self._parents:
                return candidate
        binding = self._children.get(str(child_session_id or "").strip())
        if binding is not None:
            return binding.parent_session_id
        return chain[-1] if chain else ""

    def _parent_for(self, child_session_id: str) -> tuple[_ParentBinding | None, str]:
        parent_session = self._root_parent(child_session_id)
        with self._lock:
            return self._parents.get(parent_session), parent_session

    async def _await_parent(
        self,
        *,
        child_session_id: str,
        parent: _ParentBinding,
        response: Any,
        timeout_seconds: float,
    ) -> Any:
        """Await a parent response, racing parent/child cancel and the deadline."""
        child = self._children.get(child_session_id)
        response_task = asyncio.ensure_future(_maybe_await(response))
        waiters: list[tuple[str, asyncio.Task[Any]]] = []
        try:
            guards: list[tuple[str, Any]] = []
            if parent.cancel_event is not None:
                guards.append(("parent", parent.cancel_event))
            if parent.closed is not None:
                guards.append(("parent", parent.closed))
            if child is not None and child.cancel_event is not None:
                guards.append(("child", child.cancel_event))
            for reason, event in guards:
                waiters.append((reason, asyncio.ensure_future(_wait_event(event))))
            deadline = max(0.001, float(timeout_seconds))
            all_waiters = {task for _reason, task in waiters}
            done, _ = await asyncio.wait(
                {response_task, *all_waiters}, timeout=deadline,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if response_task in done:
                return response_task.result()
            # A guard or the deadline won: the response is abandoned, not
            # awaited, so a lost UI future cannot hold the child open.
            cancelled_by = next(
                (reason for reason, waiter in waiters if waiter in done), "",
            )
            if cancelled_by:
                raise InteractionCancelledError(
                    f"子任务交互已取消（{cancelled_by}）。"
                )
            raise InteractionTimedOutError(
                f"子任务交互在 {deadline:.0f} 秒内没有收到父会话的应答。"
            )
        finally:
            for task in [response_task, *(task for _reason, task in waiters)]:
                if not task.done():
                    task.cancel()
            await asyncio.gather(
                response_task, *(task for _reason, task in waiters),
                return_exceptions=True,
            )

    def _make_input_callback(
        self, child_session_id: str, origin: SubagentInteractionOrigin,
    ) -> Callable[..., Any]:
        async def routed_input(
            call_id: str, question: str, options: list[str] | None = None,
            details: dict[str, Any] | None = None,
        ) -> Any:
            binding, parent_session = self._parent_for(child_session_id)
            if binding is None or not callable(binding.input_callback):
                raise InteractionUnavailableError(
                    "父会话没有可用的用户输入通道，子任务问题无法显示。"
                )
            event_id = f"subagent:{child_session_id}:{call_id or uuid.uuid4().hex}"
            response = _call_input(
                binding.input_callback, event_id, str(question), options,
                _with_origin_details(details, origin),
            )
            timeout = _effective_timeout(self, child_session_id, binding)
            logger.debug(
                "subagent.interaction.input", child=child_session_id,
                parent=parent_session, event_id=event_id,
            )
            return await self._await_parent(
                child_session_id=child_session_id, parent=binding,
                response=response, timeout_seconds=timeout,
            )

        return routed_input

    def _make_approval_callback(
        self, child_session_id: str, origin: SubagentInteractionOrigin,
    ) -> Callable[..., Any]:
        async def routed_approval(
            event_id: str, tool_name: str, arguments: dict[str, Any] | None = None,
        ) -> Any:
            binding, parent_session = self._parent_for(child_session_id)
            if binding is None or not callable(binding.approval_callback):
                return "unavailable"
            routed_id = f"subagent:{child_session_id}:{event_id or uuid.uuid4().hex}"
            response = binding.approval_callback(
                routed_id, str(tool_name), _with_origin(arguments or {}, origin),
            )
            timeout = _effective_timeout(self, child_session_id, binding)
            logger.debug(
                "subagent.interaction.approval", child=child_session_id,
                parent=parent_session, tool=tool_name, event_id=routed_id,
            )
            try:
                decision = await self._await_parent(
                    child_session_id=child_session_id, parent=binding,
                    response=response, timeout_seconds=timeout,
                )
            except InteractionCancelledError:
                return "cancelled"
            except InteractionTimedOutError:
                return "unavailable"
            return decision

        return routed_approval

    def _make_plan_approval_callback(
        self, child_session_id: str, origin: SubagentInteractionOrigin,
    ) -> Callable[..., Any]:
        async def routed_plan_approval(plan: dict[str, Any]) -> bool:
            binding, parent_session = self._parent_for(child_session_id)
            if binding is None:
                return False
            timeout = _effective_timeout(self, child_session_id, binding)
            if callable(binding.plan_approval_callback):
                response = binding.plan_approval_callback(dict(plan))
            elif callable(binding.approval_callback):
                # Atlas' current host wiring carries one approval card. A child
                # ExitPlanMode is exactly a blocking decision, so the plan is
                # presented through that card rather than failing in the child.
                response = binding.approval_callback(
                    f"subagent:{child_session_id}:plan",
                    _PLAN_TOOL_NAME,
                    _with_origin({"plan": dict(plan), "reason": "Subtask plan approval"}, origin),
                )
            else:
                return False
            logger.debug(
                "subagent.interaction.plan_approval", child=child_session_id,
                parent=parent_session,
            )
            try:
                decision = await self._await_parent(
                    child_session_id=child_session_id, parent=binding,
                    response=response, timeout_seconds=timeout,
                )
            except (InteractionCancelledError, InteractionTimedOutError):
                return False
            return normalize_approval(decision) == APPROVAL_ALLOWED

        return routed_plan_approval

    # -- introspection ----------------------------------------------------

    def pending_children(self) -> int:
        with self._lock:
            return len(self._children)

    def registered_parents(self) -> int:
        with self._lock:
            return len(self._parents)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "parents": sorted(self._parents),
                "children": {
                    key: {
                        "parent_session_id": binding.parent_session_id,
                        "agent_id": binding.origin.agent_id,
                        "agent_type": binding.origin.agent_type,
                    }
                    for key, binding in self._children.items()
                },
                "now": time.time(),
            }


def _effective_timeout(
    broker: InteractionBroker, child_session_id: str, parent: _ParentBinding,
) -> float:
    """A child's explicit deadline wins; otherwise the parent channel's."""
    with broker._lock:  # noqa: SLF001 - module-internal helper
        child = broker._children.get(str(child_session_id or "").strip())
        if child is not None and child.timeout_seconds is not None:
            return child.timeout_seconds
    return parent.timeout_seconds


_broker_singleton: InteractionBroker | None = None
_broker_lock = threading.Lock()


def get_interaction_broker() -> InteractionBroker:
    """Return the process-wide broker used by the agent run phases."""
    global _broker_singleton
    with _broker_lock:
        if _broker_singleton is None:
            _broker_singleton = InteractionBroker()
        return _broker_singleton


def reset_interaction_broker() -> None:
    """Test hook: drop the singleton so one test cannot leak registrations."""
    global _broker_singleton
    with _broker_lock:
        _broker_singleton = None


__all__ = [
    "ChildInteractionCallbacks",
    "DEFAULT_INTERACTION_TIMEOUT_SECONDS",
    "InteractionBroker",
    "InteractionCancelledError",
    "InteractionTimedOutError",
    "InteractionUnavailableError",
    "ORIGIN_DETAIL_KEY",
    "SubagentInteractionOrigin",
    "get_interaction_broker",
    "reset_interaction_broker",
]
