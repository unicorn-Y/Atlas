"""Unified Agent capability sets (DSH ``agent-preset`` / ``persona`` / presentation).

The public surface of this package:

* :class:`AgentPreset` / :class:`ModelSelection` — the capability-set contract,
  including the default model, tool allow/deny rows and permission ceiling.
* :class:`Persona` — the strict system-prompt template a preset contributes.
* :class:`AgentPresetRegistry` — built-in, user and plugin definitions with
  disposers, session binding and external workspace binding.
* :func:`resolve_effective_permissions` — the monotonic merge: merging a
  session's explicit permissions with a preset can only tighten, and
  ``read_only`` is absorbing.
* :class:`ToolPresentation` / :func:`present_tool_call` — the one tool-call
  display contract (title, summary, secret redaction, result classification).
* Session-preset persistence helpers moved out of ``u4_router``.
"""

from __future__ import annotations

from atlas.presets.models import PERMISSION_MODES, AgentPreset, ModelSelection, validate_preset_id
from atlas.presets.permissions import (
    EffectivePermissions,
    assert_monotonic,
    named_permission_presets,
    resolve_effective_permissions,
    stricter_mode,
)
from atlas.presets.persona import (
    PERSONA_PREFIX_SECTION,
    PERSONA_SUFFIX_SECTION,
    Persona,
    PersonaTemplateError,
    render_template,
)
from atlas.presets.presentation import (
    DEFAULT_TOOL_PRESENTATIONS,
    ToolPresentation,
    classify_result,
    present_tool_call,
    redact_arguments,
    register_tool_presentation,
    tool_summary,
    tool_title,
)
from atlas.presets.registry import (
    BUILTIN_PRESET_IDS,
    AgentPresetRegistry,
    PresetConflictError,
    PresetLockedError,
    PresetNotFoundError,
    PresetValidationError,
    SessionResolution,
    registry_for,
)
from atlas.presets.session_store import (
    delete_session_preset,
    list_session_presets,
    normalize_session_preset,
    put_session_preset,
)

__all__ = [
    "AgentPreset",
    "AgentPresetRegistry",
    "BUILTIN_PRESET_IDS",
    "DEFAULT_TOOL_PRESENTATIONS",
    "EffectivePermissions",
    "ModelSelection",
    "PERMISSION_MODES",
    "PERSONA_PREFIX_SECTION",
    "PERSONA_SUFFIX_SECTION",
    "Persona",
    "PersonaTemplateError",
    "PresetConflictError",
    "PresetLockedError",
    "PresetNotFoundError",
    "PresetValidationError",
    "SessionResolution",
    "ToolPresentation",
    "assert_monotonic",
    "classify_result",
    "delete_session_preset",
    "list_session_presets",
    "named_permission_presets",
    "normalize_session_preset",
    "present_tool_call",
    "put_session_preset",
    "redact_arguments",
    "register_tool_presentation",
    "registry_for",
    "render_template",
    "resolve_effective_permissions",
    "stricter_mode",
    "tool_summary",
    "tool_title",
    "validate_preset_id",
]
