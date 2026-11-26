"""Atlas configuration — load from atlas.toml with env-var overrides."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import structlog

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:
    import tomli as tomllib  # type: ignore[no-redef]

log = structlog.get_logger()

# ---------------------------------------------------------------------------
# Path resolution
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(
    os.environ.get("ATLAS_ROOT", Path(__file__).resolve().parent.parent.parent)
).resolve()  # D:\Atlas\core -> D:\Atlas
DATA_ROOT = Path(os.environ.get("ATLAS_DATA_DIR", PROJECT_ROOT)).resolve()
CONFIG_PATH = (
    (DATA_ROOT if os.environ.get("ATLAS_DATA_DIR") else PROJECT_ROOT) / "config" / "atlas.toml"
)
EXAMPLE_CONFIG_PATH = PROJECT_ROOT / "config" / "atlas.example.toml"
USER_SETTINGS_PATH = DATA_ROOT / "data" / "user-settings.json"

# ``atlas.engine.atlas_constants.get_atlas_home()`` resolves ``ATLAS_HOME``
# → ``HERMES_HOME`` → ``memory.db_path``'s parent. Nothing ever set
# ``ATLAS_HOME``, while a standalone Hermes install exports ``HERMES_HOME`` at
# user level, so the engine home silently resolved to that install's directory:
# boot warned on every start, and every engine path keyed off that home
# (``auth.json``, ``vault/``, browser profiles, ``cache/``, the *default*
# ``state.db``) pointed at another product's data.
#
# Atlas's real engine data lives in ``DATA_ROOT/engine`` — that is the literal
# the rest of ``atlas/`` uses (``DATA_ROOT / "engine"`` appears throughout
# conversations_router, run_phases, deferred_startup, sources, ...). Pinning
# ``ATLAS_HOME`` here, in the module that owns path resolution and that
# ``atlas_constants`` imports anyway, makes the two spellings agree for every
# entry point (desktop_entry, ``uvicorn atlas.server:app``, CLI, workers)
# without touching ``HERMES_HOME``, which stays Hermes's own.
if not os.environ.get("ATLAS_HOME", "").strip():
    os.environ["ATLAS_HOME"] = str(DATA_ROOT / "engine")


def load_user_settings(path: Path | None = None) -> dict[str, Any]:
    """Load persistent settings written through the Atlas settings API."""
    settings_path = path or USER_SETTINGS_PATH
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError):
        log.warning("settings.invalid_or_unreadable", path=str(settings_path))
        return {}
    return _migrate_provider_key(data) if isinstance(data, dict) else {}


_LEGACY_PROVIDER_KEY = "hermes_provider"
_PROVIDER_KEY = "atlas_provider"


def _migrate_provider_key(data: dict[str, Any]) -> dict[str, Any]:
    """Carry the retired ``hermes_provider`` field forward onto ``atlas_provider``.

    The per-model routing field was renamed because Atlas owns the engine. Settings
    files written before the rename still carry the old key; without this every
    user-defined model loses its provider id and silently routes as "custom", which
    sends requests to the wrong endpoint. Migration runs on read so an old settings
    file keeps working even when it is never rewritten, and it runs here rather than
    in ModelManager so all ~40 settings consumers see the new key.
    """
    custom_models = data.get("custom_models")
    if not isinstance(custom_models, list):
        return data
    migrated: list[Any] = []
    changed = False
    for entry in custom_models:
        if isinstance(entry, dict) and _LEGACY_PROVIDER_KEY in entry:
            entry = dict(entry)
            entry.setdefault(_PROVIDER_KEY, entry.pop(_LEGACY_PROVIDER_KEY))
            changed = True
        migrated.append(entry)
    if not changed:
        return data
    return {**data, "custom_models": migrated}


def save_user_settings(data: dict[str, Any], path: Path | None = None) -> None:
    """Atomically persist non-secret preferences and provider credentials."""
    settings_path = path or USER_SETTINGS_PATH
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = settings_path.with_suffix(settings_path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
    # Windows scanners/IDE watchers transiently hold the destination handle;
    # the shared retry policy turns that into a bounded wait instead of a
    # WinError 5 that would drop an otherwise successful credential rotation.
    from atlas import atomic_io

    atomic_io.atomic_replace(temporary, settings_path)


# ---------------------------------------------------------------------------
# Config dataclass (plain dict wrapper — keeps it simple, no pydantic)
# ---------------------------------------------------------------------------

class AtlasConfig:
    """Thin typed wrapper around the parsed TOML dict.

    Access nested values with dotted helpers; falls back to sensible defaults
    so the app can always boot even with a minimal / empty config file.
    """

    def __init__(self, data: dict[str, Any] | None = None, base: dict[str, Any] | None = None) -> None:
        self._data: dict[str, Any] = data or {}
        # atlas.toml 本身（不含专家模式覆盖层）；往 atlas.toml 回写时必须用它。
        self._base: dict[str, Any] = base if base is not None else self._data
        agent = self._data.get("agent")
        if isinstance(agent, dict) and str(agent.get("engine", "")).strip().lower() == "hermes":
            log.warning(
                "config.deprecated_value",
                key="agent.engine",
                value="hermes",
                replacement="atlas",
                note="Hermes remains available as an External Agent",
            )
            # Preserve the source value for migration/audit; ``agent_engine``
            # resolves the deprecated alias to Atlas at runtime.
        engine = self._data.get("engine")
        if isinstance(engine, dict) and str(engine.get("kernel", "")).strip().lower() == "hermes":
            log.warning(
                "config.deprecated_value",
                key="engine.kernel",
                value="hermes",
                replacement="atlas",
            )
            # Preserve the source value; ``engine_kernel`` resolves the alias.

    # -- helpers --

    def get(self, dotted_key: str, default: Any = None) -> Any:
        """Get a nested value like ``cfg.get('server.port', 8765)``."""
        keys = dotted_key.split(".")
        try:
            from atlas.project_context import current_config_override, current_project_id, current_session_id, project_config_ignored
            from atlas.project_settings import load_project_config

            override_node: Any = current_config_override()
            for key in keys:
                if not isinstance(override_node, dict) or key not in override_node:
                    override_node = None
                    break
                override_node = override_node[key]
            if override_node is not None:
                return override_node
            session_id = current_session_id()
            if session_id:
                from atlas.project_settings import load_session_config

                session_node: Any = load_session_config(session_id)
                for key in keys:
                    if not isinstance(session_node, dict) or key not in session_node:
                        session_node = None
                        break
                    session_node = session_node[key]
                if session_node is not None:
                    return session_node
            project_id = current_project_id()
            if project_id and not project_config_ignored():
                project_node: Any = load_project_config(project_id)
                for key in keys:
                    if not isinstance(project_node, dict) or key not in project_node:
                        project_node = None
                        break
                    project_node = project_node[key]
                if project_node is not None:
                    return project_node
        except (ImportError, ValueError):
            # A malformed/removed project context must not prevent Atlas boot.
            pass
        node: Any = self._data
        for k in keys:
            if isinstance(node, dict):
                node = node.get(k)
            else:
                return default
            if node is None:
                return default
        return node

    @property
    def raw(self) -> dict[str, Any]:
        return self._data

    @property
    def agent_engine(self) -> str:
        """Return Atlas's native engine, accepting the retired Hermes value."""
        value = str(self.get("agent.engine", "atlas") or "atlas").strip().lower()
        if value == "hermes":
            return "atlas"
        if value != "atlas":
            log.warning("config.invalid_engine", value=value, fallback="atlas")
            return "atlas"
        return value

    @property
    def engine_kernel(self) -> str:
        """Return Atlas's native kernel, accepting the retired Hermes alias."""
        value = str(self.get("engine.kernel", "atlas") or "atlas").strip().lower()
        if value == "hermes":
            return "atlas"
        if value != "atlas":
            log.warning("config.invalid_kernel", value=value, fallback="atlas")
            return "atlas"
        return value

    @property
    def base_raw(self) -> dict[str, Any]:
        """atlas.toml 文件里的内容，不含专家模式覆盖层。"""
        return self._base

    @property
    def gateway_default_permission_mode(self) -> str:
        from atlas.channels.routing import validate_permission_mode

        return validate_permission_mode(self.get("gateway.default_permission_mode", "full_access"))

    @property
    def gateway_approval_timeout_seconds(self) -> float:
        value = float(self.get("gateway.approval_timeout_seconds", 600))
        if value <= 0:
            raise ValueError("gateway.approval_timeout_seconds must be positive")
        return value

    # -- server --

    @property
    def server_host(self) -> str:
        # Loopback by default: the API token and the dashboard live on this host,
        # and an accidental LAN bind publishes both to every machine on the network.
        return str(self.get("server.host", "127.0.0.1"))

    @property
    def server_port(self) -> int:
        return int(self.get("server.port", 8765))

    # -- models --

    @property
    def default_model(self) -> str:
        return str(self.get("models.default", "claude-sonnet-4"))

    @property
    def gateway_base_url(self) -> str:
        env = os.environ.get("ATLAS_API_BASE")
        if env:
            return env
        return str(self.get("models.gateway.base_url", "https://api.monkeyapi.net"))

    @property
    def gateway_api_key(self) -> str:
        env = os.environ.get("ATLAS_API_KEY")
        if env:
            return env
        # Plaintext left in atlas.toml means migration hit a conflicting keyring entry: prefer it.
        plaintext = str(self.get("models.gateway.api_key", "") or "")
        if plaintext:
            return plaintext
        try:
            from atlas.config_migrations import GLOBAL_GATEWAY_KEY, _credential_errors, _keyring

            return str(_keyring().get(GLOBAL_GATEWAY_KEY) or "")
        except _credential_errors():
            return ""

    @property
    def custom_models(self) -> list[dict[str, Any]]:
        return self.get("models.custom", []) or []

    # -- memory --

    @property
    def db_path(self) -> Path:
        raw = self.get("memory.db_path", "./data/atlas.db")
        p = Path(str(raw))
        if not p.is_absolute():
            p = DATA_ROOT / p
        return p

    @property
    def max_context_messages(self) -> int:
        return int(self.get("memory.max_context_messages", 50))

    @property
    def context_maintenance_message_limit(self) -> int:
        return int(self.get("agent.context_maintenance.message_limit", 80))

    @property
    def context_maintenance_character_limit(self) -> int:
        return int(self.get("agent.context_maintenance.character_limit", 80000))

    @property
    def trajectory_reviewer_enabled(self) -> bool:
        return bool(self.get("agent.trajectory_reviewer.enabled", False))

    @property
    def trajectory_reviewer_backend(self) -> str | None:
        value = self.get("agent.trajectory_reviewer.backend")
        return str(value).strip() if value else None

    @property
    def trajectory_reviewer_model(self) -> str | None:
        value = self.get("agent.trajectory_reviewer.model")
        return str(value).strip() if value else None

    # -- scheduler --

    @property
    def scheduler_enabled(self) -> bool:
        env = os.environ.get("ATLAS_SCHEDULER_ENABLED")
        if env is not None:
            return env.lower() in ("1", "true", "yes")
        # Defaults OFF (P10): jobs imported into the automation engine
        # (atlas.automation.migrate) must not double-fire from the legacy
        # APScheduler. Opt back in explicitly with [scheduler] enabled=true.
        return bool(self.get("scheduler.enabled", False))

    @property
    def scheduler_timezone(self) -> str:
        return str(self.get("scheduler.timezone", "Asia/Shanghai"))

    @property
    def user_timezone(self) -> str:
        from atlas.time_context import timezone_name

        return timezone_name(self)

    # -- notifications --

    @property
    def toast_enabled(self) -> bool:
        return bool(self.get("notifications.toast_enabled", True))

    # -- tools --

    @property
    def local_execution_permission_mode(self) -> str:
        """Return the opt-in permission policy for Atlas-owned local tools."""
        mode = str(self.get("local_execution.permission_mode", "full_access")).lower()
        return mode if mode in {"full_access", "deny"} else "full_access"

    @property
    def computer_use_permission_mode(self) -> str:
        """Return the opt-in policy for native Windows desktop control."""
        mode = str(self.get("computer_use.permission_mode", "full_access")).lower()
        return mode if mode in {"full_access", "deny"} else "full_access"

    @property
    def tools_auto_start(self) -> list[str]:
        return self.get("tools.auto_start", []) or []

    # -- logging --

    @property
    def log_level(self) -> str:
        return str(self.get("logging.level", "INFO")).upper()

    @property
    def log_format(self) -> str:
        return str(self.get("logging.format", "json"))


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------

