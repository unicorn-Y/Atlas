"""PACK-39: MCP lives on one track.

These tests spawn a real MCP stdio server (a child Python process speaking
newline-delimited JSON-RPC) and assert the production properties the package
requires:

* one manager connection per configured server, idempotent re-start;
* tools/list discovery and tool calls through the manager;
* server-pushed ``notifications/resources/updated`` reach both the
  manager-wide sink and per-URI hub subscribers;
* the child environment never inherits host credential-shaped variables while
  explicitly configured values still arrive;
* shutdown terminates the real child and is idempotent;
* the deprecated ``atlas.tools.mcp_client`` shim forwards the historical
  multi-server facade and never shadows ``atlas.mcp.client.MCPClient``.
"""

from __future__ import annotations

import asyncio
import sys
import textwrap
import time
from pathlib import Path
from unittest.mock import patch

import psutil
import pytest

pytestmark = pytest.mark.unit

RESOURCE_URI = "test://pack39/resource"
SERVER_NAME = "pack39"

_SERVER_SOURCE = '''
import json
import os
import sys
import threading
import time

RESOURCE_URI = "test://pack39/resource"
_write_lock = threading.Lock()


def send(payload):
    data = json.dumps(payload) + "\\n"
    with _write_lock:
        sys.stdout.write(data)
        sys.stdout.flush()


def respond(request_id, value):
    send({"jsonrpc": "2.0", "id": request_id, "result": value})


def notify(uri):
    send({
        "jsonrpc": "2.0",
        "method": "notifications/resources/updated",
        "params": {"uri": uri},
    })


def env_summary():
    keys = sorted(os.environ)
    return "\\n".join([
        "has_host_api_key=" + ("FAKE_HOST_API_KEY" in os.environ and "True" or "False"),
        "has_openai_key=" + ("OPENAI_API_KEY" in os.environ and "True" or "False"),
        "explicit=" + os.environ.get("MCP_TEST_EXPLICIT", "<missing>"),
        "keys=" + ",".join(keys),
    ])


def periodic_notifications():
    # A server that pushes repeatedly is realistic and makes the notification
    # assertion independent of when the manager installs its handler.
    for _ in range(40):
        time.sleep(0.1)
        notify(RESOURCE_URI)


notifier = None
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        request = json.loads(line)
    except ValueError:
        continue
    method = request.get("method")
    request_id = request.get("id")
    if method == "initialize":
        protocol = (request.get("params") or {}).get("protocolVersion", "2025-06-18")
        respond(request_id, {
            "protocolVersion": protocol,
            "capabilities": {
                "tools": {},
                "resources": {"subscribe": True, "listChanged": True},
            },
            "serverInfo": {"name": "pack39-test-server", "version": "1.0"},
        })
    elif method == "tools/list":
        respond(request_id, {"tools": [{
            "name": "debug_env",
            "description": "Return a summary of this child environment",
            "inputSchema": {"type": "object", "properties": {}},
        }]})
        if notifier is None:
            notifier = threading.Thread(target=periodic_notifications, daemon=True)
            notifier.start()
    elif method == "tools/call":
        params = request.get("params") or {}
        name = params.get("name")
        if name == "debug_env":
            respond(request_id, {
                "content": [{"type": "text", "text": env_summary()}],
                "isError": False,
            })
        else:
            respond(request_id, {
                "content": [{"type": "text", "text": "unknown tool"}],
                "isError": True,
            })
    elif method == "resources/list":
        respond(request_id, {"resources": [{
            "uri": RESOURCE_URI,
            "name": "pack39-resource",
            "mimeType": "text/plain",
        }]})
        notify(RESOURCE_URI)
    elif method == "resources/templates/list":
        respond(request_id, {"resourceTemplates": []})
    elif method == "resources/read":
        uri = (request.get("params") or {}).get("uri", RESOURCE_URI)
        respond(request_id, {"contents": [{
            "uri": uri,
            "mimeType": "text/plain",
            "text": "pack39-resource-body",
        }]})
    elif method == "ping":
        respond(request_id, {})
    elif method == "notifications/initialized":
        pass
    elif request_id is not None:
        send({
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": "Method not found"},
        })
'''


def _write_server(tmp_path: Path) -> Path:
    script = tmp_path / "pack39_stdio_server.py"
    script.write_text(textwrap.dedent(_SERVER_SOURCE), encoding="utf-8")
    return script


def _matching_children(script: Path) -> list[psutil.Process]:
    expected = str(script).casefold()
    found: list[psutil.Process] = []
    for child in psutil.Process().children(recursive=True):
        try:
            if expected in " ".join(child.cmdline()).casefold():
                found.append(child)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return found


