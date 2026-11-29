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

import json
import os
import subprocess
import types
from datetime import datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import resources_router
from atlas.api.app_services import AppServices
from atlas.api.resources_router import (
    CMDLINE_LIMIT,
    NETWORK_TOP_PROCESSES,
    PLUGIN_NAME_LIMIT,
    ROLE_LABELS,
    ROLE_ORDER,
    SAMPLE_SECONDS,
    STORAGE_MAX_DEPTH,
    STORAGE_MAX_FILES,
    aggregate_plugin_usage,
    build_network_snapshot,
    build_storage_snapshot,
    classify_process_role,
    plugin_mcp_owner_maps,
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
def test_router_exposes_read_only_endpoints() -> None:
    methods = {
        method
        for route in router.routes
        for method in getattr(route, "methods", set())
    }
    assert methods == {"GET"}
    assert [route.path for route in router.routes] == [
        "/api/resources/snapshot",
        "/api/resources/storage",
        "/api/resources/network",
        "/api/resources/requests",
    ]


def test_snapshot_top_level_shape(snapshot: dict) -> None:
    assert set(snapshot) >= {
        "schema_version", "generated_at", "sample_seconds", "scope",
        "remote_sampled", "cpu_scale", "system", "atlas", "processes", "groups", "totals",
        "plugins", "mcp_servers",
    }
    assert snapshot["schema_version"] == 1
    assert snapshot["sample_seconds"] == SAMPLE_SECONDS > 0
    assert snapshot["scope"] == "local_process_tree"
    # Process CPU shares the 0–100 whole-machine scale of system.cpu_percent.
    assert snapshot["cpu_scale"] == "whole_machine"
    # The endpoint never reaches over SSH or another device.
    assert snapshot["remote_sampled"] is False
    # A standalone mount has no plugin runtime: an empty summary, not an error.
    assert snapshot["plugins"] == []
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
            "pid", "ppid", "name", "cmdline", "cpu_percent", "memory_rss",
            "role", "plugin", "mcp_server",
        }
        assert row["mcp_server"] is None or isinstance(row["mcp_server"], str)
        assert isinstance(row["pid"], int) and row["pid"] > 0
        assert isinstance(row["ppid"], int) and row["ppid"] >= 0
        assert isinstance(row["name"], str)
        assert isinstance(row["cmdline"], str)
        assert len(row["cmdline"]) <= CMDLINE_LIMIT
        assert row["role"] in ROLE_ORDER
        assert row["plugin"] is None or isinstance(row["plugin"], str)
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
        ("chrome.exe", "chrome.exe --type=gpu-process --user-data-dir=C:\\tmp", "gpu"),
        ("chrome.exe", "chrome.exe --type=utility --user-data-dir=C:\\tmp", "utility"),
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


# ---------------------------------------------------------------------------
# Plugin attribution (fake runtime + synthetic rows; no real process needed)
# ---------------------------------------------------------------------------
class _FakePluginRuntime:
    """Minimal stand-in for ``PluginRuntime.enabled_contributions``."""

    def __init__(self, contributions=(), *, error: Exception | None = None) -> None:
        self._contributions = list(contributions)
        self._error = error
        self.calls: list[object] = []

    def enabled_contributions(self, workspace=None):
        self.calls.append(workspace)
        if self._error is not None:
            raise self._error
        return [dict(item) for item in self._contributions]


class _FakeProcess:
    """The two psutil reads ``build_snapshot`` performs on a sampled process."""

    def __init__(self, cpu_percent: float, memory_rss: int) -> None:
        self._cpu_percent = cpu_percent
        self._memory_rss = memory_rss

    def cpu_percent(self, interval=None) -> float:
        return self._cpu_percent

    def memory_info(self):
        return types.SimpleNamespace(rss=self._memory_rss)


def _fake_row(
    pid: int,
    name: str,
    cmdline: str,
    *,
    role: str = "mcp",
    cpu: float = 0.0,
    rss: int = 0,
) -> dict:
    return {
        "pid": pid, "ppid": 1, "name": name, "cmdline": cmdline,
        "cpu_percent": cpu, "memory_rss": rss, "role": role, "plugin": None,
    }


