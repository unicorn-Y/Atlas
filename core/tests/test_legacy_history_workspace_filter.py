"""Legacy history scan: workspace filtering and per-host device labels."""

from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest

from atlas.runtime import external_import


def _write_session(path: Path, user: str, assistant: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {"type": "user", "uuid": "u1", "timestamp": "2026-01-01T00:00:00Z",
         "message": {"role": "user", "content": user}},
        {"type": "assistant", "uuid": "a1", "timestamp": "2026-01-01T00:00:01Z",
         "message": {"role": "assistant", "content": [{"type": "text", "text": assistant}]}},
    ]
    path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")


@pytest.mark.unit
def test_history_workspace_filter_and_device_column(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "claude"
    projects = config / "projects"
    _write_session(projects / "alpha" / "one.jsonl", "alpha question", "alpha answer")
    _write_session(projects / "beta" / "two.jsonl", "beta question", "beta answer")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))

    everything = external_import.list_external_history("claude")
    assert {row["workspace"] for row in everything["sessions"]} == {"alpha", "beta"}
    hostname = socket.gethostname().strip() or "本机"
    assert {row["device"] for row in everything["sessions"]} == {hostname}
    assert all("messages" not in row for row in everything["sessions"])

    scoped = external_import.list_external_history(
        "claude", workspace=str(tmp_path / "work" / "beta"),
    )
    assert [row["workspace"] for row in scoped["sessions"]] == ["beta"]
    assert scoped["sessions"][0]["title"]

    unmatched = external_import.list_external_history(
        "claude", workspace=str(tmp_path / "work" / "gamma"),
    )
    assert unmatched["sessions"] == []