def _server_roots(script: Path) -> list[psutil.Process]:
    """Logical server launches: matching processes whose parent does not match.

    The venv ``python.exe`` re-execs the base interpreter on this platform, so
    one launch can appear as a two-process chain with identical cmdlines.
    Counting roots keeps the assertion about *connections*, not process layers.
    """
    matches = _matching_children(script)
    pids = {process.pid for process in matches}
    roots: list[psutil.Process] = []
    for process in matches:
        try:
            parent = process.ppid()
        except psutil.Error:
            parent = None
        if parent not in pids:
            roots.append(process)
    return roots


async def _wait_until(predicate, *, timeout: float = 15.0, describe: str = ""):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        await asyncio.sleep(0.05)
    raise AssertionError(describe or "condition was not observed before timeout")


def _kill_leftovers(script: Path) -> None:
    for child in _matching_children(script):
        try:
            child.kill()
        except psutil.NoSuchProcess:
            pass


async def test_manager_owns_one_real_stdio_connection_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_HOST_API_KEY", "host-key-must-not-reach-the-child")
    monkeypatch.setenv("OPENAI_API_KEY", "host-openai-key-must-not-reach-the-child")
    monkeypatch.setenv("ATLAS_TEST_BENIGN_SETTING", "benign-inherited")

    script = _write_server(tmp_path)

    from atlas.mcp.integration import build_manager
    from atlas.mcp.manager import McpServerSpec, default_path_owned_by_manager

    manager = build_manager()
    manager.claim_default_path()
    manager.add_server(McpServerSpec(
        name=SERVER_NAME,
        transport="stdio",
        command=sys.executable,
        args=(str(script),),
        cwd=str(tmp_path),
        env={"MCP_TEST_EXPLICIT": "visible"},
        startup_timeout=20.0,
    ))
    manager_changes: list = []
    manager.set_resource_change_handler(manager_changes.append)

    children: list[psutil.Process] = []
    try:
        status = await manager.start_server(SERVER_NAME)
        assert status["state"] == "running", status
        assert status["generation"] == 1
        assert "debug_env" in status["visible_tools"], status["visible_tools"]

        children = _matching_children(script)
        assert len(_server_roots(script)) == 1, (
            f"expected exactly one MCP server launch, got {len(_server_roots(script))}"
        )

        # Starting an already-running server is idempotent and must not spawn a
        # second process or advance the connection generation.
        again = await manager.start_server(SERVER_NAME)
        assert again["generation"] == 1
        assert len(_server_roots(script)) == 1

        hub_changes: list = []
        disposer = manager.subscribe_resource(
            SERVER_NAME, RESOURCE_URI, hub_changes.append,
        )
        page = await manager.list_resources(SERVER_NAME)
        assert [item["uri"] for item in page["resources"]] == [RESOURCE_URI]
        read = await manager.read_resource(SERVER_NAME, RESOURCE_URI)
        assert read["contents"][0]["text"] == "pack39-resource-body"

        result = await manager.call_tool(SERVER_NAME, "debug_env", {})
        text = "\n".join(str(block.get("text", "")) for block in result.content)
        assert "has_host_api_key=False" in text, text
        assert "FAKE_HOST_API_KEY" not in text, text
        assert "OPENAI_API_KEY" not in text, text
        assert "explicit=visible" in text, text
        assert "ATLAS_TEST_BENIGN_SETTING" in text, text

        await _wait_until(
            lambda: any(change.uri == RESOURCE_URI for change in manager_changes),
            describe="manager-wide sink never received resources/updated",
        )
        await _wait_until(
            lambda: any(change.uri == RESOURCE_URI for change in hub_changes),
            describe="per-URI hub subscriber never received resources/updated",
        )
        await manager.wait_for_resource_handlers()
        disposer()
    finally:
        pids = [child.pid for child in children]
        await manager.shutdown()
        await manager.shutdown()  # second call must be a no-op
        await _wait_until(
            lambda: not _matching_children(script),
            describe="MCP stdio child survived manager.shutdown()",
        )
        for pid in pids:
            assert not psutil.pid_exists(pid), pid
        assert default_path_owned_by_manager() is False
        _kill_leftovers(script)