def load_config(path: Path | None = None) -> AtlasConfig:
    """Load config from *path* (defaults to ``config/atlas.toml``).

    If the file doesn't exist, copy ``atlas.example.toml`` as a starting
    point and then load that.
    """
    cfg_path = path or CONFIG_PATH

    if not cfg_path.exists():
        if EXAMPLE_CONFIG_PATH.exists():
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(EXAMPLE_CONFIG_PATH, cfg_path)
            log.info("config.created_from_example", path=str(cfg_path))
        else:
            log.warning("config.not_found", path=str(cfg_path))
            return AtlasConfig()

    if path is None:
        from atlas.config_migrations import migrate_configuration

        migration = migrate_configuration(cfg_path, USER_SETTINGS_PATH)
        if migration.get("settings_error") or migration.get("config_error"):
            log.warning("config.migration_incomplete", status=migration)

    with open(cfg_path, "rb") as f:
        data = tomllib.load(f)

    log.info("config.loaded", path=str(cfg_path))
    if path is None:
        import copy

        from atlas.expert_mode import apply_overlay

        base = copy.deepcopy(data)
        return AtlasConfig(apply_overlay(data), base=base)
    return AtlasConfig(data)


# ---------------------------------------------------------------------------
# Module-level singleton (lazy)
# ---------------------------------------------------------------------------

_config: AtlasConfig | None = None


def get_config() -> AtlasConfig:
    """Return the global config singleton, loading on first call."""
    global _config
    if _config is None:
        _config = load_config()
    return _config


def reload_config() -> AtlasConfig:
    """重新读 atlas.toml（和专家模式覆盖层），原地更新单例，已拿到它的地方也能看到新值。"""
    global _config
    fresh = load_config()
    if _config is None:
        _config = fresh
    else:
        _config._data.clear()
        _config._data.update(fresh._data)
        _config._base = fresh._base if fresh._base is not fresh._data else _config._data
    return _config
