from __future__ import annotations

import asyncio
import time
from threading import Thread

import pytest

from atlas.api import browser_router
from atlas.engine.tools import browser_tool


@pytest.mark.unit
def test_user_tab_metadata_can_be_listed_claimed_and_released():
    browser_router._USER_TABS.clear()
    browser_router._USER_TABS["panel-a:7"] = {
        "tab_id": "panel-a:7", "url": "https://example.test", "title": "Example",
        "agent_claimed": False, "claimed_at": None,
    }

    listed = browser_router.list_user_tabs()
    assert listed == [{
        "tab_id": "panel-a:7", "url": "https://example.test", "title": "Example",
        "agent_claimed": False, "claimed_at": None,
    }]

    claimed = browser_router.claim_user_tab("panel-a:7")
    assert claimed["agent_claimed"] is True
    assert claimed["claimed_at"] is not None
    assert browser_router.release_user_tab("panel-a:7")["agent_claimed"] is False

    assert '"success": true' in browser_tool.claim_tab("panel-a:7")
    assert '"success": true' in browser_tool.release_tab("panel-a:7")


@pytest.mark.unit
def test_claim_rejects_unknown_tabs():
    try:
        browser_router.claim_user_tab("missing")
    except ValueError as exc:
        assert "Unknown" in str(exc)
    else:
        raise AssertionError("unknown browser tab was claimable")


@pytest.mark.unit
def test_claimed_tab_command_round_trips_through_renderer_transport():
    browser_router._USER_TABS.clear()
    browser_router._USER_TAB_COMMANDS.clear()
    browser_router._USER_TAB_COMMAND_QUEUES.clear()
    browser_router._USER_TABS["panel-a:3"] = {"tab_id": "panel-a:3", "agent_claimed": True}
    response: list[dict] = []

    def send_command():
        response.append(browser_router.run_user_tab_command("navigate", {"url": "https://example.test"}, timeout=3))

    worker = Thread(target=send_command)
    worker.start()
    command = None
    for _ in range(100):
        command = asyncio.run(browser_router.next_user_tab_command("panel-a"))
        if command:
            break
        time.sleep(0.01)
    assert command is not None
    assert command["action"] == "navigate"
    assert command["payload"]["url"] == "https://example.test"

    asyncio.run(browser_router.complete_user_tab_command(
        command["command_id"],
        browser_router.UserTabCommandResult(success=True, result={"success": True, "url": "https://example.test", "title": "Example"}),
    ))
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert response == [{"success": True, "result": {"success": True, "url": "https://example.test", "title": "Example"}}]


@pytest.mark.unit
def test_reclaim_cancels_pending_commands():
    browser_router._USER_TABS.clear()
    browser_router._USER_TAB_COMMANDS.clear()
    browser_router._USER_TAB_COMMAND_QUEUES.clear()
    browser_router._USER_TABS["panel-a:4"] = {"tab_id": "panel-a:4", "agent_claimed": True}
    response: list[dict] = []
    worker = Thread(target=lambda: response.append(browser_router.run_user_tab_command("snapshot", {}, timeout=3)))
    worker.start()
    for _ in range(100):
        if browser_router._USER_TAB_COMMANDS:
            break
        time.sleep(0.01)
    browser_router.release_user_tab("panel-a:4")
    worker.join(timeout=2)
    assert response == [{"success": False, "error": "User reclaimed browser tab"}]


@pytest.mark.unit
def test_agent_open_command_is_panel_level_and_reports_reuse():
    browser_router._reset_user_tab_state()
    browser_router._USER_TABS["panel-a:9"] = {"tab_id": "panel-a:9", "url": "https://example.test"}
    response: list[dict] = []
    worker = Thread(target=lambda: response.append(
        browser_router.run_agent_open_command("https://example.test/next", panel_id="panel-a", timeout=3)
    ))
    worker.start()
    command = None
    for _ in range(100):
        command = asyncio.run(browser_router.next_user_tab_command("panel-a"))
        if command:
            break
        time.sleep(0.01)
    assert command is not None
    assert command["action"] == "open"
    assert command["tab_id"] == ""
    assert command["payload"] == {"url": "https://example.test/next"}
    asyncio.run(browser_router.complete_user_tab_command(
        command["command_id"],
        browser_router.UserTabCommandResult(
            success=True,
            result={"success": True, "tab_id": "panel-a:9", "url": "https://example.test/next", "reused": True},
        ),
    ))
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert response == [{
        "success": True,
        "result": {"success": True, "tab_id": "panel-a:9", "url": "https://example.test/next", "reused": True},
    }]


@pytest.mark.unit
def test_agent_open_rejects_non_web_urls_and_missing_panels():
    browser_router._reset_user_tab_state()
    assert browser_router.run_agent_open_command("file:///C:/secret.txt", timeout=0.2)["success"] is False
    assert browser_router.run_agent_open_command("https://user:pass@example.test/", timeout=0.2)["success"] is False
    assert "No browser panel" in browser_router.run_agent_open_command(
        "https://example.test/", timeout=0.2,
    )["error"]
    browser_router._USER_TABS["panel-a:1"] = {"tab_id": "panel-a:1"}
    try:
        browser_router.run_agent_open_command("https://example.test/", panel_id="other-panel", timeout=0.1)
    finally:
        browser_router._reset_user_tab_state()
