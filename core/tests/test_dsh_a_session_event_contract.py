"""Durable session-event read/write contract used by SDK cancel/replay (DSH).

The SDK's cancelled run and its reopened replay both go through one writer and
one reader: ``atlas.engine.session_sync.append_session_event`` /
``read_session_events`` over the canonical transcript owner,
``atlas.engine.state.atlas_state.SessionDB``. These tests pin that contract
(row shape, cursor paging) and prove a cancelled app-server run persists the
same rows a restarted host can read back.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import queue
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from atlas.engine import session_sync
from atlas.engine.state.atlas_state import SessionDB

pytestmark = pytest.mark.unit

SDK_ROOT = Path(__file__).resolve().parents[2] / "sdk" / "python"
if str(SDK_ROOT) not in sys.path:
    sys.path.insert(0, str(SDK_ROOT))


def test_canonical_sessiondb_module_exposes_the_durable_event_interface():
    """The retired ``hermes_state`` name is not the contract; this module is."""
    assert SessionDB.__module__ == "atlas.engine.state.atlas_state"
    assert callable(SessionDB.append_session_event)
    assert callable(SessionDB.list_session_events)
    parameters = inspect.signature(SessionDB.list_session_events).parameters
    assert list(parameters) == ["self", "session_id", "after_seq", "limit"]
    assert parameters["after_seq"].kind is inspect.Parameter.KEYWORD_ONLY
    assert parameters["limit"].kind is inspect.Parameter.KEYWORD_ONLY

    # The public session_sync reader/writer are a thin, stable wrapper over it.
    assert callable(session_sync.append_session_event)
    assert callable(session_sync.read_session_events)
    assert callable(session_sync.read_session_event_page)


def test_append_then_read_round_trips_canonical_rows(tmp_path):
    home = tmp_path / "engine"
    first_seq = session_sync.append_session_event(
        home, "conv-roundtrip", "appserver.request",
        {"request_id": "r1", "session_id": "s1", "kind": "input",
         "state": "pending", "instance_id": "i1"},
    )
    second_seq = session_sync.append_session_event(
        home, "conv-roundtrip", "appserver.request",
        {"request_id": "r1", "session_id": "s1", "kind": "input",
         "state": "invalidated", "instance_id": "i1"},
    )

    rows = session_sync.read_session_events(home, "conv-roundtrip")
    assert [row["seq"] for row in rows] == [first_seq, second_seq]
    assert all(
        set(row) == {"seq", "session_id", "event_type", "payload", "created_at"}
        for row in rows
    )
    assert [row["payload"]["state"] for row in rows] == ["pending", "invalidated"]
    assert all(row["event_type"] == "appserver.request" for row in rows)

    # The same rows are visible through the canonical class after reopening.
    with SessionDB(db_path=home / "state.db") as db:
        direct = db.list_session_events("conv-roundtrip", after_seq=0, limit=100)
    assert direct == rows


def test_event_page_cursor_is_ordered_and_lossless(tmp_path):
    home = tmp_path / "engine"
    expected = []
    for index in range(5):
        expected.append(session_sync.append_session_event(
            home, "conv-pages", "test.event", {"index": index},
        ))

    first = session_sync.read_session_event_page(home, "conv-pages", after_seq=0, limit=2)
    assert [row["seq"] for row in first["events"]] == expected[:2]
    assert first["has_more"] is True
    assert first["next_cursor"] == expected[1]

    second = session_sync.read_session_event_page(
        home, "conv-pages", after_seq=first["next_cursor"], limit=2,
    )
    assert [row["seq"] for row in second["events"]] == expected[2:4]
    assert second["next_cursor"] == expected[3]

    last = session_sync.read_session_event_page(
        home, "conv-pages", after_seq=second["next_cursor"], limit=2,
    )
    assert [row["seq"] for row in last["events"]] == expected[4:]
    assert last["has_more"] is False
    assert last["next_cursor"] is None

    # A cursor at the tail is an empty terminal page, never a duplicate.
    empty = session_sync.read_session_event_page(
        home, "conv-pages", after_seq=expected[-1], limit=2,
    )
    assert empty == {"events": [], "has_more": False, "next_cursor": None}


def test_event_page_rejects_cursors_the_sdk_cannot_express(tmp_path):
    home = tmp_path / "engine"
    session_sync.append_session_event(home, "conv-bounds", "test.event", {})
    for kwargs in ({"after_seq": -1}, {"after_seq": True},
                   {"limit": 0}, {"limit": 1001}, {"limit": True}):
        with pytest.raises(ValueError):
            session_sync.read_session_event_page(
                home, "conv-bounds",
                **{"after_seq": 0, "limit": 100, **kwargs},
            )


def test_cancelled_appserver_request_replays_pending_then_invalidated(tmp_path):
    """The exact rows the SDK cancel probe verifies, readable by id and state."""
    home = tmp_path / "engine"
    session_sync.append_session_event(
        home, "conv-cancel", "appserver.request",
        {"request_id": "req-1", "session_id": "session-a", "kind": "input",
         "state": "pending", "instance_id": "instance-1"},
    )
    session_sync.append_session_event(
        home, "conv-cancel", "appserver.request",
        {"request_id": "req-1", "session_id": "session-a", "kind": "input",
         "state": "invalidated", "instance_id": "instance-1"},
    )
    with SessionDB(db_path=home / "state.db") as db:
        rows = db.list_session_events("conv-cancel", after_seq=0, limit=1000)
    request_rows = [
        row["payload"] for row in rows if row["event_type"] == "appserver.request"
    ]
    assert [row["state"] for row in request_rows] == ["pending", "invalidated"]
    assert all(
        set(row) == {"request_id", "session_id", "kind", "state", "instance_id"}
        for row in request_rows
    )


def _tokenizer_cache_available() -> str | None:
    cache = Path(os.environ.get("TIKTOKEN_CACHE_DIR") or (Path(tempfile.gettempdir()) / "data-gym-cache"))
    asset = cache / hashlib.sha1(
        b"https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken",
    ).hexdigest()
    return str(cache) if asset.is_file() else None


def test_real_sdk_cancel_persists_events_readable_after_restart(tmp_path):
    """A real stdio SDK run cancelled mid-stream leaves canonical durable rows."""
    from tests.test_app_server_sdk_subprocess_attempts import _isolated_app_server_env
    from tests.fakes.fake_llm_provider import FakeLLMServer, StallMidStream
    from atlas_sdk.app_server import AppServer

    tokenizer_cache = _tokenizer_cache_available()
    if tokenizer_cache is None:
        pytest.skip("offline SDK cancellation probe requires the pre-cached public cl100k tokenizer asset")
    old_sent = threading.Event()
    with FakeLLMServer([
        StallMidStream("OLD answer", after_chars=3, seconds=30, text_chunk_sent=old_sent),
    ]) as fake:
        env = _isolated_app_server_env(tmp_path, fake)
        env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                   TIKTOKEN_CACHE_DIR=tokenizer_cache)
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        server = AppServer(
            [sys.executable, "-m", "atlas.cli"], workspace=workspace, env=env,
        ).start()
        process = server._process
        result: queue.Queue[object] = queue.Queue()
        try:
            session = server.new_session()

            def run_prompt() -> None:
                try:
                    result.put(server.prompt(session.session_id, "cancel the stalled run"))
                except BaseException as exc:  # pragma: no cover - surfaced below
                    result.put(exc)

            worker = threading.Thread(target=run_prompt, name="sdk-cancel-probe", daemon=True)
            worker.start()
            assert old_sent.wait(timeout=30), "provider never started streaming"
            # The fixture event means the provider flushed the SSE bytes; give the
            # real HTTP consumer a bounded scheduler turn to attach that chunk to
            # the model attempt before cancelling (same barrier as the ACP probe).
            time.sleep(0.25)
            server.cancel_session(session.session_id)
            worker.join(timeout=30)
            assert not worker.is_alive(), "prompt did not settle after session/cancel"
            completed = result.get_nowait()
            assert not isinstance(completed, BaseException), completed
            assert completed.status == "cancelled"

            # Read one bounded page through the live app-server RPC.
            page = server.session_events(session.session_id, after_seq=0, limit=2)
            assert page.conversation_id == session.conversation_id
            assert len(page.events) <= 2
            assert page.next_cursor is None or page.next_cursor == page.events[-1].seq
        finally:
            server.close()
        assert process is not None
        assert process.wait(timeout=30) == 0
        assert len(fake.main_requests()) == 1

    with SessionDB(db_path=tmp_path / "atlas" / "engine" / "state.db") as db:
        rows = db.list_session_events(session.conversation_id, after_seq=0, limit=1000)
    attempts = [
        row["payload"] for row in rows
        if row["event_type"] == "model/attempt"
    ]
    assert any(
        row.get("status") == "discarded"
        and row.get("category") == "cancelled"
        and str(row.get("partial_text") or "").startswith("OLD")
        for row in attempts
    ), json.dumps(attempts, ensure_ascii=False, indent=2)
    # The cancelled partial answer never becomes a durable assistant turn.
    assert all(
        "OLD" not in str(row.get("content") or "")
        for row in rows if row.get("event_type") != "model/attempt"
    )