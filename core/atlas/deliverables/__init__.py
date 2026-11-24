"""Conversation deliverables: storage, registry, workspace tracker, and safe opening.

A deliverable is a file the agent produced for the user. This package keeps a
durable per-conversation index, notices files reported by tools, and hands a
file to a local application without ever executing it.
"""

from atlas.deliverables.open_in_app import (
    ALLOWED_MODES,
    BLOCKED_EXECUTABLE_EXTENSIONS,
    DeliverableOpenError,
    resolve_open_target,
)
from atlas.deliverables.registry import (
    DeliverableError,
    DeliverableRegistry,
    classify_kind,
    get_registry,
    mime_for,
    reset_registry,
    set_registry,
)
from atlas.deliverables.store import DeliverableStore
from atlas.deliverables.tracker import WorkspaceChangeTracker

__all__ = [
    "ALLOWED_MODES",
    "BLOCKED_EXECUTABLE_EXTENSIONS",
    "DeliverableError",
    "DeliverableOpenError",
    "DeliverableRegistry",
    "DeliverableStore",
    "WorkspaceChangeTracker",
    "classify_kind",
    "get_registry",
    "mime_for",
    "reset_registry",
    "resolve_open_target",
    "set_registry",
]
