"""Atlas FastAPI + WebSocket server."""

from __future__ import annotations

import asyncio
import dataclasses
import imaplib
import json
import os
import sqlite3
import subprocess  # noqa: F401 — compat: tests patch ``atlas.server.subprocess.run``
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from fastapi import FastAPI

from atlas.agent.capabilities import (
    AgentCapabilityRegistry,
    register_skill_catalog_capabilities,
    register_skill_dependency_capability,
    register_skill_discovery_capability,
)
from atlas.agent.checkpoints import ShadowGitCheckpointStore
from atlas.agent.enrichment import (
    AtlasToolBridge,
    CodeActRuntime,
    DelegationService,
)
from atlas.agent.orchestrator import AgentOrchestrator
from atlas.api.app_services import AppServices
from atlas.api.application import create_app
from atlas.api.deferred_startup import start_lifespan_components
from atlas.api.models_settings_router import (
    _model_supports_reasoning,  # noqa: F401,E402 — compat re-export
)
from atlas.api.runtime import (  # noqa: F401 — RunState re-exported for tests
    RunState,
    RuntimeManager,
)
from atlas.api.startup_components import COMPONENT_NAMES, StartupComponents
from atlas.api.tools_router import ws_terminal  # noqa: F401,E402 — compat re-export
from atlas.api.usage_router import runtime_protocol  # noqa: F401,E402 — compat re-export
from atlas.asr import ASRManager
from atlas.automation import (
    AutomationEngine,
    AutomationStore,
    get_automation_engine,  # noqa: F401 — deferred shutdown imports this compatibility export
    set_automation_engine,
)
from atlas.capabilities.browser.browser_use import BrowserUseAdapter
from atlas.capabilities.coding import ast_grep as ast_grep_capability
from atlas.capabilities.coding.repo_map import repo_map
from atlas.capabilities.computer.cua_backend import CuaBackend
from atlas.capabilities.computer.uia_backend import list_windows as list_uia_windows
from atlas.capabilities.durable.dbos_backend import DurableBackend
from atlas.capabilities.durable.dbos_backend import status as dbos_status
from atlas.channels import ChannelManager
from atlas.channels.adapters import register_builtin_channels
from atlas.config import (  # noqa: F401 — load/save stay the patch seams tests bind on this module
    get_config,
    load_user_settings,
    save_user_settings,
)
from atlas.devices import DeviceRegistry
from atlas.devices.takeover import TakeoverStateMachine
from atlas.gateway_service import GatewayBridge
from atlas.groups import GroupOrchestrator
from atlas.groups.store import GroupService, GroupStore
from atlas.heartbeat import HeartbeatService
from atlas.memory.store import MemoryStore
from atlas.models.manager import ModelManager
from atlas.notifications import NotificationBus
from atlas.persistent_agents import PersistentAgentService
from atlas.plugins import PluginRuntime
from atlas.projects import ProjectStore
from atlas.runtime.backend_host import AgentBackendHost
from atlas.runtime.capability_bus import CapabilityBus
from atlas.runtime.external_agents import (
    external_agent_status,  # noqa: F401 — read/patched via atlas.server
)
from atlas.sandbox import DockerSandboxManager
from atlas.skills import (
    PROJECT_ROOT,
    SKILLS_DIR,
    SkillManager,
    default_skill_sources,
)
from atlas.skills.acquisition import (
    SkillsShProvider,
    install_acquisition,  # noqa: F401 — patched via atlas.server
)
from atlas.skills.bundles import PluginBundleDiscovery
from atlas.skills.lifecycle import (
    update_skill as update_lifecycle_skill,  # noqa: F401 — patched via atlas.server
)
from atlas.skills.registry import SkillRegistry
from atlas.ssh import ssh_workspaces
from atlas.telegram import TelegramService
from atlas.usage import UsageLedger

if TYPE_CHECKING:  # H8 O1/S2: annotations are strings (PEP 563); the heavy
    # mcp/tools modules are resolved lazily (_LAZY_TOOL_EXPORTS / module
    # __getattr__) so importing atlas.server — and therefore every cold start
    # — no longer pays the ~1.1 s mcp import chain on the critical path.
    from atlas.mcp.legacy_client import MCPClient
    from atlas.scheduler import AtlasScheduler
    from atlas.tools.computer_use import ComputerUseRuntime
    from atlas.tools.custom_tools import CustomToolStore
    from atlas.tools.local_execution import LocalExecutionRuntime
    from atlas.tools.node_runtime import get_node_runtime_status  # noqa: F401
    from atlas.tools.web import WebRuntime

# PEP 562: keep the historical ``atlas.server.<name>`` surface resolvable
# (attribute access and ``from atlas.server import <name>``) without the
# eager imports. ``atlas.server.subprocess`` and the run-drive re-exports
# below are unaffected.
_LAZY_TOOL_EXPORTS = {
    "ComputerUseRuntime": "atlas.tools.computer_use",
    "CustomToolStore": "atlas.tools.custom_tools",
    "LocalExecutionRuntime": "atlas.tools.local_execution",
    "MCPClient": "atlas.mcp.legacy_client",
    "WebRuntime": "atlas.tools.web",
    "extract_web": "atlas.tools.web_extract",
    "get_node_runtime_status": "atlas.tools.node_runtime",
}


def __getattr__(name: str):
    module_name = _LAZY_TOOL_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    value = getattr(import_module(module_name), name)
    globals()[name] = value  # cache: subsequent lookups skip the hook
    return value


class _DeferredMCPClient:
    """S2 stand-in for the real MCPClient while the deferred ``mcp``
    component starts. First attribute access binds (or re-binds — test
    patches of ``atlas.server.mcp_client`` keep working) the module-level
    client and forwards, so the critical-path consumers (capability lambdas,
    the orchestrator's tool bridge, /api/tools) behave exactly as with an
    un-started client: empty tool index until the component is ready (S3's
    documented degraded window)."""

    def __getattr__(self, name: str) -> Any:
        client = globals().get("mcp_client")
        if client is None or client is self:
            from atlas.mcp.legacy_client import MCPClient

            client = MCPClient()
            globals()["mcp_client"] = client
        return getattr(client, name)

log = structlog.get_logger()

# ---------------------------------------------------------------------------
# Singletons (populated by lifespan)
# ---------------------------------------------------------------------------

model_mgr: ModelManager | None = None
memory: MemoryStore | None = None
projects: ProjectStore | None = None
durable: DurableBackend | None = None
plugin_runtime: PluginRuntime | None = None
notifications: NotificationBus | None = None
orchestrator: AgentOrchestrator | None = None
mcp_client: MCPClient | None = None
local_execution: LocalExecutionRuntime | None = None
sandbox_manager = DockerSandboxManager()
computer_use: ComputerUseRuntime | None = None
capability_bus: CapabilityBus | None = None
cua_backend: CuaBackend | None = None
browser_use: BrowserUseAdapter | None = None
agent_backend_host: AgentBackendHost | None = None
web_runtime: WebRuntime | None = None
custom_tools: CustomToolStore | None = None
telegram_service: TelegramService | None = None
skill_mgr: SkillManager | None = None
skill_registry: SkillRegistry | None = None
skill_catalog_provider = SkillsShProvider()
SKILL_ACQUISITION_TTL = timedelta(minutes=10)
SKILL_CENTER_TOKEN = os.environ.get("ATLAS_SKILL_CENTER_TOKEN")
skill_acquisitions: dict[str, dict[str, Any]] = {}
skill_dependency_plans: dict[str, dict[str, Any]] = {}
scheduler: AtlasScheduler | None = None
external_agent_status_cache: dict[str, Any] = {}
external_conversation_sessions: dict[tuple[str, str], str] = {}
usage_ledger: UsageLedger | None = None
asr_manager: ASRManager | None = None
# W10 persistent-always-on singletons (populated by lifespan).
channel_manager: ChannelManager | None = None
gateway_bridge: GatewayBridge | None = None
heartbeat_service: HeartbeatService | None = None
# Approval seam: one service per lifespan, backed by the JSONL audit trail in
# the data directory. Tool gates and the HTTP/WS surfaces share this instance.
approval_service: Any = None
approval_audit: Any = None


# ---------------------------------------------------------------------------
# Restart recovery
# ---------------------------------------------------------------------------

async def _resume_interrupted_runs(manager: Any) -> None:
    """Continue the runs a previous shutdown interrupted, if any.

    Runs after the core is wired, so a resumed run gets the same tools,
    orchestrator and model manager a live turn would. Bounded and non-fatal:
    the MCP component is given a short grace period (a resumed run without
    MCP tools is degraded, not blocked), and any failure here is logged
    without touching the rest of startup.
    """
    from atlas.api.run_drive import resume_run_after_restart

    startup = getattr(manager.services, "startup", None) if manager.services else None
    if startup is not None:
        with suppress(Exception):
            await startup.wait_ready("mcp", timeout=15.0)
    try:
        resumed = await manager.resume_interrupted_runs(resume_run_after_restart)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("run.resume_batch_failed")
        return
    if resumed:
        log.info("run.resume_batch_done", resumed=resumed, count=len(resumed))


# ---------------------------------------------------------------------------
# Lifespan (replaces deprecated @app.on_event)
# ---------------------------------------------------------------------------

_LIFESPAN_SERVICE_DEPENDENCIES: dict[str, tuple[str, ...]] = {
    # These edges mirror constructor arguments in this lifespan. Keep this list
    # limited to references an object actually retains for its operation.
    "computer_use": ("cua_backend",),
    "orchestrator": (
        "model_mgr", "memory", "mcp_client", "local_execution",
        "computer_use", "agent_backend_host", "web_runtime", "skill_mgr",
        "projects", "custom_tools",
    ),
    "gateway_bridge": ("channel_manager",),
    "group_service": ("persistent_agents",),
    "group_orchestrator": ("group_service",),
    "skill_proposals": ("skill_registry", "agent_skill_collections"),
}


