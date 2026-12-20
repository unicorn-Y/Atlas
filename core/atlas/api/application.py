"""FastAPI application construction and domain-router composition."""

from __future__ import annotations

import asyncio
import os
import sqlite3
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from atlas.api.access_log import AccessLogMiddleware
from atlas.api.agent_backends_router import router as agent_backends_router
from atlas.api.agent_skills_router import router as agent_skills_router
from atlas.api.app_services import AppServices
from atlas.api.approval_router import router as approval_router
from atlas.api.artifact_sites_router import router as artifact_sites_router
from atlas.api.attachments_router import router as attachments_router
from atlas.api.automation_router import automation_router
from atlas.api.browser_router import router as browser_router
from atlas.api.capability_probes_router import router as capability_probes_router
from atlas.api.channel_router import router as channel_router
from atlas.api.cloud_documents_router import router as cloud_documents_router
from atlas.api.cluster_router import router as cluster_router
from atlas.api.computer_router import router as computer_router
from atlas.api.config_editor_router import router as config_editor_router
from atlas.api.conversation_activity_router import router as conversation_activity_router
from atlas.api.conversations_router import router as conversations_router
from atlas.api.dashboard_router import router as dashboard_router
from atlas.api.deliverables_router import router as deliverables_router
from atlas.api.device_router import router as device_router
from atlas.api.diagnostics_router import router as diagnostics_router
from atlas.api.deepseek_import_router import router as deepseek_import_router
from atlas.api.deepseek_account_router import router as deepseek_account_router
from atlas.api.dns_router import router as dns_router
from atlas.api.estop_router import router as estop_router
from atlas.api.evolution_router import evolution_router
from atlas.api.expert_mode_router import router as expert_mode_router
from atlas.api.extension_packages_router import router as extension_packages_router
from atlas.api.external_history_router import router as external_history_router
from atlas.api.forge_router import router as forge_router
from atlas.api.gen_ui_router import router as gen_ui_router
from atlas.api.goal_loop_router import router as goal_loop_router
from atlas.api.permissions_router import router as permissions_router
from atlas.api.presets_router import router as presets_router
from atlas.api.group_router import router as group_router
from atlas.api.health_router import router as health_router
from atlas.api.hook_trust_router import router as hook_trust_router
from atlas.api.integrations_router import router as integrations_router
from atlas.api.introspect_router import router as introspect_router
from atlas.api.library_router import router as library_router
from atlas.api.linear_integration_router import router as linear_integration_router
from atlas.api.local_models_router import router as local_models_router
from atlas.api.maintenance_router import router as maintenance_router
from atlas.api.mcp_router import router as mcp_manager_router
from atlas.api.mcp_resources_lazy_router import router as mcp_resources_router
from atlas.api.memory_library_router import router as memory_library_router
from atlas.api.memory_router import router as memory_router
from atlas.api.cortex_router import router as cortex_router
from atlas.api.mobile_preview_router import router as mobile_preview_router
from atlas.api.moa_router import router as moa_router
from atlas.api.model_catalog_preferences_router import router as model_catalog_preferences_router
from atlas.api.model_routes_router import router as model_routes_router
from atlas.api.models_settings_router import router as models_settings_router
from atlas.api.network_settings_router import router as network_settings_router
from atlas.api.websearch_settings_router import websearch_settings_router
from atlas.api.notion_integration_router import router as notion_integration_router
from atlas.api.openai_compat_production import build_openai_compat_router
from atlas.api.feedback_router import router as feedback_router
from atlas.api.feedback_tickets_router import router as feedback_tickets_router
from atlas.api.office_router import router as office_router
from atlas.api.output_style_settings_router import router as output_style_settings_router
from atlas.api.personal_todos_router import router as personal_todos_router
from atlas.api.pets_router import router as pets_router
from atlas.api.plan_simulate_router import router as plan_simulate_router
from atlas.api.plugins_router import router as plugins_router
from atlas.api.plugins_ui_router import router as plugins_ui_router
from atlas.api.portal_router import router as portal_router
from atlas.api.projects_router import router as projects_router
from atlas.api.quick_write_router import router as quick_write_router
from atlas.api.ralph_router import router as ralph_router
from atlas.api.recipes_router import router as recipe_templates_router
from atlas.api.records_router import router as records_router
from atlas.api.remote_router import RemoteAccessSurfaceGuard
from atlas.api.remote_router import router as remote_router
from atlas.api.remote_tasks_router import router as remote_tasks_router
from atlas.api.resources_router import router as resources_router
from atlas.api.task_index_router import router as task_index_router
from atlas.api.inbox_router import router as inbox_router
from atlas.api.product_projection import router as product_projection_router
from atlas.api.remote_tasks_router import start_remote_tasks, stop_remote_tasks
from atlas.api.run_limits_router import router as run_limits_router
from atlas.api.run_replay_router import router as run_replay_router
from atlas.api.runtime import RuntimeManager
from atlas.api.runtime_router import router as runtime_router
from atlas.api.runtime_ws_router import router as runtime_ws_router
from atlas.api.scenario_bundles_router import router as scenario_bundles_router
from atlas.api.scheduling_router import router as scheduling_router
from atlas.api.session_extras_router import router as session_extras_router
from atlas.api.terminal_pty_router import router as terminal_pty_router
from atlas.api.secrets_router import router as secrets_router
from atlas.api.settings_export_router import router as settings_export_router
from atlas.api.shares_router import router as shares_router
from atlas.api.side_question_router import router as side_question_router
from atlas.api.skills_market_router import router as skills_market_router
from atlas.api.skills_router import router as skills_router
from atlas.api.standing_orders_router import router as standing_orders_router
from atlas.api.startup_components import StartupComponents
from atlas.api.team_router import router as team_router
from atlas.api.tool_search_settings_router import router as tool_search_settings_router
from atlas.api.tools_router import router as tools_router
from atlas.api.triage_router import router as triage_router
from atlas.api.u4_router import router as u4_router
from atlas.api.u6_router import router as u6_router
from atlas.api.ultraplan_router import router as ultraplan_router
from atlas.api.upstream_router import upstream_router
from atlas.api.usage_router import router as usage_router
from atlas.api.voice_router import router as voice_router
from atlas.api.webhook_router import WebhookIngressMiddleware, router as webhook_router
from atlas.api.workbench_router import router as workbench_router
from atlas.api.workflow_router import router as workflow_router
from atlas.api.workspace_router import router as workspace_router
from atlas.api.workspace_trust_settings_router import router as workspace_trust_settings_router
from atlas.api.wsl_policy_router import router as wsl_policy_router
from atlas.api.radar_router import router as radar_router, start_radar, stop_radar
from atlas.config import get_config
from atlas.models.routes import models_router
from atlas.origin_guard import DEV_ORIGINS, NullOriginTokenCors, OriginGuard


