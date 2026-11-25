"""Batch 10 integration probe — the eight new adapters share the frozen seam.

These checks cross the three workstations: every adapter registered by the
Batch-10 §5 patch table must import without pulling an optional SDK, satisfy
:class:`atlas.channels.contract.ChannelAdapter` (no abstract leftovers, the
frozen ``send`` keyword surface), expose a stable ``name``, and stop
idempotently even when it never started.  The Meet tool surface is probed
through its public package export, including the URL guard.
"""

from __future__ import annotations

import importlib
import inspect
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from atlas.channels.contract import ChannelAdapter, MessageEvent

pytestmark = pytest.mark.unit

#: The exact table proposed for ``register_builtin_channels`` in §5.
BATCH10_REGISTRY: tuple[tuple[str, str, str], ...] = (
    ("discord", "atlas.channels.adapters.discord_matrix.discord_adapter", "DiscordAdapter"),
    ("matrix", "atlas.channels.adapters.discord_matrix.matrix_adapter", "MatrixAdapter"),
    ("a2a", "atlas.channels.adapters.a2a", "A2AAdapter"),
    ("weixin", "atlas.channels.adapters.weixin_qq", "WeixinAdapter"),
    ("qqbot", "atlas.channels.adapters.weixin_qq", "QQBotAdapter"),
    ("teams", "atlas.channels.adapters.teams", "TeamsAdapter"),
    ("signal", "atlas.channels.adapters.signal", "SignalAdapter"),
    ("google_chat", "atlas.channels.adapters.google_chat", "GoogleChatAdapter"),
)


def _classes() -> list[tuple[str, type[ChannelAdapter]]]:
    loaded: list[tuple[str, type[ChannelAdapter]]] = []
    for name, module_name, class_name in BATCH10_REGISTRY:
        adapter = getattr(importlib.import_module(module_name), class_name)
        loaded.append((name, adapter))
    return loaded


async def _noop(event: MessageEvent) -> None:
    return None


def test_registry_table_covers_every_batch10_adapter() -> None:
    names = []
    for expected, adapter in _classes():
        assert issubclass(adapter, ChannelAdapter), adapter
        assert adapter.name == expected
        names.append(adapter.name)
    assert len(names) == len(set(names)) == 8


def test_frozen_contract_is_fully_implemented() -> None:
    for _name, adapter in _classes():
        assert adapter.__abstractmethods__ == frozenset()
        parameters = inspect.signature(adapter.send).parameters
        for keyword in ("reply_to", "attachments", "metadata"):
            assert keyword in parameters, (adapter, keyword)
        assert inspect.iscoroutinefunction(adapter.start)
        assert inspect.iscoroutinefunction(adapter.stop)
        assert inspect.iscoroutinefunction(adapter.send)


def test_construction_is_offline_and_sdk_free() -> None:
    # Optional vendor SDKs must never be imported just by loading the channel
    # package.  A fresh interpreter keeps this independent from the Teams test
    # file, which deliberately installs a fake ``microsoft_teams`` package.
    script = (
        "import sys\n"
        "import atlas.channels.adapters.discord_matrix\n"
        "import atlas.channels.adapters.a2a\n"
        "import atlas.channels.adapters.weixin_qq\n"
        "import atlas.channels.adapters.teams\n"
        "import atlas.channels.adapters.signal\n"
        "import atlas.channels.adapters.google_chat\n"
        "blocked = [name for name in "
        "('microsoft_teams', 'google.cloud.pubsub_v1', 'dotenv') "
        "if name in sys.modules]\n"
        "print('BLOCKED=' + ','.join(blocked))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    assert "BLOCKED=" in completed.stdout, completed.stdout
    assert completed.stdout.strip().endswith("BLOCKED="), completed.stdout
    for _name, adapter in _classes():
        instance = adapter({"account": "probe"}, _noop)
        assert instance.account_id() == "probe"
        assert adapter.is_available() is True


async def test_stop_is_idempotent_before_start() -> None:
    for _name, adapter in _classes():
        instance = adapter({"account": "probe"}, _noop)
        await instance.stop()
        await instance.stop()


async def test_meet_tools_are_exported_and_url_guarded(tmp_path: Any) -> None:
    package = importlib.import_module("atlas.meetings.google_meet")
    for tool in ("meet_join", "meet_status", "meet_transcript", "meet_leave"):
        assert callable(getattr(package, tool)), tool
        assert inspect.iscoroutinefunction(getattr(package, tool)), tool
    assert "consent" in package.MEETING_NOTICE

    rejected = await package.meet_join(
        "https://example.com/abc-defg-hij",
        user_initiated=True,
        consent_acknowledged=True,
        data_dir=str(tmp_path),
        backend="stub",
    )
    assert rejected["ok"] is False
    assert rejected["status"] == "rejected"
    assert "invalid meeting_url" in rejected["error"]