def _lifespan_service_disposer(name: str, value: Any) -> Any:
    """Build the real resource disposer for a closeable AppServices entry."""
    if name == "channel_manager":
        return value.close
    if name == "gateway_bridge":
        return value.sessions.close
    if name == "browser_use":
        async def close_browser_sessions() -> None:
            for session_id in list(value._sessions):
                await value.close(session_id)
        return close_browser_sessions
    method_name = {
        "computer_use": "shutdown",
        "cua_backend": "close",
        "heartbeat_service": "aclose",
        "local_execution": "shutdown",
        "agent_backend_host": "shutdown",
        "durable": "stop",
        "projects": "close",
        "usage_ledger": "close",
        "memory": "close",
    }.get(name)
    if method_name is not None:
        return getattr(value, method_name)
    if name == "mcp_client":
        async def stop_mcp_client() -> None:
            active = globals().get("mcp_client")
            deferred_type = globals().get("_DeferredMCPClient")
            target = active if active is not None and active is not value else value
            if deferred_type is not None and isinstance(target, deferred_type):
                return
            stop = getattr(target, "stop", None)
            if callable(stop):
                result = stop()
                if hasattr(result, "__await__"):
                    await result
        return stop_mcp_client
    return None


def _register_lifespan_services(services: AppServices) -> None:
    """Register existing lifespan instances after their real dependencies."""
    excluded = {
        "service_registry", "session_projections", "tool_result_finalizers",
        "startup", "runtime_mgr",
    }
    values = {
        field.name: getattr(services, field.name, None)
        for field in dataclasses.fields(services)
        if field.name not in excluded and getattr(services, field.name, None) is not None
    }
    # Detect every provider/instance mismatch before adding any core entries;
    # a failed composition root must not leave a partial graph behind.
    for name, value in values.items():
        if not services.service_registry.has(name):
            continue
        owner = services.service_registry.owner_for(name)
        try:
            registered_value = services.service_registry.resolve(name)
        except Exception as exc:
            raise RuntimeError(
                f"Lifespan service {name!r} conflicts with provider {owner!r}"
            ) from exc
        dependencies = tuple(_LIFESPAN_SERVICE_DEPENDENCIES.get(name, ()))
        registered_dependencies = tuple(
            services.service_registry.dependencies().get(name, ())
        )
        disposer = _lifespan_service_disposer(name, value)
        if owner != "core:lifespan" or registered_value is not value:
            raise RuntimeError(
                f"Lifespan service {name!r} conflicts with provider {owner!r}; "
                "the AppServices instance and registry authority must be identical"
            )
        if registered_dependencies != dependencies:
            raise RuntimeError(
                f"Lifespan service {name!r} registry dependencies do not match "
                "its production constructor"
            )
        if services.service_registry.has_disposer(name) != (disposer is not None):
            raise RuntimeError(
                f"Lifespan service {name!r} registry teardown does not match "
                "its production resource lifecycle"
            )
    pending = list(values)
    registered = set(services.service_registry.snapshot())
    while pending:
        ready = [
            name for name in pending
            if all(dep in registered or dep not in values
                   for dep in _LIFESPAN_SERVICE_DEPENDENCIES.get(name, ()))
        ]
        if not ready:
            unresolved = {
                name: [dep for dep in _LIFESPAN_SERVICE_DEPENDENCIES.get(name, ())
                       if dep not in registered]
                for name in pending
            }
            raise RuntimeError(f"Invalid lifespan service dependency graph: {unresolved}")
        for name in ready:
            dependencies = _LIFESPAN_SERVICE_DEPENDENCIES.get(name, ())
            missing = [dep for dep in dependencies if dep not in registered]
            if missing:
                raise RuntimeError(f"Lifespan service {name!r} is missing dependencies {missing}")
            if name in registered:
                pending.remove(name)
                continue
            disposer = _lifespan_service_disposer(name, values[name])
            try:
                value = values[name]
                services.service_registry.register(
                    name, (lambda v=value: v), owner="core:lifespan",
                    depends_on=dependencies,
                    disposer=disposer,
                )
            except ValueError as exc:
                raise RuntimeError(
                    f"Lifespan service {name!r} registration raced with another provider"
                ) from exc
            if services.service_registry.has(name):
                registered.add(name)
            pending.remove(name)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Startup / shutdown lifecycle.

    H8 §10.2 split (S1/S2): everything the first request needs — managers,
    small DB inits, runtime constructors, capability registration, the
    orchestrator, and all W10 service wiring — runs on the critical path
    before ``yield``. The expensive component *starts* (DBOS launch, MCP
    connect, skill scan, plugin load, engine registrations, channel start,
    automation, scheduler, telegram poll, /init + /review registration) run
    as one deferred task after ``yield``; per-component state lives on
    ``services.startup`` for /api/health (S4) and S3's bounded MCP gate.
    """
    from atlas.logs import configure_logging

    configure_logging(get_config())
    # HPACK-56: on Windows the Proactor event loop can accept a socket that a
    # client already reset, which surfaces as a ConnectionResetError outside any
    # request task. Install the bounded accept guard before the server serves.
    try:
        from atlas.runtime.proactor_guard import install_proactor_accept_guard

        install_proactor_accept_guard()
    except (ImportError, OSError, RuntimeError, ValueError):
        pass
    services = app.state.services
    manager = services.runtime_mgr
    global model_mgr, memory, orchestrator, mcp_client, local_execution, computer_use
    global skill_mgr, skill_registry, scheduler, usage_ledger
    global capability_bus, cua_backend, browser_use, agent_backend_host
    global projects, durable, plugin_runtime, notifications, web_runtime, custom_tools, telegram_service
    # W10 persistent-always-on singletons (module-level, reset per lifespan).
    global channel_manager, gateway_bridge, heartbeat_service
    global approval_service, approval_audit

    # S1: fresh per-lifespan component registry (restarts must not inherit a
    # previous run's states); created before anything can mark.
    startup = StartupComponents()
    startup.mark_core_ready(False)
    services.startup = startup
    # The task index is independent of the conversation DB and only needs the
    # data root; construct it before requests so the settings/search routes do
    # not race a lazy first write.
    try:
        from atlas.task_index import build_task_index_repo

        if getattr(services, "task_index", None) is None:
            services.task_index = build_task_index_repo(get_config())
    except (ImportError, OSError, ValueError, RuntimeError) as exc:
        log.warning("task_index.init_failed", error=str(exc))
    # Backend-authoritative product snapshots have no external dependency to
    # open; keep the app-local projector explicit in the composition root so a
    # bare AppServices and the production lifespan agree on who owns revisions.
    if getattr(services, "product_projection", None) is None:
        from atlas.api.product_projection import ProductProjection

        services.product_projection = ProductProjection()
    for component_name in COMPONENT_NAMES:
        startup.mark(component_name, "starting")

    for resource_name in (
        "model_mgr", "memory", "projects", "durable", "plugin_runtime", "notifications",
        "orchestrator", "mcp_client", "local_execution", "computer_use", "capability_bus",
        "cua_backend", "browser_use", "agent_backend_host", "web_runtime", "custom_tools",
        "telegram_service", "skill_mgr", "skill_registry", "scheduler", "usage_ledger",
        "channel_manager", "gateway_bridge", "heartbeat_service",
        "approval_service", "approval_audit",
    ):
        globals()[resource_name] = None
    deferred_startup: asyncio.Task[None] | None = None
    routes_before_lifespan_extensions = len(app.routes)
    startup_aborted = False
    resume_task: asyncio.Task[None] | None = None
    pr_monitor_task: asyncio.Task[None] | None = None
    idle_queue_task: asyncio.Task[None] | None = None
    mail_trigger_task: asyncio.Task[None] | None = None
    busy_summary_task: asyncio.Task[None] | None = None
    kanban_dispatch_task: asyncio.Task[None] | None = None
    # Wave 6 F09 extension workers. They own real app-local state; the schedule
    # driver is a polling task stopped in the lifespan's finally block.
    schedule_engine: Any | None = None
    job_engine: Any | None = None
    connector_service: Any | None = None
    mcp_manager: Any | None = None
    mcp_autostart_task: asyncio.Task[None] | None = None
    # PACK-47: one lifecycle owns the ScheduleEngine driver and the JobEngine.
    # The handle is assigned before the first await that can fail, so teardown
    # never reads an unbound local.
    scheduling_handle: Any | None = None
    stream_degradation_dispose: Any = None
    cancelled = False
    try:
        model_mgr = ModelManager()
        memory = MemoryStore()
        await memory.init()
        usage_ledger = UsageLedger(get_config().db_path)
        await usage_ledger.init()
        projects = ProjectStore(get_config().db_path.parent / "projects.db")
        await projects.init()
        cfg = get_config()
        durable = DurableBackend(cfg.db_path.parent / "dbos.sqlite")
        durable.set_dispatcher(_durable_dispatcher, asyncio.get_running_loop())
        # S2.1/S5: durable.start() — the DBOS launch + system-DB migrations — is
        # the deferred ``dbos`` component; the lifespan continues meanwhile.

        # W6: pin HERMES_HOME before the Atlas engine initializes — importing this
        # module pins the machine-level local-runtime home exactly once (setdefault).
        import atlas.engine.local_runtime_adapter  # noqa: F401  # W6 integration touchpoint

        await manager.init(cfg.db_path)

        # HPACK-56 wiring: the bounded per-socket queue and the stall watchdog
        # are opt-in at construction so unit tests keep synchronous ``send``
        # assertions. Production turns both on here; ATLAS_WS_BACKPRESSURE=0
        # keeps the old direct ``ws.send_json`` path. The watchdog ticks every
        # 30s and notifies at most once per stalled episode.
        manager.enable_backpressure()
        manager.start_stall_watchdog()

        # Emergency stop must reach live runs: the REST route sets the process
        # latch, and this subscriber latches every active run's cancel event.
        # New runs are refused in ``_handle_run_start_inner``.
        from atlas.engine.kernel import estop

        def _cancel_runs_on_estop() -> None:
            for run in list(manager.runs.values()):
                try:
                    run.cancel_event.set()
                except (AttributeError, RuntimeError, TypeError):
                    continue

        unsubscribe_estop = estop.subscribe(_cancel_runs_on_estop)

        # Approval seam: constructed on the critical path because the first tool
        # call can ask for a decision before the deferred components finish. The
        # audit trail lives beside the main database, never in data/memory.
        from atlas.safety.approval_audit import ApprovalAuditLog
        from atlas.safety.approval_service import ApprovalService

        approval_audit = ApprovalAuditLog(cfg.db_path.parent / "approval-audit.jsonl")
        approval_service = ApprovalService(audit=approval_audit)
        services.approval_audit = approval_audit
        services.approval_service = approval_service

        # S2.2: the real MCPClient is constructed + started by the deferred ``mcp``
        # component (the heavy mcp import chain is paid after uvicorn binds). The
        # proxy keeps every existing consumer working in the meantime.
        mcp_client = _DeferredMCPClient()

        # S2: the runtime constructors stay on the critical path; only their
        # modules' imports are function-local so module import stays light.
        from atlas.tools.computer_use import ComputerUseRuntime
        from atlas.tools.custom_tools import CustomToolStore
        from atlas.tools.local_execution import LocalExecutionRuntime
        from atlas.tools.web import WebRuntime

        local_execution = LocalExecutionRuntime()
        cua_backend = CuaBackend()
        computer_use = ComputerUseRuntime(cua_backend=cua_backend)
        # The helper broker is what mints/verifies one-time sidecar tokens. It
        # must exist in production even when no signed helper binary is
        # installed, otherwise every helper route answers "broker unavailable".
        try:
            from atlas.config import DATA_ROOT
            from atlas.cua.broker import HelperBroker
            from atlas.cua.helper_lifecycle import HelperLifecycle
            from atlas.cua.process_tokens import (
                lifecycle_env_provider,
                set_trusted_process_env_provider,
            )

            broker = HelperBroker()
            lifecycle = HelperLifecycle(archive_root=DATA_ROOT, broker=broker)
            computer_use.cua.attach_helper_broker(broker)
            # The router and the trusted-process token provider must share the
            # same lifecycle (and broker) as the service route gate.
            app.state.cua_helper_lifecycle = lifecycle
            set_trusted_process_env_provider(lifecycle_env_provider(lifecycle))
        except (ImportError, OSError, RuntimeError, ValueError):
            log.warning("cua.helper_broker_unavailable", exc_info=True)
        capability_bus = CapabilityBus(dict(cfg.raw.get("integrations", {})))
        browser_use = BrowserUseAdapter()
        agent_backend_host = AgentBackendHost()

        skill_mgr = SkillManager()
        # E2: feed the one shared skill index from every source. External skills are
        # strictly opt-in via `extensions.external_skills`; `hermes_skills` remains
        # a deprecated compatibility alias. The new key wins when both are set.
        # dirs join through _refresh_extension_sources once plugin_runtime exists.
        # DSH-parity roots are production-configurable through the same extension
        # point: `extensions.custom_skill_dirs` / `runtime_skills_dir` /
        # `bundled_skills_dir`; absent directories leave the source ladder as-is.
        # The shared manager holds only workspace-independent sources: project
        # roots (.dsh/.agents/.claude) are composed per run from the session
        # workspace inside run_drive, never from this process-wide default.
        from atlas.skills import skill_source_config_overrides

        for source in default_skill_sources(**skill_source_config_overrides(cfg)):
            skill_mgr.register_skill_source(source)
        # S2.3: skill_mgr.scan_skills() is the deferred ``skills`` component; the
        # SkillManager object and its sources exist from here on.
        custom_tools = CustomToolStore(cfg.db_path.parent / "tools")
        from atlas.skills.agent_collections import _registry_path
        _registry_override = _registry_path()
        skill_registry = SkillRegistry(
            _registry_override if _registry_override is not None
            else cfg.db_path.parent / "skill-registry.db"
        )
        _register_local_skills(skill_mgr, skill_registry)
        capabilities = AgentCapabilityRegistry()
        # S2.3: the per-skill capability loop (iterates skill_mgr.list_skills())
        # moved to the deferred ``skills`` component; the handlers below read the
        # manager/registry lazily and stay critical.
        register_skill_dependency_capability(capabilities, skill_mgr, skill_registry, mcp_client)
        register_skill_discovery_capability(capabilities, skill_registry)
        register_skill_catalog_capabilities(capabilities, skill_catalog_provider, skill_registry)
        checkpoints = ShadowGitCheckpointStore(cfg.db_path.parent / "checkpoints")
        bundles = PluginBundleDiscovery()
        capabilities.register(
            "local.full_access",
            description="Canonical P18A local execution tools (PowerShell, process, files, Git).",
            handler=lambda _inputs: local_execution.get_tools_for_llm(),
            source="atlas-p18a",
        )
        capabilities.register(
            "computer.cua.status", description="Connect to Cua Driver and return runtime metadata.",
            handler=lambda _inputs: cua_backend.connect(), source="trycua/cua",
        )
        capabilities.register(
            "computer.cua.tools", description="List installed Cua Driver computer tools.",
            handler=lambda _inputs: cua_backend.tools(), source="trycua/cua",
        )
        capabilities.register(
            "computer.cua.call", description="Call a Cua Driver computer tool by name.",
            handler=lambda inputs: cua_backend.call(
                str(inputs["name"]), dict(inputs.get("arguments", {})),
            ), source="trycua/cua",
        )
        capabilities.register(
            "computer.pywinauto.windows", description="List visible Windows UIA windows.",
            handler=lambda _inputs: list_uia_windows(), source="pywinauto",
        )
        capabilities.register(
            "browser.use.open", description="Open a URL in Browser Use and return page state.",
            handler=lambda inputs: browser_use.open(
                str(inputs["url"]), cdp_url=inputs.get("cdp_url"),
            ), source="browser-use/browser-use",
        )
        capabilities.register(
            "browser.use.task", description="Run a Browser Use Agent task against a web page.",
            handler=lambda inputs: browser_use.task(
                str(inputs["goal"]),
                start_url=inputs.get("start_url"),
                model=inputs.get("model"),
                session_options=dict(inputs.get("session_options", {})),
            ), source="browser-use/browser-use",
        )
        capabilities.register(
            "coding.ast_grep.run", description="Run ast-grep against a repository path.",
            handler=lambda inputs: ast_grep_capability.run(
                list(inputs.get("arguments", [])), cwd=str(inputs["cwd"]),
            ), source="ast-grep/ast-grep",
        )
        capabilities.register(
            "coding.repo_map", description="Generate an Aider repository map.",
            handler=lambda inputs: repo_map(str(inputs["path"]), int(inputs.get("budget", 1024))),
            source="Aider-AI/aider",
        )
        capabilities.register(
            "durable.dbos.status", description="Report DBOS installation and database readiness.",
            handler=lambda _inputs: dbos_status(), source="dbos-inc/dbos-transact-py",
        )
        web_runtime = WebRuntime()
        capabilities.register(
            "web.search",
            description="Search the live web through the Atlas provider chain (Bocha, Exa, Brave, free tiers, ddgs).",
            handler=lambda inputs: web_runtime.web_search(
                str(inputs.get("query", "")), int(inputs.get("max_results", 5)),
            ),
            source="atlas/websearch",
        )
        capabilities.register(
            "web.fetch",
            description="Read a web page and return its main text (local reader, vendor fallback).",
            handler=lambda inputs: web_runtime.web_fetch(
                str(inputs.get("url", "")), int(inputs.get("max_chars", 15000)),
            ),
            source="atlas/websearch",
        )
        capabilities.register(
            "notifications.send",
            description="Send a user notification through the configured Apprise targets.",
            handler=lambda inputs: notifications.notify(
                str(inputs.get("title", "Atlas")), str(inputs.get("body", "")),
            ),
            source="caronc/apprise",
        )
        capabilities.register(
            "durable.agent_task.run",
            description="Run one agent task as a DBOS durable workflow (crash-resumable).",
            handler=lambda inputs: durable.run_agent_task({
                "task_id": str(inputs.get("task_id", "adhoc")),
                "message": str(inputs.get("message", "")),
            }),
            source="dbos-inc/dbos-transact-py",
        )
        capabilities.register(
            "memory.session_search",
            description="Search past conversation messages (raw history) with surrounding context.",
            handler=lambda inputs: memory.session_search(
                str(inputs.get("query", "")),
                limit=int(inputs.get("limit", 8)),
                context=int(inputs.get("context", 2)),
            ),
            source="atlas-memory",
        )
        capabilities.register(
            "agent.execute_code",
            description="Run a bounded Python workflow through the shared Atlas tool bridge.",
            handler=lambda inputs: CodeActRuntime(
                AtlasToolBridge(local_execution, computer_use, mcp_client, checkpoints),
            ).execute(str(inputs["code"])),
            source="Atlas execute_code pattern",
        )
        capabilities.register(
            "agent.compact_context",
            description="Snapshot resume-critical task context before compaction.",
            handler=lambda inputs: orchestrator.context_maintenance.compact(inputs),
            source="Codex/OpenCode context maintenance",
        )
        capabilities.register(
            "agent.compaction.should_trigger",
            description="Return whether a session has reached its configured compaction threshold.",
            handler=lambda inputs: {
                "should_compact": orchestrator.context_maintenance.should_compact(
                    list(inputs.get("messages", [])),
                    message_limit=int(inputs.get("message_limit", 80)),
                    character_limit=int(inputs.get("character_limit", 80_000)),
                ),
            },
            source="Codex/OpenCode context maintenance",
        )
        capabilities.register(
            "workspace.checkpoint.create",
            description="Snapshot explicitly scoped workspace paths outside the repository.",
            handler=lambda inputs: checkpoints.create_checkpoint(
                str(inputs["workspace"]), list(inputs["paths"]),
            ),
            source="google-gemini/gemini-cli",
        )
        capabilities.register(
            "workspace.checkpoint.list",
            description="List Atlas shadow checkpoints, optionally for one workspace.",
            handler=lambda inputs: checkpoints.list_checkpoints(inputs.get("workspace")),
            source="google-gemini/gemini-cli",
        )
        capabilities.register(
            "workspace.checkpoint.restore",
            description="Restore the scoped paths in an Atlas shadow checkpoint.",
            handler=lambda inputs: checkpoints.restore_checkpoint(str(inputs["checkpoint_id"])),
            source="google-gemini/gemini-cli",
        )
        capabilities.register(
            "plugin.bundle.discover",
            description="Discover normalized plugin bundle declarations and plain Atlas Skills.",
            handler=lambda _inputs: bundles.discover([SKILLS_DIR], skill_mgr.list_skills()),
            source="ZCode/Gemini plugin manifest pattern",
        )
        if agent_backend_host:
            capabilities.register(
                "agent.delegate_task",
                description="Delegate one bounded investigation to a disposable Agent session.",
                handler=lambda inputs: DelegationService(
                    agent_backend_host, orchestrator.hooks,
                ).delegate_task(
                    str(inputs["goal"]), inputs.get("context"), inputs.get("tool_profile"),
                ),
                source="Atlas disposable delegation pattern",
            )

        orchestrator = AgentOrchestrator(
            model_mgr=model_mgr, memory=memory, mcp_client=mcp_client,
            capability_registry=capabilities,
            local_execution=local_execution,
            computer_use=computer_use,
            agent_backend_host=agent_backend_host,
            web_runtime=web_runtime,
            skill_manager=skill_mgr,
            projects=projects,
            # One store: the Agent's automatic snapshots must be the ones restore and diff read.
            checkpoint_store=checkpoints,
            custom_tools=custom_tools,
            # web_extractor omitted (H8): the orchestrator falls back to its lazy
            # _default_web_extractor(), so the web_extract import only happens on
            # first use instead of on the critical path.
        )

        # PACK-19: one durable Ralph round is one fresh delegated child. The
        # orchestrator owns the only delegation service whose ``atlas_runner``
        # is wired to the subagent manager; constructing a second
        # DelegationService here would leave it without a runner and every
        # round would fail with "Atlas 子任务执行器尚未就绪".
        delegation = getattr(orchestrator, "_delegation", None)
        if delegation is not None:
            from atlas.ralph import delegation_runner, get_controller

            get_controller().set_runner(delegation_runner(delegation))

        plugin_runtime = PluginRuntime(
            [PROJECT_ROOT / "plugins", get_config().db_path.parent / "plugins"],
            get_config().db_path.parent / "plugins" / "state.json",
        )
        # Install-time build decisions use the same approval seam as tool calls:
        # one pending list, one audit trail, one settle path. Without this the
        # runtime degrades to an isolated service and records that on the
        # operation, so a missing wire is visible instead of silent.
        plugin_runtime.set_approval_service(approval_service)
        if orchestrator is not None:
            orchestrator._plugin_runtime = plugin_runtime
        # S2.4: plugin_runtime.load_all(...) + _refresh_extension_sources() are the
        # deferred ``plugins`` component (after the initial skill scan).

        # B-F06: the DeepSeek account session (browser authorization + grant in
        # the OS credential store). Construction only reads the stored grant, so
        # it can stay on the critical path; the callback listener starts on the
        # first sign-in. The web-search provider asks this service for an
        # inference token only while no API key is configured.
        from atlas.credentials.deepseek_account import AccountConfig, DeepSeekAccountService
        from atlas.websearch.providers.deepseek import set_account_token_source

        account_config_raw = get_config().get("account.deepseek", {})
        deepseek_account_service = DeepSeekAccountService(
            AccountConfig.from_config(account_config_raw if isinstance(account_config_raw, dict) else {}),
        )
        services.deepseek_account = deepseek_account_service
        set_account_token_source(
            deepseek_account_service.token_for_inference,
            reject=deepseek_account_service.invalidate_token,
        )

        # (S2.5) H3/H5 seam: the once-per-process engine registrations moved to the
        # deferred ``engine_registrations`` component.

        notifications = NotificationBus()

        # -- W10 persistent-always-on wiring (agents / channels / heartbeat / automation) --
        agents_service = PersistentAgentService()
        from atlas.api.agent_router import set_agent_service, set_conversation_lookup

        set_agent_service(agents_service)
        set_conversation_lookup(_conversation_summary)
        app.state.services.persistent_agents = agents_service
        app.state.services.agent_conversation_lookup = _conversation_summary

        channel_manager = ChannelManager(
            db_path=cfg.db_path.parent / "channels.sqlite",
            config_path=cfg.db_path.parent / "channel-configs.json",
        )
        app.state.services.channel_manager = channel_manager

        async def transcribe_channel_audio(payload: bytes) -> str:
            asr = app.state.services.asr_manager
            if asr is None:
                asr = app.state.services.asr_manager = ASRManager()
            return await asr.transcribe_audio_bytes_async(payload)

        channel_manager.audio_transcriber = transcribe_channel_audio
        register_builtin_channels(channel_manager.register_channel)
        channel_workspace = _default_workspace()

        async def submit_channel_run(conn_id: str, data: dict[str, Any]) -> None:
            await _handle_run_start(conn_id, data, manager)

        async def channel_recovery_notice(run_id: str, message: str) -> None:
            run = manager.runs.get(run_id)
            if run is None:
                return
            env = run.next_envelope("run.recovery.notice", {"message": message})
            await manager.send_run(run, env, "channel")

        gateway_bridge = GatewayBridge(
            manager=channel_manager,
            db_path=cfg.db_path.parent / "channels.sqlite",
            submit_run=submit_channel_run,
            get_run=manager.runs.get,
            recovery_notice=channel_recovery_notice,
            read_answer=_read_conversation_answer,
            create_conversation=_create_channel_conversation,
            default_workspace=str(channel_workspace) if channel_workspace else None,
            set_agent_status=_set_agent_status_quiet,
            # H7 §9.1/§9.2: the configured defaults and the per-agent profile rung
            # of the permission ladder finally reach production wiring.
            default_permission_mode=get_config().gateway_default_permission_mode,
            approval_timeout_seconds=get_config().gateway_approval_timeout_seconds,
            get_agent=_channel_agent_profile,
        )
        channel_manager.set_dispatcher(gateway_bridge.dispatch)
        _sync_channel_routing(agents_service, channel_manager)
        from atlas.api.channel_router import set_channel_manager

        set_channel_manager(channel_manager)

        heartbeat_service = HeartbeatService(_AtlasHeartbeatHost(), root=cfg.db_path.parent / "heartbeat")

        # W8 group chat: singletons bound in order (service → orchestrator). The real
        # dispatcher drives member turns through the same engine seam as
        # heartbeat/automation — never a second agent core. Room log + watermarks
        # live under data/groups/<group_id>/ (the orchestrator's store.root).
        group_service = GroupService(GroupStore(cfg.db_path.parent), lookup=agents_service)
        group_orchestrator = GroupOrchestrator(
            group_service, dispatcher=_dispatch_group_member_turn,
        )
        from atlas.api.group_router import set_group_orchestrator, set_group_service

        set_group_service(group_service)
        set_group_orchestrator(group_orchestrator)

        automation_engine = AutomationEngine(
            AutomationStore(cfg.db_path.parent / "automations.toml"),
            heartbeat_tick=_automation_heartbeat_tick,
            dispatch_turn=_automation_dispatch_turn,
            deliver=_automation_deliver,
        )
        set_automation_engine(automation_engine)
        # S2.7: the engine start + heartbeat reconcile are the deferred
        # ``automation`` component, gated on the ``dbos`` component (W10).

        from atlas.api import agent_skills_router, device_router, local_models_router
        from atlas.engine.local_runtime_adapter import LocalRuntimeAdapter
        from atlas.skills.agent_collections import AgentSkillCollections
        from atlas.skills.proposals import SkillProposalStore

        local_models_router.set_adapter(LocalRuntimeAdapter(cfg.get("local_runtime", {})))
        device_registry = DeviceRegistry(cfg.db_path.parent / "devices" / "devices.json")
        device_registry.register_self()
        from atlas.devices.pairing import PairingStore
        channel_manager.pairing_store = PairingStore(device_registry.path.parent / "device-pairing.sqlite")
        takeover_machine = TakeoverStateMachine()
        # Legacy singletons stay queryable for standalone mounts; the app's own
        # request handlers read the same instances through app.state services.
        device_router.set_registry(device_registry)
        device_router.set_takeover(takeover_machine)
        services.device_registry = device_registry
        services.takeover = takeover_machine
        agent_skills_router.set_collections(AgentSkillCollections(skill_registry))
        # The same instances go into the request container. The router globals keep
        # standalone mounts working (see the comment above), but a field that only
        # ever holds ``None`` is a field nobody can call — so wire it here rather
        # than leave /api/introspect reporting it as unbound forever.
        services.agent_skill_collections = agent_skills_router.get_collections()
        # The proposal apply path writes skill payloads through the ONE market save
        # path (register_local + rescan) — without it approve() reports 503 market_unwired.
        from atlas.api.skills_market_router import get_market

        agent_skills_router.set_proposals(SkillProposalStore(
            skill_registry, market=get_market(),
            collections=agent_skills_router.get_collections(),
        ))
        services.skill_proposals = agent_skills_router.get_proposals()
        services.skills_market_supplier = get_market
        # -- end W10 wiring --

        # S2.8/S2.9/S2.6: scheduler start, the telegram fallback poll and
        # channel_manager.start() are deferred components.

        # DEPRECATED (W10): the legacy TelegramService polling loop is retired in
        # favour of the channel gateway's telegram adapter (atlas.channels.adapters
        # .telegram + ChannelManager + gateway bridge). The service object stays —
        # /api/telegram settings/test_token and run approval keyboards depend on it —
        # but its getUpdates poll only starts when the gateway's telegram channel is
        # NOT enabled, so the two stacks never double-poll the same bot token.
        telegram_service = TelegramService(
            cfg.db_path.parent / "telegram.json",
            owns_lease=_owns_scheduler_lease,
            submit_task=_telegram_submit_task,
            command_handler=_telegram_command,
        )
        # (telegram_service.start() — the deferred ``telegram`` component.)

        # Keep request and WebSocket dependencies bound to this lifespan's service root.
        services.config = get_config()
        for service_name in (
            "model_mgr", "memory", "orchestrator", "mcp_client", "local_execution",
            "computer_use", "skill_mgr", "skill_registry", "scheduler", "capability_bus",
            "cua_backend", "browser_use", "agent_backend_host", "projects", "durable",
            "plugin_runtime", "notifications", "web_runtime", "custom_tools",
            "telegram_service", "usage_ledger", "channel_manager", "gateway_bridge",
            "heartbeat_service",
        ):
            setattr(services, service_name, globals().get(service_name))
        # persistent_agents / group_service / group_orchestrator live only as
        # lifespan locals — the globals sweep above can never see them, so bind
        # them explicitly (globals().get() would clobber them back to None).
        services.persistent_agents = agents_service
        services.agent_conversation_lookup = _conversation_summary
        services.group_service = group_service
        services.group_orchestrator = group_orchestrator
        # Office live-control state belongs to this app lifespan and must be
        # available before the first task-pane request arrives.
        services.office_live_sessions = {}
        # Wave 6 F09 extension services: constructed synchronously (no I/O) so
        # their tools can be registered before the first turn. The schedule
        # driver dispatches through the same agent-turn seam the durable
        # automation engine uses.
        from atlas.automation.schedule_engine import ScheduleEngine
        from atlas.automation.schedule_store import default_schedule_state_path
        from atlas.connectors.service import ConnectorService
        from atlas.jobs.engine import JobEngine
        from atlas.mcp.integration import build_manager
        from atlas.mcp.manager import McpOwnerContext

        try:
            schedule_timezone = cfg.user_timezone
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            # a bad timezone must not block startup
            log.warning("schedule.timezone_fallback", value=str(cfg.get("scheduler.timezone", "")))
            schedule_timezone = "UTC"
        # Wave 7 A4: a service pre-populated by the caller/test is authoritative.
        # Reuse it instead of silently building a second engine over the same
        # state file or ledger.
        schedule_engine = getattr(services, "schedule_engine", None) or ScheduleEngine(
            default_schedule_state_path(), default_timezone=schedule_timezone,
        )

        async def _dispatch_scheduled_turn(payload: dict[str, Any]) -> dict[str, Any]:
            from atlas.api.run_drive import _automation_dispatch_turn, _goal_session_id

            message = str(payload.get("message") or "")
            task_id = str(payload.get("task_id") or "schedule")
            # Engine goal rows keep action="goal" for API compatibility; their
            # objective lives in the engine goal state (the same authority the
            # old scheduler's _run_scheduled_goal used), never in the literal
            # action string.
            if str(payload.get("action") or "") == "goal" or str(
                payload.get("action") or ""
            ).startswith("agent:__atlas_goal__:"):
                try:
                    from atlas.config import DATA_ROOT
                    from atlas.engine.session_sync import goal_state

                    state = await asyncio.to_thread(
                        goal_state, DATA_ROOT / "engine", _goal_session_id(task_id),
                    )
                    if state and str(state.get("status") or "") != "active":
                        # A paused/completed goal must not run just because the
                        # schedule cadence is still active (old goal runner had
                        # the same guard).
                        return {"text": "", "skipped": "goal_not_active"}
                    objective = str((state or {}).get("goal") or "").strip()
                    if objective:
                        message = objective
                except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
                    # a missing goal row keeps the old message
                    log.warning("schedule.goal_state_unavailable", task_id=task_id)
            return await _automation_dispatch_turn({
                "automation_id": task_id,
                "conversation_id": (
                    str(payload.get("session_id") or "")
                    or f"schedule-{task_id}"
                ),
                "message": message,
                "workspace": str(payload.get("workspace") or "") or None,
            })

        schedule_engine.set_dispatch(_dispatch_scheduled_turn)

        # Wave 8 W8-3: a goal row runs the execute → judge → continue loop from
        # the engine dispatch. The old AtlasScheduler callback remains reachable
        # only for embedded apps/tests that never wire this runner.
        if hasattr(schedule_engine, "set_goal_dispatch"):
            from atlas.automation.goal_judge import (
                GoalCycleRunner,
                GoalTurnNotReadyError,
                SessionSyncGoalApi,
                build_model_judge,
            )

            async def _run_goal_turn(request: Any) -> str:
                active = globals().get("orchestrator")
                if active is None:
                    # The schedule driver starts before deferred startup finishes;
                    # a retry keeps the goal active instead of pausing it.
                    raise GoalTurnNotReadyError("orchestrator is not ready")

                async def deny_unapproved(
                    _event_id: str, _tool_name: str, _payload: dict[str, Any],
                ) -> str:
                    return "deny"

                text: list[str] = []
                message_id = ""
                async for event in active.run(
                    message=request.prompt,
                    conversation_id=request.session_id,
                    approval_callback=deny_unapproved,
                    source_run_id=request.run_id,
                ):
                    event_type = event.get("type")
                    if event_type == "error":
                        raise RuntimeError(
                            str(event.get("detail") or "Goal execution failed.")
                        )
                    if event_type == "chunk":
                        piece = event.get("content", "")
                        if isinstance(piece, str):
                            text.append(piece)
                    elif event_type in {"token", "text", "response_delta"}:
                        piece = event.get(
                            "content", event.get("text", event.get("delta", ""))
                        )
                        if isinstance(piece, str):
                            text.append(piece)
                    if event_type == "done":
                        message_id = str(event.get("message_id") or "")
                body = "".join(text)
                if not body and message_id and globals().get("memory") is not None:
                    # Same fallback as the retired callback: a turn that only
                    # persisted its assistant message still feeds the judge.
                    from atlas.api.run_drive import _session_messages

                    messages = await _session_messages(request.session_id)
                    saved = next(
                        (
                            item.get("content", "")
                            for item in reversed(messages)
                            if item.get("id") == message_id
                            and item.get("role") == "assistant"
                        ),
                        "",
                    )
                    if isinstance(saved, str):
                        body = saved
                return body

            def _goal_judge(goal: str, response: str, state: Any):
                judge = build_model_judge(globals().get("model_mgr"))
                if judge is None:
                    raise RuntimeError("goal judge model is not wired")
                return judge(goal, response, state)

            schedule_engine.set_goal_dispatch(
                GoalCycleRunner(
                    turn_runner=_run_goal_turn,
                    judge=_goal_judge,
                    goal_api=SessionSyncGoalApi(),
                )
            )

        job_engine = getattr(services, "job_engine", None) or JobEngine(cfg.db_path.parent / "jobs")
        connector_service = getattr(services, "connector_service", None) or ConnectorService()
        # The manager owns per-profile MCP servers. Wave 7 A2 auto-mounts the
        # configured tables below; an existing manager is reused verbatim.
        mcp_manager = getattr(services, "mcp_manager", None)
        if mcp_manager is None:
            mcp_manager = build_manager(
                context=McpOwnerContext(owner="local"),
                approval_service=approval_service,
            )
        services.schedule_engine = schedule_engine
        services.job_engine = job_engine
        # PACK-47 single-track lifecycle: ScheduleEngine is the only schedule
        # authority and one handle owns its driver plus the JobEngine (ledger
        # load, orphan recovery and bounded stop). A legacy AtlasScheduler that
        # an embed already started is stopped and unbound here; the legacy
        # start gate then keeps the deferred component from re-creating it.
        from atlas.automation.scheduling_lifecycle import start_scheduling_services

        scheduling_handle = await start_scheduling_services(services)
        services.connector_service = connector_service
        # PACK-42: the HTTP connector lifecycle resolves through the same
        # ConnectorService this server owns — one document, one instance.
        from atlas.credentials.connector_credentials import (
            ConnectorCredentialStore,
            set_connector_credentials,
        )

        set_connector_credentials(ConnectorCredentialStore(connector_service))
        services.mcp_manager = mcp_manager
        # W8-2/W8-5: claim the legacy default path before deferred startup can
        # construct its own client, so the same tools.servers table is never
        # spawned twice. Disabled/safe-mode manager keeps the old opt-out.
        try:
            from atlas.mcp.startup import manager_autostart_enabled

            if manager_autostart_enabled(cfg):
                claim_default = getattr(mcp_manager, "claim_default_path", None)
                if callable(claim_default):
                    claim_default()
        except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
            # a broken config must not block startup
            log.warning("mcp.default_path_claim_failed")
        from atlas.w6_extension_tools import register_extension_tools

        register_extension_tools(services)
        # W9-2/W9-3: app-owned deliverable index/tracker and team board, plus the
        # process-wide accessors the kernel tools resolve. Construction is
        # inert (no DB I/O), so it belongs on the critical path.
        from atlas.deliverables.registry import DeliverableRegistry, set_registry
        from atlas.deliverables.tracker import WorkspaceChangeTracker
        from atlas.team.coordinator import TeamCoordinator, set_coordinator
        from atlas.team.events import install_team_event_emitter

        services.deliverables = DeliverableRegistry()
        services.deliverable_tracker = WorkspaceChangeTracker(services.deliverables)
        set_registry(services.deliverables)
        services.team_coordinator = TeamCoordinator()
        set_coordinator(services.team_coordinator)
        install_team_event_emitter(services, services.team_coordinator)
        # W9-1: stream degradation markers become a desktop frame instead of a
        # log-only signal, so the GUI can explain a stalled/retried reply.
        def _noop_disposer() -> None:
            return None

        try:
            from atlas.models.stream_degradation_bridge import (
                install_stream_degradation_bridge,
            )

            stream_degradation_dispose = install_stream_degradation_bridge(services)
        except (ImportError, RuntimeError, OSError, ValueError, TypeError, AttributeError):
            stream_degradation_dispose = _noop_disposer
            log.warning("stream.degradation_bridge_failed", exc_info=True)

        async def _autostart_mcp_manager() -> None:
            global mcp_client
            from atlas.mcp.startup import autostart_mcp_manager

            try:
                report = await autostart_mcp_manager(services, config=cfg)
            except Exception:  # noqa: BLE001 - MCP must never block the lifespan
                log.exception("mcp.manager_autostart_failed")
                return
            payload = report.as_dict()
            # W8-5: the manager-backed view is the canonical legacy-shaped seam
            # for skill snapshots, expert mode and the tools/resources routes.
            bound = getattr(services, "mcp_client", None)
            if bound is not None and getattr(bound, "legacy_client", None) is not None:
                mcp_client = bound
            if report.failed or report.error:
                log.warning("mcp.manager_autostart_degraded", **payload)
            else:
                log.info("mcp.manager_autostart_ready", **payload)

        # Config reading/connection happens after the critical path: the API is
        # already serving when a slow third-party MCP server starts.
        mcp_autostart_task = asyncio.create_task(
            _autostart_mcp_manager(), name="atlas-mcp-manager-autostart",
        )
        # Give every wired service a registered owner without changing a single
        # read site: the fields stay authoritative for `services.<field>`, and
        # the registry records who provided each one so a teardown can remove
        # exactly one contributor's services. Each factory returns the instance
        # already bound, so resolve() can never build a second copy.
        _register_lifespan_services(services)
        manager.services = services

        # W7-4: one app-owned PTY manager. The installer registers the shutdown
        # event so every session's whole process tree is reaped on app exit.
        from atlas.api.terminal_pty_router import install_terminal_pty_lifecycle

        install_terminal_pty_lifecycle(app)

        # At this point config/model managers, the orchestrator, and built-in
        # tool capabilities are wired. Optional integrations continue in the
        # deferred task and do not gate chat readiness.
        startup.mark_core_ready(True)

        # S2: everything deferred starts from here — after uvicorn binds, so
        # /api/health answers while the components come up.
        deferred_startup, routes_before_lifespan_extensions = start_lifespan_components(
            app, services, startup, mcp_autostart_task=mcp_autostart_task,
        )

        # Runs a previous shutdown interrupted resume here: after the core is
        # wired (models, orchestrator, tools) but off the lifespan critical
        # path, so a slow resume never delays /api/health or the first turn.
        resume_task = asyncio.create_task(
            _resume_interrupted_runs(manager),
            name="atlas-resume-interrupted-runs",
        )

        async def monitor_linked_prs() -> None:
            from atlas.pr_automation import PRLinkStore, poll_once

            last_poll: dict[str, float] = {}
            loop = asyncio.get_running_loop()
            while True:
                await asyncio.sleep(15)
                store = PRLinkStore()
                for link in store.all():
                    conversation_id = str(link.get("conversation_id", ""))
                    now = loop.time()
                    interval = max(30, int(link.get("interval_seconds", 180)))
                    if not conversation_id or now - last_poll.get(conversation_id, 0) < interval:
                        continue
                    last_poll[conversation_id] = now

                    link_root = str(link.get("root", "") or "")
                    link_conversation = conversation_id

                    def run_fix(conversation: str, prompt: str, root: str = link_root) -> None:
                        def start() -> None:
                            asyncio.create_task(_handle_run_start("pr-autofix", {
                                "conversation_id": conversation, "content": prompt,
                                "workspace": root, "source": "pr-autofix",
                            }, manager))
                        loop.call_soon_threadsafe(start)

                    def save_link(value: dict[str, Any], conv: str = link_conversation) -> None:
                        store.save(conv, value)

                    def archive(conversation: str) -> None:
                        loop.call_soon_threadsafe(lambda: asyncio.create_task(memory.update_conversation(conversation, archived=True)))

                    try:
                        await asyncio.to_thread(poll_once, link, run_fix=run_fix, archive=archive,
                                                save=save_link)
                    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
                        log.warning("pr_monitor.poll_failed", conversation_id=conversation_id,
                                    error_type=type(exc).__name__)

        pr_monitor_task = asyncio.create_task(monitor_linked_prs(), name="atlas-pr-monitor")

        async def process_idle_queue() -> None:
            """Drive the idle queue's task-level lifecycle.

            One task owns the queue slot at a time. The loop is a reconciler:
            each tick compares a running task with its live run and mirrors
            pause/terminal/resident/input-takeover instead of blocking on one
            run for its whole lifetime. Pausing keeps ``run_id``, workspace and
            the model overlay so resume continues the same run.
            """
            from atlas.api import gateway_run_controller
            from atlas.background_tasks import (
                IdleTaskNotFoundError,
                IdleTaskQueue,
                IdleTaskTransitionError,
                idle_ready,
                idle_task_age_seconds,
                idle_task_outcome,
                seconds_since_input,
            )
            from atlas.notifications.busy import status as busy_status

            queue = IdleTaskQueue(cfg.db_path.parent / "idle-tasks.db")
            keep_awake_notified: dict[str, str] = {}
            max_run_seconds = 24 * 3600

            def deferred_notifications() -> int:
                try:
                    return int(busy_status().get("deferred") or 0)
                except (OSError, ValueError, TypeError, KeyError, AttributeError):
                    return 0

            def settle_task_ticket(task_id: str, outcome: str) -> None:
                """Settle the task's open ticket when its run reaches a terminal state."""
                try:
                    from atlas.offpeak_ticket import OffpeakTicketStore, TicketError
                    ticket_store = OffpeakTicketStore(cfg.db_path.parent / "offpeak-tickets.sqlite")
                    for row in ticket_store.list(task_id=task_id):
                        if row.get("state") in {"ready", "active", "paused"}:
                            try:
                                ticket_store.settle(str(row["id"]), outcome=outcome)
                            except TicketError:
                                continue
                except (OSError, ValueError, sqlite3.Error):
                    log.warning("idle_queue.ticket_settle_skipped", task_id=task_id)

            async def start_item(item: dict[str, Any]) -> None:
                task_id = str(item["id"])
                conversation_id = str(item.get("conversation_id") or "").strip() or str(__import__("uuid").uuid4())
                if not str(item.get("conversation_id") or "").strip():
                    queue.bind_conversation(task_id, conversation_id)
                run_id = str(__import__("uuid").uuid4())
                queue.attach_run(task_id, run_id)
                # Claim the off-peak ticket (when the task has one); ticket
                # absence never blocks the local queue.
                try:
                    from atlas.offpeak_ticket import OffpeakTicketStore
                    ticket_store = OffpeakTicketStore(cfg.db_path.parent / "offpeak-tickets.sqlite")
                    open_tickets = [row for row in ticket_store.list(task_id=task_id)
                                    if row.get("state") in {"ready", "active"}]
                    if open_tickets and open_tickets[0]["state"] == "ready":
                        ticket_store.activate(str(open_tickets[0]["id"]))
                except (OSError, ValueError, sqlite3.Error):
                    log.warning("idle_queue.ticket_activate_skipped", task_id=task_id)
                await memory.save_conversation_metadata(
                    conversation_id,
                    title_hint=str(item.get("title") or item["prompt"])[:100],
                )
                try:
                    await _handle_run_start("idle-task", {
                        "run_id": run_id, "conversation_id": conversation_id,
                        "content": str(item["prompt"]), "workspace": str(item.get("workspace") or "") or None,
                        "model": str(item.get("execution_model") or "").strip() or None,
                        "reasoning_effort": str(item.get("execution_reasoning_effort") or "").strip() or None,
                        "permission_preset": str(item.get("permission_preset") or "ask"),
                        "source": "idle-queue",
                    }, manager)
                except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError,
                        RuntimeError, ImportError, AssertionError) as exc:
                    # keep background dispatch alive; the position is retained
                    queue.finish(task_id, "failed", f"{type(exc).__name__}: {exc}")
                    log.warning("idle_queue.run_failed", task_id=task_id, error_type=type(exc).__name__)

            while True:
                dispatched = False
                has_running = False
                try:
                    rows = queue.list()
                    active_input = seconds_since_input()
                    deferred = deferred_notifications()
                    for item in rows:
                        if item.get("status") != "running":
                            continue
                        has_running = True
                        task_id = str(item["id"])
                        run_id = str(item.get("run_id") or "")
                        run = manager.runs.get(run_id) if run_id else None
                        elapsed = idle_task_age_seconds(str(item.get("run_started_at") or ""))
                        if (run is not None and elapsed is not None and elapsed > max_run_seconds
                                and str(getattr(run, "status", "")) not in {
                                    "completed", "failed", "cancelled",
                                }):
                            run.cancel_event.set()
                            queue.finish(task_id, "failed", "运行超过 24 小时，已停止并保留队列位置")
                            settle_task_ticket(task_id, "failed")
                            keep_awake_notified.pop(task_id, None)
                            continue
                        resident_seconds = (
                            idle_task_age_seconds(str(item.get("updated_at") or ""))
                            if item.get("resident") else None
                        )
                        outcome = idle_task_outcome(
                            item, run,
                            seconds_since_input=active_input,
                            deferred_notifications=deferred,
                            resident_seconds=resident_seconds,
                        )
                        action = str(outcome.get("action") or "wait")
                        try:
                            if action == "fail":
                                queue.finish(task_id, "failed", str(outcome.get("error") or "运行未启动或已丢失"))
                                settle_task_ticket(task_id, "failed")
                                keep_awake_notified.pop(task_id, None)
                            elif action == "pause":
                                queue.mark_paused(task_id, run_id)
                                keep_awake_notified.pop(task_id, None)
                            elif action == "finish":
                                queue.finish(
                                    task_id, str(outcome.get("status") or "completed"),
                                    str(outcome.get("error") or ""),
                                )
                                settle_task_ticket(task_id, str(outcome.get("status") or "completed"))
                                keep_awake_notified.pop(task_id, None)
                            elif action == "resident":
                                if not item.get("resident"):
                                    queue.mark_resident(task_id, True)
                                    # A deferred notification would itself count as
                                    # pending follow-up and extend the residence;
                                    # only announce when the bus can deliver now.
                                    if (keep_awake_notified.get(task_id) != run_id
                                            and notifications is not None and deferred == 0):
                                        keep_awake_notified[task_id] = run_id
                                        # Keep the machine awake while the tail of
                                        # the run's replies is still landing.
                                        await notifications.notify(
                                            "Atlas 保持唤醒",
                                            f"闲时任务「{str(item.get('prompt') or '')[:60]}」已收尾，"
                                            "但仍有后台回复或待处理通知；处理完才结束。",
                                        )
                            elif action == "takeover":
                                # Real local input owns the foreground again;
                                # pause the same run instead of cancelling it.
                                paused = await gateway_run_controller.pause(manager, run_id)
                                if paused.error is None:
                                    queue.mark_paused(task_id, run_id)
                                    keep_awake_notified.pop(task_id, None)
                                else:
                                    log.info(
                                        "idle_queue.takeover_pause_skipped",
                                        task_id=task_id, reason=paused.reason,
                                    )
                        except (IdleTaskNotFoundError, IdleTaskTransitionError) as exc:
                            log.info(
                                "idle_queue.transition_skipped",
                                task_id=task_id, error_type=type(exc).__name__,
                            )
                        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError,
                                AttributeError, RuntimeError) as exc:
                            log.warning(
                                "idle_queue.reconcile_failed",
                                task_id=task_id, error_type=type(exc).__name__,
                            )

                    # A paused task keeps the slot: resuming it continues the
                    # original run, so a second task must not start beside it.
                    rows = queue.list()
                    if not any(row.get("status") in {"running", "paused"} for row in rows):
                        forced = any(row.get("run_now") for row in rows if row.get("status") == "queued")
                        if forced or idle_ready(
                            now=datetime.now().astimezone(), start="01:00", end="07:00",
                            idle_minutes=15, seconds_since_input=active_input,
                        ):
                            item = queue.claim_next()
                            if item is not None:
                                dispatched = True
                                has_running = True
                                await start_item(item)
                except asyncio.CancelledError:
                    raise
                except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError,
                        RuntimeError, ImportError, AssertionError) as exc:
                    # keep background dispatch alive
                    log.warning("idle_queue.tick_failed", error_type=type(exc).__name__)
                await asyncio.sleep(2.0 if (dispatched or has_running) else 15.0)

        idle_queue_task = asyncio.create_task(process_idle_queue(), name="atlas-idle-task-queue")

        async def poll_mail_triggers() -> None:
            from atlas.background_tasks import (
                EmailDeduplicator, fetch_matching_imap, get_mail_password, mail_trigger_config,
            )

            loop = asyncio.get_running_loop()
            last_poll = 0.0
            while True:
                await asyncio.sleep(15)
                config = mail_trigger_config()
                if not config.get("enabled") or not config.get("server") or not config.get("username"):
                    continue
                interval = max(30, int(config.get("interval_seconds", 300)))
                if loop.time() - last_poll < interval:
                    continue
                last_poll = loop.time()
                password = get_mail_password(str(config["username"]))
                if not password:
                    continue
                dedupe = EmailDeduplicator(cfg.db_path.parent / "email-trigger-seen.db")
                try:
                    messages = await asyncio.to_thread(fetch_matching_imap, str(config["server"]),
                        str(config["username"]), password, list(config.get("rules", [])), dedupe)
                    for message in messages:
                        conversation_id = str(__import__("uuid").uuid4())
                        run_id = str(__import__("uuid").uuid4())
                        await memory.save_conversation_metadata(conversation_id, title_hint=message["subject"][:100])
                        await _handle_run_start("email-trigger", {
                            "run_id": run_id, "conversation_id": conversation_id,
                            "content": message["task_prompt"], "source": "email-trigger",
                        }, manager)
                except (imaplib.IMAP4.error, sqlite3.Error, OSError, ValueError, TypeError, KeyError,
                        AttributeError, RuntimeError, ImportError, AssertionError) as exc:
                    # do not log server responses or mailbox contents
                    log.warning("mail_trigger.poll_failed", error_type=type(exc).__name__)

        mail_trigger_task = asyncio.create_task(poll_mail_triggers(), name="atlas-mail-trigger")

        async def flush_expired_busy_summary() -> None:
            from atlas.notifications.busy import status as busy_status, take_summary
            previous = busy_status()["busy"]
            while True:
                await asyncio.sleep(10)
                current = busy_status()["busy"]
                if previous and not current:
                    summary = take_summary()
                    if summary and notifications is not None:
                        await notifications.notify("Atlas busy summary", summary)
                previous = current

        busy_summary_task = asyncio.create_task(flush_expired_busy_summary(), name="atlas-busy-summary")

        async def dispatch_kanban_tasks() -> None:
            from atlas.kanban import atlas_kanban_store
            store = atlas_kanban_store()
            active: dict[str, tuple[str, str, float, int]] = {}
            while True:
                await asyncio.sleep(10)
                for task_id, (board_id, run_id, started, timeout) in list(active.items()):
                    run = manager.runs.get(run_id)
                    if run and run.status in {"completed", "failed", "cancelled"}:
                        output = ""
                        last = next((event for event in reversed(run.events) if event.get("event") in {"run.completed", "run.failed", "run.cancelled"}), None)
                        if last:
                            output = str(last.get("detail") or last.get("summary") or last.get("event"))
                        if run.status == "completed":
                            store.update_task(board_id, task_id, {"status": "done", "output": output, "run_id": run_id})
                        else:
                            store.record_failure(board_id, task_id, output or run.status)
                        active.pop(task_id, None)
                    elif asyncio.get_running_loop().time() - started > timeout:
                        if run:
                            run.cancel_event.set()
                        store.record_failure(board_id, task_id, "Task timed out")
                        active.pop(task_id, None)
                for board in store.boards():
                    try:
                        ready = store.dispatch_ready(str(board["id"]), concurrency=3)
                    except (ValueError, OSError):
                        continue
                    for task in ready:
                        task_id, board_id = str(task["id"]), str(task["board_id"])
                        run_id = str(__import__("uuid").uuid4())
                        store.update_task(board_id, task_id, {"run_id": run_id})
                        conversation_id = str(__import__("uuid").uuid4())
                        await memory.save_conversation_metadata(conversation_id, title_hint=str(task["title"])[:100])
                        active[task_id] = (board_id, run_id, asyncio.get_running_loop().time(), int(task.get("timeout_seconds", 1800)))
                        try:
                            await _handle_run_start("kanban-worker", {
                                "run_id": run_id, "conversation_id": conversation_id,
                                "content": str(task["title"]) + ("\n\n" + str(task["description"]) if task.get("description") else ""),
                                "workspace": None, "source": "kanban", "profile_id": str(task.get("assignee") or "") or None,
                            }, manager)
                        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError,
                                RuntimeError, ImportError) as exc:
                            store.record_failure(board_id, task_id, type(exc).__name__)
                            active.pop(task_id, None)

        kanban_dispatch_task = asyncio.create_task(dispatch_kanban_tasks(), name="atlas-kanban-dispatch")

        # Goals persisted by GoalManager survive a restart; the in-run driver that
        # kept them advancing does not. Surface what is still resumable so the
        # console can offer to continue instead of the goal vanishing silently.
        try:
            from atlas.config import DATA_ROOT as _DATA_ROOT
            from atlas.engine.goal_loop import scan_resumable_goals, summarize

            stranded = await asyncio.to_thread(scan_resumable_goals, _DATA_ROOT / "engine")
            if stranded:
                log.info("goal_loop.resumable_goals", extra=summarize(stranded))
        except Exception:
            log.warning("goal_loop.startup_scan_failed", exc_info=True)

        # OTLP export is inert unless an endpoint is configured, so this is a
        # no-op for every install that has not opted in. It lives here rather
        # than at import time for the same reason the goal scan does: the export
        # thread should belong to the app that actually started, and a second
        # app in the same process (tests) must not inherit a tracer provider.
        try:
            from atlas import telemetry as _telemetry

            telemetry_state = _telemetry.setup_telemetry()
            if telemetry_state.get("enabled"):
                log.info("telemetry.ready", endpoint=telemetry_state.get("endpoint"))
                # Product telemetry is caller-selected (S24): the application
                # explicitly chooses this milestone and its attributes only.
                _telemetry.product_event("atlas.app.started", {
                    "version": _telemetry.service_version(),
                })
            else:
                log.debug("telemetry.inert", reason=telemetry_state.get("reason"))
        except Exception:
            log.warning("telemetry.startup_failed", exc_info=True)

        yield  # app is running
    except BaseException:
        startup_aborted = True
        raise
    finally:
        # Flush the OTLP batch before the loop goes away: the exporter's queue is
        # bounded and its schedule delay is 5s, so a normal exit would otherwise
        # drop whatever was traced during the last few seconds.
        try:
            from atlas import telemetry as _telemetry

            if _telemetry.is_enabled():
                await asyncio.to_thread(_telemetry.shutdown)
        except Exception:
            log.warning("telemetry.shutdown_failed", exc_info=True)
        # B-F06: a sign-in callback listener and an in-flight revocation belong to
        # this app; undbind the search-provider token seam before the loop exits so
        # a later app in this process never reads a closed service.
        try:
            from atlas.websearch.providers.deepseek import set_account_token_source

            set_account_token_source(None)
        except (ImportError, AttributeError, TypeError):
            pass
        account_service = getattr(services, "deepseek_account", None)
        if account_service is not None:
            try:
                await account_service.aclose()
            except (OSError, RuntimeError, ValueError, AttributeError, asyncio.CancelledError):
                log.warning("deepseek_account.shutdown_failed", exc_info=True)
        if resume_task is not None:
            resume_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await resume_task
        if pr_monitor_task is not None:
            pr_monitor_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await pr_monitor_task
        if idle_queue_task is not None:
            idle_queue_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await idle_queue_task
        if mail_trigger_task is not None:
            mail_trigger_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await mail_trigger_task
        if busy_summary_task is not None:
            busy_summary_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await busy_summary_task
        if kanban_dispatch_task is not None:
            kanban_dispatch_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await kanban_dispatch_task
        if scheduling_handle is not None:
            from atlas.automation.scheduling_lifecycle import stop_scheduling_services

            with suppress(Exception):
                await stop_scheduling_services(scheduling_handle)
        if callable(stream_degradation_dispose):
            with suppress(Exception):
                stream_degradation_dispose()
        if mcp_autostart_task is not None:
            mcp_autostart_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await mcp_autostart_task
        if mcp_manager is not None:
            with suppress(Exception):
                await asyncio.wait_for(mcp_manager.shutdown(), timeout=10.0)
        if job_engine is not None and getattr(job_engine, "started", False):
            with suppress(Exception):
                await job_engine.shutdown()
        if deferred_startup is not None:
            # Let deferred startup settle before reverse teardown; a stuck step is bounded.
            try:
                await asyncio.wait_for(deferred_startup, timeout=10.0)
            except TimeoutError:
                log.error("startup.deferred_shutdown_timeout")
                startup_aborted = True
            except asyncio.CancelledError:
                startup_aborted = True
                cancelled = bool(asyncio.current_task().cancelling())
                deferred_startup.cancel()
                await asyncio.gather(deferred_startup, return_exceptions=True)
            except Exception:  # noqa: BLE001 — a failed component must not block teardown
                log.exception("startup.deferred_shutdown_error")
        if (
            deferred_startup is not None
            and startup_aborted
            and startup.state("session_migration") == "starting"
        ):
            from atlas.config import DATA_ROOT
            from atlas.session_migration_gate import finish_session_migration

            finish_session_migration(DATA_ROOT / "engine", "failed")

        from atlas.api.deferred_startup import shutdown_lifespan_components

        try:
            await shutdown_lifespan_components(
                app, locals(), routes_before_lifespan_extensions,
            )
        finally:
            try:
                # If shutdown_lifespan_components failed before reaching its
                # owner closure, still await dependent plugin disposers before
                # this lifespan makes its services unavailable.
                await services.service_registry.unregister_owner_async("core:lifespan")
            except ExceptionGroup:
                log.exception("service_registry.final_teardown_failed")
            finally:
                with suppress(Exception):
                    await manager.stop_stall_watchdog()
                with suppress(Exception):
                    await manager.stop_backpressure()
                with suppress(Exception):
                    from atlas.engine.tools.node_repl_tool import aclose_node_repl_manager

                    await aclose_node_repl_manager()
                with suppress(Exception):
                    from atlas.api.workspace_router import _close_all_watch_sessions

                    await _close_all_watch_sessions()
                with suppress(Exception):
                    unsubscribe = vars().get("unsubscribe_estop")
                    if callable(unsubscribe):
                        unsubscribe()
                # A stopped runtime must not advertise its closed services.
                manager.services = None
        if cancelled:
            raise asyncio.CancelledError


