"""Declarative tool definitions for the Skills/workspace surface.

The definitions are plain data with one duck-typed :meth:`ToolSurfaceDefinition.register`
method that calls the existing
:meth:`atlas.engine.tools.registry.ToolRegistry.register`.  Importing this
module must never register anything: the 总控 (server/engine composition root)
decides when the skill tools become visible and passes the live
``SkillManager``/``ApprovalService``.

Keeping the definition here — rather than importing ``ToolRegistry`` — avoids a
cycle: the registry's auto-discovery imports every ``tools/*.py`` module at
startup, while skill tool wiring starts from the API/agent layer.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

__all__ = ["ToolSurface", "ToolSurfaceDefinition"]


@dataclass(frozen=True)
class ToolSurfaceDefinition:
    """One ToolRegistry-compatible tool, without import-time side effects."""

    name: str
    toolset: str
    schema: dict[str, Any]
    handler: Callable[..., Any]
    check_fn: Callable[[], bool] | None = None
    requires_env: tuple[str, ...] = ()
    is_async: bool = False
    description: str = ""
    emoji: str = ""
    output_schema: dict[str, Any] | None = None
    render: str = "text"
    presentation_meta: Mapping[str, Any] | None = None
    max_result_size_chars: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise ValueError("tool name must be a non-empty string")
        if not isinstance(self.toolset, str) or not self.toolset:
            raise ValueError(f"tool {self.name!r} requires a non-empty toolset")
        if not isinstance(self.schema, dict):
            raise ValueError(f"tool {self.name!r} schema must be a dict")
        if not callable(self.handler):
            raise ValueError(f"tool {self.name!r} handler must be callable")

    def register(self, registry: Any) -> None:
        """Register into a live ``ToolRegistry`` instance.

        ``registry`` is duck-typed on purpose; tests can pass a recorder.  The
        real object is :class:`atlas.engine.tools.registry.ToolRegistry`.
        """
        kwargs: dict[str, Any] = {
            "name": self.name,
            "toolset": self.toolset,
            "schema": self.schema,
            "handler": self.handler,
            "check_fn": self.check_fn,
            "requires_env": list(self.requires_env),
            "is_async": self.is_async,
            "description": self.description or str(self.schema.get("description", "")),
            "emoji": self.emoji,
            "render": self.render,
        }
        if self.output_schema is not None:
            kwargs["output_schema"] = self.output_schema
        if self.presentation_meta is not None:
            kwargs["presentation_meta"] = dict(self.presentation_meta)
        if self.max_result_size_chars is not None:
            kwargs["max_result_size_chars"] = self.max_result_size_chars
        registry.register(**kwargs)


@dataclass(frozen=True)
class ToolSurface:
    """A named collection of definitions registered together."""

    name: str
    definitions: tuple[ToolSurfaceDefinition, ...] = field(default_factory=tuple)

    def register(self, registry: Any) -> list[str]:
        for definition in self.definitions:
            definition.register(registry)
        return [definition.name for definition in self.definitions]
