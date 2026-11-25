"""Multi-agent team coordination: store, coordinator, runner and event bridge.

Public surface kept backwards compatible: the W9-3 names below are unchanged,
and PACK-43 adds only additive capabilities (deterministic broadcast order,
idempotent claims, dependency-respecting dispatch, and the documented
``TeamRunner`` alias).
"""

from __future__ import annotations

from atlas.team.coordinator import (
    EVENT_NAME,
    MAX_MESSAGE_BODY,
    MESSAGE_KINDS,
    TASK_STATUSES,
    TeamConflictError,
    TeamCoordinator,
    TeamCycleError,
    TeamError,
    TeamNotFoundError,
    TeamValidationError,
    get_coordinator,
    reset_coordinator,
    set_coordinator,
)
from atlas.team.events import install_team_event_emitter
from atlas.team.runner import (
    TeamAgentRunner,
    TeamRunner,
    install_team_runner,
    team_address,
)
from atlas.team.store import TeamStore

__all__ = [
    "EVENT_NAME",
    "MAX_MESSAGE_BODY",
    "MESSAGE_KINDS",
    "TASK_STATUSES",
    "TeamAgentRunner",
    "TeamConflictError",
    "TeamCoordinator",
    "TeamCycleError",
    "TeamError",
    "TeamNotFoundError",
    "TeamRunner",
    "TeamStore",
    "TeamValidationError",
    "get_coordinator",
    "install_team_event_emitter",
    "install_team_runner",
    "reset_coordinator",
    "set_coordinator",
    "team_address",
]
