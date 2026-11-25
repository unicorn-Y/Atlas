"""Microsoft Graph chat-message helpers (no SDK, plain HTTP).

Two target shapes are supported, matching the Teams channel API:

- chat:    ``POST /v1.0/chats/{chat_id}/messages``
- channel: ``POST /v1.0/teams/{team_id}/channels/{channel_id}/messages``

A ``chat_id`` of ``team:<team_id>:<channel_id>`` (or ``channel:<team>:<channel>``)
selects the channel shape; explicit ``metadata["team_id"]``/``["channel_id"]``
win.  Message bodies are HTML — Teams does not render Markdown in Graph posts —
so text is HTML-escaped with newlines preserved as ``<br>``.
"""

from __future__ import annotations

import html
from typing import Any
from urllib.parse import quote

GRAPH_BASE = "https://graph.microsoft.com"
GRAPH_API_VERSION = "v1.0"


def resolve_graph_target(
    chat_id: str, metadata: dict[str, Any] | None = None
) -> tuple[str, dict[str, str]]:
    """``(path, target)`` for one Graph message POST."""
    meta = dict(metadata or {})
    team_id = str(meta.get("team_id") or "").strip()
    channel_id = str(meta.get("channel_id") or "").strip()
    target = str(chat_id or "").strip()
    if not team_id and target.startswith(("team:", "channel:")):
        parts = target.split(":", 2)
        if len(parts) == 3:
            team_id, channel_id = parts[1].strip(), parts[2].strip()
    if team_id and channel_id:
        path = (
            f"/{GRAPH_API_VERSION}/teams/{quote(team_id, safe='')}"
            f"/channels/{quote(channel_id, safe='')}/messages"
        )
        return path, {"type": "channel", "team_id": team_id, "channel_id": channel_id}
    if not target:
        raise ValueError("teams: graph delivery requires a chat_id or team/channel ids")
    return (
        f"/{GRAPH_API_VERSION}/chats/{quote(target, safe='')}/messages",
        {"type": "chat", "chat_id": target},
    )


def graph_url(base: str, path: str) -> str:
    return f"{str(base or GRAPH_BASE).rstrip('/')}{path}"


def render_html(text: str) -> str:
    """HTML body for a Graph chat message (escaped, newlines preserved)."""
    escaped = html.escape(str(text or ""))
    return escaped.replace("\r\n", "\n").replace("\n", "<br>")


def message_body(text: str) -> dict[str, Any]:
    return {"body": {"contentType": "html", "content": render_html(text)}}


def parse_retry_after(headers: Any, default: float = 1.0) -> float:
    """``Retry-After`` seconds (clamped); supports delta-seconds and HTTP-date."""
    try:
        raw = headers.get("retry-after") if hasattr(headers, "get") else None
    except (TypeError, ValueError):
        return default
    if not raw:
        return default
    try:
        return max(0.0, min(float(raw), 300.0))
    except (TypeError, ValueError):
        pass
    from email.utils import parsedate_to_datetime

    try:
        from datetime import UTC, datetime

        parsed = parsedate_to_datetime(str(raw))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return max(0.0, min((parsed - datetime.now(tz=UTC)).total_seconds(), 300.0))
    except (TypeError, ValueError):
        return default


__all__ = [
    "GRAPH_API_VERSION",
    "GRAPH_BASE",
    "graph_url",
    "message_body",
    "parse_retry_after",
    "render_html",
    "resolve_graph_target",
]
