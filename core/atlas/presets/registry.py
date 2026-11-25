"""The Agent preset registry: built-ins, user/plugin extensions, session binding.

This is the Atlas port of DSH ``agent-preset-registry``. The persisted TOML
store (:class:`atlas.task_artifacts.AgentPresetStore`) remains the on-disk format
and keeps its public API untouched — this registry wraps it, adds the unified
contract (persona, permission ceiling, default model), and layers in the
registration/disposal and session/workspace binding semantics a registry owns.

Sources, in resolution order:

* ``plugin`` — registered in memory by a plugin; the returned disposer removes
  the definition when the plugin unloads.
* ``user`` — TOML records written through this registry or the HTTP surface.
* ``builtin`` — seeded once into the TOML store (so the unmodified run paths in
  ``run_drive.py``/``app_server.py`` can resolve them too) and never deleted.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from atlas.presets.models import (
    PERMISSION_MODES,
    AgentPreset,
    ModelSelection,
    validate_preset_id,
)
from atlas.presets.permissions import (
    EffectivePermissions,
    assert_monotonic,
    resolve_effective_permissions,
)
from atlas.presets.persona import Persona
from atlas.task_artifacts import AgentPresetStore

log = logging.getLogger(__name__)


class PresetNotFoundError(KeyError):
    """No definition supplies the requested preset id."""


class PresetValidationError(ValueError):
    """A definition is malformed or references capabilities that cannot exist."""


class PresetConflictError(ValueError):
    """The id is taken, built-in, or otherwise not mutable by this caller."""


class PresetLockedError(RuntimeError):
    """A session that already started its first turn cannot switch preset."""


def _builtin_presets() -> list[AgentPreset]:
    """The shipped capability sets.

    They mirror the capability rows that already existed as *profiles*
    (``default``/``architect``/``reviewer``) but carry the stronger contract:
    a permission ceiling, a persona, and revisioned persistence. Every built-in
    is seeded into the preset store, so the unchanged run paths resolve them.
    """
    normalize = AgentPresetStore._capabilities
    return [
        AgentPreset(
            id="default", name="默认 Agent", description="继承当前会话的工具、模型与权限",
            order=0,
            capabilities=normalize({
                "tools": {"allow": None, "allow_all": True, "deny": []},
                "skills": [], "mcp_servers": [], "model": "inherit", "mode": "act",
            }),
            permission_ceiling="full_access",
            persona=Persona(),
            default_model=ModelSelection(model="inherit"),
        ),
        AgentPreset(
            id="architect", name="架构师", description="只读规划与设计，不改文件",
            order=10,
            capabilities=normalize({
                "tools": {
                    "allow": ["local_file", "coding.repo_map", "coding.ast_grep.run"],
                    "deny": [],
                },
                "skills": [], "mcp_servers": [], "model": "inherit", "mode": "plan",
            }),
            permission_ceiling="read_only",
            persona=Persona(
                prefix=(
                    "你是一名软件架构师。先调研现有代码与约束，再给出方案并说明取舍；"
                    "不得修改任何文件。目标工作区：{{workspace}}。"
                ),
                suffix="",
            ),
            default_model=ModelSelection(model="inherit"),
        ),
        AgentPreset(
            id="reviewer", name="审查员", description="只读代码审查，定位正确性与安全风险",
            order=20,
            capabilities=normalize({
                "tools": {
                    "allow": ["local_file", "coding.repo_map", "coding.ast_grep.run"],
                    "deny": [],
                },
                "skills": [], "mcp_servers": [], "model": "inherit", "mode": "act",
            }),
            permission_ceiling="read_only",
            persona=Persona(
                prefix=(
                    "你是一名严格的代码审查员。检查正确性、回归风险与安全问题，"
                    "按严重级别列出发现并给出证据位置；不得修改任何文件。"
                ),
                suffix="",
            ),
            default_model=ModelSelection(model="inherit"),
        ),
    ]


BUILTIN_PRESETS = {preset.id: preset for preset in _builtin_presets()}
BUILTIN_PRESET_IDS = frozenset(BUILTIN_PRESETS)


@dataclass(frozen=True)
class SessionResolution:
    """The effective model, mode, tools, permissions and persona for one session."""

    preset_id: str
    preset_name: str
    revision: int
    source: str
    model: str
    mode: str
    permissions: EffectivePermissions
    persona_sections: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    persona: dict[str, Any] = field(default_factory=dict)
    default_model: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "preset_id": self.preset_id,
            "preset_name": self.preset_name,
            "revision": self.revision,
            "source": self.source,
            "model": self.model,
            "mode": self.mode,
            "permissions": self.permissions.as_dict(),
            "persona": {"sections": list(self.persona_sections), **self.persona},
            "default_model": self.default_model,
        }


class AgentPresetRegistry:
    """Built-in + user + plugin preset definitions with session/workspace binding."""

    def __init__(
        self, root: Path, *, store: AgentPresetStore | None = None,
        seed_builtins: bool = True,
    ) -> None:
        self.root = Path(root)
        self._store = store or AgentPresetStore(self.root)
        self._plugins: dict[str, AgentPreset] = {}
        self._lock = threading.RLock()
        self._bindings_path = self.root / "agent-preset-bindings.json"
        self._bindings: dict[str, dict[str, str]] = {"sessions": {}, "workspaces": {}}
        self._load_bindings()
        if seed_builtins:
            self._seed_builtins()

    # ------------------------------------------------------------------ sources
    def _seed_builtins(self) -> None:
        for preset in BUILTIN_PRESETS.values():
            with self._lock:
                if self._store.get(preset.id) is None:
                    try:
                        self._store.put(self._record_for(preset))
                    except OSError:  # a read-only data dir must not hide the roster
                        log.warning("agent_preset.seed_failed", preset=preset.id, exc_info=True)

    @staticmethod
    def _record_for(preset: AgentPreset) -> dict[str, Any]:
        return {
            "id": preset.id,
            "name": preset.name or preset.id,
            "description": preset.description,
            **({"order": preset.order} if preset.order is not None else {}),
            "capabilities": preset.capabilities,
            "permission_ceiling": preset.permission_ceiling,
            "persona": preset.persona.as_dict(),
            "default_model": preset.default_model.as_dict(),
        }

    @staticmethod
    def _preset_from_record(record: dict[str, Any], *, source: str = "user") -> AgentPreset:
        capabilities = AgentPresetStore._capabilities(record.get("capabilities"))
        return AgentPreset(
            id=str(record.get("id") or ""),
            name=str(record.get("name") or ""),
            description=str(record.get("description") or ""),
            order=record.get("order"),
            capabilities=capabilities,
            permission_ceiling=str(record.get("permission_ceiling") or "full_access"),
            persona=Persona.from_dict(record.get("persona")),
            default_model=ModelSelection.from_dict(
                record.get("default_model"),
                fallback_model=capabilities.get("model") or "inherit",
            ),
            source=source,
            revision=max(1, int(record.get("revision", 1) or 1)),
        )

    def _source_for(self, preset_id: str) -> str:
        return "builtin" if preset_id in BUILTIN_PRESET_IDS else "user"

    # ------------------------------------------------------------------- lookup
    @property
    def default_id(self) -> str:
        return "default"

    def get(self, preset_id: str) -> AgentPreset:
        wanted = validate_preset_id(preset_id)
        with self._lock:
            plugin = self._plugins.get(wanted)
        if plugin is not None:
            return plugin
        record = self._store.get(wanted)
        if record is None:
            builtin = BUILTIN_PRESETS.get(wanted)
            if builtin is not None:
                return builtin
            raise PresetNotFoundError(f"unknown agent preset: {wanted}")
        return self._preset_from_record(record, source=self._source_for(wanted))

    def find(self, preset_id: str) -> AgentPreset | None:
        try:
            return self.get(preset_id)
        except (PresetNotFoundError, ValueError):
            return None

    def list(self) -> list[AgentPreset]:
        """Every definition, sorted by ``order`` then id."""
        rows: dict[str, AgentPreset] = {}
        with self._lock:
            plugins = dict(self._plugins)
        rows.update(plugins)
        rows.update(BUILTIN_PRESETS)
        for record in self._store.list():
            preset_id = str(record.get("id") or "")
            if not preset_id or preset_id in rows:
                continue
            try:
                rows[preset_id] = self._preset_from_record(
                    record, source=self._source_for(preset_id),
                )
            except (ValueError, TypeError):  # a corrupt row must not hide the roster
                continue
        return sorted(
            rows.values(),
            key=lambda item: (item.order is None, item.order or 0, item.id),
        )

    def resolve(self, preset_id: str | None = None) -> AgentPreset:
        return self.get(preset_id or self.default_id)

    # -------------------------------------------------------------- registrations
    def register(
        self, preset: AgentPreset | dict[str, Any], *, source: str = "plugin",
    ) -> Callable[[], None]:
        """Register a definition; returns an idempotent disposer.

        Plugin registrations live in memory for the plugin's lifetime. A plugin
        may not shadow a built-in or a persisted preset: two definitions with
        one id would make a session's composition ambiguous.
        """
        if isinstance(preset, dict):
            preset_id = validate_preset_id(preset.get("id"))
            if self._store.get(preset_id) is not None or preset_id in BUILTIN_PRESET_IDS:
                raise PresetConflictError(f"agent preset already registered: {preset_id}")
            preset = self._preset_from_payload({**preset, "id": preset_id}, source=source)
        if not isinstance(preset, AgentPreset):
            raise TypeError("preset must be an AgentPreset or a preset payload")
        if source not in {"plugin", "user"}:
            raise ValueError("registration source must be 'plugin' or 'user'")
        with self._lock:
            if preset.id in self._plugins or self._store.get(preset.id) is not None:
                raise PresetConflictError(f"agent preset already registered: {preset.id}")
            self._plugins[preset.id] = preset
        disposed = False

        def dispose() -> None:
            nonlocal disposed
            if disposed:
                return
            disposed = True
            with self._lock:
                if self._plugins.get(preset.id) is preset:
                    self._plugins.pop(preset.id, None)

        return dispose

    # ------------------------------------------------------------ user persistence
    def _preset_from_payload(self, payload: dict[str, Any], *, source: str = "user") -> AgentPreset:
        preset_id = validate_preset_id(payload.get("id"))
        raw_capabilities = payload.get("capabilities")
        if raw_capabilities is None:
            raw_capabilities = {
                key: payload[key]
                for key in (
                    "tools", "skills", "mcp_servers", "plugins",
                    "plugin_allow_all", "model", "mode",
                )
                if key in payload
            } or {}
        capabilities = AgentPresetStore._capabilities(raw_capabilities)
        ceiling = str(payload.get("permission_ceiling") or "full_access")
        if ceiling not in PERMISSION_MODES:
            raise PresetValidationError(
                "permission_ceiling must be one of " + ", ".join(PERMISSION_MODES)
            )
        return AgentPreset(
            id=preset_id,
            name=str(payload.get("name") or preset_id),
            description=str(payload.get("description") or ""),
            order=payload.get("order"),
            capabilities=capabilities,
            permission_ceiling=ceiling,
            persona=Persona.from_dict(payload.get("persona")),
            default_model=ModelSelection.from_dict(
                payload.get("default_model"), fallback_model=capabilities.get("model") or "inherit",
            ),
            source=source,
        )

    def put_user_preset(self, payload: dict[str, Any]) -> AgentPreset:
        """Create/update a persisted preset. Built-in ids are immutable."""
        preset = self._preset_from_payload(payload, source="user")
        if preset.id in BUILTIN_PRESET_IDS:
            raise PresetConflictError(f"built-in agent preset cannot be modified: {preset.id}")
        with self._lock:
            if preset.id in self._plugins:
                raise PresetConflictError(f"plugin agent preset cannot be overridden: {preset.id}")
        record = self._store.put(self._record_for(preset))
        return self._preset_from_record(record, source="user")

    def delete_user_preset(self, preset_id: str) -> bool:
        wanted = validate_preset_id(preset_id)
        if wanted in BUILTIN_PRESET_IDS:
            raise PresetConflictError(f"built-in agent preset cannot be deleted: {wanted}")
        with self._lock:
            if wanted in self._plugins:
                raise PresetConflictError(f"plugin agent preset cannot be deleted: {wanted}")
        self.unbind_preset(wanted)
        return self._store.delete(wanted)

    # ------------------------------------------------------- capability resolution
    def resolve_capabilities(self, preset_id: str) -> dict[str, Any]:
        """The normalized capability dict, byte-compatible with ``AgentPresetStore.resolve``."""
        return self.get(preset_id).capabilities

    def resolve_versioned(self, preset_id: str) -> dict[str, Any]:
        preset = self.get(preset_id)
        return {"revision": preset.revision, "capabilities": preset.capabilities}

    def resolve_session(
        self,
        preset_id: str | None = None,
        *,
        conversation_id: str | None = None,
        session_read_only: bool = False,
        session_permission_mode: str | None = None,
        session_tool_allow: list[str] | None = None,
        session_tool_deny: Iterable[str] | None = None,
        explicit_model: str | None = None,
        explicit_mode: str | None = None,
        mode_explicit: bool = False,
        persona_variables: dict[str, Any] | None = None,
    ) -> SessionResolution:
        """Resolve a session's effective preset surface, tightening only.

        ``preset_id`` omission consults the conversation binding, then the
        default. The returned permissions are the session's explicit request
        merged with the preset by :func:`resolve_effective_permissions`; the
        monotonic post-condition is asserted so a resolver bug cannot silently
        widen a read-only session.
        """
        target_id = (
            preset_id
            or (conversation_id and self.preset_for_session(conversation_id))
            or self.default_id
        )
        preset = self.get(target_id)
        baseline = resolve_effective_permissions(
            None,
            session_read_only=session_read_only,
            session_permission_mode=session_permission_mode,
            session_tool_allow=session_tool_allow,
            session_tool_deny=session_tool_deny,
        )
        permissions = resolve_effective_permissions(
            preset,
            session_read_only=session_read_only,
            session_permission_mode=session_permission_mode,
            session_tool_allow=session_tool_allow,
            session_tool_deny=session_tool_deny,
        )
        if not assert_monotonic(baseline, permissions):
            raise RuntimeError(
                f"agent preset {preset.id!r} widened the session's permissions; refusing to resolve"
            )
        mode = preset.mode
        if mode_explicit and explicit_mode in {"act", "plan"}:
            mode = explicit_mode
        variables = {"workspace": "", "preset": preset.id, "session": conversation_id or ""}
        variables.update(persona_variables or {})
        return SessionResolution(
            preset_id=preset.id,
            preset_name=preset.name or preset.id,
            revision=preset.revision,
            source=preset.source,
            model=preset.default_model.resolve(explicit_model),
            mode=mode,
            permissions=permissions,
            persona_sections=tuple(preset.persona.sections(variables)),
            persona=preset.persona.as_dict(),
            default_model=preset.default_model.as_dict(),
        )

    # --------------------------------------------------------------- bindings
    def _load_bindings(self) -> None:
        try:
            value = json.loads(self._bindings_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(value, dict):
            return
        for kind in ("sessions", "workspaces"):
            rows = value.get(kind)
            if isinstance(rows, dict):
                self._bindings[kind] = {
                    str(key): str(item) for key, item in rows.items() if isinstance(item, str)
                }

    def _save_bindings(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        temp = self._bindings_path.with_suffix(".tmp")
        temp.write_text(json.dumps(self._bindings, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, self._bindings_path)

    def bind_session(
        self, conversation_id: str, preset_id: str, *, session_started: bool = False,
    ) -> str:
        """Bind a session to a preset; a started session's composition is locked."""
        session = str(conversation_id or "").strip()
        if not session:
            raise PresetValidationError("conversation_id must not be empty")
        wanted = validate_preset_id(preset_id)
        self.get(wanted)  # existence check before any state change
        with self._lock:
            current = self._bindings["sessions"].get(session)
            if current == wanted:
                return wanted
            if session_started and current is not None:
                raise PresetLockedError(
                    f"session {session!r} already started under preset {current!r}"
                )
            self._bindings["sessions"][session] = wanted
            self._save_bindings()
        return wanted

    def preset_for_session(self, conversation_id: str) -> str | None:
        return self._bindings["sessions"].get(str(conversation_id or "").strip())

    def unbind_session(self, conversation_id: str) -> bool:
        key = str(conversation_id or "").strip()
        with self._lock:
            removed = self._bindings["sessions"].pop(key, None) is not None
            if removed:
                self._save_bindings()
        return removed

    @staticmethod
    def _workspace_key(workspace: str | Path) -> str:
        try:
            return os.path.normcase(str(Path(workspace).expanduser().resolve(strict=False)))
        except (OSError, ValueError):
            return os.path.normcase(str(workspace))

    def bind_workspace(self, workspace: str | Path, preset_id: str) -> str:
        """Attach a preset to a workspace so externally created sessions inherit it."""
        key = self._workspace_key(workspace)
        if not key:
            raise PresetValidationError("workspace must not be empty")
        wanted = validate_preset_id(preset_id)
        self.get(wanted)
        with self._lock:
            self._bindings["workspaces"][key] = wanted
            self._save_bindings()
        return wanted

    def preset_for_workspace(self, workspace: str | Path) -> str | None:
        return self._bindings["workspaces"].get(self._workspace_key(workspace))

    def unbind_workspace(self, workspace: str | Path) -> bool:
        key = self._workspace_key(workspace)
        with self._lock:
            removed = self._bindings["workspaces"].pop(key, None) is not None
            if removed:
                self._save_bindings()
        return removed

    def unbind_preset(self, preset_id: str) -> int:
        """Drop every session/workspace binding naming a deleted preset."""
        with self._lock:
            sessions = [
                key for key, value in self._bindings["sessions"].items()
                if value == preset_id
            ]
            for key in sessions:
                del self._bindings["sessions"][key]
            workspaces = [
                key for key, value in self._bindings["workspaces"].items()
                if value == preset_id
            ]
            for key in workspaces:
                del self._bindings["workspaces"][key]
            if sessions or workspaces:
                self._save_bindings()
        return len(sessions) + len(workspaces)


def registry_for(root: Path) -> AgentPresetRegistry:
    """Build a registry rooted at a data directory (used by the HTTP surface)."""
    return AgentPresetRegistry(root)


__all__ = [
    "AgentPresetRegistry",
    "BUILTIN_PRESET_IDS",
    "BUILTIN_PRESETS",
    "PresetConflictError",
    "PresetLockedError",
    "PresetNotFoundError",
    "PresetValidationError",
    "SessionResolution",
    "registry_for",
]
