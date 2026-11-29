"""Claude Code and Hermes plugin sources in Atlas' shared discovery/runtime."""

from __future__ import annotations

import asyncio
import base64
import contextvars
import dataclasses
import functools
import hashlib
import inspect
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import structlog

from atlas.agent.enrichment import HOOK_POINTS
from atlas.plugins import market_index, patch_layer, trust
from atlas.plugins.build_approval import (
    LIFECYCLE_SCRIPTS,
    InvalidInstallSpecError,
    StaleBuildApprovalError,
    blocked_build_names,
    carries_credential,
    parse_install_spec,
    profile_slug,
    read_policy,
    record_pending_builds,
    with_next_step,
)
from atlas.plugins.compatibility import ATLAS_VERSION, evaluate_plugin_compatibility
from atlas.plugins.provider_kinds import (
    PROVIDER_KINDS,
    ProviderRegistry,
    discover_provider_contributions,
    parse_provider_declarations,
)
from atlas.plugins.registry_install import (
    PluginInstallRollback,
    build_install_plan,
    classify_registry_failure,
    publish_generation,
    redact_output,
    run_registry_attempts,
)
from atlas.plugins.registry_plan import RegistryPlan, attribute_failure
from atlas.plugins.storage import validate_plugin_name
from atlas.safety.approval_service import (
    ApprovalOutcome,
    ApprovalRequest,
    ApprovalService,
)

log = structlog.get_logger(__name__)

MANIFEST_NAMES = (".zcode-plugin/plugin.json", ".claude-plugin/plugin.json", "plugin.json")
MARKETPLACE_NAMES = (".zcode-plugin/marketplace.json", ".claude-plugin/marketplace.json", "marketplace.json")
_GIT_RETRY_DELAYS = (0.25, 0.6)
#: Windows hands out access-denied/sharing/lock violations while an editor,
#: antivirus scan, or indexer still holds a handle. The old install must stay
#: readable through that window rather than being half-deleted, so every
#: directory swap is retried instead of failing the whole install immediately.
_FS_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8, 1.6, 2.0)
_TRANSIENT_WINERRORS = frozenset({5, 32, 33})
#: Validation errors that must not block an install: the loader filters these
#: hook entries out rather than executing them, so they cannot make the package
#: unusable. Everything else that ``validate`` calls an error does block.
_STAGING_TOLERATED_CODES = frozenset({"hook_event_unknown"})
_PLUGIN_MUTATION_OWNER: contextvars.ContextVar[object | None] = contextvars.ContextVar(
    "atlas_plugin_mutation_owner", default=None,
)


def _transient_fs_error(exc: OSError) -> bool:
    """True when this OSError is a Windows lock that may clear on its own."""
    if os.name != "nt":
        return False
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return int(winerror) in _TRANSIENT_WINERRORS
    return isinstance(exc, PermissionError)


def _retry_fs(operation: Any) -> Any:
    """Run a filesystem operation, retrying transient Windows handle locks."""
    for delay in _FS_RETRY_DELAYS:
        try:
            return operation()
        except OSError as exc:
            if not _transient_fs_error(exc):
                raise
            time.sleep(delay)
    return operation()


def _serializes_plugin_mutation(resolve_name: Any):
    def decorate(method: Any) -> Any:
        if asyncio.iscoroutinefunction(method):
            @functools.wraps(method)
            async def async_wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
                name = resolve_name(self, *args, **kwargs)
                with self._plugin_mutation(name):
                    return await method(self, *args, **kwargs)
            return async_wrapper

        @functools.wraps(method)
        def sync_wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
            name = resolve_name(self, *args, **kwargs)
            with self._plugin_mutation(name):
                return method(self, *args, **kwargs)
        return sync_wrapper
    return decorate


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _manifest(root: Path) -> tuple[Path | None, dict[str, Any]]:
    for name in MANIFEST_NAMES:
        path = root / name
        if path.is_file():
            return path, _read_json(path)
    return None, {}


def _markdown_description(path: Path | None) -> str:
    """Read only a frontmatter description for plugin inventory; never execute content."""
    if path is None:
        return ""
    try:
        content = path.read_text(encoding="utf-8")[:16_384]
    except (OSError, UnicodeError):
        return ""
    match = re.match(r"\s*---\s*\r?\n(.*?)\r?\n---(?:\r?\n|$)", content, re.DOTALL)
    if not match:
        return ""
    field = re.search(r"^description\s*:\s*(.*?)\s*$", match.group(1), re.MULTILINE)
    if not field:
        return ""
    value = field.group(1).strip().strip("'\"")
    return value[:500]


def _string_list(value: Any) -> list[str]:
    """Normalize declared capability names without exposing arbitrary config objects."""
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, list):
        return [item.strip() for item in value if isinstance(item, str) and item.strip()]
    return []


def _named_declarations(value: Any, prefix: str) -> list[tuple[str, dict[str, Any]]]:
    """Project named manifest declarations without copying executable configuration."""
    if isinstance(value, dict):
        return [(str(name), spec if isinstance(spec, dict) else {}) for name, spec in value.items()]
    if isinstance(value, list):
        return [(str(item.get("name") or f"{prefix}-{index + 1}"), item) if isinstance(item, dict)
                else (str(item), {}) for index, item in enumerate(value)]
    if isinstance(value, str) and value.strip():
        return [(Path(value).stem or value, {"source": value})]
    return []


def _path_values(value: Any) -> list[str | Path]:
    if isinstance(value, (str, Path)):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, (str, Path))]
    return []


def _plugin_name(value: Any) -> str:
    name = str(value or "")
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
        raise ValueError("plugin name must be kebab-case")
    return name


def _inside(root: Path, value: str | Path) -> Path:
    path = Path(value)
    path = path if path.is_absolute() else root / path
    resolved = path.resolve()
    resolved.relative_to(root.resolve())
    return resolved


def _is_under(path: Path, base: Path) -> bool:
    """True when *path* resolves inside *base*; an unresolvable path is not."""
    try:
        return path.resolve().is_relative_to(base.resolve())
    except (OSError, ValueError):
        return False


def _plugin_data_dir(root: Path, manifest: dict[str, Any] | None) -> Path:
    """Persistent per-plugin data directory for ``${ZCODE_PLUGIN_DATA}``.

    ZCode gives each plugin a writable directory across restarts; Atlas keeps
    it under the same data root as the rest of its engine state. The name is
    sanitized because manifests are untrusted text.
    """
    from atlas import config as atlas_config

    raw = manifest.get("name") if isinstance(manifest, dict) else None
    name = raw.strip() if isinstance(raw, str) and raw.strip() else root.name
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip(".-")[:120] or "plugin"
    return Path(atlas_config.DATA_ROOT) / "engine" / "plugin-data" / safe


def _user_config_defaults(manifest: dict[str, Any] | None) -> dict[str, str]:
    raw = manifest.get("userConfig") if isinstance(manifest, dict) else None
    if not isinstance(raw, dict):
        return {}
    defaults: dict[str, str] = {}
    for key, spec in raw.items():
        if not isinstance(key, str):
            continue
        value = spec.get("default") if isinstance(spec, dict) else spec
        if isinstance(value, (str, int, float, bool)):
            defaults[key] = str(value)
    return defaults


_CONFIG_TYPES = frozenset({"string", "number", "integer", "boolean", "enum", "password"})


