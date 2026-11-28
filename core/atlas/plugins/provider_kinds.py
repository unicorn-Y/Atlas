"""Typed provider contributions: one active provider per kind, bundled wins.

A plugin can contribute backend implementations for six kinds of Atlas
subsystem — web search, image, video, memory, context engine and cron. These
are not ordinary capabilities: exactly one provider per kind is *active* at a
time, selected by an explicit key (the equivalent of a config value), not by
enabling the plugin. That is deliberate:

* ``plugins.enabled`` decides whether a plugin's skills/commands/hooks load;
  it never decides which backend runs. A user-installed provider must not be
  activated merely because its plugin was enabled, and an installed provider
  must stay selectable while its plugin is disabled.
* Precedence is the reverse of the general plugin loader (which prefers a
  user-installed copy over the bundled one): for a named provider the
  *bundled* implementation wins, so a directory dropped into a user plugin root
  cannot shadow the shipped provider of the same id.
* The built-in fallback is core, not a discovered plugin: cron always keeps its
  in-process scheduler, and the other kinds keep their built-in default.
  Disabling the active provider switches back to that fallback instead of
  leaving the kind without an implementation.
* Discovery reads manifests only. Provider code is never imported here, so
  listing or validating a plugin cannot execute it.

Manifest shapes accepted (both may appear; ``providers`` first):

.. code-block:: json

    {"providers": [{"kind": "web", "id": "tavily", "description": "..."}]}
    {"provider": {"kind": "memory", "id": "sqlite"}}

Anything else — an unknown kind, an empty/id with a separator, the reserved
``builtin`` id — is recorded as an invalid declaration with its reason instead
of entering the registry, so ``PluginRuntime.validate`` can explain it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

__all__ = [
    "BUILTIN_PROVIDER",
    "BUNDLED_SHADOW_REASON",
    "PROVIDER_KINDS",
    "PROVIDER_KIND_SPECS",
    "ProviderContribution",
    "ProviderKindError",
    "ProviderKindSpec",
    "ProviderRegistry",
    "discover_provider_contributions",
    "parse_provider_declarations",
]


@dataclass(frozen=True)
class ProviderKindSpec:
    """One provider kind: its label, plugin contract and built-in fallback."""

    kind: str
    label: str
    contract: str
    builtin_provider: str
    manifest_key: str = "providers"


#: The built-in id every kind falls back to. Never a plugin contribution, never
#: disablable, and reserved so a plugin cannot claim it.
BUILTIN_PROVIDER = "builtin"

BUNDLED_SHADOW_REASON = "bundled provider has the same id and takes precedence"

PROVIDER_KINDS: tuple[str, ...] = ("web", "image", "video", "memory", "context", "cron")

_PROVIDER_KIND_SPECS: tuple[ProviderKindSpec, ...] = (
    ProviderKindSpec(
        kind="web", label="网页搜索", contract="register_web_search_provider",
        builtin_provider=BUILTIN_PROVIDER,
    ),
    ProviderKindSpec(
        kind="image", label="图像生成", contract="register_image_provider",
        builtin_provider=BUILTIN_PROVIDER,
    ),
    ProviderKindSpec(
        kind="video", label="视频生成", contract="register_video_provider",
        builtin_provider=BUILTIN_PROVIDER,
    ),
    ProviderKindSpec(
        kind="memory", label="记忆后端", contract="register_memory_provider",
        builtin_provider=BUILTIN_PROVIDER,
    ),
    ProviderKindSpec(
        kind="context", label="上下文引擎", contract="register_context_engine",
        builtin_provider=BUILTIN_PROVIDER,
    ),
    ProviderKindSpec(
        kind="cron", label="定时调度", contract="register_cron_provider",
        builtin_provider=BUILTIN_PROVIDER,
    ),
)

PROVIDER_KIND_SPECS: dict[str, ProviderKindSpec] = {
    spec.kind: spec for spec in _PROVIDER_KIND_SPECS
}

#: A provider id is a label used in state and routes, but it still must be one
#: token: no separator, no whitespace, no ``..``. Uppercase is allowed.
_PROVIDER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MANIFEST_NAMES = (".zcode-plugin/plugin.json", ".claude-plugin/plugin.json", "plugin.json")


class ProviderKindError(ValueError):
    """A provider selection that must be refused, with a user-readable reason."""


@dataclass(frozen=True)
class ProviderContribution:
    """One manifest-declared provider, before it is imported or registered."""

    kind: str
    provider_id: str
    plugin: str
    manifest_path: str
    root: str
    source: str
    bundled: bool
    description: str
    config_schema: dict[str, Any] | None
    available: bool
    disabled_reason: str | None
    shadowed_by_bundled: bool

    def to_dict(self) -> dict[str, Any]:
        """A JSON-ready row; never includes executable configuration."""
        return {
            "kind": self.kind,
            "provider_id": self.provider_id,
            "plugin": self.plugin,
            "manifest_path": self.manifest_path,
            "root": self.root,
            "source": self.source,
            "bundled": self.bundled,
            "description": self.description,
            "config_schema": self.config_schema,
            "available": self.available,
            "disabled_reason": self.disabled_reason,
            "shadowed_by_bundled": self.shadowed_by_bundled,
        }


def _safe_resolve(path: Path) -> Path | None:
    try:
        return path.resolve()
    except OSError:
        return None


def _manifest_for_root(root: Path) -> Path | None:
    for name in _MANIFEST_NAMES:
        candidate = root / name
        if candidate.is_file():
            return candidate
    return None


def _read_manifest(path: Path) -> dict[str, Any] | None:
    """Parse a manifest; a broken one is not a provider declaration."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _child_dirs(base: Path) -> list[Path]:
    try:
        entries = sorted(base.iterdir())
    except OSError:
        return []
    return [
        entry for entry in entries
        if entry.is_dir() and not entry.name.startswith(".")
    ]


