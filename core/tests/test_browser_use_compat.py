"""Browser Use compatibility contract: backend selection, user tabs, deliverable, WebM."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import HTTPException

from atlas.api import browser_router
from atlas.tools import browser_use_compat as compat


class _RecordingsStore:
    def __init__(self) -> None:
        self.saved: list[dict] = []

    def save(self, doc: dict) -> None:
        self.saved.append(dict(doc))


class _Recorder:
    def __init__(self, doc: dict) -> None:
        self.doc = doc
        self.active = True


class FakeRuntime:
    def __init__(self) -> None:
        self.recorder: _Recorder | None = None
        self.recordings = _RecordingsStore()

    def start_recording(self) -> dict:
        self.recorder = _Recorder({"recording_id": "rec-1", "status": "recording", "steps": []})
        return self.recorder.doc

    def stop_recording(self) -> dict | None:
        if self.recorder is None:
            return None
        doc = self.recorder.doc
        doc["status"] = "stopped"
        self.recorder = None
        return doc


@pytest.fixture(autouse=True)
def _clean_state():
    browser_router._reset_user_tab_state()
    compat._VIDEO_RECORDINGS.clear()
    compat._VIDEO_BY_TASK.clear()
    compat._AGENT_DELIVERABLES.clear()
    yield
    browser_router._reset_user_tab_state()


def _fake_backend(monkeypatch):
    monkeypatch.setattr(
        compat, "_backend_context",
        lambda runtime, task_id: (object(), object(), "session-1"),
    )


def test_recording_start_status_and_cancel_produce_and_delete_webm(tmp_path, monkeypatch):
    _fake_backend(monkeypatch)
    monkeypatch.setattr(compat, "_recording_root", lambda: tmp_path)
    calls: list[tuple[str, list[str]]] = []

    def fake_cli(_browser_tool, _session_module, _session_id, command, args, **_kwargs):
        calls.append((command, list(args)))
        if command == "record" and args and args[0] == "start":
            Path(args[1]).write_bytes(b"fake-webm-bytes")
        return {"success": True, "data": {"path": args[-1] if args else ""}}

    monkeypatch.setattr(compat, "_cli_call", fake_cli)
    runtime = FakeRuntime()

    started = __import__("asyncio").run(
        compat.browser_use_call("recording.start", {"task_id": "task-a"}, runtime=runtime)
    )
    assert started["success"] is True
    assert started["video_supported"] is True
    assert started["video"]["status"] == "recording"
    assert started["video"]["session_id"] == "session-1"
    path = Path(started["video"]["path"])
    assert path.is_file()

    status = __import__("asyncio").run(
        compat.browser_use_call("recording.status", {"task_id": "task-a"}, runtime=runtime)
    )
    assert status["success"] is True
    assert status["video"]["recording_id"] == "rec-1"
    assert status["video_supported"] is True

    listed = __import__("asyncio").run(
        compat.browser_use_call("recording.list", {"session_id": "session-1"}, runtime=runtime)
    )
    assert listed["success"] is True
    assert [item["recording_id"] for item in listed["recordings"]] == ["rec-1"]

    cancelled = __import__("asyncio").run(
        compat.browser_use_call("recording.cancel", {"task_id": "task-a"}, runtime=runtime)
    )
    assert cancelled["success"] is True
    assert cancelled["video"]["status"] == "cancelled"
    assert not path.exists()
    assert calls[0] == ("record", ["start", str(path)])
    assert calls[-1] == ("record", ["stop"])


def test_recording_video_returns_webm_payload_and_finalizes(tmp_path, monkeypatch):
    _fake_backend(monkeypatch)
    monkeypatch.setattr(compat, "_recording_root", lambda: tmp_path)

    def fake_cli(_browser_tool, _session_module, _session_id, command, args, **_kwargs):
        if command == "record" and args and args[0] == "start":
            Path(args[1]).write_bytes(b"video-bytes")
        return {"success": True, "data": {}}

    monkeypatch.setattr(compat, "_cli_call", fake_cli)
    runtime = FakeRuntime()
    started = __import__("asyncio").run(
        compat.browser_use_call("recording.start", {"task_id": "task-v"}, runtime=runtime)
    )
    assert started["video"]["status"] == "recording"

    payload = __import__("asyncio").run(
        compat.browser_use_call("recording.video", {"task_id": "task-v"}, runtime=runtime)
    )
    assert payload["success"] is True
    assert payload["mime_type"] == "video/webm"
    assert payload["data_url"].startswith("data:video/webm;base64,")
    assert runtime.recorder is None


def test_recording_start_can_disable_video_but_keeps_step_capture(tmp_path, monkeypatch):
    _fake_backend(monkeypatch)
    monkeypatch.setattr(compat, "_recording_root", lambda: tmp_path)
    runtime = FakeRuntime()
    started = __import__("asyncio").run(
        compat.browser_use_call(
            "recording.start", {"task_id": "task-b", "video": False}, runtime=runtime,
        )
    )
    assert started["success"] is True
    assert started["video_supported"] is False
    assert started["video"]["supported"] is False
    assert runtime.recorder is not None


def test_user_open_tabs_claim_and_deliver_routes_through_browser_panel_registry():
    browser_router._USER_TABS["panel-a:7"] = {
        "tab_id": "panel-a:7", "url": "https://example.test", "title": "Example",
        "agent_claimed": False, "claimed_at": None,
    }
    runtime = FakeRuntime()

    opened = __import__("asyncio").run(
        compat.browser_use_call("user.openTabs", {}, runtime=runtime)
    )
    assert opened["success"] is True
    assert opened["tabs"] == [{
        "tab_id": "panel-a:7", "id": "panel-a:7", "url": "https://example.test",
        "title": "Example", "claimable": True, "agent_claimed": False,
    }]

    claimed = __import__("asyncio").run(
        compat.browser_use_call("user.claimTab", {"tab_id": "panel-a:7"}, runtime=runtime)
    )
    assert claimed["success"] is True
    assert claimed["tab"]["agent_claimed"] is True

    again = __import__("asyncio").run(
        compat.browser_use_call("user.claimTab", {"tab_id": "panel-a:7"}, runtime=runtime)
    )
    assert again["success"] is False
    assert again["code"] == "tab_already_claimed"

    delivered = __import__("asyncio").run(
        compat.browser_use_call("tab.markDeliverable", {"tab_id": "panel-a:7", "note": "done"}, runtime=runtime)
    )
    assert delivered["success"] is True
    assert delivered["lifecycle"] == "deliverable"
    tab = browser_router.list_user_tabs()[0]
    assert tab["agent_claimed"] is False
    assert tab["delivered"] is True
    assert browser_router.list_deliverables()[0]["note"] == "done"


def test_tabs_finalize_marks_user_tab_and_rejects_unknown_tabs():
    browser_router._USER_TABS["panel-a:8"] = {
        "tab_id": "panel-a:8", "url": "https://example.test", "title": "Example",
        "agent_claimed": True, "claimed_at": 1.0,
    }
    runtime = FakeRuntime()
    finalized = __import__("asyncio").run(
        compat.browser_use_call(
            "tabs.finalize", {"keep": [{"tab_id": "panel-a:8", "status": "deliverable"}]}, runtime=runtime,
        )
    )
    assert finalized["success"] is True
    assert finalized["finalized"] == [
        {"tab_id": "panel-a:8", "status": "deliverable", "pane_owner": "browser-panel"}
    ]

    unknown = __import__("asyncio").run(
        compat.browser_use_call(
            "tabs.finalize", {"keep": [{"tab_id": "missing", "status": "deliverable"}]}, runtime=runtime,
        )
    )
    assert unknown["success"] is False
    assert unknown["code"] == "tab_not_found"


def test_runtime_select_persists_a_usable_backend(monkeypatch):
    import atlas.tools.x2.browser as x2browser

    seen: dict[str, str] = {}

    def fake_apply(**kwargs):
        seen.update(kwargs)
        return {"mode": "standalone", "cdp_url": ""}

    monkeypatch.setattr(x2browser, "apply_browser_settings", fake_apply)
    runtime = FakeRuntime()

    listed = __import__("asyncio").run(
        compat.browser_use_call("runtime.list", {}, runtime=runtime)
    )
    assert listed["success"] is True
    assert {row["id"] for row in listed["backends"]} >= {
        "atlas-x2", "standalone", "copied-profile", "live_chrome", "cdp", "extension",
    }

    selected = __import__("asyncio").run(
        compat.browser_use_call("runtime.select", {"id": "playwright"}, runtime=runtime)
    )
    assert selected["success"] is True
    assert selected["selected"] == "playwright"
    assert selected["persistent_selection"] is True
    assert seen["mode"] == "standalone"

    rejected = __import__("asyncio").run(
        compat.browser_use_call("runtime.select", {"id": "unknown-provider"}, runtime=runtime)
    )
    assert rejected["success"] is False
    assert rejected["code"] == "runtime_unavailable"


def test_video_recording_router_lists_by_session_and_blocks_traversal(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_router, "_video_recordings_dir", lambda: tmp_path)
    video = tmp_path / "browser_use_task-a_20260101_000000_abcdef12.webm"
    video.write_bytes(b"webm")
    video.with_suffix(".json").write_text(json.dumps({
        "recording_id": "rec-1", "session_id": "session-1", "task_id": "task-a", "status": "available",
    }), encoding="utf-8")
    other = tmp_path / "browser_use_task-b_20260101_000000_abcdef34.webm"
    other.write_bytes(b"webm2")
    other.with_suffix(".json").write_text(json.dumps({
        "recording_id": "rec-2", "session_id": "session-2", "task_id": "task-b", "status": "available",
    }), encoding="utf-8")

    listing = __import__("asyncio").run(browser_router.list_video_recordings(session_id="session-1"))
    assert [item["recording_id"] for item in listing["recordings"]] == ["rec-1"]
    assert listing["recordings"][0]["mime_type"] == "video/webm"

    response = __import__("asyncio").run(browser_router.get_video_recording(video.name))
    assert Path(response.path) == video

    with pytest.raises(HTTPException) as excinfo:
        __import__("asyncio").run(browser_router.get_video_recording("../secret.webm"))
    assert excinfo.value.status_code == 400


def test_tabs_open_routes_explicit_panel_targets_through_user_tab_open():
    """Engine caller for POST /api/browser/user-tabs/open (same command path)."""
    imports = __import__("asyncio")
    browser_router._USER_TABS["panel-a:3"] = {
        "tab_id": "panel-a:3", "url": "https://example.test/first", "title": "Example",
        "agent_claimed": False,
    }
    response: list[dict] = []

    def call() -> None:
        response.append(imports.run(compat.browser_use_call(
            "tabs.open",
            {"url": "https://example.test/second", "open_in_panel": True, "panel_id": "panel-a"},
            runtime=FakeRuntime(),
        )))

    worker = __import__("threading").Thread(target=call)
    worker.start()
    command = None
    deadline = __import__("time").monotonic() + 3
    while __import__("time").monotonic() < deadline:
        command = imports.run(browser_router.next_user_tab_command("panel-a"))
        if command:
            break
        __import__("time").sleep(0.01)
    assert command is not None
    assert command["action"] == "open"
    assert command["payload"] == {"url": "https://example.test/second"}

    imports.run(browser_router.complete_user_tab_command(
        command["command_id"],
        browser_router.UserTabCommandResult(
            success=True,
            result={
                "success": True, "tab_id": "panel-a:3", "host_tab_id": "browser-1",
                "url": "https://example.test/second", "reused": True,
            },
        ),
    ))
    worker.join(timeout=2)
    assert response and response[0]["success"] is True
    assert response[0]["pane_owner"] == "browser-panel"
    assert response[0]["reused"] is True
    assert response[0]["tab_id"] == "panel-a:3"


def test_tabs_open_panel_targets_fail_closed_without_a_panel():
    imports = __import__("asyncio")
    missing = imports.run(compat.browser_use_call(
        "user.openTab", {"url": "https://example.test/", "timeout_seconds": 0.2}, runtime=FakeRuntime(),
    ))
    assert missing["success"] is False
    assert missing["code"] == "panel_unavailable"
    rejected = imports.run(compat.browser_use_call(
        "user.openTab", {"url": "file:///C:/secret.txt", "timeout_seconds": 0.2}, runtime=FakeRuntime(),
    ))
    assert rejected["success"] is False
    assert rejected["code"] == "invalid_arguments"
