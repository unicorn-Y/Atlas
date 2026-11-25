"""A2A Agent Card model and ``/.well-known/agent.json`` serialization.

The card is the only discovery document an A2A peer needs: it advertises the
agent URL, protocol version, capability flags, accepted modes and skills.
:meth:`AgentCard.from_dict` is strict about the fields a client must never
guess (``name``/``url``/``version``) and refuses anything but an http(s) URL —
a card with a ``file:`` or ``javascript:`` endpoint would otherwise turn a peer
into an SSRF/local-read primitive.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

#: A2A protocol revision this implementation speaks (v0.2 wire shape).
PROTOCOL_VERSION = "0.2.0"
WELL_KNOWN_PATH = "/.well-known/agent.json"


class AgentCardError(ValueError):
    """Raised when an Agent Card is missing required fields or is not usable."""


def _as_str(value: Any) -> str:
    return str(value or "").strip()


def _as_str_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value if str(item)]


def _require_http_url(url: str) -> str:
    """Validate an http(s) URL; raise :class:`AgentCardError` otherwise."""
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise AgentCardError(f"agent card url must be an absolute http(s) URL, got {url!r}")
    return url


@dataclass(slots=True)
class AgentSkill:
    """One advertised skill (A2A ``AgentSkill`` object)."""

    id: str
    name: str
    description: str = ""
    tags: list[str] = field(default_factory=list)
    examples: list[str] = field(default_factory=list)
    input_modes: list[str] = field(default_factory=lambda: ["text/plain"])
    output_modes: list[str] = field(default_factory=lambda: ["text/plain"])

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "tags": list(self.tags),
            "examples": list(self.examples),
            "inputModes": list(self.input_modes),
            "outputModes": list(self.output_modes),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> AgentSkill:
        if not isinstance(payload, dict):
            raise AgentCardError("agent skill must be a JSON object")
        skill_id = _as_str(payload.get("id"))
        name = _as_str(payload.get("name"))
        if not skill_id:
            raise AgentCardError("agent skill.id is required")
        return cls(
            id=skill_id,
            name=name or skill_id,
            description=_as_str(payload.get("description")),
            tags=_as_str_list(payload.get("tags")),
            examples=_as_str_list(payload.get("examples")),
            input_modes=_as_str_list(payload.get("inputModes")) or ["text/plain"],
            output_modes=_as_str_list(payload.get("outputModes")) or ["text/plain"],
        )


@dataclass(slots=True)
class AgentCard:
    """An A2A Agent Card (subset that Atlas both serves and consumes)."""

    name: str
    url: str
    version: str = "1.0.0"
    description: str = ""
    protocol_version: str = PROTOCOL_VERSION
    capabilities: dict[str, bool] = field(
        default_factory=lambda: {
            "streaming": True,
            "pushNotifications": False,
            "stateTransitionHistory": False,
        }
    )
    default_input_modes: list[str] = field(default_factory=lambda: ["text/plain"])
    default_output_modes: list[str] = field(default_factory=lambda: ["text/plain"])
    skills: list[AgentSkill] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """The JSON document served at ``/.well-known/agent.json``."""
        return {
            "name": self.name,
            "description": self.description,
            "url": self.url,
            "version": self.version,
            "protocolVersion": self.protocol_version,
            "capabilities": dict(self.capabilities),
            "defaultInputModes": list(self.default_input_modes),
            "defaultOutputModes": list(self.default_output_modes),
            "skills": [skill.to_dict() for skill in self.skills],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> AgentCard:
        """Parse and validate a peer card; raises :class:`AgentCardError`."""
        if not isinstance(payload, dict):
            raise AgentCardError("agent card must be a JSON object")
        name = _as_str(payload.get("name"))
        url = _as_str(payload.get("url"))
        version = _as_str(payload.get("version"))
        if not name:
            raise AgentCardError("agent card.name is required")
        if not url:
            raise AgentCardError("agent card.url is required")
        _require_http_url(url)
        if not version:
            raise AgentCardError("agent card.version is required")
        capabilities = payload.get("capabilities")
        if not isinstance(capabilities, dict):
            capabilities = {}
        skills_raw = payload.get("skills")
        skills = [
            AgentSkill.from_dict(item)
            for item in (skills_raw if isinstance(skills_raw, list) else [])
            if isinstance(item, dict)
        ]
        return cls(
            name=name,
            url=url,
            version=version,
            description=_as_str(payload.get("description")),
            protocol_version=_as_str(payload.get("protocolVersion")) or PROTOCOL_VERSION,
            capabilities={
                "streaming": bool(capabilities.get("streaming", False)),
                "pushNotifications": bool(capabilities.get("pushNotifications", False)),
                "stateTransitionHistory": bool(capabilities.get("stateTransitionHistory", False)),
            },
            default_input_modes=_as_str_list(payload.get("defaultInputModes")) or ["text/plain"],
            default_output_modes=_as_str_list(payload.get("defaultOutputModes")) or ["text/plain"],
            skills=skills,
        )

    def supports(self, capability: str) -> bool:
        return bool(self.capabilities.get(capability, False))


def build_agent_card(
    name: str,
    url: str,
    description: str = "",
    *,
    version: str = "1.0.0",
    skills: list[AgentSkill | dict[str, Any]] | None = None,
    streaming: bool = True,
    push_notifications: bool = False,
    state_transition_history: bool = False,
    input_modes: list[str] | None = None,
    output_modes: list[str] | None = None,
) -> AgentCard:
    """Construct a card, normalizing dict skills into :class:`AgentSkill`."""
    normalized: list[AgentSkill] = []
    for skill in skills or []:
        normalized.append(skill if isinstance(skill, AgentSkill) else AgentSkill.from_dict(skill))
    return AgentCard(
        name=name,
        url=_require_http_url(str(url or "")),
        version=version or "1.0.0",
        description=description,
        protocol_version=PROTOCOL_VERSION,
        capabilities={
            "streaming": bool(streaming),
            "pushNotifications": bool(push_notifications),
            "stateTransitionHistory": bool(state_transition_history),
        },
        default_input_modes=list(input_modes or ["text/plain"]),
        default_output_modes=list(output_modes or ["text/plain"]),
        skills=normalized,
    )


def agent_card_url(base_url: str) -> str:
    """``https://peer`` / ``https://peer/a2a`` → ``.../.well-known/agent.json``."""
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        raise AgentCardError("agent URL is required")
    if base.endswith(WELL_KNOWN_PATH):
        return base
    return f"{base}{WELL_KNOWN_PATH}"


__all__ = [
    "AgentCard",
    "AgentCardError",
    "AgentSkill",
    "PROTOCOL_VERSION",
    "WELL_KNOWN_PATH",
    "agent_card_url",
    "build_agent_card",
]