def _iter_plugin_roots(dirs: Iterable[str | Path]) -> list[tuple[Path, Path]]:
    """Resolve plugin roots under each base directory, mirroring the loader.

    A direct child carrying a manifest is a root; otherwise one level of
    descent is inspected (the same layout ``PluginRuntime._plugin_root``
    accepts). Dot-prefixed directories are skipped everywhere: generation
    staging/previous trees live there and must never be discovered as plugins.
    """
    roots: list[tuple[Path, Path]] = []
    seen: set[Path] = set()
    for raw in dirs:
        base = Path(raw)
        if not base.is_dir():
            continue
        for child in _child_dirs(base):
            candidates = [child]
            if _manifest_for_root(child) is None:
                candidates = _child_dirs(child)
            for root in candidates:
                manifest_path = _manifest_for_root(root)
                if manifest_path is None:
                    continue
                key = _safe_resolve(root)
                if key is None or key in seen:
                    continue
                seen.add(key)
                roots.append((root, manifest_path))
    return roots


def _validate_provider_id(value: Any) -> tuple[str | None, str | None]:
    if not isinstance(value, str) or not value.strip():
        return None, "provider id must be a non-empty string"
    if not _PROVIDER_ID_RE.fullmatch(value) or ".." in value:
        return None, (
            f"invalid provider id {value!r}; expected ^[A-Za-z0-9][A-Za-z0-9._-]{{0,63}}$ "
            "(no path separators, whitespace or '..')"
        )
    return value, None