def _user_config_schema(manifest: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Project manifest ``userConfig`` into a secret-free settings schema.

    ZCode manifests declare fields as ``{type, title, description, default,
    sensitive}`` (a bare scalar is a string field). Only the schema is returned;
    values come from the private options store. A sensitive default is never
    echoed back even though manifests are local text.
    """
    raw = manifest.get("userConfig") if isinstance(manifest, dict) else None
    if not isinstance(raw, dict):
        return []
    fields: list[dict[str, Any]] = []
    for key, spec in raw.items():
        if not isinstance(key, str) or not key:
            continue
        if isinstance(spec, dict):
            declared = str(spec.get("type") or "string").strip().lower()
            field_type = declared if declared in _CONFIG_TYPES else "string"
            sensitive = bool(spec.get("sensitive", field_type == "password"))
            field: dict[str, Any] = {
                "key": key,
                "type": "password" if field_type == "password" else field_type,
                "title": str(spec.get("title") or key),
                "description": str(spec.get("description") or ""),
                "required": bool(spec.get("required", False)),
                "sensitive": sensitive,
            }
            options = spec.get("options")
            if isinstance(options, list):
                field["options"] = [
                    {"value": str(option.get("value")), "label": str(option.get("label") or option.get("value"))}
                    if isinstance(option, dict) else {"value": str(option), "label": str(option)}
                    for option in options
                ]
            if not sensitive and isinstance(spec.get("default"), (str, int, float, bool)):
                field["default"] = spec["default"]
        else:
            field = {
                "key": key, "type": "string", "title": key, "description": "",
                "required": False, "sensitive": False,
            }
            if isinstance(spec, (str, int, float, bool)):
                field["default"] = spec
        fields.append(field)
    return fields


def _user_config_values(root: Path, manifest: dict[str, Any] | None) -> dict[str, str]:
    """Effective ``${user_config.*}`` values: saved options over manifest defaults."""
    values = _user_config_defaults(manifest)
    raw_name = manifest.get("name") if isinstance(manifest, dict) else None
    name = str(raw_name or root.name).strip()
    if not name:
        return values
    try:
        from atlas.plugins.storage import plugin_config_options

        stored = plugin_config_options(name, scope="user")
    except Exception:  # noqa: BLE001 - defaults keep a plugin loadable
        stored = {}
    if isinstance(stored, dict):
        for key, value in stored.items():
            if isinstance(key, str) and isinstance(value, (str, int, float, bool)):
                values[key] = str(value)
    return values


def _expand_root(value: Any, root: Path, manifest: dict[str, Any] | None = None) -> Any:
    """Expand plugin-root, ZCode-compatible and user-config placeholders.

    ZCode plugin manifests address files with ``${ZCODE_PLUGIN_ROOT}``, the
    workspace with ``${ZCODE_PROJECT_DIR}``, persistent storage with
    ``${ZCODE_PLUGIN_DATA}`` and declared defaults with
    ``${user_config.<key>}``. Atlas accepts the same shapes so a ZCode UI plugin
    manifest does not have to be rewritten just to start its MCP server. The
    project directory is the backend process directory (Atlas has no session
    scope at plugin-connect time); it is set explicitly in the environment when
    the caller knows better. ``user_config`` values prefer the saved private
    options over manifest defaults so the settings editor changes what the
    plugin actually receives.
    """
    if isinstance(value, str):
        expanded = value.replace("${CLAUDE_PLUGIN_ROOT}", str(root))
        expanded = expanded.replace("${ZCODE_PLUGIN_ROOT}", str(root))
        project = os.environ.get("ZCODE_PROJECT_DIR") or os.getcwd()
        expanded = expanded.replace("${ZCODE_PROJECT_DIR}", project)
        expanded = expanded.replace("${ZCODE_WORKSPACE_ROOT}", project)
        if "${ZCODE_PLUGIN_DATA}" in expanded:
            data_dir = _plugin_data_dir(root, manifest)
            try:
                data_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass  # the server will report the unusable path instead
            expanded = expanded.replace("${ZCODE_PLUGIN_DATA}", str(data_dir))
        if "${user_config." in expanded:
            values = _user_config_values(root, manifest)
            expanded = re.sub(
                r"\$\{user_config\.([A-Za-z0-9_.-]+)\}",
                lambda match: values.get(match.group(1), ""),
                expanded,
            )
        return expanded
    if isinstance(value, list):
        return [_expand_root(item, root, manifest) for item in value]
    if isinstance(value, dict):
        return {key: _expand_root(item, root, manifest) for key, item in value.items()}
    return value


class _DisposerStack:
    """Every contribution registration with the action that reverses it.

    A stack is one plugin *generation*: whatever ``_apply_generation``
    registers (skill capability, command capability, hook handler, MCP
    connection) must add exactly one disposer here. Disposal runs in reverse
    registration order — a server that was connected last is disconnected
    first — and is idempotent, so disable, uninstall, reload and a failed load
    can all call it without double-freeing a registration.
    """

    def __init__(self) -> None:
        self._items: list[tuple[str, str, Any]] = []
        self._disposed = False
        self._released: dict[str, int] = {}
        self._failed: dict[str, int] = {}

    def add(self, disposer: Any, *, kind: str = "contribution", name: str = "") -> None:
        if callable(disposer):
            self._items.append((str(kind), str(name), disposer))

    def __len__(self) -> int:
        return len(self._items)

    def counts(self) -> dict[str, int]:
        """Registrations currently owned by this generation, by contribution kind."""
        counts: dict[str, int] = {}
        for kind, _name, _disposer in self._items:
            counts[kind] = counts.get(kind, 0) + 1
        return counts

    def report(self) -> dict[str, Any]:
        return {
            "disposed": self._disposed,
            "released": dict(self._released),
            "failed": dict(self._failed),
        }

    async def dispose(self) -> dict[str, int]:
        """Run every disposer once, newest first; returns released counts by kind."""
        if self._disposed:
            return dict(self._released)
        self._disposed = True
        for kind, _name, disposer in reversed(self._items):
            try:
                result = disposer()
                if inspect.isawaitable(result):
                    await result
                self._released[kind] = self._released.get(kind, 0) + 1
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, ImportError, AssertionError) as exc:  # noqa: BLE001 - one cleanup must not block others
                self._failed[kind] = self._failed.get(kind, 0) + 1
                log.warning("plugin.disposer_failed", kind=kind, error_type=type(exc).__name__)
        self._items.clear()
        return dict(self._released)

    def dispose_sync(self) -> dict[str, int]:
        """Synchronous disposal for an uninstall that owns no running loop.

        Async disposers (MCP disconnects) are executed in a private loop on a
        worker thread, which is exactly the context ``asyncio.to_thread``
        gives the HTTP uninstall path. Callers already on the runtime's loop
        must await :meth:`dispose` instead.
        """
        if self._disposed:
            return dict(self._released)
        self._disposed = True
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            running = None
        else:
            running = True
        for kind, _name, disposer in reversed(self._items):
            try:
                result = disposer()
                if inspect.isawaitable(result):
                    if running:
                        result.close()
                        raise RuntimeError("awaitable disposer requires dispose()")
                    asyncio.run(result)
                self._released[kind] = self._released.get(kind, 0) + 1
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, ImportError, AssertionError) as exc:  # noqa: BLE001
                self._failed[kind] = self._failed.get(kind, 0) + 1
                log.warning("plugin.disposer_failed", kind=kind, error_type=type(exc).__name__)
        self._items.clear()
        return dict(self._released)


@dataclass(frozen=True)
class _ContributionPlan:
    """Everything one plugin generation would register, read but not applied.

    Building the plan before the old generation is disposed is what makes a
    failed reload a no-op: a bad edit never unregisters working contributions.
    It is also the rollback source: re-applying the previous plan restores the
    old skills/commands/hook handlers even when the files on disk changed.
    """

    name: str
    root: Path
    version: str
    fingerprint: str
    skills: tuple[tuple[str, str], ...] = ()
    commands: tuple[tuple[str, str, str], ...] = ()
    hooks: tuple[tuple[str, tuple[str, ...], str], ...] = ()
    mcp: tuple[tuple[str, dict[str, Any]], ...] = ()
    trust: trust.TrustDecision | None = None
    declared: dict[str, int] = field(default_factory=dict)
    diagnostics: tuple[dict[str, Any], ...] = ()

    def counts(self) -> dict[str, int]:
        return {
            "skills": len(self.skills),
            "commands": len(self.commands),
            "hooks": len(self.hooks),
            "mcp": len(self.mcp),
            **self.declared,
        }

    def without_side_effects(self) -> "_ContributionPlan":
        """A generation whose hook/MCP registrations are withdrawn."""
        return dataclasses.replace(self, hooks=(), mcp=())


@dataclass
class _ReleaseReport:
    """What one generation's disposal actually released, by contribution kind."""

    released: dict[str, int] = field(default_factory=dict)
    failed: dict[str, int] = field(default_factory=dict)
    #: Owner-wide cleanup for rows an older runtime registered without a
    #: per-row disposer (``unregister_source`` / ``forget_owner``).
    fallback: dict[str, int] = field(default_factory=dict)

    @property
    def capabilities(self) -> int:
        return (
            int(self.released.get("skill", 0))
            + int(self.released.get("command", 0))
            + int(self.fallback.get("capabilities", 0))
        )

    @property
    def hooks(self) -> int:
        return int(self.released.get("hook", 0)) + int(self.fallback.get("hooks", 0))

    @property
    def mcp(self) -> int:
        return int(self.released.get("mcp", 0))

    @property
    def failed_total(self) -> int:
        return sum(self.failed.values())

    def to_dict(self) -> dict[str, Any]:
        return {
            "released": dict(self.released),
            "failed": dict(self.failed),
            "fallback": dict(self.fallback),
            "capabilities": self.capabilities,
            "hooks": self.hooks,
            "mcp": self.mcp,
        }


def _declared_only_counts(root: Path, manifest: dict[str, Any]) -> dict[str, int]:
    """Declared-but-not-registered contribution counts for inventory.

    Atlas has no plugin route, panel or tool registry, so those manifest
    shapes never enter a shared registry and have no runtime side effect to
    reverse. Reporting their counts keeps the inventory honest about what a
    manifest *declares* versus what the loader *runs*.
    """
    def names(field_name: str) -> int:
        return len(_named_declarations(manifest.get(field_name), field_name))

    agents = PluginRuntime._component_paths(root, manifest, "agents", root / "agents", files=True)
    return {
        "agents": len(agents),
        "tools": names("tools"),
        "outputStyles": names("outputStyles"),
        "lspServers": names("lspServers"),
        "routes": 0,
        "panels": 0,
    }


def plugin_of_source(source: str) -> str | None:
    """Plugin id behind a ``plugin:<name>...`` source string, else ``None``.

    Skill sources are ``plugin:<plugin>:<skill-dir>``; capability rows are
    ``plugin:<plugin>``. Everything else (atlas, claude-user, ...) has no owner.
    """
    if not isinstance(source, str) or not source.startswith("plugin:"):
        return None
    rest = source[len("plugin:"):]
    return rest.split(":", 1)[0] if rest else None


class PluginRealm:
    """A read/invoke facade that confines a run to selected plugin child rows.

    The realm is the consumption end of the agent preset's ``plugins`` rows
    (X8): every model-visible plugin contribution — capability rows, the skill
    index entries contributed by plugins, and model tools namespaced under a
    plugin-contributed MCP server — must be admitted here before the run sees
    it. ``plugin_allow_all`` (the preset default when no rows are listed)
    disables the confinement entirely.
    """

    def __init__(self, registry: Any, plugin_rows: list[str], *, allow_all: bool = False,
                 mcp_owners: dict[str, str] | None = None) -> None:
        self._registry = registry
        self._sources = {f"plugin:{name}" for name in plugin_rows if isinstance(name, str)}
        self._allow_all = allow_all
        # Model tool namespace → owning plugin. Servers absent from this map are
        # configured (atlas.toml / request-level), not plugin child rows, so the
        # realm does not confine them — that is ``mcp_servers``' job.
        self._mcp_owners = {
            str(server): str(owner) for server, owner in (mcp_owners or {}).items()
            if isinstance(server, str) and isinstance(owner, str)
        }

    def allows_plugin(self, plugin: str) -> bool:
        """Whether one plugin's child rows are visible inside this realm."""
        return self._allow_all or f"plugin:{plugin}" in self._sources

    def admits_plugin_source(self, source: str) -> bool:
        """Whether a ``plugin:<name>...`` source string is inside the realm.

        Non-plugin sources (built-in skills, user skills) are never confined.
        """
        owner = plugin_of_source(source)
        return owner is None or self.allows_plugin(owner)

    def allows_mcp_server(self, server: str) -> bool:
        """Whether tools namespaced under ``server`` are inside the realm.

        Unowned servers are always allowed; a plugin-contributed server is
        allowed only when its owning plugin row is selected.
        """
        owner = self._mcp_owners.get(str(server))
        return owner is None or self.allows_plugin(owner)

    def owns_server(self, server: str) -> bool:
        """Whether ``server`` was contributed by a plugin (realm-scoped, not config)."""
        return str(server) in self._mcp_owners

    def discover(self) -> list[dict[str, str]]:
        return [row for row in self._registry.discover()
                if row.get("source", "").startswith("plugin:")
                and (self._allow_all or row.get("source") in self._sources)]

    async def invoke(self, name: str, inputs: dict[str, Any] | None = None) -> Any:
        if not any(row["name"] == name for row in self.discover()):
            raise KeyError(name)
        return await self._registry.invoke(name, inputs)


def _long_path(path: str | Path) -> str:
    r"""Return an extended-length Windows path so >MAX_PATH plugin trees work.

    ``LongPathsEnabled`` is off on many hosts (this one included); the ``\\?\``
    prefix is the documented per-path escape hatch and Python's os/shutil
    accept it. Only install-tree filesystem operations use it.
    """
    text = str(path)
    if os.name != "nt" or text.startswith("\\\\?\\"):
        return text
    absolute = os.path.abspath(text)
    if absolute.startswith("\\\\"):
        return "\\\\?\\UNC\\" + absolute[2:]
    # Ordinary paths keep their normal representation; only layouts close to
    # MAX_PATH take the extended-length form (the test suite monkeypatches
    # Path.replace on plain paths, and callers expect the original spelling).
    if len(absolute) < 180:
        return text
    return "\\\\?\\" + absolute


class PluginRuntime:
    """Manage plugin sources and expose their components to Atlas registries."""

    def __init__(
        self, plugin_dirs: list[Path], state_path: Path,
        *, bundled_plugin_dirs: list[Path] | None = None,
    ) -> None:
        self._dirs = [Path(d) for d in plugin_dirs]
        # 专家模式装上的插件：每个是一个插件根目录，跟在普通插件后面。
        self.extra_roots: list[Path] = []
        self._state_path = Path(state_path)
        self._state: dict[str, Any] = {}
        self._enabled: dict[str, bool] = {}
        self._loaded: dict[str, dict[str, Any]] = {}
        self._disposers: dict[str, _DisposerStack] = {}
        #: Fiber-phase projection: pending/loading/active/failed/unloading or
        #: absent when the plugin owns no live generation. Read by inventory.
        self._phases: dict[str, str] = {}
        self._diagnostics: dict[str, str] = {}
        #: Last reverse-order release per plugin, so a caller can prove that a
        #: disable/uninstall/reload released capabilities, hooks and MCP rows.
        self._release_reports: dict[str, dict[str, Any]] = {}
        #: The plugin directories whose contents ship with the application and
        #: therefore inherit its trust for hook/MCP side effects. Production
        #: passes ``[PROJECT_ROOT/plugins, data/plugins]``; the first tree is the
        #: distribution's own. Pass ``bundled_plugin_dirs=[]`` to make every
        #: plugin fail-closed (including a single-directory test runtime).
        if bundled_plugin_dirs is not None:
            self._bundled_dirs = [Path(item) for item in bundled_plugin_dirs]
        else:
            self._bundled_dirs = [Path(plugin_dirs[0])] if plugin_dirs else []
        #: Bound dependencies remembered from ``load_all`` so ``reload`` can
        #: re-attach the same hook bus / capability registry without the caller
        #: having to pass them again.
        self._wiring: dict[str, Any] = {}
        self._install_operations: dict[str, dict[str, Any]] = {}
        self._install_tasks: dict[str, asyncio.Task[None]] = {}
        self._install_processes: dict[str, asyncio.subprocess.Process] = {}
        self._install_cancel_events: dict[str, asyncio.Event] = {}
        self._install_done_events: dict[str, asyncio.Event] = {}
        #: request_id -> build name -> native approval request id. The installer
        #: waits on ApprovalService alone; this mapping only lets the legacy
        #: decision surfaces (approve_builds / grant_script_approval) deliver a
        #: pre-authorization into the ask a running install is waiting on.
        self._install_approval_requests: dict[str, dict[str, str]] = {}
        #: Bound by the server lifespan through :meth:`set_approval_service`.
        self._approval_service: Any = None
        #: Isolated fallback used when no process-wide service was injected
        #: (see :meth:`_approval_surface`); never a second wait surface.
        self._isolated_approval_service: Any = None
        self._approval_loop: asyncio.AbstractEventLoop | None = None
        #: How long one install waits for a build decision. ``None`` waits until
        #: a decision or a cancellation arrives. Expiry cancels the install.
        self.install_approval_timeout: float | None = 1800.0
        self._install_transaction_lock = asyncio.Lock()
        self._install_request_args: dict[str, tuple[Any, ...]] = {}
        self._runtime_epoch = uuid.uuid4().hex
        self._install_target_guard = threading.Lock()
        self._install_target_busy: dict[str, tuple[object, int]] = {}
        self._load_state()

    def _load_state(self) -> None:
        self._state = _read_json(self._state_path)
        enabled = self._state.get("enabled")
        self._enabled = enabled if isinstance(enabled, dict) else {}
        self._state["enabled"] = self._enabled
        if not isinstance(self._state.get("workspace_enabled"), dict):
            self._state["workspace_enabled"] = {}
        if not isinstance(self._state.get("marketplaces"), dict):
            self._state["marketplaces"] = {}
        if not isinstance(self._state.get("sources"), dict):
            self._state["sources"] = {}
        if not isinstance(self._state.get("compatibility_exemptions"), dict):
            self._state["compatibility_exemptions"] = {}
        if not isinstance(self._state.get("script_approvals"), dict):
            self._state["script_approvals"] = {}
        if not isinstance(self._state.get("install_requests"), dict):
            self._state["install_requests"] = {}
        if not isinstance(self._state.get(trust.TRUST_RECORD_KEY), dict):
            self._state[trust.TRUST_RECORD_KEY] = {}
        # Older state files recorded a marketplace before the index was
        # validated. They were added by the same explicit user action this
        # version records, so migrate them as legacy-trusted instead of
        # silently refusing installs the user already approved.
        marketplaces = self._state.get("marketplaces")
        if isinstance(marketplaces, dict):
            for record in marketplaces.values():
                if isinstance(record, dict) and "trust" not in record:
                    record["trust"] = "legacy"

    def _save_state(self) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        self._state["enabled"] = self._enabled
        self._state_path.write_text(
            json.dumps(self._state, ensure_ascii=False, indent=2), encoding="utf-8",
        )

    def _compatibility_issue(self, manifest: dict[str, Any]) -> dict[str, Any] | None:
        raw = self._state.get("compatibility_exemptions")
        exemptions = raw if isinstance(raw, dict) else {}
        try:
            return evaluate_plugin_compatibility(manifest, ATLAS_VERSION, exemptions)
        except ValueError:
            return {
                "name": str(manifest.get("name") or ""),
                "version": str(manifest.get("version") or ""),
                "runtime_version": ATLAS_VERSION,
                "peers": {"peerDependencies": "invalid"},
                "exempted": False,
            }

    def _require_compatible_manifest(self, manifest: dict[str, Any]) -> None:
        issue = self._compatibility_issue(manifest)
        if issue and not issue.get("exempted"):
            raise ValueError(f"Atlas peer compatibility check failed: {issue['peers']}")

    @staticmethod
    def _approval_timestamp(value: str) -> datetime:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (TypeError, ValueError) as exc:
            raise ValueError("expires_at must be an ISO-8601 timestamp") from exc
        if parsed.tzinfo is None:
            raise ValueError("expires_at must include a timezone")
        return parsed.astimezone(timezone.utc)

    def grant_script_approval(
        self, package_name: str, *, expires_at: str, request_id: str,
        profile: str | None = None,
    ) -> dict[str, str]:
        """Persist one expiring install-script grant for exactly one operation.

        The grant is keyed by profile: the same package name approved in one
        profile never authorizes another. The operation must still be waiting
        for that exact name, and a name supplied from outside the operation's
        pending list is refused before anything is written.
        """
        if not re.fullmatch(r"(?:@[a-z0-9._-]+/)?[a-z0-9._-]+", package_name):
            raise ValueError("package_name is invalid")
        pending = self._install_operations.get(request_id)
        if pending is None:
            raise ValueError("script approval is stale or not requested by this install")
        operation_profile = profile_slug(str(pending.get("profile") or "default"))
        if profile is not None and profile_slug(profile) != operation_profile:
            raise ValueError("script approval belongs to a different profile")
        if (
            pending.get("status") != "awaiting_approval"
            or package_name not in pending.get("approvalRequired", [])
        ):
            raise ValueError("script approval is stale or not requested by this install")
        expiry = self._approval_timestamp(expires_at)
        record = {"expires_at": expiry.isoformat().replace("+00:00", "Z")}
        key = f"{operation_profile}:{package_name}"
        self._state.setdefault("script_approvals", {})[key] = record | {"profile": operation_profile}
        self._save_state()
        for request_id, operation in self._install_operations.items():
            if (
                operation.get("profile") == operation_profile
                and operation.get("status") == "awaiting_approval"
                and package_name in operation.get("approvalRequired", [])
            ):
                self._install_operations[request_id]["approvalRequired"] = [
                    item for item in operation["approvalRequired"] if item != package_name
                ]
                self._install_operations[request_id]["status"] = (
                    "running" if not self._install_operations[request_id]["approvalRequired"] else "awaiting_approval"
                )
                self._install_operations[request_id]["updatedAt"] = datetime.now(timezone.utc).isoformat()
        # The expiring grant is a pre-authorization; the running install waits
        # on its ApprovalService ask, so forward the decision there.
        self._settle_native_build_approvals(operation_profile, [package_name], decision="allow")
        return {"packageName": package_name, "expiresAt": record["expires_at"],
                "profile": operation_profile}

    def script_approval_status(
        self, package_name: str, *, profile: str | None = None, now: str | None = None,
    ) -> str:
        """Status of the expiring grant for one (profile, package) pair."""
        key = f"{profile_slug(profile)}:{package_name}"
        record = self._state.get("script_approvals", {}).get(key)
        if not isinstance(record, dict) or not isinstance(record.get("expires_at"), str):
            return "not_approved"
        try:
            expiry = self._approval_timestamp(record["expires_at"])
            current = self._approval_timestamp(now) if now else datetime.now(timezone.utc)
        except ValueError:
            return "not_approved"
        return "approved" if expiry > current else "expired"

    def _build_approval_dir(self, profile: str | None = None) -> Path:
        """Per-profile policy directory, beside but outside the install roots."""
        return Path(self._state_path).parent / "build-approval" / profile_slug(profile)

    def build_approval_policy(self, profile: str | None = None):
        """The install-script policy for one profile (read-only until a write)."""
        return read_policy(self._build_approval_dir(profile))

    def pending_builds(self, profile: str | None = None) -> dict[str, Any]:
        """Names in this profile's policy that still await a build decision."""
        slug = profile_slug(profile)
        policy = self.build_approval_policy(slug)
        return {
            "profile": slug,
            "pendingBuilds": policy.pending,
            "approvedBuilds": policy.approved,
        }

    def waiting_build_operations(self, profile: str | None = None) -> list[dict[str, Any]]:
        """Install/upgrade operations in one profile that wait for a build decision."""
        slug = profile_slug(profile)
        waiting: list[dict[str, Any]] = []
        for request_id, operation in self._install_operations.items():
            if str(operation.get("profile") or "default") != slug:
                continue
            if operation.get("status") != "awaiting_approval":
                continue
            pending = list(operation.get("pendingBuilds") or operation.get("approvalRequired") or [])
            waiting.append({
                "requestId": request_id,
                "pluginName": str(operation.get("pluginName") or ""),
                "phase": operation.get("phase"),
                "pendingBuilds": pending,
                "requestedBuilds": list(operation.get("requestedBuilds") or []),
                "approvalRequestId": operation.get("approvalRequestId"),
            })
        return waiting

    def _build_approved(self, profile: str | None, package_name: str) -> bool:
        """Approved through the per-profile policy or the expiring profile grant."""
        if self.script_approval_status(package_name, profile=profile) == "approved":
            return True
        return self.build_approval_policy(profile).is_approved(package_name)

    def request_build_scope(
        self, request_id: str, names: list[str], *, profile: str | None = None,
    ) -> dict[str, Any]:
        """Record which pending builds a caller claims the user asked about.

        This is a display/scope annotation on one running operation, never a
        decision: the policy is not written and ``_build_approved`` is not
        changed. Only the exact names the operation currently reports as
        ``pendingBuilds`` are accepted; anything else is stale.
        """
        slug = profile_slug(profile)
        operation = self._install_operations.get(request_id)
        if operation is None:
            raise StaleBuildApprovalError(list(names))
        if str(operation.get("profile") or "default") != slug:
            raise StaleBuildApprovalError(list(names))
        if operation.get("status") != "awaiting_approval":
            raise StaleBuildApprovalError(list(names))
        pending = list(operation.get("pendingBuilds") or operation.get("approvalRequired") or [])
        stale = [name for name in names if name not in pending]
        if stale:
            raise StaleBuildApprovalError(stale)
        operation["requestedBuilds"] = list(names)
        operation["updatedAt"] = datetime.now(timezone.utc).isoformat()
        return self._install_snapshot(request_id)

    def approve_builds_for_operation(
        self, request_id: str, names: list[str], *, profile: str | None = None,
    ) -> dict[str, Any]:
        """Apply a *user* build decision to exactly one waiting operation.

        The HTTP build-approval route and an ApprovalService decision are the
        only writers of the persistent policy; both identify the operation by
        request id. The profile and every name must match the operation's
        current pending list before any write happens.
        """
        slug = profile_slug(profile)
        operation = self._install_operations.get(request_id)
        if operation is None:
            raise StaleBuildApprovalError(list(names))
        if str(operation.get("profile") or "default") != slug:
            raise StaleBuildApprovalError(list(names))
        if operation.get("status") != "awaiting_approval":
            raise StaleBuildApprovalError(list(names))
        pending = list(operation.get("pendingBuilds") or operation.get("approvalRequired") or [])
        stale = [name for name in names if name not in pending]
        if stale:
            raise StaleBuildApprovalError(stale)
        return self.approve_builds(names, profile=slug)

    def approve_builds(self, names: list[str], *, profile: str | None = None) -> dict[str, Any]:
        """Approve exact pending build names for one profile and wake waiting installs."""
        slug = profile_slug(profile)
        policy = self.build_approval_policy(slug)
        approved = policy.approve_builds(names)
        pending = policy.pending
        for request_id, operation in self._install_operations.items():
            if operation.get("profile") != slug or operation.get("status") != "awaiting_approval":
                continue
            missing = [
                name for name in operation.get("approvalRequired", [])
                if not self._build_approved(slug, name)
            ]
            operation["approvalRequired"] = missing
            operation["pendingBuilds"] = missing
            operation["updatedAt"] = datetime.now(timezone.utc).isoformat()
            if not missing:
                operation["status"] = "running"
                operation["phase"] = "approved_build"
                operation.pop("nextStep", None)
        # The policy write is the pre-authorization; the running install waits on
        # its ApprovalService ask, so the decision has to land there too.
        self._settle_native_build_approvals(slug, list(names), decision="allow")
        return {
            "profile": slug,
            "approvedBuilds": approved,
            "pendingBuilds": pending,
        }

    def set_approval_service(self, service: ApprovalService | Any | None) -> None:
        """Bind the process-wide approval seam used for install-time decisions.

        Called once from the server lifespan with ``AppServices.approval_service``.
        Passing ``None`` unbinds it again (tests, hot reload); the runtime then
        degrades as described in :meth:`_approval_surface`.
        """
        self._approval_service = service
        if service is not None:
            self._isolated_approval_service = None

    @property
    def approval_service(self) -> ApprovalService | Any | None:
        """The injected service, or ``None`` before the lifespan binds one."""
        return self._approval_service

    def _approval_surface(self) -> tuple[ApprovalService | Any, str]:
        """Return the service that settles build asks and how it was obtained.

        An injected service is authoritative. Without one the runtime degrades
        to an isolated :class:`ApprovalService` so a waiting install still has
        exactly one decision source (never a second, private wait loop). The
        operation records ``approvalService: degraded`` so the caller can see
        the missing wiring; ``ATLAS_REQUIRE_APPROVAL_SERVICE=1`` turns that
        degradation into an explicit refusal instead.
        """
        if self._approval_service is not None:
            return self._approval_service, "injected"
        if os.environ.get("ATLAS_REQUIRE_APPROVAL_SERVICE", "").strip().lower() in {
            "1", "true", "yes", "on",
        }:
            raise RuntimeError("approval_service_unavailable")
        if self._isolated_approval_service is None:
            self._isolated_approval_service = ApprovalService()
            log.warning(
                "plugin_install_approval_service_unbound",
                remedy="call PluginRuntime.set_approval_service() from the server lifespan",
            )
        return self._isolated_approval_service, "degraded"

    @staticmethod
    def _install_approval_session(profile: str) -> str:
        """Approval session shared by every install in one profile.

        ``allow-session`` therefore authorizes later build scripts of the same
        profile for this process, and matches the profile scope of the policy
        file. Install operations are serialized, so cancelling one never
        withdraws another install's ask.
        """
        return f"plugin-install:{profile}"

    @staticmethod
    def _build_approval_call_id(profile: str, name: str) -> str:
        """Call id shared with the build mirror in ``/api/approvals``.

        The approval router reuses a pending ask that already carries this id,
        so one build decision never produces two competing approval cards.
        """
        token = base64.urlsafe_b64encode(name.encode("utf-8")).decode("ascii").rstrip("=")
        return f"build:{profile}:{token}"

    def _publish_build_approval(
        self, request_id: str, operation: dict[str, Any], name: str,
        request: ApprovalRequest,
    ) -> None:
        """Record the issued request id before the install starts waiting."""
        self._install_approval_requests.setdefault(request_id, {})[name] = str(request.id)
        ids = operation.setdefault("approvalRequestIds", {})
        ids[name] = str(request.id)
        operation["approvalRequestId"] = str(request.id)
        operation["approvalRisk"] = request.risk.value
        operation["updatedAt"] = datetime.now(timezone.utc).isoformat()
        # A pre-authorization that landed between the pre-check and this
        # registration must still settle the ask; otherwise it would wait out
        # the timeout for a decision that already exists.
        profile = str(request.arguments.get("profile") or "")
        if profile and self._build_approved(profile, name):
            service = self._approval_service or self._isolated_approval_service
            if service is not None:
                self._decide_approval_later(service, str(request.id), "allow")

    def _settle_native_build_approvals(
        self, profile: str, names: list[str], *, decision: str,
    ) -> None:
        """Deliver a pre-authorization decision to the native ask it satisfies.

        ``approve_builds`` and ``grant_script_approval`` stay decision producers
        for the existing HTTP surfaces; the installer itself never waits on
        them, so their approval is forwarded to the ApprovalService request.
        """
        service = self._approval_service or self._isolated_approval_service
        if service is None:
            return
        approved = set(names)
        for request_id, asks in tuple(self._install_approval_requests.items()):
            operation = self._install_operations.get(request_id) or {}
            if operation.get("profile") != profile:
                continue
            for name, approval_request_id in tuple(asks.items()):
                if name not in approved or not self._build_approved(profile, name):
                    continue
                self._decide_approval_later(service, approval_request_id, decision)

    def _decide_approval_later(
        self, service: Any, approval_request_id: str, decision: str,
    ) -> None:
        """Schedule an idempotent decision on the runtime's event loop."""
        loop = self._approval_loop
        if loop is None or loop.is_closed():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return  # no install can be waiting without a loop

        async def settle() -> None:
            try:
                await service.decide(
                    approval_request_id, decision, actor="user", source="plugin_runtime",
                )
            except (OSError, ValueError, TypeError, LookupError, AttributeError, RuntimeError, AssertionError):  # noqa: BLE001 - a stale ask is reported by the install
                return

        def schedule() -> None:
            loop.create_task(settle())

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            schedule()
        else:
            loop.call_soon_threadsafe(schedule)

    async def _request_build_approval(
        self, request_id: str, operation: dict[str, Any], names: list[str], profile: str,
        *, source: str, build_scripts: list[str], phase: str,
    ) -> None:
        """Wait for one native approval ask per build name still undecided.

        A name already approved by the profile policy (or the legacy expiring
        grant) is a pre-authorization and skips the ask. Everything else waits
        on :meth:`ApprovalService.request`; timeout, session cancellation and a
        rejection all cancel the install through the same path.
        """
        service, mode = self._approval_surface()
        operation["approvalService"] = mode
        session = self._install_approval_session(profile)
        self._install_approval_requests.setdefault(request_id, {})
        for name in names:
            if self._build_approved(profile, name):
                self._install_approval_requests[request_id].pop(name, None)
                continue
            missing = [item for item in names if not self._build_approved(profile, item)]
            operation.update(
                status="awaiting_approval", phase=phase,
                approvalRequired=missing, pendingBuilds=missing,
                updatedAt=datetime.now(timezone.utc).isoformat(),
            )
            outcome = await service.request(
                tool_name="plugin_install",
                session_id=session,
                call_id=self._build_approval_call_id(profile, name),
                reason=f"插件安装需要在 {profile} 配置中运行构建脚本：{name}",
                timeout=self.install_approval_timeout,
                on_pending=functools.partial(self._publish_build_approval, request_id, operation, name),
                operation="plugin_install",
                risk="high",
                arguments={
                    "plugin": str(operation.get("pluginName") or ""),
                    "buildScripts": list(build_scripts),
                    "source": source,
                    "build": name,
                    "profile": profile,
                },
            )
            if outcome is ApprovalOutcome.ALLOWED_ONCE:
                continue
            if outcome is ApprovalOutcome.REJECTED:
                operation["approvalOutcome"] = "rejected"
                self._install_approval_requests[request_id].pop(name, None)
                raise RuntimeError("build_approval_denied")
            operation["approvalOutcome"] = "cancelled"
            self._install_approval_requests[request_id].pop(name, None)
            await self._withdraw_install_for_approval(request_id)
            raise asyncio.CancelledError
        operation.update(approvalRequired=[], pendingBuilds=[])
        operation.pop("nextStep", None)
        operation["updatedAt"] = datetime.now(timezone.utc).isoformat()

    async def _withdraw_install_for_approval(self, request_id: str) -> None:
        """Stop the install whose ask was cancelled or timed out."""
        operation = self._install_operations.get(request_id)
        if operation is not None and operation.get("status") not in {
            "completed", "failed", "cancelled", "too_late",
        }:
            operation["status"] = "cancelling"
            operation["updatedAt"] = datetime.now(timezone.utc).isoformat()
        event = self._install_cancel_events.get(request_id)
        if event is not None:
            event.set()
        process = self._install_processes.get(request_id)
        if process is not None and process.returncode is None:
            try:
                await self._terminate_install_process_tree(process)
            except (asyncio.TimeoutError, ProcessLookupError):
                pass

    async def _clear_install_approval_state(self, request_id: str) -> None:
        """Withdraw a leftover ask and forget the mapping after an install ends."""
        asks = self._install_approval_requests.pop(request_id, {})
        if not asks:
            return
        service = self._approval_service or self._isolated_approval_service
        if service is None:
            return
        operation = self._install_operations.get(request_id) or {}
        profile = str(operation.get("profile") or "default")
        try:
            await service.cancel_session(self._install_approval_session(profile))
        except asyncio.CancelledError:
            # The install task is unwinding from a cancellation; the ask was
            # already settled by cancel_install_operation, so cleanup is done.
            return
        except (OSError, ValueError, TypeError, LookupError, AttributeError, RuntimeError):  # noqa: BLE001 - cleanup must not fail the install result
            return

    @staticmethod
    def _validate_install_spec(source: str, source_type: str) -> None:
        """Refuse malformed remote specs and credentials before any fetch starts."""
        if source_type not in {"git", "npm"}:
            return
        value = source.strip()
        if source_type == "npm":
            value = value.removeprefix("npm:")
        if carries_credential(value):
            raise InvalidInstallSpecError(
                value, "credentials in an install spec are not allowed",
            )
        parsed = parse_install_spec(value)
        if parsed.kind in {"git", "tarball"} and carries_credential(parsed.spec):
            raise InvalidInstallSpecError(
                parsed.spec, "credentials in an install spec are not allowed",
            )

    async def start_install_operation(
        self, source: str, *, ref: str | None = None, registry: str | None = None,
        fallback_registries: list[str] | None = None, request_id: str | None = None,
        on_complete: Any = None, source_type: str | None = None, marketplace: str | None = None,
        plugin_name: str | None = None, approval_profile: str | None = None,
    ) -> dict[str, Any]:
        source = str(source)
        source_type = source_type or self._infer_install_source_type(source)
        self._validate_install_spec(source, source_type)
        try:
            plan, attempt_urls = build_install_plan(
                source, registry=registry, fallback_registries=fallback_registries,
            )
        except ValueError as exc:
            # The raw URL may carry registry credentials; never echo it back.
            raise ValueError("registry configuration is invalid") from exc
        approval_profile = profile_slug(approval_profile)
        request_id = request_id or uuid.uuid4().hex
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", request_id):
            raise ValueError("requestId is invalid")
        args = (source, ref, registry, source_type, marketplace, plugin_name, approval_profile)
        fallbacks = tuple(
            item.strip() for item in fallback_registries
            if isinstance(item, str) and item.strip()
        ) if isinstance(fallback_registries, (list, tuple)) else ()
        if fallbacks:
            # Requests without fallbacks keep the digest earlier runtimes
            # recorded for the same requestId.
            args = (*args, fallbacks)
        previous = self._install_request_args.get(request_id)
        if previous is not None:
            if previous != args:
                raise ValueError("requestId already belongs to a different install request")
            return self._install_snapshot(request_id)
        request_records = self._state.setdefault("install_requests", {})
        previous_record = request_records.get(request_id)
        request_digest = hashlib.sha256(json.dumps(args, ensure_ascii=True).encode("utf-8")).hexdigest()
        if isinstance(previous_record, dict):
            if previous_record.get("digest") != request_digest:
                raise ValueError("requestId already belongs to a different install request")
            raise ValueError("requestId belongs to an earlier runtime; install status is unknown")
        request_records[request_id] = {"digest": request_digest, "epoch": self._runtime_epoch}
        while len(request_records) > 256:
            request_records.pop(next(iter(request_records)))
        self._save_state()
        loop = asyncio.get_running_loop()
        self._install_operations[request_id] = {
            "requestId": request_id, "source": source, "status": "queued",
            "createdAt": datetime.now(timezone.utc).isoformat(), "updatedAt": datetime.now(timezone.utc).isoformat(),
            "approvalRequired": [], "profile": approval_profile,
            "registryPlan": plan.to_dict(),
        }
        self._install_cancel_events[request_id] = asyncio.Event()
        self._install_done_events[request_id] = asyncio.Event()
        self._install_approval_requests[request_id] = {}
        self._approval_loop = loop
        self._install_request_args[request_id] = args
        task = loop.create_task(self._run_install_operation(
            request_id, source, ref, registry, on_complete, source_type, marketplace, plugin_name,
            approval_profile, plan, attempt_urls,
        ))
        self._install_tasks[request_id] = task
        return self._install_snapshot(request_id)

    def _install_snapshot(self, request_id: str) -> dict[str, Any]:
        operation = self._install_operations.get(request_id)
        if operation is None:
            return {"requestId": request_id, "status": "unknown"}
        return {key: value for key, value in operation.items() if key != "source"}

    def _claim_install_target(self, name: str, *, owner: object | None = None) -> object:
        owner = owner or object()
        with self._install_target_guard:
            current = self._install_target_busy.get(name)
            if current is not None and current[0] is not owner:
                raise ValueError(f"plugin mutation already in progress: {name}")
            self._install_target_busy[name] = (owner, current[1] + 1 if current else 1)
        return owner

    def _release_install_target(self, name: str, *, owner: object | None = None) -> None:
        with self._install_target_guard:
            current = self._install_target_busy.get(name)
            if current is None or (owner is not None and current[0] is not owner):
                return
            if current[1] > 1:
                self._install_target_busy[name] = (current[0], current[1] - 1)
            else:
                self._install_target_busy.pop(name, None)

    @contextmanager
    def _plugin_mutation(self, name: str):
        owner = _PLUGIN_MUTATION_OWNER.get()
        context_token = None
        if owner is None:
            owner = object()
            context_token = _PLUGIN_MUTATION_OWNER.set(owner)
        claimed = False
        try:
            self._claim_install_target(name, owner=owner)
            claimed = True
            yield
        finally:
            if claimed:
                self._release_install_target(name, owner=owner)
            if context_token is not None:
                _PLUGIN_MUTATION_OWNER.reset(context_token)

    def _ensure_install_target_idle(self, name: str) -> None:
        with self._install_target_guard:
            if name in self._install_target_busy:
                raise ValueError(f"plugin mutation already in progress: {name}")

    async def wait_install_operation(self, request_id: str, *, wait_seconds: float = 0) -> dict[str, Any]:
        if request_id not in self._install_operations:
            previous = self._state.get("install_requests", {}).get(request_id)
            response = {"requestId": request_id, "status": "unknown"}
            if isinstance(previous, dict):
                response["previousRuntime"] = True
            return response
        if wait_seconds > 0:
            try:
                await asyncio.wait_for(self._install_done_events[request_id].wait(), timeout=min(wait_seconds, 30))
            except asyncio.TimeoutError:
                pass
        return self._install_snapshot(request_id)

    async def cancel_install_operation(self, request_id: str) -> dict[str, Any]:
        operation = self._install_operations.get(request_id)
        if operation is None:
            return {"requestId": request_id, "status": "unknown"}
        if operation["status"] in {"completed", "failed", "cancelled", "too_late"} or operation.get("phase") in {"committing", "legacy_install"}:
            return {"requestId": request_id, "status": "too_late"}
        operation["status"] = "cancelling"
        operation["updatedAt"] = datetime.now(timezone.utc).isoformat()
        # Withdraw the native ask first: the waiting install task wakes on it,
        # then sees this cancel event and tears its process tree down. Either
        # wake-up alone is enough, which is what keeps the task from hanging.
        service = self._approval_service or self._isolated_approval_service
        if service is not None:
            try:
                await service.cancel_session(
                    self._install_approval_session(str(operation.get("profile") or "default")),
                )
            except (OSError, ValueError, TypeError, LookupError, AttributeError, RuntimeError):  # noqa: BLE001 - cancellation must still proceed
                pass
        self._install_cancel_events[request_id].set()
        try:
            await asyncio.wait_for(self._install_done_events[request_id].wait(), timeout=30)
        except asyncio.TimeoutError:
            pass
        status = self._install_operations[request_id]["status"]
        return {"requestId": request_id, "status": status if status == "cancelled" else "cancelling"}

    async def close_install_operations(self) -> None:
        """Stop cancellable package-manager jobs and drain legacy installs before shutdown."""
        active = [request_id for request_id, task in self._install_tasks.items() if not task.done()]
        await asyncio.gather(
            *(self.cancel_install_operation(request_id) for request_id in active),
            return_exceptions=True,
        )
        tasks = [self._install_tasks[request_id] for request_id in active if request_id in self._install_tasks]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._install_tasks.clear()
        self._install_processes.clear()

    async def _run_package_manager(
        self, request_id: str, cwd: Path, registry: str | None, args: list[str],
    ) -> tuple[int, str]:
        node = shutil.which("node")
        pnpm_entry = self._pnpm_entry()
        if not node or pnpm_entry is None or not pnpm_entry.is_file():
            raise FileNotFoundError("Node.js and pnpm are required for plugin dependency installation")
        support = cwd.parent
        isolated_userconfig = support / "atlas-pnpm-user.npmrc"
        isolated_userconfig.write_text("", encoding="utf-8")
        # pnpm 11.25/12 accept the --config.<name>= form for every global while
        # bare --store-dir/--state-dir are release-specific; keep all globals
        # before the subcommand so either bundled runtime parses them.
        command = [
            node, str(pnpm_entry),
            "--config.ignore-pnpmfile=true",
            f"--config.store-dir={support / '.pnpm-store'}",
            f"--config.state-dir={support / '.pnpm-state'}",
        ]
        if registry:
            command.append(f"--registry={registry}")
        command.extend(args)
        isolated_env = {
            "PATH": os.environ.get("PATH", ""),
            "CI": "1",
            "NPM_CONFIG_USERCONFIG": str(isolated_userconfig),
            "APPDATA": str(support / ".appdata"),
            "LOCALAPPDATA": str(support / ".local-appdata"),
            "USERPROFILE": str(support / ".home"),
            "HOME": str(support / ".home"),
            "TEMP": str(support / ".tmp"),
            "TMP": str(support / ".tmp"),
        }
        for key in ("SystemRoot", "WINDIR", "ComSpec"):
            if os.environ.get(key):
                isolated_env[key] = os.environ[key]
        return await self._run_managed_command(request_id, cwd, command, isolated_env)

    async def _run_managed_command(
        self, request_id: str, cwd: Path, command: list[str], env: dict[str, str], *, timeout: float | None = None,
    ) -> tuple[int, str]:
        with tempfile.TemporaryFile(prefix="atlas-pnpm-") as output_file:
            process = await asyncio.create_subprocess_exec(
                *command, cwd=str(cwd), stdout=output_file,
                stderr=subprocess.STDOUT, env=env,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            )
            self._install_processes[request_id] = process
            exit_task = asyncio.create_task(process.wait())
            cancel_task = asyncio.create_task(self._install_cancel_events[request_id].wait())
            loop = asyncio.get_running_loop()
            deadline = loop.time() + float(timeout or getattr(self, "_package_manager_timeout", 600))
            try:
                while not exit_task.done():
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        raise RuntimeError("package_manager_timeout")
                    done, _ = await asyncio.wait(
                        {exit_task, cancel_task}, timeout=min(0.25, remaining),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if cancel_task in done and self._install_cancel_events[request_id].is_set():
                        await self._terminate_install_process_tree(process, deadline=deadline)
                        await asyncio.wait_for(exit_task, timeout=max(0.01, deadline - loop.time()))
                        output_file.flush()
                        output_file.seek(0, os.SEEK_END)
                        size = output_file.tell()
                        output_file.seek(max(0, size - 4000))
                        return -1, output_file.read(4000).decode("utf-8", errors="replace")
                    output_file.flush()
                    if os.fstat(output_file.fileno()).st_size > 8_000_000:
                        raise RuntimeError("package_manager_output_limit")
                await exit_task
                output_file.flush()
                output_file.seek(0, os.SEEK_END)
                size = output_file.tell()
                output_file.seek(max(0, size - 4000))
                output = output_file.read(4000).decode("utf-8", errors="replace")
                return int(process.returncode or 0), output
            except asyncio.CancelledError:
                if process.returncode is None:
                    try:
                        await self._terminate_install_process_tree(process, deadline=deadline)
                    except asyncio.TimeoutError:
                        process.kill()
                if not exit_task.done():
                    exit_task.cancel()
                await asyncio.gather(exit_task, return_exceptions=True)
                raise
            except Exception:
                if process.returncode is None:
                    try:
                        await self._terminate_install_process_tree(process, deadline=deadline)
                    except asyncio.TimeoutError:
                        process.kill()
                if not exit_task.done():
                    exit_task.cancel()
                await asyncio.gather(exit_task, return_exceptions=True)
                raise
            finally:
                cancel_task.cancel()
                self._install_processes.pop(request_id, None)

    @staticmethod
    def _pnpm_entry() -> Path | None:
        configured = os.environ.get("ATLAS_PNPM_ENTRY")
        if configured:
            return Path(configured)
        appdata = os.environ.get("APPDATA")
        candidates: list[Path] = []
        if appdata:
            bin_dir = Path(appdata) / "npm" / "node_modules" / "pnpm" / "bin"
            # pnpm 12 ships a native launcher (mjs); pnpm 10 ships the JS bundle.
            candidates.extend((bin_dir / "pnpm.mjs", bin_dir / "pnpm.cjs"))
        shim = shutil.which("pnpm")
        if shim:
            package_dir = Path(shim).resolve().parent / "node_modules" / "pnpm" / "bin"
            candidates.extend((package_dir / "pnpm.mjs", package_dir / "pnpm.cjs"))
        return next((candidate for candidate in candidates if candidate.is_file()), None)

    @staticmethod
    def _infer_install_source_type(source: str) -> str:
        value = source.strip()
        if Path(value).expanduser().exists() or value.startswith((".\\", "./", "../")):
            return "local"
        if value.startswith("npm:") or re.fullmatch(r"@[a-z0-9._-]+/[a-z0-9._-]+(?:@[^\s]+)?", value, re.IGNORECASE):
            return "npm"
        if value.startswith(("https://", "http://", "ssh://", "git+https://", "git+ssh://", "git@")):
            return "git"
        if "/" in value and ":" not in value:
            return "git"
        if re.fullmatch(r"[a-z0-9._-]+(?:@[^\s]+)?", value, re.IGNORECASE):
            return "npm"
        return "local"

    @staticmethod
    def _normalize_git_source(source: str) -> str:
        value = source.strip()
        if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value):
            return PluginRuntime._github_url(value)
        if value.startswith(("git+https://", "git+ssh://")):
            return value[4:]
        return value

    @staticmethod
    def _npm_package_name(spec: str) -> str:
        value = spec.removeprefix("npm:")
        if value.startswith("@"):
            scope, separator, rest = value.partition("/")
            if not separator:
                raise ValueError("invalid scoped npm package spec")
            name = rest.split("@", 1)[0]
            return f"{scope}/{name}"
        return value.split("@", 1)[0]

    @staticmethod
    def _npm_entry() -> Path | None:
        configured = os.environ.get("ATLAS_NPM_ENTRY")
        if configured:
            return Path(configured)
        appdata = os.environ.get("APPDATA")
        node = shutil.which("node")
        candidates = [
            Path(appdata) / "npm" / "node_modules" / "npm" / "bin" / "npm-cli.js" if appdata else None,
            Path(node).parent / "node_modules" / "npm" / "bin" / "npm-cli.js" if node else None,
        ]
        return next((path for path in candidates if path is not None and path.is_file()), None)

    async def _run_npm_pack(
        self, request_id: str, spec: str, cwd: Path, registry: str | None,
    ) -> tuple[int, str]:
        node = shutil.which("node")
        npm_entry = self._npm_entry()
        if not node or npm_entry is None:
            raise FileNotFoundError("Node.js and npm are required to fetch an npm plugin package")
        support = cwd
        userconfig = support / "atlas-npm-user.npmrc"
        userconfig.write_text("", encoding="utf-8")
        command = [node, str(npm_entry), "pack", spec.removeprefix("npm:"), "--ignore-scripts",
                   "--pack-destination", str(cwd), "--cache", str(support / ".npm-cache")]
        if registry:
            command.append(f"--registry={registry}")
        env = {
            "PATH": os.environ.get("PATH", ""), "CI": "1",
            "NPM_CONFIG_USERCONFIG": str(userconfig),
            "NPM_CONFIG_CACHE": str(support / ".npm-cache"),
            "APPDATA": str(support / ".appdata"), "LOCALAPPDATA": str(support / ".local-appdata"),
            "USERPROFILE": str(support / ".home"), "HOME": str(support / ".home"),
            "TEMP": str(support / ".tmp"), "TMP": str(support / ".tmp"),
        }
        for key in ("SystemRoot", "WINDIR", "ComSpec"):
            if os.environ.get(key):
                env[key] = os.environ[key]
        return await self._run_managed_command(request_id, cwd, command, env, timeout=180)

    async def _run_git_clone_operation(
        self, request_id: str, url: str, target: Path, *, ref: str | None = None,
    ) -> tuple[int, str]:
        self._validate_install_spec(str(url), "git")
        git = shutil.which("git")
        if not git:
            raise FileNotFoundError("Git is required for this plugin source")
        target.parent.mkdir(parents=True, exist_ok=True)
        command = [git, "clone", "--depth", "1"]
        if ref:
            command.extend(["--branch", ref])
        command.extend([url, str(target)])
        env = {"PATH": os.environ.get("PATH", ""), "GIT_TERMINAL_PROMPT": "0"}
        for key in ("SystemRoot", "WINDIR", "ComSpec", "USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA"):
            if os.environ.get(key):
                env[key] = os.environ[key]
        return await self._run_managed_command(request_id, target.parent, command, env, timeout=180)

    @staticmethod
    def _extract_npm_package(archive: Path, destination: Path) -> Path:
        import tarfile

        destination.mkdir(parents=True, exist_ok=True)
        root = destination.resolve()
        with tarfile.open(archive, "r:gz") as bundle:
            members = bundle.getmembers()
            for member in members:
                parts = Path(member.name).parts
                if Path(member.name).is_absolute() or ".." in parts or member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
                    raise ValueError("npm package archive contains an unsafe entry")
            bundle.extractall(destination, members=members)
        package_root = destination / "package"
        if not package_root.resolve().is_relative_to(root) or not package_root.is_dir():
            raise ValueError("npm package archive has no package root")
        return package_root

    @staticmethod
    async def _terminate_install_process_tree(
        process: asyncio.subprocess.Process, *, deadline: float | None = None,
    ) -> None:
        loop = asyncio.get_running_loop()

        def remaining() -> float:
            if deadline is None:
                return 3.0
            value = deadline - loop.time()
            if value <= 0:
                raise asyncio.TimeoutError
            return value

        if process.returncode is not None:
            return
        if os.name == "nt" and process.pid:
            killer = await asyncio.wait_for(
                asyncio.create_subprocess_exec(
                    "taskkill.exe", "/PID", str(process.pid), "/T", "/F",
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                ),
                timeout=remaining(),
            )
            await asyncio.wait_for(killer.wait(), timeout=remaining())
        else:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(process.wait(), timeout=remaining())
        except asyncio.TimeoutError:
            process.kill()
            await asyncio.wait_for(process.wait(), timeout=remaining())

    @staticmethod
    def _blocked_build_packages(output: str) -> list[str]:
        return sorted(blocked_build_names(output))

    async def _run_install_operation(
        self, request_id: str, source: str, ref: str | None, registry: str | None, on_complete: Any,
        source_type: str, marketplace: str | None, requested_plugin_name: str | None,
        approval_profile: str, plan: RegistryPlan, attempt_urls: tuple[str | None, ...],
    ) -> None:
        async with self._install_transaction_lock:
            await self._run_install_operation_locked(
                request_id, source, ref, registry, on_complete, source_type, marketplace, requested_plugin_name,
                approval_profile, plan, attempt_urls,
            )

    async def _run_install_operation_locked(
        self, request_id: str, source: str, ref: str | None, registry: str | None, on_complete: Any,
        source_type: str, marketplace: str | None, requested_plugin_name: str | None,
        approval_profile: str, plan: RegistryPlan, attempt_urls: tuple[str | None, ...],
    ) -> None:
        operation = self._install_operations[request_id]
        cancel_event = self._install_cancel_events[request_id]
        stage: Path | None = None
        prepared: Path | None = None
        transaction_dir: Path | None = None
        target: Path | None = None
        backup: Path | None = None
        plugin_name = ""
        prior_source: Any = None
        had_prior_source = False
        prior_enabled: Any = None
        had_prior_enabled = False
        committed = False
        claimed_target = False
        source_workspace: Path | None = None
        source_record: dict[str, Any] = {}
        source_checkout_target: Path | None = None
        source_checkout_prepared: Path | None = None
        source_checkout_backup: Path | None = None
        source_checkout_committed = False
        target_owner: object | None = None
        terminal_status = "failed"
        terminal_error: str | None = None
        terminal_phase = "failed"
        prior_loaded_generation: Any = None
        try:
            operation.update(status="running", phase="prepare", updatedAt=datetime.now(timezone.utc).isoformat())
            if cancel_event.is_set():
                raise asyncio.CancelledError
            source_path = Path(source).expanduser()
            source_root: Path | None = None
            if source_type == "marketplace":
                if not marketplace or not requested_plugin_name:
                    raise ValueError("marketplace and plugin are required")
                record = self._state.get("marketplaces", {}).get(marketplace)
                if not isinstance(record, dict):
                    raise KeyError(marketplace)
                entry = next((item for item in self.list_marketplace_plugins(marketplace)
                              if item.get("name") == requested_plugin_name), None)
                if entry is None:
                    raise KeyError(requested_plugin_name)
                local, url, market_ref, subdir = self._resolve_plugin_source(record, entry)
                ref = ref or market_ref
                source_record = {"source": "marketplace", "marketplace": marketplace,
                                 "plugin_source": entry.get("source"), "entry": entry,
                                 "plugin_name": requested_plugin_name}
                if local is not None:
                    source_root = self._plugin_root(local)
                elif url:
                    source_workspace = Path(tempfile.mkdtemp(prefix="ag-"))
                    checkout = source_workspace / "r"
                    operation.update(status="running", phase="source_fetch")
                    code, _ = await self._run_git_clone_operation(request_id, url, checkout, ref=ref)
                    if cancel_event.is_set():
                        raise asyncio.CancelledError
                    if code != 0:
                        raise RuntimeError("source_fetch_failed")
                    source_root = self._plugin_root(checkout / subdir if subdir else checkout)
                    source_record.update({"subdir": subdir, "ref": ref})
                    source_checkout_target = self._installed_base() / ".sources" / requested_plugin_name
                else:
                    raise ValueError("unsupported marketplace plugin source")
                plugin_name = _plugin_name(requested_plugin_name)
            elif source_type == "git":
                url = self._normalize_git_source(source)
                source_workspace = Path(tempfile.mkdtemp(prefix="ag-"))
                checkout = source_workspace / "r"
                operation.update(status="running", phase="source_fetch")
                code, _ = await self._run_git_clone_operation(request_id, url, checkout, ref=ref)
                if cancel_event.is_set():
                    raise asyncio.CancelledError
                if code != 0:
                    raise RuntimeError("source_fetch_failed")
                source_root = self._plugin_root(checkout)
                plugin_name = _plugin_name(Path(url.rstrip("/")).name.removesuffix(".git"))
                source_record = {"source": "git", "url": url, "ref": ref, "plugin_name": plugin_name}
                source_checkout_target = self._installed_base() / ".sources" / plugin_name
            elif source_type == "npm":
                spec = source.removeprefix("npm:")
                source_workspace = Path(tempfile.mkdtemp(prefix="an-"))
                operation.update(status="running", phase="source_fetch")

                async def _pack_attempt(attempt_registry: str | None) -> tuple[int, str]:
                    # A failed registry must not leave an archive the next
                    # registry's result would be confused with.
                    for stale in source_workspace.glob("*.tgz"):
                        stale.unlink(missing_ok=True)
                    return await self._run_npm_pack(
                        request_id, spec, source_workspace, attempt_registry,
                    )

                outcome = await run_registry_attempts(
                    plan, _pack_attempt, spec=source, attempt_urls=attempt_urls,
                    classify=classify_registry_failure, cancelled=cancel_event.is_set,
                    on_attempt=lambda record: operation.update(
                        registryAttempts=[*operation.get("registryAttempts", ()), record],
                    ),
                    sensitive_paths=(source_workspace, Path.home(), tempfile.gettempdir()),
                    max_output_chars=1500,
                )
                operation["registryOutcome"] = outcome.to_dict()
                if cancel_event.is_set():
                    raise asyncio.CancelledError
                if not outcome.ok:
                    operation["failureAttribution"] = outcome.attribution
                    operation["failureKind"] = outcome.failure_kind
                    operation["failureSummary"] = outcome.failure_summary
                    raise RuntimeError("source_fetch_failed")
                archives = sorted(source_workspace.glob("*.tgz"))
                if len(archives) != 1:
                    raise ValueError("npm source did not resolve to exactly one package")
                source_root = self._extract_npm_package(archives[0], source_workspace / "unpacked")
                source_record = {"source": "npm", "spec": spec}
            else:
                if self._marketplace_root(source_path):
                    raise ValueError("register a marketplace before installing one of its plugins")
                source_root = self._plugin_root(source_path)
                if source_root is None:
                    raise ValueError("plugin manifest/components not found in local source")
                manifest = self._effective_manifest_for_root(source_root)
                plugin_name = str(manifest.get("name") or source_root.name)
                source_record = {"source": "local", "path": str(source_root.resolve()), "plugin_name": plugin_name}

            if source_root is None:
                raise ValueError("plugin manifest/components not found in source")
            _, base_manifest = _manifest(source_root)
            manifest = self._effective_manifest(source_root, base_manifest, source_record)
            self._require_compatible_manifest(manifest)
            validation = await asyncio.to_thread(self.validate, source_root, source_record=source_record)
            if not validation.get("valid"):
                raise ValueError("plugin manifest validation failed")
            plugin_name = _plugin_name(str(source_record.get("plugin_name") or manifest.get("name") or plugin_name))
            source_record["plugin_name"] = plugin_name
            target_owner = object()
            self._claim_install_target(plugin_name, owner=target_owner)
            claimed_target = True
            base = self._installed_base()
            transaction_root = base / ".transactions"
            transaction_id = uuid.uuid4().hex[:16]
            transaction_dir = transaction_root / transaction_id
            stage = Path(tempfile.mkdtemp(prefix="ap-")) / "p"
            prepared = base / f".prepared-{transaction_id}"
            target_dir = source_root.name if source_type == "local" else (requested_plugin_name if source_type == "marketplace" else plugin_name)
            target = base / target_dir
            backup = transaction_root / transaction_id / "previous"
            self._copy_tree(source_root, stage, ignore=shutil.ignore_patterns(".git"))
            package_file = stage / "package.json"
            package = _read_json(package_file) if package_file.is_file() else {}
            policy = self.build_approval_policy(approval_profile)
            scripts = package.get("scripts") if isinstance(package.get("scripts"), dict) else {}
            lifecycle = {
                name: command for name, command in scripts.items()
                if name in LIFECYCLE_SCRIPTS and isinstance(command, str) and command.strip()
            }
            package_build_name = str(package.get("name") or plugin_name)
            operation["pluginName"] = plugin_name
            lifecycle_approved = False
            if package_file.is_file() and lifecycle:
                if not self._build_approved(approval_profile, package_build_name):
                    record_pending_builds(policy.profile_dir, names=[package_build_name])
                    approval = with_next_step({
                        "status": "awaiting_approval", "profile": approval_profile,
                        "pendingBuilds": [package_build_name],
                        "buildScripts": sorted(lifecycle),
                    })
                    operation.update(
                        status="awaiting_approval", phase="build_approval",
                        approvalRequired=[package_build_name],
                        pendingBuilds=[package_build_name],
                        buildScripts=sorted(lifecycle),
                        nextStep=approval.get("nextStep"),
                        updatedAt=datetime.now(timezone.utc).isoformat(),
                    )
                    await self._request_build_approval(
                        request_id, operation, [package_build_name], approval_profile,
                        source=source, build_scripts=sorted(lifecycle), phase="build_approval",
                    )
                lifecycle_approved = True
                operation.update(
                    status="running", phase="approved_build",
                    approvalRequired=[], pendingBuilds=[],
                    updatedAt=datetime.now(timezone.utc).isoformat(),
                )
            has_dependencies = package_file.is_file() and any(
                package.get(field) for field in ("dependencies", "optionalDependencies", "devDependencies")
            )
            if package_file.is_file() and (has_dependencies or lifecycle_approved):
                import yaml

                operation.update(status="running", phase="dependencies", approvalRequired=[])
                original_package = package_file.read_bytes()
                workspace_file = stage / "pnpm-workspace.yaml"
                original_workspace = workspace_file.read_bytes() if workspace_file.is_file() else None
                workspace_value = yaml.safe_load(original_workspace) if original_workspace else {}
                safe_workspace = dict(workspace_value) if isinstance(workspace_value, dict) else {}
                for field in (
                    "pnpmfile", "allowBuilds", "onlyBuiltDependencies", "ignoredBuiltDependencies",
                    "dangerouslyAllowAllBuilds",
                ):
                    safe_workspace.pop(field, None)
                safe_workspace["dangerouslyAllowAllBuilds"] = False
                nested_pnpm = safe_workspace.get("pnpm")
                if isinstance(nested_pnpm, dict):
                    nested_pnpm = dict(nested_pnpm)
                    for field in (
                        "configDependencies", "onlyBuiltDependencies", "ignoredBuiltDependencies",
                        "neverBuiltDependencies", "allowBuilds", "dangerouslyAllowAllBuilds",
                    ):
                        nested_pnpm.pop(field, None)
                    nested_pnpm["dangerouslyAllowAllBuilds"] = False
                    safe_workspace["pnpm"] = nested_pnpm
                safe_package = dict(package)
                if not lifecycle_approved:
                    safe_package.pop("scripts", None)
                pnpm_config = safe_package.get("pnpm")
                if isinstance(pnpm_config, dict):
                    pnpm_config = dict(pnpm_config)
                    for field in (
                        "configDependencies", "onlyBuiltDependencies", "ignoredBuiltDependencies",
                        "neverBuiltDependencies", "allowBuilds", "dangerouslyAllowAllBuilds",
                    ):
                        pnpm_config.pop(field, None)
                    pnpm_config["dangerouslyAllowAllBuilds"] = False
                    safe_package["pnpm"] = pnpm_config
                try:
                    package_file.write_text(json.dumps(safe_package, ensure_ascii=False, indent=2), encoding="utf-8")
                    workspace_file.write_text(yaml.safe_dump(safe_workspace, allow_unicode=True, sort_keys=False), encoding="utf-8")

                    async def _install_attempt(attempt_registry: str | None) -> tuple[int, str]:
                        return await self._run_package_manager(
                            request_id, stage, attempt_registry,
                            ["install", "--reporter=append-only"],
                        )

                    def _pnpm_succeeded(exit_code: int, output: str) -> bool:
                        # Ignored-build reports are an approval flow, not a
                        # registry failure; retrying another registry would hide
                        # the packages the user must approve.
                        return exit_code == 0 or (
                            "ERR_PNPM_IGNORED_BUILDS" in output
                            and bool(self._blocked_build_packages(output))
                        )

                    outcome = await run_registry_attempts(
                        plan, _install_attempt, spec=source, attempt_urls=attempt_urls,
                        succeeded=_pnpm_succeeded, classify=classify_registry_failure,
                        cancelled=cancel_event.is_set,
                        on_attempt=lambda record: operation.update(
                            dependencyAttempts=[
                                *operation.get("dependencyAttempts", ()), record,
                            ],
                        ),
                        sensitive_paths=(stage, Path.home(), tempfile.gettempdir()),
                        max_output_chars=1500,
                    )
                    operation["dependencyOutcome"] = outcome.to_dict()
                    if cancel_event.is_set():
                        raise asyncio.CancelledError
                    code = outcome.returncode
                    install_output = outcome.output
                    if not outcome.ok:
                        operation["failureAttribution"] = outcome.attribution
                        operation["failureKind"] = outcome.failure_kind
                        operation["failureSummary"] = outcome.failure_summary
                        raise RuntimeError("package_manager_failed")
                    blocked = self._blocked_build_packages(install_output)
                    if blocked:
                        record_pending_builds(policy.profile_dir, names=blocked)
                    if code != 0 and not ("ERR_PNPM_IGNORED_BUILDS" in install_output and blocked):
                        raise RuntimeError("package_manager_failed")
                    # pnpm 12 fails closed with ERR_PNPM_IGNORED_BUILDS; pnpm 10
                    # exits 0 while printing "Ignored build scripts". Both mean
                    # the pending builds still need scoped approval.
                    operation["blockedPackages"] = blocked
                    missing = [
                        name for name in blocked
                        if not self._build_approved(approval_profile, name)
                    ]
                    if missing:
                        approval = with_next_step({
                            "status": "awaiting_approval", "profile": approval_profile,
                            "pendingBuilds": missing,
                        })
                        operation.update(
                            status="awaiting_approval", phase="script_approval",
                            approvalRequired=missing, pendingBuilds=missing,
                            nextStep=approval.get("nextStep"),
                            updatedAt=datetime.now(timezone.utc).isoformat(),
                        )
                        # One native ask per undecided name; a one-shot approval
                        # authorizes this install only, so nothing is re-read
                        # from the policy afterwards (that would loop forever).
                        await self._request_build_approval(
                            request_id, operation, missing, approval_profile,
                            source=source, build_scripts=[], phase="script_approval",
                        )
                    if blocked:
                        operation.update(status="running", phase="approved_build", approvalRequired=[])
                        safe_workspace["allowBuilds"] = {name: True for name in blocked}
                        # pnpm 10 expresses the same approval as
                        # onlyBuiltDependencies; pnpm 12 uses allowBuilds.
                        # Writing both lets either release run the approved build.
                        safe_workspace["onlyBuiltDependencies"] = list(blocked)
                        workspace_file.write_text(yaml.safe_dump(safe_workspace, allow_unicode=True, sort_keys=False), encoding="utf-8")

                        async def _approved_install(
                            attempt_registry: str | None,
                        ) -> tuple[int, str]:
                            return await self._run_package_manager(
                                request_id, stage, attempt_registry,
                                ["install", "--reporter=append-only", "--force"],
                            )

                        approved = await run_registry_attempts(
                            plan, _approved_install, spec=source, attempt_urls=attempt_urls,
                            classify=classify_registry_failure, cancelled=cancel_event.is_set,
                            sensitive_paths=(stage, Path.home(), tempfile.gettempdir()),
                            max_output_chars=1500,
                        )
                        operation["approvedBuildOutcome"] = approved.to_dict()
                        if cancel_event.is_set():
                            raise asyncio.CancelledError
                        if not approved.ok:
                            operation["failureAttribution"] = approved.attribution
                            operation["failureKind"] = approved.failure_kind
                            operation["failureSummary"] = approved.failure_summary
                            raise RuntimeError("approved_build_failed")
                        operation["executedBuildPackages"] = blocked
                        if "ERR_PNPM_IGNORED_BUILDS" in approved.output:
                            raise RuntimeError("approved_build_failed")
                    executed = list(operation.get("executedBuildPackages") or [])
                    if lifecycle_approved and package_build_name not in executed:
                        executed.append(package_build_name)
                        operation["executedBuildPackages"] = executed
                finally:
                    package_file.write_bytes(original_package)
                    if original_workspace is None:
                        workspace_file.unlink(missing_ok=True)
                    else:
                        workspace_file.write_bytes(original_workspace)
            if cancel_event.is_set():
                raise asyncio.CancelledError
            operation.update(status="running", phase="committing", updatedAt=datetime.now(timezone.utc).isoformat())
            await asyncio.to_thread(self._copy_replace, stage, prepared, previous=target)
            sources = self._state.setdefault("sources", {})
            had_prior_source = plugin_name in sources
            prior_source = sources.get(plugin_name)
            enabled = self._enabled
            had_prior_enabled = plugin_name in enabled
            prior_enabled = enabled.get(plugin_name)
            if source_checkout_target is not None and source_workspace is not None:
                checkout = source_workspace / "r"
                source_checkout_prepared = source_checkout_target.parent / f".prepared-{transaction_id}"
                source_checkout_backup = transaction_dir / "previous-source"
                source_checkout_target.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(self._copy_tree, checkout, source_checkout_prepared)
                if source_checkout_target.exists():
                    source_checkout_backup.parent.mkdir(parents=True, exist_ok=True)
                    await asyncio.to_thread(self._replace_path, source_checkout_target, source_checkout_backup)
                await asyncio.to_thread(self._replace_path, source_checkout_prepared, source_checkout_target)
                source_checkout_committed = True
                source_record["checkout"] = str(source_checkout_target)
            if target.exists():
                backup.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(self._replace_path, target, backup)
            await asyncio.to_thread(self._replace_path, prepared, target)
            committed = True
            # Captured before ``on_complete`` can swap the live generation; the
            # failure path below re-applies it after restoring the old files.
            prior_loaded_generation = (
                self._loaded.get(plugin_name, {}).get("generation")
                if isinstance(self._loaded.get(plugin_name), dict) else None
            )
            sources[plugin_name] = source_record
            if source_type == "marketplace":
                self._enabled.setdefault(plugin_name, manifest.get("defaultEnabled", True) is not False)
            await asyncio.to_thread(self._save_state)
            operation["result"] = {"name": plugin_name, "path": str(target)}
            if on_complete is not None:
                report = on_complete()
                if inspect.isawaitable(report):
                    report = await report
                operation["report"] = report
            terminal_status = "completed"
            terminal_phase = "complete"
            if committed and backup is not None and backup.exists():
                await asyncio.to_thread(self._rmtree_quiet, backup)
        except asyncio.CancelledError:
            terminal_status = "cancelled"
            terminal_phase = "cancelled"
        except Exception as exc:
            log.exception("plugin.install_failed", request_id=request_id,
                          error_type=type(exc).__name__)
            operation["failureType"] = type(exc).__name__
            terminal_error = str(exc) if isinstance(exc, ValueError) else (
                str(exc) if isinstance(exc, RuntimeError) and str(exc) in {
                    "package_manager_failed", "approved_build_failed", "package_manager_timeout",
                    "package_manager_output_limit", "source_fetch_failed",
                    "build_approval_denied", "approval_service_unavailable",
                } else "package_manager_failed" if isinstance(exc, RuntimeError) else type(exc).__name__
            )
            terminal_phase = "failed"
            operation["rollback"] = ["package.json", "pnpm-lock.yaml"]
            rollback_errors: list[str] = []
            if backup is not None and backup.exists() and target is not None:
                try:
                    if target.exists():
                        await asyncio.to_thread(self._rmtree_quiet, target)
                    await asyncio.to_thread(self._replace_path, backup, target)
                except Exception as rollback_exc:  # noqa: BLE001 - keep the terminal state
                    rollback_errors.append(f"target: {type(rollback_exc).__name__}")
            elif committed and target is not None and target.exists():
                try:
                    await asyncio.to_thread(self._rmtree_quiet, target)
                except Exception as rollback_exc:  # noqa: BLE001
                    rollback_errors.append(f"target: {type(rollback_exc).__name__}")
            if source_checkout_backup is not None and source_checkout_backup.exists() and source_checkout_target is not None:
                try:
                    if source_checkout_target.exists():
                        await asyncio.to_thread(self._rmtree_quiet, source_checkout_target)
                    await asyncio.to_thread(self._replace_path, source_checkout_backup, source_checkout_target)
                except Exception as rollback_exc:  # noqa: BLE001
                    rollback_errors.append(f"source: {type(rollback_exc).__name__}")
            elif source_checkout_committed and source_checkout_target is not None and source_checkout_target.exists():
                try:
                    await asyncio.to_thread(self._rmtree_quiet, source_checkout_target)
                except Exception as rollback_exc:  # noqa: BLE001
                    rollback_errors.append(f"source: {type(rollback_exc).__name__}")
            if rollback_errors:
                operation["rollbackErrors"] = rollback_errors
            if committed and target is not None:
                sources = self._state.setdefault("sources", {})
                if had_prior_source:
                    sources[plugin_name] = prior_source
                else:
                    sources.pop(plugin_name, None)
                if had_prior_enabled:
                    self._enabled[plugin_name] = prior_enabled
                else:
                    self._enabled.pop(plugin_name, None)
                await asyncio.to_thread(self._save_state)
                if on_complete is not None:
                    try:
                        refreshed = on_complete()
                        if inspect.isawaitable(refreshed):
                            await refreshed
                    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, ImportError, AssertionError):
                        pass
                # A failed upgrade must restore the contributions too, not only
                # the files: the old files are back, so re-applying the captured
                # previous generation is the exact state the user had before.
                if prior_loaded_generation is not None and plugin_name not in self._loaded:
                    try:
                        restored_loaded = await self._apply_plan(
                            prior_loaded_generation,
                            hook_bus=self._wiring.get("hook_bus"),
                            mcp_client=self._wiring.get("mcp_client"),
                            capabilities=self._wiring.get("capabilities"),
                        )
                        self._loaded[plugin_name] = restored_loaded
                        self._set_phase(plugin_name, "active", "upgrade failed; previous generation restored")
                        operation["rollbackContributions"] = "restored"
                    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, ImportError, AssertionError) as rollback_exc:  # noqa: BLE001
                        rollback_errors.append(f"contributions: {type(rollback_exc).__name__}")
                        operation["rollbackErrors"] = rollback_errors
                else:
                    operation.setdefault("rollbackContributions", "kept")
        finally:
            if stage is not None and stage.parent.exists():
                await asyncio.to_thread(self._rmtree_quiet, stage.parent)
            if prepared is not None and prepared.exists():
                await asyncio.to_thread(self._rmtree_quiet, prepared)
            if source_checkout_prepared is not None and source_checkout_prepared.exists():
                await asyncio.to_thread(self._rmtree_quiet, source_checkout_prepared)
            if transaction_dir is not None and transaction_dir.exists():
                await asyncio.to_thread(self._rmtree_quiet, transaction_dir)
            if source_workspace is not None and source_workspace.exists():
                await asyncio.to_thread(self._rmtree_quiet, source_workspace)
            if claimed_target:
                self._release_install_target(plugin_name, owner=target_owner)
            await self._clear_install_approval_state(request_id)
            operation["updatedAt"] = datetime.now(timezone.utc).isoformat()
            operation["status"] = terminal_status
            operation["phase"] = terminal_phase
            if terminal_error is not None:
                operation["error"] = terminal_error
            self._install_done_events[request_id].set()

    def grant_compatibility_exemption(
        self, name: str, version: str, runtime_version: str, *, accept_risk: bool,
    ) -> dict[str, Any] | None:
        """Grant an exact plugin/runtime exemption after explicit risk acceptance."""
        if accept_risk is not True:
            raise ValueError("acceptRisk=true is required to bypass the peer compatibility block")
        if runtime_version != ATLAS_VERSION:
            raise ValueError("compatibility exemption runtime version is stale")
        plugin = next((item for item in self.discover() if item["name"] == name), None)
        if plugin is None:
            raise ValueError(f"plugin not found: {name}")
        root = Path(plugin["path"])
        _, base_manifest = _manifest(root)
        source = self._state.get("sources", {}).get(name) or self._state.get("sources", {}).get(root.name, {})
        manifest = self._effective_manifest(root, base_manifest, source)
        if str(manifest.get("version") or "") != version:
            raise ValueError("compatibility exemption plugin version is stale")
        if self._compatibility_issue(manifest) is None:
            raise ValueError("plugin has no Atlas peer compatibility mismatch to exempt")
        key = f"{name}@{version}"
        exemptions = self._state.setdefault("compatibility_exemptions", {})
        runtimes = set(exemptions.get(key, [])) if isinstance(exemptions.get(key), list) else set()
        runtimes.add(runtime_version)
        if runtimes:
            exemptions[key] = sorted(runtimes)
        self._save_state()
        return self._compatibility_issue(manifest)

    def revoke_compatibility_exemption(
        self, name: str, version: str, runtime_version: str,
    ) -> dict[str, Any] | None:
        """Revoke only this exact plugin-version/runtime-version exemption."""
        if runtime_version != ATLAS_VERSION:
            raise ValueError("compatibility exemption runtime version is stale")
        plugin = next((item for item in self.discover() if item["name"] == name), None)
        if plugin is None:
            raise ValueError(f"plugin not found: {name}")
        root = Path(plugin["path"])
        _, base_manifest = _manifest(root)
        source = self._state.get("sources", {}).get(name) or self._state.get("sources", {}).get(root.name, {})
        manifest = self._effective_manifest(root, base_manifest, source)
        if str(manifest.get("version") or "") != version:
            raise ValueError("compatibility exemption plugin version is stale")
        key = f"{name}@{version}"
        exemptions = self._state.setdefault("compatibility_exemptions", {})
        runtimes = set(exemptions.get(key, [])) if isinstance(exemptions.get(key), list) else set()
        runtimes.discard(runtime_version)
        if runtimes:
            exemptions[key] = sorted(runtimes)
        else:
            exemptions.pop(key, None)
        self._save_state()
        return self._compatibility_issue(manifest)

    @staticmethod
    def _plugin_root(path: Path) -> Path | None:
        if _manifest(path)[0] is not None:
            return path
        if any((path / item).exists() for item in ("skills", "commands", "agents", "hooks", ".mcp.json")):
            return path
        if path.is_dir():
            for child in sorted(path.iterdir()):
                if child.is_dir() and PluginRuntime._plugin_root(child) == child:
                    return child
        return None

    def _all_plugin_roots(self) -> list[Path]:
        roots: list[Path] = []
        for base in self._dirs:
            if not base.is_dir():
                continue
            for child in sorted(base.iterdir()):
                if child.name.startswith("."):
                    continue
                root = self._plugin_root(child)
                if root is not None and root not in roots:
                    roots.append(root)
        for extra in self.extra_roots:
            root = self._plugin_root(extra) if extra.is_dir() else None
            if root is not None and root not in roots:
                roots.append(root)
        return roots

    @staticmethod
    def _workspace_state_key(workspace: str | Path) -> str:
        from atlas.plugins.storage import normalize_workspace_identity

        identity = normalize_workspace_identity(workspace)
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def enabled_for_workspace(self, name: str, workspace: str | Path | None = None) -> dict[str, Any]:
        """Resolve one plugin's workspace override, falling back to user state."""
        if workspace is None:
            return {"enabled": self._enabled.get(name), "scope": "user", "inherited": True}
        key = self._workspace_state_key(workspace)
        all_overrides = self._state.setdefault("workspace_enabled", {})
        overrides = all_overrides.get(key, {}) if isinstance(all_overrides, dict) else {}
        if isinstance(overrides, dict) and name in overrides:
            return {"enabled": bool(overrides[name]), "scope": "workspace", "inherited": False}
        return {"enabled": self._enabled.get(name), "scope": "user", "inherited": True}

    def discover(self, workspace: str | Path | None = None) -> list[dict[str, Any]]:
        """List bundles and resolve enabled state in the optional workspace scope."""
        plugins: dict[str, dict[str, Any]] = {}
        provider_rows = self._provider_kind_rows_by_root()
        for root in self._all_plugin_roots():
            manifest_path, base_manifest = _manifest(root)
            # Source records are keyed by plugin name; marketplace/git installs
            # use the installed directory name, local installs the manifest name.
            source = self._source_for_root(root, base_manifest)
            manifest = self._effective_manifest(root, base_manifest, source)
            try:
                name = _plugin_name(source.get("plugin_name") or manifest.get("name") or root.name)
            except ValueError:
                continue  # unaddressable directory; never fail the whole listing
            user_enabled = self._enabled.get(name, manifest.get("defaultEnabled", True)) is not False
            resolved = self.enabled_for_workspace(name, workspace)
            enabled = user_enabled if resolved["enabled"] is None else bool(resolved["enabled"])
            loaded = name in self._loaded
            try:
                installed = root.resolve().is_relative_to(self._installed_base().resolve())
            except (OSError, ValueError):
                installed = False
            # There is no verified official-source trust store yet. Preserve an
            # upstream/source claim as an attestation field, but never label it
            # "official" without a verifier.
            official_attestation = source.get("official") if isinstance(source, dict) else None
            if not isinstance(official_attestation, bool):
                official_attestation = None
            overrides = patch_layer.list_patches(root).get("patches", [])
            plugin_info = {
                "name": name,
                "display_name": str(manifest.get("displayName") or name),
                "version": str(manifest.get("version", "0.0.0")),
                "description": str(manifest.get("description", "")),
                "author": manifest.get("author", {}),
                "homepage": str(manifest.get("homepage", "")),
                "repository": str(manifest.get("repository", "")),
                "license": str(manifest.get("license", "")),
                "keywords": manifest.get("keywords", []),
                "metadata": manifest.get("metadata", {}),
                "manifest": str(manifest_path) if manifest_path else None,
                "path": str(root),
                "source": source.get("source", "local") if isinstance(source, dict) else "local",
                "official": None,
                "official_attestation": official_attestation,
                "availability": {"available": True, "reason": "plugin manifest discovered"},
                "installed": installed,
                "overrides": [
                    {key: patch.get(key) for key in ("path", "row_id", "order", "note")}
                    for patch in overrides
                ],
                "marketplace": source.get("marketplace") if isinstance(source, dict) else None,
                "skills": [path.name for path in self._component_paths(root, manifest, "skills", root / "skills", directories=True)],
                "commands": [item["name"] for item in self._commands(root, manifest)],
                "agents": [path.stem for path in self._component_paths(root, manifest, "agents", root / "agents", files=True)],
                "hooks": len(self._claude_hook_specs(root, manifest)) + len([
                    spec for spec in self._legacy_hook_specs(root)
                    if str(spec.get("point", "")) in HOOK_POINTS
                ]),
                "mcp_servers": sorted(self._mcp_configs(root, manifest)),
                "user_config": _user_config_schema(manifest),
                "compatibility": self._compatibility_issue(manifest),
                "enabled": enabled,
                "user_enabled": user_enabled,
                "enabled_scope": resolved["scope"],
                "enabled_inherited": resolved["inherited"],
                "loaded": loaded,
                "update_available": bool(source.get("update_available", False)) if isinstance(source, dict) else False,
                "update_error": str(source.get("update_error") or "") if isinstance(source, dict) else "",
                # Provider declarations projected for this plugin only. Each row
                # answers "can this kind/id be selected right now", never "is the
                # plugin enabled": the two switches are deliberately independent.
                "provider_kinds": provider_rows.get(self._resolved_key(root), []),
            }
            plugin_info["capability_groups"] = self._capability_projection(
                root, manifest, loaded_state=self._loaded.get(name) if enabled else None,
                plugin_source=plugin_info["source"],
            )
            plugins[name] = plugin_info
        return list(plugins.values())

    def get_effective_plugins(self, workspace: str | Path | None = None) -> list[dict[str, Any]]:
        """Return the plugins visible to a session in its workspace scope.

        ``discover`` intentionally remains the complete inventory so settings
        can show disabled plugins. Runtime consumers should use this projection
        to avoid leaking a workspace-disabled plugin into another session.
        """
        return [plugin for plugin in self.discover(workspace) if plugin.get("enabled") is True]

    def user_config_schema(self, name: str) -> dict[str, Any]:
        """Return one plugin's manifest-declared ``userConfig`` schema.

        The values are deliberately *not* read here; the HTTP layer merges the
        private options store and scrubs secrets before returning them.
        """
        plugin = next((item for item in self.discover() if item.get("name") == name), None)
        if plugin is None:
            raise KeyError(name)
        root = Path(str(plugin.get("path") or ""))
        _, base_manifest = _manifest(root)
        source = self._source_for_root(root, base_manifest)
        manifest = self._effective_manifest(root, base_manifest, source)
        return {"name": name, "fields": _user_config_schema(manifest)}

    def get_active_tools(self, workspace: str | Path | None = None) -> list[dict[str, Any]]:
        """Return loaded runtime contributions visible in the requested workspace.

        Plugin ``tools`` manifest entries are metadata-only today, so this
        surfaces only executable runtime contributions that are marked loaded
        (skills, commands, hooks and MCP servers).
        """
        active: list[dict[str, Any]] = []
        for plugin in self.get_effective_plugins(workspace):
            for group in plugin.get("capability_groups", []):
                if not isinstance(group, dict):
                    continue
                items = group.get("items", [])
                if not isinstance(items, list):
                    continue
                for item in items:
                    if (not isinstance(item, dict) or item.get("loaded") is not True
                            or item.get("execution") != "runtime"):
                        continue
                    active.append({**item, "plugin": plugin["name"]})
        return active

    # --- provider kinds ----------------------------------------------------
    #
    # A provider kind (web/image/video/memory/context/cron) has exactly one
    # active implementation. The selection is its own persisted key, never the
    # ``enabled`` flag: enabling a plugin only loads its skills/commands/hooks,
    # and a provider is chosen explicitly (or falls back to the built-in one).

    @staticmethod
    def _resolved_key(path: Path) -> str:
        try:
            return str(path.resolve())
        except (OSError, ValueError):
            return str(path)

    def provider_registry(self) -> ProviderRegistry:
        """A registry over the live plugin dirs and the persisted provider state."""
        state = self._state.get("provider_kinds")
        if not isinstance(state, dict):
            state = {}
            self._state["provider_kinds"] = state
        # ``_save_state`` takes no argument; this adapter persists the shared
        # dict it already holds (the registry mutates it in place).
        return ProviderRegistry(
            dirs=self._dirs,
            bundled_dirs=self._bundled_dirs,
            state=state,
            persist=self._persist_provider_state,
            skill_withdrawer=self._withdraw_provider_skills,
        )

    def _persist_provider_state(self, _state: dict[str, Any]) -> None:
        """Persist provider state; the registry owns the same dict as ``_state``."""
        self._save_state()

    def _withdraw_provider_skills(self, provider_id: str) -> list[str]:
        """Withdraw the skills a provider registered before it is switched away.

        Attribution lives in ``state["provider_skills"]`` (provider id -> skill
        names), the only durable record of which provider contributed what. The
        actual unregistration stays with the normal plugin generation path, so
        this only removes the bookkeeping and reports the names to the caller.
        """
        recorded = self._state.get("provider_skills")
        if not isinstance(recorded, dict):
            return []
        entry = recorded.pop(provider_id, None)
        if isinstance(entry, str) and entry.strip():
            return [entry.strip()]
        if isinstance(entry, list):
            return [item.strip() for item in entry if isinstance(item, str) and item.strip()]
        return []

    def _provider_kind_rows_by_root(self) -> dict[str, list[dict[str, Any]]]:
        """Per-plugin ``provider_kinds`` rows, keyed by resolved plugin root."""
        rows: dict[str, list[dict[str, Any]]] = {}
        registry = self.provider_registry()
        for kind in PROVIDER_KINDS:
            for contribution in registry.contributions(kind):
                available, reason = registry.state_for(contribution)
                rows.setdefault(self._resolved_key(Path(contribution.root)), []).append({
                    "kind": contribution.kind,
                    "id": contribution.provider_id,
                    "available": available,
                    "disabled_reason": reason,
                })
        return rows

    def set_provider_active(self, kind: str, provider_id: str) -> dict[str, Any]:
        """Select the active provider for one kind (explicit, never implicit)."""
        return self.provider_registry().set_active(kind, provider_id)

    def provider_kinds_snapshot(self) -> dict[str, Any]:
        """Every provider kind with its contributions and selection."""
        return self.provider_registry().snapshot()

    def put_config_layer(self, kind: str, name: str, rows: dict[str, Any]) -> None:
        """Persist a named profile/bundle or ordered row-id patch layer."""
        if kind not in {"profile", "bundle", "patches"}:
            raise ValueError("kind must be profile, bundle, or patches")
        if not isinstance(name, str) or not name.strip() or not isinstance(rows, dict):
            raise ValueError("a non-empty layer name and object rows are required")
        layers = self._state.setdefault("config_layers", {})
        layers.setdefault(kind, {})[name.strip()] = rows
        self._save_state()

    def config_layers(self, profile: str | None = None, bundle: str | None = None) -> dict[str, Any]:
        """Compose profile, bundle, then row-id patches into an inspectable snapshot."""
        layers = self._state.get("config_layers", {})
        if not isinstance(layers, dict):
            layers = {}
        selected: dict[str, dict[str, Any]] = {}
        for kind, name in (("profile", profile), ("bundle", bundle)):
            candidates = layers.get(kind, {})
            value = candidates.get(name, {}) if name and isinstance(candidates, dict) else {}
            selected[kind] = value if isinstance(value, dict) else {}
        patches = layers.get("patches", {})
        patch_rows: dict[str, Any] = {}
        if isinstance(patches, dict):
            for patchset in patches.values():
                if isinstance(patchset, dict):
                    patch_rows.update(patchset)
        selected["patches"] = patch_rows
        merged: dict[str, Any] = {}
        for kind in ("profile", "bundle", "patches"):
            for key, value in selected[kind].items():
                row_id = key[4:] if key.startswith("row:") else None
                if row_id:
                    if value is None:
                        merged.pop(row_id, None)
                    else:
                        merged[row_id] = value
                elif isinstance(value, dict) and isinstance(merged.get(key), dict):
                    merged[key] = {**merged[key], **value}
                else:
                    merged[key] = value
        return {"profile": selected["profile"], "bundle": selected["bundle"],
                "patches": selected["patches"], "merged": merged}

    def _capability_projection(
        self, root: Path, manifest: dict[str, Any], *, loaded_state: Any, plugin_source: str,
    ) -> list[dict[str, Any]]:
        """Describe installed contributions and risk without loading or executing them."""
        permissions = manifest.get("permissions") if isinstance(manifest.get("permissions"), dict) else {}
        requested_tools = _string_list(permissions.get("tools"))
        network_declared = permissions.get("network")
        package_loaded = loaded_state is not None
        if network_declared is False or network_declared is None:
            network_label = "未声明"
        elif network_declared is True:
            network_label = "声明可联网（范围未限定）"
        else:
            scopes = []
            for scope in _string_list(network_declared):
                host = urlsplit(scope).hostname if "://" in scope else None
                scopes.append(host or scope[:100])
            network_label = "声明范围：" + ("、".join(scopes) if scopes else "已声明")

        def capability(kind: str, name: str, description: str, source_path: str | Path | None,
                       *, execution: str = "runtime", network: str | None = None,
                       tools: list[str] | None = None, item_loaded: bool | None = None) -> dict[str, Any]:
            relative = "清单未提供来源路径"
            if source_path:
                try:
                    relative = Path(source_path).resolve().relative_to(root.resolve()).as_posix()
                except (OSError, ValueError):
                    relative = "插件目录外来源"
            return {
                "kind": kind, "name": name[:160], "description": description[:500],
                "source": relative, "source_type": str(plugin_source),
                "loaded": (package_loaded if item_loaded is None else item_loaded) and execution == "runtime",
                "execution": execution, "requested_tools": list(tools if tools is not None else requested_tools),
                "network_access": network or network_label,
                "approval": "无插件能力逐项审批；按 Atlas 当前运行策略执行",
            }

        groups: list[dict[str, Any]] = []
        skills = self._component_paths(root, manifest, "skills", root / "skills", directories=True)
        loaded_skills = set(loaded_state.get("skills", [])) if isinstance(loaded_state, dict) else set()
        skill_items = [capability("skill", path.name, _markdown_description(path / "SKILL.md"), path / "SKILL.md",
                                  item_loaded=path.name in loaded_skills) for path in skills]
        groups.append({"kind": "skill", "label": "技能", "count": len(skill_items), "items": skill_items})

        commands = self._commands(root, manifest)
        command_items = [
            capability("command", item["name"],
                       str(item.get("metadata", {}).get("description") or _markdown_description(Path(item["path"]) if item.get("path") else None)),
                       item.get("path"),
                       item_loaded=isinstance(loaded_state, dict) and item["name"] in set(loaded_state.get("commands", [])))
            for item in commands
        ]
        groups.append({"kind": "command", "label": "命令", "count": len(command_items), "items": command_items})

        agents = self._component_paths(root, manifest, "agents", root / "agents", files=True)
        agent_items = [capability("agent", path.stem, _markdown_description(path), path) for path in agents]
        groups.append({"kind": "agent", "label": "Agent", "count": len(agent_items), "items": agent_items})

        claude_hook_specs = self._claude_hook_specs(root, manifest)
        legacy_hook_specs = [spec for spec in self._legacy_hook_specs(root) if str(spec.get("point", "")) in HOOK_POINTS]
        hook_specs = [(spec, True) for spec in claude_hook_specs] + [(spec, False) for spec in legacy_hook_specs]
        declared_hooks = manifest.get("hooks")
        hook_source: str | Path = "hooks/hooks.json"
        if isinstance(declared_hooks, str):
            hook_source = declared_hooks
        elif isinstance(declared_hooks, list):
            hook_source = next((item for item in declared_hooks if isinstance(item, str)), ".claude-plugin/plugin.json")
        elif isinstance(declared_hooks, dict):
            hook_source = next((name for name in MANIFEST_NAMES if (root / name).is_file()), "plugin.json")
        hook_items = []
        loaded_hook_count = int(loaded_state.get("hooks", 0)) if isinstance(loaded_state, dict) else 0
        for index, (spec, claude_hook) in enumerate(hook_specs):
            point = str(spec.get("point") or spec.get("event") or "Hook")
            matcher = str(spec.get("matcher") or "")
            name = f"{point}: {matcher}" if matcher else point
            hook_items.append(capability("hook", f"{name} #{index + 1}", "插件 Hook 配置；触发时可运行插件命令。",
                                         hook_source, network="运行命令的网络能力未静态限定",
                                         item_loaded=package_loaded if claude_hook else index - len(claude_hook_specs) < loaded_hook_count))
        groups.append({"kind": "hook", "label": "Hook", "count": len(hook_items), "items": hook_items})

        servers = self._mcp_configs(root, manifest)
        manifest_source = next((name for name in MANIFEST_NAMES if (root / name).is_file()), "plugin.json")
        mcp_source = ".mcp.json" if (root / ".mcp.json").is_file() else (
            manifest_source
        )
        mcp_items = []
        for server_name, spec in sorted(servers.items()):
            endpoint = str(spec.get("url") or "")
            host = urlsplit(endpoint).hostname if endpoint else None
            network = f"远程端点 {host}" if host else "stdio 进程的网络能力未静态限定"
            mcp_items.append(capability("mcp", server_name, str(spec.get("description") or "MCP server 提供运行时工具。"),
                                        mcp_source, network=network,
                                        tools=_string_list(spec.get("tools")) or ["MCP 工具由服务端运行时提供"],
                                        item_loaded=server_name in (loaded_state.get("mcp", []) if isinstance(loaded_state, dict) else [])))
        groups.append({"kind": "mcp", "label": "MCP", "count": len(mcp_items), "items": mcp_items})

        tool_entries = _named_declarations(manifest.get("tools"), "tool")
        tool_items = [capability("tool", name, str(spec.get("description") or "Atlas 当前不会执行插件 tools 声明。"),
                                 spec.get("source") or manifest_source, execution="metadata-only",
                                 tools=_string_list(spec.get("tools"))) for name, spec in tool_entries]
        groups.append({"kind": "tool", "label": "工具声明", "count": len(tool_items), "items": tool_items})

        for field, kind, label in (("outputStyles", "output-style", "输出样式"), ("lspServers", "lsp-server", "语言服务")):
            declarations = _named_declarations(manifest.get(field), kind)
            items = [capability(kind, name, str(spec.get("description") or f"Atlas 当前仅展示 {label} 声明，不会从插件目录启动它。"),
                                spec.get("source") or manifest_source, execution="metadata-only",
                                tools=_string_list(spec.get("tools"))) for name, spec in declarations]
            groups.append({"kind": kind, "label": label, "count": len(items), "items": items})
        return groups

    def validate(
        self, source: str | Path, *, source_record: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Validate a plugin manifest and explain path, contribution and name conflicts."""
        diagnostics: list[dict[str, str]] = []

        def add(severity: str, code: str, message: str, path: str = "") -> None:
            diagnostics.append({"severity": severity, "code": code, "message": message, "path": path})

        source_path = Path(source).expanduser()
        root = self._plugin_root(source_path)
        if root is None:
            add("error", "plugin_root_missing", "没有找到 plugin.json 或插件组件目录；请检查来源路径。", str(source_path))
            return {"valid": False, "source": str(source_path), "plugin": None, "diagnostics": diagnostics,
                    "summary": {"errors": 1, "warnings": 0}, "policy": {"status": "not_configured", "diagnostics": []}}

        manifest_path, manifest = _manifest(root)
        if manifest_path is None:
            add("warning", "manifest_missing", "未找到 plugin.json；Atlas 会按默认目录发现组件。可添加 plugin.json 声明版本和组件。", str(root))
            manifest = {"name": root.name, "version": "0.0.0"}
        else:
            try:
                parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                add("error", "manifest_parse", f"清单无法解析：{type(exc).__name__}。请修正 JSON 格式。", str(manifest_path))
                parsed = None
            if not isinstance(parsed, dict):
                if parsed is not None:
                    add("error", "manifest_type", "清单顶层必须是 JSON 对象。", str(manifest_path))
                manifest = {}
            else:
                manifest = parsed

        if source_record is None:
            source_record = self._source_for_root(root, manifest)
        manifest = self._effective_manifest(root, manifest, source_record)

        raw_name = manifest.get("name")
        try:
            name = _plugin_name(raw_name or root.name)
        except ValueError as exc:
            name = str(raw_name or root.name)
            add("error", "invalid_name", f"{exc}；名称需使用小写字母、数字和连字符。", "name")
        version = manifest.get("version", "0.0.0")
        if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?", version):
            add("error", "invalid_version", "version 必须是 MAJOR.MINOR.PATCH 版本字符串。", "version")

        allowed = {"name", "version", "description", "displayName", "author", "homepage", "repository",
                   "license", "keywords", "metadata", "defaultEnabled", "skills", "commands", "agents",
                   "hooks", "mcpServers", "tools", "permissions", "outputStyles", "lspServers",
                   "peerDependencies", "providers", "provider", "ui", "userConfig", "description_i18n"}
        for key in sorted(set(manifest) - allowed):
            add("warning", "unknown_field", f"字段 {key} 不在 Atlas 支持清单中，会被忽略。", key)
        for key in ("description", "displayName", "homepage", "repository", "license"):
            if key in manifest and not isinstance(manifest[key], str):
                add("error", "invalid_field_type", f"{key} 必须是文本。", key)
        for key in ("ui", "userConfig"):
            if key in manifest and not isinstance(manifest[key], dict):
                add("error", "invalid_field_type", f"{key} 必须是对象。", key)
        if "description_i18n" in manifest and not isinstance(manifest["description_i18n"], dict):
            add("error", "invalid_field_type", "description_i18n 必须是 locale 到文本的对象。", "description_i18n")
        for key in ("skills", "agents", "commands"):
            value = manifest.get(key)
            if value is not None and not isinstance(value, (str, list, dict)):
                add("error", "invalid_component_declaration", f"{key} 必须是路径、路径数组或命令映射。", key)
            if isinstance(value, list) and any(not isinstance(item, str) for item in value):
                add("error", "invalid_component_declaration", f"{key} 数组成员必须是路径文本。", key)
            if key in {"skills", "agents"} and isinstance(value, dict):
                add("error", "invalid_component_declaration", f"{key} 只接受路径或路径数组。", key)
        commands_declared = manifest.get("commands")
        if isinstance(commands_declared, dict):
            for command_name, spec in commands_declared.items():
                if not isinstance(command_name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", command_name):
                    add("error", "command_name_invalid", f"命令名 {command_name!r} 无效。", "commands")
                if not isinstance(spec, dict) or not (isinstance(spec.get("source"), str) or isinstance(spec.get("content"), str)):
                    add("error", "command_definition_invalid", f"命令 {command_name} 必须提供 source 路径或 content 文本。", "commands")
        hooks_declared = manifest.get("hooks")
        if hooks_declared is not None:
            hook_values = hooks_declared if isinstance(hooks_declared, list) else [hooks_declared]
            if not isinstance(hooks_declared, (str, list, dict)) or any(not isinstance(item, (str, dict)) for item in hook_values):
                add("error", "hooks_declaration_invalid", "hooks 必须是配置路径、路径/配置数组或 Hook 对象。", "hooks")
        mcp_declared = manifest.get("mcpServers")
        if mcp_declared is not None and not isinstance(mcp_declared, (str, list, dict)):
            add("error", "mcp_declaration_invalid", "mcpServers 必须是配置路径、路径数组或服务映射。", "mcpServers")
        for key, expected in (("keywords", list), ("metadata", dict), ("author", (str, dict)), ("defaultEnabled", bool)):
            if key in manifest and not isinstance(manifest[key], expected):
                add("error", "invalid_field_type", f"{key} 类型不符合 manifest schema。", key)
        if "tools" in manifest and not isinstance(manifest["tools"], (str, list, dict)):
            add("error", "invalid_component_declaration", "tools 必须是名称、数组或映射；Atlas 目前只显示该声明，不会执行插件工具。", "tools")
        if "permissions" in manifest and not isinstance(manifest["permissions"], dict):
            add("error", "invalid_field_type", "permissions 必须是对象；其中工具/网络声明用于风险投影。", "permissions")
        peer_dependencies = manifest.get("peerDependencies")
        if peer_dependencies is not None and (
            not isinstance(peer_dependencies, dict)
            or any(not isinstance(key, str) or not isinstance(value, str)
                   for key, value in peer_dependencies.items())
        ):
            add("error", "peer_dependencies_invalid", "peerDependencies 必须是包名到版本范围的文本映射。", "peerDependencies")
        compatibility = self._compatibility_issue(manifest)
        if compatibility and not compatibility["exempted"]:
            add("error", "atlas_peer_incompatible",
                f"插件要求的 Atlas peer 范围与当前运行时 {ATLAS_VERSION} 不兼容；需升级插件，或显式接受风险后为此精确版本豁免。",
                "peerDependencies")
        elif compatibility:
            add("warning", "atlas_peer_exemption_active",
                f"此插件版本已对 Atlas {ATLAS_VERSION} 启用精确版本兼容豁免。",
                "peerDependencies")

        # Provider declarations are one contribution among many: an unknown kind
        # is only a warning (a newer plugin may declare one), while a malformed
        # declaration for a known kind is an error the author must fix. A user
        # provider shadowed by a bundled id is usable-looking but never
        # selectable, so it is surfaced as a warning.
        root_is_bundled = any(
            _is_under(root, base) for base in self._bundled_dirs
        )
        provider_contributions, provider_problems = parse_provider_declarations(
            manifest,
            plugin=str(manifest.get("name") or root.name),
            root=root,
            manifest_path=manifest_path or root / "plugin.json",
            bundled=root_is_bundled,
            source="bundled" if root_is_bundled else "user",
        )
        for problem in provider_problems:
            severity = "warning" if problem.get("code") == "unknown_kind" else "error"
            add(severity, "provider_kind_invalid",
                f"provider 声明无效：{problem.get('reason')}", "providers")
        if not root_is_bundled and provider_contributions:
            bundled_ids = {
                (row.kind, row.provider_id)
                for row in discover_provider_contributions(
                    self._bundled_dirs, bundled_dirs=self._bundled_dirs,
                )
            }
            for contribution in provider_contributions:
                if (contribution.kind, contribution.provider_id) in bundled_ids:
                    add("warning", "provider_shadowed",
                        f"provider {contribution.kind}/{contribution.provider_id} 与内置 provider 同名，"
                        "内置实现优先，此声明不可被选中。", "providers")

        for field in ("skills", "agents", "commands"):
            value = manifest.get(field)
            refs = ([*value.keys()] if field == "commands" and isinstance(value, dict) else _path_values(value))
            if field == "commands" and isinstance(value, dict):
                refs = [spec.get("source") for spec in value.values() if isinstance(spec, dict) and spec.get("source")]
            for ref in refs:
                if not isinstance(ref, (str, Path)):
                    continue
                try:
                    target = _inside(root, ref)
                    if not target.exists():
                        add("error", "component_path_missing", f"声明的 {field} 路径不存在：{ref}。", field)
                except (OSError, ValueError):
                    add("error", "component_path_escape", f"声明的 {field} 路径无效或越出插件目录：{ref}。", field)
        mcp_declared = manifest.get("mcpServers")
        mcp_refs = mcp_declared if isinstance(mcp_declared, list) else [mcp_declared]
        for ref in mcp_refs:
            if isinstance(ref, str):
                try:
                    target = _inside(root, ref)
                    if not target.is_file():
                        add("error", "mcp_path_missing", f"MCP 配置文件不存在：{ref}。", "mcpServers")
                except (OSError, ValueError):
                    add("error", "mcp_path_escape", f"MCP 配置路径无效或越出插件目录：{ref}。", "mcpServers")

        mcp_config_paths = [root / ".mcp.json"]
        for ref in mcp_refs:
            if isinstance(ref, str):
                try:
                    candidate = _inside(root, ref)
                    if candidate.is_file():
                        mcp_config_paths.append(candidate)
                except (OSError, ValueError):
                    pass
        seen_mcp_names: set[str] = set()
        for config_path in mcp_config_paths:
            if not config_path.is_file():
                continue
            try:
                config_data = json.loads(config_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                add("error", "mcp_config_parse", f"MCP 配置无法解析：{config_path.name}。", "mcpServers")
                continue
            servers = config_data.get("mcpServers") if isinstance(config_data, dict) else None
            if not isinstance(servers, dict):
                add("error", "mcp_config_schema", f"{config_path.name} 必须包含 mcpServers 对象。", "mcpServers")
                continue
            for server_name, spec in servers.items():
                if server_name in seen_mcp_names:
                    add("error", "mcp_duplicate_name", f"插件内 MCP 服务名 {server_name} 被重复定义。", "mcpServers")
                seen_mcp_names.add(str(server_name))
                if not isinstance(server_name, str) or not isinstance(spec, dict):
                    add("error", "mcp_definition_invalid", f"MCP 服务 {server_name} 必须是名称到对象的映射。", "mcpServers")
                    continue
                has_command = isinstance(spec.get("command"), str) and bool(spec["command"].strip())
                has_url = isinstance(spec.get("url"), str) and bool(spec["url"].strip())
                if not (has_command or has_url):
                    add("error", "mcp_transport_missing", f"MCP 服务 {server_name} 必须提供 command 或 url。", "mcpServers")
                if "args" in spec and (not isinstance(spec["args"], list) or any(not isinstance(arg, str) for arg in spec["args"])):
                    add("error", "mcp_args_invalid", f"MCP 服务 {server_name} 的 args 必须是字符串数组。", "mcpServers")

        command_names: list[str] = []
        try:
            declared_commands = manifest.get("commands")
            if isinstance(declared_commands, dict):
                command_names = [str(name) for name in declared_commands]
            else:
                command_refs = _path_values(declared_commands) if declared_commands is not None else ["commands"]
                for ref in command_refs:
                    try:
                        command_path = _inside(root, ref)
                    except (OSError, ValueError):
                        continue  # The path diagnostic above is more useful than aborting remaining checks.
                    command_files = [command_path] if command_path.is_file() else sorted(command_path.glob("*.md")) if command_path.is_dir() else []
                    command_names.extend(item.stem for item in command_files if item.is_file() and item.suffix.lower() == ".md")
            duplicates = sorted({item for item in command_names if command_names.count(item) > 1})
            for command in duplicates:
                add("error", "duplicate_command", f"插件内部命令 {command} 重复定义。", "commands")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            add("error", "commands_invalid", f"命令定义无法读取：{type(exc).__name__}。", "commands")
        for plugin in self.discover():
            if plugin["name"] == name:
                continue
            conflicts = sorted(set(command_names) & set(plugin.get("commands", [])))
            for command in conflicts:
                add("error", "command_conflict", f"命令 /{command} 与插件 {plugin['name']} 冲突；请重命名其中一个命令。", "commands")

        mcp_names: list[str] = []
        try:
            mcp_names = sorted(self._mcp_configs(root, manifest))
            own_mcp = manifest.get("mcpServers")
            if isinstance(own_mcp, dict) and "mcpServers" not in own_mcp:
                own_mcp = own_mcp.get("mcpServers", own_mcp)
            if isinstance(own_mcp, dict):
                for server_name, spec in own_mcp.items():
                    if server_name in seen_mcp_names:
                        add("error", "mcp_duplicate_name", f"插件内 MCP 服务名 {server_name} 被重复定义。", "mcpServers")
                    seen_mcp_names.add(str(server_name))
                    if not isinstance(spec, dict):
                        add("error", "mcp_definition_invalid", f"MCP 服务 {server_name} 必须是对象。", "mcpServers")
                        continue
                    has_command = isinstance(spec.get("command"), str) and bool(spec["command"].strip())
                    has_url = isinstance(spec.get("url"), str) and bool(spec["url"].strip())
                    if not (has_command or has_url):
                        add("error", "mcp_transport_missing", f"MCP 服务 {server_name} 必须提供 command 或 url。", "mcpServers")
                    if "args" in spec and (not isinstance(spec["args"], list) or any(not isinstance(arg, str) for arg in spec["args"])):
                        add("error", "mcp_args_invalid", f"MCP 服务 {server_name} 的 args 必须是字符串数组。", "mcpServers")
            for plugin in self.discover():
                if plugin["name"] == name:
                    continue
                for server_name in sorted(set(mcp_names) & set(plugin.get("mcp_servers", []))):
                    add("error", "mcp_name_conflict", f"MCP 服务名 {server_name} 与插件 {plugin['name']} 冲突；请重命名服务。", "mcpServers")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            add("error", "mcp_invalid", f"MCP 服务声明无法读取：{type(exc).__name__}。", "mcpServers")

        try:
            from atlas.runtime.hooks import CLAUDE_HOOK_EVENTS
            for hook_path in [root / "hooks" / "hooks.json"]:
                if not hook_path.is_file():
                    continue
                try:
                    hook_data = json.loads(hook_path.read_text(encoding="utf-8"))
                except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                    add("error", "hook_parse", f"Hook 文件无法解析：{type(exc).__name__}。", str(hook_path.relative_to(root)))
                    continue
                events = hook_data.get("hooks", hook_data) if isinstance(hook_data, dict) else {}
                if isinstance(events, dict):
                    for event in events:
                        if event not in CLAUDE_HOOK_EVENTS:
                            add("error", "hook_event_unknown", f"Hook 事件 {event} 未被 Atlas 支持；请使用支持的 Claude Hook 事件名。", "hooks")
                legacy = hook_data.get("hooks") if isinstance(hook_data, dict) else None
                if isinstance(legacy, list):
                    from atlas.agent.enrichment import HOOK_POINTS
                    for hook in legacy:
                        point = hook.get("point") if isinstance(hook, dict) else None
                        if point and point not in HOOK_POINTS:
                            add("error", "hook_event_unknown", f"Atlas Hook 事件 {point} 未被支持；请使用有效 hook point。", "hooks")
            declared_hooks = manifest.get("hooks")
            hook_values = declared_hooks if isinstance(declared_hooks, list) else [declared_hooks]
            for value in hook_values:
                if isinstance(value, str):
                    try:
                        hook_path = _inside(root, value)
                        if not hook_path.is_file():
                            add("error", "hook_path_missing", f"Hook 配置文件不存在：{value}。", "hooks")
                    except (OSError, ValueError):
                        add("error", "hook_path_escape", f"Hook 配置路径无效或越出插件目录：{value}。", "hooks")
                elif isinstance(value, dict):
                    events = value.get("hooks", value)
                    if isinstance(events, dict):
                        for event in events:
                            if event not in CLAUDE_HOOK_EVENTS:
                                add("error", "hook_event_unknown", f"Hook 事件 {event} 未被 Atlas 支持。", "hooks")
        except ImportError:
            add("warning", "hook_validator_unavailable", "Hook 事件校验器不可用。", "hooks")

        errors = sum(item["severity"] == "error" for item in diagnostics)
        warnings = sum(item["severity"] == "warning" for item in diagnostics)
        return {"valid": errors == 0, "source": str(root), "plugin": {"name": name, "version": version,
                "commands": sorted(set(command_names)), "mcp_servers": mcp_names,
                "compatibility": compatibility}, "diagnostics": diagnostics,
                "summary": {"errors": errors, "warnings": warnings},
                "policy": {"status": "not_configured", "diagnostics": [],
                           "message": "组织策略适配器尚未配置；当前无组织策略跳过项。"}}

    def validate_source(
        self, source: str | Path, *, ref: str | None = None, subdir: str | None = None,
        source_record: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Validate local sources directly and inspect Git sources in a temporary checkout."""
        path = Path(source).expanduser()
        if path.exists():
            return self.validate(path, source_record=source_record)
        url = str(source)
        if not url.startswith(("https://", "http://", "ssh://", "git@")):
            if "/" in url and ":" not in url:
                url = self._github_url(url)
            else:
                return self.validate(path, source_record=source_record)
        with tempfile.TemporaryDirectory(prefix="atlas-plugin-validate-") as directory:
            checkout = Path(directory) / "source"
            try:
                self._git_clone(url, checkout, ref)
            except subprocess.CalledProcessError as exc:
                return {"valid": False, "source": url, "plugin": None,
                        "diagnostics": [{"severity": "error", "code": "source_unavailable",
                                         "message": f"无法读取插件来源：{(exc.stderr or exc.stdout or 'git clone failed')[:500]}", "path": "source"}],
                        "summary": {"errors": 1, "warnings": 0},
                        "policy": {"status": "not_configured", "diagnostics": [],
                                   "message": "组织策略适配器尚未配置；当前无组织策略跳过项。"}}
            selected = checkout / subdir if subdir else checkout
            root = self._plugin_root(selected)
            result = self.validate(root or checkout, source_record=source_record)
            return {**result, "source": url}

    def validate_marketplace_plugin(self, marketplace: str, plugin_name: str) -> dict[str, Any]:
        record = self._state.get("marketplaces", {}).get(marketplace)
        if not isinstance(record, dict):
            raise KeyError(marketplace)
        entry = next((item for item in self.list_marketplace_plugins(marketplace) if item.get("name") == plugin_name), None)
        if entry is None:
            raise KeyError(plugin_name)
        local, url, ref, subdir = self._resolve_plugin_source(record, entry)
        source_record = {"entry": entry, "plugin_name": plugin_name}
        if local is not None:
            return self.validate(local, source_record=source_record)
        if url is None:
            raise ValueError("unsupported plugin source")
        return self.validate_source(url, ref=ref, subdir=subdir, source_record=source_record)

    @staticmethod
    def _component_paths(
        root: Path, manifest: dict[str, Any], field: str, default: Path,
        *, directories: bool = False, files: bool = False,
    ) -> list[Path]:
        declared = manifest.get(field)
        values = ([default, *_path_values(declared)] if field == "skills" and declared is not None
                  else _path_values(declared) if declared is not None else [default])
        paths: list[Path] = []
        for value in values:
            try:
                path = _inside(root, value)
            except (OSError, ValueError):
                log.warning(
                    "plugin.component_path_outside_root",
                    field=field, value=str(value),
                )
                continue
            if directories and path.is_dir():
                if (path / "SKILL.md").is_file():
                    paths.append(path)
                else:
                    paths.extend(sorted(item for item in path.iterdir() if item.is_dir() and (item / "SKILL.md").is_file()))
            elif files:
                if path.is_file() and path.suffix.lower() == ".md":
                    paths.append(path)
                elif path.is_dir():
                    paths.extend(sorted(item for item in path.glob("*.md") if item.is_file()))
        unique: list[Path] = []
        for path in paths:  # a declared skills dir equal to the default must not register twice
            if path not in unique:
                unique.append(path)
        return unique

    @staticmethod
    def _commands(root: Path, manifest: dict[str, Any]) -> list[dict[str, Any]]:
        declared = manifest.get("commands")
        if declared is None:
            paths = sorted((root / "commands").glob("*.md")) if (root / "commands").is_dir() else []
            return [{"name": path.stem, "path": str(path), "content": None, "metadata": {}} for path in paths]
        result: list[dict[str, Any]] = []
        for value in _path_values(declared):
            try:
                path = _inside(root, value)
            except (OSError, ValueError):
                log.warning("plugin.command_path_outside_root", value=str(value))
                continue
            paths = [path] if path.is_file() else sorted(path.glob("*.md")) if path.is_dir() else []
            result.extend({"name": item.stem, "path": str(item), "content": None, "metadata": {}} for item in paths if item.is_file() and item.suffix.lower() == ".md")
        if isinstance(declared, dict):
            for name, value in declared.items():
                if not isinstance(value, dict):
                    continue
                content = value.get("content")
                source = value.get("source")
                try:
                    path = _inside(root, source) if isinstance(source, str) else None
                except (OSError, ValueError):
                    log.warning("plugin.command_path_outside_root", value=str(source))
                    continue
                result.append({"name": str(name), "path": str(path) if path else None, "content": content if isinstance(content, str) else None, "metadata": value})
        return result

    @staticmethod
    def _legacy_hook_specs(root: Path) -> list[dict[str, Any]]:
        data = _read_json(root / "hooks" / "hooks.json")
        hooks = data.get("hooks")
        return [item for item in hooks if isinstance(item, dict)] if isinstance(hooks, list) else []

    @staticmethod
    def _claude_hook_specs(root: Path, manifest: dict[str, Any]) -> list[dict[str, Any]]:
        from atlas.runtime.hooks import parse_claude_hooks

        configs: list[dict[str, Any]] = []
        seen_paths: set[Path] = set()
        hook_file = root / "hooks" / "hooks.json"
        if hook_file.is_file():
            seen_paths.add(hook_file.resolve())
            configs.append(_read_json(hook_file))
        declared = manifest.get("hooks")
        values = declared if isinstance(declared, list) else [declared]
        for value in values:
            if isinstance(value, dict):
                configs.append(value)
            elif isinstance(value, str):
                try:
                    path = _inside(root, value)
                except (OSError, ValueError):
                    # ``hooks`` is manifest-controlled input; a path outside the
                    # plugin root must never become an executed hook source.
                    log.warning("plugin.hook_path_outside_root", plugin_root=str(root),
                                value=str(value))
                    continue
                if path.is_file() and path.resolve() not in seen_paths:
                    seen_paths.add(path.resolve())
                    configs.append(_read_json(path))
        return [hook for config in configs for hook in parse_claude_hooks(config, source=str(root))]

    @staticmethod
    def _codex_hook_specs(root: Path) -> list[dict[str, Any]]:
        """Translate the supported Codex ``.codex/hooks.json`` subset.

        Atlas exposes equivalent lifecycle points through ``HookBus``. Events
        without an equivalent are ignored rather than attached to a misleading
        hook point.
        """
        event_points = {
            "UserPromptSubmit": "before_model",
            "PreToolUse": "before_tool",
            "PostToolUse": "after_tool",
            "PreCompact": "before_compact",
            "PostCompact": "after_compact",
            "Stop": "agent_stop",
            "SubagentStart": "subagent_start",
            "SubagentStop": "subagent_end",
        }
        data = _read_json(root / ".codex" / "hooks.json")
        hooks = data.get("hooks")
        if not isinstance(hooks, dict):
            return []
        specs: list[dict[str, Any]] = []
        for event, point in event_points.items():
            groups = hooks.get(event)
            if not isinstance(groups, list):
                continue
            for group in groups:
                if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                    continue
                matcher = group.get("matcher")
                matcher = matcher.strip() if isinstance(matcher, str) else ""
                for hook in group["hooks"]:
                    if not isinstance(hook, dict) or hook.get("type") != "command":
                        continue
                    command = hook.get("command")
                    if not isinstance(command, str) or not command.strip():
                        continue
                    expanded = command.replace("${CLAUDE_PLUGIN_ROOT}", root.resolve().as_posix())
                    try:
                        argv = shlex.split(expanded, posix=True)
                    except ValueError:
                        continue
                    if argv:
                        specs.append({"point": point, "command": argv, "matcher": matcher})
        return specs

    @staticmethod
    def _mcp_configs(root: Path, manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
        result = _read_json(root / ".mcp.json").get("mcpServers", {})
        result = dict(result) if isinstance(result, dict) else {}
        declared = manifest.get("mcpServers")
        values = declared if isinstance(declared, list) else [declared]
        for value in values:
            if isinstance(value, dict):
                result.update(value.get("mcpServers", value))
            elif isinstance(value, str):
                try:
                    path = _inside(root, value)
                except (OSError, ValueError):
                    log.warning("plugin.mcp_path_outside_root", plugin_root=str(root),
                                value=str(value))
                    continue
                servers = _read_json(path).get("mcpServers", {}) if path.is_file() else {}
                if isinstance(servers, dict):
                    result.update(servers)
        return {
            str(name): _expand_root(spec, root, manifest)
            for name, spec in result.items() if isinstance(spec, dict)
        }

    def _source_for_root(self, root: Path, manifest: dict[str, Any]) -> dict[str, Any]:
        sources = self._state.get("sources", {})
        if not isinstance(sources, dict):
            return {}
        for key in (root.name, str(manifest.get("name") or root.name)):
            source = sources.get(key)
            if isinstance(source, dict):
                return source
        return {}

    def _effective_manifest_for_root(self, root: Path) -> dict[str, Any]:
        _, base_manifest = _manifest(root)
        return self._effective_manifest(root, base_manifest, self._source_for_root(root, base_manifest))

    @staticmethod
    def _effective_manifest(root: Path, manifest: dict[str, Any], source: Any) -> dict[str, Any]:
        result = dict(manifest)
        if not isinstance(source, dict):
            return result
        entry = source.get("entry")
        if isinstance(entry, dict):
            for field in ("displayName", "description", "author", "homepage", "repository", "license", "keywords",
                          "peerDependencies", "tools", "permissions", "outputStyles", "lspServers"):
                if field in entry:
                    result[field] = entry[field]
            if entry.get("strict") is False:
                for field in ("skills", "commands", "agents", "hooks", "mcpServers"):
                    if field in entry:
                        result[field] = entry[field]
        result["name"] = source.get("plugin_name", result.get("name") or root.name)
        return result

    def enabled_contributions(self, workspace: str | Path | None = None) -> list[dict[str, Any]]:
        """Return source paths and parsed hooks visible in a workspace scope."""
        output: list[dict[str, Any]] = []
        for plugin in self.get_effective_plugins(workspace):
            root = Path(plugin["path"])
            _, base_manifest = _manifest(root)
            source = self._source_for_root(root, base_manifest)
            manifest = self._effective_manifest(root, base_manifest, source)
            try:
                self._require_compatible_manifest(manifest)
            except ValueError:
                continue
            hooks = self._claude_hook_specs(root, manifest)
            for hook in hooks:
                hook["plugin_root"] = str(root)
            command_sources = []
            declared_commands = manifest.get("commands")
            command_values = _path_values(declared_commands) if declared_commands is not None else ["commands"]
            if isinstance(declared_commands, dict):
                command_values = ["commands"]
            for value in command_values:
                try:
                    # ``commands`` is manifest-controlled input; a path outside
                    # the plugin root must not become a command source (and then
                    # a user-visible slash command) for this plugin.
                    path = _inside(root, value)
                except (OSError, ValueError):
                    log.warning(
                        "plugin.command_path_outside_root",
                        plugin=plugin["name"], value=str(value),
                    )
                    continue
                if path.is_dir():
                    command_sources.append(str(path))
                elif path.is_file() and path.suffix.lower() == ".md":
                    command_sources.append(str(path.parent))
            output.append({
                "id": plugin["name"], "name": plugin["name"], "root": str(root),
                "version": plugin["version"], "description": plugin["description"],
                "skills": [str(path) for path in self._component_paths(root, manifest, "skills", root / "skills", directories=True)],
                "commands": self._commands(root, manifest),
                "command_sources": sorted(set(command_sources)),
                "agents": [str(path) for path in self._component_paths(root, manifest, "agents", root / "agents", files=True)],
                "hooks": hooks,
                "mcp_servers": self._mcp_configs(root, manifest),
            })
        return output

    # --- trust, inventory and generation audit -----------------------------
    #
    # Runtime contributions split in two, and only one half can execute code:
    #
    # * text rows (skills, commands, agents) are read and registered, never
    #   executed at load time;
    # * hooks and MCP servers run commands / start transports. Those two are
    #   fail-closed for anything outside the application's bundled plugins and
    #   need a fingerprint-pinned grant from the user-facing trust route.

    def _is_bundled(self, root: Path) -> bool:
        """Whether a plugin root lives in the application's own plugin tree."""
        try:
            resolved = Path(root).resolve()
        except OSError:
            return False
        for base in self._bundled_dirs:
            try:
                resolved.relative_to(Path(base).resolve())
                return True
            except (OSError, ValueError):
                continue
        return False

    def _hook_surface(self, root: Path, manifest: dict[str, Any]) -> list[dict[str, Any]]:
        """Normalize every executable hook declaration for fingerprinting.

        Both engines are included: legacy/Codex hooks are registered on
        ``HookBus``, Claude hooks flow through ``HookStore``. Trust for one
        engine must not survive an edit that changes the other.
        """
        surface: list[dict[str, Any]] = []
        for spec in [*self._legacy_hook_specs(root), *self._codex_hook_specs(root)]:
            command = spec.get("command")
            surface.append({
                "engine": "bus",
                "point": str(spec.get("point") or ""),
                "command": [str(arg) for arg in command] if isinstance(command, list) else [],
                "matcher": str(spec.get("matcher") or ""),
            })
        for spec in self._claude_hook_specs(root, manifest):
            commands = []
            for hook in spec.get("hooks") or []:
                if isinstance(hook, dict) and hook.get("type") == "command":
                    commands.append({
                        "command": str(hook.get("command") or ""),
                        "args": [str(arg) for arg in hook.get("args") or []],
                    })
            surface.append({
                "engine": "claude",
                "event": str(spec.get("event") or ""),
                "matcher": str(spec.get("matcher") or ""),
                "commands": commands,
            })
        return surface

    def _side_effect_fingerprint(self, root: Path, manifest: dict[str, Any]) -> str:
        # A manifest-declared hook/MCP path outside the root must make the
        # *load* fail, never make inventory/trust introspection crash. The
        # unusable declaration is omitted from the fingerprint, so a grant for
        # it cannot later authorize anything the loader would accept.
        try:
            hooks: Any = self._hook_surface(root, manifest)
        except (OSError, ValueError) as exc:
            log.warning("plugin.trust_hook_surface_unreadable", error_type=type(exc).__name__)
            hooks = [{"engine": "unreadable", "error": type(exc).__name__}]
        try:
            mcp: Any = self._mcp_configs(root, manifest)
        except (OSError, ValueError) as exc:
            log.warning("plugin.trust_mcp_surface_unreadable", error_type=type(exc).__name__)
            mcp = {}
        return trust.side_effect_fingerprint(
            version=str(manifest.get("version") or ""),
            hooks=hooks,
            mcp=mcp,
            permissions=manifest.get("permissions"),
        )

    def _trust_decision(
        self, name: str, root: Path, manifest: dict[str, Any],
    ) -> trust.TrustDecision:
        return trust.evaluate(
            self._state, name, bundled=self._is_bundled(root),
            fingerprint=self._side_effect_fingerprint(root, manifest),
        )

    def _manifest_for_root(self, root: Path) -> dict[str, Any]:
        _, base_manifest = _manifest(root)
        return self._effective_manifest(root, base_manifest, self._source_for_root(root, base_manifest))

    def trust_status(self, name: str) -> dict[str, Any]:
        """Current per-kind authorization and the fingerprint it belongs to."""
        plugin = next((item for item in self.discover() if item["name"] == name), None)
        if plugin is None:
            raise KeyError(name)
        root = Path(plugin["path"])
        manifest = self._manifest_for_root(root)
        decision = self._trust_decision(name, root, manifest)
        return {
            "name": name,
            "version": str(manifest.get("version") or plugin["version"]),
            "bundled": self._is_bundled(root),
            **decision.to_dict(),
        }

    def grant_plugin_trust(
        self, name: str, *, fingerprint: str, hooks: bool = False, mcp: bool = False,
    ) -> dict[str, Any]:
        """Record an explicit, fingerprint-pinned grant for hooks and/or MCP.

        The caller must present the fingerprint it reviewed; a value that no
        longer matches the current hook/MCP surface is refused as stale, so a
        concurrent upgrade cannot be approved by an old review. Only the HTTP
        trust route (a real user action) and tests call this; no model tool and
        no install/build approval path can reach it.
        """
        plugin = next((item for item in self.discover() if item["name"] == name), None)
        if plugin is None:
            raise KeyError(name)
        root = Path(plugin["path"])
        manifest = self._manifest_for_root(root)
        current = self._side_effect_fingerprint(root, manifest)
        if not isinstance(fingerprint, str) or fingerprint != current:
            raise ValueError("stale trust fingerprint: the plugin's hook/MCP surface changed")
        record = trust.grant_record(
            fingerprint=current, hooks=hooks, mcp=mcp,
            granted_at=datetime.now(timezone.utc).isoformat(),
            version=str(manifest.get("version") or plugin["version"]),
        )
        self._state.setdefault(trust.TRUST_RECORD_KEY, {})[name] = record
        # An explicit grant supersedes older boolean overrides for those kinds;
        # leaving ``hook_trust[name] = False`` behind would shadow the grant.
        overrides = self._state.get(trust.LEGACY_HOOK_KEY)
        if hooks and isinstance(overrides, dict):
            overrides.pop(name, None)
        overrides = self._state.get(trust.LEGACY_MCP_KEY)
        if mcp and isinstance(overrides, dict):
            overrides.pop(name, None)
        self._save_state()
        return self.trust_status(name)

    def revoke_plugin_trust(
        self, name: str, *, hooks: bool = True, mcp: bool = True,
    ) -> dict[str, Any]:
        """Withdraw the named kinds (all by default) and persist immediately."""
        plugin = next((item for item in self.discover() if item["name"] == name), None)
        if plugin is None:
            raise KeyError(name)
        if not isinstance(hooks, bool) or not isinstance(mcp, bool) or not (hooks or mcp):
            raise ValueError("revoke at least one of hooks or mcp")
        records = self._state.setdefault(trust.TRUST_RECORD_KEY, {})
        remaining = trust.revoke_record(records.get(name), hooks=hooks, mcp=mcp)
        if remaining is None:
            records.pop(name, None)
        else:
            records[name] = remaining
        for key, revoked in ((trust.LEGACY_HOOK_KEY, hooks), (trust.LEGACY_MCP_KEY, mcp)):
            overrides = self._state.get(key)
            if revoked and isinstance(overrides, dict):
                overrides.pop(name, None)
        self._save_state()
        return self.trust_status(name)

    async def apply_trust_state(self, name: str) -> dict[str, Any]:
        """Re-generate one plugin after a grant/revoke, withdrawing immediately.

        A revocation must not wait for the next full reload: the old handlers
        and MCP children are disposed before the new (filtered) generation is
        applied. If the plugin cannot be read at all, the previous generation
        is re-applied with the revoked kinds removed.
        """
        plugin = next((item for item in self.discover() if item["name"] == name), None)
        if plugin is None:
            raise KeyError(name)
        root = Path(plugin["path"])
        manifest = self._manifest_for_root(root)
        loaded = self._loaded.get(name)
        previous = loaded.get("generation") if isinstance(loaded, dict) else None
        decision = self._trust_decision(name, root, manifest)
        if not plugin["enabled"] and previous is None:
            # Trust can be recorded for a disabled plugin, but nothing may be
            # applied until the user enables it; otherwise a grant would work
            # as a side door around the disable switch.
            return {"ok": True, "name": name, "disabled": True,
                    "trust": decision.to_dict(), "released": {}, "loaded": None}
        released = await self._forget_plugin(
            name, capabilities=self._wiring.get("capabilities"),
            hook_bus=self._wiring.get("hook_bus"),
        )
        self._loaded.pop(name, None)
        try:
            plan = self._build_plan(root, manifest, name, decision)
        except (OSError, UnicodeError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            plan = None
            error = f"{type(exc).__name__}: {exc}"
        else:
            error = ""
        if plan is None:
            if previous is None:
                self._set_phase(name, "failed", error)
                return {"ok": False, "name": name, "error": error,
                        "trust": decision.to_dict(), "released": released.to_dict()}
            plan = self._filter_plan(previous, decision)
        try:
            loaded = await self._apply_plan(
                plan, hook_bus=self._wiring.get("hook_bus"),
                mcp_client=self._wiring.get("mcp_client"),
                capabilities=self._wiring.get("capabilities"),
            )
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, ImportError, AssertionError) as exc:  # noqa: BLE001
            detail = f"{type(exc).__name__}: {exc}"
            if previous is not None and plan is not previous:
                try:
                    restored = await self._apply_plan(
                        self._filter_plan(previous, decision),
                        hook_bus=self._wiring.get("hook_bus"),
                        mcp_client=self._wiring.get("mcp_client"),
                        capabilities=self._wiring.get("capabilities"),
                    )
                    self._loaded[name] = restored
                    self._set_phase(name, "active", f"trust apply failed; previous generation restored: {detail}")
                except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, ImportError, AssertionError):
                    self._set_phase(name, "failed", detail)
            else:
                self._set_phase(name, "failed", detail)
            return {"ok": False, "name": name, "error": detail,
                    "trust": decision.to_dict(), "released": released.to_dict()}
        self._loaded[name] = loaded
        self._set_phase(name, "active")
        return {
            "ok": not error, "name": name, "error": error or None,
            "trust": decision.to_dict(), "released": released.to_dict(),
            "loaded": loaded,
        }

    @staticmethod
    def _filter_plan(plan: _ContributionPlan, decision: trust.TrustDecision) -> _ContributionPlan:
        return dataclasses.replace(
            plan,
            hooks=plan.hooks if decision.hooks else (),
            mcp=plan.mcp if decision.mcp else (),
            trust=decision,
        )

    def _set_phase(self, name: str, phase: str | None, diagnostic: str = "") -> None:
        if phase is None:
            self._phases.pop(name, None)
            self._diagnostics.pop(name, None)
            return
        self._phases[name] = phase
        if diagnostic:
            self._diagnostics[name] = diagnostic
        elif phase in {"active", "pending"}:
            self._diagnostics.pop(name, None)

    def inventory(self) -> dict[str, Any]:
        """Stable inventory snapshot (DSH ``PluginInventorySnapshot`` shape).

        Reads the loader's current state on every call — no second lifecycle
        cache. Beyond DSH's ``entryId/moduleName/enabled/fiberPhase/diagnostic``
        each entry carries Atlas facts the desktop already asks for: version,
        source, install target, trust, contribution counts (declared vs loaded)
        and capability groups. ``managementAvailable`` mirrors the presence of
        the runtime that answered this call.
        """
        entries: list[dict[str, Any]] = []
        for plugin in sorted(self.discover(), key=lambda item: str(item.get("name") or "")):
            name = str(plugin["name"])
            root = Path(plugin["path"])
            manifest = self._manifest_for_root(root)
            loaded = self._loaded.get(name) if plugin["enabled"] else None
            decision = self._trust_decision(name, root, manifest)
            declared = {
                "skills": len(plugin.get("skills") or []),
                "commands": len(plugin.get("commands") or []),
                "agents": len(plugin.get("agents") or []),
                "hooks": int(plugin.get("hooks") or 0),
                "mcp": len(plugin.get("mcp_servers") or []),
                **_declared_only_counts(root, manifest),
            }
            loaded_counts = (
                dict(loaded.get("contributions") or {}) if isinstance(loaded, dict) else {}
            )
            entries.append({
                "entryId": f"plugin:{name}",
                "moduleName": str(root),
                "meta": {
                    "title": plugin.get("display_name") or name,
                    "description": plugin.get("description") or "",
                },
                "enabled": bool(plugin["enabled"]),
                "fiberPhase": self._phases.get(name),
                "diagnostic": self._diagnostics.get(name),
                # Atlas extensions
                "name": name,
                "version": str(plugin["version"]),
                "source": plugin.get("source"),
                "installed": bool(plugin.get("installed")),
                "loaded": isinstance(loaded, dict),
                "trust": decision.to_dict(),
                "contributions": {"declared": declared, "loaded": loaded_counts},
                "capabilityGroups": plugin.get("capability_groups") or [],
                "compatibility": plugin.get("compatibility"),
                "updateAvailable": bool(plugin.get("update_available")),
                "disposer": self._release_reports.get(name),
            })
        return {
            "managementAvailable": True,
            "snapshotVersion": 1,
            "generatedAt": datetime.now(timezone.utc).isoformat(),
            "entries": entries,
        }

    def _installed_base(self) -> Path:
        return self._dirs[-1] if self._dirs else Path("data") / "plugins"

    @staticmethod
    def _rmtree(path: Path) -> None:
        """rmtree that clears git's read-only object bits (required on Windows).

        A live handle makes Windows refuse the delete (WinError 32) or a parent
        rename (WinError 5). Retrying keeps a transient scan from turning a
        completed install into a rollback.
        """
        def _force(func, item, _exc):
            os.chmod(item, stat.S_IWRITE)
            func(item)

        def remove() -> None:
            # ``onexc`` replaced ``onerror`` in 3.12; Atlas runs on 3.11 (see the
            # requires-python floor in pyproject.toml), where passing it raises
            # TypeError and an upgrade can never remove the old install.
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=_force)
            else:
                shutil.rmtree(path, onerror=_force)

        _retry_fs(remove)

    @staticmethod
    def _rmtree_quiet(path: Path) -> None:
        """Best-effort cleanup: never let a stale handle change the terminal state."""
        try:
            if not path.exists():
                return
            PluginRuntime._rmtree(path)
        except FileNotFoundError:
            return
        except OSError as exc:
            log.warning(
                "plugin.cleanup_deferred",
                path=str(path), error=type(exc).__name__,
                winerror=getattr(exc, "winerror", None),
            )

    @staticmethod
    def _copy_tree(source: Path, destination: Path, *, ignore: Any = None) -> None:
        """copytree with a clean destination on every retry."""
        def copy() -> None:
            if os.path.lexists(_long_path(destination)):
                PluginRuntime._rmtree(destination)
            shutil.copytree(_long_path(source), _long_path(destination), ignore=ignore)

        _retry_fs(copy)

    @staticmethod
    def _replace_path(source: Path, target: Path) -> None:
        """Rename with retries so a momentary reader does not abort the swap."""
        _retry_fs(lambda: Path(_long_path(source)).replace(_long_path(target)))

    @staticmethod
    def _copy_replace(source: Path, target: Path, *, previous: Path | None = None) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        incoming = target.with_name(
            target.name + ".incoming" if target.name.startswith(".")
            else f".{target.name}.incoming",
        )
        # Dot-prefixed so a deferred cleanup is never discovered as a plugin.
        backup = target.with_name(f".{target.name}.previous")
        PluginRuntime._rmtree_quiet(incoming)
        if backup.exists():
            # A crash after the swap leaves the only complete copy in
            # ``.previous``. Restore it instead of deleting the last version.
            if target.exists():
                PluginRuntime._rmtree_quiet(backup)
            else:
                PluginRuntime._replace_path(backup, target)
        # Installed copies are deploy snapshots; history stays in the checkout.
        PluginRuntime._copy_tree(source, incoming, ignore=shutil.ignore_patterns(".git"))
        # Lift the existing patch layer out of the directory that is about to be
        # deleted. Without this an upgrade silently deletes every local edit —
        # the shipped file is replaced, so ``reload`` cannot recover it either.
        soup = None
        previous_root = previous if previous is not None and os.path.lexists(
            _long_path(previous),
        ) else target
        if os.path.lexists(_long_path(previous_root)):
            carried = patch_layer.carry_over(
                Path(_long_path(previous_root)), Path(_long_path(incoming)),
            )
            if carried["had_patches"]:
                soup = carried
