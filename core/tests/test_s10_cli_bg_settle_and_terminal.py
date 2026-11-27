from __future__ import annotations

from typing import Any

import pytest
from click.testing import CliRunner

from atlas.cli import _wait_for_background_subtasks, main


def test_run_help_exposes_background_wait_controls() -> None:
    result = CliRunner().invoke(main, ["run", "--help"])
    assert result.exit_code == 0
    assert "--background-timeout" in result.output
    assert "--no-wait-background" in result.output


@pytest.mark.asyncio
async def test_background_wait_returns_when_subtasks_settle(monkeypatch: pytest.MonkeyPatch) -> None:
    responses = [
        {"items": [{"subtask_id": "child-1", "status": "running"}]},
        {"items": [{"subtask_id": "child-1", "status": "completed"}]},
    ]

    class Response:
        def __init__(self, payload: dict[str, Any]) -> None:
            self.payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self.payload

    class Client:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> Client:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def get(self, _path: str) -> Response:
            return Response(responses.pop(0))

    monkeypatch.setattr("httpx.AsyncClient", Client)
    result = await _wait_for_background_subtasks("http://127.0.0.1:1", "run-1", timeout=1)
    assert result == {"enabled": True, "count": 0, "timed_out": False, "available": True}


@pytest.mark.asyncio
async def test_background_wait_reports_timeout_with_live_children(monkeypatch: pytest.MonkeyPatch) -> None:
    class Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"items": [{"subtask_id": "child-1", "status": "running"}]}

    class Client:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> Client:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def get(self, _path: str) -> Response:
            return Response()

    monkeypatch.setattr("httpx.AsyncClient", Client)
    result = await _wait_for_background_subtasks("http://127.0.0.1:1", "run-1", timeout=0)
    assert result == {"enabled": True, "count": 1, "timed_out": True, "available": True}