def parse_provider_declarations(
    manifest: dict[str, Any],
    *, plugin: str, root: Path, manifest_path: Path, bundled: bool = False,
    source: str = "user",
) -> tuple[list[ProviderContribution], list[dict[str, Any]]]:
    """Read one manifest's provider declarations without importing any code.

    Returns ``(contributions, invalid)``. An invalid row carries ``plugin``,
    ``root``, ``manifest``, ``kind``, ``id``, ``code`` and the human-readable
    ``reason`` so validation can explain exactly what to fix.
    """
    contributions: list[ProviderContribution] = []
    invalid: list[dict[str, Any]] = []

    def reject(kind: str, provider_id: str, reason: str, code: str) -> None:
        invalid.append({
            "plugin": plugin,
            "root": str(root),
            "manifest": str(manifest_path),
            "kind": kind,
            "id": provider_id,
            "code": code,
            "reason": reason,
        })

    entries: list[Any] = []
    providers = manifest.get("providers")
    if providers is not None:
        if isinstance(providers, list):
            entries.extend(providers)
        else:
            reject("", "", "providers must be an array of provider objects", "providers_not_array")
    provider = manifest.get("provider")
    if provider is not None:
        if isinstance(provider, dict):
            entries.append(provider)
        else:
            reject("", "", "provider must be an object", "provider_not_object")
    for item in entries:
        if not isinstance(item, dict):
            reject("", "", "provider declaration must be an object", "declaration_not_object")
            continue
        raw_kind = item.get("kind")
        raw_id = item.get("id")
        kind = raw_kind if isinstance(raw_kind, str) else ""
        id_text = raw_id if isinstance(raw_id, str) else ""
        if kind not in PROVIDER_KIND_SPECS:
            reject(kind, id_text, f"unknown provider kind: {kind!r}", "unknown_kind")
            continue
        provider_id, problem = _validate_provider_id(raw_id)
        if problem is not None or provider_id is None:
            reject(kind, id_text, problem or "provider id is invalid", "invalid_id")
            continue
        if provider_id == BUILTIN_PROVIDER:
            reject(
                kind, provider_id,
                f"provider id {BUILTIN_PROVIDER!r} is reserved for the built-in fallback",
                "reserved_id",
            )
            continue
        schema = item.get("configSchema")
        description = item.get("description")
        contributions.append(ProviderContribution(
            kind=kind,
            provider_id=provider_id,
            plugin=plugin,
            manifest_path=str(manifest_path),
            root=str(root),
            source=source,
            bundled=bundled,
            description=description if isinstance(description, str) else "",
            config_schema=schema if isinstance(schema, dict) else None,
            available=True,
            disabled_reason=None,
            shadowed_by_bundled=False,
        ))
    return contributions, invalid


def _bundled_roots(bundled_dirs: Iterable[str | Path]) -> list[Path]:
    resolved: list[Path] = []
    for raw in bundled_dirs:
        value = _safe_resolve(Path(raw))
        if value is not None and value not in resolved:
            resolved.append(value)
    return resolved


def _is_bundled_root(root: Path, bundled_roots: Sequence[Path]) -> bool:
    resolved = _safe_resolve(root)
    if resolved is None:
        return False
    for base in bundled_roots:
        if resolved == base or resolved.is_relative_to(base):
            return True
    return False


def _discover(
    dirs: Iterable[str | Path], bundled_dirs: Iterable[str | Path],
) -> tuple[list[ProviderContribution], list[dict[str, Any]]]:
    bundled_roots = _bundled_roots(bundled_dirs)
    contributions: list[ProviderContribution] = []
    invalid: list[dict[str, Any]] = []
    for root, manifest_path in _iter_plugin_roots(dirs):
        manifest = _read_manifest(manifest_path)
        if manifest is None:
            continue  # runtime.validate reports the broken manifest; not a declaration
        bundled = _is_bundled_root(root, bundled_roots)
        plugin = str(manifest.get("name") or root.name)
        parsed, problems = parse_provider_declarations(
            manifest, plugin=plugin, root=root, manifest_path=manifest_path,
            bundled=bundled, source="bundled" if bundled else "user",
        )
        contributions.extend(parsed)
        invalid.extend(problems)
    contributions.sort(
        key=lambda row: (0 if row.bundled else 1, row.plugin.lower(), row.provider_id)
    )
    return contributions, invalid


