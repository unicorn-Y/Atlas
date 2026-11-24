from __future__ import annotations

import pytest

from atlas.engine.kernel.tools import READ_ONLY_TOOLS, kernel_tool_schemas
from atlas.plugins.build_approval import StaleBuildApprovalError
from atlas.tools.plugin_marketplace import execute_plugin_manager_tool

pytestmark = pytest.mark.unit

TOOL_NAMES = {
    "list_plugins", "get_plugin", "list_plugin_marketplaces",
    "list_available_plugins_to_install", "request_plugin_install", "update_plugin",
    "set_plugin_enabled", "uninstall_plugin",
}


class _Runtime:
    def __init__(self):
        self.calls = []
        self.enabled = True
        self.pending = []
        self.approved = []
        self.install_status = "completed"
        self.update_status = "completed"
        self.operations = {}
        self.scope_requests = []
        self.approve_builds_calls = 0

    def discover(self):
        return [{"name": "demo", "description": "Demo plugin", "enabled": self.enabled}]

    def list_marketplaces(self):
        return [{"name": "official"}]

    def list_marketplace_plugins(self, marketplace):
        return [{"name": "available", "description": "Available", "marketplace": marketplace}]

    def update(self, plugin_name):
        self.calls.append(("update", plugin_name))
        return {"name": plugin_name}

    async def start_install_operation(self, source, **kwargs):
        request_id = kwargs.get("request_id") or "req-install"
        if request_id in self.operations:
            return dict(self.operations[request_id])
        self.calls.append(("install", source, kwargs.get("marketplace"), kwargs.get("plugin_name")))
        self.operations[request_id] = {
            "requestId": request_id, "status": self.install_status,
            "pluginName": kwargs.get("plugin_name"),
            "profile": kwargs.get("approval_profile") or "default",
            "pendingBuilds": list(self.pending) if self.install_status == "awaiting_approval" else [],
            "phase": "complete" if self.install_status == "completed" else "build_approval",
        }
        return dict(self.operations[request_id])

    async def start_update_operation(self, plugin_name, **kwargs):
        request_id = kwargs.get("request_id") or "req-update"
        if request_id in self.operations:
            return dict(self.operations[request_id])
        self.calls.append(("update-operation", plugin_name))
        self.operations[request_id] = {
            "requestId": request_id, "status": self.update_status,
            "pluginName": plugin_name,
            "profile": kwargs.get("approval_profile") or "default",
            "pendingBuilds": list(self.pending) if self.update_status == "awaiting_approval" else [],
            "phase": "complete" if self.update_status == "completed" else "build_approval",
        }
        return dict(self.operations[request_id])

    async def wait_install_operation(self, request_id, *, wait_seconds=0):
        return dict(self.operations.get(request_id, {"requestId": request_id, "status": "unknown"}))

    def request_build_scope(self, request_id, names, *, profile="default"):
        operation = self.operations.get(request_id)
        if (operation is None or operation.get("status") != "awaiting_approval"
                or operation.get("profile") != profile):
            raise StaleBuildApprovalError(list(names))
        stale = [name for name in names if name not in operation.get("pendingBuilds", [])]
        if stale:
            raise StaleBuildApprovalError(stale)
        operation["requestedBuilds"] = list(names)
        self.scope_requests.append((request_id, list(names)))
        return dict(operation)

    def approve_builds(self, names, *, profile="default"):
        self.approve_builds_calls += 1
        stale = [name for name in names if name not in self.pending]
        if stale:
            raise StaleBuildApprovalError(stale)
        self.approved.extend(name for name in names if name not in self.approved)
        self.pending = [name for name in self.pending if name not in names]
        return {
            "profile": profile, "approvedBuilds": list(self.approved),
            "pendingBuilds": list(self.pending),
        }

    def pending_builds(self, profile=None):
        return {
            "profile": profile or "default", "approvedBuilds": list(self.approved),
            "pendingBuilds": list(self.pending),
        }

    async def set_enabled(self, plugin_name, enabled):
        self.calls.append(("enabled", plugin_name, enabled))
        self.enabled = enabled
        return True

    def uninstall(self, plugin_name):
        self.calls.append(("uninstall", plugin_name))
        return True

    async def load_all(self, **_kwargs):
        self.calls.append(("load_all",))
        return {
            "loaded": ["demo"] if self.enabled else [],
            "skipped": [] if self.enabled else [{"name": "demo", "reason": "disabled"}],
            "errors": {},
        }

    def validate(self, _path):
        return {"valid": True}


class _Agent:
    def __init__(self):
        self._plugin_runtime = _Runtime()
        self.hooks = None
        self._mcp = None
        self.capabilities = None


