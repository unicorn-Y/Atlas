"""A typed description of the run WebSocket protocol.

`runtime_ws_router` dispatches on a bare `if msg_type == ...` chain, so a client
that sends the wrong shape learns nothing: an unknown type is silently ignored
and a missing field surfaces later as a `KeyError` inside a handler, far from the
message that caused it.

This module is the contract those handlers never had. Each inbound message is
described once — required fields, optional fields, and whether an unknown field
is a mistake — and `validate()` turns a frame into either a typed payload or a
reason a client can act on.

It deliberately does not replace the handlers: the router keeps its own dispatch
and calls `validate()` first, so the wire format and the behaviour stay in one
place while the shape gains a name.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping

__all__ = [
    "InboundMessage",
    "INBOUND",
    "PROTOCOL_VERSION",
    "RUN_ID_PATTERN",
    "run_id_is_safe",
    "unknown_message_types",
    "validate",
]

#: Bumped when a required field or a message type changes meaning. Clients can
#: read it from ``/api/health`` and refuse to talk to a build they do not know.
PROTOCOL_VERSION = 2

#: ``run_id`` reaches a filesystem path (``~/.atlas/attachments/<run_id>/``) and
#: the runtime run table, so it is a token — never a path. The allowed alphabet
#: excludes ``/``, ``\``, ``:`` (drive letters), ``..`` anywhere and control
#: characters; the first character may not be a dot so ``.``/``..`` are out.
RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def run_id_is_safe(value: Any) -> bool:
    """True when *value* is an opaque run id that cannot escape its directory."""
    return isinstance(value, str) and RUN_ID_PATTERN.fullmatch(value) is not None


@dataclass(frozen=True)
class InboundMessage:
    """One accepted client frame."""

    type: str
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    #: A field that must be one of a closed set.
    enums: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    #: Backward-compatible spellings, canonical name -> alternates. The first
    #: alternate with a value is copied onto the canonical key before dispatch.
    aliases: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    #: Reject fields this message does not declare. Off by default: a client may
    #: be newer than the server, and dropping extra fields is friendlier than
    #: refusing the whole frame.
    strict: bool = False


#: Every frame the router accepts. Kept as data so the router, a test, and a
#: client generator all read the same list.
INBOUND: tuple[InboundMessage, ...] = (
    # ``conversation_id`` and ``content`` were required here, but the runtime has
# always defaulted both (new conversation id; empty prompt) and the desktop
# entry points send only ``run_id``. Requiring them rejected frames the server
# could serve, so they are optional; the handler still validates their types.
    InboundMessage("run.start", required=("run_id",),
                   optional=("conversation_id", "content", "workspace", "model",
                             "reasoning_effort", "mode",
                             "permission_mode", "agent_preset_id", "images",
                             "documents", "read_only", "sandbox_permissions")),
    InboundMessage("resume", required=("run_id",),
                   optional=("after_sequence", "conversation_id")),
    InboundMessage("rules.trust",
                   optional=("event_id", "run_id", "approve", "trust", "scope", "rules")),
    InboundMessage("run.cancel", required=("run_id",)),
    InboundMessage("run.steer", required=("run_id", "content"),
                   optional=("immediate", "send_now", "yield_requested", "lane")),
    # The plan card has shipped three spellings of the same two answers: the
    # desktop sends ``approve``/``reject``, older builds sent ``accept``/``deny``
    # and the cancel affordance sends ``cancel``. The handler has always folded
    # those onto approve/reject; the contract refused them before dispatch, so a
    # valid client answer never reached the handler. The enum now names every
    # spelling the handler normalises.
    InboundMessage("run.plan.approve", required=("run_id",),
                   optional=("action", "feedback", "plan", "edits", "event_id"),
                   enums={"action": ("approve", "accept", "reject", "deny", "cancel", "edit")}),
    InboundMessage("approval.response", required=("event_id", "choice"),
                   optional=("reason", "scope", "permission_scope")),
    InboundMessage("input.response", required=("event_id",),
                   optional=("value", "text", "answers"),
                   aliases={"value": ("text", "answers")}),
    # The desktop client has always sent ``text``; the typed contract required
    # ``content``, so every subtask answer was rejected by validate() before the
    # handler ran. Both spellings now map to the canonical field.
    InboundMessage("subtask.message", required=("subtask_id", "content"),
                   optional=("run_id", "text", "event_id"),
                   aliases={"content": ("text",)}),
    InboundMessage("run.pause", required=("run_id",)),
    InboundMessage("run.resume", required=("run_id",)),
    InboundMessage("run.background", required=("run_id",)),
    InboundMessage("run.foreground", required=("run_id",)),
)

_BY_TYPE: dict[str, InboundMessage] = {m.type: m for m in INBOUND}


def unknown_message_types() -> tuple[str, ...]:
    return tuple(m.type for m in INBOUND)


def validate(frame: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Return ``(payload, error)``; exactly one is ``None``.

    The error names the message type and the offending field, because "bad
    request" is what a client cannot debug.
    """
    if not isinstance(frame, Mapping):
        return None, "frame must be a JSON object"
    msg_type = frame.get("type")
    if not isinstance(msg_type, str) or not msg_type:
        return None, "frame is missing a string 'type'"
    spec = _BY_TYPE.get(msg_type)
    if spec is None:
        known = ", ".join(sorted(_BY_TYPE))
        return None, f"unknown message type {msg_type!r}; known types: {known}"

    payload = dict(frame)
    for canonical, alternates in spec.aliases.items():
        if payload.get(canonical) is None:
            for alternate in alternates:
                if payload.get(alternate) is not None:
                    payload[canonical] = payload[alternate]
                    break
    if payload.get("run_id") is not None and not run_id_is_safe(payload.get("run_id")):
        return None, (
            "run_id must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ "
            "(no '/', '\\\\', '..' or drive letters)"
        )
    for name in spec.required:
        if payload.get(name) is None:
            alternates = spec.aliases.get(name)
            hint = f" (or {'/'.join(alternates)})" if alternates else ""
            return None, f"{msg_type}: missing required field {name!r}{hint}"
    for name, allowed in spec.enums.items():
        value = payload.get(name)
        if value is not None and value not in allowed:
            return None, (
                f"{msg_type}: field {name!r} must be one of {sorted(allowed)}, "
                f"got {value!r}"
            )
    if spec.strict:
        declared = {"type", *spec.required, *spec.optional, *spec.enums}
        extra = sorted(set(payload) - declared)
        if extra:
            return None, f"{msg_type}: unknown fields {extra}"
    return payload, None


def describe() -> list[dict[str, Any]]:
    """The protocol as JSON-serialisable data, for a client or a doc page."""
    return [
        {
            "type": spec.type,
            "required": list(spec.required),
            "optional": list(spec.optional),
            "enums": {k: list(v) for k, v in spec.enums.items()},
            "aliases": {k: list(v) for k, v in spec.aliases.items()},
        }
        for spec in INBOUND
    ]