def _apply_precedence(rows: list[ProviderContribution]) -> list[ProviderContribution]:
    """Mark a user row shadowed by a bundled one, and later duplicate user rows.

    A bundled provider always wins the id, because a provider is selected by
    name and a directory dropped into a user root must not change what the
    shipped name means. Two user plugins claiming one id is also ambiguous, so
    the first (deterministic: provider id, then plugin name) stays selectable.
    """
    bundled_ids: dict[tuple[str, str], ProviderContribution] = {}
    for row in rows:
        if row.bundled:
            bundled_ids.setdefault((row.kind, row.provider_id), row)
    claimed_by: dict[tuple[str, str], str] = {}
    output: list[ProviderContribution] = []
    for row in rows:
        if row.bundled:
            output.append(row)
            continue
        key = (row.kind, row.provider_id)
        if key in bundled_ids:
            output.append(replace(
                row, available=False, shadowed_by_bundled=True,
                disabled_reason=BUNDLED_SHADOW_REASON,
            ))
            continue
        if key in claimed_by:
            output.append(replace(
                row, available=False,
                disabled_reason=(
                    f"duplicate provider id {row.provider_id!r} is already declared by "
                    f"{claimed_by[key]!r}"
                ),
            ))
            continue
        claimed_by[key] = row.plugin
        output.append(row)
    output.sort(key=lambda row: (0 if row.bundled else 1, row.provider_id, row.plugin.lower()))
    return output


def discover_provider_contributions(
    dirs: Iterable[str | Path], *,
    bundled_dirs: Iterable[str | Path] = (),
    kind: str | None = None,
) -> list[ProviderContribution]:
    """Read provider declarations from manifests under *dirs*; never imports code.

    ``bundled_dirs`` marks which trees ship with Atlas (determining ``source``
    and ``bundled``); shadowing is applied by :class:`ProviderRegistry`, not
    here, because that is a selection decision, not a discovery fact.
    """
    if kind is not None and kind not in PROVIDER_KIND_SPECS:
        raise ProviderKindError(f"unknown provider kind: {kind!r}")
    rows, _invalid = _discover(dirs, bundled_dirs)
    if kind is not None:
        rows = [row for row in rows if row.kind == kind]
    return rows


def _normalize_state(state: Any) -> dict[str, Any]:
    """Coerce any stored value into ``{"active": {...}, "disabled": {...}}``.

    Old or hand-edited state must never make the registry raise: unknown kinds,
    non-string ids and non-dict branches are dropped, everything else is kept.
    A dict supplied by the caller is cleaned in place so the same object can be
    persisted later.
    """
    if not isinstance(state, dict):
        return {"active": {}, "disabled": {}}
    active: dict[str, str] = {}
    raw_active = state.get("active")
    if isinstance(raw_active, dict):
        for kind, value in raw_active.items():
            if kind in PROVIDER_KIND_SPECS and isinstance(value, str) and value.strip():
                active[kind] = value.strip()
    disabled: dict[str, dict[str, str]] = {}
    raw_disabled = state.get("disabled")
    if isinstance(raw_disabled, dict):
        for kind, mapping in raw_disabled.items():
            if kind not in PROVIDER_KIND_SPECS or not isinstance(mapping, dict):
                continue
            rows: dict[str, str] = {}
            for provider_id, reason in mapping.items():
                if isinstance(provider_id, str) and provider_id.strip():
                    rows[provider_id.strip()] = (
                        reason if isinstance(reason, str) and reason.strip() else "disabled"
                    )
            if rows:
                disabled[kind] = rows
    clean = {"active": active, "disabled": disabled}
    state.clear()
    state.update(clean)
    return state


