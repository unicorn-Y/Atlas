"""Turn-final browser screenshot parity tests.

The screenshot CLI is replaced by a small fake; the real value under test is
the turn marker lifecycle, payload budgeting and the never-block-turn contract.
"""

from __future__ import annotations

import base64

import pytest

from atlas.tools import browser_use_compat as compat

pytestmark = pytest.mark.unit

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


@pytest.fixture(autouse=True)
def _reset_markers() -> None:
    compat.reset_browser_turn_markers()
    yield
    compat.reset_browser_turn_markers()


def _data_url(payload: bytes = PNG_BYTES) -> str:
    return "data:image/png;base64," + base64.b64encode(payload).decode("ascii")


@pytest.mark.asyncio
async def test_turn_marker_is_per_turn_and_consumed_once() -> None:
    assert compat.mark_browser_turn_activity(task_id="task", run_id="run", turn_id="turn-a") is True
    assert compat.consume_browser_turn_marker(task_id="task", run_id="run", turn_id="turn-a") is True
    assert compat.consume_browser_turn_marker(task_id="task", run_id="run", turn_id="turn-a") is False
    assert compat.consume_browser_turn_marker(task_id="task", run_id="run", turn_id="turn-b") is False


@pytest.mark.asyncio
async def test_turn_screenshot_skips_without_browser_activity() -> None:
    result = await compat.capture_browser_turn_screenshot(task_id="task", run_id="run", turn_id="turn")
    assert result["success"] is True
    assert result["skipped"] is True
    assert "No browser tab" in result["reason"]


@pytest.mark.asyncio
async def test_turn_screenshot_captures_active_tab_after_activity(monkeypatch: pytest.MonkeyPatch) -> None:
    compat.mark_browser_turn_activity(task_id="task", run_id="run", turn_id="turn")

    async def fake_screenshot(browser_tool, session_module, session_id, args):  # noqa: ANN001
        assert args == {"full": False}
        return {"success": True, "mime_type": "image/png", "data_url": _data_url(),
                "path": "/tmp/shot.png", "size_bytes": len(PNG_BYTES)}

    monkeypatch.setattr(compat, "_backend_context", lambda runtime, task_id: (object(), object(), "session"))
    monkeypatch.setattr(compat, "_screenshot", fake_screenshot)
    result = await compat.capture_browser_turn_screenshot(
        task_id="task", run_id="run", turn_id="turn", runtime=object(),
    )
    assert result["success"] is True
    assert "skipped" not in result
    assert result["kind"] == "browser-turn-screenshot"
    assert result["display"]["kind"] == "browser-turn-screenshot"
    assert result["display"]["size_bytes"] == len(PNG_BYTES)
    assert result["data_url"].startswith("data:image/png;base64,")


@pytest.mark.asyncio
async def test_turn_screenshot_records_browser_failures_as_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    compat.mark_browser_turn_activity(task_id="task")

    async def failing_screenshot(*args, **kwargs):  # noqa: ANN002, ANN003
        return {"success": False, "error": "Screenshot blocked", "code": "policy_denied"}

    monkeypatch.setattr(compat, "_backend_context", lambda runtime, task_id: (object(), object(), "session"))
    monkeypatch.setattr(compat, "_screenshot", failing_screenshot)
    result = await compat.capture_browser_turn_screenshot(task_id="task", runtime=object())
    assert result["success"] is True
    assert result["skipped"] is True
    assert result["code"] == "policy_denied"


@pytest.mark.asyncio
async def test_turn_screenshot_skips_when_backend_is_unsupported(monkeypatch: pytest.MonkeyPatch) -> None:
    compat.mark_browser_turn_activity(task_id="task")

    def unsupported(runtime, task_id):  # noqa: ANN001
        raise compat._Unsupported("No agent-browser backend")

    monkeypatch.setattr(compat, "_backend_context", unsupported)
    result = await compat.capture_browser_turn_screenshot(task_id="task", runtime=object())
    assert result["skipped"] is True
    assert result["code"] == "capability_unsupported"


def test_png_dimensions_reader() -> None:
    import struct

    header = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8 + struct.pack(">II", 1280, 720)
    assert compat._image_dimensions(header) == (1280, 720)


@pytest.mark.asyncio
async def test_turn_screenshot_op_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_capture(**kwargs):  # noqa: ANN003
        return {"success": True, "skipped": True, "reason": "test"}

    monkeypatch.setattr(compat, "capture_browser_turn_screenshot", fake_capture)
    result = await compat.browser_use_call("turn.screenshot", {"task_id": "t"})
    assert result == {"success": True, "skipped": True, "reason": "test"}
