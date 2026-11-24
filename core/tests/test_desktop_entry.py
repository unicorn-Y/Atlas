from __future__ import annotations

import builtins
import json
import subprocess
import sys
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from atlas import desktop_entry

pytestmark = pytest.mark.unit


def test_backend_probes_the_port_before_importing_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    imported: list[str] = []
    probed: list[tuple[str, int]] = []
    app = SimpleNamespace(state=SimpleNamespace())
    server_module = ModuleType("atlas.server")
    server_module.app = app

    class FakeConfig:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

    class FakeServer:
        should_exit = False

        def __init__(self, _config) -> None:
            pass

        def run(self) -> None:
            pass

    uvicorn_module = ModuleType("uvicorn")
    uvicorn_module.Config = FakeConfig
    uvicorn_module.Server = FakeServer
    port_guard_module = ModuleType("atlas.port_guard")

    def probe(host: str, port: int) -> dict[str, object]:
        probed.append((host, port))
        return {"listening": False}

    port_guard_module.probe = probe
    port_guard_module.describe = lambda _info: ""
    original_import = builtins.__import__

    def track_import(name, *args, **kwargs):
        if name in ("atlas.port_guard", "atlas.server"):
            imported.append(name)
        return original_import(name, *args, **kwargs)

    monkeypatch.setitem(sys.modules, "uvicorn", uvicorn_module)
    monkeypatch.setitem(sys.modules, "atlas.server", server_module)
    monkeypatch.setitem(sys.modules, "atlas.port_guard", port_guard_module)
    monkeypatch.setattr(builtins, "__import__", track_import)
    monkeypatch.setattr(desktop_entry, "_guard_loopback_socketpair", lambda: None)
    monkeypatch.setattr(desktop_entry, "_prepare_runtime_files", lambda: None)
    monkeypatch.setenv("ATLAS_PORT", "8765")
    monkeypatch.setattr(sys, "argv", ["desktop_entry"])

    desktop_entry.main()

    assert probed == [("127.0.0.1", 8765)]
    assert imported.index("atlas.port_guard") < imported.index("atlas.server")
    assert not any(
        thread.name == "atlas-boot-watchdog" for thread in threading.enumerate()
    ), "main() must not leave the 90s exit watchdog armed under pytest"


def test_skill_search_worker_dispatch_does_not_import_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    worker_module = ModuleType("atlas.skills.market_search_worker")
    worker_module.run_stdio = lambda: calls.append("worker")
    server_module = ModuleType("atlas.server")

    def reject_server_start(_name: str) -> None:
        raise AssertionError("worker dispatch must not import Atlas server")

    server_module.__getattr__ = reject_server_start
    monkeypatch.setitem(sys.modules, "atlas.skills.market_search_worker", worker_module)
    monkeypatch.setitem(sys.modules, "atlas.server", server_module)
    monkeypatch.setattr(sys, "argv", ["desktop_entry", "--atlas-skill-search-worker"])

    desktop_entry.main()

    assert calls == ["worker"]


def test_source_worker_self_exec_searches_only_an_isolated_directory_tap(tmp_path) -> None:
    skill_root = tmp_path / "tap" / "offline-demo"
    skill_root.mkdir(parents=True)
    (skill_root / "SKILL.md").write_text(
        "---\nname: offline-demo\ndescription: Isolated worker smoke fixture\ntags: [local]\n---\n",
        encoding="utf-8",
    )
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "market.json").write_text(json.dumps({
        "version": 1,
        "sources": [{
            "name": "offline-fixture",
            "kind": "directory",
            "path": str(skill_root.parent),
            "enabled": True,
        }],
    }), encoding="utf-8")
    request = {
        "query": "Isolated worker",
        "source": "offline-fixture",
        "limit": 5,
        "data_dir": str(data_dir),
        "user_skills_dir": str(tmp_path / "user-skills"),
        "project_skills_dir": None,
        "hermes_root": None,
        "hub_state_dir": str(tmp_path / "hub"),
    }
    core_dir = Path(__file__).resolve().parents[1]

    result = subprocess.run(
        [sys.executable, "-m", "atlas.desktop_entry", "--atlas-skill-search-worker"],
        input=json.dumps(request).encode("utf-8"),
        capture_output=True,
        cwd=core_dir,
        timeout=15,
        check=False,
    )

    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    response = json.loads(result.stdout)
    assert [item["identifier"] for item in response["results"]] == ["offline-demo"]
    assert response["results"][0]["source"] == "offline-fixture"


class _RecordingThread:
    def __init__(self, *_args, **_kwargs) -> None:
        self.kwargs = _kwargs
        self.started = False

    def start(self) -> None:
        self.started = True


def test_boot_watchdog_is_suppressed_under_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[_RecordingThread] = []

    def record_thread(*args, **kwargs):
        thread = _RecordingThread(*args, **kwargs)
        created.append(thread)
        return thread

    monkeypatch.setattr(threading, "Thread", record_thread)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_desktop_entry.py::watchdog")

    desktop_entry._install_boot_watchdog(8765)

    assert created == [], "the 90s os._exit(75) watchdog must not arm inside pytest"


def test_boot_watchdog_zero_limit_still_disables_explicitly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[_RecordingThread] = []
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("ATLAS_BOOT_WATCHDOG_S", "0")

    def record_thread(*args, **kwargs):
        thread = _RecordingThread(*args, **kwargs)
        created.append(thread)
        return thread

    monkeypatch.setattr(threading, "Thread", record_thread)

    desktop_entry._install_boot_watchdog(8765)

    assert created == []


def test_boot_watchdog_still_arms_outside_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[_RecordingThread] = []
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("ATLAS_BOOT_WATCHDOG_S", "30")

    def record_thread(*args, **kwargs):
        thread = _RecordingThread(*args, **kwargs)
        created.append(thread)
        return thread

    monkeypatch.setattr(threading, "Thread", record_thread)

    desktop_entry._install_boot_watchdog(8765)

    assert len(created) == 1
    assert created[0].kwargs["name"] == "atlas-boot-watchdog"
    assert created[0].kwargs["daemon"] is True
    assert created[0].started is True