class ProviderRegistry:
    """Per-kind provider selection over manifest-declared contributions.

    ``state`` holds the two fixed maps: ``active`` (kind -> provider id) and
    ``disabled`` (kind -> provider id -> visible reason). ``persist`` receives
    that same dict after every mutation; ``skill_withdrawer`` is called with
    the *previous* provider id when a switch happens, and its return value is
    reported back to the caller.
    """

    def __init__(
        self, *,
        dirs: Iterable[str | Path] = (),
        bundled_dirs: Iterable[str | Path] = (),
        state: dict[str, Any] | None = None,
        persist: Callable[[dict[str, Any]], None] | None = None,
        skill_withdrawer: Callable[[str], Iterable[str]] | None = None,
    ) -> None:
        self._dirs = [Path(item) for item in dirs]
        self._bundled_dirs = [Path(item) for item in bundled_dirs]
        self._persist = persist
        self._skill_withdrawer = skill_withdrawer
        self._state = _normalize_state(state if state is not None else {})
        self._rows: list[ProviderContribution] | None = None
        self._invalid: list[dict[str, Any]] = []

    # -- discovery ---------------------------------------------------------
    def invalidate(self) -> None:
        """Forget discovered rows so the next call re-reads the manifests."""
        self._rows = None
        self._invalid = []

    def _refresh(self) -> None:
        if self._rows is not None:
            return
        rows, invalid = _discover(self._dirs, self._bundled_dirs)
        self._rows = _apply_precedence(rows)
        self._invalid = invalid

    def contributions(self, kind: str) -> list[ProviderContribution]:
        """Every provider declared for *kind*, bundled rows before user rows."""
        if kind not in PROVIDER_KIND_SPECS:
            raise ProviderKindError(f"unknown provider kind: {kind!r}")
        self._refresh()
        return [row for row in self._rows or () if row.kind == kind]

    def invalid_declarations(self) -> list[dict[str, Any]]:
        """Manifest provider declarations that could not enter the registry."""
        self._refresh()
        return [dict(row) for row in self._invalid]

    def _find(self, kind: str, provider_id: str) -> ProviderContribution | None:
        self._refresh()
        return next(
            (row for row in self._rows or ()
             if row.kind == kind and row.provider_id == provider_id),
            None,
        )

    # -- selection ---------------------------------------------------------
    def active(self, kind: str) -> str:
        """The explicitly selected provider, or the kind's built-in fallback."""
        if kind not in PROVIDER_KIND_SPECS:
            raise ProviderKindError(f"unknown provider kind: {kind!r}")
        selected = self._state["active"].get(kind)
        return selected or PROVIDER_KIND_SPECS[kind].builtin_provider

    def disabled_reason(self, kind: str, provider_id: str) -> str | None:
        """Why *provider_id* cannot be selected for *kind*, or ``None`` if it can."""
        if kind not in PROVIDER_KIND_SPECS:
            return f"unsupported provider kind: {kind!r}"
        if provider_id == PROVIDER_KIND_SPECS[kind].builtin_provider:
            return None
        explicit = self._state["disabled"].get(kind, {}).get(provider_id)
        if explicit:
            return explicit
        row = self._find(kind, provider_id)
        if row is None:
            return f"provider {provider_id!r} is not installed"
        if not row.available:
            return row.disabled_reason or f"provider {provider_id!r} is unavailable"
        return None

    def state_for(self, contribution: ProviderContribution) -> tuple[bool, str | None]:
        """Availability and reason for one *specific* contribution row.

        ``disabled_reason`` answers for an id (and therefore prefers the bundled
        row of a shadowed pair); a per-plugin inventory needs the row's own
        answer, including an explicit user disable of that row.
        """
        explicit = self._state["disabled"].get(
            contribution.kind, {},
        ).get(contribution.provider_id)
        if explicit:
            return False, explicit
        if not contribution.available:
            return False, contribution.disabled_reason or "provider is unavailable"
        return True, None

    def _withdraw(self, provider_id: str) -> list[str]:
        if self._skill_withdrawer is None or not provider_id:
            return []
        result = self._skill_withdrawer(provider_id)
        return [str(item) for item in result] if result else []

    def _save(self) -> None:
        if self._persist is not None:
            self._persist(self._state)

    def set_active(self, kind: str, provider_id: str, *, actor: str = "user") -> dict[str, Any]:
        """Select one provider for *kind*, withdrawing the previous one's skills.

        Selection is explicit: no read of ``plugins.enabled`` is involved, and a
        provider that is shadowed by a bundled id, explicitly disabled, or not
        declared at all is refused with :class:`ProviderKindError`. Selecting the
        already-active id is idempotent and withdraws nothing.
        """
        if kind not in PROVIDER_KIND_SPECS:
            raise ProviderKindError(f"unknown provider kind: {kind!r}")
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise ProviderKindError("provider id must be a non-empty string")
        provider_id = provider_id.strip()
        spec = PROVIDER_KIND_SPECS[kind]
        if provider_id != spec.builtin_provider:
            if self._find(kind, provider_id) is None:
                raise ProviderKindError(
                    f"provider {provider_id!r} is not installed for provider kind {kind!r}"
                )
            reason = self.disabled_reason(kind, provider_id)
            if reason is not None:
                raise ProviderKindError(
                    f"provider {provider_id!r} cannot be active for {kind!r}: {reason}"
                )
        previous = self.active(kind)
        result: dict[str, Any] = {
            "kind": kind,
            "provider": provider_id,
            "previous": previous,
            "withdrawn_skills": [],
            "actor": actor,
            "state": "unchanged",
        }
        if previous == provider_id:
            return result
        withdrawn = self._withdraw(previous)
        self._state["active"][kind] = provider_id
        self._state["disabled"].get(kind, {}).pop(provider_id, None)
        self._save()
        result["withdrawn_skills"] = withdrawn
        result["state"] = "switched"
        return result

    def disable(
        self, kind: str, provider_id: str, reason: str = "disabled by user",
    ) -> dict[str, Any]:
        """Park a provider and make the reason visible; never disables built-in.

        Disabling the active provider first switches the kind back to its
        built-in fallback (withdrawing the parked provider's skills), so a kind
        is never left without an implementation.
        """
        if kind not in PROVIDER_KIND_SPECS:
            raise ProviderKindError(f"unknown provider kind: {kind!r}")
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise ProviderKindError("provider id must be a non-empty string")
        provider_id = provider_id.strip()
        spec = PROVIDER_KIND_SPECS[kind]
        if provider_id == spec.builtin_provider:
            raise ProviderKindError("the built-in provider cannot be disabled")
        visible_reason = (
            reason.strip()
            if isinstance(reason, str) and reason.strip()
            else "disabled by user"
        )
        withdrawn: list[str] = []
        if self.active(kind) == provider_id:
            withdrawn = self._withdraw(provider_id)
            self._state["active"][kind] = spec.builtin_provider
        self._state["disabled"].setdefault(kind, {})[provider_id] = visible_reason
        self._save()
        return {
            "kind": kind,
            "provider": provider_id,
            "active": self.active(kind),
            "disabled_reason": visible_reason,
            "withdrawn_skills": withdrawn,
            "state": "disabled",
        }

    def enable(self, kind: str, provider_id: str) -> dict[str, Any]:
        """Remove a parked reason; selection stays explicit (no auto-activation)."""
        if kind not in PROVIDER_KIND_SPECS:
            raise ProviderKindError(f"unknown provider kind: {kind!r}")
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise ProviderKindError("provider id must be a non-empty string")
        provider_id = provider_id.strip()
        registry = self._state["disabled"].get(kind, {})
        changed = registry.pop(provider_id, None) is not None
        if not registry:
            self._state["disabled"].pop(kind, None)
        if changed:
            self._save()
        return {
            "kind": kind,
            "provider": provider_id,
            "enabled": True,
            "changed": changed,
            "disabled_reason": self.disabled_reason(kind, provider_id),
        }

    def snapshot(self) -> dict[str, Any]:
        """Every kind, its selection and its contributions, plus invalid rows.

        Entirely JSON-serializable: manifests are the only source and they were
        parsed from JSON, so no live object leaks into the payload.
        """
        kinds: list[dict[str, Any]] = []
        for kind in PROVIDER_KINDS:
            spec = PROVIDER_KIND_SPECS[kind]
            kinds.append({
                "kind": kind,
                "label": spec.label,
                "contract": spec.contract,
                "builtin": spec.builtin_provider,
                "active": self.active(kind),
                "contributions": [row.to_dict() for row in self.contributions(kind)],
            })
        return {"kinds": kinds, "invalid": self.invalid_declarations()}