def test_plugin_manager_exposes_eight_typed_actions():
    schemas = kernel_tool_schemas(include_workflow=False)
    declared = {item["function"]["name"] for item in schemas}

    assert TOOL_NAMES <= declared
    assert {"list_plugins", "get_plugin", "list_plugin_marketplaces",
            "list_available_plugins_to_install"} <= READ_ONLY_TOOLS
    install = next(item for item in schemas if item["function"]["name"] == "request_plugin_install")
    assert "approvedBuilds" in install["function"]["parameters"]["properties"]


@pytest.mark.asyncio
async def test_plugin_manager_write_action_fails_closed_without_approval():
    agent = _Agent()

    cases = (
        ("request_plugin_install", {"marketplace": "official", "plugin_name": "new"}),
        ("update_plugin", {"plugin_name": "demo"}),
        ("set_plugin_enabled", {"plugin_name": "demo", "enabled": False}),
        ("uninstall_plugin", {"plugin_name": "demo"}),
    )
    for name, args in cases:
        result = await execute_plugin_manager_tool(name, args, agent=agent, approve=None)
        assert result["outcome"] == "denied"
    assert agent._plugin_runtime.calls == []


@pytest.mark.asyncio
async def test_plugin_manager_read_actions_return_runtime_inventory_without_approval():
    agent = _Agent()

    listed = await execute_plugin_manager_tool("list_plugins", {}, agent=agent)
    detail = await execute_plugin_manager_tool(
        "get_plugin", {"plugin_name": "demo"}, agent=agent,
    )
    marketplaces = await execute_plugin_manager_tool(
        "list_plugin_marketplaces", {}, agent=agent,
    )
    available = await execute_plugin_manager_tool(
        "list_available_plugins_to_install", {}, agent=agent,
    )

    assert listed["data"]["plugins"][0]["name"] == "demo"
    assert detail["data"]["plugin"]["name"] == "demo"
    assert marketplaces["data"]["marketplaces"] == [{"name": "official"}]
    assert available["data"]["plugins"][0]["name"] == "available"


@pytest.mark.asyncio
async def test_read_only_mode_allows_listing_and_rejects_writes():
    agent = _Agent()

    listing = await execute_plugin_manager_tool(
        "list_available_plugins_to_install", {}, agent=agent, permission_mode="read_only",
    )
    update = await execute_plugin_manager_tool(
        "update_plugin", {"plugin_name": "demo"}, agent=agent,
        permission_mode="read_only", approve=lambda *_: "allow",
    )

    assert listing["outcome"] == "completed"
    assert update["outcome"] == "denied"
    assert agent._plugin_runtime.calls == []


@pytest.mark.asyncio
async def test_danger_full_access_allows_plugin_management_write_without_prompt():
    agent = _Agent()

    result = await execute_plugin_manager_tool(
        "update_plugin", {"plugin_name": "demo"}, agent=agent,
        permission_mode="danger-full-access", approve=None,
    )

    assert result["outcome"] == "completed"
    assert ("update-operation", "demo") in agent._plugin_runtime.calls


@pytest.mark.asyncio
async def test_each_plugin_manager_write_action_uses_per_call_approval():
    agent = _Agent()
    approvals = []

    async def approve(name, args):
        approvals.append((name, dict(args)))
        return "allow"

    for name, args in (
        ("request_plugin_install", {"marketplace": "official", "plugin_name": "new"}),
        ("update_plugin", {"plugin_name": "demo"}),
        ("set_plugin_enabled", {"plugin_name": "demo", "enabled": False}),
        ("uninstall_plugin", {"plugin_name": "demo"}),
    ):
        result = await execute_plugin_manager_tool(name, args, agent=agent, approve=approve)
        assert result["outcome"] == "completed"

    assert [name for name, _args in approvals] == [
        "request_plugin_install", "update_plugin", "set_plugin_enabled", "uninstall_plugin",
    ]
    assert all(args for _name, args in approvals)
    call_names = {call[0] for call in agent._plugin_runtime.calls}
    assert {"install", "update-operation", "enabled", "uninstall", "load_all"} <= call_names


@pytest.mark.asyncio
async def test_plugin_enable_toggle_reports_runtime_application_without_restart():
    agent = _Agent()

    result = await execute_plugin_manager_tool(
        "set_plugin_enabled", {"plugin_name": "demo", "enabled": False},
        agent=agent, approve=lambda *_: "allow",
    )

    assert result["data"]["applied"] is True
    assert result["data"]["restart_required"] is False


