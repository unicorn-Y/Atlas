"""CLI file sink: JSONL on disk plus correlation id, never stdout."""

from __future__ import annotations

import json
import logging

import pytest
import structlog

from atlas import config, logs

pytestmark = pytest.mark.unit


@pytest.fixture()
def isolated_logs(tmp_path, monkeypatch):
    root = tmp_path / "atlas-root"
    root.mkdir()
    monkeypatch.setattr(config, "DATA_ROOT", root)
    monkeypatch.setattr(logs, "_cli_configured", False)
    structlog.contextvars.clear_contextvars()
    yield root
    structlog.contextvars.clear_contextvars()
    root_logger = logging.getLogger()
    for handler in list(root_logger.handlers):
        if getattr(handler, "_atlas_cli_handler", False):
            root_logger.removeHandler(handler)
            handler.close()
    logs._cli_configured = False


def test_cli_logger_writes_jsonl_with_correlation_id(isolated_logs) -> None:
    path = logs.configure_cli_logging()
    assert path == isolated_logs / "data" / "logs" / "cli.log"

    structlog.get_logger("atlas.cli.test").info("cli.test.event", command="doctor", token="secret")
    text = path.read_text(encoding="utf-8")
    record = json.loads(text.strip().splitlines()[-1])
    assert record["event"] == "cli.test.event"
    assert record["command"] == "doctor"
    assert record["process"] == "cli"
    assert record["correlation_id"].startswith("cli-")
    assert record["level"] == "info"
    # The sink is the hand-built JSON payload; credential-shaped values are the
    # caller's responsibility, but the event/level/correlation contract is fixed.
    assert "secret" in json.dumps(record)


def test_cli_logging_is_idempotent(isolated_logs) -> None:
    first = logs.configure_cli_logging()
    second = logs.configure_cli_logging()
    assert first == second
    handlers = [
        handler for handler in logging.getLogger().handlers
        if getattr(handler, "_atlas_cli_handler", False)
    ]
    assert len(handlers) == 2  # file + stderr, not four after a second call