# Swap by rename, never by deleting the old tree first: while a Windows
        # reader holds a file open the rename fails and the old install stays
        # complete and readable, and the call can be retried safely.
        moved_old = False
        try:
            if os.path.lexists(_long_path(target)):
                PluginRuntime._replace_path(target, backup)
                moved_old = True
            PluginRuntime._replace_path(incoming, target)
        except Exception:
            if moved_old and os.path.lexists(_long_path(backup)):
                PluginRuntime._replace_path(backup, target)
            raise
        finally:
            PluginRuntime._rmtree_quiet(incoming)
        if moved_old and os.path.lexists(_long_path(backup)):
            PluginRuntime._rmtree_quiet(backup)
        if soup is not None:
            # New files have landed; copy the patches back over them.
            reapplied = patch_layer.reapply(Path(_long_path(target)))
            log.info(
                "plugin.patches_carried",
                path=str(target), carried=soup["carried"], applied=reapplied["count"],
            )

    @staticmethod
    def _run_git_with_retry(args: list[str], *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
        """Retry transient remote Git operations twice without echoing credentialed URLs."""
        # Git for Windows parses file:///C:/... as /C:/... when launched from a
        # Git Bash process that exports MSYS_NO_PATHCONV=1. That switch is for
        # MSYS argument rewriting, not for native git.exe; inheriting it breaks
        # local plugin sources while ordinary path arguments still appear valid.
        git_env = os.environ.copy()
        git_env.pop("MSYS_NO_PATHCONV", None)
        for attempt in range(len(_GIT_RETRY_DELAYS) + 1):
            try:
                return subprocess.run(args, check=True, capture_output=True, text=True,
                                      encoding="utf-8", errors="replace", timeout=timeout,
                                      env=git_env)
            except (OSError, subprocess.SubprocessError) as exc:
                if attempt == len(_GIT_RETRY_DELAYS):
                    raise ValueError(
                        f"Git 来源访问失败（已重试 2 次，{type(exc).__name__}）。请检查网络、代理或仓库权限。"
                    ) from exc
                time.sleep(_GIT_RETRY_DELAYS[attempt])
        raise AssertionError("unreachable")

    @staticmethod
    def _git_clone(url: str, target: Path, ref: str | None = None) -> None:
        PluginRuntime._validate_install_spec(str(url), "git")
        target.parent.mkdir(parents=True, exist_ok=True)
        args = ["git", "clone", "--depth", "1"]
        if ref:
            args.extend(["--branch", ref])
        args.extend([url, str(target)])
        PluginRuntime._run_git_with_retry(args, timeout=180)

    def _mutation_name_for_source(self, source: str | Path) -> str:
        source_root = self._plugin_root(Path(source))
        if source_root is None:
            raise ValueError(f"no plugin.json or plugin components found under {source}")
        manifest = self._effective_manifest_for_root(source_root)
        return str(manifest.get("name") or source_root.name)

    @_serializes_plugin_mutation(lambda self, source: self._mutation_name_for_source(source))
    def install_local(self, source: str | Path) -> dict[str, Any]:
        """Install a local plugin through a validated generation swap.

        The source is copied into a hidden staging directory next to the
        installed target, validated there (manifest and components only — no
        plugin code is imported), and only then renamed over the target. A bad
        package leaves the previous generation byte-for-byte intact, and a
        local patch layer is carried into staging before the swap so an upgrade
        keeps the user's edits.
        """
        source_root = self._plugin_root(Path(source))
        if source_root is None:
            raise ValueError(f"no plugin.json or plugin components found under {source}")
        manifest = self._effective_manifest_for_root(source_root)
        self._require_compatible_manifest(manifest)
        name = str(manifest.get("name") or source_root.name)
        # Installed layout convention: keep the source directory name; the
        # manifest name is only the plugin identity in state/discovery.
        target = self._installed_base() / source_root.name
        try:
            validate_plugin_name(target.name)
        except ValueError as exc:
            raise ValueError(
                f"plugin directory name {target.name!r} cannot be published: {exc}"
            ) from exc
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = target.parent / f".{target.name}.staging-{uuid.uuid4().hex[:12]}"
        carried: dict[str, Any] | None = None
        try:
            self._copy_tree(source_root, staging, ignore=shutil.ignore_patterns(".git"))
            if target.exists():
                # Lift the patch layer out of the tree that is about to be
                # replaced; ``_copy_replace`` used to do this inline.
                carried = patch_layer.carry_over(target, staging)
            published = publish_generation(
                staging, target, name=target.name,
                validate=lambda staged: self._validate_staged_plugin(
                    staged, plugin_name=name,
                ),
            )
        except PluginInstallRollback as exc:
            raise ValueError(str(exc)) from exc
        finally:
            if staging.exists():
                PluginRuntime._rmtree_quiet(staging)
        if carried is not None and carried.get("had_patches"):
            reapplied = patch_layer.reapply(target)
            log.info(
                "plugin.patches_carried",
                path=str(target), carried=carried["carried"], applied=reapplied["count"],
            )
        self._state.setdefault("sources", {})[name] = {"source": "local", "path": str(Path(source_root).resolve())}
        self._save_state()
        return {
            "name": name,
            "path": str(target),
            "generation": published.generation,
        }

    def _validate_staged_plugin(self, staging: Path, *, plugin_name: str) -> None:
        """Refuse a staged generation that ``validate`` rejects.

        ``plugin_name`` pins the identity to the one the install will record
        (manifest name, falling back to the directory name): staging itself is
        dot-prefixed and must never become the identity used in diagnostics or
        the self-conflict check. Unsupported hook points/events are tolerated
        here: the loader filters those entries out instead of executing them,
        so they cannot make an otherwise installable package unusable. Every
        other error blocks.
        """
        validation = self.validate(staging, source_record={"plugin_name": plugin_name})
        blocking = [
            item for item in validation.get("diagnostics", ())
            if item.get("severity") == "error"
            and item.get("code") not in _STAGING_TOLERATED_CODES
        ]
        if not blocking:
            return
        detail = "; ".join(
            f"{item.get('code')}: {item.get('message')}" for item in blocking[:5]
        )
        raise PluginInstallRollback(
            f"插件清单校验未通过，安装已回滚：{detail}",
            reason="validation-failed",
        )

    def add_marketplace(self, source: str | Path, *, name: str | None = None, ref: str | None = None) -> dict[str, Any]:
        """Register a marketplace after validating the catalog it ships.

        Both catalog formats are accepted: Claude/Atlas ``marketplace.json``
        and DSH's format-1 ``index.json``. A malformed format-1 index is
        refused outright (it declares installable versions); a Claude catalog
        with per-entry problems is registered with diagnostics, because Atlas
        has always treated those entries as best-effort.
        """
        source_path = Path(source).expanduser()
        slug = name or source_path.name.removesuffix(".git") or "marketplace"
        target = self._installed_base() / ".marketplaces" / slug
        if source_path.exists():
            root = self._marketplace_root(source_path)
            if root is None:
                raise ValueError(f"no marketplace.json found under {source}")
            record = {"type": "local", "source": str(root.resolve()), "path": str(root.resolve())}
        else:
            if target.exists():
                PluginRuntime._rmtree(target)
            self._git_clone(str(source), target, ref)
            root = self._marketplace_root(target)
            if root is None:
                raise ValueError(f"no marketplace.json found in {source}")
            record = {"type": "git", "source": str(source), "path": str(root.resolve()), "ref": ref}
        documents = market_index.load_marketplace_documents(root)
        if documents["dshIndex"] is None:
            index_path = next((root / item for item in market_index.MARKET_INDEX_NAMES if (root / item).is_file()), None)
            if index_path is not None:
                first = next(
                    (item for item in documents["diagnostics"] if item.get("path")),
                    {"message": "invalid market index"},
                )
                raise ValueError(
                    f"market index {index_path.name} is invalid: "
                    f"{first.get('path')} {first.get('message') or first.get('reason')}"
                )
        if documents["claude"] is None and documents["dshIndex"] is None:
            catalog_error = next(
                (item for item in documents["diagnostics"]
                 if str(item.get("path")) in {"$", "$.plugins"}),
                {"message": "no valid marketplace.json or index.json"},
            )
            raise ValueError(
                f"marketplace catalog is invalid: {catalog_error.get('message')}"
            )
        catalog = documents["claude"] or {"name": "", "plugins": [], "diagnostics": []}
        market_name = str(name or catalog.get("name") or slug)
        entry_diagnostics = [
            item for item in catalog.get("diagnostics") or []
            if item.get("severity") == "error"
        ]
        record.update({
            "name": market_name,
            # An explicit add by the user is the trust decision for this index;
            # installs from an untrusted/revoked record are refused.
            "trust": "explicit",
            "indexFormat": (
                market_index.FORMAT_CLAUDE
                if documents["dshIndex"] is None
                else (
                    f"{market_index.FORMAT_CLAUDE}+{market_index.FORMAT_DSH}"
                    if catalog else market_index.FORMAT_DSH
                )
            ),
            "indexDiagnostics": entry_diagnostics,
            "indexValidation": "valid" if not entry_diagnostics else "warnings",
            "validatedAt": datetime.now(timezone.utc).isoformat(),
        })
        self._state.setdefault("marketplaces", {})[market_name] = record
        self._save_state()
        plugins = market_index.marketplace_rows(documents, market_name, trusted=True)
        return {
            "name": market_name,
            "path": str(root),
            "plugins": len(plugins),
            "indexFormat": record["indexFormat"],
            "trusted": True,
            "diagnostics": entry_diagnostics,
        }

    def list_marketplaces(self) -> list[dict[str, Any]]:
        return [dict(record) for _name, record in sorted(self._state.get("marketplaces", {}).items())]

    def remove_marketplace(self, name: str, *, uninstall_plugins: bool = False) -> dict[str, Any]:
        """Remove one registered marketplace source.

        Installed plugins are kept by default because they may still be enabled
        in other workspaces; callers that explicitly want a clean removal pass
        ``uninstall_plugins=True``. Other marketplaces and their plugins are
        untouched.
        """
        record = self._state.get("marketplaces", {}).get(name)
        if not isinstance(record, dict):
            raise KeyError(name)
        removed_plugins: list[str] = []
        if uninstall_plugins:
            for plugin_name, source in list(self._state.get("sources", {}).items()):
                if source.get("source") == "marketplace" and source.get("marketplace") == name:
                    if self.uninstall(plugin_name):
                        removed_plugins.append(plugin_name)
        if record.get("type") == "git":
            checkout = Path(str(record.get("path") or ""))
            if checkout.exists():
                PluginRuntime._rmtree(checkout)
        self._state.get("marketplaces", {}).pop(name, None)
        self._save_state()
        return {"name": name, "removed": True, "uninstalled": removed_plugins}

    @staticmethod
    def _marketplace_root(path: Path) -> Path | None:
        """A directory carrying either catalog format is a marketplace root."""
        names = (*MARKETPLACE_NAMES, *market_index.MARKET_INDEX_NAMES)
        if any((path / item).is_file() for item in names):
            return path
        if path.is_dir():
            for child in sorted(path.iterdir()):
                if child.is_dir() and any((child / item).is_file() for item in names):
                    return child
        return None

    def _marketplace_documents(self, record: dict[str, Any]) -> dict[str, Any]:
        root = Path(record.get("path") or "")
        if not root.is_dir():
            raise ValueError("marketplace path is missing")
        return market_index.load_marketplace_documents(root)

    @staticmethod
    def _marketplace_trusted(record: dict[str, Any]) -> bool:
        return str(record.get("trust") or "legacy") in {"explicit", "legacy", "bundled"}

    def market_index_status(self, marketplace: str) -> dict[str, Any]:
        """Validated index facts for one registered marketplace."""
        record = self._state.get("marketplaces", {}).get(marketplace)
        if not isinstance(record, dict):
            raise KeyError(marketplace)
        documents = self._marketplace_documents(record)
        rows = market_index.marketplace_rows(
            documents, marketplace, trusted=self._marketplace_trusted(record),
        )
        return {
            "name": marketplace,
            "path": record.get("path"),
            "type": record.get("type"),
            "trusted": self._marketplace_trusted(record),
            "trust": str(record.get("trust") or "legacy"),
            "indexFormat": record.get("indexFormat") or (
                market_index.FORMAT_DSH if documents["dshIndex"] is not None
                else market_index.FORMAT_CLAUDE if documents["claude"] is not None
                else market_index.FORMAT_NONE
            ),
            "plugins": len(rows),
            "diagnostics": list(documents["diagnostics"]),
            "valid": not any(
                item.get("severity") == "error" for item in documents["diagnostics"]
            ),
        }

    def list_marketplace_plugins(self, marketplace: str) -> list[dict[str, Any]]:
        """Listing rows from the Claude catalog and/or the DSH format-1 index."""
        record = self._state.get("marketplaces", {}).get(marketplace)
        if not isinstance(record, dict):
            raise KeyError(marketplace)
        documents = self._marketplace_documents(record)
        return market_index.marketplace_rows(
            documents, marketplace, trusted=self._marketplace_trusted(record),
        )

    @staticmethod
    def _github_url(repo: str) -> str:
        return f"https://github.com/{repo.removesuffix('.git')}.git"

    def _resolve_plugin_source(self, record: dict[str, Any], entry: dict[str, Any]) -> tuple[Path | None, str | None, str | None, str | None]:
        if entry.get("installable") is False:
            raise ValueError(
                str(entry.get("installReason")
                    or "market entry has a pinned source this route does not apply")
            )
        market_root = Path(record["path"])
        source = entry.get("source")
        if isinstance(source, str):
            path = market_root / source
            return (path if path.is_dir() else None, None, None, str(path))
        if not isinstance(source, dict):
            raise ValueError("unsupported plugin source")
        kind = source.get("source")
        ref = source.get("ref")
        if kind == "github":
            url = self._github_url(str(source["repo"]))
            return None, url, str(ref) if ref else None, None
        if kind == "url":
            return None, str(source["url"]), str(ref) if ref else None, None
        if kind == "git-subdir":
            return None, str(source["url"]), str(ref) if ref else None, str(source["path"])
        raise ValueError(f"unsupported plugin source type: {kind}")

    @_serializes_plugin_mutation(lambda self, marketplace, plugin_name: plugin_name)
    def install_marketplace_plugin(self, marketplace: str, plugin_name: str) -> dict[str, Any]:
        record = self._state.get("marketplaces", {}).get(marketplace)
        if not isinstance(record, dict):
            raise KeyError(marketplace)
        if not self._marketplace_trusted(record):
            raise ValueError(f"marketplace index is not trusted: {marketplace}")
        entry = next((item for item in self.list_marketplace_plugins(marketplace) if item.get("name") == plugin_name), None)
        if entry is None:
            raise KeyError(plugin_name)
        if entry.get("installable") is False:
            raise ValueError(
                f"market entry {plugin_name} cannot be installed by this route: "
                f"{entry.get('installReason') or 'unsupported pinned source'}"
            )
        local, url, ref, subdir = self._resolve_plugin_source(record, entry)
        target = self._installed_base() / plugin_name
        source_record: dict[str, Any] = {
            "source": "marketplace", "marketplace": marketplace,
            "plugin_source": entry.get("source"), "entry": entry,
            "plugin_name": plugin_name,
        }
        if local is not None:
            if self._plugin_root(local) is None:
                raise ValueError(f"plugin path not found: {local}")
            plugin_root = self._plugin_root(local)
            _, manifest = _manifest(plugin_root)
            manifest = self._effective_manifest(plugin_root, manifest, source_record)
            self._require_compatible_manifest(manifest)
            self._copy_replace(plugin_root, target)
        else:
            clone = self._installed_base() / ".sources" / plugin_name
            if clone.exists():
                PluginRuntime._rmtree(clone)
            self._git_clone(str(url), clone, ref)
            plugin_root = clone / subdir if subdir else clone
            plugin_root = self._plugin_root(plugin_root)
            if plugin_root is None:
                raise ValueError(f"plugin manifest/components not found in {url}")
            _, manifest = _manifest(plugin_root)
            manifest = self._effective_manifest(plugin_root, manifest, source_record)
            self._require_compatible_manifest(manifest)
            self._copy_replace(plugin_root, target)
            source_record["checkout"] = str(clone)
            source_record["subdir"] = subdir
            source_record["ref"] = ref
        source_record.update({"plugin_name": plugin_name, "entry": entry})
        self._state.setdefault("sources", {})[plugin_name] = source_record
        self._enabled.setdefault(plugin_name, entry.get("defaultEnabled", True) is not False)
        self._save_state()
        return {"name": plugin_name, "path": str(target), "marketplace": marketplace}

    @_serializes_plugin_mutation(lambda self, url, *, name=None, ref=None, subdir=None:
                                 _plugin_name(name or Path(url.rstrip("/")).name.removesuffix(".git")))
    def install_git(self, url: str, *, name: str | None = None, ref: str | None = None, subdir: str | None = None) -> dict[str, Any]:
        plugin_name = _plugin_name(name or Path(url.rstrip("/")).name.removesuffix(".git"))
        clone = self._installed_base() / ".sources" / plugin_name
        if clone.exists():
            PluginRuntime._rmtree(clone)
        self._git_clone(url, clone, ref)
        root = self._plugin_root(clone / subdir if subdir else clone)
        if root is None:
            raise ValueError(f"plugin manifest/components not found in {url}")
        _, manifest = _manifest(root)
        self._require_compatible_manifest(manifest)
        target = self._installed_base() / plugin_name
        self._copy_replace(root, target)
        self._state.setdefault("sources", {})[plugin_name] = {"source": "git", "plugin_name": plugin_name, "url": url, "ref": ref, "subdir": subdir, "checkout": str(clone)}
        self._save_state()
        return {"name": plugin_name, "path": str(target)}

    def install(self, source: str | Path, *, name: str | None = None, ref: str | None = None) -> dict[str, Any]:
        path = Path(source).expanduser()
        if path.exists():
            if self._marketplace_root(path):
                return self.add_marketplace(path, name=name, ref=ref)
            return self.install_local(path)
        if str(source).startswith(("https://", "http://", "ssh://", "git@")):
            return self.install_git(str(source), name=name, ref=ref)
        if "/" in str(source) and ":" not in str(source):
            return self.install_git(self._github_url(str(source)), name=name, ref=ref)
        raise ValueError(f"unsupported plugin source: {source}")

    @_serializes_plugin_mutation(lambda self, name, enabled, **_kwargs: name)
    async def set_enabled(
        self, name: str, enabled: bool, *, workspace: str | Path | None = None,
    ) -> bool:
        """Record the toggle and, when disabling, actually withdraw the plugin.

        Popping ``_loaded`` only forgets the Python-side record. The capabilities
        and hook handlers the plugin registered live in shared registries owned by
        the agent, so without this the plugin keeps working after it has been
        switched off — the exact opposite of what the switch promises. The
        registries are reached through the wiring captured by the last
        ``load_all``, which is the only handle this object has on them.
        """
        if enabled:
            plugin = next((item for item in self.discover() if item["name"] == name), None)
            if plugin is None:
                raise ValueError(f"plugin not found: {name}")
            manifest = self._effective_manifest_for_root(Path(plugin["path"]))
            self._require_compatible_manifest(manifest)
        if workspace is None:
            self._enabled[name] = enabled
            self._save_state()
        else:
            key = self._workspace_state_key(workspace)
            self._state.setdefault("workspace_enabled", {}).setdefault(key, {})[name] = bool(enabled)
            self._save_state()
            # Contributions are currently process-wide. Keep a workspace
            # override declarative and never reload shared registries here.
            return True
        if enabled:
            # The next load_all is what actually applies contributions; the
            # phase makes that waiting state visible in the inventory.
            self._set_phase(name, "pending")
        else:
            await self._forget_plugin(
                name,
                capabilities=self._wiring.get("capabilities"),
                hook_bus=self._wiring.get("hook_bus"),
            )
            self._loaded.pop(name, None)
            self._disposers.pop(name, None)
        return True

    def inherit_enabled(self, name: str, workspace: str | Path) -> bool:
        """Remove one workspace override so it follows the user setting again."""
        key = self._workspace_state_key(workspace)
        all_overrides = self._state.setdefault("workspace_enabled", {})
        overrides = all_overrides.get(key)
        if isinstance(overrides, dict):
            overrides.pop(name, None)
            if not overrides:
                all_overrides.pop(key, None)
            self._save_state()
        return True

    # --- patch layer -------------------------------------------------------
    #
    # These four are the whole public surface of ``patch_layer`` at runtime
    # level. They exist because an installed plugin is a deploy snapshot that
    # gets replaced wholesale on upgrade, so the only durable place for a local
    # tweak is a patch directory that ``_copy_replace`` knows to carry over.

    def _root_for(self, name: str) -> Path:
        """Resolve a plugin name to its root, or raise ``KeyError``."""
        plugin = next((item for item in self.discover() if item["name"] == name), None)
        if plugin is None:
            raise KeyError(name)
        return Path(plugin["path"])

    def list_patches(self, name: str) -> dict[str, Any]:
        """Every local override installed on this plugin."""
        return patch_layer.list_patches(self._root_for(name))

    def patch_file(self, name: str, relative: str, content: str, *, note: str = "") -> dict[str, Any]:
        """Store a local edit as a patch, leaving the shipped file recoverable."""
        return patch_layer.write(self._root_for(name), relative, content, note=note)

    def revert_patch(self, name: str, relative: str | None = None) -> dict[str, Any]:
        """Drop one override, or all of them when ``relative`` is omitted."""
        root = self._root_for(name)
        if relative is None:
            return patch_layer.revert_all(root)
        return patch_layer.revert(root, relative)

    def effective_text(self, name: str, relative: str) -> str:
        """Read a plugin file with any patch applied."""
        return patch_layer.effective_text(self._root_for(name), relative)

    @_serializes_plugin_mutation(lambda self, name: name)
    def uninstall(self, name: str) -> bool:
        """Remove a plugin's files and state, disposing its generation first.

        A hook closure whose script file was just deleted, or an MCP child
        whose working directory vanished, must not stay registered until the
        next full reload. Async HTTP callers use :meth:`uninstall_plugin` so
        the disconnect runs on the server's own loop; this synchronous form
        drains what it can and is otherwise the filesystem operation.
        """
        plugin = next((item for item in self.discover() if item["name"] == name), None)
        if plugin is None:
            return False
        root = Path(plugin["path"])
        stack = self._disposers.pop(name, None)
        report = _ReleaseReport()
        if stack is not None:
            report.released = stack.dispose_sync()
            report.failed = dict(stack.report().get("failed") or {})
        capabilities = self._wiring.get("capabilities")
        if capabilities is not None and hasattr(capabilities, "unregister_source"):
            removed = capabilities.unregister_source(f"plugin:{name}")
            if removed:
                report.fallback["capabilities"] = int(removed)
        hook_bus = self._wiring.get("hook_bus")
        if hook_bus is not None and hasattr(hook_bus, "forget_owner"):
            removed = hook_bus.forget_owner(f"plugin:{name}")
            if removed:
                report.fallback["hooks"] = int(removed)
        if report.released or report.failed or report.fallback:
            self._release_reports[name] = report.to_dict()
        if root.parent.resolve() == self._installed_base().resolve():
            PluginRuntime._rmtree(root)
        source = self._state.get("sources", {}).pop(name, {})
        checkout = source.get("checkout") if isinstance(source, dict) else None
        if checkout and Path(checkout).exists():
            PluginRuntime._rmtree(Path(checkout))
        # A removed plugin must not keep an approval that could authorize a
        # later plugin of the same name; the grant is fingerprint-pinned but a
        # reinstall at the same version would otherwise inherit it silently.
        records = self._state.get(trust.TRUST_RECORD_KEY)
        if isinstance(records, dict):
            records.pop(name, None)
        for key in (trust.LEGACY_HOOK_KEY, trust.LEGACY_MCP_KEY):
            overrides = self._state.get(key)
            if isinstance(overrides, dict):
                overrides.pop(name, None)
        self._enabled.pop(name, None)
        self._loaded.pop(name, None)
        self._phases.pop(name, None)
        self._diagnostics.pop(name, None)
        self._save_state()
        return True

    @_serializes_plugin_mutation(lambda self, name: name)
    async def uninstall_plugin(self, name: str) -> bool:
        """Uninstall on the runtime's loop, releasing async side effects first."""
        plugin = next((item for item in self.discover() if item["name"] == name), None)
        if plugin is None:
            return False
        await self._forget_plugin(
            name, capabilities=self._wiring.get("capabilities"),
            hook_bus=self._wiring.get("hook_bus"),
        )
        self._loaded.pop(name, None)
        return await asyncio.to_thread(self.uninstall, name)

    @staticmethod
    def _git_repo(path: Path) -> Path | None:
        repo = Path(path)
        while repo != repo.parent:
            if (repo / ".git").exists():
                return repo
            repo = repo.parent
        return None

    def _git_update_available(self, path: Path) -> bool:
        """True when the checkout's upstream advanced past local HEAD. Failures mean no update."""
        repo = self._git_repo(path)
        if repo is None:
            return False
        try:
            self._run_git_with_retry(["git", "-C", str(repo), "fetch", "--quiet"])
            head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.strip()
            upstream = subprocess.run(["git", "-C", str(repo), "rev-parse", "@{upstream}"], check=True, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.strip()
            for source in self._state.get("sources", {}).values():
                if isinstance(source, dict) and source.get("checkout") and Path(source["checkout"]) == path:
                    source.pop("update_error", None)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            source_error = (f"Git 来源更新检查失败（已重试 2 次）：{exc}" if isinstance(exc, ValueError)
                            else "Git 来源更新检查失败：本地仓库状态无法读取。")
            for source in self._state.get("sources", {}).values():
                if isinstance(source, dict) and source.get("checkout") and Path(source["checkout"]) == path:
                    source["update_error"] = source_error
            return False
        return bool(head) and bool(upstream) and head != upstream

    def check_updates(self, name: str | None = None) -> dict[str, bool]:
        """Refresh ``update_available`` in state for git/marketplace-sourced plugins.

        Local-directory plugins have no remote to compare and are skipped.
        """
        results: dict[str, bool] = {}
        sources = self._state.get("sources", {})
        for plugin_name, source in sources.items():
            if not isinstance(source, dict):
                continue
            if name is not None and plugin_name != name:
                continue
            if source.get("source") == "git":
                checkout = source.get("checkout")
                available = self._git_update_available(Path(checkout)) if checkout else False
            elif source.get("source") == "marketplace":
                record = self._state.get("marketplaces", {}).get(source.get("marketplace"))
                checkout = source.get("checkout") or (
                    record.get("path") if isinstance(record, dict) and record.get("type") == "git" else None
                )
                available = self._git_update_available(Path(checkout)) if checkout else False
            else:
                continue
            source["update_available"] = available
            results[plugin_name] = available
        self._save_state()
        return results

    def update_marketplace(self, name: str) -> dict[str, Any]:
        record = self._state.get("marketplaces", {}).get(name)
        if not isinstance(record, dict):
            raise KeyError(name)
        if record["type"] == "local":
            return {"name": name, "updated": False, "reason": "local"}
        repo = self._git_repo(Path(record["path"]))
        if repo is None:
            raise ValueError(f"marketplace checkout is not a git repository: {name}")
        self._run_git_with_retry(["git", "-C", str(repo), "pull", "--ff-only"])
        record["path"] = str(self._marketplace_root(repo) or repo)
        self._save_state()
        return {"name": name, "updated": True}

    @_serializes_plugin_mutation(lambda self, name: name)
    def update(self, name: str) -> dict[str, Any]:
        before = next((item for item in self.discover() if item["name"] == name), None)
        previous_version = str(before["version"]) if before else ""
        result: dict[str, Any]
        source = self._state.get("sources", {}).get(name, {})
        if source.get("source") == "local":
            path = Path(source["path"])
            result = self.install_local(path)
            self._state["sources"][name] = source
            self._save_state()
        elif source.get("source") == "marketplace":
            self.update_marketplace(source["marketplace"])
            result = self.install_marketplace_plugin(source["marketplace"], name)
            self._enabled[name] = self._enabled.get(name, True)
            self._save_state()
        elif source.get("source") == "git":
            checkout = Path(source["checkout"])
            self._run_git_with_retry(["git", "-C", str(checkout), "pull", "--ff-only"])
            root = self._plugin_root(checkout / source["subdir"] if source.get("subdir") else checkout)
            if root is None:
                raise ValueError(f"plugin components missing after update: {name}")
            _, manifest = _manifest(root)
            self._require_compatible_manifest(manifest)
            target = self._installed_base() / name
            self._copy_replace(root, target)
            source["update_available"] = False
            self._save_state()
            result = {"name": name, "path": str(target)}
        else:
            raise ValueError(f"plugin has no update source: {name}")
        after = next((item for item in self.discover() if item["name"] == name), None)
        return {
            **result,
            "previousVersion": previous_version,
            "version": str(after["version"]) if after else "",
        }

    async def start_update_operation(
        self, name: str, *, request_id: str | None = None, on_complete: Any = None,
        approval_profile: str | None = None,
    ) -> dict[str, Any]:
        """Upgrade one installed plugin through the governed install transaction.

        ``update`` copies files directly, which reinstalls neither dependencies
        nor build-script approvals. An upgrade must run the same staged install
        as a first install so a new postinstall script is gated by the profile
        policy and a failed build rolls back to the previous version. This
        method only chooses the source; every decision stays in the transaction.
        """
        source = self._state.get("sources", {}).get(name)
        if not isinstance(source, dict):
            raise ValueError(f"plugin has no update source: {name}")
        before = next((item for item in self.discover() if item["name"] == name), None)
        previous_version = str(before["version"]) if before else ""

        async def _annotate(operation: dict[str, Any]) -> dict[str, Any]:
            # The snapshot is what the HTTP/tool callers and the ledger read;
            # recording both versions makes a rollback auditable.
            operation.setdefault("previousVersion", previous_version)
            if operation.get("requestId"):
                stored = self._install_operations.get(str(operation["requestId"]))
                if isinstance(stored, dict):
                    stored.setdefault("previousVersion", previous_version)
            return operation

        kind = source.get("source")
        if kind == "local":
            path = str(source.get("path") or "")
            if not path:
                raise ValueError(f"plugin has no update source: {name}")
            return await _annotate(await self.start_install_operation(
                path, request_id=request_id, source_type="local",
                on_complete=on_complete, approval_profile=approval_profile,
            ))
        if kind == "marketplace":
            marketplace = str(source.get("marketplace") or "")
            record = self._state.get("marketplaces", {}).get(marketplace)
            if not isinstance(record, dict):
                raise ValueError(f"plugin marketplace is no longer configured: {name}")
            if record.get("type") == "git":
                await asyncio.to_thread(self.update_marketplace, marketplace)
            return await _annotate(await self.start_install_operation(
                f"marketplace:{marketplace}/{name}", request_id=request_id,
                source_type="marketplace", marketplace=marketplace, plugin_name=name,
                on_complete=on_complete, approval_profile=approval_profile,
            ))
        if kind == "git":
            url = str(source.get("url") or "")
            if not url:
                raise ValueError(f"plugin has no update source: {name}")
            return await _annotate(await self.start_install_operation(
                url, ref=source.get("ref"), request_id=request_id, source_type="git",
                on_complete=on_complete, approval_profile=approval_profile,
            ))
        raise ValueError(f"plugin has no update source: {name}")

    async def load_all(
        self, *, hook_bus: Any = None, mcp_client: Any = None, capabilities: Any = None,
    ) -> dict[str, Any]:
        """Rebuild every plugin generation — the one full-reload path.

        Each previously loaded generation is disposed through its own
        disposer stack (reverse registration order) *before* the next one is
        applied. That is what makes a toggle idempotent: no capability keeps a
        stale row, no hook closure runs twice, and no MCP child survives the
        plugin that started it. The report names what was released per plugin.
        """
        report: dict[str, Any] = {
            "loaded": [], "skipped": [], "errors": {},
            "capabilities_removed": 0, "hooks_cleared": 0, "mcp_disconnected": 0,
            "disposed": {}, "trust_skipped": [],
        }
        self._wiring = {
            "hook_bus": hook_bus, "mcp_client": mcp_client, "capabilities": capabilities,
        }
        for previous_name in list(self._loaded):
            release = await self._forget_plugin(
                previous_name, capabilities=capabilities, hook_bus=hook_bus,
            )
            report["capabilities_removed"] += release.capabilities
            report["hooks_cleared"] += release.hooks
            report["mcp_disconnected"] += release.mcp
            report["disposed"][previous_name] = release.to_dict()
        self._loaded.clear()
        for plugin in self.discover():
            name = plugin["name"]
            if not plugin["enabled"]:
                report["skipped"].append({"name": name, "reason": "disabled"})
                self._set_phase(name, None)
                continue
            compatibility = plugin.get("compatibility")
            if compatibility and not compatibility.get("exempted"):
                report["skipped"].append({"name": name, "reason": "incompatible peerDependencies",
                                          "compatibility": compatibility})
                self._set_phase(name, None)
                continue
            self._set_phase(name, "loading")
            try:
                loaded = await self._load_one(
                    Path(plugin["path"]), plugin_name=name,
                    hook_bus=hook_bus, mcp_client=mcp_client, capabilities=capabilities,
                )
            except (ImportError, OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, AssertionError) as exc:
                self._set_phase(name, "failed", str(exc))
                report["errors"][name] = str(exc)
                continue
            self._loaded[name] = loaded
            self._set_phase(name, "active")
            report["loaded"].append(name)
            if loaded.get("hooks_skipped") or loaded.get("mcp_skipped"):
                report["trust_skipped"].append({
                    "name": name,
                    "hooks": int(loaded.get("hooks_skipped", 0)),
                    "mcp": int(loaded.get("mcp_skipped", 0)),
                    "diagnostics": list(loaded.get("diagnostics") or []),
                })
        return report

    async def _forget_plugin(
        self, name: str, *, capabilities: Any = None, hook_bus: Any = None,
    ) -> _ReleaseReport:
        """Dispose one generation, newest registration first.

        The per-row disposers are authoritative; the owner-wide cleanup stays
        as a fail-safe for rows an older runtime registered without one.
        """
        owner = f"plugin:{name}"
        self._set_phase(name, "unloading")
        stack = self._disposers.pop(name, None)
        report = _ReleaseReport()
        if stack is not None:
            report.released = await stack.dispose()
            report.failed = dict(stack.report().get("failed") or {})
        if capabilities is not None and hasattr(capabilities, "unregister_source"):
            removed = capabilities.unregister_source(owner)
            if removed:
                report.fallback["capabilities"] = int(removed)
        if hook_bus is not None and hasattr(hook_bus, "forget_owner"):
            removed = hook_bus.forget_owner(owner)
            if removed:
                report.fallback["hooks"] = int(removed)
        self._release_reports[name] = report.to_dict()
        self._set_phase(name, None)
        return report

    async def reload(
        self, name: str, *, hook_bus: Any = None, mcp_client: Any = None,
        capabilities: Any = None,
    ) -> dict[str, Any]:
        """Swap exactly one plugin's generation without restarting the backend.

        Order matters and is the whole contract:

        1. read the new files into an inert plan (a broken edit raises here,
           before anything is unregistered);
        2. dispose the old generation through its disposer stack, in reverse
           registration order;
        3. apply the plan; if application fails, re-apply the previous
           generation from memory so old skills/commands/hooks come back even
           when the files on disk are the broken ones.
        """
        hook_bus = hook_bus if hook_bus is not None else self._wiring.get("hook_bus")
        mcp_client = mcp_client if mcp_client is not None else self._wiring.get("mcp_client")
        capabilities = (
            capabilities if capabilities is not None else self._wiring.get("capabilities")
        )

        plugin = next((item for item in self.discover() if item["name"] == name), None)
        if plugin is None:
            return {"ok": False, "name": name, "error": "plugin not found"}
        if not plugin["enabled"]:
            # A disabled plugin owns no live generation; reloading it would
            # quietly reactivate exactly what the switch withdrew.
            return {"ok": False, "name": name, "error": "plugin is disabled",
                    "disabled": True}

        compatibility = plugin.get("compatibility")
        if compatibility and not compatibility.get("exempted"):
            release = await self._forget_plugin(
                name, capabilities=capabilities, hook_bus=hook_bus,
            )
            self._loaded.pop(name, None)
            return {
                "ok": False, "name": name,
                "error": f"Atlas peer compatibility check failed: {compatibility['peers']}",
                "capabilities_removed": release.capabilities,
                "hooks_cleared": release.hooks,
                "mcp_disconnected": release.mcp,
                "released": release.to_dict(),
            }

        root = Path(plugin["path"])
        # ``_read_json`` is deliberately forgiving elsewhere (a corrupt manifest
        # must not break discovery), but during an explicit reload a file that
        # does not parse is exactly the case the user needs told about: loading
        # it would produce an empty plugin and look like the edit "worked".
        manifest_path, _ = _manifest(root)
        if manifest_path is not None:
            try:
                json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                return {
                    "ok": False,
                    "name": name,
                    "error": f"清单无法解析（{manifest_path.name}）：{exc}",
                }

        try:
            self._validate_reload(root)
        except (OSError, UnicodeError, ValueError, KeyError) as exc:
            return {
                "ok": False, "name": name,
                "error": f"插件重新加载校验失败：{type(exc).__name__}: {exc}",
                "rolled_back": True,
            }

        try:
            manifest = self._manifest_for_root(root)
            decision = self._trust_decision(name, root, manifest)
            plan = self._build_plan(root, manifest, name, decision)
            previous_version = str(manifest.get("version") or plugin["version"])
        except (OSError, UnicodeError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:  # noqa: BLE001 - a bad edit must not kill the app
            return {
                "ok": False, "name": name,
                "error": f"{type(exc).__name__}: {exc}",
                "rolled_back": True,
                "rollback_source": "unchanged-generation",
            }

        previous_loaded = self._loaded.get(name)
        previous = (
            previous_loaded.get("generation")
            if isinstance(previous_loaded, dict) else None
        )
        previous_version = (
            str(previous_loaded.get("version") or previous_version)
            if isinstance(previous_loaded, dict) else previous_version
        )
        release = await self._forget_plugin(
            name, capabilities=capabilities, hook_bus=hook_bus,
        )
        self._loaded.pop(name, None)
        self._set_phase(name, "loading")
        try:
            loaded = await self._apply_plan(
                plan, hook_bus=hook_bus, mcp_client=mcp_client,
                capabilities=capabilities,
            )
        except (ImportError, OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, AssertionError) as exc:  # noqa: BLE001
            restored = False
            restore_error = ""
            if previous is not None:
                try:
                    restored_loaded = await self._apply_plan(
                        self._filter_plan(previous, decision),
                        hook_bus=hook_bus, mcp_client=mcp_client,
                        capabilities=capabilities,
                    )
                    self._loaded[name] = restored_loaded
                    restored = True
                    self._set_phase(name, "active",
                                    f"reload failed, previous generation restored: {type(exc).__name__}")
                except (ImportError, OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, AssertionError) as restore_exc:  # noqa: BLE001
                    restore_error = f"{type(restore_exc).__name__}: {restore_exc}"
                    self._set_phase(name, "failed", restore_error)
            else:
                self._set_phase(name, "failed", str(exc))
            return {
                "ok": False, "name": name,
                "error": f"{type(exc).__name__}: {exc}",
                "rolled_back": restored,
                "rollback_source": "previous-generation" if restored else None,
                "rollback_error": restore_error or None,
                "released": release.to_dict(),
            }

        self._loaded[name] = loaded
        self._set_phase(name, "active")
        return {
            "ok": True,
            "name": name,
            "version": plan.version,
            "previous_version": previous_version,
            "capabilities_removed": release.capabilities,
            "hooks_cleared": release.hooks,
            "mcp_disconnected": release.mcp,
            "released": release.to_dict(),
            "trust": plan.trust.to_dict() if plan.trust is not None else None,
            "contributions": dict(loaded.get("contributions") or {}),
            "diagnostics": list(loaded.get("diagnostics") or []),
            "loaded": loaded,
        }

    def _validate_reload(self, root: Path) -> None:
        """Read every newly contributed file before the old generation is dropped.

        The destructive part of ``reload`` happens before loading; validating
        the new tree first turns the common failure (a broken edit) into a
        no-op instead of a plugin that vanished from every registry.
        """
        _, manifest = _manifest(root)
        manifest = self._effective_manifest(root, manifest, self._source_for_root(root, manifest))
        self._require_compatible_manifest(manifest)
        for skill in self._component_paths(
            root, manifest, "skills", root / "skills", directories=True,
        ):
            (skill / "SKILL.md").read_text(encoding="utf-8", errors="replace")
        for command in self._commands(root, manifest):
            if command["content"] is None and command["path"]:
                Path(command["path"]).read_text(encoding="utf-8", errors="replace")

    def _build_plan(
        self, root: Path, manifest: dict[str, Any], plugin_name: str,
        decision: trust.TrustDecision | None = None,
    ) -> _ContributionPlan:
        """Read one plugin generation into an inert plan (no registration).

        Reading before disposing the old generation is the rollback contract:
        a broken edit raises here while the live generation keeps answering.
        """
        self._require_compatible_manifest(manifest)
        decision = decision or self._trust_decision(plugin_name, root, manifest)
        skills: list[tuple[str, str]] = []
        for skill in self._component_paths(root, manifest, "skills", root / "skills", directories=True):
            skills.append((
                skill.name,
                (skill / "SKILL.md").read_text(encoding="utf-8", errors="replace"),
            ))
        commands: list[tuple[str, str, str]] = []
        for command in self._commands(root, manifest):
            content = command["content"]
            if content is None and command["path"]:
                content = Path(command["path"]).read_text(encoding="utf-8", errors="replace")
            description = str(
                command["metadata"].get("description")
                or f"Command prompt from plugin {plugin_name}."
            )
            commands.append((str(command["name"]), str(content or ""), description))
        hooks: list[tuple[str, tuple[str, ...], str]] = []
        for spec in [*self._legacy_hook_specs(root), *self._codex_hook_specs(root)]:
            point = str(spec.get("point", ""))
            command = spec.get("command")
            if point not in HOOK_POINTS or not isinstance(command, list) or not command:
                continue
            hooks.append((
                point, tuple(str(arg) for arg in command),
                str(spec.get("matcher") or "").strip(),
            ))
        mcp = tuple(
            (str(server_name), dict(server))
            for server_name, server in self._mcp_configs(root, manifest).items()
        )
        diagnostics: list[dict[str, Any]] = []
        if hooks and not decision.hooks:
            diagnostics.append({
                "code": "hooks_untrusted_skipped", "severity": "warning",
                "count": len(hooks), "reason": decision.hooks_source,
                "message": "插件 hook 未获显式信任；加载期不注册其命令处理器。",
            })
            log.warning(
                "plugin.hooks_untrusted_skipped", plugin=plugin_name,
                source=decision.hooks_source, count=len(hooks),
            )
        if mcp and not decision.mcp:
            diagnostics.append({
                "code": "mcp_untrusted_skipped", "severity": "warning",
                "count": len(mcp), "reason": decision.mcp_source,
                "message": "插件 MCP 服务未获显式信任；加载期不启动其子进程。",
            })
            log.warning(
                "plugin.mcp_untrusted_skipped", plugin=plugin_name,
                source=decision.mcp_source, count=len(mcp),
            )
        return _ContributionPlan(
            name=plugin_name,
            root=root,
            version=str(manifest.get("version") or "0.0.0"),
            fingerprint=decision.fingerprint,
            skills=tuple(skills),
            commands=tuple(commands),
            hooks=tuple(hooks),
            mcp=mcp,
            trust=decision,
            declared=_declared_only_counts(root, manifest),
            diagnostics=tuple(diagnostics),
        )

    @staticmethod
    def _hook_handler(
        plan: _ContributionPlan, *, point: str, argv: tuple[str, ...], matcher: str,
    ) -> Any:
        async def _handler(**payload: Any) -> None:
            if matcher:
                tool_name = payload.get(
                    "tool_name", payload.get("toolName", payload.get("tool")),
                )
                if tool_name != matcher:
                    return
            from atlas.engine.tools.child_process_env import child_process_env

            # Hook commands run off the event loop: a 30s child used to block
            # every other run in the process. The environment is scrubbed like
            # any other child process.
            try:
                await asyncio.to_thread(
                    subprocess.run,
                    list(argv),
                    input=json.dumps(payload, ensure_ascii=False, default=str),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                    check=False,
                    cwd=str(plan.root),
                    env=child_process_env(),
                )
            except (OSError, subprocess.SubprocessError) as exc:
                log.warning(
                    "plugin.hook_command_failed",
                    plugin=plan.name, error=f"{type(exc).__name__}: {exc}",
                )

        # Tagged so a generation swap can clear exactly this plugin's previous
        # handlers: the closure is a new object each load and its
        # ``__qualname__`` is identical across plugins.
        _handler.__atlas_owner__ = f"plugin:{plan.name}"
        _handler.__atlas_hook_point__ = point
        return _handler

    async def _apply_plan(
        self, plan: _ContributionPlan, *, hook_bus: Any, mcp_client: Any,
        capabilities: Any,
    ) -> dict[str, Any]:
        """Register a plan, adding one disposer per contribution.

        Any failure disposes everything this call registered before raising,
        so a half-applied generation can never linger.
        """
        owner = f"plugin:{plan.name}"
        ledger = _DisposerStack()
        loaded: dict[str, Any] = {
            "skills": [], "commands": [], "hooks": 0, "mcp": [], "mcp_reused": [],
            "hooks_skipped": 0, "mcp_skipped": 0,
            "diagnostics": [dict(item) for item in plan.diagnostics],
            "trust": plan.trust.to_dict() if plan.trust is not None else None,
            "generation": plan, "version": plan.version, "root": str(plan.root),
        }
        try:
            if capabilities is not None:
                # Fail-safe for a generation that never disposed (crash, older
                # runtime): leaving its rows behind makes ``register`` refuse
                # this plugin forever. A no-op for a clean swap.
                if hasattr(capabilities, "unregister_source"):
                    stale = capabilities.unregister_source(owner)
                    if stale:
                        loaded["stale_capabilities_removed"] = stale
                        log.warning(
                            "plugin.capabilities_stale_removed",
                            plugin=plan.name, count=stale,
                        )
                for skill_name, content in plan.skills:
                    capability_name = f"plugin.{plan.name}.skill.{skill_name}"
                    capabilities.register(
                        capability_name,
                        description=f"Skill from plugin {plan.name}.",
                        handler=lambda _inputs, _content=content: {"content": _content},
                        source=owner,
                    )
                    loaded["skills"].append(skill_name)
                    ledger.add(
                        lambda _name=capability_name: capabilities.unregister(_name),
                        kind="skill", name=capability_name,
                    )
                for command_name, content, description in plan.commands:
                    capability_name = f"plugin.{plan.name}.command.{command_name}"
                    capabilities.register(
                        capability_name, description=description,
                        handler=lambda _inputs, _content=content: {"prompt": _content},
                        source=owner,
                    )
                    loaded["commands"].append(command_name)
                    ledger.add(
                        lambda _name=capability_name: capabilities.unregister(_name),
                        kind="command", name=capability_name,
                    )
            if plan.trust is not None and plan.trust.hooks and hook_bus is not None:
                for point, argv, matcher in plan.hooks:
                    handler = self._hook_handler(
                        plan, point=point, argv=argv, matcher=matcher,
                    )
                    hook_bus.register(point, handler)
                    ledger.add(
                        lambda _point=point, _handler=handler: hook_bus.unregister(_point, _handler),
                        kind="hook", name=point,
                    )
                    loaded["hooks"] += 1
            else:
                loaded["hooks_skipped"] = len(plan.hooks)
            if plan.trust is not None and plan.trust.mcp and mcp_client is not None:
                from atlas.mcp.legacy_client import MCPServerConfig

                for server_name, server in plan.mcp:
                    if server_name in mcp_client.get_server_names():
                        # Already connected by Atlas config or another owner:
                        # this plugin does not own the connection, so it must
                        # not disconnect it on unload.
                        loaded["mcp"].append(server_name)
                        loaded["mcp_reused"].append(server_name)
                        continue
                    transport = str(server.get("transport", server.get("type", "stdio")))
                    config = MCPServerConfig(
                        name=server_name, transport=transport,
                        command=server.get("command"),
                        args=[str(arg) for arg in server.get("args", [])],
                        env={str(k): str(v) for k, v in (server.get("env") or {}).items()},
                        cwd=str(server.get("cwd") or plan.root),
                        url=server.get("url"), enabled=True,
                    )
                    await mcp_client._connect_server(config)
                    loaded["mcp"].append(server_name)

                    async def _disconnect(_name: str = server_name) -> None:
                        await mcp_client.disconnect_server(_name)

                    ledger.add(_disconnect, kind="mcp", name=server_name)
            else:
                loaded["mcp_skipped"] = len(plan.mcp)
            loaded["contributions"] = {
                "skill": 0, "command": 0, "hook": 0, "mcp": 0, **ledger.counts(),
            }
            loaded["disposer_count"] = len(ledger)
            self._disposers[plan.name] = ledger
            return loaded
        except Exception:
            released = await ledger.dispose()
            self._release_reports[plan.name] = _ReleaseReport(
                released=released, failed=dict(ledger.report()["failed"]),
            ).to_dict()
            self._disposers.pop(plan.name, None)
            raise

    async def _load_one(
        self, root: Path, *, plugin_name: str, hook_bus: Any,
        mcp_client: Any, capabilities: Any,
    ) -> dict[str, Any]:
        """Build and apply one generation; the caller owns phase transitions."""
        manifest = self._manifest_for_root(root)
        plan = self._build_plan(root, manifest, plugin_name)
        return await self._apply_plan(
            plan, hook_bus=hook_bus, mcp_client=mcp_client, capabilities=capabilities,
        )
