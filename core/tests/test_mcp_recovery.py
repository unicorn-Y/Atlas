"""Recovery contract for a dead MCP stdio child.

These tests pin the observable half of the recovery fix: transport EOF ends the
owner instead of leaving it parked on ``stop_event``; a lost connection falls
out of the tool index and into ``reconnecting``/``unreachable``; the reconnect
budget also caps a crash loop whose connects briefly succeed; disabled and
stopping instances are never respawned.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import pytest

from atlas.tools import mcp_client as mcp_client_module
from atlas.tools.mcp_client import (
    MCPClient,
    MCPServerConfig,
    MCPServerHandle,
    ToolInfo,
    _ObservedReceiveStream,
)

pytestmark = pytest.mark.unit


async def _no_sleep(_seconds: float) -> None:
    """Replace backoff with an immediate yield so the test stays fast."""


class _FakeTransport:
    def __init__(self) -> None:
        self.send, self.receive = anyio.create_memory_object_stream[Any](1)

    async def __aenter__(self) -> tuple[Any, Any]:
        return self.receive, self.send

    async def __aexit__(self, *_exc: Any) -> None:
        self.send.close()


def _dropped_handle(name: str = "flaky") -> MCPServerHandle:
    async def dropped() -> None:
        raise ConnectionError("child exited")

    handle = MCPServerHandle(name=name, transport="stdio")
    handle._owner_task = asyncio.create_task(dropped())
    return handle


async def test_observed_stream_forwards_items_and_marks_eof() -> None:
    send, receive = anyio.create_memory_object_stream[Any](1)
    closed: list[bool] = []
    stream = _ObservedReceiveStream(receive, lambda: closed.append(True))

    await send.send({"kind": "message"})
    assert await stream.__anext__() == {"kind": "message"}
    assert closed == []

    await send.aclose()
    with pytest.raises(StopAsyncIteration):
        await stream.__anext__()
    assert closed == [True]
    await stream.aclose()


async def test_transport_eof_ends_owner_with_connection_error() -> None:
    client = MCPClient()
    handle = MCPServerHandle(name="stdio-child", transport="stdio")
    transport = _FakeTransport()

    await client._start_transport_owner(handle, transport, observe_transport_close=True)
    owner = handle._owner_task
    assert owner is not None and not owner.done()

    await transport.send.aclose()

    with pytest.raises(ConnectionError):
        await asyncio.wait_for(asyncio.shield(owner), timeout=3.0)


async def test_monitor_invalidates_tools_and_reports_reconnecting(monkeypatch) -> None:
    monkeypatch.setattr(mcp_client_module.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(mcp_client_module, "_MCP_MAX_RECONNECT_ATTEMPTS", 2)
    client = MCPClient()
    cfg = MCPServerConfig(name="flaky", transport="stdio")
    client._configured_configs["flaky"] = cfg
    handle = _dropped_handle()
    tool = ToolInfo("echo", "", {}, "flaky")
    handle.tools = [tool]
    client._servers["flaky"] = handle
    client._tool_index[tool.qualified_name] = tool

    attempts: list[int] = []

    async def fails(_cfg: MCPServerConfig) -> None:
        attempts.append(1)
        raise ConnectionError("refused")

    monkeypatch.setattr(client, "_connect_server", fails)

    await client._monitor_connection(cfg, handle)

    assert client.get_tool("flaky__echo") is None
    assert len(attempts) == 2
    status = client._server_status["flaky"]
    assert status["state"] == "unreachable"
    assert status["tool_discovery"] == "failed"
    assert "retry explicitly" in status["blocking_reason"]
    progress_states = [
        item["state"] for item in client._startup_progress if item["server"] == "flaky"
    ]
    assert progress_states[0] == "reconnecting"
    assert progress_states[-1] == "failed"


async def test_monitor_caps_a_crash_loop_whose_connects_succeed(monkeypatch) -> None:
    """A briefly successful reconnect must still consume the outage budget."""
    monkeypatch.setattr(mcp_client_module.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(mcp_client_module, "_MCP_MAX_RECONNECT_ATTEMPTS", 3)
    client = MCPClient()
    cfg = MCPServerConfig(name="flaky", transport="stdio")
    client._configured_configs["flaky"] = cfg
    client._reconnect_attempts["flaky"] = 3
    handle = _dropped_handle()
    client._servers["flaky"] = handle
    attempts: list[int] = []

    async def would_connect(_cfg: MCPServerConfig) -> None:
        attempts.append(1)

    monkeypatch.setattr(client, "_connect_server", would_connect)

    await client._monitor_connection(cfg, handle)

    assert attempts == []
    status = client._server_status["flaky"]
    assert status["state"] == "unreachable"
    assert "3 attempts" in status["blocking_reason"]
    assert "flaky" not in client._servers


async def test_monitor_never_reconnects_a_disabled_server(monkeypatch) -> None:
    monkeypatch.setattr(mcp_client_module.asyncio, "sleep", _no_sleep)
    client = MCPClient()
    cfg = MCPServerConfig(name="off", transport="stdio", enabled=False)
    client._configured_configs["off"] = cfg
    handle = _dropped_handle("off")
    client._servers["off"] = handle
    attempts: list[int] = []

    async def would_connect(_cfg: MCPServerConfig) -> None:
        attempts.append(1)

    monkeypatch.setattr(client, "_connect_server", would_connect)

    await client._monitor_connection(cfg, handle)

    assert attempts == []
    status = client._server_status["off"]
    assert status["state"] == "disabled"
    assert status["connected"] is False


async def test_disabled_server_is_not_spawned_by_connect() -> None:
    client = MCPClient()
    spawned: list[str] = []

    async def connect_stdio(_cfg: MCPServerConfig, _handle: MCPServerHandle) -> None:
        spawned.append(_cfg.name)

    client._connect_stdio = connect_stdio  # type: ignore[assignment]

    await client._connect_server(MCPServerConfig(name="off", transport="stdio", enabled=False))

    assert spawned == []
    status = client._server_status["off"]
    assert status["state"] == "disabled"
    assert status["blocking_reason"] == "server is disabled"


async def test_restart_during_stop_does_not_respawn() -> None:
    client = MCPClient()
    cfg = MCPServerConfig(name="real", transport="stdio")
    client._configured_configs["real"] = cfg
    client._stopping = True
    spawned: list[str] = []

    async def connect(_cfg: MCPServerConfig) -> None:
        spawned.append(_cfg.name)

    client._connect_server = connect  # type: ignore[assignment]

    await client.restart_server("real")

    assert spawned == []
    assert "real" not in client._servers


async def test_connect_finishing_during_stop_is_settled_stopped() -> None:
    """A handshake that completes after stop began must not publish a live child."""
    client = MCPClient()
    session = AsyncMock()
    session.initialize.return_value = MagicMock(
        protocol_version="2025-11-25", server_info={"name": "filesystem"},
    )
    session.list_tools.return_value = MagicMock(tools=[])

    async def connect_stdio(_cfg: MCPServerConfig, handle: MCPServerHandle) -> None:
        handle.session = session
        # The stop request lands while the in-flight connect is finishing.
        client._stopping = True

    client._connect_stdio = connect_stdio  # type: ignore[assignment]

    await client._connect_server(MCPServerConfig(name="real", command="example"))

    assert "real" not in client._servers
    assert client.list_tools() == []
    status = client.get_runtime_status()["servers"][0]
    assert status["state"] == "stopped"
    assert status["connected"] is False


async def test_disconnect_cancels_an_active_reconnect_loop() -> None:
    client = MCPClient()
    client._server_status["flaky"] = {
        "name": "flaky", "configured": True, "enabled": True,
        "state": "reconnecting", "connected": False,
    }

    started = asyncio.Event()

    async def long_reconnect() -> None:
        started.set()
        await asyncio.sleep(60)

    task = asyncio.create_task(long_reconnect(), name="mcp-monitor:flaky")
    client._reconnect_tasks["flaky"] = task
    await started.wait()

    await client.disconnect_server("flaky")

    assert task.cancelled() or task.done()
    assert "flaky" not in client._reconnect_tasks
    assert client._server_status["flaky"]["state"] == "stopped"


async def test_stop_settles_a_reconnecting_status(monkeypatch) -> None:
    monkeypatch.setattr(mcp_client_module, "get_node_runtime_status", lambda: {"available": True})
    client = MCPClient()
    client._server_status["flaky"] = {
        "name": "flaky", "configured": True, "enabled": True,
        "transport": "stdio", "state": "reconnecting", "connected": False,
        "blocking_reason": "MCP connection lost; reconnecting",
    }

    await client.stop()

    status = client._server_status["flaky"]
    assert status["state"] == "stopped"
    assert status["connected"] is False
    assert status["blocking_reason"] is None


def test_runtime_status_is_fail_closed_while_reconnecting_or_unreachable() -> None:
    client = MCPClient()
    cfg = MCPServerConfig(name="flaky", transport="stdio")
    client._configured_configs["flaky"] = cfg
    client._server_status["flaky"] = {
        "name": "flaky", "state": "reconnecting", "connected": False,
        "tool_discovery": "pending",
    }
    with patch("atlas.tools.mcp_client.get_node_runtime_status", return_value={"available": True}):
        status = client.get_runtime_status()
    assert status["available"] is False
    assert status["blocking_reason"] == "MCP server is reconnecting"

    client._server_status["flaky"].update({
        "state": "unreachable", "tool_discovery": "failed",
        "blocking_reason": "reconnect gave up after 10 attempts; retry explicitly to reconnect",
    })
    with patch("atlas.tools.mcp_client.get_node_runtime_status", return_value={"available": True}):
        status = client.get_runtime_status()
    assert status["available"] is False
    assert "retry explicitly" in status["blocking_reason"]