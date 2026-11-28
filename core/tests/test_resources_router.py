"""Contract tests for the local resource manager snapshot.

Unlike most router tests this one does not fake psutil: the point of the
endpoint is to report what the real process tree is doing, so the assertions
cover the shape and internal reconciliation of a genuine snapshot. Fields an
operating system can legitimately refuse (CPU of a just-exited child, RSS of a
protected process) are allowed to be ``None``; everything else is checked.

Lane discipline: a bare FastAPI app with ONLY the resources router, no
application.py or server.py involvement.
"""
from __future__ import annotations

import os
from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.resources_router import (
    CMDLINE_LIMIT,
    ROLE_LABELS,
    ROLE_ORDER,
    SAMPLE_SECONDS,
    classify_process_role,
    router,
)

pytestmark = pytest.mark.unit


@pytest.fixture(scope="module")
def client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(scope="module")
def snapshot(client: TestClient) -> dict:
    response = client.get("/api/resources/snapshot")
    assert response.status_code == 200
    return response.json()


# ---------------------------------------------------------------------------
# Route contract
# ---------------------------------------------------------------------------
def test_router_exposes_a_single_read_only_endpoint() -> None:
    methods = {
        method
        for route in router.routes
        for method in getattr(route, "methods", set())
    }
    assert methods == {"GET"}
    assert [route.path for route in router.routes] == ["/api/resources/snapshot"]


def test_snapshot_top_level_shape(snapshot: dict) -> None:
    assert set(snapshot) >= {
        "schema_version", "generated_at", "sample_seconds", "scope",
        "remote_sampled", "system", "atlas", "processes", "groups", "totals",
    }
    assert snapshot["schema_version"] == 1
    assert snapshot["sample_seconds"] == SAMPLE_SECONDS > 0
    assert snapshot["scope"] == "local_process_tree"
    # The endpoint never reaches over SSH or another device.
    assert snapshot["remote_sampled"] is False
    datetime.fromisoformat(snapshot["generated_at"])


def test_system_metrics_are_real(snapshot: dict) -> None:
    system = snapshot["system"]
    assert set(system) == {
        "cpu_percent", "memory_total", "memory_used", "logical_cpus",
    }
    assert isinstance(system["cpu_percent"], (int, float))
    assert system["cpu_percent"] >= 0
    assert isinstance(system["memory_total"], int) and system["memory_total"] > 0
    assert isinstance(system["memory_used"], int) and system["memory_used"] >= 0
    assert system["memory_used"] <= system["memory_total"]
    assert isinstance(system["logical_cpus"], int) and system["logical_cpus"] >= 1


def test_atlas_section_is_the_current_python_process(snapshot: dict) -> None:
    atlas = snapshot["atlas"]
    assert atlas["pid"] == os.getpid()
    assert isinstance(atlas["memory_rss"], int) and atlas["memory_rss"] > 0
    if atlas["cpu_percent"] is not None:
        assert atlas["cpu_percent"] >= 0

    self_rows = [row for row in snapshot["processes"] if row["pid"] == os.getpid()]
    assert len(self_rows) == 1
    assert self_rows[0]["role"] == "host"
    assert atlas["cpu_percent"] == self_rows[0]["cpu_percent"]
    assert atlas["memory_rss"] == self_rows[0]["memory_rss"]


def test_process_rows_shape_and_roles(snapshot: dict) -> None:
    processes = snapshot["processes"]
    assert processes
    pids = [row["pid"] for row in processes]
    assert len(pids) == len(set(pids))  # children(recursive=True) may repeat

    for row in processes:
        assert set(row) == {
            "pid", "ppid", "name", "cmdline", "cpu_percent", "memory_rss", "role",
        }
        assert isinstance(row["pid"], int) and row["pid"] > 0
        assert isinstance(row["ppid"], int) and row["ppid"] >= 0
        assert isinstance(row["name"], str)
        assert isinstance(row["cmdline"], str)
        assert len(row["cmdline"]) <= CMDLINE_LIMIT
        assert row["role"] in ROLE_ORDER
        if row["cpu_percent"] is not None:
            assert row["cpu_percent"] >= 0
        if row["memory_rss"] is not None:
            assert row["memory_rss"] >= 0

    # Deterministic grouping order: role order first, then PID.
    indexed = [ROLE_ORDER.index(row["role"]) for row in processes]
    assert indexed == sorted(indexed)