async def test_manager_ownership_suppresses_legacy_autoconnect(tmp_path):
    script = _write_server(tmp_path)

    from atlas.mcp.client import MCPClient as SingleConnectionClient
    from atlas.mcp.integration import build_manager
    from atlas.mcp.legacy_client import MCPClient as LegacyFleetClient
    from atlas.mcp.legacy_client import MCPServerConfig
    from atlas.mcp.manager import McpServerSpec

    # The two MCPClient classes are intentionally different shapes.
    assert LegacyFleetClient is not SingleConnectionClient
    assert hasattr(LegacyFleetClient, "for_scope")
    assert not hasattr(SingleConnectionClient, "for_scope")

    manager = build_manager()
    manager.claim_default_path()
    manager.add_server(McpServerSpec(
        name=SERVER_NAME,
        transport="stdio",
        command=sys.executable,
        args=(str(script),),
        cwd=str(tmp_path),
        startup_timeout=20.0,
    ))

    legacy = LegacyFleetClient()
    try:
        status = await manager.start_server(SERVER_NAME)
        assert status["state"] == "running"
        assert len(_server_roots(script)) == 1

        config = MCPServerConfig(
            name=SERVER_NAME,
            command=sys.executable,
            args=[str(script)],
            cwd=str(tmp_path),
        )
        with patch(
            "atlas.mcp.legacy_client._parse_server_configs", return_value=[config],
        ):
            await legacy.start()

        rows = legacy.get_runtime_status()["servers"]
        assert rows[0]["state"] == "external", rows
        assert rows[0]["connected"] is False
        assert legacy.get_server_names() == []
        assert legacy.list_tools() == []
        # The manager's single launch is still the only server process tree.
        assert len(_server_roots(script)) == 1
    finally:
        await manager.shutdown()
        await legacy.stop()
        await _wait_until(
            lambda: not _matching_children(script),
            describe="MCP stdio child survived shutdown",
        )
        _kill_leftovers(script)


async def test_legacy_facade_still_connects_explicitly_and_scrubs_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_HOST_API_KEY", "host-key-must-not-reach-the-child")
    script = _write_server(tmp_path)

    from atlas.mcp.legacy_client import MCPClient, MCPServerConfig

    config = MCPServerConfig(
        name=SERVER_NAME,
        command=sys.executable,
        args=[str(script)],
        cwd=str(tmp_path),
        env={"MCP_TEST_EXPLICIT": "visible"},
    )
    client = MCPClient()
    try:
        with patch("atlas.mcp.legacy_client._parse_server_configs", return_value=[config]):
            await client.start()
            await _wait_until(
                lambda: client.get_runtime_status()["servers"][0]["connected"],
                describe="legacy facade never connected",
            )
            assert client.get_server_names() == [SERVER_NAME]
            assert len(_server_roots(script)) == 1

            result = await client.call_tool(f"{SERVER_NAME}__debug_env", {})
            text = "\n".join(
                str(block.get("text", "")) for block in result["content"]
            )
            assert "has_host_api_key=False" in text, text
            assert "FAKE_HOST_API_KEY" not in text, text
            assert "explicit=visible" in text, text

            await client.stop()
        status = client.get_runtime_status()["servers"][0]
        assert status["state"] == "stopped"
        assert status["connected"] is False
        await _wait_until(
            lambda: not _matching_children(script),
            describe="legacy facade left its stdio child running",
        )
    finally:
        await client.stop()
        _kill_leftovers(script)


def test_deprecated_shim_is_thin_and_keeps_the_fleet_shape():
    core_root = Path(__file__).resolve().parents[1]
    shim_text = (core_root / "atlas/tools/mcp_client.py").read_text(encoding="utf-8")
    assert len(shim_text.splitlines()) <= 150, len(shim_text.splitlines())
    assert "class MCPClient" not in shim_text, "implementation must live in atlas.mcp"
    assert "atlas.mcp" in shim_text

    from atlas.mcp import legacy_client
    from atlas.mcp.client import MCPClient as SingleConnectionClient
    from atlas.tools import MCPClient as ToolsClient
    from atlas.tools import ToolInfo as ToolsToolInfo
    from atlas.tools.mcp_client import MCPClient as ShimClient
    from atlas.tools.mcp_client import ToolInfo as ShimToolInfo

    assert ShimClient is legacy_client.MCPClient is ToolsClient
    assert ShimToolInfo is legacy_client.ToolInfo is ToolsToolInfo
    assert legacy_client.MCPClient.__module__ == "atlas.mcp.legacy_client"
    assert SingleConnectionClient is not legacy_client.MCPClient
    assert not hasattr(SingleConnectionClient, "for_scope")


def test_stdio_child_env_scrubs_host_secrets_and_keeps_explicit_values(monkeypatch):
    monkeypatch.setenv("FAKE_HOST_API_KEY", "host-secret")
    monkeypatch.setenv("FAKE_HOST_TOKEN", "host-token")
    monkeypatch.setenv("FAKE_HOST_SECRET", "host-secret")
    monkeypatch.setenv("ATLAS_TEST_BENIGN_SETTING", "benign")

    from atlas.mcp.transport import stdio_child_env

    env = stdio_child_env({
        "MCP_TEST_EXPLICIT": "visible",
        "BRAVE_API_KEY": "explicit-value",
    })

    for name in ("FAKE_HOST_API_KEY", "FAKE_HOST_TOKEN", "FAKE_HOST_SECRET"):
        assert name not in env, name
    assert env["MCP_TEST_EXPLICIT"] == "visible"
    assert env["BRAVE_API_KEY"] == "explicit-value"
    assert env["ATLAS_TEST_BENIGN_SETTING"] == "benign"
    assert env.get("PATH")