# ---------------------------------------------------------------------------
# App factory and lifecycle-owned service root
# ---------------------------------------------------------------------------

runtime_mgr = RuntimeManager()
app = create_app(lifespan=lifespan, services=AppServices(runtime_mgr=runtime_mgr))


_WORKSPACE_IGNORES = {".git", "node_modules", ".venv", "__pycache__", ".atlas-checkpoints"}
_RULE_FILES = ("AGENTS.md", "CLAUDE.md", ".atlas/rules.md", ".atlas/NOTES.md")
_LOADED_RULE_WORKSPACES: set[str] = set()


# W10: agent_router must mount AFTER the literal /api/agents/... routes above
# (/api/agents/external, /api/agents/types): its GET /api/agents/{agent_id}
# would otherwise shadow them, because FastAPI matches routes in registration
# order and the mount block above runs before those literals are declared.
from atlas.api.agent_router import router as agent_router  # noqa: E402

app.include_router(agent_router)

# H5 A9: the run-drive / W10 service glue (run start/resume/trust handlers, the
# _execute_run drive loop, scheduler-goal / telegram / heartbeat / automation /
# group callbacks) now lives in atlas.api.run_drive. Re-export every name here so
# existing ``from atlas.server import X`` imports — and the monkeypatch seams on
# this module's namespace that tests rely on — keep working unchanged.
from atlas.api.run_drive import (  # noqa: E402, I001 — packed to keep this module inside the A9 line budget
    _agent_service, _AtlasHeartbeatHost, _automation_deliver,
    _automation_dispatch_turn, _automation_heartbeat_tick, _bounded_project_notes,
    _channel_agent_profile, _collect_orchestrator_text, _context_file_block,
    _conversation_summary, _create_channel_conversation, _default_workspace,
    _deliver_agent_notification, _dispatch_group_member_turn, _durable_dispatcher,
    _ensure_goal_migrated, _execute_after_rule_trust, _execute_external_agent,
    _execute_run, _goal_session_id, _handle_resume, _handle_rules_trust,
    _handle_run_start, _heartbeat_automation_current, _hook_store, _kanban_store,
    _map_tool_runtime_event, _merge_agent_collection_skills, _owns_scheduler_lease,
    _plan_mode_tools, _plugin_agent_dirs,
    _plugin_command_sources, _plugin_contributions, _plugin_hooks,
    _plugin_skill_sources, _profile_store, _project_agent_run_status,
    _queue_run_steer, _read_conversation_answer, _reconcile_agent_heartbeats,
    _refresh_extension_sources, _register_local_skills,
    _reload_extensions, _require_skill_center_authority,
    _resolve_active_skill_instructions, _resolve_agent_for_run,
    _resolve_group_member_conversation, _run_change_summary, _run_changes,
    _run_scheduled_goal, _scheduled_goal, _set_agent_status_quiet,
    _set_workspace_trusted, _start_group_turn_run, _sum_usage, _sync_channel_routing,
    _task_store, _telegram_command, _telegram_submit_task,
    _validated_file_attachments, _validated_image_attachments, _workspace_path,
    _workspace_trust, _workspace_trust_path, _worktrees, cancel_subtask
)