def create_app(
    *,
    lifespan: Callable[..., Any],
    services: AppServices,
) -> FastAPI:
    """Construct an app whose route dependencies resolve its own services."""
    @asynccontextmanager
    async def app_lifespan(app: FastAPI):
        from atlas.api.memory_library_router import start_memory_services, stop_memory_services

        start_remote_tasks()
        await start_memory_services()
        # Feedback submissions are a durable SQLite state machine; finish jobs
        # interrupted by the previous process before the app reports ready.
        # The helper never creates a database just to check and never raises.
        try:
            from atlas.feedback.tickets import resume_existing_submit_jobs

            await asyncio.to_thread(resume_existing_submit_jobs, 10)
        except (ImportError, OSError, RuntimeError, ValueError, TypeError):
            pass
        cortex_daemon = None
        try:
            async with lifespan(app):
                if os.environ.get("ATLAS_CORTEX_SYNC_ENABLED", "1").lower() not in {"0", "false", "off"}:
                    try:
                        from atlas.cortex.sync_daemon import CortexSyncDaemon
                        cortex_daemon = CortexSyncDaemon()
                        cortex_daemon.start()
                    except (ImportError, RuntimeError, OSError) as exc:
                        app.state.cortex_sync_start_error = type(exc).__name__
                        cortex_daemon = None
                app.state.cortex_sync_daemon = cortex_daemon
                try:
                    await start_radar(app)
                except (OSError, RuntimeError, ValueError, sqlite3.Error):
                    # Optional service: a read-only Radar volume must not break Atlas startup.
                    app.state.radar_start_failed = True
                yield
        finally:
            await stop_radar(app)
            cortex_daemon = getattr(app.state, "cortex_sync_daemon", cortex_daemon)
            if cortex_daemon is not None:
                try:
                    await asyncio.to_thread(cortex_daemon.stop)
                except (RuntimeError, OSError):
                    pass
                finally:
                    app.state.cortex_sync_daemon = None
            # ``@router.on_event`` handlers are never executed when the app owns a
            # lifespan, so the memory services (daily dream loop, embedding
            # worker and index handle) and the PTY process trees are closed
            # here explicitly. Both are best-effort: one failure must not stop
            # the other teardown step.
            try:
                await stop_memory_services()
            except (RuntimeError, OSError, ValueError, TypeError, AttributeError):
                pass
            pty_manager = getattr(services, "terminal_pty_manager", None)
            if pty_manager is not None:
                try:
                    await pty_manager.close_all()
                except (OSError, RuntimeError, ValueError, TypeError, AttributeError,
                        ImportError):
                    pass
            # W9-5: persistent stateful shells keep child processes alive between
            # commands; they must never outlive the app that owns them.
            try:
                from atlas.engine.kernel.w9_tools import aclose_persistent_shell_manager

                await aclose_persistent_shell_manager()
            except (OSError, RuntimeError, ValueError, TypeError, AttributeError,
                    ImportError):
                pass
            await stop_remote_tasks()

    app = FastAPI(title="Atlas", version="0.1.0", lifespan=app_lifespan)
    if services.runtime_mgr is None:
        services.runtime_mgr = RuntimeManager()
    if services.startup is None:
        # H8 S1: /api/health can always reach a component registry, even for
        # apps mounted without the server lifespan (no components → ok).
        services.startup = StartupComponents()
    app.state.services = services
    services.runtime_mgr.services = services
    origins = get_config().get("server.allowed_origins", [])
    configured_origins = (
        [str(item) for item in origins if str(item) != "null"]
        if isinstance(origins, list) else []
    )
    app.add_middleware(
        CORSMiddleware,
        # No "null": every sandboxed iframe sends that origin, and combined with
        # allow_credentials=True it hands any web page a readable response. The
        # packaged Electron renderer is covered by NullOriginTokenCors instead,
        # which requires the per-launch API token and never grants credentials.
        allow_origins=[*sorted(DEV_ORIGINS), *configured_origins],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # Remote tokens are a narrower surface than a local API token: the guard
# rejects remote-origin traffic outside the per-resource ACL before routing.
    app.add_middleware(RemoteAccessSurfaceGuard)
    app.add_middleware(OriginGuard, extra_origins=lambda: configured_origins)
    # Added last so it runs outside CORSMiddleware: it answers the file://
    # renderer's preflight itself, then decorates only token-bearing responses.
    app.add_middleware(NullOriginTokenCors)
    # PACK-47: provider webhooks arrive from non-loopback GitHub with no Atlas
    # token, so OriginGuard would reject them before the HMAC check. This is the
    # outermost middleware and only diverts an exact ``POST /api/webhooks/github``
    # to its own router-only ingress app; every other request still runs the
    # guard chain unchanged. The route performs signature, header, content-type
    # and body-size validation itself. Never pass this app as ``webhook_app``.
    app.add_middleware(WebhookIngressMiddleware)
    # Added after the webhook ingress so it is the outermost layer: every
    # request/WebSocket -- including guard rejections and signature failures --
    # appears in the resource manager's live request list. It only observes:
    # it echoes an X-Atlas-Request-Id response header and never rewrites the
    # body or the routing decisions below.
    app.add_middleware(AccessLogMiddleware)

    # Preserve registration order: literal skill routes must precede path params.
    for router in (
        models_router,
        agent_backends_router,
        computer_router,
        secrets_router,
        browser_router,
        pets_router,
        mobile_preview_router,
        cluster_router,
        skills_market_router,
        evolution_router,
        estop_router,
        upstream_router,
        channel_router,
        automation_router,
        webhook_router,
        workflow_router,
        device_router,
        local_models_router,
        agent_skills_router,
        conversations_router,
        task_index_router,
        inbox_router,
        product_projection_router,
        side_question_router,
        deliverables_router,
        team_router,
        office_router,
        quick_write_router,
        shares_router,
        conversation_activity_router,
        triage_router,
        group_router,
        health_router,
        capability_probes_router,
        integrations_router,
        memory_router,
        cortex_router,
        models_settings_router,
        plugins_router,
        plugins_ui_router,
        recipe_templates_router,
        extension_packages_router,
        settings_export_router,
        diagnostics_router,
        dns_router,
        portal_router,
        maintenance_router,
    model_routes_router,
    plan_simulate_router,
    moa_router,
        external_history_router,
        forge_router,
        deepseek_import_router,
        deepseek_account_router,
        workspace_trust_settings_router,
        run_limits_router,
        network_settings_router,
        websearch_settings_router,
        hook_trust_router,
        permissions_router,
        presets_router,
        approval_router,
        linear_integration_router,
        notion_integration_router,
        cloud_documents_router,
        mcp_manager_router,
        mcp_resources_router,
        model_catalog_preferences_router,
        output_style_settings_router,
        wsl_policy_router,
        tool_search_settings_router,
        personal_todos_router,
        projects_router,
        u6_router,
        records_router,
        remote_router,
        remote_tasks_router,
        resources_router,
        dashboard_router,
        skills_router,
        runtime_router,
        run_replay_router,
        runtime_ws_router,
        session_extras_router,
        scheduling_router,
        feedback_router,
        feedback_tickets_router,
        terminal_pty_router,
        tools_router,
        usage_router,
        # PACK-35: local SenseVoice voice notes. The router owns no services and
        # creates its provider registry lazily on first request.
        voice_router,
        u4_router,
        artifact_sites_router,
        attachments_router,
        workspace_router,
        workbench_router,
        library_router,
        expert_mode_router,
        config_editor_router,
        ultraplan_router,
    ):
        app.include_router(router)
    # OpenAI-compatible surface (``/v1/chat/completions`` and ``/v1/responses``).
    # The transport is in ``openai_compat_router``; this binds it to the app's
    # live orchestrator so external OpenAI clients can drive Atlas locally.
    app.include_router(build_openai_compat_router(services))
    app.include_router(radar_router)
    app.include_router(gen_ui_router)
    app.include_router(memory_library_router)
    app.include_router(scenario_bundles_router)
    app.include_router(standing_orders_router)
    # Cross-restart goal resumption: read-only about stranded goals until the
    # caller explicitly resumes one.
    app.include_router(goal_loop_router)
    # Durable Ralph long tasks: every round is persisted atomically, so a task
    # survives an app restart and resumes from disk instead of from memory.
    app.include_router(ralph_router)
    # Self-introspection. Appended last so its providers observe the fully
    # assembled route table, and so nothing above this line changes.
    app.include_router(introspect_router)
    return app