def _patch_sample_rows(monkeypatch: pytest.MonkeyPatch, rows: list[dict]) -> None:
    """Replace the psutil tree walk with fixed rows sampled by fake processes."""

    def fake_sample_rows():
        copied = [dict(row) for row in rows]
        sampled = [
            (row, _FakeProcess(float(row["cpu_percent"] or 0.0), int(row["memory_rss"] or 0)))
            for row in copied
        ]
        return copied, sampled

    monkeypatch.setattr(resources_router, "_sample_rows", fake_sample_rows)


def _app_with_services(plugin_runtime) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.state.services = AppServices(plugin_runtime=plugin_runtime)
    return app


def test_owner_maps_carry_plain_and_namespaced_server_names() -> None:
    runtime = _FakePluginRuntime([
        {
            "name": "acme-tools",
            "mcp_servers": {
                "filesystem": {"command": "node"},
                "plugin:acme-tools:search": {"command": "node"},
            },
        },
        # No ``name``: the namespace in the server name is the only owner hint.
        {"mcp_servers": {"plugin:gamma:svc": {"command": "python"}}},
    ])
    owners, keywords = plugin_mcp_owner_maps(runtime)

    assert owners["filesystem"] == "acme-tools"
    assert owners["plugin:acme-tools:search"] == "acme-tools"
    assert owners["search"] == "acme-tools"
    assert owners["svc"] == "gamma"
    assert owners["plugin:gamma:svc"] == "gamma"
    assert keywords["acme-tools"] == ["filesystem", "plugin:acme-tools:search", "search"]
    assert keywords["gamma"] == ["plugin:gamma:svc", "svc"]


def test_owner_matching_is_case_insensitive_and_longest_name_wins() -> None:
    runtime = _FakePluginRuntime([
        {"name": "short", "mcp_servers": {"fs": {"command": "node"}}},
        {"name": "long", "mcp_servers": {"fs-proxy": {"command": "node"}}},
    ])
    owners, _ = plugin_mcp_owner_maps(runtime)

    assert owners["fs-proxy"] == "long"
    # The longer name wins during matching; the short prefix stays mapped to
    # its own plugin for processes that only carry that name.
    assert owners["fs"] == "short"

    rows = [
        _fake_row(9001, "node.exe", "node FS-PROXY/index.js"),
        _fake_row(9002, "node.exe", "node fs/index.js"),
        _fake_row(9003, "node.exe", "node other/index.js"),
    ]
    resources_router._attribute_plugin_owners(rows, owners)
    assert [row["plugin"] for row in rows] == ["long", "short", None]


def test_process_cpu_is_normalized_to_the_whole_machine(monkeypatch) -> None:
    """psutil reports 100 per saturated core; the snapshot reports machine share."""
    rows = [
        _fake_row(6001, "worker.exe", "python worker.py", role="task", cpu=200.0, rss=10),
        _fake_row(6002, "idle.exe", "python idle.py", role="other", cpu=0.0, rss=10),
    ]
    _patch_sample_rows(monkeypatch, rows)
    monkeypatch.setattr(resources_router.psutil, "cpu_count", lambda logical=True: 4)

    with TestClient(_app_with_services(None)) as client:
        snapshot = client.get("/api/resources/snapshot").json()

    by_pid = {row["pid"]: row for row in snapshot["processes"]}
    assert by_pid[6001]["cpu_percent"] == 50.0
    assert by_pid[6002]["cpu_percent"] == 0.0
    assert snapshot["totals"]["cpu_percent"] == 50.0
    assert snapshot["cpu_scale"] == "whole_machine"

    monkeypatch.setattr(resources_router.psutil, "cpu_count", lambda logical=True: 0)
    with TestClient(_app_with_services(None)) as client:
        fallback = client.get("/api/resources/snapshot").json()
    # An unknown core count must not zero the table; it falls back to 1:1.
    assert {row["pid"]: row for row in fallback["processes"]}[6001]["cpu_percent"] == 200.0


