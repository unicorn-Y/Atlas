"""The unified Agent capability-set contract (port of DSH ``agent-preset``).

A preset is a declarative, revisioned capability set: its default model, its
tool allow/deny lists, the skills and plugin/MCP rows it may use, a permission
ceiling, and the persona prompt template its sessions run with. Definitions are
validated here so every surface (HTTP router, registry, resolver) agrees on
what a legal preset is.

``permission_ceiling`` is a *maximum*: a preset may tighten the run's
permission mode but never widen it. ``read_only`` is absorbing — see
:mod:`atlas.presets.permissions`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from atlas.presets.persona import Persona

PRESET_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,100}")

#: Every permission mode the kernel understands. The ladder in
#: :mod:`atlas.presets.permissions` ranks these from widest to narrowest.
PERMISSION_MODES = (
    "full_access",
    "yolo",
    "auto",
    "auto_file",
    "guarded",
    "edit",
    "ask_writes",
    "build",
    "ask_each",
    "plan",
    "read_only",
)

PRESET_SOURCES = ("builtin", "user", "plugin")


def validate_preset_id(preset_id: Any) -> str:
    value = str(preset_id or "").strip()
    if not PRESET_ID_PATTERN.fullmatch(value):
        raise ValueError("preset id must contain only letters, numbers, '_' or '-' (1-100 chars)")
    return value


@dataclass(frozen=True)
class ModelSelection:
    """A preset's default model selection.

    ``model == "inherit"`` means "use the session's current model", matching the
    capability sets already persisted by Atlas. ``provider`` and
    ``reasoning_effort`` are optional refinements a preset may pin.
    """

    provider: str | None = None
    model: str = "inherit"
    reasoning_effort: str | None = None

    def validate(self) -> None:
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("default model must be a non-empty string")
        if self.reasoning_effort not in {None, "off", "minimal", "low", "medium", "high"}:
            raise ValueError("default model reasoning_effort is invalid")

    @property
    def inherits(self) -> bool:
        return self.model.strip().lower() == "inherit"

    def resolve(self, explicit_model: str | None) -> str:
        """Explicit session choice wins; otherwise the preset default, else inherit."""
        if explicit_model:
            return explicit_model
        return "inherit" if self.inherits else self.model

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
        }

    @classmethod
    def from_dict(cls, value: Any, fallback_model: str = "inherit") -> ModelSelection:
        if isinstance(value, cls):
            return value
        if value is None:
            return cls(model=str(fallback_model or "inherit"))
        if not isinstance(value, dict):
            raise ValueError("default_model must be an object")
        selection = cls(
            provider=str(value.get("provider") or "").strip() or None,
            model=str(value.get("model") or fallback_model or "inherit").strip(),
            reasoning_effort=str(value.get("reasoning_effort") or "").strip() or None,
        )
        selection.validate()
        return selection


@dataclass(frozen=True)
class AgentPreset:
    """One declarative capability set and the session identity it binds."""

    id: str
    name: str = ""
    description: str = ""
    order: float | None = None
    #: Normalized capability dict: tools/skills/mcp_servers/plugins/mode/model.
    capabilities: dict[str, Any] = field(default_factory=dict)
    #: Widest permission mode this preset may run at; merging only ever tightens.
    permission_ceiling: str = "full_access"
    persona: Persona = field(default_factory=Persona)
    default_model: ModelSelection = field(default_factory=ModelSelection)
    source: str = "builtin"
    revision: int = 1

    def __post_init__(self) -> None:
        validate_preset_id(self.id)
        if not isinstance(self.name, str):
            raise ValueError("preset name must be a string")
        if self.permission_ceiling not in PERMISSION_MODES:
            raise ValueError(
                "permission_ceiling must be one of " + ", ".join(PERMISSION_MODES)
                + f" (got {self.permission_ceiling!r})"
            )
        if self.source not in PRESET_SOURCES:
            raise ValueError(f"preset source must be one of {', '.join(PRESET_SOURCES)}")
        self.persona.validate()
        self.default_model.validate()
        if not isinstance(self.capabilities, dict):
            raise ValueError("capabilities must be an object")

    @property
    def read_only(self) -> bool:
        return self.permission_ceiling == "read_only"

    @property
    def mode(self) -> str:
        return str(self.capabilities.get("mode") or "act")

    @property
    def tools(self) -> dict[str, Any]:
        tools = self.capabilities.get("tools")
        return tools if isinstance(tools, dict) else {"allow": [], "allow_all": True, "deny": []}

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name or self.id,
            "description": self.description,
            "order": self.order,
            "capabilities": self.capabilities,
            "permission_ceiling": self.permission_ceiling,
            "persona": self.persona.as_dict(),
            "default_model": self.default_model.as_dict(),
            "source": self.source,
            "revision": self.revision,
        }


__all__ = [
    "AgentPreset",
    "ModelSelection",
    "PERMISSION_MODES",
    "PRESET_SOURCES",
    "validate_preset_id",
]
