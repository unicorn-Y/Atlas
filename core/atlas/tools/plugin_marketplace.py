# Behavior references: OpenAI Codex plugin tools documentation (`list_plugins`,
# `request_plugin_install`) and Atlas's existing `PluginRuntime` API. This module
# adds a narrow adapter and does not copy third-party marketplace implementation.
"""Model-callable view of the Atlas plugin marketplace runtime."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import time
from typing import Any

from atlas.approval_outcome import ALLOWED, normalize as normalize_approval
from atlas.plugins.build_approval import carries_credential, with_next_step


PLUGIN_MANAGER_TOOLS = frozenset({
    "list_plugins", "get_plugin", "list_plugin_marketplaces",
    "list_available_plugins_to_install", "request_plugin_install", "update_plugin",
    "set_plugin_enabled", "uninstall_plugin",
})
_PLUGIN_MANAGER_WRITES = frozenset({
    "request_plugin_install", "update_plugin", "set_plugin_enabled", "uninstall_plugin",
})
#: Install-operation states that already carry a usable answer back to the model.
_SETTLED_INSTALL_STATES = frozenset({
    "completed", "failed", "cancelled", "too_late", "unknown", "awaiting_approval",
})
_PACKAGE_NAME_MAX_LENGTH = 214


def _approval_profile(arguments: dict[str, Any]) -> str:
    """The profile an install decision belongs to; tools act on ``default``."""
    value = str(arguments.get("profile") or "default").strip() or "default"
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", value) or value in {".", ".."}:
        raise ValueError("profile must be a simple name")
    return value


def _approved_build_names(value: Any) -> list[str]:
    """Validate the exact package names a model may approve for this profile."""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError("approvedBuilds must be an array of package names")
    names: list[str] = []
    for raw in value:
        name = str(raw).strip()
        if (not name or "*" in name or "?" in name
                or len(name) > _PACKAGE_NAME_MAX_LENGTH or carries_credential(name)):
            raise ValueError("approvedBuilds must be exact package names")
        if name not in names:
            names.append(name)
    return names


async def _await_install(runtime: Any, request_id: str, *, wait_ms: Any) -> dict[str, Any]:
    """Wait for one install/update operation without blocking on a user decision.

    ``awaiting_approval`` returns immediately so the model can ask the user and
    retry with the same ``requestId`` and ``approvedBuilds``; the operation stays
    alive and its native approval card stays actionable.
    """
    try:
        budget = float(wait_ms if wait_ms is not None else 30_000)
    except (TypeError, ValueError) as exc:
        raise ValueError("wait_ms must be a number") from exc
    deadline = time.monotonic() + max(0.0, min(budget, 300_000.0)) / 1000.0
    snapshot = await runtime.wait_install_operation(request_id, wait_seconds=0)
    while snapshot.get("status") not in _SETTLED_INSTALL_STATES:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        await asyncio.sleep(min(0.25, remaining))
        snapshot = await runtime.wait_install_operation(request_id, wait_seconds=0)
    return snapshot


def _install_payload(action: str, snapshot: dict[str, Any]) -> dict[str, Any]:
    """Shape an install-operation snapshot the way the model tool reports it."""
    payload = dict(snapshot)
    payload["action"] = action
    status = str(payload.get("status") or "")
    if status == "completed":
        payload["applied"] = True
        payload["application"] = "applied"
    elif status == "awaiting_approval":
        payload["applied"] = False
        payload["application"] = "blocked"
    elif status == "cancelled":
        payload["applied"] = False
        payload["application"] = "cancelled"
    elif status in {"failed", "too_late", "unknown"}:
        payload["applied"] = False
        payload["application"] = "failed"
    return with_next_step(payload)


def _stale_approval_payload(
    action: str, runtime: Any, profile: str, names: list[str],
) -> dict[str, Any]:
    """DSH ``stale-approval``: only names still pending may become persistent."""
    pending = runtime.pending_builds(profile)
    payload = {
        "action": action, "status": "failed", "application": "failed",
        "code": "stale-approval", "error": "stale-approval",
        "profile": profile, "rejectedBuilds": list(names),
        "pendingBuilds": pending.get("pendingBuilds", []),
        "approvedBuilds": pending.get("approvedBuilds", []),
        "nextStep": (
            "Call this action again without approvedBuilds to read the current "
            "pendingBuilds. Do not treat approvedBuilds as consent: only the user's "
            "build-approval route or approval card can grant an install script."
        ),
    }
    return payload


def plugin_runtime_for(agent: Any) -> Any:
    runtime = getattr(agent, "_plugin_runtime", None)
    if runtime is not None:
        return runtime
    from atlas.config import PROJECT_ROOT, get_config
    from atlas.plugins import PluginRuntime

    state_path = get_config().db_path.parent / "plugins" / "state.json"
    runtime = PluginRuntime(
        [PROJECT_ROOT / "plugins", state_path.parent], state_path,
    )
    agent._plugin_runtime = runtime
    return runtime


async def execute_plugin_manager_tool(
    name: str, arguments: dict[str, Any], *, agent: Any, approve: Any = None,
    permission_mode: str | None = None,
) -> dict[str, Any]:
    """Run one plugin-manager action; every mutation requires this-call approval.

    ``permission_mode`` mirrors the run's permission preset: ``read_only``
    denies every mutation outright, ``danger-full-access`` is the documented
    bypass that runs a mutation without prompting, and any other mode keeps
    the per-call approval gate.
    """
    if name not in PLUGIN_MANAGER_TOOLS:
        return {"content": f"Unknown plugin manager action: {name}", "is_error": True,
                "outcome": "failed"}
    plugin_runtime = plugin_runtime_for(agent)
    if name in _PLUGIN_MANAGER_WRITES:
        if permission_mode == "read_only":
            return {"content": "Plugin management writes are denied in read-only mode.",
                    "is_error": True, "outcome": "denied"}
        if permission_mode != "danger-full-access":
            if not callable(approve):
                return {"content": "Plugin management writes require per-call user approval.",
                        "is_error": True, "outcome": "denied"}
            try:
                decision = approve(name, dict(arguments))
                if hasattr(decision, "__await__"):
                    decision = await decision
            except (
                OSError, ValueError, TypeError, KeyError, AttributeError,
                RuntimeError, ImportError, AssertionError, subprocess.SubprocessError,
            ) as exc:
                return {"content": f"Plugin management approval failed: {exc}", "is_error": True,
                        "outcome": "denied"}
            if normalize_approval(decision) != ALLOWED:
                return {"content": "Plugin management action was not approved.", "is_error": True,
                        "outcome": "denied"}

    try:
        if name == "list_plugins":
            query = str(arguments.get("query") or "").casefold()
            limit = max(1, min(100, int(arguments.get("limit", 50))))
            plugins = plugin_runtime.discover()
            if query:
                plugins = [item for item in plugins if query in (
                    f"{item.get('name', '')} {item.get('description', '')}"
                ).casefold()]
            result = {"plugins": plugins[:limit]}
        elif name == "get_plugin":
            plugin_name = str(arguments.get("plugin_name") or "")
            plugin = next((item for item in plugin_runtime.discover()
                           if item.get("name") == plugin_name), None)
            if plugin is None:
                raise KeyError(plugin_name)
            result = {"plugin": plugin}
        elif name == "list_plugin_marketplaces":
            result = {"marketplaces": plugin_runtime.list_marketplaces()}
        elif name == "list_available_plugins_to_install":
            marketplace_filter = str(arguments.get("marketplace") or "")
            query = str(arguments.get("query") or "").casefold()
            limit = max(1, min(100, int(arguments.get("limit", 50))))
            installed = {item.get("name") for item in plugin_runtime.discover()}
            plugins = []
            for marketplace in plugin_runtime.list_marketplaces():
                market_name = str(marketplace.get("name") or "")
                if marketplace_filter and market_name != marketplace_filter:
                    continue
                for item in plugin_runtime.list_marketplace_plugins(market_name):
                    plugin_name = str(item.get("name") or "")
                    if (not plugin_name or plugin_name in installed
                            or (query and query not in f"{plugin_name} {item.get('description', '')}".casefold())):
                        continue
                    plugins.append({key: item[key] for key in (
                        "name", "description", "version", "marketplace", "source",
                    ) if key in item})
            result = {"plugins": plugins[:limit]}
        elif name == "request_plugin_install":
            marketplace = str(arguments.get("marketplace") or "")
            target_plugin = str(arguments.get("plugin_name") or "")
            if not marketplace or not target_plugin:
                raise ValueError("marketplace and plugin_name are required")
            profile = _approval_profile(arguments)
            approved = _approved_build_names(arguments.get("approvedBuilds"))
            request_id_value = str(arguments.get("requestId") or "") or None
            if approved:
                # The model can only *name* the scope the user was asked about.
                # This validates against the waiting operation and records it
                # for display; it writes no policy and satisfies no approval.
                # The install still waits for the user's own decision.
                from atlas.plugins.build_approval import StaleBuildApprovalError

                if not request_id_value or not hasattr(plugin_runtime, "request_build_scope"):
                    payload = _stale_approval_payload(name, plugin_runtime, profile, approved)
                    return {"content": json.dumps(payload, ensure_ascii=False),
                            "data": payload, "is_error": True, "outcome": "failed"}
                try:
                    plugin_runtime.request_build_scope(
                        request_id_value, approved, profile=profile,
                    )
                except StaleBuildApprovalError:
                    payload = _stale_approval_payload(name, plugin_runtime, profile, approved)
                    return {"content": json.dumps(payload, ensure_ascii=False),
                            "data": payload, "is_error": True, "outcome": "failed"}
            if not hasattr(plugin_runtime, "start_install_operation"):
                raise RuntimeError("plugin runtime does not support governed installs")

            async def _reload_after_install() -> Any:
                return await plugin_runtime.load_all(
                    hook_bus=getattr(agent, "hooks", None),
                    mcp_client=getattr(agent, "_mcp", None),
                    capabilities=getattr(agent, "capabilities", None),
                )

            snapshot = await plugin_runtime.start_install_operation(
                f"marketplace:{marketplace}/{target_plugin}",
                request_id=request_id_value,
                source_type="marketplace", marketplace=marketplace,
                plugin_name=target_plugin, on_complete=_reload_after_install,
                approval_profile=profile,
            )
            snapshot = await _await_install(
                plugin_runtime, str(snapshot.get("requestId") or ""),
                wait_ms=arguments.get("wait_ms"),
            )
            result = _install_payload(name, snapshot)
        elif name == "update_plugin":
            target_plugin = str(arguments.get("plugin_name") or "")
            profile = _approval_profile(arguments)
            if hasattr(plugin_runtime, "start_update_operation"):
                async def _reload_after_update() -> Any:
                    return await plugin_runtime.load_all(
                        hook_bus=getattr(agent, "hooks", None),
                        mcp_client=getattr(agent, "_mcp", None),
                        capabilities=getattr(agent, "capabilities", None),
                    )

                snapshot = await plugin_runtime.start_update_operation(
                    target_plugin,
                    request_id=str(arguments.get("requestId") or "") or None,
                    on_complete=_reload_after_update, approval_profile=profile,
                )
                snapshot = await _await_install(
                    plugin_runtime, str(snapshot.get("requestId") or ""),
                    wait_ms=arguments.get("wait_ms"),
                )
                result = _install_payload(name, snapshot)
            else:
                result = await asyncio.to_thread(plugin_runtime.update, target_plugin)
                result["load_report"] = await plugin_runtime.load_all(
                    hook_bus=getattr(agent, "hooks", None),
                    mcp_client=getattr(agent, "_mcp", None),
                    capabilities=getattr(agent, "capabilities", None),
                )
        elif name == "set_plugin_enabled":
            plugin_name = str(arguments.get("plugin_name") or "")
            enabled = arguments.get("enabled")
            if not isinstance(enabled, bool):
                raise ValueError("enabled must be a boolean")
            if enabled:
                plugin = next((item for item in plugin_runtime.discover()
                               if item.get("name") == plugin_name), None)
                if plugin is None:
                    raise KeyError(plugin_name)
                validation = await asyncio.to_thread(plugin_runtime.validate, plugin["path"])
                if not validation.get("valid"):
                    raise ValueError("plugin manifest validation failed")
            await plugin_runtime.set_enabled(plugin_name, enabled)
            result = {"name": plugin_name, "enabled": enabled}
            report = await plugin_runtime.load_all(
                hook_bus=getattr(agent, "hooks", None),
                mcp_client=getattr(agent, "_mcp", None),
                capabilities=getattr(agent, "capabilities", None),
            )
            result["load_report"] = report
            skipped = {item.get("name") for item in report.get("skipped", [])
                       if isinstance(item, dict)}
            result["applied"] = (
                plugin_name in report.get("loaded", []) if enabled
                else plugin_name in skipped and not report.get("errors", {}).get(plugin_name)
            )
            result["restart_required"] = False
        else:  # uninstall_plugin
            plugin_name = str(arguments.get("plugin_name") or "")
            if not any(item.get("name") == plugin_name for item in plugin_runtime.discover()):
                raise KeyError(plugin_name)
            await plugin_runtime.set_enabled(plugin_name, False)
            # The async form releases hook handlers and MCP connections on this
            # loop before the plugin directory is removed; the sync fallback is
            # only for runtimes without it.
            if hasattr(plugin_runtime, "uninstall_plugin"):
                removed = await plugin_runtime.uninstall_plugin(plugin_name)
            else:
                removed = await asyncio.to_thread(plugin_runtime.uninstall, plugin_name)
            result = {"name": plugin_name, "removed": bool(removed)}
            result["load_report"] = await plugin_runtime.load_all(
                hook_bus=getattr(agent, "hooks", None),
                mcp_client=getattr(agent, "_mcp", None),
                capabilities=getattr(agent, "capabilities", None),
            )
        if isinstance(result, dict) and result.get("status") in {
            "failed", "cancelled", "too_late", "unknown",
        }:
            # An install/update operation that did not apply is a failed tool
            # result, but its fields (pendingBuilds, rollback, nextStep) are
            # still the diagnostic the model must read.
            return {"content": json.dumps(result, ensure_ascii=False, default=str),
                    "data": result, "is_error": True, "outcome": "failed"}
        return {"content": json.dumps(result, ensure_ascii=False, default=str),
                "data": result, "outcome": "completed"}
    except (KeyError, OSError, RuntimeError, ValueError, PermissionError,
            subprocess.SubprocessError) as exc:
        return {"content": str(exc), "is_error": True, "outcome": "failed"}
