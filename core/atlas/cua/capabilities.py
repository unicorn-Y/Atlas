"""Aggregated Computer Use capability advertisement.

``GET /api/computer/status`` and the helper status surface import this module
so a client can distinguish:

* a full UIA tree backend from "no binding installed" (fail closed);
* the allowlisted application launcher from arbitrary process execution;
* a configured broker from "no official helper is installed".

Nothing here starts UIA, launches an application, or reads a helper token
secret; the helpers report platform/import state and static policy only.
"""

from __future__ import annotations

import os
from typing import Any

from .app_launch import ApplicationLaunchPolicy, open_application_capabilities
from .ax_tree import ax_tree_capabilities
from .broker import broker_capabilities


def cua_capabilities(
    *,
    service: Any = None,
    helper_lifecycle: Any = None,
    launch_policy: ApplicationLaunchPolicy | None = None,
) -> dict[str, Any]:
    broker = getattr(service, "helper_broker", None) if service is not None else None
    ax = ax_tree_capabilities()
    applications = open_application_capabilities(launch_policy)
    helper = (
        helper_lifecycle.status()
        if helper_lifecycle is not None
        else {
            "installed": False,
            "healthy": False,
            "running": False,
            "failure_kind": "not_installed",
            "detail": "No CUA helper lifecycle is attached to this app",
        }
    )
    return {
        "platform": os.name,
        "official_helper": False,
        "ax_tree": ax,
        "element_locator": {
            "supported": bool(ax.get("supported")),
            "strategies": list(ax.get("locator_strategies") or []),
            "fields": list(ax.get("fields") or []),
            "fail_closed": True,
        },
        "open_application": applications,
        "helper_broker": broker_capabilities(broker),
        "helper": {
            "installed": bool(helper.get("installed")),
            "healthy": bool(helper.get("healthy")),
            "running": bool(helper.get("running")),
            "version": helper.get("version"),
            "failure_kind": helper.get("failure_kind"),
            "verified": bool(helper.get("verified")),
            "signature_state": helper.get("signature_state"),
        },
        "actions": {
            "ax_tree": bool(ax.get("supported")),
            "locate_element": bool(ax.get("supported")),
            "open_application": bool(applications.get("supported")),
        },
    }


__all__ = ["cua_capabilities"]