def test_matching_rows_carry_plugin_and_summary_covers_every_role(monkeypatch) -> None:
    runtime = _FakePluginRuntime([
        {
            "name": "acme-tools",
            "mcp_servers": {
                "filesystem": {"command": "node"},
                "plugin:acme-tools:search": {"command": "node"},
            },
        },
        {"name": "beta", "mcp_servers": {"beta-db": {"command": "python"}}},
    ])
    rows = [
        _fake_row(os.getpid(), "python.exe", "python -m uvicorn atlas.server:app",
                  role="host", cpu=4.0, rss=1000),
        _fake_row(5001, "node.exe", r"node C:\acme\FILESYSTEM-server\index.js",
                  cpu=1.5, rss=200),
        # Non-mcp role: still counted in the plugin summary.
        _fake_row(5002, "node.exe", "node /acme/tools/search/index.js",
                  role="other", cpu=0.5, rss=300),
        _fake_row(5003, "python.exe", "python beta-db-runner.py --port 9",
                  cpu=2.0, rss=400),
        _fake_row(5004, "node.exe", "node unrelated-helper.js", cpu=3.0, rss=500),
    ]
    _patch_sample_rows(monkeypatch, rows)
    # Keep the raw CPU fixtures on a 1-core scale so plugin totals are exact.
    monkeypatch.setattr(resources_router.psutil, "cpu_count", lambda logical=True: 1)

    with TestClient(_app_with_services(runtime)) as client:
        snapshot = client.get("/api/resources/snapshot").json()

    by_pid = {row["pid"]: row for row in snapshot["processes"]}
    assert by_pid[5001]["plugin"] == "acme-tools"
    assert by_pid[5002]["plugin"] == "acme-tools"
    assert by_pid[5003]["plugin"] == "beta"
    assert by_pid[5004]["plugin"] is None
    assert by_pid[os.getpid()]["plugin"] is None
    assert runtime.calls == [None]

    assert snapshot["plugins"] == [
        {"name": "acme-tools", "count": 2, "cpu_percent": 2.0, "memory_rss": 500},
        {"name": "beta", "count": 1, "cpu_percent": 2.0, "memory_rss": 400},
    ]
    # Role grouping and totals are unchanged by attribution.
    mcp_group = next(group for group in snapshot["groups"] if group["role"] == "mcp")
    assert mcp_group["count"] == 3
    assert snapshot["totals"]["count"] == len(snapshot["processes"])


@pytest.mark.parametrize(
    "runtime",
    [object(), _FakePluginRuntime(error=RuntimeError("contributions unavailable"))],
    ids=["no-enabled-contributions", "raising-runtime"],
)
def test_unusable_runtime_keeps_every_row_unattributed(monkeypatch, runtime) -> None:
    rows = [
        _fake_row(os.getpid(), "python.exe", "python -m uvicorn atlas.server:app", role="host"),
        _fake_row(7001, "node.exe", "node filesystem/index.js", cpu=1.0, rss=100),
    ]
    _patch_sample_rows(monkeypatch, rows)

    with TestClient(_app_with_services(runtime)) as client:
        response = client.get("/api/resources/snapshot")

    assert response.status_code == 200
    result = response.json()
    assert all(row["plugin"] is None for row in result["processes"])
    assert result["plugins"] == []


def test_plugin_name_is_truncated_in_rows_and_summary(monkeypatch) -> None:
    long_name = "p" * (PLUGIN_NAME_LIMIT + 30)
    runtime = _FakePluginRuntime(
        [{"name": long_name, "mcp_servers": {"longserver": {"command": "node"}}}]
    )
    rows = [
        _fake_row(os.getpid(), "python.exe", "python -m uvicorn atlas.server:app", role="host"),
        _fake_row(8001, "node.exe", "node longserver/index.js", cpu=1.0, rss=100),
    ]
    _patch_sample_rows(monkeypatch, rows)

    with TestClient(_app_with_services(runtime)) as client:
        result = client.get("/api/resources/snapshot").json()

    owned = next(row for row in result["processes"] if row["pid"] == 8001)
    assert owned["plugin"] == long_name[:PLUGIN_NAME_LIMIT]
    assert len(owned["plugin"]) == PLUGIN_NAME_LIMIT
    assert result["plugins"][0]["name"] == long_name[:PLUGIN_NAME_LIMIT]


def test_aggregate_plugin_usage_is_sorted_and_rounded() -> None:
    rows = [
        {"plugin": "zeta", "cpu_percent": 0.04, "memory_rss": 10, "role": "mcp"},
        {"plugin": "alpha", "cpu_percent": 1.23, "memory_rss": 20, "role": "mcp"},
        {"plugin": "alpha", "cpu_percent": 0.5, "memory_rss": 30, "role": "task"},
        {"plugin": None, "cpu_percent": 9.0, "memory_rss": 99, "role": "other"},
    ]
    assert aggregate_plugin_usage(rows) == [
        {"name": "alpha", "count": 2, "cpu_percent": 1.7, "memory_rss": 50},
        {"name": "zeta", "count": 1, "cpu_percent": 0.0, "memory_rss": 10},
    ]