# Explicit re-export surface: everything the run-drive glue exposes through this
# module for backwards compatibility (tests import/patch these on atlas.server).
__all__ = [
    "_agent_service", "_AtlasHeartbeatHost", "_automation_deliver",
    "_automation_dispatch_turn", "_automation_heartbeat_tick",
    "_bounded_project_notes", "_channel_agent_profile", "_collect_orchestrator_text",
    "_context_file_block", "_conversation_summary", "_create_channel_conversation",
    "_default_workspace", "_deliver_agent_notification",
    "_dispatch_group_member_turn", "_durable_dispatcher", "_ensure_goal_migrated",
    "_execute_after_rule_trust", "_execute_external_agent", "_execute_run",
    "_goal_session_id", "_handle_resume", "_handle_rules_trust", "_handle_run_start",
    "_heartbeat_automation_current", "_hook_store", "_kanban_store",
    "_map_tool_runtime_event", "_merge_agent_collection_skills",
    "_model_supports_reasoning", "_owns_scheduler_lease",
    "_plan_mode_tools", "_plugin_agent_dirs",
    "_plugin_command_sources", "_plugin_contributions", "_plugin_hooks",
    "_plugin_skill_sources", "_profile_store", "_project_agent_run_status",
    "_queue_run_steer", "_read_conversation_answer", "_reconcile_agent_heartbeats",
    "_refresh_extension_sources", "_register_local_skills",
    "_reload_extensions", "_require_skill_center_authority",
    "_resolve_active_skill_instructions", "_resolve_agent_for_run",
    "_resolve_group_member_conversation", "_run_change_summary", "_run_changes",
    "_run_scheduled_goal", "_scheduled_goal", "_set_agent_status_quiet",
    "_set_workspace_trusted", "_start_group_turn_run", "_sum_usage",
    "_sync_channel_routing", "_task_store", "_telegram_command",
    "_telegram_submit_task", "_validated_file_attachments",
    "_validated_image_attachments", "_workspace_path", "_workspace_trust",
    "_workspace_trust_path", "_worktrees", "RunState", "RuntimeManager",
    "cancel_subtask", "external_agent_status", "get_node_runtime_status",
    "install_acquisition", "load_user_settings", "runtime_protocol",
    "save_user_settings", "subprocess", "ssh_workspaces", "update_lifecycle_skill",
    "ws_terminal",
]

app.state.services.runtime_start_handler = _handle_run_start
app.state.services.runtime_resume_handler = _handle_resume
app.state.services.rules_trust_handler = _handle_rules_trust