def test_groups_cover_every_process_and_subtotal_correctly(snapshot: dict) -> None:
    processes = snapshot["processes"]
    groups = snapshot["groups"]
    assert [group["role"] for group in groups] == list(ROLE_ORDER)
    assert sum(group["count"] for group in groups) == len(processes)

    for group in groups:
        assert group["label"] == ROLE_LABELS[group["role"]]
        rows = [row for row in processes if row["role"] == group["role"]]
        assert group["count"] == len(rows)
        assert group["memory_rss"] == sum(int(row["memory_rss"] or 0) for row in rows)
        assert group["cpu_percent"] == pytest.approx(
            sum(float(row["cpu_percent"] or 0.0) for row in rows), abs=0.11
        )


def test_totals_match_group_subtotals(snapshot: dict) -> None:
    groups = snapshot["groups"]
    totals = snapshot["totals"]
    assert totals["count"] == len(snapshot["processes"])
    assert totals["count"] == sum(group["count"] for group in groups)
    assert totals["memory_rss"] == sum(group["memory_rss"] for group in groups)
    assert totals["cpu_percent"] == pytest.approx(
        sum(group["cpu_percent"] for group in groups), abs=0.11
    )


def test_snapshot_is_repeatable_without_starting_processes(
    client: TestClient, snapshot: dict
) -> None:
    again = client.get("/api/resources/snapshot").json()
    assert again["atlas"]["pid"] == os.getpid()
    assert again["totals"]["count"] >= 1
    # A second call may see a new transient child, but the current process is
    # always present exactly once and still carries the host role.
    self_rows = [row for row in again["processes"] if row["pid"] == os.getpid()]
    assert len(self_rows) == 1 and self_rows[0]["role"] == "host"


# ---------------------------------------------------------------------------
# Role classification (pure, synthetic strings; no process needs to exist)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("name", "cmdline", "expected"),
    [
        ("python.exe", "python -m uvicorn atlas.server:app --port 8765", "host"),
        ("python", "python -m atlas.server", "host"),
        ("electron.exe", r"C:\Atlas\electron.exe .", "electron"),
        ("chrome.exe", "chrome.exe --type=gpu-process --user-data-dir=C:\\tmp", "electron"),
        ("chrome.exe", "chrome.exe --type=renderer --user-data-dir=C:\\tmp", "renderer"),
        ("node.exe", r"node C:\mcp-server-filesystem\index.js", "mcp"),
        ("node", "node @modelcontextprotocol/server-filesystem", "mcp"),
        ("codex.exe", "codex exec --full-auto", "agent"),
        ("python.exe", "python -m atlas.engine.agent.runner", "agent"),
        ("bash.exe", "bash -lc echo hello", "task"),
        ("cmd.exe", "cmd.exe /c ping -n 2 127.0.0.1", "task"),
        ("curl.exe", "curl --user-agent atlas/1.0 http://127.0.0.1:8765", "other"),
        ("explorer.exe", r"C:\Windows\explorer.exe", "other"),
        ("unknown.exe", "", "other"),
    ],
)
def test_classify_process_role(name: str, cmdline: str, expected: str) -> None:
    assert classify_process_role(name, cmdline, pid=4242, self_pid=1) == expected


def test_current_process_is_always_host() -> None:
    assert classify_process_role("bash", "bash -lc ls", pid=99, self_pid=99) == "host"
