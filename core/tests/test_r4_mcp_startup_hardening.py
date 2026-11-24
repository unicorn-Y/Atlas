"""R4: MCP autostart concurrency and permanent launcher failures fail fast.

Two production problems are pinned here:

* a startup table with several independent servers used to connect them one by
  one, so every absent/slow server added its full connect budget to the next;
* a stdio launcher whose file was deleted (or whose ``node`` entrypoint cannot
  resolve a module) was treated as a transient failure and retried with
  exponential backoff, even though no retry can ever heal it.

The fakes use an :class:`asyncio.Event` gate instead of sleeps: serial code
deadlocks on the gate and the test times out, concurrent code passes. No
subprocess is spawned except for the negative stdio launcher test, which fails
in the preflight before any spawn.
"""

from __future__ import annotations

import asyncio
import io
import time
from typing import Any

import pytest

from atlas.mcp.client import (
    MCPClient,
    MCPFailureKind,
    ReconnectPolicy,
    classify_failure,
)
from atlas.mcp.manager import McpManager, McpServerSpec
from atlas.mcp.startup import autostart_mcp_manager
from atlas.mcp.transport import StdioTransport, TransportConfigError


class _Gate:
    """Release every participant only once all of them have arrived."""

    def __init__(self, expected: int) -> None:
        self.expected = expected
        self.started: set[str] = set()
        self.release = asyncio.Event()

    async def arrive(self, name: str) -> None:
        self.started.add(name)
        if len(self.started) >= self.expected:
            self.release.set()
        await self.release.wait()


class _GatedClient:
    """Minimal manager client whose connect blocks until the whole set is in."""

    def __init__(self, name: str, gate: _Gate, *, fail: bool = False) -> None:
        self.name = name
        self.gate = gate
        self.fail = fail
        self.closed = False

    async def connect(self) -> None:
        await self.gate.arrive(self.name)
        if self.fail:
            raise RuntimeError(f"{self.name} refused to start")

    async def close(self) -> None:
        self.closed = True

    async def list_tools(self) -> dict[str, Any]:
        return {
            "tools": [
                {
                    "name": "echo",
                    "description": "echo",
                    "inputSchema": {"type": "object", "properties": {}},
                }
            ]
        }

    def set_resource_change_handler(self, handler: Any) -> None:
        self.handler = handler


@pytest.mark.unit
async def test_manager_start_all_connects_independent_servers_concurrently() -> None:
    gate = _Gate(3)
    manager = McpManager(lambda connection: _GatedClient(connection.name, gate))
    for name in ("alpha", "beta", "gamma"):
        manager.add_server(McpServerSpec(name=name, command="mock"))

    # Serial startup would block forever on the first connect: the gate opens
    # only after all three are inside connect() at the same time.
    result = await asyncio.wait_for(manager.start_all(), timeout=5.0)

    assert set(result) == {"alpha", "beta", "gamma"}
    assert all(status["state"] == "running" for status in result.values())
    await manager.shutdown()


@pytest.mark.unit
async def test_autostart_fans_out_so_a_broken_server_does_not_block_healthy_ones() -> None:
    gate = _Gate(4)
    services = type("Services", (), {"mcp_manager": None})()
    config = {
        "tools": {
            "servers": {
                "good": {"transport": "stdio", "command": "mock"},
                "bad1": {"transport": "stdio", "command": "mock"},
                "bad2": {"transport": "stdio", "command": "mock"},
                "bad3": {"transport": "stdio", "command": "mock"},
            }
        }
    }

    def factory(connection: Any) -> _GatedClient:
        return _GatedClient(connection.name, gate, fail=connection.name.startswith("bad"))

    report = await asyncio.wait_for(
        autostart_mcp_manager(services, config=config, client_factory=factory),
        timeout=5.0,
    )

    assert report.started["good"]["state"] == "running"
    assert set(report.failed) == {"bad1", "bad2", "bad3"}
    await services.mcp_manager.shutdown()


@pytest.mark.unit
async def test_missing_stdio_launcher_is_permanent_and_never_retries() -> None:
    transport = StdioTransport("atlas-r4-launcher-definitely-missing-7f3a", ())
    client = MCPClient(
        "missing",
        lambda headers: transport,
        connect_timeout=1.0,
        reconnect=ReconnectPolicy(initial_delay=0.01, max_delay=0.01, max_attempts=10),
    )

    began = time.monotonic()
    ready = await client.connect()
    elapsed = time.monotonic() - began

    assert ready is False
    assert client.state == "failed"
    assert client.status.failure_kind == MCPFailureKind.PERMANENT.value
    assert client.status.reason == "config_error"
    assert client.status.next_retry_delay is None
    assert client._reconnect_task is None, "a permanent failure must not arm reconnects"
    # Ten backoff rounds would take far longer than the single preflight.
    assert elapsed < 1.0
    await client.close()


@pytest.mark.unit
async def test_stdio_preflight_rejects_missing_command_before_spawning() -> None:
    transport = StdioTransport("atlas-r4-launcher-definitely-missing-7f3a", ())
    with pytest.raises(TransportConfigError) as info:
        await transport.start()
    assert info.value.permanent is True
    assert "not found" in str(info.value)


@pytest.mark.unit
def test_spawn_os_errors_are_classified_permanent() -> None:
    assert classify_failure(FileNotFoundError("nope")) == (True, "command_not_found")
    assert classify_failure(NotADirectoryError("nope")) == (True, "command_not_found")
    assert classify_failure(PermissionError("denied")) == (True, "permission_denied")
    assert classify_failure(ConnectionResetError("reset")) == (False, "connection_error")


@pytest.mark.unit
def test_launcher_stderr_markers_are_detected() -> None:
    transport = StdioTransport("node", ("server.js",))
    transport._owned_errlog = io.BytesIO(
        b"Error: Cannot find module '/old/repo/server.js'\n"
        b"    at Module._resolveFilename (node:internal/modules/cjs/loader:1145:15)\n"
    )
    assert transport._permanent_stderr_reason() == "cannot find module"

    clean = StdioTransport("node", ("server.js",))
    clean._owned_errlog = io.BytesIO(b"server listening on stdio\n")
    assert clean._permanent_stderr_reason() is None