# ---------------------------------------------------------------------------
# Storage (temp DATA_ROOT, real files; no content is ever read)
# ---------------------------------------------------------------------------
def _write_file(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)


def _storage_fixture_root(tmp_path: Path) -> Path:
    """One DATA_ROOT-shaped tree with a file in every known category."""
    root = tmp_path / "atlas"
    _write_file(root / "engine" / "state.db", 100)
    # Claimed by the browser category, so the engine walk must skip it.
    _write_file(root / "engine" / "browser-profile" / "chrome" / "Cache" / "block.bin", 250)
    _write_file(root / "data" / "atlas.db", 400)
    _write_file(root / "data" / "atlas.db-wal", 40)
    _write_file(root / "data" / "atlas.db-shm", 20)
    _write_file(root / "data" / "logs" / "backend.log", 300)
    _write_file(root / "data" / "backup" / "snapshot.zip", 500)
    _write_file(root / "data" / "upstream" / "repo" / "vendor.bin", 600)
    _write_file(root / "data" / "browser" / "profile" / "cache.bin", 150)
    _write_file(root / "data" / "office" / "report.docx", 900)
    _write_file(root / "cache" / "fastembed" / "model.onnx", 700)
    _write_file(root / "artifacts" / "shot.png", 800)
    return root


def test_storage_snapshot_classifies_known_categories(tmp_path: Path) -> None:
    root = _storage_fixture_root(tmp_path)
    snapshot = build_storage_snapshot(root)

    assert snapshot["schema_version"] == 1
    datetime.fromisoformat(snapshot["generated_at"])
    assert snapshot["limits"]["max_files"] == STORAGE_MAX_FILES
    assert snapshot["limits"]["max_depth"] == STORAGE_MAX_DEPTH

    rows = {row["id"]: row for row in snapshot["categories"]}
    assert [row["id"] for row in snapshot["categories"]] == [
        "engine", "data", "logs", "cache", "artifacts", "backups",
        "browser", "office", "upstream", "sqlite",
    ]
    assert set(rows) == {
        "engine", "data", "logs", "cache", "artifacts", "backups",
        "browser", "office", "upstream", "sqlite",
    }
    # Exclusive roots: the browser profile and nested data dirs are not
    # counted by their parent category.
    assert rows["engine"] == {"id": "engine", "bytes": 100, "file_count": 1, "truncated": False}
    assert rows["data"]["bytes"] == 400 and rows["data"]["file_count"] == 1
    assert rows["logs"]["bytes"] == 300 and rows["logs"]["file_count"] == 1
    assert rows["backups"]["bytes"] == 500
    assert rows["upstream"]["bytes"] == 600
    assert rows["cache"]["bytes"] == 700
    assert rows["artifacts"]["bytes"] == 800
    assert rows["browser"]["bytes"] == 400 and rows["browser"]["file_count"] == 2
    assert rows["office"]["bytes"] == 900
    # WAL/SHM bytes exist on disk but are reported apart from durable data.
    assert rows["sqlite"] == {"id": "sqlite", "bytes": 60, "file_count": 2, "truncated": False}

    total = snapshot["total"]
    assert total["bytes"] == sum(row["bytes"] for row in snapshot["categories"]) == 4760
    assert total["file_count"] == sum(row["file_count"] for row in snapshot["categories"]) == 12
    assert total["truncated"] is False

    disk = snapshot["disk"]
    assert set(disk) == {
        "total_bytes", "free_bytes", "used_bytes", "free_percent", "used_percent",
    }
    assert disk["total_bytes"] > 0
    assert 0 <= disk["free_bytes"] <= disk["total_bytes"]
    assert disk["used_bytes"] == disk["total_bytes"] - disk["free_bytes"]


def test_storage_snapshot_reports_only_existing_categories(tmp_path: Path) -> None:
    root = tmp_path / "atlas"
    _write_file(root / "engine" / "state.db", 12)
    snapshot = build_storage_snapshot(root)
    assert [row["id"] for row in snapshot["categories"]] == ["engine"]
    assert snapshot["total"] == {"bytes": 12, "file_count": 1, "truncated": False}


def test_storage_snapshot_with_missing_root_is_empty(tmp_path: Path) -> None:
    snapshot = build_storage_snapshot(tmp_path / "missing")
    assert snapshot["categories"] == []
    assert snapshot["total"] == {"bytes": 0, "file_count": 0, "truncated": False}
    assert snapshot["disk"] is None