@pytest.mark.asyncio
async def test_install_reports_pending_builds_and_does_not_claim_application():
    agent = _Agent()
    agent._plugin_runtime.install_status = "awaiting_approval"
    agent._plugin_runtime.pending = ["scripted"]

    result = await execute_plugin_manager_tool(
        "request_plugin_install",
        {"marketplace": "official", "plugin_name": "new"},
        agent=agent, approve=lambda *_: "allow",
    )

    assert result["outcome"] == "completed", result
    assert result["data"]["status"] == "awaiting_approval"
    assert result["data"]["applied"] is False
    assert result["data"]["application"] == "blocked"
    assert result["data"]["nextStep"]
    assert ("install", "marketplace:official/new", "official", "new") in agent._plugin_runtime.calls


@pytest.mark.asyncio
async def test_install_approved_builds_record_scope_but_grant_nothing():
    agent = _Agent()
    runtime = agent._plugin_runtime
    runtime.install_status = "awaiting_approval"
    runtime.pending = ["scripted"]

    blocked = await execute_plugin_manager_tool(
        "request_plugin_install",
        {"marketplace": "official", "plugin_name": "new", "requestId": "req-1"},
        agent=agent, approve=lambda *_: "allow",
    )
    assert blocked["data"]["status"] == "awaiting_approval", blocked

    annotated = await execute_plugin_manager_tool(
        "request_plugin_install",
        {"marketplace": "official", "plugin_name": "new",
         "approvedBuilds": ["scripted"], "requestId": "req-1"},
        agent=agent, approve=lambda *_: "allow",
    )

    # The model may only name the scope; the install stays blocked and no
    # persistent approval is written.
    assert annotated["data"]["status"] == "awaiting_approval", annotated
    assert annotated["data"]["applied"] is False
    assert annotated["data"]["requestedBuilds"] == ["scripted"]
    assert runtime.scope_requests == [("req-1", ["scripted"])]
    assert runtime.approve_builds_calls == 0
    assert runtime.approved == []
    assert runtime.pending == ["scripted"]

    # A real user decision settles the operation; the same request id then
    # reports completion.
    runtime.approved = ["scripted"]
    runtime.pending = []
    runtime.install_status = "completed"
    runtime.operations["req-1"]["status"] = "completed"
    completed = await execute_plugin_manager_tool(
        "request_plugin_install",
        {"marketplace": "official", "plugin_name": "new", "requestId": "req-1"},
        agent=agent, approve=lambda *_: "allow",
    )
    assert completed["outcome"] == "completed", completed
    assert completed["data"]["status"] == "completed"
    assert completed["data"]["applied"] is True
    assert runtime.approve_builds_calls == 0


@pytest.mark.asyncio
async def test_install_stale_build_approval_is_refused_before_the_runtime_runs():
    agent = _Agent()
    runtime = agent._plugin_runtime
    runtime.install_status = "awaiting_approval"
    runtime.pending = ["scripted"]
    await execute_plugin_manager_tool(
        "request_plugin_install",
        {"marketplace": "official", "plugin_name": "new", "requestId": "req-1"},
        agent=agent, approve=lambda *_: "allow",
    )
    installs_before = [call for call in runtime.calls if call[0] == "install"]

    stale_name = await execute_plugin_manager_tool(
        "request_plugin_install",
        {"marketplace": "official", "plugin_name": "new",
         "approvedBuilds": ["not-pending"], "requestId": "req-1"},
        agent=agent, approve=lambda *_: "allow",
    )
    assert stale_name["outcome"] == "failed"
    assert stale_name["data"]["code"] == "stale-approval"
    assert stale_name["data"]["pendingBuilds"] == ["scripted"]
    assert [call for call in runtime.calls if call[0] == "install"] == installs_before
    assert runtime.approve_builds_calls == 0
    assert runtime.scope_requests == []

    no_request = await execute_plugin_manager_tool(
        "request_plugin_install",
        {"marketplace": "official", "plugin_name": "new", "approvedBuilds": ["scripted"]},
        agent=agent, approve=lambda *_: "allow",
    )
    assert no_request["outcome"] == "failed"
    assert no_request["data"]["code"] == "stale-approval"
    assert no_request["data"]["nextStep"]


@pytest.mark.asyncio
async def test_upgrade_runs_the_governed_operation_not_the_copy_path():
    agent = _Agent()
    agent._plugin_runtime.update_status = "awaiting_approval"

    result = await execute_plugin_manager_tool(
        "update_plugin", {"plugin_name": "demo"}, agent=agent, approve=lambda *_: "allow",
    )

    assert result["data"]["status"] == "awaiting_approval"
    assert result["data"]["applied"] is False
    assert ("update-operation", "demo") in agent._plugin_runtime.calls
    assert not any(call[0] == "update" for call in agent._plugin_runtime.calls)