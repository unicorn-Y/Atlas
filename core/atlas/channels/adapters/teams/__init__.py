"""Microsoft Teams channel adapter (HTTP-only) with an optional SDK import guard."""

from __future__ import annotations

from atlas.channels.adapters.teams.graph import (
    GRAPH_BASE,
    graph_url,
    message_body,
    parse_retry_after,
    render_html,
    resolve_graph_target,
)
from atlas.channels.adapters.teams.sdk_guard import (
    env_diff,
    env_fingerprint,
    env_snapshot,
    isolate_dotenv,
    load_teams_sdk,
    teams_sdk_available,
)
from atlas.channels.adapters.teams.teams_adapter import TeamsAdapter

__all__ = [
    "GRAPH_BASE",
    "TeamsAdapter",
    "env_diff",
    "env_fingerprint",
    "env_snapshot",
    "graph_url",
    "isolate_dotenv",
    "load_teams_sdk",
    "message_body",
    "parse_retry_after",
    "render_html",
    "resolve_graph_target",
    "teams_sdk_available",
]