def test_storage_snapshot_marks_truncated_at_file_budget(tmp_path: Path) -> None:
    root = tmp_path / "atlas"
    for index in range(8):
        _write_file(root / "data" / f"file-{index}.bin", 10)
    snapshot = build_storage_snapshot(root, max_files=3)

    data = snapshot["categories"][0]
    assert data["id"] == "data"
    assert data["file_count"] == 3
    assert data["bytes"] == 30
    assert data["truncated"] is True
    assert snapshot["total"]["file_count"] == 3
    assert snapshot["total"]["truncated"] is True


def test_storage_snapshot_marks_truncated_at_deadline(tmp_path: Path) -> None:
    root = tmp_path / "atlas"
    _write_file(root / "engine" / "state.db", 10)
    snapshot = build_storage_snapshot(root, deadline_seconds=0)
    assert snapshot["categories"][0]["file_count"] == 0
    assert snapshot["categories"][0]["truncated"] is True
    assert snapshot["total"]["truncated"] is True


def _make_directory_link(link: Path, target: Path) -> bool:
    """Symlink when permitted, else a Windows junction (no admin required)."""
    try:
        link.symlink_to(target, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        return completed.returncode == 0 and link.exists()
    return False


def test_storage_snapshot_skips_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "atlas"
    _write_file(root / "engine" / "real.bin", 10)
    outside = tmp_path / "outside"
    _write_file(outside / "big.bin", 10_000)
    if not _make_directory_link(root / "engine" / "linkdir", outside):
        pytest.skip("creating symlinks or junctions is not permitted in this environment")
    try:
        # A file link is optional; the directory link already proves skipping.
        (root / "engine" / "linkfile.bin").symlink_to(outside / "big.bin")
    except (OSError, NotImplementedError):
        pass

    snapshot = build_storage_snapshot(root)
    engine = next(row for row in snapshot["categories"] if row["id"] == "engine")
    assert engine["bytes"] == 10
    assert engine["file_count"] == 1
    assert snapshot["total"]["bytes"] == 10


def test_storage_endpoint_degrades_to_empty_on_failure(client: TestClient, monkeypatch) -> None:
    def fail(*_args, **_kwargs):
        raise RuntimeError("scan exploded")

    monkeypatch.setattr(resources_router, "build_storage_snapshot", fail)
    response = client.get("/api/resources/storage")
    assert response.status_code == 200
    body = response.json()
    assert body["categories"] == []
    assert body["total"] == {"bytes": 0, "file_count": 0, "truncated": False}


def test_storage_endpoint_shape(client: TestClient) -> None:
    response = client.get("/api/resources/storage")
    assert response.status_code == 200
    body = response.json()
    assert set(body) >= {"schema_version", "generated_at", "categories", "total", "disk", "limits"}
    for row in body["categories"]:
        assert set(row) == {"id", "bytes", "file_count", "truncated"}
        assert isinstance(row["bytes"], int) and row["bytes"] >= 0
        assert isinstance(row["file_count"], int) and row["file_count"] >= 0
        assert isinstance(row["truncated"], bool)


# ---------------------------------------------------------------------------
# Network (fake psutil counters/connections; no real socket table needed)
# ---------------------------------------------------------------------------
def _counter(sent: int = 0, recv: int = 0, packets_sent: int = 0, packets_recv: int = 0):
    return types.SimpleNamespace(
        bytes_sent=sent, bytes_recv=recv,
        packets_sent=packets_sent, packets_recv=packets_recv,
    )


def _connection(status: str, pid: int | None, local=("10.0.0.5", 5000), remote=("93.184.216.34", 443)):
    return types.SimpleNamespace(
        family=2, type=1, laddr=local, raddr=remote, status=status, pid=pid,
    )


def test_network_empty_structure_when_no_interfaces_or_connections(monkeypatch) -> None:
    monkeypatch.setattr(
        resources_router.psutil, "net_io_counters",
        lambda pernic=False: {} if pernic else _counter(),
    )
    monkeypatch.setattr(resources_router.psutil, "net_connections", lambda kind=None: [])

    snapshot = build_network_snapshot(sample_seconds=0)
    assert snapshot["schema_version"] == 1
    datetime.fromisoformat(snapshot["generated_at"])
    assert snapshot["io"]["available"] is True
    assert snapshot["io"]["total"]["bytes_sent"] == 0
    assert snapshot["io"]["total"]["bytes_recv"] == 0
    assert snapshot["io"]["interfaces"] == []
    assert snapshot["connections"] == {
        "available": True, "total": 0, "unattributed": 0,
        "statuses": [], "processes": [], "by_role": [],
    }


def test_network_aggregates_counters_statuses_and_processes(monkeypatch) -> None:
    total_samples = [_counter(1000, 2000, 10, 20), _counter(4000, 6000, 40, 60)]
    nic_samples = [
        {"eth0": _counter(0, 0, 0, 0)},
        {"eth0": _counter(300, 500, 3, 5)},
    ]

    def fake_io(pernic=False):
        return (nic_samples.pop(0) if pernic else total_samples.pop(0))

    rows = [
        _connection("ESTABLISHED", 101),
        # A dup'ed fd reports the same socket twice; it must count once.
        _connection("ESTABLISHED", 101),
        _connection("LISTEN", 101),
        _connection("ESTABLISHED", 202),
        _connection("TIME_WAIT", None),
    ]
    monkeypatch.setattr(resources_router.psutil, "net_io_counters", fake_io)
    monkeypatch.setattr(resources_router.psutil, "net_connections", lambda kind=None: rows)
    monkeypatch.setattr(
        resources_router, "_process_identity",
        lambda pid, self_pid: {
            101: ("node.exe", "mcp"),
            202: ("chrome.exe", "renderer"),
        }[pid],
    )

    snapshot = build_network_snapshot(sample_seconds=0)
    total = snapshot["io"]["total"]
    assert total["bytes_sent"] == 4000 and total["bytes_recv"] == 6000
    assert total["packets_sent"] == 40 and total["packets_recv"] == 60
    assert total["send_bytes_per_sec"] is not None and total["send_bytes_per_sec"] > 0
    assert total["recv_bytes_per_sec"] is not None and total["recv_bytes_per_sec"] > 0
    interface = snapshot["io"]["interfaces"][0]
    assert interface["name"] == "eth0"
    assert interface["bytes_sent"] == 300 and interface["bytes_recv"] == 500

    connections = snapshot["connections"]
    assert connections["available"] is True
    assert connections["total"] == 4
    assert connections["unattributed"] == 1
    assert connections["statuses"] == [
        {"status": "ESTABLISHED", "count": 2},
        {"status": "LISTEN", "count": 1},
        {"status": "TIME_WAIT", "count": 1},
    ]
    assert connections["processes"][0] == {
        "pid": 101, "name": "node.exe", "role": "mcp",
        "connections": 2, "established": 1, "listen": 1,
    }
    assert connections["processes"][1]["pid"] == 202
    assert len(connections["processes"]) <= NETWORK_TOP_PROCESSES
    assert connections["by_role"] == [
        {"role": "renderer", "count": 1},
        {"role": "mcp", "count": 2},
    ]

    # Privacy: peer/local addresses never leave the endpoint.
    serialized = json.dumps(snapshot)
    assert "10.0.0.5" not in serialized
    assert "93.184.216.34" not in serialized
    for row in connections["processes"]:
        assert set(row) == {"pid", "name", "role", "connections", "established", "listen"}


def test_network_permission_failure_returns_empty_structure(monkeypatch) -> None:
    def denied(*_args, **_kwargs):
        raise resources_router.psutil.AccessDenied(pid=1)

    monkeypatch.setattr(resources_router.psutil, "net_io_counters", denied)
    monkeypatch.setattr(resources_router.psutil, "net_connections", denied)

    snapshot = build_network_snapshot(sample_seconds=0)
    assert snapshot["io"]["available"] is False
    assert snapshot["io"]["total"] is None
    assert snapshot["io"]["interfaces"] == []
    assert snapshot["connections"]["available"] is False
    assert snapshot["connections"]["total"] == 0
    assert snapshot["connections"]["processes"] == []


def test_network_endpoint_never_500s_on_permission_failure(client: TestClient, monkeypatch) -> None:
    def denied(*_args, **_kwargs):
        raise resources_router.psutil.AccessDenied(pid=1)

    monkeypatch.setattr(resources_router.psutil, "net_io_counters", denied)
    monkeypatch.setattr(resources_router.psutil, "net_connections", denied)

    response = client.get("/api/resources/network")
    assert response.status_code == 200
    body = response.json()
    assert body["io"]["available"] is False
    assert body["connections"]["available"] is False
    assert body["connections"]["total"] == 0


