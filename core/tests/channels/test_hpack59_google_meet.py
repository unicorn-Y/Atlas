"""HPACK-59 — Google Meet transcript-first bot: real detached worker lifecycle."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from atlas.meetings.google_meet import (
    MEETING_NOTICE,
    meet_join,
    meet_leave,
    meet_status,
    meet_transcript,
    models,
)

pytestmark = pytest.mark.unit

MEETING_URL = "https://meet.google.com/abc-defg-hij"


async def _wait_for(
    predicate: Callable[[], Awaitable[Any]], timeout: float = 15.0
) -> Any:
    """Await *predicate* until truthy, bounded by ``asyncio.wait_for``."""

    async def _poll() -> Any:
        while True:
            value = await predicate()
            if value:
                return value
            await asyncio.sleep(0.02)

    return await asyncio.wait_for(_poll(), timeout=timeout)


async def _wait_state(
    data_dir: Path, run_id: str, wanted: set[str], timeout: float = 15.0
) -> dict[str, Any]:
    async def _check() -> dict[str, Any] | None:
        snapshot = await meet_status(run_id, data_dir=data_dir)
        return snapshot if snapshot.get("state") in wanted else None

    result = await _wait_for(_check, timeout=timeout)
    return dict(result)


async def _wait_transcript(data_dir: Path, run_id: str) -> dict[str, Any]:
    async def _check() -> dict[str, Any] | None:
        result = await meet_transcript(run_id, since_line=0, max_lines=50, data_dir=data_dir)
        return result if result.get("total_lines", 0) >= 1 else None

    result = await _wait_for(_check, timeout=15.0)
    return dict(result)


async def test_join_status_transcript_second_join_and_leave(tmp_path: Path) -> None:
    data_dir = tmp_path / "meetings"
    run_id = ""
    try:
        joined = await meet_join(
            MEETING_URL,
            user_initiated=True,
            consent_acknowledged=True,
            duration_limit_s=30,
            data_dir=data_dir,
            backend="stub",
        )
        json.dumps(joined)  # JSON-safe tool payload
        assert joined["ok"] is True
        assert joined["status"] == "joining"
        assert joined["run_id"]
        assert "同意" in joined["notice"] and "consent" in joined["notice"]
        run_id = joined["run_id"]
        assert (data_dir / ".active.json").is_file()
        active_record = models.read_json(data_dir / ".active.json") or {}
        assert active_record["pid"] == joined["pid"] != os.getpid()

        observed: list[str] = []

        async def _saw_joined() -> dict[str, Any] | None:
            snapshot = await meet_status(run_id, data_dir=data_dir)
            state = str(snapshot.get("state") or "")
            observed.append(state)
            return snapshot if state in {models.STATE_JOINED, models.STATE_TRANSCRIBING} else None

        snapshot = await _wait_for(_saw_joined)
        assert snapshot["ok"] is True
        assert snapshot["meeting_url"] == MEETING_URL
        assert snapshot["alive"] is True
        assert models.STATE_JOINED in observed
        assert snapshot["notice"] == MEETING_NOTICE

        incremental = await _wait_transcript(data_dir, run_id)
        assert incremental["ok"] is True
        assert incremental["total_lines"] >= 1
        first_line = incremental["lines"][0]
        assert first_line["final"] is True
        assert first_line["text"]
        assert first_line["speaker"] in {"Alice", "Bob"}
        assert incremental["next_line"] >= 1
        assert "同意" in incremental["notice"]

        # The .active.json guard rejects a second join while the worker lives.
        second = await meet_join(
            "https://meet.google.com/xyz-abcd-efg",
            user_initiated=True,
            consent_acknowledged=True,
            data_dir=data_dir,
            backend="stub",
        )
        assert second["ok"] is False
        assert second["status"] == "active"
        assert second["active"]["run_id"] == run_id
        assert "notice" in second

        # Incremental read: asking from next_line returns only newer lines.
        later = await meet_transcript(
            run_id,
            since_line=incremental["next_line"],
            max_lines=10,
            data_dir=data_dir,
        )
        assert later["ok"] is True
        assert later["next_line"] >= incremental["next_line"]
        assert all(
            line["ts"] >= first_line["ts"] for line in later["lines"]
        )

        left = await meet_leave(run_id, data_dir=data_dir, timeout=8.0)
        assert left["ok"] is True
        assert left["state"] == "ended"
        assert left["status"] == "ended"
        assert Path(left["transcript_path"]).is_file()
        assert "同意" in left["notice"]
        assert not (data_dir / ".active.json").exists()
        ended_doc = models.read_json(joined["status_path"]) or {}
        assert ended_doc["state"] == models.STATE_ENDED

        # After leave the guard is gone and the transcript is still readable.
        idle = await meet_status(run_id, data_dir=data_dir)
        assert idle["ok"] is False
        assert idle["status"] == "idle"
        final_read = await meet_transcript(run_id, since_line=0, data_dir=data_dir)
        assert final_read["ok"] is True
        assert final_read["total_lines"] >= incremental["total_lines"]

        # Leaving twice is a no-op, and the guard slot is reusable.
        assert (await meet_leave(run_id, data_dir=data_dir, timeout=2.0))["ok"] is False
        again = await meet_join(
            MEETING_URL,
            confirmed=True,
            data_dir=data_dir,
            backend="stub",
            duration_limit_s=30,
        )
        assert again["ok"] is True
        second_run = again["run_id"]
        try:
            await _wait_state(
                data_dir, second_run, {models.STATE_JOINED, models.STATE_TRANSCRIBING}
            )
        finally:
            await meet_leave(second_run, data_dir=data_dir, timeout=8.0)
    finally:
        if run_id:
            await meet_leave(run_id, data_dir=data_dir, timeout=5.0)


async def test_join_requires_explicit_consent_and_direct_meet_url(tmp_path: Path) -> None:
    data_dir = tmp_path / "meetings"
    missing_consent = await meet_join(MEETING_URL, data_dir=data_dir, backend="stub")
    assert missing_consent["ok"] is False
    assert missing_consent["status"] == "rejected"
    assert "user_initiated" in missing_consent["error"]
    assert "同意" in missing_consent["notice"]

    no_user_intent = await meet_join(
        MEETING_URL, user_initiated=True, data_dir=data_dir, backend="stub"
    )
    assert no_user_intent["ok"] is False
    assert no_user_intent["status"] == "rejected"

    bad_urls = [
        "http://meet.google.com/abc-defg-hij",
        "https://meet.google.com.evil.example/abc-defg-hij",
        "https://bit.ly/abc-defg-hij",
        "https://meet.google.com:8443/abc-defg-hij",
        "https://user:secret@meet.google.com/abc-defg-hij",
        "https://meet.google.com/",
        "https://meet.google.com/abc/def",
    ]
    for bad in bad_urls:
        result = await meet_join(
            bad,
            user_initiated=True,
            consent_acknowledged=True,
            data_dir=data_dir,
            backend="stub",
        )
        assert result["ok"] is False, bad
        assert result["status"] == "rejected", bad
        assert "invalid meeting_url" in result["error"], bad
        assert "notice" in result
    assert not (data_dir / ".active.json").exists()


async def test_duration_limit_auto_leaves_and_clears_guard(tmp_path: Path) -> None:
    data_dir = tmp_path / "meetings"
    joined = await meet_join(
        MEETING_URL,
        user_initiated=True,
        consent_acknowledged=True,
        duration_limit_s=1,
        data_dir=data_dir,
        backend="stub",
    )
    assert joined["ok"] is True
    run_id = joined["run_id"]
    try:
        async def _terminal_status() -> dict[str, Any] | None:
            document = models.read_json(joined["status_path"]) or {}
            state = str(document.get("state") or "")
            return document if state in {models.STATE_ENDED, models.STATE_FAILED} else None

        ended = await _wait_for(_terminal_status, timeout=15.0)
        assert ended["state"] == models.STATE_ENDED
        assert "duration_limit" in ended["detail"]
        assert ended["transcript_lines"] >= 1
        assert not (data_dir / ".active.json").exists()
    finally:
        await meet_leave(run_id, data_dir=data_dir, timeout=5.0)


async def test_stale_active_record_is_replaced(tmp_path: Path) -> None:
    data_dir = tmp_path / "meetings"
    data_dir.mkdir(parents=True)
    models.write_json_atomic(
        data_dir / ".active.json",
        {
            "run_id": "dead-run",
            "meeting_url": "https://meet.google.com/dead-code",
            "started_at": 1.0,
            "status_path": str(data_dir / "dead" / "status.json"),
            "transcript_path": str(data_dir / "dead" / "transcript.txt"),
            "token": "dead-token",
            "pid": 999_999_999,
            "child_pid": 0,
        },
    )
    joined = await meet_join(
        MEETING_URL,
        confirmed=True,
        data_dir=data_dir,
        backend="stub",
    )
    assert joined["ok"] is True
    run_id = joined["run_id"]
    try:
        snapshot = await meet_status(run_id, data_dir=data_dir)
        assert snapshot["ok"] is True
        assert snapshot["run_id"] != "dead-run"
    finally:
        await meet_leave(run_id, data_dir=data_dir, timeout=8.0)
    assert not (data_dir / ".active.json").exists()


def test_worker_module_is_runnable() -> None:
    """The detached entry point exists and speaks ``--config``."""
    from atlas.meetings.google_meet import worker
    from atlas.meetings.google_meet.process_manager import WORKER_MODULE

    assert WORKER_MODULE == "atlas.meetings.google_meet.worker"
    assert callable(worker.main)
    assert worker._looks_like_human_speaker("Alice", "Atlas Notetaker") is True
    assert worker._looks_like_human_speaker("Atlas Notetaker", "Atlas Notetaker") is False
    assert worker._looks_like_human_speaker("Unknown", "Atlas Notetaker") is False
    assert worker._looks_like_human_speaker("", "Atlas Notetaker") is False
