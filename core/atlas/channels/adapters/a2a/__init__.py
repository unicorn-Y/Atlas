"""A2A (Agent-to-Agent) interoperability: card, task protocol, server, client adapter.

Exports are split so importers never pull FastAPI in unless they build a
router: the server module imports FastAPI lazily inside
:func:`~atlas.channels.adapters.a2a.server.build_a2a_router`.
"""

from __future__ import annotations

from atlas.channels.adapters.a2a.adapter import A2AAdapter, A2AProtocolError
from atlas.channels.adapters.a2a.agent_card import (
    PROTOCOL_VERSION,
    AgentCard,
    AgentCardError,
    AgentSkill,
    agent_card_url,
    build_agent_card,
)
from atlas.channels.adapters.a2a.protocol import (
    CANCELABLE_STATES,
    ERR_INVALID_PARAMS,
    ERR_METHOD_NOT_FOUND,
    ERR_TASK_NOT_CANCELABLE,
    ERR_TASK_NOT_FOUND,
    ERR_UNAUTHORIZED,
    TERMINAL_STATES,
    Artifact,
    ExecutionOutcome,
    InvalidTaskTransition,
    Part,
    Task,
    TaskState,
    TaskStatus,
    TaskStore,
)
from atlas.channels.adapters.a2a.security import A2AAuth, parse_bearer, wrap_inbound

__all__ = [
    "A2AAdapter",
    "A2AAuth",
    "A2AProtocolError",
    "AgentCard",
    "AgentCardError",
    "AgentSkill",
    "Artifact",
    "CANCELABLE_STATES",
    "ERR_INVALID_PARAMS",
    "ERR_METHOD_NOT_FOUND",
    "ERR_TASK_NOT_CANCELABLE",
    "ERR_TASK_NOT_FOUND",
    "ERR_UNAUTHORIZED",
    "ExecutionOutcome",
    "InvalidTaskTransition",
    "PROTOCOL_VERSION",
    "Part",
    "TERMINAL_STATES",
    "Task",
    "TaskState",
    "TaskStatus",
    "TaskStore",
    "agent_card_url",
    "build_agent_card",
    "parse_bearer",
    "wrap_inbound",
]
