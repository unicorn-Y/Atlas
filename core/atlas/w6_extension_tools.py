"""Composition root for the Wave 6 extension tools.

The five F09 slices intentionally register nothing at import time: a tool
handler that closes over a live engine must not be installed by merely
importing a module. This module is the one place that turns the live services
into ToolRegistry entries. It is called once by the server lifespan and can be
called directly by a smoke harness.

Every entry is re-registrable in the same toolset (the registry treats a
same-toolset update as a refresh), so building a second app in one process does
not need an ``override=True`` escape hatch.
"""

from __future__ import annotations

from typing import Any

import structlog

log = structlog.get_logger()


def register_extension_tools(
    services: Any,
    registry: Any | None = None,
    *,
    include_skills: bool = True,
    include_web: bool = False,
) -> dict[str, list[str]]:
    """Register the live Wave 6 services' tools; return ``{group: names}``."""
    if registry is None:
        from atlas.engine.tools.registry import registry as registry_singleton

        registry = registry_singleton

    registered: dict[str, list[str]] = {}

    schedule_engine = getattr(services, "schedule_engine", None)
    if schedule_engine is not None:
        from atlas.automation.tool_schedule import schedule_tool_definition

        definition = schedule_tool_definition(schedule_engine)
        registry.register(**definition)
        registered["schedule"] = [definition["name"]]

    job_engine = getattr(services, "job_engine", None)
    if job_engine is not None:
        from atlas.jobs.tools import job_engine_tool_registrations

        specs = job_engine_tool_registrations(job_engine)
        for spec in specs:
            registry.register(**spec)
        registered["jobs"] = [spec["name"] for spec in specs]

    connector_service = getattr(services, "connector_service", None)
    if connector_service is not None:
        from atlas.connectors.tools import connector_tool_registrations

        specs = connector_tool_registrations(connector_service)
        for spec in specs:
            registry.register(**spec)
        registered["connectors"] = [spec["name"] for spec in specs]

    if include_skills:
        skill_manager = getattr(services, "skill_mgr", None)
        if skill_manager is not None:
            from atlas.skills.tool_skill import build_skill_tools
            from atlas.skills.workspace_dependencies import build_workspace_dependency_tool

            approval_service = getattr(services, "approval_service", None)
            names: list[str] = []
            for definition in build_skill_tools(
                skill_manager,
                approval_service=approval_service,
                available_tools=registry.get_all_tool_names(),
            ):
                definition.register(registry)
                names.append(definition.name)
            dependency_tool = build_workspace_dependency_tool(skill_manager)
            dependency_tool.register(registry)
            names.append(dependency_tool.name)
            registered["skills"] = names

    if include_web:
        web_runtime = getattr(services, "web_runtime", None)
        if web_runtime is not None:
            from atlas.tools.web import web_tool_registrations

            specs = web_tool_registrations(web_runtime)
            for spec in specs:
                registry.register(**spec)
            registered["web"] = [spec["name"] for spec in specs]

    log.info(
        "w6.extension_tools_registered",
        groups={key: len(value) for key, value in registered.items()},
    )
    return registered